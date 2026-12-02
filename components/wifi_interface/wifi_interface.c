#include "wifi_interface.h"

#include <stdio.h>
#include <stdatomic.h>

// #include "esp_event.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "freertos/semphr.h"

#include <string.h>
#include "wifi_provisioning.h"

static const char *TAG = "WIFI";


static char mac_address[18];

EventGroupHandle_t s_wifi_event_group;

static int s_retry_num = 0;
static bool s_wifi_initialized = false;
static uint32_t s_wifi_disconnect_count = 0;
static atomic_uint s_connection_epoch;
static atomic_bool s_provisioning;
static SemaphoreHandle_t s_connect_mutex;

static esp_netif_t *esp_wifi_netif = NULL;

// Self-healing reconnect: after the immediate retries are exhausted we keep
// trying forever from a timer with growing backoff. Recovery must not depend
// on any application task calling wifi_reconnect().
static esp_timer_handle_t s_reconnect_timer = NULL;
static void schedule_reconnect_backoff(void);

static esp_err_t wifi_connect_auto(void) {
  xSemaphoreTake(s_connect_mutex, portMAX_DELAY);
  esp_err_t err = atomic_load(&s_provisioning) ? ESP_OK : esp_wifi_connect();
  xSemaphoreGive(s_connect_mutex);
  return err;
}

static void reconnect_timer_cb(void *arg) {
  if (atomic_load(&s_provisioning)) return;
  ESP_LOGI(TAG, "backoff expired, retrying WiFi connection");
  if (wifi_connect_auto() != ESP_OK) schedule_reconnect_backoff();
}

esp_err_t wifi_provisioning_begin(void) {
  xSemaphoreTake(s_connect_mutex, portMAX_DELAY);
  atomic_store(&s_provisioning, true);
  if (s_reconnect_timer != NULL) esp_timer_stop(s_reconnect_timer);
  xSemaphoreGive(s_connect_mutex);
  esp_err_t err = esp_wifi_stop();
  if (err == ESP_OK) {
    xEventGroupClearBits(s_wifi_event_group, WIFI_CONNECTED_BIT | WIFI_FAIL_BIT);
  } else {
    atomic_store(&s_provisioning, false);
    if (!wifi_is_connected()) schedule_reconnect_backoff();
  }
  return err;
}

void wifi_provisioning_end(void) {
  s_retry_num = 0;
  atomic_store(&s_provisioning, false);
  if (!wifi_is_connected()) schedule_reconnect_backoff();
}

static void schedule_reconnect_backoff(void) {
  if (s_reconnect_timer == NULL) {
    return;
  }

  int over = s_retry_num - WIFI_MAXIMUM_RETRY + 1;
  if (over < 1) {
    over = 1;
  }

  uint64_t backoff_s = (uint64_t)5 * over;
  if (backoff_s > 30) {
    backoff_s = 30;
  }

  esp_timer_stop(s_reconnect_timer);  // no-op if not running
  esp_timer_start_once(s_reconnect_timer, backoff_s * 1000000ULL);

  ESP_LOGW(TAG, "immediate retries exhausted, next attempt in %llus",
           backoff_s);
}

static void format_snapcast_dhcp_hostname(char *hostname, size_t hostname_len,
                                          const uint8_t mac[6]) {
  if (hostname == NULL || hostname_len == 0 || mac == NULL) {
    return;
  }

  snprintf(hostname, hostname_len, "SnapCast-Player-%02X-%02X", mac[4],
           mac[5]);
}

static void apply_wifi_dhcp_hostname(void) {
  uint8_t mac[6] = {0};
  char hostname[32];

  if (esp_wifi_netif == NULL) {
    return;
  }

  esp_read_mac(mac, ESP_MAC_WIFI_STA);
  format_snapcast_dhcp_hostname(hostname, sizeof(hostname), mac);

  ESP_ERROR_CHECK(esp_netif_set_hostname(esp_wifi_netif, hostname));
  ESP_LOGI(TAG, "Using WiFi DHCP hostname: %s", hostname);
}

/* The event group allows multiple bits for each event,
   but we only care about one event - are we connected
   to the AP with an IP? */

