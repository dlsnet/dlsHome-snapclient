#include "release_telemetry.h"

#include <stdbool.h>
#include <stdio.h>
#include <stdatomic.h>
#include <string.h>

#include "esp_random.h"
#include "esp_heap_caps.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"

#include "sdkconfig.h"
#if CONFIG_RELEASE_TELEMETRY
#if CONFIG_IMPROV_USB_SERIAL_JTAG
#include "driver/usb_serial_jtag.h"
#include "esp_err.h"
#else
#include "driver/uart.h"
#include "soc/uart_pins.h"

enum { TELEMETRY_RX_BUFFER_SIZE = UART_HW_FIFO_LEN(UART_NUM_0) + 1 };
_Static_assert(TELEMETRY_RX_BUFFER_SIZE > UART_HW_FIFO_LEN(UART_NUM_0),
               "ESP-IDF UART driver requires RX buffer larger than FIFO");
#endif
#endif

static StaticSemaphore_t snapshot_mutex_storage;
static SemaphoreHandle_t snapshot_mutex;
static telemetry_snapshot_t latest;
static atomic_ullong recv_calls, recv_bytes;
static atomic_llong last_recv_ms;
static atomic_bool recv_since_connect;
static atomic_uint recv_epoch;
// Written only by the socket task; fault values move into latest under its mutex.
static uint32_t max_recv_gap_ms, max_loop_gap_ms;
static atomic_ullong decoder_forward_wait_ms;
static atomic_uint decoder_forward_slow_or_failed;
static atomic_uint decoder_forward_max_ms;
#if CONFIG_RELEASE_TELEMETRY
static bool ready;
#endif

static bool lock_snapshot(void) {
  return snapshot_mutex && xSemaphoreTake(snapshot_mutex, portMAX_DELAY) == pdTRUE;
}

static void unlock_snapshot(void) {
  xSemaphoreGive(snapshot_mutex);
}

void telemetry_snapshot(telemetry_snapshot_t *snapshot) {
  if (lock_snapshot()) {
    *snapshot = latest;
    for (unsigned i = 0; i < snapshot->count; i++)
      snapshot->events[i] = latest.events[(latest.sequence - snapshot->count + i) % TELEMETRY_EVENT_CAPACITY];
    unlock_snapshot();
  } else memset(snapshot, 0, sizeof(*snapshot));
  snapshot->recv_calls = atomic_load_explicit(&recv_calls, memory_order_acquire);
  snapshot->recv_bytes = atomic_load_explicit(&recv_bytes, memory_order_relaxed);
  int64_t last = atomic_load_explicit(&last_recv_ms, memory_order_relaxed);
  snapshot->uptime_ms = esp_timer_get_time() / 1000;
  snapshot->recv_age_ms = atomic_load_explicit(&recv_since_connect, memory_order_acquire)
      ? snapshot->uptime_ms - last : -1;
  snapshot->recv_epoch = atomic_load_explicit(&recv_epoch, memory_order_relaxed);
  snapshot->decoder_forward_wait_ms = atomic_load_explicit(&decoder_forward_wait_ms, memory_order_relaxed);
  snapshot->decoder_forward_slow_or_failed = atomic_load_explicit(&decoder_forward_slow_or_failed, memory_order_relaxed);
  snapshot->decoder_forward_max_ms = atomic_load_explicit(&decoder_forward_max_ms, memory_order_relaxed);
}

void telemetry_netconn_connected(void) {
  max_recv_gap_ms = 0;
  max_loop_gap_ms = 0;
  atomic_store_explicit(&recv_since_connect, false, memory_order_release);
  atomic_fetch_add_explicit(&recv_epoch, 1, memory_order_relaxed);
}

void telemetry_netconn_recv(size_t bytes) {
  int64_t now = esp_timer_get_time() / 1000;
  if (atomic_load_explicit(&recv_since_connect, memory_order_acquire)) {
    int64_t gap_ms = now - atomic_load_explicit(&last_recv_ms, memory_order_relaxed);
    uint32_t gap = gap_ms > UINT32_MAX ? UINT32_MAX : (uint32_t)gap_ms;
    if (gap > max_recv_gap_ms) max_recv_gap_ms = gap;
  }
  atomic_store_explicit(&last_recv_ms, now, memory_order_relaxed);
  atomic_fetch_add_explicit(&recv_bytes, bytes, memory_order_relaxed);
  atomic_fetch_add_explicit(&recv_calls, 1, memory_order_release);
  atomic_store_explicit(&recv_since_connect, true, memory_order_release);
}

