#!/usr/bin/env python3
"""Exercise the production boot and Wi-Fi credential-preservation paths."""
from pathlib import Path
import re
import subprocess
import tempfile


ROOT = Path(__file__).resolve().parents[1]
main = (ROOT / "main/main.c").read_text()
wifi = (ROOT / "components/wifi_interface/wifi_interface.c").read_text()
boot_start = "  esp_err_t ret = device_store_init();" if "device_store_init();" in main else "  esp_err_t ret = nvs_flash_init();"
boot = boot_start + main.split(boot_start, 1)[1].split('  esp_log_level_set("*",', 1)[0]
provisioning = wifi.split("  esp_wifi_set_ps(WIFI_PS_NONE);", 1)[1].split("  /* Start Wi-Fi station */", 1)[0]
provisioning += "\n#endif\n"

source = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>
#define ENABLE_WIFI_PROVISIONING 1
#define ESP_OK 0
#define ESP_ERR_INVALID_STATE 4
#define ESP_ERR_NVS_NO_FREE_PAGES 1
#define ESP_ERR_NVS_NEW_VERSION_FOUND 2
#define ESP_RST_POWERON 3
#define WIFI_PS_NONE 0
#define WIFI_IF_STA 0
#define WIFI_BW20 0
#define WIFI_PROTOCOL_11B 1
#define WIFI_PROTOCOL_11G 2
#define WIFI_PROTOCOL_11N 4
#define NVS_READWRITE 1
#define ESP_LOGI(...) ((void)0)
#define ESP_LOGW(...) ((void)0)
#define ESP_LOGE(...) ((void)0)
typedef int esp_err_t;
enum { DEVICE_UPDATE_RESULT_NVS_FAILED, DEVICE_UPDATE_RESULT_CREDENTIALS_FAILED };
typedef int esp_reset_reason_t;
typedef int nvs_handle_t;
static int injected_error, erased, restored, visible_error, init_calls, counter;
static bool pending, seed, admin_enrolled = true;
static int rollback_reason = -1;
static uint8_t resetReasonCounter;
static void *resetReasonTimerHandle;
static int resetReasonTimerArgs;
static int nvs_flash_init(void) { init_calls++; return injected_error; }
static int device_store_init(void) { return nvs_flash_init(); }
static int device_store_read_health(bool *out) { *out=seed; return ESP_OK; }
static int device_store_admin_load(uint8_t admin[48], bool *enrolled) {
  (void)admin;*enrolled=admin_enrolled;return ESP_OK;
}
static int device_store_rgb_load(bool *off, uint8_t *brightness) {
  *off=false;*brightness=12;return ESP_OK;
}
static void led_manager_rgb_settings(bool off, uint8_t brightness) { (void)off;(void)brightness; }
static void led_manager_rgb_fatal(void) {}
static bool device_update_health_pending(void) { return pending; }
static void device_update_health_rollback(int reason) { rollback_reason=reason; }
static int nvs_flash_erase(void) { erased++; injected_error = ESP_OK; return ESP_OK; }
static void esp_log_level_set(const char *tag, int level) { (void)tag; (void)level; }
#define ESP_ERROR_CHECK(expr) do { int e = (expr); if (e) { visible_error = e; return; } } while (0)
static int esp_reset_reason(void) { return ESP_RST_POWERON; }
static int esp_timer_create(const void *args, void **handle) { (void)args; *handle = (void *)1; return ESP_OK; }
static int esp_timer_start_once(void *handle, uint64_t us) { (void)handle; (void)us; return ESP_OK; }
static int esp_timer_stop(void *handle) { (void)handle; return ESP_OK; }
static int esp_timer_delete(void *handle) { (void)handle; return ESP_OK; }
static int esp_wifi_restore(void) { restored++; return ESP_OK; }
static int esp_wifi_set_bandwidth(int iface, int bw) { (void)iface; (void)bw; return ESP_OK; }
static int esp_wifi_set_protocol(int iface, int proto) { (void)iface; (void)proto; return ESP_OK; }
static int nvs_open(const char *name, int mode, nvs_handle_t *handle) { (void)name; (void)mode; *handle = 1; return ESP_OK; }
static int nvs_get_u8(nvs_handle_t handle, const char *key, uint8_t *value) { (void)handle; (void)key; *value = counter; return ESP_OK; }
static int nvs_set_u8(nvs_handle_t handle, const char *key, uint8_t value) { (void)handle; (void)key; counter = value; return ESP_OK; }
static int nvs_commit(nvs_handle_t handle) { (void)handle; return ESP_OK; }
static void nvs_close(nvs_handle_t handle) { (void)handle; }
static void run_boot(void) {
''' + boot + r'''
}
static void run_wifi(void) {
  (void)esp_wifi_set_bandwidth; (void)esp_wifi_set_protocol;
''' + provisioning + r'''
}
int main(void) {
  for (int i = 0; i < 4; i++) run_wifi();
  assert(restored == 0);
  for (int failure = ESP_ERR_NVS_NO_FREE_PAGES; failure <= ESP_ERR_NVS_NEW_VERSION_FOUND; failure++) {
    injected_error = failure; erased = visible_error = init_calls = 0;
    run_boot();
    assert(erased == 0 && init_calls == 1 && visible_error == failure);
  }
  injected_error = visible_error = 0;
  pending = seed = true;
  rollback_reason = -1;
  run_boot();
  assert(rollback_reason == -1 && visible_error == 0);
  admin_enrolled = false;
  run_boot();
  assert(rollback_reason == DEVICE_UPDATE_RESULT_CREDENTIALS_FAILED);
  return 0;
}
'''

with tempfile.TemporaryDirectory(prefix="remote-management-") as folder:
    path = Path(folder) / "check.c"
    binary = Path(folder) / "check"
    path.write_text(source)
    subprocess.run(["cc", "-std=c11", "-Werror", str(path), "-o", str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
print("NVS failures and four-reset Wi-Fi path preserve credentials")

store = (ROOT / "components/device_management/store.c").read_text()
store_body = ("esp_err_t device_store_init" + store.split("esp_err_t device_store_init", 1)[1]
              .split("esp_err_t device_store_admin_load", 1)[0])
store_check = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#define ESP_OK 0
#define ESP_ERR_NVS_NOT_FOUND 3
#define ESP_ERR_INVALID_STATE 4
#define ESP_ERR_INVALID_ARG 5
#define NVS_READONLY 0
typedef int esp_err_t;
typedef int nvs_handle_t;
static int init_result, open_result, read_result, read_schema, reads, writes;
static int nvs_flash_init(void) { return init_result; }
static int nvs_open(const char *name, int mode, nvs_handle_t *handle) {
  assert(name[0] == 'd' && mode == NVS_READONLY); *handle = 1; return open_result;
}
static int nvs_get_u8(nvs_handle_t handle, const char *key, uint8_t *value) {
  (void)handle; assert(key[0] == 's'); reads++; *value = read_schema; return read_result;
}
static void nvs_close(nvs_handle_t handle) { assert(handle == 1); }
static int nvs_flash_erase(void) { writes++; return ESP_OK; }
static int nvs_set_u8(nvs_handle_t handle, const char *key, uint8_t value) {
  (void)handle; (void)key; (void)value; writes++; return ESP_OK;
}
static int nvs_commit(nvs_handle_t handle) { (void)handle; writes++; return ESP_OK; }
''' + store_body + r'''
int main(void) {
  bool seed = false;
  assert(device_store_read_health(0) == ESP_ERR_INVALID_ARG);
  init_result = 1;
  assert(device_store_init() == 1 && writes == 0);
  init_result = ESP_OK;
  assert(device_store_init() == ESP_OK);
  open_result = ESP_ERR_NVS_NOT_FOUND;
  assert(device_store_read_health(&seed) == ESP_OK && seed && reads == 0);
  open_result = ESP_OK; read_result = ESP_OK; read_schema = 1; seed = true;
  assert(device_store_read_health(&seed) == ESP_OK && !seed);
  read_schema = 2;
  assert(device_store_read_health(&seed) == ESP_ERR_INVALID_STATE);
  read_result = ESP_ERR_NVS_NOT_FOUND;
  assert(device_store_read_health(&seed) == ESP_ERR_INVALID_STATE);
  read_result = 9;
  assert(device_store_read_health(&seed) == 9);
  open_result = 10;
  assert(device_store_read_health(&seed) == 10);
  assert(writes == 0);
  return 0;
}
'''
with tempfile.TemporaryDirectory(prefix="device-store-") as folder:
    path = Path(folder) / "check.c"
    binary = Path(folder) / "check"
    path.write_text(store_check)
    subprocess.run(["cc", "-std=c11", "-Werror", str(path), "-o", str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
print("Device store health reads are bounded and read-only")

# Production-path audit for recovery availability and fail-closed startup.
server = (ROOT / "components/ui_http_server/ui_http_server.c").read_text()
identity = ROOT / "components/ui_http_server/management_identity.c"
cmake = (ROOT / "components/ui_http_server/CMakeLists.txt").read_text()
page = (ROOT / "components/ui_http_server/html/index.html").read_text()
app = main.split("void app_main(void) {", 1)[1]
assert app.index("device_store_init()") < app.index("eth_init();" if "eth_init();" in app else "wifi_init();")
assert app.index("management_start()") < app.index("audio_board_init()") < app.index("init_player()")
assert app.index("management_start()") < app.index("set_time_from_sntp()")
assert "init_http_server_task" not in app
assert "vTaskDelay(portMAX_DELAY)" not in app
assert "management_set_audio_fault(MANAGEMENT_AUDIO_BOARD_FAILED)" in app
assert "management_set_audio_fault(MANAGEMENT_AUDIO_CODEC_FAILED)" in app
assert "management_set_audio_fault(MANAGEMENT_AUDIO_PLAYER_FAILED)" in app
assert "management_set_audio_fault(MANAGEMENT_AUDIO_BOARD_FAILED);\n    led_manager_rgb_fatal();" in app
assert "management_set_audio_fault(MANAGEMENT_AUDIO_PLAYER_FAILED);\n    led_manager_rgb_fatal();" in app
assert "httpd_ssl_start" in server and "httpd_start(" not in server
assert "esp_vfs_spiffs_register" not in server and "fopen(" not in server
assert 'uri = "/"' in server and 'uri = "/api/login"' in server and 'uri = "/api/logout"' in server
assert "EMBED_FILES" in cmake and "esp_https_server" in cmake
assert "Enroll an administrator over USB" in page and "__CSRF__" in page
assert identity.exists()
identity_source = identity.read_text()
for required in ("bootloader_random_enable", "nvs_get_stats", "available_entries",
                 "nvs_set_blob", "nvs_commit", "mbedtls_x509write_crt_pem",
                 "mbedtls_pk_write_key_pem"):
    assert required in identity_source
assert "nvs_flash_erase" not in identity_source
assert "if (!entropy_ready" in identity_source
assert "if (err != ESP_OK) return err;" in server.split("esp_err_t management_start(void)", 1)[1].split("httpd_ssl_start", 1)[0]
assert identity_source.index("nvs_get_stats") < identity_source.index("generate_identity()", identity_source.index("nvs_get_stats"))
assert identity_source.index("if (err == ESP_OK) err = generate_identity()") < identity_source.index("nvs_set_blob")
assert app.index("eth_init();") < app.index("management_entropy_start()") < app.index("management_start()")
assert app.index("wifi_init();") < app.index("management_entropy_start()")
assert "bootloader_random_disable" not in identity_source
# Ethernet entropy owns SAR ADC. Make a new ADC driver user an explicit review.
for source_path in (ROOT / "main").rglob("*.c"):
    assert not re.search(r"\badc_(?:oneshot|continuous|digi|unit)_", source_path.read_text()), source_path
for source_path in (ROOT / "components").rglob("*.c"):
    if source_path == identity:
        continue
    assert not re.search(r"\badc_(?:oneshot|continuous|digi|unit)_", source_path.read_text()), source_path
wifi_source = wifi.split("void wifi_init(void) {", 1)[1]
assert "xEventGroupWaitBits" in wifi_source and "pdMS_TO_TICKS(" in wifi_source.split("xEventGroupWaitBits", 1)[1].split(";", 1)[0]
assert "portMAX_DELAY" not in wifi_source.split("xEventGroupWaitBits", 1)[1].split(";", 1)[0]
net_functions = (ROOT / "components/net_functions/net_functions.c").read_text()
sntp = net_functions.split("void set_time_from_sntp(void)", 1)[1]
assert "net_time_ready(2000)" in sntp
assert "esp_netif_sntp_sync_wait(pdMS_TO_TICKS(wait_ms))" in sntp
assert "portMAX_DELAY" not in sntp
print("HTTPS recovery starts before audio and SNTP; storage, entropy, and network waits are bounded")

startup = app.split("#if CONFIG_SNAPCLIENT_USE_SPI_ETHERNET\n  eth_init();", 1)[1]
startup = "#if CONFIG_SNAPCLIENT_USE_SPI_ETHERNET\n  eth_init();" + startup.split("  net_mdns_register", 1)[0]
startup_check = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>
#define ESP_OK 0
#define ESP_FAIL 1
#define WIFI_IF_STA 0
#define DEVICE_UPDATE_RESULT_CREDENTIALS_FAILED 1
#define DEVICE_UPDATE_RESULT_MANAGEMENT_FAILED 2
#define DEVICE_UPDATE_RESULT_BOARD_FAILED 3
#define DEVICE_UPDATE_RESULT_PLAYER_FAILED 4
#define TELEMETRY_BOARD_INIT_FAILED 1
#define TELEMETRY_PLAYER_INIT_FAILED 2
#define AUDIO_HAL_CODEC_MODE_DECODE 1
#define AUDIO_HAL_CTRL_START 1
#define MANAGEMENT_AUDIO_BOARD_FAILED 1
#define MANAGEMENT_AUDIO_CODEC_FAILED 2
#define MANAGEMENT_AUDIO_PLAYER_FAILED 3
#define ESP_LOGI(...) ((void)0)
#define ESP_LOGE(...) ((void)0)
typedef int esp_err_t;
typedef struct { void *audio_hal; } board_t;
static board_t board_storage = {(void *)1};
static board_t *board_handle;
static int trace[8], trace_len, entropy_error, identity_error, board_error, codec_error, player_error, fault;
typedef struct { struct { uint8_t ssid[32], password[64]; } sta; } wifi_config_t;
static void mark(int value) { trace[trace_len++] = value; }
static void eth_init(void) { mark(1); }
static void wifi_init(void) { mark(1); }
static bool device_update_health_pending(void) { return false; }
static void device_update_health_rollback(int reason) { (void)reason; }
static int esp_wifi_get_config(int iface,wifi_config_t *config) {
  assert(iface==WIFI_IF_STA);config->sta.ssid[0]='a';return ESP_OK;
}
static void usb_management_start(void) {}
static int management_entropy_start(void) { mark(2); return entropy_error; }
static int management_start(void) { mark(3); return identity_error; }
static board_t *audio_board_init(void) { mark(4); return board_error ? 0 : &board_storage; }
static int audio_hal_ctrl_codec(void *hal, int mode, int cmd) {
  assert(hal && mode && cmd); mark(5); return codec_error;
}
static int audio_hal_set_mute(void *hal, int mute) { assert(hal && mute); mark(6); return 0; }
static int init_player(void) { mark(7); return player_error; }
static bool player_wait_local_started(unsigned timeout_ms) { assert(timeout_ms==2000);return true; }
static void management_set_audio_fault(int value) { fault = value; }
static void led_manager_rgb_fatal(void) {}
static bool rgb_player_available;
#define atomic_store(ptr, value) (*(ptr) = (value))
static void telemetry_event(int event, int value) { (void)event; (void)value; }
static const char *esp_err_to_name(int err) { (void)err; return "error"; }
static void run_boot(void) { int ret;
''' + startup + r'''
}
int main(void) {
  for (int failure = 0; failure < 5; ++failure) {
    trace_len = fault = entropy_error = identity_error = board_error = codec_error = player_error = 0;
    if (failure == 1) board_error = 1;
    if (failure == 2) player_error = 1;
    if (failure == 3) identity_error = ESP_FAIL;
    if (failure == 4) entropy_error = ESP_FAIL;
    run_boot();
    assert(trace[0] == 1 && trace[1] == 2);
    if (failure == 4) { assert(trace_len == 2); continue; }
    assert(trace[2] == 3);
    if (failure == 3) { assert(trace_len == 3); continue; }
    assert(trace[3] == 4);
    if (failure == 1) assert(fault == MANAGEMENT_AUDIO_BOARD_FAILED && trace_len == 4);
    else if (failure == 2) assert(fault == MANAGEMENT_AUDIO_PLAYER_FAILED && trace[6] == 7);
    else assert(fault == 0 && trace[6] == 7);
  }
}
'''
with tempfile.TemporaryDirectory(prefix="recovery-startup-") as folder:
    source_path = Path(folder) / "startup.c"
    binary = Path(folder) / "startup"
    source_path.write_text(startup_check)
    for ethernet in (0, 1):
        subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror", "-Wno-unused-function",
                        f"-DCONFIG_SNAPCLIENT_USE_SPI_ETHERNET={ethernet}",
                        str(source_path), "-o", str(binary)], check=True)
        subprocess.run([str(binary)], check=True)
print("Both transport production startup paths retain HTTPS through board/player failures")

identity_load = ("esp_err_t management_identity_load(" +
                 identity_source.split("esp_err_t management_identity_load(", 1)[1]
                 .split("esp_err_t management_certificate_fingerprint(", 1)[0])
server_start = "esp_err_t management_start(void) {" + server.split("esp_err_t management_start(void) {", 1)[1]
recovery_check = r'''
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>
#define ESP_OK 0
#define ESP_ERR_INVALID_STATE 1
#define ESP_ERR_NVS_NOT_FOUND 2
#define ESP_ERR_NVS_NOT_ENOUGH_SPACE 3
#define ESP_ERR_INVALID_SIZE 4
#define ESP_FAIL 5
#define NVS_READWRITE 1
#define CERT_CAP 2048
#define KEY_CAP 512
#define BLOB_CAP (4 + CERT_CAP + KEY_CAP)
#define HTTP_GET 1
#define HTTP_POST 2
#define HTTP_PUT 3
typedef int esp_err_t;
typedef int nvs_handle_t;
typedef struct { size_t available_entries; } nvs_stats_t;
typedef void *httpd_handle_t;
typedef struct { int max_open_sockets, max_uri_handlers, recv_wait_timeout, send_wait_timeout; bool lru_purge_enable; } httpd_config_t;
typedef struct {
    const uint8_t *servercert, *prvtkey_pem;
    size_t servercert_len, prvtkey_len;
    httpd_config_t httpd;
} httpd_ssl_config_t;
#define HTTPD_SSL_CONFIG_DEFAULT() ((httpd_ssl_config_t){0})
typedef struct { const char *uri; int method; esp_err_t (*handler)(void *); } httpd_uri_t;
static uint8_t cert[CERT_CAP], key[KEY_CAP], saved[BLOB_CAP];
static size_t cert_len, key_len, saved_len;
static bool entropy_ready, saved_present, generation_fails;
static size_t free_entries;
static int opens, reads, stats_calls, generated, writes, commits, erases;
static int secure_listeners, plain_listeners, registrations, spiffs_calls, spiffs_error;
static esp_err_t nvs_open(const char *name, int mode, nvs_handle_t *handle) {
    assert(strcmp(name, "mgmt_tls") == 0 && mode == NVS_READWRITE);
    opens++; *handle = 1; return ESP_OK;
}
static esp_err_t nvs_get_blob(nvs_handle_t handle, const char *name, void *out, size_t *length) {
    assert(handle == 1 && strcmp(name, "identity") == 0); reads++;
    if (!saved_present) return ESP_ERR_NVS_NOT_FOUND;
    assert(*length >= saved_len); memcpy(out, saved, saved_len); *length = saved_len; return ESP_OK;
}
static esp_err_t nvs_get_stats(const char *name, nvs_stats_t *stats) {
    assert(name == NULL); stats_calls++; stats->available_entries = free_entries; return ESP_OK;
}
static esp_err_t generate_identity(void) {
    generated++;
    if (generation_fails) return ESP_FAIL;
    memcpy(cert, "CERT", 5); cert_len = 5;
    memcpy(key, "KEY", 4); key_len = 4;
    return ESP_OK;
}
static esp_err_t nvs_set_blob(nvs_handle_t handle, const char *name, const void *value, size_t length) {
    assert(handle == 1 && strcmp(name, "identity") == 0 && length <= sizeof(saved));
    writes++; memcpy(saved, value, length); saved_len = length; saved_present = true; return ESP_OK;
}
static esp_err_t nvs_commit(nvs_handle_t handle) { assert(handle == 1); commits++; return ESP_OK; }
static void nvs_close(nvs_handle_t handle) { assert(handle == 1); }
int nvs_flash_erase(void) { erases++; return ESP_OK; }
int httpd_start(httpd_handle_t *server, const void *config) {
    (void)server; (void)config; plain_listeners++; return ESP_OK;
}
int esp_vfs_spiffs_register(const void *config) {
    (void)config; spiffs_calls++; return spiffs_error;
}
static esp_err_t root_get_handler(void *req) { (void)req; return ESP_OK; }
static esp_err_t login_post_handler(void *req) { (void)req; return ESP_OK; }
static esp_err_t logout_post_handler(void *req) { (void)req; return ESP_OK; }
static esp_err_t management_auth_init(void) { return ESP_OK; }
static esp_err_t management_update_start(void) { return ESP_OK; }
static esp_err_t management_update_status(void *req) { (void)req; return ESP_OK; }
static esp_err_t management_playback_get(void *req) { (void)req; return ESP_OK; }
static esp_err_t management_diagnostics_get(void *req) { (void)req; return ESP_OK; }
static esp_err_t management_playback_put(void *req) { (void)req; return ESP_OK; }
static esp_err_t management_rgb_get(void *req) { (void)req; return ESP_OK; }
static esp_err_t management_rgb_put(void *req) { (void)req; return ESP_OK; }
static esp_err_t management_rgb_identify(void *req) { (void)req; return ESP_OK; }
static esp_err_t management_update_confirm(void *req) { (void)req; return ESP_OK; }
static esp_err_t management_update_upload(void *req) { (void)req; return ESP_OK; }
static esp_err_t management_update_feed_get(void *req) { (void)req; return ESP_OK; }
static esp_err_t management_update_feed_put(void *req) { (void)req; return ESP_OK; }
static esp_err_t management_update_feed_check(void *req) { (void)req; return ESP_OK; }
static esp_err_t management_update_feed_install(void *req) { (void)req; return ESP_OK; }
static esp_err_t management_update_feed_cancel(void *req) { (void)req; return ESP_OK; }
static esp_err_t httpd_ssl_start(httpd_handle_t *server, httpd_ssl_config_t *config) {
    assert(config->servercert && config->prvtkey_pem);
    assert(config->servercert_len && config->prvtkey_len);
    assert(config->httpd.max_open_sockets == 3 && config->httpd.lru_purge_enable);
    secure_listeners++; *server = (void *)1; return ESP_OK;
}
static esp_err_t httpd_register_uri_handler(httpd_handle_t server, const httpd_uri_t *uri) {
    assert(server && ((uri->method == HTTP_GET && strcmp(uri->uri, "/") == 0) ||
                      (uri->method == HTTP_GET && strcmp(uri->uri, "/api/status") == 0) ||
                      (uri->method == HTTP_GET && strcmp(uri->uri, "/api/playback") == 0) ||
                      (uri->method == HTTP_GET && strcmp(uri->uri, "/api/diagnostics") == 0) ||
                      (uri->method == HTTP_PUT && strcmp(uri->uri, "/api/playback") == 0) ||
                      (uri->method == HTTP_GET && strcmp(uri->uri, "/api/rgb") == 0) ||
                      (uri->method == HTTP_PUT && strcmp(uri->uri, "/api/rgb") == 0) ||
                      (uri->method == HTTP_POST && strcmp(uri->uri, "/api/rgb/identify") == 0) ||
                      (uri->method == HTTP_GET && strcmp(uri->uri, "/api/update/feed") == 0) ||
                      (uri->method == HTTP_PUT && strcmp(uri->uri, "/api/update/feed") == 0) ||
                      (uri->method == HTTP_POST &&
                       (strcmp(uri->uri, "/api/login") == 0 || strcmp(uri->uri, "/api/logout") == 0 ||
                        strcmp(uri->uri, "/api/update/confirm") == 0 ||
                        strcmp(uri->uri, "/api/update/upload") == 0 ||
                        strcmp(uri->uri, "/api/update/check") == 0 ||
                        strcmp(uri->uri, "/api/update/install") == 0 ||
                        strcmp(uri->uri, "/api/update/cancel") == 0))));
    registrations++; return ESP_OK;
}
static void httpd_ssl_stop(httpd_handle_t server) { assert(server); }
''' + identity_load + "\n" + server_start + r'''
int main(void) {
    entropy_ready = false;
    assert(management_start() == ESP_ERR_INVALID_STATE);
    assert(opens == 0 && secure_listeners == 0 && plain_listeners == 0);

    entropy_ready = true;
    free_entries = 0;
    assert(management_start() == ESP_ERR_NVS_NOT_ENOUGH_SPACE);
    assert(stats_calls == 1 && generated == 0 && writes == 0 && commits == 0);
    assert(erases == 0 && secure_listeners == 0 && plain_listeners == 0);

    free_entries = 100; generation_fails = true;
    assert(management_start() == ESP_FAIL);
    assert(generated == 1 && writes == 0 && commits == 0);
    assert(erases == 0 && secure_listeners == 0 && plain_listeners == 0);

    generation_fails = false; spiffs_error = ESP_ERR_NVS_NOT_FOUND; /* absent */
    assert(management_start() == ESP_OK);
    assert(generated == 2 && writes == 1 && commits == 1 && saved_present);
    assert(secure_listeners == 1 && registrations == 17 && plain_listeners == 0);
    assert(spiffs_calls == 0 && erases == 0);

    spiffs_error = ESP_FAIL; /* corrupt */
    assert(management_start() == ESP_OK);
    assert(generated == 2 && writes == 1 && commits == 1); /* NVS identity reused */
    assert(secure_listeners == 2 && registrations == 34 && plain_listeners == 0);
    assert(spiffs_calls == 0 && erases == 0);
}
'''
with tempfile.TemporaryDirectory(prefix="recovery-identity-") as folder:
    source_path = Path(folder) / "recovery.c"
    binary = Path(folder) / "recovery"
    source_path.write_text(recovery_check)
    subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror",
                    str(source_path), "-o", str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
print("Production NVS and HTTPS paths fail closed; absent/corrupt SPIFFS does not block recovery")
