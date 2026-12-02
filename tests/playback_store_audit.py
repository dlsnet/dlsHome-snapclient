#!/usr/bin/env python3
"""Run production playback NVS accessors with immediate single-key writes."""
from pathlib import Path
import re
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
source = (root / 'components/device_management/store.c').read_text()

def function(name):
    match = re.search(r'^esp_err_t ' + name + r'\([^;]*?\)\s*\{', source, re.M)
    if not match:
        raise RuntimeError(f'missing {name}')
    end, depth = match.end(), 1
    while depth:
        depth += (source[end] == '{') - (source[end] == '}')
        end += 1
    return source[match.start():end]

load = function('device_store_playback_load')
save = function('device_store_playback_save')
assert 'nvs_get_u16' in load and 'nvs_set_u16' in save
assert 'nvs_set_u8' not in save and 'nvs_commit' in save
code = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#define ESP_OK 0
#define ESP_ERR_INVALID_ARG 1
#define ESP_ERR_NVS_NOT_FOUND 2
#define ESP_ERR_INVALID_SIZE 3
#define ESP_FAIL 4
#define NVS_READONLY 0
#define NVS_READWRITE 1
typedef int esp_err_t;
typedef int nvs_handle_t;
static bool namespace_present, present, set_fail;
static uint16_t stored;
static int writes, commits;
static int nvs_open(const char *name, int mode, nvs_handle_t *handle) {
    (void)name; *handle = mode;
    if (mode == NVS_READWRITE) namespace_present = true;
    return mode == NVS_READONLY && !namespace_present ? ESP_ERR_NVS_NOT_FOUND : ESP_OK;
}
static int nvs_get_u16(int handle, const char *key, uint16_t *value) {
    assert(handle == NVS_READONLY && key[0] == 'p');
    if (!present) return ESP_ERR_NVS_NOT_FOUND;
    *value = stored; return ESP_OK;
}
static int nvs_set_u16(int handle, const char *key, uint16_t value) {
    assert(handle == NVS_READWRITE && key[0] == 'p');
    if (set_fail) return ESP_FAIL;
    stored = value; present = true; writes++; return ESP_OK;
}
static int nvs_commit(int handle) { assert(handle == NVS_READWRITE); commits++; return ESP_OK; }
static void nvs_close(int handle) { (void)handle; }
''' + load + '\n' + save + r'''
int main(void) {
    bool enabled = false; uint8_t trim = 0;
    assert(device_store_playback_load(&enabled, &trim) == ESP_OK);
    assert(enabled && trim == 100);
    namespace_present = true; /* namespace exists, but first record is absent */
    assert(device_store_playback_load(&enabled, &trim) == ESP_OK);
    assert(enabled && trim == 100);
    assert(device_store_playback_save(false, 43) == ESP_OK && writes == 1 && commits == 1);
    enabled = true; trim = 100; /* simulated reboot */
    assert(device_store_playback_load(&enabled, &trim) == ESP_OK);
    assert(!enabled && trim == 43);
    assert(device_store_playback_save(true, 101) == ESP_ERR_INVALID_ARG && writes == 1);
    set_fail = true;
    assert(device_store_playback_save(true, 90) == ESP_FAIL && writes == 1 && commits == 1);
    enabled = true; trim = 100; /* rollback after failed write */
    assert(device_store_playback_load(&enabled, &trim) == ESP_OK);
    assert(!enabled && trim == 43);
    set_fail = false;
    stored = 0x0001; /* invalid version must fail closed */
    assert(device_store_playback_load(&enabled, &trim) == ESP_ERR_INVALID_SIZE);
    return 0;
}
'''
with tempfile.TemporaryDirectory() as temp:
    path = Path(temp) / 'check.c'
    binary = Path(temp) / 'check'
    path.write_text(code)
    subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror', str(path), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
print('playback store: pass')
