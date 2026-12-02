set(COMPONENT_ADD_INCLUDEDIRS ./generic_board/include)
set(COMPONENT_REQUIRES audio_board audio_hal)
set(COMPONENT_PRIV_REQUIRES audio_sal esp_driver_gpio esp_driver_i2s)
list(APPEND COMPONENT_ADD_INCLUDEDIRS ./pcm5102a/include)
set(COMPONENT_SRCS ./generic_board/board.c ./generic_board/board_pins_config.c ./pcm5102a/pcm5102a.c)

register_component()
