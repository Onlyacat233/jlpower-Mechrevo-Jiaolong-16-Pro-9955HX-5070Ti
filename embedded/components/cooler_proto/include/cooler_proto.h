/*
 * cooler_proto —— 与上位机 jlpower_cooler_bridge.py 严格对齐的二进制帧协议
 *
 * 帧格式（小端序）：
 *   SOF(2B: 0xAA 0x55) | VER_FLAGS(1B) | SEQ(1B) | CMD(1B) | LEN(1B)
 *   | PAYLOAD(LEN B, 0..32) | CRC8(1B)
 *
 *   CRC8 = CRC-8/MAXIM：poly 0x31 / 反射 0x8C，init 0x00，refin/refout，
 *          xorout 0x00；范围 VER_FLAGS..PAYLOAD 末尾（不含 SOF）。
 *          标准测试 "123456789" -> 0xA1。
 *
 * 本组件是纯 C、不依赖 ESP-IDF，可直接在主机上编译跑单测（见 test/）。
 */
#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define COOLER_SOF0 0xAAu
#define COOLER_SOF1 0x55u
#define COOLER_PROTO_VER 0x01u
#define COOLER_MAX_PAYLOAD 32u
#define COOLER_HEADER_LEN 6u /* SOF x2 + VER + SEQ + CMD + LEN */
#define COOLER_CRC_LEN 1u
#define COOLER_MAX_FRAME (COOLER_HEADER_LEN + COOLER_MAX_PAYLOAD + COOLER_CRC_LEN)

/* 命令字 */
#define CMD_PING_INFO 0x01u
#define CMD_SET_OUTPUT 0x02u
#define CMD_TELEMETRY 0x82u

/* 设备类型 */
#define DEV_TYPE_BLOWER 0x01u
#define DEV_TYPE_WATER 0x02u

/* SET_OUTPUT.mode */
#define MODE_HOST_AUTO 0u
#define MODE_LOCAL_FALLBACK 1u
#define MODE_MANUAL_TEST 2u
#define DUTY_KEEP 0xFFu

/* TELEMETRY.run_state */
#define RUN_STATE_HOST_CTRL 0u
#define RUN_STATE_LOCAL_FALLBACK 1u
#define RUN_STATE_FAULT_SAFE 2u

/* TELEMETRY.fault_bits */
#define FAULT_CH0_STALL 0x01u
#define FAULT_CH1_STALL 0x02u
#define FAULT_HB_TIMEOUT 0x04u
#define FAULT_WATER_TEMP 0x08u

/* 哨兵值 */
#define RPM_UNAVAILABLE 0xFFFFu
#define TEMP_UNAVAILABLE (-32768)

#define COOLER_SET_OUTPUT_LEN 6u
#define COOLER_TELEMETRY_LEN 18u

/* 主机 -> 节点：CMD_SET_OUTPUT，LEN = 6 */
typedef struct __attribute__((packed)) {
    uint8_t mode;    /* 0=HOST_AUTO 1=LOCAL_FALLBACK 2=MANUAL_TEST */
    uint8_t ttl_sec; /* 心跳超时(秒)，0 = 使用默认值 */
    uint8_t duty[4]; /* 0..100 (%)，0xFF = 保持 */
} cmd_set_output_t;

/* 节点 -> 主机：CMD_TELEMETRY，LEN = 18 */
typedef struct __attribute__((packed)) {
    uint8_t dev_type;   /* 0x01=BLOWER 0x02=WATER */
    uint8_t dev_id;     /* eFuse MAC 末字节（或 Kconfig 覆盖） */
    uint8_t run_state;  /* 0=HOST_CTRL 1=LOCAL_FALLBACK 2=FAULT_SAFE */
    uint8_t fault_bits; /* bit0 CH0 堵转, bit1 CH1 异常, bit2 心跳曾超时, bit3 NTC/水温 */
    uint8_t duty[4];    /* 当前实际生效占空比 */
    uint16_t rpm[4];    /* 实测 RPM，未接通道填 0xFFFF */
    int16_t temp_x10;   /* 水温 0.1℃，未接填 -32768 */
} rsp_telemetry_t;

