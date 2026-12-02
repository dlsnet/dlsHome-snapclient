#!/usr/bin/env python3
"""Exercise production board initialization and mute failure paths on host."""
from pathlib import Path
import re
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
board = (root / "components/custom_board/generic_board/board.c").read_text()
main = (root / "main/main.c").read_text()


def function(source, name):
    start = re.search(rf"(?m)^\w[\w\s*]*\b{name}\s*\([^)]*\)\s*\{{", source)
    assert start, name
    depth = 1
    end = start.end()
    while depth:
        depth += (source[end] == "{") - (source[end] == "}")
        end += 1
    return source[start.start():end]


program = r'''
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdlib.h>
#define ESP_OK 0
#define ESP_FAIL -1
#define ESP_ERR_INVALID_STATE -2
#define ESP_LOGW(...) ((void)0)
#define ESP_LOGI(...) ((void)0)
#define AUDIO_MEM_CHECK(tag, ptr, action) do { if (!(ptr)) { action; } } while (0)
typedef int esp_err_t;
typedef void *audio_hal_handle_t;
typedef struct audio_board_handle { audio_hal_handle_t audio_hal; } *audio_board_handle_t;
static audio_board_handle_t board_handle;
static int alloc_fail, codec_fail, frees, mute_result, mute_calls;
static void *audio_calloc(size_t n, size_t size) { return alloc_fail ? NULL : calloc(n, size); }
static void tracked_free(void *p) { frees++; free(p); }
static audio_hal_handle_t audio_board_codec_init(void) { return codec_fail ? NULL : (void *)1; }
static esp_err_t audio_hal_set_mute(audio_hal_handle_t hal, bool mute) {
    assert(hal && mute); mute_calls++; return mute_result;
}
#define TAG "test"
#define free tracked_free
''' + function(board, "audio_board_init") + "\n" + function(board, "audio_board_get_handle") + "\n" + function(main, "audio_set_mute") + r'''
#undef free
int main(void) {
    codec_fail = 1;
    assert(audio_board_init() == NULL);
    assert(audio_board_get_handle() == NULL);
    assert(frees == 1);
    assert(audio_set_mute(true) == ESP_ERR_INVALID_STATE);
    assert(mute_calls == 0);
    codec_fail = 0;
    alloc_fail = 1;
    assert(audio_board_init() == NULL);
    assert(audio_board_get_handle() == NULL);
    alloc_fail = 0;
    assert(audio_board_init() != NULL);
    assert(audio_board_get_handle() == board_handle);
    mute_result = ESP_FAIL;
    assert(audio_set_mute(true) == ESP_FAIL);
    mute_result = ESP_OK;
    assert(audio_set_mute(true) == ESP_OK);
    assert(mute_calls == 2);
    board_handle->audio_hal = NULL;
    assert(audio_set_mute(true) == ESP_ERR_INVALID_STATE);
    assert(mute_calls == 2);
    tracked_free(board_handle);
}
'''
with tempfile.TemporaryDirectory() as directory:
    source = Path(directory) / "board_check.c"
    binary = Path(directory) / "board_check"
    source.write_text(program)
    subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror", str(source), "-o", str(binary)], check=True)
    subprocess.run([str(binary)], check=True)

startup = main[main.index('ESP_LOGI(TAG, "Start codec chip")'):main.index('ESP_LOGI(TAG, "init player")')]
assert re.search(
    r"management_set_audio_fault\(MANAGEMENT_AUDIO_BOARD_FAILED\);\s*"
    r"led_manager_rgb_fatal\(\);\s*"
    r"device_update_health_rollback\(DEVICE_UPDATE_RESULT_BOARD_FAILED\);\s*return;",
    startup,
)
assert main.index("management_start()") < main.index('ESP_LOGI(TAG, "Start codec chip")')
assert re.search(r"if \(audio_hal_ctrl_codec\(", startup)
assert re.search(r"audio_hal_set_mute\(", startup)
assert "management_set_audio_fault(MANAGEMENT_AUDIO_CODEC_FAILED)" in startup
print("board init failure and mute fail-closed: PASS")
