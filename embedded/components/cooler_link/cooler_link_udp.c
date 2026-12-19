/*
 * Wi-Fi UDP 链路：与 USB 使用完全相同的二进制帧。
 *
 * 设计要点：
 *  - `cooler_link_udp_start()` 只做一次性初始化并立即返回（不等 IP）；
 *  - 独立任务等待 GOT_IP 后创建/绑定 socket，断线后关闭并等待重连；
 *  - 收到第一包后记住对端地址，遥测发回该地址；
 *  - UDP 无连接、无认证，仅建议在可信内网使用。
 */
#include "cooler_link.h"
#include "cooler_link_internal.h"

#include <errno.h>
#include <string.h>

#include "esp_event.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "lwip/inet.h"
#include "lwip/sockets.h"
#include "nvs_flash.h"

static const char *TAG = "link.udp";

#define WIFI_UP_BIT BIT0
#define UDP_RX_TASK_STACK 4096
#define UDP_RX_TASK_PRIO 4
#define UDP_RX_BUF 256
#define UDP_RX_MAX_FRAMES 37 /* 256B / 最小 7B 帧 = 36，留 1 余量 */
#define UDP_RCV_TIMEOUT_US 100000
#define UDP_LOG_INTERVAL_MS 5000

static EventGroupHandle_t s_events;
static cooler_link_frame_cb_t s_on_frame;
static void *s_on_frame_ctx;
static SemaphoreHandle_t s_mutex;
static cooler_parser_t s_parser;
static int s_sock = -1;
static struct sockaddr_in s_peer;
static bool s_have_peer;
static bool s_started;
static bool s_handlers_registered;
static TickType_t s_last_log;

static bool log_allowed(void)
{
    const TickType_t now = xTaskGetTickCount();
    TickType_t prev = __atomic_load_n(&s_last_log, __ATOMIC_RELAXED);
    if ((now - prev) < pdMS_TO_TICKS(UDP_LOG_INTERVAL_MS)) {
        return false;
    }
    return __atomic_compare_exchange_n(&s_last_log, &prev, now, false, __ATOMIC_RELAXED,
                                       __ATOMIC_RELAXED);
}

static void wifi_event_handler(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    (void)arg;

    if (s_events == NULL) {
        return;
    }

    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_START) {
        (void)esp_wifi_connect();
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        xEventGroupClearBits(s_events, WIFI_UP_BIT);
        if (log_allowed()) {
            ESP_LOGW(TAG, "Wi-Fi 断开，重连中");
        }
        (void)esp_wifi_connect();
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        const ip_event_got_ip_t *event = (const ip_event_got_ip_t *)data;
        ESP_LOGI(TAG, "got ip: " IPSTR, IP2STR(&event->ip_info.ip));
        xEventGroupSetBits(s_events, WIFI_UP_BIT);
    }
}

static void unregister_handlers(void)
{
    if (!s_handlers_registered) {
        return;
    }
    (void)esp_event_handler_unregister(WIFI_EVENT, ESP_EVENT_ANY_ID, wifi_event_handler);
    (void)esp_event_handler_unregister(IP_EVENT, IP_EVENT_STA_GOT_IP, wifi_event_handler);
    s_handlers_registered = false;
}


