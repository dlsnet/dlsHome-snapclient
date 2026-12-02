#ifndef PLAYER_DMA_LAYOUT_H
#define PLAYER_DMA_LAYOUT_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

// Fixed output capacity; individual Snapcast/FLAC chunks may have any length.
#define PLAYER_DMA_BUFFER_MS 40U
#define PLAYER_DMA_MAX_DESC_BYTES 4092U  // ESP-IDF 6.1 S3 GDMA descriptor limit
#define PLAYER_DMA_MAX_DESCRIPTORS 32U
#define PLAYER_DMA_RAM_RESERVE_BYTES 8192U
#define PLAYER_PCM_QUEUE_MAX_ENTRIES 256U
#define PLAYER_PCM_BUFFER_STANDARD_MAX_MS 2000U
#define PLAYER_PCM_BUFFER_MAX_MS 4000U

typedef struct {
  uint32_t sample_rate;
  uint32_t capacity_frames;
  uint32_t dma_frame_num;
  uint32_t dma_desc_num;
  uint32_t bytes_per_frame;
  uint32_t bytes_per_desc;
  uint32_t total_bytes;
} player_dma_layout_t;

static inline bool player_dma_layout_plan(uint32_t sample_rate, uint32_t channels,
                                          uint32_t bits, player_dma_layout_t *out) {
  if (!out || channels != 2 || (bits != 16 && bits != 24 && bits != 32))
    return false;
  switch (sample_rate) {
    case 44100:
    case 48000:
    case 88200:
    case 96000:
    case 176400:
    case 192000:
      break;
    default:
      return false;
  }

  const uint32_t frame_bytes = (uint32_t)channels * bits / 8U;
  const uint32_t capacity = sample_rate * PLAYER_DMA_BUFFER_MS / 1000U;
  const uint32_t max_frames = PLAYER_DMA_MAX_DESC_BYTES / frame_bytes;
  for (uint32_t frames = max_frames; frames > 0; --frames) {
    if (capacity % frames != 0 || frames * frame_bytes % 4U != 0 ||
        (bits == 24 && frames % 3U != 0))
      continue;
    const uint32_t count = capacity / frames;
    if (count < 2U || count > PLAYER_DMA_MAX_DESCRIPTORS) continue;
    *out = (player_dma_layout_t){
        .sample_rate = sample_rate,
        .capacity_frames = capacity,
        .dma_frame_num = frames,
        .dma_desc_num = count,
        .bytes_per_frame = frame_bytes,
        .bytes_per_desc = frames * frame_bytes,
        .total_bytes = capacity * frame_bytes,
    };
    return true;
  }
  return false;
}

// Queue entry count is only an allocation bound. Runtime duration accounting
// must use each chunk's actual frame count, including any held partial chunk.
static inline bool player_pcm_queue_entries(const player_dma_layout_t *layout,
                                             uint32_t buffer_ms,
                                             uint32_t chunk_frames,
                                             uint32_t *entries) {
  if (!layout || !entries || chunk_frames == 0 ||
      buffer_ms <= PLAYER_DMA_BUFFER_MS ||
      buffer_ms > PLAYER_PCM_BUFFER_MAX_MS)
    return false;
  const uint64_t total_frames =
      (uint64_t)layout->sample_rate * buffer_ms / 1000U;
  if (total_frames <= layout->capacity_frames ||
      chunk_frames > total_frames - layout->capacity_frames) return false;
  if (buffer_ms > PLAYER_PCM_BUFFER_STANDARD_MAX_MS &&
      (layout->sample_rate != 48000U || layout->bytes_per_frame != 6U ||
       (uint64_t)chunk_frames * PLAYER_PCM_QUEUE_MAX_ENTRIES <
           total_frames - layout->capacity_frames)) return false;
  // This bounds pointer storage; insert_pcm_chunk enforces duration using
  // each message's actual frames; shorter FLAC blocks can still exhaust slots.
  *entries = PLAYER_PCM_QUEUE_MAX_ENTRIES;
  return true;
}

#endif  // PLAYER_DMA_LAYOUT_H
