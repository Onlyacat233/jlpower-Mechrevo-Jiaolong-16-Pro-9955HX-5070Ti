/*
 * cooler_control —— 角色无关的控制策略与安全状态机（纯 C，不依赖 ESP-IDF）
 *
 * 输入由外部注入（时间、脉冲数、NTC 毫伏），输出为占空比 / 运行状态 / 故障字 /
 * 遥测数据。这样可以离开硬件、用模拟时间轴把安全底线完整测一遍。
 *
 * 状态优先级：FAULT_SAFE > HOST_CTRL > LOCAL_FALLBACK
 *
 * 关键安全语义：
 *  - 心跳只由 SET_OUTPUT 决定（PING 只刷新“主机在线”窗口，不会恢复控制权）；
 *  - 水泵在 HOST_AUTO / LOCAL_FALLBACK 下硬钳位 >= pump_min_duty；
 *  - 堵转 = 占空比 >= stall_duty_pct 且连续 stall_timeout_ms 无脉冲（计时从占空比抬到阈值时开始）；
 *  - 堵转后锁存 100% 输出，直到主机改变该通道占空比或切换模式（避免 100%<->命令值反复抖动）；
 *  - NTC 开路/短路/越界或水温超过阈值 -> FAULT_SAFE。
 */
#pragma once

#include <stdbool.h>
#include <stdint.h>

#include "cooler_proto.h"

#define COOLER_CONTROL_CHANNELS 2

typedef struct {
    /* 身份 */
    uint8_t dev_type; /* DEV_TYPE_BLOWER / DEV_TYPE_WATER */
    uint8_t dev_id;

    /* 时序 */
    uint16_t tick_ms;             /* 控制周期 */
    uint16_t telemetry_period_ms; /* 遥测周期 */
    uint16_t heartbeat_ttl_ms;    /* SET_OUTPUT.ttl_sec = 0 时使用 */
    uint32_t host_alive_ms;       /* 遥测发送窗口（最近收到任意帧） */

    /* 安全兜底 */
    uint8_t pump_min_duty;      /* WATER: HOST_AUTO/LOCAL_FALLBACK 硬钳位 */
    uint8_t pump_fallback_duty; /* 心跳超时 / 上电 */
    uint8_t rad_no_ntc_duty;    /* 冷排扇无 NTC 时的兜底 */
    uint8_t blower_fallback_duty;
    uint8_t rad_loop_min_duty; /* 本地 NTC 闭环下限 */

    /* Tach / 堵转 */
    uint8_t ppr;            /* 每转脉冲数 */
    uint8_t stall_duty_pct; /* 触发堵转判定的最低占空比 */
    uint16_t stall_timeout_ms;
    uint16_t tach_absent_ms;   /* 判定「未接测速」的持续时间 */
    uint8_t tach_absent_duty;  /* 判定「未接测速」的最低占空比 */
    uint8_t tach_enabled_mask; /* bit0/bit1 */

    /* NTC */
    bool ntc_enabled;
    uint16_t ntc_beta;
    uint32_t ntc_r25_ohm;
    uint32_t ntc_series_ohm;
    uint16_t ntc_vref_mv;
    uint16_t ntc_open_mv;
    uint16_t ntc_short_mv;
    int16_t ntc_min_x10;
    int16_t ntc_max_x10;
    int16_t water_fault_x10;
    int16_t water_clear_x10;

    /* 策略开关 */
    bool manual_test_clamp; /* MANUAL_TEST 也强制水泵最低占空比 */
    bool sensor_absent_ok;  /* 未接自动识别（开机从未见有效值 → 不报警） */
} cooler_control_config_t;

typedef struct {
    uint32_t now_ms;
    uint32_t tach_pulses[COOLER_CONTROL_CHANNELS]; /* 自上次 tick 的脉冲数 */
    int32_t ntc_mv;                                /* < 0 = 未启用/读取失败 */
} cooler_control_input_t;

