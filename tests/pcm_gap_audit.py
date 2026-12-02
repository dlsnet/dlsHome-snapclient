#!/usr/bin/env python3
"""Exercise production PCM level measurement on signed stereo samples."""

from pathlib import Path
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
source = r'''
#include "audio_pcm.h"
#include <assert.h>

int main(void) {
  audio_pcm_level_t level = {0};
  audio_pcm_level_add(&level, INT32_MIN);
  audio_pcm_level_add(&level, 0);
  assert(level.samples == 2 && level.nonzero == 1 && level.peak == 2147483648U);

  const uint8_t pcm16[] = {0, 0x80, 0, 0, 0xff, 0x7f, 0, 0};
  const uint8_t pcm24[] = {0, 0, 0x80, 0, 0, 0, 0xff, 0xff, 0x7f, 0, 0, 0};
  const uint8_t pcm32[] = {0, 0, 0, 0x80, 0, 0, 0, 0, 0xff, 0xff, 0xff, 0x7f, 0, 0, 0, 0};
  level = (audio_pcm_level_t){0};
  assert(audio_pcm_level_packed(&level, pcm16, sizeof pcm16, 16));
  assert(level.samples == 4 && level.nonzero == 2 && level.peak == 32768);
  level = (audio_pcm_level_t){0};
  assert(audio_pcm_level_packed(&level, pcm24, sizeof pcm24, 24));
  assert(level.samples == 4 && level.nonzero == 2 && level.peak == 8388608);
  level = (audio_pcm_level_t){0};
  assert(audio_pcm_level_packed(&level, pcm32, sizeof pcm32, 32));
  assert(level.samples == 4 && level.nonzero == 2 && level.peak == 2147483648U);
  assert(!audio_pcm_level_packed(&level, pcm32, 7, 32));
  assert(!audio_pcm_level_packed(&level, pcm32, sizeof pcm32, 20));
  assert(level.samples == 4);

  audio_pcm_level_window_t window = {0};
  audio_pcm_level_report_t report;
  assert(!audio_pcm_level_window_tick(&window, 7, 1000, false, &report));
  audio_pcm_level_add(&window.level, -2);
  assert(audio_pcm_level_window_tick(&window, 7, 2000, false, &report));
  assert(report.generation == 7 && report.from_ms == 1000 &&
         report.to_ms == 2000 && !report.end &&
         report.level.samples == 1 && report.level.nonzero == 1 &&
         report.level.peak == 2);
  assert(audio_pcm_level_window_tick(&window, 7, 3000, false, &report));
  assert(report.level.samples == 0 && !report.end);
  audio_pcm_level_add(&window.level, 3);
  assert(audio_pcm_level_window_tick(&window, 8, 3100, false, &report));
  assert(report.generation == 7 && report.end && report.level.peak == 3);
  assert(audio_pcm_level_window_tick(&window, 8, 3200, true, &report));
  assert(report.generation == 8 && report.end && report.level.samples == 0);
  assert(!audio_pcm_level_window_tick(&window, 8, 3300, true, &report));
}
'''

with tempfile.TemporaryDirectory() as directory:
    harness = Path(directory) / "check.c"
    binary = Path(directory) / "check"
    harness.write_text(source)
    subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror",
                    "-fsanitize=address,undefined", "-fno-omit-frame-pointer",
                    "-I", str(root / "components/lightsnapcast/include"),
                    str(harness), str(root / "components/lightsnapcast/audio_pcm.c"),
                    "-o", str(binary)], check=True)
    subprocess.run([str(binary)], check=True)