void telemetry_netconn_loop_gap(uint32_t milliseconds) {
  if (milliseconds > max_loop_gap_ms) max_loop_gap_ms = milliseconds;
}

void telemetry_netconn_stall(void) {
  int64_t now = esp_timer_get_time() / 1000;
  int64_t age = atomic_load_explicit(&recv_since_connect, memory_order_acquire)
      ? now - atomic_load_explicit(&last_recv_ms, memory_order_relaxed) : -1;
  if (lock_snapshot()) {
    latest.stall_recv_age_ms = age;
    latest.stall_max_recv_gap_ms = max_recv_gap_ms;
    latest.stall_max_loop_gap_ms = max_loop_gap_ms;
    latest.stall_internal_heap_free = heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    latest.stall_internal_heap_largest = heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    unlock_snapshot();
  }
}

void telemetry_decoder_forward_wait(uint32_t milliseconds, bool sent) {
  atomic_fetch_add_explicit(&decoder_forward_wait_ms, milliseconds, memory_order_relaxed);
  // Normal queue retries wait 20 ms; five periods mark a slow forward.
  if (!sent || milliseconds >= 100)
    atomic_fetch_add_explicit(&decoder_forward_slow_or_failed, 1, memory_order_relaxed);
  uint32_t maximum = atomic_load_explicit(&decoder_forward_max_ms, memory_order_relaxed);
  while (maximum < milliseconds &&
         !atomic_compare_exchange_weak_explicit(&decoder_forward_max_ms, &maximum,
                                                milliseconds, memory_order_relaxed,
                                                memory_order_relaxed)) {}
}

const char *telemetry_event_name(telemetry_event_t event) {
  static const char *const names[] = {
      "connected", "connect-failed", "peer-stale", "board-init-failed",
      "player-init-failed", "boot-wifi", "boot-ethernet", "wifi-waiting-ip",
      "wifi-ip-ready", "wifi-ip-lost", "eth-waiting-ip", "eth-link-up",
      "eth-link-down", "eth-ip-ready", "eth-ip-lost", "reconnect-eth-change",
      "reconnect-wifi-change", "reconnect-decoder-stop", "reconnect-player-stall",
      "reconnect-peer-close", "reconnect-parse-error", "reconnect-peer-stale",
      "sync-write-failed", "unsupported-stream"};
  _Static_assert(sizeof(names) / sizeof(names[0]) == TELEMETRY_EVENT_COUNT,
                 "Every telemetry event needs a name");
  return (unsigned)event < sizeof(names) / sizeof(names[0]) ? names[event] : "unknown";
}

#if CONFIG_RELEASE_TELEMETRY
// Only fixed numeric fields and selected event names reach the serial port.
static void send_line(const char *line, int length, size_t capacity) {
  if (ready && length > 0 && (size_t)length < capacity) {
#if CONFIG_IMPROV_USB_SERIAL_JTAG
    // IDF's USB ring-buffer write accepts the whole line or none with zero wait.
    usb_serial_jtag_write_bytes(line, (size_t)length, 0);
#else
    uart_write_bytes(UART_NUM_0, line, length);
#endif
  }
}
#endif

void telemetry_init(void) {
  snapshot_mutex = xSemaphoreCreateMutexStatic(&snapshot_mutex_storage);
  if (lock_snapshot()) {
    memset(&latest, 0, sizeof(latest));
    latest.boot_id = esp_random();
    latest.stall_recv_age_ms = -1;
    unlock_snapshot();
  }
#if CONFIG_RELEASE_TELEMETRY
#if CONFIG_IMPROV_USB_SERIAL_JTAG
  usb_serial_jtag_driver_config_t config = {
      .tx_buffer_size = 4096,
      .rx_buffer_size = 512,
  };
  ESP_ERROR_CHECK(usb_serial_jtag_driver_install(&config));
  ready = true;
#else
  const uart_config_t config = {
      .baud_rate = 115200, .data_bits = UART_DATA_8_BITS,
      .parity = UART_PARITY_DISABLE, .stop_bits = UART_STOP_BITS_1,
      .flow_ctrl = UART_HW_FLOWCTRL_DISABLE, .source_clk = UART_SCLK_DEFAULT};
  if (uart_driver_install(UART_NUM_0, TELEMETRY_RX_BUFFER_SIZE, 1024,
                          0, NULL, 0) != ESP_OK) return;
  if (uart_param_config(UART_NUM_0, &config) != ESP_OK ||
      uart_set_pin(UART_NUM_0, U0TXD_GPIO_NUM, UART_PIN_NO_CHANGE,
                   UART_PIN_NO_CHANGE, UART_PIN_NO_CHANGE) != ESP_OK) {
    uart_driver_delete(UART_NUM_0);
    return;
  }
  ready = true;
#endif
#endif
}