typedef struct {
    uint8_t duty_pct[COOLER_CONTROL_CHANNELS];
    uint8_t run_state;
    uint8_t fault_bits;
    uint16_t rpm[4];
    int16_t temp_x10;
    bool telemetry_due; /* 1 Hz 到期，或刚收到需要立刻回复的帧 */
    bool host_alive;    /* 最近仍在 host_alive_ms 窗口内收到过帧 */
} cooler_control_output_t;

typedef struct {
    cooler_control_config_t cfg;

    uint8_t run_state;
    uint8_t fault_bits;

    /* 主机链路：PING 只刷新 last_rx/host_alive；模式只看 last_set_ms */
    bool host_seen;
    bool host_has_set;
    uint32_t last_rx_ms;
    uint32_t last_set_ms;
    uint32_t ttl_ms;
    uint8_t host_mode;
    uint8_t host_duty[COOLER_CONTROL_CHANNELS];
    bool host_duty_set[COOLER_CONTROL_CHANNELS];
    bool hb_timeout_latched;
    bool reply_pending;

    /* Tach */
    bool tach_seen[COOLER_CONTROL_CHANNELS];
    bool tach_absent[COOLER_CONTROL_CHANNELS];
    bool tach_absent_armed[COOLER_CONTROL_CHANNELS];
    uint32_t tach_absent_since[COOLER_CONTROL_CHANNELS];
    bool tach_fault[COOLER_CONTROL_CHANNELS]; /* 严格模式下“使能但未接” */

    /* 堵转 */
    bool stall_armed[COOLER_CONTROL_CHANNELS];
    uint32_t stall_since[COOLER_CONTROL_CHANNELS];
    bool stall_active[COOLER_CONTROL_CHANNELS];
    bool stall_latched[COOLER_CONTROL_CHANNELS];
    uint8_t stall_cmd[COOLER_CONTROL_CHANNELS]; /* 触发锁存时的命令占空比 */

    uint32_t pulses_acc[COOLER_CONTROL_CHANNELS];
    uint32_t rpm_window_start_ms;
    uint16_t rpm[COOLER_CONTROL_CHANNELS];

    /* NTC */
    bool ntc_seen;
    bool ntc_invalid;
    uint8_t ntc_valid_run;   /* 连续有效采样数 */
    uint8_t ntc_invalid_run; /* 连续无效采样数 */
    bool temp_valid;
    float temp_filtered; /* 一阶 IIR，单位 0.1℃ */
    int16_t temp_x10;
    bool temp_fault;

    /* 本地闭环 */
    uint8_t local_rad_duty;
    uint32_t slew_acc;

    uint8_t duty[COOLER_CONTROL_CHANNELS];
    uint32_t last_telemetry_ms;
} cooler_control_t;

void cooler_control_init(cooler_control_t *ctl, const cooler_control_config_t *cfg, uint32_t now_ms);

/* 处理一帧；返回 true 表示该帧需要立即回 TELEMETRY（内部已置 reply_pending，返回值仅诊断用）。 */
bool cooler_control_on_frame(cooler_control_t *ctl, const cooler_frame_t *frame, uint32_t now_ms);

/* 推进一个控制周期，输出当前生效占空比/状态/遥测数据。 */
void cooler_control_tick(cooler_control_t *ctl, const cooler_control_input_t *in,
                         cooler_control_output_t *out);

/* 把当前输出打包成 TELEMETRY 结构（duty[2..3] 与 rpm[2..3] 固定为 0 / 0xFFFF）。 */
void cooler_control_pack_telemetry(const cooler_control_t *ctl,
                                   const cooler_control_output_t *out, rsp_telemetry_t *tel);

/* NTC 分压电压 -> 温度（0.1℃）；开路/短路/越界返回 false。 */
bool cooler_control_mv_to_temp_x10(const cooler_control_config_t *cfg, int32_t mv,
                                   int16_t *temp_x10);
