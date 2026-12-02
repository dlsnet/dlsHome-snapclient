#!/usr/bin/env python3
"""Compile the production player handoff functions with bounded RTOS stubs."""

from pathlib import Path
import re
import subprocess
import tempfile


source = (Path(__file__).resolve().parents[1] / "components/lightsnapcast/player.c").read_text()


def function(name):
    match = re.search(r"^(?:static )?[^\n]+\b" + name + r"\([^;]*?\)\s*\{", source, re.M)
    assert match, name
    depth, end = 1, match.end()
    while depth:
        depth += (source[end] == "{") - (source[end] == "}")
        end += 1
    return source[match.start():end]


program = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdatomic.h>
#include <stdlib.h>
#define pdMS_TO_TICKS(ms) (ms)
#define pdTRUE 1
#define pdFALSE 0
#define pdPASS 1
#define ESP_OK 0
#define portMAX_DELAY 0xffffffffU
#define ESP_LOGE(...) ((void)0)
#define ESP_LOGW(...) ((void)0)
typedef struct { uint32_t generation, totalSize; } pcm_chunk_message_t;
static int freed_chunks,queued_chunks;
typedef int esp_err_t;
typedef unsigned TickType_t;
static int64_t now_us;
static atomic_bool player_stop_requested, player_stopped, player_ready, player_stop_muted;
static atomic_bool local_enabled = ATOMIC_VAR_INIT(true);
static uint32_t player_expected_generation;
static bool player_accept_initial_generation;
static int playerPcmQueueMux = 1, outputControlMux = 2;
static int blocked_gate, blocked_queue, blocked_control, held_output;
static int pending_settings;
static pcm_chunk_message_t *pending_pcm[2];
static int pending_pcm_count;
static unsigned max_wait;
static void *pcmChkQHdl=(void *)1;
static void *snapcastSettingQueueHandle=(void *)2;
static pcm_chunk_message_t *queued_chunk;
static int fail_send;
static uint64_t pcmQueuedFrames, pcmQueueBudgetFrames = 1000;
static uint64_t pcmQueueHighWaterFrames;
static uint32_t pcmQueueFrameBytes = 4;
static atomic_uint pcmHeldBytes;
static atomic_uint dma_staged_bytes;
static atomic_ullong s_decoder_progress;
static atomic_ullong s_queue_drops;
static int free_pcm_chunk(pcm_chunk_message_t *chunk) { freed_chunks++;free(chunk);return 0; }
static int latency_buffer_full(bool *full,unsigned wait) {
    assert(wait <= 20); max_wait = wait > max_wait ? wait : max_wait;
    if (blocked_gate) { now_us += wait * 1000; atomic_store(&player_stop_requested,true);return -1; }
    *full=true;return 0;
}
static int xSemaphoreTake(int mutex,unsigned wait) {
    assert(wait <= 20); max_wait = wait > max_wait ? wait : max_wait;
    if (mutex == outputControlMux) {
        if (blocked_control) { blocked_control--; now_us += wait * 1000;return pdFALSE; }
        assert(!held_output);held_output=1;return pdTRUE;
    }
    assert(mutex == playerPcmQueueMux);
    if (blocked_queue) { now_us += wait * 1000;atomic_store(&player_stop_requested,true);return pdFALSE; }
    return pdTRUE;
}
static int xSemaphoreGive(int mutex) { if (mutex==outputControlMux) { assert(held_output);held_output=0; } return pdTRUE; }
static int xQueueSend(void *queue,pcm_chunk_message_t **chunk,unsigned wait) {
    (void)queue;assert(wait==0 && !queued_chunk);
    if (fail_send) return pdFALSE;
    queued_chunk=*chunk;queued_chunks++;return pdTRUE;
}
static int xQueueReceive(void *queue,void *item,unsigned wait) {
    assert(wait==0);
    if (queue==pcmChkQHdl && queued_chunk) {
        *(pcm_chunk_message_t **)item=queued_chunk;
        queued_chunk=NULL;
        return pdTRUE;
    }
    if (queue==pcmChkQHdl && pending_pcm_count) {
        *(pcm_chunk_message_t **)item=pending_pcm[--pending_pcm_count];
        return pdTRUE;
    }
    if (queue==snapcastSettingQueueHandle && pending_settings) {
        *(uint8_t *)item=1;pending_settings--;return pdTRUE;
    }
    return 0;
}
static unsigned uxQueueSpacesAvailable(void *queue) { (void)queue;return queued_chunk ? 0 : 1; }
static atomic_uint player_ready_generation;
static void *playerTaskHandle = (void *)1;
static bool acknowledge;
static bool muted;
static int notices;
static int64_t esp_timer_get_time(void) { return now_us; }
static esp_err_t audio_set_mute(bool value) { assert(held_output);muted = value;return ESP_OK; }
static void xTaskNotifyGive(void *task) { assert(task == playerTaskHandle); notices++; }
static void vTaskDelay(unsigned ticks) {
    assert(ticks <= 20);
    now_us += ticks * 1000;
    if (!acknowledge) return;
    if (!atomic_load(&player_stop_requested)) atomic_store(&player_stopped, false);
    else if (atomic_load(&player_stop_muted)) atomic_store(&player_stopped, true);
}
'''
program += function("player_drain_queues_for_stop") + "\n" + function("player_stop") + "\n" + function("player_resume") + "\n" + function("player_wait_ready") + "\n" + function("insert_pcm_chunk")
gate_start = source.index("    // Acknowledge the format")
gate_end = source.index("    // wait for early time syncs", gate_start)
program += r'''
static bool configure_disabled_generation(uint32_t generation) {
    bool gotSnapserverConfig = true;
    struct { uint32_t generation; } scSet = {generation};
    do {
''' + source[gate_start:gate_end] + r'''
        return true;
    } while (0);
    return false;
}
int main(void) {
    acknowledge = true;
    assert(player_stop(2000));
    assert(muted && notices == 1 && atomic_load(&player_stop_requested));
    assert(!atomic_load(&player_ready));
    assert(player_stop(20) && notices == 1); /* repeated stop is idempotent */

    int64_t before_resume = now_us;
    assert(player_resume(UINT32_MAX));
    assert(now_us > before_resume && !atomic_load(&player_stopped));
    assert(!atomic_load(&player_stop_requested));
    atomic_store(&player_ready_generation, UINT32_MAX);
    atomic_store(&player_ready, true);
    assert(player_wait_ready(UINT32_MAX, 2000));
    assert(!player_wait_ready(0, 20)); /* equality also handles wraparound */
    pcm_chunk_message_t *old=malloc(sizeof(*old));assert(old);old->generation=0;old->totalSize=4;
    assert(insert_pcm_chunk(old)<0 && freed_chunks==1 && queued_chunks==0);
    assert(atomic_load(&s_queue_drops)==0); /* generation rejection precedes queue admission */

    pcm_chunk_message_t *current=malloc(sizeof(*current));assert(current);
    current->generation=UINT32_MAX;current->totalSize=4;
    assert(insert_pcm_chunk(current)==0 && queued_chunks==1);
    assert(pcmQueueHighWaterFrames==1);
    assert(atomic_load(&s_decoder_progress)==1);
    queued_chunk=NULL;pcmQueuedFrames=0;
    free(current);

    blocked_gate=1;
    pcm_chunk_message_t *at_gate=malloc(sizeof(*at_gate));assert(at_gate);
    at_gate->generation=UINT32_MAX;at_gate->totalSize=4;
    int64_t start=now_us;
    assert(insert_pcm_chunk(at_gate)<0 && now_us-start<=20000);
    assert(freed_chunks==2 && queued_chunks==1 && max_wait<=20);
    blocked_gate=0;
    atomic_store(&player_stop_requested,false);
    blocked_queue=1;
    pcm_chunk_message_t *at_queue=malloc(sizeof(*at_queue));assert(at_queue);
    at_queue->generation=UINT32_MAX;at_queue->totalSize=4;
    start=now_us;
    assert(insert_pcm_chunk(at_queue)<0 && now_us-start<=20000);
    assert(freed_chunks==3 && queued_chunks==1);
    blocked_queue=0;
    atomic_store(&player_stop_requested,false);

    pcmQueueBudgetFrames=2;
    pcm_chunk_message_t *short_block=malloc(sizeof(*short_block));assert(short_block);
    short_block->generation=UINT32_MAX;short_block->totalSize=4;
    assert(insert_pcm_chunk(short_block)==0 && pcmQueuedFrames==1);
    pcm_chunk_message_t *long_block=malloc(sizeof(*long_block));assert(long_block);
    long_block->generation=UINT32_MAX;long_block->totalSize=8;
    assert(insert_pcm_chunk(long_block)==0 && queued_chunk==long_block);
    assert(pcmQueuedFrames==2 && freed_chunks==4); /* actual frames evict oldest */
    assert(atomic_load(&s_queue_drops)==1);
    assert(pcmQueueHighWaterFrames==2);
    queued_chunk=NULL;pcmQueuedFrames=0;free(long_block);
    atomic_store(&pcmHeldBytes, 4);
    pcm_chunk_message_t *blocked_by_held=malloc(sizeof(*blocked_by_held));assert(blocked_by_held);
    blocked_by_held->generation=UINT32_MAX;blocked_by_held->totalSize=8;
    assert(insert_pcm_chunk(blocked_by_held)<0 && freed_chunks==5);
    assert(atomic_load(&s_queue_drops)==3);
    assert(!queued_chunk && pcmQueuedFrames==0);
    atomic_store(&pcmHeldBytes, 0);
    pcm_chunk_message_t *oversized=malloc(sizeof(*oversized));assert(oversized);
    oversized->generation=UINT32_MAX;oversized->totalSize=12;
    assert(insert_pcm_chunk(oversized)<0 && freed_chunks==6);
    assert(atomic_load(&s_queue_drops)==6); /* valid 3-frame chunk exceeds 2-frame budget */
    fail_send=1;
    pcm_chunk_message_t *rejected=malloc(sizeof(*rejected));assert(rejected);
    rejected->generation=UINT32_MAX;rejected->totalSize=4;
    assert(insert_pcm_chunk(rejected)<0 && freed_chunks==7);
    assert(atomic_load(&s_queue_drops)==7);
    fail_send=0;

    acknowledge = false;
    blocked_control=1;
    assert(!player_stop(20));
    assert(atomic_load(&player_stop_requested)); /* timeout retains ownership */
    assert(!atomic_load(&player_ready));
    assert(!atomic_load(&player_stop_muted));
    assert(!player_wait_ready(UINT32_MAX, 20));
    atomic_store(&player_stopped,true);
    blocked_control=1;
    start=now_us;
    acknowledge = true;
    assert(player_resume(0));
    assert(now_us-start==21000 && !atomic_load(&player_stop_requested));
    atomic_store(&player_stop_requested,true);
    atomic_store(&player_stopped,true);
    blocked_control=101;
    start=now_us;
    assert(!player_resume(1));
    assert(now_us-start==2000000 && atomic_load(&player_stop_requested));
    pending_settings=1;
    pending_pcm[0]=malloc(sizeof(*pending_pcm[0]));
    pending_pcm[1]=malloc(sizeof(*pending_pcm[1]));
    assert(pending_pcm[0] && pending_pcm[1]);
    pending_pcm[0]->totalSize=4;
    pending_pcm[1]->totalSize=4;
    pending_pcm_count=2;
    pcmQueuedFrames=2;
    blocked_control=1;
    assert(!player_drain_queues_for_stop());
    assert(pending_pcm_count==2 && pending_settings==1);
    blocked_control=0;
    assert(player_drain_queues_for_stop());
    assert(pending_pcm_count==0 && pending_settings==0 && freed_chunks==9);
    assert(pcmQueuedFrames==0);
    assert(player_stop(2000) && player_resume(14));
    atomic_store(&local_enabled, false);
    assert(!configure_disabled_generation(14));  /* output path skipped */
    assert(player_wait_ready(14, 20));           /* decoder still gets an acknowledgment */
    pcm_chunk_message_t *disabled = malloc(sizeof(*disabled));
    assert(disabled);
    *disabled = (pcm_chunk_message_t){.generation=14, .totalSize=4};
    assert(insert_pcm_chunk(disabled) < 0 && queued_chunk == NULL);
    assert(atomic_load(&s_queue_drops) == 7);
    return 0;
}
'''

assert "ret = player_receive_running_pcm(&chnk);" in source
assert "return player_publish_idle_tail() ? pdFAIL : PLAYER_PCM_ERROR;" in source
assert "xTaskNotifyWait(pdFALSE, pdFALSE, &notifiedValue," in source
assert "i2s_channel_write(channel, fragment->payload + *offset," in source
assert "requested, &written, pdMS_TO_TICKS(20))" in source
stop_branch = source[source.index('if (atomic_load(&player_stop_requested)) {', source.index('static void player_task(void *pvParameters) {')):]
assert stop_branch.index('player_drain_queues_for_stop()') < stop_branch.index('atomic_store(&player_stopped, true)')

with tempfile.TemporaryDirectory() as temp:
    path = Path(temp) / "handoff.c"
    path.write_text(program)
    binary = Path(temp) / "handoff"
    subprocess.run(["clang", "-std=c11", "-Wall", "-Wextra", "-Werror",
                    "-fsanitize=address,undefined", str(path), "-o", str(binary)], check=True)
    subprocess.run([str(binary)], check=True)

print("player handoff: pass")
