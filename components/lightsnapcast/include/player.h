#ifndef __PLAYER_H__
#define __PLAYER_H__

//#include "driver/i2s.h"
#include "driver/i2s_std.h"
#include "esp_types.h"
#include "esp_err.h"
#include "freertos/FreeRTOS.h"
#include "sdkconfig.h"
#include "snapcast.h"

#define I2S_PORT I2S_NUM_0

// TODO: maybe calculate this dynamically based on chunk duration and buffer
// size?!
#define CHNK_CTRL_CNT 2

#define LATENCY_MEDIAN_FILTER_LEN 199
#define LATENCY_MEDIAN_FILTER_FULL 19

// set to 0 if you do not wish to be the median an average around actual
// median average will be (LATENCY_MEDIAN_FILTER_LEN /
// LATENCY_MEDIAN_AVG_DIVISOR) + 1 samples around median. e.g. if n=4 then
// 2 samples above and below will be added plus the actual median. So in
// reality n+1 samples will be averaged
#define LATENCY_MEDIAN_AVG_DIVISOR 0

#define SHORT_BUFFER_LEN 99
#define MINI_BUFFER_LEN 19

typedef struct pcm_chunk_fragment pcm_chunk_fragment_t;
struct pcm_chunk_fragment {
  size_t size;
  char *payload;
  pcm_chunk_fragment_t *nextFragment;
  bool prepared;
  size_t output_offset;
};

typedef struct pcmData {
  tv_t timestamp;
  uint32_t generation;
  uint32_t totalSize;
  pcm_chunk_fragment_t *fragment;
} pcm_chunk_message_t;

typedef enum codec_type_e { NONE = 0, PCM, FLAC, OGG, OPUS } codec_type_t;

typedef struct snapcastSetting_s {
  uint32_t generation;
  uint32_t buf_ms;
  uint32_t chkInFrames;
  int32_t cDacLat_ms;

  codec_type_t codec;
  int32_t sr;
  uint8_t ch;
  i2s_data_bit_width_t bits;

  bool muted;
  uint32_t volume;

  char *pcmBuf;
  uint32_t pcmBufSize;
} snapcastSetting_t;

int init_player(void);
// Local task startup only; does not wait for IP or Snapserver settings.
bool player_wait_local_started(uint32_t timeout_ms);
int deinit_player(void);
// A failed stop leaves player-owned resources intact for board recovery.
bool player_stop(uint32_t timeout_ms);
bool player_resume(uint32_t next_generation);
bool player_wait_ready(uint32_t generation, uint32_t timeout_ms);
bool player_mute_output(void);
typedef struct {
  bool connected, ready, local_enabled, server_muted, effective_muted;
  uint8_t local_trim;
  uint32_t server_volume, effective_volume, effective_gain_bps;
  codec_type_t codec;
  int32_t sample_rate;
  uint8_t channels;
  i2s_data_bit_width_t bits;
  uint64_t queued_frames, transmitted_frames;
} player_status_snapshot_t;
esp_err_t player_set_local_controls(bool enabled, uint8_t trim_percent);
void player_get_status_snapshot(player_status_snapshot_t *status);
void player_set_connected(bool connected);

int32_t allocate_pcm_chunk_memory(pcm_chunk_message_t **pcmChunk, size_t bytes);
int32_t insert_pcm_chunk(pcm_chunk_message_t *pcmChunk);

// int8_t insert_pcm_chunk (wire_chunk_message_t *decodedWireChunk);
int8_t free_pcm_chunk(pcm_chunk_message_t *pcmChunk);

int32_t player_latency_insert(int64_t newValue);
int32_t player_send_snapcast_setting(snapcastSetting_t *setting);
int32_t player_send_snapcast_format(const snapcastSetting_t *format);
int32_t player_send_snapcast_controls(const snapcastSetting_t *controls);
int8_t player_get_snapcast_settings(snapcastSetting_t *setting);

int32_t reset_latency_buffer(void);
int32_t latency_buffer_full(bool *is_full, TickType_t wait);
int32_t get_diff_to_server(int64_t *tDiff);
int32_t server_now(int64_t *sNow, int64_t *diff2Server);

int32_t pcm_chunk_queue_msg_waiting(void);

// true when incoming chunks have been hopelessly late for a sustained period
// (catch-up death spiral); caller should force a stream socket reconnect
bool player_playback_is_stalled(void);

#endif  // __PLAYER_H__
