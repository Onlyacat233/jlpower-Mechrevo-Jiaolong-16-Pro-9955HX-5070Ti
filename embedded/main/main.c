/*
 * 外置散热器多节点 PWM 控制固件 —— 应用入口
 *
 * - 上电先输出角色安全占空比；
 * - 控制任务 100ms 一拍：排空命令队列、读 Tach/NTC、跑状态机、下发占空比；
 * - 遥测/回复经 cooler_link 的 TX 队列由独立任务发送（USB / 可选 UDP）；
 * - 1 Hz 打印状态到 UART0，便于台架观察。
 */
#include <stdbool.h>
#include <stdint.h>
#include <string.h>

#include "esp_err.h"
#include "esp_idf_version.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_task_wdt.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/task.h"

#include "cooler_control.h"
#include "cooler_hal.h"
#include "cooler_link.h"
#include "cooler_proto.h"
#include "node_profile.h"

#if defined(CONFIG_COOLER_BENCH_SELFTEST)
#include "cooler_hal_bench.h"
#endif

static const char *TAG = "cooler";

#define CONTROL_TASK_STACK 4096
#define CONTROL_TASK_PRIO 6

static const cooler_hal_config_t HAL_CFG = {
    .pwm_gpio = {CONFIG_COOLER_PWM_CH0_GPIO, CONFIG_COOLER_PWM_CH1_GPIO},
    .tach_gpio = {CONFIG_COOLER_TACH_CH0_GPIO, CONFIG_COOLER_TACH_CH1_GPIO},
    .tach_enabled = {NODE_TACH0_ENABLED, NODE_TACH1_ENABLED},
    .ntc_gpio = NODE_NTC_GPIO,
    .pwm_freq_hz = CONFIG_COOLER_PWM_FREQ_HZ,
    .pwm_res_bits = COOLER_PWM_RES_BITS,
    .pwm_inverted = NODE_PWM_INVERTED,
};

static cooler_control_config_t s_control_cfg;
static QueueHandle_t s_frame_queue;

static void log_build_profile(void)
{
    ESP_LOGI(TAG, "role=%s dev_type=0x%02X fw=%s idf=%s", NODE_ROLE_NAME, NODE_DEV_TYPE,
             NODE_FW_VERSION, esp_get_idf_version());

    ESP_LOGI(TAG, "pwm : ch0=%s(GPIO%d) ch1=%s(GPIO%d) %dHz %dbit inverted=%d",
             NODE_CH0_NAME, CONFIG_COOLER_PWM_CH0_GPIO, NODE_CH1_NAME,
             CONFIG_COOLER_PWM_CH1_GPIO, CONFIG_COOLER_PWM_FREQ_HZ, COOLER_PWM_RES_BITS,
             NODE_PWM_INVERTED);

    ESP_LOGI(TAG, "tach: ch0=GPIO%d(%s) ch1=GPIO%d(%s) ppr=%d absent>=%d%%/%dms",
             CONFIG_COOLER_TACH_CH0_GPIO, NODE_TACH0_ENABLED ? "on" : "off",
             CONFIG_COOLER_TACH_CH1_GPIO, NODE_TACH1_ENABLED ? "on" : "off", CONFIG_COOLER_TACH_PPR,
             CONFIG_COOLER_TACH_ABSENT_DUTY, CONFIG_COOLER_TACH_ABSENT_MS);

    ESP_LOGI(TAG, "ntc : %s", NODE_NTC_ENABLED ? "on" : "off");
    ESP_LOGI(TAG, "boot duty: ch0=%d%% ch1=%d%% (local fallback until host takes over)",
             NODE_BOOT_DUTY_CH0, NODE_BOOT_DUTY_CH1);
}

static uint8_t resolve_dev_id(void)
{
#if CONFIG_COOLER_DEV_ID_OVERRIDE >= 0
    return (uint8_t)CONFIG_COOLER_DEV_ID_OVERRIDE;
#else
    uint8_t mac[6] = {0};
    if (esp_efuse_mac_get_default(mac) != ESP_OK) {
        ESP_LOGW(TAG, "读取 eFuse MAC 失败，dev_id 退化为 0");
        return 0;
    }
    return mac[5];
#endif
}

