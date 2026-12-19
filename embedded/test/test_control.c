/*
 * cooler_control 主机侧单元测试：不需要 ESP-IDF / 硬件。
 *
 * 用模拟时间轴把安全底线跑一遍：上电兜底、心跳超时、水泵钳位、堵转 3s 起算与锁存、
 * 未接识别/严格模式、NTC 开路/超温迟滞、本地闭环斜率、RPM 换算、遥测节拍。
 *
 * 运行：make -C test
 */
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "cooler_control.h"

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

/* ------------------------------------------------------------------------- */
typedef struct {
    cooler_control_t ctl;
    cooler_control_output_t out;
    uint32_t now;
} harness_t;

static cooler_control_config_t make_cfg(uint8_t dev_type)
{
    cooler_control_config_t cfg;
    memset(&cfg, 0, sizeof(cfg));
    cfg.dev_type = dev_type;
    cfg.dev_id = 0x3A;
    cfg.tick_ms = 100;
    cfg.telemetry_period_ms = 1000;
    cfg.heartbeat_ttl_ms = 10000;
    cfg.host_alive_ms = 30000;
    cfg.pump_min_duty = 45;
    cfg.pump_fallback_duty = 70;
    cfg.rad_no_ntc_duty = 55;
    cfg.blower_fallback_duty = 45;
    cfg.rad_loop_min_duty = 30;
    cfg.ppr = 2;
    cfg.stall_duty_pct = 30;
    cfg.stall_timeout_ms = 3000;
    cfg.tach_absent_ms = 3000;
    cfg.tach_absent_duty = 10;
    cfg.tach_enabled_mask = 0x03;
    cfg.ntc_enabled = (dev_type == DEV_TYPE_WATER);
    cfg.ntc_beta = 3950;
    cfg.ntc_r25_ohm = 10000;
    cfg.ntc_series_ohm = 10000;
    cfg.ntc_vref_mv = 3300;
    cfg.ntc_open_mv = 3050;
    cfg.ntc_short_mv = 20;
    cfg.ntc_min_x10 = -200;
    cfg.ntc_max_x10 = 1250;
    cfg.water_fault_x10 = 550;
    cfg.water_clear_x10 = 500;
    cfg.manual_test_clamp = false;
    cfg.sensor_absent_ok = true;
    return cfg;
}

static void h_init_at(harness_t *h, uint8_t dev_type, uint32_t now)
{
    const cooler_control_config_t cfg = make_cfg(dev_type);
    memset(h, 0, sizeof(*h));
    h->now = now;
    cooler_control_init(&h->ctl, &cfg, h->now);
}

static void h_init(harness_t *h, uint8_t dev_type)
{
    h_init_at(h, dev_type, 5000);
}

static void h_tick(harness_t *h, uint32_t pulses0, uint32_t pulses1, int32_t ntc_mv)
{
    h->now += h->ctl.cfg.tick_ms;
    cooler_control_input_t in;
    memset(&in, 0, sizeof(in));
    in.now_ms = h->now;
    in.tach_pulses[0] = pulses0;
    in.tach_pulses[1] = pulses1;
    in.ntc_mv = ntc_mv;
    cooler_control_tick(&h->ctl, &in, &h->out);
}

static void h_tick_n(harness_t *h, int count, uint32_t pulses0, uint32_t pulses1, int32_t ntc_mv)
{
    for (int i = 0; i < count; i++) {
        h_tick(h, pulses0, pulses1, ntc_mv);
    }
}

static bool h_send(harness_t *h, uint8_t mode, uint8_t ttl, uint8_t duty0, uint8_t duty1)
{
    cooler_frame_t f;
    memset(&f, 0, sizeof(f));
    f.ver = COOLER_PROTO_VER;
    f.cmd = CMD_SET_OUTPUT;
    f.len = 6;
    f.payload[0] = mode;
    f.payload[1] = ttl;
    f.payload[2] = duty0;
    f.payload[3] = duty1;
    f.payload[4] = DUTY_KEEP;
    f.payload[5] = DUTY_KEEP;
    return cooler_control_on_frame(&h->ctl, &f, h->now);
}

static bool h_ping(harness_t *h)
{
    cooler_frame_t f;
    memset(&f, 0, sizeof(f));
    f.ver = COOLER_PROTO_VER;
    f.cmd = CMD_PING_INFO;
    f.len = 0;
    return cooler_control_on_frame(&h->ctl, &f, h->now);
}

