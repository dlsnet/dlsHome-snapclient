#include <assert.h>
#include <stdint.h>
#include <string.h>
#include "usb_admin_frame.h"

static int calls;
static uint8_t last[129];
static size_t last_len;
static void got(const uint8_t *payload, size_t length, void *arg) {
    (void)arg; calls++; last_len = length; memcpy(last, payload, length);
}
int main(void) {
    usb_admin_parser_t parser = {0};
    const uint8_t good[] = {'S','N','A','P','A','D','M','1', 2,0, 1,0};
    usb_admin_feed(&parser, good, 5, 0, got, NULL);
    assert(calls == 0);
    usb_admin_feed(&parser, good + 5, sizeof(good)-5, 1, got, NULL);
    assert(calls == 1 && last_len == 2 && last[0] == 1);
    uint8_t oversized[] = {'S','N','A','P','A','D','M','1', 129,0, 1};
    usb_admin_feed(&parser, oversized, sizeof(oversized), 2, got, NULL);
    assert(calls == 1);
    uint8_t wrong_magic[] = {'S','N','A','P','A','D','M','0', 2,0, 1,0};
    usb_admin_feed(&parser, wrong_magic, sizeof(wrong_magic), 2, got, NULL);
    assert(calls == 1);
    uint8_t zero_length[] = {'S','N','A','P','A','D','M','1', 0,0};
    usb_admin_feed(&parser, zero_length, sizeof(zero_length), 2, got, NULL);
    assert(calls == 1);
    usb_admin_feed(&parser, good, 5, 3, got, NULL);
    usb_admin_feed(&parser, good + 5, sizeof(good)-5, 1004, got, NULL);
    assert(calls == 1);
    usb_admin_feed(&parser, good, sizeof(good), 1005, got, NULL);
    assert(calls == 2);
    return 0;
}