// Event handler for catching system events
static void event_handler(void *arg, esp_event_base_t event_base, int event_id,
                          void *event_data) {
  if (event_base == WIFI_EVENT && event_id == WIFI_EVENT_STA_START) {
    wifi_connect_auto();
  } else if (event_base == IP_EVENT && event_id == IP_EVENT_STA_GOT_IP) {
    ip_event_got_ip_t *event = (ip_event_got_ip_t *)event_data;
    ESP_LOGI(TAG, "Connected with IP Address:" IPSTR,
             IP2STR(&event->ip_info.ip));

    s_retry_num = 0;
    if (s_reconnect_timer != NULL) {
      esp_timer_stop(s_reconnect_timer);
    }
    atomic_fetch_add(&s_connection_epoch, 1);
    // Signal main application to continue execution
    xEventGroupClearBits(s_wifi_event_group, WIFI_FAIL_BIT);
    xEventGroupSetBits(s_wifi_event_group, WIFI_CONNECTED_BIT);
  } else if (event_base == IP_EVENT && event_id == IP_EVENT_STA_LOST_IP) {
    xEventGroupClearBits(s_wifi_event_group, WIFI_CONNECTED_BIT);
    atomic_fetch_add(&s_connection_epoch, 1);
  } else if (event_base == WIFI_EVENT &&
             event_id == WIFI_EVENT_STA_DISCONNECTED) {
    s_wifi_disconnect_count++;
    xEventGroupClearBits(s_wifi_event_group, WIFI_CONNECTED_BIT);
    atomic_fetch_add(&s_connection_epoch, 1);
    if (atomic_load(&s_provisioning)) return;
    if ((s_retry_num < WIFI_MAXIMUM_RETRY) || (WIFI_MAXIMUM_RETRY == 0)) {
      wifi_connect_auto();
      s_retry_num++;
      ESP_LOGI(TAG, "retry to connect to the AP");
    } else {
      // Signal waiters, but never stop trying: schedule a backed-off retry
      // so WiFi always recovers even if no task ever calls wifi_reconnect().
      xEventGroupSetBits(s_wifi_event_group, WIFI_FAIL_BIT);
      s_retry_num++;
      schedule_reconnect_backoff();
    }
    ESP_LOGI(TAG, "connect to the AP fail");
  }
}

bool wifi_is_connected(void) {
  if (s_wifi_event_group == NULL) {
    return false;
  }

  return (xEventGroupGetBits(s_wifi_event_group) & WIFI_CONNECTED_BIT) != 0;
}

uint32_t wifi_get_disconnect_count(void) { return s_wifi_disconnect_count; }

uint32_t wifi_connection_epoch(void) { return atomic_load(&s_connection_epoch); }

bool wifi_connection_changed(uint32_t connected_epoch) {
  return !wifi_is_connected() || wifi_connection_epoch() != connected_epoch;
}

esp_err_t wifi_wait_for_connection(TickType_t timeout_ticks) {
  if (s_wifi_event_group == NULL) {
    return ESP_ERR_INVALID_STATE;
  }

  if (wifi_is_connected()) {
    return ESP_OK;
  }

  EventBits_t bits =
      xEventGroupWaitBits(s_wifi_event_group, WIFI_CONNECTED_BIT | WIFI_FAIL_BIT,
                          pdFALSE, pdFALSE, timeout_ticks);

  if (bits & WIFI_CONNECTED_BIT) {
    return ESP_OK;
  }

  if (bits & WIFI_FAIL_BIT) {
    return ESP_FAIL;
  }

  return ESP_ERR_TIMEOUT;
}

esp_err_t wifi_reconnect(void) {
  if (!s_wifi_initialized || s_wifi_event_group == NULL) {
    return ESP_ERR_INVALID_STATE;
  }

  if (atomic_load(&s_provisioning)) return ESP_OK;

  if (wifi_is_connected()) {
    return ESP_OK;
  }

  s_retry_num = 0;
  xEventGroupClearBits(s_wifi_event_group, WIFI_CONNECTED_BIT | WIFI_FAIL_BIT);

  esp_err_t err = wifi_connect_auto();
  if (err == ESP_ERR_WIFI_CONN || err == ESP_ERR_WIFI_STATE) {
    return ESP_OK;
  }

  return err;
}

