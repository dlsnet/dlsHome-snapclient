#!/usr/bin/env python3
"""Exercise production PCM ownership across variable blocks and output reset."""

from pathlib import Path
import re
import subprocess
import tempfile


ROOT = Path(__file__).resolve().parents[1]
PLAYER = (ROOT / "components/lightsnapcast/player.c").read_text()


def function(name):
    match = re.search(r"^(?:static )?[^\n]+\b" + name + r"\([^;]*?\)\s*\{", PLAYER, re.M)
    if not match:
        raise RuntimeError(f"missing production function: {name}")
    end, depth = match.end(), 1
    while depth:
        depth += (PLAYER[end] == "{") - (PLAYER[end] == "}")
        end += 1
    return PLAYER[match.start():end]


def task_block(marker):
    start = PLAYER.index(marker, PLAYER.index("static void player_task(void *pvParameters) {"))
    opening = PLAYER.index("{", start)
    end, depth = opening + 1, 1
    while depth:
        depth += (PLAYER[end] == "{") - (PLAYER[end] == "}")
        end += 1
    return PLAYER[start:end]


SOURCE = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>
#include "player_dma_layout.h"
#include "player_dma_pending.h"
#define pdTRUE 1
#define pdFAIL 0
#define pdPASS 1
#define ESP_OK 0
#define ESP_FAIL -1
#define ESP_ERR_TIMEOUT -2
#define I2S_NUM_0 0
#define portMAX_DELAY UINT32_MAX
#define pdMS_TO_TICKS(ms) (ms)
#define ESP_LOGE(...) ((void)0)
#define ESP_LOGI(...) ((void)0)
#define USE_SAMPLE_INSERTION 1
typedef int esp_err_t;
typedef int BaseType_t;
typedef unsigned TickType_t;
typedef void *i2s_chan_handle_t;
typedef void *QueueHandle_t;
typedef struct pcm_chunk_fragment {
    size_t size;
    char *payload;
    struct pcm_chunk_fragment *nextFragment;
    bool prepared;
    size_t output_offset;
} pcm_chunk_fragment_t;
typedef struct {
    uint32_t generation;
    size_t totalSize;
    pcm_chunk_fragment_t *fragment;
    unsigned id;
} pcm_chunk_message_t;
typedef struct {
    uint32_t generation, buf_ms, chkInFrames;
    int sr, ch, bits, cDacLat_ms;
    bool muted;
} snapcastSetting_t;
static atomic_bool player_stop_requested, player_ready;
static atomic_bool local_enabled = ATOMIC_VAR_INIT(true);
static atomic_uint player_ready_generation, pcmHeldBytes;
static atomic_uint dma_staged_bytes;
static atomic_ullong s_decoder_progress, s_written_frames, s_queue_drops;
static uint64_t pcmQueueHighWaterFrames;
static size_t s_written_partial_bytes;
static player_dma_pending_t dma_pending;
static uint32_t dma_initial_real[PLAYER_DMA_MAX_DESCRIPTORS];
static uint64_t pcmQueuedFrames, pcmQueueBudgetFrames;
static uint32_t pcmQueueFrameBytes;
static pcm_chunk_message_t *queue[4];
static size_t queue_size;
static int playerPcmQueueMux = 1, outputControlMux = 2;
static void *pcmChkQHdl = queue;
static i2s_chan_handle_t tx_chan = (void *)1;
static uint32_t output_generation = 1;
static bool output_requires_resync;
static bool local_discard_pending;
static unsigned freed[16], setup_calls, disable_calls, write_calls, power_down_calls;
static player_dma_layout_t active_layout;
static bool output_locked;
static unsigned accepted_script[8];
static uint8_t emitted[16000];
static size_t emitted_size;
static int64_t esp_timer_get_time(void) { return 0; }
static int latency_buffer_full(bool *full, unsigned wait) {
    assert(wait <= 20); *full = true; return 0;
}
static int xSemaphoreTake(int mux, unsigned wait) {
    assert(wait <= 20 || wait == portMAX_DELAY);
    if (mux == outputControlMux) { assert(!output_locked); output_locked = true; }
    else assert(mux == playerPcmQueueMux);
    return pdTRUE;
}
static int xSemaphoreGive(int mux) {
    if (mux == outputControlMux) { assert(output_locked); output_locked = false; }
    else assert(mux == playerPcmQueueMux);
    return pdTRUE;
}
static unsigned uxQueueSpacesAvailable(void *handle) {
    assert(handle == pcmChkQHdl); return 4 - queue_size;
}
static int xQueueSend(void *handle, pcm_chunk_message_t **chunk, unsigned wait) {
    assert(handle == pcmChkQHdl && wait == 0 && queue_size < 4);
    queue[queue_size++] = *chunk; return pdTRUE;
}
static int xQueueReceive(void *handle, pcm_chunk_message_t **chunk, unsigned wait) {
    assert(handle == pcmChkQHdl && wait == 0);
    if (!queue_size) return pdFAIL;
    *chunk = queue[0];
    memmove(queue, queue + 1, --queue_size * sizeof queue[0]);
    return pdTRUE;
}
static void *xQueueCreate(unsigned entries, size_t item_size) {
    assert(entries > 0 && item_size == sizeof(pcm_chunk_message_t *));
    return queue;
}
static int free_pcm_chunk(pcm_chunk_message_t *chunk);
static int free_pcm_chunk(pcm_chunk_message_t *chunk) {
    assert(chunk && chunk->id < 16 && ++freed[chunk->id] == 1);
    if (chunk->fragment) {
        free(chunk->fragment->payload);
        free(chunk->fragment);
    }
    free(chunk);
    return 0;
}
static esp_err_t audio_set_mute(bool mute) {
    assert(mute); return ESP_OK;
}
static void audio_power_down_immediate(void) { power_down_calls++; }
static void vTaskDelay(unsigned ticks) { assert(ticks <= 20); }
static esp_err_t player_recover_output_failure(int *initial_sync) {
    *initial_sync = 0; return ESP_FAIL;
}
static esp_err_t my_i2s_channel_disable(i2s_chan_handle_t channel) {
    assert(channel == tx_chan); disable_calls++; return ESP_OK;
}
static esp_err_t player_setup_i2s(int unit, snapcastSetting_t *setting) {
    assert(unit == I2S_NUM_0 && setting);
    if (setting->sr) {
        assert(player_dma_layout_plan(setting->sr, setting->ch, setting->bits,
                                      &active_layout));
    }
    setup_calls++;
    return ESP_OK;
}
static int destroy_pcm_queue(QueueHandle_t *handle) {
    while (queue_size) {
        pcm_chunk_message_t *oldest = queue[0];
        memmove(queue, queue + 1, --queue_size * sizeof queue[0]);
        free_pcm_chunk(oldest);
    }
    *handle = NULL;
    pcmQueuedFrames = pcmQueueBudgetFrames = pcmQueueFrameBytes = 0;
    return pdPASS;
}
static esp_err_t i2s_channel_preload_data(i2s_chan_handle_t channel,
                                          const void *data, size_t size,
                                          size_t *written) {
    (void)channel; (void)data; (void)size; *written = 0; return ESP_OK;
}
static esp_err_t i2s_channel_write(i2s_chan_handle_t channel,
                                   const void *data, size_t size,
                                   size_t *written, unsigned wait) {
    assert(channel == tx_chan && wait <= 20 && write_calls < 8);
    size_t accepted = accepted_script[write_calls++];
    assert(accepted <= size);
    memcpy(emitted + emitted_size, data, accepted);
    emitted_size += accepted;
    *written = accepted;
    return ESP_OK;
}
static pcm_chunk_message_t *make_chunk(unsigned id, unsigned frames, uint32_t generation) {
    pcm_chunk_message_t *chunk = calloc(1, sizeof *chunk);
    assert(chunk);
    chunk->id = id;
    chunk->generation = generation;
    chunk->totalSize = frames * 4U;
    chunk->fragment = calloc(1, sizeof *chunk->fragment);
    assert(chunk->fragment);
    chunk->fragment->size = chunk->totalSize;
    chunk->fragment->payload = malloc(chunk->totalSize);
    assert(chunk->fragment->payload);
    memset(chunk->fragment->payload, (int)id, chunk->totalSize);
    chunk->fragment->prepared = true;
    return chunk;
}
static pcm_chunk_message_t *make_chunk_format(unsigned id, unsigned frames,
                                              uint32_t generation, unsigned frame_bytes) {
    pcm_chunk_message_t *chunk = make_chunk(id, frames, generation);
    free(chunk->fragment->payload);
    chunk->totalSize = frames * frame_bytes;
    chunk->fragment->size = chunk->totalSize;
    chunk->fragment->payload = malloc(chunk->totalSize);
    assert(chunk->fragment->payload);
    memset(chunk->fragment->payload, (int)id, chunk->totalSize);
    return chunk;
}
'''

FORMAT_CHANGE = r'''
static void run_production_format_change(pcm_chunk_message_t *held) {
    snapcastSetting_t scSet = {.generation=7, .buf_ms=120, .chkInFrames=882,
                               .sr=44100, .ch=2, .bits=16};
    snapcastSetting_t __scSet = {.generation=8, .buf_ms=120, .chkInFrames=960,
                                 .sr=48000, .ch=2, .bits=24};
    player_dma_layout_t layout;
    uint32_t queue_entries;
    esp_err_t ret = ESP_OK;
    int initialSync = 1;
    bool gotSnapserverConfig = true;
    pcm_chunk_message_t *chnk = held;
    assert(player_dma_layout_plan(__scSet.sr, __scSet.ch, __scSet.bits, &layout));
    assert(player_pcm_queue_entries(&layout, __scSet.buf_ms,
                                    __scSet.chkInFrames, &queue_entries));
    bool format_changed = (scSet.generation != __scSet.generation) ||
                          (scSet.sr != __scSet.sr) ||
                          (scSet.bits != __scSet.bits) ||
                          (scSet.ch != __scSet.ch);
    do {
__FORMAT_CHANGE_BLOCK__
__QUEUE_DESTROY_BLOCK__
__QUEUE_CREATE_BLOCK__
    } while (0);
    assert(chnk == NULL && gotSnapserverConfig && initialSync == 0);
    assert(format_changed);
    scSet = __scSet;
    atomic_store(&player_ready_generation, scSet.generation);
    atomic_store(&player_ready, true);
}
'''

CHECKS = r'''
int main(void) {
    player_dma_layout_t first, second, third;
    uint32_t entries;
    assert(player_dma_layout_plan(44100, 2, 16, &first));
    assert(player_dma_layout_plan(44100, 2, 16, &second));
    assert(player_dma_layout_plan(44100, 2, 16, &third));
    assert(player_pcm_queue_entries(&first, 120, 882, &entries));
    assert(player_pcm_queue_entries(&second, 120, 1152, &entries));
    assert(player_pcm_queue_entries(&third, 120, 882, &entries));
    assert(first.bytes_per_desc == second.bytes_per_desc &&
           second.bytes_per_desc == third.bytes_per_desc);
    pcmQueueFrameBytes = first.bytes_per_frame;
    pcmQueueBudgetFrames = 3000;
    atomic_store(&player_ready_generation, 7);
    atomic_store(&player_ready, true);
    player_dma_pending_reset(&dma_pending, first.total_bytes,
                             first.bytes_per_desc, first.bytes_per_frame, 44100);

    assert(insert_pcm_chunk(make_chunk(1, 882, 7)) == 0);
    assert(insert_pcm_chunk(make_chunk(2, 1152, 7)) == 0);
    assert(insert_pcm_chunk(make_chunk(3, 882, 7)) == 0);
    assert(pcmQueuedFrames == 2916 && queue_size == 3);
    pcm_chunk_message_t *held = NULL;
    assert(player_dequeue_pcm_chunk(&held, 0) == pdTRUE);
    assert(held->id == 1 && pcmQueuedFrames == 2034 &&
           atomic_load(&pcmHeldBytes) == 882 * 4U);
    output_requires_resync = true;
    snapcastSetting_t setting = {0};
    int initial_sync = 1;
    assert(player_reset_output_for_control(&setting, &held, &initial_sync) == ESP_OK);
    assert(!held && !initial_sync && !output_requires_resync);
    assert(atomic_load(&pcmHeldBytes) == 0 && freed[1] == 1);
    assert(disable_calls == 1 && setup_calls == 1);

    assert(player_dequeue_pcm_chunk(&held, 0) == pdTRUE);
    assert(held->id == 2 && pcmQueuedFrames == 882);
    accepted_script[0] = 2048;
    accepted_script[1] = 2560;
    pcm_chunk_fragment_t *fragment = held->fragment;
    assert(player_emit_prepared(tx_chan, fragment, &fragment->output_offset,
                                false, fragment->size) == ESP_OK);
    assert(fragment->output_offset == 2048 && atomic_load(&pcmHeldBytes) == 2560);
    assert(player_emit_prepared(tx_chan, fragment, &fragment->output_offset,
                                false, fragment->size) == ESP_OK);
    assert(fragment->output_offset == fragment->size && atomic_load(&pcmHeldBytes) == 0);
    assert(emitted_size == fragment->size);
    for (size_t i = 0; i < emitted_size; ++i) assert(emitted[i] == 2);
    free_pcm_chunk(held); held = NULL;

    assert(player_dequeue_pcm_chunk(&held, 0) == pdTRUE && held->id == 3);
    assert(queue_size == 0 && pcmQueuedFrames == 0);
    accepted_script[2] = 0;
    assert(player_emit_prepared(tx_chan, held->fragment,
                                &held->fragment->output_offset, false,
                                held->fragment->size) == ESP_FAIL);
    assert(held->fragment->output_offset == 0);
    output_requires_resync = true;
    assert(player_reset_output_for_control(&setting, &held, &initial_sync) == ESP_OK);
    assert(!held && atomic_load(&pcmHeldBytes) == 0 && freed[3] == 1);

    assert(insert_pcm_chunk(make_chunk(4, 882, 6)) < 0);
    assert(freed[4] == 1 && queue_size == 0);
    assert(atomic_load(&s_decoder_progress) == 2916);
    assert(atomic_load(&s_written_frames) == 1152);

    // A format and generation replacement must dispose of both ownership sites.
    assert(insert_pcm_chunk(make_chunk(5, 882, 7)) == 0);
    assert(player_dequeue_pcm_chunk(&held, 0) == pdTRUE && held->id == 5);
    assert(insert_pcm_chunk(make_chunk(6, 882, 7)) == 0);
    emitted_size = 0;
    run_production_format_change(held);
    held = NULL;
    assert(freed[5] == 1 && freed[6] == 1 && queue_size == 0);
    assert(atomic_load(&pcmHeldBytes) == 0 && pcmQueuedFrames == 0);
    assert(disable_calls == 3 && power_down_calls == 1 && setup_calls == 3);
    assert(active_layout.bytes_per_frame == 6 && pcmQueueFrameBytes == 6);
    assert(atomic_load(&player_ready_generation) == 8);
    assert(insert_pcm_chunk(make_chunk_format(7, 960, 7, 6)) < 0);
    assert(freed[7] == 1 && queue_size == 0 && emitted_size == 0);
    assert(insert_pcm_chunk(make_chunk_format(8, 960, 8, 6)) == 0);
    assert(player_dequeue_pcm_chunk(&held, 0) == pdTRUE && held->id == 8);
    accepted_script[3] = active_layout.bytes_per_desc;
    accepted_script[4] = 960 * 6 - active_layout.bytes_per_desc;
    while (held->fragment->output_offset < held->fragment->size) {
        assert(player_emit_prepared(tx_chan, held->fragment,
                                    &held->fragment->output_offset, false,
                                    held->fragment->size) == ESP_OK);
    }
    assert(emitted_size == 960 * 6);
    for (size_t i = 0; i < emitted_size; ++i) assert(emitted[i] == 8);
    free_pcm_chunk(held);
    // SPSC staging consumes the same duration budget as queued and held PCM.
    atomic_store(&dma_staged_bytes, 3000 * 6U);
    assert(insert_pcm_chunk(make_chunk_format(9, 960, 8, 6)) < 0);
    assert(freed[9] == 1 && queue_size == 0);
    atomic_store(&dma_staged_bytes, 0);
    assert(insert_pcm_chunk(make_chunk_format(10, 960, 8, 6)) == 0);
    assert(player_dequeue_pcm_chunk(&held, 0) == pdTRUE && held->id == 10);
    free_pcm_chunk(held);
    return 0;
}
'''


def main():
    production = "\n".join(function(name) for name in
                           ("insert_pcm_chunk", "player_dequeue_pcm_chunk",
                            "player_emit_prepared", "player_reset_output_for_control"))
    format_change = FORMAT_CHANGE.replace(
        "__FORMAT_CHANGE_BLOCK__", task_block("if (format_changed) {"))
    format_change = format_change.replace(
        "__QUEUE_DESTROY_BLOCK__",
        task_block("if (format_changed || (__scSet.buf_ms != scSet.buf_ms) ||"))
    format_change = format_change.replace(
        "__QUEUE_CREATE_BLOCK__", task_block("if (pcmChkQHdl == NULL) {"))
    with tempfile.TemporaryDirectory(prefix="player-lifecycle-") as directory:
        path = Path(directory)
        source = path / "check.c"
        binary = path / "check"
        source.write_text(SOURCE + production + format_change + CHECKS)
        subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror",
                        "-fsanitize=address,undefined", "-fno-sanitize-recover=all",
                        "-I", str(ROOT / "components/lightsnapcast/include"),
                        str(source), "-o", str(binary)], check=True)
        subprocess.run([str(binary)], check=True, timeout=5)
    print("player lifecycle ownership and variable blocks: pass")


if __name__ == "__main__":
    main()
