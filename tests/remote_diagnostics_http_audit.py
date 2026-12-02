"""Compile the real diagnostics handler and verify its HTTP and JSON boundary."""

import json
from pathlib import Path
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
with tempfile.TemporaryDirectory() as folder:
    temp = Path(folder)
    (temp / "ui_http_server.h").write_text(r'''
#pragma once
#include <stdbool.h>
#include <stdint.h>
typedef int esp_err_t;
#define ESP_OK 0
#define ESP_FAIL 1
typedef struct { int unused; } httpd_req_t;
bool management_auth_session_snapshot(httpd_req_t *, uint32_t *);
int httpd_resp_set_status(httpd_req_t *, const char *);
int httpd_resp_set_hdr(httpd_req_t *, const char *, const char *);
int httpd_resp_set_type(httpd_req_t *, const char *);
int httpd_resp_sendstr(httpd_req_t *, const char *);
int httpd_resp_send_chunk(httpd_req_t *, const char *, int);
''')
    (temp / "esp_wifi.h").write_text(r'''
#pragma once
#include "ui_http_server.h"
typedef enum { WIFI_PS_NONE, WIFI_PS_MIN_MODEM, WIFI_PS_MAX_MODEM } wifi_ps_type_t;
typedef enum { WIFI_BW20 = 1, WIFI_BW40, WIFI_BW80, WIFI_BW160, WIFI_BW80_BW80 } wifi_bandwidth_t;
typedef struct { int8_t rssi; uint8_t primary; } wifi_ap_record_t;
#define WIFI_IF_STA 0
esp_err_t esp_wifi_get_ps(wifi_ps_type_t *);
esp_err_t esp_wifi_get_bandwidth(int, wifi_bandwidth_t *);
esp_err_t esp_wifi_sta_get_ap_info(wifi_ap_record_t *);
''')
    (temp / "esp_heap_caps.h").write_text(r'''
#pragma once
#include <stddef.h>
#define MALLOC_CAP_INTERNAL 1
#define MALLOC_CAP_8BIT 2
size_t heap_caps_get_free_size(unsigned);
size_t heap_caps_get_largest_free_block(unsigned);
''')
    harness = temp / "test.c"
    harness.write_text(r'''
#include <assert.h>
#include <limits.h>
#include <stdio.h>
#include <string.h>
#include "ui_http_server.h"
#include "release_telemetry.h"
#include "esp_heap_caps.h"
#if !CONFIG_SNAPCLIENT_USE_SPI_ETHERNET
#include "esp_wifi.h"
#endif
extern esp_err_t management_diagnostics_get(httpd_req_t *);
static int allowed, extreme;
static char status[48], type[48], cache[48], body[10000];
static size_t used, largest_chunk;
#if !CONFIG_SNAPCLIENT_USE_SPI_ETHERNET
static int ps_error, bandwidth_error, ap_error, ps_calls, bandwidth_calls, ap_calls;
static wifi_ps_type_t ps_value = WIFI_PS_NONE;
static wifi_bandwidth_t bandwidth_value = WIFI_BW20;
static wifi_ap_record_t ap_value = {.rssi = -61, .primary = 11};
esp_err_t esp_wifi_get_ps(wifi_ps_type_t *value) {
  ps_calls++; *value = ps_value; return ps_error ? ESP_FAIL : ESP_OK;
}
esp_err_t esp_wifi_get_bandwidth(int interface, wifi_bandwidth_t *value) {
  assert(interface == WIFI_IF_STA);
  bandwidth_calls++; *value = bandwidth_value; return bandwidth_error ? ESP_FAIL : ESP_OK;
}
esp_err_t esp_wifi_sta_get_ap_info(wifi_ap_record_t *value) {
  ap_calls++; *value = ap_value; return ap_error ? ESP_FAIL : ESP_OK;
}
#endif
size_t heap_caps_get_free_size(unsigned caps) {
  assert(caps == (MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT)); return 12345;
}
size_t heap_caps_get_largest_free_block(unsigned caps) {
  assert(caps == (MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT)); return 6789;
}
bool management_auth_session_snapshot(httpd_req_t *req, uint32_t *generation) {
  (void)req; (void)generation; return allowed;
}
int httpd_resp_set_status(httpd_req_t *req, const char *value) {
  (void)req; strcpy(status, value); return ESP_OK;
}
int httpd_resp_set_hdr(httpd_req_t *req, const char *name, const char *value) {
  (void)req; if (!strcmp(name, "Cache-Control")) strcpy(cache, value); return ESP_OK;
}
int httpd_resp_set_type(httpd_req_t *req, const char *value) {
  (void)req; strcpy(type, value); return ESP_OK;
}
int httpd_resp_sendstr(httpd_req_t *req, const char *value) {
  (void)req; assert(used + strlen(value) < sizeof(body));
  strcpy(body + used, value); used += strlen(value); return ESP_OK;
}
int httpd_resp_send_chunk(httpd_req_t *req, const char *value, int len) {
  (void)req; if (!value) return ESP_OK;
  assert(len >= 0 && used + (size_t)len < sizeof(body));
  if ((size_t)len > largest_chunk) largest_chunk = (size_t)len;
  memcpy(body + used, value, len); used += len; body[used] = 0; return ESP_OK;
}
void telemetry_snapshot(telemetry_snapshot_t *s) {
  if (extreme) {
    memset(s, 0xff, sizeof(*s));
    s->count = 0;
    s->uptime_ms = INT64_MAX; s->health_ms = 1; s->player_ms = 1;
    s->recv_age_ms = INT64_MAX; s->stall_recv_age_ms = INT64_MAX;
    s->health.codec = INT_MAX; s->health.rate = LONG_MAX;
    s->health.bits = INT_MAX; s->health.channels = INT_MAX;
    s->health.last_msg_ms = INT64_MAX; s->health.last_tcp_ms = INT64_MAX;
    s->health.last_audio_ms = INT64_MAX;
    s->player.codec = INT_MAX; s->player.rate = LONG_MAX;
    s->player.bits = INT_MAX; s->player.channels = INT_MAX;
    s->player.queue_ms = INT64_MAX; s->player.queue_high_ms = INT64_MAX;
    s->player.time_error_us = INT64_MAX; s->player.correction = INT_MAX;
    return;
  }
  memset(s, 0, sizeof(*s));
  s->boot_id = 123; s->uptime_ms = 5000; s->health_ms = 4000;
  s->player_ms = 4500; s->health.rx_bytes = 42; s->health.reconnects = 2;
  s->recv_calls = 4; s->recv_bytes = 73; s->recv_age_ms = 17;
  s->recv_epoch = 3; s->decoder_forward_wait_ms = 4023;
  s->stall_recv_age_ms = 125; s->stall_max_recv_gap_ms = 750;
  s->stall_max_loop_gap_ms = 80;
  s->decoder_forward_slow_or_failed = 2;
  s->decoder_forward_max_ms = 2010;
  s->player.decoded_frames = 100; s->player.transmitted_frames = 90;
  s->count = 1; s->sequence = 9; s->overflow = 8; s->sync_write_failures = 3;
  s->events[0] = (telemetry_event_record_t){.sequence=9,.uptime_ms=3000,
      .event=TELEMETRY_RECONNECT_PEER_CLOSE,.value=7};
}
const char *telemetry_event_name(telemetry_event_t event) {
  assert(event == TELEMETRY_RECONNECT_PEER_CLOSE); return "reconnect-peer-close";
}
int main(void) {
  httpd_req_t req = {0};
  assert(management_diagnostics_get(&req) == ESP_OK);
  assert(!strcmp(status, "401 Unauthorized"));
  assert(!strstr(body, "rxBytes"));
#if !CONFIG_SNAPCLIENT_USE_SPI_ETHERNET
  assert(ps_calls == 0 && bandwidth_calls == 0 && ap_calls == 0);
#endif
  used = 0; body[0] = 0; allowed = 1;
  assert(management_diagnostics_get(&req) == ESP_OK);
  assert(!strcmp(cache, "no-store") && !strcmp(type, "application/json"));
  puts(body);
#if !CONFIG_SNAPCLIENT_USE_SPI_ETHERNET
  assert(ps_calls == 1 && bandwidth_calls == 1 && ap_calls == 1);
  used = 0; body[0] = 0; ps_value = WIFI_PS_MIN_MODEM; bandwidth_value = WIFI_BW40;
  assert(management_diagnostics_get(&req) == ESP_OK);
  puts(body);
  used = 0; body[0] = 0; ps_error = 1;
  assert(management_diagnostics_get(&req) == ESP_OK);
  puts(body);
  used = 0; body[0] = 0; ps_error = 0; bandwidth_error = 1;
  assert(management_diagnostics_get(&req) == ESP_OK);
  puts(body);
  used = 0; body[0] = 0; ap_error = 1;
  assert(management_diagnostics_get(&req) == ESP_OK);
  puts(body);
  ap_error = 0;
#endif
  used = 0; body[0] = 0; extreme = 1;
  assert(management_diagnostics_get(&req) == ESP_OK);
  puts(body);
  assert(largest_chunk < 2048);
  return 0;
}
''')
    def run(ethernet):
        binary = temp / ("test-ethernet" if ethernet else "test-wifi")
        subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror",
                        f"-DCONFIG_SNAPCLIENT_USE_SPI_ETHERNET={int(ethernet)}",
                        "-I", str(temp), "-I", str(root / "components/lightsnapcast/include"),
                        str(harness), str(root / "components/ui_http_server/management_diagnostics.c"),
                        "-o", str(binary)], check=True)
        return list(map(json.loads, subprocess.check_output([str(binary)], text=True).splitlines()))

    data, changed, ps_failed, bandwidth_failed, disconnected, extreme = run(False)
    ethernet_data, ethernet_extreme = run(True)

