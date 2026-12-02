/*
 * wifi_provisioning.c
 *
 *  Created on: Apr 28, 2024
 *      Author: karl
 */

#include "wifi_provisioning.h"

#include <string.h>

#include "driver/uart.h"
#include "driver/usb_serial_jtag.h"
#include "esp_err.h"
#include "esp_log.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"
#include "freertos/task.h"
#include "improv_wrapper.h"
#include "improv_credentials.h"
#include "soc/uart_pins.h"
#include "wifi_interface.h"
#include "ui_http_server.h"
#include "usb_admin_frame.h"
#include "esp_timer.h"
#include "mbedtls/platform_util.h"

#define TAG "IMPROV"

#define RD_BUF_SIZE 128

#if CONFIG_ENABLE_WIFI_PROVISIONING && \
    (!CONFIG_ESP_CONSOLE_NONE || !CONFIG_ESP_CONSOLE_SECONDARY_NONE)
#error "Improv requires primary and secondary console output disabled"
#endif

static TaskHandle_t t_improv_task = NULL;
static usb_admin_parser_t admin_parser;
static void admin_frame_received(const uint8_t *payload, size_t length, void *arg);
void improv_serial_write(const unsigned char *txData, int length);
#if CONFIG_IMPROV_USB_SERIAL_JTAG
static TaskHandle_t t_deinit_task = NULL;
#endif

#if !CONFIG_IMPROV_USB_SERIAL_JTAG
static const int uart_buffer_size = 2 * RD_BUF_SIZE;
static QueueHandle_t uart0_queue;

void uart_event_handler(void) {
  uart_event_t event;
  uint8_t dtmp[RD_BUF_SIZE];

  // Waiting for UART event.
  if (xQueueReceive(uart0_queue, (void *)&event, (TickType_t)portMAX_DELAY)) {
    // ESP_LOGI(TAG, "uart[%d] event:", UART_NUM_0);
    switch (event.type) {
      // Event of UART receving data
      /*We'd better handler data event fast, there would be much more data
      events than other types of events. If we take too much time on data event,
      the queue might be full.*/
      case UART_DATA:
        // ESP_LOGI(TAG, "[UART DATA]: %d", event.size);

        for (size_t remaining = event.size; remaining > 0;) {
          size_t chunk = remaining < sizeof(dtmp) ? remaining : sizeof(dtmp);
          int read = uart_read_bytes(UART_NUM_0, dtmp, chunk, portMAX_DELAY);
          if (read <= 0) {
            improv_wifi_reset_serial();
            break;
          }
          improv_wifi_handle_serial(dtmp, (size_t)read);
          remaining -= (size_t)read;
        }
        break;
      // Event of HW FIFO overflow detected
      case UART_FIFO_OVF:
        // ESP_LOGI(TAG, "hw fifo overflow");

        // If fifo overflow happened, you should consider adding flow control
        // for your application. The ISR has already reset the rx FIFO, As an
        // example, we directly flush the rx buffer here in order to read more
        // data.
        uart_flush_input(UART_NUM_0);
        xQueueReset(uart0_queue);
        improv_wifi_reset_serial();
        break;
      // Event of UART ring buffer full
      case UART_BUFFER_FULL:
        // ESP_LOGI(TAG, "ring buffer full");
        // If buffer full happened, you should consider increasing your buffer
        // size As an example, we directly flush the rx buffer here in order to
        // read more data.
        uart_flush_input(UART_NUM_0);
        xQueueReset(uart0_queue);
        improv_wifi_reset_serial();
        break;
      // Others
      default:
        // ESP_LOGI(TAG, "uart event type: %d", event.type);
        break;
    }
  }
}
#endif

