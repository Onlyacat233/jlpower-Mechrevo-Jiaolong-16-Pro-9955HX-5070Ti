#include "cooler_link.h"
#include "cooler_link_internal.h"

#include <string.h>

#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/task.h"
#include "sdkconfig.h"

static const char *TAG = "link";

#define LINK_TX_QUEUE_DEPTH 8
#define LINK_TX_TASK_STACK 3072
#define LINK_TX_TASK_PRIO 5
#define LINK_TX_FAIL_LOG_INTERVAL_MS 5000

typedef struct {
    uint8_t cmd;
    uint8_t len;
    uint8_t payload[COOLER_MAX_PAYLOAD];
} link_tx_item_t;

static QueueHandle_t s_tx_queue;
static TaskHandle_t s_tx_task;
static uint8_t s_seq;
static bool s_started;
static uint32_t s_queue_drop;

/* 当前只有本任务写 s_seq，顺序即入队顺序 */
static void link_tx_task(void *arg)
{
    (void)arg;

    link_tx_item_t item;
    uint8_t frame[COOLER_MAX_FRAME];
    TickType_t last_fail_log = 0;
    uint32_t tx_fail = 0;

    while (true) {
        if (xQueueReceive(s_tx_queue, &item, portMAX_DELAY) != pdTRUE) {
            continue;
        }

        const uint8_t seq = s_seq++;
        const size_t frame_len =
            cooler_frame_encode(seq, item.cmd, item.payload, item.len, frame, sizeof(frame));
        if (frame_len == 0) {
            continue;
        }

        esp_err_t result = ESP_ERR_NOT_SUPPORTED;
        bool any = false;

#if defined(CONFIG_COOLER_LINK_USB_JTAG)
        result = cooler_link_usb_send_raw(frame, frame_len);
        if (result == ESP_OK) {
            any = true;
        }
#endif

#if defined(CONFIG_COOLER_LINK_UART)
        {
            const esp_err_t err = cooler_link_uart_send_raw(frame, frame_len);
            if (err == ESP_OK) {
                any = true;
            } else if (!any) {
                result = err;
            }
        }
#endif

#if defined(CONFIG_COOLER_LINK_UDP)
        {
            const esp_err_t err = cooler_link_udp_send_raw(frame, frame_len);
            if (err == ESP_OK) {
                any = true;
            } else if (!any) {
                result = err;
            }
        }
#endif

        if (!any) {
            tx_fail++;
            const TickType_t now = xTaskGetTickCount();
            if ((now - last_fail_log) >= pdMS_TO_TICKS(LINK_TX_FAIL_LOG_INTERVAL_MS)) {
                last_fail_log = now;
                ESP_LOGW(TAG, "发送失败 %u 次: %s（队列丢弃 %u 条）", (unsigned)tx_fail,
                         esp_err_to_name(result),
                         (unsigned)__atomic_load_n(&s_queue_drop, __ATOMIC_RELAXED));
            }
        }
    }
}

esp_err_t cooler_link_start(cooler_link_frame_cb_t on_frame, void *ctx)
{
    if (s_started) {
        return ESP_ERR_INVALID_STATE;
    }

    /* 先把 TX 队列/任务建好，再启动 transport，避免“能收不能发”的半启动状态 */
    s_tx_queue = xQueueCreate(LINK_TX_QUEUE_DEPTH, sizeof(link_tx_item_t));
    if (s_tx_queue == NULL) {
        return ESP_ERR_NO_MEM;
    }
    if (xTaskCreate(link_tx_task, "link_tx", LINK_TX_TASK_STACK, NULL, LINK_TX_TASK_PRIO,
                    &s_tx_task) != pdPASS) {
        vQueueDelete(s_tx_queue);
        s_tx_queue = NULL;
        return ESP_ERR_NO_MEM;
    }

    s_seq = 0;
    s_queue_drop = 0;
    s_started = true;

    esp_err_t result = ESP_ERR_NOT_SUPPORTED;
    bool any = false;

#if defined(CONFIG_COOLER_LINK_USB_JTAG)
    result = cooler_link_usb_start(on_frame, ctx);
    if (result == ESP_OK) {
        any = true;
    } else {
        ESP_LOGW(TAG, "USB-Serial-JTAG 启动失败: %s", esp_err_to_name(result));
    }
#endif

#if defined(CONFIG_COOLER_LINK_UART)
    {
        const esp_err_t err = cooler_link_uart_start(on_frame, ctx);
        if (err == ESP_OK) {
            any = true;
        } else {
            ESP_LOGW(TAG, "UART 链路启动失败: %s", esp_err_to_name(err));
            if (!any) {
                result = err;
            }
        }
    }
#endif

#if defined(CONFIG_COOLER_LINK_UDP)
    {
        const esp_err_t err = cooler_link_udp_start(on_frame, ctx);
        if (err == ESP_OK) {
            any = true;
        } else {
            ESP_LOGW(TAG, "UDP 链路启动失败: %s", esp_err_to_name(err));
            if (!any) {
                result = err;
            }
        }
    }
#endif

    if (!any) {
        s_started = false;
        vTaskDelete(s_tx_task);
        s_tx_task = NULL;
        vQueueDelete(s_tx_queue);
        s_tx_queue = NULL;
        return result;
    }

    ESP_LOGI(TAG, "链路已启动（TX 队列深度 %d）", LINK_TX_QUEUE_DEPTH);
    return ESP_OK;
}

esp_err_t cooler_link_send(uint8_t cmd, const uint8_t *payload, size_t payload_len)
{
    if (!s_started || s_tx_queue == NULL) {
        return ESP_ERR_INVALID_STATE;
    }
    if (payload_len > COOLER_MAX_PAYLOAD || (payload_len > 0 && payload == NULL)) {
        return ESP_ERR_INVALID_ARG;
    }

    link_tx_item_t item;
    memset(&item, 0, sizeof(item));
    item.cmd = cmd;
    item.len = (uint8_t)payload_len;
    if (payload_len > 0) {
        memcpy(item.payload, payload, payload_len);
    }

    if (xQueueSend(s_tx_queue, &item, 0) != pdTRUE) {
        /* 队列满：丢最旧的一条，保证新遥测/回复不被旧数据堵住 */
        link_tx_item_t dropped;
        (void)xQueueReceive(s_tx_queue, &dropped, 0);
        (void)__atomic_fetch_add(&s_queue_drop, 1u, __ATOMIC_RELAXED);
        if (xQueueSend(s_tx_queue, &item, 0) != pdTRUE) {
            return ESP_ERR_NO_MEM;
        }
    }
    return ESP_OK;
}
