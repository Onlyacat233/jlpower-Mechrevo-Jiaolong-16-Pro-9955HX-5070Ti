/*
 * cooler_hal —— 角色无关的硬件抽象
 *
 * 约定：所有占空比 API 都是「风扇看到的逻辑占空比」（0..100）。
 * 驱动级反相（1kΩ + S8050/2N7002 开漏）在这里统一处理，
 * 上层控制/遥测永远不需要关心极性。
 */
#pragma once

#include <stdbool.h>
#include <stdint.h>

#include "esp_err.h"

#define COOLER_HAL_CHANNELS 2

typedef struct {
    int pwm_gpio[COOLER_HAL_CHANNELS];
    int tach_gpio[COOLER_HAL_CHANNELS];
    bool tach_enabled[COOLER_HAL_CHANNELS];
    int ntc_gpio;          /* < 0 = 未接 / 未启用 */
    uint32_t pwm_freq_hz;  /* 20000..30000 */
    uint8_t pwm_res_bits;  /* 8 或 10 */
    bool pwm_inverted;     /* 驱动级反相开漏 */
} cooler_hal_config_t;

/* 初始化 PWM / Tach / ADC。配置非法时返回 ESP_ERR_INVALID_ARG。 */
esp_err_t cooler_hal_init(const cooler_hal_config_t *cfg);

/* 设置逻辑占空比（0..100，超界自动钳位）。 */
esp_err_t cooler_hal_pwm_set(uint8_t ch, uint8_t duty_pct);

/* 读取并清零该通道自上次调用以来的脉冲数；未使能/未初始化返回 0。 */
uint32_t cooler_hal_tach_take_pulses(uint8_t ch);

bool cooler_hal_tach_is_enabled(uint8_t ch);

/* NTC 分压点电压（mV）；未启用或读取失败返回 -1。 */
int32_t cooler_hal_ntc_read_mv(void);

/* 单调毫秒时基（esp_timer，约 49 天回绕）。 */
uint32_t cooler_hal_millis(void);
