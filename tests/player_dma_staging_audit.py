#!/usr/bin/env python3
"""Compile production ISR refill and run a two-buffer underrun schedule."""
from pathlib import Path
import re
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
player = (root / "components/lightsnapcast/player.c").read_text()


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
#include <stdint.h>
#include <stdatomic.h>
#include <stddef.h>
#include <string.h>
#include "player_dma_layout.h"
#include "player_dma_pending.h"
#define IRAM_ATTR
#define ESP_OK 0
#define ESP_FAIL -1
#define ESP_ERR_TIMEOUT -2
#define pdMS_TO_TICKS(x) (x)
#define pdPASS 1
#define pdFAIL 0
#define PLAYER_PCM_WAIT 2
#define PLAYER_PCM_ERROR (-1)
typedef int esp_err_t;
typedef int BaseType_t;
typedef void *i2s_chan_handle_t;
typedef struct { int unused; } pcm_chunk_message_t;
typedef struct { void *dma_buf; size_t size; } i2s_event_data_t;
typedef struct pcm_chunk_fragment {
    size_t size; char *payload; struct pcm_chunk_fragment *nextFragment;
    bool prepared; size_t output_offset;
} pcm_chunk_fragment_t;
static player_dma_pending_t dma_pending;
static atomic_bool player_stop_requested, dma_drained, dma_gap_scheduled, dma_refill_active;
static atomic_uint dma_isr_inflight;
static atomic_uint pcmHeldBytes, dma_refill_head, dma_refill_tail, dma_staged_bytes;
static atomic_uint dma_underruns, dma_zero_scheduled, dma_fed_frames, dma_completed_frames;
static atomic_uint dma_next_callback_us;
static atomic_ullong s_written_frames;
static size_t s_written_partial_bytes;
static uint32_t pcmQueueFrameBytes = 4;
static uint8_t dma_stage[PLAYER_DMA_MAX_DESC_BYTES];
static size_t dma_stage_used, preload_left;
typedef struct { uint8_t data[PLAYER_DMA_MAX_DESC_BYTES]; uint32_t real_bytes; } player_refill_slot_t;
#define PLAYER_REFILL_SLOTS 9U
static player_refill_slot_t dma_refill_slots[PLAYER_REFILL_SLOTS];
static void *dma_buffer_ptrs[PLAYER_DMA_MAX_DESCRIPTORS];
static uint32_t dma_buffer_real[PLAYER_DMA_MAX_DESCRIPTORS];
static bool dma_buffer_underrun[PLAYER_DMA_MAX_DESCRIPTORS];
static uint32_t dma_initial_real[PLAYER_DMA_MAX_DESCRIPTORS], dma_buffers_seen;
static bool dma_prefill_padded, dma_idle_tail_padded, i2sEnabled;
static i2s_chan_handle_t tx_chan = (void *)1;
static uint8_t ring[16][PLAYER_DMA_MAX_DESC_BYTES];
static uint8_t first_refill[PLAYER_DMA_MAX_DESC_BYTES];
static int64_t clock_us;
static unsigned callback_count, ring_count = 2;
static uint32_t callback_period_us = 1000, next_callback_us = 1000;
static int64_t next_packet_at_us = -1;
static pcm_chunk_message_t next_packet;
static esp_err_t disable_result;
static bool IRAM_ATTR player_dma_on_sent(i2s_chan_handle_t, i2s_event_data_t *, void *);
static int64_t esp_timer_get_time(void) { return clock_us; }
static void vTaskDelay(int ticks) {
    int64_t end = clock_us + ticks * 1000;
    while (next_callback_us <= end) {
        clock_us = next_callback_us;
        i2s_event_data_t event = {.dma_buf=ring[callback_count % ring_count],
                                 .size=dma_pending.descriptor_bytes};
        callback_count++;
        player_dma_on_sent(0, &event, NULL);
        if (callback_count == 1) memcpy(first_refill, ring[0], dma_pending.descriptor_bytes);
        next_callback_us += callback_period_us;
    }
    clock_us = end;
}
static int player_dequeue_pcm_chunk(pcm_chunk_message_t **chunk, unsigned wait) {
    (void)wait;
    if (next_packet_at_us >= 0 && clock_us >= next_packet_at_us) {
        *chunk = &next_packet;
        next_packet_at_us = -1;
        return pdPASS;
    }
    return pdFAIL;
}
static esp_err_t i2s_channel_preload_data(i2s_chan_handle_t channel,
                                           const void *data, size_t size,
                                           size_t *written) {
    (void)channel; (void)data;
    *written = size < preload_left ? size : preload_left;
    preload_left -= *written;
    return ESP_OK;
}
static esp_err_t i2s_channel_write(i2s_chan_handle_t channel,
                                    const void *data, size_t size,
                                    size_t *written, int timeout) {
    (void)channel; (void)data; (void)size; (void)written; (void)timeout;
    assert(!"RUNNING i2s_channel_write must not be called");
    return ESP_FAIL;
}
static esp_err_t i2s_channel_disable(i2s_chan_handle_t channel) {
    assert(channel == tx_chan);
    return disable_result;
}
'''
source += "\n".join(function(name) for name in (
    "player_dma_on_sent", "player_dma_prefill_complete",
    "player_refill_startup_target",
    "player_emit_prepared", "player_publish_stage", "player_emit_staged",
    "player_drain_stage_on_pause", "player_publish_idle_tail",
    "player_idle_tail_remaining_us", "player_output_pending_us",
    "player_receive_running_pcm",
    "my_i2s_channel_disable"))
assert "ret = player_receive_running_pcm(&chnk);" in player
assert "dma_prefill_padded || dma_idle_tail_padded" in player
source += r'''
static void reset(void) {
    player_dma_pending_reset(&dma_pending, 24, 12, 4, 48000);
    atomic_store(&dma_refill_head, 0);
    atomic_store(&dma_refill_tail, 0);
    atomic_store(&dma_staged_bytes, 0);
    atomic_store(&dma_drained, false);
    atomic_store(&dma_gap_scheduled, false);
    atomic_store(&dma_refill_active, true);
    atomic_store(&dma_underruns, 0);
    atomic_store(&dma_zero_scheduled, 0);
    atomic_store(&dma_completed_frames, 0);
    dma_stage_used = dma_buffers_seen = callback_count = 0;
    clock_us = 0;
    ring_count = 2;
    callback_period_us = next_callback_us = 1000;
    next_packet_at_us = -1;
    atomic_store(&dma_next_callback_us, 1000);
    dma_idle_tail_padded = false;
    disable_result = ESP_OK;
    i2sEnabled = true;
    memset(ring, 0, sizeof ring);
    memset(dma_initial_real, 0, sizeof dma_initial_real);
}
int main(void) {
    uint8_t first[8] = {1,2,3,4,5,6,7,8};
    uint8_t rest[16] = {0};
    uint8_t a[12] = {9,10,11,12,13,14,15,16,17,18,19,20};
    uint8_t b[12] = {21,22,23,24,25,26,27,28,29,30,31,32};
    pcm_chunk_fragment_t p = {.payload=(char *)first, .size=8, .prepared=true};
    pcm_chunk_fragment_t r = {.payload=(char *)rest, .size=16, .prepared=true};
    pcm_chunk_fragment_t x = {.payload=(char *)a, .size=12, .prepared=true};
    pcm_chunk_fragment_t y = {.payload=(char *)b, .size=12, .prepared=true};
    reset();
    preload_left = 24;
    assert(player_emit_prepared(0, &p, &p.output_offset, true, p.size) == ESP_OK);
    assert(!player_dma_prefill_complete());
    assert(player_emit_prepared(0, &r, &r.output_offset, true, r.size) == ESP_OK);
    assert(player_dma_prefill_complete());
    assert(dma_initial_real[0] == 12 && dma_initial_real[1] == 12);
    assert(player_emit_staged(0, &x, &x.output_offset, x.size) == ESP_OK);
    assert(player_emit_staged(0, &y, &y.output_offset, y.size) == ESP_OK);
    assert(atomic_load(&dma_staged_bytes) == 24);
    vTaskDelay(1); /* Completed preload 0, refill with A. */
    assert(atomic_load(&dma_staged_bytes) == 12);
    assert(memcmp(ring[0], a, 12) == 0);
    assert(atomic_load(&dma_pending.bytes) == 24);
    vTaskDelay(1); /* Completed preload 1, refill with B. */
    assert(atomic_load(&dma_staged_bytes) == 0);
    assert(memcmp(ring[1], b, 12) == 0);
    vTaskDelay(1); /* A completes; queue empty schedules future silence. */
    assert(atomic_load(&dma_gap_scheduled));
    assert(!atomic_load(&dma_drained) && atomic_load(&dma_underruns) == 0);
    assert(atomic_load(&dma_zero_scheduled) == 1);
    assert(atomic_load(&dma_pending.bytes) == 12);
    assert(atomic_load(&dma_completed_frames) == 9);
    for (unsigned i=0; i<12; ++i) assert(ring[0][i] == 0);
    x.output_offset = 0;
    assert(player_emit_staged(0, &x, &x.output_offset, x.size) != ESP_OK);
    vTaskDelay(1); /* B completes; pending is now zero. */
    assert(atomic_load(&dma_pending.bytes) == 0);
    assert(!atomic_load(&dma_drained) && atomic_load(&dma_underruns) == 0);
    for (unsigned i=0; i<12; ++i) assert(ring[1][i] == 0);
    vTaskDelay(1); /* The first zero descriptor completes now. */
    assert(atomic_load(&dma_drained) && atomic_load(&dma_underruns) == 1);
    assert(atomic_load(&dma_completed_frames) == 12);
    assert(my_i2s_channel_disable(tx_chan) == ESP_OK);
    assert(!i2sEnabled && !atomic_load(&dma_refill_active));
    assert(atomic_load(&dma_refill_head) == 0 && atomic_load(&dma_refill_tail) == 0);
    assert(atomic_load(&dma_staged_bytes) == 0);
    uint32_t head_before_stop = atomic_load(&dma_refill_head);
    uint32_t completed_before_stop = atomic_load(&dma_completed_frames);
    vTaskDelay(1);
    assert(atomic_load(&dma_refill_head) == head_before_stop);
    assert(atomic_load(&dma_completed_frames) == completed_before_stop);
    assert(atomic_load(&dma_isr_inflight) == 0);

    player_dma_pending_reset(&dma_pending, 61440, 3840, 8, 192000);
    assert(player_refill_startup_target() == 9); /* 22.5 ms at 192k/32. */
    player_dma_pending_reset(&dma_pending, 7056, 3528, 4, 44100);
    assert(player_refill_startup_target() == 2); /* 40 ms at 44.1k/16. */

    reset();
    ring_count = 16;
    player_dma_pending_reset(&dma_pending, 192, 12, 4, 192000);
    for (unsigned i=0; i<16; ++i) dma_initial_real[i] = 12;
    atomic_store(&dma_pending.bytes, 192);
    for (unsigned i=0; i<9; ++i) {
        x.output_offset = 0;
        assert(player_emit_staged(0, &x, &x.output_offset, x.size) == ESP_OK);
    }
    for (unsigned i=0; i<8; ++i) vTaskDelay(1);
    assert(!atomic_load(&dma_drained));
    clock_us = 21000; /* Next 20 ms packet arrives one scheduler tick late. */
    x.output_offset = 0;
    assert(player_emit_staged(0, &x, &x.output_offset, x.size) == ESP_OK);
    vTaskDelay(1);
    vTaskDelay(1);
    assert(!atomic_load(&dma_drained));

    reset();
    dma_initial_real[0] = dma_initial_real[1] = 12;
    atomic_store(&dma_pending.bytes, 24);
    p.output_offset = 0;
    assert(player_emit_staged(0, &p, &p.output_offset, p.size) == ESP_OK);
    assert(dma_stage_used == 8);
    assert(atomic_load(&dma_staged_bytes) == 8);
    assert(player_output_pending_us() == 166); /* 24 DMA + 8 staged real bytes. */
    /* The task finds the queue empty before its old 20 ms idle sleep.
       Publish now so the first callback receives the short final block. */
    pcm_chunk_message_t *final_packet = NULL;
    assert(player_receive_running_pcm(&final_packet) == pdFAIL);
    assert(final_packet == NULL);
    assert(dma_stage_used == 0);
    assert(dma_idle_tail_padded);
    assert(atomic_load(&dma_refill_tail) == 1);
    assert(player_output_pending_us() == 166); /* Padding adds no audio. */
    vTaskDelay(1);
    assert(!atomic_load(&dma_gap_scheduled));
    assert(player_output_pending_us() == 104); /* 12 preload + 8 tail bytes. */
    assert(player_drain_stage_on_pause());
    assert(memcmp(first_refill, first, 8) == 0);
    for (unsigned i=8; i<12; ++i) assert(first_refill[i] == 0);
    assert(atomic_load(&dma_pending.bytes) == 0);
    assert(atomic_load(&dma_staged_bytes) == 0);
    assert(atomic_load(&dma_completed_frames) == 8); /* 24 preload + 8 tail bytes. */

    reset();
    x.output_offset = 0;
    assert(player_emit_staged(0, &x, &x.output_offset, x.size) == ESP_OK);
    assert(atomic_load(&dma_refill_tail) == 1);
    disable_result = ESP_FAIL;
    assert(my_i2s_channel_disable(tx_chan) == ESP_FAIL);
    assert(i2sEnabled && !atomic_load(&dma_refill_active));
    vTaskDelay(1);
    assert(atomic_load(&dma_refill_head) == 0);
    assert(atomic_load(&dma_refill_tail) == 1);
    for (unsigned i=0; i<12; ++i) assert(ring[0][i] == 0);
    disable_result = ESP_OK;
    assert(my_i2s_channel_disable(tx_chan) == ESP_OK);
    assert(!i2sEnabled && atomic_load(&dma_refill_tail) == 0);

    /* Normal paced 44.1k/16: a 1152-frame packet ends in a 270-frame
       partial descriptor, and its next packet arrives after 26.1 ms. */
    reset();
    player_dma_pending_reset(&dma_pending, 7056, 3528, 4, 44100);
    callback_period_us = 20000;
    next_callback_us = 20000;
    atomic_store(&dma_next_callback_us, 20000);
    atomic_store(&dma_pending.bytes, 7056);
    dma_initial_real[0] = dma_initial_real[1] = 3528;
    static char filler[3528], packet1[4608], packet2[4608];
    for (unsigned i=0; i<sizeof packet1; ++i) {
        packet1[i] = (char)(i % 127 + 1);
        packet2[i] = (char)(i % 113 + 1);
    }
    pcm_chunk_fragment_t fill = {.payload=filler, .size=sizeof filler, .prepared=true};
    pcm_chunk_fragment_t first_packet = {.payload=packet1, .size=sizeof packet1, .prepared=true};
    pcm_chunk_fragment_t next_fragment = {.payload=packet2, .size=sizeof packet2, .prepared=true};
    assert(player_emit_staged(0, &fill, &fill.output_offset, fill.size) == ESP_OK);
    while (first_packet.output_offset < first_packet.size)
        assert(player_emit_staged(0, &first_packet, &first_packet.output_offset,
                                  first_packet.size) == ESP_OK);
    assert(atomic_load(&dma_refill_tail) == 2);
    next_packet_at_us = 26122;
    pcm_chunk_message_t *packet = NULL;
    for (unsigned i=0; i<8 && !packet; ++i) {
        int result = player_receive_running_pcm(&packet);
        assert(result == PLAYER_PCM_WAIT || result == pdPASS);
        assert(dma_stage_used == 1080);
        assert(!dma_idle_tail_padded);
    }
    assert(packet == &next_packet);
    while (next_fragment.output_offset < next_fragment.size)
        assert(player_emit_staged(0, &next_fragment,
                                  &next_fragment.output_offset,
                                  next_fragment.size) == ESP_OK);
    assert(dma_stage_used == 2160 && !dma_idle_tail_padded);
    vTaskDelay(20);
    assert(!atomic_load(&dma_gap_scheduled));
    vTaskDelay(20);
    assert(memcmp(ring[0], packet1 + 3528, 1080) == 0);
    assert(memcmp(ring[0] + 1080, packet2, 2448) == 0);
    return 0;
}
'''

with tempfile.TemporaryDirectory(prefix="dma-refill-") as directory:
    path = Path(directory)
    (path / "check.c").write_text(source)
    subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror",
                    "-fsanitize=address,undefined", "-fno-sanitize-recover=all",
                    "-I", str(root / "components/lightsnapcast/include"),
                    str(path / "check.c"), "-o", str(path / "check")], check=True)
    subprocess.run([str(path / "check")], check=True, timeout=5)
print("player DMA ISR refill: pass")
