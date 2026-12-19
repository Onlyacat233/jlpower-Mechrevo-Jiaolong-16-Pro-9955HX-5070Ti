/*
 * node_sim —— 主机侧节点模拟器（用于没有硬件时做上位机联调）
 *
 * 用 pty 模拟 USB-CDC：自己占用 /dev/ptmx 主端，打印从端路径；
 * 上位机 jlpower_cooler_bridge.py -p <从端路径> 即可完成
 * PING -> TELEMETRY -> SET_OUTPUT -> TELEMETRY 全链路验证。
 *
 * 只链接 cooler_proto / cooler_control，不依赖 ESP-IDF。
 */
#define _XOPEN_SOURCE 600 /* posix_openpt / grantpt / unlockpt / ptsname */
#define _DEFAULT_SOURCE 1

#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#include "cooler_control.h"
#include "cooler_proto.h"

static volatile sig_atomic_t g_stop;

static void on_signal(int signo)
{
    (void)signo;
    g_stop = 1;
}

static uint32_t now_ms(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint32_t)((uint64_t)ts.tv_sec * 1000ULL + (uint64_t)ts.tv_nsec / 1000000ULL);
}

static cooler_control_config_t sim_config(void)
{
    cooler_control_config_t cfg;
    memset(&cfg, 0, sizeof(cfg));
    cfg.dev_type = DEV_TYPE_WATER;
    cfg.dev_id = 0x3A;
    cfg.tick_ms = 100;
    cfg.telemetry_period_ms = 1000;
    cfg.heartbeat_ttl_ms = 10000;
    cfg.host_alive_ms = 30000;
    cfg.pump_min_duty = 45;
    cfg.pump_fallback_duty = 70;
    cfg.rad_no_ntc_duty = 55;
    cfg.blower_fallback_duty = 45;
    cfg.rad_loop_min_duty = 30;
    cfg.ppr = 2;
    cfg.stall_duty_pct = 30;
    cfg.stall_timeout_ms = 3000;
    cfg.tach_absent_ms = 3000;
    cfg.tach_absent_duty = 10;
    cfg.tach_enabled_mask = 0x03;
    cfg.ntc_enabled = true;
    cfg.ntc_beta = 3950;
    cfg.ntc_r25_ohm = 10000;
    cfg.ntc_series_ohm = 10000;
    cfg.ntc_vref_mv = 3300;
    cfg.ntc_open_mv = 3050;
    cfg.ntc_short_mv = 20;
    cfg.ntc_min_x10 = -200;
    cfg.ntc_max_x10 = 1250;
    cfg.water_fault_x10 = 550;
    cfg.water_clear_x10 = 500;
    cfg.sensor_absent_ok = true;
    return cfg;
}

int main(void)
{
    int master = posix_openpt(O_RDWR | O_NOCTTY);
    if (master < 0) {
        perror("posix_openpt");
        return 1;
    }
    if (grantpt(master) != 0 || unlockpt(master) != 0) {
        perror("grantpt/unlockpt");
        return 1;
    }
    const char *slave = ptsname(master);
    if (slave == NULL) {
        perror("ptsname");
        return 1;
    }
    printf("%s\n", slave);
    fflush(stdout);

    (void)fcntl(master, F_SETFL, fcntl(master, F_GETFL, 0) | O_NONBLOCK);
    signal(SIGTERM, on_signal);
    signal(SIGINT, on_signal);

    const cooler_control_config_t cfg = sim_config();
    cooler_control_t control;
    cooler_control_init(&control, &cfg, now_ms());

    cooler_parser_t parser;
    cooler_parser_init(&parser);

    cooler_control_output_t out;
    memset(&out, 0, sizeof(out));

    unsigned ping_count = 0;
    unsigned set_output_count = 0;
    unsigned host_auto_count = 0;
    unsigned telemetry_count = 0;
    uint8_t host_auto_duty0 = 0;
    uint8_t host_auto_duty1 = 0;
    uint8_t exit_duty0 = 0;
    uint8_t exit_duty1 = 0;
    const uint32_t start_ms = now_ms();
    uint32_t next_tick_ms = start_ms;

    while (!g_stop) {
        uint8_t buf[256];
        const ssize_t n = read(master, buf, sizeof(buf));
        if (n > 0) {
            cooler_frame_t frames[37];
            const size_t got = cooler_parser_push(&parser, buf, (size_t)n, frames, 37);
            for (size_t i = 0; i < got; i++) {
                if (!cooler_frame_ver_ok(frames[i].ver)) {
                    continue;
                }
                if (frames[i].cmd == CMD_PING_INFO) {
                    ping_count++;
                } else if (frames[i].cmd == CMD_SET_OUTPUT) {
                    cmd_set_output_t cmd;
                    if (cooler_set_output_decode(frames[i].payload, frames[i].len, &cmd)) {
                        set_output_count++;
                        if (cmd.mode == MODE_HOST_AUTO) {
                            host_auto_count++;
                            if (cmd.duty[0] != DUTY_KEEP) {
                                host_auto_duty0 = cmd.duty[0];
                            }
                            if (cmd.duty[1] != DUTY_KEEP) {
                                host_auto_duty1 = cmd.duty[1];
                            }
                        } else {
                            exit_duty0 = cmd.duty[0];
                            exit_duty1 = cmd.duty[1];
                        }
                    }
                }
                (void)cooler_control_on_frame(&control, &frames[i], now_ms());
            }
        }

        const uint32_t now = now_ms();
        if ((int32_t)(now - next_tick_ms) >= 0) {
            next_tick_ms += cfg.tick_ms;
            cooler_control_input_t in;
            memset(&in, 0, sizeof(in));
            in.now_ms = now;
            in.tach_pulses[0] = 0;
            in.tach_pulses[1] = 0;
            in.ntc_mv = -1; /* 模拟未接 NTC */

            cooler_control_tick(&control, &in, &out);

            if (out.telemetry_due && out.host_alive) {
                rsp_telemetry_t tel;
                cooler_control_pack_telemetry(&control, &out, &tel);
                uint8_t payload[COOLER_TELEMETRY_LEN];
                cooler_telemetry_encode(&tel, payload);

                uint8_t frame[COOLER_MAX_FRAME];
                const size_t frame_len =
                    cooler_frame_encode(telemetry_count & 0xFFu, CMD_TELEMETRY, payload,
                                        sizeof(payload), frame, sizeof(frame));
                if (frame_len > 0 && write(master, frame, frame_len) == (ssize_t)frame_len) {
                    telemetry_count++;
                }
            }
        }

        if (now - start_ms > 60000u) {
            break;
        }
        usleep(2000);
    }

    fprintf(stderr,
            "stats: ping=%u set_output=%u telem=%u mode=%u duty=%u/%u "
            "ha_count=%u ha_duty=%u/%u exit_duty=%u/%u\n",
            ping_count, set_output_count, telemetry_count, control.host_mode, out.duty_pct[0],
            out.duty_pct[1], host_auto_count, host_auto_duty0, host_auto_duty1, exit_duty0,
            exit_duty1);
    return 0;
}
