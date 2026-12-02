#!/usr/bin/env python3
"""Exercise the production stall predicate with a clear between its checks."""
from pathlib import Path
import re
import subprocess
import sys
import tempfile


root = Path(__file__).resolve().parents[1]
player = Path(sys.argv[1] if len(sys.argv) > 1 else root / "components/lightsnapcast/player.c").read_text()


def function(name):
    match = re.search(r"^(?:static )?(?:void|bool) " + name + r"\([^;]*?\)\s*\{", player, re.M)
    assert match, name
    depth = 1
    end = match.end()
    while depth:
        depth += (player[end] == "{") - (player[end] == "}")
        end += 1
    return player[match.start():end]


state = player[player.index("static int64_t s_lateSinceUs"):player.index("static void player_note_late_chunks")]
reader = function("player_playback_is_stalled")
recent = re.search(r"\(\(nowUs - (?:s_lastLateUs|lastLateUs)\) <= PLAYER_STALL_EPISODE_GAP_US\) &&", reader)
assert recent
reader = reader[:recent.end()] + "\n         test_clear_after_recent_check() &&" + reader[recent.end():]
source = r"""
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
typedef int portMUX_TYPE;
#define portMUX_INITIALIZER_UNLOCKED 0
static int critical_depth;
static int64_t now_us;
static int64_t esp_timer_get_time(void) { return now_us; }
static void player_note_synced(void);
static void __attribute__((unused)) fake_enter(portMUX_TYPE *mux) { (void)mux; assert(!critical_depth); critical_depth = 1; }
static void __attribute__((unused)) fake_exit(portMUX_TYPE *mux) {
    (void)mux;
    assert(critical_depth);
    critical_depth = 0;
}
#define portENTER_CRITICAL(mux) fake_enter(mux)
#define portEXIT_CRITICAL(mux) fake_exit(mux)
""" + state + function("player_note_late_chunks") + function("player_note_synced") + r"""
static bool test_clear_after_recent_check(void) { player_note_synced(); return true; }
""" + reader + r"""
int main(void) {
    now_us = 7000000; player_note_late_chunks(0);
    now_us = 8500000; player_note_late_chunks(0);
    now_us = 9000000; player_note_late_chunks(0);
    now_us = 10000000;
    assert(!player_playback_is_stalled());
    assert(!s_lateSinceUs && !s_lastLateUs);
    return 0;
}
"""

with tempfile.TemporaryDirectory() as tmp:
    src = Path(tmp) / "stall.c"
    exe = Path(tmp) / "stall"
    src.write_text(source)
    subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror", str(src), "-o", str(exe)], check=True)
    subprocess.run([str(exe)], check=True)
