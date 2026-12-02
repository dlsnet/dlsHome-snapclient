#!/usr/bin/env python3
"""Compile and check the production wire readers under C sanitizers."""
from pathlib import Path
import subprocess
import tempfile


root = Path(__file__).resolve().parents[1]
code = r'''
#include "buffer.h"
#include <assert.h>
#include <stdint.h>
#include <string.h>

int main(void) {
    const char high[] = {0, 0, 0, (char)0x80};
    const char ones[] = {(char)0xff, (char)0xff, (char)0xff, (char)0xff};
    read_buffer_t reader;
    uint32_t unsigned_value = 0;
    int32_t signed_value = 0;
    buffer_read_init(&reader, high, sizeof high);
    assert(buffer_read_uint32(&reader, &unsigned_value) == 0);
    assert(unsigned_value == UINT32_C(0x80000000));
    buffer_read_init(&reader, ones, sizeof ones);
    assert(buffer_read_uint32(&reader, &unsigned_value) == 0);
    assert(unsigned_value == UINT32_MAX);
    buffer_read_init(&reader, high, sizeof high);
    assert(buffer_read_int32(&reader, &signed_value) == 0);
    assert(signed_value == INT32_MIN);
    reader.index = reader.size + 1;
    assert(buffer_read_uint32(&reader, &unsigned_value) == 1);
    assert(reader.index == reader.size + 1);
    char output[4] = {0};
    write_buffer_t writer;
    buffer_write_init(&writer, output, sizeof output);
    writer.index = writer.size + 1;
    assert(buffer_write_uint32(&writer, UINT32_MAX) == 1);
    assert(writer.index == writer.size + 1);
    return 0;
}
'''
with tempfile.TemporaryDirectory(prefix="snap-buffer-") as directory:
    source = Path(directory) / "check.c"
    binary = Path(directory) / "check"
    source.write_text(code)
    subprocess.run(["cc", "-std=c11", "-fsanitize=address,undefined", "-fno-sanitize-recover=all",
                    "-I", str(root / "components/libbuffer/include"), str(source),
                    str(root / "components/libbuffer/buffer.c"), "-o", str(binary)], check=True)
    result = subprocess.run([str(binary)], capture_output=True, text=True)
    if result.returncode:
        print(next((line for line in result.stderr.splitlines() if "runtime error" in line or "ERROR:" in line), result.stderr[:300]))
    else:
        print("Wire readers handle high-bit values and reject invalid indices")
    raise SystemExit(result.returncode)
