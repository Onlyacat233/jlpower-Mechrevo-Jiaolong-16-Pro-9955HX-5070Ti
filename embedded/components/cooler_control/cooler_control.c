#include "cooler_control.h"

#include <math.h>
#include <string.h>

#define DUTY_MAX 100u
#define TTL_MAX_MS 60000u
#define RPM_WINDOW_MS 1000u
#define NTC_VALID_CONFIRM 3u
#define NTC_INVALID_CONFIRM 3u

static uint8_t clamp_duty(int value)
{
    if (value < 0) {
        return 0;
    }
    if (value > (int)DUTY_MAX) {
        return (uint8_t)DUTY_MAX;
    }
    return (uint8_t)value;
}

static bool is_water(const cooler_control_t *ctl)
{
    return ctl->cfg.dev_type == DEV_TYPE_WATER;
}

/* ------------------------------------------------------------------------- */
/* NTC 换算                                                                   */
/* ------------------------------------------------------------------------- */
bool cooler_control_mv_to_temp_x10(const cooler_control_config_t *cfg, int32_t mv,
                                   int16_t *temp_x10)
{
    if (cfg == NULL || temp_x10 == NULL) {
        return false;
    }
    if (cfg->ntc_vref_mv == 0 || cfg->ntc_r25_ohm == 0 || cfg->ntc_beta == 0) {
        return false;
    }
    if (mv < 0 || mv <= (int32_t)cfg->ntc_short_mv || mv >= (int32_t)cfg->ntc_open_mv) {
        return false;
    }

    const float vref = (float)cfg->ntc_vref_mv;
    const float v = (float)mv;
    if (v >= vref) {
        return false;
    }

    /* 3.3V -> Rseries -> ADC -> NTC -> GND，NTC 分压：v = vref * Rntc / (Rs + Rntc) */
    const float r_ntc = (float)cfg->ntc_series_ohm * v / (vref - v);
    if (r_ntc <= 0.0f) {
        return false;
    }

    const float t0_k = 298.15f; /* 25℃ */
    const float inv_t = 1.0f / t0_k + logf(r_ntc / (float)cfg->ntc_r25_ohm) / (float)cfg->ntc_beta;
    if (inv_t <= 0.0f) {
        return false;
    }

    const float celsius = 1.0f / inv_t - 273.15f;
    const long x10 = lroundf(celsius * 10.0f);
    if (x10 < cfg->ntc_min_x10 || x10 > cfg->ntc_max_x10) {
        return false;
    }

    *temp_x10 = (int16_t)x10;
    return true;
}

/* ------------------------------------------------------------------------- */
/* 本地 NTC 闭环（仅心跳超时/上电时使用）                                      */
/* ------------------------------------------------------------------------- */
static uint8_t rad_curve_x10(int16_t t_x10)
{
    static const int16_t pts_t[] = {250, 300, 350, 400, 450, 500};
    static const uint8_t pts_d[] = {30, 40, 55, 75, 95, 100};
    const size_t n = sizeof(pts_t) / sizeof(pts_t[0]);

    if (t_x10 <= pts_t[0]) {
        return pts_d[0];
    }
    for (size_t i = 0; i + 1 < n; i++) {
        if (t_x10 <= pts_t[i + 1]) {
            const int32_t span = (int32_t)pts_t[i + 1] - pts_t[i];
            const int32_t num = ((int32_t)t_x10 - pts_t[i]) * ((int32_t)pts_d[i + 1] - pts_d[i]);
            return clamp_duty((int)pts_d[i] + (int)(num / span));
        }
    }
    return pts_d[n - 1];
}

