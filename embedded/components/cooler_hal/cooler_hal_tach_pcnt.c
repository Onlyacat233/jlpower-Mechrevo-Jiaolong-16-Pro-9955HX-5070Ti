/*
 * ESP32-S3 Tach：硬件 PCNT 计数（每通道一个 unit，下降沿计数）。
 *
 * PCNT 自带毛刺滤波，计数到下一次 take 时读出并清零；
 * accum_count 打开后硬件在超限时自动累加，避免 16 位回绕丢数。
 */
#include "cooler_hal.h"
#include "cooler_hal_internal.h"

#include "driver/pulse_cnt.h"
#include "esp_log.h"
#include "soc/soc_caps.h"

#if !SOC_PCNT_SUPPORTED
#error "cooler_hal_tach_pcnt.c 只能用于带 PCNT 的目标（esp32s3）"
#endif

static const char *TAG = "hal.tach";

static pcnt_unit_handle_t s_unit[COOLER_HAL_CHANNELS];
static bool s_ready[COOLER_HAL_CHANNELS];

esp_err_t cooler_hal_tach_platform_init(const cooler_hal_config_t *cfg)
{
    for (uint8_t ch = 0; ch < COOLER_HAL_CHANNELS; ch++) {
        if (!cfg->tach_enabled[ch]) {
            continue;
        }

        pcnt_unit_config_t unit_cfg = {
            .low_limit = -32767,
            .high_limit = 32767,
            .flags.accum_count = 1,
        };
        esp_err_t err = pcnt_new_unit(&unit_cfg, &s_unit[ch]);
        if (err != ESP_OK) {
            ESP_LOGE(TAG, "pcnt_new_unit CH%u: %s", ch, esp_err_to_name(err));
            return err;
        }

        if (CONFIG_COOLER_TACH_GLITCH_NS > 0) {
            pcnt_glitch_filter_config_t filter = {
                .max_glitch_ns = CONFIG_COOLER_TACH_GLITCH_NS,
            };
            err = pcnt_unit_set_glitch_filter(s_unit[ch], &filter);
            if (err != ESP_OK) {
                ESP_LOGE(TAG, "pcnt_unit_set_glitch_filter CH%u: %s", ch, esp_err_to_name(err));
                return err;
            }
        }

        pcnt_chan_config_t chan_cfg = {
            .edge_gpio_num = cfg->tach_gpio[ch],
            .level_gpio_num = -1,
        };
        pcnt_channel_handle_t chan = NULL;
        err = pcnt_new_channel(s_unit[ch], &chan_cfg, &chan);
        if (err != ESP_OK) {
            ESP_LOGE(TAG, "pcnt_new_channel CH%u: %s", ch, esp_err_to_name(err));
            return err;
        }

        /* 四线风扇 Tach 是开漏输出：下降沿有效，另一个边沿保持不计数 */
        err = pcnt_channel_set_edge_action(chan, PCNT_CHANNEL_EDGE_ACTION_HOLD,
                                           PCNT_CHANNEL_EDGE_ACTION_INCREASE);
        if (err != ESP_OK) {
            return err;
        }
        err = pcnt_channel_set_level_action(chan, PCNT_CHANNEL_LEVEL_ACTION_KEEP,
                                            PCNT_CHANNEL_LEVEL_ACTION_KEEP);
        if (err != ESP_OK) {
            return err;
        }

        err = pcnt_unit_enable(s_unit[ch]);
        if (err != ESP_OK) {
            return err;
        }
        err = pcnt_unit_clear_count(s_unit[ch]);
        if (err != ESP_OK) {
            return err;
        }
        err = pcnt_unit_start(s_unit[ch]);
        if (err != ESP_OK) {
            return err;
        }

        s_ready[ch] = true;
        ESP_LOGI(TAG, "CH%u PCNT on GPIO%d (glitch %dns)", ch, cfg->tach_gpio[ch],
                 CONFIG_COOLER_TACH_GLITCH_NS);
    }
    return ESP_OK;
}

uint32_t cooler_hal_tach_platform_take(uint8_t ch)
{
    if (ch >= COOLER_HAL_CHANNELS || !s_ready[ch]) {
        return 0;
    }

    int count = 0;
    if (pcnt_unit_get_count(s_unit[ch], &count) != ESP_OK) {
        return 0;
    }
    if (pcnt_unit_clear_count(s_unit[ch]) != ESP_OK) {
        return 0;
    }
    return (count > 0) ? (uint32_t)count : 0u;
}
