#!/usr/bin/env python3
"""Execute the production hard-resync discard statements with held and queued PCM."""

from pathlib import Path
import subprocess
import tempfile


player = (Path(__file__).resolve().parents[1] / "components/lightsnapcast/player.c").read_text()
task = player.index("static void player_task(void *pvParameters) {")
late = player.index("} else if ((age > 0) && (initialSync == 0)) {", task)
timing = player.index("if (empty_queue_resync || timing_resync) {", late)


def block(marker, start):
    begin = player.index(marker, start)
    opening = player.index("{", begin)
    end, depth = opening + 1, 1
    while depth:
        depth += (player[end] == "{") - (player[end] == "}")
        end += 1
    return player[begin:end]


increment = "atomic_fetch_add(&s_resyncs, 1);"
assert player.index(increment, late) < timing
assert player.index(increment, timing) < player.index("lastResyncReason =", timing)
late_held = block("if (chnk != NULL) {", late)
late_queue = block("while (c--) {", late)
timing_held = block("if (chnk != NULL) {", timing)
assert "atomic_load(&pcmHeldBytes) / pcmQueueFrameBytes" in late_held
assert "chnk->totalSize / pcmQueueFrameBytes" in late_queue
assert "atomic_load(&pcmHeldBytes) / pcmQueueFrameBytes" in timing_held

source = r'''
#include <assert.h>
#include <stdint.h>
#include <stdatomic.h>
#include <stdlib.h>
#define pdPASS 1
#define pdFAIL 0
typedef struct { uint32_t totalSize; } pcm_chunk_message_t;
static atomic_ullong s_resyncs, s_resync_dropped_frames;
static atomic_uint pcmHeldBytes;
static uint32_t pcmQueueFrameBytes = 4;
static pcm_chunk_message_t *queued;
static unsigned freed;
static void free_pcm_chunk(pcm_chunk_message_t *chunk) { assert(chunk); ++freed; free(chunk); }
static int player_dequeue_pcm_chunk(pcm_chunk_message_t **chunk, unsigned wait) {
    assert(wait == 0);
    if (!queued) return pdFAIL;
    *chunk = queued;
    queued = NULL;
    atomic_store(&pcmHeldBytes, (*chunk)->totalSize);
    return pdPASS;
}
static pcm_chunk_message_t *make_chunk(uint32_t bytes) {
    pcm_chunk_message_t *chunk = malloc(sizeof *chunk);
    assert(chunk);
    chunk->totalSize = bytes;
    return chunk;
}
static void late_resync(pcm_chunk_message_t *held) {
    pcm_chunk_message_t *chnk = held;
    int ret;
    unsigned c = 1, dropped = 1;
    INCREMENT
    LATE_HELD
    LATE_QUEUE
    assert(dropped == 2 && !chnk);
}
static void timing_resync(pcm_chunk_message_t *held) {
    pcm_chunk_message_t *chnk = held;
    INCREMENT
    TIMING_HELD
    assert(!chnk);
}
int main(void) {
    pcm_chunk_message_t *held = make_chunk(16);
    queued = make_chunk(12);
    atomic_store(&pcmHeldBytes, 8); /* two of four held frames remain */
    late_resync(held);
    assert(atomic_load(&s_resyncs) == 1);
    assert(atomic_load(&s_resync_dropped_frames) == 5); /* 2 held + 3 queued */
    held = make_chunk(16);
    atomic_store(&pcmHeldBytes, 4); /* one of four held frames remains */
    timing_resync(held);
    assert(atomic_load(&s_resyncs) == 2);
    assert(atomic_load(&s_resync_dropped_frames) == 6 && freed == 3);
    return 0;
}
'''
source = (source.replace("INCREMENT", increment)
                .replace("LATE_HELD", late_held)
                .replace("LATE_QUEUE", late_queue)
                .replace("TIMING_HELD", timing_held))
with tempfile.TemporaryDirectory(prefix="player-resync-count-") as directory:
    path = Path(directory)
    cfile, binary = path / "check.c", path / "check"
    cfile.write_text(source)
    subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror",
                    "-fsanitize=address,undefined", "-fno-sanitize-recover=all",
                    str(cfile), "-o", str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
print("player resync discard counts: pass")
