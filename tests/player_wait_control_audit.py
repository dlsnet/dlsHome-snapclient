#!/usr/bin/env python3
"""Exercise player wait boundaries with a mute update before final unmute."""

from pathlib import Path
import subprocess
import tempfile

from player_controls_audit import CONTROL_SOURCE, PLAYER, ROOT, function


task = PLAYER[PLAYER.index("static void player_task(void *pvParameters) {"):]
queue_wait = "ret = player_receive_running_pcm(&chnk);"
assert task.count(queue_wait) == 1  # normal PCM wait; prefill has a deadline.
timer_start = task.index("while (!atomic_load(&player_stop_requested) &&\n                 xTaskNotifyWait(")
timer_end = task.index("          // or use simple task delay", timer_start)
timer_wait = task[timer_start:timer_end]
unmute_start = task.index("if (!player_authorize_unmute(prefill_generation))")
unmute_end = task.index("          ESP_LOGI(TAG, \"initial sync age", unmute_start)
final_unmute = task[unmute_start:unmute_end]

# The test sinks call the production settings API from inside each blocked
# boundary. Its output mutex must be free, and the final production unmute
# decision must honor the new setting.
source = CONTROL_SOURCE.replace(
    "static int stalled_writes;",
    "static int stalled_writes;\nstatic void (*during_wait)(void);",
).replace(
    "stalled_writes++; *written = 0; return ESP_OK;",
    "stalled_writes++; if (during_wait) during_wait(); *written = size; return ESP_OK;",
).replace(
    "(void)channel; (void)data; (void)size; *written = 0; return ESP_OK;",
    "(void)channel; (void)data; if (during_wait) during_wait(); *written = size; return ESP_OK;",
).replace(
    "assert(held_output && !held_settings);\n    if (value && fail_mute)",
    "assert(value || (held_output && !held_settings));\n    if (value && fail_mute)",
).replace(
    "else { assert(held_output && !held_settings); held_settings = 1; }",
    "else { assert(!held_settings); held_settings = 1; }",
)

check = r'''
#define pdFALSE 0
static snapcastSetting_t incoming = {.bits=16, .ch=2, .sr=48000,
    .buf_ms=1000, .chkInFrames=960, .volume=50};
static int injections, power_ups;
static void inject_mute(void) {
    during_wait = NULL;
    incoming.muted = true;
    assert(player_send_snapcast_setting(&incoming) == pdPASS);
    assert(muted);
    injections++;
}
static bool audio_power_up(void) { power_ups++; return true; }
static int my_gptimer_stop(int timer) { (void)timer; return ESP_OK; }
void vTaskDelay(unsigned ticks) { (void)ticks; }
static int xTaskNotifyWait(unsigned a, unsigned b, uint32_t *value, unsigned ticks) {
    (void)a; (void)b; assert(ticks == 20);
    if (during_wait) during_wait();
    *value = 1;
    return pdTRUE;
}
static int player_receive_running_pcm(pcm_chunk_message_t **chunk) {
    (void)chunk;
    if (during_wait) during_wait();
    return pdFAIL;
}
static void finish_prefill(uint32_t prefill_generation) {
    FINAL_UNMUTE
}
static void discard_stale_output(void) {
    pcm_chunk_message_t held = {1};
    pcm_chunk_message_t *chunk = &held;
    int initial_sync = 1;
    int before = disabled_channels;
    assert(player_reset_output_for_control(&incoming, &chunk, &initial_sync) == ESP_OK);
    assert(!chunk && !initial_sync && disabled_channels == before + 1);
    assert(!output_requires_resync);
}
static void wait_for_pcm(void) {
    pcm_chunk_message_t *chnk = NULL;
    int ret = pdFAIL;
    QUEUE_WAIT
    assert(ret == pdFAIL);
}
static void wait_for_timer(void) {
    uint32_t notifiedValue = 0;
    int gptimer = 0;
    for (int once = 0; once < 1; once++) {
        TIMER_WAIT
    }
    assert(notifiedValue == 1);
}
int main(void) {
    player_dma_pending_reset(&dma_pending, 64, 64, 4, 48000);
    assert(player_send_snapcast_setting(&incoming) == pdPASS);
    discard_stale_output();
    uint32_t prefill_generation = output_generation;
    during_wait = inject_mute;
    wait_for_pcm();
    assert(injections == 1 && muted);
    finish_prefill(prefill_generation);
    assert(muted && unmutes == 0 && power_ups == 0);
    discard_stale_output();

    incoming.muted = false;
    assert(player_send_snapcast_setting(&incoming) == pdPASS);
    discard_stale_output();
    prefill_generation = output_generation;
    during_wait = inject_mute;
    wait_for_timer();
    assert(injections == 2);
    finish_prefill(prefill_generation);
    assert(muted && unmutes == 0);
    discard_stale_output();

    incoming.muted = false;
    assert(player_send_snapcast_setting(&incoming) == pdPASS);
    discard_stale_output();
    prefill_generation = output_generation;
    char data[4] = {0};
    pcm_chunk_fragment_t fragment = {.size=sizeof data, .payload=data, .prepared=true};
    during_wait = inject_mute;
    assert(player_emit_prepared(tx_chan, &fragment, &fragment.output_offset,
                                false, fragment.size) == ESP_OK);
    assert(injections == 3);
    finish_prefill(prefill_generation);
    assert(muted && unmutes == 0);
    discard_stale_output();

    incoming.muted = false;
    assert(player_send_snapcast_setting(&incoming) == pdPASS);
    discard_stale_output();
    prefill_generation = output_generation;
    fragment.output_offset = 0;
    during_wait = inject_mute;
    assert(player_emit_prepared(tx_chan, &fragment, &fragment.output_offset,
                                true, fragment.size) == ESP_OK);
    assert(injections == 4);
    finish_prefill(prefill_generation);
    assert(muted && unmutes == 0 && !held_output && !held_settings);
    discard_stale_output();
    return 0;
}
'''.replace("FINAL_UNMUTE", final_unmute).replace("QUEUE_WAIT", queue_wait).replace("TIMER_WAIT", timer_wait)

program = (source + function("player_effective_gain_bps_locked") + "\n" +
           function("player_effective_volume_locked") + "\n" +
           function("player_send_snapcast_setting_internal") + "\n" +
           function("player_send_snapcast_setting") + "\n" +
           function("player_authorize_unmute") + "\n" +
           function("player_reset_output_for_control") + "\n" +
           function("player_emit_prepared") + check)
with tempfile.TemporaryDirectory(prefix="player-wait-control-") as directory:
    path = Path(directory)
    (path / "wait.c").write_text(program)
    subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror",
                    "-Wno-unused-function", "-Wno-unused-variable",
                    "-fsanitize=address,undefined", "-fno-sanitize-recover=all",
                    "-I", str(ROOT / "components/lightsnapcast/include"),
                    str(path / "wait.c"), "-o", str(path / "wait")], check=True)
    subprocess.run([str(path / "wait")], check=True)
print("Player wait/control interleavings: pass")
