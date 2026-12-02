#!/usr/bin/env python3
"""Host check of the production player's prepared PCM output path."""

from pathlib import Path
import re
import subprocess
import tempfile


ROOT = Path(__file__).resolve().parents[1]
PLAYER = (ROOT / "components/lightsnapcast/player.c").read_text()
MAIN = (ROOT / "main/main.c").read_text()
DSP = (ROOT / "components/dsp_processor/dsp_processor.c").read_text()


def function(name):
    match = re.search(r"^(?:static )?[^\n]+\b" + name + r"\([^;]*?\)\s*\{", PLAYER, re.M)
    if not match:
        raise RuntimeError(f"missing production function: {name}")
    end, depth = match.end(), 1
    while depth:
        depth += (PLAYER[end] == "{") - (PLAYER[end] == "}")
        end += 1
    return PLAYER[match.start():end]


SOURCE = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdatomic.h>
#include <stddef.h>
#include <string.h>
#include "audio_pcm.h"
#include "player_dma_pending.h"
typedef int esp_err_t;
typedef void *i2s_chan_handle_t;
typedef struct { size_t size; } i2s_event_data_t;
#define ESP_OK 0
#define ESP_FAIL -1
#define ESP_ERR_INVALID_ARG -3
#define ESP_ERR_INVALID_STATE -4
#define ESP_ERR_TIMEOUT -2
#define portMAX_DELAY -1
#define pdMS_TO_TICKS(x) (x)
#define I2S_DATA_BIT_WIDTH_16BIT 16
#define I2S_DATA_BIT_WIDTH_24BIT 24
#define I2S_DATA_BIT_WIDTH_32BIT 32
#define pdMS_TO_TICKS(x) (x)
typedef struct pcm_chunk_fragment {
    size_t size;
    char *payload;
    struct pcm_chunk_fragment *nextFragment;
    bool prepared;
    size_t output_offset;
} pcm_chunk_fragment_t;
static atomic_bool player_stop_requested = ATOMIC_VAR_INIT(false);
static atomic_bool dma_drained __attribute__((unused)) = ATOMIC_VAR_INIT(false);
static atomic_bool dma_gap_scheduled __attribute__((unused)) = ATOMIC_VAR_INIT(false);
static atomic_bool dma_write_in_flight __attribute__((unused)) = ATOMIC_VAR_INIT(false);
static atomic_uint pcmHeldBytes __attribute__((unused));
static atomic_ullong s_written_frames;
static size_t s_written_partial_bytes;
static uint32_t pcmQueueFrameBytes = 4;
static player_dma_pending_t dma_pending __attribute__((unused));
static uint32_t dma_initial_real[32] __attribute__((unused));
static uint8_t emitted[64];
static size_t emitted_size;
static int partial;
static size_t preload_remaining = SIZE_MAX;
static esp_err_t i2s_channel_write(i2s_chan_handle_t h, const void *data,
                                    size_t size, size_t *written, int ticks) {
    (void)h; (void)ticks;
    *written = partial == 2 ? 0 : (partial && size > 2 ? 2 : size);
    memcpy(emitted + emitted_size, data, *written);
    emitted_size += *written;
    return ESP_OK;
}
static esp_err_t i2s_channel_preload_data(i2s_chan_handle_t h, const void *data,
                                           size_t size, size_t *written) {
    (void)h;
    *written = size < preload_remaining ? size : preload_remaining;
    memcpy(emitted + emitted_size, data, *written);
    emitted_size += *written;
    preload_remaining -= *written;
    return ESP_OK;
}
'''

CHECKS = r'''
int main(void) {
    player_dma_pending_reset(&dma_pending, 64, 64, 4, 44100);
    const uint8_t raw[] = {0xe8,0x03, 0x18,0xfc, 0xd0,0x07, 0x30,0xf8};
    const uint8_t half[] = {0xf4,0x01, 0x0c,0xfe, 0xe8,0x03, 0x18,0xfc};
    uint8_t bytes[sizeof raw];
    memcpy(bytes, raw, sizeof raw);
    pcm_chunk_fragment_t fragment = {sizeof bytes, (char *)bytes, NULL, false, 0};
    assert(player_prepare_fragment(&fragment, 16, 5000));
    assert(fragment.prepared && memcmp(bytes, half, sizeof half) == 0);
    assert(player_prepare_fragment(&fragment, 16, 5000));
    assert(memcmp(bytes, half, sizeof half) == 0);
    size_t offset = 0;
    partial = 1;
    while (offset < fragment.size)
        assert(player_emit_prepared(0, &fragment, &offset, false, fragment.size) == ESP_OK);
    assert(emitted_size == sizeof half && memcmp(emitted, half, sizeof half) == 0);
    assert(atomic_load(&s_written_frames) == 2 && s_written_partial_bytes == 0);
    emitted_size = offset = 0;
    preload_remaining = 2;
    fragment.output_offset = 0;
    assert(player_emit_prepared(0, &fragment, &fragment.output_offset, true, fragment.size) == ESP_OK);
    assert(fragment.output_offset == 2);
    assert(atomic_load(&s_written_frames) == 2); /* DMA preload is not playback progress. */
    assert(player_emit_prepared(0, &fragment, &fragment.output_offset, true, fragment.size) == ESP_OK);
    assert(fragment.output_offset == 2); /* full DMA is not an I2S failure */
    partial = 0;
    assert(player_emit_prepared(0, &fragment, &fragment.output_offset, false, fragment.size) == ESP_OK);
    assert(fragment.output_offset == fragment.size && emitted_size == sizeof half);
    assert(memcmp(emitted, half, sizeof half) == 0);
    preload_remaining = SIZE_MAX;
    emitted_size = 0;
    offset = 0;
    partial = 0;
    assert(player_emit_prepared(0, &fragment, &offset, true, fragment.size) == ESP_OK);
    assert(emitted_size == sizeof half && memcmp(emitted, half, sizeof half) == 0);
    emitted_size = 0;
    offset = 0;
    assert(player_emit_prepared(0, &fragment, &offset, false, 4) == ESP_OK);
    offset = 0;
    assert(player_emit_prepared(0, &fragment, &offset, false, fragment.size) == ESP_OK);
    const uint8_t inserted[] = {0xf4,0x01, 0x0c,0xfe,
                                0xf4,0x01, 0x0c,0xfe, 0xe8,0x03, 0x18,0xfc};
    assert(emitted_size == sizeof inserted && memcmp(emitted, inserted, sizeof inserted) == 0);
    const uint8_t raw24[] = {0xe8,0x03,0x00, 0x18,0xfc,0xff};
    const uint8_t half24[] = {0xf4,0x01,0x00, 0x0c,0xfe,0xff};
    uint8_t bytes24[sizeof raw24];
    memcpy(bytes24, raw24, sizeof raw24);
    pcm_chunk_fragment_t fragment24 = {sizeof bytes24, (char *)bytes24, NULL, false, 0};
    assert(player_prepare_fragment(&fragment24, 24, 5000));
    emitted_size = offset = 0;
    assert(player_emit_prepared(0, &fragment24, &offset, true, fragment24.size) == ESP_OK);
    assert(emitted_size == sizeof half24 && memcmp(emitted, half24, sizeof half24) == 0);
    const uint8_t raw32[] = {0xe8,0x03,0x00,0x00, 0x18,0xfc,0xff,0xff};
    const uint8_t half32[] = {0xf4,0x01,0x00,0x00, 0x0c,0xfe,0xff,0xff};
    uint8_t bytes32[sizeof raw32];
    memcpy(bytes32, raw32, sizeof raw32);
    pcm_chunk_fragment_t fragment32 = {sizeof bytes32, (char *)bytes32, NULL, false, 0};
    assert(player_prepare_fragment(&fragment32, 32, 5000));
    emitted_size = offset = 0;
    assert(player_emit_prepared(0, &fragment32, &offset, false, fragment32.size) == ESP_OK);
    assert(emitted_size == sizeof half32 && memcmp(emitted, half32, sizeof half32) == 0);
    partial = 2;
    offset = 0;
    assert(player_emit_prepared(0, &fragment32, &offset, false, fragment32.size) != ESP_OK);
    assert(offset == 0);
    player_dma_pending_reset(&dma_pending, 7056, 3528, 4, 44100);
    emitted_size = 0;
    preload_remaining = 4;
    offset = 0;
    assert(player_emit_prepared(0, &fragment, &offset, true, fragment.size) == ESP_OK);
    assert(offset == 4 && player_dma_pending_us(&dma_pending) == 22);
    assert(player_dma_pending_sent(&dma_pending, 3528) == 0);
    assert(player_dma_pending_us(&dma_pending) == 0);
    preload_remaining = SIZE_MAX;
    partial = 0;
    assert(player_emit_prepared(0, &fragment, &offset, false, fragment.size) == ESP_OK);
    assert(offset == 8 && player_dma_pending_us(&dma_pending) == 22);
    player_dma_pending_reset(&dma_pending, 7056, 4, 4, 44100);
    emitted_size = offset = 0;
    assert(player_emit_prepared(0, &fragment, &offset, false, fragment.size) == ESP_OK);
    assert(offset == 4);
    assert(player_emit_prepared(0, &fragment, &offset, false, fragment.size) == ESP_OK);
    assert(offset == 8);
    atomic_store(&pcmHeldBytes, 8);
    fragment.output_offset = 0;
    preload_remaining = 2;
    assert(player_emit_prepared(0, &fragment, &fragment.output_offset, true,
                                fragment.size) == ESP_OK);
    assert(atomic_load(&pcmHeldBytes) == 6);
    return 0;
}
'''

CONTROL_SOURCE = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdatomic.h>
#include <string.h>
#include "player_dma_layout.h"
#include "player_dma_pending.h"
typedef int BaseType_t;
typedef int esp_err_t;
typedef void *i2s_chan_handle_t;
typedef int SemaphoreHandle_t;
typedef void *QueueHandle_t;
#define pdPASS 1
#define pdFAIL 0
#define pdTRUE 1
#define portMAX_DELAY -1
#define pdMS_TO_TICKS(x) (x)
#define ESP_OK 0
#define ESP_FAIL -1
#define ESP_ERR_INVALID_ARG -3
#define ESP_ERR_INVALID_STATE -4
#define ESP_ERR_TIMEOUT -2
#define ESP_LOGE(...) ((void)0)
#define I2S_NUM_0 0
typedef struct { int bits, ch, sr, codec; uint32_t generation, buf_ms, chkInFrames, volume;
                 int cDacLat_ms; bool muted; } snapcastSetting_t;
static snapcastSetting_t currentSnapcastSetting;
static SemaphoreHandle_t outputControlMux = 1, snapcastSettingsMux = 2;
static QueueHandle_t snapcastSettingQueueHandle = (void *)1;
static SemaphoreHandle_t playerPcmQueueMux = 3;
static QueueHandle_t pcmChkQHdl __attribute__((unused)) = (void *)2;
static uint64_t pcmQueuedFrames __attribute__((unused));
static void *playerTaskHandle = (void *)1;
static int held_output, held_settings, muted = 1, unmutes, notifications, fail_mute;
static uint32_t output_generation;
static bool output_requires_resync;
static atomic_bool local_enabled = ATOMIC_VAR_INIT(true);
#define TELEMETRY_UNSUPPORTED_STREAM 1
static uint32_t rejected_buffer_ms;
static void telemetry_event(int event, uint32_t value) {
    assert(event == TELEMETRY_UNSUPPORTED_STREAM);
    rejected_buffer_ms = value;
}
static uint8_t local_trim = 100;
static bool local_discard_pending __attribute__((unused));
static int64_t esp_timer_get_time(void) { return 0; }
void vTaskDelay(unsigned ticks);
static atomic_bool player_stop_requested = ATOMIC_VAR_INIT(false);
static atomic_bool dma_drained __attribute__((unused)) = ATOMIC_VAR_INIT(false);
static atomic_bool dma_gap_scheduled __attribute__((unused)) = ATOMIC_VAR_INIT(false);
static atomic_bool dma_write_in_flight __attribute__((unused)) = ATOMIC_VAR_INIT(false);
static atomic_uint pcmHeldBytes __attribute__((unused));
static atomic_ullong s_written_frames __attribute__((unused));
static atomic_ullong s_resyncs __attribute__((unused));
static size_t s_written_partial_bytes __attribute__((unused));
static uint32_t pcmQueueFrameBytes __attribute__((unused)) = 4;
static player_dma_pending_t dma_pending __attribute__((unused));
static uint32_t dma_initial_real[32] __attribute__((unused));
static atomic_bool player_stopped = ATOMIC_VAR_INIT(false);
static atomic_bool player_stop_muted = ATOMIC_VAR_INIT(false);
static uint32_t player_expected_generation;
static bool player_accept_initial_generation;
static atomic_bool player_ready = ATOMIC_VAR_INIT(false);
static snapcastSetting_t *setting_during_setup;
static bool stop_during_set;
int32_t player_send_snapcast_setting(snapcastSetting_t *setting);
bool player_mute_output(void);
typedef struct { int marker; } pcm_chunk_message_t;
typedef struct pcm_chunk_fragment {
    size_t size;
    char *payload;
    struct pcm_chunk_fragment *nextFragment;
    bool prepared;
    size_t output_offset;
} pcm_chunk_fragment_t;
static void *tx_chan = (void *)1;
static int freed_chunks, reset_channels, disabled_channels, power_down_calls;
static pcm_chunk_message_t *queued_chunk;
static int xQueueReceive(QueueHandle_t queue, void *item, int ticks) {
    (void)queue; (void)ticks;
    if (!queued_chunk) return pdFAIL;
    *(pcm_chunk_message_t **)item = queued_chunk; queued_chunk = NULL; return pdTRUE;
}
static int stalled_writes;
static int saves, save_fail;
static int device_store_playback_save(bool enabled, uint8_t trim) {
    assert(!held_output && !held_settings && trim <= 100);
    (void)enabled; saves++; return save_fail ? ESP_FAIL : ESP_OK;
}
static esp_err_t i2s_channel_write(i2s_chan_handle_t channel, const void *data,
                                    size_t size, size_t *written, int ticks) {
    (void)channel; (void)data; (void)size; (void)ticks;
    stalled_writes++; *written = 0; return ESP_OK;
}
static esp_err_t i2s_channel_preload_data(i2s_chan_handle_t channel,
                                           const void *data, size_t size,
                                           size_t *written) {
    (void)channel; (void)data; (void)size; *written = 0; return ESP_OK;
}
static int my_i2s_channel_disable(void *channel) {
    (void)channel; disabled_channels++; return ESP_OK;
}
static void audio_power_down_delayed(void) { power_down_calls++; }
static int player_setup_i2s(int channel, snapcastSetting_t *setting) {
    (void)channel; (void)setting; reset_channels++;
    if (setting_during_setup) {
        snapcastSetting_t *pending = setting_during_setup;
        setting_during_setup = NULL;
        assert(player_send_snapcast_setting(pending) == pdPASS);
    }
    return ESP_OK;
}
static int free_pcm_chunk(pcm_chunk_message_t *chunk) {
    assert(chunk); freed_chunks++; return 0;
}
static BaseType_t xSemaphoreTake(SemaphoreHandle_t mutex, int ticks) {
    (void)ticks;
    if (mutex == outputControlMux) { assert(!held_output && !held_settings); held_output = 1; }
    else if (mutex == snapcastSettingsMux) { assert(held_output && !held_settings); held_settings = 1; }
    else { assert(mutex == playerPcmQueueMux && !held_settings); }
    return pdTRUE;
}
static BaseType_t xSemaphoreGive(SemaphoreHandle_t mutex) {
    if (mutex == outputControlMux) { assert(held_output && !held_settings); held_output = 0; }
    else if (mutex == snapcastSettingsMux) { assert(held_settings); held_settings = 0; }
    else { assert(mutex == playerPcmQueueMux); }
    return pdTRUE;
}
static int player_get_snapcast_settings(snapcastSetting_t *s) {
    xSemaphoreTake(snapcastSettingsMux, portMAX_DELAY);
    *s = currentSnapcastSetting;
    xSemaphoreGive(snapcastSettingsMux);
    return pdPASS;
}
static int player_set_snapcast_settings(snapcastSetting_t *s) {
    xSemaphoreTake(snapcastSettingsMux, portMAX_DELAY);
    currentSnapcastSetting = *s;
    if (stop_during_set) {
        stop_during_set = false;
        atomic_store(&player_stop_requested, true);
    }
    xSemaphoreGive(snapcastSettingsMux);
    return pdPASS;
}
static int xQueueOverwrite(QueueHandle_t queue, const void *item) {
    (void)queue; (void)item; notifications++; return pdPASS;
}
static int audio_set_mute(bool value) {
    assert(held_output && !held_settings);
    if (value && fail_mute) return ESP_FAIL;
    muted = value;
    if (!value) unmutes++;
    return ESP_OK;
}
'''

