#ifndef PLAYER_DMA_PENDING_H
#define PLAYER_DMA_PENDING_H

#include <stdatomic.h>
#include <stdint.h>

typedef struct {
  atomic_uint bytes;
  uint32_t capacity_bytes;
  uint32_t descriptor_bytes;
  uint32_t frame_bytes;
  uint32_t sample_rate;
} player_dma_pending_t;

static inline void player_dma_pending_reset(player_dma_pending_t *state,
                                            uint32_t capacity_bytes,
                                            uint32_t descriptor_bytes,
                                            uint32_t frame_bytes,
                                            uint32_t sample_rate) {
  atomic_store(&state->bytes, 0);
  state->capacity_bytes = capacity_bytes;
  state->descriptor_bytes = descriptor_bytes;
  state->frame_bytes = frame_bytes;
  state->sample_rate = sample_rate;
}

static inline void player_dma_pending_accept(player_dma_pending_t *state,
                                             uint32_t bytes) {
  uint32_t old = atomic_load(&state->bytes);
  uint32_t next;
  do {
    next = bytes > state->capacity_bytes - old
               ? state->capacity_bytes : old + bytes;
  } while (!atomic_compare_exchange_weak(&state->bytes, &old, next));
}

// Reserve a complete RUNNING descriptor before calling the driver: an ISR
// can report an on_sent event before i2s_channel_write returns.
static inline void player_dma_pending_reserve(player_dma_pending_t *state) {
  atomic_fetch_add(&state->bytes, state->descriptor_bytes);
}

static inline uint32_t player_dma_pending_sent(player_dma_pending_t *state,
                                               uint32_t bytes) {
  uint32_t old = atomic_load(&state->bytes);
  uint32_t next;
  do {
    next = bytes >= old ? 0 : old - bytes;
  } while (!atomic_compare_exchange_weak(&state->bytes, &old, next));
  return next;
}

static inline int64_t player_dma_pending_us(const player_dma_pending_t *state) {
  if (!state->frame_bytes || !state->sample_rate) return 0;
  uint32_t bytes = atomic_load(&state->bytes);
  if (bytes > state->capacity_bytes) bytes = state->capacity_bytes;
  return (int64_t)(bytes / state->frame_bytes) *
         1000000LL / state->sample_rate;
}

#endif
