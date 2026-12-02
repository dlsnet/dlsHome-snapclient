idf_component_register(SRCS "eth_interface.c"
                       INCLUDE_DIRS "include"
                       REQUIRES esp_eth esp_netif
                       PRIV_REQUIRES audio_board esp_driver_gpio esp_driver_spi espressif__w5500)