CONTROL_CHECKS = r'''
void vTaskDelay(unsigned ticks) {
    (void)ticks;
    if (!atomic_load(&player_stop_requested)) atomic_store(&player_stopped, false);
}

int main(void) {
    snapcastSetting_t setting = {.bits=16, .ch=2, .sr=48000,
                                 .buf_ms=1000, .chkInFrames=960,
                                 .volume=100, .muted=false};
    assert(player_send_snapcast_setting(&setting) == pdPASS);
    assert(player_effective_volume_locked(&setting) == 100);
    local_trim = 1;
    setting.volume = 1;
    assert(player_effective_gain_bps_locked(&setting) == 1);
    local_trim = 100;
    setting.volume = 100;
    assert(player_set_local_controls(false, 100) == ESP_OK);
    assert(muted && output_requires_resync && local_discard_pending);
    assert(player_effective_volume_locked(&setting) == 0);
    setting.volume = 60;
    assert(player_send_snapcast_setting(&setting) == pdPASS && muted);
    assert(player_set_local_controls(true, 50) == ESP_OK);
    assert(player_effective_volume_locked(&setting) == 30);
    assert(player_set_local_controls(true, 0) == ESP_OK && muted);
    assert(player_effective_volume_locked(&setting) == 0);
    save_fail = 1;
    assert(player_set_local_controls(true, 100) != ESP_OK && local_trim == 0);
    save_fail = 0;
    assert(player_set_local_controls(true, 100) == ESP_OK);
    setting.volume = 100;
    assert(player_send_snapcast_setting(&setting) == pdPASS);
    unsigned generation = output_generation;
    output_requires_resync = false; /* initial DMA setup completed */
    setting.volume = 50;
    assert(player_send_snapcast_setting(&setting) == pdPASS);
    assert(output_generation == generation && !output_requires_resync);
    setting.volume = 100;
    assert(player_send_snapcast_setting(&setting) == pdPASS);
    assert(output_generation == generation && !output_requires_resync);
    setting.muted = true;
    assert(player_send_snapcast_setting(&setting) == pdPASS);
    assert(muted && output_generation != generation);
    pcm_chunk_message_t held = {1};
    pcm_chunk_message_t *held_ptr = &held;
    int initial_sync = 1;
    assert(player_reset_output_for_control(&setting, &held_ptr, &initial_sync) == ESP_OK);
    assert(!held_ptr && !initial_sync && freed_chunks == 1 && reset_channels == 1);
    assert(!player_authorize_unmute(generation));
    assert(muted && unmutes == 0);
    setting.muted = false;
    assert(player_send_snapcast_setting(&setting) == pdPASS);
    assert(!player_authorize_unmute(generation));
    assert(muted && unmutes == 0);
    generation = output_generation;
    assert(!player_authorize_unmute(generation));
    snapcastSetting_t concurrent = setting;
    concurrent.muted = true;
    setting_during_setup = &concurrent;
    assert(player_reset_output_for_control(&setting, &held_ptr, &initial_sync) == ESP_OK);
    assert(reset_channels == 2);
    assert(output_requires_resync && !player_authorize_unmute(generation));
    assert(muted && unmutes == 0);
    setting = concurrent;
    setting.muted = false;
    assert(player_send_snapcast_setting(&setting) == pdPASS);
    generation = output_generation;
    assert(player_reset_output_for_control(&setting, &held_ptr, &initial_sync) == ESP_OK);
    assert(reset_channels == 3);
    assert(player_authorize_unmute(generation));
    assert(!muted && unmutes == 1);
    setting.volume = 0;
    assert(player_send_snapcast_setting(&setting) == pdPASS);
    assert(muted && output_requires_resync);
    muted = 0;
    assert(player_send_snapcast_setting(&setting) == pdPASS);
    assert(muted);
    setting.volume = 101;
    assert(player_send_snapcast_setting(&setting) == pdFAIL);
    assert(muted && currentSnapcastSetting.volume == 0);
    setting.volume = 50;
    setting.buf_ms = 40;
    assert(player_send_snapcast_setting(&setting) == pdFAIL);
    setting.buf_ms = 1000;
    setting.bits = 20;
    assert(player_send_snapcast_setting(&setting) == pdFAIL);
    assert(currentSnapcastSetting.buf_ms == 1000 && currentSnapcastSetting.bits == 16);
    setting.muted = true;
    muted = 0;
    assert(player_send_snapcast_setting(&setting) == pdFAIL && muted);
    assert(currentSnapcastSetting.bits == 16);
    setting.bits = 16;
    setting.muted = false;
    initial_sync = 1;
    output_requires_resync = false;
    char payload[4] = {0};
    pcm_chunk_fragment_t fragment = {4, payload, NULL, true, 0};
    assert(player_emit_prepared(tx_chan, &fragment, &fragment.output_offset,
                                false, fragment.size) == ESP_FAIL);
    assert(stalled_writes == 1 && fragment.output_offset == 0);
    int previous_disables = disabled_channels;
    player_recover_output_failure(&initial_sync);
    assert(muted && !initial_sync && output_requires_resync);
    assert(atomic_load(&s_resyncs) == 1);
    assert(disabled_channels == previous_disables + 1 && power_down_calls == 1);
    int before = notifications;
    atomic_store(&player_stop_requested, true);
    atomic_store(&player_stopped, true);
    setting.volume = 60;
    assert(player_send_snapcast_setting(&setting) == pdFAIL);
    assert(notifications == before && currentSnapcastSetting.volume == 0);
    assert(!player_authorize_unmute(output_generation));
    assert(player_resume(currentSnapcastSetting.generation));
    assert(player_send_snapcast_setting(&setting) == pdPASS);
    assert(player_mute_output());
    assert(muted && output_requires_resync);
    before=notifications;
    snapcastSetting_t prior=currentSnapcastSetting;
    setting.generation++;
    stop_during_set=true;
    assert(player_send_snapcast_setting(&setting) == pdFAIL);
    assert(atomic_load(&player_stop_requested));
    assert(notifications == before);
    assert(currentSnapcastSetting.generation == prior.generation);
    atomic_store(&player_stopped, true);
    assert(player_resume(currentSnapcastSetting.generation));
    snapcastSetting_t stale_format = currentSnapcastSetting;
    setting = currentSnapcastSetting;
    setting.muted = true;
    setting.volume = 0;
    setting.buf_ms = 1500;
    setting.cDacLat_ms = 17;
    assert(player_send_snapcast_setting(&setting) == pdPASS);
    stale_format.codec = 2;
    stale_format.sr = 96000;
    stale_format.chkInFrames = 1152;
    assert(player_send_snapcast_format(&stale_format) == pdPASS);
    assert(currentSnapcastSetting.codec == 2 && currentSnapcastSetting.sr == 96000);
    assert(currentSnapcastSetting.chkInFrames == 1152);
    assert(currentSnapcastSetting.muted && currentSnapcastSetting.volume == 0);
    assert(currentSnapcastSetting.buf_ms == 1500 && currentSnapcastSetting.cDacLat_ms == 17);
    stale_format.generation++;
    assert(player_send_snapcast_format(&stale_format) == pdFAIL);
    snapcastSetting_t stale_controls = currentSnapcastSetting;
    snapcastSetting_t relay_format = currentSnapcastSetting;
    relay_format.sr = 192000;
    relay_format.ch = 2;
    relay_format.bits = 24;
    relay_format.chkInFrames = 2304;
    assert(player_send_snapcast_format(&relay_format) == pdPASS);
    stale_controls.sr = 0;
    stale_controls.ch = 0;
    stale_controls.bits = 0;
    stale_controls.chkInFrames = 0;
    stale_controls.buf_ms = 800;
    stale_controls.cDacLat_ms = 30;
    stale_controls.muted = false;
    stale_controls.volume = 75;
    assert(player_send_snapcast_controls(&stale_controls) == pdPASS);
    assert(currentSnapcastSetting.sr == 192000 && currentSnapcastSetting.ch == 2);
    assert(currentSnapcastSetting.bits == 24 && currentSnapcastSetting.chkInFrames == 2304);
    assert(currentSnapcastSetting.buf_ms == 800 && currentSnapcastSetting.cDacLat_ms == 30);
    assert(!currentSnapcastSetting.muted && currentSnapcastSetting.volume == 75);
    snapcastSetting_t next_controls = stale_controls;
    next_controls.generation++;
    next_controls.volume = 42;
    atomic_store(&player_stop_requested, true);
    atomic_store(&player_stopped, true);
    assert(player_resume(next_controls.generation));
    snapcastSetting_t wrong_controls = next_controls;
    wrong_controls.generation++;
    assert(player_send_snapcast_controls(&wrong_controls) == pdFAIL);
    assert(player_send_snapcast_controls(&next_controls) == pdPASS);
    assert(currentSnapcastSetting.generation == next_controls.generation);
    assert(currentSnapcastSetting.volume == 42 && currentSnapcastSetting.buf_ms == 800);
    assert(player_send_snapcast_controls(&stale_controls) == pdFAIL);
    assert(currentSnapcastSetting.generation == next_controls.generation);
    snapcastSetting_t wrap_prior = currentSnapcastSetting;
    wrap_prior.generation = UINT32_MAX;
    assert(player_send_snapcast_setting(&wrap_prior) == pdPASS);
    atomic_store(&player_stop_requested, true);
    atomic_store(&player_stopped, true);
    assert(player_resume(0));
    snapcastSetting_t wrap_controls = wrap_prior;
    wrap_controls.generation = 0;
    wrap_controls.volume = 37;
    assert(player_send_snapcast_controls(&wrap_controls) == pdPASS);
    assert(currentSnapcastSetting.generation == 0 && currentSnapcastSetting.volume == 37);
    assert(player_send_snapcast_controls(&wrap_prior) == pdFAIL);
    snapcastSetting_t flac_header = currentSnapcastSetting;
    flac_header.codec = 2;
    flac_header.sr = 0;
    flac_header.ch = 0;
    flac_header.bits = 0;
    flac_header.chkInFrames = 0;
    snapcastSetting_t metadata = flac_header;
    metadata.sr = 96000;
    metadata.ch = 2;
    metadata.bits = 16;
    metadata.chkInFrames = 1152;
    assert(player_send_snapcast_format(&metadata) == pdPASS);
    assert(player_send_snapcast_controls(&flac_header) == pdPASS);
    assert(currentSnapcastSetting.sr == 96000 && currentSnapcastSetting.ch == 2);
    assert(currentSnapcastSetting.bits == 16 && currentSnapcastSetting.chkInFrames == 1152);
    pcm_chunk_message_t stale = {1};
    assert(player_set_local_controls(false, 100) == ESP_OK);
    queued_chunk = &stale;
    pcmQueuedFrames = 100;
    int old_freed = freed_chunks;
    assert(player_reset_output_for_control(&currentSnapcastSetting, &held_ptr, &initial_sync) == ESP_OK);
    assert(freed_chunks == old_freed + 1 && !queued_chunk && pcmQueuedFrames == 0);
    assert(!player_authorize_unmute(output_generation));
    assert(player_set_local_controls(true, 100) == ESP_OK);
    queued_chunk = &stale;
    pcmQueuedFrames = 50;
    old_freed = freed_chunks;
    assert(player_reset_output_for_control(&currentSnapcastSetting, &held_ptr, &initial_sync) == ESP_OK);
    assert(freed_chunks == old_freed + 1 && !queued_chunk && pcmQueuedFrames == 0);
    fail_mute = 1;
    int old_disables = disabled_channels;
    assert(player_set_local_controls(false, 100) == ESP_FAIL);
    assert(!local_enabled && output_requires_resync);
    assert(player_reset_output_for_control(&currentSnapcastSetting, &held_ptr, &initial_sync) == ESP_FAIL);
    assert(disabled_channels == old_disables + 1 && output_requires_resync);
    assert(!held_output && !held_settings);
    return 0;
}
'''

