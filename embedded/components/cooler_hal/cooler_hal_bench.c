/*
 * 台架自检：没有风扇/水泵/NTC 时验证 HAL 全链路。
 *
 * 接线建议（只需跳线）：
 *   - Tach 仿真：COOLER_BENCH_TACH_SIM_GPIO -> CH0/CH1 TACH（例如 GPIO10 -> GPIO6/7）
 *   - PWM 极性：万用表直流档量 PWM 脚平均电压，50% 时约 1.65V（反相驱动脚）
 *   - NTC 开路/短路：跳线把 NTC 脚分别接 3.3V / GND，观察毫伏读数
 */
#include "cooler_hal.h"
#include "cooler_hal_bench.h"

#include "driver/gpio.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

static const char *TAG = "bench";

#if CONFIG_COOLER_BENCH_TACH_SIM_GPIO >= 0
static bool s_sim_level;

static void sim_tick(void *arg)
{
    (void)arg;
    s_sim_level = !s_sim_level;
    gpio_set_level(CONFIG_COOLER_BENCH_TACH_SIM_GPIO, s_sim_level ? 1 : 0);
}

static void sim_start(void)
{
    gpio_config_t io = {
        .pin_bit_mask = 1ULL << CONFIG_COOLER_BENCH_TACH_SIM_GPIO,
        .mode = GPIO_MODE_OUTPUT,
        .pull_up_en = GPIO_PULLUP_DISABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    if (gpio_config(&io) != ESP_OK) {
        ESP_LOGE(TAG, "Tach 仿真 GPIO%d 配置失败", CONFIG_COOLER_BENCH_TACH_SIM_GPIO);
        return;
    }

    const esp_timer_create_args_t args = {
        .callback = sim_tick,
        .name = "tach_sim",
    };
    esp_timer_handle_t timer = NULL;
    if (esp_timer_create(&args, &timer) != ESP_OK) {
        ESP_LOGE(TAG, "esp_timer_create 失败");
        return;
    }
    const uint64_t half_period_us = 1000000ULL / (2ULL * CONFIG_COOLER_BENCH_TACH_SIM_HZ);
    if (esp_timer_start_periodic(timer, half_period_us) != ESP_OK) {
        ESP_LOGE(TAG, "esp_timer_start_periodic 失败");
        return;
    }
    ESP_LOGI(TAG, "Tach 仿真: GPIO%d 输出 %dHz 方波（跳线到 TACH 输入）",
             CONFIG_COOLER_BENCH_TACH_SIM_GPIO, CONFIG_COOLER_BENCH_TACH_SIM_HZ);
}
#endif

__attribute__((noreturn)) void cooler_bench_run(void)
{
    static const uint8_t sweep[] = {0, 25, 50, 75, 100};
    const uint32_t period_ms = CONFIG_COOLER_BENCH_SWEEP_PERIOD_MS;
    const uint32_t ppr = CONFIG_COOLER_TACH_PPR;

    ESP_LOGI(TAG, "自检开始: %u 脉冲/转，每档 %ums，占空比 0/25/50/75/100%%", (unsigned)ppr,
             (unsigned)period_ms);

#if CONFIG_COOLER_BENCH_TACH_SIM_GPIO >= 0
    sim_start();
#endif

    size_t index = 0;
    while (true) {
        const uint8_t duty = sweep[index % (sizeof(sweep) / sizeof(sweep[0]))];
        index++;

        (void)cooler_hal_pwm_set(0, duty);
        (void)cooler_hal_pwm_set(1, duty);

        vTaskDelay(pdMS_TO_TICKS(period_ms));

        const uint32_t p0 = cooler_hal_tach_take_pulses(0);
        const uint32_t p1 = cooler_hal_tach_take_pulses(1);
        const uint32_t rpm0 = (uint32_t)((uint64_t)p0 * 60000ULL / ((uint64_t)ppr * period_ms));
        const uint32_t rpm1 = (uint32_t)((uint64_t)p1 * 60000ULL / ((uint64_t)ppr * period_ms));
        const int32_t mv = cooler_hal_ntc_read_mv();

        ESP_LOGI(TAG, "duty=%3u%% pulses=%u/%u rpm=%u/%u ntc=%ldmV", duty, (unsigned)p0,
                 (unsigned)p1, (unsigned)rpm0, (unsigned)rpm1, (long)mv);
    }
}
