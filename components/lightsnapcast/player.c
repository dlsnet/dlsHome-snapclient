/**
 *
 */

#include <stdint.h>
#include <stdatomic.h>
#include <string.h>
#include <sys/time.h>

#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"

// #include "lwip/stats.h"

#include "esp_log.h"
#include "esp_err.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "soc/rtc.h"

#if SOC_I2S_SUPPORTS_APLL
#include "clk_ctrl_os.h"
#endif

#include <math.h>

#include "MedianFilter.h"
#include "board.h"
#include "dlshome_board.h"
#include "driver/gptimer.h"
#include "driver/i2s_std.h"
#include "driver/gpio.h"
#include <inttypes.h>
#include "audio_pcm.h"
#include "player.h"
#include "release_telemetry.h"
#include "player_dma_layout.h"
#include "player_dma_pending.h"

#include "esp_heap_caps.h"
#include "led_manager.h"
#include "store.h"


// Move TAG definition to the top before audio power control functions
static const char *TAG = "PLAYER";
static atomic_bool player_stop_requested = ATOMIC_VAR_INIT(false);
static atomic_bool player_stop_muted = ATOMIC_VAR_INIT(false);
static player_dma_pending_t dma_pending;
static atomic_uint pcmHeldBytes;
static atomic_ullong s_decoder_progress;
static atomic_ullong s_written_frames;
static atomic_ullong s_transmitted_frames;
static atomic_bool s_server_connected;
// Queue admission/overflow losses only; earlier readiness/latency rejects are excluded.
static atomic_ullong s_queue_drops;
// Confirmed held/queued chunk frames only; staged and DMA audio are excluded.
static atomic_ullong s_resync_dropped_frames;
// Hard timing/late resets and output-failure recovery attempts.
static atomic_ullong s_resyncs;
static size_t s_written_partial_bytes;  // Player task only; completed I2S frames.
static uint32_t pcmQueueFrameBytes;
static atomic_bool dma_drained;
static atomic_bool dma_gap_scheduled;
static atomic_bool dma_refill_active;
static atomic_uint dma_isr_inflight;
static uint8_t dma_stage[PLAYER_DMA_MAX_DESC_BYTES];
static size_t dma_stage_used;
// The player task publishes full descriptors; only the I2S ISR consumes them.
// Static storage keeps callback data in internal RAM with no ISR allocation.
typedef struct {
  uint8_t data[PLAYER_DMA_MAX_DESC_BYTES];
  uint32_t real_bytes;
} player_refill_slot_t;
// Nine 4096-byte internal slots cover 20 ms plus one callback at 192 kHz.
#define PLAYER_REFILL_SLOTS 9U
static player_refill_slot_t dma_refill_slots[PLAYER_REFILL_SLOTS];
static atomic_uint dma_refill_head;
static atomic_uint dma_refill_tail;
static atomic_uint dma_staged_bytes;
static atomic_uint dma_underruns;
static atomic_uint dma_zero_scheduled;
static atomic_uint dma_fed_frames;
static atomic_uint dma_completed_frames;
static atomic_uint dma_next_callback_us;
static void *dma_buffer_ptrs[PLAYER_DMA_MAX_DESCRIPTORS];
static uint32_t dma_buffer_real[PLAYER_DMA_MAX_DESCRIPTORS];
static bool dma_buffer_underrun[PLAYER_DMA_MAX_DESCRIPTORS];
static uint32_t dma_initial_real[PLAYER_DMA_MAX_DESCRIPTORS];
static uint32_t dma_buffers_seen;
static bool dma_prefill_padded;
static bool dma_idle_tail_padded;

static bool IRAM_ATTR player_dma_on_sent(i2s_chan_handle_t channel,
                                        i2s_event_data_t *event,
                                        void *context) {
  (void)channel;
  (void)context;
  atomic_fetch_add_explicit(&dma_isr_inflight, 1, memory_order_acq_rel);
  if (!atomic_load_explicit(&dma_refill_active, memory_order_acquire) ||
      !event || !event->dma_buf ||
      event->size != dma_pending.descriptor_bytes) {
    if (atomic_load_explicit(&dma_refill_active, memory_order_relaxed))
      atomic_store_explicit(&dma_gap_scheduled, true, memory_order_release);
    if (event && event->dma_buf) memset(event->dma_buf, 0, event->size);
    atomic_fetch_sub_explicit(&dma_isr_inflight, 1, memory_order_release);
    return false;
  }
  uint32_t completed = 0;
  bool completed_gap = false;
  uint32_t index = 0;
  for (; index < dma_buffers_seen; ++index) {
    if (dma_buffer_ptrs[index] == event->dma_buf) {
      completed = dma_buffer_real[index];
      completed_gap = dma_buffer_underrun[index];
      break;
    }
  }
  if (index == dma_buffers_seen &&
      dma_buffers_seen < PLAYER_DMA_MAX_DESCRIPTORS) {
    dma_buffer_ptrs[index] = event->dma_buf;
    completed = dma_initial_real[index];
    ++dma_buffers_seen;
  }
  if (completed_gap) {
    atomic_store_explicit(&dma_drained, true, memory_order_release);
    atomic_fetch_add_explicit(&dma_underruns, 1, memory_order_relaxed);
  }
  atomic_fetch_add_explicit(&dma_completed_frames,
                            completed / dma_pending.frame_bytes,
                            memory_order_relaxed);

  uint32_t fed = 0;
  bool refill_gap = false;
  uint32_t head = atomic_load_explicit(&dma_refill_head, memory_order_relaxed);
  uint32_t tail = atomic_load_explicit(&dma_refill_tail, memory_order_acquire);
  if (!atomic_load_explicit(&dma_gap_scheduled, memory_order_relaxed) &&
      head != tail) {
    player_refill_slot_t *slot = &dma_refill_slots[head % PLAYER_REFILL_SLOTS];
    fed = slot->real_bytes;
    memcpy(event->dma_buf, slot->data, event->size);
    atomic_store_explicit(&dma_refill_head, head + 1, memory_order_release);
    atomic_fetch_sub_explicit(&dma_staged_bytes, fed, memory_order_relaxed);
    atomic_fetch_add_explicit(&dma_fed_frames,
                              fed / dma_pending.frame_bytes,
                              memory_order_relaxed);
  } else {
    memset(event->dma_buf, 0, event->size);
    refill_gap = true;
    atomic_store_explicit(&dma_gap_scheduled, true, memory_order_release);
    atomic_fetch_add_explicit(&dma_zero_scheduled, 1,
                              memory_order_relaxed);
  }
  if (index < PLAYER_DMA_MAX_DESCRIPTORS) {
    dma_buffer_real[index] = fed;
    dma_buffer_underrun[index] = refill_gap;
  }
  uint32_t old = atomic_load_explicit(&dma_pending.bytes, memory_order_relaxed);
  uint32_t next;
  do {
    next = old > completed ? old - completed : 0;
    next += fed;
  } while (!atomic_compare_exchange_weak_explicit(
      &dma_pending.bytes, &old, next, memory_order_release,
      memory_order_relaxed));
  // Publish the next deadline after advancing the queue head. A task that
  // observes an intermediate state then errs toward an earlier deadline.
  uint32_t period_us = (uint32_t)((uint64_t)dma_pending.descriptor_bytes *
      1000000ULL / dma_pending.frame_bytes / dma_pending.sample_rate);
  atomic_store_explicit(&dma_next_callback_us,
                        (uint32_t)esp_timer_get_time() + period_us,
                        memory_order_release);
  atomic_fetch_sub_explicit(&dma_isr_inflight, 1, memory_order_release);
  return false;
}

static bool player_dma_prefill_complete(void) {
  return dma_pending.capacity_bytes != 0 &&
         atomic_load(&dma_pending.bytes) == dma_pending.capacity_bytes;
}

static uint32_t player_refill_startup_target(void) {
  uint32_t frames = dma_pending.sample_rate / 50U; // 20 ms ahead of enable.
  uint32_t per_desc = dma_pending.descriptor_bytes / dma_pending.frame_bytes;
  uint32_t count = (frames + per_desc - 1U) / per_desc + 1U;
  return count > PLAYER_REFILL_SLOTS ? PLAYER_REFILL_SLOTS : count;
}

static esp_err_t player_pad_prefill_silence(i2s_chan_handle_t channel) {
  memset(dma_stage, 0, sizeof dma_stage);
  while (!player_dma_prefill_complete()) {
    uint32_t remaining = dma_pending.capacity_bytes -
                         atomic_load(&dma_pending.bytes);
    size_t requested = remaining < dma_pending.descriptor_bytes
                           ? remaining : dma_pending.descriptor_bytes;
    size_t written = 0;
    if (i2s_channel_preload_data(channel, dma_stage, requested,
                                 &written) != ESP_OK || !written ||
        written > requested) return ESP_FAIL;
    player_dma_pending_accept(&dma_pending, written);
  }
  dma_prefill_padded = true;
  return ESP_OK;
}

static TickType_t player_prefill_wait_ticks(int64_t pad_at_us) {
  int64_t remaining = pad_at_us - esp_timer_get_time();
  if (remaining <= 0) return 0;
  int64_t wait_ms = (remaining + 999) / 1000;
  if (wait_ms > 20) wait_ms = 20;
  TickType_t ticks = pdMS_TO_TICKS(wait_ms);
  return ticks ? ticks : 1;
}

#ifndef POWER_OFF_DELAY_MS
#define POWER_OFF_DELAY_MS (10 * 60 * 1000)  // 10 minutes default
#endif

static bool s_audio_pwr_init_done = false;
static bool s_power_off_pending = false;
static TickType_t s_power_off_timer = 0;
static SemaphoreHandle_t s_power_mutex = NULL;
static uint32_t s_power_off_delay_ms = POWER_OFF_DELAY_MS;

static bool audio_power_init(void)
{
    if (s_audio_pwr_init_done) return true;

    // Create mutex for power state protection
    if (s_power_mutex == NULL) {
        s_power_mutex = xSemaphoreCreateMutex();
        if (s_power_mutex == NULL) {
            ESP_LOGE(TAG, "Failed to create power mutex");
            return false;
        }
    }

    if (audio_board_power_init() != ESP_OK) return false;
    led_manager_init(DLSHOME_IDLE_LED_GPIO, DLSHOME_PLAYBACK_LED_GPIO, true);
    led_manager_set_audio_state(LED_AUDIO_IDLE);

    xSemaphoreTake(s_power_mutex, portMAX_DELAY);
    s_power_off_pending = false;
    s_power_off_timer = 0;
    xSemaphoreGive(s_power_mutex);

    ESP_LOGI(TAG, "Audio power control initialized: AMP=%d, DAC=%d, PLAY_LED=%d, IDLE_LED=%d, Delay=%lums",
             DLSHOME_AMP_ENABLE_GPIO, DLSHOME_DAC_ENABLE_GPIO, DLSHOME_PLAYBACK_LED_GPIO, DLSHOME_IDLE_LED_GPIO, s_power_off_delay_ms);

    s_audio_pwr_init_done = true;
    return true;
}

static bool audio_power_up(void)
{
    xSemaphoreTake(s_power_mutex, portMAX_DELAY);

    // Cancel any pending power-off
    s_power_off_pending = false;
    s_power_off_timer = 0;

    xSemaphoreGive(s_power_mutex);

    ESP_LOGI(TAG, "Powering up audio system");

    if (audio_board_set_power(true) != ESP_OK) return false;
    led_manager_set_audio_state(LED_AUDIO_PLAYING);
    return true;
}

static inline void audio_power_down_immediate(void)
{
    if (!s_audio_pwr_init_done) return;

    ESP_LOGI(TAG, "Immediate power down of audio system");

    if (audio_board_set_power(false) != ESP_OK)
        ESP_LOGE(TAG, "Could not power down the audio output");
    led_manager_set_audio_state(LED_AUDIO_IDLE);

    xSemaphoreTake(s_power_mutex, portMAX_DELAY);
    s_power_off_pending = false;
    s_power_off_timer = 0;
    xSemaphoreGive(s_power_mutex);
}

static inline void audio_power_down_delayed(void)
{
    if (!s_audio_pwr_init_done) return;

    xSemaphoreTake(s_power_mutex, portMAX_DELAY);

    if (!s_power_off_pending) {
        s_power_off_pending = true;
        s_power_off_timer = xTaskGetTickCount();
        ESP_LOGI(TAG, "Scheduled power down in %lums", s_power_off_delay_ms);
    }

    xSemaphoreGive(s_power_mutex);
}

static inline void audio_power_check_timeout(void)
{
    if (!s_audio_pwr_init_done || !s_power_off_pending) return;

    xSemaphoreTake(s_power_mutex, portMAX_DELAY);

    if (s_power_off_pending) {
        TickType_t current_time = xTaskGetTickCount();
        TickType_t elapsed = current_time - s_power_off_timer;

        if (elapsed >= pdMS_TO_TICKS(s_power_off_delay_ms)) {
            // Timeout reached, power down now
            xSemaphoreGive(s_power_mutex); // Release before calling power down
            audio_power_down_immediate();
            return;
        }
    }

    xSemaphoreGive(s_power_mutex);
}

// Public function to set power-off delay
void audio_set_power_off_delay(uint32_t delay_ms)
{
    xSemaphoreTake(s_power_mutex, portMAX_DELAY);
    s_power_off_delay_ms = delay_ms;
    xSemaphoreGive(s_power_mutex);

    ESP_LOGI(TAG, "Power-off delay set to %lums", delay_ms);
}

static bool player_prepare_fragment(pcm_chunk_fragment_t *fragment,
                                    unsigned bits, unsigned gain_bps) {
  if (!fragment || !fragment->payload) return false;
  if (fragment->prepared) return true;
  if (!audio_pcm_apply_gain_scaled((uint8_t *)fragment->payload, fragment->size,
                                   bits, gain_bps)) return false;
  fragment->prepared = true;
  return true;
}

#if CONFIG_RELEASE_TELEMETRY
static audio_pcm_level_window_t player_level_window;

static void player_pcm_level_tick(uint32_t generation, bool end) {
  audio_pcm_level_report_t report;
  if (audio_pcm_level_window_tick(&player_level_window, generation,
                                  esp_timer_get_time() / 1000, end, &report))
    telemetry_pcm(false, report.end, report.generation, report.from_ms,
                  report.to_ms, report.level.samples, report.level.nonzero,
                  report.level.peak);
}
#endif

