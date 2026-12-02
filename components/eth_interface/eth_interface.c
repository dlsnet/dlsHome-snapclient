/*
 * SPDX-FileCopyrightText: 2022 Espressif Systems (Shanghai) CO LTD
 * SPDX-License-Identifier: Unlicense OR CC0-1.0
 */
#include "eth_interface.h"
#include "dlshome_board.h"
#include "sdkconfig.h"

#if CONFIG_SNAPCLIENT_USE_SPI_ETHERNET

#include <stdio.h>
#include <stdatomic.h>

#include "driver/gpio.h"
#include "driver/spi_master.h"
#include "esp_eth.h"
#include "esp_eth_mac_w5500.h"
#include "esp_eth_phy_w5500.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_netif.h"
#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"

static const char *TAG = "snapclient_eth_init";
static EventGroupHandle_t s_eth_event_group;
static atomic_uint s_connection_epoch;
#define ETH_CONNECTED_BIT BIT0
#define ETH_LINK_BIT BIT1

bool eth_has_ip(void) {
  return s_eth_event_group != NULL &&
         (xEventGroupGetBits(s_eth_event_group) & ETH_CONNECTED_BIT) != 0;
}

bool eth_has_link(void) {
  return s_eth_event_group != NULL &&
         (xEventGroupGetBits(s_eth_event_group) & ETH_LINK_BIT) != 0;
}

uint32_t eth_connection_epoch(void) {
  return atomic_load(&s_connection_epoch);
}

bool eth_connection_changed(uint32_t connected_epoch) {
  return !eth_has_ip() || eth_connection_epoch() != connected_epoch;
}

