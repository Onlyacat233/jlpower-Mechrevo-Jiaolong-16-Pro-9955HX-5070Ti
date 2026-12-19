# 注意：ESP-IDF 在“组件依赖展开”阶段会先跑一遍本文件，此时 CONFIG_* 可能为空。
# 因此依赖必须写成无条件列表；只根据 Kconfig 增减源文件。
# 默认构建仍会编译 wifi/esp_netif 等组件（只增加构建时间），但未引用的对象不会链入镜像。
set(srcs "cooler_link.c")

if(CONFIG_COOLER_LINK_USB_JTAG)
    list(APPEND srcs "cooler_link_usb.c")
endif()

if(CONFIG_COOLER_LINK_UART)
    list(APPEND srcs "cooler_link_uart.c")
endif()

if(CONFIG_COOLER_LINK_UDP)
    list(APPEND srcs "cooler_link_udp.c")
endif()

idf_component_register(SRCS ${srcs}
                       INCLUDE_DIRS "include"
                       PRIV_INCLUDE_DIRS "private"
                       REQUIRES cooler_proto
                       PRIV_REQUIRES esp_driver_usb_serial_jtag
                                     esp_driver_uart
                                     esp_wifi
                                     esp_event
                                     esp_netif
                                     nvs_flash
                                     lwip)
