#!/usr/bin/env python3
"""Compile the S24 silence packers extracted from the supplied common.c."""

import pathlib
import re
import subprocess
import sys
import tempfile

source = pathlib.Path(sys.argv[1]).read_text()
cases = []
for name in ("S24_LE", "S24_BE"):
    match = re.search(rf"      case SPS_FORMAT_{name}:\n.*?        break;", source, re.S)
    if not match:
        sys.exit(f"missing silence case {name}")
    cases.append(match.group())

program = r'''
#include <stdint.h>
#include <stdio.h>
#include <string.h>
enum { SPS_FORMAT_S24_LE, SPS_FORMAT_S24_BE };
static void pack(int format, int64_t hyper_sample, uint8_t out[4]) {
  char *op = (char *)out;
  int sample_length;
  switch (format) {
CASES
  default: return;
  }
  (void)sample_length;
}
int main(void) {
  const int64_t samples[] = {-1, 0, ((int64_t)1 << 40) - 1};
  const uint8_t expected[2][3][4] = {
    {{0xff, 0xff, 0xff, 0xff}, {0, 0, 0, 0}, {0, 0, 0, 0}},
    {{0xff, 0xff, 0xff, 0xff}, {0, 0, 0, 0}, {0, 0, 0, 0}}
  };
  for (int format = 0; format < 2; format++) {
    for (int i = 0; i < 3; i++) {
      uint8_t out[4] = {0x5a, 0x5a, 0x5a, 0x5a};
      pack(format, samples[i], out);
      if (memcmp(out, expected[format][i], sizeof out)) {
        fprintf(stderr, "FAIL format=%d sample=%d bytes=%02x %02x %02x %02x\n",
                format, i, out[0], out[1], out[2], out[3]);
        return 1;
      }
    }
  }
  puts("PASS: negative, zero, positive in S24_LE and S24_BE");
  return 0;
}
'''.replace("CASES", "\n".join(cases))

with tempfile.TemporaryDirectory() as directory:
    c_file = pathlib.Path(directory) / "test.c"
    binary = pathlib.Path(directory) / "test"
    c_file.write_text(program)
    subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror", str(c_file), "-o", str(binary)], check=True)
    sys.exit(subprocess.run([str(binary)], check=False).returncode)
