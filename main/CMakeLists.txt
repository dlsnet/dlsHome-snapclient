idf_component_register(SRCS "main.c"
                       INCLUDE_DIRS "."
                       REQUIRES led_manager
                       PRIV_REQUIRES esp_timer esp_wifi esp_driver_i2s device_management device_update wifi_interface custom_board audio_board audio_hal audio_sal dsp_processor lightsnapcast net_functions opus flac
                       				 ui_http_server improv_wifi eth_interface
                       )