static void control_config_init(uint8_t dev_id)
{
    memset(&s_control_cfg, 0, sizeof(s_control_cfg));
    s_control_cfg.dev_type = NODE_DEV_TYPE;
    s_control_cfg.dev_id = dev_id;
    s_control_cfg.tick_ms = CONFIG_COOLER_CONTROL_TICK_MS;
    s_control_cfg.telemetry_period_ms = CONFIG_COOLER_TELEMETRY_PERIOD_MS;
    s_control_cfg.heartbeat_ttl_ms = CONFIG_COOLER_HEARTBEAT_TTL_SEC * 1000u;
    s_control_cfg.host_alive_ms = CONFIG_COOLER_LOG_HOST_ALIVE_SEC * 1000u;

    s_control_cfg.pump_min_duty = NODE_PUMP_MIN_DUTY;
    s_control_cfg.pump_fallback_duty = NODE_PUMP_FALLBACK_DUTY;
    s_control_cfg.rad_no_ntc_duty = NODE_RAD_NO_NTC_DUTY;
    s_control_cfg.rad_loop_min_duty = NODE_RAD_LOOP_MIN_DUTY;
    s_control_cfg.blower_fallback_duty = NODE_BLOWER_FALLBACK_DUTY;

    s_control_cfg.ppr = CONFIG_COOLER_TACH_PPR;
    s_control_cfg.stall_duty_pct = CONFIG_COOLER_STALL_DUTY_PCT;
    s_control_cfg.stall_timeout_ms = CONFIG_COOLER_STALL_TIMEOUT_MS;
    s_control_cfg.tach_absent_ms = CONFIG_COOLER_TACH_ABSENT_MS;
    s_control_cfg.tach_absent_duty = CONFIG_COOLER_TACH_ABSENT_DUTY;
    s_control_cfg.tach_enabled_mask =
        (uint8_t)((NODE_TACH0_ENABLED ? 0x01u : 0x00u) | (NODE_TACH1_ENABLED ? 0x02u : 0x00u));

    s_control_cfg.ntc_enabled = NODE_NTC_ENABLED;
    s_control_cfg.ntc_beta = NODE_NTC_BETA;
    s_control_cfg.ntc_r25_ohm = NODE_NTC_R25_OHM;
    s_control_cfg.ntc_series_ohm = NODE_NTC_R_SERIES_OHM;
    s_control_cfg.ntc_vref_mv = NODE_NTC_VREF_MV;
    s_control_cfg.ntc_open_mv = NODE_NTC_OPEN_MV;
    s_control_cfg.ntc_short_mv = NODE_NTC_SHORT_MV;
    s_control_cfg.ntc_min_x10 = NODE_NTC_MIN_X10;
    s_control_cfg.ntc_max_x10 = NODE_NTC_MAX_X10;
    s_control_cfg.water_fault_x10 = NODE_WATER_FAULT_X10;
    s_control_cfg.water_clear_x10 = NODE_WATER_CLEAR_X10;

    s_control_cfg.manual_test_clamp = NODE_MANUAL_TEST_CLAMP;
    s_control_cfg.sensor_absent_ok = NODE_SENSOR_ABSENT_OK;

    ESP_LOGI(TAG, "control: dev_id=%u ttl=%ums alive=%ums tick=%ums", s_control_cfg.dev_id,
             (unsigned)s_control_cfg.heartbeat_ttl_ms, (unsigned)s_control_cfg.host_alive_ms,
             (unsigned)s_control_cfg.tick_ms);
}

static esp_err_t apply_boot_duty(void)
{
    esp_err_t err = cooler_hal_pwm_set(0, (uint8_t)NODE_BOOT_DUTY_CH0);
    if (err != ESP_OK) {
        return err;
    }
    return cooler_hal_pwm_set(1, (uint8_t)NODE_BOOT_DUTY_CH1);
}

static void on_link_frame(const cooler_frame_t *frame, void *ctx)
{
    (void)ctx;
    if (s_frame_queue == NULL) {
        return;
    }
    if (xQueueSend(s_frame_queue, frame, 0) != pdTRUE) {
        /* 队列满：丢最旧的一帧再放入，保证最新命令能生效 */
        cooler_frame_t dropped;
        (void)xQueueReceive(s_frame_queue, &dropped, 0);
        (void)xQueueSend(s_frame_queue, frame, 0);
    }
}

static void send_telemetry(const cooler_control_t *control, const cooler_control_output_t *out)
{
    rsp_telemetry_t tel;
    cooler_control_pack_telemetry(control, out, &tel);

    uint8_t payload[COOLER_TELEMETRY_LEN];
    cooler_telemetry_encode(&tel, payload);

    const esp_err_t err = cooler_link_send(CMD_TELEMETRY, payload, sizeof(payload));
    if (err != ESP_OK && err != ESP_ERR_TIMEOUT) {
        ESP_LOGW(TAG, "遥测发送失败: %s", esp_err_to_name(err));
    }
}

