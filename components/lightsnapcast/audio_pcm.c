#include "audio_pcm.h"

#include <string.h>

size_t audio_pcm_wire_sample_bytes(unsigned bits) {
    return bits == 16 ? 2 : (bits == 24 || bits == 32 ? 4 : 0);
}

size_t audio_pcm_i2s_sample_bytes(unsigned bits) {
    return bits == 16 ? 2 : (bits == 24 ? 3 : (bits == 32 ? 4 : 0));
}

static void write_sample(uint8_t *dst, uint32_t value, size_t bytes) {
    for (size_t i = 0; i < bytes; ++i) {
        dst[i] = (uint8_t)(value >> (8 * i));
    }
}

bool audio_pcm_pack_frame(uint8_t *dst, size_t dst_size,
                          int32_t left, int32_t right, unsigned bits) {
    size_t bytes = audio_pcm_i2s_sample_bytes(bits);
    if (!dst || !bytes || dst_size < 2 * bytes ||
        (bits == 16 && (left < INT16_MIN || left > INT16_MAX ||
                        right < INT16_MIN || right > INT16_MAX)) ||
        (bits == 24 && (left < -0x800000 || left > 0x7fffff ||
                        right < -0x800000 || right > 0x7fffff))) {
        return false;
    }
    write_sample(dst, (uint32_t)left, bytes);
    write_sample(dst + bytes, (uint32_t)right, bytes);
    return true;
}

bool audio_pcm_convert_wire(uint8_t *dst, size_t dst_size,
                            const uint8_t *src, size_t src_size,
                            unsigned bits, size_t *frames_written) {
    if (frames_written) *frames_written = 0;
    size_t wire_bytes = audio_pcm_wire_sample_bytes(bits);
    size_t out_bytes = audio_pcm_i2s_sample_bytes(bits);
    if (!dst || !src || !frames_written || !wire_bytes ||
        src_size % (2 * wire_bytes) != 0 ||
        dst_size / (2 * out_bytes) < src_size / (2 * wire_bytes)) {
        return false;
    }

    size_t frames = src_size / (2 * wire_bytes);
    for (size_t frame = 0; frame < frames; ++frame) {
        for (size_t channel = 0; channel < 2; ++channel) {
            memcpy(dst + (frame * 2 + channel) * out_bytes,
                   src + (frame * 2 + channel) * wire_bytes, out_bytes);
        }
    }
    *frames_written = frames;
    return true;
}

bool audio_pcm_apply_gain_scaled(uint8_t *data, size_t size,
                                 unsigned bits, unsigned basis_points) {
    size_t bytes = audio_pcm_i2s_sample_bytes(bits);
    if (!data || !bytes || basis_points > 10000 || size % (2 * bytes) != 0) {
        return false;
    }
    if (basis_points == 10000) return true;

    for (size_t offset = 0; offset < size; offset += bytes) {
        uint32_t raw = 0;
        for (size_t i = 0; i < bytes; ++i) {
            raw |= (uint32_t)data[offset + i] << (8 * i);
        }
        int64_t signed_sample = raw;
        if (raw & ((uint32_t)1 << (bits - 1))) {
            signed_sample -= (int64_t)1 << bits;
        }
        write_sample(data + offset,
                     (uint32_t)(signed_sample * basis_points / 10000), bytes);
    }
    return true;
}

bool audio_pcm_apply_gain(uint8_t *data, size_t size,
                          unsigned bits, unsigned percent) {
    return percent <= 100 && audio_pcm_apply_gain_scaled(data, size, bits, percent * 100);
}

void audio_pcm_level_add(audio_pcm_level_t *level, int32_t sample) {
    uint32_t magnitude = sample < 0 ? (uint32_t)(-(int64_t)sample) : (uint32_t)sample;
    ++level->samples;
    level->nonzero += sample != 0;
    if (magnitude > level->peak) level->peak = magnitude;
}

bool audio_pcm_level_packed(audio_pcm_level_t *level, const uint8_t *data,
                            size_t size, unsigned bits) {
    size_t bytes = audio_pcm_i2s_sample_bytes(bits);
    if (!level || !data || !bytes || size % (2 * bytes) != 0) return false;
    for (size_t offset = 0; offset < size; offset += bytes) {
        uint32_t raw = 0;
        for (size_t i = 0; i < bytes; ++i)
            raw |= (uint32_t)data[offset + i] << (8 * i);
        int64_t signed_sample = raw;
        if (raw & (UINT32_C(1) << (bits - 1)))
            signed_sample -= INT64_C(1) << bits;
        audio_pcm_level_add(level, (int32_t)signed_sample);
    }
    return true;
}

bool audio_pcm_level_window_tick(audio_pcm_level_window_t *window,
                                 uint32_t generation, int64_t now_ms,
                                 bool end, audio_pcm_level_report_t *report) {
    if (!window || !report) return false;
    if (!window->active) {
        if (!end) {
            window->active = true;
            window->generation = generation;
            window->start_ms = now_ms;
        }
        return false;
    }
    bool changed = window->generation != generation;
    if (!end && !changed && now_ms - window->start_ms < 1000) return false;
    *report = (audio_pcm_level_report_t){
        .level = window->level,
        .from_ms = window->start_ms,
        .to_ms = end || changed ? now_ms : window->start_ms + 1000,
        .generation = window->generation,
        .end = end || changed,
    };
    window->level = (audio_pcm_level_t){0};
    window->active = !end;
    window->start_ms = now_ms;
    window->generation = generation;
    return true;
}
