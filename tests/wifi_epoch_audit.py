#!/usr/bin/env python3
"""Run production Wi-Fi events and socket epoch guards against a small host boundary."""
from pathlib import Path
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
wifi = (root / "components/wifi_interface/wifi_interface.c").read_text()
main = (root / "main/main.c").read_text()
assert "esp_event_handler_register(IP_EVENT, IP_EVENT_STA_LOST_IP," in wifi
handler = wifi[wifi.index("static void event_handler("):wifi.index("esp_err_t wifi_wait_for_connection(")]
connect = main[main.index("rc2 = netconn_connect(lwipNetconn,"):main.index("if (rc2 != ERR_OK)", main.index("rc2 = netconn_connect(lwipNetconn,"))]
receive = main[main.index("rc2 = netconn_recv(lwipNetconn,"):main.index("if (rc2 != ERR_OK)", main.index("rc2 = netconn_recv(lwipNetconn,"))]
receive_loop = main.index("if (decoder_stop_requested())")
pre_receive = main[main.index("      if (\n#if CONFIG_SNAPCLIENT_USE_SPI_ETHERNET", receive_loop):main.index("      // Update health monitor", receive_loop)]
source = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdatomic.h>
#include <stddef.h>
typedef int esp_event_base_t;
typedef int esp_err_t;
typedef unsigned EventBits_t;
typedef struct { struct { struct { int ip; } ip; } ip_info; } ip_event_got_ip_t;
#define WIFI_EVENT 1
#define IP_EVENT 2
#define WIFI_EVENT_STA_START 3
#define WIFI_EVENT_STA_DISCONNECTED 4
#define IP_EVENT_STA_GOT_IP 5
#define IP_EVENT_STA_LOST_IP 6
#define WIFI_CONNECTED_BIT 1
#define WIFI_FAIL_BIT 2
#define WIFI_MAXIMUM_RETRY 3
#define IPSTR "%d"
#define IP2STR(ip) (ip)->ip
#define ESP_LOGI(...) ((void)0)
#define ESP_LOGW(...) ((void)0)
#define ESP_LOGD(...) ((void)0)
#define CONFIG_SNAPCLIENT_USE_SPI_ETHERNET 0
#define ERR_OK 0
#define ERR_TIMEOUT -1
#define TELEMETRY_RECONNECT_WIFI_CHANGE 1
#define pdFALSE 0
static EventBits_t bits;
static void *s_wifi_event_group = (void *)1;
static int s_retry_num;
static uint32_t s_wifi_disconnect_count;
static atomic_uint s_connection_epoch;
static atomic_bool s_provisioning;
static void *s_reconnect_timer;
static int retries, closes, deletes, recv_calls, connect_calls, wifi_reason_events;
static void network_telemetry_poll(void) {}
static void telemetry_event(int event, uint32_t value) {
    (void)value;
    assert(event == TELEMETRY_RECONNECT_WIFI_CHANGE);
    wifi_reason_events++;
}
static EventBits_t xEventGroupSetBits(void *g, EventBits_t b) { (void)g; return bits |= b; }
static EventBits_t xEventGroupClearBits(void *g, EventBits_t b) { (void)g; return bits &= ~b; }
static EventBits_t xEventGroupGetBits(void *g) { (void)g; return bits; }
static void wifi_connect_auto(void) { if (!atomic_load(&s_provisioning)) retries++; }
static void esp_timer_stop(void *t) { (void)t; }
static void schedule_reconnect_backoff(void) { retries++; }
''' + handler + r'''
typedef struct { int n; } netbuf;
static netbuf saved;
static netbuf *firstNetBuf;
static void *lwipNetconn = (void *)1;
static int remote_ip, remotePort, rc2;
static uint32_t wifi_epoch_at_connect;
static int inject_renewal;
static int netconn_connect(void *c, int *ip, int port) { (void)c;(void)ip;(void)port; connect_calls++; return ERR_OK; }
static int netconn_recv(void *c, netbuf **b) { (void)c; recv_calls++; *b = &saved; return ERR_OK; }
static void netbuf_delete(netbuf *b) { assert(b == &saved); deletes++; }
static void netconn_delete(void *c) { assert(c == lwipNetconn); deletes++; }
static void run_connect(void) {
  for (int cycle = 0; cycle < 2; cycle++) {
    lwipNetconn = (void *)1;
    if (cycle == 0) event_handler(NULL, IP_EVENT, IP_EVENT_STA_LOST_IP, NULL);
    else { event_handler(NULL, IP_EVENT, IP_EVENT_STA_GOT_IP, &(ip_event_got_ip_t){0}); wifi_epoch_at_connect = wifi_connection_epoch(); }
''' + connect + r'''
    break;
session_done:
    netconn_delete(lwipNetconn);
  }
}
static void run_receive(void) {
  for (int cycle = 0; cycle < 1; cycle++) {
    firstNetBuf = NULL;
    if (inject_renewal) event_handler(NULL, IP_EVENT, IP_EVENT_STA_GOT_IP, &(ip_event_got_ip_t){0});
''' + receive + r'''
    return;
  }
  closes++;
  if (firstNetBuf) {
    netbuf_delete(firstNetBuf);
    firstNetBuf = NULL;
  }
}
static void run_pre_receive(void) {
  for (int cycle = 0; cycle < 1; cycle++) {
''' + pre_receive + r'''
    recv_calls++;
    return;
  }
  closes++;
}
int main(void) {
  ip_event_got_ip_t ip = {0};
  assert(!wifi_is_connected());
  event_handler(NULL, IP_EVENT, IP_EVENT_STA_GOT_IP, &ip);
  assert(wifi_is_connected());
  uint32_t epoch = wifi_connection_epoch();
  event_handler(NULL, IP_EVENT, IP_EVENT_STA_GOT_IP, &ip);
  assert(wifi_connection_changed(epoch)); // DHCP renewal alone invalidates socket.
  epoch = wifi_connection_epoch();
  assert(!wifi_connection_changed(epoch));
  event_handler(NULL, IP_EVENT, IP_EVENT_STA_LOST_IP, NULL);
  assert(!wifi_is_connected() && wifi_connection_changed(epoch));
  event_handler(NULL, IP_EVENT, IP_EVENT_STA_GOT_IP, &ip);
  epoch = wifi_connection_epoch();
  event_handler(NULL, WIFI_EVENT, WIFI_EVENT_STA_DISCONNECTED, NULL);
  assert(!wifi_is_connected() && wifi_connection_changed(epoch));
  atomic_store(&s_provisioning, true);
  int retries_before_provisioning_disconnect = retries;
  event_handler(NULL, WIFI_EVENT, WIFI_EVENT_STA_DISCONNECTED, NULL);
  assert(retries == retries_before_provisioning_disconnect);
  atomic_store(&s_provisioning, false);
  event_handler(NULL, IP_EVENT, IP_EVENT_STA_GOT_IP, &ip);
  wifi_epoch_at_connect = wifi_connection_epoch();
  run_connect();
  assert(connect_calls == 2 && closes == 0 && deletes == 1);
  wifi_epoch_at_connect = wifi_connection_epoch();
  event_handler(NULL, IP_EVENT, IP_EVENT_STA_GOT_IP, &ip);
  run_pre_receive();
  assert(recv_calls == 0 && closes == 1);
  wifi_epoch_at_connect = wifi_connection_epoch();
  inject_renewal = 1;
  run_receive();
  assert(recv_calls == 1 && firstNetBuf == NULL && closes == 2 && deletes == 2);
  wifi_epoch_at_connect = wifi_connection_epoch();
  inject_renewal = 0;
  run_receive();
  assert(recv_calls == 2 && closes == 2 && deletes == 2 && firstNetBuf == &saved);
  assert(wifi_reason_events == 3);
}
'''
with tempfile.TemporaryDirectory(prefix="wifi-epoch-") as folder:
    src = Path(folder) / "check.c"
    binary = Path(folder) / "check"
    src.write_text(source)
    subprocess.run(["cc", "-std=c11", "-Werror", str(src), "-o", str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
print("Wi-Fi event, connect, receive, and cleanup epoch checks pass")
