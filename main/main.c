/* Play flac file by audio pipeline
   This example code is in the Public Domain (or CC0 licensed, at your option.)
   Unless required by applicable law or agreed to in writing, this
   software is distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR
   CONDITIONS OF ANY KIND, either express or implied.
*/

#include <stdint.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <string.h>

#include "esp_event.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "esp_heap_caps.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"
#include "freertos/task.h"
#if CONFIG_SNAPCLIENT_USE_SPI_ETHERNET
#include "eth_interface.h"
#else
#include "wifi_interface.h"
#endif

#include "store.h"
#include "device_update.h"

// Minimum ESP-IDF stuff only hardware abstraction stuff
#include <wifi_provisioning.h>

#include "board.h"
#include "dlshome_board.h"
#include "esp_netif.h"
#include "lwip/api.h"
#include "lwip/dns.h"
#include "lwip/err.h"
#include "lwip/netdb.h"
#include "lwip/sockets.h"
#include "lwip/sys.h"
#include "mdns.h"
#include "net_functions.h"

// Web socket server
// #include "websocket_if.h"
// #include "websocket_server.h"

#include <sys/time.h>

#include "driver/i2s_std.h"
#if CONFIG_USE_DSP_PROCESSOR
#include "dsp_processor.h"
#endif

// Opus decoder is implemented as a subcomponet from master git repo
#include "opus.h"

// flac decoder is implemented as a subcomponet from master git repo
#include "FLAC/stream_decoder.h"
#include "audio_pcm.h"
#include "player.h"
#include "release_telemetry.h"
#include "snapcast.h"
#include "ui_http_server.h"
#include "management_update.h"

#include "led_manager.h"

typedef struct decoderData_s decoderData_t;
esp_err_t audio_set_mute(bool mute);
typedef struct {
  uint64_t byte_start;
  tv_t timestamp;
} flac_wire_anchor_t;
typedef struct {
  flac_wire_anchor_t items[16];
  size_t head;
  size_t count;
  decoderData_t *input;
  size_t input_offset;
  uint64_t bytes_delivered;
  uint64_t decoded_byte_position;
  int64_t frame_position;
  int64_t anchor_frame_position;
  tv_t anchor_time;
  bool have_frame_start;
  bool have_anchor;
  bool failed;
} flac_stream_state_t;

// Forward declarations
struct netconn;

// Function declarations
static FLAC__StreamDecoderReadStatus read_callback(
    const FLAC__StreamDecoder *decoder, FLAC__byte buffer[], size_t *bytes,
    void *client_data);
static FLAC__StreamDecoderWriteStatus write_callback(
    const FLAC__StreamDecoder *decoder, const FLAC__Frame *frame,
    const FLAC__int32 *const buffer[], void *client_data);
static void metadata_callback(const FLAC__StreamDecoder *decoder,
                              const FLAC__StreamMetadata *metadata,
                              void *client_data);
static void error_callback(const FLAC__StreamDecoder *decoder,
                           FLAC__StreamDecoderErrorStatus status,
                           void *client_data);
void free_flac_data(decoderData_t *pFlacData);
void cleanup_decoder_resources(void); // Declare this early

// Forward declarations for task functions (needed for health monitor recovery)
static void flac_decoder_task(void *pvParameters);
static void flac_task(void *pvParameters);
static void opus_decoder_task(void *pvParameters);
static void flac_handle_decoder_output(decoderData_t *pFlacData,
                                       snapcastSetting_t *scSet);
static void flac_drain_decoder_output(snapcastSetting_t *scSet,
                                      TickType_t wait);

// #include "ma120.h"

static FLAC__StreamDecoder *flacDecoder = NULL;
static flac_stream_state_t flac_stream;
#if CONFIG_RELEASE_TELEMETRY
static audio_pcm_level_window_t flac_level_window;

static void flac_pcm_level_tick(uint32_t generation, bool end) {
  audio_pcm_level_report_t report;
  if (audio_pcm_level_window_tick(&flac_level_window, generation,
                                  esp_timer_get_time() / 1000, end, &report))
    telemetry_pcm(true, report.end, report.generation, report.from_ms,
                  report.to_ms, report.level.samples, report.level.nonzero,
                  report.level.peak);
}
#endif
static QueueHandle_t decoderReadQHdl = NULL;
static QueueHandle_t decoderWriteQHdl = NULL;
static QueueHandle_t decoderTaskQHdl = NULL;
static EventGroupHandle_t decoderEvents = NULL;
#define DECODER_STOP (1U << 0)
#define DECODER_FLAC_DONE (1U << 1)
#define DECODER_RELAY_DONE (1U << 2)
#define DECODER_OPUS_DONE (1U << 3)
#define DECODER_FORMAT_READY (1U << 4)
static EventBits_t decoderWorkerBit = 0;

const char *VERSION_STRING = "0.0.3";

#define HTTP_TASK_PRIORITY (configMAX_PRIORITIES - 2)  // 9
#define HTTP_TASK_CORE_ID 1                            // 1  // tskNO_AFFINITY

// 1  // tskNO_AFFINITY

#define FLAC_DECODER_TASK_PRIORITY 7
#define FLAC_DECODER_TASK_CORE_ID tskNO_AFFINITY
#define FLAC_DECODER_TASK_STACK_SIZE (12 * 1024)

#define FLAC_TASK_PRIORITY 8
#define FLAC_TASK_CORE_ID tskNO_AFFINITY
#define FLAC_TASK_STACK_SIZE (4 * 1024)  // Increased stack size
#define FLAC_PENDING_TIMESTAMPS 16

#define OPUS_TASK_PRIORITY 8
#define OPUS_TASK_CORE_ID tskNO_AFFINITY
#define OPUS_TASK_STACK_SIZE (4 * 1024)  // Increased stack size

// 1  // tskNO_AFFINITY

enum { SNAPCAST_STARTING, SNAPCAST_STARTED, SNAPCAST_START_FAILED };
static atomic_int snapcast_startup;
TaskHandle_t t_flac_decoder_task = NULL;
TaskHandle_t dec_task_handle = NULL;

#define FAST_SYNC_LATENCY_BUF 10000      // in µs
#define NORMAL_SYNC_LATENCY_BUF 1000000  // in µs

struct timeval tdif, tavg;
static audio_board_handle_t board_handle = NULL;

/* snapast parameters; configurable in menuconfig */
#define SNAPCAST_SERVER_USE_MDNS CONFIG_SNAPSERVER_USE_MDNS
#define SNAPCAST_SERVER_HOST CONFIG_SNAPSERVER_HOST
#define SNAPCAST_SERVER_PORT CONFIG_SNAPSERVER_PORT
#define SNAPCAST_CLIENT_NAME CONFIG_SNAPCLIENT_NAME

/* Logging tag */
static const char *TAG = "SC";

// static QueueHandle_t playerChunkQueueHandle = NULL;
SemaphoreHandle_t timeSyncSemaphoreHandle = NULL;

#if CONFIG_USE_DSP_PROCESSOR
#if CONFIG_SNAPCLIENT_DSP_FLOW_STEREO
dspFlows_t dspFlow = dspfStereo;
#endif
#if CONFIG_SNAPCLIENT_DSP_FLOW_BASSBOOST
dspFlows_t dspFlow = dspfBassBoost;
#endif
#if CONFIG_SNAPCLIENT_DSP_FLOW_BIAMP
dspFlows_t dspFlow = dspfBiamp;
#endif
#if CONFIG_SNAPCLIENT_DSP_FLOW_BASS_TREBLE_EQ
dspFlows_t dspFlow = dspfEQBassTreble;
#endif
#endif

struct decoderData_s {
  uint32_t type;  // should be SNAPCAST_MESSAGE_CODEC_HEADER
                  // or SNAPCAST_MESSAGE_WIRE_CHUNK
  uint8_t *inData;
  tv_t timestamp;
  pcm_chunk_message_t *outData;
  uint32_t bytes;
  uint32_t generation;
  int32_t sample_rate;
  uint32_t block_frames;
  uint8_t channels;
  uint8_t bits;
};

static OpusDecoder *opusDecoder = NULL;

// Health Monitor Configuration
#define HEALTH_CHECK_INTERVAL 30000        // Periodic check interval (ms)

// LED modes (shared with player.c via led_manager)
#define LED_MODE_NORMAL      0                  // Normal: audio state drives LEDs
#define LED_MODE_SLOW_FLASH  1                  // Slow flash: disconnected / reconnecting

// Forward declare LED mode helper (wrapper around led_manager health mode)
static void set_led_mode(int mode);

// Health Monitor Structure
typedef struct {
    int64_t last_health_check;
    int64_t last_data_received;
    int64_t last_transport_data_received;
    int64_t last_stream_data_received;  // Stream chunks only
    uint64_t received_bytes;
    uint64_t received_chunks;
    uint32_t reconnects;
    bool was_connected;
    bool ever_connected;
} health_monitor_t;



static health_monitor_t health_monitor = {0};
static atomic_ullong flac_timestamp_warnings;
static const char *HEALTH_TAG = "HealthMonitor";

static const char *lwip_err_to_str(err_t err) {
    switch (err) {
        case ERR_OK: return "No error";
        case ERR_MEM: return "Out of memory";
        case ERR_BUF: return "Buffer error";
        case ERR_TIMEOUT: return "Timeout";
        case ERR_RTE: return "Routing problem";
        case ERR_INPROGRESS: return "Operation in progress";
        case ERR_VAL: return "Illegal value";
        case ERR_WOULDBLOCK: return "Operation would block";
        case ERR_USE: return "Address in use";
        case ERR_ALREADY: return "Already connecting";
        case ERR_ISCONN: return "Conn already established";
        case ERR_CONN: return "Not connected";
        case ERR_IF: return "Low-level netif error";
        case ERR_ABRT: return "Connection aborted";
        case ERR_RST: return "Connection reset";
        case ERR_CLSD: return "Connection closed";
        case ERR_ARG: return "Illegal argument";
        default: return "Unknown error";
    }
}

static atomic_bool rgb_player_available;

static void rgb_status_sample(rgb_status_input_t *rgb) {
    static uint64_t previous_frames;
#if CONFIG_SNAPCLIENT_USE_SPI_ETHERNET
    rgb->has_ip = eth_has_ip();
#else
    rgb->has_ip = wifi_is_connected();
#endif
    rgb->updating = management_update_active();
    rgb->pending_update = device_update_health_pending();
    rgb->fatal = management_get_audio_fault() != MANAGEMENT_AUDIO_OK;
    if (!atomic_load(&rgb_player_available)) return;
    player_status_snapshot_t player;
    player_get_status_snapshot(&player);
    rgb->connected = player.connected;
    rgb->local_disabled = !player.local_enabled;
    rgb->frames_advanced = player.transmitted_frames > previous_frames;
    rgb->buffering = !rgb->frames_advanced &&
        (player.queued_frames > 0 || (!player.ready && player.codec != NONE));
    previous_frames = player.transmitted_frames;
}

// Sample the network state on the existing socket loop; no address or identity
// is sent on the release UART. Repeated waiting records cover cable-less boot.
static void network_telemetry_poll(void) {
    static bool sampled, previous_ip;
    static int64_t last_wait_ms;
    int64_t now_ms = esp_timer_get_time() / 1000;
#if CONFIG_SNAPCLIENT_USE_SPI_ETHERNET
    static bool previous_link;
    static uint32_t previous_epoch;
    bool link = eth_has_link();
    bool ip = eth_has_ip();
    uint32_t epoch = eth_connection_epoch();
    if (!sampled || link != previous_link)
        telemetry_event(link ? TELEMETRY_ETH_LINK_UP : TELEMETRY_ETH_LINK_DOWN, 0);
    previous_link = link;
    if (sampled && previous_ip && !ip)
        telemetry_event(TELEMETRY_ETH_IP_LOST, 0);
    if (ip && (!sampled || !previous_ip || epoch != previous_epoch))
        telemetry_event(TELEMETRY_ETH_IP_READY, 0);
    previous_epoch = epoch;
    if (!ip && (!sampled || now_ms - last_wait_ms >= 30000)) {
        telemetry_event(TELEMETRY_ETH_WAITING_IP, 0);
        last_wait_ms = now_ms;
    }
#else
    static uint32_t previous_epoch;
    bool ip = wifi_is_connected();
    uint32_t epoch = wifi_connection_epoch();
    if (sampled && previous_ip && !ip)
        telemetry_event(TELEMETRY_WIFI_IP_LOST, 0);
    if (ip && (!sampled || !previous_ip || epoch != previous_epoch))
        telemetry_event(TELEMETRY_WIFI_IP_READY, 0);
    previous_epoch = epoch;
    if (!ip && (!sampled || now_ms - last_wait_ms >= 30000)) {
        telemetry_event(TELEMETRY_WIFI_WAITING_IP, 0);
        last_wait_ms = now_ms;
    }
#endif
    previous_ip = ip;
    sampled = true;
}

static bool resolve_snapserver_fallback(ip_addr_t *remote_ip,
                                        uint16_t *remote_port) {
    if (remote_ip == NULL || remote_port == NULL) {
        return false;
    }

    err_t dns_err = netconn_gethostbyname(SNAPCAST_SERVER_HOST, remote_ip);
    if (dns_err != ERR_OK) {
        ESP_LOGW(TAG, "Fallback host lookup failed for %s: %s",
                 SNAPCAST_SERVER_HOST, lwip_err_to_str(dns_err));
        return false;
    }

    *remote_port = SNAPCAST_SERVER_PORT;
    ESP_LOGI(TAG, "Using fallback SnapServer %s:%d (%s)",
             ipaddr_ntoa(remote_ip), *remote_port, SNAPCAST_SERVER_HOST);
    return true;
}

static void set_led_mode(int mode)
{
    switch (mode) {
        case LED_MODE_NORMAL:
            led_manager_set_health_mode(LED_HEALTH_NORMAL);
            break;
        case LED_MODE_SLOW_FLASH:
            led_manager_set_health_mode(LED_HEALTH_DISCONNECTED);
            break;
        default:
            ESP_LOGW(TAG, "Unknown LED mode %d (forcing NORMAL)", mode);
            led_manager_set_health_mode(LED_HEALTH_NORMAL);
            break;
    }
}


/**
 * Cleanup decoder resources
 */
static void drain_decoder_queue(QueueHandle_t *queue_handle) {
    decoderData_t *queued_data = NULL;

    if (queue_handle == NULL || *queue_handle == NULL) {
        return;
    }

    while (xQueueReceive(*queue_handle, &queued_data, 0) == pdTRUE) {
        free_flac_data(queued_data);
        queued_data = NULL;
    }

    vQueueDelete(*queue_handle);
    *queue_handle = NULL;
}

static bool decoder_stop_requested(void) {
    return decoderEvents != NULL &&
           (xEventGroupGetBits(decoderEvents) & DECODER_STOP) != 0;
}

