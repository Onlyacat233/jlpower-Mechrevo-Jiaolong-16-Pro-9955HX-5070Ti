#include "cooler_link.h"
#include "cooler_link_internal.h"

#include <string.h>

#include "driver/usb_serial_jtag.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"

static const char *TAG = "link.usb";

#define LINK_RX_TASK_STACK 3072
#define LINK_RX_TASK_PRIO 5
#define LINK_RX_CHUNK 64
#define LINK_RX_MAX_FRAMES 12 /* 64B 读最多 9 帧，加上跨 chunk 收尾最坏 10，留余量 */
#define LINK_TX_TIMEOUT_MS 50

static cooler_link_frame_cb_t s_on_frame;
static void *s_on_frame_ctx;
static SemaphoreHandle_t s_tx_mutex;
static bool s_started;

static void link_rx_task(void *arg)
{
    (void)arg;

    cooler_parser_t parser;
    cooler_parser_init(&parser);

    uint8_t chunk[LINK_RX_CHUNK];
    cooler_frame_t frames[LINK_RX_MAX_FRAMES];

    while (true) {
        const int read = usb_serial_jtag_read_bytes(chunk, sizeof(chunk), pdMS_TO_TICKS(50));
        if (read <= 0) {
            continue;
        }

        const size_t count =
            cooler_parser_push(&parser, chunk, (size_t)read, frames, LINK_RX_MAX_FRAMES);
        if (parser.dropped_frames != 0u) {
            ESP_LOGW(TAG, "解析器丢弃 %u 帧（单次读取帧数超容量）",
                     (unsigned)parser.dropped_frames);
            parser.dropped_frames = 0;
        }

        for (size_t i = 0; i < count; i++) {
            if (!cooler_frame_ver_ok(frames[i].ver)) {
                ESP_LOGD(TAG, "忽略版本不匹配的帧 ver=0x%02X", frames[i].ver);
                continue;
            }
            if (s_on_frame != NULL) {
                s_on_frame(&frames[i], s_on_frame_ctx);
            }
        }
    }
}

esp_err_t cooler_link_usb_start(cooler_link_frame_cb_t on_frame, void *ctx)
{
    if (s_started) {
        return ESP_ERR_INVALID_STATE;
    }

    usb_serial_jtag_driver_config_t config = USB_SERIAL_JTAG_DRIVER_CONFIG_DEFAULT();
    config.tx_buffer_size = 256;
    config.rx_buffer_size = 256;

    esp_err_t err = usb_serial_jtag_driver_install(&config);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "usb_serial_jtag_driver_install: %s", esp_err_to_name(err));
        return err;
    }

    s_tx_mutex = xSemaphoreCreateMutex();
    if (s_tx_mutex == NULL) {
        (void)usb_serial_jtag_driver_uninstall();
        return ESP_ERR_NO_MEM;
    }

    s_on_frame = on_frame;
    s_on_frame_ctx = ctx;
    s_started = true;

    if (xTaskCreate(link_rx_task, "usj_rx", LINK_RX_TASK_STACK, NULL, LINK_RX_TASK_PRIO, NULL) !=
        pdPASS) {
        ESP_LOGE(TAG, "创建 USB 接收任务失败");
        s_started = false;
        s_on_frame = NULL;
        s_on_frame_ctx = NULL;
        vSemaphoreDelete(s_tx_mutex);
        s_tx_mutex = NULL;
        (void)usb_serial_jtag_driver_uninstall();
        return ESP_ERR_NO_MEM;
    }

    ESP_LOGI(TAG, "USB-Serial-JTAG 链路已启动");
    return ESP_OK;
}

esp_err_t cooler_link_usb_send_raw(const uint8_t *frame, size_t len)
{
    if (!s_started || s_tx_mutex == NULL || frame == NULL || len == 0) {
        return ESP_ERR_INVALID_ARG;
    }

    (void)xSemaphoreTake(s_tx_mutex, portMAX_DELAY);
    const int written = usb_serial_jtag_write_bytes(frame, len, pdMS_TO_TICKS(LINK_TX_TIMEOUT_MS));
    (void)xSemaphoreGive(s_tx_mutex);

    if (written != (int)len) {
        return ESP_ERR_TIMEOUT;
    }
    return ESP_OK;
}
