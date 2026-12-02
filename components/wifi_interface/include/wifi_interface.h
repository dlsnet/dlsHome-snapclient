#ifndef _WIFI_INTERFACE_H_
#define _WIFI_INTERFACE_H_

#include <stdbool.h>
#include <stdint.h>

#include "esp_err.h"
#include "esp_netif_types.h"
#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"
#include "freertos/task.h"

#define WIFI_MAXIMUM_RETRY CONFIG_WIFI_MAXIMUM_RETRY

/* The event group allows multiple bits for each event, but we only care about
 * two events:
 * - we are connected to the AP with an IP
 * - we failed to connect after the maximum amount of retries */
#define WIFI_CONNECTED_BIT BIT0
#define WIFI_FAIL_BIT BIT1

void wifi_init(void);
bool wifi_is_connected(void);
uint32_t wifi_get_disconnect_count(void);
uint32_t wifi_connection_epoch(void);
bool wifi_connection_changed(uint32_t connected_epoch);
esp_err_t wifi_wait_for_connection(TickType_t timeout_ticks);
esp_err_t wifi_reconnect(void);
esp_err_t wifi_provisioning_begin(void);
void wifi_provisioning_end(void);
esp_netif_t *get_current_netif(void);

#endif /* _WIFI_INTERFACE_H_ */