static bool player_prepare_fragment_measured(pcm_chunk_fragment_t *fragment,
                                             unsigned bits, unsigned gain_bps,
                                             uint32_t generation) {
#if !CONFIG_RELEASE_TELEMETRY
  (void)generation;
  return player_prepare_fragment(fragment, bits, gain_bps);
#else
  if (!fragment) return false;
  bool already_prepared = fragment->prepared;
  if (!player_prepare_fragment(fragment, bits, gain_bps)) return false;
  if (already_prepared) return true;
  player_pcm_level_tick(generation, false);
  if (!audio_pcm_level_packed(&player_level_window.level,
                               (const uint8_t *)fragment->payload,
                               fragment->size, bits)) return false;
  return true;
#endif
}

static esp_err_t player_emit_prepared(i2s_chan_handle_t channel,
                                      pcm_chunk_fragment_t *fragment,
                                      size_t *offset, bool preload,
                                      size_t limit) {
  if (!fragment || !fragment->prepared || !offset || *offset >= limit ||
      limit > fragment->size) return ESP_FAIL;
  if (atomic_load(&player_stop_requested)) return ESP_FAIL;
  size_t written = 0;
  size_t requested = limit - *offset;
  if (!preload && dma_pending.descriptor_bytes &&
      requested > dma_pending.descriptor_bytes)
    requested = dma_pending.descriptor_bytes;
  esp_err_t err = preload
      ? i2s_channel_preload_data(channel, fragment->payload + *offset,
                                 requested, &written)
      : i2s_channel_write(channel, fragment->payload + *offset,
                          requested, &written, pdMS_TO_TICKS(20));
  if (written > requested) return ESP_FAIL;
  if (written) {
    uint32_t before = atomic_load(&dma_pending.bytes);
    if (preload && (before > dma_pending.capacity_bytes ||
                    written > dma_pending.capacity_bytes - before))
      return ESP_FAIL;
    player_dma_pending_accept(&dma_pending, written);
    if (preload) {
      size_t left = written;
      while (left) {
        uint32_t index = before / dma_pending.descriptor_bytes;
        uint32_t room = dma_pending.descriptor_bytes -
                        before % dma_pending.descriptor_bytes;
        uint32_t count = left < room ? left : room;
        dma_initial_real[index] += count;
        before += count;
        left -= count;
      }
    }
  }
  if (!preload && written && pcmQueueFrameBytes) {
    size_t total = s_written_partial_bytes + written;
    atomic_fetch_add(&s_written_frames, total / pcmQueueFrameBytes);
    s_written_partial_bytes = total % pcmQueueFrameBytes;
  }
  if (written && offset == &fragment->output_offset) {
    // Only the player writes this counter; producers read it for queue budget.
    uint32_t held = atomic_load(&pcmHeldBytes);
    atomic_store(&pcmHeldBytes, held > written ? held - written : 0);
  }
  if (!preload && err == ESP_ERR_TIMEOUT) {
    *offset += written;
    return written > 0 ? ESP_OK : ESP_FAIL;
  }
  if (err != ESP_OK ||
      (!preload && written == 0)) return ESP_FAIL;
  *offset += written;
  return ESP_OK;
}

// Publish only complete descriptors. The ISR copies each slot into the DMA
// buffer that just completed; no task writes DMA while the channel runs.
static bool player_publish_stage(uint32_t real_bytes) {
  if (dma_stage_used != dma_pending.descriptor_bytes ||
      real_bytes > dma_stage_used) return false;
  int64_t deadline = esp_timer_get_time() + 20000;
  uint32_t tail = atomic_load_explicit(&dma_refill_tail, memory_order_relaxed);
  while (tail - atomic_load_explicit(&dma_refill_head, memory_order_acquire)
         == PLAYER_REFILL_SLOTS) {
    if (atomic_load(&dma_gap_scheduled) ||
        atomic_load(&player_stop_requested) ||
        esp_timer_get_time() >= deadline) return false;
    vTaskDelay(1);
  }
  if (atomic_load(&dma_gap_scheduled) || atomic_load(&player_stop_requested))
    return false;
  player_refill_slot_t *slot = &dma_refill_slots[tail % PLAYER_REFILL_SLOTS];
  memcpy(slot->data, dma_stage, dma_stage_used);
  slot->real_bytes = real_bytes;
  atomic_store_explicit(&dma_refill_tail, tail + 1, memory_order_release);
  dma_stage_used = 0;
  return !atomic_load(&dma_gap_scheduled);
}

static esp_err_t player_emit_staged(i2s_chan_handle_t channel,
                                    pcm_chunk_fragment_t *fragment,
                                    size_t *offset, size_t limit) {
  (void)channel;
  if (!fragment || !fragment->prepared || !offset || *offset >= limit ||
      limit > fragment->size || dma_pending.descriptor_bytes == 0 ||
      dma_pending.descriptor_bytes > sizeof dma_stage ||
      atomic_load(&dma_gap_scheduled) ||
      atomic_load(&player_stop_requested)) return ESP_FAIL;
  size_t room = dma_pending.descriptor_bytes - dma_stage_used;
  size_t copied = limit - *offset < room ? limit - *offset : room;
  memcpy(dma_stage + dma_stage_used, fragment->payload + *offset, copied);
  dma_stage_used += copied;
  atomic_fetch_add(&dma_staged_bytes, copied);
  *offset += copied;
  if (offset == &fragment->output_offset) {
    uint32_t held = atomic_load(&pcmHeldBytes);
    atomic_store(&pcmHeldBytes, held > copied ? held - copied : 0);
  }
  if (dma_stage_used != dma_pending.descriptor_bytes) return ESP_OK;
  return player_publish_stage(dma_stage_used) ? ESP_OK : ESP_FAIL;
}

static bool player_drain_stage_on_pause(void) {
  if (dma_stage_used) {
    uint32_t real = dma_stage_used;
    memset(dma_stage + real, 0, dma_pending.descriptor_bytes - real);
    dma_stage_used = dma_pending.descriptor_bytes;
    if (!player_publish_stage(real)) return false;
  }
  int64_t deadline = esp_timer_get_time() + 200000;
  while (!atomic_load(&player_stop_requested) &&
         (atomic_load(&dma_pending.bytes) ||
          atomic_load(&dma_refill_head) != atomic_load(&dma_refill_tail))) {
    if (esp_timer_get_time() >= deadline) return false;
    vTaskDelay(1);
  }
  return !atomic_load(&player_stop_requested);
}

// A partial descriptor must enter the refill queue before the next DMA
// callback. The idle path otherwise sleeps for a full packet interval and
// can lose a short final packet even while earlier descriptors are playing.
static bool player_publish_idle_tail(void) {
  if (!dma_stage_used) return true;
  uint32_t real = dma_stage_used;
  memset(dma_stage + real, 0, dma_pending.descriptor_bytes - real);
  dma_stage_used = dma_pending.descriptor_bytes;
  if (!player_publish_stage(real)) return false;
  dma_idle_tail_padded = true;
  return true;
}

static int32_t player_idle_tail_remaining_us(void) {
  uint32_t period_us = (uint32_t)((uint64_t)dma_pending.descriptor_bytes *
      1000000ULL / dma_pending.frame_bytes / dma_pending.sample_rate);
  uint32_t due = atomic_load_explicit(&dma_next_callback_us,
                                      memory_order_acquire);
  uint32_t queued = atomic_load_explicit(&dma_refill_tail,
                                         memory_order_acquire) -
                    atomic_load_explicit(&dma_refill_head,
                                         memory_order_acquire);
  return (int32_t)(due + queued * period_us -
                   (uint32_t)esp_timer_get_time());
}

static int64_t player_output_pending_us(void) {
  if (!dma_pending.frame_bytes || !dma_pending.sample_rate) return 0;
  return player_dma_pending_us(&dma_pending) +
         (int64_t)(atomic_load_explicit(&dma_staged_bytes,
                                       memory_order_acquire) /
                   dma_pending.frame_bytes) *
             1000000LL / dma_pending.sample_rate;
}

static inline size_t player_pcm_bytes_per_sample(i2s_data_bit_width_t bits) {
    return ((size_t)bits + 7U) / 8U;
}

static inline size_t player_pcm_bytes_per_frame(uint8_t channels,
                                                i2s_data_bit_width_t bits) {
    return (size_t)channels * player_pcm_bytes_per_sample(bits);
}

static inline i2s_mclk_multiple_t player_get_mclk_multiple(i2s_data_bit_width_t bits) {
    return (bits == I2S_DATA_BIT_WIDTH_24BIT) ? I2S_MCLK_MULTIPLE_384
                                              : I2S_MCLK_MULTIPLE_256;
}

// Debug function for audio data
static void debug_audio_data(const char* tag, int16_t *data, size_t count) {
    int16_t min = 32767, max = -32768;
    for (size_t i = 0; i < count && i < 100; i++) { // Check first 100 samples
        if (data[i] < min) min = data[i];
        if (data[i] > max) max = data[i];
    }
    ESP_LOGI(tag, "Audio range: min=%d, max=%d, peak-to-peak=%d", min, max, max-min);
}

// --- /Audio power control ---
#include "snapcast.h"

#include "soc/soc_caps.h"
#if SOC_APLL_SUPPORTED
#include "esp_private/rtc_clk.h"
#endif

#define USE_SAMPLE_INSERTION CONFIG_USE_SAMPLE_INSERTION

#if USE_SAMPLE_INSERTION
// Declarations for sample insertion (implementation provided elsewhere)
void sample_insertion_reset(void);
void sample_insertion_feed(int32_t age_us);
bool sample_insertion_should_insert(int16_t *n);
#else
static inline void sample_insertion_reset(void) {}
static inline void sample_insertion_feed(int32_t age_us) { (void)age_us; }
static inline bool sample_insertion_should_insert(int16_t *n) { (void)n; return false; }
#endif

#define SYNC_TASK_PRIORITY (configMAX_PRIORITIES - 1)
#define SYNC_TASK_CORE_ID 1  // tskNO_AFFINITY

// TAG is now defined at the top

#if USE_SAMPLE_INSERTION

#define INSERT_SAMPLES 1

const uint32_t SHORT_OFFSET = 128;
const uint32_t MINI_OFFSET = 64;

#define USE_BIG_DMA_BUFFER 1

#else
const uint32_t SHORT_OFFSET = 2;
const uint32_t MINI_OFFSET = 1;
#endif

/**
 * @brief Pre define APLL parameters, save compute time. They are calculated in
 * player_setup_i2s() | bits_per_sample | rate | sdm0 | sdm1 | sdm2 | odir
 *
 * apll_freq = xtal_freq * (4 + sdm2 + sdm1/256 + sdm0/65536)/((o_div + 2) * 2)
 * I2S bit clock is (apll_freq / 16)
 */
static uint32_t apll_normal_predefine[6] = {0, 0, 0, 0, 0, 0};
static uint32_t apll_corr_predefine[][6] = {{0, 0, 0, 0, 0, 0},
                                            {0, 0, 0, 0, 0, 0}};

static SemaphoreHandle_t latencyBufSemaphoreHandle = NULL;

static bool latencyBuffFull = 0;

static gptimer_handle_t gptimer = NULL;

static sMedianFilter_t latencyMedianFilter;
static sMedianNode_t latencyMedianLong[LATENCY_MEDIAN_FILTER_LEN];

static sMedianFilter_t shortMedianFilter;
static sMedianNode_t shortMedianBuffer[SHORT_BUFFER_LEN];

static sMedianFilter_t miniMedianFilter;
static sMedianNode_t miniMedianBuffer[MINI_BUFFER_LEN];

static int64_t latencyToServer = 0;

static int8_t currentDir = 0;  //!< current apll direction, see apll_adjust()

// Catch-up death-spiral detection: if incoming chunks stay hopelessly late
// for a sustained period, the backlog lives in TCP/server buffers and the
// only cure is reconnecting the stream socket (server then resumes live).
static int64_t s_lateSinceUs = 0;      // first late event of current episode
static int64_t s_lastLateUs = 0;       // most recent late event
static portMUX_TYPE s_lateMux = portMUX_INITIALIZER_UNLOCKED;
#define PLAYER_STALL_EPISODE_GAP_US 2000000LL  // 2s without late = episode over
#define PLAYER_STALL_TRIGGER_US 5000000LL      // 5s sustained late = stalled

static void player_note_late_chunks(int64_t age) {
  (void)age;
  int64_t nowUs = esp_timer_get_time();

  portENTER_CRITICAL(&s_lateMux);
  if ((s_lastLateUs == 0) ||
      ((nowUs - s_lastLateUs) > PLAYER_STALL_EPISODE_GAP_US)) {
    s_lateSinceUs = nowUs;  // new episode
  }
  s_lastLateUs = nowUs;
  portEXIT_CRITICAL(&s_lateMux);
}

static void player_note_synced(void) {
  portENTER_CRITICAL(&s_lateMux);
  s_lateSinceUs = 0;
  s_lastLateUs = 0;
  portEXIT_CRITICAL(&s_lateMux);
}

bool player_playback_is_stalled(void) {
  int64_t nowUs = esp_timer_get_time();
  int64_t lateSinceUs, lastLateUs;

  portENTER_CRITICAL(&s_lateMux);
  lateSinceUs = s_lateSinceUs;
  lastLateUs = s_lastLateUs;
  portEXIT_CRITICAL(&s_lateMux);

  if (lateSinceUs == 0 || lastLateUs == 0) {
    return false;
  }

  // episode must still be active AND have lasted long enough
  return ((nowUs - lastLateUs) <= PLAYER_STALL_EPISODE_GAP_US) &&
         ((nowUs - lateSinceUs) >= PLAYER_STALL_TRIGGER_US);
}

static QueueHandle_t pcmChkQHdl = NULL;
static uint64_t pcmQueuedFrames = 0;
static uint64_t pcmQueueBudgetFrames = 0;
static uint64_t pcmQueueHighWaterFrames = 0;
static int64_t lastTimeErrorUs;
static int lastCorrection;
static unsigned lastResyncReason; // 1=late start, 2=empty queue, 3=timing, 4=I2S
static unsigned queuePauseCount;

static TaskHandle_t playerTaskHandle = NULL;

static QueueHandle_t snapcastSettingQueueHandle = NULL;

static uint32_t i2sDmaBufCnt;
static uint32_t i2sDmaBufMaxLen;

static SemaphoreHandle_t playerPcmQueueMux = NULL;

static SemaphoreHandle_t snapcastSettingsMux = NULL;
static SemaphoreHandle_t outputControlMux = NULL;
static uint32_t output_generation;
static bool output_requires_resync;
static atomic_bool local_enabled = ATOMIC_VAR_INIT(true);
static uint8_t local_trim = 100;
static bool local_discard_pending;
static atomic_bool player_stopped = ATOMIC_VAR_INIT(false);
static atomic_bool player_ready = ATOMIC_VAR_INIT(false);
static atomic_bool player_local_started = ATOMIC_VAR_INIT(false);
static atomic_uint player_ready_generation = ATOMIC_VAR_INIT(0);
static uint32_t player_expected_generation;
static bool player_accept_initial_generation;
static snapcastSetting_t currentSnapcastSetting;

