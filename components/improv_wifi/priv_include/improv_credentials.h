#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

#include "esp_wifi.h"

static inline bool improv_copy_credentials(wifi_config_t *config,
                                           const char *ssid, size_t ssid_length,
                                           const char *password,
                                           size_t password_length) {
  if (!config || !ssid || !password || ssid_length == 0 ||
      ssid_length > sizeof(config->sta.ssid) ||
      password_length > sizeof(config->sta.password) ||
      memchr(ssid, 0, ssid_length) || memchr(password, 0, password_length))
    return false;

  memset(config->sta.ssid, 0, sizeof(config->sta.ssid));
  memset(config->sta.password, 0, sizeof(config->sta.password));
  memcpy(config->sta.ssid, ssid, ssid_length);
  memcpy(config->sta.password, password, password_length);
  return true;
}