static void local_loop_update(cooler_control_t *ctl)
{
    uint8_t target;
    if (ctl->cfg.ntc_enabled && ctl->temp_x10 != TEMP_UNAVAILABLE) {
        target = rad_curve_x10(ctl->temp_x10);
        if (target < ctl->cfg.rad_loop_min_duty) {
            target = ctl->cfg.rad_loop_min_duty;
        }
    } else {
        target = ctl->cfg.rad_no_ntc_duty;
    }

    uint8_t current = ctl->local_rad_duty;
    if (target == current) {
        ctl->slew_acc = 0;
        return;
    }

    /* 上调 10%/s，下调 5%/s，按 tick 累积避免小周期丢步 */
    const uint32_t rate = (target > current) ? 10u : 5u;
    ctl->slew_acc += rate * (uint32_t)ctl->cfg.tick_ms;
    uint32_t step = ctl->slew_acc / 1000u;
    ctl->slew_acc %= 1000u;
    if (step == 0) {
        return;
    }
    if (step > DUTY_MAX) {
        step = DUTY_MAX;
    }

    int next = current;
    if (target > current) {
        next = current + (int)step;
        if (next > target) {
            next = target;
        }
    } else {
        next = current - (int)step;
        if (next < target) {
            next = target;
        }
    }
    ctl->local_rad_duty = clamp_duty(next);
}

/* ------------------------------------------------------------------------- */
/* 传感器：Tach 脉冲 -> RPM / 未接判定 / 堵转                                 */
/* ------------------------------------------------------------------------- */
static void tach_accumulate(cooler_control_t *ctl, const cooler_control_input_t *in, uint32_t now_ms)
{
    for (uint8_t ch = 0; ch < COOLER_CONTROL_CHANNELS; ch++) {
        if ((ctl->cfg.tach_enabled_mask & (1u << ch)) == 0) {
            continue;
        }
        const uint32_t pulses = in->tach_pulses[ch];
        if (pulses > 0) {
            ctl->tach_seen[ch] = true;
        }
        ctl->pulses_acc[ch] += pulses;
    }

    const uint32_t elapsed = now_ms - ctl->rpm_window_start_ms;
    if (elapsed >= RPM_WINDOW_MS) {
        for (uint8_t ch = 0; ch < COOLER_CONTROL_CHANNELS; ch++) {
            if ((ctl->cfg.tach_enabled_mask & (1u << ch)) == 0 || !ctl->tach_seen[ch]) {
                ctl->rpm[ch] = RPM_UNAVAILABLE;
                ctl->pulses_acc[ch] = 0;
                continue;
            }
            const uint32_t pulses = ctl->pulses_acc[ch];
            ctl->pulses_acc[ch] = 0;
            const uint32_t denom = (uint32_t)ctl->cfg.ppr * elapsed;
            const uint32_t rpm = (denom == 0) ? 0 : (uint32_t)((uint64_t)pulses * 60000ULL / denom);
            ctl->rpm[ch] = (rpm > 0xFFFFu) ? 0xFFFFu : (uint16_t)rpm;
        }
        ctl->rpm_window_start_ms = now_ms;
    }
}

