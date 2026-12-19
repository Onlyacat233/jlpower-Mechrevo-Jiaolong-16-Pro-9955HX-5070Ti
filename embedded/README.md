# cooler_node · 外置散热器多节点 PWM 控制固件

同一份 ESP-IDF 工程，通过 `Kconfig` 编译期切换两种独立节点：

| 角色 | Kconfig 宏 | `DEV_TYPE` | 硬件 |
| :--- | :--- | :--- | :--- |
| 压风式底座 | `CONFIG_NODE_ROLE_BLOWER` | `0x01` | 2 × 12032 12 V 4-pin PWM 风扇 |
| 全铜 240 水冷外机 | `CONFIG_NODE_ROLE_WATER` | `0x02` | CH0 水泵 / CH1 冷排扇 + 10K NTC 水温 |

- 芯片：ESP32-S3（主选，Tach 用硬件 PCNT）、ESP32-C3（备选，Tach 用 GPIO 边沿中断）。
- 通信：USB-Serial-JTAG 二进制帧（`/dev/ttyACM*`）；无原生 USB 的板子可选 UART 链路；可选 Wi-Fi UDP（默认关闭）。
- 协议：`SOF 0xAA55 / VER / SEQ / CMD / LEN / PAYLOAD / CRC-8/MAXIM`，与上位机
  [`jlpower_cooler_bridge.py`](../tools/cooler-pwm-bridge/jlpower_cooler_bridge.py) 严格对齐。

设计细节与已确认约定见 [docs/00-设计确认.md](docs/00-设计确认.md)；
上板记录与板卡 flash 问题见 [docs/04-上板记录.md](docs/04-上板记录.md)。

## 环境

- ESP-IDF **v6.1.1**（本机：`/home/NekoMiao/SDK/espressif/v6.1.1/esp-idf`）
- 主机侧协议单测只需要 `cc` / `make`，不需要 IDF。

## 快速开始

```bash
cd embedded

# 1. 协议层主机单测（秒级，不碰硬件）
make -C test

# 2. 构建全部四组合 {s3,c3} × {blower,water}
./tools/build_matrix.sh

# 3. 只构建一个组合
. /home/NekoMiao/SDK/espressif/v6.1.1/esp-idf/export.sh
idf.py -B build/water-esp32s3 \
  -D SDKCONFIG=$PWD/build/water-esp32s3/sdkconfig \
  -D "SDKCONFIG_DEFAULTS=$PWD/sdkconfig.defaults;$PWD/roles/water.defaults" \
  set-target esp32s3 build

# 4. 烧录 + 看日志（日志走 UART0，二进制协议走 USB-Serial-JTAG）
idf.py -B build/water-esp32s3 -p /dev/ttyUSB0 flash monitor
```

> 每个角色/芯片组合使用独立 `build/<role>-<target>/` 与独立 `sdkconfig`。
> 不要用 `idf.py set-target` 直接切角色——它会重新生成 `sdkconfig`，把角色选择冲掉。

## 角色与引脚

默认引脚（全部可在 `idf.py menuconfig` → `Cooler Node` 改）：

| 信号 | ESP32-S3 | ESP32-C3 |
| :--- | :--- | :--- |
| CH0 PWM（左扇 / 水泵） | GPIO4 | GPIO4 |
| CH1 PWM（右扇 / 冷排扇） | GPIO5 | GPIO5 |
| CH0 TACH | GPIO6 | GPIO6 |
| CH1 TACH | GPIO7 | GPIO7 |
| NTC ADC | GPIO1（`ADC1_CH0`） | GPIO3（`ADC1_CH3`） |

- PWM 25 kHz，默认 10-bit；`CONFIG_COOLER_PWM_INVERTED=y` 对应 1 kΩ + S8050/2N7002 反相开漏。
- Tach 按 2 脉冲/转换算：`RPM = Hz × 30`；未接通道上报 `0xFFFF`。
- NTC 未接上报 `-32768`；Tach/NTC 是否参与故障判定由 Kconfig 开关决定。

## 台架自检（没有风扇/水泵/NTC 也能验）

```bash
idf.py -B build/bench-s3 \
  -D SDKCONFIG=$PWD/build/bench-s3/sdkconfig \
  -D "SDKCONFIG_DEFAULTS=$PWD/sdkconfig.defaults;$PWD/roles/water.defaults;$PWD/roles/bench.defaults" \
  set-target esp32s3 build

idf.py -B build/bench-s3 -p /dev/ttyUSB0 flash monitor   # 日志走 UART0
```

单 USB 口（只有 USB-Serial-JTAG）的板子：把 `CONFIG_ESP_CONSOLE_USB_SERIAL_JTAG=y`
追加到 `roles/bench.defaults` 末尾再看日志；进入 Step 4 前务必去掉（协议要独占 USJ）。

自检会按 0/25/50/75/100% 扫两路占空比，并每档打印 `pulses/rpm/ntc mV`。

- Tach：把 `COOLER_BENCH_TACH_SIM_GPIO`（默认 10）跳线到 `GPIO6`/`GPIO7`，应看到 ~3600 RPM。
- PWM：万用表直流档量 PWM 脚，50% 时约 1.65 V、0% 时约 3.3 V（反相开漏）。
- NTC：NTC 脚接 3.3 V 看开路读数（≥3050 mV），接 GND 看 ≈0 mV。

## 与上位机联调

```bash
# 先确认串口是原生 USB（USB-Serial-JTAG），不是 UART 桥
ls /dev/ttyACM*
python3 ../tools/cooler-pwm-bridge/jlpower_cooler_bridge.py -p /dev/ttyACM0
```

## 当前状态

| 步骤 | 内容 | 状态 |
| :--- | :--- | :--- |
| Step 1 | 骨架 + Kconfig + `cooler_proto` + host 单测 + 四组合编译 | ✅ |
| Step 2 | `cooler_hal`：LEDC / PCNT / GPIO-ISR / ADC + 台架自检 | ✅ |
| Step 3 | `cooler_control`：状态机 / 钳位 / 堵转 / 心跳 / NTC 闭环 | ✅ |
| Step 4 | `cooler_link`：USB-Serial-JTAG 链路 + 上位机联调 | ✅ |
| Step 5 | Wi-Fi UDP（默认关）+ 文档验收 | ✅ |

> 上板验证：S3 完成水冷/压风两角色的启动、PING/HOST_AUTO/水泵钳位/心跳超时/恢复和真实桥联调；
> C3（无原生 USJ）用新增的 UART 链路完成同样验证，并确认 GPIO 中断 Tach 与 GPIO3/ADC1_CH3 初始化。
> 详见 [docs/04-上板记录.md](docs/04-上板记录.md) §7/§8。PWM 波形/真实 Tach 计数/NTC/UDP 仍需外设与仪器。
