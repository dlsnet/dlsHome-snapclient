#pragma once

#include <stdbool.h>
#include <stdint.h>
#include "esp_err.h"

/* A missing device namespace is a valid, unenrolled USB seed. */
esp_err_t device_store_init(void);
esp_err_t device_store_read_health(bool *unenrolled_seed);
esp_err_t device_store_admin_load(uint8_t record[48], bool *enrolled);
esp_err_t device_store_admin_save(const uint8_t record[48]);
esp_err_t device_store_feed_load(char url[256]);
esp_err_t device_store_feed_save(const char *url);
esp_err_t device_store_playback_load(bool *enabled, uint8_t *trim_percent);
esp_err_t device_store_playback_save(bool enabled, uint8_t trim_percent);
esp_err_t device_store_rgb_load(bool *off, uint8_t *brightness);
esp_err_t device_store_rgb_save(bool off, uint8_t brightness);