void telemetry_health(const telemetry_health_t *s) {
  if (lock_snapshot()) {
    latest.health = *s;
    latest.health_ms = esp_timer_get_time() / 1000;
    unlock_snapshot();
  }
#if CONFIG_RELEASE_TELEMETRY
  char line[240];
  int n = snprintf(line, sizeof(line),
      "progress codec=%d fmt=%ld:%d:%d rx_bytes=%llu chunks=%llu "
      "reconnects=%lu heap=%lu largest=%lu flac_timestamp_warnings=%llu\n",
      s->codec, s->rate, s->bits, s->channels,
      (unsigned long long)s->rx_bytes, (unsigned long long)s->chunks,
      (unsigned long)s->reconnects,
      (unsigned long)s->heap, (unsigned long)s->largest,
      (unsigned long long)s->flac_timestamp_warnings);
  send_line(line, n, sizeof(line));
  n = snprintf(line, sizeof(line),
      "last_msg_ms=%lld last_tcp_ms=%lld last_audio_ms=%lld\n",
      (long long)s->last_msg_ms, (long long)s->last_tcp_ms,
      (long long)s->last_audio_ms);
  send_line(line, n, sizeof(line));
#else
  (void)s;
#endif
}

void telemetry_player(const telemetry_player_t *s) {
  if (lock_snapshot()) {
    latest.player = *s;
    latest.player_ms = esp_timer_get_time() / 1000;
    unlock_snapshot();
  }
#if CONFIG_RELEASE_TELEMETRY
  char line[240];
  int n = snprintf(line, sizeof(line),
      "progress generation=%lu codec=%d fmt=%ld:%d:%d decoder_progress=%llu "
      "written_frames=%llu transmitted_frames=%llu\n",
      (unsigned long)s->generation, s->codec, s->rate, s->bits, s->channels,
      (unsigned long long)s->decoded_frames,
      (unsigned long long)s->written_frames,
      (unsigned long long)s->transmitted_frames);
  send_line(line, n, sizeof(line));
  n = snprintf(line, sizeof(line), "queue_ms=%lld queue_hwm_ms=%lld buffer_ms=%lu\n",
      (long long)s->queue_ms, (long long)s->queue_high_ms,
      (unsigned long)s->buffer_ms);
  send_line(line, n, sizeof(line));
  static const char *const reasons[] = {
      "none", "late-start", "empty-queue", "timing", "i2s", "unknown"};
  const char *reason = reasons[s->resync_reason < 5 ? s->resync_reason : 5];
  n = snprintf(line, sizeof(line),
      "last_time_error_us=%lld correction=%d last_resync_reason=%s "
      "queue_pauses=%u dma_zero_scheduled=%u dma_underruns=%u "
      "heap=%lu largest=%lu\n",
      (long long)s->time_error_us, s->correction, reason, s->queue_pauses,
      s->dma_zero_scheduled, s->dma_underruns,
      (unsigned long)s->heap, (unsigned long)s->largest);
  send_line(line, n, sizeof(line));
  n = snprintf(line, sizeof(line),
      "queue_drops=%llu resync_dropped_frames=%llu resyncs=%llu task_count=%u\n",
      (unsigned long long)s->queue_drops,
      (unsigned long long)s->resync_dropped_frames,
      (unsigned long long)s->resyncs, s->task_count);
  send_line(line, n, sizeof(line));
#else
  (void)s;
#endif
}