static bool decoder_send(QueueHandle_t queue, decoderData_t **data) {
    int64_t start = esp_timer_get_time();
    int64_t deadline = start + INT64_C(2000000);
    bool sent = false;
    while (!decoder_stop_requested()) {
        if (xQueueSend(queue, data, pdMS_TO_TICKS(20)) == pdTRUE) {
            sent = true;
            break;
        }
        if (esp_timer_get_time() >= deadline) break;
    }
    if (queue == decoderTaskQHdl)
        telemetry_decoder_forward_wait((uint32_t)((esp_timer_get_time() - start) / 1000), sent);
    return sent;
}

void cleanup_decoder_resources(void) {
    if (decoderEvents != NULL) {
        EventBits_t needed = 0;
        if (t_flac_decoder_task != NULL) needed |= DECODER_FLAC_DONE;
        if (dec_task_handle != NULL) needed |= decoderWorkerBit;
        xEventGroupSetBits(decoderEvents, DECODER_STOP);
        if (needed != 0 &&
            (xEventGroupWaitBits(decoderEvents, needed, pdFALSE, pdTRUE,
                                 pdMS_TO_TICKS(2000)) & needed) != needed) {
            ESP_LOGE(TAG, "Decoder stop timed out (need=%lx, have=%lx)",
                     (unsigned long)needed,
                     (unsigned long)xEventGroupGetBits(decoderEvents));
            if (board_handle != NULL)
                audio_hal_set_mute(board_handle->audio_hal, true);
            // Live tasks retain their queues and buffers until the board resets.
            esp_restart();
            return;
        }
        t_flac_decoder_task = NULL;
        dec_task_handle = NULL;
        decoderWorkerBit = 0;
    }

    if (opusDecoder != NULL) {
        opus_decoder_destroy(opusDecoder);
        opusDecoder = NULL;
    }

    if (flacDecoder != NULL) {
        FLAC__stream_decoder_finish(flacDecoder);
        FLAC__stream_decoder_delete(flacDecoder);
        flacDecoder = NULL;
    }

    drain_decoder_queue(&decoderWriteQHdl);
    drain_decoder_queue(&decoderReadQHdl);
    drain_decoder_queue(&decoderTaskQHdl);

    if (decoderEvents != NULL) {
        vEventGroupDelete(decoderEvents);
        decoderEvents = NULL;
    }
}

// Health Monitor Functions
static void health_monitor_init(void) {
    int64_t now = esp_timer_get_time() / 1000;
    health_monitor.last_health_check = now;
    health_monitor.last_data_received = now;
    health_monitor.last_transport_data_received = now;
    health_monitor.last_stream_data_received = now;
    ESP_LOGI(HEALTH_TAG, "Health Monitor initialized");
}

// A complete Snapcast message proves peer progress; raw TCP bytes are tracked separately.
static void health_monitor_data_received(bool is_stream) {
    int64_t now = esp_timer_get_time() / 1000;
    health_monitor.last_data_received = now;
    if (is_stream) {
        health_monitor.last_stream_data_received = now;
        health_monitor.received_chunks++;
    }
}

// Track raw TCP progress independently of complete Snapcast messages.
static void health_monitor_bytes_received(size_t bytes) {
    if (bytes == 0) return;
    health_monitor.last_transport_data_received = esp_timer_get_time() / 1000;
    health_monitor.received_bytes += bytes;
}

// Return true to restart the socket through the normal receive-loop cleanup.
static bool health_monitor_update(bool is_connected, const snapcastSetting_t *scSet) {
    int64_t now = esp_timer_get_time() / 1000;
    if (now < health_monitor.last_health_check) {
        health_monitor_init();
        return false;
    }

    if (is_connected != health_monitor.was_connected) {
        if (is_connected) {
            ESP_LOGI(HEALTH_TAG, "Connection established");
            telemetry_event(TELEMETRY_CONNECTED, 0);
            if (health_monitor.ever_connected) health_monitor.reconnects++;
            health_monitor.ever_connected = true;
            health_monitor.last_data_received = now;
            health_monitor.last_transport_data_received = now;
            health_monitor.last_stream_data_received = now;
            health_monitor.last_health_check = now;
            set_led_mode(LED_MODE_NORMAL);
        } else {
            ESP_LOGW(HEALTH_TAG, "Connection lost");
            set_led_mode(LED_MODE_SLOW_FLASH);
        }
        health_monitor.was_connected = is_connected;
    }
    if (!is_connected || now - health_monitor.last_health_check < HEALTH_CHECK_INTERVAL)
        return false;
    health_monitor.last_health_check = now;

    int64_t no_message_ms = now - health_monitor.last_data_received;
    int64_t no_transport_ms = now - health_monitor.last_transport_data_received;
    int64_t no_audio_ms = now - health_monitor.last_stream_data_received;
    ESP_LOGI(HEALTH_TAG,
             "progress codec=%d fmt=%ld:%d:%d rx_bytes=%llu chunks=%llu "
             "last_msg_ms=%lld last_tcp_ms=%lld last_audio_ms=%lld "
             "reconnects=%lu heap=%u largest=%u",
             scSet->codec, (long)scSet->sr, scSet->bits, scSet->ch,
             (unsigned long long)health_monitor.received_bytes,
             (unsigned long long)health_monitor.received_chunks,
             (long long)no_message_ms, (long long)no_transport_ms,
             (long long)no_audio_ms, (unsigned long)health_monitor.reconnects,
             (unsigned)heap_caps_get_free_size(MALLOC_CAP_8BIT),
             (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_8BIT));
    telemetry_health(&(telemetry_health_t){
        .codec = scSet->codec, .rate = scSet->sr,
        .bits = scSet->bits, .channels = scSet->ch,
        .rx_bytes = health_monitor.received_bytes,
        .chunks = health_monitor.received_chunks,
        .flac_timestamp_warnings = atomic_load(&flac_timestamp_warnings),
        .last_msg_ms = no_message_ms, .last_tcp_ms = no_transport_ms,
        .last_audio_ms = no_audio_ms, .reconnects = health_monitor.reconnects,
        .heap = heap_caps_get_free_size(MALLOC_CAP_8BIT),
        .largest = heap_caps_get_largest_free_block(MALLOC_CAP_8BIT)});

    int64_t grace_ms = scSet->codec == OPUS ? 60000 : 120000;
    if (no_message_ms <= grace_ms) return false;
    ESP_LOGW(HEALTH_TAG, "Snapserver peer stale for %lld ms; reconnecting",
             (long long)no_message_ms);
    telemetry_event(TELEMETRY_PEER_STALE, (uint32_t)no_message_ms);
    telemetry_event(TELEMETRY_RECONNECT_PEER_STALE, 0);
    return true;
}

static err_t send_packet(struct netconn *conn, const void *packet, size_t length) {
  size_t written = 0;
  err_t err = netconn_write_partly(conn, packet, length, NETCONN_COPY, &written);
  if (err != ERR_OK) return err;
  return written == length ? ERR_OK : ERR_TIMEOUT;
}

static err_t send_time_sync(struct netconn *conn, uint16_t id, int64_t now) {
  char packet[BASE_MESSAGE_SIZE + TIME_MESSAGE_SIZE] = {0};
  base_message_t header = {
    .type = SNAPCAST_MESSAGE_TIME,
    .id = id,
    .sent = {.sec = now / 1000000, .usec = now % 1000000},
    .size = TIME_MESSAGE_SIZE,
  };
  if (base_message_serialize(&header, packet, BASE_MESSAGE_SIZE) != 0) {
    telemetry_event(TELEMETRY_SYNC_WRITE_FAILED, 1);
    return ERR_VAL;
  }
  err_t err = send_packet(conn, packet, sizeof(packet));
  if (err != ERR_OK) telemetry_event(TELEMETRY_SYNC_WRITE_FAILED, 2);
  return err;
}

static int receive_timeout_ms(bool clock_started, int64_t next_sync_us, int64_t now) {
  if (!clock_started) return 3000;
  // A zero netconn timeout blocks indefinitely. Round up to the next tick.
  int64_t remaining_us = next_sync_us - now;
  return remaining_us > 0 ? (int)((remaining_us + 999) / 1000) : 1;
}

/**
 *
 */
void free_flac_data(decoderData_t *pFlacData) {
  if (pFlacData == NULL) return;

  if (pFlacData->inData) {
    free(pFlacData->inData);
    pFlacData->inData = NULL;
  }

  if (pFlacData->outData) {
    free_pcm_chunk(pFlacData->outData);
    pFlacData->outData = NULL;
  }

  free(pFlacData);
}

static bool flac_wire_anchor_push(flac_stream_state_t *stream,
                                  const tv_t *timestamp) {
  if (stream->count == FLAC_PENDING_TIMESTAMPS) return false;
  size_t tail = (stream->head + stream->count) % FLAC_PENDING_TIMESTAMPS;
  stream->items[tail] = (flac_wire_anchor_t){stream->bytes_delivered,
                                              *timestamp};
  stream->count++;
  return true;
}

static bool flac_frame_timestamp(flac_stream_state_t *stream,
                                 uint64_t frame_start_byte, uint32_t rate,
                                 tv_t *timestamp) {
  if (rate == 0) {
    atomic_fetch_add(&flac_timestamp_warnings, 1);
    return false;
  }
  while (stream->count > 0 &&
         stream->items[stream->head].byte_start <= frame_start_byte) {
    flac_wire_anchor_t *anchor = &stream->items[stream->head];
    if (stream->have_anchor) {
      int64_t expected = (int64_t)stream->anchor_time.sec * INT64_C(1000000) +
          stream->anchor_time.usec +
          (stream->frame_position - stream->anchor_frame_position) *
              INT64_C(1000000) / rate;
      int64_t actual = (int64_t)anchor->timestamp.sec * INT64_C(1000000) +
                       anchor->timestamp.usec;
      int64_t difference = actual - expected;
      if (difference < -1 || difference > 1) {
        atomic_fetch_add(&flac_timestamp_warnings, 1);
        ESP_LOGW(TAG, "FLAC timestamp discontinuity at sample %lld: %lld us",
                 (long long)stream->frame_position, (long long)difference);
      }
    }
    stream->anchor_time = anchor->timestamp;
    stream->anchor_frame_position = stream->frame_position;
    stream->have_anchor = true;
    stream->head = (stream->head + 1U) % FLAC_PENDING_TIMESTAMPS;
    stream->count--;
  }
  if (!stream->have_anchor ||
      stream->frame_position - stream->anchor_frame_position >
          INT64_MAX / INT64_C(1000000)) {
    atomic_fetch_add(&flac_timestamp_warnings, 1);
    return false;
  }
  int64_t micros = (int64_t)stream->anchor_time.sec * INT64_C(1000000) +
                   stream->anchor_time.usec +
                   (stream->frame_position - stream->anchor_frame_position) *
                       INT64_C(1000000) / rate;
  if (micros < (int64_t)INT32_MIN * INT64_C(1000000) ||
      micros > (int64_t)INT32_MAX * INT64_C(1000000) + 999999) {
    atomic_fetch_add(&flac_timestamp_warnings, 1);
    return false;
  }
  timestamp->sec = micros / INT64_C(1000000);
  timestamp->usec = micros % INT64_C(1000000);
  if (timestamp->usec < 0) { timestamp->usec += 1000000; timestamp->sec--; }
  return true;
}

static inline size_t snapcast_pcm_bytes_per_sample(i2s_data_bit_width_t bits) {
  return audio_pcm_i2s_sample_bytes(bits);
}

static inline size_t snapcast_pcm_bytes_per_frame(uint8_t channels,
                                                  i2s_data_bit_width_t bits) {
  return (size_t)channels * snapcast_pcm_bytes_per_sample(bits);
}

typedef struct {
  pcm_chunk_fragment_t *fragment;
  size_t offset;
} pcm_fragment_writer_t;

static bool pcm_fragment_writer_write(pcm_fragment_writer_t *writer,
                                      const uint8_t *data, size_t len) {
  if ((writer == NULL) || (data == NULL)) {
    return false;
  }

  while (len > 0) {
    size_t remaining = 0;
    size_t chunk = 0;

    if ((writer->fragment == NULL) || (writer->fragment->payload == NULL)) {
      return false;
    }

    if (writer->offset >= writer->fragment->size) {
      writer->fragment = writer->fragment->nextFragment;
      writer->offset = 0;
      continue;
    }

    remaining = writer->fragment->size - writer->offset;
    chunk = (len < remaining) ? len : remaining;

    memcpy(writer->fragment->payload + writer->offset, data, chunk);
    writer->offset += chunk;
    data += chunk;
    len -= chunk;
  }

  return true;
}

static bool snapcast_pack_flac_frame(uint8_t *dst, size_t dst_size,
                                     const FLAC__int32 *const buffer[],
                                     uint8_t channels,
                                     i2s_data_bit_width_t bits,
                                     size_t sample_index) {
  if (channels != 2 || buffer == NULL || buffer[0] == NULL ||
      buffer[1] == NULL) {
    return false;
  }
  return audio_pcm_pack_frame(dst, dst_size, buffer[0][sample_index],
                              buffer[1][sample_index], bits);
}

static bool snapcast_pack_pcm_frame(uint8_t *dst, size_t dst_size,
                                    const uint8_t *src, uint8_t channels,
                                    i2s_data_bit_width_t bits) {
  size_t frames = 0;
  return channels == 2 && audio_pcm_wire_sample_bytes(bits) != 0 &&
         audio_pcm_convert_wire(dst, dst_size, src,
                                2 * audio_pcm_wire_sample_bytes(bits), bits,
                                &frames) && frames == 1;
}

/**
 *
 */
static FLAC__StreamDecoderReadStatus read_callback(
    const FLAC__StreamDecoder *decoder, FLAC__byte buffer[], size_t *bytes,
    void *client_data) {
  flac_stream_state_t *stream = &flac_stream;
  (void)decoder;
  snapcastSetting_t *format = (snapcastSetting_t *)client_data;
  if (*bytes == 0 || stream->failed || decoder_stop_requested())
    return FLAC__STREAM_DECODER_READ_STATUS_ABORT;
  while (stream->input == NULL) {
    if (decoder_stop_requested()) return FLAC__STREAM_DECODER_READ_STATUS_ABORT;
    if (xQueueReceive(decoderReadQHdl, &stream->input,
                      pdMS_TO_TICKS(20)) != pdTRUE) {
#if CONFIG_RELEASE_TELEMETRY
      flac_pcm_level_tick(format->generation, false);
#endif
      continue;
    }
    stream->input_offset = 0;
    if (stream->input == NULL) return FLAC__STREAM_DECODER_READ_STATUS_END_OF_STREAM;
    if (stream->input->generation != format->generation) {
      free_flac_data(stream->input);
      stream->input = NULL;
      continue;
    }
    if (stream->input->bytes == 0 || stream->input->inData == NULL) {
      free_flac_data(stream->input);
      stream->input = NULL;
      return FLAC__STREAM_DECODER_READ_STATUS_ABORT;
    }
    if (stream->input->type == SNAPCAST_MESSAGE_WIRE_CHUNK) {
      if (!stream->have_frame_start) {
        stream->decoded_byte_position = stream->bytes_delivered;
        stream->have_frame_start = true;
      }
      if (!flac_wire_anchor_push(stream, &stream->input->timestamp)) {
        stream->failed = true;
        return FLAC__STREAM_DECODER_READ_STATUS_ABORT;
      }
    }
  }
  size_t remaining = stream->input->bytes - stream->input_offset;
  size_t take = remaining < *bytes ? remaining : *bytes;
  memcpy(buffer, stream->input->inData + stream->input_offset, take);
  stream->input_offset += take;
  stream->bytes_delivered += take;
  *bytes = take;
  if (stream->input_offset == stream->input->bytes) {
    free_flac_data(stream->input);
    stream->input = NULL;
    stream->input_offset = 0;
  }
  return FLAC__STREAM_DECODER_READ_STATUS_CONTINUE;
}

