/* cooler_link 组件内部接口（不对外公开） */
#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "esp_err.h"

#include "cooler_link.h"

/* USB-Serial-JTAG */
esp_err_t cooler_link_usb_start(cooler_link_frame_cb_t on_frame, void *ctx);
esp_err_t cooler_link_usb_send_raw(const uint8_t *frame, size_t len);

/* UART（Kconfig 关闭时不编译；用于无原生 USB 的板子） */
esp_err_t cooler_link_uart_start(cooler_link_frame_cb_t on_frame, void *ctx);
esp_err_t cooler_link_uart_send_raw(const uint8_t *frame, size_t len);

/* Wi-Fi UDP（Kconfig 关闭时不编译） */
esp_err_t cooler_link_udp_start(cooler_link_frame_cb_t on_frame, void *ctx);
esp_err_t cooler_link_udp_send_raw(const uint8_t *frame, size_t len);
