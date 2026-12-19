#include "cooler_proto.h"

#include <string.h>

/* ------------------------------------------------------------------------- */
/* CRC-8/MAXIM (poly 0x31, reflected 0x8C, init 0x00, xorout 0x00)           */
/* ------------------------------------------------------------------------- */
uint8_t cooler_crc8_maxim(const uint8_t *data, size_t len)
{
    uint8_t crc = 0x00u;

    if (data == NULL) {
        return crc;
    }
    for (size_t i = 0; i < len; i++) {
        crc ^= data[i];
        for (int bit = 0; bit < 8; bit++) {
            crc = (crc & 0x01u) ? (uint8_t)((crc >> 1) ^ 0x8Cu) : (uint8_t)(crc >> 1);
        }
    }
    return crc;
}

/* ------------------------------------------------------------------------- */
/* 小端序辅助                                                                 */
/* ------------------------------------------------------------------------- */
static void put_u16le(uint8_t *out, uint16_t value)
{
    out[0] = (uint8_t)(value & 0xFFu);
    out[1] = (uint8_t)((value >> 8) & 0xFFu);
}

static uint16_t get_u16le(const uint8_t *in)
{
    return (uint16_t)((uint16_t)in[0] | ((uint16_t)in[1] << 8));
}

/* ------------------------------------------------------------------------- */
/* 组帧                                                                       */
/* ------------------------------------------------------------------------- */
size_t cooler_frame_encode(uint8_t seq, uint8_t cmd, const uint8_t *payload,
                           size_t payload_len, uint8_t *out, size_t out_cap)
{
    if (out == NULL || payload_len > COOLER_MAX_PAYLOAD) {
        return 0u;
    }
    if (payload_len > 0u && payload == NULL) {
        return 0u;
    }

    const size_t total = COOLER_HEADER_LEN + payload_len + COOLER_CRC_LEN;
    if (out_cap < total) {
        return 0u;
    }

    out[0] = COOLER_SOF0;
    out[1] = COOLER_SOF1;
    out[2] = COOLER_PROTO_VER;
    out[3] = seq;
    out[4] = cmd;
    out[5] = (uint8_t)payload_len;
    if (payload_len > 0u) {
        memcpy(&out[COOLER_HEADER_LEN], payload, payload_len);
    }
    out[COOLER_HEADER_LEN + payload_len] = cooler_crc8_maxim(&out[2], 4u + payload_len);

    return total;
}

/* ------------------------------------------------------------------------- */
/* SET_OUTPUT                                                                */
/* ------------------------------------------------------------------------- */
void cooler_set_output_encode(const cmd_set_output_t *cmd, uint8_t out[COOLER_SET_OUTPUT_LEN])
{
    if (cmd == NULL || out == NULL) {
        return;
    }
    out[0] = cmd->mode;
    out[1] = cmd->ttl_sec;
    for (size_t i = 0; i < 4u; i++) {
        out[2u + i] = cmd->duty[i];
    }
}

bool cooler_set_output_decode(const uint8_t *payload, size_t len, cmd_set_output_t *out)
{
    if (payload == NULL || out == NULL || len != COOLER_SET_OUTPUT_LEN) {
        return false;
    }
    out->mode = payload[0];
    out->ttl_sec = payload[1];
    for (size_t i = 0; i < 4u; i++) {
        out->duty[i] = payload[2u + i];
    }
    return true;
}

/* ------------------------------------------------------------------------- */
/* TELEMETRY                                                                 */
/* ------------------------------------------------------------------------- */
void cooler_telemetry_encode(const rsp_telemetry_t *tel, uint8_t out[COOLER_TELEMETRY_LEN])
{
    if (tel == NULL || out == NULL) {
        return;
    }
    out[0] = tel->dev_type;
    out[1] = tel->dev_id;
    out[2] = tel->run_state;
    out[3] = tel->fault_bits;
    for (size_t i = 0; i < 4u; i++) {
        out[4u + i] = tel->duty[i];
    }
    for (size_t i = 0; i < 4u; i++) {
        put_u16le(&out[8u + i * 2u], tel->rpm[i]);
    }
    put_u16le(&out[16], (uint16_t)tel->temp_x10);
}

