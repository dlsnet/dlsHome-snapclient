#pragma once

#include <stdint.h>

typedef enum { WIFI_FAST_SCAN, WIFI_ALL_CHANNEL_SCAN } wifi_scan_method_t;

typedef struct {
  struct {
    uint8_t ssid[32];
    uint8_t password[64];
    wifi_scan_method_t scan_method;
    uint8_t failure_retry_cnt;
  } sta;
} wifi_config_t;
