#include "rgb_status.h"

rgb_status_output_t rgb_status_reduce(const rgb_status_input_t *s)
{
    if (s->explicit_off) return (rgb_status_output_t){RGB_OFF, 0};
    rgb_state_t state;
    if (s->updating || s->pending_update) state = RGB_UPDATE;
    else if (s->fatal) state = RGB_FATAL;
    else if (s->identify_until_ms > s->now_ms) state = RGB_IDENTIFY;
    else if (!s->has_ip) state = RGB_NO_IP;
    else if (!s->connected) state = RGB_DISCONNECTED;
    else if (s->local_disabled) state = RGB_DISABLED;
    else if (s->buffering) state = RGB_BUFFERING;
    else if (s->frames_advanced) state = RGB_PLAYING;
    else state = RGB_IDLE;
    uint8_t brightness = s->brightness;
    if (state == RGB_UPDATE || state == RGB_FATAL) {
        if (brightness == 0) brightness = 8;
        if (brightness > 12) brightness = 12;
    }
    if (brightness == 0) state = RGB_OFF;
    return (rgb_status_output_t){state, brightness};
}

bool rgb_health_blink_due(uint64_t now_ms, uint64_t *next_ms, uint32_t interval_ms)
{
    if (now_ms < *next_ms) return false;
    *next_ms = now_ms + interval_ms;
    return true;
}

uint8_t rgb_effect_percent(rgb_state_t state, uint64_t now_ms, bool steady)
{
    if (steady) return 100;
    if (state == RGB_IDENTIFY || state == RGB_FATAL)
        return now_ms % 1000 < 500 ? 100 : 0;
    if (state != RGB_UPDATE && state != RGB_NO_IP && state != RGB_DISCONNECTED)
        return 100;
    uint32_t phase = now_ms % 1000;
    uint32_t ramp = phase < 500 ? phase : 1000 - phase;
    return 30 + 70 * ramp / 500;
}
