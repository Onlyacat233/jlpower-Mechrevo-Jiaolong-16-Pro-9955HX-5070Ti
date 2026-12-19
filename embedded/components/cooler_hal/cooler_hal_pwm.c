#include "cooler_hal.h"
#include "cooler_hal_internal.h"

#include "driver/ledc.h"
#include "esp_log.h"

static const char *TAG = "hal.pwm";

static ledc_timer_bit_t resolution_to_bits(uint8_t bits)
{
    return (bits == 8) ? LEDC_TIMER_8_BIT : LEDC_TIMER_10_BIT;
}

esp_err_t cooler_hal_pwm_init(const cooler_hal_config_t *cfg)
{
    ledc_timer_config_t timer = {0};
    timer.speed_mode = LEDC_LOW_SPEED_MODE;
    timer.duty_resolution = resolution_to_bits(cfg->pwm_res_bits);
    timer.timer_num = LEDC_TIMER_0;
    timer.freq_hz = cfg->pwm_freq_hz;
    timer.clk_cfg = LEDC_AUTO_CLK;

    esp_err_t err = ledc_timer_config(&timer);
    if (err != ESP_OK) {
        return err;
    }

    for (uint8_t ch = 0; ch < COOLER_HAL_CHANNELS; ch++) {
        ledc_channel_config_t channel = {0};
        channel.gpio_num = cfg->pwm_gpio[ch];
        channel.speed_mode = LEDC_LOW_SPEED_MODE;
        channel.channel = (ledc_channel_t)ch;
        channel.timer_sel = LEDC_TIMER_0;
        channel.duty = 0;
        channel.hpoint = 0;
        /* 不使用 LEDC 的 output_invert：反相在 cooler_hal_pwm_set() 里统一做，
         * 这样遥测/日志里的 duty 永远是“风扇看到的占空比”。 */
        channel.flags.output_invert = 0;

        err = ledc_channel_config(&channel);
        if (err != ESP_OK) {
            ESP_LOGE(TAG, "channel %u (GPIO%d) 配置失败: %s", ch, cfg->pwm_gpio[ch],
                     esp_err_to_name(err));
            return err;
        }
    }
    return ESP_OK;
}

esp_err_t cooler_hal_pwm_set(uint8_t ch, uint8_t duty_pct)
{
    if (!g_hal_inited || ch >= COOLER_HAL_CHANNELS) {
        return ESP_ERR_INVALID_ARG;
    }
    if (duty_pct > 100u) {
        duty_pct = 100u;
    }

    const uint8_t electrical = g_hal_cfg.pwm_inverted ? (uint8_t)(100u - duty_pct) : duty_pct;
    const uint32_t max_duty = (1u << g_hal_cfg.pwm_res_bits) - 1u;
    const uint32_t compare = ((uint32_t)electrical * max_duty + 50u) / 100u;

    esp_err_t err = ledc_set_duty(LEDC_LOW_SPEED_MODE, (ledc_channel_t)ch, compare);
    if (err != ESP_OK) {
        return err;
    }
    return ledc_update_duty(LEDC_LOW_SPEED_MODE, (ledc_channel_t)ch);
}