bool cooler_telemetry_decode(const uint8_t *payload, size_t len, rsp_telemetry_t *out)
{
    if (payload == NULL || out == NULL || len != COOLER_TELEMETRY_LEN) {
        return false;
    }
    out->dev_type = payload[0];
    out->dev_id = payload[1];
    out->run_state = payload[2];
    out->fault_bits = payload[3];
    for (size_t i = 0; i < 4u; i++) {
        out->duty[i] = payload[4u + i];
    }
    for (size_t i = 0; i < 4u; i++) {
        out->rpm[i] = get_u16le(&payload[8u + i * 2u]);
    }
    const uint16_t raw_temp = get_u16le(&payload[16]);
    /* 显式做二补码还原，避免依赖 uint16 -> int16 的实现定义行为 */
    out->temp_x10 = (raw_temp & 0x8000u) ? (int16_t)((int)raw_temp - 0x10000) : (int16_t)raw_temp;
    return true;
}

/* ------------------------------------------------------------------------- */
/* 流式解析                                                                   */
/* ------------------------------------------------------------------------- */
void cooler_parser_init(cooler_parser_t *parser)
{
    if (parser != NULL) {
        parser->len = 0u;
        parser->dropped_frames = 0u;
    }
}

static void parser_drop(cooler_parser_t *parser, size_t count)
{
    if (count >= parser->len) {
        parser->len = 0u;
        return;
    }
    memmove(parser->buf, &parser->buf[count], parser->len - count);
    parser->len -= count;
}

static size_t parser_scan(cooler_parser_t *parser, cooler_frame_t *out_frames, size_t max_frames)
{
    size_t produced = 0u;

    for (;;) {
        /* 1) 找到最近的 SOF */
        size_t sof = SIZE_MAX;
        for (size_t i = 0; i + 1u < parser->len; i++) {
            if (parser->buf[i] == COOLER_SOF0 && parser->buf[i + 1u] == COOLER_SOF1) {
                sof = i;
                break;
            }
        }
        if (sof == SIZE_MAX) {
            /* 与上位机一致：只保留末尾可能是 SOF 首字节的 0xAA */
            if (parser->len > 0u && parser->buf[parser->len - 1u] == COOLER_SOF0) {
                parser_drop(parser, parser->len - 1u);
            } else {
                parser->len = 0u;
            }
            break;
        }
        if (sof > 0u) {
            parser_drop(parser, sof);
        }

        /* 2) 至少要能读出 LEN 与 CRC */
        if (parser->len < COOLER_HEADER_LEN + 1u) {
            break;
        }
        const size_t payload_len = parser->buf[5];
        if (payload_len > COOLER_MAX_PAYLOAD) {
            parser_drop(parser, 2u);
            continue;
        }
        const size_t total = COOLER_HEADER_LEN + payload_len + COOLER_CRC_LEN;
        if (parser->len < total) {
            break;
        }

        /* 3) 校验范围：VER_FLAGS .. PAYLOAD 末尾 */
        if (cooler_crc8_maxim(&parser->buf[2], 4u + payload_len) != parser->buf[total - 1u]) {
            parser_drop(parser, 2u);
            continue;
        }

        if (produced < max_frames && out_frames != NULL) {
            cooler_frame_t *frame = &out_frames[produced];
            frame->ver = parser->buf[2];
            frame->seq = parser->buf[3];
            frame->cmd = parser->buf[4];
            frame->len = (uint8_t)payload_len;
            memcpy(frame->payload, &parser->buf[6], payload_len);
            produced++;
        } else {
            parser->dropped_frames++;
        }
        parser_drop(parser, total);
    }

    return produced;
}

size_t cooler_parser_push(cooler_parser_t *parser, const uint8_t *data, size_t len,
                          cooler_frame_t *out_frames, size_t max_frames)
{
    if (parser == NULL || data == NULL) {
        return 0u;
    }
    if (out_frames == NULL) {
        max_frames = 0u;
    }

    size_t got = 0u;
    for (size_t i = 0; i < len; i++) {
        if (parser->len == sizeof(parser->buf)) {
            parser_drop(parser, 1u); /* 持续垃圾流也必须推进 */
        }
        parser->buf[parser->len++] = data[i];

        if (got < max_frames) {
            got += parser_scan(parser, &out_frames[got], max_frames - got);
        } else {
            (void)parser_scan(parser, NULL, 0u);
        }
    }
    return got;
}
