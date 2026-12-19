/*
 * 台架自检：不接风扇/水泵/NTC 也能验证 HAL 链路。
 *
 * 行为：
 *  - CH0/CH1 占空比按 0/25/50/75/100% 阶梯输出；
 *  - 每档结束打印脉冲数、RPM、NTC 毫伏；
 *  - 可选在 COOLER_BENCH_TACH_SIM_GPIO 上输出 Tach 方波，
 *    跳线接到 TACH 输入即可验证 PCNT（S3）/ GPIO ISR（C3）。
 */
#pragma once

#include "sdkconfig.h"

#if defined(CONFIG_COOLER_BENCH_SELFTEST)

/* 永不返回 */
__attribute__((noreturn)) void cooler_bench_run(void);

#endif /* CONFIG_COOLER_BENCH_SELFTEST */
