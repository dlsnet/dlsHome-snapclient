cmake_minimum_required(VERSION 3.15)

# Build as an ESP-IDF component
   idf_component_register(
      SRCS "improvWifi.cpp" "improv_wrapper.cpp" "wifi_provisioning.c" "usb_admin_frame.c"
      PRIV_INCLUDE_DIRS "Improv-WiFi-Library/src" "priv_include"
      INCLUDE_DIRS "include"
      PRIV_REQUIRES esp_driver_uart esp_driver_usb_serial_jtag esp_wifi wifi_interface ui_http_server esp_timer mbedtls
      #SRCS "Improv-WiFi-Library/src/ImprovWiFiLibrary.cpp" "wifi_provisioning.c"
      #INCLUDE_DIRS "Improv-WiFi-Library/src" "include"
   )