static void eth_event_handler(void *arg, esp_event_base_t event_base,
                              int32_t event_id, void *event_data) {
  if (event_id == ETHERNET_EVENT_CONNECTED) {
    xEventGroupSetBits(s_eth_event_group, ETH_LINK_BIT);
    uint8_t mac[6];
    esp_eth_handle_t eth_handle = *(esp_eth_handle_t *)event_data;
    ESP_ERROR_CHECK(esp_eth_ioctl(eth_handle, ETH_CMD_G_MAC_ADDR, mac));
    ESP_LOGI(TAG, "Ethernet link up: %02x:%02x:%02x:%02x:%02x:%02x",
             mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
  } else if (event_id == ETHERNET_EVENT_DISCONNECTED) {
    xEventGroupClearBits(s_eth_event_group, ETH_CONNECTED_BIT | ETH_LINK_BIT);
    atomic_fetch_add(&s_connection_epoch, 1);
    ESP_LOGW(TAG, "Ethernet link down");
  }
}

static void got_ip_event_handler(void *arg, esp_event_base_t event_base,
                                 int32_t event_id, void *event_data) {
  const ip_event_got_ip_t *event = event_data;
  ESP_LOGI(TAG, "Ethernet IP: " IPSTR, IP2STR(&event->ip_info.ip));
  atomic_fetch_add(&s_connection_epoch, 1);
  xEventGroupSetBits(s_eth_event_group, ETH_CONNECTED_BIT);
}

static void lost_ip_event_handler(void *arg, esp_event_base_t event_base,
                                  int32_t event_id, void *event_data) {
  xEventGroupClearBits(s_eth_event_group, ETH_CONNECTED_BIT);
  atomic_fetch_add(&s_connection_epoch, 1);
}

void eth_init(void) {
  esp_err_t err = gpio_install_isr_service(0);
  if (err != ESP_OK && err != ESP_ERR_INVALID_STATE) {
    ESP_ERROR_CHECK(err);
  }

  spi_bus_config_t buscfg = {
      .miso_io_num = DLSHOME_W5500_MISO_GPIO,
      .mosi_io_num = DLSHOME_W5500_MOSI_GPIO,
      .sclk_io_num = DLSHOME_W5500_SCLK_GPIO,
      .quadwp_io_num = -1,
      .quadhd_io_num = -1,
  };
  ESP_ERROR_CHECK(spi_bus_initialize(DLSHOME_W5500_SPI_HOST, &buscfg,
                                     SPI_DMA_CH_AUTO));

  eth_mac_config_t mac_config = ETH_MAC_DEFAULT_CONFIG();
  mac_config.rx_task_prio = 20;  // Drain the W5500 RX FIFO ahead of lwIP.
  eth_phy_config_t phy_config = ETH_PHY_DEFAULT_CONFIG();
  phy_config.phy_addr = DLSHOME_W5500_PHY_ADDR;
  phy_config.reset_gpio_num = DLSHOME_W5500_RESET_GPIO;

  spi_device_interface_config_t spi_devcfg = {
      .mode = 0,
      .clock_speed_hz = DLSHOME_W5500_SPI_CLOCK_HZ,
      .queue_size = 20,
      .spics_io_num = DLSHOME_W5500_CS_GPIO,
  };
  eth_w5500_config_t w5500_config =
      ETH_W5500_DEFAULT_CONFIG(DLSHOME_W5500_SPI_HOST, &spi_devcfg);
  // Poll instead of using the INT pin: the driver's falling-edge interrupt can
  // miss a re-asserted INT and then waits its 1000 ms timeout, stalling RX.
  w5500_config.int_gpio_num = -1;
  w5500_config.poll_period_ms = 1;
  esp_eth_mac_t *mac = esp_eth_mac_new_w5500(&w5500_config, &mac_config);
  esp_eth_phy_t *phy = esp_eth_phy_new_w5500(&phy_config);
  ESP_ERROR_CHECK(mac != NULL && phy != NULL ? ESP_OK : ESP_ERR_NO_MEM);

  esp_eth_handle_t eth_handle;
  esp_eth_config_t eth_config = ETH_DEFAULT_CONFIG(mac, phy);
  ESP_ERROR_CHECK(esp_eth_driver_install(&eth_config, &eth_handle));

  uint8_t base_mac[ETH_ADDR_LEN];
  uint8_t local_mac[ETH_ADDR_LEN];
  ESP_ERROR_CHECK(esp_efuse_mac_get_default(base_mac));
  esp_derive_local_mac(local_mac, base_mac);
  ESP_ERROR_CHECK(esp_eth_ioctl(eth_handle, ETH_CMD_S_MAC_ADDR, local_mac));

  ESP_ERROR_CHECK(esp_netif_init());
  ESP_ERROR_CHECK(esp_event_loop_create_default());
  s_eth_event_group = xEventGroupCreate();
  ESP_ERROR_CHECK(s_eth_event_group != NULL ? ESP_OK : ESP_ERR_NO_MEM);

  esp_netif_config_t netif_config = ESP_NETIF_DEFAULT_ETH();
  esp_netif_t *eth_netif = esp_netif_new(&netif_config);
  ESP_ERROR_CHECK(eth_netif != NULL ? ESP_OK : ESP_ERR_NO_MEM);
  ESP_ERROR_CHECK(esp_netif_attach(eth_netif, esp_eth_new_netif_glue(eth_handle)));

  char hostname[32];
  snprintf(hostname, sizeof(hostname), "SnapCast-Player-%02X-%02X",
           local_mac[4], local_mac[5]);
  ESP_ERROR_CHECK(esp_netif_set_hostname(eth_netif, hostname));
  ESP_LOGI(TAG, "Using Ethernet DHCP hostname: %s", hostname);

  ESP_ERROR_CHECK(esp_event_handler_register(ETH_EVENT, ESP_EVENT_ANY_ID,
                                             &eth_event_handler, NULL));
  ESP_ERROR_CHECK(esp_event_handler_register(IP_EVENT, IP_EVENT_ETH_GOT_IP,
                                             &got_ip_event_handler, NULL));
  ESP_ERROR_CHECK(esp_event_handler_register(IP_EVENT, IP_EVENT_ETH_LOST_IP,
                                             &lost_ip_event_handler, NULL));
  ESP_ERROR_CHECK(esp_eth_start(eth_handle));
}

#endif
