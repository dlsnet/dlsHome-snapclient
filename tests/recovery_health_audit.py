#!/usr/bin/env python3
"""Compile the production health policy against a deterministic monotonic clock."""
from pathlib import Path
import subprocess
import tempfile

source = (Path(__file__).resolve().parents[1] / "main/main.c").read_text()
telemetry_include = Path(__file__).resolve().parents[1] / "components/lightsnapcast/include"
struct_start = source.index("typedef struct {", source.index("// Health Monitor Structure"))
struct_end = source.index("} health_monitor_t;", struct_start) + len("} health_monitor_t;")
health_start = source.index("// Health Monitor Functions")
health_end = source.index("static err_t send_packet", health_start)
health = source[health_start:health_end]
program = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
#include <stdarg.h>
#include <stdatomic.h>
#include "release_telemetry.h"
#define HEALTH_CHECK_INTERVAL 30000
#define OPUS 1
#define MALLOC_CAP_8BIT 1
#define LED_MODE_NORMAL 0
#define LED_MODE_SLOW_FLASH 1
typedef struct { int codec; long sr; int bits; int ch; } snapcastSetting_t;
static int64_t clock_us;
static int led;
static int logs;
static atomic_ullong flac_timestamp_warnings;
void telemetry_event(telemetry_event_t event, uint32_t value) {
    (void)event; (void)value;
}
void telemetry_health(const telemetry_health_t *sample) { (void)sample; }
static int64_t esp_timer_get_time(void) { return clock_us; }
static void set_led_mode(int mode) { led = mode; }
static unsigned heap_caps_get_free_size(int x) { (void)x; return 1000; }
static unsigned heap_caps_get_largest_free_block(int x) { (void)x; return 500; }
static void log_record(const char *tag, const char *fmt, ...) {
    (void)tag; (void)fmt; logs++;
}
#define ESP_LOGI(...) log_record(__VA_ARGS__)
#define ESP_LOGW(...) log_record(__VA_ARGS__)
''' + source[struct_start:struct_end] + r'''
static health_monitor_t health_monitor;
static const char *HEALTH_TAG = "HealthMonitor";
''' + health + r'''
static void at_ms(int64_t ms) { clock_us = ms * 1000; }
int main(void) {
    snapcastSetting_t pcm = {.codec = 2, .sr = 44100, .bits = 16, .ch = 2};
    snapcastSetting_t opus = {.codec = OPUS, .sr = 48000, .bits = 16, .ch = 2};
    health_monitor_init();
    assert(!health_monitor_update(true, &pcm));
    assert(led == LED_MODE_NORMAL);
    // Five minutes of source idle with normal time/control messages is healthy.
    for (int ms = 10000; ms <= 300000; ms += 10000) {
        at_ms(ms);
        health_monitor_bytes_received(16);
        health_monitor_data_received(false);
        assert(!health_monitor_update(true, &pcm));
    }
    assert(health_monitor.received_bytes == 480);
    assert(health_monitor.received_chunks == 0);
    assert(health_monitor.reconnects == 0);
    // Raw TCP trickle does not count as a complete peer message.
    for (int ms = 310000; ms <= 450000; ms += 10000) {
        at_ms(ms);
        health_monitor_bytes_received(1);
        bool stale = health_monitor_update(true, &pcm);
        assert(stale == (ms >= 450000));
        if (stale) break;
    }
    assert(health_monitor.received_chunks == 0);
    assert(!health_monitor_update(false, &pcm));
    at_ms(460000);
    assert(!health_monitor_update(true, &opus));
    assert(health_monitor.reconnects == 1);
    at_ms(520000);
    assert(!health_monitor_update(true, &opus));
    at_ms(550000);
    assert(health_monitor_update(true, &opus));
    assert(logs < 50); // diagnostics remain periodic, not per packet.
}
'''
with tempfile.TemporaryDirectory() as directory:
    path = Path(directory) / "audit.c"
    binary = Path(directory) / "audit"
    path.write_text(program)
    subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror",
                    "-I", str(telemetry_include), str(path), "-o", str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
print("production health policy: idle, silent peer, partial TCP, reconnect, Opus grace PASS")
