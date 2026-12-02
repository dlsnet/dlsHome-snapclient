idf_component_register(SRCS "snapcast.c" "player.c" "audio_pcm.c" "release_telemetry.c"
                       INCLUDE_DIRS "include"
                       REQUIRES custom_board libbuffer espressif__cjson libmedian audio_board esp_wifi esp_driver_gpio esp_driver_gptimer esp_driver_i2s esp_driver_uart esp_driver_usb_serial_jtag esp_timer led_manager device_management)