static void tach_evaluate(cooler_control_t *ctl, uint32_t now_ms, const uint8_t duty[],
                          const uint32_t pulses[])
{
    for (uint8_t ch = 0; ch < COOLER_CONTROL_CHANNELS; ch++) {
        if ((ctl->cfg.tach_enabled_mask & (1u << ch)) == 0) {
            ctl->tach_absent[ch] = true;
            ctl->tach_fault[ch] = false;
            ctl->stall_armed[ch] = false;
            ctl->stall_active[ch] = false;
            ctl->rpm[ch] = RPM_UNAVAILABLE;
            continue;
        }

        const bool pulses_now = pulses[ch] > 0;
        if (pulses_now) {
            ctl->tach_seen[ch] = true;
        }

        /* 未接识别：只在“从未见过脉冲 + 占空比足够”时计时 */
        if (ctl->tach_seen[ch]) {
            ctl->tach_absent[ch] = false;
            ctl->tach_absent_armed[ch] = false;
        } else if (duty[ch] >= ctl->cfg.tach_absent_duty) {
            if (!ctl->tach_absent_armed[ch]) {
                ctl->tach_absent_armed[ch] = true;
                ctl->tach_absent_since[ch] = now_ms;
            } else if ((now_ms - ctl->tach_absent_since[ch]) >= ctl->cfg.tach_absent_ms) {
                ctl->tach_absent[ch] = true;
            }
        } else {
            ctl->tach_absent_armed[ch] = false;
        }

        if (!ctl->tach_seen[ch]) {
            ctl->rpm[ch] = RPM_UNAVAILABLE;
        }

        /* 严格模式：使能了但从未接上 = 故障 */
        ctl->tach_fault[ch] = ctl->tach_absent[ch] && !ctl->cfg.sensor_absent_ok;

        /* 堵转：占空比 >= 阈值后连续 stall_timeout_ms 没有脉冲 */
        if (!ctl->tach_seen[ch]) {
            ctl->stall_armed[ch] = false;
            ctl->stall_active[ch] = false;
            continue;
        }
        if (ctl->stall_latched[ch]) {
            ctl->stall_active[ch] = true;
            continue;
        }
        if (duty[ch] < ctl->cfg.stall_duty_pct) {
            ctl->stall_armed[ch] = false;
            continue;
        }

        if (!ctl->stall_armed[ch]) {
            ctl->stall_armed[ch] = true;
            ctl->stall_since[ch] = now_ms;
        }
        if (pulses_now) {
            ctl->stall_since[ch] = now_ms;
        }
        if ((now_ms - ctl->stall_since[ch]) >= ctl->cfg.stall_timeout_ms) {
            ctl->stall_active[ch] = true;
            ctl->stall_latched[ch] = true;
            ctl->stall_cmd[ch] = duty[ch];
        }
    }
}

static void ntc_update(cooler_control_t *ctl, int32_t mv)
{
    if (!ctl->cfg.ntc_enabled) {
        ctl->temp_x10 = TEMP_UNAVAILABLE;
        ctl->ntc_invalid = false;
        ctl->temp_fault = false;
        return;
    }

    int16_t temp = 0;
    if (cooler_control_mv_to_temp_x10(&ctl->cfg, mv, &temp)) {
        ctl->ntc_invalid_run = 0;
        if (ctl->ntc_valid_run < UINT8_MAX) {
            ctl->ntc_valid_run++;
        }

        if (!ctl->temp_valid) {
            ctl->temp_filtered = (float)temp;
            ctl->temp_valid = true;
        } else {
            /* 一阶 IIR（α = 0.25），浮点避免整数截断造成的黏滞 */
            ctl->temp_filtered += 0.25f * ((float)temp - ctl->temp_filtered);
        }

        /* 连续 3 次有效才认为“真的接了 NTC”，避免浮空脚噪声被当成传感器 */
        if (ctl->ntc_valid_run >= NTC_VALID_CONFIRM) {
            ctl->ntc_seen = true;
            ctl->ntc_invalid = false;
            ctl->temp_x10 = (int16_t)lroundf(ctl->temp_filtered);

            if (ctl->temp_x10 > ctl->cfg.water_fault_x10) {
                ctl->temp_fault = true;
            } else if (ctl->temp_x10 < ctl->cfg.water_clear_x10) {
                ctl->temp_fault = false;
            }
        }
        return;
    }

    /* 读不到有效温度 */
    ctl->ntc_valid_run = 0;
    if (ctl->ntc_invalid_run < UINT8_MAX) {
        ctl->ntc_invalid_run++;
    }

    if (!ctl->ntc_seen) {
        /* 从未确认接过：按“未接”处理；严格模式立即报故障 */
        ctl->ntc_invalid = !ctl->cfg.sensor_absent_ok;
        ctl->temp_x10 = TEMP_UNAVAILABLE;
        return;
    }

    /* 确认断线需要连续 3 次无效，单次毛刺不改变状态 */
    if (ctl->ntc_invalid_run >= NTC_INVALID_CONFIRM) {
        ctl->ntc_invalid = true;
        ctl->temp_valid = false; /* 重连首拍直接采用新值，避免跨断线滤波 */
        ctl->temp_x10 = TEMP_UNAVAILABLE;
    }
    /* temp_fault 不在这里清除：避免 60℃ 时 NTC 掉线把超温故障“清掉” */
}

