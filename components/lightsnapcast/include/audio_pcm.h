#ifndef AUDIO_PCM_H
#define AUDIO_PCM_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

/* Stereo, little-endian PCM. Conversion source and destination must not overlap. */
size_t audio_pcm_wire_sample_bytes(unsigned bits);
size_t audio_pcm_i2s_sample_bytes(unsigned bits);
bool audio_pcm_pack_frame(uint8_t *dst, size_t dst_size,
                          int32_t left, int32_t right, unsigned bits);
bool audio_pcm_convert_wire(uint8_t *dst, size_t dst_size,
                            const uint8_t *src, size_t src_size,
                            unsigned bits, size_t *frames_written);
bool audio_pcm_apply_gain(uint8_t *data, size_t size,
                          unsigned bits, unsigned percent);
bool audio_pcm_apply_gain_scaled(uint8_t *data, size_t size,
                                 unsigned bits, unsigned basis_points);

typedef struct {
    uint32_t samples, nonzero, peak;
} audio_pcm_level_t;

void audio_pcm_level_add(audio_pcm_level_t *level, int32_t sample);
bool audio_pcm_level_packed(audio_pcm_level_t *level, const uint8_t *data,
                            size_t size, unsigned bits);

typedef struct {
    audio_pcm_level_t level;
    int64_t start_ms;
    uint32_t generation;
    bool active;
} audio_pcm_level_window_t;

typedef struct {
    audio_pcm_level_t level;
    int64_t from_ms, to_ms;
    uint32_t generation;
    bool end;
} audio_pcm_level_report_t;

bool audio_pcm_level_window_tick(audio_pcm_level_window_t *window,
                                 uint32_t generation, int64_t now_ms,
                                 bool end, audio_pcm_level_report_t *report);

#endif
