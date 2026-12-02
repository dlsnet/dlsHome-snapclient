#include "store.h"

#include <stdint.h>
#include <string.h>
#include "nvs.h"
#include "nvs_flash.h"

esp_err_t device_store_init(void) {
  return nvs_flash_init();
}

esp_err_t device_store_read_health(bool *unenrolled_seed) {
  if (!unenrolled_seed) return ESP_ERR_INVALID_ARG;
  *unenrolled_seed = false;

  nvs_handle_t handle;
  esp_err_t err = nvs_open("device", NVS_READONLY, &handle);
  if (err == ESP_ERR_NVS_NOT_FOUND) {
    *unenrolled_seed = true;
    return ESP_OK;
  }
  if (err != ESP_OK) return err;

  uint8_t schema;
  err = nvs_get_u8(handle, "schema", &schema);
  nvs_close(handle);
  if (err == ESP_ERR_NVS_NOT_FOUND || (err == ESP_OK && schema != 1))
    return ESP_ERR_INVALID_STATE;
  return err;
}

esp_err_t device_store_admin_load(uint8_t record[48], bool *enrolled) {
  if (!record || !enrolled) return ESP_ERR_INVALID_ARG;
  *enrolled = false;
  nvs_handle_t handle;
  esp_err_t err = nvs_open("mgmt_auth", NVS_READONLY, &handle);
  if (err == ESP_ERR_NVS_NOT_FOUND) return ESP_OK;
  if (err != ESP_OK) return err;
  size_t length = 48;
  err = nvs_get_blob(handle, "admin_v1", record, &length);
  nvs_close(handle);
  if (err == ESP_ERR_NVS_NOT_FOUND) return ESP_OK;
  if (err != ESP_OK) return err;
  if (length != 48) return ESP_ERR_INVALID_SIZE;
  *enrolled = true;
  return ESP_OK;
}

esp_err_t device_store_admin_save(const uint8_t record[48]) {
  if (!record) return ESP_ERR_INVALID_ARG;
  nvs_handle_t handle;
  esp_err_t err = nvs_open("mgmt_auth", NVS_READWRITE, &handle);
  if (err != ESP_OK) return err;
  size_t length = 0;
  err = nvs_get_blob(handle, "admin_v1", NULL, &length);
  if (err == ESP_OK) err = ESP_ERR_INVALID_STATE;
  else if (err == ESP_ERR_NVS_NOT_FOUND)
    err = nvs_set_blob(handle, "admin_v1", record, 48);
  if (err == ESP_OK) err = nvs_commit(handle);
  nvs_close(handle);
  return err;
}

esp_err_t device_store_feed_load(char url[256]) {
  if (!url) return ESP_ERR_INVALID_ARG;
  url[0] = '\0';
  nvs_handle_t handle;
  esp_err_t err = nvs_open("mgmt_feed", NVS_READONLY, &handle);
  if (err == ESP_ERR_NVS_NOT_FOUND) return ESP_OK;
  if (err != ESP_OK) return err;
  size_t length = 256;
  err = nvs_get_str(handle, "url_v1", url, &length);
  nvs_close(handle);
  if (err == ESP_ERR_NVS_NOT_FOUND) return ESP_OK;
  if (err != ESP_OK) { url[0] = '\0'; return err; }
  if (length < 1 || length > 256) { url[0] = '\0'; return ESP_ERR_INVALID_SIZE; }
  return ESP_OK;
}

esp_err_t device_store_feed_save(const char *url) {
  if (!url || strlen(url) > 255) return ESP_ERR_INVALID_ARG;
  nvs_handle_t handle;
  esp_err_t err = nvs_open("mgmt_feed", NVS_READWRITE, &handle);
  if (err != ESP_OK) return err;
  if (url[0]) err = nvs_set_str(handle, "url_v1", url);
  else {
    err = nvs_erase_key(handle, "url_v1");
    if (err == ESP_ERR_NVS_NOT_FOUND) err = ESP_OK;
  }
  if (err == ESP_OK) err = nvs_commit(handle);
  nvs_close(handle);
  return err;
}

esp_err_t device_store_playback_load(bool *enabled, uint8_t *trim_percent) {
  if (!enabled || !trim_percent) return ESP_ERR_INVALID_ARG;
  *enabled = true;
  *trim_percent = 100;
  nvs_handle_t handle;
  esp_err_t err = nvs_open("mgmt_play", NVS_READONLY, &handle);
  if (err == ESP_ERR_NVS_NOT_FOUND) return ESP_OK;
  if (err != ESP_OK) return err;
  uint16_t record;
  err = nvs_get_u16(handle, "play_v1", &record);
  if (err == ESP_ERR_NVS_NOT_FOUND) err = ESP_OK;
  else if (err == ESP_OK) {
    if ((record & 0xfe00U) != 0xa000U || (record & 0xffU) > 100U)
      err = ESP_ERR_INVALID_SIZE;
    else {
      *enabled = (record & 0x100U) != 0;
      *trim_percent = record & 0xffU;
    }
  }
  nvs_close(handle);
  return err;
}

esp_err_t device_store_playback_save(bool enabled, uint8_t trim_percent) {
  if (trim_percent > 100) return ESP_ERR_INVALID_ARG;
  nvs_handle_t handle;
  esp_err_t err = nvs_open("mgmt_play", NVS_READWRITE, &handle);
  if (err != ESP_OK) return err;
  // One NVS entry remains valid across power loss and app-slot rollback.
  err = nvs_set_u16(handle, "play_v1", 0xa000U | (enabled ? 0x100U : 0) | trim_percent);
  if (err == ESP_OK) err = nvs_commit(handle);
  nvs_close(handle);
  return err;
}

esp_err_t device_store_rgb_load(bool *off, uint8_t *brightness) {
  if (!off || !brightness) return ESP_ERR_INVALID_ARG;
  *off = false;
  *brightness = 12;
  nvs_handle_t handle;
  esp_err_t err = nvs_open("mgmt_rgb", NVS_READONLY, &handle);
  if (err == ESP_ERR_NVS_NOT_FOUND) return ESP_OK;
  if (err != ESP_OK) return err;
  uint16_t record;
  err = nvs_get_u16(handle, "rgb_v1", &record);
  nvs_close(handle);
  if (err == ESP_ERR_NVS_NOT_FOUND) return ESP_OK;
  if (err != ESP_OK) return err;
  if ((record & 0xfe00U) != 0xb000U || (record & 0xffU) > 100U)
    return ESP_ERR_INVALID_SIZE;
  *off = (record & 0x100U) != 0;
  *brightness = record & 0xffU;
  return ESP_OK;
}

esp_err_t device_store_rgb_save(bool off, uint8_t brightness) {
  if (brightness > 100) return ESP_ERR_INVALID_ARG;
  nvs_handle_t handle;
  esp_err_t err = nvs_open("mgmt_rgb", NVS_READWRITE, &handle);
  if (err != ESP_OK) return err;
  err = nvs_set_u16(handle, "rgb_v1", 0xb000U | (off ? 0x100U : 0) | brightness);
  if (err == ESP_OK) err = nvs_commit(handle);
  nvs_close(handle);
  return err;
}