with tempfile.TemporaryDirectory() as directory:
    temp = Path(directory)
    (temp / "driver").mkdir()
    (temp / "sdkconfig.h").write_text(
        "#define CONFIG_RELEASE_TELEMETRY 1\n#define CONFIG_IMPROV_USB_SERIAL_JTAG 1\n")
    (temp / "esp_timer.h").write_text("#include <stdint.h>\nstatic inline int64_t esp_timer_get_time(void) { return 1000000; }\n")
    (temp / "esp_random.h").write_text("#include <stdint.h>\nstatic inline uint32_t esp_random(void) { return 123; }\n")
    (temp / "esp_heap_caps.h").write_text(
        "#include <stddef.h>\n#include <stdint.h>\n#define MALLOC_CAP_8BIT (1U << 2)\n"
        "#define MALLOC_CAP_INTERNAL (1U << 11)\n"
        "static inline size_t heap_caps_get_free_size(uint32_t caps) { (void)caps; return 65536; }\n"
        "static inline size_t heap_caps_get_largest_free_block(uint32_t caps) { (void)caps; return 32768; }\n")
    (temp / "freertos").mkdir()
    (temp / "freertos/FreeRTOS.h").write_text("#define portMAX_DELAY 0xffffffffU\n#define pdTRUE 1\n")
    (temp / "freertos/semphr.h").write_text(r'''
typedef int StaticSemaphore_t;
typedef int *SemaphoreHandle_t;
static inline SemaphoreHandle_t xSemaphoreCreateMutexStatic(StaticSemaphore_t *s) { *s = 0; return s; }
static inline int xSemaphoreTake(SemaphoreHandle_t s, unsigned timeout) { (void)s; (void)timeout; return 1; }
static inline int xSemaphoreGive(SemaphoreHandle_t s) { (void)s; return 1; }
''')
    (temp / "esp_err.h").write_text("#define ESP_ERROR_CHECK(x) (void)(x)\n")
    (temp / "driver/usb_serial_jtag.h").write_text("""
#pragma once
#include <stddef.h>
#include <stdint.h>
typedef struct { size_t tx_buffer_size, rx_buffer_size; } usb_serial_jtag_driver_config_t;
int usb_serial_jtag_driver_install(usb_serial_jtag_driver_config_t *config);
int usb_serial_jtag_write_bytes(const void *data, size_t size, uint32_t ticks);
""")
    harness = temp / "telemetry.c"
    binary = temp / "telemetry"
    harness.write_text(r'''
#include "release_telemetry.h"
#include "driver/usb_serial_jtag.h"
#include <assert.h>
#include <string.h>
static char line[192];
int usb_serial_jtag_driver_install(usb_serial_jtag_driver_config_t *config) {
  assert(config->tx_buffer_size == 4096);
  return 0;
}
int usb_serial_jtag_write_bytes(const void *data, size_t size, uint32_t ticks) {
  assert(ticks == 0 && size < sizeof line);
  memcpy(line, data, size);
  line[size] = 0;
  return (int)size;
}
int main(void) {
  telemetry_init();
  telemetry_pcm(true, false, 7, 1000, 2000, 4, 2, 2147483648U);
  assert(strcmp(line, "pcm stage=flac-decode event=window generation=7 from_ms=1000 to_ms=2000 samples=4 nonzero=2 peak=2147483648\n") == 0);
  telemetry_pcm(false, true, 7, 2000, 3000, 4, 0, 0);
  assert(strcmp(line, "pcm stage=post-gain-prepared event=end generation=7 from_ms=2000 to_ms=3000 samples=4 nonzero=0 peak=0\n") == 0);
  telemetry_pcm(true, false, UINT32_MAX, INT64_MAX, INT64_MAX,
                UINT32_MAX, UINT32_MAX, UINT32_MAX);
  assert(strcmp(line, "pcm stage=flac-decode event=window generation=4294967295 from_ms=9223372036854775807 to_ms=9223372036854775807 samples=4294967295 nonzero=4294967295 peak=4294967295\n") == 0);
}
''')
    subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror",
                    "-I", str(temp), "-I", str(root / "components/lightsnapcast/include"),
                    str(harness), str(root / "components/lightsnapcast/release_telemetry.c"),
                    "-o", str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