/* ------------------------------------------------------------------------- */
static void test_ntc_conversion(void)
{
    const cooler_control_config_t cfg = make_cfg(DEV_TYPE_WATER);
    int16_t t = 0;

    CHECK(cooler_control_mv_to_temp_x10(&cfg, 1650, &t));
    CHECK_EQ_INT(t, 250); /* 25.0 ℃ */

    CHECK(cooler_control_mv_to_temp_x10(&cfg, 757, &t));
    CHECK_EQ_INT(t, 550); /* 55.0 ℃ */

    CHECK(cooler_control_mv_to_temp_x10(&cfg, 600, &t));
    CHECK(t > 600 && t < 670); /* ≈63 ℃ */

    CHECK(!cooler_control_mv_to_temp_x10(&cfg, 3300, &t)); /* 开路/饱和 */
    CHECK(!cooler_control_mv_to_temp_x10(&cfg, 10, &t));   /* 短路 */
    CHECK(!cooler_control_mv_to_temp_x10(&cfg, -1, &t));   /* 无读数 */
    CHECK(!cooler_control_mv_to_temp_x10(&cfg, 3050, &t)); /* 开路阈值边界 */
    CHECK(!cooler_control_mv_to_temp_x10(&cfg, 20, &t));   /* 短路阈值边界 */

    /* 100 kΩ NTC 配置：R25 必须按 32 位参与计算（曾用 uint16 会截断） */
    cooler_control_config_t cfg100k = make_cfg(DEV_TYPE_WATER);
    cfg100k.ntc_r25_ohm = 100000;
    CHECK(cooler_control_mv_to_temp_x10(&cfg100k, 3000, &t));
    CHECK_EQ_INT(t, 250);
}

/* ------------------------------------------------------------------------- */
static void test_boot_defaults(void)
{
    harness_t h;
    h_init(&h, DEV_TYPE_WATER);
    h_tick(&h, 0, 0, -1);
    CHECK_EQ_INT(h.out.duty_pct[0], 70);
    CHECK_EQ_INT(h.out.duty_pct[1], 55);
    CHECK_EQ_INT(h.out.run_state, RUN_STATE_LOCAL_FALLBACK);
    CHECK_EQ_INT(h.out.fault_bits, 0);
    CHECK_EQ_INT(h.out.temp_x10, TEMP_UNAVAILABLE);
    CHECK_EQ_INT(h.out.rpm[0], RPM_UNAVAILABLE); /* 还没见过脉冲 */

    h_init(&h, DEV_TYPE_BLOWER);
    h_tick(&h, 0, 0, -1);
    CHECK_EQ_INT(h.out.duty_pct[0], 45);
    CHECK_EQ_INT(h.out.duty_pct[1], 45);
    CHECK_EQ_INT(h.out.run_state, RUN_STATE_LOCAL_FALLBACK);
}

/* ------------------------------------------------------------------------- */
static void test_host_auto_pump_clamp(void)
{
    harness_t h;
    h_init(&h, DEV_TYPE_WATER);
    CHECK(h_send(&h, MODE_HOST_AUTO, 10, 30, 60));

    h_tick(&h, 12, 12, -1);
    CHECK_EQ_INT(h.out.duty_pct[0], 45); /* 30% 被钳到 45% */
    CHECK_EQ_INT(h.out.duty_pct[1], 60);
    CHECK_EQ_INT(h.out.run_state, RUN_STATE_HOST_CTRL);
    CHECK_EQ_INT(h.out.fault_bits, 0);
}

/* ------------------------------------------------------------------------- */
static void test_manual_test_clamp_switch(void)
{
    harness_t h;
    h_init(&h, DEV_TYPE_WATER);

    CHECK(h_send(&h, MODE_MANUAL_TEST, 10, 20, 20));
    h_tick(&h, 12, 12, -1);
    CHECK_EQ_INT(h.out.duty_pct[0], 20); /* 默认不钳位 */
    CHECK_EQ_INT(h.out.duty_pct[1], 20);

    h.ctl.cfg.manual_test_clamp = true;
    CHECK(h_send(&h, MODE_MANUAL_TEST, 10, 20, 20));
    h_tick(&h, 12, 12, -1);
    CHECK_EQ_INT(h.out.duty_pct[0], 45);
    CHECK_EQ_INT(h.out.duty_pct[1], 20);
}

/* ------------------------------------------------------------------------- */
static void test_heartbeat_timeout_and_recovery(void)
{
    harness_t h;
    h_init(&h, DEV_TYPE_WATER);
    CHECK(h_send(&h, MODE_HOST_AUTO, 10, 80, 80));

    h_tick_n(&h, 50, 12, 12, -1); /* 5s，仍是 HOST_CTRL */
    CHECK_EQ_INT(h.out.run_state, RUN_STATE_HOST_CTRL);
    CHECK_EQ_INT(h.out.duty_pct[0], 80);

    /* 第 100 拍恰好 10.0s：不满足 now-last < ttl，本拍即超时 */
    h_tick_n(&h, 50, 12, 12, -1);
    CHECK_EQ_INT(h.out.run_state, RUN_STATE_LOCAL_FALLBACK);
    CHECK_EQ_INT(h.out.duty_pct[0], 70);
    CHECK_EQ_INT(h.out.duty_pct[1], 55);
    CHECK((h.out.fault_bits & FAULT_HB_TIMEOUT) != 0);

    /* 主机重新接管，bit2 清除 */
    CHECK(h_send(&h, MODE_HOST_AUTO, 10, 60, 60));
    h_tick(&h, 12, 12, -1);
    CHECK_EQ_INT(h.out.run_state, RUN_STATE_HOST_CTRL);
    CHECK_EQ_INT(h.out.duty_pct[0], 60);
    CHECK_EQ_INT(h.out.fault_bits & FAULT_HB_TIMEOUT, 0);
}