static void control_task(void *arg)
{
    (void)arg;

    cooler_control_t control;
    cooler_control_init(&control, &s_control_cfg, cooler_hal_millis());

    cooler_control_output_t out;
    memset(&out, 0, sizeof(out));

    TickType_t last_wake = xTaskGetTickCount();
    const TickType_t period = pdMS_TO_TICKS(CONFIG_COOLER_CONTROL_TICK_MS);
    uint32_t last_log_ms = 0;

#if defined(CONFIG_ESP_TASK_WDT_EN)
    if (esp_task_wdt_add(NULL) != ESP_OK) {
        ESP_LOGW(TAG, "订阅任务看门狗失败");
    }
#endif

    while (true) {
        const uint32_t now = cooler_hal_millis();

        /* 先处理主机命令，保证同一拍内 tick 使用最新模式 */
        cooler_frame_t frame;
        while (s_frame_queue != NULL && xQueueReceive(s_frame_queue, &frame, 0) == pdTRUE) {
            (void)cooler_control_on_frame(&control, &frame, now);
        }

        const cooler_control_input_t in = {
            .now_ms = now,
            .tach_pulses = {cooler_hal_tach_take_pulses(0), cooler_hal_tach_take_pulses(1)},
            .ntc_mv = cooler_hal_ntc_read_mv(),
        };
        cooler_control_tick(&control, &in, &out);

        esp_err_t err = cooler_hal_pwm_set(0, out.duty_pct[0]);
        if (err == ESP_OK) {
            err = cooler_hal_pwm_set(1, out.duty_pct[1]);
        }
        if (err != ESP_OK) {
            ESP_LOGW(TAG, "PWM 下发失败: %s", esp_err_to_name(err));
        }

        if (out.telemetry_due && out.host_alive) {
            send_telemetry(&control, &out);
        }

        if (out.telemetry_due && (uint32_t)(now - last_log_ms) >= 1000u) {
            last_log_ms = now;
            const int t_abs = (out.temp_x10 < 0) ? -(int)out.temp_x10 : (int)out.temp_x10;
            if (out.temp_x10 == TEMP_UNAVAILABLE) {
                ESP_LOGI(TAG, "st=%u flt=0x%02X duty=%u/%u rpm=%u/%u temp=n/a", out.run_state,
                         out.fault_bits, out.duty_pct[0], out.duty_pct[1], out.rpm[0], out.rpm[1]);
            } else {
                ESP_LOGI(TAG, "st=%u flt=0x%02X duty=%u/%u rpm=%u/%u temp=%s%d.%dC",
                         out.run_state, out.fault_bits, out.duty_pct[0], out.duty_pct[1],
                         out.rpm[0], out.rpm[1], (out.temp_x10 < 0) ? "-" : "", t_abs / 10,
                         t_abs % 10);
            }
        }

#if defined(CONFIG_ESP_TASK_WDT_EN)
        (void)esp_task_wdt_reset();
#endif
        vTaskDelayUntil(&last_wake, period);
    }
}

void app_main(void)
{
    log_build_profile();

    esp_err_t err = cooler_hal_init(&HAL_CFG);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "HAL 初始化失败: %s，停在此处", esp_err_to_name(err));
        vTaskDelay(portMAX_DELAY);
    }

    err = apply_boot_duty();
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "上电安全占空比设置失败: %s", esp_err_to_name(err));
    }

    control_config_init(resolve_dev_id());

    s_frame_queue = xQueueCreate(8, sizeof(cooler_frame_t));
    if (s_frame_queue == NULL) {
        ESP_LOGE(TAG, "命令队列创建失败");
    }

#if defined(CONFIG_COOLER_BENCH_SELFTEST)
    cooler_bench_run(); /* 不返回 */
#endif

    /* 先起控制任务，保证链路初始化（Wi-Fi 可能较慢）期间状态机仍在跑 */
    if (xTaskCreate(control_task, "control", CONTROL_TASK_STACK, NULL, CONTROL_TASK_PRIO, NULL) !=
        pdPASS) {
        ESP_LOGE(TAG, "控制任务创建失败");
        vTaskDelay(portMAX_DELAY);
    }

    if (s_frame_queue != NULL) {
        const esp_err_t link_err = cooler_link_start(on_link_frame, NULL);
        if (link_err != ESP_OK) {
            ESP_LOGW(TAG, "链路未启动: %s（仅本地兜底）", esp_err_to_name(link_err));
        }
    }
    ESP_LOGI(TAG, "控制任务 + 链路就绪（等待上位机 PING / SET_OUTPUT）");

    while (true) {
        vTaskDelay(pdMS_TO_TICKS(1000));
    }
}
