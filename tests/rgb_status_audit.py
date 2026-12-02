#!/usr/bin/env python3
"""Compile the production RGB reducer and check priority and progress semantics."""
from pathlib import Path
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
manager = (root / 'components/led_manager/led_manager.c').read_text()
assert 'rgb_health_blink_due(esp_timer_get_time() / 1000' in manager
assert 'pdMS_TO_TICKS(s_led.rgb ? 250 : delay_ms)' in manager
fatal = manager.split('void led_manager_rgb_fatal(void)', 1)[1].split('void led_manager_init(', 1)[0]
assert 'apply_rgb(true)' in fatal
assert 'led_strip_set_pixel' not in fatal
assert 'rgb_status_reduce(&input)' in manager.split('static void apply_rgb(', 1)[1].split('static inline int', 1)[0]
code = r'''
#include <assert.h>
#include <stdint.h>
#include "rgb_status.h"

int main(void) {
    rgb_status_input_t s = {.has_ip=true, .connected=true,
                            .brightness=12, .now_ms=1000};
    assert(rgb_status_reduce(&s).state == RGB_IDLE);
    assert(!s.buffering); /* connected without a stream */
    s.frames_advanced = true;
    assert(rgb_status_reduce(&s).state == RGB_PLAYING);
    s.frames_advanced = false; s.buffering = true;
    assert(rgb_status_reduce(&s).state == RGB_BUFFERING);
    s.local_disabled = true;
    assert(rgb_status_reduce(&s).state == RGB_DISABLED);
    s.connected = false;
    assert(rgb_status_reduce(&s).state == RGB_DISCONNECTED);
    s.has_ip = false;
    assert(rgb_status_reduce(&s).state == RGB_NO_IP);
    s.identify_until_ms = 11000;
    assert(rgb_status_reduce(&s).state == RGB_IDENTIFY);
    s.now_ms = 11000;
    assert(rgb_status_reduce(&s).state == RGB_NO_IP);
    s.now_ms = 1000; s.fatal = true;
    assert(rgb_status_reduce(&s).state == RGB_FATAL);
    s.pending_update = true;
    assert(rgb_status_reduce(&s).state == RGB_UPDATE);
    s.fatal = false;
    assert(rgb_status_reduce(&s).state == RGB_UPDATE);
    s.fatal = true;
    s.updating = true;
    assert(rgb_status_reduce(&s).state == RGB_UPDATE);
    s.explicit_off = true;
    assert(rgb_status_reduce(&s).state == RGB_OFF);
    s.explicit_off = false; s.brightness = 0;
    assert(rgb_status_reduce(&s).state == RGB_UPDATE && rgb_status_reduce(&s).brightness > 0);
    s.brightness = 100;
    assert(rgb_status_reduce(&s).state == RGB_UPDATE && rgb_status_reduce(&s).brightness <= 12);
    s.brightness = 0;
    s.updating = false;
    s.pending_update = false;
    assert(rgb_status_reduce(&s).state == RGB_FATAL && rgb_status_reduce(&s).brightness > 0);
    s.fatal = false;
    assert(rgb_status_reduce(&s).state == RGB_OFF);
    uint64_t next = 0;
    assert(rgb_health_blink_due(1000, &next, 1000));
    assert(!rgb_health_blink_due(1250, &next, 1000));
    assert(!rgb_health_blink_due(1750, &next, 1000));
    assert(rgb_health_blink_due(2000, &next, 1000));
    assert(rgb_effect_percent(RGB_DISCONNECTED, 0, false) < rgb_effect_percent(RGB_DISCONNECTED, 250, false));
    assert(rgb_effect_percent(RGB_DISCONNECTED, 250, false) < rgb_effect_percent(RGB_DISCONNECTED, 500, false));
    assert(rgb_effect_percent(RGB_DISCONNECTED, 750, false) < rgb_effect_percent(RGB_DISCONNECTED, 500, false));
    assert(rgb_effect_percent(RGB_FATAL, 750, false) == 0);
    assert(rgb_effect_percent(RGB_FATAL, 750, true) == 100);
    assert(rgb_effect_percent(RGB_UPDATE, 0, true) == 100);
    return 0;
}
'''
with tempfile.TemporaryDirectory() as temp:
    binary = Path(temp) / 'check'
    source = Path(temp) / 'check.c'
    source.write_text(code)
    subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror',
                    '-I', str(root / 'components/led_manager/include'),
                    str(source), str(root / 'components/led_manager/rgb_status.c'),
                    '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
print('rgb status: pass')