/* ------------------------------------------------------------------------- */
static void test_tll_behavior(void)
{
    harness_t h;
    h_init(&h, DEV_TYPE_WATER);

    CHECK(h_send(&h, MODE_HOST_AUTO, 3, 60, 60));
    h_tick_n(&h, 29, 12, 12, -1);
    CHECK_EQ_INT(h.out.run_state, RUN_STATE_HOST_CTRL);
    h_tick(&h, 12, 12, -1);
    CHECK_EQ_INT(h.out.run_state, RUN_STATE_LOCAL_FALLBACK);
}

/* ------------------------------------------------------------------------- */
static void test_local_fallback_explicit_and_keep(void)
{
    harness_t h;
    h_init(&h, DEV_TYPE_WATER);

    CHECK(h_send(&h, MODE_LOCAL_FALLBACK, 10, 70, 50));
    h_tick(&h, 0, 0, -1);
    CHECK_EQ_INT(h.out.run_state, RUN_STATE_LOCAL_FALLBACK);
    CHECK_EQ_INT(h.out.duty_pct[0], 70);
    CHECK_EQ_INT(h.out.duty_pct[1], 50);

    /* 0xFF = 保持上一次生效值（协议语义），而不是回落到角色默认 */
    CHECK(h_send(&h, MODE_LOCAL_FALLBACK, 10, DUTY_KEEP, DUTY_KEEP));
    h_tick(&h, 0, 0, -1);
    CHECK_EQ_INT(h.out.duty_pct[0], 70);
    CHECK_EQ_INT(h.out.duty_pct[1], 50);

    /* 从没下发过的通道遇到 0xFF 才用角色默认 */
    harness_t fresh;
    h_init(&fresh, DEV_TYPE_WATER);
    CHECK(h_send(&fresh, MODE_LOCAL_FALLBACK, 10, DUTY_KEEP, DUTY_KEEP));
    h_tick(&fresh, 0, 0, -1);
    CHECK_EQ_INT(fresh.out.duty_pct[0], 70);
    CHECK_EQ_INT(fresh.out.duty_pct[1], 55);
}

/* ------------------------------------------------------------------------- */
static void test_stall_timing_from_duty_rise(void)
{
    harness_t h;
    h_init(&h, DEV_TYPE_BLOWER); /* 压风没有水泵钳位，可以真的降到 0% */
    CHECK(h_send(&h, MODE_HOST_AUTO, 60, 60, 60));

    /* 先转起来，确认 Tach 在线 */
    h_tick_n(&h, 20, 12, 12, -1);
    CHECK_EQ_INT(h.out.fault_bits, 0);

    /* 降到 0% 停 10s（心跳继续保活） */
    CHECK(h_send(&h, MODE_HOST_AUTO, 60, 0, 0));
    h_tick_n(&h, 100, 0, 0, -1);
    CHECK_EQ_INT(h.out.fault_bits, 0);

    /* 重新抬到 60%：前 2.9s 不能误报，第 3.0s 才置位 */
    CHECK(h_send(&h, MODE_HOST_AUTO, 60, 60, 60));
    h_tick_n(&h, 29, 0, 0, -1); /* 计时从第 1 拍抬到阈值开始，2.9s 内不报 */
    CHECK_EQ_INT(h.out.fault_bits, 0);

    /* 2.9s 处来一个脉冲：计时必须重置 */
    h_tick(&h, 1, 1, -1);
    h_tick_n(&h, 29, 0, 0, -1);
    CHECK_EQ_INT(h.out.fault_bits, 0);

    h_tick(&h, 0, 0, -1);
    CHECK((h.out.fault_bits & FAULT_CH0_STALL) != 0);
}