// Called only by the player task. Queue counters are sampled without waiting.
static void monitor_system_health(const snapcastSetting_t *setting) {
  static int64_t last_log_ms;
  static uint32_t last_dma_fed_frames;
  static uint32_t last_dma_completed_frames;
  static uint64_t transmitted_frames;
  uint32_t fed = atomic_load(&dma_fed_frames);
  atomic_fetch_add(&s_written_frames, fed - last_dma_fed_frames);
  last_dma_fed_frames = fed;
  // ISR counters intentionally remain 32-bit. Modulo subtraction extends
  // them across wrap without requiring a 64-bit atomic operation in ISR.
  uint32_t completed = atomic_load(&dma_completed_frames);
  transmitted_frames += (uint32_t)(completed - last_dma_completed_frames);
  atomic_store(&s_transmitted_frames, transmitted_frames);
  last_dma_completed_frames = completed;
  int64_t now_ms = esp_timer_get_time() / 1000;
#if CONFIG_RELEASE_TELEMETRY
  if (player_level_window.active)
    player_pcm_level_tick(setting->generation, false);
#endif
  if (now_ms - last_log_ms < 1000) return;
  last_log_ms = now_ms;
  uint64_t queued = 0, high_water = 0;
  uint32_t frame_bytes = 0;
  bool have_queue = false;
  if (playerPcmQueueMux && xSemaphoreTake(playerPcmQueueMux, 0) == pdTRUE) {
    queued = pcmQueuedFrames;
    high_water = pcmQueueHighWaterFrames;
    frame_bytes = pcmQueueFrameBytes;
    have_queue = true;
    xSemaphoreGive(playerPcmQueueMux);
  }
  uint64_t held = frame_bytes ? atomic_load(&pcmHeldBytes) / frame_bytes : 0;
  int64_t queue_ms = have_queue && setting->sr > 0
                         ? (int64_t)((queued + held) * 1000 / setting->sr) : -1;
  int64_t high_ms = have_queue && setting->sr > 0
                        ? (int64_t)(high_water * 1000 / setting->sr) : -1;
  static const char *const reasons[] = {
      "none", "late-start", "empty-queue", "timing", "i2s"};
  const char *reason = lastResyncReason < 5 ? reasons[lastResyncReason] : "unknown";
  ESP_LOGI(TAG,
           "progress codec=%d fmt=%ld:%d:%d decoder_progress=%llu written_frames=%llu transmitted_frames=%llu "
           "queue_ms=%lld queue_high_ms=%lld last_time_error_us=%lld correction=%d "
           "last_resync_reason=%s queue_pauses=%u queue_drops=%llu resync_dropped_frames=%llu resyncs=%llu "
           "dma_zero_scheduled=%u dma_underruns=%u task_count=%u heap=%u largest=%u",
           setting->codec, (long)setting->sr, setting->bits, setting->ch,
           (unsigned long long)atomic_load(&s_decoder_progress),
           (unsigned long long)atomic_load(&s_written_frames),
           (unsigned long long)transmitted_frames,
           (long long)queue_ms, (long long)high_ms,
           (long long)lastTimeErrorUs, lastCorrection, reason,
           queuePauseCount, (unsigned long long)atomic_load(&s_queue_drops),
           (unsigned long long)atomic_load(&s_resync_dropped_frames),
           (unsigned long long)atomic_load(&s_resyncs),
           (unsigned)atomic_load(&dma_zero_scheduled),
           (unsigned)atomic_load(&dma_underruns),
           (unsigned)uxTaskGetNumberOfTasks(),
           (unsigned)heap_caps_get_free_size(MALLOC_CAP_8BIT),
           (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_8BIT));
  telemetry_player(&(telemetry_player_t){
      .codec = setting->codec, .rate = setting->sr,
      .bits = setting->bits, .channels = setting->ch,
      .generation = setting->generation,
      .buffer_ms = setting->buf_ms,
      .decoded_frames = atomic_load(&s_decoder_progress),
      .written_frames = atomic_load(&s_written_frames),
      .transmitted_frames = transmitted_frames,
      .queue_drops = atomic_load(&s_queue_drops),
      .resync_dropped_frames = atomic_load(&s_resync_dropped_frames),
      .resyncs = atomic_load(&s_resyncs),
      .queue_ms = queue_ms, .queue_high_ms = high_ms,
      .time_error_us = lastTimeErrorUs, .correction = lastCorrection,
      .resync_reason = lastResyncReason, .queue_pauses = queuePauseCount,
      .dma_zero_scheduled = atomic_load(&dma_zero_scheduled),
      .dma_underruns = atomic_load(&dma_underruns),
      .task_count = uxTaskGetNumberOfTasks(),
      .heap = heap_caps_get_free_size(MALLOC_CAP_8BIT),
      .largest = heap_caps_get_largest_free_block(MALLOC_CAP_8BIT)});
}

static void tg0_timer_init(void);
static void tg0_timer_deinit(void);

static bool gpTimerRunning = false;

static void player_task(void *pvParameters);

static bool player_drain_queues_for_stop(void) {
  if (xSemaphoreTake(outputControlMux, pdMS_TO_TICKS(20)) != pdTRUE)
    return false;
  if (xSemaphoreTake(playerPcmQueueMux, pdMS_TO_TICKS(20)) != pdTRUE) {
    xSemaphoreGive(outputControlMux);
    return false;
  }
  pcm_chunk_message_t *queued = NULL;
  while (pcmChkQHdl != NULL &&
         xQueueReceive(pcmChkQHdl, &queued, 0) == pdTRUE) {
    if (queued != NULL) free_pcm_chunk(queued);
    queued = NULL;
  }
  pcmQueuedFrames = 0;
  xSemaphoreGive(playerPcmQueueMux);
  uint8_t pending_setting;
  while (snapcastSettingQueueHandle != NULL &&
         xQueueReceive(snapcastSettingQueueHandle, &pending_setting, 0) == pdTRUE) {
  }
  xSemaphoreGive(outputControlMux);
  return true;
}

extern esp_err_t audio_set_mute(bool mute);

static i2s_chan_handle_t tx_chan = NULL;  // IsavedAge2S tx channel handler
static bool i2sEnabled = false;

bool player_stop(uint32_t timeout_ms) {
  if (playerTaskHandle == NULL) return true;
  if (atomic_load(&player_stop_requested) && atomic_load(&player_stopped))
    return true;
  int64_t deadline = esp_timer_get_time() + (int64_t)timeout_ms * 1000;
  atomic_store(&player_ready, false);
  atomic_store(&player_stopped, false);
  atomic_store(&player_stop_muted, false);
  atomic_store(&player_stop_requested, true);
  xTaskNotifyGive(playerTaskHandle);
  while (xSemaphoreTake(outputControlMux, pdMS_TO_TICKS(20)) != pdTRUE) {
    if (esp_timer_get_time() >= deadline) return false;
  }
  esp_err_t mute_result = audio_set_mute(true);
  if (mute_result == ESP_OK) atomic_store(&player_stop_muted, true);
  xSemaphoreGive(outputControlMux);
  if (mute_result != ESP_OK) return false;
  while (!atomic_load(&player_stopped)) {
    if (esp_timer_get_time() >= deadline) return false;
    vTaskDelay(1);
  }
  return true;
}

bool player_resume(uint32_t next_generation) {
  int64_t deadline = esp_timer_get_time() + INT64_C(2000000);
  while (xSemaphoreTake(outputControlMux, pdMS_TO_TICKS(20)) != pdTRUE) {
    if (esp_timer_get_time() >= deadline) return false;
  }
  bool stopped = atomic_load(&player_stop_requested) &&
                 atomic_load(&player_stopped);
  if (stopped) {
    player_expected_generation = next_generation;
    player_accept_initial_generation = true;
    atomic_store(&player_ready, false);
    atomic_store(&player_stop_muted, false);
    atomic_store(&player_stop_requested, false);
  }
  xSemaphoreGive(outputControlMux);
  // Wait for the task to leave its stop loop before another stop can begin.
  while (stopped && atomic_load(&player_stopped)) {
    if (esp_timer_get_time() >= deadline) return false;
    vTaskDelay(1);
  }
  return stopped;
}

bool player_mute_output(void) {
  if (xSemaphoreTake(outputControlMux, pdMS_TO_TICKS(20)) != pdTRUE)
    return false;
  output_generation++;
  output_requires_resync = true;
  bool muted = audio_set_mute(true) == ESP_OK;
  xSemaphoreGive(outputControlMux);
  return muted;
}

bool player_wait_ready(uint32_t generation, uint32_t timeout_ms) {
  int64_t deadline = esp_timer_get_time() + (int64_t)timeout_ms * 1000;
  while (!atomic_load(&player_stop_requested)) {
    if (atomic_load(&player_ready) &&
        atomic_load(&player_ready_generation) == generation) return true;
    if (esp_timer_get_time() >= deadline) return false;
    vTaskDelay(1);
  }
  return false;
}

/**
 *
 */
esp_err_t my_i2s_channel_disable(i2s_chan_handle_t handle) {
  atomic_store(&dma_refill_active, false);
  if (tx_chan != NULL && i2sEnabled) {
    esp_err_t ret = i2s_channel_disable(handle);
    if (ret != ESP_OK) return ret;
    i2sEnabled = false;
  }
  int64_t deadline = esp_timer_get_time() + 20000;
  while (atomic_load(&dma_isr_inflight)) {
    if (esp_timer_get_time() >= deadline) return ESP_ERR_TIMEOUT;
    vTaskDelay(1);
  }
  atomic_store(&dma_pending.bytes, 0);
  s_written_partial_bytes = 0;
  atomic_store(&dma_drained, false);
  atomic_store(&dma_gap_scheduled, false);
  atomic_store(&dma_refill_head, 0);
  atomic_store(&dma_refill_tail, 0);
  atomic_store(&dma_staged_bytes, 0);
  dma_buffers_seen = 0;
  memset(dma_initial_real, 0, sizeof dma_initial_real);
  dma_prefill_padded = false;
  dma_idle_tail_padded = false;
  dma_stage_used = 0;
  return ESP_OK;
}

/**
 *
 */
esp_err_t my_i2s_channel_enable(i2s_chan_handle_t handle) {
  if (tx_chan == NULL) return ESP_ERR_INVALID_STATE;
  if (!i2sEnabled) {
    uint32_t real = 0;
    for (uint32_t i = 0; i < i2sDmaBufCnt; ++i)
      real += dma_initial_real[i];
    atomic_store(&dma_pending.bytes, real);
    uint32_t period_us = (uint32_t)((uint64_t)dma_pending.descriptor_bytes *
        1000000ULL / dma_pending.frame_bytes / dma_pending.sample_rate);
    atomic_store(&dma_next_callback_us,
                 (uint32_t)esp_timer_get_time() + period_us);
    atomic_store(&dma_refill_active, true);
    esp_err_t ret = i2s_channel_enable(handle);
    if (ret != ESP_OK) atomic_store(&dma_refill_active, false);
    if (ret == ESP_OK) i2sEnabled = true;
    return ret;
  }
  return ESP_OK;
}

/**
 *
 */
