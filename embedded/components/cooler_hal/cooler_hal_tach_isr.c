/*
 * ESP32-C3 Tach：GPIO 下降沿中断 + 软件毛刺滤波（C3 没有 PCNT）。
 *
 * 风扇 Tach 最高约几百 Hz（2 脉冲/转、6000 RPM ≈ 200 Hz），
 * 200us 的软件滤波足以滤掉长线噪声，又不会切掉真实脉冲。
 */
#include "cooler_hal.h"
#include "cooler_hal_internal.h"

#include <stdint.h>

#include "driver/gpio.h"
#include "esp_attr.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "soc/soc_caps.h"

#if SOC_PCNT_SUPPORTED
#error "cooler_hal_tach_isr.c 只用于没有 PCNT 的目标（esp32c3）"
#endif

#define TACH_ISR_GLITCH_US 200

static const char *TAG = "hal.tach";

static volatile uint32_t s_pulses[COOLER_HAL_CHANNELS];
static volatile int64_t s_last_edge_us[COOLER_HAL_CHANNELS];
static bool s_ready[COOLER_HAL_CHANNELS];

static void IRAM_ATTR tach_isr(void *arg)
{
    const uint32_t ch = (uint32_t)(uintptr_t)arg;
    const int64_t now = esp_timer_get_time();

    if (now - s_last_edge_us[ch] < TACH_ISR_GLITCH_US) {
        return;
    }
    s_last_edge_us[ch] = now;
    (void)__atomic_fetch_add(&s_pulses[ch], 1u, __ATOMIC_RELAXED);
}

esp_err_t cooler_hal_tach_platform_init(const cooler_hal_config_t *cfg)
{
    /* 其它组件可能已经装过 ISR service，重复安装返回 INVALID_STATE 属正常 */
    esp_err_t err = gpio_install_isr_service(0);
    if (err != ESP_OK && err != ESP_ERR_INVALID_STATE) {
        ESP_LOGE(TAG, "gpio_install_isr_service: %s", esp_err_to_name(err));
        return err;
    }

    for (uint8_t ch = 0; ch < COOLER_HAL_CHANNELS; ch++) {
        if (!cfg->tach_enabled[ch]) {
            continue;
        }

        gpio_config_t io = {
            .pin_bit_mask = 1ULL << cfg->tach_gpio[ch],
            .mode = GPIO_MODE_INPUT,
            .pull_up_en = GPIO_PULLUP_ENABLE,
            .pull_down_en = GPIO_PULLDOWN_DISABLE,
            .intr_type = GPIO_INTR_NEGEDGE,
        };
        err = gpio_config(&io);
        if (err != ESP_OK) {
            ESP_LOGE(TAG, "gpio_config CH%u: %s", ch, esp_err_to_name(err));
            return err;
        }

        err = gpio_isr_handler_add(cfg->tach_gpio[ch], tach_isr, (void *)(uintptr_t)ch);
        if (err != ESP_OK) {
            ESP_LOGE(TAG, "gpio_isr_handler_add CH%u: %s", ch, esp_err_to_name(err));
            return err;
        }

        s_ready[ch] = true;
        ESP_LOGI(TAG, "CH%u GPIO ISR on GPIO%d", ch, cfg->tach_gpio[ch]);
    }
    return ESP_OK;
}

uint32_t cooler_hal_tach_platform_take(uint8_t ch)
{
    if (ch >= COOLER_HAL_CHANNELS || !s_ready[ch]) {
        return 0;
    }
    return __atomic_exchange_n(&s_pulses[ch], 0u, __ATOMIC_SEQ_CST);
}