/* ------------------------------------------------------------------------- */
static void test_stall_latch_and_unlatch(void)
{
    harness_t h;
    h_init(&h, DEV_TYPE_WATER);
    CHECK(h_send(&h, MODE_HOST_AUTO, 60, 60, 60));

    h_tick_n(&h, 20, 12, 12, -1);
    h_tick_n(&h, 31, 0, 12, -1); /* 只有 CH0 停转 */
    CHECK((h.out.fault_bits & FAULT_CH0_STALL) != 0);
    CHECK_EQ_INT(h.out.run_state, RUN_STATE_FAULT_SAFE);
    CHECK_EQ_INT(h.out.duty_pct[0], 100);
    CHECK_EQ_INT(h.out.duty_pct[1], 100);

    /* 恢复脉冲也不自动解锁：避免 100% <-> 命令值反复抖动 */
    h_tick_n(&h, 60, 12, 12, -1);
    CHECK((h.out.fault_bits & FAULT_CH0_STALL) != 0);
    CHECK_EQ_INT(h.out.run_state, RUN_STATE_FAULT_SAFE);

    /* 主机原样重发同样的占空比：仍然锁存 */
    CHECK(h_send(&h, MODE_HOST_AUTO, 60, 60, 60));
    h_tick(&h, 12, 12, -1);
    CHECK((h.out.fault_bits & FAULT_CH0_STALL) != 0);

    /* 主机改变该通道占空比：解除锁存并回到 HOST_CTRL */
    CHECK(h_send(&h, MODE_HOST_AUTO, 60, 50, 60));
    h_tick(&h, 12, 12, -1);
    CHECK_EQ_INT(h.out.fault_bits & FAULT_CH0_STALL, 0);
    CHECK_EQ_INT(h.out.run_state, RUN_STATE_HOST_CTRL);
    CHECK_EQ_INT(h.out.duty_pct[0], 50);
    CHECK_EQ_INT(h.out.duty_pct[1], 60);
}

/* ------------------------------------------------------------------------- */
static void test_stall_latch_mode_change_only(void)
{
    harness_t h;
    h_init(&h, DEV_TYPE_WATER);

    /* 在 LOCAL_FALLBACK 下堵转并锁存 */
    CHECK(h_send(&h, MODE_LOCAL_FALLBACK, 60, 60, 60));
    h_tick_n(&h, 20, 12, 12, -1);
    h_tick_n(&h, 31, 0, 12, -1);
    CHECK((h.out.fault_bits & FAULT_CH0_STALL) != 0);
    CHECK_EQ_INT(h.out.run_state, RUN_STATE_FAULT_SAFE);

    /* 原样重发 LOCAL_FALLBACK（同模式、同占空比）不能解锁 */
    CHECK(h_send(&h, MODE_LOCAL_FALLBACK, 60, 60, 60));
    h_tick(&h, 12, 12, -1);
    CHECK((h.out.fault_bits & FAULT_CH0_STALL) != 0);
    CHECK_EQ_INT(h.out.run_state, RUN_STATE_FAULT_SAFE);

    /* 切到 HOST_AUTO（真实模式切换）即使占空比相同也应解锁 */
    CHECK(h_send(&h, MODE_HOST_AUTO, 60, 60, 60));
    h_tick(&h, 12, 12, -1);
    CHECK_EQ_INT(h.out.fault_bits & FAULT_CH0_STALL, 0);
    CHECK_EQ_INT(h.out.run_state, RUN_STATE_HOST_CTRL);
}

/* ------------------------------------------------------------------------- */
static void test_ntc_reconnect_uses_fresh_value(void)
{
    harness_t h;
    h_init(&h, DEV_TYPE_WATER);
    CHECK(h_send(&h, MODE_HOST_AUTO, 60, 60, 60));

    h_tick_n(&h, 3, 12, 12, 1650); /* 25℃（3 次确认） */
    CHECK_EQ_INT(h.out.temp_x10, 250);

    h_tick_n(&h, 3, 12, 12, 3300); /* 开路（3 次确认） */
    CHECK_EQ_INT(h.out.temp_x10, TEMP_UNAVAILABLE);
    CHECK((h.out.fault_bits & FAULT_WATER_TEMP) != 0);

    /* 以 60℃ 重连：确认后首拍采用新值，不能跨断线做 IIR */
    h_tick_n(&h, 3, 12, 12, 657);
    CHECK_EQ_INT(h.out.temp_x10, 600);
    CHECK((h.out.fault_bits & FAULT_WATER_TEMP) != 0);
    CHECK_EQ_INT(h.out.run_state, RUN_STATE_FAULT_SAFE);
}

/* ------------------------------------------------------------------------- */
static void test_timers_at_zero(void)
{
    harness_t h;
    h_init_at(&h, DEV_TYPE_WATER, 0);

    cooler_control_input_t in;
    memset(&in, 0, sizeof(in));
    in.now_ms = 0;
    in.ntc_mv = -1;
    cooler_control_output_t out;
    cooler_control_tick(&h.ctl, &in, &out);

    /* now=0 时计时器必须真正起算（旧实现用 0 当“未开始”会吞掉这一拍） */
    CHECK(h.ctl.tach_absent_armed[0]);
    CHECK_EQ_INT(h.ctl.tach_absent_since[0], 0);

    for (uint32_t t = 100; t <= 3000; t += 100) {
        in.now_ms = t;
        cooler_control_tick(&h.ctl, &in, &out);
    }
    CHECK(h.ctl.tach_absent[0]);
    CHECK(h.ctl.tach_absent[1]);
}