/* ------------------------------------------------------------------------- */
/* 模式与占空比                                                               */
/* ------------------------------------------------------------------------- */
static bool host_fresh(const cooler_control_t *ctl, uint32_t now_ms)
{
    return ctl->host_has_set && (uint32_t)(now_ms - ctl->last_set_ms) < ctl->ttl_ms;
}

static uint8_t role_pump_default(const cooler_control_t *ctl)
{
    return is_water(ctl) ? ctl->cfg.pump_fallback_duty : ctl->cfg.blower_fallback_duty;
}

static uint8_t role_fan_default(const cooler_control_t *ctl)
{
    return is_water(ctl) ? ctl->local_rad_duty : ctl->cfg.blower_fallback_duty;
}

static void compute_duty(cooler_control_t *ctl, bool fresh, uint8_t duty[], uint8_t *run_state)
{
    uint8_t mode = fresh ? ctl->host_mode : (uint8_t)MODE_LOCAL_FALLBACK;

    if (mode == MODE_HOST_AUTO || mode == MODE_MANUAL_TEST) {
        for (uint8_t ch = 0; ch < COOLER_CONTROL_CHANNELS; ch++) {
            duty[ch] = ctl->host_duty_set[ch] ? ctl->host_duty[ch] : ctl->duty[ch];
        }
        if (is_water(ctl) && mode == MODE_MANUAL_TEST && ctl->cfg.manual_test_clamp) {
            if (duty[0] < ctl->cfg.pump_min_duty) {
                duty[0] = ctl->cfg.pump_min_duty;
            }
        }
        *run_state = RUN_STATE_HOST_CTRL;
    } else {
        /* LOCAL_FALLBACK：主机显式下发时尊重 duty[]（0xFF 已解析为“保持”），
         * 超时/上电时用角色默认 */
        if (fresh) {
            duty[0] = ctl->host_duty_set[0] ? ctl->host_duty[0] : role_pump_default(ctl);
            duty[1] = ctl->host_duty_set[1] ? ctl->host_duty[1] : role_fan_default(ctl);
        } else {
            duty[0] = role_pump_default(ctl);
            duty[1] = role_fan_default(ctl);
        }
        *run_state = RUN_STATE_LOCAL_FALLBACK;
    }

    /* 水泵硬钳位：HOST_AUTO / LOCAL_FALLBACK（MANUAL_TEST 由开关单独控制） */
    if (is_water(ctl)) {
        const bool clamp_pump = (mode != MODE_MANUAL_TEST) || ctl->cfg.manual_test_clamp;
        if (clamp_pump && duty[0] < ctl->cfg.pump_min_duty) {
            duty[0] = ctl->cfg.pump_min_duty;
        }
    }
    duty[0] = clamp_duty(duty[0]);
    duty[1] = clamp_duty(duty[1]);
}

/* ------------------------------------------------------------------------- */
/* 对外接口                                                                   */
/* ------------------------------------------------------------------------- */
void cooler_control_init(cooler_control_t *ctl, const cooler_control_config_t *cfg, uint32_t now_ms)
{
    if (ctl == NULL || cfg == NULL) {
        return;
    }
    memset(ctl, 0, sizeof(*ctl));
    ctl->cfg = *cfg;
    ctl->ttl_ms = cfg->heartbeat_ttl_ms;
    ctl->host_mode = MODE_LOCAL_FALLBACK;
    ctl->run_state = RUN_STATE_LOCAL_FALLBACK;
    ctl->last_set_ms = now_ms;
    ctl->last_rx_ms = now_ms;

    ctl->local_rad_duty = is_water(ctl) ? cfg->rad_no_ntc_duty : cfg->blower_fallback_duty;
    for (uint8_t ch = 0; ch < COOLER_CONTROL_CHANNELS; ch++) {
        ctl->rpm[ch] = RPM_UNAVAILABLE;
    }
    ctl->duty[0] = role_pump_default(ctl);
    ctl->duty[1] = role_fan_default(ctl);
    ctl->temp_x10 = TEMP_UNAVAILABLE;

    ctl->rpm_window_start_ms = now_ms;
    ctl->last_telemetry_ms = now_ms - cfg->telemetry_period_ms;
}