static esp_err_t player_setup_i2s(int i2sNum,
                                  snapcastSetting_t *setting) {
  player_dma_layout_t layout;
  if (setting->sr <= 0 || !player_dma_layout_plan(
          (uint32_t)setting->sr, setting->ch, setting->bits, &layout)) {
    ESP_LOGE(TAG, "Unsupported I2S DMA format");
    return ESP_ERR_INVALID_ARG;
  }
  i2s_mclk_multiple_t mclk_multiple = player_get_mclk_multiple(setting->bits);
  i2sDmaBufCnt = layout.dma_desc_num;
  i2sDmaBufMaxLen = layout.dma_frame_num;

  int fi2s_clk;

  // check i2s_set_get_apll_freq() how it is done
  fi2s_clk = 2 * setting->sr * (int)mclk_multiple;

  apll_normal_predefine[0] = setting->bits;
  apll_normal_predefine[1] = setting->sr;

#if SOC_APLL_SUPPORTED
  if (rtc_clk_apll_coeff_calc(
          fi2s_clk, &apll_normal_predefine[5], &apll_normal_predefine[2],
          &apll_normal_predefine[3], &apll_normal_predefine[4]) == 0) {
    ESP_LOGE(TAG, "ERROR, fi2s_clk");
  }

  #define UPPER_SR_SCALER 1.0001
  #define LOWER_SR_SCALER 0.9999

  apll_corr_predefine[0][0] = setting->bits;
  apll_corr_predefine[0][1] = setting->sr * UPPER_SR_SCALER;
  if (rtc_clk_apll_coeff_calc(
          fi2s_clk * UPPER_SR_SCALER, &apll_corr_predefine[0][5],
          &apll_corr_predefine[0][2], &apll_corr_predefine[0][3],
          &apll_corr_predefine[0][4]) == 0) {
    ESP_LOGE(TAG, "ERROR, fi2s_clk * %f", UPPER_SR_SCALER);
  }

  apll_corr_predefine[1][0] = setting->bits;
  apll_corr_predefine[1][1] = setting->sr * LOWER_SR_SCALER;
  if (rtc_clk_apll_coeff_calc(
          fi2s_clk * LOWER_SR_SCALER, &apll_corr_predefine[1][5],
          &apll_corr_predefine[1][2], &apll_corr_predefine[1][3],
          &apll_corr_predefine[1][4]) == 0) {
    ESP_LOGE(TAG, "ERROR, fi2s_clk * %f", LOWER_SR_SCALER);
  }
#else
  // ESP32-S3 path (no APLL): skip coeff calc and rely on standard I2S clocking.
  // If later code expects "APLL is configured", make sure it's gated with SOC_APLL_SUPPORTED too.
  (void)fi2s_clk;
  (void)setting;
  ESP_LOGW(TAG, "APLL not supported on this target; using standard I2S clock.");
#endif

  ESP_LOGI(TAG, "I2S DMA: %lu descriptors x %lu frames, %lu bytes internal",
           (unsigned long)i2sDmaBufCnt, (unsigned long)i2sDmaBufMaxLen,
           (unsigned long)layout.total_bytes);

  if (tx_chan) {
    esp_err_t ret = my_i2s_channel_disable(tx_chan);
    if (ret != ESP_OK) return ret;
    ret = i2s_del_channel(tx_chan);
    if (ret != ESP_OK) return ret;
    tx_chan = NULL;
    i2sEnabled = false;
  }
  player_dma_pending_reset(&dma_pending, layout.total_bytes,
                           layout.bytes_per_desc,
                           layout.bytes_per_frame, layout.sample_rate);
  atomic_store(&dma_drained, false);
  atomic_store(&dma_gap_scheduled, false);
  atomic_store(&dma_refill_head, 0);
  atomic_store(&dma_refill_tail, 0);
  atomic_store(&dma_staged_bytes, 0);
  dma_buffers_seen = 0;
  memset(dma_initial_real, 0, sizeof dma_initial_real);
  dma_prefill_padded = false;
  dma_idle_tail_padded = false;
  dma_stage_used = 0;

  const uint32_t dma_caps = MALLOC_CAP_INTERNAL | MALLOC_CAP_DMA | MALLOC_CAP_8BIT;
  const size_t free_dma = heap_caps_get_free_size(dma_caps);
  const size_t largest_dma = heap_caps_get_largest_free_block(dma_caps);
  ESP_LOGI(TAG, "DMA budget ring=%lu static_refill=%lu free=%lu largest=%lu",
           (unsigned long)layout.total_bytes,
           (unsigned long)(sizeof dma_refill_slots + sizeof dma_stage),
           (unsigned long)free_dma, (unsigned long)largest_dma);
  if (free_dma < (size_t)layout.total_bytes + PLAYER_DMA_RAM_RESERVE_BYTES ||
      largest_dma < layout.bytes_per_desc) {
    ESP_LOGE(TAG, "Insufficient internal DMA RAM: need %lu plus reserve, free %lu, largest %lu",
             (unsigned long)layout.total_bytes, (unsigned long)free_dma,
             (unsigned long)largest_dma);
    return ESP_ERR_NO_MEM;
  }

  i2s_chan_config_t tx_chan_cfg = {
      .id = i2sNum,
      .role = I2S_ROLE_MASTER,
      .dma_desc_num = i2sDmaBufCnt,
      .dma_frame_num = i2sDmaBufMaxLen,
      .auto_clear_before_cb = true,
      .auto_clear_after_cb = false,
  };
  esp_err_t ret = i2s_new_channel(&tx_chan_cfg, &tx_chan, NULL);
  if (ret != ESP_OK) return ret;

  board_i2s_pin_t pin_config0;
  get_i2s_pins(i2sNum, &pin_config0);

  i2s_std_clk_config_t i2s_clkcfg = {
      .sample_rate_hz = setting->sr,
      .clk_src =
      #ifdef CONFIG_IDF_TARGET_ESP32S3
          I2S_CLK_SRC_DEFAULT,
      #else
          I2S_CLK_SRC_APLL,
      #endif
      .mclk_multiple = mclk_multiple,
  };
  i2s_std_config_t tx_std_cfg = {
      .clk_cfg = i2s_clkcfg,
      .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(setting->bits,
                                                      I2S_SLOT_MODE_STEREO),
      .gpio_cfg =
          {
              .mclk = pin_config0.mck_io_num,
              .bclk = pin_config0.bck_io_num,
              .ws = pin_config0.ws_io_num,
              .dout = pin_config0.data_out_num,
              .din = pin_config0.data_in_num,
          },
  };

  ret = i2s_channel_init_std_mode(tx_chan, &tx_std_cfg);
  if (ret == ESP_OK) {
    i2s_chan_info_t info;
    ret = i2s_channel_get_info(tx_chan, &info);
    if (ret == ESP_OK && info.total_dma_buf_size != layout.total_bytes)
      ret = ESP_ERR_INVALID_SIZE;
  }
  if (ret == ESP_OK) {
    const i2s_event_callbacks_t callbacks = {.on_sent = player_dma_on_sent};
    ret = i2s_channel_register_event_callback(tx_chan, &callbacks, NULL);
  }
  if (ret != ESP_OK) {
    i2s_del_channel(tx_chan);
    tx_chan = NULL;
    return ret;
  }

  return ESP_OK;
}

/**
 *
 */
static int destroy_pcm_queue(QueueHandle_t *queueHandle) {
  int ret = pdPASS;
  pcm_chunk_message_t *chnk = NULL;

  xSemaphoreTake(playerPcmQueueMux, portMAX_DELAY);

  if (*queueHandle == NULL) {
    ret = pdPASS;
  } else {
    // free all allocated memory
    while (uxQueueMessagesWaiting(*queueHandle)) {
      ret = xQueueReceive(*queueHandle, &chnk, pdMS_TO_TICKS(2000));
      if (ret != pdFAIL) {
        if (chnk != NULL) {
          free_pcm_chunk(chnk);
        }
      }
    }

    // delete the queue
    vQueueDelete(*queueHandle);
    *queueHandle = NULL;

    ret = pdPASS;
  }
  pcmQueuedFrames = 0;
  pcmQueueBudgetFrames = 0;
  pcmQueueFrameBytes = 0;

  xSemaphoreGive(playerPcmQueueMux);

  return ret;
}

/**
 * ensure this is called after http_task was killed!
 */
int deinit_player(void) {
  if (!player_stop(2000)) {
    ESP_LOGE(TAG, "Player stop timed out; retaining live resources");
    return -1;
  }
  if (playerTaskHandle == NULL) {
    ESP_LOGW(TAG, "no sync task created?");
  } else {
    vTaskDelete(playerTaskHandle);
    playerTaskHandle = NULL;
  }

  if (snapcastSettingsMux != NULL) {
    vSemaphoreDelete(snapcastSettingsMux);
    snapcastSettingsMux = NULL;
  }
  if (outputControlMux != NULL) {
    vSemaphoreDelete(outputControlMux);
    outputControlMux = NULL;
  }
  if (snapcastSettingQueueHandle != NULL) {
    vQueueDelete(snapcastSettingQueueHandle);
    snapcastSettingQueueHandle = NULL;
  }

  destroy_pcm_queue(&pcmChkQHdl);

  if (playerPcmQueueMux != NULL) {
    vSemaphoreDelete(playerPcmQueueMux);
    playerPcmQueueMux = NULL;
  }

  if (latencyBufSemaphoreHandle == NULL) {
    ESP_LOGW(TAG, "no latency buffer semaphore created?");
  } else {
    vSemaphoreDelete(latencyBufSemaphoreHandle);
    latencyBufSemaphoreHandle = NULL;
  }

  tg0_timer_deinit();

  // Power down audio system immediately on deinit
  audio_power_down_immediate();

  // Clean up power mutex
  if (s_power_mutex != NULL) {
    vSemaphoreDelete(s_power_mutex);
    s_power_mutex = NULL;
  }

  ESP_LOGI(TAG, "deinit player done");

  return 0;
}

/**
 *  call before http task creation!
 */
int init_player(void) {
  bool enabled;
  uint8_t trim;
  if (device_store_playback_load(&enabled, &trim) != ESP_OK) return -1;
  local_enabled = enabled;
  local_trim = trim;
  // Remove unused variable 'ret'
  currentSnapcastSetting.buf_ms = 1000;
  currentSnapcastSetting.chkInFrames = 1152;
  currentSnapcastSetting.codec = NONE;
  currentSnapcastSetting.sr = 48000;  //was 48000
  currentSnapcastSetting.ch = 2;
  currentSnapcastSetting.bits = 16;  //was 16
  currentSnapcastSetting.muted = true;
  currentSnapcastSetting.volume = 50;

  if (snapcastSettingsMux == NULL) {
    snapcastSettingsMux = xSemaphoreCreateMutex();
  }
  if (outputControlMux == NULL) {
    outputControlMux = xSemaphoreCreateMutex();
  }
  if (snapcastSettingQueueHandle == NULL) {
    snapcastSettingQueueHandle = xQueueCreate(1, sizeof(uint8_t));
  }
  if (!snapcastSettingsMux || !outputControlMux ||
      !snapcastSettingQueueHandle) return -1;
  output_generation = 0;
  output_requires_resync = true;
  atomic_store(&player_stop_requested, false);
  atomic_store(&player_stop_muted, false);
  player_accept_initial_generation = false;
  atomic_store(&player_stopped, false);
  atomic_store(&player_ready, false);

  if (playerPcmQueueMux == NULL) {
    playerPcmQueueMux = xSemaphoreCreateMutex();
  }
  if (playerPcmQueueMux == NULL) return -1;

  // create semaphore for time diff buffer to server
  if (latencyBufSemaphoreHandle == NULL) {
    latencyBufSemaphoreHandle = xSemaphoreCreateMutex();
  }

  // init diff buff median filter
  latencyMedianFilter.numNodes = LATENCY_MEDIAN_FILTER_LEN;
  latencyMedianFilter.medianBuffer = latencyMedianLong;
  if (reset_latency_buffer() < 0) return -1;

  shortMedianFilter.numNodes = SHORT_BUFFER_LEN;
  shortMedianFilter.medianBuffer = shortMedianBuffer;
  MEDIANFILTER_Init(&shortMedianFilter);

  miniMedianFilter.numNodes = MINI_BUFFER_LEN;
  miniMedianFilter.medianBuffer = miniMedianBuffer;
  MEDIANFILTER_Init(&miniMedianFilter);

  tg0_timer_init();

  // Initialize audio power control (will set default states)
  if (!audio_power_init()) return -1;

  if (playerTaskHandle == NULL) {
    ESP_LOGI(TAG, "Start player_task");
    atomic_store(&player_local_started, false);

    if (xTaskCreatePinnedToCore(player_task, "player", 2048 + 512, NULL,
                                SYNC_TASK_PRIORITY, &playerTaskHandle,
                                SYNC_TASK_CORE_ID) != pdPASS) return -1;
  }

  ESP_LOGI(TAG, "init player done");

  return 0;
}

bool player_wait_local_started(uint32_t timeout_ms) {
  TickType_t start = xTaskGetTickCount();
  TickType_t limit = pdMS_TO_TICKS(timeout_ms);
  while (!atomic_load(&player_local_started)) {
    if (xTaskGetTickCount() - start >= limit) return false;
    vTaskDelay(pdMS_TO_TICKS(10));
  }
  return true;
}

/**
 *
 */
int8_t player_set_snapcast_settings(snapcastSetting_t *setting) {
  int8_t ret = pdPASS;

  xSemaphoreTake(snapcastSettingsMux, portMAX_DELAY);

  memcpy(&currentSnapcastSetting, setting, sizeof(snapcastSetting_t));

  xSemaphoreGive(snapcastSettingsMux);

  return ret;
}

/**
 *
 */
int8_t player_get_snapcast_settings(snapcastSetting_t *setting) {
  int8_t ret = pdPASS;

  xSemaphoreTake(snapcastSettingsMux, portMAX_DELAY);

  memcpy(setting, &currentSnapcastSetting, sizeof(snapcastSetting_t));

  xSemaphoreGive(snapcastSettingsMux);

  return ret;
}

static unsigned player_effective_gain_bps_locked(const snapcastSetting_t *server) {
  return local_enabled ? server->volume * local_trim : 0;
}

static unsigned player_effective_volume_locked(const snapcastSetting_t *server) {
  return player_effective_gain_bps_locked(server) / 100U;
}

static unsigned player_get_effective_gain_bps(void) {
  snapcastSetting_t server;
  xSemaphoreTake(outputControlMux, portMAX_DELAY);
  player_get_snapcast_settings(&server);
  unsigned gain_bps = player_effective_gain_bps_locked(&server);
  xSemaphoreGive(outputControlMux);
  return gain_bps;
}

esp_err_t player_set_local_controls(bool enabled, uint8_t trim_percent) {
  if (trim_percent > 100) return ESP_ERR_INVALID_ARG;
  if (!outputControlMux || !playerTaskHandle) return ESP_ERR_INVALID_STATE;
  // The HTTPS server owns writes. NVS can block, so it runs outside the audio lock.
  esp_err_t err = device_store_playback_save(enabled, trim_percent);
  if (err != ESP_OK) return err;
  xSemaphoreTake(outputControlMux, portMAX_DELAY);
  esp_err_t mute_err = ESP_OK;
  if (local_enabled != enabled || local_trim != trim_percent) {
    local_enabled = enabled;
    local_trim = trim_percent;
    local_discard_pending = true;
    output_generation++;
    output_requires_resync = true;
    mute_err = audio_set_mute(true);
  } else if (!enabled || trim_percent == 0) {
    mute_err = audio_set_mute(true);
    if (mute_err != ESP_OK) {
      local_discard_pending = true;
      output_generation++;
      output_requires_resync = true;
    }
  }
  xSemaphoreGive(outputControlMux);
  return mute_err;
}

void player_set_connected(bool connected) {
  atomic_store(&s_server_connected, connected);
}

void player_get_status_snapshot(player_status_snapshot_t *status) {
  if (!status) return;
  memset(status, 0, sizeof(*status));
  status->local_enabled = true;
  status->local_trim = 100;
  status->effective_muted = true;
  status->connected = atomic_load(&s_server_connected);
  status->ready = atomic_load(&player_ready);
  status->transmitted_frames = atomic_load(&s_transmitted_frames);
  if (!outputControlMux || !snapcastSettingsMux) {
    device_store_playback_load(&status->local_enabled, &status->local_trim);
    return;
  }
  xSemaphoreTake(outputControlMux, portMAX_DELAY);
  snapcastSetting_t server;
  player_get_snapcast_settings(&server);
  status->local_enabled = local_enabled;
  status->local_trim = local_trim;
  status->server_muted = server.muted;
  status->server_volume = server.volume;
  status->effective_volume = player_effective_volume_locked(&server);
  status->effective_gain_bps = player_effective_gain_bps_locked(&server);
  status->effective_muted = server.muted || !local_enabled || local_trim == 0 || server.volume == 0;
  status->codec = server.codec;
  status->sample_rate = server.sr;
  status->channels = server.ch;
  status->bits = server.bits;
  if (playerPcmQueueMux && xSemaphoreTake(playerPcmQueueMux, pdMS_TO_TICKS(20)) == pdTRUE) {
    status->queued_frames = pcmQueuedFrames +
        (pcmQueueFrameBytes ? atomic_load(&pcmHeldBytes) / pcmQueueFrameBytes : 0);
    xSemaphoreGive(playerPcmQueueMux);
  }
  xSemaphoreGive(outputControlMux);
}

/**
 *
 */