static FLAC__StreamDecoderTellStatus tell_callback(
    const FLAC__StreamDecoder *decoder, FLAC__uint64 *position,
    void *client_data) {
  (void)decoder;
  (void)client_data;
  *position = flac_stream.bytes_delivered;
  return FLAC__STREAM_DECODER_TELL_STATUS_OK;
}

/**
 *
 */
static FLAC__StreamDecoderWriteStatus write_callback(
    const FLAC__StreamDecoder *decoder, const FLAC__Frame *frame,
    const FLAC__int32 *const buffer[], void *client_data) {
  size_t i;
  decoderData_t *flacData = NULL;
  snapcastSetting_t *scSet = (snapcastSetting_t *)client_data;
  int ret = 0;
  size_t frame_bytes =
      snapcast_pcm_bytes_per_frame(frame->header.channels,
                                   frame->header.bits_per_sample);
  tv_t frame_timestamp;
  FLAC__uint64 next_byte;
  if (flac_stream.failed || decoder_stop_requested())
    return FLAC__STREAM_DECODER_WRITE_STATUS_ABORT;
  if (!FLAC__stream_decoder_get_decode_position(decoder, &next_byte)) {
    atomic_fetch_add(&flac_timestamp_warnings, 1);
    return FLAC__STREAM_DECODER_WRITE_STATUS_ABORT;
  }
  if (!flac_frame_timestamp(&flac_stream, flac_stream.decoded_byte_position,
                            scSet->sr, &frame_timestamp)) {
    return FLAC__STREAM_DECODER_WRITE_STATUS_ABORT;
  }
  if ((xEventGroupGetBits(decoderEvents) & DECODER_FORMAT_READY) == 0) {
    int64_t deadline = esp_timer_get_time() + INT64_C(2000000);
    while (!decoder_stop_requested() &&
           (xEventGroupGetBits(decoderEvents) & DECODER_FORMAT_READY) == 0 &&
           esp_timer_get_time() < deadline)
      vTaskDelay(pdMS_TO_TICKS(20));
    if (decoder_stop_requested() ||
        (xEventGroupGetBits(decoderEvents) & DECODER_FORMAT_READY) == 0)
      return FLAC__STREAM_DECODER_WRITE_STATUS_ABORT;
  }

  if (frame->header.channels != scSet->ch) {
    ESP_LOGE(TAG,
             "ERROR: frame header reports different channel count %ld than "
             "previous metadata block %d",
             frame->header.channels, scSet->ch);
    return FLAC__STREAM_DECODER_WRITE_STATUS_ABORT;
  }
  if (frame->header.bits_per_sample != scSet->bits) {
    ESP_LOGE(TAG,
             "ERROR: frame header reports different bps %ld than previous "
             "metadata block %d",
             frame->header.bits_per_sample, scSet->bits);
    return FLAC__STREAM_DECODER_WRITE_STATUS_ABORT;
  }
  if (buffer[0] == NULL) {
    ESP_LOGE(TAG, "ERROR: buffer [0] is NULL\n");
    return FLAC__STREAM_DECODER_WRITE_STATUS_ABORT;
  }
  if (buffer[1] == NULL) {
    ESP_LOGE(TAG, "ERROR: buffer [1] is NULL\n");
    return FLAC__STREAM_DECODER_WRITE_STATUS_ABORT;
  }

  flacData = (decoderData_t *)malloc(sizeof(decoderData_t));
  if (flacData == NULL) {
    return FLAC__STREAM_DECODER_WRITE_STATUS_ABORT;
  }

  memset(flacData, 0, sizeof(decoderData_t));

  flacData->bytes = frame->header.blocksize * frame_bytes;
  flacData->generation = scSet->generation;

  ret = allocate_pcm_chunk_memory(&(flacData->outData), flacData->bytes);

  if (ret == 0 && flacData->outData != NULL) {
    flacData->outData->timestamp = frame_timestamp;
    flacData->outData->generation = scSet->generation;
    pcm_chunk_fragment_t *fragment = flacData->outData->fragment;

    if (fragment->payload != NULL) {
      pcm_fragment_writer_t writer = {
          .fragment = fragment,
          .offset = 0,
      };
      uint8_t packed_frame[32];

      if (frame_bytes > sizeof(packed_frame)) {
        ESP_LOGE(TAG, "Unsupported FLAC frame size %u", (unsigned)frame_bytes);
        free_flac_data(flacData);
        return FLAC__STREAM_DECODER_WRITE_STATUS_ABORT;
      }

      for (i = 0; i < frame->header.blocksize; i++) {
        if (!snapcast_pack_flac_frame(packed_frame, sizeof(packed_frame),
                                      buffer, frame->header.channels,
                                      frame->header.bits_per_sample, i) ||
            !pcm_fragment_writer_write(&writer, packed_frame, frame_bytes)) {
          ESP_LOGE(TAG, "Failed to pack FLAC frame for %d-bit output",
                   (int)frame->header.bits_per_sample);
          free_flac_data(flacData);
          return FLAC__STREAM_DECODER_WRITE_STATUS_ABORT;
        }
      }
#if CONFIG_RELEASE_TELEMETRY
      flac_pcm_level_tick(scSet->generation, false);
      for (i = 0; i < frame->header.blocksize; ++i) {
        audio_pcm_level_add(&flac_level_window.level, buffer[0][i]);
        audio_pcm_level_add(&flac_level_window.level, buffer[1][i]);
      }
#endif
    }
  } else {
    free_flac_data(flacData);
    return FLAC__STREAM_DECODER_WRITE_STATUS_ABORT;
  }

  if (!decoder_send(decoderWriteQHdl, &flacData)) {
      free_flac_data(flacData);
      return FLAC__STREAM_DECODER_WRITE_STATUS_ABORT;
  }

  flac_stream.frame_position += frame->header.blocksize;
  flac_stream.decoded_byte_position = next_byte;

  return FLAC__STREAM_DECODER_WRITE_STATUS_CONTINUE;
}

/**
 *
 */
void metadata_callback(const FLAC__StreamDecoder *decoder,
                       const FLAC__StreamMetadata *metadata,
                       void *client_data) {
  decoderData_t *flacData;
  snapcastSetting_t *scSet = (snapcastSetting_t *)client_data;

  (void)decoder;

  if (metadata->type == FLAC__METADATA_TYPE_STREAMINFO) {
    const FLAC__StreamMetadata_StreamInfo *info = &metadata->data.stream_info;
    if (info->sample_rate == 0 || info->channels != 2 ||
        (info->bits_per_sample != 16 && info->bits_per_sample != 24 &&
         info->bits_per_sample != 32) || info->max_blocksize == 0) {
      flac_stream.failed = true;
      xEventGroupSetBits(decoderEvents, DECODER_STOP);
      return;
    }
    flacData = (decoderData_t *)malloc(sizeof(decoderData_t));
    if (flacData == NULL) {
      ESP_LOGE(TAG, "in flac meta cb, malloc failed");
      flac_stream.failed = true;
      xEventGroupSetBits(decoderEvents, DECODER_STOP);
      return;
    }

    memset(flacData, 0, sizeof(decoderData_t));

    bool format_ready = (xEventGroupGetBits(decoderEvents) &
                         DECODER_FORMAT_READY) != 0;
    bool incompatible = format_ready &&
        (scSet->sr != info->sample_rate || scSet->ch != info->channels ||
         scSet->bits != info->bits_per_sample ||
         scSet->chkInFrames != info->max_blocksize);
    if (!format_ready) {
      scSet->sr = info->sample_rate;
      scSet->ch = info->channels;
      scSet->bits = info->bits_per_sample;
      scSet->chkInFrames = info->max_blocksize;
    }
    if (incompatible) xEventGroupClearBits(decoderEvents, DECODER_FORMAT_READY);
    flacData->type = SNAPCAST_MESSAGE_CODEC_HEADER;
    flacData->generation = scSet->generation;
    flacData->sample_rate = info->sample_rate;
    flacData->channels = info->channels;
    flacData->bits = info->bits_per_sample;
    flacData->block_frames = info->max_blocksize;

    ESP_LOGI(TAG, "fLaC sampleformat: %ld:%d:%d", scSet->sr, scSet->bits,
             scSet->ch);

    if (!decoder_send(decoderWriteQHdl, &flacData)) {
        flac_stream.failed = true;
        free(flacData);
        xEventGroupSetBits(decoderEvents, DECODER_STOP);
    }
    if (incompatible) flac_stream.failed = true;
  }
}

/**
 *
 */
void error_callback(const FLAC__StreamDecoder *decoder,
                    FLAC__StreamDecoderErrorStatus status, void *client_data) {
  (void)decoder, (void)client_data;

  ESP_LOGE(TAG, "Got error callback: %s\n",
           FLAC__StreamDecoderErrorStatusString[status]);
}

static void flac_decoder_task(void *pvParameters) {
  FLAC__StreamDecoderInitStatus init_status;
  snapcastSetting_t format = *(snapcastSetting_t *)pvParameters;
  free(pvParameters);
  snapcastSetting_t *scSet = &format;
  bool should_run = true;
  memset(&flac_stream, 0, sizeof(flac_stream));

  flacDecoder = FLAC__stream_decoder_new();
  if (flacDecoder == NULL) {
    ESP_LOGE(TAG, "Failed to init flac decoder");
    should_run = false;
  }

  if (should_run) {
    init_status = FLAC__stream_decoder_init_stream(
        flacDecoder, read_callback, NULL, tell_callback, NULL, NULL, write_callback,
        metadata_callback, error_callback, scSet);
    if (init_status != FLAC__STREAM_DECODER_INIT_STATUS_OK) {
      ESP_LOGE(TAG, "ERROR: initializing decoder: %s\n",
               FLAC__StreamDecoderInitStatusString[init_status]);
      should_run = false;
    }
  }

  while (should_run && !decoder_stop_requested()) {
    FLAC__bool result = FLAC__stream_decoder_process_until_end_of_stream(flacDecoder);
    if (!result) {
      FLAC__StreamDecoderState state = FLAC__stream_decoder_get_state(flacDecoder);
      if (state == FLAC__STREAM_DECODER_END_OF_STREAM ||
          state == FLAC__STREAM_DECODER_ABORTED) {
        break;
      }
    }
    vTaskDelay(pdMS_TO_TICKS(1));
  }

  if (flacDecoder != NULL) {
    FLAC__stream_decoder_finish(flacDecoder);
    FLAC__stream_decoder_delete(flacDecoder);
    flacDecoder = NULL;
  }
  free_flac_data(flac_stream.input);
  flac_stream.input = NULL;
#if CONFIG_RELEASE_TELEMETRY
  flac_pcm_level_tick(scSet->generation, true);
#endif

  ESP_LOGI(TAG, "flac_decoder_task exiting");
  if (decoderEvents != NULL) xEventGroupSetBits(decoderEvents, DECODER_FLAC_DONE);
  vTaskDelete(NULL);
}

static void flac_handle_decoder_output(decoderData_t *pFlacData,
                                       snapcastSetting_t *scSet) {
  pcm_chunk_message_t *pcmData = NULL;

  if (pFlacData == NULL) {
    return;
  }

  if (pFlacData->generation != scSet->generation) {
    free_flac_data(pFlacData);
    return;
  }

  if (pFlacData->type == SNAPCAST_MESSAGE_CODEC_HEADER) {
    if (scSet->sr > 0 &&
        (scSet->sr != pFlacData->sample_rate ||
         scSet->ch != pFlacData->channels || scSet->bits != pFlacData->bits ||
         scSet->chkInFrames != pFlacData->block_frames)) {
      ESP_LOGE(TAG, "FLAC format changed after readiness; reconnecting");
      xEventGroupSetBits(decoderEvents, DECODER_STOP);
      free_flac_data(pFlacData);
      return;
    }
    snapcastSetting_t ready_setting;
    int64_t deadline = esp_timer_get_time() + INT64_C(2000000);
    do {
      player_get_snapcast_settings(&ready_setting);
      if (ready_setting.generation == scSet->generation &&
          ready_setting.buf_ms > 0) break;
      vTaskDelay(pdMS_TO_TICKS(20));
    } while (!decoder_stop_requested() && esp_timer_get_time() < deadline);
    if (ready_setting.generation != scSet->generation ||
        ready_setting.buf_ms == 0 || decoder_stop_requested()) {
      xEventGroupSetBits(decoderEvents, DECODER_STOP);
      free_flac_data(pFlacData);
      return;
    }
    ready_setting.codec = FLAC;
    ready_setting.sr = scSet->sr = pFlacData->sample_rate;
    ready_setting.ch = scSet->ch = pFlacData->channels;
    ready_setting.bits = scSet->bits = pFlacData->bits;
    ready_setting.chkInFrames = scSet->chkInFrames = pFlacData->block_frames;
    if (player_send_snapcast_format(&ready_setting) != pdPASS ||
        !player_wait_ready(scSet->generation, 2000)) {
      xEventGroupSetBits(decoderEvents, DECODER_STOP);
      free_flac_data(pFlacData);
      return;
    }
    if (decoder_stop_requested()) {
      free_flac_data(pFlacData);
      return;
    }
    xEventGroupSetBits(decoderEvents, DECODER_FORMAT_READY);
    free_flac_data(pFlacData);
    return;
  }

  if (pFlacData->outData == NULL) {
    free_flac_data(pFlacData);
    return;
  }

  pcmData = pFlacData->outData;
  if (decoder_stop_requested()) {
    free_flac_data(pFlacData);
    return;
  }

  if ((xEventGroupGetBits(decoderEvents) & DECODER_FORMAT_READY) == 0 ||
      pcmData->generation != scSet->generation) {
    free_flac_data(pFlacData);
    return;
  }

#if CONFIG_USE_DSP_PROCESSOR
  if (pcmData->fragment != NULL && pcmData->fragment->payload != NULL) {
    dsp_processor_worker(pcmData->fragment->payload, pcmData->fragment->size,
                         scSet->sr, scSet->bits);
  }
#endif

  if (decoder_stop_requested()) {
    free_flac_data(pFlacData);
    return;
  }
  insert_pcm_chunk(pcmData);

  if (pFlacData->inData) {
    free(pFlacData->inData);
    pFlacData->inData = NULL;
  }
  pFlacData->outData = NULL;
  free(pFlacData);
}

