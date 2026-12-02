#!/usr/bin/env python3
"""Sanitize production PCM allocation failure and fragment cleanup on host."""
from pathlib import Path
import re
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
player = (root / "components/lightsnapcast/player.c").read_text()


def production_function(name):
    match = re.search(r"(?m)^int(?:8|32)_t\s+" + name + r"\s*\(", player)
    assert match, name
    start = match.start()
    brace = player.index("{", start)
    depth = 1
    end = brace + 1
    while depth:
        depth += (player[end] == "{") - (player[end] == "}")
        end += 1
    return player[start:end]


source = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
#include <stdlib.h>
#include <string.h>
#define ESP_LOGE(...) ((void)0)
typedef struct pcm_chunk_fragment pcm_chunk_fragment_t;
struct pcm_chunk_fragment {
    size_t size;
    char *payload;
    pcm_chunk_fragment_t *nextFragment;
    bool prepared;
    size_t output_offset;
};
typedef struct { uint32_t totalSize; pcm_chunk_fragment_t *fragment; } pcm_chunk_message_t;
static void *live[64];
static bool freed[64];
static int objects, payload_calls, header_calls, fail_payload_at, fail_header_at;
static size_t largest, free_bytes;
static const char *TAG = "test";
static void remember(void *p) { assert(p && objects < 64); live[objects] = p; freed[objects++] = false; }
static void *tracked_calloc(size_t n, size_t s) {
    if (++header_calls == fail_header_at) return NULL;
    void *p = calloc(n, s);
    if (p) remember(p);
    return p;
}
static void *tracked_malloc(size_t s) { void *p = malloc(s); if (p) remember(p); return p; }
static void tracked_free(void *p) {
    if (!p) return;
    for (int i = 0; i < objects; i++) {
        if (live[i] == p) { assert(!freed[i]); freed[i] = true; free(p); return; }
    }
    assert(!"untracked free");
}
static size_t heap_caps_get_free_size(uint32_t caps) { (void)caps; return free_bytes; }
static size_t heap_caps_get_largest_free_block(uint32_t caps) { (void)caps; return largest; }
static void *heap_caps_malloc(size_t size, uint32_t caps) {
    (void)caps;
    assert(size > 0);
    if (++payload_calls == fail_payload_at) return NULL;
    return tracked_malloc(size);
}
#define calloc tracked_calloc
#define malloc tracked_malloc
#define free tracked_free
#define MALLOC_CAP_8BIT 1
#define MALLOC_CAP_SPIRAM 2
#define ESP_LOGW(...) ((void)0)
'''
source += production_function("free_pcm_chunk_fragments") + "\n"
source += production_function("free_pcm_chunk") + "\n"
source += production_function("allocate_pcm_chunk_memory_caps") + "\n"
source += production_function("allocate_pcm_chunk_memory") + "\n"
source += r'''
static void reset(void) {
    for (int i = 0; i < objects; i++) assert(freed[i]);
    objects = payload_calls = header_calls = fail_payload_at = fail_header_at = 0;
    largest = free_bytes = 1000;
}
static pcm_chunk_message_t *new_chunk(void) {
    pcm_chunk_message_t *chunk = tracked_calloc(1, sizeof(*chunk));
    assert(chunk);
    chunk->fragment = tracked_calloc(1, sizeof(*chunk->fragment));
    assert(chunk->fragment);
    return chunk;
}
int main(void) {
    reset();
    pcm_chunk_message_t *chunk = new_chunk();
    pcm_chunk_fragment_t *tail = chunk->fragment;
    for (int i = 0; i < 3; i++) {
        tail->payload = tracked_malloc(4);
        tail->size = 4;
        if (i != 2) { tail->nextFragment = tracked_calloc(1, sizeof(*tail)); tail = tail->nextFragment; }
    }
    assert(free_pcm_chunk(chunk) == 0);
    reset();

    chunk = NULL;
    assert(allocate_pcm_chunk_memory(&chunk, 12) == 0);
    assert(chunk && chunk->totalSize == 12 && chunk->fragment->size == 12);
    assert(chunk->fragment->payload);
    assert(free_pcm_chunk(chunk) == 0);
    reset();

    for (int fail = 1; fail <= 2; fail++) {
        chunk = NULL;
        fail_header_at = fail;
        assert(allocate_pcm_chunk_memory(&chunk, 12) < 0);
        assert(chunk == NULL);
        reset();
    }

    chunk = NULL;
    fail_payload_at = 1;
    assert(allocate_pcm_chunk_memory(&chunk, 12) < 0);
    assert(chunk == NULL);
    reset();

    chunk = NULL;
    free_bytes = 3;
    assert(allocate_pcm_chunk_memory(&chunk, 12) < 0);
    assert(chunk == NULL && payload_calls == 0);
    reset();

    chunk = NULL;
    assert(allocate_pcm_chunk_memory(&chunk, 0) < 0);
    assert(chunk == NULL && payload_calls == 0);
    reset();
}
'''

with tempfile.TemporaryDirectory(prefix="pcm-allocation-") as folder:
    path = Path(folder)
    src, binary = path / "check.c", path / "check"
    src.write_text(source)
    subprocess.run(["cc", "-std=c11", "-O0", "-g", "-fsanitize=address,undefined",
                    str(src), "-o", str(binary)], check=True)
    subprocess.run([str(binary)], check=True, timeout=5)
print("PCM allocation ownership passes under ASan/UBSan")
