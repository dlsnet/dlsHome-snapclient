#pragma once

#include <stdbool.h>
#include <stdint.h>

typedef enum {
    RGB_OFF, RGB_UPDATE, RGB_FATAL, RGB_NO_IP, RGB_DISCONNECTED,
    RGB_DISABLED, RGB_BUFFERING, RGB_PLAYING, RGB_IDLE, RGB_IDENTIFY,
} rgb_state_t;

typedef struct {
    bool updating, pending_update, fatal, has_ip, connected, local_disabled;
    bool buffering, frames_advanced, explicit_off;
    uint8_t brightness;
    uint64_t now_ms, identify_until_ms;
} rgb_status_input_t;

typedef struct { rgb_state_t state; uint8_t brightness; } rgb_status_output_t;

rgb_status_output_t rgb_status_reduce(const rgb_status_input_t *input);
bool rgb_health_blink_due(uint64_t now_ms, uint64_t *next_ms, uint32_t interval_ms);
uint8_t rgb_effect_percent(rgb_state_t state, uint64_t now_ms, bool steady);
