#include "cooler_hal.h"
#include "cooler_hal_internal.h"

#include <string.h>

#include "esp_log.h"
#include "esp_timer.h"
#include "soc/soc.h"
#include "soc/soc_caps.h"

static const char *TAG = "hal";

cooler_hal_config_t g_hal_cfg;
bool g_hal_inited;

/* Flash / 八线 PSRAM 占用的引脚绝不能拿来当 PWM/Tach/NTC */
static bool gpio_is_reserved(int gpio)
{
#if defined(CONFIG_IDF_TARGET_ESP32C3)
    if (gpio >= 12 && gpio <= 17) { /* SPI0/1 flash */
        return true;
    }
#elif defined(CONFIG_IDF_TARGET_ESP32S3)
    if (gpio >= 26 && gpio <= 32) { /* SPI0/1 flash */
        return true;
    }
#  if defined(CONFIG_SPIRAM_MODE_OCT)
    if (gpio >= 33 && gpio <= 37) { /* octal PSRAM */
        return true;
    }
#  endif
#endif
    return false;
}

static bool gpio_is_valid(int gpio, bool output)
{
    if (gpio < 0 || gpio >= SOC_GPIO_PIN_COUNT) {
        return false;
    }
    if (gpio_is_reserved(gpio)) {
        return false;
    }
    if ((SOC_GPIO_VALID_GPIO_MASK & (1ULL << gpio)) == 0) {
        return false;
    }
    if (output && (SOC_GPIO_VALID_OUTPUT_GPIO_MASK & (1ULL << gpio)) == 0) {
        return false;
    }
    return true;
}

static esp_err_t config_validate(const cooler_hal_config_t *cfg)
{
    if (cfg == NULL) {
        return ESP_ERR_INVALID_ARG;
    }
    if (cfg->pwm_res_bits != 8 && cfg->pwm_res_bits != 10) {
        ESP_LOGE(TAG, "pwm_res_bits 只支持 8/10，当前 %u", cfg->pwm_res_bits);
        return ESP_ERR_INVALID_ARG;
    }
    if (cfg->pwm_freq_hz < 20000u || cfg->pwm_freq_hz > 30000u) {
        ESP_LOGE(TAG, "pwm_freq_hz 超出 20k..30k：%u", cfg->pwm_freq_hz);
        return ESP_ERR_INVALID_ARG;
    }

    /* 收集实际占用的引脚，顺便查重（同一脚不能既 PWM 又 TACH/NTC） */
    int pins[1 + 2 * COOLER_HAL_CHANNELS + 1];
    size_t used = 0;

    for (uint8_t ch = 0; ch < COOLER_HAL_CHANNELS; ch++) {
        if (!gpio_is_valid(cfg->pwm_gpio[ch], true)) {
            ESP_LOGE(TAG, "PWM CH%u GPIO%d 不是合法输出脚", ch, cfg->pwm_gpio[ch]);
            return ESP_ERR_INVALID_ARG;
        }
        pins[used++] = cfg->pwm_gpio[ch];

        if (cfg->tach_enabled[ch]) {
            if (!gpio_is_valid(cfg->tach_gpio[ch], false)) {
                ESP_LOGE(TAG, "TACH CH%u GPIO%d 不是合法输入脚", ch, cfg->tach_gpio[ch]);
                return ESP_ERR_INVALID_ARG;
            }
            pins[used++] = cfg->tach_gpio[ch];
        }
    }
    if (cfg->ntc_gpio >= 0) {
        if (!gpio_is_valid(cfg->ntc_gpio, false)) {
            ESP_LOGE(TAG, "NTC GPIO%d 不是合法输入脚", cfg->ntc_gpio);
            return ESP_ERR_INVALID_ARG;
        }
        pins[used++] = cfg->ntc_gpio;
    }

    for (size_t i = 0; i < used; i++) {
        for (size_t j = i + 1; j < used; j++) {
            if (pins[i] == pins[j]) {
                ESP_LOGE(TAG, "GPIO%d 被重复分配", pins[i]);
                return ESP_ERR_INVALID_ARG;
            }
        }
    }
    return ESP_OK;
}

esp_err_t cooler_hal_init(const cooler_hal_config_t *cfg)
{
    if (g_hal_inited) {
        return ESP_ERR_INVALID_STATE;
    }

    esp_err_t err = config_validate(cfg);
    if (err != ESP_OK) {
        return err;
    }
    memcpy(&g_hal_cfg, cfg, sizeof(g_hal_cfg));

    err = cooler_hal_pwm_init(&g_hal_cfg);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "PWM 初始化失败: %s", esp_err_to_name(err));
        return err;
    }
    err = cooler_hal_tach_platform_init(&g_hal_cfg);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "Tach 初始化失败: %s", esp_err_to_name(err));
        return err;
    }
    err = cooler_hal_ntc_init(g_hal_cfg.ntc_gpio);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "NTC 初始化失败: %s", esp_err_to_name(err));
        return err;
    }

    g_hal_inited = true;
    ESP_LOGI(TAG, "init ok: pwm=%uHz/%ubit inv=%d tach=%d/%d ntc=%d",
             (unsigned)g_hal_cfg.pwm_freq_hz, (unsigned)g_hal_cfg.pwm_res_bits,
             (int)g_hal_cfg.pwm_inverted, (int)g_hal_cfg.tach_enabled[0],
             (int)g_hal_cfg.tach_enabled[1], g_hal_cfg.ntc_gpio);
    return ESP_OK;
}

uint32_t cooler_hal_tach_take_pulses(uint8_t ch)
{
    if (!g_hal_inited || ch >= COOLER_HAL_CHANNELS || !g_hal_cfg.tach_enabled[ch]) {
        return 0;
    }
    return cooler_hal_tach_platform_take(ch);
}

bool cooler_hal_tach_is_enabled(uint8_t ch)
{
    return ch < COOLER_HAL_CHANNELS && g_hal_cfg.tach_enabled[ch];
}

uint32_t cooler_hal_millis(void)
{
    return (uint32_t)(esp_timer_get_time() / 1000LL);
}
