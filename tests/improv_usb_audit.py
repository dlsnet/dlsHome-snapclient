#!/usr/bin/env python3
"""Exercise production USB read/write loops with the production Improv parser."""

from pathlib import Path
import re
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
source = (root / "components/improv_wifi/wifi_provisioning.c").read_text()


def block(pattern):
    match = re.search(pattern, source)
    if not match:
        raise RuntimeError(f"USB loop missing: {pattern}")
    depth, end = 1, match.end()
    while depth:
        depth += (source[end] == "{") - (source[end] == "}")
        end += 1
    return source[match.start():end]


read_loop = block(r"while \(!ulTaskNotifyTake\(pdTRUE, 0\)\) \{")
write_loop = block(r"for \(size_t sent = 0, stalled = 0; sent < \(size_t\)length;\) \{")
ip_callback = block(r"void improv_wifi_get_local_ip\(uint8_t \*address\) \{")
connected_callback = block(r"bool improv_wifi_is_connected\(void\) \{")
connect_callback = block(r"bool improv_wifi_connect\([^{}]*\) \{")
init_start = source.index("void improv_init(void) {")
url_setup = source[source.index("{", init_start) + 1:
                   source.index("improv_wifi_create();", init_start)]
device_info = re.search(r"improv_wifi_set_device_info\([\s\S]*?\);",
                        source[init_start:]).group().replace(
                            "improv_wifi_set_device_info", "improv.setDeviceInfo")
