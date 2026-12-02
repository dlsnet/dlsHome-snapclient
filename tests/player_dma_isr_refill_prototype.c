/* Standalone proof of a task-to-I2S-ISR descriptor handoff.
 * Run: cc -std=c11 -Wall -Wextra -Werror -fsanitize=address,undefined \
 *   tests/player_dma_isr_refill_prototype.c -o /tmp/dma-refill && /tmp/dma-refill
 *
 * In IDF 6.1, on_sent receives the completed DMA buffer before it is queued
 * for i2s_channel_write. Configure auto_clear_before_cb=true and
 * auto_clear_after_cb=false; do not call i2s_channel_write while running.
 */
#include <assert.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>

#define DESC_BYTES 12
#define SLOT_COUNT 3

typedef struct {
  uint8_t bytes[DESC_BYTES];
  uint32_t real_bytes;
} slot_t;

typedef struct {
  slot_t slots[SLOT_COUNT];
  atomic_uint head;  /* ISR owns writes. */
  atomic_uint tail;  /* Task owns writes; published slots only. */
  uint32_t staged;   /* Task only. */
  atomic_uint underruns;
} refill_t;

/* Returns the source bytes accepted; a full slot is published atomically. */
static uint32_t stage(refill_t *q, const uint8_t *src, uint32_t bytes) {
  uint32_t tail = atomic_load_explicit(&q->tail, memory_order_relaxed);
  uint32_t head = atomic_load_explicit(&q->head, memory_order_acquire);
  if (tail - head == SLOT_COUNT) return 0;
  uint32_t take = DESC_BYTES - q->staged;
  if (take > bytes) take = bytes;
  slot_t *slot = &q->slots[tail % SLOT_COUNT];
  memcpy(slot->bytes + q->staged, src, take);
  q->staged += take;
  if (q->staged == DESC_BYTES) {
    slot->real_bytes = DESC_BYTES;
    q->staged = 0;
    atomic_store_explicit(&q->tail, tail + 1, memory_order_release);
  }
  return take;
}

/* A presentation deadline may close a final short block with silence. */
static bool flush_short(refill_t *q) {
  if (!q->staged) return true;
  uint32_t tail = atomic_load_explicit(&q->tail, memory_order_relaxed);
  uint32_t head = atomic_load_explicit(&q->head, memory_order_acquire);
  if (tail - head == SLOT_COUNT) return false;
  slot_t *slot = &q->slots[tail % SLOT_COUNT];
  memset(slot->bytes + q->staged, 0, DESC_BYTES - q->staged);
  slot->real_bytes = q->staged;
  q->staged = 0;
  atomic_store_explicit(&q->tail, tail + 1, memory_order_release);
  return true;
}

/* Bounded callback body: one descriptor copy or silence, no allocation/wait. */
static uint32_t on_sent(refill_t *q, uint8_t completed_dma[DESC_BYTES]) {
  uint32_t head = atomic_load_explicit(&q->head, memory_order_relaxed);
  uint32_t tail = atomic_load_explicit(&q->tail, memory_order_acquire);
  if (head == tail) {
    memset(completed_dma, 0, DESC_BYTES);
    atomic_fetch_add_explicit(&q->underruns, 1, memory_order_relaxed);
    return 0;
  }
  slot_t *slot = &q->slots[head % SLOT_COUNT];
  memcpy(completed_dma, slot->bytes, DESC_BYTES);
  uint32_t real = slot->real_bytes;
  atomic_store_explicit(&q->head, head + 1, memory_order_release);
  return real;
}

int main(void) {
  refill_t q = {0};
  uint8_t dma[DESC_BYTES], first[] = {1,2,3,4,5,6,7};
  uint8_t second[] = {8,9,10,11,12};
  assert(stage(&q, first, sizeof first) == 7);
  assert(atomic_load(&q.tail) == 0); /* ISR cannot see a partial slot. */
  assert(stage(&q, second, sizeof second) == 5);
  assert(atomic_load(&q.tail) == 1);
  assert(on_sent(&q, dma) == DESC_BYTES);
  for (uint8_t i = 0; i < DESC_BYTES; ++i) assert(dma[i] == i + 1);

  assert(stage(&q, first, sizeof first) == 7);
  assert(flush_short(&q));
  assert(on_sent(&q, dma) == 7);
  assert(memcmp(dma, first, 7) == 0);
  for (uint8_t i = 7; i < DESC_BYTES; ++i) assert(dma[i] == 0);

  memset(dma, 0xa5, sizeof dma); /* Detect stale DMA replay on underrun. */
  assert(on_sent(&q, dma) == 0);
  for (uint8_t i = 0; i < DESC_BYTES; ++i) assert(dma[i] == 0);
  assert(atomic_load(&q.underruns) == 1);

  uint8_t fill[DESC_BYTES] = {0};
  for (unsigned i = 0; i < SLOT_COUNT; ++i)
    assert(stage(&q, fill, DESC_BYTES) == DESC_BYTES);
  assert(stage(&q, fill, DESC_BYTES) == 0); /* Producer retains source. */
  assert(on_sent(&q, dma) == DESC_BYTES);
  assert(stage(&q, fill, DESC_BYTES) == DESC_BYTES);
  for (unsigned i = 0; i < SLOT_COUNT; ++i)
    assert(on_sent(&q, dma) == DESC_BYTES);
  assert(atomic_load(&q.head) == atomic_load(&q.tail));
  return 0;
}