static esp_err_t wifi_init_once(void)
{
    esp_err_t err = nvs_flash_init();
    if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        (void)nvs_flash_erase();
        err = nvs_flash_init();
    }
    if (err != ESP_OK && err != ESP_ERR_INVALID_STATE) {
        return err;
    }

    err = esp_netif_init();
    if (err != ESP_OK && err != ESP_ERR_INVALID_STATE) {
        return err;
    }
    err = esp_event_loop_create_default();
    if (err != ESP_OK && err != ESP_ERR_INVALID_STATE) {
        return err;
    }
    if (esp_netif_create_default_wifi_sta() == NULL) {
        ESP_LOGE(TAG, "创建默认 STA netif 失败");
        return ESP_FAIL;
    }

    wifi_init_config_t init_cfg = WIFI_INIT_CONFIG_DEFAULT();
    err = esp_wifi_init(&init_cfg);
    if (err != ESP_OK && err != ESP_ERR_INVALID_STATE) {
        return err;
    }

    const size_t ssid_len = strlen(CONFIG_COOLER_UDP_WIFI_SSID);
    const size_t pass_len = strlen(CONFIG_COOLER_UDP_WIFI_PASSWORD);

    wifi_config_t wifi_cfg;
    memset(&wifi_cfg, 0, sizeof(wifi_cfg));
    memcpy(wifi_cfg.sta.ssid, CONFIG_COOLER_UDP_WIFI_SSID, ssid_len);
    memcpy(wifi_cfg.sta.password, CONFIG_COOLER_UDP_WIFI_PASSWORD, pass_len);

    err = esp_wifi_set_mode(WIFI_MODE_STA);
    if (err != ESP_OK) {
        return err;
    }
    err = esp_wifi_set_config(WIFI_IF_STA, &wifi_cfg);
    if (err != ESP_OK) {
        return err;
    }

    /* 先注册 handler 再 start，才能接住 STA_START/GOT_IP */
    err = esp_event_handler_instance_register(WIFI_EVENT, ESP_EVENT_ANY_ID, wifi_event_handler,
                                              NULL, NULL);
    if (err != ESP_OK) {
        return err;
    }
    err = esp_event_handler_instance_register(IP_EVENT, IP_EVENT_STA_GOT_IP, wifi_event_handler,
                                              NULL, NULL);
    if (err != ESP_OK) {
        (void)esp_event_handler_unregister(WIFI_EVENT, ESP_EVENT_ANY_ID, wifi_event_handler);
        return err;
    }
    s_handlers_registered = true;

    err = esp_wifi_start();
    if (err != ESP_OK) {
        unregister_handlers();
        return err;
    }
    return ESP_OK;
}

static int udp_socket_get(void)
{
    int sock;
    (void)xSemaphoreTake(s_mutex, portMAX_DELAY);
    sock = s_sock;
    (void)xSemaphoreGive(s_mutex);
    return sock;
}

static bool udp_socket_open(void)
{
    const int sock = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
    if (sock < 0) {
        ESP_LOGE(TAG, "socket: errno=%d", errno);
        return false;
    }

    const struct sockaddr_in bind_addr = {
        .sin_family = AF_INET,
        .sin_addr.s_addr = htonl(INADDR_ANY),
        .sin_port = htons(CONFIG_COOLER_UDP_PORT),
    };
    if (bind(sock, (const struct sockaddr *)&bind_addr, sizeof(bind_addr)) != 0) {
        ESP_LOGE(TAG, "bind(%d): errno=%d", CONFIG_COOLER_UDP_PORT, errno);
        close(sock);
        return false;
    }

    const struct timeval timeout = {.tv_sec = 0, .tv_usec = UDP_RCV_TIMEOUT_US};
    if (setsockopt(sock, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout)) != 0) {
        /* 没有接收超时，断线时 RX 任务会卡在 recvfrom，直接视为打开失败 */
        ESP_LOGE(TAG, "setsockopt(SO_RCVTIMEO): errno=%d", errno);
        close(sock);
        return false;
    }

    cooler_parser_init(&s_parser);

    (void)xSemaphoreTake(s_mutex, portMAX_DELAY);
    s_sock = sock;
    s_have_peer = false;
    (void)xSemaphoreGive(s_mutex);

    ESP_LOGI(TAG, "UDP 监听端口 %d", CONFIG_COOLER_UDP_PORT);
    return true;
}

static void udp_socket_close(void)
{
    (void)xSemaphoreTake(s_mutex, portMAX_DELAY);
    if (s_sock >= 0) {
        close(s_sock);
        s_sock = -1;
    }
    s_have_peer = false;
    (void)xSemaphoreGive(s_mutex);
}

static void udp_handle_datagram(const uint8_t *data, size_t len, const struct sockaddr_in *src)
{
    (void)xSemaphoreTake(s_mutex, portMAX_DELAY);
    s_peer = *src;
    s_have_peer = true;
    (void)xSemaphoreGive(s_mutex);

    cooler_frame_t frames[UDP_RX_MAX_FRAMES];
    const size_t count = cooler_parser_push(&s_parser, data, len, frames, UDP_RX_MAX_FRAMES);
    if (s_parser.dropped_frames != 0u) {
        ESP_LOGW(TAG, "解析器丢弃 %u 帧（单包帧数超容量）", (unsigned)s_parser.dropped_frames);
        s_parser.dropped_frames = 0;
    }

    for (size_t i = 0; i < count; i++) {
        if (!cooler_frame_ver_ok(frames[i].ver)) {
            ESP_LOGD(TAG, "忽略版本不匹配帧 ver=0x%02X", frames[i].ver);
            continue;
        }
        if (s_on_frame != NULL) {
            s_on_frame(&frames[i], s_on_frame_ctx);
        }
    }
}