void wifi_init(void) {
  wifi_config_t wifi_config = {0};

  if (s_wifi_event_group == NULL) {
    s_wifi_event_group = xEventGroupCreate();
  }
  if (s_connect_mutex == NULL) {
    s_connect_mutex = xSemaphoreCreateMutex();
    ESP_ERROR_CHECK(s_connect_mutex ? ESP_OK : ESP_ERR_NO_MEM);
  }

  if (s_wifi_initialized) {
    ESP_LOGI(TAG, "WiFi already initialized");

    ESP_ERROR_CHECK(esp_wifi_get_config(WIFI_IF_STA, &wifi_config));
    if (!wifi_is_connected()) {
      apply_wifi_dhcp_hostname();
      ESP_ERROR_CHECK(wifi_reconnect());
    }

    goto wait_for_connection;
  }

  esp_err_t err = esp_netif_init();
  if (err != ESP_OK && err != ESP_ERR_INVALID_STATE) {
    ESP_ERROR_CHECK(err);
  }

  err = esp_event_loop_create_default();
  if (err != ESP_OK && err != ESP_ERR_INVALID_STATE) {
    ESP_ERROR_CHECK(err);
  }

  if (s_reconnect_timer == NULL) {
    const esp_timer_create_args_t reconnectTimerArgs = {
        .callback = &reconnect_timer_cb,
        .dispatch_method = ESP_TIMER_TASK,
        .name = "wifiRetry",
        .skip_unhandled_events = true};
    ESP_ERROR_CHECK(esp_timer_create(&reconnectTimerArgs, &s_reconnect_timer));
  }

  ESP_ERROR_CHECK(esp_event_handler_register(
      WIFI_EVENT, ESP_EVENT_ANY_ID, (esp_event_handler_t)&event_handler, NULL));
  ESP_ERROR_CHECK(
      esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP,
                                 (esp_event_handler_t)&event_handler, NULL));
  ESP_ERROR_CHECK(
      esp_event_handler_register(IP_EVENT, IP_EVENT_STA_LOST_IP,
                                 (esp_event_handler_t)&event_handler, NULL));

  esp_wifi_netif = esp_netif_create_default_wifi_sta();
  apply_wifi_dhcp_hostname();

  wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
  ESP_ERROR_CHECK(esp_wifi_init(&cfg));

  // HT20 over HT40: 40MHz on crowded 2.4GHz suffers heavy secondary-channel
  // interference causing multi-second RX stalls that underrun the PCM buffer.
  esp_wifi_set_bandwidth(WIFI_IF_STA, WIFI_BW20);
  esp_wifi_set_protocol(
      WIFI_IF_STA, WIFI_PROTOCOL_11B | WIFI_PROTOCOL_11G | WIFI_PROTOCOL_11N);

  // Disable WiFi modem power-save: MIN_MODEM sleep causes periodic multi-hundred-ms
  // RX stalls that starve the snapcast PCM buffer and force resyncs/dropouts.
  esp_wifi_set_ps(WIFI_PS_NONE);

  /* Start Wi-Fi station */
  ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));

  ESP_ERROR_CHECK(esp_wifi_get_config(WIFI_IF_STA, &wifi_config));
  wifi_config.sta.sort_method = WIFI_CONNECT_AP_BY_SIGNAL;
  ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &wifi_config));

  ESP_ERROR_CHECK(esp_wifi_start());

  ESP_LOGI(TAG, "Starting provisioning");

  improv_init();

  s_wifi_initialized = true;

  /* Waiting until either the connection is established (WIFI_CONNECTED_BIT) or
   * connection failed for the maximum number of re-tries (WIFI_FAIL_BIT). The
   * bits are set by event_handler() (see above) */
wait_for_connection:
  EventBits_t bits =
      xEventGroupWaitBits(s_wifi_event_group, WIFI_CONNECTED_BIT | WIFI_FAIL_BIT,
                          pdFALSE, pdFALSE, pdMS_TO_TICKS(10000));

  /* xEventGroupWaitBits() returns the bits before the call returned, hence we
   * can test which event actually happened. */
  if (bits & WIFI_CONNECTED_BIT) {
    ESP_LOGI(TAG, "Connected to Wi-Fi");
  } else if (bits & WIFI_FAIL_BIT) {
    ESP_LOGI(TAG, "Failed to connect to Wi-Fi");
  } else {
    ESP_LOGE(TAG, "UNEXPECTED EVENT");
  }

  uint8_t base_mac[6];
  // Get MAC address for WiFi station
  esp_read_mac(base_mac, ESP_MAC_WIFI_STA);
  sprintf(mac_address, "%02X:%02X:%02X:%02X:%02X:%02X", base_mac[0],
          base_mac[1], base_mac[2], base_mac[3], base_mac[4], base_mac[5]);

  // ESP_ERROR_CHECK(esp_event_handler_unregister(IP_EVENT,
  // IP_EVENT_STA_GOT_IP, &event_handler));
  // ESP_ERROR_CHECK(esp_event_handler_unregister(WIFI_EVENT, ESP_EVENT_ANY_ID,
  // &event_handler)); vEventGroupDelete(s_wifi_event_group);
}

esp_netif_t *get_current_netif(void) { return esp_wifi_netif; }