NETWORK_SOURCE = r'''
#define SNAPCAST_USE_SOFT_VOL 1
#define ERR_MEM -2
static int direct_mutes, direct_volumes, dsp_volume_calls;
typedef struct { void *audio_hal; } board_t;
static board_t board;
static board_t *board_handle = &board;
static int audio_hal_set_mute(void *hal, bool value) {
    (void)hal; (void)value; direct_mutes++; return ESP_OK;
}
static int audio_hal_set_volume(void *hal, int value) {
    (void)hal; (void)value; direct_volumes++; return ESP_OK;
}
static void dsp_processor_set_volome(double value) {
    (void)value; dsp_volume_calls++;
}
typedef struct { int latency, buffer_ms; uint32_t volume; bool muted; } server_setting_t;
static void apply_server_settings(snapcastSetting_t *setting, server_setting_t *server) {
    snapcastSetting_t scSet = *setting;
#define FLAC 2
    server_setting_t server_settings_message = *server;
    int rc1 = 0;
    do {
'''

NETWORK_CHECKS = r'''
    } while (0);
    assert(rc1 == 0);
    *setting = scSet;
}
static int apply_codec_header(snapcastSetting_t *setting, int codec) {
    snapcastSetting_t scSet = *setting;
    HEADER_PUBLICATION
    return header_result;
}
int main(void) {
    (void)board_handle;
    (void)tx_chan;
    (void)player_stopped;
    (void)player_stop_muted;
    (void)player_expected_generation;
    (void)player_accept_initial_generation;
    snapcastSetting_t setting = {.bits=16, .ch=2, .sr=48000,
                                 .buf_ms=1000, .chkInFrames=960,
                                 .volume=100, .muted=false};
    assert(player_send_snapcast_setting(&setting) == pdPASS);
    snapcastSetting_t stale = setting;
    stale.sr = 0;
    stale.ch = 0;
    stale.bits = 0;
    stale.chkInFrames = 0;
    snapcastSetting_t ready = setting;
    ready.sr = 96000;
    ready.chkInFrames = 1152;
    assert(player_send_snapcast_format(&ready) == pdPASS);
    setting = stale;
    assert(apply_codec_header(&setting, FLAC) == pdPASS);
    assert(currentSnapcastSetting.sr == 96000 && currentSnapcastSetting.chkInFrames == 1152);
    server_setting_t server = {.latency=0, .buffer_ms=1000,
                               .volume=50, .muted=true};
    apply_server_settings(&setting, &server);
    assert(currentSnapcastSetting.sr == 96000 && currentSnapcastSetting.chkInFrames == 1152);
    assert(currentSnapcastSetting.volume == 50 && currentSnapcastSetting.muted);
    assert(muted && !unmutes);
    assert(direct_mutes == 0 && direct_volumes == 0 && dsp_volume_calls == 0);
    return 0;
}
'''


