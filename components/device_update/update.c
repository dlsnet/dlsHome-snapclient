#include "device_update.h"
#include "device_update_identity.h"

#include <stdatomic.h>
#include <string.h>
#include "sdkconfig.h"
#include "esp_app_desc.h"
#include "esp_flash.h"
#include "esp_image_format.h"
#include "esp_ota_ops.h"
#include "esp_partition.h"
#include "psa/crypto.h"

#define APP_SLOT_SIZE (1728U * 1024U)

enum { IDLE, ACTIVE, COMMITTED };
static atomic_int state;
static atomic_flag operation = ATOMIC_FLAG_INIT;
static uint32_t next_id, active_id;
static esp_ota_handle_t handle;
static const esp_partition_t *target;
static size_t expected_length, received;
static uint8_t expected_hash[32];
static bool has_expected_hash;
static bool has_expected_identity;
static char expected_project[32], expected_version[32];
static device_update_downgrade_authorize_t authorize;
static void *authorize_context;
static psa_hash_operation_t sha = PSA_HASH_OPERATION_INIT;

static void release_operation(void) { atomic_flag_clear(&operation); }

static void reset_active(bool abort_handle) {
    if (abort_handle) esp_ota_abort(handle);
    psa_hash_abort(&sha);
    active_id = 0;
    atomic_store(&state, IDLE);
}

static bool valid_target(const esp_partition_t *running, const esp_partition_t *candidate) {
    if (!running || !candidate || running == candidate ||
        running->type != ESP_PARTITION_TYPE_APP || candidate->type != ESP_PARTITION_TYPE_APP ||
        running->size != APP_SLOT_SIZE || candidate->size != APP_SLOT_SIZE) return false;
    return (running->address == 0x10000 &&
            running->subtype == ESP_PARTITION_SUBTYPE_APP_OTA_0 &&
            candidate->address == 0x1c0000 &&
            candidate->subtype == ESP_PARTITION_SUBTYPE_APP_OTA_1) ||
           (running->address == 0x1c0000 &&
            running->subtype == ESP_PARTITION_SUBTYPE_APP_OTA_1 &&
            candidate->address == 0x10000 &&
            candidate->subtype == ESP_PARTITION_SUBTYPE_APP_OTA_0);
}

esp_err_t device_update_begin(const device_update_request_t *request, device_update_txn_t *txn) {
#if !CONFIG_SECURE_SIGNED_ON_UPDATE || !CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE
    return ESP_ERR_INVALID_STATE;
#endif
    if (!request || !txn || !request->length || request->length > APP_SLOT_SIZE ||
        (request->source != DEVICE_UPDATE_UPLOAD && request->source != DEVICE_UPDATE_FEED) ||
        (request->source == DEVICE_UPDATE_FEED && !request->expected_sha256) ||
        (!!request->expected_project != !!request->expected_version) ||
        (request->expected_project &&
         (strnlen(request->expected_project, 32) >= 32 ||
          strnlen(request->expected_version, 32) >= 32))) return ESP_ERR_INVALID_ARG;
    if (atomic_flag_test_and_set(&operation)) return ESP_ERR_INVALID_STATE;
    int idle = IDLE;
    if (!atomic_compare_exchange_strong(&state, &idle, ACTIVE)) {
        release_operation();
        return ESP_ERR_INVALID_STATE;
    }
    const esp_partition_t *running = esp_ota_get_running_partition();
    target = esp_ota_get_next_update_partition(running);
    uint32_t flash_size = 0;
    esp_err_t err = esp_flash_get_size(NULL, &flash_size);
    const esp_partition_t *boot = esp_ota_get_boot_partition();
    if (err == ESP_OK && (flash_size != 16U*1024U*1024U || !boot ||
        boot->address != running->address || !valid_target(running, target)))
        err = ESP_ERR_INVALID_STATE;
    if (err == ESP_OK) err = esp_ota_begin(target, request->length, &handle);
    if (err != ESP_OK) {
        atomic_store(&state, IDLE);
        release_operation();
        return err;
    }
    if (psa_crypto_init() != PSA_SUCCESS ||
        psa_hash_setup(&sha, PSA_ALG_SHA_256) != PSA_SUCCESS) {
        reset_active(true);
        release_operation();
        return ESP_FAIL;
    }
    expected_length = request->length;
    received = 0;
    has_expected_hash = request->expected_sha256 != NULL;
    if (has_expected_hash) memcpy(expected_hash, request->expected_sha256, 32);
    has_expected_identity = request->expected_project != NULL;
    if (has_expected_identity) {
        strcpy(expected_project, request->expected_project);
        strcpy(expected_version, request->expected_version);
    }
    authorize = request->downgrade_authorize;
    authorize_context = request->downgrade_context;
    active_id = ++next_id;
    if (!active_id) active_id = ++next_id;
    txn->id = active_id;
    release_operation();
    return ESP_OK;
}

