"""Check that release USB telemetry stays bounded and credential free."""

from pathlib import Path
import re
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
source = (root / "components/lightsnapcast/release_telemetry.c").read_text()
header = (root / "components/lightsnapcast/include/release_telemetry.h").read_text()
release = (root / "sdkconfig.release").read_text()
pipeline = (root / "build_pipeline.sh").read_text()
runner = (root / "tests/stream_validation.py").read_text()
player = (root / "components/lightsnapcast/player.c").read_text()
improv = (root / "components/improv_wifi/wifi_provisioning.c").read_text()
player_record = source.split("void telemetry_player(", 1)[1].split("void telemetry_event(", 1)[0]

assert "CONFIG_ESP_CONSOLE_NONE=y" in release
assert "CONFIG_ESP_CONSOLE_SECONDARY_NONE=y" in release
assert "CONFIG_RELEASE_TELEMETRY=y" in release
assert "CONFIG_IMPROV_USB_SERIAL_JTAG=y" in release
assert "CONFIG_RELEASE_TELEMETRY" in pipeline
assert "U0TXD_GPIO_NUM" in source and "uart_write_bytes(UART_NUM_0" in source
assert "_Static_assert(TELEMETRY_RX_BUFFER_SIZE > UART_HW_FIFO_LEN(UART_NUM_0)" in source
assert "uart_driver_install(UART_NUM_0, TELEMETRY_RX_BUFFER_SIZE" in source
assert ".tx_buffer_size = 4096" in source and ".rx_buffer_size = 512" in source
assert "usb_serial_jtag_write_bytes(line, (size_t)length, 0)" in source
assert "#if !CONFIG_RELEASE_TELEMETRY\n  usb_serial_jtag_driver_config_t config" in improv
assert "#if !CONFIG_RELEASE_TELEMETRY\n  ESP_ERROR_CHECK(usb_serial_jtag_driver_uninstall())" in improv
assert "serial.Serial(args.serial_port, baudrate=115200" in runner
assert "esp_log_set_vprintf" not in source
assert "flac_timestamp_warnings=%llu" in source
assert "flac_timestamp_warnings" in header
assert "flac_timestamp_warnings" in (root / "main/main.c").read_text()
assert not re.search(r"password|ssid|credential|payload|netbuf", source + header, re.I)
assert source.count("uart_write_bytes(") == 1
assert source.count("usb_serial_jtag_write_bytes(") == 1
assert "reasons[s->resync_reason < 5" in source
for event in ("Connection established", "Connect attempt failed (",
              "Snapserver peer stale for "):
    assert event in source and event in runner

for field in ("rx_bytes", "chunks", "last_msg_ms", "last_tcp_ms",
              "last_audio_ms", "reconnects", "generation", "decoder_progress",
              "written_frames", "transmitted_frames", "queue_ms",
              "queue_hwm_ms", "buffer_ms", "last_time_error_us", "correction",
              "last_resync_reason", "dma_zero_scheduled",
              "dma_underruns", "queue_drops", "resync_dropped_frames",
              "resyncs", "task_count", "heap", "largest"):
    assert field + "=" in source and field in runner, field
    if field in ("queue_drops", "resync_dropped_frames", "resyncs", "task_count"):
        assert re.search(rf"\b{field}\b", header), field
        assert field + "=" in player_record, field
        assert re.search(rf"\.{field} = (?:atomic_load\(&s_{field}\)|uxTaskGetNumberOfTasks\(\))", player), field
assert ".buffer_ms = setting->buf_ms" in player
assert ".generation = setting->generation" in player

# The live runner reads at most 240 characters per line. Use the maximum
# widths of each signed or unsigned type to guard against silent truncation.
formats = re.findall(r"(?:int )?n = snprintf\(line, sizeof\(line\),\s*((?:\"[^\"]*\"\s*)+),",
                     source.split("void telemetry_event(", 1)[0])
assert len(formats) == 6
for fragments in formats:
    fmt = "".join(re.findall(r'"([^\"]*)"', fragments))
    fmt = fmt.replace("\\n", "\n")
    worst = re.sub(r"%(?:lld|llu)", "-" + "9" * 19, fmt)
    worst = re.sub(r"%(?:ld|lu)", "9" * 10, worst)
    worst = re.sub(r"%[diu]", "9" * 11, worst)
    worst = worst.replace("%s", "empty-queue")
    assert len(worst) < 240, len(worst)