def server_settings_block():
    start = MAIN.index("if (result) {", MAIN.index("server_settings_message_deserialize("))
    depth = 1
    start = MAIN.index("{", start) + 1
    while depth:
        depth += (MAIN[start] == "{") - (MAIN[start] == "}")
        start += 1
    end = MAIN.index("health_monitor_data_received(false);", start)
    return MAIN[start:end]


header_start = MAIN.index("int32_t header_result = codec == FLAC")
header_publication = MAIN[header_start:MAIN.index(";", header_start) + 1]


def dsp_source():
    audit = (ROOT / "tests/audio_audit.py").read_text()
    prelude = re.search(r"prelude = r'''(.*?)'''", audit, re.S).group(1)
    header = (ROOT / "components/dsp_processor/include/dsp_processor.h").read_text()
    source = re.sub(r"^#include.*$", "", header + DSP, flags=re.M)
    legacy_setter = "dsp_processor_set_volome(0.5);" if "void dsp_processor_set_volome(" in DSP else ""
    check = r'''
int main(void) {
    uint8_t sample16[] = {0xe8,0x03, 0x18,0xfc};
    const uint8_t half16[] = {0xf4,0x01, 0x0c,0xfe};
    const uint8_t original16[] = {0xe8,0x03, 0x18,0xfc};
    dsp_processor_init();
    LEGACY_SETTER
    assert(dsp_processor_worker((char *)sample16, sizeof sample16, 48000, 16) == 0);
    assert(memcmp(sample16, original16, sizeof sample16) == 0);
    assert(audio_pcm_apply_gain(sample16, sizeof sample16, 16, 50));
    assert(memcmp(sample16, half16, sizeof half16) == 0);
    uint8_t sample24[] = {0xe8,0x03,0x00, 0x18,0xfc,0xff};
    const uint8_t half24[] = {0xf4,0x01,0x00, 0x0c,0xfe,0xff};
    assert(dsp_processor_worker((char *)sample24, sizeof sample24, 48000, 24) == 0);
    assert(audio_pcm_apply_gain(sample24, sizeof sample24, 24, 50));
    assert(memcmp(sample24, half24, sizeof half24) == 0);
    uint8_t sample32[] = {0xe8,0x03,0,0, 0x18,0xfc,0xff,0xff};
    const uint8_t half32[] = {0xf4,0x01,0,0, 0x0c,0xfe,0xff,0xff};
    assert(dsp_processor_worker((char *)sample32, sizeof sample32, 48000, 32) == 0);
    assert(audio_pcm_apply_gain(sample32, sizeof sample32, 32, 50));
    assert(memcmp(sample32, half32, sizeof half32) == 0);
    dsp_processor_uninit();
    return 0;
}
'''.replace("LEGACY_SETTER", legacy_setter)
    return '#include <assert.h>\n#include "audio_pcm.h"\n' + prelude + source + check