code = r'''
#include <algorithm>
#include <assert.h>
#include <stdio.h>
#include <stdint.h>
#include <string.h>
#include <string>
#include <vector>
#include "improvWifi.h"
#include "improv_credentials.h"
#include "usb_admin_frame.h"
#include "mbedtls/platform_util.h"

#define pdTRUE 1
#define pdMS_TO_TICKS(ms) (ms)
// The old URL setup uses utoa; keep it compilable so this audit fails on the old behavior.
#define CONFIG_WEB_PORT 8000
#define CF_ESP32 ImprovTypes::CF_ESP32
[[maybe_unused]] static char *utoa(unsigned n, char *out, int base) {
    assert(base == 10);
    snprintf(out, 6, "%u", n);
    return out;
}
static ImprovWiFi improv;
static usb_admin_parser_t admin_parser;
static int64_t clock_us;
static int64_t esp_timer_get_time(void) { return clock_us; }
static int admin_frames;
static void admin_frame_received(const uint8_t *payload, size_t length, void *) {
    assert(length == 1 && payload[0] == 1);
    admin_frames++;
}
static std::vector<uint8_t> input, output;
static size_t consumed, read_limit, write_limit, largest_read;
static size_t read_calls, empty_reads, required_empty_reads;
static int attempts, resets, zero_writes, write_calls, write_errors;
static uint32_t current_ip;
static int ip_reads;
static int delays, disconnects, dhcp_after;
static bool ap_associated;
static bool provisioning;
static bool wifi_started = true, pending_old_connect, deferred_disconnect;
static bool fail_rollback_connect, backoff_scheduled;
static int stops, starts, rollback_connects;
static wifi_config_t saved_config{};
static int config_writes;
static std::vector<std::vector<uint8_t>> state_frames;
typedef struct { struct { uint32_t addr; } ip; } esp_netif_ip_info_t;
typedef int esp_netif_t;
typedef struct { int unused; } wifi_ap_record_t;
#define ESP_OK 0
#define ESP_ERR_WIFI_NOT_CONNECT 1
#define WIFI_IF_STA 0
typedef int esp_err_t;
static int esp_wifi_sta_get_ap_info(wifi_ap_record_t *) {
    return ap_associated ? ESP_OK : ESP_ERR_WIFI_NOT_CONNECT;
}
static int esp_wifi_get_config(int, wifi_config_t *config) {
    *config = saved_config;
    return ESP_OK;
}
static int esp_wifi_set_config(int, const wifi_config_t *config) {
    assert(!wifi_started);
    saved_config = *config;
    ++config_writes;
    return ESP_OK;
}
static int esp_wifi_stop() {
    ++stops;
    wifi_started = false;
    ap_associated = false;
    pending_old_connect = false;
    deferred_disconnect = true;
    current_ip = 0;
    return ESP_OK;
}
static int esp_wifi_start() { ++starts; wifi_started = true; return ESP_OK; }
static int wifi_provisioning_begin() {
    assert(!provisioning);
    provisioning = true;
    return esp_wifi_stop();
}
static void wifi_provisioning_end() {
    assert(provisioning);
    provisioning = false;
    if (!current_ip) backoff_scheduled = true;
    if (deferred_disconnect) {
        deferred_disconnect = false;
        if (!current_ip) assert(memcmp(saved_config.sta.ssid, "dlsHome", 7) == 0);
    }
}
static int wifi_reconnect() {
    ++rollback_connects;
    if (fail_rollback_connect) return 2;
    ap_associated = true;
    return ESP_OK;
}
#define esp_err_to_name(err) "test error"
static int esp_wifi_connect() {
    assert(wifi_started);
    ap_associated = true;
    return ESP_OK;
}
static int *get_current_netif() { static int netif; return &netif; }
static int esp_netif_get_ip_info(int *, esp_netif_ip_info_t *info) {
    ++ip_reads;
    info->ip.addr = current_ip;
    return ESP_OK;
}
static void vTaskDelay(int ticks_ms) {
    clock_us += (int64_t)ticks_ms * 1000;
    assert(++delays <= 40 && "connection wait must be bounded");
    if (dhcp_after > 0 && delays == dhcp_after) current_ip = 0x1701a8c0;
}
static void capture(const unsigned char *bytes, int length) {
    state_frames.emplace_back(bytes, bytes + length);
}
#define TAG "IMPROV"
#define ESP_LOGE(tag, format, ...) (++write_errors)
#define ESP_LOGW(tag, format, ...) ((void)0)
static bool connect(const char *, size_t, const char *, size_t) {
    ++attempts;
    return false;
}
static int ulTaskNotifyTake(int, int) {
    return consumed == input.size() && empty_reads >= required_empty_reads;
}
static int usb_serial_jtag_read_bytes(void *buffer, uint32_t size, uint32_t) {
    largest_read = std::max(largest_read, (size_t)size);
    assert(size <= 128);
    ++read_calls;
    if (consumed == input.size()) { ++empty_reads; return 0; }
    if (read_calls % 4 == 0) return 0;
    size_t count = std::min({(size_t)size, input.size() - consumed, read_limit});
    memcpy(buffer, input.data() + consumed, count);
    consumed += count;
    return (int)count;
}
static int improv_wifi_handle_serial(const uint8_t *bytes, size_t size) {
    improv.handleSerial(bytes, size);
    return 0;
}
static void improv_wifi_reset_serial(void) { ++resets; improv.resetSerial(); }
static bool improv_wifi_serial_busy(void) { return improv.serialBusy(); }
static int usb_serial_jtag_write_bytes(const void *bytes, size_t size, uint32_t) {
    ++write_calls;
    if (zero_writes > 0) { --zero_writes; return 0; }
    size_t count = std::min(size, write_limit);
    const uint8_t *p = static_cast<const uint8_t *>(bytes);
    output.insert(output.end(), p, p + count);
    return (int)count;
}
static void pump() {
    uint8_t dtmp[128];
    unsigned idle_reads = 0;
''' + read_loop + r'''
}
static void send(const unsigned char *txData, int length) {
''' + write_loop + r'''
}
''' + ip_callback + r'''
''' + connected_callback + r'''
''' + connect_callback + r'''
static void configure_device(ImprovWiFi &improv) {
''' + url_setup + device_info + r'''
}
static void expect_device_url(const std::vector<uint8_t> &response) {
    const std::string expected = "https://192.168.1.23";
    assert(response[7] == ImprovTypes::TYPE_RPC_RESPONSE);
    assert(response.size() == expected.size() + 13);
    assert(response[11] == expected.size());
    assert(std::equal(expected.begin(), expected.end(), response.begin() + 12));
}
static std::vector<uint8_t> frame(const std::string &ssid,
                                  const std::string &password = "") {
    std::vector<uint8_t> rpc = {ImprovTypes::WIFI_SETTINGS,
        (uint8_t)(2 + ssid.size() + password.size()), (uint8_t)ssid.size()};
    rpc.insert(rpc.end(), ssid.begin(), ssid.end());
    rpc.push_back((uint8_t)password.size());
    rpc.insert(rpc.end(), password.begin(), password.end());
    std::vector<uint8_t> out = {'I','M','P','R','O','V',1,3,(uint8_t)rpc.size()};
    out.insert(out.end(), rpc.begin(), rpc.end());
    uint8_t sum = 0;
    for (uint8_t byte : out) sum += byte;
    out.push_back(sum);
    return out;
}
int main() {
    improv.setCustomConnectWiFi(connect);
    auto first = frame("one"), second = frame("two");
    input = first;
    input.insert(input.end(), second.begin(), second.end());
    for (size_t limit : {size_t(1), size_t(7), size_t(128)}) {
        consumed = largest_read = read_calls = empty_reads = required_empty_reads = 0;
        read_limit = limit; attempts = resets = 0;
        pump();
        assert(consumed == input.size() && largest_read == 128 && attempts == 2 && resets == 0);
    }
    input.assign(first.begin(), first.begin() + 12);
    consumed = read_calls = empty_reads = 0;
    read_limit = 128; required_empty_reads = 50; attempts = resets = 0;
    pump();
    assert(resets == 1 && attempts == 0);
    input = second;
    consumed = read_calls = empty_reads = required_empty_reads = 0;
    pump();
    assert(attempts == 1);
    input.assign(1, 'S');
    input.insert(input.end(), second.begin(), second.end());
    admin_parser = {};
    consumed = read_calls = empty_reads = required_empty_reads = attempts = 0;
    pump();
    assert(attempts == 1);
    for (const auto &credential_frame : {frame("Ssid"), frame("ssid", "paSsword")}) {
        input = credential_frame;
        admin_parser = {};
        improv.resetSerial();
        consumed = read_calls = empty_reads = required_empty_reads = attempts = 0;
        pump();
        assert(attempts == 1 && "Improv owns S bytes inside its active frame");
    }
    input = {'S','N','A','P','A','D','M','1',1,0,1};
    admin_parser = {};
    improv.resetSerial();
    consumed = read_calls = empty_reads = required_empty_reads = attempts = admin_frames = 0;
    pump();
    assert(admin_frames == 1 && attempts == 0);
    const unsigned char reply[] = {'I','M','P','R','O','V',1,4,2,3,0,0};
    write_limit = 3;
    send(reply, sizeof reply);
    assert(output.size() == sizeof reply &&
           memcmp(output.data(), reply, sizeof reply) == 0);
    output.clear();
    write_calls = write_errors = 0;
    zero_writes = 2;
    send(reply, sizeof reply);
    assert(output.size() == sizeof reply &&
           memcmp(output.data(), reply, sizeof reply) == 0 &&
           write_calls == 6 && write_errors == 0);
    output.clear();
    write_calls = write_errors = 0;
    resets = 0;
    zero_writes = 100;
    send(reply, sizeof reply);
    assert(output.empty() && write_calls == 3 && write_errors == 1 && resets == 1);

    ImprovWiFi state_improv;
    configure_device(state_improv);
    state_improv.serialWrite(capture);
    state_improv.setCustomisConnected(improv_wifi_is_connected);
    state_improv.setCustomGetLocalIpCallback(improv_wifi_get_local_ip);
    ap_associated = true;
    std::vector<uint8_t> request = {'I','M','P','R','O','V',1,3,2,
                                    ImprovTypes::GET_CURRENT_STATE,0};
    uint8_t checksum = 0;
    for (uint8_t byte : request) checksum += byte;
    request.push_back(checksum);
    for (uint32_t ip : {uint32_t(0), uint32_t(0x1701a8c0)}) {
        current_ip = ip;
        ip_reads = 0;
        delays = 0;
        state_frames.clear();
        uint8_t address[4] = {};
        improv_wifi_get_local_ip(address);
        assert(ip_reads == 1);
        assert(address[0] == (ip ? 192 : 0) && address[1] == (ip ? 168 : 0) &&
               address[2] == (ip ? 1 : 0) && address[3] == (ip ? 23 : 0));
        state_improv.handleSerial(request.data(), request.size());
        assert(delays == 0);
        assert(ip_reads == (ip ? 3 : 2) &&
               state_frames.size() == (ip ? 2u : 1u));
        assert(state_frames[0][7] == ImprovTypes::TYPE_CURRENT_STATE &&
               state_frames[0][9] == (ip ? ImprovTypes::STATE_PROVISIONED
                                        : ImprovTypes::STATE_AUTHORIZED));
        if (ip) {
            expect_device_url(state_frames[1]);
        }
    }

    ImprovWiFi fallback;
    fallback.serialWrite(capture);
    fallback.setCustomisConnected(improv_wifi_is_connected);
    fallback.setCustomGetLocalIpCallback(improv_wifi_get_local_ip);
    state_frames.clear();
    fallback.handleSerial(request.data(), request.size());
    assert(state_frames.size() == 2);
    expect_device_url(state_frames[1]);

    ImprovWiFi onboarding;
    configure_device(onboarding);
    onboarding.serialWrite(capture);
    onboarding.setCustomConnectWiFi(improv_wifi_connect);
    onboarding.setCustomisConnected(improv_wifi_is_connected);
    onboarding.setCustomGetLocalIpCallback(improv_wifi_get_local_ip);
    auto settings = frame("ssid");
    for (int next_ip_delay : {0, 2, 28}) {
        memset(&saved_config, 0, sizeof(saved_config));
        memcpy(saved_config.sta.ssid, "dlsHome", 7);
        saved_config.sta.scan_method = WIFI_FAST_SCAN;
        saved_config.sta.failure_retry_cnt = 1;
        ap_associated = next_ip_delay != 0;
        pending_old_connect = next_ip_delay == 0;
        wifi_started = true;
        current_ip = 0;
        delays = disconnects = config_writes = stops = starts = rollback_connects = 0;
        clock_us = 0;
        backoff_scheduled = deferred_disconnect = false;
        fail_rollback_connect = next_ip_delay == 0;
        dhcp_after = next_ip_delay;
        state_frames.clear();
        onboarding.handleSerial(settings.data(), settings.size());
        assert(delays == (next_ip_delay ? next_ip_delay : 40));
        if (!next_ip_delay) {
            assert(stops == 2 && starts == 2 && config_writes == 2 && state_frames.size() == 3);
            assert(memcmp(saved_config.sta.ssid, "dlsHome", 7) == 0);
            assert(saved_config.sta.scan_method == WIFI_FAST_SCAN &&
                   saved_config.sta.failure_retry_cnt == 1);
            assert(!ap_associated && !pending_old_connect && !provisioning);
            assert(rollback_connects == 1 && backoff_scheduled && !deferred_disconnect);
            assert(state_frames[1][9] == ImprovTypes::STATE_STOPPED);
            continue;
        }
        assert(stops == 1 && starts == 1 && config_writes == 1 && state_frames.size() == 4);
        assert(memcmp(saved_config.sta.ssid, "ssid", 4) == 0);
        assert(saved_config.sta.scan_method == WIFI_ALL_CHANNEL_SCAN &&
               saved_config.sta.failure_retry_cnt == 2);
        assert(!provisioning);
        assert(state_frames[2][9] == ImprovTypes::STATE_PROVISIONED);
        expect_device_url(state_frames[3]);
        state_frames.clear();
        onboarding.handleSerial(request.data(), request.size());
        assert(state_frames.size() == 2 &&
               state_frames[0][9] == ImprovTypes::STATE_PROVISIONED);
        expect_device_url(state_frames[1]);
    }
}
'''
with tempfile.TemporaryDirectory(prefix="snap-improv-usb-") as directory:
    path, binary = Path(directory) / "check.cpp", Path(directory) / "check"
    path.write_text(code)
    subprocess.run(["clang++", "-std=c++17", "-Wall", "-Wextra", "-Werror",
                    "-Wno-deprecated-declarations", "-fsanitize=address,undefined",
                    "-fno-sanitize-recover=all", "-I", str(root / "tests/improv_stub"),
                    "-I", str(root / "components/improv_wifi/priv_include"),
                    "-I", str(root / "components/improv_wifi/include"),
                    "-I", str(root / "components/improv_wifi/Improv-WiFi-Library/src"),
                    str(root / "components/improv_wifi/improvWifi.cpp"),
                    "-x", "c++", str(root / "components/improv_wifi/usb_admin_frame.c"), str(path),
                    "-o", str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
