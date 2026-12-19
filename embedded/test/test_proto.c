/*
 * cooler_proto 主机侧单元测试（不需要 ESP-IDF、不需要硬件）
 *
 * 期望字节向量由上位机 tools/cooler-pwm-bridge/jlpower_cooler_bridge.py 生成，
 * 用于保证固件与上位机的帧格式、CRC、结构体位布局完全一致。
 *
 * 运行：make -C test
 */
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "cooler_proto.h"

static unsigned g_checks;
static unsigned g_failed;

#define CHECK(cond)                                                                    \
    do {                                                                               \
        g_checks++;                                                                    \
        if (!(cond)) {                                                                 \
            g_failed++;                                                                \
            printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond);                     \
        }                                                                              \
    } while (0)

#define CHECK_EQ_INT(actual, expected)                                                  \
    do {                                                                                \
        const long a_ = (long)(actual);                                                 \
        const long e_ = (long)(expected);                                               \
        g_checks++;                                                                     \
        if (a_ != e_) {                                                                 \
            g_failed++;                                                                 \
            printf("FAIL %s:%d: %s = %ld, expected %ld\n", __FILE__, __LINE__, #actual, \
                   a_, e_);                                                             \
        }                                                                               \
    } while (0)

#define CHECK_BYTES(actual, expected, count)                                            \
    do {                                                                                \
        g_checks++;                                                                     \
        if (memcmp((actual), (expected), (count)) != 0) {                               \
            g_failed++;                                                                 \
            printf("FAIL %s:%d: byte mismatch: %s\n", __FILE__, __LINE__, #actual);     \
            printf("  got     :");                                                      \
            for (size_t i_ = 0; i_ < (count); i_++) {                                   \
                printf(" %02X", ((const uint8_t *)(actual))[i_]);                       \
            }                                                                           \
            printf("\n  expected:");                                                    \
            for (size_t i_ = 0; i_ < (count); i_++) {                                   \
                printf(" %02X", ((const uint8_t *)(expected))[i_]);                     \
            }                                                                           \
            printf("\n");                                                               \
        }                                                                               \
    } while (0)

/* ------------------------------------------------------------------------- */
static void test_crc8_maxim(void)
{
    const uint8_t vector[] = "123456789";
    CHECK_EQ_INT(cooler_crc8_maxim(vector, sizeof(vector) - 1), 0xA1);
    CHECK_EQ_INT(cooler_crc8_maxim(NULL, 0), 0x00);
    CHECK_EQ_INT(cooler_crc8_maxim(vector, 0), 0x00);
}

/* ------------------------------------------------------------------------- */
static void test_struct_layout(void)
{
    CHECK_EQ_INT(sizeof(cmd_set_output_t), 6);
    CHECK_EQ_INT(sizeof(rsp_telemetry_t), 18);

    CHECK_EQ_INT(offsetof(cmd_set_output_t, mode), 0);
    CHECK_EQ_INT(offsetof(cmd_set_output_t, ttl_sec), 1);
    CHECK_EQ_INT(offsetof(cmd_set_output_t, duty), 2);

    CHECK_EQ_INT(offsetof(rsp_telemetry_t, dev_type), 0);
    CHECK_EQ_INT(offsetof(rsp_telemetry_t, dev_id), 1);
    CHECK_EQ_INT(offsetof(rsp_telemetry_t, run_state), 2);
    CHECK_EQ_INT(offsetof(rsp_telemetry_t, fault_bits), 3);
    CHECK_EQ_INT(offsetof(rsp_telemetry_t, duty), 4);
    CHECK_EQ_INT(offsetof(rsp_telemetry_t, rpm), 8);
    CHECK_EQ_INT(offsetof(rsp_telemetry_t, temp_x10), 16);
}

/* ------------------------------------------------------------------------- */
static void test_frame_vectors(void)
{
    uint8_t out[COOLER_MAX_FRAME];

    size_t n = cooler_frame_encode(0x07, CMD_PING_INFO, NULL, 0, out, sizeof(out));
    const uint8_t ping[] = {0xAA, 0x55, 0x01, 0x07, 0x01, 0x00, 0x31};
    CHECK_EQ_INT(n, sizeof(ping));
    CHECK_BYTES(out, ping, sizeof(ping));

    const cmd_set_output_t cmd = {
        .mode = MODE_HOST_AUTO,
        .ttl_sec = 10,
        .duty = {65, 42, DUTY_KEEP, DUTY_KEEP},
    };
    uint8_t payload[COOLER_SET_OUTPUT_LEN];
    cooler_set_output_encode(&cmd, payload);

    n = cooler_frame_encode(0x07, CMD_SET_OUTPUT, payload, sizeof(payload), out, sizeof(out));
    const uint8_t set_output[] = {0xAA, 0x55, 0x01, 0x07, 0x02, 0x06,
                                  0x00, 0x0A, 0x41, 0x2A, 0xFF, 0xFF, 0x09};
    CHECK_EQ_INT(n, sizeof(set_output));
    CHECK_BYTES(out, set_output, sizeof(set_output));

    /* 缓冲区不足 / 超长载荷必须拒绝 */
    CHECK_EQ_INT(cooler_frame_encode(0, CMD_PING_INFO, NULL, 0, out, 6), 0);
    CHECK_EQ_INT(cooler_frame_encode(0, CMD_TELEMETRY, out, COOLER_MAX_PAYLOAD + 1, out,
                                     sizeof(out)),
                 0);
}

/* ------------------------------------------------------------------------- */
static void test_telemetry_vectors(void)
{
    rsp_telemetry_t tel = {
        .dev_type = DEV_TYPE_WATER,
        .dev_id = 0x3A,
        .run_state = RUN_STATE_HOST_CTRL,
        .fault_bits = 0,
        .duty = {70, 55, 0, 0},
        .rpm = {2450, 1200, RPM_UNAVAILABLE, RPM_UNAVAILABLE},
        .temp_x10 = 345,
    };

    uint8_t payload[COOLER_TELEMETRY_LEN];
    cooler_telemetry_encode(&tel, payload);

    const uint8_t expected[] = {0x02, 0x3A, 0x00, 0x00, 0x46, 0x37, 0x00, 0x00, 0x92,
                                0x09, 0xB0, 0x04, 0xFF, 0xFF, 0xFF, 0xFF, 0x59, 0x01};
    CHECK_EQ_INT(sizeof(expected), COOLER_TELEMETRY_LEN);
    CHECK_BYTES(payload, expected, sizeof(expected));

    rsp_telemetry_t back;
    CHECK(cooler_telemetry_decode(payload, sizeof(payload), &back));
    CHECK_EQ_INT(back.dev_type, DEV_TYPE_WATER);
    CHECK_EQ_INT(back.dev_id, 0x3A);
    CHECK_EQ_INT(back.run_state, RUN_STATE_HOST_CTRL);
    CHECK_EQ_INT(back.fault_bits, 0);
    CHECK_EQ_INT(back.duty[0], 70);
    CHECK_EQ_INT(back.duty[1], 55);
    CHECK_EQ_INT(back.duty[2], 0);
    CHECK_EQ_INT(back.duty[3], 0);
    CHECK_EQ_INT(back.rpm[0], 2450);
    CHECK_EQ_INT(back.rpm[1], 1200);
    CHECK_EQ_INT(back.rpm[2], RPM_UNAVAILABLE);
    CHECK_EQ_INT(back.rpm[3], RPM_UNAVAILABLE);
    CHECK_EQ_INT(back.temp_x10, 345);

    /* 未接 NTC：-32768 的小端序为 00 80 */
    tel.temp_x10 = TEMP_UNAVAILABLE;
    cooler_telemetry_encode(&tel, payload);
    CHECK_EQ_INT(payload[16], 0x00);
    CHECK_EQ_INT(payload[17], 0x80);
    CHECK(cooler_telemetry_decode(payload, sizeof(payload), &back));
    CHECK_EQ_INT(back.temp_x10, TEMP_UNAVAILABLE);

    CHECK(!cooler_telemetry_decode(payload, 17, &back));
    CHECK(!cooler_telemetry_decode(NULL, 18, &back));
}

/* ------------------------------------------------------------------------- */
static void test_set_output_decode(void)
{
    const uint8_t payload[COOLER_SET_OUTPUT_LEN] = {MODE_LOCAL_FALLBACK, 0, 70, 50, 0xFF, 0xFF};
    cmd_set_output_t cmd;
    CHECK(cooler_set_output_decode(payload, sizeof(payload), &cmd));
    CHECK_EQ_INT(cmd.mode, MODE_LOCAL_FALLBACK);
    CHECK_EQ_INT(cmd.ttl_sec, 0);
    CHECK_EQ_INT(cmd.duty[0], 70);
    CHECK_EQ_INT(cmd.duty[1], 50);
    CHECK_EQ_INT(cmd.duty[2], DUTY_KEEP);
    CHECK_EQ_INT(cmd.duty[3], DUTY_KEEP);

    CHECK(!cooler_set_output_decode(payload, 5, &cmd));
    CHECK(!cooler_set_output_decode(NULL, 6, &cmd));
}

/* ------------------------------------------------------------------------- */
static void test_parser_fragmented_and_garbage(void)
{
    cooler_frame_t frames[4];
    cooler_parser_t parser;

    const cmd_set_output_t cmd = {
        .mode = MODE_LOCAL_FALLBACK,
        .ttl_sec = 0,
        .duty = {70, 50, DUTY_KEEP, DUTY_KEEP},
    };
    uint8_t payload[COOLER_SET_OUTPUT_LEN];
    cooler_set_output_encode(&cmd, payload);

    uint8_t frame[COOLER_MAX_FRAME];
    const size_t frame_len =
        cooler_frame_encode(0x11, CMD_SET_OUTPUT, payload, sizeof(payload), frame, sizeof(frame));

    cooler_parser_init(&parser);

    /* 前置垃圾 + 分两段喂入 */
    const uint8_t noise[] = {0x00, 0xAA, 0x12};
    CHECK_EQ_INT(cooler_parser_push(&parser, noise, sizeof(noise), frames, 4), 0);
    CHECK_EQ_INT(cooler_parser_push(&parser, frame, 5, frames, 4), 0);
    CHECK_EQ_INT(cooler_parser_push(&parser, frame + 5, frame_len - 5, frames, 4), 1);
    CHECK_EQ_INT(frames[0].ver, COOLER_PROTO_VER);
    CHECK_EQ_INT(frames[0].seq, 0x11);
    CHECK_EQ_INT(frames[0].cmd, CMD_SET_OUTPUT);
    CHECK_EQ_INT(frames[0].len, COOLER_SET_OUTPUT_LEN);
    CHECK_BYTES(frames[0].payload, payload, sizeof(payload));

    /* 坏 CRC 必须被丢弃（同一帧不应再被拼出来） */
    uint8_t corrupted[COOLER_MAX_FRAME];
    memcpy(corrupted, frame, frame_len);
    corrupted[frame_len - 1] ^= 0x01;
    cooler_parser_init(&parser);
    CHECK_EQ_INT(cooler_parser_push(&parser, corrupted, frame_len, frames, 4), 0);
    CHECK_EQ_INT(parser.len, 0);
}

/* ------------------------------------------------------------------------- */
static void test_parser_two_frames_one_chunk(void)
{
    uint8_t stream[2 * COOLER_MAX_FRAME];
    const size_t n1 = cooler_frame_encode(1, CMD_PING_INFO, NULL, 0, stream, sizeof(stream));
    const size_t n2 = cooler_frame_encode(2, CMD_PING_INFO, NULL, 0, stream + n1,
                                          sizeof(stream) - n1);

    cooler_parser_t parser;
    cooler_parser_init(&parser);
    cooler_frame_t frames[4];
    CHECK_EQ_INT(cooler_parser_push(&parser, stream, n1 + n2, frames, 4), 2);
    CHECK_EQ_INT(frames[0].seq, 1);
    CHECK_EQ_INT(frames[1].seq, 2);
    CHECK_EQ_INT(parser.len, 0);
}

/* ------------------------------------------------------------------------- */
static void test_parser_double_sof_prefix(void)
{
    uint8_t frame[COOLER_MAX_FRAME];
    const size_t frame_len = cooler_frame_encode(3, CMD_PING_INFO, NULL, 0, frame, sizeof(frame));

    uint8_t stream[8 + COOLER_MAX_FRAME];
    stream[0] = 0xAA;
    stream[1] = 0xAA;
    memcpy(&stream[2], frame, frame_len);

    cooler_parser_t parser;
    cooler_parser_init(&parser);
    cooler_frame_t frames[2];
    CHECK_EQ_INT(cooler_parser_push(&parser, stream, 2 + frame_len, frames, 2), 1);
    CHECK_EQ_INT(frames[0].seq, 3);
}

/* ------------------------------------------------------------------------- */
static void test_parser_rejects_oversize_len(void)
{
    /* LEN = 0x21 (33) 超上限，解析器应丢 2 字节后重新同步 */
    const uint8_t junk[] = {0xAA, 0x55, 0x01, 0x00, 0x82, 0x21, 0x00, 0x00, 0x00};
    cooler_parser_t parser;
    cooler_frame_t frames[2];

    cooler_parser_init(&parser);
    CHECK_EQ_INT(cooler_parser_push(&parser, junk, sizeof(junk), frames, 2), 0);

    uint8_t good[COOLER_MAX_FRAME];
    const size_t good_len = cooler_frame_encode(9, CMD_PING_INFO, NULL, 0, good, sizeof(good));
    CHECK_EQ_INT(cooler_parser_push(&parser, good, good_len, frames, 2), 1);
    CHECK_EQ_INT(frames[0].seq, 9);
}

/* ------------------------------------------------------------------------- */
static void test_parser_sof_split_after_first_byte(void)
{
    /* 0xAA 与 0x55 恰好被分到两个 chunk：解析器必须保留这个 0xAA。
     * 注意上位机 Python FrameParser 在 len==1 时会丢掉它，这是固件侧有意的健壮性改进，
     * 不影响互操作（主机->节点方向不经过 Python 解析器）。 */
    uint8_t frame[COOLER_MAX_FRAME];
    const size_t frame_len = cooler_frame_encode(0x21, CMD_PING_INFO, NULL, 0, frame, sizeof(frame));

    cooler_parser_t parser;
    cooler_frame_t frames[2];
    cooler_parser_init(&parser);
    CHECK_EQ_INT(cooler_parser_push(&parser, frame, 1, frames, 2), 0);
    CHECK_EQ_INT(cooler_parser_push(&parser, frame + 1, frame_len - 1, frames, 2), 1);
    CHECK_EQ_INT(frames[0].seq, 0x21);
}

/* ------------------------------------------------------------------------- */
static void test_parser_roundtrip_all_commands(void)
{
    const uint8_t commands[] = {CMD_PING_INFO, CMD_SET_OUTPUT, CMD_TELEMETRY};
    uint8_t payload[COOLER_MAX_PAYLOAD];

    for (size_t i = 0; i < sizeof(payload); i++) {
        payload[i] = (uint8_t)(i * 7u + 3u);
    }

    for (size_t c = 0; c < sizeof(commands); c++) {
        for (size_t len = 0; len <= COOLER_MAX_PAYLOAD; len += 8) {
            uint8_t frame[COOLER_MAX_FRAME];
            const size_t frame_len = cooler_frame_encode((uint8_t)c, commands[c], payload, len,
                                                         frame, sizeof(frame));
            CHECK_EQ_INT(frame_len, COOLER_HEADER_LEN + len + COOLER_CRC_LEN);

            cooler_parser_t parser;
            cooler_parser_init(&parser);
            cooler_frame_t frames[2];
            CHECK_EQ_INT(cooler_parser_push(&parser, frame, frame_len, frames, 2), 1);
            CHECK_EQ_INT(frames[0].cmd, commands[c]);
            CHECK_EQ_INT(frames[0].len, len);
            CHECK_BYTES(frames[0].payload, payload, len);
        }
    }
}


/* ------------------------------------------------------------------------- */
static void test_frame_ver_helper(void)
{
    CHECK(cooler_frame_ver_ok(COOLER_PROTO_VER));
    CHECK(cooler_frame_ver_ok(0x11)); /* 高 4 位保留，低 4 位是版本 */
    CHECK(!cooler_frame_ver_ok(0x00));
    CHECK(!cooler_frame_ver_ok(0x02));
    CHECK(!cooler_frame_ver_ok(0xF0));
}

/* ------------------------------------------------------------------------- */
static void test_parser_max_frames_truncation(void)
{
    uint8_t stream[10 * COOLER_MAX_FRAME];
    size_t total = 0;
    for (uint8_t i = 0; i < 10; i++) {
        total += cooler_frame_encode(i, CMD_PING_INFO, NULL, 0, &stream[total],
                                     sizeof(stream) - total);
    }

    cooler_parser_t parser;
    cooler_frame_t frames[4];
    cooler_parser_init(&parser);
    CHECK_EQ_INT(cooler_parser_push(&parser, stream, total, frames, 4), 4);
    CHECK_EQ_INT(parser.dropped_frames, 6);
    CHECK_EQ_INT(parser.len, 0);
    CHECK_EQ_INT(frames[0].seq, 0);
    CHECK_EQ_INT(frames[3].seq, 3);
}

/* ------------------------------------------------------------------------- */
static void test_parser_bad_crc_then_good_in_one_chunk(void)
{
    uint8_t bad[COOLER_MAX_FRAME];
    const size_t bad_len = cooler_frame_encode(1, CMD_PING_INFO, NULL, 0, bad, sizeof(bad));
    bad[bad_len - 1] ^= 0xFF;

    uint8_t good[COOLER_MAX_FRAME];
    const size_t good_len = cooler_frame_encode(2, CMD_PING_INFO, NULL, 0, good, sizeof(good));

    uint8_t stream[2 * COOLER_MAX_FRAME];
    memcpy(stream, bad, bad_len);
    memcpy(&stream[bad_len], good, good_len);

    cooler_parser_t parser;
    cooler_frame_t frames[2];
    cooler_parser_init(&parser);
    CHECK_EQ_INT(cooler_parser_push(&parser, stream, bad_len + good_len, frames, 2), 1);
    CHECK_EQ_INT(frames[0].seq, 2);
}

/* ------------------------------------------------------------------------- */
static void test_parser_oversize_len_then_good_in_one_chunk(void)
{
    const uint8_t junk[] = {0xAA, 0x55, 0x01, 0x00, 0x82, 0x21, 0x00, 0x00, 0x00};
    uint8_t good[COOLER_MAX_FRAME];
    const size_t good_len = cooler_frame_encode(9, CMD_PING_INFO, NULL, 0, good, sizeof(good));

    uint8_t stream[sizeof(junk) + COOLER_MAX_FRAME];
    memcpy(stream, junk, sizeof(junk));
    memcpy(&stream[sizeof(junk)], good, good_len);

    cooler_parser_t parser;
    cooler_frame_t frames[2];
    cooler_parser_init(&parser);
    CHECK_EQ_INT(cooler_parser_push(&parser, stream, sizeof(junk) + good_len, frames, 2), 1);
    CHECK_EQ_INT(frames[0].seq, 9);
}

/* ------------------------------------------------------------------------- */
static void test_parser_all_split_points(void)
{
    static const size_t lens[] = {0, 6, 18, 32};
    uint8_t payload[COOLER_MAX_PAYLOAD];
    for (size_t i = 0; i < sizeof(payload); i++) {
        payload[i] = (uint8_t)(0xA5u ^ (i * 13u));
    }

    for (size_t li = 0; li < sizeof(lens) / sizeof(lens[0]); li++) {
        uint8_t frame[COOLER_MAX_FRAME];
        const size_t frame_len =
            cooler_frame_encode(0x5A, CMD_TELEMETRY, payload, lens[li], frame, sizeof(frame));

        for (size_t split = 0; split <= frame_len; split++) {
            cooler_parser_t parser;
            cooler_frame_t frames[2];
            cooler_parser_init(&parser);
            size_t got = cooler_parser_push(&parser, frame, split, frames, 2);
            got += cooler_parser_push(&parser, &frame[split], frame_len - split, &frames[got], 2 - got);
            CHECK_EQ_INT(got, 1);
            CHECK_EQ_INT(frames[0].len, lens[li]);
            CHECK_BYTES(frames[0].payload, payload, lens[li]);
        }
    }
}

/* ------------------------------------------------------------------------- */
static void test_parser_payload_contains_sof(void)
{
    uint8_t payload[COOLER_TELEMETRY_LEN];
    for (size_t i = 0; i < sizeof(payload); i++) {
        payload[i] = (i % 2u == 0u) ? 0xAA : 0x55;
    }

    uint8_t frame[COOLER_MAX_FRAME];
    const size_t frame_len =
        cooler_frame_encode(3, CMD_TELEMETRY, payload, sizeof(payload), frame, sizeof(frame));

    cooler_parser_t parser;
    cooler_frame_t frames[1];
    cooler_parser_init(&parser);
    CHECK_EQ_INT(cooler_parser_push(&parser, frame, frame_len, frames, 1), 1);
    CHECK_BYTES(frames[0].payload, payload, sizeof(payload));
}

/* ------------------------------------------------------------------------- */
static void test_parser_long_noise_bounded(void)
{
    /* 7 字节假帧周期：SOF + LEN=0 + 坏 CRC，保证不会真的解出帧 */
    const uint8_t pattern[] = {0xAA, 0x55, 0x00, 0x00, 0x00, 0x00, 0x01};
    uint8_t noise[1000];
    for (size_t i = 0; i < sizeof(noise); i++) {
        noise[i] = pattern[i % sizeof(pattern)];
    }

    cooler_parser_t parser;
    cooler_frame_t frames[1];
    cooler_parser_init(&parser);
    CHECK_EQ_INT(cooler_parser_push(&parser, noise, sizeof(noise), frames, 1), 0);
    CHECK(parser.len <= sizeof(parser.buf));

    uint8_t good[COOLER_MAX_FRAME];
    const size_t good_len = cooler_frame_encode(0x42, CMD_PING_INFO, NULL, 0, good, sizeof(good));
    CHECK_EQ_INT(cooler_parser_push(&parser, good, good_len, frames, 1), 1);
    CHECK_EQ_INT(frames[0].seq, 0x42);
}

/* ------------------------------------------------------------------------- */
static void test_telemetry_full_frame_vector(void)
{
    const rsp_telemetry_t tel = {
        .dev_type = DEV_TYPE_WATER,
        .dev_id = 0x3A,
        .run_state = RUN_STATE_HOST_CTRL,
        .fault_bits = 0,
        .duty = {70, 55, 0, 0},
        .rpm = {2450, 1200, RPM_UNAVAILABLE, RPM_UNAVAILABLE},
        .temp_x10 = 345,
    };

    uint8_t payload[COOLER_TELEMETRY_LEN];
    cooler_telemetry_encode(&tel, payload);

    uint8_t frame[COOLER_MAX_FRAME];
    const size_t frame_len =
        cooler_frame_encode(0x07, CMD_TELEMETRY, payload, sizeof(payload), frame, sizeof(frame));

    /* 与上位机 encode_frame(RSP_TELEMETRY, payload, 7) 逐字节一致 */
    const uint8_t expected[] = {0xAA, 0x55, 0x01, 0x07, 0x82, 0x12, 0x02, 0x3A, 0x00,
                                0x00, 0x46, 0x37, 0x00, 0x00, 0x92, 0x09, 0xB0, 0x04,
                                0xFF, 0xFF, 0xFF, 0xFF, 0x59, 0x01, 0x61};
    CHECK_EQ_INT(frame_len, sizeof(expected));
    CHECK_BYTES(frame, expected, sizeof(expected));

    /* 完整帧回环解析 */
    cooler_parser_t parser;
    cooler_frame_t frames[1];
    cooler_parser_init(&parser);
    CHECK_EQ_INT(cooler_parser_push(&parser, frame, frame_len, frames, 1), 1);
    CHECK_EQ_INT(frames[0].cmd, CMD_TELEMETRY);
    CHECK_EQ_INT(frames[0].len, COOLER_TELEMETRY_LEN);

    rsp_telemetry_t back;
    CHECK(cooler_telemetry_decode(frames[0].payload, frames[0].len, &back));
    CHECK_EQ_INT(back.temp_x10, 345);
}

/* ------------------------------------------------------------------------- */
static void test_encode_boundaries(void)
{
    uint8_t out[COOLER_MAX_FRAME];
    const uint8_t payload[COOLER_SET_OUTPUT_LEN] = {1, 2, 3, 4, 5, 6};
    const size_t total = COOLER_HEADER_LEN + sizeof(payload) + COOLER_CRC_LEN;

    CHECK_EQ_INT(cooler_frame_encode(0, CMD_SET_OUTPUT, payload, sizeof(payload), out, total),
                 total);
    CHECK_EQ_INT(cooler_frame_encode(0, CMD_SET_OUTPUT, payload, sizeof(payload), out, total - 1),
                 0);
    CHECK_EQ_INT(cooler_frame_encode(0, CMD_SET_OUTPUT, NULL, sizeof(payload), out, sizeof(out)), 0);
    CHECK_EQ_INT(cooler_frame_encode(0, CMD_SET_OUTPUT, payload, sizeof(payload), NULL,
                                     sizeof(out)),
                 0);
    CHECK_EQ_INT(cooler_frame_encode(0, CMD_PING_INFO, NULL, 0, out, sizeof(out)), 7);
}

/* ------------------------------------------------------------------------- */
static void test_decode_boundaries(void)
{
    uint8_t telemetry[COOLER_TELEMETRY_LEN] = {0};
    rsp_telemetry_t tel;
    CHECK(!cooler_telemetry_decode(telemetry, COOLER_TELEMETRY_LEN - 1, &tel));
    CHECK(!cooler_telemetry_decode(telemetry, COOLER_TELEMETRY_LEN + 1, &tel));
    CHECK(!cooler_telemetry_decode(telemetry, COOLER_TELEMETRY_LEN, NULL));

    uint8_t set_output[COOLER_SET_OUTPUT_LEN] = {0};
    cmd_set_output_t cmd;
    CHECK(!cooler_set_output_decode(set_output, COOLER_SET_OUTPUT_LEN - 1, &cmd));
    CHECK(!cooler_set_output_decode(set_output, COOLER_SET_OUTPUT_LEN + 1, &cmd));
    CHECK(!cooler_set_output_decode(set_output, COOLER_SET_OUTPUT_LEN, NULL));
}

/* ------------------------------------------------------------------------- */
int main(void)
{
    test_crc8_maxim();
    test_struct_layout();
    test_frame_vectors();
    test_telemetry_vectors();
    test_set_output_decode();
    test_parser_fragmented_and_garbage();
    test_parser_two_frames_one_chunk();
    test_parser_double_sof_prefix();
    test_parser_rejects_oversize_len();
    test_parser_sof_split_after_first_byte();
    test_parser_roundtrip_all_commands();
    test_frame_ver_helper();
    test_parser_max_frames_truncation();
    test_parser_bad_crc_then_good_in_one_chunk();
    test_parser_oversize_len_then_good_in_one_chunk();
    test_parser_all_split_points();
    test_parser_payload_contains_sof();
    test_parser_long_noise_bounded();
    test_telemetry_full_frame_vector();
    test_encode_boundaries();
    test_decode_boundaries();

    printf("cooler_proto host tests: %u checks, %u failed\n", g_checks, g_failed);
    return (g_failed == 0u) ? 0 : 1;
}
