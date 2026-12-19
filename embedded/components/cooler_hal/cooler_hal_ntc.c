#include "cooler_hal.h"
#include "cooler_hal_internal.h"

#include "esp_adc/adc_cali.h"
#include "esp_adc/adc_cali_scheme.h"
#include "esp_adc/adc_oneshot.h"
#include "esp_log.h"

static const char *TAG = "hal.ntc";

static adc_oneshot_unit_handle_t s_adc;
static adc_cali_handle_t s_cali;
static adc_channel_t s_chan;
static bool s_ready;

esp_err_t cooler_hal_ntc_init(int gpio)
{
    if (gpio < 0) {
        return ESP_OK; /* 未接 NTC：上层读到的永远是 -1 */
    }

    adc_unit_t unit = ADC_UNIT_1;
    adc_channel_t chan = ADC_CHANNEL_0;
    esp_err_t err = adc_oneshot_io_to_channel(gpio, &unit, &chan);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "GPIO%d 不是 ADC 引脚: %s", gpio, esp_err_to_name(err));
        return err;
    }
    if (unit != ADC_UNIT_1) {
        /* ADC2 与 Wi-Fi 共用，本项目固定用 ADC1 */
        ESP_LOGE(TAG, "GPIO%d 属于 ADC2，请改用 ADC1 引脚", gpio);
        return ESP_ERR_INVALID_ARG;
    }

    adc_oneshot_unit_init_cfg_t unit_cfg = {
        .unit_id = ADC_UNIT_1,
        /* clk_src = 0 交给驱动选默认时钟；ulp_mode = 0 = ADC_ULP_MODE_DISABLE */
    };
    err = adc_oneshot_new_unit(&unit_cfg, &s_adc);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "adc_oneshot_new_unit: %s", esp_err_to_name(err));
        return err;
    }

    adc_oneshot_chan_cfg_t chan_cfg = {
        .atten = ADC_ATTEN_DB_12, /* 0..~3.1V，覆盖 NTC 分压全量程 */
        .bitwidth = ADC_BITWIDTH_DEFAULT,
    };
    err = adc_oneshot_config_channel(s_adc, chan, &chan_cfg);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "adc_oneshot_config_channel: %s", esp_err_to_name(err));
        return err;
    }

    adc_cali_curve_fitting_config_t cali_cfg = {
        .unit_id = ADC_UNIT_1,
        .chan = chan,
        .atten = ADC_ATTEN_DB_12,
        .bitwidth = ADC_BITWIDTH_DEFAULT,
    };
    err = adc_cali_create_scheme_curve_fitting(&cali_cfg, &s_cali);
    if (err != ESP_OK) {
        /* eFuse 未烧校准数据时退回线性换算，精度差一点但不影响保护逻辑 */
        ESP_LOGW(TAG, "ADC 校准不可用(%s)，退回线性换算", esp_err_to_name(err));
        s_cali = NULL;
    }

    s_chan = chan;
    s_ready = true;
    ESP_LOGI(TAG, "NTC 就绪: GPIO%d -> ADC1_CH%d", gpio, (int)chan);
    return ESP_OK;
}

int32_t cooler_hal_ntc_read_mv(void)
{
    if (!s_ready) {
        return -1;
    }

    int raw = 0;
    if (adc_oneshot_read(s_adc, s_chan, &raw) != ESP_OK) {
        return -1;
    }
    if (raw >= 4090) {
        /* 分压点被 10k 上拉到接近 3.3V = NTC 开路（无电流），校准曲线这时已饱和，
         * 直接返回一个高于开路阈值的值，让控制层按“NTC 异常”处理。 */
        return 3300;
    }

    if (s_cali != NULL) {
        int mv = 0;
        if (adc_cali_raw_to_voltage(s_cali, raw, &mv) == ESP_OK) {
            return (int32_t)mv;
        }
    }
    return (int32_t)(((int64_t)raw * 3300) / 4095);
}