functions = "\n".join(re.search(rf"(?ms)^{name}\(\) \{{.*?^\}}", pipeline).group()
                      for name in ("config_enabled", "config_value", "assert_release_config"))
baseline = ("CONFIG_IDF_TARGET=\"esp32s3\"\nCONFIG_ESPTOOLPY_FLASHSIZE_16MB=y\n"
            + release)
with tempfile.TemporaryDirectory() as folder:
    for replacement, should_pass in (("CONFIG_IMPROV_USB_SERIAL_JTAG=y", True),
                                     ("# CONFIG_IMPROV_USB_SERIAL_JTAG is not set", False),
                                     ("CONFIG_IMPROV_UART0_ADAPTER=y", False)):
        changed = baseline.replace("CONFIG_IMPROV_USB_SERIAL_JTAG=y", replacement)
        if replacement == "CONFIG_IMPROV_UART0_ADAPTER=y":
            changed += "CONFIG_IMPROV_USB_SERIAL_JTAG=y\n"
        path = Path(folder) / "sdkconfig"
        path.write_text(changed)
        result = subprocess.run(["zsh", "-c", functions + "\nassert_release_config \"$1\"", "-", str(path)],
                                capture_output=True, text=True)
        assert (result.returncode == 0) == should_pass, result.stderr
        if not should_pass:
            assert "USB Serial/JTAG Improv" in result.stderr

# Compile the production formatter with a fake USB driver. A failed install
# suppresses boot events; a full TX buffer drops a complete line immediately.
with tempfile.TemporaryDirectory() as folder:
    temp = Path(folder)
    (temp / "driver").mkdir()
    (temp / "sdkconfig.h").write_text("#define CONFIG_RELEASE_TELEMETRY 1\n#define CONFIG_IMPROV_USB_SERIAL_JTAG 1\n")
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
    (temp / "esp_err.h").write_text("#include <assert.h>\n#define ESP_ERROR_CHECK(x) assert((x) == 0)\n")
    (temp / "driver/usb_serial_jtag.h").write_text("""
#pragma once
#include <stddef.h>
#include <stdint.h>
#define ESP_OK 0
typedef struct { size_t tx_buffer_size, rx_buffer_size; } usb_serial_jtag_driver_config_t;
int usb_serial_jtag_driver_install(usb_serial_jtag_driver_config_t *config);
int usb_serial_jtag_write_bytes(const void *data, size_t length, uint32_t ticks);
""")
    harness = temp / "telemetry.c"
    harness.write_text("""
#include <assert.h>
#include <stdint.h>
#include <string.h>
#include "driver/usb_serial_jtag.h"
#include "release_telemetry.h"
static int installs, writes;
static size_t used, limit = 4096;
static char output[4096];
int usb_serial_jtag_driver_install(usb_serial_jtag_driver_config_t *config) {
  ++installs;
  assert(config->tx_buffer_size == 4096 && config->rx_buffer_size == 512);
  return ESP_OK;
}
int usb_serial_jtag_write_bytes(const void *data, size_t length, uint32_t ticks) {
  assert(ticks == 0);
  ++writes;
  if (used + length > limit) return 0;
  memcpy(output + used, data, length);
  used += length;
  return (int)length;
}
int main(void) {
  telemetry_event(TELEMETRY_BOOT_WIFI, 0);
  assert(installs == 0 && writes == 0);
  telemetry_init();
  telemetry_event(TELEMETRY_BOOT_WIFI, 9);
  assert(installs == 1 && strcmp(output, "net boot=wifi\\n") == 0);
  assert(used == strlen("net boot=wifi\\n"));
  assert(memcmp(output, "net boot=wifi\\n", used) == 0);
  size_t before = used;
  limit = used + 5;
  telemetry_event(TELEMETRY_CONNECTED, 0);
  assert(used == before && writes == 2);
  limit = sizeof(output);
  telemetry_event(TELEMETRY_CONNECTED, 0);
  assert(memcmp(output + before, "Connection established\\n",
                strlen("Connection established\\n")) == 0);
  return 0;
}
""")
    binary = temp / "telemetry"
    subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror",
                    "-I", str(temp), "-I", str(root / "components/lightsnapcast/include"),
                    str(harness), str(root / "components/lightsnapcast/release_telemetry.c"),
                    "-o", str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
