idf_component_register(
    SRCS "led_manager.c" "rgb_status.c"
    INCLUDE_DIRS "include"
    REQUIRES esp_driver_gpio freertos espressif__led_strip esp_timer
    PRIV_REQUIRES audio_board
)