bool cooler_control_on_frame(cooler_control_t *ctl, const cooler_frame_t *frame, uint32_t now_ms)
{
    if (ctl == NULL || frame == NULL || !cooler_frame_ver_ok(frame->ver)) {
        return false;
    }

    if (frame->cmd == CMD_PING_INFO) {
        if (frame->len != 0u) {
            return false;
        }
        /* PING 只刷新“主机在线”，不改变模式、不恢复控制权 */
        ctl->host_seen = true;
        ctl->last_rx_ms = now_ms;
        ctl->reply_pending = true;
        return true;
    }

    if (frame->cmd != CMD_SET_OUTPUT) {
        return false;
    }

    cmd_set_output_t cmd;
    if (!cooler_set_output_decode(frame->payload, frame->len, &cmd) || cmd.mode > MODE_MANUAL_TEST) {
        return false;
    }

    const uint8_t prev_mode = ctl->host_mode;

    ctl->host_seen = true;
    ctl->host_has_set = true;
    ctl->last_rx_ms = now_ms;
    ctl->last_set_ms = now_ms;
    ctl->host_mode = cmd.mode;

    uint32_t ttl = (cmd.ttl_sec == 0u) ? ctl->cfg.heartbeat_ttl_ms : (uint32_t)cmd.ttl_sec * 1000u;
    if (ttl == 0u) {
        ttl = 10000u;
    }
    ctl->ttl_ms = (ttl > TTL_MAX_MS) ? TTL_MAX_MS : ttl;

    for (uint8_t ch = 0; ch < COOLER_CONTROL_CHANNELS; ch++) {
        if (cmd.duty[ch] != DUTY_KEEP) {
            ctl->host_duty[ch] = clamp_duty(cmd.duty[ch]);
            ctl->host_duty_set[ch] = true;
        }
    }

    /* 堵转锁存：主机改变该通道占空比、或切换模式时，才允许重新尝试 */
    for (uint8_t ch = 0; ch < COOLER_CONTROL_CHANNELS; ch++) {
        if (!ctl->stall_latched[ch]) {
            continue;
        }
        const bool mode_changed = cmd.mode != prev_mode;
        const bool duty_changed = cmd.duty[ch] != DUTY_KEEP &&
                                  clamp_duty(cmd.duty[ch]) != ctl->stall_cmd[ch];
        if (mode_changed || duty_changed) {
            ctl->stall_latched[ch] = false;
            ctl->stall_active[ch] = false;
            ctl->stall_armed[ch] = false;
        }
    }

    if (cmd.mode == MODE_HOST_AUTO) {
        ctl->hb_timeout_latched = false;
    }
    ctl->reply_pending = true;
    return true;
}