/* ------------------------------------------------------------------------- */
static void test_blower_stall_fault_safe(void)
{
    harness_t h;
    h_init(&h, DEV_TYPE_BLOWER);
    CHECK(h_send(&h, MODE_HOST_AUTO, 60, 60, 60));

    h_tick_n(&h, 20, 12, 12, -1);
    h_tick_n(&h, 31, 0, 0, -1);
    CHECK((h.out.fault_bits & FAULT_CH0_STALL) != 0);
    CHECK_EQ_INT(h.out.run_state, RUN_STATE_FAULT_SAFE);
    CHECK_EQ_INT(h.out.duty_pct[0], 100);
    CHECK_EQ_INT(h.out.duty_pct[1], 100);
}

/* ------------------------------------------------------------------------- */
static void test_channel_isolation(void)
{
    harness_t h;
    h_init(&h, DEV_TYPE_WATER);
    CHECK(h_send(&h, MODE_HOST_AUTO, 60, 60, 60));

    /* 先都转起来，再让 CH1 单独停 -> 只置 bit1 */
    h_tick_n(&h, 20, 12, 12, -1);
    CHECK_EQ_INT(h.out.fault_bits, 0);
    h_tick_n(&h, 20, 12, 0, -1);
    CHECK_EQ_INT(h.out.fault_bits & FAULT_CH0_STALL, 0);
    h_tick_n(&h, 20, 12, 0, -1);
    CHECK((h.out.fault_bits & FAULT_CH1_STALL) != 0);
    CHECK_EQ_INT(h.out.fault_bits & FAULT_CH0_STALL, 0);
}

/* ------------------------------------------------------------------------- */
static void test_tach_absent_no_fault_and_sentinel(void)
{
    harness_t h;
    h_init(&h, DEV_TYPE_WATER);
    CHECK(h_send(&h, MODE_HOST_AUTO, 10, 60, 60));

    /* 没见过脉冲时，即使未到“未接”判定窗口，也必须报 0xFFFF 而不是 0 */
    h_tick(&h, 0, 0, -1);
    CHECK_EQ_INT(h.out.rpm[0], RPM_UNAVAILABLE);

    h_tick_n(&h, 34, 0, 0, -1); /* 3.5s 无脉冲 */
    CHECK_EQ_INT(h.out.rpm[0], RPM_UNAVAILABLE);
    CHECK_EQ_INT(h.out.rpm[1], RPM_UNAVAILABLE);
    CHECK_EQ_INT(h.out.fault_bits, 0);
    CHECK_EQ_INT(h.out.run_state, RUN_STATE_HOST_CTRL);
}

/* ------------------------------------------------------------------------- */
static void test_strict_tach_absent_is_fault(void)
{
    harness_t h;
    h_init(&h, DEV_TYPE_WATER);
    h.ctl.cfg.sensor_absent_ok = false;
    h.ctl.cfg.ntc_enabled = false; /* 只考察 Tach 严格模式 */
    CHECK(h_send(&h, MODE_HOST_AUTO, 60, 60, 60));

    h_tick_n(&h, 35, 0, 0, -1);
    CHECK((h.out.fault_bits & FAULT_CH0_STALL) != 0);
    CHECK((h.out.fault_bits & FAULT_CH1_STALL) != 0);
    CHECK_EQ_INT(h.out.run_state, RUN_STATE_FAULT_SAFE);

    /* 接上脉冲后自动恢复 */
    h_tick_n(&h, 2, 12, 12, -1);
    CHECK_EQ_INT(h.out.fault_bits & FAULT_CH0_STALL, 0);
    CHECK_EQ_INT(h.out.run_state, RUN_STATE_HOST_CTRL);
}

/* ------------------------------------------------------------------------- */
static void test_tach_disabled_mask(void)
{
    harness_t h;
    h_init(&h, DEV_TYPE_WATER);
    h.ctl.cfg.tach_enabled_mask = 0;
    CHECK(h_send(&h, MODE_HOST_AUTO, 10, 60, 60));

    h_tick_n(&h, 40, 0, 0, -1);
    CHECK_EQ_INT(h.out.rpm[0], RPM_UNAVAILABLE);
    CHECK_EQ_INT(h.out.rpm[1], RPM_UNAVAILABLE);
    CHECK_EQ_INT(h.out.fault_bits, 0);
}

/* ------------------------------------------------------------------------- */
static void test_ntc_noise_does_not_latch(void)
{
    harness_t h;
    h_init(&h, DEV_TYPE_WATER);
    CHECK(h_send(&h, MODE_HOST_AUTO, 60, 60, 60));

    /* 有效/无效交替：任何一次“有效”都不应确认 NTC 接入 */
    for (int i = 0; i < 40; i++) {
        h_tick(&h, 12, 12, (i % 2 == 0) ? 1650 : 3300);
    }
    CHECK(!h.ctl.ntc_seen);
    CHECK_EQ_INT(h.out.temp_x10, TEMP_UNAVAILABLE);
    CHECK_EQ_INT(h.out.fault_bits & FAULT_WATER_TEMP, 0);
    CHECK_EQ_INT(h.out.run_state, RUN_STATE_HOST_CTRL);
}

