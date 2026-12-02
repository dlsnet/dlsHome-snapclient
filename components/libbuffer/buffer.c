#include "buffer.h"
#include <string.h>

static int buffer_insufficient(size_t size, size_t index, size_t count) {
  return index > size || count > size - index;
}

void buffer_read_init(read_buffer_t *buffer, const char *data, size_t size) {
  buffer->buffer = data;
  buffer->size = size;
  buffer->index = 0;
}

void buffer_write_init(write_buffer_t *buffer, char *data, size_t size) {
  buffer->buffer = data;
  buffer->size = size;
  buffer->index = 0;
}

int buffer_read_buffer(read_buffer_t *buffer, char *data, size_t size) {
  if (buffer_insufficient(buffer->size, buffer->index, size)) {
    return 1;
  }
  if (size) {
    memcpy(data, buffer->buffer + buffer->index, size);
  }
  buffer->index += size;
  return 0;
}

int buffer_write_buffer(write_buffer_t *buffer, const char *data, size_t size) {
  if (buffer_insufficient(buffer->size, buffer->index, size)) {
    return 1;
  }
  if (size) {
    memcpy(buffer->buffer + buffer->index, data, size);
  }
  buffer->index += size;
  return 0;
}

int buffer_read_uint32(read_buffer_t *buffer, uint32_t *data) {
  if (buffer_insufficient(buffer->size, buffer->index, sizeof(uint32_t))) {
    return 1;
  }

  *data = (uint32_t)(uint8_t)buffer->buffer[buffer->index++];
  *data |= (uint32_t)(uint8_t)buffer->buffer[buffer->index++] << 8;
  *data |= (uint32_t)(uint8_t)buffer->buffer[buffer->index++] << 16;
  *data |= (uint32_t)(uint8_t)buffer->buffer[buffer->index++] << 24;
  return 0;
}

int buffer_write_uint32(write_buffer_t *buffer, uint32_t data) {
  if (buffer_insufficient(buffer->size, buffer->index, sizeof(uint32_t))) {
    return 1;
  }

  buffer->buffer[buffer->index++] = data & 0xff;
  buffer->buffer[buffer->index++] = (data >> 8) & 0xff;
  buffer->buffer[buffer->index++] = (data >> 16) & 0xff;
  buffer->buffer[buffer->index++] = (data >> 24) & 0xff;
  return 0;
}

int buffer_read_uint16(read_buffer_t *buffer, uint16_t *data) {
  if (buffer_insufficient(buffer->size, buffer->index, sizeof(uint16_t))) {
    return 1;
  }

  *data = buffer->buffer[buffer->index++] & 0xff;
  *data |= (buffer->buffer[buffer->index++] & 0xff) << 8;
  return 0;
}

int buffer_write_uint16(write_buffer_t *buffer, uint16_t data) {
  if (buffer_insufficient(buffer->size, buffer->index, sizeof(uint16_t))) {
    return 1;
  }

  buffer->buffer[buffer->index++] = data & 0xff;
  buffer->buffer[buffer->index++] = (data >> 8) & 0xff;
  return 0;
}

int buffer_read_uint8(read_buffer_t *buffer, uint8_t *data) {
  if (buffer_insufficient(buffer->size, buffer->index, sizeof(uint8_t))) {
    return 1;
  }

  *data = buffer->buffer[buffer->index++] & 0xff;
  return 0;
}

int buffer_write_uint8(write_buffer_t *buffer, uint8_t data) {
  if (buffer_insufficient(buffer->size, buffer->index, sizeof(uint8_t))) {
    return 1;
  }

  buffer->buffer[buffer->index++] = data & 0xff;
  return 0;
}

int buffer_read_int32(read_buffer_t *buffer, int32_t *data) {
  uint32_t value;
  if (buffer_read_uint32(buffer, &value)) {
    return 1;
  }
  memcpy(data, &value, sizeof(value));
  return 0;
}

int buffer_write_int32(write_buffer_t *buffer, int32_t data) {
  uint32_t value;
  memcpy(&value, &data, sizeof(value));
  return buffer_write_uint32(buffer, value);
}

int buffer_read_int16(read_buffer_t *buffer, int16_t *data) {
  uint16_t value;
  if (buffer_read_uint16(buffer, &value)) {
    return 1;
  }
  memcpy(data, &value, sizeof(value));
  return 0;
}

int buffer_write_int16(write_buffer_t *buffer, int16_t data) {
  uint16_t value;
  memcpy(&value, &data, sizeof(value));
  return buffer_write_uint16(buffer, value);
}

int buffer_read_int8(read_buffer_t *buffer, int8_t *data) {
  uint8_t value;
  if (buffer_read_uint8(buffer, &value)) {
    return 1;
  }
  memcpy(data, &value, sizeof(value));
  return 0;
}

int buffer_write_int8(write_buffer_t *buffer, int8_t data) {
  uint8_t value;
  memcpy(&value, &data, sizeof(value));
  return buffer_write_uint8(buffer, value);
}