static void flac_drain_decoder_output(snapcastSetting_t *scSet,
                                      TickType_t wait) {
  decoderData_t *pFlacData = NULL;

  while (xQueueReceive(decoderWriteQHdl, &pFlacData, wait) == pdTRUE) {
    flac_handle_decoder_output(pFlacData, scSet);
    pFlacData = NULL;
    wait = 0;
  }
}

static bool flac_relay_send(decoderData_t **data, snapcastSetting_t *scSet) {
  int64_t deadline = esp_timer_get_time() + INT64_C(2000000);
  while (!decoder_stop_requested()) {
    if (xQueueSend(decoderReadQHdl, data, pdMS_TO_TICKS(20)) == pdTRUE)
      return true;
    flac_drain_decoder_output(scSet, 0);
    if (esp_timer_get_time() >= deadline) return false;
  }
  return false;
}

/**
 *
 */
void flac_task(void *pvParameters) {
  decoderData_t *pFlacData = NULL;
  snapcastSetting_t setting = *(snapcastSetting_t *)pvParameters;
  free(pvParameters);
  snapcastSetting_t *scSet = &setting;

  while (!decoder_stop_requested()) {
    if (xQueueReceive(decoderTaskQHdl, &pFlacData, pdMS_TO_TICKS(20)) ==
        pdTRUE) {
      if (pFlacData != NULL) {
        if (pFlacData->generation != scSet->generation) {
          free_flac_data(pFlacData);
          pFlacData = NULL;
          continue;
        }
        if (!flac_relay_send(&pFlacData, scSet)) {
          free_flac_data(pFlacData);
          pFlacData = NULL;
          if (!decoder_stop_requested()) {
            ESP_LOGE(TAG, "FLAC relay input queue stalled for 2 seconds");
            xEventGroupSetBits(decoderEvents, DECODER_STOP);
          }
          break;
        }
        pFlacData = NULL;
      }
    }

    if (!decoder_stop_requested()) flac_drain_decoder_output(scSet, 0);
  }
  if (decoderEvents != NULL) xEventGroupSetBits(decoderEvents, DECODER_RELAY_DONE);
  vTaskDelete(NULL);
}

/**
 *
 */
void opus_decoder_task(void *pvParameters) {
  tv_t currentTimestamp;
  decoderData_t *pOpusData = NULL;
  snapcastSetting_t format = *(snapcastSetting_t *)pvParameters;
  free(pvParameters);
  snapcastSetting_t *scSet = &format;

  while (!decoder_stop_requested()) {
    if (xQueueReceive(decoderTaskQHdl, &pOpusData, pdMS_TO_TICKS(20)) != pdTRUE) {
        continue;
    }

    if (decoder_stop_requested()) {
      free_flac_data(pOpusData);
      pOpusData = NULL;
      break;
    }
    if (pOpusData != NULL && pOpusData->generation != scSet->generation) {
      free_flac_data(pOpusData);
      pOpusData = NULL;
      continue;
    }

    if (pOpusData) {
      currentTimestamp = pOpusData->timestamp;

      if (pOpusData->inData) {
        int frame_size;
        int frame_capacity = opus_packet_get_nb_samples(
            pOpusData->inData, pOpusData->bytes, scSet->sr);
        opus_int16 *audio = NULL;
        size_t frame_bytes = 2 * audio_pcm_i2s_sample_bytes(16);
        size_t bytes;

        if (scSet->ch != 2 || scSet->bits != 16 || scSet->sr <= 0 ||
            frame_capacity <= 0 ||
            frame_capacity > (scSet->sr / 1000) * 120 ||
            (size_t)frame_capacity > SIZE_MAX / (2 * sizeof(opus_int16))) {
          ESP_LOGE(TAG, "Invalid Opus packet duration or format");
          free(pOpusData->inData);
          free(pOpusData);
          continue;
        }
        bytes = (size_t)frame_capacity * 2 * sizeof(opus_int16);

        int retry_count = 0;
        while ((audio = (opus_int16 *)malloc(bytes)) == NULL && retry_count < 10) {
          if (decoder_stop_requested()) break;
          ESP_LOGE(TAG, "couldn't get memory for audio, retry %d", retry_count);
          vTaskDelay(pdMS_TO_TICKS(1));
          retry_count++;
        }

        if (audio == NULL) {
            ESP_LOGE(TAG, "Failed to allocate memory for audio after %d retries", retry_count);
            free(pOpusData->inData);
            free(pOpusData);
            pOpusData = NULL;
            player_mute_output();
            xEventGroupSetBits(decoderEvents, DECODER_STOP);
            break;
        }

        frame_size =
            opus_decode(opusDecoder, pOpusData->inData, pOpusData->bytes,
                        audio, frame_capacity, 0);

        free(pOpusData->inData);
        pOpusData->inData = NULL;

        if (frame_size <= 0 || frame_size > frame_capacity) {
          ESP_LOGE(TAG, "Decode error : %d \n", frame_size);
          free(audio);
          free(pOpusData);
          continue;
        }

        if (scSet->chkInFrames == 0) scSet->chkInFrames = frame_size;
        pcm_chunk_message_t *pcmData = NULL;
        bytes = (size_t)frame_size * frame_bytes;
        if (allocate_pcm_chunk_memory(&pcmData, bytes) < 0) {
          ESP_LOGE(TAG, "Failed to allocate PCM chunk memory");
          free(audio);
          free(pOpusData);
          pOpusData = NULL;
          player_mute_output();
          xEventGroupSetBits(decoderEvents, DECODER_STOP);
          break;
        }
        pcmData->timestamp = currentTimestamp;
        pcmData->generation = scSet->generation;
        pcm_fragment_writer_t writer = {.fragment = pcmData->fragment, .offset = 0};
        bool packed = true;
        for (int i = 0; pcmData->fragment->payload && i < frame_size; ++i) {
          uint8_t frame[4];
          if (!audio_pcm_pack_frame(frame, sizeof frame, audio[2 * i],
                                    audio[2 * i + 1], 16) ||
              !pcm_fragment_writer_write(&writer, frame, sizeof frame)) {
            packed = false;
            break;
          }
        }
        free(audio);
        snapcastSetting_t output_setting;
        int64_t settings_deadline = esp_timer_get_time() + INT64_C(2000000);
        do {
          player_get_snapcast_settings(&output_setting);
          if (output_setting.generation == scSet->generation &&
              output_setting.buf_ms > 0) break;
          vTaskDelay(pdMS_TO_TICKS(20));
        } while (!decoder_stop_requested() &&
                 esp_timer_get_time() < settings_deadline);
        if (output_setting.generation == scSet->generation) {
          output_setting.codec = OPUS;
          output_setting.sr = scSet->sr;
          output_setting.ch = scSet->ch;
          output_setting.bits = scSet->bits;
          output_setting.chkInFrames = scSet->chkInFrames;
        }
        if (decoder_stop_requested() || !packed ||
            output_setting.generation != scSet->generation ||
            output_setting.buf_ms == 0 ||
            player_send_snapcast_format(&output_setting) != pdPASS ||
            !player_wait_ready(scSet->generation, 2000)) {
          ESP_LOGE(TAG, "Failed to queue Opus PCM");
          free_pcm_chunk(pcmData);
          free(pOpusData);
          pOpusData = NULL;
          player_mute_output();
          xEventGroupSetBits(decoderEvents, DECODER_STOP);
          break;
        }

#if CONFIG_USE_DSP_PROCESSOR
          if (pcmData->fragment && pcmData->fragment->payload) {
            dsp_processor_worker(pcmData->fragment->payload,
                                 pcmData->fragment->size, scSet->sr,
                                 scSet->bits);
          }
#endif

        if (decoder_stop_requested()) {
          free_pcm_chunk(pcmData);
          free(pOpusData);
          pOpusData = NULL;
          break;
        }
        insert_pcm_chunk(pcmData);
      }

      free(pOpusData);
      pOpusData = NULL;
    }
  }
  if (decoderEvents != NULL) xEventGroupSetBits(decoderEvents, DECODER_OPUS_DONE);
  vTaskDelete(NULL);
}

/**
 *
 */
esp_err_t audio_set_mute(bool mute) {
  if (!board_handle || !board_handle->audio_hal) {
    ESP_LOGW(TAG, "audio board not initialized yet");

    return ESP_ERR_INVALID_STATE;
  } else {
    return audio_hal_set_mute(board_handle->audio_hal, mute);
  }
}

/**
 *
 */
static uint32_t snapcast_shift_byte(char value, unsigned shift) {
  return (uint32_t)(uint8_t)value << shift;
}

static bool snapcast_timestamp_valid(const tv_t *timestamp) {
  return timestamp && timestamp->usec >= 0 && timestamp->usec < 1000000;
}

static bool codec_header_name_valid(size_t enclosure, uint32_t name_length) {
  return enclosure >= 8 && (name_length == 3 || name_length == 4) &&
         name_length <= enclosure - 8;
}

static bool nested_payload_valid(size_t enclosure, size_t prefix,
                                 uint32_t payload_length, size_t limit) {
  return prefix <= enclosure && payload_length > 0 &&
         payload_length <= limit && payload_length == enclosure - prefix;
}

static bool settings_payload_valid(size_t enclosure, uint32_t payload_length) {
  return nested_payload_valid(enclosure, 4, payload_length, 1024);
}

static bool codec_format_valid(codec_type_t codec, const uint8_t *data,
                               size_t size) {
  if (!data) return false;
  if (codec == FLAC) {
    if (size < 42 || memcmp(data, "fLaC", 4) != 0 ||
        (data[4] & 0x7f) != 0 || data[5] != 0 || data[6] != 0 ||
        data[7] != 34) return false;
    uint32_t format = (uint32_t)data[18] << 24 |
                      (uint32_t)data[19] << 16 |
                      (uint32_t)data[20] << 8 | data[21];
    uint32_t rate = format >> 12;
    uint32_t channels = ((format >> 9) & 7) + 1;
    uint32_t bits = ((format >> 4) & 31) + 1;
    uint16_t min_block = (uint16_t)data[8] << 8 | data[9];
    uint16_t max_block = (uint16_t)data[10] << 8 | data[11];
    if (min_block < 16 || max_block < 16 || max_block < min_block ||
        channels != 2 ||
        (rate != 44100 && rate != 48000 && rate != 88200 &&
         rate != 96000 && rate != 176400 && rate != 192000) ||
        (bits != 16 && bits != 24 && bits != 32)) return false;
    size_t pos = 4;
    bool last = false;
    while (!last) {
      if (size - pos < 4) return false;
      last = (data[pos] & 0x80) != 0;
      if ((data[pos] & 0x7f) == 127 ||
          (pos != 4 && (data[pos] & 0x7f) == 0)) return false;
      size_t length = (size_t)data[pos + 1] << 16 |
                      (size_t)data[pos + 2] << 8 | data[pos + 3];
      pos += 4;
      if (length > size - pos) return false;
      pos += length;
    }
    return pos == size;
  }
  uint32_t rate;
  uint16_t bits, channels;
  if (codec == OPUS) {
    if (size < 12) return false;
    memcpy(&rate, data + 4, sizeof(rate));
    memcpy(&bits, data + 8, sizeof(bits));
    memcpy(&channels, data + 10, sizeof(channels));
    return (rate == 8000 || rate == 12000 || rate == 16000 ||
            rate == 24000 || rate == 48000) &&
           bits == 16 && channels == 2;
  }
  if (codec == PCM) {
    if (size < 36) return false;
    memcpy(&channels, data + 22, sizeof(channels));
    memcpy(&rate, data + 24, sizeof(rate));
    memcpy(&bits, data + 34, sizeof(bits));
    return (channels == 1 || channels == 2) &&
           rate >= 8000 && rate <= 192000 &&
           (bits == 16 || bits == 24 || bits == 32);
  }
  return false;
}

static bool snapcast_message_size_valid(uint16_t type, size_t size) {
  if (size == 0 || size > 64 * 1024 + 12) return false;
  switch (type) {
    case SNAPCAST_MESSAGE_CODEC_HEADER: return size >= 12;
    case SNAPCAST_MESSAGE_WIRE_CHUNK: return size >= 13;
    case SNAPCAST_MESSAGE_SERVER_SETTINGS: return size >= 5;
    case SNAPCAST_MESSAGE_TIME: return size == 8;
    default: return true;
  }
}

static void snapcast_local_failure(void) {
  if (atomic_load(&snapcast_startup) == SNAPCAST_STARTED) esp_restart();
  atomic_store(&snapcast_startup, SNAPCAST_START_FAILED);
  vTaskDelete(NULL);
}

