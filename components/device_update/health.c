#include "device_update.h"

#include "esp_attr.h"
#include "esp_ota_ops.h"
#include "esp_system.h"
#include "hal/wdt_hal.h"
#include "soc/rtc.h"

#define HEALTH_MAGIC 0x55445035U
#define HEALTH_DEADLINE_MS 60000U

static RTC_NOINIT_ATTR struct {
    uint32_t magic;
    device_update_result_t result;
} last;
static bool pending;
static wdt_hal_context_t watchdog = RWDT_HAL_CONTEXT_DEFAULT();

static void watchdog_disable(void) {
    wdt_hal_write_protect_disable(&watchdog);
    wdt_hal_disable(&watchdog);
    wdt_hal_write_protect_enable(&watchdog);
}

device_update_result_t device_update_health_last_result(void) {
    return last.magic == HEALTH_MAGIC ? last.result : DEVICE_UPDATE_RESULT_NONE;
}

bool device_update_health_pending(void) { return pending; }

esp_err_t device_update_health_start(void) {
    if (last.magic != HEALTH_MAGIC) {
        last.magic = HEALTH_MAGIC;
        last.result = DEVICE_UPDATE_RESULT_NONE;
    }
    uint32_t slow_hz = rtc_clk_slow_freq_get_hz();
    if (!slow_hz || slow_hz > UINT32_MAX / (HEALTH_DEADLINE_MS / 1000U)) {
        esp_restart();
        return ESP_FAIL;
    }
    wdt_hal_init(&watchdog, WDT_RWDT, 0, false);
    wdt_hal_write_protect_disable(&watchdog);
    wdt_hal_config_stage(&watchdog, WDT_STAGE0,
                         slow_hz * (HEALTH_DEADLINE_MS / 1000U),
                         WDT_STAGE_ACTION_RESET_SYSTEM);
    wdt_hal_enable(&watchdog);
    wdt_hal_write_protect_enable(&watchdog);
    esp_ota_img_states_t state;
    const esp_partition_t *running = esp_ota_get_running_partition();
    esp_err_t err = running ? esp_ota_get_state_partition(running, &state) : ESP_FAIL;
    if (err == ESP_ERR_NOT_FOUND && running &&
        running->subtype == ESP_PARTITION_SUBTYPE_APP_OTA_0 &&
        esp_ota_get_boot_partition() == running) {
        state = ESP_OTA_IMG_VALID; // USB seed with blank OTA data.
        err = ESP_OK;
    }
    if (err != ESP_OK) {
        esp_restart();
        return err;
    }
    pending = state == ESP_OTA_IMG_PENDING_VERIFY;
    if (pending) {
        last.result = DEVICE_UPDATE_RESULT_PENDING;
        return ESP_OK;
    }
    watchdog_disable();
    if (last.result == DEVICE_UPDATE_RESULT_PENDING)
        last.result = DEVICE_UPDATE_RESULT_TIMEOUT;
    return ESP_OK;
}

esp_err_t device_update_health_confirm(void) {
    if (!pending) return ESP_OK;
    esp_err_t err = esp_ota_mark_app_valid_cancel_rollback();
    if (err != ESP_OK) {
        device_update_health_rollback(DEVICE_UPDATE_RESULT_TIMEOUT);
        return err;
    }
    watchdog_disable();
    pending = false;
    last.result = DEVICE_UPDATE_RESULT_CONFIRMED;
    return ESP_OK;
}

void device_update_health_rollback(device_update_result_t reason) {
    if (!pending) return;
    last.result = reason;
    esp_ota_mark_app_invalid_rollback_and_reboot();
    esp_restart();
}