static void udp_rx_task(void *arg)
{
    (void)arg;

    uint8_t buf[UDP_RX_BUF];

    while (true) {
        (void)xEventGroupWaitBits(s_events, WIFI_UP_BIT, pdFALSE, pdTRUE, portMAX_DELAY);

        if (!udp_socket_open()) {
            vTaskDelay(pdMS_TO_TICKS(1000));
            continue;
        }

        while ((xEventGroupGetBits(s_events) & WIFI_UP_BIT) != 0) {
            const int sock = udp_socket_get();
            if (sock < 0) {
                break;
            }

            struct sockaddr_in src;
            socklen_t src_len = sizeof(src);
            const int n = recvfrom(sock, buf, sizeof(buf), 0, (struct sockaddr *)&src, &src_len);
            if (n == 0) {
                continue; /* 合法空 datagram */
            }
            if (n > 0) {
                udp_handle_datagram(buf, (size_t)n, &src);
                continue;
            }
            if (errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR) {
                continue;
            }

            if (log_allowed()) {
                ESP_LOGW(TAG, "recvfrom 失败: errno=%d", errno);
            }
            break;
        }

        udp_socket_close();
    }
}

esp_err_t cooler_link_udp_start(cooler_link_frame_cb_t on_frame, void *ctx)
{
    if (s_started) {
        return ESP_ERR_INVALID_STATE;
    }

    /* 先校验配置，避免注册 handler 之后才发现参数非法 */
    if (strlen(CONFIG_COOLER_UDP_WIFI_SSID) == 0 ||
        strlen(CONFIG_COOLER_UDP_WIFI_SSID) > sizeof(((wifi_config_t *)0)->sta.ssid) ||
        strlen(CONFIG_COOLER_UDP_WIFI_PASSWORD) > sizeof(((wifi_config_t *)0)->sta.password)) {
        ESP_LOGE(TAG, "Wi-Fi SSID/密码未配置或过长");
        return ESP_ERR_INVALID_ARG;
    }

    s_events = xEventGroupCreate();
    if (s_events == NULL) {
        return ESP_ERR_NO_MEM;
    }
    s_mutex = xSemaphoreCreateMutex();
    if (s_mutex == NULL) {
        vEventGroupDelete(s_events);
        s_events = NULL;
        return ESP_ERR_NO_MEM;
    }

    esp_err_t err = wifi_init_once();
    if (err != ESP_OK) {
        unregister_handlers();
        vSemaphoreDelete(s_mutex);
        vEventGroupDelete(s_events);
        s_mutex = NULL;
        s_events = NULL;
        return err;
    }

    s_on_frame = on_frame;
    s_on_frame_ctx = ctx;
    s_started = true;
    s_last_log = 0;

    if (xTaskCreate(udp_rx_task, "udp_rx", UDP_RX_TASK_STACK, NULL, UDP_RX_TASK_PRIO, NULL) !=
        pdPASS) {
        s_started = false;
        unregister_handlers();
        (void)esp_wifi_stop();
        (void)esp_wifi_deinit();
        vSemaphoreDelete(s_mutex);
        vEventGroupDelete(s_events);
        s_mutex = NULL;
        s_events = NULL;
        return ESP_ERR_NO_MEM;
    }

    ESP_LOGI(TAG, "UDP 链路已启动（异步等待 Wi-Fi）");
    return ESP_OK;
}

esp_err_t cooler_link_udp_send_raw(const uint8_t *frame, size_t len)
{
    if (!s_started) {
        return ESP_ERR_INVALID_STATE;
    }
    if (frame == NULL || len == 0) {
        return ESP_ERR_INVALID_ARG;
    }

    (void)xSemaphoreTake(s_mutex, portMAX_DELAY);
    if (s_sock < 0 || !s_have_peer) {
        (void)xSemaphoreGive(s_mutex);
        return ESP_ERR_NOT_FOUND;
    }
    const int sent = sendto(s_sock, frame, len, 0, (const struct sockaddr *)&s_peer,
                            sizeof(s_peer));
    (void)xSemaphoreGive(s_mutex);

    if (sent != (int)len) {
        if (log_allowed()) {
            ESP_LOGW(TAG, "sendto 失败: sent=%d errno=%d", sent, errno);
        }
        return ESP_ERR_TIMEOUT;
    }
    return ESP_OK;
}