int32_t player_latency_insert(int64_t newValue) {
  int64_t medianValue;

  medianValue = MEDIANFILTER_Insert(&latencyMedianFilter, newValue);
  if (xSemaphoreTake(latencyBufSemaphoreHandle, pdMS_TO_TICKS(0)) == pdTRUE) {
    if (MEDIANFILTER_isFull(&latencyMedianFilter, LATENCY_MEDIAN_FILTER_FULL)) {
      latencyBuffFull = true;

      //      ESP_LOGI(TAG, "(full) latency median: %lldus", medianValue);
    }
    //    else {
    //      ESP_LOGI(TAG, "(not full) latency median: %lldus", medianValue);
    //    }

#if LATENCY_MEDIAN_AVG_DIVISOR
    // ESP_LOGI(TAG, "actual latency median: %lldus", medianValue);
    //    medianValue = MEDIANFILTER_get_median(&latencyMedianFilter,
    //    ceil((float)LATENCY_MEDIAN_FILTER_LEN /
    //    (float)LATENCY_MEDIAN_AVG_DIVISOR));
    medianValue = MEDIANFILTER_get_median(&latencyMedianFilter, 32);
// ESP_LOGI(TAG, "avg latency median: %lldus", medianValue);
#endif

    latencyToServer = medianValue;

    xSemaphoreGive(latencyBufSemaphoreHandle);
  } else {
    ESP_LOGW(TAG, "couldn't set latencyToServer = medianValue");
  }

  return 0;
}

/**
 *
 */
static int32_t player_send_snapcast_setting_internal(const snapcastSetting_t *requested,
                                                     bool format_only,
                                                     bool controls_only) {
  snapcastSetting_t curSet;
  snapcastSetting_t effective;
  snapcastSetting_t *setting = &effective;
  uint8_t settingChanged = 1;

  if (!requested || !outputControlMux ||
      !snapcastSettingsMux || playerTaskHandle == NULL ||
      snapcastSettingQueueHandle == NULL) {
    return pdFAIL;
  }
  xSemaphoreTake(outputControlMux, portMAX_DELAY);
  if (atomic_load(&player_stop_requested)) {
    xSemaphoreGive(outputControlMux);
    return pdFAIL;
  }
  player_get_snapcast_settings(&curSet);
  if (format_only) {
    if (curSet.generation != requested->generation || curSet.buf_ms == 0) {
      xSemaphoreGive(outputControlMux);
      return pdFAIL;
    }
    effective = curSet;
    effective.codec = requested->codec;
    effective.sr = requested->sr;
    effective.ch = requested->ch;
    effective.bits = requested->bits;
    effective.chkInFrames = requested->chkInFrames;
  } else if (controls_only) {
    if (requested->generation == curSet.generation) {
      effective = curSet;
      effective.buf_ms = requested->buf_ms;
      effective.cDacLat_ms = requested->cDacLat_ms;
      effective.muted = requested->muted;
      effective.volume = requested->volume;
    } else if (player_accept_initial_generation &&
               requested->generation == player_expected_generation) {
      // The coordinator is publishing the first controls of a new stream.
      effective = *requested;
    } else {
      xSemaphoreGive(outputControlMux);
      return pdFAIL;
    }
  } else {
    effective = *requested;
  }
  if (setting->sr > 0 && setting->ch > 0 && setting->bits > 0 &&
      setting->chkInFrames > 0 && setting->buf_ms > 0) {
    player_dma_layout_t layout;
    uint32_t entries;
    if (!player_dma_layout_plan(setting->sr, setting->ch, setting->bits,
                                &layout) ||
        !player_pcm_queue_entries(&layout, setting->buf_ms,
                                  setting->chkInFrames, &entries)) {
      ESP_LOGE(TAG, "Unsupported Snapcast format: %ld Hz, %u bits, %u channels, "
                   "%lu ms buffer, %lu frames per chunk",
               (long)setting->sr, (unsigned)setting->bits, (unsigned)setting->ch,
               (unsigned long)setting->buf_ms, (unsigned long)setting->chkInFrames);
      telemetry_event(TELEMETRY_UNSUPPORTED_STREAM, setting->buf_ms);
      if (setting->muted || player_effective_gain_bps_locked(setting) == 0)
        audio_set_mute(true);
      xSemaphoreGive(outputControlMux);
      return pdFAIL;
    }
  }
  if (setting->volume > 100) {
    xSemaphoreGive(outputControlMux);
    return pdFAIL;
  }

  if ((curSet.generation != setting->generation) ||
      (curSet.bits != setting->bits) || (curSet.buf_ms != setting->buf_ms) ||
      (curSet.ch != setting->ch) ||
      (curSet.chkInFrames != setting->chkInFrames) ||
      (curSet.codec != setting->codec) || (curSet.muted != setting->muted) ||
      (curSet.sr != setting->sr) || (curSet.volume != setting->volume) ||
      (curSet.cDacLat_ms != setting->cDacLat_ms)) {
    if (player_set_snapcast_settings(setting) != pdPASS) {
      xSemaphoreGive(outputControlMux);
      return pdFAIL;
    }
    if (atomic_load(&player_stop_requested)) {
      player_set_snapcast_settings(&curSet);
      xSemaphoreGive(outputControlMux);
      return pdFAIL;
    }
    if (curSet.muted != setting->muted || curSet.volume != setting->volume) {
      if (curSet.muted || curSet.volume == 0 || setting->muted ||
          setting->volume == 0) {
        output_generation++;
        output_requires_resync = true;
      }
    }
    // check if it is only volume / mute related setting, which is handled by
    // http_get_task()
    if ((((curSet.muted != setting->muted) ||
          (curSet.volume != setting->volume)) &&
         ((curSet.generation == setting->generation) &&
          (curSet.bits == setting->bits) &&
          (curSet.buf_ms == setting->buf_ms) && (curSet.ch == setting->ch) &&
          (curSet.chkInFrames == setting->chkInFrames) &&
          (curSet.codec == setting->codec) && (curSet.sr == setting->sr) &&
          (curSet.cDacLat_ms == setting->cDacLat_ms))) == false) {
      // notify needed
      if (xQueueOverwrite(snapcastSettingQueueHandle, &settingChanged) != pdPASS) {
        ESP_LOGE(TAG,
                 "player_send_snapcast_setting: couldn't notify "
                 "snapcast setting");
        xSemaphoreGive(outputControlMux);
        return pdFAIL;
      }
      atomic_store(&player_ready, false);
    }
  }

  if (setting->muted || player_effective_gain_bps_locked(setting) == 0) {
    if (audio_set_mute(true) != ESP_OK) {
      xSemaphoreGive(outputControlMux);
      return pdFAIL;
    }
  }
  if (player_accept_initial_generation &&
      setting->generation == player_expected_generation)
    player_accept_initial_generation = false;
  xSemaphoreGive(outputControlMux);
  return pdPASS;
}

int32_t player_send_snapcast_setting(snapcastSetting_t *setting) {
  return player_send_snapcast_setting_internal(setting, false, false);
}

int32_t player_send_snapcast_format(const snapcastSetting_t *format) {
  return player_send_snapcast_setting_internal(format, true, false);
}

int32_t player_send_snapcast_controls(const snapcastSetting_t *controls) {
  return player_send_snapcast_setting_internal(controls, false, true);
}

static bool player_authorize_unmute(uint32_t prefill_generation) {
  snapcastSetting_t latest;
  xSemaphoreTake(outputControlMux, portMAX_DELAY);
  player_get_snapcast_settings(&latest);
  bool allowed = !atomic_load(&player_stop_requested) &&
                 prefill_generation == output_generation &&
                 !output_requires_resync && !latest.muted &&
                 player_effective_gain_bps_locked(&latest) > 0 &&
                 !atomic_load(&dma_gap_scheduled) &&
                 !atomic_load(&dma_drained);
  if (allowed) {
    allowed = audio_set_mute(false) == ESP_OK;
    if (allowed) output_requires_resync = false;
  } else if (prefill_generation != output_generation) {
    output_requires_resync = true;
  }
  xSemaphoreGive(outputControlMux);
  return allowed;
}

static esp_err_t player_recover_output_failure(int *initial_sync) {
  atomic_fetch_add(&s_resyncs, 1);
  xSemaphoreTake(outputControlMux, portMAX_DELAY);
  audio_set_mute(true);
  output_requires_resync = true;
  xSemaphoreGive(outputControlMux);
  audio_power_down_delayed();
  *initial_sync = 0;
  return my_i2s_channel_disable(tx_chan);
}

static esp_err_t player_reset_output_for_control(snapcastSetting_t *setting,
                                                 pcm_chunk_message_t **held,
                                                 int *initial_sync) {
  xSemaphoreTake(outputControlMux, portMAX_DELAY);
  if (!output_requires_resync) {
    xSemaphoreGive(outputControlMux);
    return ESP_OK;
  }
  uint32_t generation = output_generation;
  bool discard = local_discard_pending;
  esp_err_t mute_result = audio_set_mute(true);
  xSemaphoreGive(outputControlMux);
  if (my_i2s_channel_disable(tx_chan) != ESP_OK) return ESP_FAIL;
  if (mute_result != ESP_OK) return mute_result;
  if (discard && playerPcmQueueMux) {
    xSemaphoreTake(playerPcmQueueMux, portMAX_DELAY);
    pcm_chunk_message_t *queued;
    while (pcmChkQHdl && xQueueReceive(pcmChkQHdl, &queued, 0) == pdTRUE)
      if (queued) free_pcm_chunk(queued);
    pcmQueuedFrames = 0;
    xSemaphoreGive(playerPcmQueueMux);
  }
  if (*held) {
    free_pcm_chunk(*held);
    *held = NULL;
    atomic_store(&pcmHeldBytes, 0);
  }
  *initial_sync = 0;
  if (player_setup_i2s(I2S_NUM_0, setting) != ESP_OK) return ESP_FAIL;

  xSemaphoreTake(outputControlMux, portMAX_DELAY);
  if (output_generation == generation) {
    output_requires_resync = false;
    local_discard_pending = false;
  }
  xSemaphoreGive(outputControlMux);
  return ESP_OK;
}

/**
 *
 */
int32_t reset_latency_buffer(void) {
  // init diff buff median filter
  if (MEDIANFILTER_Init(&latencyMedianFilter) < 0) {
    ESP_LOGE(TAG, "reset_diff_buffer: couldn't init median filter long. STOP");

    return -2;
  }

  if (latencyBufSemaphoreHandle == NULL) {
    ESP_LOGE(TAG, "reset_diff_buffer: latencyBufSemaphoreHandle == NULL");

    return -2;
  }

  if (xSemaphoreTake(latencyBufSemaphoreHandle, portMAX_DELAY) == pdTRUE) {
    latencyBuffFull = false;
    latencyToServer = 0;

    xSemaphoreGive(latencyBufSemaphoreHandle);
  } else {
    ESP_LOGW(TAG, "reset_diff_buffer: can't take semaphore");

    return -1;
  }

  return 0;
}

/**
 *
 */
int32_t latency_buffer_full(bool *is_full, TickType_t wait) {
  if (!is_full) {
    return -3;
  }

  if (latencyBufSemaphoreHandle == NULL) {
    ESP_LOGE(TAG, "latency_buffer_full: latencyBufSemaphoreHandle == NULL");

    return -2;
  }

  if (xSemaphoreTake(latencyBufSemaphoreHandle, wait) == pdFALSE) {
    ESP_LOGW(TAG, "latency_buffer_full: can't take semaphore");

    return -1;
  }

  *is_full = latencyBuffFull;

  xSemaphoreGive(latencyBufSemaphoreHandle);

  return 0;
}

/**
 *
 */
int32_t get_diff_to_server(int64_t *tDiff) {
  static int64_t lastDiff = 0;

  if (latencyBufSemaphoreHandle == NULL) {
    ESP_LOGE(TAG, "get_diff_to_server: latencyBufSemaphoreHandle == NULL");

    return -2;
  }

  if (xSemaphoreTake(latencyBufSemaphoreHandle, 0) == pdFALSE) {
    *tDiff = lastDiff;

    // ESP_LOGW(TAG,
    //          "get_diff_to_server: can't take semaphore. Old diff retrieved");

    return -1;
  }

  *tDiff = latencyToServer;
  lastDiff = latencyToServer;  // store value, so we can return a value if
                               // semaphore couldn't be taken

  xSemaphoreGive(latencyBufSemaphoreHandle);

  return 0;
}

/**
 *
 */
int32_t server_now(int64_t *sNow, int64_t *diff2Server) {
  int64_t diff, now;

  if (sNow == NULL) {
    return -2;
  }

  now = esp_timer_get_time();

  if (get_diff_to_server(&diff) == -1) {
    // ESP_LOGW(TAG,
    //          "server_now: can't get current diff to server. Retrieved old
    //          one");
  }

  if (diff == 0) {
    // ESP_LOGW(TAG, "server_now: diff to server not initialized yet");

    return -1;
  }

  *sNow = now + diff;

  if (diff2Server) {
    *diff2Server = diff;
  }

  // ESP_LOGI(TAG, "now: %lldus", now);
  // ESP_LOGI(TAG, "diff: %lldus", diff);
  // ESP_LOGI(TAG, "serverNow: %lldus", *snow);

  return 0;
}

/*
 * Timer group0 ISR handler
 *
 * Note:
 * We don't call the timer API here because they are not declared with
 * IRAM_ATTR. If we're okay with the timer irq not being serviced while SPI
 * flash cache is disabled, we can allocate this interrupt without the
 * ESP_INTR_FLAG_IRAM flag and use the normal API.
 */
static bool IRAM_ATTR timer_group0_alarm_cb(
    gptimer_handle_t timer, const gptimer_alarm_event_data_t *edata,
    void *user_data) {
  // timer_spinlock_take(TIMER_GROUP_1);

  BaseType_t xHigherPriorityTaskWoken = pdFALSE;

  uint64_t timer_counter_value = edata->count_value;

  // Notify the task in the task's notification value.
  xTaskNotifyFromISR(playerTaskHandle, (uint32_t)timer_counter_value,
                     eSetValueWithOverwrite, &xHigherPriorityTaskWoken);

  return xHigherPriorityTaskWoken == pdTRUE;
}

/**
 *
 */
esp_err_t my_gptimer_stop(gptimer_handle_t timer) {
  if (gpTimerRunning == true) {
    esp_err_t err = gptimer_stop(timer);
    if (err == ESP_OK) gpTimerRunning = false;
    return err;
  }

  return ESP_OK;
}

/**
 *
 */
esp_err_t my_gptimer_start(gptimer_handle_t timer) {
  if (gpTimerRunning == false) {
    esp_err_t err = gptimer_start(timer);
    if (err == ESP_OK) gpTimerRunning = true;
    return err;
  }

  return ESP_OK;
}

static void tg0_timer_deinit(void) {
  //	timer_deinit(TIMER_GROUP_1, TIMER_1);
  if (gptimer) {
    ESP_ERROR_CHECK(my_gptimer_stop(gptimer));
    ESP_ERROR_CHECK(gptimer_disable(gptimer));
    ESP_ERROR_CHECK(gptimer_del_timer(gptimer));
    gptimer = NULL;
  }
}

/*
 *
 */