void telemetry_event(telemetry_event_t event, uint32_t value) {
  if ((unsigned)event >= TELEMETRY_EVENT_COUNT) return;
  if (lock_snapshot()) {
    uint64_t sequence = ++latest.sequence;
    unsigned slot = (unsigned)((sequence - 1) % TELEMETRY_EVENT_CAPACITY);
    latest.events[slot] = (telemetry_event_record_t){
        .sequence = sequence, .uptime_ms = esp_timer_get_time() / 1000,
        .event = event, .value = value};
    if (event == TELEMETRY_SYNC_WRITE_FAILED) latest.sync_write_failures++;
    if (latest.count < TELEMETRY_EVENT_CAPACITY) latest.count++;
    else latest.overflow++;
    unlock_snapshot();
  }
#if CONFIG_RELEASE_TELEMETRY
  char line[96];
  int n;
  switch (event) {
    case TELEMETRY_CONNECTED:
      n = snprintf(line, sizeof(line), "Connection established\n"); break;
    case TELEMETRY_CONNECT_FAILED:
      n = snprintf(line, sizeof(line), "Connect attempt failed (%lu)\n",
                   (unsigned long)value); break;
    case TELEMETRY_PEER_STALE:
      n = snprintf(line, sizeof(line), "Snapserver peer stale for %lu ms\n",
                   (unsigned long)value); break;
    case TELEMETRY_BOARD_INIT_FAILED:
      n = snprintf(line, sizeof(line), "board_init_failed\n"); break;
    case TELEMETRY_PLAYER_INIT_FAILED:
      n = snprintf(line, sizeof(line), "player_init_failed\n"); break;
    case TELEMETRY_BOOT_WIFI:
      n = snprintf(line, sizeof(line), "net boot=wifi\n"); break;
    case TELEMETRY_BOOT_ETHERNET:
      n = snprintf(line, sizeof(line), "net boot=ethernet\n"); break;
    case TELEMETRY_WIFI_WAITING_IP:
      n = snprintf(line, sizeof(line), "net wifi=waiting-ip\n"); break;
    case TELEMETRY_WIFI_IP_READY:
      n = snprintf(line, sizeof(line), "net wifi=ip-ready\n"); break;
    case TELEMETRY_WIFI_IP_LOST:
      n = snprintf(line, sizeof(line), "net wifi=ip-lost\n"); break;
    case TELEMETRY_ETH_WAITING_IP:
      n = snprintf(line, sizeof(line), "net eth=waiting-ip\n"); break;
    case TELEMETRY_ETH_LINK_UP:
      n = snprintf(line, sizeof(line), "net eth=link-up\n"); break;
    case TELEMETRY_ETH_LINK_DOWN:
      n = snprintf(line, sizeof(line), "net eth=link-down\n"); break;
    case TELEMETRY_ETH_IP_READY:
      n = snprintf(line, sizeof(line), "net eth=ip-ready\n"); break;
    case TELEMETRY_ETH_IP_LOST:
      n = snprintf(line, sizeof(line), "net eth=ip-lost\n"); break;
    case TELEMETRY_RECONNECT_ETH_CHANGE:
      n = snprintf(line, sizeof(line), "socket reconnect=eth-change\n"); break;
    case TELEMETRY_RECONNECT_WIFI_CHANGE:
      n = snprintf(line, sizeof(line), "socket reconnect=wifi-change\n"); break;
    case TELEMETRY_RECONNECT_DECODER_STOP:
      n = snprintf(line, sizeof(line), "socket reconnect=decoder-stop\n"); break;
    case TELEMETRY_RECONNECT_PLAYER_STALL:
      n = snprintf(line, sizeof(line), "socket reconnect=player-stall\n"); break;
    case TELEMETRY_RECONNECT_PEER_CLOSE:
      n = snprintf(line, sizeof(line), "socket reconnect=peer-close\n"); break;
    case TELEMETRY_RECONNECT_PARSE_ERROR:
      n = snprintf(line, sizeof(line), "socket reconnect=parse-error\n"); break;
    case TELEMETRY_RECONNECT_PEER_STALE:
      n = snprintf(line, sizeof(line), "socket reconnect=peer-stale\n"); break;
    case TELEMETRY_SYNC_WRITE_FAILED:
      n = snprintf(line, sizeof(line), "sync write failed (%lu)\n",
                   (unsigned long)value); break;
    case TELEMETRY_UNSUPPORTED_STREAM:
      n = snprintf(line, sizeof(line), "unsupported-stream buffer_ms=%lu\n",
                   (unsigned long)value); break;
    default: return;
  }
  send_line(line, n, sizeof(line));
#else
  (void)event; (void)value;
#endif
}

void telemetry_pcm(bool decoded, bool end, uint32_t generation, int64_t from_ms,
                   int64_t to_ms, uint32_t samples, uint32_t nonzero,
                   uint32_t peak) {
#if CONFIG_RELEASE_TELEMETRY
  char line[192];
  int n = snprintf(line, sizeof(line),
      "pcm stage=%s event=%s generation=%lu from_ms=%lld to_ms=%lld samples=%lu nonzero=%lu peak=%lu\n",
      decoded ? "flac-decode" : "post-gain-prepared",
      end ? "end" : "window", (unsigned long)generation,
      (long long)from_ms, (long long)to_ms, (unsigned long)samples,
      (unsigned long)nonzero, (unsigned long)peak);
  send_line(line, n, sizeof(line));
#else
  (void)decoded; (void)end; (void)generation; (void)from_ms; (void)to_ms;
  (void)samples; (void)nonzero; (void)peak;
#endif
}
