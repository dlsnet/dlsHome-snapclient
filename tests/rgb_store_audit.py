#!/usr/bin/env python3
"""Compile RGB NVS accessors and exercise defaults, persistence and invalid data."""
from pathlib import Path
import re
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
source = (root / 'components/device_management/store.c').read_text()

def function(name):
    match = re.search(r'^esp_err_t ' + name + r'\([^;]*?\)\s*\{', source, re.M)
    assert match, name
    end, depth = match.end(), 1
    while depth:
        depth += (source[end] == '{') - (source[end] == '}')
        end += 1
    return source[match.start():end]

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
static bool present, namespace_present, fail_commit;
static uint16_t stored;
static int commits;
static int nvs_open(const char *name, int mode, nvs_handle_t *handle) {
    assert(name[0] == 'm'); *handle = mode;
    if (mode == NVS_READWRITE) namespace_present = true;
    return mode == NVS_READONLY && !namespace_present ? ESP_ERR_NVS_NOT_FOUND : ESP_OK;
}
static int nvs_get_u16(int handle, const char *key, uint16_t *value) {
    assert(handle == NVS_READONLY && key[0] == 'r');
    if (!present) return ESP_ERR_NVS_NOT_FOUND;
    *value = stored; return ESP_OK;
}
static int nvs_set_u16(int handle, const char *key, uint16_t value) {
    assert(handle == NVS_READWRITE && key[0] == 'r');
    stored = value; present = true; return ESP_OK;
}
static int nvs_commit(int handle) { assert(handle == NVS_READWRITE); commits++; return fail_commit ? ESP_FAIL : ESP_OK; }
static void nvs_close(int handle) { (void)handle; }
''' + function('device_store_rgb_load') + '\n' + function('device_store_rgb_save') + r'''
int main(void) {
    bool off = true; uint8_t brightness = 0;
    assert(device_store_rgb_load(&off, &brightness) == ESP_OK && !off && brightness == 12);
    assert(device_store_rgb_save(true, 0) == ESP_OK && commits == 1);
    off = false; brightness = 50;
    assert(device_store_rgb_load(&off, &brightness) == ESP_OK && off && brightness == 0);
    assert(device_store_rgb_save(false, 101) == ESP_ERR_INVALID_ARG && commits == 1);
    stored = 0;
    assert(device_store_rgb_load(&off, &brightness) == ESP_ERR_INVALID_SIZE);
    fail_commit = true;
    assert(device_store_rgb_save(false, 5) == ESP_FAIL);
    return 0;
}
'''
with tempfile.TemporaryDirectory() as temp:
    path = Path(temp) / 'check.c'
    binary = Path(temp) / 'check'
    path.write_text(code)
    subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror', str(path), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
print('rgb store: pass')