assert data["wifi"] == {"powerSave": "none", "staBandwidthSetting": "20MHz", "rssiDbm": -61, "apChannel": 11}
assert changed["wifi"] == {"powerSave": "min-modem", "staBandwidthSetting": "40MHz", "rssiDbm": -61, "apChannel": 11}
assert ps_failed["wifi"] == {"powerSave": None, "staBandwidthSetting": "40MHz", "rssiDbm": -61, "apChannel": 11}
assert bandwidth_failed["wifi"] == {"powerSave": "min-modem", "staBandwidthSetting": None, "rssiDbm": -61, "apChannel": 11}
assert disconnected["wifi"] == {"powerSave": "min-modem", "staBandwidthSetting": None, "rssiDbm": None, "apChannel": None}
assert "wifi" not in ethernet_data and "wifi" not in ethernet_extreme
assert data["internalHeapFree"] == ethernet_data["internalHeapFree"] == 12345
assert data["internalHeapLargest"] == ethernet_data["internalHeapLargest"] == 6789

assert data["bootId"] == 123 and data["uptimeMs"] == 5000
assert data["health"]["rxBytes"] == 42 and data["health"]["reconnects"] == 2
assert (data["recvCalls"], data["recvBytes"], data["recvAgeMs"],
        data["recvEpoch"], data["decoderForwardWaitMs"],
        data["decoderForwardSlowOrFailed"], data["decoderForwardMaxMs"]) == (
            4, 73, 17, 3, 4023, 2, 2010)
assert data["player"]["decodedFrames"] == 100 and data["player"]["transmittedFrames"] == 90
assert data["healthAgeMs"] == 1000 and data["playerAgeMs"] == 500
assert data["sequence"] == 9 and data["overflow"] == 8
assert data["syncWriteFailures"] == 3
assert (data["stallRecvAgeMs"], data["stallMaxRecvGapMs"],
        data["stallMaxLoopGapMs"]) == (125, 750, 80)
assert extreme["bootId"] == 2**32 - 1
assert extreme["stallRecvAgeMs"] == 2**63 - 1
assert extreme["stallMaxRecvGapMs"] == 2**32 - 1
assert data["events"] == [{"sequence": 9, "uptimeMs": 3000,
                           "name": "reconnect-peer-close", "value": 7}]
print("remote diagnostics HTTP checks passed")
