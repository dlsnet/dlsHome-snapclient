#!/usr/bin/env python3
"""Compile the production Ethernet event/startup path against a small IDF boundary."""
from pathlib import Path
import re
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
shim = r'''
#pragma once
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
typedef int esp_err_t;
typedef int esp_event_base_t;
typedef unsigned EventBits_t;
typedef void *EventGroupHandle_t;
typedef void *esp_eth_handle_t;
typedef void *esp_netif_t;
typedef struct { int x; } esp_eth_mac_t;
typedef struct { int x; } esp_eth_phy_t;
typedef struct { int phy_addr, reset_gpio_num; } eth_phy_config_t;
typedef struct { int rx_task_prio; } eth_mac_config_t;
typedef struct { int x; } eth_config_t;
typedef eth_config_t esp_eth_config_t;
typedef struct { int x; } esp_netif_config_t;
typedef struct { int int_gpio_num; unsigned poll_period_ms; } eth_w5500_config_t;
typedef struct { int ip; } ip_info_t;
typedef struct { ip_info_t ip_info; } ip_event_got_ip_t;
typedef struct { int miso_io_num, mosi_io_num, sclk_io_num, quadwp_io_num, quadhd_io_num; } spi_bus_config_t;
typedef struct { int mode, clock_speed_hz, queue_size, spics_io_num; } spi_device_interface_config_t;
#define CONFIG_SNAPCLIENT_USE_SPI_ETHERNET 1
#define CONFIG_SNAPCLIENT_ETH_SPI_MISO_GPIO 1
#define CONFIG_SNAPCLIENT_ETH_SPI_MOSI_GPIO 2
#define CONFIG_SNAPCLIENT_ETH_SPI_SCLK_GPIO 3
#define CONFIG_SNAPCLIENT_ETH_SPI_HOST 1
#define CONFIG_SNAPCLIENT_ETH_SPI_PHY_ADDR0 0
#define CONFIG_SNAPCLIENT_ETH_SPI_PHY_RST0_GPIO 4
#define CONFIG_SNAPCLIENT_ETH_SPI_CLOCK_MHZ 20
#define CONFIG_SNAPCLIENT_ETH_SPI_CS0_GPIO 5
#define CONFIG_SNAPCLIENT_ETH_SPI_INT0_GPIO 6
#define ESP_OK 0
#define ESP_ERR_INVALID_STATE 1
#define ESP_ERR_NO_MEM 2
#define ESP_EVENT_ANY_ID -1
#define ETH_EVENT 1
#define IP_EVENT 2
#define ETHERNET_EVENT_CONNECTED 3
#define ETHERNET_EVENT_DISCONNECTED 4
#define IP_EVENT_ETH_GOT_IP 5
#define IP_EVENT_ETH_LOST_IP 6
#define BIT0 1
#define BIT1 2
#define ETH_CMD_G_MAC_ADDR 1
#define ETH_CMD_S_MAC_ADDR 2
#define ETH_ADDR_LEN 6
#define SPI_DMA_CH_AUTO 0
#define IPSTR "%d"
#define IP2STR(ip) (ip)->ip
#define ETH_MAC_DEFAULT_CONFIG() ((eth_mac_config_t){0})
#define ETH_PHY_DEFAULT_CONFIG() ((eth_phy_config_t){0})
#define ETH_W5500_DEFAULT_CONFIG(host, cfg) ((eth_w5500_config_t){0})
#define ETH_DEFAULT_CONFIG(mac, phy) ((eth_config_t){0})
#define ESP_NETIF_DEFAULT_ETH() ((esp_netif_config_t){0})
#define ESP_LOGI(...) ((void)0)
#define ESP_LOGW(...) ((void)0)
#define ESP_ERROR_CHECK(v) assert((v) == ESP_OK)
#define pdFALSE 0
#define portMAX_DELAY 0xffffffffu
extern EventBits_t bits;
extern int waits;
static esp_err_t gpio_install_isr_service(int x) { (void)x; return ESP_OK; }
static esp_err_t spi_bus_initialize(int h, const spi_bus_config_t *c, int d) { (void)h;(void)c;(void)d;return ESP_OK; }
static esp_eth_mac_t *esp_eth_mac_new_w5500(const eth_w5500_config_t *c, const eth_mac_config_t *m) { static esp_eth_mac_t v; assert(c->int_gpio_num==-1 && c->poll_period_ms>0);assert(m->rx_task_prio==20);return &v; }
static esp_eth_phy_t *esp_eth_phy_new_w5500(const eth_phy_config_t *c) { static esp_eth_phy_t v; (void)c;return &v; }
static esp_err_t esp_eth_driver_install(const eth_config_t *c, esp_eth_handle_t *h) { (void)c;*h=(void *)1;return ESP_OK; }
static esp_err_t esp_eth_ioctl(esp_eth_handle_t h, int cmd, void *v) { (void)h;(void)cmd;(void)v;return ESP_OK; }
static esp_err_t esp_efuse_mac_get_default(uint8_t *m) { memset(m,1,6);return ESP_OK; }
static void esp_derive_local_mac(uint8_t *to, const uint8_t *from) { memcpy(to,from,6); }
static esp_err_t esp_netif_init(void) { return ESP_OK; }
static esp_err_t esp_event_loop_create_default(void) { return ESP_OK; }
static EventGroupHandle_t xEventGroupCreate(void) { return (void *)1; }
static esp_netif_t *esp_netif_new(const esp_netif_config_t *c) { (void)c;return (void *)1; }
static void *esp_eth_new_netif_glue(esp_eth_handle_t h) { return h; }
static esp_err_t esp_netif_attach(esp_netif_t *n, void *g) { (void)n;(void)g;return ESP_OK; }
static esp_err_t esp_netif_set_hostname(esp_netif_t *n, const char *h) { (void)n;(void)h;return ESP_OK; }
static esp_err_t esp_event_handler_register(int base, int id, void *f, void *arg) { (void)base;(void)id;(void)f;(void)arg;return ESP_OK; }
static esp_err_t esp_eth_start(esp_eth_handle_t h) { (void)h;return ESP_OK; }
static EventBits_t xEventGroupSetBits(EventGroupHandle_t g, EventBits_t b) { (void)g;return bits |= b; }
static EventBits_t xEventGroupClearBits(EventGroupHandle_t g, EventBits_t b) { (void)g;return bits &= ~b; }
static EventBits_t xEventGroupGetBits(EventGroupHandle_t g) { (void)g;return bits; }
static EventBits_t xEventGroupWaitBits(EventGroupHandle_t g, EventBits_t b, int clear, int all, unsigned wait) {
    (void)g;(void)b;(void)clear;(void)all;(void)wait;waits++;return bits;
}
'''
main_text = (root / "main/main.c").read_text()
start = main_text.index("rc2 = netconn_connect(lwipNetconn, &remote_ip, remotePort);")
end = main_text.index("    char mac_address", start)
connect_branch = main_text[start:end]
mdns_start = main_text.index("#if SNAPCAST_SERVER_USE_MDNS\n    net_mdns_register", main_text.index("static void http_get_task"))
mdns_branch = main_text[mdns_start:main_text.index("#else", mdns_start)]
query_ms = [int(value) for value in re.findall(r'mdns_query_ptr\("_snapcast", "_tcp", (\d+),', mdns_branch)]
discovery_delays = [int(value) for value in re.findall(r'vTaskDelay\(pdMS_TO_TICKS\((\d+)\)\)', mdns_branch)]
assert query_ms == [2000] and discovery_delays == [500]
assert sum(query_ms + discovery_delays) + 2000 < 10000  # TCP connect time is separate.
source = r'''
#include "fake_idf.h"
EventBits_t bits;
int waits;
#include "components/eth_interface/eth_interface.c"
static void run_connect_retries(void);
int main(void) {
    eth_init();
    assert(waits == 0);             // Boot must continue without cable/IP.
    assert(bits == 0);
    assert(!eth_has_ip());
    assert(!eth_has_link());
    esp_eth_handle_t handle = (void *)1;
    eth_event_handler(NULL, ETH_EVENT, ETHERNET_EVENT_CONNECTED, &handle);
    assert(eth_has_link());
    assert(!eth_has_ip());       // Link alone is not a usable IP connection.
    ip_event_got_ip_t ip = {.ip_info = {.ip = 7}};
    got_ip_event_handler(NULL, IP_EVENT, IP_EVENT_ETH_GOT_IP, &ip);
    assert(bits & ETH_CONNECTED_BIT);
    assert(eth_has_ip());
    uint32_t connected_epoch = eth_connection_epoch();
    eth_event_handler(NULL, ETH_EVENT, ETHERNET_EVENT_DISCONNECTED, NULL);
    assert(!eth_has_link());
    assert(!(bits & ETH_CONNECTED_BIT));
    assert(eth_connection_changed(connected_epoch));
    got_ip_event_handler(NULL, IP_EVENT, IP_EVENT_ETH_GOT_IP, &ip);
    assert(bits & ETH_CONNECTED_BIT);
    assert(eth_connection_changed(connected_epoch));
    connected_epoch = eth_connection_epoch();
    assert(!eth_connection_changed(connected_epoch));
    got_ip_event_handler(NULL, IP_EVENT, IP_EVENT_ETH_GOT_IP, &ip);
    assert(eth_connection_changed(connected_epoch)); // A renewed lease invalidates the old socket.
    connected_epoch = eth_connection_epoch();
    lost_ip_event_handler(NULL, IP_EVENT, IP_EVENT_ETH_LOST_IP, NULL);
    assert(!eth_has_ip() && eth_connection_changed(connected_epoch));
    run_connect_retries();
}
'''
wifi_source = r'''
#include <assert.h>
#include <stddef.h>
#include <stdint.h>
#define CONFIG_SNAPCLIENT_USE_SPI_ETHERNET 0
#define ESP_OK 0
#define ERR_OK 0
#define ERR_CONN -2
#define LED_MODE_SLOW_FLASH 1
#define LED_MODE_FAST_FLASH 2
#define LED_MODE_NORMAL 0
#define pdMS_TO_TICKS(ms) (ms)
#define ESP_LOGE(...) ((void)0)
#define TELEMETRY_RECONNECT_WIFI_CHANGE 1
#define TELEMETRY_CONNECT_FAILED 2
static void network_telemetry_poll(void) {}
static void telemetry_event(int event, uint32_t value) { (void)event; (void)value; }
#define ESP_LOGW(...) ((void)0)
typedef int esp_err_t;
static int attempts, restarts, reconnects;
static uint32_t wifi_epoch_at_connect;
static uint64_t elapsed_ms, availability_ms;
static int remote_ip;
static uint16_t remotePort;
static int netconn_connect(void *c, int *ip, uint16_t port) {
    (void)c;(void)ip;(void)port;
    if (++attempts <= 10) {
        elapsed_ms += 30000;
        if (attempts == 10) availability_ms = elapsed_ms;
        return ERR_CONN;
    }
    elapsed_ms += 1000;
    return ERR_OK;
}
static int wifi_connection_changed(uint32_t epoch) { (void)epoch; return 0; }
static void set_led_mode(int mode) { (void)mode; }
static void esp_restart(void) { restarts++; }
static void vTaskDelay(uint32_t delay) { assert(delay == 2000); elapsed_ms += delay; }
static int wifi_is_connected(void) { return 0; }
static esp_err_t wifi_reconnect(void) { reconnects++; return ESP_OK; }
int main(void) {
    uint32_t connect_attempts = 0;
    int rc2 = ERR_OK, recovered = 0;
    void *lwipNetconn = NULL;
    for (int cycle = 0; cycle < 11; cycle++) {
        if (cycle == 10) assert(connect_attempts == 10);
        lwipNetconn = (void *)1;
        uint32_t retry_ms = 0;
''' + connect_branch + r'''
        connect_attempts = 0; /* production clears this after a successful Hello */
        recovered++;
        continue;
session_done:
        assert(retry_ms == 2000);
        vTaskDelay(retry_ms);
    }
    assert(attempts == 11 && elapsed_ms >= 300000);
    assert(restarts == 0 && reconnects == 10);
    assert(recovered == 1 && connect_attempts == 0);
    assert(elapsed_ms + 2500 - availability_ms <= 10000); // Discovery plus modeled 1s successful TCP connect.
}
'''
source += r'''
#define ERR_OK 0
#define ERR_CONN -2
#define LED_MODE_SLOW_FLASH 1
#define LED_MODE_FAST_FLASH 2
#define LED_MODE_NORMAL 0
#define pdMS_TO_TICKS(ms) (ms)
#define ESP_LOGE(...) ((void)0)
#define TELEMETRY_RECONNECT_ETH_CHANGE 1
#define TELEMETRY_CONNECT_FAILED 2
static void network_telemetry_poll(void) {}
static void telemetry_event(int event, uint32_t value) { (void)event; (void)value; }
static int attempts, restarts, delay_count;
static uint32_t delays[10];
static uint64_t elapsed_ms, availability_ms;
static int remote_ip;
static uint16_t remotePort;
static int netconn_connect(void *c, int *ip, uint16_t port) {
    (void)c;(void)ip;(void)port;
    if (++attempts <= 10) {
        elapsed_ms += 30000; // Controlled five-minute outage across ten failures.
        if (attempts == 10) availability_ms = elapsed_ms;
        return ERR_CONN;
    }
    elapsed_ms += 1000;
    return ERR_OK;
}
static void set_led_mode(int mode) { (void)mode; }
static void esp_restart(void) { restarts++; }
static void vTaskDelay(uint32_t delay) {
    assert(delay_count < 10);
    delays[delay_count++] = delay;
    elapsed_ms += delay;
}
static void run_connect_retries(void) {
    ip_event_got_ip_t ip = {.ip_info = {.ip = 9}};
    got_ip_event_handler(NULL, IP_EVENT, IP_EVENT_ETH_GOT_IP, &ip);
    uint32_t eth_epoch_at_connect = eth_connection_epoch();
    uint32_t connect_attempts = 0;
    int rc2 = ERR_OK, recovered = 0;
    void *lwipNetconn = NULL;
    for (int cycle = 0; cycle < 11; cycle++) {
        if (cycle == 10) assert(connect_attempts == 10);
        lwipNetconn = (void *)1;
        uint32_t retry_ms = 0;
''' + connect_branch + r'''
        connect_attempts = 0; /* production clears this after a successful Hello */
        recovered++;
        continue;
session_done:
        assert(retry_ms == 2000);
        vTaskDelay(retry_ms);
    }
    assert(attempts == 11 && elapsed_ms >= 300000);
    const uint32_t expected[10] = {2000, 2000, 2000, 2000, 2000,
                                   2000, 2000, 2000, 2000, 2000};
    assert(restarts == 0 && delay_count == 10 && memcmp(delays, expected, sizeof expected) == 0);
    assert(recovered == 1 && connect_attempts == 0);
    assert(elapsed_ms + 2500 - availability_ms <= 10000); // Discovery plus modeled 1s successful TCP connect.
}
'''

