#!/usr/bin/env python3
"""Compile the production I2S write boundary and check progress accounting."""
from pathlib import Path
import subprocess
import tempfile
from player_controls_audit import ROOT, SOURCE, function

check = r'''
int main(void) {
    player_dma_pending_reset(&dma_pending, 64, 64, 4, 44100);
    char pcm[8] = {0};
    pcm_chunk_fragment_t fragment = {.size=sizeof pcm, .payload=pcm, .prepared=true};
    pcmQueueFrameBytes = 4;
    size_t offset = 0;
    partial = 1; // Host stub writes only two bytes per call.
    while (offset < fragment.size)
        assert(player_emit_prepared(0, &fragment, &offset, false, fragment.size) == ESP_OK);
    assert(atomic_load(&s_written_frames) == 2 && s_written_partial_bytes == 0);
    offset = 0;
    partial = 0;
    assert(player_emit_prepared(0, &fragment, &offset, true, fragment.size) == ESP_OK);
    assert(atomic_load(&s_written_frames) == 2); // DMA preload is not played yet.
    offset = 0;
    partial = 2; // Zero-byte I2S write must not advance progress.
    assert(player_emit_prepared(0, &fragment, &offset, false, fragment.size) != ESP_OK);
    assert(atomic_load(&s_written_frames) == 2);
    partial = 1;
    offset = 0;
    assert(player_emit_prepared(0, &fragment, &offset, false, 4) == ESP_OK);
    assert(offset == 2 && s_written_partial_bytes == 2);
    assert(my_i2s_channel_disable(tx_chan) == ESP_OK);
    assert(s_written_partial_bytes == 0);
    partial = 0;
    offset = 0;
    assert(player_emit_prepared(0, &fragment, &offset, false, 2) == ESP_OK);
    assert(atomic_load(&s_written_frames) == 2); // Reset discarded the prior half frame.
    return 0;
}
'''
disable_stub = r'''
static i2s_chan_handle_t tx_chan = (void *)1;
static bool i2sEnabled;
static atomic_bool dma_drained, dma_gap_scheduled;
static atomic_bool dma_refill_active;
static atomic_uint dma_isr_inflight;
static atomic_uint dma_refill_head, dma_refill_tail, dma_staged_bytes;
static uint32_t dma_initial_real[32], dma_buffers_seen;
static bool dma_prefill_padded, dma_idle_tail_padded;
static size_t dma_stage_used;
static esp_err_t i2s_channel_disable(i2s_chan_handle_t channel) {
    assert(channel == tx_chan);
    return ESP_OK;
}
static void vTaskDelay(int ticks) { (void)ticks; }
static int64_t esp_timer_get_time(void) { return 0; }
'''
with tempfile.TemporaryDirectory() as directory:
    source = Path(directory) / 'progress.c'
    binary = Path(directory) / 'progress'
    source.write_text(SOURCE + disable_stub + function('my_i2s_channel_disable') +
                      function('player_emit_prepared') + check)
    subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror',
                    '-I', str(ROOT / 'components/lightsnapcast/include'),
                    str(source), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
print('I2S write progress accounting: pass')