static void http_get_task(void *pvParameters) {
  char *start;
  base_message_t base_message_rx;
  hello_message_t hello_message;
  wire_chunk_message_t wire_chnk = {{0, 0}, 0, NULL};
  char *hello_message_serialized = NULL;
  char base_message_serialized[BASE_MESSAGE_SIZE];
  int result;
  int64_t now, trx, tdif, ttx;
  time_message_t time_message_rx = {{0, 0}};
  int64_t tmpDiffToServer;
  server_settings_message_t server_settings_message;
  bool received_header = false;
#if SNAPCAST_SERVER_USE_MDNS
  esp_err_t err = 0;
  mdns_result_t *r;
#endif
  codec_type_t codec = NONE;
  snapcastSetting_t scSet;
  uint32_t stream_generation = 0;
  decoderData_t *pDecData = NULL;
  pcm_chunk_message_t *pcmData = NULL;
  uint8_t *opusData = NULL;
  ip_addr_t remote_ip;
  uint16_t remotePort = 0;
  int rc1 = ERR_OK, rc2 = ERR_OK;
  struct netbuf *firstNetBuf = NULL;
  uint16_t len;
#if !CONFIG_SNAPCLIENT_USE_SPI_ETHERNET
  uint32_t wifi_epoch_at_connect = 0;
#endif

  uint32_t connect_attempts = 0;

  // Initialize health monitor
  health_monitor_init();
  memset(&scSet, 0, sizeof(scSet));

  while (1) {
    network_telemetry_poll();
    received_header = false;

    // Update health monitor - not connected
    health_monitor_update(false, &scSet);

    int64_t lastTimeSync = 0;
    int64_t next_sync_us = 0;
    int64_t sync_interval_us = FAST_SYNC_LATENCY_BUF;
    uint16_t sync_id = 0;
    uint32_t retry_ms = 0;
    char *p_tmp = NULL;

    // Clean up decoder resources before reconnecting
    if (decoderEvents != NULL) xEventGroupSetBits(decoderEvents, DECODER_STOP);
    if (!player_stop(2000)) {
      ESP_LOGE(TAG, "Player stop timed out; retaining owned resources");
      snapcast_local_failure();
      return;
    }
    cleanup_decoder_resources();
    if (reset_latency_buffer() < 0) {
      snapcast_local_failure();
      return;
    }
    scSet = (snapcastSetting_t){.generation = ++stream_generation, .muted = true};
    codec = NONE;
    if (!player_resume(scSet.generation)) {
      ESP_LOGE(TAG, "Player resume failed after decoder cleanup");
      snapcast_local_failure();
      return;
    }
    atomic_store(&snapcast_startup, SNAPCAST_STARTED);

#if CONFIG_SNAPCLIENT_USE_SPI_ETHERNET
    if (!eth_has_ip()) {
      network_telemetry_poll();
      vTaskDelay(pdMS_TO_TICKS(1000));
      continue;
    }
    uint32_t eth_epoch_at_connect = eth_connection_epoch();
#endif

#if !CONFIG_SNAPCLIENT_USE_SPI_ETHERNET
    esp_err_t wifi_status = wifi_wait_for_connection(pdMS_TO_TICKS(15000));
    if (wifi_status != ESP_OK) {
      network_telemetry_poll();
      ESP_LOGW(TAG, "WiFi not ready for SnapServer reconnect (err=%d)",
               wifi_status);
      if (wifi_status == ESP_FAIL) {
        esp_err_t reconnect_err = wifi_reconnect();
        if (reconnect_err != ESP_OK) {
          ESP_LOGW(TAG, "Failed to request WiFi reconnect (err=%d)",
                   reconnect_err);
        }
      }
      set_led_mode(LED_MODE_SLOW_FLASH);
      vTaskDelay(pdMS_TO_TICKS(1000));
      continue;
    }
    wifi_epoch_at_connect = wifi_connection_epoch();
#endif

#if SNAPCAST_SERVER_USE_MDNS
    net_mdns_register(SNAPCAST_CLIENT_NAME);
    vTaskDelay(pdMS_TO_TICKS(500));

    // Find snapcast server
    // Connect to first snapcast server found
    r = NULL;
    ESP_LOGI(TAG, "Lookup snapcast service on network");
    err = mdns_query_ptr("_snapcast", "_tcp", 2000, 20, &r);
    if (err) {
      ESP_LOGE(TAG, "Query Failed: %s", esp_err_to_name(err));
      if (err == ESP_ERR_INVALID_STATE) net_mdns_register(SNAPCAST_CLIENT_NAME);
    }
    if (!r) ESP_LOGW(TAG, "No results found!");

    if (r && r->addr) {
      mdns_ip_addr_t *a = r->addr;
      ip_addr_copy(remote_ip, (a->addr));
      remote_ip.type = a->addr.type;
      remotePort = r->port;
      ESP_LOGI(TAG, "Found %s:%d", ipaddr_ntoa(&remote_ip), remotePort);

      mdns_query_results_free(r);
    } else {
      if (r) {
        mdns_query_results_free(r);
      }

      ESP_LOGW(TAG, "mDNS discovery failed, trying configured fallback");
      if (!resolve_snapserver_fallback(&remote_ip, &remotePort)) {
        continue;
      }
    }
#else
    // configure a failsafe snapserver according to CONFIG values
    if (!resolve_snapserver_fallback(&remote_ip, &remotePort)) {
      vTaskDelay(pdMS_TO_TICKS(1000));
      continue;
    }
#endif

    struct netconn *lwipNetconn = netconn_new(NETCONN_TCP);
    if (lwipNetconn == NULL) {
      ESP_LOGE(TAG, "can't create netconn");
      set_led_mode(LED_MODE_SLOW_FLASH);
      vTaskDelay(pdMS_TO_TICKS(1000));
      continue;
    }
    netconn_set_sendtimeout(lwipNetconn, 1000);

    rc2 = netconn_connect(lwipNetconn, &remote_ip, remotePort);
    if (
#if CONFIG_SNAPCLIENT_USE_SPI_ETHERNET
        eth_connection_changed(eth_epoch_at_connect)
#else
        wifi_connection_changed(wifi_epoch_at_connect)
#endif
    ) {
      network_telemetry_poll();
#if CONFIG_SNAPCLIENT_USE_SPI_ETHERNET
      telemetry_event(TELEMETRY_RECONNECT_ETH_CHANGE, 0);
#else
      telemetry_event(TELEMETRY_RECONNECT_WIFI_CHANGE, 0);
#endif
      goto session_done;
    }
    if (rc2 != ERR_OK) {
      ESP_LOGE(TAG, "can't connect to remote %s:%d, err %d",
               ipaddr_ntoa(&remote_ip), remotePort, rc2);
      if (connect_attempts < UINT32_MAX) connect_attempts++;
      retry_ms = 2000;
      set_led_mode(LED_MODE_SLOW_FLASH); // Start slow flashing on connection failure
      ESP_LOGW(TAG, "Connect attempt failed (%lu consecutive), retrying in %lu ms",
               (unsigned long)connect_attempts, (unsigned long)retry_ms);
      telemetry_event(TELEMETRY_CONNECT_FAILED, connect_attempts);
#if !CONFIG_SNAPCLIENT_USE_SPI_ETHERNET
      if (!wifi_is_connected()) {
        esp_err_t reconnect_err = wifi_reconnect();
        if (reconnect_err != ESP_OK) {
          ESP_LOGW(TAG, "Failed to request WiFi reconnect (err=%d)",
                   reconnect_err);
        }
      }
#endif
      goto session_done;
    }
    char mac_address[18];
    uint8_t base_mac[6];
    // Get MAC address for WiFi station
#if CONFIG_SNAPCLIENT_USE_SPI_ETHERNET
    esp_read_mac(base_mac, ESP_MAC_ETH);
#else
    esp_read_mac(base_mac, ESP_MAC_WIFI_STA);
#endif
    sprintf(mac_address, "%02X:%02X:%02X:%02X:%02X:%02X", base_mac[0],
            base_mac[1], base_mac[2], base_mac[3], base_mac[4], base_mac[5]);

    now = esp_timer_get_time();

    // init base message
    base_message_rx.type = SNAPCAST_MESSAGE_HELLO;
    base_message_rx.id = 0x0000;
    base_message_rx.refersTo = 0x0000;
    base_message_rx.sent.sec = now / 1000000;
    base_message_rx.sent.usec = now % 1000000;
    base_message_rx.received.sec = 0;
    base_message_rx.received.usec = 0;
    base_message_rx.size = 0x00000000;

    // init hello message
    hello_message.mac = mac_address;
    hello_message.hostname = SNAPCAST_CLIENT_NAME;
    hello_message.version = (char *)VERSION_STRING;
    hello_message.client_name = "libsnapcast";
    hello_message.os = "esp32";
    hello_message.arch = "xtensa";
    hello_message.instance = 1;
    hello_message.id = mac_address;
    hello_message.protocol_version = 2;

    retry_ms = 1000;
    size_t hello_size = 0;
    hello_message_serialized = hello_message_serialize(&hello_message, &hello_size);
    if (!hello_message_serialized) {
      ESP_LOGE(TAG, "Failed to serialize hello message");
      goto session_done;
    }
    base_message_rx.size = hello_size;
    result = base_message_serialize(&base_message_rx, base_message_serialized,
                                    BASE_MESSAGE_SIZE);
    if (result != 0) goto session_done;

    rc1 = send_packet(lwipNetconn, base_message_serialized, BASE_MESSAGE_SIZE);
    if (rc1 == ERR_OK) {
      rc1 = send_packet(lwipNetconn, hello_message_serialized, hello_size);
    }
    if (rc1 != ERR_OK) {
      ESP_LOGW(TAG, "Failed to send Snapcast hello: %s", lwip_err_to_str(rc1));
      goto session_done;
    }

    free(hello_message_serialized);
    hello_message_serialized = NULL;
    retry_ms = 0;
    connect_attempts = 0;
    set_led_mode(LED_MODE_NORMAL);
    telemetry_netconn_connected();
    player_set_connected(true);
    health_monitor_update(true, &scSet);

    size_t currentPos = 0;
    size_t typedMsgCurrentPos = 0;
    uint32_t typedMsgLen = 0;
    uint32_t codecNameLen = 0;
    uint32_t offset = 0;
    uint32_t payloadOffset = 0;
    uint8_t pcmFrameBuffer[32] = {0};
    size_t pcmFrameBufferFill = 0;
    pcm_fragment_writer_t pcmWriter = {0};

#define BASE_MESSAGE_STATE 0
#define TYPED_MESSAGE_STATE 1

    // 0 ... base message, 1 ... typed message
    uint32_t state = BASE_MESSAGE_STATE;
    uint32_t internalState = 0;

    firstNetBuf = NULL;
    int64_t recv_return_us = 0;

#define TEST_DECODER_TASK 1

    while (1) {
      if (recv_return_us != 0) {
        // Parse, dispatch, and cleanup time before the next receive loop.
        int64_t gap_ms = (esp_timer_get_time() - recv_return_us) / 1000;
        telemetry_netconn_loop_gap(gap_ms > UINT32_MAX ? UINT32_MAX : (uint32_t)gap_ms);
        recv_return_us = 0;
      }
      network_telemetry_poll();
      if (decoder_stop_requested()) {
        telemetry_event(TELEMETRY_RECONNECT_DECODER_STOP, 0);
        ESP_LOGW(TAG, "Decoder requested reconnect");
        break;
      }
      if (
#if CONFIG_SNAPCLIENT_USE_SPI_ETHERNET
          eth_connection_changed(eth_epoch_at_connect)
#else
          wifi_connection_changed(wifi_epoch_at_connect)
#endif
      ) {
        ESP_LOGW(TAG, "Network link or IP changed, reconnecting SnapServer socket");
        network_telemetry_poll();
#if CONFIG_SNAPCLIENT_USE_SPI_ETHERNET
        telemetry_event(TELEMETRY_RECONNECT_ETH_CHANGE, 0);
#else
        telemetry_event(TELEMETRY_RECONNECT_WIFI_CHANGE, 0);
#endif
        break;
      }
      // Update health monitor - connected
      if (health_monitor_update(true, &scSet)) {
        break;
      }

      // Player stuck discarding hopelessly late chunks: the backlog lives in
      // TCP/server buffers, so only a fresh connection gets us back to live.
      if (player_playback_is_stalled()) {
        telemetry_netconn_stall();
        telemetry_event(TELEMETRY_RECONNECT_PLAYER_STALL, 0);
        ESP_LOGW(TAG,
                 "playback stuck behind live stream, restarting SnapServer "
                 "connection");
        break;
      }

      // Receive until the next clock probe is due. Socket I/O stays on this task.
      int64_t sync_now = esp_timer_get_time();
      if (received_header && sync_now >= next_sync_us) {
        if (send_time_sync(lwipNetconn, sync_id++, sync_now) != ERR_OK) break;
        next_sync_us = sync_now + sync_interval_us;
        sync_now = esp_timer_get_time();
      }
      netconn_set_recvtimeout(lwipNetconn,
                              receive_timeout_ms(received_header, next_sync_us, sync_now));
      rc2 = netconn_recv(lwipNetconn, &firstNetBuf);
      if (
#if CONFIG_SNAPCLIENT_USE_SPI_ETHERNET
          eth_connection_changed(eth_epoch_at_connect)
#else
          wifi_connection_changed(wifi_epoch_at_connect)
#endif
      ) {
        network_telemetry_poll();
#if CONFIG_SNAPCLIENT_USE_SPI_ETHERNET
        telemetry_event(TELEMETRY_RECONNECT_ETH_CHANGE, 0);
#else
        telemetry_event(TELEMETRY_RECONNECT_WIFI_CHANGE, 0);
#endif
        break;
      }
      if (rc2 != ERR_OK) {
        if (rc2 == ERR_TIMEOUT) {
          ESP_LOGD(TAG, "netconn_recv timeout, continuing");
          continue;
        }
        if (rc2 == ERR_CONN || rc2 == ERR_CLSD || rc2 == ERR_RST ||
            rc2 == ERR_ABRT || rc2 == ERR_IF) {
          telemetry_event(TELEMETRY_RECONNECT_PEER_CLOSE, 0);
          ESP_LOGW(TAG, "Connection closed or reset, reconnecting...");
          break;
        }

        if (firstNetBuf != NULL) {
          netbuf_delete(firstNetBuf);
          firstNetBuf = NULL;
        }

        vTaskDelay(pdMS_TO_TICKS(100));
        continue;
      }

      size_t received = netbuf_len(firstNetBuf);
      recv_return_us = esp_timer_get_time();
      telemetry_netconn_recv(received);
      health_monitor_bytes_received(received);

      // now parse the data
      netbuf_first(firstNetBuf);
      do {
        currentPos = 0;

        rc1 = netbuf_data(firstNetBuf, (void **)&start, &len);
        if (rc1 == ERR_OK) {
        } else {
          ESP_LOGE(TAG, "netconn rx, couldn't get data");
          break;
        }

        while (len > 0) {
          rc1 = ERR_OK;

          switch (state) {
            // decode base message
            case BASE_MESSAGE_STATE: {
              switch (internalState) {
                case 0:
                  base_message_rx.type = *start & 0xFF;
                  internalState++;
                  break;

                case 1:
                  base_message_rx.type |= snapcast_shift_byte(*start, 8);
                  internalState++;
                  break;

                case 2:
                  base_message_rx.id = *start & 0xFF;
                  internalState++;
                  break;

                case 3:
                  base_message_rx.id |= snapcast_shift_byte(*start, 8);
                  internalState++;
                  break;

                case 4:
                  base_message_rx.refersTo = *start & 0xFF;
                  internalState++;
                  break;

                case 5:
                  base_message_rx.refersTo |= snapcast_shift_byte(*start, 8);
                  internalState++;
                  break;

                case 6:
                  base_message_rx.sent.sec = *start & 0xFF;
                  internalState++;
                  break;

                case 7:
                  base_message_rx.sent.sec |= snapcast_shift_byte(*start, 8);
                  internalState++;
                  break;

                case 8:
                  base_message_rx.sent.sec |= snapcast_shift_byte(*start, 16);
                  internalState++;
                  break;

                case 9:
                  base_message_rx.sent.sec |= snapcast_shift_byte(*start, 24);
                  internalState++;
                  break;

                case 10:
                  base_message_rx.sent.usec = *start & 0xFF;
                  internalState++;
                  break;

                case 11:
                  base_message_rx.sent.usec |= snapcast_shift_byte(*start, 8);
                  internalState++;
                  break;

                case 12:
                  base_message_rx.sent.usec |= snapcast_shift_byte(*start, 16);
                  internalState++;
                  break;

                case 13:
                  base_message_rx.sent.usec |= snapcast_shift_byte(*start, 24);
                  internalState++;
                  break;

                case 14:
                  base_message_rx.received.sec = *start & 0xFF;
                  internalState++;
                  break;

                case 15:
                  base_message_rx.received.sec |= snapcast_shift_byte(*start, 8);
                  internalState++;
                  break;

                case 16:
                  base_message_rx.received.sec |= snapcast_shift_byte(*start, 16);
                  internalState++;
                  break;

                case 17:
                  base_message_rx.received.sec |= snapcast_shift_byte(*start, 24);
                  internalState++;
                  break;

                case 18:
                  base_message_rx.received.usec = *start & 0xFF;
                  internalState++;
                  break;

                case 19:
                  base_message_rx.received.usec |= snapcast_shift_byte(*start, 8);
                  internalState++;
                  break;

                case 20:
                  base_message_rx.received.usec |= snapcast_shift_byte(*start, 16);
                  internalState++;
                  break;

                case 21:
                  base_message_rx.received.usec |= snapcast_shift_byte(*start, 24);
                  internalState++;
                  break;

                case 22:
                  base_message_rx.size = *start & 0xFF;
                  internalState++;
                  break;

                case 23:
                  base_message_rx.size |= snapcast_shift_byte(*start, 8);
                  internalState++;
                  break;

                case 24:
                  base_message_rx.size |= snapcast_shift_byte(*start, 16);
                  internalState++;
                  break;

                case 25:
                  base_message_rx.size |= snapcast_shift_byte(*start, 24);
                  if (!snapcast_timestamp_valid(&base_message_rx.sent) ||
                      !snapcast_message_size_valid(base_message_rx.type,
                                                   base_message_rx.size)) {
                    rc1 = ERR_VAL;
                    break;
                  }
                  internalState = 0;

                  now = esp_timer_get_time();

                  base_message_rx.received.sec = now / 1000000;
                  base_message_rx.received.usec =
                      now % 1000000;

                  typedMsgCurrentPos = 0;

                  state = TYPED_MESSAGE_STATE;
                  break;
              }

              currentPos++;
              len--;
              start++;

              break;
            }

            // decode typed message
            case TYPED_MESSAGE_STATE: {
              switch (base_message_rx.type) {
                case SNAPCAST_MESSAGE_WIRE_CHUNK: {
                  switch (internalState) {
                    case 0: {
                      wire_chnk.timestamp.sec = *start & 0xFF;

                      typedMsgCurrentPos++;
                      start++;
                      currentPos++;
                      len--;

                      internalState++;

                      break;
                    }

                    case 1: {
                      wire_chnk.timestamp.sec |= snapcast_shift_byte(*start, 8);

                      typedMsgCurrentPos++;
                      start++;
                      currentPos++;
                      len--;

                      internalState++;

                      break;
                    }

                    case 2: {
                      wire_chnk.timestamp.sec |= snapcast_shift_byte(*start, 16);

                      typedMsgCurrentPos++;
                      start++;
                      currentPos++;
                      len--;

                      internalState++;

                      break;
                    }

                    case 3: {
                      wire_chnk.timestamp.sec |= snapcast_shift_byte(*start, 24);

                      typedMsgCurrentPos++;
                      start++;
                      currentPos++;
                      len--;

                      internalState++;

                      break;
                    }

                    case 4: {
                      wire_chnk.timestamp.usec = snapcast_shift_byte(*start, 0);

                      typedMsgCurrentPos++;
                      start++;
                      currentPos++;
                      len--;

                      internalState++;

                      break;
                    }

                    case 5: {
                      wire_chnk.timestamp.usec |= snapcast_shift_byte(*start, 8);

                      typedMsgCurrentPos++;
                      start++;
                      currentPos++;
                      len--;

                      internalState++;

                      break;
                    }

                    case 6: {
                      wire_chnk.timestamp.usec |= snapcast_shift_byte(*start, 16);

                      typedMsgCurrentPos++;
                      start++;
                      currentPos++;
                      len--;

                      internalState++;

                      break;
                    }

                    case 7: {
                      wire_chnk.timestamp.usec |= snapcast_shift_byte(*start, 24);

                      typedMsgCurrentPos++;
                      start++;
                      currentPos++;
                      len--;

                      internalState++;

                      break;
                    }

                    case 8: {
                      wire_chnk.size = *start & 0xFF;

                      typedMsgCurrentPos++;
                      start++;
                      currentPos++;
                      len--;

                      internalState++;

                      break;
                    }

                    case 9: {
                      wire_chnk.size |= snapcast_shift_byte(*start, 8);

                      typedMsgCurrentPos++;
                      start++;
                      currentPos++;
                      len--;

                      internalState++;

                      break;
                    }

                    case 10: {
                      wire_chnk.size |= snapcast_shift_byte(*start, 16);

                      typedMsgCurrentPos++;
                      start++;
                      currentPos++;
                      len--;

                      internalState++;

                      break;
                    }

                    case 11: {
                      wire_chnk.size |= snapcast_shift_byte(*start, 24);

                      if (!snapcast_timestamp_valid(&wire_chnk.timestamp) ||
                          !nested_payload_valid(base_message_rx.size, 12,
                                                wire_chnk.size, 64 * 1024)) {
                        rc1 = ERR_VAL;
                        break;
                      }

                      typedMsgCurrentPos++;
                      start++;
                      currentPos++;
                      len--;

                      internalState++;

                      break;
                    }

                    case 12: {
                      size_t tmp_size;

                      if ((base_message_rx.size - typedMsgCurrentPos) <= len) {
                        tmp_size = base_message_rx.size - typedMsgCurrentPos;
                      } else {
                        tmp_size = len;
                      }

                      if (received_header == true) {
                        switch (codec) {
                          case OPUS: {
                            if (opusData == NULL) {
                              int retry_count = 0;
                              while ((opusData = (uint8_t *)malloc(
                                          wire_chnk.size)) == NULL && retry_count < 10) {
                                ESP_LOGE(TAG, "couldn't memory for opusData, retry %d", retry_count);
                                vTaskDelay(pdMS_TO_TICKS(1));
                                retry_count++;
                              }

                              if (opusData == NULL) {
                                  ESP_LOGE(TAG, "Failed to allocate opusData after %d retries", retry_count);
                                  rc1 = ERR_MEM;
                                  goto parse_error;
                              }

                              payloadOffset = 0;
                            }

                            memcpy(&opusData[payloadOffset], start, tmp_size);
                            payloadOffset += tmp_size;

                            if (payloadOffset >= wire_chnk.size) {
                              pDecData = NULL;
                              int retry_count = 0;
                              while (!pDecData && retry_count < 10) {
                                pDecData = (decoderData_t *)malloc(
                                    sizeof(decoderData_t));
                                if (!pDecData) {
                                  vTaskDelay(pdMS_TO_TICKS(1));
                                  retry_count++;
                                }
                              }

                              if (!pDecData) {
                                  ESP_LOGE(TAG, "Failed to allocate pDecData after %d retries", retry_count);
                                  rc1 = ERR_MEM;
                                  goto parse_error;
                              }

                              pDecData->timestamp = wire_chnk.timestamp;
                              pDecData->inData = opusData;
                              pDecData->bytes = wire_chnk.size;
                              pDecData->outData = NULL;
                              pDecData->type = SNAPCAST_MESSAGE_WIRE_CHUNK;
                              pDecData->generation = scSet.generation;

                              if (!decoder_send(decoderTaskQHdl, &pDecData)) {
                                  free(opusData);
                                  free(pDecData);
                                  opusData = NULL;
                                  pDecData = NULL;
                                  rc1 = ERR_MEM;
                                  goto parse_error;
                              }

                              opusData = NULL;
                              pDecData = NULL;
                            }

                            break;
                          }

                          case FLAC: {
#if TEST_DECODER_TASK
                            if (pDecData == NULL) {
                              pDecData = calloc(1, sizeof(*pDecData));
                              if (pDecData != NULL) {
                                pDecData->inData = malloc(wire_chnk.size);
                                pDecData->bytes = wire_chnk.size;
                                pDecData->timestamp = wire_chnk.timestamp;
                                pDecData->type = SNAPCAST_MESSAGE_WIRE_CHUNK;
                                pDecData->generation = scSet.generation;
                              }
                              if (pDecData == NULL || pDecData->inData == NULL) {
                                rc1 = ERR_MEM;
                                goto parse_error;
                              }
                            }
                            memcpy(pDecData->inData + typedMsgCurrentPos - 12,
                                   start, tmp_size);
                            if (typedMsgCurrentPos + tmp_size == base_message_rx.size) {
                              if (!decoder_send(decoderTaskQHdl, &pDecData)) {
                                rc1 = ERR_MEM;
                                goto parse_error;
                              }
                              pDecData = NULL;
                            }
#endif
                            break;
                          }

                          case PCM: {
                            size_t _tmp = tmp_size;
                            size_t frame_bytes =
                                (size_t)scSet.ch *
                                audio_pcm_wire_sample_bytes(scSet.bits);
                            size_t output_frame_bytes =
                                snapcast_pcm_bytes_per_frame(scSet.ch,
                                                             scSet.bits);

                            offset = 0;

                            if (scSet.ch != 2 || frame_bytes == 0 ||
                                output_frame_bytes == 0 ||
                                frame_bytes > sizeof(pcmFrameBuffer) ||
                                wire_chnk.size == 0 ||
                                wire_chnk.size % frame_bytes != 0) {
                              ESP_LOGE(TAG,
                                       "Unsupported PCM frame size %u for %u-bit/%u-ch stream",
                                       (unsigned)frame_bytes,
                                       (unsigned)scSet.bits,
                                       (unsigned)scSet.ch);
                              rc1 = ERR_VAL;
                              goto parse_error;
                            }

                            if (pcmData == NULL) {
                              if (allocate_pcm_chunk_memory(
                                      &pcmData,
                                      wire_chnk.size / frame_bytes *
                                          output_frame_bytes) < 0) {
                                ESP_LOGE(TAG, "Failed to allocate PCM chunk memory");
                                rc1 = ERR_MEM;
                                goto parse_error;
                              }

                              pcmData->generation = scSet.generation;

                              payloadOffset = 0;
                              pcmFrameBufferFill = 0;
                              pcmWriter.fragment = pcmData->fragment;
                              pcmWriter.offset = 0;
                            }

                            while (_tmp--) {
                              pcmFrameBuffer[pcmFrameBufferFill++] =
                                  start[offset++];

                              if (pcmFrameBufferFill == frame_bytes) {
                                uint8_t packed_frame[32];

                                if (pcmData->fragment->payload) {
                                  if (!snapcast_pack_pcm_frame(
                                          packed_frame, sizeof(packed_frame),
                                          pcmFrameBuffer, scSet.ch,
                                          scSet.bits)) {
                                    ESP_LOGE(TAG,
                                             "Failed to repack PCM frame for %d-bit output",
                                             (int)scSet.bits);
                                    rc1 = ERR_VAL;
                                    goto parse_error;
                                  }

                                  if (!pcm_fragment_writer_write(
                                          &pcmWriter, packed_frame,
                                          output_frame_bytes)) {
                                    rc1 = ERR_MEM;
                                    goto parse_error;
                                  }
                                  payloadOffset += output_frame_bytes;
                                }

                                pcmFrameBufferFill = 0;
                              }
                            }

                            break;
                          }

                          default: {
                            ESP_LOGE(TAG, "Decoder (1) not supported");
                            rc1 = ERR_VAL;
                            goto parse_error;
                          }
                        }
                      }

                      typedMsgCurrentPos += tmp_size;
                      start += tmp_size;
                      currentPos += tmp_size;
                      len -= tmp_size;

                      if (typedMsgCurrentPos >= base_message_rx.size) {
                        if (received_header == true) {
                          switch (codec) {
                            case OPUS: {
                              break;
                            }

                            case FLAC: {
                              break;
                            }

                            case PCM: {
                              if (pcmFrameBufferFill != 0) {
                                ESP_LOGW(TAG,
                                         "Rejecting incomplete PCM frame (%u bytes buffered)",
                                         (unsigned)pcmFrameBufferFill);
                                rc1 = ERR_VAL;
                                goto parse_error;
                              }

                              if (pcmData) {
                                pcmData->timestamp = wire_chnk.timestamp;
                              }

                              if (scSet.buf_ms == 0) {
                                free_pcm_chunk(pcmData);
                                pcmData = NULL;
                                break;
                              }

                              if (scSet.chkInFrames == 0)
                                scSet.chkInFrames =
                                    wire_chnk.size /
                                    ((size_t)scSet.ch *
                                     audio_pcm_wire_sample_bytes(scSet.bits));

                              if (player_send_snapcast_setting(&scSet) != pdPASS ||
                                  !player_wait_ready(scSet.generation, 2000)) {
                                ESP_LOGE(TAG,
                                         "Failed to notify "
                                         "sync task about "
                                         "codec. Did you "
                                         "init player?");

                                rc1 = ERR_MEM;
                                goto parse_error;
                              }

#if CONFIG_USE_DSP_PROCESSOR
                              if ((pcmData) && (pcmData->fragment->payload)) {
                                dsp_processor_worker(pcmData->fragment->payload,
                                                     pcmData->fragment->size,
                                                     scSet.sr, scSet.bits);
                              }
#endif

                              if (pcmData) {
                                insert_pcm_chunk(pcmData);
                              }

                              pcmData = NULL;

                              break;
                            }

                            default: {
                              ESP_LOGE(TAG,
                                       "Decoder (2) not "
                                       "supported");
                              rc1 = ERR_VAL;
                              goto parse_error;
                            }
                          }
                        }

                        health_monitor_data_received(true);
                        state = BASE_MESSAGE_STATE;
                        internalState = 0;

                        typedMsgCurrentPos = 0;
                      }

                      break;
                    }

                    default: {
                      ESP_LOGE(TAG,
                               "wire chunk decoder "
                               "shouldn't get here");

                      break;
                    }
                  }

                  break;
                }

                case SNAPCAST_MESSAGE_CODEC_HEADER: {
                  switch (internalState) {
                    case 0: {
                      typedMsgLen = *start & 0xFF;

                      typedMsgCurrentPos++;
                      start++;
                      currentPos++;
                      len--;

                      internalState++;

                      break;
                    }

                    case 1: {
                      typedMsgLen |= snapcast_shift_byte(*start, 8);

                      typedMsgCurrentPos++;
                      start++;
                      currentPos++;
                      len--;

                      internalState++;

                      break;
                    }

                    case 2: {
                      typedMsgLen |= snapcast_shift_byte(*start, 16);

                      typedMsgCurrentPos++;
                      start++;
                      currentPos++;
                      len--;

                      internalState++;

                      break;
                    }

                    case 3: {
                      typedMsgLen |= (uint32_t)(uint8_t)*start << 24;

                      if (!codec_header_name_valid(base_message_rx.size, typedMsgLen)) {
                        rc1 = ERR_VAL;
                        break;
                      }
                      codecNameLen = typedMsgLen;

                      p_tmp = malloc(typedMsgLen + 1);
                      if (p_tmp == NULL) {
                        ESP_LOGE(TAG,
                                 "couldn't get memory "
                                 "for codec string");
                        rc1 = ERR_MEM;
                        break;
                      }

                      offset = 0;

                      typedMsgCurrentPos++;
                      start++;
                      currentPos++;
                      len--;

                      internalState++;

                      break;
                    }

                    case 4: {
                      if (offset > typedMsgLen || typedMsgCurrentPos > base_message_rx.size) {
                        rc1 = ERR_VAL;
                        break;
                      }
                      size_t remaining = typedMsgLen - offset;
                      size_t message_remaining = base_message_rx.size - typedMsgCurrentPos;
                      size_t count = len < remaining ? len : remaining;
                      if (count > message_remaining) count = message_remaining;
                      if (count == 0 && remaining != 0) {
                        rc1 = ERR_VAL;
                        break;
                      }
                      memcpy(&p_tmp[offset], start, count);
                      offset += count;
                      typedMsgCurrentPos += count;
                      start += count;
                      currentPos += count;
                      len -= count;

                      if (offset == typedMsgLen) {
                        p_tmp[typedMsgLen] = 0;

                        if (strcmp(p_tmp, "opus") == 0) {
                          codec = OPUS;
                        } else if (strcmp(p_tmp, "flac") == 0) {
                          codec = FLAC;
                        } else if (strcmp(p_tmp, "pcm") == 0) {
                          codec = PCM;
                        } else {
                          codec = NONE;

                          ESP_LOGI(TAG, "Codec : %s not supported", p_tmp);
                          ESP_LOGI(TAG,
                                   "Change encoder codec to "
                                   "opus, flac or pcm in "
                                   "/etc/snapserver.conf on "
                                   "server");

                          free(p_tmp);
                          p_tmp = NULL;
                          rc1 = ERR_VAL;
                          break;
                        }

                        free(p_tmp);
                        p_tmp = NULL;

                        internalState++;
                      }

                      break;
                    }

                    case 5: {
                      typedMsgLen = *start & 0xFF;

                      typedMsgCurrentPos++;
                      start++;
                      currentPos++;
                      len--;

                      internalState++;

                      break;
                    }

                    case 6: {
                      typedMsgLen |= snapcast_shift_byte(*start, 8);

                      typedMsgCurrentPos++;
                      start++;
                      currentPos++;
                      len--;

                      internalState++;

                      break;
                    }

                    case 7: {
                      typedMsgLen |= snapcast_shift_byte(*start, 16);

                      typedMsgCurrentPos++;
                      start++;
                      currentPos++;
                      len--;

                      internalState++;

                      break;
                    }

                    case 8: {
                      typedMsgLen |= (uint32_t)(uint8_t)*start << 24;

                      if (!nested_payload_valid(base_message_rx.size,
                                                8 + codecNameLen, typedMsgLen,
                                                64 * 1024)) {
                        rc1 = ERR_VAL;
                        break;
                      }

                      p_tmp = malloc(typedMsgLen);
                      if (p_tmp == NULL) {
                        ESP_LOGE(TAG,
                                 "couldn't get memory "
                                 "for codec string");
                        rc1 = ERR_MEM;
                        break;
                      }

                      offset = 0;

                      typedMsgCurrentPos++;
                      start++;
                      currentPos++;
                      len--;

                      internalState++;

                      break;
                    }

                    case 9: {
                      if (offset > typedMsgLen || typedMsgCurrentPos > base_message_rx.size) {
                        rc1 = ERR_VAL;
                        break;
                      }
                      size_t remaining = typedMsgLen - offset;
                      size_t message_remaining = base_message_rx.size - typedMsgCurrentPos;
                      size_t count = len < remaining ? len : remaining;
                      if (count > message_remaining) count = message_remaining;
                      if (count == 0 && remaining != 0) {
                        rc1 = ERR_VAL;
                        break;
                      }
                      memcpy(&p_tmp[offset], start, count);
                      offset += count;
                      typedMsgCurrentPos += count;
                      start += count;
                      currentPos += count;
                      len -= count;

                      if (offset == typedMsgLen) {
                        if (!codec_format_valid(codec, (uint8_t *)p_tmp,
                                                typedMsgLen)) {
                          rc1 = ERR_VAL;
                          break;
                        }
                        if (decoderEvents != NULL)
                          xEventGroupSetBits(decoderEvents, DECODER_STOP);
                        if (!player_stop(2000)) {
                          ESP_LOGE(TAG, "Player stop timed out on codec replacement");
                          esp_restart();
                          return;
                        }
                        cleanup_decoder_resources();
                        scSet.generation = ++stream_generation;
                        if (!player_resume(scSet.generation)) {
                          ESP_LOGE(TAG, "Player resume failed after codec cleanup");
                          esp_restart();
                          return;
                        }

                        if (codec == OPUS) {
                          decoderEvents = xEventGroupCreate();
                          if (decoderEvents == NULL) {
                            rc1 = ERR_MEM;
                            goto parse_error;
                          }
                          decoderTaskQHdl =
                              xQueueCreate(8, sizeof(decoderData_t *));
                          if (decoderTaskQHdl == NULL) {
                            ESP_LOGE(TAG, "Failed to create decoderTaskQHdl");
                            rc1 = ERR_MEM;
                            goto parse_error;
                          }

                          uint16_t channels;
                          uint32_t rate;
                          uint16_t bits;

                          memcpy(&rate, p_tmp + 4, sizeof(rate));
                          memcpy(&bits, p_tmp + 8, sizeof(bits));
                          memcpy(&channels, p_tmp + 10, sizeof(channels));

                          scSet.codec = codec;
                          if (bits != 16) {
                            ESP_LOGW(TAG,
                                     "Opus output is 16-bit PCM on this client; "
                                     "forcing 16-bit playback instead of %u-bit",
                                     (unsigned)bits);
                            bits = 16;
                          }
                          scSet.bits = bits;
                          scSet.ch = channels;
                          scSet.sr = rate;
                          scSet.chkInFrames = 0;

                          ESP_LOGI(TAG, "Opus sample format: %ld:%d:%d\n", rate,
                                   bits, channels);

                          int error = 0;

                          opusDecoder =
                              opus_decoder_create(scSet.sr, scSet.ch, &error);
                          if (error != 0) {
                            ESP_LOGI(TAG, "Failed to init opus coder");
                            rc1 = ERR_MEM;
                            goto parse_error;
                          }

                          ESP_LOGI(TAG, "Initialized opus Decoder: %d", error);

                          if (dec_task_handle == NULL) {
                            snapcastSetting_t *decoder_format = malloc(sizeof(*decoder_format));
                            if (decoder_format == NULL) {
                              rc1 = ERR_MEM;
                              goto parse_error;
                            }
                            *decoder_format = scSet;
                            if (xTaskCreatePinnedToCore(
                                &opus_decoder_task, "opus_task", OPUS_TASK_STACK_SIZE,
                                decoder_format, OPUS_TASK_PRIORITY, &dec_task_handle,
                                OPUS_TASK_CORE_ID) != pdPASS) {
                                free(decoder_format);
                                ESP_LOGE(TAG, "Failed to create opus_task");
                                rc1 = ERR_MEM;
                                goto parse_error;
                            }
                            decoderWorkerBit = DECODER_OPUS_DONE;
                          }
                        } else if (codec == FLAC) {
                          scSet.codec = FLAC;
                          scSet.sr = 0;
                          scSet.ch = 0;
                          scSet.bits = 0;
                          scSet.chkInFrames = 0;
                          decoderEvents = xEventGroupCreate();
                          if (decoderEvents == NULL) {
                            rc1 = ERR_MEM;
                            goto parse_error;
                          }
                          decoderTaskQHdl =
                              xQueueCreate(8, sizeof(decoderData_t *));
                          if (decoderTaskQHdl == NULL) {
                            ESP_LOGE(TAG, "Failed to create decoderTaskQHdl");
                            rc1 = ERR_MEM;
                            goto parse_error;
                          }

                          decoderReadQHdl =
                              xQueueCreate(8, sizeof(decoderData_t *));
                          if (decoderReadQHdl == NULL) {
                            ESP_LOGE(TAG, "Failed to create flac read queue");
                            rc1 = ERR_MEM;
                            goto parse_error;
                          }

                          decoderWriteQHdl =
                              xQueueCreate(8, sizeof(decoderData_t *));
                          if (decoderWriteQHdl == NULL) {
                            ESP_LOGE(TAG, "Failed to create flac write queue");
                            rc1 = ERR_MEM;
                            goto parse_error;
                          }

                          if (t_flac_decoder_task == NULL) {
                            snapcastSetting_t *decoder_format = malloc(sizeof(*decoder_format));
                            if (decoder_format == NULL) {
                              rc1 = ERR_MEM;
                              goto parse_error;
                            }
                            *decoder_format = scSet;
                            if (xTaskCreatePinnedToCore(
                                &flac_decoder_task, "flac_decoder_task",
                                FLAC_DECODER_TASK_STACK_SIZE, decoder_format, FLAC_DECODER_TASK_PRIORITY,
                                &t_flac_decoder_task,
                                FLAC_DECODER_TASK_CORE_ID) != pdPASS) {
                                free(decoder_format);
                                ESP_LOGE(TAG, "Failed to create flac_decoder_task");
                                rc1 = ERR_MEM;
                                goto parse_error;
                            }
                          }

#if TEST_DECODER_TASK
                          if (dec_task_handle == NULL) {
                            snapcastSetting_t *relay_format = malloc(sizeof(*relay_format));
                            if (relay_format == NULL) {
                              rc1 = ERR_MEM;
                              goto parse_error;
                            }
                            *relay_format = scSet;
                            if (xTaskCreatePinnedToCore(
                                &flac_task, "flac_task", FLAC_TASK_STACK_SIZE, relay_format,
                                FLAC_TASK_PRIORITY, &dec_task_handle,
                                FLAC_TASK_CORE_ID) != pdPASS) {
                                free(relay_format);
                                ESP_LOGE(TAG, "Failed to create flac_task");
                                rc1 = ERR_MEM;
                                goto parse_error;
                            }
                            decoderWorkerBit = DECODER_RELAY_DONE;
                          }

                          pDecData =
                              (decoderData_t *)malloc(sizeof(decoderData_t));
                          if (pDecData == NULL) {
                              ESP_LOGE(TAG, "Failed to allocate pDecData for codec header");
                              rc1 = ERR_MEM;
                              goto parse_error;
                          }
                          memset(pDecData, 0, sizeof(decoderData_t));

                          pDecData->bytes = typedMsgLen;
                          pDecData->inData = (uint8_t *)malloc(typedMsgLen);
                          if (pDecData->inData == NULL) {
                              ESP_LOGE(TAG, "Failed to allocate inData for codec header");
                              rc1 = ERR_MEM;
                              goto parse_error;
                          }
                          memcpy(pDecData->inData, p_tmp, typedMsgLen);
                          pDecData->outData = NULL;
                          pDecData->type = SNAPCAST_MESSAGE_CODEC_HEADER;
                          pDecData->generation = scSet.generation;

                          if (!decoder_send(decoderTaskQHdl, &pDecData)) {
                              free(pDecData->inData);
                              free(pDecData);
                              pDecData = NULL;
                              rc1 = ERR_MEM;
                              goto parse_error;
                          }

                          pDecData = NULL;

#endif
                        } else if (codec == PCM) {
                          uint16_t channels;
                          uint32_t rate;
                          uint16_t bits;

                          memcpy(&channels, p_tmp + 22, sizeof(channels));
                          memcpy(&rate, p_tmp + 24, sizeof(rate));
                          memcpy(&bits, p_tmp + 34, sizeof(bits));

                          scSet.codec = codec;
                          scSet.bits = bits;
                          scSet.ch = channels;
                          scSet.sr = rate;
                          scSet.chkInFrames = 0;

                          ESP_LOGI(TAG, "pcm sampleformat: %ld:%d:%d", scSet.sr,
                                   scSet.bits, scSet.ch);
                        } else {
                          ESP_LOGE(TAG,
                                   "codec header decoder "
                                   "shouldn't get here after "
                                   "codec string was detected");

                          rc1 = ERR_VAL;
                          goto parse_error;
                        }

                        // FLAC metadata may already have published the format.
                        // Preserve it while publishing the header's controls.
                        int32_t header_result = codec == FLAC
                            ? player_send_snapcast_controls(&scSet)
                            : player_send_snapcast_setting(&scSet);
                        if (header_result != pdPASS) {
                          rc1 = ERR_MEM;
                          goto parse_error;
                        }

                        free(p_tmp);
                        p_tmp = NULL;

                        health_monitor_data_received(false);
                        state = BASE_MESSAGE_STATE;
                        internalState = 0;

                        received_header = true;
                        next_sync_us = esp_timer_get_time() + sync_interval_us;
                      }

                      break;
                    }

                    default: {
                      ESP_LOGE(TAG,
                               "codec header decoder "
                               "shouldn't get here");

                      break;
                    }
                  }

                  break;
                }

                case SNAPCAST_MESSAGE_SERVER_SETTINGS: {
                  switch (internalState) {
                    case 0: {
                      typedMsgLen = (uint8_t)*start;
                      typedMsgCurrentPos++;
                      start++;
                      currentPos++;
                      len--;
                      internalState++;
                      break;
                    }
                    case 1: {
                      typedMsgLen |= snapcast_shift_byte(*start, 8);
                      typedMsgCurrentPos++;
                      start++;
                      currentPos++;
                      len--;
                      internalState++;
                      break;
                    }
                    case 2: {
                      typedMsgLen |= snapcast_shift_byte(*start, 16);
                      typedMsgCurrentPos++;
                      start++;
                      currentPos++;
                      len--;
                      internalState++;
                      break;
                    }
                    case 3: {
                      typedMsgLen |= snapcast_shift_byte(*start, 24);
                      if (!settings_payload_valid(base_message_rx.size,
                                                  typedMsgLen)) {
                        rc1 = ERR_VAL;
                        break;
                      }
                      p_tmp = malloc(typedMsgLen + 1);
                      if (p_tmp == NULL) {
                        rc1 = ERR_MEM;
                        break;
                      }
                      offset = 0;
                      typedMsgCurrentPos++;
                      start++;
                      currentPos++;
                      len--;
                      internalState++;
                      break;
                    }
                    case 4: {
                      if (offset > typedMsgLen ||
                          typedMsgCurrentPos > base_message_rx.size) {
                        rc1 = ERR_VAL;
                        break;
                      }
                      size_t remaining = typedMsgLen - offset;
                      size_t count = len < remaining ? len : remaining;
                      if (count > base_message_rx.size - typedMsgCurrentPos)
                        count = base_message_rx.size - typedMsgCurrentPos;
                      if (count == 0) {
                        rc1 = ERR_VAL;
                        break;
                      }
                      memcpy(p_tmp + offset, start, count);
                      offset += count;
                      typedMsgCurrentPos += count;
                      start += count;
                      currentPos += count;
                      len -= count;
                      if (offset != typedMsgLen) break;

                      p_tmp[typedMsgLen] = 0;
                      result = memchr(p_tmp, 0, typedMsgLen) ? 1 :
                          server_settings_message_deserialize(
                              &server_settings_message, p_tmp);
                      free(p_tmp);
                      p_tmp = NULL;
                      if (result) {
                        ESP_LOGE(TAG, "Invalid server settings: %d", result);
                        rc1 = ERR_VAL;
                        break;
                      }

                      scSet.cDacLat_ms = server_settings_message.latency;
                      scSet.buf_ms = server_settings_message.buffer_ms;
                      scSet.muted = server_settings_message.muted;
                      scSet.volume = server_settings_message.volume;
                      if (player_send_snapcast_controls(&scSet) != pdPASS) {
                        rc1 = ERR_MEM;
                        break;
                      }
                      health_monitor_data_received(false);
                      state = BASE_MESSAGE_STATE;
                      internalState = 0;
                      typedMsgCurrentPos = 0;
                      break;
                    }
                    default: {
                      rc1 = ERR_VAL;
                      break;
                    }
                  }

                  break;
                }

                case SNAPCAST_MESSAGE_STREAM_TAGS: {
                  size_t tmpSize = base_message_rx.size - typedMsgCurrentPos;

                  if (tmpSize < len) {
                    start += tmpSize;
                    currentPos += tmpSize;
                    typedMsgCurrentPos += tmpSize;
                    len -= tmpSize;
                  } else {
                    start += len;
                    currentPos += len;

                    typedMsgCurrentPos += len;
                    len = 0;
                  }

                  if (typedMsgCurrentPos >= base_message_rx.size) {
                    health_monitor_data_received(false);
                    typedMsgCurrentPos = 0;

                    state = BASE_MESSAGE_STATE;
                    internalState = 0;
                  }

                  break;
                }

                case SNAPCAST_MESSAGE_TIME: {
                  switch (internalState) {
                    case 0: {
                      time_message_rx.latency.sec = snapcast_shift_byte(*start, 0);

                      typedMsgCurrentPos++;
                      start++;
                      currentPos++;
                      len--;

                      internalState++;

                      break;
                    }

                    case 1: {
                      time_message_rx.latency.sec |= snapcast_shift_byte(*start, 8);

                      typedMsgCurrentPos++;
                      start++;
                      currentPos++;
                      len--;

                      internalState++;

                      break;
                    }

                    case 2: {
                      time_message_rx.latency.sec |= snapcast_shift_byte(*start, 16);

                      typedMsgCurrentPos++;
                      start++;
                      currentPos++;
                      len--;

                      internalState++;

                      break;
                    }

                    case 3: {
                      time_message_rx.latency.sec |= snapcast_shift_byte(*start, 24);

                      typedMsgCurrentPos++;
                      start++;
                      currentPos++;
                      len--;

                      internalState++;

                      break;
                    }

                    case 4: {
                      time_message_rx.latency.usec = snapcast_shift_byte(*start, 0);

                      typedMsgCurrentPos++;
                      start++;
                      currentPos++;
                      len--;

                      internalState++;

                      break;
                    }

                    case 5: {
                      time_message_rx.latency.usec |= snapcast_shift_byte(*start, 8);

                      typedMsgCurrentPos++;
                      start++;
                      currentPos++;
                      len--;

                      internalState++;

                      break;
                    }

                    case 6: {
                      time_message_rx.latency.usec |= snapcast_shift_byte(*start, 16);

                      typedMsgCurrentPos++;
                      start++;
                      currentPos++;
                      len--;

                      internalState++;

                      break;
                    }

                    case 7: {
                      time_message_rx.latency.usec |= snapcast_shift_byte(*start, 24);

                      typedMsgCurrentPos++;
                      start++;
                      currentPos++;
                      len--;
                      if (!snapcast_timestamp_valid(&time_message_rx.latency)) {
                        rc1 = ERR_VAL;
                        break;
                      }
                      if (typedMsgCurrentPos >= base_message_rx.size) {
                        health_monitor_data_received(false);
                        typedMsgCurrentPos = 0;

                        state = BASE_MESSAGE_STATE;
                        internalState = 0;

                        trx =
                            (int64_t)base_message_rx.received.sec * 1000000LL +
                            (int64_t)base_message_rx.received.usec;
                        ttx = (int64_t)base_message_rx.sent.sec * 1000000LL +
                              (int64_t)base_message_rx.sent.usec;
                        tdif = trx - ttx;
                        trx = (int64_t)time_message_rx.latency.sec * 1000000LL +
                              (int64_t)time_message_rx.latency.usec;
                        tmpDiffToServer = (trx - tdif) / 2;

                        if (lastTimeSync && now - lastTimeSync > 60000000LL) {
                          ESP_LOGW(TAG, "Clock sync interrupted for over a minute");
                          if (reset_latency_buffer() < 0) {
                            rc1 = ERR_VAL;
                            break;
                          }
                        }

                        player_latency_insert(tmpDiffToServer);
                        lastTimeSync = now;

                        bool is_full = false;
                        latency_buffer_full(&is_full, portMAX_DELAY);
                        int64_t interval = is_full ? NORMAL_SYNC_LATENCY_BUF
                                                   : FAST_SYNC_LATENCY_BUF;
                        if (sync_interval_us != interval) {
                          sync_interval_us = interval;
                          next_sync_us = now + interval;
                          ESP_LOGI(TAG, "Clock sync interval %lld us", (long long)interval);
                        }
                      } else {
                        ESP_LOGE(TAG,
                                 "error time message, this "
                                 "shouldn't happen! %d %ld",
                                 typedMsgCurrentPos, base_message_rx.size);

                        typedMsgCurrentPos = 0;

                        state = BASE_MESSAGE_STATE;
                        internalState = 0;
                      }

                      break;
                    }

                    default: {
                      ESP_LOGE(TAG,
                               "time message decoder shouldn't "
                               "get here %d %ld %ld",
                               typedMsgCurrentPos, base_message_rx.size,
                               internalState);

                      break;
                    }
                  }

                  break;
                }

                default: {
                  typedMsgCurrentPos++;
                  start++;
                  currentPos++;
                  len--;

                  if (typedMsgCurrentPos >= base_message_rx.size) {
                    health_monitor_data_received(false);
                    ESP_LOGI(TAG, "done unknown typed message %d",
                             base_message_rx.type);

                    state = BASE_MESSAGE_STATE;
                    internalState = 0;

                    typedMsgCurrentPos = 0;
                  }

                  break;
                }
              }

              break;
            }

            default: {
              break;
            }
          }

          if (rc1 != ERR_OK) {
            break;
          }
        }
        if (rc1 != ERR_OK) break;
      } while (netbuf_next(firstNetBuf) >= 0);

parse_error:
      if (firstNetBuf != NULL) {
        netbuf_delete(firstNetBuf);
        firstNetBuf = NULL;
      }

      if (rc1 != ERR_OK) {
        telemetry_event(TELEMETRY_RECONNECT_PARSE_ERROR, 0);
        ESP_LOGE(TAG, "Data error, closing netconn");
        break;
      }
    }

session_done:
    player_set_connected(false);
    if (decoderEvents != NULL) xEventGroupSetBits(decoderEvents, DECODER_STOP);
    if (firstNetBuf != NULL) {
      netbuf_delete(firstNetBuf);
      firstNetBuf = NULL;
    }
    if (p_tmp != NULL) {
      free(p_tmp);
    }

    if (opusData != NULL) {
      free(opusData);
      opusData = NULL;
    }

    if (pcmData != NULL) {
      free_pcm_chunk(pcmData);
      pcmData = NULL;
    }

    if (pDecData != NULL) {
      free_flac_data(pDecData);
      pDecData = NULL;
    }

    free(hello_message_serialized);
    hello_message_serialized = NULL;
    if (netconn_delete(lwipNetconn) != ERR_OK) {
      ESP_LOGE(TAG, "Could not release Snapcast connection");
      esp_restart();
      return;
    }
    if (retry_ms) vTaskDelay(pdMS_TO_TICKS(retry_ms));
  }
}