esp_err_t device_update_write(device_update_txn_t *txn, const void *data, size_t length) {
    if (atomic_flag_test_and_set(&operation)) return ESP_ERR_INVALID_STATE;
    if (atomic_load(&state) != ACTIVE || !txn || !txn->id || txn->id != active_id) {
        release_operation();
        return ESP_ERR_INVALID_STATE;
    }
    if (!data || !length || length > expected_length - received) {
        reset_active(true);
        release_operation();
        return ESP_ERR_INVALID_SIZE;
    }
    esp_err_t err = esp_ota_write(handle, data, length);
    if (err == ESP_OK && psa_hash_update(&sha, data, length) != PSA_SUCCESS) err = ESP_FAIL;
    if (err == ESP_OK) received += length;
    else reset_active(true);
    release_operation();
    return err;
}

esp_err_t device_update_finish(device_update_txn_t *txn) {
    if (atomic_flag_test_and_set(&operation)) return ESP_ERR_INVALID_STATE;
    if (atomic_load(&state) != ACTIVE || !txn || !txn->id || txn->id != active_id) {
        release_operation();
        return ESP_ERR_INVALID_STATE;
    }
    esp_err_t err = ESP_ERR_INVALID_SIZE;
    uint8_t actual_hash[32];
    if (received != expected_length) goto abort;
    size_t hash_length = 0;
    if (psa_hash_finish(&sha, actual_hash, sizeof(actual_hash), &hash_length) != PSA_SUCCESS ||
        hash_length != sizeof(actual_hash)) { err = ESP_FAIL; goto abort; }
    if (has_expected_hash && memcmp(expected_hash, actual_hash, 32) != 0) {
        err = ESP_ERR_OTA_VALIDATE_FAILED;
        goto abort;
    }
    err = esp_ota_end(handle);
    if (err != ESP_OK) {
        reset_active(false); /* esp_ota_end consumed its handle even on error. */
        release_operation();
        return err;
    }
    esp_partition_pos_t position = {.offset = target->address, .size = target->size};
    esp_image_metadata_t metadata;
    err = esp_image_verify(ESP_IMAGE_VERIFY, &position, &metadata);
    if (err == ESP_OK && metadata.image_len != received) err = ESP_ERR_INVALID_SIZE;
    const esp_partition_t *running = esp_ota_get_running_partition();
    esp_app_desc_t current_desc, candidate_desc;
    uint8_t current_hash[32], candidate_hash[32];
    uint32_t flash_size;
    if (err == ESP_OK) err = esp_ota_get_partition_description(running, &current_desc);
    if (err == ESP_OK) err = esp_ota_get_partition_description(target, &candidate_desc);
    if (err == ESP_OK && has_expected_identity &&
        (strncmp(expected_project, candidate_desc.project_name, 32) != 0 ||
         strncmp(expected_version, candidate_desc.version, 32) != 0))
        err = ESP_ERR_OTA_VALIDATE_FAILED;
    if (err == ESP_OK) err = esp_partition_get_sha256(running, current_hash);
    if (err == ESP_OK) err = esp_partition_get_sha256(target, candidate_hash);
    if (err == ESP_OK) err = esp_flash_get_size(NULL, &flash_size);
    if (err == ESP_OK) {
        device_update_identity_result_t identity = device_update_identity_accepts(
            &current_desc, &candidate_desc, current_hash, candidate_hash,
            flash_size, target->address, received, DEVICE_UPDATE_DOWNGRADE_DENY);
        if (identity == DEVICE_UPDATE_IDENTITY_REJECT && authorize &&
            strncmp(current_desc.project_name, candidate_desc.project_name,
                    sizeof(current_desc.project_name)) == 0 &&
            current_desc.version[0] == 's' && candidate_desc.version[0] == 's' &&
            memcmp(candidate_desc.version + 1, current_desc.version + 1, 10) < 0 &&
            authorize(actual_hash, authorize_context))
            identity = device_update_identity_accepts(
                &current_desc, &candidate_desc, current_hash, candidate_hash,
                flash_size, target->address, received, DEVICE_UPDATE_DOWNGRADE_CONFIRMED);
        if (identity != DEVICE_UPDATE_IDENTITY_ACCEPT) err = ESP_ERR_OTA_VALIDATE_FAILED;
    }
    if (err == ESP_OK) {
        err = esp_ota_set_boot_partition(target);
        if (err != ESP_OK) {
            const esp_partition_t *selected = esp_ota_get_boot_partition();
            if (selected && selected->address == target->address)
                atomic_store(&state, COMMITTED);
        }
    }
    psa_hash_abort(&sha);
    active_id = 0;
    if (atomic_load(&state) != COMMITTED)
        atomic_store(&state, err == ESP_OK ? COMMITTED : IDLE);
    release_operation();
    return err;
abort:
    reset_active(true);
    release_operation();
    return err;
}

void device_update_abort(device_update_txn_t *txn) {
    if (atomic_flag_test_and_set(&operation)) return;
    if (atomic_load(&state) == ACTIVE && txn && txn->id && txn->id == active_id)
        reset_active(true);
    release_operation();
}

bool device_update_reboot_pending(void) { return atomic_load(&state) == COMMITTED; }
