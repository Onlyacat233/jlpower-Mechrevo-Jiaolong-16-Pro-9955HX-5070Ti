/*
 * UART 二进制链路：用于没有原生 USB-Serial-JTAG 的板子（例如只有 CH340 的 C3）。
 *
 * 注意：开启后 UART 口被协议独占，控制台必须关闭或改到别的口
 * （推荐 CONFIG_ESP_CONSOLE_NONE=y），否则日志会和二进制帧混在一起。
 */
#include "cooler_link.h"
#include "cooler_link_internal.h"

#include <string.h>

#include "driver/uart.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"

static const char *TAG = "link.uart";

#define UART_LINK_PORT ((uart_port_t)CONFIG_COOLER_UART_PORT)
#define UART_LINK_BAUD CONFIG_COOLER_UART_BAUD
#define UART_RX_TASK_STACK 3072
#define UART_RX_TASK_PRIO 5
#define UART_RX_BUF 256
#define UART_RX_MAX_FRAMES 12
#define UART_TX_TIMEOUT_MS 50

static cooler_link_frame_cb_t s_on_frame;
static void *s_on_frame_ctx;
static SemaphoreHandle_t s_tx_mutex;
static bool s_started;

static void uart_rx_task(void *arg)
{
    (void)arg;

    cooler_parser_t parser;
    cooler_parser_init(&parser);

    uint8_t buf[UART_RX_BUF];
    cooler_frame_t frames[UART_RX_MAX_FRAMES];

    while (true) {
        const int read = uart_read_bytes(UART_LINK_PORT, buf, sizeof(buf), pdMS_TO_TICKS(50));
        if (read <= 0) {
            continue;
        }

        const size_t count =
            cooler_parser_push(&parser, buf, (size_t)read, frames, UART_RX_MAX_FRAMES);
        if (parser.dropped_frames != 0u) {
            ESP_LOGW(TAG, "解析器丢弃 %u 帧", (unsigned)parser.dropped_frames);
            parser.dropped_frames = 0;
        }

        for (size_t i = 0; i < count; i++) {
            if (!cooler_frame_ver_ok(frames[i].ver)) {
                continue;
            }
            if (s_on_frame != NULL) {
                s_on_frame(&frames[i], s_on_frame_ctx);
            }
        }
    }
}

esp_err_t cooler_link_uart_start(cooler_link_frame_cb_t on_frame, void *ctx)
{
    if (s_started) {
        return ESP_ERR_INVALID_STATE;
    }

    const uart_config_t config = {
        .baud_rate = UART_LINK_BAUD,
        .data_bits = UART_DATA_8_BITS,
        .parity = UART_PARITY_DISABLE,
        .stop_bits = UART_STOP_BITS_1,
        .flow_ctrl = UART_HW_FLOWCTRL_DISABLE,
        .source_clk = UART_SCLK_DEFAULT,
    };

    esp_err_t err = uart_driver_install(UART_LINK_PORT, UART_RX_BUF * 2, UART_RX_BUF * 2, 0, NULL, 0);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "uart_driver_install: %s", esp_err_to_name(err));
        return err;
    }
    err = uart_param_config(UART_LINK_PORT, &config);
    if (err == ESP_OK) {
        err = uart_set_pin(UART_LINK_PORT, CONFIG_COOLER_UART_TX_GPIO, CONFIG_COOLER_UART_RX_GPIO,
                           UART_PIN_NO_CHANGE, UART_PIN_NO_CHANGE);
    }
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "uart 配置失败: %s", esp_err_to_name(err));
        (void)uart_driver_delete(UART_LINK_PORT);
        return err;
    }

    s_tx_mutex = xSemaphoreCreateMutex();
    if (s_tx_mutex == NULL) {
        (void)uart_driver_delete(UART_LINK_PORT);
        return ESP_ERR_NO_MEM;
    }

    s_on_frame = on_frame;
    s_on_frame_ctx = ctx;
    s_started = true;

    if (xTaskCreate(uart_rx_task, "uart_rx", UART_RX_TASK_STACK, NULL, UART_RX_TASK_PRIO, NULL) !=
        pdPASS) {
        s_started = false;
        s_on_frame = NULL;
        vSemaphoreDelete(s_tx_mutex);
        s_tx_mutex = NULL;
        (void)uart_driver_delete(UART_LINK_PORT);
        return ESP_ERR_NO_MEM;
    }

    ESP_LOGI(TAG, "UART 链路已启动: UART%d TX=%d RX=%d %d baud", CONFIG_COOLER_UART_PORT,
             CONFIG_COOLER_UART_TX_GPIO, CONFIG_COOLER_UART_RX_GPIO, UART_LINK_BAUD);
    return ESP_OK;
}

esp_err_t cooler_link_uart_send_raw(const uint8_t *frame, size_t len)
{
    if (!s_started || s_tx_mutex == NULL || frame == NULL || len == 0) {
        return ESP_ERR_INVALID_ARG;
    }

    (void)xSemaphoreTake(s_tx_mutex, portMAX_DELAY);
    const int written = uart_write_bytes(UART_LINK_PORT, frame, len);
    (void)xSemaphoreGive(s_tx_mutex);

    return (written == (int)len) ? ESP_OK : ESP_ERR_TIMEOUT;
}
