#!/usr/bin/env python3
"""Run the production UART_DATA read loop against bounded fake UART reads."""

from pathlib import Path
import re
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
source = (root / "components/improv_wifi/wifi_provisioning.c").read_text()
match = re.search(r"for \(size_t remaining = event\.size; remaining > 0;\) \{", source)
if not match:
    raise RuntimeError("UART read loop missing")
depth, end = 1, match.end()
while depth:
    depth += (source[end] == "{") - (source[end] == "}")
    end += 1

code = r'''
#include <assert.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>
#define UART_NUM_0 0
#define portMAX_DELAY 0
static uint8_t input[257], received[257];
static size_t available, offset, used, max_read, largest_request;
static int resets;
static int uart_read_bytes(int port, uint8_t *buffer, size_t count, int timeout) {
    (void)port; (void)timeout;
    assert(count <= 128);
    if (count > largest_request) largest_request = count;
    if (count > max_read) count = max_read;
    if (count > available - offset) count = available - offset;
    memcpy(buffer, input + offset, count);
    offset += count;
    return (int)count;
}
static void improv_wifi_handle_serial(const uint8_t *buffer, size_t count) {
    memcpy(received + used, buffer, count);
    used += count;
}
static void improv_wifi_reset_serial(void) { ++resets; }
static void check(size_t size, size_t read_limit, int expected_reset) {
    struct { size_t size; } event = {size};
    uint8_t dtmp[128];
    available = size; offset = used = largest_request = 0;
    max_read = read_limit; resets = 0;
''' + source[match.start():end] + r'''
    if (read_limit) {
        assert(used == size && offset == size && resets == expected_reset);
        assert(memcmp(input, received, size) == 0);
    } else {
        assert(used == 0 && offset == 0 && resets == expected_reset);
    }
    assert(largest_request <= sizeof dtmp);
}
int main(void) {
    for (size_t i = 0; i < sizeof input; ++i) input[i] = (uint8_t)i;
    check(128, 128, 0);
    check(129, 129, 0);
    check(257, 7, 0);
    check(129, 0, 1);
    return 0;
}
'''
with tempfile.TemporaryDirectory(prefix="snap-improv-uart-") as directory:
    path, binary = Path(directory) / "check.c", Path(directory) / "check"
    path.write_text(code)
    subprocess.run(["clang", "-std=c11", "-Wall", "-Wextra", "-Werror",
                    "-fsanitize=address,undefined", "-fno-sanitize-recover=all",
                    str(path), "-o", str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
