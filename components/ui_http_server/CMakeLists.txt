idf_component_register(SRCS "ui_http_server.c" "management_identity.c" "management_auth.c" "management_update.c" "management_playback.c" "management_diagnostics.c" "management_rgb.c"
                       INCLUDE_DIRS "include"
                       EMBED_FILES "html/index.html"
                       REQUIRES esp_https_server mbedtls nvs_flash bootloader_support spiffs device_management device_update esp_timer esp_app_format lightsnapcast led_manager
                       PRIV_REQUIRES esp_wifi heap)

# Keep the existing flash bundle layout; the recovery page never mounts SPIFFS.
spiffs_create_partition_image(storage html FLASH_IN_PROJECT)