void cooler_control_tick(cooler_control_t *ctl, const cooler_control_input_t *in,
                         cooler_control_output_t *out)
{
    if (ctl == NULL || in == NULL || out == NULL) {
        return;
    }
    const uint32_t now_ms = in->now_ms;

    memset(out, 0, sizeof(*out));

    const bool fresh = host_fresh(ctl, now_ms);
    /* 超时锁存放在故障字计算之前，超时那一拍就能看到 bit2 */
    if (ctl->host_has_set && !fresh) {
        ctl->hb_timeout_latched = true;
    }

    /* 1) 传感器采样 */
    tach_accumulate(ctl, in, now_ms);
    ntc_update(ctl, in->ntc_mv);
    if (is_water(ctl)) {
        local_loop_update(ctl);
    }

    /* 2) 模式与占空比 */
    uint8_t duty[COOLER_CONTROL_CHANNELS];
    uint8_t run_state = RUN_STATE_LOCAL_FALLBACK;
    compute_duty(ctl, fresh, duty, &run_state);

    /* 3) 未接判定 / 堵转 */
    tach_evaluate(ctl, now_ms, duty, in->tach_pulses);

    /* 4) 故障字 */
    uint8_t faults = 0;
    if (ctl->stall_active[0] || ctl->tach_fault[0]) {
        faults |= FAULT_CH0_STALL;
    }
    if (ctl->stall_active[1] || ctl->tach_fault[1]) {
        faults |= FAULT_CH1_STALL;
    }
    if (ctl->hb_timeout_latched) {
        faults |= FAULT_HB_TIMEOUT;
    }
    if (ctl->cfg.ntc_enabled && (ctl->ntc_invalid || ctl->temp_fault)) {
        faults |= FAULT_WATER_TEMP;
    }

    /* 5) 故障安全态：两路拉满，故障消除后自动回原模式 */
    if ((faults & (FAULT_CH0_STALL | FAULT_CH1_STALL | FAULT_WATER_TEMP)) != 0u) {
        run_state = RUN_STATE_FAULT_SAFE;
        duty[0] = (uint8_t)DUTY_MAX;
        duty[1] = (uint8_t)DUTY_MAX;
    }

    ctl->duty[0] = duty[0];
    ctl->duty[1] = duty[1];
    ctl->run_state = run_state;
    ctl->fault_bits = faults;

    /* 6) 输出 */
    out->duty_pct[0] = duty[0];
    out->duty_pct[1] = duty[1];
    out->run_state = run_state;
    out->fault_bits = faults;
    out->rpm[0] = (ctl->cfg.tach_enabled_mask & 0x01u) ? ctl->rpm[0] : RPM_UNAVAILABLE;
    out->rpm[1] = (ctl->cfg.tach_enabled_mask & 0x02u) ? ctl->rpm[1] : RPM_UNAVAILABLE;
    out->rpm[2] = RPM_UNAVAILABLE;
    out->rpm[3] = RPM_UNAVAILABLE;
    out->temp_x10 = ctl->cfg.ntc_enabled ? ctl->temp_x10 : TEMP_UNAVAILABLE;
    out->host_alive = ctl->host_seen && (uint32_t)(now_ms - ctl->last_rx_ms) < ctl->cfg.host_alive_ms;

    const bool periodic = (uint32_t)(now_ms - ctl->last_telemetry_ms) >= ctl->cfg.telemetry_period_ms;
    out->telemetry_due = periodic || ctl->reply_pending;
    if (out->telemetry_due) {
        ctl->reply_pending = false;
        ctl->last_telemetry_ms = now_ms;
    }
}

void cooler_control_pack_telemetry(const cooler_control_t *ctl,
                                   const cooler_control_output_t *out, rsp_telemetry_t *tel)
{
    if (ctl == NULL || out == NULL || tel == NULL) {
        return;
    }
    memset(tel, 0, sizeof(*tel));
    tel->dev_type = ctl->cfg.dev_type;
    tel->dev_id = ctl->cfg.dev_id;
    tel->run_state = out->run_state;
    tel->fault_bits = out->fault_bits;
    for (uint8_t ch = 0; ch < COOLER_CONTROL_CHANNELS; ch++) {
        tel->duty[ch] = out->duty_pct[ch];
    }
    tel->duty[2] = 0;
    tel->duty[3] = 0;
    for (uint8_t ch = 0; ch < 4; ch++) {
        tel->rpm[ch] = out->rpm[ch];
    }
    tel->temp_x10 = out->temp_x10;
}
