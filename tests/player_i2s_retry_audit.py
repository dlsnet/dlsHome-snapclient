#!/usr/bin/env python3
"""Compile production I2S state and recovery functions with a failing driver."""
from pathlib import Path
import re
import subprocess
import tempfile

player = (Path(__file__).resolve().parents[1] / "components/lightsnapcast/player.c").read_text()


def function(name):
    match = re.search(r"^(?:static )?[^\n]+\b" + name + r"\([^;]*?\)\s*\{", player, re.M)
    assert match, name
    end, depth = match.end(), 1
    while depth:
        depth += (player[end] == "{") - (player[end] == "}")
        end += 1
    return player[match.start():end]


source = r'''
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdatomic.h>
#include <string.h>
typedef int esp_err_t;
typedef void *i2s_chan_handle_t;
#define ESP_OK 0
#define ESP_FAIL -1
#define pdTRUE 1
#define ESP_ERR_INVALID_STATE -3
#define ESP_ERR_TIMEOUT -4
#define I2S_NUM_0 0
#define portMAX_DELAY -1
#define ESP_LOGE(...) ((void)0)
static i2s_chan_handle_t tx_chan = (void *)1;
static bool i2sEnabled = true, output_requires_resync;
static bool local_discard_pending;
static int playerPcmQueueMux;
static void *pcmChkQHdl;
static uint64_t pcmQueuedFrames;
static int xQueueReceive(void *queue, void *chunk, int wait) {
    (void)queue; (void)chunk; (void)wait; return 0;
}
static struct { atomic_uint bytes; uint32_t descriptor_bytes, frame_bytes, sample_rate; } dma_pending = {
    .descriptor_bytes = 8, .frame_bytes = 4, .sample_rate = 48000
};
static atomic_bool dma_refill_active, dma_isr_inflight, dma_drained, dma_gap_scheduled;
static atomic_uint dma_refill_head, dma_refill_tail, dma_staged_bytes, dma_next_callback_us;
static atomic_uint s_resyncs;
static uint32_t dma_initial_real[2], dma_buffers_seen;
static uint32_t i2sDmaBufCnt = 2;
static bool dma_prefill_padded, dma_idle_tail_padded;
static size_t dma_stage_used;
static atomic_uint pcmHeldBytes;
static size_t s_written_partial_bytes;
static uint32_t output_generation;
typedef struct { int marker; } snapcastSetting_t;
typedef struct { int marker; } pcm_chunk_message_t;
static int disable_calls, failures_left, enable_calls, enable_failures_left;
static int mutes, power_downs, locks, setups, freed_chunks;
static int64_t esp_timer_get_time(void) { return 0; }
static void vTaskDelay(int ticks) { (void)ticks; }
static esp_err_t i2s_channel_disable(i2s_chan_handle_t channel) {
    assert(channel == tx_chan);
    disable_calls++;
    if (failures_left) { failures_left--; return ESP_FAIL; }
    return ESP_OK;
}
static esp_err_t i2s_channel_enable(i2s_chan_handle_t channel) {
    assert(channel == tx_chan);
    enable_calls++;
    if (enable_failures_left) { enable_failures_left--; return ESP_FAIL; }
    return ESP_OK;
}
static int xSemaphoreTake(int mutex, int ticks) {
    (void)mutex; (void)ticks; assert(!locks); locks = 1; return 1;
}
static int xSemaphoreGive(int mutex) {
    (void)mutex; assert(locks); locks = 0; return 1;
}
static int outputControlMux = 1;
static int audio_set_mute(bool muted) {
    assert(locks && muted); mutes++; return ESP_OK;
}
static void audio_power_down_delayed(void) { power_downs++; }
static int free_pcm_chunk(pcm_chunk_message_t *chunk) {
    assert(chunk); freed_chunks++; return 0;
}
static esp_err_t player_setup_i2s(int unit, snapcastSetting_t *setting) {
    assert(unit == I2S_NUM_0 && setting); setups++; return ESP_OK;
}
'''
source += function("my_i2s_channel_disable") + "\n"
source += function("my_i2s_channel_enable") + "\n"
source += function("player_recover_output_failure") + "\n"
source += function("player_reset_output_for_control") + "\n"
source += r'''
int main(void) {
    failures_left = 1;
    s_written_partial_bytes = 2;
    atomic_store(&dma_pending.bytes, 12);
    int initial_sync = 1;
    assert(player_recover_output_failure(&initial_sync) == ESP_FAIL);
    assert(!initial_sync && output_requires_resync && mutes == 1);
    assert(power_downs == 1 && !locks && i2sEnabled && disable_calls == 1);
    assert(s_written_partial_bytes == 2 && atomic_load(&dma_pending.bytes) == 12);
    snapcastSetting_t setting = {0};
    pcm_chunk_message_t *held = NULL;
    failures_left = 1;
    assert(player_reset_output_for_control(&setting, &held, &initial_sync) == ESP_FAIL);
    assert(i2sEnabled && output_requires_resync && disable_calls == 2 && setups == 0);
    pcm_chunk_message_t old = {0};
    held = &old;
    atomic_store(&pcmHeldBytes, 8);
    assert(player_reset_output_for_control(&setting, &held, &initial_sync) == ESP_OK);
    assert(!i2sEnabled && !output_requires_resync && disable_calls == 3 && setups == 1);
    assert(s_written_partial_bytes == 0 && atomic_load(&dma_pending.bytes) == 0);
    assert(!held && freed_chunks == 1 && atomic_load(&pcmHeldBytes) == 0);
    enable_failures_left = 1;
    assert(my_i2s_channel_enable(tx_chan) == ESP_FAIL);
    assert(!i2sEnabled && !atomic_load(&dma_refill_active) && enable_calls == 1);
    assert(my_i2s_channel_enable(tx_chan) == ESP_OK);
    assert(i2sEnabled && atomic_load(&dma_refill_active) && enable_calls == 2);
}
'''
with tempfile.TemporaryDirectory(prefix="player-i2s-retry-") as directory:
    path = Path(directory)
    (path / "check.c").write_text(source)
    subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror",
                    "-fsanitize=address,undefined", str(path / "check.c"),
                    "-o", str(path / "check")], check=True)
    subprocess.run([str(path / "check")], check=True, timeout=5)
print("I2S disable failure and recovery retry: pass")