static void improv_task(void *pvParameters) {
#if CONFIG_IMPROV_USB_SERIAL_JTAG
#if !CONFIG_RELEASE_TELEMETRY
  usb_serial_jtag_driver_config_t config = {
      .tx_buffer_size = 512,
      .rx_buffer_size = 512,
  };
  ESP_ERROR_CHECK(usb_serial_jtag_driver_install(&config));
#endif
  uint8_t dtmp[RD_BUF_SIZE];
  unsigned idle_reads = 0;
  while (!ulTaskNotifyTake(pdTRUE, 0)) {
    int read = usb_serial_jtag_read_bytes(dtmp, sizeof(dtmp), pdMS_TO_TICKS(20));
    if (read > 0) {
      int64_t now_ms = esp_timer_get_time() / 1000;
      usb_admin_feed(&admin_parser, NULL, 0, now_ms, admin_frame_received, NULL);
      for (int i = 0; i < read; i++) {
#if !CONFIG_SNAPCLIENT_USE_SPI_ETHERNET
        if (improv_wifi_serial_busy()) {
          improv_wifi_handle_serial(dtmp + i, 1);
          continue;
        }
#endif
        if (admin_parser.used || dtmp[i] == 'S') {
          size_t pending = admin_parser.used;
          usb_admin_feed(&admin_parser, dtmp + i, 1, now_ms, admin_frame_received, NULL);
#if !CONFIG_SNAPCLIENT_USE_SPI_ETHERNET
          if (pending && pending < 8 && !admin_parser.used && dtmp[i] == 'I')
            improv_wifi_handle_serial(dtmp + i, 1);
#endif
        } else {
#if !CONFIG_SNAPCLIENT_USE_SPI_ETHERNET
          improv_wifi_handle_serial(dtmp + i, 1);
#endif
        }
      }
      mbedtls_platform_zeroize(dtmp, sizeof(dtmp));
      idle_reads = 0;
    } else if (++idle_reads == 50) {
      usb_admin_feed(&admin_parser, NULL, 0, esp_timer_get_time() / 1000,
                     admin_frame_received, NULL);
#if !CONFIG_SNAPCLIENT_USE_SPI_ETHERNET
      improv_wifi_reset_serial();
#endif
      idle_reads = 0;
    }
  }
#if !CONFIG_RELEASE_TELEMETRY
  ESP_ERROR_CHECK(usb_serial_jtag_driver_uninstall());
#endif
  xTaskNotifyGive(t_deinit_task);
  vTaskDelete(NULL);
#else
  while (1) {
    uart_event_handler();
  }
#endif
}

static void admin_frame_received(const uint8_t *payload, size_t length, void *arg) {
  (void)arg;
  uint8_t response[44] = {'S','N','A','P','A','D','M','1', 2,0, 0,1};
  if (!length) return;
  response[10] = payload[0];
  if (payload[0] == 1 && length == 1) {
    if (management_certificate_fingerprint(response + 12) == ESP_OK) {
      response[8] = 34;
      response[11] = 0;
      improv_serial_write(response, 44);
      return;
    }
  } else if (payload[0] == 2 && length > 1 &&
             management_auth_enroll(payload + 1, length - 1) == ESP_OK) {
    response[11] = 0;
  }
  improv_serial_write(response, 12);
}

void improv_serial_write(const unsigned char *txData, int length) {
  if (!txData || length <= 0) return;
#if CONFIG_IMPROV_USB_SERIAL_JTAG
  for (size_t sent = 0, stalled = 0; sent < (size_t)length;) {
    int written = usb_serial_jtag_write_bytes(txData + sent,
                                              (size_t)length - sent,
                                              pdMS_TO_TICKS(100));
    if (written > 0) {
      sent += (size_t)written;
      stalled = 0;
    } else if (++stalled == 3) {
      ESP_LOGE(TAG, "USB Improv reply incomplete (%zu/%d bytes)", sent,
               length);
      improv_wifi_reset_serial();
      break;
    }
  }
#else
  uart_write_bytes(UART_NUM_0, txData, length);
#endif
}