def dsp_effect_source():
    audit = (ROOT / "tests/audio_audit.py").read_text()
    prelude = re.search(r"prelude = r'''(.*?)'''", audit, re.S).group(1)
    prelude = prelude.replace("#define CONFIG_SNAPCLIENT_DSP_FLOW_STEREO 1",
                              "#define CONFIG_SNAPCLIENT_DSP_FLOW_STEREO 0\n"
                              "#define CONFIG_SNAPCLIENT_DSP_FLOW_BASSBOOST 1")
    prelude = prelude.replace("#define dsps_biquad_f32(...) 0",
                              "#define dsps_biquad_f32(in,out,n,coef,w) fake_biquad(in,out,n)")
    stub = r'''
static float biquad_gain = 1.0f;
static int fake_biquad(const float *in, float *out, int n) {
    for (int i = 0; i < n; ++i) out[i] = in[i] * biquad_gain;
    return 0;
}
'''
    header = (ROOT / "components/dsp_processor/include/dsp_processor.h").read_text()
    source = re.sub(r"^#include.*$", "", header + DSP, flags=re.M)
    check = r'''
int main(void) {
    dsp_processor_init();
    uint32_t asymmetric = (1000U << 16) | (uint16_t)-1000;
    assert(dsp_processor_worker((char *)&asymmetric, 4, 48000, 16) == 0);
    assert(asymmetric == ((500U << 16) | (uint16_t)-500));
    biquad_gain = 4.0f;
    uint32_t clipping = (30000U << 16) | (uint16_t)-30000;
    assert(dsp_processor_worker((char *)&clipping, 4, 48000, 16) == 0);
    assert(clipping == ((32767U << 16) | (uint16_t)-32768));
    dsp_processor_uninit();
    return 0;
}
'''
    return '#include <assert.h>\n' + prelude + stub + source + check