static bool snapcast_wait_local_started(uint32_t timeout_ms) {
  TickType_t start = xTaskGetTickCount();
  while (atomic_load(&snapcast_startup) == SNAPCAST_STARTING) {
    if (xTaskGetTickCount() - start >= pdMS_TO_TICKS(timeout_ms)) return false;
    vTaskDelay(pdMS_TO_TICKS(10));
  }
  return atomic_load(&snapcast_startup) == SNAPCAST_STARTED;
}

void app_main(void) {
  led_manager_rgb_start(rgb_status_sample);
  if (device_update_health_start() != ESP_OK) return;
  telemetry_init();
  // The boot event value records why the chip restarted (esp_reset_reason_t).
  uint32_t reset_reason = (uint32_t)esp_reset_reason();
#if CONFIG_SNAPCLIENT_USE_SPI_ETHERNET
  telemetry_event(TELEMETRY_BOOT_ETHERNET, reset_reason);
#else
  telemetry_event(TELEMETRY_BOOT_WIFI, reset_reason);
  telemetry_event(TELEMETRY_WIFI_WAITING_IP, 0);
#endif
  esp_err_t ret = device_store_init();
  if (ret != ESP_OK) {
    led_manager_rgb_fatal();
    device_update_health_rollback(DEVICE_UPDATE_RESULT_NVS_FAILED);
    ESP_ERROR_CHECK(ret);
    return;
  }
  bool unenrolled_seed = false;
  ret = device_store_read_health(&unenrolled_seed);
  if (ret != ESP_OK) {
    led_manager_rgb_fatal();
    device_update_health_rollback(DEVICE_UPDATE_RESULT_NVS_FAILED);
    ESP_ERROR_CHECK(ret != ESP_OK ? ret : ESP_ERR_INVALID_STATE);
    return;
  }
  bool rgb_off;
  uint8_t rgb_brightness;
  ret = device_store_rgb_load(&rgb_off, &rgb_brightness);
  if (ret != ESP_OK) {
    ESP_LOGE(TAG, "RGB settings unavailable: %s", esp_err_to_name(ret));
    led_manager_rgb_fatal();
  } else led_manager_rgb_settings(rgb_off, rgb_brightness);
  if (device_update_health_pending()) {
    uint8_t admin[48];
    bool enrolled = false;
    ret = device_store_admin_load(admin, &enrolled);
    memset(admin, 0, sizeof(admin));
    if (ret != ESP_OK || !enrolled) {
      led_manager_rgb_fatal();
      device_update_health_rollback(DEVICE_UPDATE_RESULT_CREDENTIALS_FAILED);
      return;
    }
  }

  esp_log_level_set("*", ESP_LOG_INFO);

  // if enabled these cause a timer srv stack overflow
  esp_log_level_set("HEADPHONE", ESP_LOG_NONE);
  esp_log_level_set("gpio", ESP_LOG_WARN);
  esp_log_level_set("uart", ESP_LOG_WARN);
  esp_log_level_set("wifi", ESP_LOG_WARN);
  esp_log_level_set("wifi_init", ESP_LOG_WARN);
  esp_log_level_set("wifi", ESP_LOG_WARN);
  esp_log_level_set("wifi_init", ESP_LOG_WARN);

#if CONFIG_SNAPCLIENT_USE_SPI_ETHERNET
  gpio_config_t cfg = {.pin_bit_mask = BIT64(DLSHOME_PLAYBACK_LED_GPIO),
                       .mode = GPIO_MODE_DEF_INPUT,
                       .pull_up_en = GPIO_PULLUP_DISABLE,
                       .pull_down_en = GPIO_PULLDOWN_ENABLE,
                       .intr_type = GPIO_INTR_DISABLE};
  gpio_config(&cfg);
#endif

#if CONFIG_SNAPCLIENT_USE_SPI_ETHERNET
  eth_init();
#else
  wifi_init();
  if (device_update_health_pending()) {
    wifi_config_t credentials = {0};
    ret = esp_wifi_get_config(WIFI_IF_STA, &credentials);
    bool have_credentials = ret == ESP_OK && credentials.sta.ssid[0] != 0;
    memset(&credentials, 0, sizeof(credentials));
    if (!have_credentials) {
      led_manager_rgb_fatal();
      device_update_health_rollback(DEVICE_UPDATE_RESULT_CREDENTIALS_FAILED);
      return;
    }
  }
#endif
  ret = management_entropy_start();
  if (ret == ESP_OK) ret = management_start();
  if (ret != ESP_OK) {
    ESP_LOGE(TAG, "HTTPS recovery unavailable: %s", esp_err_to_name(ret));
    led_manager_rgb_fatal();
    device_update_health_rollback(DEVICE_UPDATE_RESULT_MANAGEMENT_FAILED);
    return;
  }
  usb_management_start();

  ESP_LOGI(TAG, "Start codec chip");
  board_handle = audio_board_init();
  if (!board_handle) {
    ESP_LOGE(TAG, "Audio board initialization failed");
    telemetry_event(TELEMETRY_BOARD_INIT_FAILED, 0);
    management_set_audio_fault(MANAGEMENT_AUDIO_BOARD_FAILED);
    led_manager_rgb_fatal();
    device_update_health_rollback(DEVICE_UPDATE_RESULT_BOARD_FAILED);
    return;
  }
  if (audio_hal_ctrl_codec(board_handle->audio_hal, AUDIO_HAL_CODEC_MODE_DECODE,
                           AUDIO_HAL_CTRL_START) != ESP_OK ||
      audio_hal_set_mute(board_handle->audio_hal, true) != ESP_OK) {
    ESP_LOGE(TAG, "Audio codec startup failed");
    management_set_audio_fault(MANAGEMENT_AUDIO_CODEC_FAILED);
    led_manager_rgb_fatal();
    device_update_health_rollback(DEVICE_UPDATE_RESULT_BOARD_FAILED);
    return;
  }

  ESP_LOGI(TAG, "init player");
  if (init_player() != 0) {
    telemetry_event(TELEMETRY_PLAYER_INIT_FAILED, 0);
    management_set_audio_fault(MANAGEMENT_AUDIO_PLAYER_FAILED);
    led_manager_rgb_fatal();
    device_update_health_rollback(DEVICE_UPDATE_RESULT_PLAYER_FAILED);
    return;
  }
  if (!player_wait_local_started(2000)) {
    management_set_audio_fault(MANAGEMENT_AUDIO_PLAYER_FAILED);
    led_manager_rgb_fatal();
    device_update_health_rollback(DEVICE_UPDATE_RESULT_PLAYER_FAILED);
    return;
  }
  atomic_store(&rgb_player_available, true);

  net_mdns_register(SNAPCAST_CLIENT_NAME);
#ifdef CONFIG_SNAPCLIENT_SNTP_ENABLE
  set_time_from_sntp();
#endif

#if CONFIG_USE_DSP_PROCESSOR
  dsp_processor_init();
#endif
  led_manager_set_health_mode(LED_HEALTH_NORMAL);

  if (xTaskCreatePinnedToCore(&http_get_task, "snapcast", 4 * 1024, NULL,
                              HTTP_TASK_PRIORITY, NULL, HTTP_TASK_CORE_ID) != pdPASS ||
      !snapcast_wait_local_started(5000)) {
    management_set_audio_fault(MANAGEMENT_AUDIO_COORDINATOR_FAILED);
    led_manager_rgb_fatal();
    device_update_health_rollback(DEVICE_UPDATE_RESULT_COORDINATOR_FAILED);
    return;
  }
  if (device_update_health_confirm() != ESP_OK) return;
}