/* ------------------------------------------------------------------------- */
static void test_ntc_open_after_seen_is_fault(void)
{
    harness_t h;
    h_init(&h, DEV_TYPE_WATER);
    CHECK(h_send(&h, MODE_HOST_AUTO, 60, 60, 60));

    h_tick_n(&h, 3, 12, 12, 1650); /* 连续 3 次有效才确认 25℃ */
    CHECK_EQ_INT(h.out.temp_x10, 250);
    CHECK_EQ_INT(h.out.fault_bits & FAULT_WATER_TEMP, 0);

    h_tick_n(&h, 3, 12, 12, 3300); /* 开路，连续 3 次无效才确认 */
    CHECK_EQ_INT(h.out.temp_x10, TEMP_UNAVAILABLE);
    CHECK((h.out.fault_bits & FAULT_WATER_TEMP) != 0);
    CHECK_EQ_INT(h.out.run_state, RUN_STATE_FAULT_SAFE);
    CHECK_EQ_INT(h.out.duty_pct[0], 100);
}

/* ------------------------------------------------------------------------- */
static void test_ntc_absent_before_seen_is_tolerated(void)
{
    harness_t h;
    h_init(&h, DEV_TYPE_WATER);

    h_tick_n(&h, 10, 12, 12, 3300); /* 开机就是开路 = 未接 */
    CHECK_EQ_INT(h.out.temp_x10, TEMP_UNAVAILABLE);
    CHECK_EQ_INT(h.out.fault_bits & FAULT_WATER_TEMP, 0);
    CHECK_EQ_INT(h.out.run_state, RUN_STATE_LOCAL_FALLBACK);
}

/* ------------------------------------------------------------------------- */
static void test_sensor_strict_mode_ntc(void)
{
    harness_t h;
    h_init(&h, DEV_TYPE_WATER);
    h.ctl.cfg.sensor_absent_ok = false;

    h_tick(&h, 12, 12, 3300);
    CHECK((h.out.fault_bits & FAULT_WATER_TEMP) != 0);
    CHECK_EQ_INT(h.out.run_state, RUN_STATE_FAULT_SAFE);
}

/* ------------------------------------------------------------------------- */
static void test_over_temp_boundaries(void)
{
    harness_t h;
    h_init(&h, DEV_TYPE_WATER);
    CHECK(h_send(&h, MODE_HOST_AUTO, 60, 60, 60));

    /* 55.0℃ 不置位（需求是 >55℃） */
    h_tick_n(&h, 10, 12, 12, 757);
    CHECK_EQ_INT(h.out.temp_x10, 550);
    CHECK_EQ_INT(h.out.fault_bits & FAULT_WATER_TEMP, 0);

    /* 55.1℃ 经 IIR 收敛后置位 */
    h_tick_n(&h, 5, 12, 12, 756);
    CHECK_EQ_INT(h.out.fault_bits & FAULT_WATER_TEMP, FAULT_WATER_TEMP);
    CHECK_EQ_INT(h.out.run_state, RUN_STATE_FAULT_SAFE);

    /* 50.0℃ 恰好在迟滞带边界：不满足 <50，保持故障 */
    h_tick_n(&h, 30, 12, 12, 871);
    CHECK_EQ_INT(h.out.temp_x10, 500);
    CHECK_EQ_INT(h.out.fault_bits & FAULT_WATER_TEMP, FAULT_WATER_TEMP);

    /* 49.9℃：收敛到 499 后清除 */
    h_tick_n(&h, 30, 12, 12, 874);
    CHECK_EQ_INT(h.out.temp_x10, 499);
    CHECK_EQ_INT(h.out.fault_bits & FAULT_WATER_TEMP, 0);
    CHECK_EQ_INT(h.out.run_state, RUN_STATE_HOST_CTRL);
}

/* ------------------------------------------------------------------------- */
static void test_local_ntc_loop_slew(void)
{
    harness_t h;
    h_init(&h, DEV_TYPE_WATER);

    /* 30℃ -> 目标 40%，从 55% 以 5%/s 下调（前 3 拍用于确认 NTC） */
    h_tick_n(&h, 10, 0, 0, 1470);
    CHECK(h.out.duty_pct[1] >= 50 && h.out.duty_pct[1] <= 52);
    h_tick_n(&h, 40, 0, 0, 1470);
    CHECK_EQ_INT(h.out.duty_pct[1], 40);

    /* 40℃ -> 目标 75%，以 10%/s 上调 */
    h_tick_n(&h, 10, 0, 0, 1143);
    CHECK(h.out.duty_pct[1] >= 45 && h.out.duty_pct[1] < 75);
    h_tick_n(&h, 30, 0, 0, 1143);
    CHECK_EQ_INT(h.out.duty_pct[1], 75);
}

