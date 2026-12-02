idf_component_register(SRCS "identity.c" "update.c" "health.c" "feed.c"
                       INCLUDE_DIRS "include"
                       REQUIRES esp_app_format
                       PRIV_REQUIRES app_update bootloader_support esp_partition spi_flash mbedtls esp_hw_support esp_hal_wdt esp_http_client esp-tls espressif__cjson esp_timer net_functions)
