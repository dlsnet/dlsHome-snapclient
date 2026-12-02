#!/usr/bin/env python3
"""Compile and exercise the production PCM helper on the host."""

import os
from pathlib import Path
import subprocess
import tempfile


ROOT = Path(__file__).resolve().parents[1]
SOURCE = r'''
#include "audio_pcm.h"
#include <assert.h>
#include <string.h>

static void expect_bytes(const uint8_t *actual, const uint8_t *expected, size_t n) {
    assert(memcmp(actual, expected, n) == 0);
}

static void expect_gain(const uint8_t *input, const uint8_t *expected,
                        size_t size, unsigned bits, unsigned percent) {
    uint8_t data[24];
    assert(size <= sizeof data);
    memcpy(data, input, size);
    assert(audio_pcm_apply_gain(data, size, bits, percent));
    expect_bytes(data, expected, size);
}

int main(void) {
    uint8_t out[16] = {0};
    const uint8_t want16[] = {0x34, 0x12, 0x78, 0x56};
    const uint8_t want24[] = {0x56, 0x34, 0x12, 0xba, 0xdc, 0xfe};
    const uint8_t want32[] = {0x78, 0x56, 0x34, 0x12, 0x00, 0x00, 0x00, 0x80};
    const uint8_t extrema16[] = {0x00, 0x80, 0xff, 0x7f};
    const uint8_t extrema24[] = {0x00, 0x00, 0x80, 0xff, 0xff, 0x7f};
    const uint8_t wire24[] = {0x56, 0x34, 0x12, 0x00, 0xba, 0xdc, 0xfe, 0xff};
    size_t frames = 99;

    assert(audio_pcm_wire_sample_bytes(16) == 2);
    assert(audio_pcm_wire_sample_bytes(24) == 4);
    assert(audio_pcm_wire_sample_bytes(32) == 4);
    assert(audio_pcm_i2s_sample_bytes(16) == 2);
    assert(audio_pcm_i2s_sample_bytes(24) == 3);
    assert(audio_pcm_i2s_sample_bytes(32) == 4);
    assert(audio_pcm_wire_sample_bytes(20) == 0);
    assert(audio_pcm_i2s_sample_bytes(20) == 0);
    assert(15360 / (2 * audio_pcm_wire_sample_bytes(24)) == 1920);
    assert(1920 * 2 * audio_pcm_i2s_sample_bytes(24) == 11520);

    assert(audio_pcm_pack_frame(out, sizeof out, 0x1234, 0x5678, 16));
    expect_bytes(out, want16, sizeof want16);
    assert(audio_pcm_pack_frame(out, sizeof out, 0x123456, -0x012346, 24));
    expect_bytes(out, want24, sizeof want24);
    assert(audio_pcm_pack_frame(out, sizeof out, 0x12345678, INT32_MIN, 32));
    expect_bytes(out, want32, sizeof want32);
    assert(audio_pcm_pack_frame(out, 4, INT16_MIN, INT16_MAX, 16));
    expect_bytes(out, extrema16, sizeof extrema16);
    assert(audio_pcm_pack_frame(out, 6, -0x800000, 0x7fffff, 24));
    expect_bytes(out, extrema24, sizeof extrema24);
    memset(out, 0xa5, sizeof out);
    assert(!audio_pcm_pack_frame(out, 3, 1, 2, 16));
    assert(!audio_pcm_pack_frame(out, sizeof out, 0x8000, 0, 16));
    assert(!audio_pcm_pack_frame(out, sizeof out, 0, 0, 20));
    assert(out[0] == 0xa5 && out[3] == 0xa5);

    uint8_t unaligned[sizeof wire24 + 1] = {0};
    memcpy(unaligned + 1, wire24, sizeof wire24);
    assert(audio_pcm_convert_wire(out + 1, sizeof out - 1, unaligned + 1,
                                  sizeof wire24, 24, &frames));
    assert(frames == 1);
    expect_bytes(out + 1, want24, sizeof want24);
    memset(out, 0xa5, sizeof out);
    frames = 99;
    assert(!audio_pcm_convert_wire(out, 5, wire24, sizeof wire24, 24, &frames));
    assert(!audio_pcm_convert_wire(out, sizeof out, wire24, 7, 24, &frames));
    assert(!audio_pcm_convert_wire(out, sizeof out, wire24, sizeof wire24, 20, &frames));
    assert(frames == 0 && out[0] == 0xa5);

    const uint8_t wire16[] = {0x00, 0x80, 0xff, 0x7f};
    assert(audio_pcm_convert_wire(out, sizeof out, wire16, sizeof wire16, 16, &frames));
    assert(frames == 1);
    expect_bytes(out, extrema16, sizeof extrema16);
    const uint8_t wire32[] = {0x78, 0x56, 0x34, 0x12, 0x00, 0x00, 0x00, 0x80};
    assert(audio_pcm_convert_wire(out, sizeof out, wire32, sizeof wire32, 32, &frames));
    assert(frames == 1);
    expect_bytes(out, want32, sizeof want32);

    uint8_t packet[15360], converted[11521];
    for (size_t i = 0; i < sizeof packet; i += sizeof wire24) {
        memcpy(packet + i, wire24, sizeof wire24);
    }
    memset(converted, 0xa5, sizeof converted);
    assert(audio_pcm_convert_wire(converted, sizeof converted - 1,
                                  packet, sizeof packet, 24, &frames));
    assert(frames == 1920 && frames * 2 * audio_pcm_i2s_sample_bytes(24) == 11520);
    for (size_t i = 0; i < 11520; i += sizeof want24) {
        expect_bytes(converted + i, want24, sizeof want24);
    }
    assert(converted[11520] == 0xa5);

    /* Min/max and mixed-sign stereo pairs: min/max, -1/+1, 0/0. */
    const uint8_t signed16[] = {0x00,0x80, 0xff,0x7f, 0xff,0xff,
                                0x01,0x00, 0x00,0x00, 0x00,0x00};
    const uint8_t one16[] = {0xb9,0xfe, 0x47,0x01, 0,0, 0,0, 0,0, 0,0};
    const uint8_t ninety_nine16[] = {0x48,0x81, 0xb7,0x7e, 0,0, 0,0, 0,0, 0,0};
    expect_gain(signed16, one16, sizeof signed16, 16, 1);
    expect_gain(signed16, ninety_nine16, sizeof signed16, 16, 99);

    const uint8_t signed24[] = {0x00,0x00,0x80, 0xff,0xff,0x7f,
                                0xff,0xff,0xff, 0x01,0x00,0x00,
                                0,0,0, 0,0,0};
    const uint8_t one24[] = {0x52,0xb8,0xfe, 0xae,0x47,0x01,
                             0,0,0, 0,0,0, 0,0,0, 0,0,0};
    const uint8_t ninety_nine24[] = {0xaf,0x47,0x81, 0x50,0xb8,0x7e,
                                     0,0,0, 0,0,0, 0,0,0, 0,0,0};
    expect_gain(signed24, one24, sizeof signed24, 24, 1);
    expect_gain(signed24, ninety_nine24, sizeof signed24, 24, 99);

    const uint8_t signed32[] = {0,0,0,0x80, 0xff,0xff,0xff,0x7f,
                                0xff,0xff,0xff,0xff, 0x01,0,0,0,
                                0,0,0,0, 0,0,0,0};
    const uint8_t one32[] = {0xec,0x51,0xb8,0xfe, 0x14,0xae,0x47,0x01,
                             0,0,0,0, 0,0,0,0, 0,0,0,0, 0,0,0,0};
    const uint8_t ninety_nine32[] = {0x15,0xae,0x47,0x81, 0xea,0x51,0xb8,0x7e,
                                     0,0,0,0, 0,0,0,0, 0,0,0,0, 0,0,0,0};
    expect_gain(signed32, one32, sizeof signed32, 32, 1);
    expect_gain(signed32, ninety_nine32, sizeof signed32, 32, 99);

    uint8_t gain16[] = {0x00, 0x80, 0xff, 0x7f};
    assert(audio_pcm_apply_gain(gain16, sizeof gain16, 16, 100));
    expect_bytes(gain16, wire16, sizeof wire16);
    assert(audio_pcm_apply_gain(gain16, sizeof gain16, 16, 50));
    const uint8_t half16[] = {0x00, 0xc0, 0xff, 0x3f};
    expect_bytes(gain16, half16, sizeof half16);
    uint8_t gain24[] = {0x00, 0x00, 0x80, 0xff, 0xff, 0x7f};
    assert(audio_pcm_apply_gain(gain24, sizeof gain24, 24, 50));
    const uint8_t half24[] = {0x00, 0x00, 0xc0, 0xff, 0xff, 0x3f};
    expect_bytes(gain24, half24, sizeof half24);
    uint8_t gain32[] = {0x00, 0x00, 0x00, 0x80, 0xff, 0xff, 0xff, 0x7f};
    assert(audio_pcm_apply_gain(gain32, sizeof gain32, 32, 50));
    const uint8_t half32[] = {0x00, 0x00, 0x00, 0xc0, 0xff, 0xff, 0xff, 0x3f};
    expect_bytes(gain32, half32, sizeof half32);
    assert(audio_pcm_apply_gain(gain32, sizeof gain32, 32, 0));
    const uint8_t silence[sizeof gain32] = {0};
    expect_bytes(gain32, silence, sizeof silence);
    gain32[0] = 0xa5;
    assert(!audio_pcm_apply_gain(gain32, 7, 32, 50));
    assert(!audio_pcm_apply_gain(gain32, sizeof gain32, 32, 101));
    assert(!audio_pcm_apply_gain(gain32, sizeof gain32, 20, 50));
    assert(gain32[0] == 0xa5);
    uint8_t fine[] = {0x10, 0x27, 0xf0, 0xd8};
    assert(audio_pcm_apply_gain_scaled(fine, sizeof fine, 16, 1));
    const uint8_t fine_expected[] = {1, 0, 0xff, 0xff};
    expect_bytes(fine, fine_expected, sizeof fine);
    uint8_t unity[] = {0x10, 0x27, 0xf0, 0xd8};
    assert(audio_pcm_apply_gain_scaled(unity, sizeof unity, 16, 10000));
    const uint8_t unity_expected[] = {0x10, 0x27, 0xf0, 0xd8};
    expect_bytes(unity, unity_expected, sizeof unity);
    return 0;
}
'''


def main():
    with tempfile.TemporaryDirectory() as temporary:
        test = Path(temporary) / "audio_pcm_check.c"
        binary = Path(temporary) / "audio_pcm_check"
        test.write_text(SOURCE)
        subprocess.run(
            [os.environ.get("CC", "cc"), "-std=c11", "-Wall", "-Wextra", "-Werror",
            "-fsanitize=address,undefined", "-fno-sanitize-recover=all",
             "-I", str(ROOT / "components/lightsnapcast/include"),
             str(test), str(ROOT / "components/lightsnapcast/audio_pcm.c"),
             "-o", str(binary)],
            check=True,
        )
        subprocess.run([str(binary)], check=True)
    print("PCM helper: pass")


if __name__ == "__main__":
    main()
