#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

typedef struct {
  int codec;
  long rate;
  int bits, channels;
  uint64_t rx_bytes, chunks, flac_timestamp_warnings;
  int64_t last_msg_ms, last_tcp_ms, last_audio_ms;
  uint32_t reconnects, heap, largest;
} telemetry_health_t;

typedef struct {
  int codec;
  long rate;
  int bits, channels;
  uint32_t generation;
  uint32_t buffer_ms;
  uint64_t decoded_frames, written_frames, transmitted_frames;
  uint64_t queue_drops, resync_dropped_frames, resyncs;
  int64_t queue_ms, queue_high_ms, time_error_us;
  int correction;
  unsigned resync_reason, queue_pauses, dma_zero_scheduled, dma_underruns, task_count;
  uint32_t heap, largest;
} telemetry_player_t;

typedef enum {
  TELEMETRY_CONNECTED,
  TELEMETRY_CONNECT_FAILED,
  TELEMETRY_PEER_STALE,
  TELEMETRY_BOARD_INIT_FAILED,
  TELEMETRY_PLAYER_INIT_FAILED,
  TELEMETRY_BOOT_WIFI,      // value: esp_reset_reason() (esp_reset_reason_t)
  TELEMETRY_BOOT_ETHERNET,  // value: esp_reset_reason() (esp_reset_reason_t)
  TELEMETRY_WIFI_WAITING_IP,
  TELEMETRY_WIFI_IP_READY,
  TELEMETRY_WIFI_IP_LOST,
  TELEMETRY_ETH_WAITING_IP,
  TELEMETRY_ETH_LINK_UP,
  TELEMETRY_ETH_LINK_DOWN,
  TELEMETRY_ETH_IP_READY,
  TELEMETRY_ETH_IP_LOST,
  TELEMETRY_RECONNECT_ETH_CHANGE,
  TELEMETRY_RECONNECT_WIFI_CHANGE,
  TELEMETRY_RECONNECT_DECODER_STOP,
  TELEMETRY_RECONNECT_PLAYER_STALL,
  TELEMETRY_RECONNECT_PEER_CLOSE,
  TELEMETRY_RECONNECT_PARSE_ERROR,
  TELEMETRY_RECONNECT_PEER_STALE,
  TELEMETRY_SYNC_WRITE_FAILED,
  TELEMETRY_UNSUPPORTED_STREAM,  // value: Snapserver buffer in ms
  TELEMETRY_EVENT_COUNT,
} telemetry_event_t;

enum { TELEMETRY_EVENT_CAPACITY = 32 };
typedef struct {
  uint64_t sequence;
  int64_t uptime_ms;
  telemetry_event_t event;
  uint32_t value;
} telemetry_event_record_t;

typedef struct {
  uint32_t boot_id;
  uint64_t sequence, overflow, sync_write_failures;
  uint64_t recv_calls, recv_bytes;
  int64_t recv_age_ms;
  uint32_t recv_epoch;
  int64_t stall_recv_age_ms;
  uint32_t stall_max_recv_gap_ms, stall_max_loop_gap_ms;
  uint32_t stall_internal_heap_free, stall_internal_heap_largest;
  uint64_t decoder_forward_wait_ms;
  uint32_t decoder_forward_slow_or_failed;
  uint32_t decoder_forward_max_ms;
  int64_t uptime_ms, health_ms, player_ms;
  telemetry_health_t health;
  telemetry_player_t player;
  unsigned count;
  telemetry_event_record_t events[TELEMETRY_EVENT_CAPACITY];
} telemetry_snapshot_t;

void telemetry_snapshot(telemetry_snapshot_t *snapshot);
const char *telemetry_event_name(telemetry_event_t event);

void telemetry_init(void);
void telemetry_netconn_connected(void);
void telemetry_netconn_recv(size_t bytes);
void telemetry_netconn_loop_gap(uint32_t milliseconds);
void telemetry_netconn_stall(void);
void telemetry_decoder_forward_wait(uint32_t milliseconds, bool sent);
void telemetry_health(const telemetry_health_t *sample);
void telemetry_player(const telemetry_player_t *sample);
void telemetry_event(telemetry_event_t event, uint32_t value);
void telemetry_pcm(bool decoded, bool end, uint32_t generation, int64_t from_ms,
                   int64_t to_ms, uint32_t samples, uint32_t nonzero,
                   uint32_t peak);
