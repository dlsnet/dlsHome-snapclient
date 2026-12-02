idf_component_register(SRCS "wifi_interface.c"
                       INCLUDE_DIRS "include"
                       REQUIRES esp_event esp_wifi esp_hw_support esp_timer improv_wifi)