static void tg0_timer_init(void) {
  tg0_timer_deinit();

  // Select and initialize basic parameters of the timer
  gptimer_config_t timer_config = {
      .clk_src = GPTIMER_CLK_SRC_DEFAULT,
      .direction = GPTIMER_COUNT_UP,
      .resolution_hz = 1000000,  // 1MHz, 1 tick=1us
  };
  ESP_ERROR_CHECK(gptimer_new_timer(&timer_config, &gptimer));

  gptimer_event_callbacks_t cbs = {
      .on_alarm = timer_group0_alarm_cb,
  };
  ESP_ERROR_CHECK(gptimer_register_event_callbacks(gptimer, &cbs, NULL));

  ESP_LOGI(TAG, "enable initial sync timer");
  ESP_ERROR_CHECK(gptimer_enable(gptimer));
}

/**
 *
 */
static void tg0_timer1_start(uint64_t alarm_value) {
  //  timer_pause(TIMER_GROUP_1, TIMER_1);
  //  timer_set_alarm_value(TIMER_GROUP_1, TIMER_1, alarm_value);
  //  timer_set_counter_value(TIMER_GROUP_1, TIMER_1, 0);
  //  timer_set_alarm(TIMER_GROUP_1, TIMER_1, TIMER_ALARM_EN);
  //  timer_start(TIMER_GROUP_1, TIMER_1);

  if (gptimer) {
    my_gptimer_stop(gptimer);
    ESP_ERROR_CHECK(gptimer_set_raw_count(gptimer, 0));
    gptimer_alarm_config_t alarm_config1 = {
        .alarm_count = alarm_value,  // period
        .reload_count = 0,
        .flags.auto_reload_on_alarm = false,
    };
    ESP_ERROR_CHECK(gptimer_set_alarm_action(gptimer, &alarm_config1));
    ESP_ERROR_CHECK(my_gptimer_start(gptimer));
  }

  // ESP_LOGI(TAG, "started age timer");
}

// void rtc_clk_apll_enable(bool enable, uint32_t sdm0, uint32_t sdm1, uint32_t
// sdm2, uint32_t o_div); apll_freq = xtal_freq * (4 + sdm2 + sdm1/256 +
// sdm0/65536)/((o_div + 2) * 2) xtal == 40MHz on lyrat v4.3 I2S bit_clock =
// rate * (number of channels) * bits_per_sample
void adjust_apll(int8_t direction) {
  // Only define and use these variables for ESP32 with APLL support
#ifdef CONFIG_IDF_TARGET_ESP32
  int sdm0, sdm1, sdm2, o_div;

  // only change if necessary
  if (currentDir == direction) {
    return;
  }

  if (direction == 1) {
    // speed up
    sdm0 = apll_corr_predefine[0][2];
    sdm1 = apll_corr_predefine[0][3];
    sdm2 = apll_corr_predefine[0][4];
    o_div = apll_corr_predefine[0][5];
  } else if (direction == -1) {
    // slow down
    sdm0 = apll_corr_predefine[1][2];
    sdm1 = apll_corr_predefine[1][3];
    sdm2 = apll_corr_predefine[1][4];
    o_div = apll_corr_predefine[1][5];
  } else {
    // reset to normal playback speed
    sdm0 = apll_normal_predefine[2];
    sdm1 = apll_normal_predefine[3];
    sdm2 = apll_normal_predefine[4];
    o_div = apll_normal_predefine[5];

    direction = 0;
  }

  //  periph_rtc_apll_acquire();
  rtc_clk_apll_coeff_set(o_div, sdm0, sdm1, sdm2);
  // rtc_clk_apll_enable(1, sdm0, sdm1, sdm2, o_div);

  currentDir = direction;
#endif
}

/**
 *
 */
int8_t free_pcm_chunk_fragments(pcm_chunk_fragment_t *fragment) {
  if (fragment == NULL) {
    ESP_LOGE(TAG, "free_pcm_chunk_fragments() parameter Error");

    return -1;
  }

  while (fragment != NULL) {
    pcm_chunk_fragment_t *next = fragment->nextFragment;
    free(fragment->payload);
    free(fragment);
    fragment = next;
  }

  return 0;
}

/**
 *
 */
int8_t free_pcm_chunk(pcm_chunk_message_t *pcmChunk) {
  if (pcmChunk == NULL) {
    ESP_LOGE(TAG, "free_pcm_chunk() parameter Error");

    return -1;
  }

  free_pcm_chunk_fragments(pcmChunk->fragment);
  pcmChunk->fragment = NULL;  // was freed in free_pcm_chunk_fragments()

  free(pcmChunk);
  pcmChunk = NULL;

  return 0;
}

/**
 *
 */
int32_t allocate_pcm_chunk_memory_caps(pcm_chunk_message_t *pcmChunk,
                                       size_t bytes, uint32_t caps) {
  size_t largestFreeBlock, freeMem;
  int ret = -3;

  // we got valid memory for pcm_chunk_message_t
  // first we try to allocated 32 bit aligned memory for payload
  // check available memory first so we can decide if we need to fragment the
  // data
  if (caps != 0) {
    freeMem = heap_caps_get_free_size(caps);
    largestFreeBlock = heap_caps_get_largest_free_block(caps);
    if ((freeMem >= bytes) && (largestFreeBlock >= bytes)) {
      // ESP_LOGI(TAG, "32b f %d b %d", freeMem, largestFreeBlock);

      pcmChunk->fragment->payload = (char *)heap_caps_malloc(bytes, caps);
      if (pcmChunk->fragment->payload == NULL) {
        ESP_LOGE(
            TAG,
            "Failed to heap_caps_malloc(%u, %ld) memory for pcm chunk payload",
            bytes, caps);

        ret = -2;
      } else {
        pcmChunk->totalSize = bytes;
        pcmChunk->fragment->nextFragment = NULL;
        pcmChunk->fragment->size = bytes;

        ret = 0;
      }
    } else {
      // ESP_LOGE (TAG, "couldn't get memory to insert chunk of size %d, IRAM
      // freemem: %d blocksize %d", bytes, freeMem, largestFreeBlock);
    }
  } else {
    pcmChunk->fragment->payload = (char *)malloc(bytes);
    if (pcmChunk->fragment->payload == NULL) {
      ESP_LOGE(TAG, "Failed to malloc memory for pcm chunk payload");

      ret = -2;
    } else {
      pcmChunk->totalSize = bytes;
      pcmChunk->fragment->nextFragment = NULL;
      pcmChunk->fragment->size = bytes;

      ret = 0;
    }
  }

  return ret;
}

/**
 *
 */
int32_t allocate_pcm_chunk_memory(pcm_chunk_message_t **pcmChunk,
                                  size_t bytes) {
  if (pcmChunk == NULL) return -2;
  *pcmChunk = NULL;
  if (bytes == 0 || bytes > UINT32_MAX) return -2;

  *pcmChunk = (pcm_chunk_message_t *)calloc(1, sizeof(pcm_chunk_message_t));
  if (*pcmChunk == NULL) {
    ESP_LOGE(TAG, "Failed to allocate memory for pcm chunk message");

    return -2;
  }

  (*pcmChunk)->fragment =
      (pcm_chunk_fragment_t *)calloc(1, sizeof(pcm_chunk_fragment_t));
  if ((*pcmChunk)->fragment == NULL) {
    ESP_LOGE(TAG, "Failed to allocate memory for pcm chunk fragment");

    free_pcm_chunk(*pcmChunk);
    *pcmChunk = NULL;

    return -2;
  }

  int32_t ret = allocate_pcm_chunk_memory_caps(
      *pcmChunk, bytes, MALLOC_CAP_8BIT | MALLOC_CAP_SPIRAM);
  if (ret < 0) {
    free_pcm_chunk(*pcmChunk);
    *pcmChunk = NULL;
  }

  return ret;
}

/**
 *
 */
int32_t insert_pcm_chunk(pcm_chunk_message_t *pcmChunk) {
  if (pcmChunk == NULL) {
    ESP_LOGE(TAG, "Parameter Error");

    return -1;
  }

  if (!atomic_load(&local_enabled) ||
      atomic_load(&player_stop_requested) || !atomic_load(&player_ready) ||
      pcmChunk->generation != atomic_load(&player_ready_generation)) {
    free_pcm_chunk(pcmChunk);
    return -2;
  }

  bool isFull = false;
  int64_t deadline = esp_timer_get_time() + INT64_C(20000);
  int latency_result = latency_buffer_full(&isFull, pdMS_TO_TICKS(20));
  if (latency_result < 0 || !isFull ||
      atomic_load(&player_stop_requested)) {
    free_pcm_chunk(pcmChunk);

    //    ESP_LOGW(TAG, "%s: wait for initial latency measurement to finish",
    //    __func__);

    return -3;
  }

  int64_t remaining_us = deadline - esp_timer_get_time();
  TickType_t queue_wait = remaining_us > 0
                              ? pdMS_TO_TICKS((remaining_us + 999) / 1000)
                              : 0;
  if (xSemaphoreTake(playerPcmQueueMux, queue_wait) != pdTRUE) {
    free_pcm_chunk(pcmChunk);
    return -2;
  }
  if (!atomic_load(&local_enabled) ||
      atomic_load(&player_stop_requested) || !atomic_load(&player_ready) ||
      pcmChunk->generation != atomic_load(&player_ready_generation)) {
    free_pcm_chunk(pcmChunk);
    xSemaphoreGive(playerPcmQueueMux);
    return -2;
  }
  if (pcmChkQHdl == NULL || pcmQueueFrameBytes == 0 ||
      pcmChunk->totalSize % pcmQueueFrameBytes != 0) {
    free_pcm_chunk(pcmChunk);

    xSemaphoreGive(playerPcmQueueMux);

    return -2;
  }

  uint64_t incoming_frames = pcmChunk->totalSize / pcmQueueFrameBytes;
  if (incoming_frames == 0 || incoming_frames > pcmQueueBudgetFrames) {
    if (incoming_frames)
      atomic_fetch_add(&s_queue_drops, incoming_frames);
    free_pcm_chunk(pcmChunk);
    xSemaphoreGive(playerPcmQueueMux);
    return -2;
  }
  uint64_t held_frames =
      ((uint64_t)atomic_load(&pcmHeldBytes) + pcmQueueFrameBytes - 1U) /
      pcmQueueFrameBytes;
  uint64_t staged_frames =
      ((uint64_t)atomic_load(&dma_staged_bytes) + pcmQueueFrameBytes - 1U) /
      pcmQueueFrameBytes;
  while (pcmQueuedFrames + held_frames + staged_frames + incoming_frames > pcmQueueBudgetFrames ||
         uxQueueSpacesAvailable(pcmChkQHdl) == 0) {
    pcm_chunk_message_t *oldest = NULL;
    if (xQueueReceive(pcmChkQHdl, &oldest, 0) != pdTRUE) break;
    pcmQueuedFrames -= oldest->totalSize / pcmQueueFrameBytes;
    atomic_fetch_add(&s_queue_drops, oldest->totalSize / pcmQueueFrameBytes);
    free_pcm_chunk(oldest);
  }
  if (pcmQueuedFrames + held_frames + staged_frames + incoming_frames > pcmQueueBudgetFrames ||
      uxQueueSpacesAvailable(pcmChkQHdl) == 0) {
    atomic_fetch_add(&s_queue_drops, incoming_frames);
    free_pcm_chunk(pcmChunk);
    xSemaphoreGive(playerPcmQueueMux);
    return -2;
  }
  if (xQueueSend(pcmChkQHdl, &pcmChunk, 0) == pdTRUE) {
    pcmQueuedFrames += incoming_frames;
    uint64_t buffered = pcmQueuedFrames + held_frames + staged_frames;
    if (buffered > pcmQueueHighWaterFrames)
      pcmQueueHighWaterFrames = buffered;
    atomic_fetch_add(&s_decoder_progress, incoming_frames);
  } else {
    atomic_fetch_add(&s_queue_drops, incoming_frames);
    free_pcm_chunk(pcmChunk);
    xSemaphoreGive(playerPcmQueueMux);
    return -2;
  }

  xSemaphoreGive(playerPcmQueueMux);

  return 0;
}

static BaseType_t player_dequeue_pcm_chunk(pcm_chunk_message_t **chunk,
                                            TickType_t wait) {
  if (xSemaphoreTake(playerPcmQueueMux, wait) != pdTRUE)
    return pdFAIL;
  BaseType_t result = pcmChkQHdl ? xQueueReceive(pcmChkQHdl, chunk, 0)
                                : pdFAIL;
  if (result == pdTRUE && pcmQueueFrameBytes)
    pcmQueuedFrames -= (*chunk)->totalSize / pcmQueueFrameBytes;
  if (result == pdTRUE) atomic_store(&pcmHeldBytes, (*chunk)->totalSize);
  xSemaphoreGive(playerPcmQueueMux);
  return result;
}

// Keep a partial descriptor open for a contiguous next packet while there is
// still room ahead of the DMA refill. Three milliseconds cover scheduler and
// callback jitter; after that, publish silence only at the actual deadline.
#define PLAYER_PCM_WAIT 2
#define PLAYER_PCM_ERROR (-1)
static int player_receive_running_pcm(pcm_chunk_message_t **chunk) {
  BaseType_t received = player_dequeue_pcm_chunk(
      chunk, dma_stage_used ? 0 : pdMS_TO_TICKS(20));
  if (received == pdPASS) return pdPASS;
  if (dma_stage_used) {
    int32_t margin_us = player_idle_tail_remaining_us() - 3000;
    if (margin_us > 0) {
      uint32_t wait_ms = (uint32_t)margin_us / 1000U;
      if (wait_ms > 5U) wait_ms = 5U;
      vTaskDelay(pdMS_TO_TICKS(wait_ms ? wait_ms : 1U));
      return PLAYER_PCM_WAIT;
    }
    return player_publish_idle_tail() ? pdFAIL : PLAYER_PCM_ERROR;
  }
  vTaskDelay(pdMS_TO_TICKS(20));
  return pdFAIL;
}

int32_t pcm_chunk_queue_msg_waiting(void) {
  int ret = 0;

  xSemaphoreTake(playerPcmQueueMux, portMAX_DELAY);

  if (pcmChkQHdl) {
    ret = uxQueueMessagesWaiting(pcmChkQHdl);
  }

  xSemaphoreGive(playerPcmQueueMux);

  return ret;
}

/**
 *
 */
