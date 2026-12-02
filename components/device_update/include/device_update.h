#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "esp_err.h"

typedef enum { DEVICE_UPDATE_UPLOAD, DEVICE_UPDATE_FEED } device_update_source_t;
typedef bool (*device_update_downgrade_authorize_t)(const uint8_t actual_sha256[32], void *context);

typedef struct {
    size_t length;
    device_update_source_t source;
    const uint8_t *expected_sha256;
    const char *expected_project;
    const char *expected_version;
    device_update_downgrade_authorize_t downgrade_authorize;
    void *downgrade_context;
} device_update_request_t;

typedef struct { uint32_t id; } device_update_txn_t;

/* Call from a management/update worker, never from an audio task. Flash erase and
 * writes may briefly interrupt playback. A successful finish is committed until reboot. */
esp_err_t device_update_begin(const device_update_request_t *request, device_update_txn_t *txn);
esp_err_t device_update_write(device_update_txn_t *txn, const void *data, size_t length);
esp_err_t device_update_finish(device_update_txn_t *txn);
void device_update_abort(device_update_txn_t *txn);
bool device_update_reboot_pending(void);

typedef enum {
    DEVICE_UPDATE_RESULT_NONE,
    DEVICE_UPDATE_RESULT_PENDING,
    DEVICE_UPDATE_RESULT_CONFIRMED,
    DEVICE_UPDATE_RESULT_NVS_FAILED,
    DEVICE_UPDATE_RESULT_CREDENTIALS_FAILED,
    DEVICE_UPDATE_RESULT_NETWORK_FAILED,
    DEVICE_UPDATE_RESULT_MANAGEMENT_FAILED,
    DEVICE_UPDATE_RESULT_BOARD_FAILED,
    DEVICE_UPDATE_RESULT_PLAYER_FAILED,
    DEVICE_UPDATE_RESULT_COORDINATOR_FAILED,
    DEVICE_UPDATE_RESULT_TIMEOUT,
} device_update_result_t;

esp_err_t device_update_health_start(void);
esp_err_t device_update_health_confirm(void);
void device_update_health_rollback(device_update_result_t reason);
device_update_result_t device_update_health_last_result(void);
bool device_update_health_pending(void);
