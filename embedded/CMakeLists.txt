# 外置散热器多节点 PWM 控制固件（ESP32-S3 / ESP32-C3，ESP-IDF v6.1.x）
cmake_minimum_required(VERSION 3.22)

include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(cooler_node)

if(NOT (IDF_TARGET STREQUAL "esp32s3" OR IDF_TARGET STREQUAL "esp32c3"))
    message(FATAL_ERROR "cooler_node 只支持 esp32s3 / esp32c3，当前 IDF_TARGET=${IDF_TARGET}")
endif()

if(CONFIG_COOLER_LINK_UART AND CONFIG_ESP_CONSOLE_UART_DEFAULT)
    message(WARNING "COOLER_LINK_UART 与 UART 控制台同时启用，二进制帧会和日志混在一起；建议 CONFIG_ESP_CONSOLE_NONE=y")
endif()
