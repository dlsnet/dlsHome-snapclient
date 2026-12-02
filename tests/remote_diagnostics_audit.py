"""Exercise the production telemetry snapshot under concurrent writers."""

from pathlib import Path
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
source = (root / "components/lightsnapcast/release_telemetry.c").read_text()
receive_source = (root / "main/main.c").read_text()
assert "xSemaphoreCreateMutexStatic" in source and "atomic_flag" not in source
assert "telemetry_netconn_recv(received);" in receive_source
assert "telemetry_netconn_connected();" in receive_source
assert "if (queue == decoderTaskQHdl)\n        telemetry_decoder_forward_wait" in receive_source
with tempfile.TemporaryDirectory() as folder:
    temp = Path(folder)
    (temp / "sdkconfig.h").write_text("#define CONFIG_RELEASE_TELEMETRY 0\n")
    (temp / "esp_timer.h").write_text("#include <stdint.h>\nint64_t esp_timer_get_time(void);\n")
    (temp / "esp_random.h").write_text("#include <stdint.h>\nuint32_t esp_random(void);\n")
    (temp / "esp_heap_caps.h").write_text("#include <stddef.h>\n#define MALLOC_CAP_INTERNAL 1\n#define MALLOC_CAP_8BIT 2\nsize_t heap_caps_get_free_size(unsigned caps);\nsize_t heap_caps_get_largest_free_block(unsigned caps);\n")
    (temp / "freertos").mkdir()
    (temp / "freertos/FreeRTOS.h").write_text("#define portMAX_DELAY 0xffffffffU\n#define pdTRUE 1\n")
    (temp / "freertos/semphr.h").write_text(r'''
#include <pthread.h>
typedef pthread_mutex_t StaticSemaphore_t;
typedef pthread_mutex_t *SemaphoreHandle_t;
static inline SemaphoreHandle_t xSemaphoreCreateMutexStatic(StaticSemaphore_t *s) {
  return pthread_mutex_init(s, NULL) ? NULL : s;
}
static inline int xSemaphoreTake(SemaphoreHandle_t s, unsigned timeout) {
  (void)timeout; return pthread_mutex_lock(s) ? 0 : 1;
}
static inline int xSemaphoreGive(SemaphoreHandle_t s) {
  return pthread_mutex_unlock(s) ? 0 : 1;
}
''')
    harness = temp / "test.c"
    harness.write_text(r'''
#include <assert.h>
#include <pthread.h>
#include <stdint.h>
#include <string.h>
#include "esp_heap_caps.h"
#include "release_telemetry.h"
static int64_t clock_us = 1000000;
static size_t heap_free = 4096, heap_largest = 2048;
int64_t esp_timer_get_time(void) { return __atomic_load_n(&clock_us, __ATOMIC_RELAXED); }
uint32_t esp_random(void) { return 0x1234abcd; }
size_t heap_caps_get_free_size(unsigned caps) {
  assert(caps == (MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT)); return heap_free;
}
size_t heap_caps_get_largest_free_block(unsigned caps) {
  assert(caps == (MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT)); return heap_largest;
}
static void *writer(void *unused) {
  (void)unused;
  for (unsigned i = 0; i < 10000; i++) {
    telemetry_health_t health = {.rx_bytes = i, .chunks = i};
    telemetry_player_t player = {.decoded_frames = i, .written_frames = i};
    telemetry_health(&health);
    telemetry_player(&player);
    telemetry_event(TELEMETRY_RECONNECT_PEER_CLOSE, i);
  }
  return NULL;
}
int main(void) {
  telemetry_init();
  telemetry_event(TELEMETRY_BOOT_WIFI, 9);
  telemetry_event(TELEMETRY_SYNC_WRITE_FAILED, 2);
  telemetry_health(&(telemetry_health_t){.rx_bytes = 41, .chunks = 41});
  telemetry_player(&(telemetry_player_t){.decoded_frames = 31, .written_frames = 31});
  telemetry_snapshot_t snap;
  telemetry_snapshot(&snap);
  assert(snap.boot_id == 0x1234abcd);
  assert(snap.recv_calls == 0 && snap.recv_bytes == 0 && snap.recv_age_ms == -1);
  assert(snap.stall_recv_age_ms == -1);
  telemetry_netconn_connected();
  telemetry_netconn_recv(64);
  telemetry_netconn_recv(17);
  telemetry_decoder_forward_wait(20, true);
  telemetry_decoder_forward_wait(2000, false);
  telemetry_decoder_forward_wait(2000, false);
  telemetry_decoder_forward_wait(3, true);
  telemetry_snapshot(&snap);
  assert(snap.recv_calls == 2 && snap.recv_bytes == 81);
  assert(snap.recv_epoch == 1);
  assert(snap.recv_age_ms >= 0 && snap.recv_age_ms < 10);
  assert(snap.decoder_forward_wait_ms == 4023);
  assert(snap.decoder_forward_slow_or_failed == 2);
  assert(snap.decoder_forward_max_ms == 2000);
  telemetry_netconn_connected();
  telemetry_snapshot(&snap);
  assert(snap.recv_epoch == 2 && snap.recv_age_ms == -1);
  assert(snap.recv_calls == 2 && snap.recv_bytes == 81);
  telemetry_netconn_recv(9);
  telemetry_snapshot(&snap);
  assert(snap.recv_epoch == 2 && snap.recv_age_ms >= 0);
  assert(snap.recv_calls == 3 && snap.recv_bytes == 90);
  assert(snap.health.rx_bytes == 41 && snap.player.written_frames == 31);
  assert(snap.health_ms > 0 && snap.player_ms > 0);
  assert(snap.count == 2 && snap.events[0].sequence == 1);
  assert(snap.events[0].event == TELEMETRY_BOOT_WIFI && snap.events[0].value == 9);
  assert(snap.sync_write_failures == 1);
  assert(!strcmp(telemetry_event_name(snap.events[0].event), "boot-wifi"));
  pthread_t thread;
  assert(!pthread_create(&thread, NULL, writer, NULL));
  for (unsigned i = 0; i < 10000; i++) {
    telemetry_snapshot(&snap);
    assert(snap.health.rx_bytes == snap.health.chunks);
    assert(snap.player.decoded_frames == snap.player.written_frames);
    for (unsigned j = 1; j < snap.count; j++)
      assert(snap.events[j].sequence == snap.events[j-1].sequence + 1);
  }
  assert(!pthread_join(thread, NULL));
  telemetry_snapshot(&snap);
  assert(snap.count == TELEMETRY_EVENT_CAPACITY);
  assert(snap.sequence == 10002);
  assert(snap.overflow == 10002 - TELEMETRY_EVENT_CAPACITY);
  assert(snap.events[0].sequence == snap.overflow + 1);
  assert(snap.events[snap.count-1].value == 9999);
  __atomic_store_n(&clock_us, 10000000, __ATOMIC_RELAXED);
  telemetry_netconn_connected();
  __atomic_store_n(&clock_us, 10250000, __ATOMIC_RELAXED);
  telemetry_netconn_recv(1);
  telemetry_netconn_loop_gap(80);
  __atomic_store_n(&clock_us, 11000000, __ATOMIC_RELAXED);
  telemetry_netconn_recv(1);
  __atomic_store_n(&clock_us, 11125000, __ATOMIC_RELAXED);
  telemetry_netconn_stall();
  telemetry_snapshot(&snap);
  assert(snap.stall_recv_age_ms == 125);
  assert(snap.stall_max_recv_gap_ms == 750);
  assert(snap.stall_max_loop_gap_ms == 80);
  assert(snap.stall_internal_heap_free == 4096 && snap.stall_internal_heap_largest == 2048);
  heap_free = 1024;
  heap_largest = 512;
  telemetry_netconn_connected();
  telemetry_snapshot(&snap);
  assert(snap.stall_recv_age_ms == 125);
  assert(snap.stall_max_recv_gap_ms == 750);
  assert(snap.stall_max_loop_gap_ms == 80);
  assert(snap.stall_internal_heap_free == 4096 && snap.stall_internal_heap_largest == 2048);
  __atomic_store_n(&clock_us, 11130000, __ATOMIC_RELAXED);
  telemetry_netconn_recv(1);
  __atomic_store_n(&clock_us, 5000000000000LL, __ATOMIC_RELAXED);
  telemetry_netconn_recv(1);
  telemetry_netconn_stall();
  telemetry_snapshot(&snap);
  assert(snap.stall_max_recv_gap_ms == UINT32_MAX);
  assert(snap.stall_internal_heap_free == 1024 && snap.stall_internal_heap_largest == 512);
  return 0;
}
''')
    binary = temp / "test"
    subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror", "-pthread",
                    "-I", str(temp), "-I", str(root / "components/lightsnapcast/include"),
                    str(harness), str(root / "components/lightsnapcast/release_telemetry.c"),
                    "-o", str(binary)], check=True)
    subprocess.run([str(binary)], check=True)

print("remote telemetry snapshot checks passed")
