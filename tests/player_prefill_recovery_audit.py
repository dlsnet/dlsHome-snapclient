#!/usr/bin/env python3
"""A failed READY-state prefill must recreate I2S before accepting more PCM."""

from pathlib import Path
import subprocess
import tempfile

from player_controls_audit import CONTROL_SOURCE, PLAYER, ROOT, function


start = PLAYER.index("          if (preload_failed) {", PLAYER.index("if (server_now(&prefill_now"))
end, depth = PLAYER.index("{", start), 0
while True:
    depth += (PLAYER[end] == "{") - (PLAYER[end] == "}")
    end += 1
    if depth == 0:
        break
abort_block = PLAYER[start:end]

source = CONTROL_SOURCE.replace(
    "static int stalled_writes;",
    "static int stalled_writes, immediate_power_downs, setup_failures;\n"
    "static size_t preload_cursor;",
).replace(
    "(void)channel; (void)data; (void)size; *written = 0; return ESP_OK;",
    "(void)channel; (void)data; *written = size < 8 - preload_cursor "
    "? size : 8 - preload_cursor; preload_cursor += *written; return ESP_OK;",
).replace(
    "(void)channel; disabled_channels++; return ESP_OK;",
    "(void)channel; disabled_channels++; atomic_store(&dma_pending.bytes, 0); "
    "return ESP_OK; /* READY disable leaves IDF's cursor untouched. */",
).replace(
    "(void)channel; (void)setting; reset_channels++;",
    "(void)channel; (void)setting; reset_channels++; "
    "if (setup_failures) { setup_failures--; return ESP_FAIL; } preload_cursor = 0;",
)

check = r'''
int32_t player_send_snapcast_setting(snapcastSetting_t *setting) {
    (void)setting; return pdPASS;
}
static void audio_power_down_immediate(void) { immediate_power_downs++; }
static int my_gptimer_stop(int timer) { (void)timer; return ESP_OK; }
static void abort_prefill(int *sync) {
    bool preload_failed = true;
    pcm_chunk_message_t *chnk = NULL;
    int gptimer = 0;
    int initialSync = *sync;
    do { ABORT_BLOCK } while (0);
    *sync = initialSync;
}
int main(void) {
    player_dma_pending_reset(&dma_pending, 8, 4, 4, 48000);
    char payload[8] = {0};
    pcm_chunk_fragment_t fragment = {.size=8, .payload=payload, .prepared=true};
    assert(player_emit_prepared(tx_chan, &fragment, &fragment.output_offset,
                                true, fragment.size) == ESP_OK);
    assert(preload_cursor == 8 && atomic_load(&dma_pending.bytes) == 8);

    int initial_sync = 0;
    muted = 0;
    abort_prefill(&initial_sync);
    assert(muted && immediate_power_downs == 1 && output_requires_resync);
    assert(preload_cursor == 8 && atomic_load(&dma_pending.bytes) == 0);
    fragment.output_offset = 0;
    assert(player_emit_prepared(tx_chan, &fragment, &fragment.output_offset,
                                true, fragment.size) == ESP_OK);
    assert(fragment.output_offset == 0 && !player_dma_prefill_complete());

    snapcastSetting_t setting = {0};
    pcm_chunk_message_t *held = NULL;
    setup_failures = 1;
    assert(player_reset_output_for_control(&setting, &held, &initial_sync) == ESP_FAIL);
    assert(muted && output_requires_resync && preload_cursor == 8);
    assert(player_reset_output_for_control(&setting, &held, &initial_sync) == ESP_OK);
    assert(!output_requires_resync && preload_cursor == 0 && reset_channels == 2);
    fragment.output_offset = 0;
    assert(player_emit_prepared(tx_chan, &fragment, &fragment.output_offset,
                                true, fragment.size) == ESP_OK);
    assert(fragment.output_offset == 8 && preload_cursor == 8);
    return 0;
}
'''.replace("ABORT_BLOCK", abort_block)

program = (source + function("player_dma_prefill_complete") + "\n" +
           function("player_recover_output_failure") + "\n" +
           function("player_reset_output_for_control") + "\n" +
           function("player_emit_prepared") + check)
with tempfile.TemporaryDirectory(prefix="player-prefill-recovery-") as directory:
    path = Path(directory)
    (path / "check.c").write_text(program)
    subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror",
                    "-Wno-unused-function", "-Wno-unused-variable",
                    "-fsanitize=address,undefined", "-fno-sanitize-recover=all",
                    "-I", str(ROOT / "components/lightsnapcast/include"),
                    str(path / "check.c"), "-o", str(path / "check")], check=True)
    subprocess.run([str(path / "check")], check=True)
print("Player prefill READY-state recovery: pass")