/* ------------------------------------------------------------------------- */
static void test_rpm_conversion(void)
{
    harness_t h;
    h_init(&h, DEV_TYPE_WATER);
    CHECK(h_send(&h, MODE_HOST_AUTO, 60, 60, 60));

    /* 每 100ms 12 个脉冲 = 120Hz = 3600 RPM（2 脉冲/转） */
    h_tick_n(&h, 10, 12, 12, -1);
    CHECK_EQ_INT(h.out.rpm[0], 3600);
    CHECK_EQ_INT(h.out.rpm[1], 3600);
    CHECK_EQ_INT(h.out.rpm[2], RPM_UNAVAILABLE);
    CHECK_EQ_INT(h.out.rpm[3], RPM_UNAVAILABLE);
}

/* ------------------------------------------------------------------------- */
static void test_telemetry_period_and_reply(void)
{
    harness_t h;
    h_init(&h, DEV_TYPE_WATER);

    h_tick(&h, 0, 0, -1);
    CHECK(h.out.telemetry_due); /* 上电首拍立即上报一次 */

    h_tick(&h, 0, 0, -1);
    CHECK(!h.out.telemetry_due);

    CHECK(h_ping(&h));
    h_tick(&h, 0, 0, -1);
    CHECK(h.out.telemetry_due); /* PING 后立即回 */

    h_tick_n(&h, 10, 0, 0, -1);
    CHECK(h.out.telemetry_due); /* 1Hz 定时 */
}

/* ------------------------------------------------------------------------- */
static void test_ttl_parsing_and_clamp(void)
{
    harness_t h;
    h_init(&h, DEV_TYPE_WATER);

    CHECK(h_send(&h, MODE_HOST_AUTO, 0, 60, 60));
    CHECK_EQ_INT(h.ctl.ttl_ms, 10000);

    CHECK(h_send(&h, MODE_HOST_AUTO, 200, 60, 60));
    CHECK_EQ_INT(h.ctl.ttl_ms, 60000);

    CHECK(h_send(&h, MODE_HOST_AUTO, 3, 60, 60));
    CHECK_EQ_INT(h.ctl.ttl_ms, 3000);
}

/* ------------------------------------------------------------------------- */
static void test_ping_only_never_takes_over(void)
{
    harness_t h;
    h_init(&h, DEV_TYPE_WATER);
    CHECK(h_ping(&h));
    h_tick_n(&h, 120, 0, 0, -1); /* 12s，仅 PING 没有 SET_OUTPUT */

    CHECK_EQ_INT(h.out.run_state, RUN_STATE_LOCAL_FALLBACK);
    CHECK_EQ_INT(h.out.duty_pct[0], 70);
    CHECK_EQ_INT(h.out.fault_bits & FAULT_HB_TIMEOUT, 0); /* 从未接管，不算心跳超时 */
    CHECK(h.out.host_alive);

    /* 再次 PING 也不会“复活”成 HOST_CTRL */
    CHECK(h_ping(&h));
    h_tick(&h, 0, 0, -1);
    CHECK_EQ_INT(h.out.run_state, RUN_STATE_LOCAL_FALLBACK);
}

/* ------------------------------------------------------------------------- */
static void test_duty_keep_and_bad_frames(void)
{
    harness_t h;
    h_init(&h, DEV_TYPE_WATER);
    CHECK(h_send(&h, MODE_HOST_AUTO, 10, 60, 60));
    const uint32_t set_ms = h.ctl.last_set_ms;
    h_tick(&h, 12, 12, -1);
    CHECK_EQ_INT(h.out.duty_pct[0], 60);

    /* 0xFF 保持 */
    CHECK(h_send(&h, MODE_HOST_AUTO, 10, DUTY_KEEP, DUTY_KEEP));
    h_tick(&h, 12, 12, -1);
    CHECK_EQ_INT(h.out.duty_pct[0], 60);
    CHECK_EQ_INT(h.out.duty_pct[1], 60);

    /* 未知命令 / 错误版本 / 错误 LEN 都不刷新心跳 */
    const uint32_t before = h.ctl.last_set_ms;
    cooler_frame_t f;
    memset(&f, 0, sizeof(f));
    f.ver = COOLER_PROTO_VER;
    f.cmd = 0x55;
    f.len = 0;
    CHECK(!cooler_control_on_frame(&h.ctl, &f, h.now));

    f.cmd = CMD_PING_INFO;
    f.ver = 0x00;
    CHECK(!cooler_control_on_frame(&h.ctl, &f, h.now));

    f.ver = COOLER_PROTO_VER;
    f.cmd = CMD_PING_INFO;
    f.len = 1;
    CHECK(!cooler_control_on_frame(&h.ctl, &f, h.now));

    f.cmd = CMD_SET_OUTPUT;
    f.len = 5;
    CHECK(!cooler_control_on_frame(&h.ctl, &f, h.now));
    CHECK_EQ_INT(h.ctl.last_set_ms, before);
    CHECK(set_ms <= before);
}