#if defined(__cplusplus)
#define COOLER_STATIC_ASSERT(cond, msg) static_assert(cond, msg)
#else
#define COOLER_STATIC_ASSERT(cond, msg) _Static_assert(cond, msg)
#endif

COOLER_STATIC_ASSERT(sizeof(cmd_set_output_t) == COOLER_SET_OUTPUT_LEN,
                     "cmd_set_output_t 必须恰好 6 字节（与上位机 <BB4B> 对齐）");
COOLER_STATIC_ASSERT(sizeof(rsp_telemetry_t) == COOLER_TELEMETRY_LEN,
                     "rsp_telemetry_t 必须恰好 18 字节（与上位机 <BBBB4B4Hh> 对齐）");

/* 解析出来的一帧 */
typedef struct {
    uint8_t ver;
    uint8_t seq;
    uint8_t cmd;
    uint8_t len;
    uint8_t payload[COOLER_MAX_PAYLOAD];
} cooler_frame_t;

/* VER_FLAGS 低 4 位是协议版本（当前 1），高 4 位保留。
 * 链路层在投递命令前用它过滤（协议层只负责拆帧，不做版本裁决）。 */
static inline bool cooler_frame_ver_ok(uint8_t ver)
{
    return (ver & 0x0Fu) == COOLER_PROTO_VER;
}

/* 流式解析器状态 */
typedef struct {
    uint8_t buf[COOLER_MAX_FRAME + 8u];
    size_t len;
    /* 因调用方 max_frames 不足而未能返回、但已被消费的完整帧数（用于诊断） */
    uint32_t dropped_frames;
} cooler_parser_t;

/* CRC-8/MAXIM */
uint8_t cooler_crc8_maxim(const uint8_t *data, size_t len);

/* 编码一帧；返回总长度，缓冲区不足 / 参数非法返回 0 */
size_t cooler_frame_encode(uint8_t seq, uint8_t cmd, const uint8_t *payload,
                           size_t payload_len, uint8_t *out, size_t out_cap);

/* SET_OUTPUT 载荷编解码（小端序，与结构体布局一致） */
void cooler_set_output_encode(const cmd_set_output_t *cmd, uint8_t out[COOLER_SET_OUTPUT_LEN]);
bool cooler_set_output_decode(const uint8_t *payload, size_t len, cmd_set_output_t *out);

/* TELEMETRY 载荷编解码 */
void cooler_telemetry_encode(const rsp_telemetry_t *tel, uint8_t out[COOLER_TELEMETRY_LEN]);
bool cooler_telemetry_decode(const uint8_t *payload, size_t len, rsp_telemetry_t *out);

/* 流式解析：喂入任意分块的字节流，返回本次解析出的完整帧个数（<= max_frames）。
 *
 * 契约：
 *  - out_frames 的容量必须 >= 本次 chunk 内可能出现的完整帧数；容量不足时，
 *    超出的完整帧会被消费并累加 parser->dropped_frames，不会留到下次重试。
 *  - 坏 CRC 丢弃 2 字节后重新寻找 SOF；LEN > 32 同样丢 2 字节重同步。
 *  - 单字节 0xAA 恰好落在 chunk 末尾时会保留；上位机 Python FrameParser 在
 *    该情形下会丢弃，这是固件侧有意的健壮性改进（主机->节点方向不经过 Python 解析器）。 */
void cooler_parser_init(cooler_parser_t *parser);
size_t cooler_parser_push(cooler_parser_t *parser, const uint8_t *data, size_t len,
                          cooler_frame_t *out_frames, size_t max_frames);

#ifdef __cplusplus
}
#endif
