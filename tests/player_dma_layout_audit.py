#!/usr/bin/env python3
"""Compile production DMA layout planning against supported format boundaries."""
from pathlib import Path
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
source = r'''
#include <assert.h>
#include <stdint.h>
#include "player_dma_layout.h"

static void check(uint32_t rate, uint8_t bits, uint32_t frames,
                  uint32_t desc_frames, uint32_t descriptors, uint32_t bytes) {
    player_dma_layout_t layout;
    assert(player_dma_layout_plan(rate, 2, bits, &layout));
    assert(layout.capacity_frames == frames);
    assert(layout.dma_frame_num == desc_frames);
    assert(layout.dma_desc_num == descriptors);
    assert(layout.bytes_per_desc <= 4092);
    assert(layout.total_bytes == bytes);
    assert(layout.bytes_per_desc * descriptors == bytes);
    if (bits == 24) assert(desc_frames % 3 == 0 && layout.bytes_per_desc % 4 == 0);
    assert(descriptors >= 2);
}
int main(void) {
    const uint32_t rates[] = {44100, 48000, 88200, 96000, 176400, 192000};
    const uint8_t depths[] = {16, 24, 32};
    for (unsigned r = 0; r < sizeof rates / sizeof rates[0]; ++r) {
        for (unsigned d = 0; d < sizeof depths / sizeof depths[0]; ++d) {
            player_dma_layout_t layout;
            assert(player_dma_layout_plan(rates[r], 2, depths[d], &layout));
            assert(layout.capacity_frames == rates[r] * PLAYER_DMA_BUFFER_MS / 1000);
            assert(layout.bytes_per_desc <= PLAYER_DMA_MAX_DESC_BYTES);
            assert(layout.bytes_per_desc == layout.dma_frame_num * layout.bytes_per_frame);
            assert(layout.total_bytes == layout.dma_desc_num * layout.bytes_per_desc);
            if (depths[d] == 24) assert(layout.dma_frame_num % 3 == 0);
        }
    }
    check(44100, 16, 1764, 882, 2, 7056);
    check(48000, 24, 1920, 480, 4, 11520);
    check(96000, 24, 3840, 480, 8, 23040);
    check(192000, 24, 7680, 480, 16, 46080);
    check(192000, 32, 7680, 480, 16, 61440);
    player_dma_layout_t before, after;
    assert(player_dma_layout_plan(44100, 2, 16, &before));
    assert(player_dma_layout_plan(44100, 2, 16, &after));
    assert(before.dma_frame_num == after.dma_frame_num &&
           before.dma_desc_num == after.dma_desc_num); /* 882 -> 1152 frames */
    uint32_t entries;
    assert(player_pcm_queue_entries(&before, 1000, 882, &entries) && entries == 256);
    assert(player_pcm_queue_entries(&after, 1000, 1152, &entries) && entries == 256);
    assert(player_pcm_queue_entries(&before, 1000, 16, &entries) && entries == 256);
    assert(!player_pcm_queue_entries(&before, 40, 882, &entries));
    assert(!player_pcm_queue_entries(&before, 41, 882, &entries));
    assert(!player_pcm_queue_entries(&before, 2001, 882, &entries));
    assert(!player_pcm_queue_entries(&before, 1000, 0, &entries));
    assert(!player_pcm_queue_entries(&before, UINT32_MAX, 1, &entries));
    player_dma_layout_t music, high_rate;
    assert(player_dma_layout_plan(48000, 2, 24, &music));
    assert(player_pcm_queue_entries(&music, 4000, 960, &entries) && entries == 256);
    assert(player_pcm_queue_entries(&music, 4000, 1152, &entries) && entries == 256);
    assert(!player_pcm_queue_entries(&music, 4000, 720, &entries));
    assert(!player_pcm_queue_entries(&music, 4001, 960, &entries));
    assert(player_dma_layout_plan(192000, 2, 32, &high_rate));
    assert(!player_pcm_queue_entries(&high_rate, 4000, 960, &entries));
    assert(player_pcm_queue_entries(&high_rate, 2000, 960, &entries) && entries == 256);
    assert(!player_dma_layout_plan(0, 2, 16, &before));
    assert(!player_dma_layout_plan(12345, 2, 16, &before));
    assert(!player_dma_layout_plan(44100, 1, 16, &before));
    assert(!player_dma_layout_plan(44100, 2, 20, &before));
}
'''
with tempfile.TemporaryDirectory(prefix="player-dma-layout-") as directory:
    path = Path(directory)
    (path / "check.c").write_text(source)
    subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror",
                    "-fsanitize=address,undefined", "-I",
                    str(root / "components/lightsnapcast/include"),
                    str(path / "check.c"), "-o", str(path / "check")], check=True)
    subprocess.run([str(path / "check")], check=True, timeout=5)
print("player DMA layout: pass")
