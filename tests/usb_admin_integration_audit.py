#!/usr/bin/env python3
"""Exercise production USB command dispatch on both network variants without IP stubs."""
from pathlib import Path
import re
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
source = (root / "components/improv_wifi/wifi_provisioning.c").read_text()
main = (root / "main/main.c").read_text().split("void app_main(void) {", 1)[1]
start = main.index("  usb_management_start();")
assert main.index("  if (ret == ESP_OK) ret = management_start();") < start < main.index("  board_handle = audio_board_init();")
assert source.count("usb_serial_jtag_driver_install(") == 1
assert "#if !CONFIG_SNAPCLIENT_USE_SPI_ETHERNET\n          improv_wifi_handle_serial" in source
match = re.search(r"static void admin_frame_received\([^;]*\) \{", source)
assert match
end, depth = match.end(), 1
while depth:
    depth += (source[end] == "{") - (source[end] == "}")
    end += 1
dispatch = source[match.start():end]

check = r'''
#include <assert.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>
#include "usb_admin_frame.h"
#define ESP_OK 0
static int enrolls, replies;
static uint8_t last[44];
static size_t last_len;
static int management_certificate_fingerprint(uint8_t out[32]) {
    for (int i=0;i<32;i++) out[i]=(uint8_t)i;
    return ESP_OK;
}
static int management_auth_enroll(const uint8_t *pass, size_t len) {
    assert(len == 15 && memcmp(pass,"correctpassword",15)==0);
    enrolls++; return ESP_OK;
}
static void improv_serial_write(const unsigned char *bytes, int len) {
    assert(len <= 44); replies++; last_len = len; memcpy(last,bytes,len);
}
''' + dispatch + r'''
static void send(usb_admin_parser_t *parser, const uint8_t *payload, size_t len, int64_t now) {
    uint8_t frame[138] = {'S','N','A','P','A','D','M','1'};
    frame[8] = len & 255; frame[9] = len >> 8;
    memcpy(frame+10,payload,len);
    usb_admin_feed(parser,frame,7,now,admin_frame_received,NULL);
    assert(replies == 0 || last[10] != payload[0]);
    usb_admin_feed(parser,frame+7,3+len,now+1,admin_frame_received,NULL);
}
int main(void) {
    usb_admin_parser_t parser = {0};
    const uint8_t fp[] = {1};
    send(&parser,fp,1,0);
    assert(replies == 1 && last_len == 44 && last[10] == 1 && last[11] == 0);
    for (int i=0;i<32;i++) assert(last[12+i] == i);
    const uint8_t pw[] = "\2correctpassword";
    send(&parser,pw,sizeof(pw)-1,5);
    assert(replies == 2 && enrolls == 1 && last_len == 12 && last[10] == 2 && last[11] == 0);
    uint8_t oversized[11] = {'S','N','A','P','A','D','M','1',129,0,2};
    usb_admin_feed(&parser,oversized,sizeof oversized,6,admin_frame_received,NULL);
    assert(enrolls == 1 && replies == 2);
    return 0;
}
'''
with tempfile.TemporaryDirectory(prefix="usb-admin-") as temp:
    path, binary = Path(temp) / "check.c", Path(temp) / "check"
    path.write_text(check)
    for ethernet in (0, 1):
        subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror",
                        f"-DCONFIG_SNAPCLIENT_USE_SPI_ETHERNET={ethernet}",
                        "-I", str(root / "tests/improv_stub"),
                        "-I", str(root / "components/improv_wifi/include"),
                        str(path), str(root / "components/improv_wifi/usb_admin_frame.c"),
                        "-o", str(binary)], check=True)
        subprocess.run([str(binary)], check=True)
print("USB fingerprint and enrollment dispatch pass on Wi-Fi and Ethernet without an IP dependency")