/* ------------------------------------------------------------------------- */
static void test_host_alive_window(void)
{
    harness_t h;
    h_init(&h, DEV_TYPE_WATER);
    CHECK(h_send(&h, MODE_HOST_AUTO, 10, 60, 60));
    h_tick(&h, 12, 12, -1);
    CHECK(h.out.host_alive);

    /* 11s 后心跳超时，但 30s 活跃窗口内仍认为主机在线 */
    h_tick_n(&h, 120, 12, 12, -1);
    CHECK(h.out.host_alive);

    h_tick_n(&h, 200, 12, 12, -1);
    CHECK(!h.out.host_alive);
}

/* ------------------------------------------------------------------------- */
static void test_pack_telemetry(void)
{
    harness_t h;
    h_init(&h, DEV_TYPE_WATER);
    CHECK(h_send(&h, MODE_HOST_AUTO, 60, 60, 60));
    h_tick_n(&h, 10, 12, 12, 1650);

    rsp_telemetry_t tel;
    cooler_control_pack_telemetry(&h.ctl, &h.out, &tel);
    CHECK_EQ_INT(tel.dev_type, DEV_TYPE_WATER);
    CHECK_EQ_INT(tel.dev_id, 0x3A);
    CHECK_EQ_INT(tel.run_state, RUN_STATE_HOST_CTRL);
    CHECK_EQ_INT(tel.duty[0], 60);
    CHECK_EQ_INT(tel.duty[1], 60);
    CHECK_EQ_INT(tel.duty[2], 0);
    CHECK_EQ_INT(tel.rpm[0], 3600);
    CHECK_EQ_INT(tel.rpm[2], RPM_UNAVAILABLE);
    CHECK_EQ_INT(tel.temp_x10, 250);

    uint8_t payload[COOLER_TELEMETRY_LEN];
    cooler_telemetry_encode(&tel, payload);
    rsp_telemetry_t back;
    CHECK(cooler_telemetry_decode(payload, sizeof(payload), &back));
    CHECK_EQ_INT(back.temp_x10, 250);
    CHECK_EQ_INT(back.duty[1], 60);

    /* 故障态打包 */
    CHECK(h_send(&h, MODE_HOST_AUTO, 60, 60, 60));
    h_tick_n(&h, 31, 0, 0, 1650);
    cooler_control_pack_telemetry(&h.ctl, &h.out, &tel);
    CHECK_EQ_INT(tel.run_state, RUN_STATE_FAULT_SAFE);
    CHECK((tel.fault_bits & FAULT_CH0_STALL) != 0);
    CHECK_EQ_INT(tel.rpm[0], 0); /* 已见过脉冲但已停转 */
}

/* ------------------------------------------------------------------------- */
static void test_now_zero_start(void)
{
    harness_t h;
    h_init_at(&h, DEV_TYPE_BLOWER, 0);
    h_send(&h, MODE_HOST_AUTO, 60, 60, 60);
    h_tick_n(&h, 20, 12, 12, -1); /* 让 Tach 见过脉冲 */
    CHECK_EQ_INT(h.out.fault_bits, 0);

    /* 0% 停 10s 再抬到 60%，计时不能被 now=0 哨兵吞掉 */
    h_send(&h, MODE_HOST_AUTO, 60, 0, 0);
    h_tick_n(&h, 100, 0, 0, -1);
    h_send(&h, MODE_HOST_AUTO, 60, 60, 60);
    h_tick_n(&h, 30, 0, 0, -1);
    CHECK_EQ_INT(h.out.fault_bits, 0);
    h_tick(&h, 0, 0, -1);
    CHECK((h.out.fault_bits & FAULT_CH0_STALL) != 0);
}

/* ------------------------------------------------------------------------- */
int main(void)
{
    test_ntc_conversion();
    test_boot_defaults();
    test_host_auto_pump_clamp();
    test_manual_test_clamp_switch();
    test_heartbeat_timeout_and_recovery();
    test_tll_behavior();
    test_local_fallback_explicit_and_keep();
    test_stall_timing_from_duty_rise();
    test_stall_latch_and_unlatch();
    test_stall_latch_mode_change_only();
    test_ntc_reconnect_uses_fresh_value();
    test_timers_at_zero();
    test_blower_stall_fault_safe();
    test_channel_isolation();
    test_tach_absent_no_fault_and_sentinel();
    test_strict_tach_absent_is_fault();
    test_tach_disabled_mask();
    test_ntc_noise_does_not_latch();
    test_ntc_open_after_seen_is_fault();
    test_ntc_absent_before_seen_is_tolerated();
    test_sensor_strict_mode_ntc();
    test_over_temp_boundaries();
    test_local_ntc_loop_slew();
    test_rpm_conversion();
    test_telemetry_period_and_reply();
    test_ttl_parsing_and_clamp();
    test_ping_only_never_takes_over();
    test_duty_keep_and_bad_frames();
    test_host_alive_window();
    test_pack_telemetry();
    test_now_zero_start();

    printf("cooler_control host tests: %u checks, %u failed\n", g_checks, g_failed);
    return (g_failed == 0u) ? 0 : 1;
}
