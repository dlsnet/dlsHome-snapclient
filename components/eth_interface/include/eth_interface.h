#pragma once

#include <stdbool.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

void eth_init(void);
bool eth_has_ip(void);
bool eth_has_link(void);
uint32_t eth_connection_epoch(void);
bool eth_connection_changed(uint32_t connected_epoch);

#ifdef __cplusplus
}
#endif
