#pragma once
#include <stddef.h>
#include <stdint.h>

typedef struct {
    uint8_t bytes[138];
    size_t used;
    int64_t last_ms;
} usb_admin_parser_t;

typedef void (*usb_admin_frame_cb)(const uint8_t *payload, size_t length, void *arg);
void usb_admin_feed(usb_admin_parser_t *parser, const uint8_t *bytes, size_t length,
                    int64_t now_ms, usb_admin_frame_cb callback, void *arg);
