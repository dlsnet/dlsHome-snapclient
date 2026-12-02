#!/usr/bin/env python3
"""Compile the production periodic player diagnostic and check its queue units."""

from pathlib import Path
import re
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
player = (ROOT / "components/lightsnapcast/player.c").read_text()
match = re.search(r"^static void monitor_system_health\([^;]*?\)\s*\{", player, re.M)
assert match
end, depth = match.end(), 1
while depth:
    depth += (player[end] == "{") - (player[end] == "}")
    end += 1
production = player[match.start():end]
predicate_start = player.index("bool empty_queue_resync =", player.index("static void player_task(void *pvParameters) {"))
predicate_end = player.index("if (empty_queue_resync || timing_resync)", predicate_start)
predicates = player[predicate_start:predicate_end]
reason = "lastResyncReason = empty_queue_resync ? 2 : 3;"
assert reason in player[predicate_end:]
assert "lastTimeErrorUs = 0;\n          lastCorrection = 0;\n          lastResyncReason = 0;\n          queuePauseCount = 0;" in player

source = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdarg.h>
#include <stdlib.h>
#include <string.h>
#include "release_telemetry.h"
#define pdTRUE 1
#define MALLOC_CAP_8BIT 1
typedef struct { int codec, sr, bits, ch; uint32_t generation, buf_ms; } snapcastSetting_t;
static const char *TAG = "PLAYER";
static int playerPcmQueueMux = 1, log_count;
static uint64_t pcmQueuedFrames = 882, pcmQueueHighWaterFrames = 2205;
static uint32_t pcmQueueFrameBytes = 4;
static atomic_uint pcmHeldBytes = 3528;
static atomic_ullong s_decoder_progress = 2916, s_written_frames = 1152;
static atomic_ullong s_transmitted_frames;
static atomic_ullong s_queue_drops = 882, s_resync_dropped_frames = 1152;
static atomic_ullong s_resyncs = 3;
static atomic_uint dma_fed_frames, dma_completed_frames, dma_zero_scheduled, dma_underruns;
static int64_t lastTimeErrorUs = -250;
static int lastCorrection = -1;
static unsigned lastResyncReason = 3, queuePauseCount = 2;
static char line[768];
static telemetry_player_t sample;
static int telemetry_calls;
void telemetry_player(const telemetry_player_t *s) { sample = *s; telemetry_calls++; }
static int64_t test_time_us = 2000000;
static int64_t esp_timer_get_time(void) { return test_time_us; }
static int xSemaphoreTake(int mutex, unsigned wait) {
    assert(mutex == 1 && wait == 0); return pdTRUE;
}
static void xSemaphoreGive(int mutex) { assert(mutex == 1); }
static unsigned heap_caps_get_free_size(int caps) { assert(caps == 1); return 1024; }
static unsigned heap_caps_get_largest_free_block(int caps) { assert(caps == 1); return 512; }
static unsigned uxTaskGetNumberOfTasks(void) { return 17; }
static void log_line(const char *tag, const char *fmt, ...) {
    assert(strcmp(tag, "PLAYER") == 0);
    va_list args; va_start(args, fmt);
    vsnprintf(line, sizeof line, fmt, args);
    va_end(args); log_count++;
}
#define ESP_LOGI log_line
'''
check = r'''
static int shortMedianFilter;
static int64_t player_output_pending_us(void) { return 40; }
#define MEDIANFILTER_isFull(filter, limit) ((void)(filter), 1)
static int resync_reason(int msgWaiting, int64_t avg, int64_t shortMedian,
                         int64_t hardResyncThreshold) {
    PREDICATES
    if (empty_queue_resync || timing_resync) {
        REASON
        return (int)lastResyncReason;
    }
    return -1;
}
int main(void) {
    snapcastSetting_t setting = {.codec=2, .sr=44100, .bits=16, .ch=2,
                                 .generation=7, .buf_ms=2000};
    monitor_system_health(&setting);
    monitor_system_health(&setting);
    assert(log_count == 1);
    assert(telemetry_calls == 1 && sample.generation == 7 && sample.buffer_ms == 2000);
    assert(sample.queue_ms == 40 && sample.queue_high_ms == 50);
    assert(sample.decoded_frames == 2916 && sample.written_frames == 1152);
    for (const char **field = (const char *[]){
             "codec=2 fmt=44100:16:2", "decoder_progress=2916",
             "written_frames=1152", "queue_ms=40", "queue_high_ms=50",
             "last_time_error_us=-250", "correction=-1", "last_resync_reason=timing",
             "queue_pauses=2", "queue_drops=882", "resync_dropped_frames=1152",
             "resyncs=3", "task_count=17", "heap=1024 largest=512", NULL}; *field; ++field)
        assert(strstr(line, *field));
    atomic_store(&dma_completed_frames, UINT32_MAX - 2);
    test_time_us += 1000000;
    monitor_system_health(&setting);
    atomic_store(&dma_completed_frames, 5);
    test_time_us += 1000000;
    monitor_system_health(&setting);
    assert(strstr(line, "transmitted_frames=4294967301"));
    assert(sample.transmitted_frames == 4294967301ULL &&
           atomic_load(&s_transmitted_frames) == sample.transmitted_frames);
    assert(resync_reason(0, 20, 600000, 500000) == 3);
    assert(resync_reason(0, 41, 0, 500000) == 2);
    assert(resync_reason(1, 41, 0, 500000) == -1);
    return 0;
}
'''
with tempfile.TemporaryDirectory(prefix="player-diagnostics-") as directory:
    path = Path(directory)
    cfile, binary = path / "check.c", path / "check"
    cfile.write_text(source + production + check.replace("PREDICATES", predicates).replace("REASON", reason))
    subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror",
                    "-I", str(ROOT / "components/lightsnapcast/include"),
                    str(cfile), "-o", str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
print("player periodic diagnostics: pass")
