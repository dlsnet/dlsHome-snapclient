#ifndef _NET_FUNCTIONS_H_
#define _NET_FUNCTIONS_H_

#include "mdns.h"
#include "esp_err.h"
#include <stdint.h>

#define SNTP_TIMEZONE CONFIG_SNTP_TIMEZONE

void net_mdns_register(const char* clientname);
void mdns_print_results(mdns_result_t* results);

// Return port number
uint32_t find_mdns_service(const char* service_name, const char* proto);

void set_time_from_sntp(void);
esp_err_t net_time_ready(uint32_t wait_ms);

#endif /* _NET_FUNCTIONS_H_ */
