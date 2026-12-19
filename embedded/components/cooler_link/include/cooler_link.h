/*
 * cooler_link —— 二进制帧传输层
 *
 * v1：USB-Serial-JTAG（/dev/ttyACM*），与上位机 jlpower_cooler_bridge.py 对接。
 * 可选：Wi-Fi UDP 使用同一套 cooler_proto 帧解析（Kconfig 默认关闭）。
 */
#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "esp_err.h"

#include "cooler_proto.h"

/* 收到一帧（已校验 VER）时回调；在链路接收任务上下文执行，不要阻塞。 */
typedef void (*cooler_link_frame_cb_t)(const cooler_frame_t *frame, void *ctx);

/* 启动链路（安装驱动、创建接收任务与 TX 队列/发送任务）。 */
esp_err_t cooler_link_start(cooler_link_frame_cb_t on_frame, void *ctx);

/* 发送一帧：只入队（内部维护 SEQ），由发送任务异步写 USB/UDP。线程安全。 */
esp_err_t cooler_link_send(uint8_t cmd, const uint8_t *payload, size_t payload_len);
