#pragma once
#include <stddef.h>
static inline void mbedtls_platform_zeroize(void *buffer, size_t length) {
    volatile unsigned char *p = (volatile unsigned char *)buffer;
    while (length--) *p++ = 0;
}
