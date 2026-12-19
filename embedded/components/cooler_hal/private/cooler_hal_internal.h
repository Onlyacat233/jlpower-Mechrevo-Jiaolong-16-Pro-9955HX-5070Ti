/* cooler_hal 组件内部接口（不对外公开） */
#pragma once

#include "cooler_hal.h"

extern cooler_hal_config_t g_hal_cfg;
extern bool g_hal_inited;

esp_err_t cooler_hal_pwm_init(const cooler_hal_config_t *cfg);
esp_err_t cooler_hal_tach_platform_init(const cooler_hal_config_t *cfg);
uint32_t cooler_hal_tach_platform_take(uint8_t ch);
esp_err_t cooler_hal_ntc_init(int gpio);
