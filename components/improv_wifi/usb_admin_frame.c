#include "usb_admin_frame.h"
#include <string.h>
#include "mbedtls/platform_util.h"

static const uint8_t magic[8] = {'S','N','A','P','A','D','M','1'};

void usb_admin_feed(usb_admin_parser_t *parser, const uint8_t *bytes, size_t length,
                    int64_t now_ms, usb_admin_frame_cb callback, void *arg) {
    if (parser->used && now_ms - parser->last_ms > 1000) {
        mbedtls_platform_zeroize(parser->bytes, sizeof(parser->bytes));
        parser->used = 0;
    }
    for (size_t i = 0; i < length; i++) {
        uint8_t byte = bytes[i];
        if (parser->used < 8) {
            if (byte != magic[parser->used]) {
                parser->used = byte == magic[0] ? 1 : 0;
                if (parser->used) parser->bytes[0] = byte;
                continue;
            }
        }
        parser->bytes[parser->used++] = byte;
        parser->last_ms = now_ms;
        if (parser->used == 10) {
            size_t payload_len = parser->bytes[8] | ((size_t)parser->bytes[9] << 8);
            if (!payload_len || payload_len > 128) {
                mbedtls_platform_zeroize(parser->bytes, sizeof(parser->bytes));
                parser->used = 0;
            }
        } else if (parser->used > 10 &&
                   parser->used == 10 + (size_t)parser->bytes[8] + ((size_t)parser->bytes[9] << 8)) {
            callback(parser->bytes + 10, parser->used - 10, arg);
            mbedtls_platform_zeroize(parser->bytes, sizeof(parser->bytes));
            parser->used = 0;
        }
    }
}