static void player_task(void *pvParameters) {
  pcm_chunk_message_t *chnk = NULL;
  int64_t serverNow = 0;
  int64_t age;
  BaseType_t ret;
  int64_t chkDur_us = 24000;
  uint32_t notifiedValue;
  snapcastSetting_t scSet;
  uint8_t scSetChgd = 0;
  uint64_t timer_val;
  int initialSync = 0;
  int64_t avg = 0;
  int dir = 0;
#if USE_SAMPLE_INSERTION
  int32_t dir_insert_sample = 0;
  int32_t insertedSamplesCounter = 0;
#endif
  int64_t buf_us = 0;
  pcm_chunk_fragment_t *fragment = NULL;
  bool gotSnapserverConfig = false;
  bool awaiting_pcm = false;
  int64_t clientDacLatency_us = 0;
  int64_t diff2Server = 0;
  uint32_t prefill_generation = 0;

  // Add power management variables
  TickType_t last_power_check = xTaskGetTickCount();
  const TickType_t power_check_interval = pdMS_TO_TICKS(1000); // Check every second

  memset(&scSet, 0, sizeof(snapcastSetting_t));

  ESP_LOGI(TAG, "started sync task");

  //  stats_init();

  initialSync = 0;

  if (audio_set_mute(true) != ESP_OK) {
    vTaskDelete(NULL);
    return;
  }
  audio_power_down_immediate();  // Ensure power is off at start
  atomic_store(&player_local_started, true);

  while (1) {
    if (atomic_load(&player_stop_requested)) {
#if CONFIG_RELEASE_TELEMETRY
      if (player_level_window.active)
        player_pcm_level_tick(scSet.generation, true);
#endif
      if (!atomic_load(&player_stop_muted)) {
        vTaskDelay(pdMS_TO_TICKS(20));
        continue;
      }
      if (my_gptimer_stop(gptimer) != ESP_OK ||
          my_i2s_channel_disable(tx_chan) != ESP_OK) {
        vTaskDelay(pdMS_TO_TICKS(20));
        continue;
      }
      if (chnk != NULL) {
        free_pcm_chunk(chnk);
        chnk = NULL;
        atomic_store(&pcmHeldBytes, 0);
      }
      if (!player_drain_queues_for_stop()) {
        vTaskDelay(pdMS_TO_TICKS(20));
        continue;
      }
      initialSync = 0;
      s_written_partial_bytes = 0;
      gotSnapserverConfig = false;
      atomic_store(&player_ready, false);
      player_note_synced();
      atomic_store(&player_stopped, true);
      while (atomic_load(&player_stop_requested))
        vTaskDelay(pdMS_TO_TICKS(10));
      atomic_store(&player_stopped, false);
      continue;
    }
    monitor_system_health(&scSet);
    // Check power timeout every second
    TickType_t current_time = xTaskGetTickCount();
    if (current_time - last_power_check >= power_check_interval) {
      audio_power_check_timeout();
      last_power_check = current_time;
    }

    // ESP_LOGW( TAG, "32b f %d b %d", heap_caps_get_free_size
    //(MALLOC_CAP_8BIT), heap_caps_get_largest_free_block (MALLOC_CAP_8BIT));
    // ESP_LOGW (TAG, "stack free: %d", uxTaskGetStackHighWaterMark(NULL));

    // check if we got changed setting available, if so we need to
    // reinitialize
    ret = xQueueReceive(snapcastSettingQueueHandle, &scSetChgd, 0);
    if (ret == pdTRUE) {
      snapcastSetting_t __scSet;

      player_get_snapcast_settings(&__scSet);

      if ((__scSet.buf_ms > 0) && (__scSet.chkInFrames > 0) &&
          (__scSet.sr > 0)) {
        player_dma_layout_t layout;
        uint32_t queue_entries;
        if (!player_dma_layout_plan(__scSet.sr, __scSet.ch, __scSet.bits,
                                     &layout) ||
            !player_pcm_queue_entries(&layout, __scSet.buf_ms,
                                       __scSet.chkInFrames, &queue_entries)) {
          ESP_LOGE(TAG, "Unsupported PCM format or buffering duration");
          player_recover_output_failure(&initialSync);
          continue;
        }
        bool format_changed = (scSet.generation != __scSet.generation) ||
                              (scSet.sr != __scSet.sr) ||
                              (scSet.bits != __scSet.bits) ||
                              (scSet.ch != __scSet.ch);
        buf_us = (int64_t)(__scSet.buf_ms) * 1000LL;

        chkDur_us =
            (int64_t)__scSet.chkInFrames * (int64_t)1E6 / (int64_t)__scSet.sr;

        clientDacLatency_us = (int64_t)__scSet.cDacLat_ms * 1000;

        if (format_changed) {
          audio_set_mute(true);
          if (chnk != NULL) {
            free_pcm_chunk(chnk);
            chnk = NULL;
            atomic_store(&pcmHeldBytes, 0);
          }
          audio_power_down_immediate();
          my_i2s_channel_disable(tx_chan);

          ret = player_setup_i2s(I2S_NUM_0, &__scSet);
          if (ret != ESP_OK) {
            ESP_LOGE(TAG, "player_setup_i2s failed: %d", ret);
            player_recover_output_failure(&initialSync);
            atomic_store(&player_ready, false);
            gotSnapserverConfig = false;
            vTaskDelay(pdMS_TO_TICKS(20));
            continue;
          }

#if !USE_SAMPLE_INSERTION
          // force adjust_apll() to set playback speed
          currentDir = 1;
          adjust_apll(0);
#endif

          initialSync = 0;
        }

        if (format_changed || (__scSet.buf_ms != scSet.buf_ms) ||
            (__scSet.chkInFrames != scSet.chkInFrames)) {
          destroy_pcm_queue(&pcmChkQHdl);
        }

        if (pcmChkQHdl == NULL) {
          QueueHandle_t new_queue = xQueueCreate(
              queue_entries, sizeof(pcm_chunk_message_t *));
          if (!new_queue) {
            ESP_LOGE(TAG, "Failed to create PCM queue with %lu entries",
                     (unsigned long)queue_entries);
            player_recover_output_failure(&initialSync);
            continue;
          }
          ESP_LOGI(TAG, "created new queue with %lu entries",
                   (unsigned long)queue_entries);
          xSemaphoreTake(playerPcmQueueMux, portMAX_DELAY);
          pcmQueueFrameBytes = layout.bytes_per_frame;
          s_written_partial_bytes = 0;
          pcmQueueBudgetFrames =
              (uint64_t)layout.sample_rate * __scSet.buf_ms / 1000U -
              layout.capacity_frames;
          pcmQueuedFrames = 0;
          pcmQueueHighWaterFrames = 0;
          pcmChkQHdl = new_queue;
          xSemaphoreGive(playerPcmQueueMux);
        }

        ESP_LOGI(TAG,
                 "snapserver config changed, buffer %ldms, chunk %ld frames, "
                 "sample rate %ld, ch %d, bits %d mute %d latency %ld",
                 __scSet.buf_ms, __scSet.chkInFrames, __scSet.sr, __scSet.ch,
                 __scSet.bits, __scSet.muted, __scSet.cDacLat_ms);

        if (format_changed) {
          lastTimeErrorUs = 0;
          lastCorrection = 0;
          lastResyncReason = 0;
          queuePauseCount = 0;
        }
        scSet = __scSet;  // store for next round

        gotSnapserverConfig = true;
      }

    } else if (gotSnapserverConfig == false) {
      //      ESP_LOGW(TAG, "no snapserver config yet, keep waiting");

      vTaskDelay(pdMS_TO_TICKS(20));

      continue;
    }

    if (player_reset_output_for_control(&scSet, &chnk, &initialSync) != ESP_OK) {
      ESP_LOGE(TAG, "control resync: I2S reset failed");
      vTaskDelay(pdMS_TO_TICKS(20));
      continue;
    }
    // Acknowledge the format even when local playback is disabled.
    if (gotSnapserverConfig && !atomic_load(&player_stop_requested)) {
      atomic_store(&player_ready_generation, scSet.generation);
      atomic_store(&player_ready, true);
    }
    if (!atomic_load(&local_enabled)) {
      vTaskDelay(pdMS_TO_TICKS(20));
      continue;
    }

    // wait for early time syncs to be ready
    bool is_full = false;
    int tmp = latency_buffer_full(&is_full, pdMS_TO_TICKS(1));
    if (tmp < 0) {
      continue;
    } else {
      if (is_full == false) {
        vTaskDelay(pdMS_TO_TICKS(10));

        // ESP_LOGW(TAG, "diff buffer not full");

        continue;
      }
    }

    if (chnk == NULL) {
      if (pcmChkQHdl != NULL) {
        ret = player_receive_running_pcm(&chnk);
        if (ret == PLAYER_PCM_WAIT) continue;
        if (ret == PLAYER_PCM_ERROR) {
          lastResyncReason = 4;
          if (player_recover_output_failure(&initialSync) != ESP_OK)
            ESP_LOGE(TAG, "I2S disable failed after PCM tail publish");
          continue;
        }
      } else {
        // ESP_LOGE (TAG, "Couldn't get PCM chunk, pcm queue not created");

        vTaskDelay(pdMS_TO_TICKS(20));

        continue;
      }

      if (ret != pdFAIL) {
        // ESP_LOGW(TAG, "got pcm chunk");
      }
    } else {
      // ESP_LOGW(TAG, "already retrieved chunk needs service");
      ret = pdPASS;
    }

    if (chnk != NULL && chnk->generation != scSet.generation) {
      free_pcm_chunk(chnk);
      chnk = NULL;
      atomic_store(&pcmHeldBytes, 0);
      continue;
    }

    if (ret != pdFAIL) {
      awaiting_pcm = false;
      if (initialSync == 1 && (dma_prefill_padded || dma_idle_tail_padded)) {
        // A late chunk may overlap silence already committed to the ring.
        audio_set_mute(true);
        if (my_i2s_channel_disable(tx_chan) != ESP_OK) {
          vTaskDelay(pdMS_TO_TICKS(20));
          continue;
        }
        initialSync = 0;
        continue;
      }
      if (server_now(&serverNow, &diff2Server) >= 0) {
        int64_t chunkStart = (int64_t)chnk->timestamp.sec * 1000000LL +
                             (int64_t)chnk->timestamp.usec;

        age = serverNow - chunkStart - buf_us + clientDacLatency_us;
#if USE_BIG_DMA_BUFFER && USE_SAMPLE_INSERTION
        if (insertedSamplesCounter > 0) {
          age -= (((1 + insertedSamplesCounter / i2sDmaBufMaxLen) * chkDur_us /
                   2) -
                  (insertedSamplesCounter * 1000000UL / scSet.sr));
        } else if (insertedSamplesCounter < 0) {
          age +=
              (((-insertedSamplesCounter / i2sDmaBufMaxLen) * chkDur_us / 2) -
               (-insertedSamplesCounter * 1000000UL / scSet.sr));
        }
#endif

        // ESP_LOGE(TAG,"age: %lld, serverNow %lld, chunkStart %lld,
        //        buf_us %lld", age, serverNow, chunkStart, buf_us);

        if (initialSync == 1) {
          // on initialSync == 0 (hard sync) we don't have any data in i2s DMA
          // buffer so in that case we don't need to add this
          age += player_output_pending_us();
        }
        lastTimeErrorUs = age;
      } else {
        // ESP_LOGW(TAG, "couldn't get server now");

        if (chnk != NULL) {
          free_pcm_chunk(chnk);
          chnk = NULL;
          atomic_store(&pcmHeldBytes, 0);
        }

        vTaskDelay(pdMS_TO_TICKS(1));

        continue;
      }

      if (age < 0) {  // get initial sync using hardware timer
        if (initialSync == 0) {
          int64_t prefill_pad_at_us = esp_timer_get_time() - age - INT64_C(5000);
          MEDIANFILTER_Init(&shortMedianFilter);
          MEDIANFILTER_Init(&miniMedianFilter);

          xTaskNotifyWait(0, UINT32_MAX, &notifiedValue, 0);
          snapcastSetting_t power_setting;
          xSemaphoreTake(outputControlMux, portMAX_DELAY);
          player_get_snapcast_settings(&power_setting);
          esp_err_t safety_mute = audio_set_mute(true);
          xSemaphoreGive(outputControlMux);
          if (safety_mute != ESP_OK) {
            audio_power_down_immediate();
            player_recover_output_failure(&initialSync);
            continue;
          }
          if (my_i2s_channel_disable(tx_chan) != ESP_OK) {
            player_recover_output_failure(&initialSync);
            continue;
          }

          // Power the output while the serialized hardware safety mute holds.
          // No 20 ms power sequence may run after DMA starts.
          if (!power_setting.muted && player_get_effective_gain_bps() > 0 &&
              !audio_power_up()) {
            player_recover_output_failure(&initialSync);
            continue;
          }

#if !USE_SAMPLE_INSERTION
          adjust_apll(0);  // reset to normal playback speed
#endif
          int64_t prefill_deadline_us = esp_timer_get_time() + INT64_C(2000000);
          xSemaphoreTake(outputControlMux, portMAX_DELAY);
          prefill_generation = output_generation;
          xSemaphoreGive(outputControlMux);
          bool preload_failed = false;
          bool preload_full = false;
          while (!player_dma_prefill_complete() &&
                 esp_timer_get_time() < prefill_deadline_us) {
            if (atomic_load(&player_stop_requested)) {
              preload_failed = true;
              break;
            }
            if (chnk == NULL) {
              if (pcmChkQHdl != NULL) {
                TickType_t wait = atomic_load(&dma_pending.bytes)
                                       ? player_prefill_wait_ticks(prefill_pad_at_us)
                                       : pdMS_TO_TICKS(20);
                ret = player_dequeue_pcm_chunk(&chnk, wait);
                if (ret == pdFAIL && atomic_load(&dma_pending.bytes) &&
                    esp_timer_get_time() >= prefill_pad_at_us) {
                  if (player_pad_prefill_silence(tx_chan) != ESP_OK)
                    preload_failed = true;
                  break;
                }
                if (ret == pdFAIL && !atomic_load(&dma_pending.bytes))
                  vTaskDelay(pdMS_TO_TICKS(20));
              }
            }
            if (chnk != NULL && chnk->generation != scSet.generation) {
              free_pcm_chunk(chnk);
              chnk = NULL;
              atomic_store(&pcmHeldBytes, 0);
              continue;
            }
            if (ret != pdPASS && !atomic_load(&player_stop_requested)) continue;
            if (ret != pdPASS || chnk == NULL) {
              preload_failed = true;
              break;
            }
            for (fragment = chnk->fragment; fragment;
                 fragment = fragment->nextFragment) {
              if (!player_prepare_fragment_measured(fragment, scSet.bits,
                                           player_get_effective_gain_bps(),
                                           scSet.generation)) {
                preload_failed = true;
                break;
              }
              if (fragment->output_offset < fragment->size) {
                if (player_emit_prepared(tx_chan, fragment,
                                         &fragment->output_offset, true,
                                         fragment->size) != ESP_OK) {
                  preload_failed = true;
                  break;
                }
              }
              if (fragment->output_offset < fragment->size) {
                preload_full = true;
                break;
              }
              if (player_dma_prefill_complete())
                break;
            }
            bool chunk_left = false;
            for (pcm_chunk_fragment_t *item = chnk->fragment; item;
                 item = item->nextFragment)
              if (item->output_offset < item->size) chunk_left = true;
            if (!preload_failed && !preload_full && !chunk_left) {
              free_pcm_chunk(chnk);
              chnk = NULL;
              atomic_store(&pcmHeldBytes, 0);
            }
            if (preload_failed) break;
            if (preload_full) break;
          }
          if (!player_dma_prefill_complete())
            preload_failed = true;
          // Cover the task's first scheduling interval after enable. The ISR
          // must have complete descriptors ready before its first callback.
          uint32_t refill_target = player_refill_startup_target();
          while (!preload_failed &&
                 atomic_load(&dma_refill_tail) < refill_target &&
                 esp_timer_get_time() < prefill_deadline_us &&
                 esp_timer_get_time() < prefill_pad_at_us) {
            if (atomic_load(&player_stop_requested)) {
              preload_failed = true;
              break;
            }
            if (!chnk) {
              ret = player_dequeue_pcm_chunk(
                  &chnk, player_prefill_wait_ticks(prefill_pad_at_us));
              if (ret == pdFAIL) continue;
            }
            if (chnk->generation != scSet.generation) {
              free_pcm_chunk(chnk);
              chnk = NULL;
              atomic_store(&pcmHeldBytes, 0);
              continue;
            }
            bool chunk_left = false;
            for (fragment = chnk->fragment; fragment; fragment = fragment->nextFragment) {
              if (!player_prepare_fragment_measured(fragment, scSet.bits,
                                           player_get_effective_gain_bps(),
                                           scSet.generation)) {
                preload_failed = true;
                break;
              }
              while (fragment->output_offset < fragment->size &&
                     atomic_load(&dma_refill_tail) < refill_target) {
                if (player_emit_staged(tx_chan, fragment,
                                       &fragment->output_offset,
                                       fragment->size) != ESP_OK) {
                  preload_failed = true;
                  break;
                }
              }
              if (preload_failed) break;
              if (fragment->output_offset < fragment->size) chunk_left = true;
            }
            if (!preload_failed && !chunk_left) {
              free_pcm_chunk(chnk);
              chnk = NULL;
              atomic_store(&pcmHeldBytes, 0);
            }
          }
          if (!preload_failed &&
              atomic_load(&dma_refill_tail) < refill_target) {
            if (dma_stage_used) {
              uint32_t real = dma_stage_used;
              memset(dma_stage + real, 0,
                     dma_pending.descriptor_bytes - real);
              dma_stage_used = dma_pending.descriptor_bytes;
              if (!player_publish_stage(real)) preload_failed = true;
            }
            while (!preload_failed &&
                   atomic_load(&dma_refill_tail) < refill_target) {
              memset(dma_stage, 0, dma_pending.descriptor_bytes);
              dma_stage_used = dma_pending.descriptor_bytes;
              if (!player_publish_stage(0)) preload_failed = true;
            }
            dma_prefill_padded = true;
          }
          if (!preload_failed) {
            int64_t prefill_now;
            if (server_now(&prefill_now, NULL) < 0 ||
                prefill_now - serverNow >= -age) {
              preload_failed = true;
            } else {
              age += prefill_now - serverNow;
              tg0_timer1_start(-age);  // timer with 1µs ticks
            }
          }
          if (preload_failed) {
            if (chnk) {
              free_pcm_chunk(chnk);
              chnk = NULL;
              atomic_store(&pcmHeldBytes, 0);
            }
            my_gptimer_stop(gptimer);
            player_recover_output_failure(&initialSync);
            audio_power_down_immediate();
            continue;
          }

          // Wait to be notified of a timer interrupt.
          while (!atomic_load(&player_stop_requested) &&
                 xTaskNotifyWait(pdFALSE, pdFALSE, &notifiedValue,
                                 pdMS_TO_TICKS(20)) != pdTRUE) {}
          if (atomic_load(&player_stop_requested)) {
            my_gptimer_stop(gptimer);
            continue;
          }
          // or use simple task delay for this
          // vTaskDelay( pdMS_TO_TICKS(-age / 1000) );

          my_gptimer_stop(gptimer);

          if (my_i2s_channel_enable(tx_chan) != ESP_OK) {
            ESP_LOGE(TAG, "Failed to enable I2S after prefill");
            player_recover_output_failure(&initialSync);
            continue;
          }

          // get timer value so we can get the real age
          timer_val = (int64_t)notifiedValue;

          // get actual age after alarm
          age = (int64_t)timer_val - (-age);

          initialSync = 1;

          if (!player_authorize_unmute(prefill_generation)) {
            audio_set_mute(true);
            audio_power_down_delayed();
          }

          ESP_LOGI(TAG, "initial sync age: %lldus, chunk duration: %lldus", age,
                   chkDur_us);

          player_note_synced();

          continue;
        }
      } else if ((age > 0) && (initialSync == 0)) {
        atomic_fetch_add(&s_resyncs, 1);
        if (chnk != NULL) {
          atomic_fetch_add(&s_resync_dropped_frames,
                           atomic_load(&pcmHeldBytes) / pcmQueueFrameBytes);
          free_pcm_chunk(chnk);
          chnk = NULL;
          atomic_store(&pcmHeldBytes, 0);
        }

        // get count of chunks we are late for
        uint32_t c = ceil((float)age / (float)chkDur_us);  // round up
        uint32_t dropped = 1;

        // now clear all those chunks which are probably late too.
        // This must be FAST: any per-chunk overhead here (logging, WiFi driver
        // calls) slows draining below the chunk arrival rate and turns a
        // transient network stall into a permanent catch-up death spiral.
        while (c--) {
          ret = player_dequeue_pcm_chunk(&chnk, 0);
          if (ret == pdPASS) {
            atomic_fetch_add(&s_resync_dropped_frames,
                             chnk->totalSize / pcmQueueFrameBytes);
            free_pcm_chunk(chnk);
            chnk = NULL;
            atomic_store(&pcmHeldBytes, 0);
            dropped++;
          } else {
            break;
          }
        }

        player_note_late_chunks(age);
        lastResyncReason = 1;

        my_gptimer_stop(gptimer);

        // rate-limited: one line per second instead of one per chunk
        static int64_t lastHard1LogUs = 0;
        int64_t nowUs = esp_timer_get_time();
        if ((nowUs - lastHard1LogUs) >= 1000000) {
          lastHard1LogUs = nowUs;
          ESP_LOGW(TAG,
                   "RESYNCING HARD 1: age %lldus, dropped %lu, latency %lldus, "
                   "free %d, largest block %d",
                   age, (unsigned long)dropped, diff2Server,
                   heap_caps_get_free_size(MALLOC_CAP_32BIT),
                   heap_caps_get_largest_free_block(MALLOC_CAP_32BIT));
        }

        dir = 0;

        initialSync = 0;

#if USE_SAMPLE_INSERTION
        insertedSamplesCounter = 0;
#endif

        audio_set_mute(true);
        audio_power_down_delayed();

        my_i2s_channel_disable(tx_chan);

        continue;
      }

      const bool enableControlLoop = true;

      const int64_t shortOffset = SHORT_OFFSET;  // µs, softsync
      const int64_t miniOffset = MINI_OFFSET;    // µs, softsync
      const int64_t hardResyncThreshold = 500000;  // µs, hard sync

      if (initialSync == 1) {
        avg = age;

        int64_t shortMedian, miniMedian;

        shortMedian = MEDIANFILTER_Insert(&shortMedianFilter, avg);
        miniMedian = MEDIANFILTER_Insert(&miniMedianFilter, avg);

        int msgWaiting = uxQueueMessagesWaiting(pcmChkQHdl);

        // resync hard if we are getting very late / early.
        // rest gets tuned in through apll speed control.
        // Full descriptors are tracked; callback-to-pin delay is unmeasured.
        bool empty_queue_resync = msgWaiting == 0 &&
                                  avg > player_output_pending_us();
        bool timing_resync = MEDIANFILTER_isFull(&shortMedianFilter, 0) &&
                             llabs(shortMedian) > hardResyncThreshold;
        if (empty_queue_resync || timing_resync) {
          atomic_fetch_add(&s_resyncs, 1);
          lastResyncReason = empty_queue_resync ? 2 : 3;
          if (chnk != NULL) {
            atomic_fetch_add(&s_resync_dropped_frames,
                             atomic_load(&pcmHeldBytes) / pcmQueueFrameBytes);
            free_pcm_chunk(chnk);
            chnk = NULL;
            atomic_store(&pcmHeldBytes, 0);
          }

          wifi_ap_record_t ap;
          esp_wifi_sta_get_ap_info(&ap);

          ESP_LOGW(TAG,
                   "RESYNCING HARD 2: age %lldus, latency %lldus, free "
                   "%d, largest block %d, %d, rssi: %d",
                   avg, diff2Server, heap_caps_get_free_size(MALLOC_CAP_32BIT),
                   heap_caps_get_largest_free_block(MALLOC_CAP_32BIT),
                   msgWaiting, ap.rssi);

          my_gptimer_stop(gptimer);

          audio_set_mute(true);
          audio_power_down_delayed();

          my_i2s_channel_disable(tx_chan);

          initialSync = 0;

#if USE_SAMPLE_INSERTION
          insertedSamplesCounter = 0;
#endif

          continue;
        }

#if USE_SAMPLE_INSERTION  // insert samples to adjust sync
        if ((enableControlLoop == true) &&
            (MEDIANFILTER_isFull(&shortMedianFilter, 0))) {
          if ((shortMedian < -shortOffset) && (miniMedian < -miniOffset) &&
              (avg < -miniOffset)) {  // we are early
            dir = -1;
            dir_insert_sample = -1;
            insertedSamplesCounter += INSERT_SAMPLES;
          } else if ((shortMedian > shortOffset) && (miniMedian > miniOffset) &&
                     (avg > miniOffset)) {  // we are late
            dir = 1;
            dir_insert_sample = 1;
            insertedSamplesCounter -= INSERT_SAMPLES;
          }
        }
#else  // use APLL to adjust sync
        if ((enableControlLoop == true) &&
            (MEDIANFILTER_isFull(&shortMedianFilter, 0))) {
          if ((shortMedian < -shortOffset) && (miniMedian < -miniOffset) &&
              (avg < -miniOffset)) {  // we are early
            dir = -1;
          } else if ((shortMedian > shortOffset) && (miniMedian > miniOffset) &&
                     (avg > miniOffset)) {  // we are late
            dir = 1;
          }

          adjust_apll(dir);
        }
#endif
        lastCorrection = dir;

        const uint32_t tmpCntInit = 1;  // 250  // every 6s
        static uint32_t tmpcnt = 1;
        if (--tmpcnt == 0) {
          int64_t sec, usec;

          tmpcnt = tmpCntInit;

          sec = diff2Server / 1000000;
          usec = diff2Server - sec * 1000000;

          // ESP_LOGI(TAG, "%d, %lldus, q %d", dir, avg,
          //                uxQueueMessagesWaiting(pcmChkQHdl));

          // ESP_LOGI(TAG, "%d, %lldus, %lldus %llds, %lldus", dir, age,
          // avg,
          //         sec, usec);

          // ESP_LOGI(TAG, "%d, %lldus, %lldus, %lldus, q:%d", dir, avg,
          //          shortMedian, miniMedian,
          //          uxQueueMessagesWaiting(pcmChkQHdl));

          //           ESP_LOGI( TAG, "8b f
          //           %d b %d", heap_caps_get_free_size(MALLOC_CAP_8BIT |
          //           MALLOC_CAP_INTERNAL),
          //           heap_caps_get_largest_free_block(MALLOC_CAP_8BIT |
          //           MALLOC_CAP_INTERNAL)); ESP_LOGI( TAG, "32b f %d b %d",
          //           heap_caps_get_free_size(MALLOC_CAP_32BIT |
          //           MALLOC_CAP_EXEC), heap_caps_get_largest_free_block
          //           (MALLOC_CAP_32BIT | MALLOC_CAP_EXEC));
        }

        dir = 0;

        fragment = chnk->fragment;
        bool write_failed = fragment == NULL;
        for (; fragment && !write_failed; fragment = fragment->nextFragment) {
          if (!player_prepare_fragment_measured(fragment, scSet.bits,
                                       player_get_effective_gain_bps(),
                                       scSet.generation)) {
            write_failed = true;
            break;
          }
          if (fragment->output_offset >= fragment->size) continue;

#if USE_SAMPLE_INSERTION
          size_t sampleSizeInBytes =
              player_pcm_bytes_per_frame(scSet.ch, scSet.bits) * INSERT_SAMPLES;

          if (fragment->output_offset == 0 &&
              sampleSizeInBytes <= fragment->size && dir_insert_sample < 0) {
            size_t duplicate_offset = 0;
            while (duplicate_offset < sampleSizeInBytes) {
              if (player_emit_staged(tx_chan, fragment, &duplicate_offset,
                                     sampleSizeInBytes) != ESP_OK) {
                write_failed = true;
                break;
              }
            }
          } else if (fragment->output_offset == 0 &&
                     sampleSizeInBytes <= fragment->size &&
                     dir_insert_sample > 0) {
            fragment->output_offset = sampleSizeInBytes;
            uint32_t held = atomic_load(&pcmHeldBytes);
            atomic_store(&pcmHeldBytes,
                         held > sampleSizeInBytes ? held - sampleSizeInBytes : 0);
          }

          dir_insert_sample = 0;
#endif
          while (!write_failed && fragment->output_offset < fragment->size) {
            if (player_emit_staged(tx_chan, fragment,
                                   &fragment->output_offset,
                                   fragment->size) != ESP_OK) {
              write_failed = true;
            }
          }
          if (write_failed) break;
        }
        free_pcm_chunk(chnk);
        chnk = NULL;
        atomic_store(&pcmHeldBytes, 0);
        dir = 0;
        if (write_failed) {
          lastResyncReason = 4;
          if (player_recover_output_failure(&initialSync) != ESP_OK) {
            ESP_LOGE(TAG, "I2S disable failed; control resync remains pending");
            vTaskDelay(pdMS_TO_TICKS(20));
          }
        }
      }
    } else {
      if (!awaiting_pcm) {
        queuePauseCount++;
        ESP_LOGI(TAG, "PCM stream paused; waiting for audio");
        awaiting_pcm = true;
        if (i2sEnabled && !player_drain_stage_on_pause())
          ESP_LOGW(TAG, "PCM tail could not drain before pause");
        dir = 0;
        initialSync = 0;
        audio_set_mute(true);
        audio_power_down_immediate();
        my_i2s_channel_disable(tx_chan);
      }
    }
  }
}