with tempfile.TemporaryDirectory(prefix="eth-audit-") as folder:
    temp = Path(folder)
    for name in ("sdkconfig.h", "driver/gpio.h", "driver/spi_master.h", "esp_eth.h",
                 "esp_eth_mac_w5500.h", "esp_eth_phy_w5500.h", "esp_event.h", "esp_log.h",
                 "esp_mac.h", "esp_netif.h", "freertos/FreeRTOS.h", "freertos/event_groups.h"):
        path = temp / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('#include "fake_idf.h"\n')
    (temp / "fake_idf.h").write_text(shim)
    (temp / "check.c").write_text(source)
    binary = temp / "check"
    subprocess.run(["cc", "-std=c11", "-Werror", "-I", str(temp), "-I", str(root),
                    "-I", str(root / "components/audio_board/include"),
                    "-I", str(root / "components/eth_interface/include"),
                    str(temp / "check.c"), "-o", str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
    (temp / "wifi.c").write_text(wifi_source)
    wifi_binary = temp / "wifi"
    subprocess.run(["cc", "-std=c11", "-Werror", str(temp / "wifi.c"), "-o", str(wifi_binary)], check=True)
    subprocess.run([str(wifi_binary)], check=True)
print("Ethernet boot/link and both transport retry checks pass")