def main():
    source = (SOURCE + function("player_prepare_fragment") + "\n" +
              function("player_emit_prepared") + CHECKS)
    controls = (CONTROL_SOURCE + function("player_effective_gain_bps_locked") + "\n" +
                function("player_effective_volume_locked") + "\n" +
                function("player_set_local_controls") + "\n" +
                function("player_send_snapcast_setting_internal") + "\n" +
                function("player_send_snapcast_setting") + "\n" +
                function("player_send_snapcast_format") + "\n" +
                function("player_send_snapcast_controls") + "\n" +
                function("player_reset_output_for_control") + "\n" +
                function("player_authorize_unmute") + "\n" +
                function("player_emit_prepared") + "\n" +
                function("player_recover_output_failure") + "\n" +
                function("player_resume") + "\n" +
                function("player_mute_output") + CONTROL_CHECKS)
    network = (CONTROL_SOURCE + function("player_effective_gain_bps_locked") + "\n" +
               function("player_effective_volume_locked") + "\n" +
               function("player_send_snapcast_setting_internal") + "\n" +
               function("player_send_snapcast_setting") + "\n" +
               function("player_send_snapcast_format") + "\n" +
               function("player_send_snapcast_controls") + "\n" +
               NETWORK_SOURCE + server_settings_block() +
               NETWORK_CHECKS.replace("HEADER_PUBLICATION", header_publication))
    with tempfile.TemporaryDirectory(prefix="player-controls-") as directory:
        path = Path(directory)
        (path / "check.c").write_text(source)
        subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror",
                        "-fsanitize=address,undefined", "-fno-sanitize-recover=all",
                        "-I", str(ROOT / "components/lightsnapcast/include"),
                        str(path / "check.c"),
                        str(ROOT / "components/lightsnapcast/audio_pcm.c"),
                        "-o", str(path / "check")], check=True)
        subprocess.run([str(path / "check")], check=True)
        (path / "controls.c").write_text(controls)
        subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror",
                        "-fsanitize=address,undefined", "-fno-sanitize-recover=all",
                        "-I", str(ROOT / "components/lightsnapcast/include"),
                        str(path / "controls.c"), "-o", str(path / "controls")], check=True)
        subprocess.run([str(path / "controls")], check=True)
        (path / "network.c").write_text(network)
        subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror",
                        "-Wno-unused-function", "-fsanitize=address,undefined",
                        "-fno-sanitize-recover=all", "-I",
                        str(ROOT / "components/lightsnapcast/include"),
                        str(path / "network.c"),
                        "-o", str(path / "network")], check=True)
        subprocess.run([str(path / "network")], check=True)
        (path / "dsp.c").write_text(dsp_source())
        subprocess.run(["cc", "-std=c11", "-O0", "-w", "-fsanitize=address,undefined",
                        "-fno-sanitize-recover=all", "-I",
                        str(ROOT / "components/lightsnapcast/include"),
                        str(path / "dsp.c"),
                        str(ROOT / "components/lightsnapcast/audio_pcm.c"),
                        "-o", str(path / "dsp")], check=True)
        subprocess.run([str(path / "dsp")], check=True)
        (path / "dsp_effect.c").write_text(dsp_effect_source())
        subprocess.run(["cc", "-std=c11", "-O0", "-w", "-fsanitize=address,undefined,float-cast-overflow",
                        "-fno-sanitize-recover=all", "-I",
                        str(ROOT / "components/lightsnapcast/include"),
                        str(path / "dsp_effect.c"),
                        "-o", str(path / "dsp_effect")], check=True)
        subprocess.run([str(path / "dsp_effect")], check=True)
    print("player controls: pass")


if __name__ == "__main__":
    main()
