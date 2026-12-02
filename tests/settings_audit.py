#!/usr/bin/env python3
"""Check the production settings JSON decoder against the bundled cJSON."""
from pathlib import Path
import re
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
source = (root / "components/lightsnapcast/snapcast.c").read_text()
match = re.search(r"^int server_settings_message_deserialize\([^;]*?\)\s*\{", source, re.M)
if not match:
    raise RuntimeError("Settings decoder missing")
depth, end = 1, match.end()
while depth:
    depth += (source[end] == "{") - (source[end] == "}")
    end += 1

code = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>
#include <cJSON.h>
#define ESP_LOGE(...) ((void)0)
static const char *TAG = "test";
typedef struct { int32_t buffer_ms, latency; uint32_t volume; bool muted; } server_settings_message_t;
''' + source[match.start():end] + r'''
static void reject(const char *json) {
    server_settings_message_t settings = {777, 777, 777, true};
    assert(server_settings_message_deserialize(&settings, json));
    assert(settings.buffer_ms == 777 && settings.latency == 777 && settings.volume == 777 && settings.muted);
}
int main(void) {
    server_settings_message_t settings = {0};
    assert(!server_settings_message_deserialize(&settings,
        "{\"bufferMs\":1000,\"latency\":-50,\"volume\":100,\"muted\":false}"));
    assert(settings.buffer_ms == 1000 && settings.latency == -50 && settings.volume == 100 && !settings.muted);
    reject("{}");
    reject("{\"bufferMs\":1000,\"volume\":50,\"muted\":false}");
    reject("{\"bufferMs\":1000,\"latency\":0,\"volume\":1.5,\"muted\":false}");
    reject("{\"bufferMs\":1000,\"latency\":0,\"volume\":101,\"muted\":false}");
    reject("{\"bufferMs\":0,\"latency\":0,\"volume\":50,\"muted\":false}");
    reject("{\"bufferMs\":1000,\"latency\":0,\"volume\":50,\"muted\":1}");
    reject("{\"bufferMs\":1000,\"latency\":1000000,\"volume\":50,\"muted\":false}");
    reject("{\"bufferMs\":1000,\"latency\":0,\"volume\":50,\"muted\":false} junk");
    reject("not json");
    return 0;
}
'''
cjson = root / "managed_components/espressif__cjson/cJSON"
with tempfile.TemporaryDirectory(prefix="snap-settings-") as directory:
    path, binary = Path(directory) / "check.c", Path(directory) / "check"
    path.write_text(code)
    subprocess.run(["cc", "-std=c11", "-Wno-deprecated-declarations",
                    "-fsanitize=address,undefined", "-fno-sanitize-recover=all",
                    "-I", str(cjson), str(path), str(cjson / "cJSON.c"), "-lm", "-o", str(binary)], check=True)
    result = subprocess.run([str(binary)], capture_output=True, text=True)
    if result.returncode:
        print(next((line for line in result.stderr.splitlines() if "ERROR:" in line or "runtime error" in line), result.stderr[:300]))
    else:
        print("Settings JSON types and ranges validated")
    raise SystemExit(result.returncode)