void improv_wifi_scan(unsigned char *scanResponse, int bufLen,
                      uint16_t *count) {
  uint16_t number = 16;
  wifi_ap_record_t ap_info[16];

  memset(ap_info, 0, sizeof(ap_info));

  if (esp_wifi_scan_start(NULL, true) == ESP_ERR_WIFI_STATE) {
    wifi_ap_record_t ap_info_tmp;

    do {
      esp_wifi_disconnect();
      vTaskDelay(pdMS_TO_TICKS(500));
    } while (esp_wifi_sta_get_ap_info(&ap_info_tmp) !=
             ESP_ERR_WIFI_NOT_CONNECT);

    esp_wifi_scan_start(NULL, true);
  }
  //  ESP_LOGI(TAG, "Max AP number ap_info can hold = %u", number);
  ESP_ERROR_CHECK(esp_wifi_scan_get_ap_records(&number, ap_info));
  ESP_ERROR_CHECK(esp_wifi_scan_get_ap_num(count));
  //  ESP_LOGI(TAG, "Total APs scanned = %u, actual AP number ap_info holds =
  //  %u",
  //           *count, number);

  scanResponse[0] = 0;
  for (int i = 0; i < number; i++) {
    char rssiStr[8] = {
        0,
    };
    char cipherStr[8] = {
        0,
    };
    uint16_t neededLen;

    itoa(ap_info[i].rssi, rssiStr, 10);
    if (ap_info[i].authmode != WIFI_AUTH_OPEN) {
      strcat(cipherStr, "YES");
    } else {
      strcat(cipherStr, "NO");
    }
    neededLen = strlen((const char *)ap_info[i].ssid) + strlen(rssiStr) +
                strlen(cipherStr) + 3;

    if ((bufLen - neededLen) > 0) {
      strcat((char *)scanResponse, (char *)ap_info[i].ssid);
      strcat((char *)scanResponse, (char *)",");
      strcat((char *)scanResponse, (char *)rssiStr);
      strcat((char *)scanResponse, (char *)",");
      strcat((char *)scanResponse, (char *)cipherStr);
      strcat((char *)scanResponse, (char *)"\n");

      bufLen -= neededLen;
    }
  }

  //  ESP_LOGI(TAG, "APs \t\t%s", scanResponse);
}

bool improv_wifi_is_connected(void);

bool improv_wifi_connect(const char *ssid, size_t ssid_length,
                         const char *password, size_t password_length) {
  uint8_t count = 0;
  esp_err_t err;
  wifi_config_t previous_config, wifi_config;

  if (esp_wifi_get_config(WIFI_IF_STA, &previous_config) != ESP_OK)
    return false;
  wifi_config = previous_config;
  if (!improv_copy_credentials(&wifi_config, ssid, ssid_length, password,
                               password_length))
    return false;

  if (wifi_provisioning_begin() != ESP_OK) return false;

  if (esp_wifi_set_config(WIFI_IF_STA, &wifi_config) != ESP_OK) goto failed;

  if (esp_wifi_start() != ESP_OK) goto failed;
  if (esp_wifi_connect() != ESP_OK) goto failed;
  while (!improv_wifi_is_connected()) {
    vTaskDelay(pdMS_TO_TICKS(500));
    if (count > 20) {
      goto failed;
    }
    count++;
  }

  wifi_provisioning_end();
  return true;

failed:
  if (esp_wifi_stop() != ESP_OK)
    ESP_LOGW(TAG, "Failed to stop WiFi during rollback");
  if (esp_wifi_set_config(WIFI_IF_STA, &previous_config) != ESP_OK)
    ESP_LOGE(TAG, "Failed to restore previous WiFi configuration");
  if (esp_wifi_start() != ESP_OK)
    ESP_LOGE(TAG, "Failed to restart WiFi after rollback");
  wifi_provisioning_end();
  err = wifi_reconnect();
  if (err != ESP_OK)
    ESP_LOGW(TAG, "Immediate WiFi rollback reconnect failed: %s", esp_err_to_name(err));
  return false;
}

bool improv_wifi_is_connected(void) {
  wifi_ap_record_t apRec;
  if (esp_wifi_sta_get_ap_info(&apRec) != ESP_OK) return false;
  esp_netif_t *netif = get_current_netif();
  esp_netif_ip_info_t ip_info;
  return netif && esp_netif_get_ip_info(netif, &ip_info) == ESP_OK &&
         ip_info.ip.addr != 0;
}

void improv_wifi_get_local_ip(uint8_t *address) {
  esp_netif_ip_info_t ip_info = {0};
  esp_netif_t *netif = get_current_netif();
  if (!netif || esp_netif_get_ip_info(netif, &ip_info) != ESP_OK) return;

  address[0] = ip_info.ip.addr >> 0;
  address[1] = ip_info.ip.addr >> 8;
  address[2] = ip_info.ip.addr >> 16;
  address[3] = ip_info.ip.addr >> 24;

  // ESP_LOGI(TAG, "%d.%d.%d.%d", address[0], address[1], address[2],
  // address[3]);
}

void improv_init(void) {
  improv_wifi_create();
  improv_wifi_serialWrite(improv_serial_write);
  improv_wifi_set_device_info(CF_ESP32, "esp32_snapclient", "0.0.3",
                              "snapclient", "https://{LOCAL_IPV4}");

  improv_wifi_setCustomConnectWiFi(improv_wifi_connect);
  improv_wifi_setCustomScanWiFi(improv_wifi_scan);
  improv_wifi_setCustomIsConnected(improv_wifi_is_connected);
  improv_wifi_setCustomGetLocalIpCallback(improv_wifi_get_local_ip);

#if !CONFIG_IMPROV_USB_SERIAL_JTAG
  ESP_ERROR_CHECK(uart_driver_install(UART_NUM_0, uart_buffer_size,
                                      uart_buffer_size, 10, &uart0_queue, 0));
  uart_config_t uart_config = {
      .baud_rate = 115200,
      .data_bits = UART_DATA_8_BITS,
      .parity = UART_PARITY_DISABLE,
      .stop_bits = UART_STOP_BITS_1,
      .flow_ctrl = UART_HW_FLOWCTRL_DISABLE,
      .source_clk = UART_SCLK_DEFAULT,
  };
  ESP_ERROR_CHECK(uart_param_config(UART_NUM_0, &uart_config));
  ESP_ERROR_CHECK(uart_set_pin(UART_NUM_0, U0TXD_GPIO_NUM, U0RXD_GPIO_NUM,
                               UART_PIN_NO_CHANGE, UART_PIN_NO_CHANGE));
#endif
#if !CONFIG_IMPROV_USB_SERIAL_JTAG
  BaseType_t created = xTaskCreatePinnedToCore(
      &improv_task, "improv", 4 * 1024, NULL, 4, &t_improv_task,
      tskNO_AFFINITY);
  ESP_ERROR_CHECK(created == pdPASS ? ESP_OK : ESP_ERR_NO_MEM);
#endif
}

void usb_management_start(void) {
#if CONFIG_IMPROV_USB_SERIAL_JTAG
  BaseType_t core = tskNO_AFFINITY;
  core = xPortGetCoreID();
  BaseType_t created = xTaskCreatePinnedToCore(
      &improv_task, "improv", 4 * 1024, NULL, 4, &t_improv_task, core);
  ESP_ERROR_CHECK(created == pdPASS ? ESP_OK : ESP_ERR_NO_MEM);
#endif
}

void improv_deinit(void) {
  if (t_improv_task) {
#if CONFIG_IMPROV_USB_SERIAL_JTAG
    t_deinit_task = xTaskGetCurrentTaskHandle();
    xTaskNotifyGive(t_improv_task);
    ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
    t_improv_task = NULL;
#else
    vTaskDelete(t_improv_task);
    uart_driver_delete(UART_NUM_0);

    t_improv_task = NULL;
#endif
  }
  improv_wifi_destroy();
}
