# 嵌入式 ESP-IDF 开发会话交接提示词（直接复制使用）

```text
请帮我基于 ESP-IDF（v5.x）开发一套“外置散热器多节点 PWM 控制固件”，同一套工程通过 `Kconfig` 编译宏切换两种独立节点角色：
- `CONFIG_NODE_ROLE_BLOWER`（`DEV_TYPE = 0x01`，压风式底座，2×12032 12V 4-pin PWM 风扇）
- `CONFIG_NODE_ROLE_WATER`（`DEV_TYPE = 0x02`，全铜 240 水冷外机，CH0=12V 4-pin 水泵，CH1=12V 4-pin 冷排扇 + 10K NTC 水温）

我是单片机开发者，请先和我确认工程目录结构、组件划分与引脚/菜单配置，再分步实现，不要一次性写太复杂的黑盒代码，遇到更好的实现方式请和我商量。

## 1. 目标芯片与引脚分配
默认支持 `ESP32-S3`（主选，Tach 用硬件 `PCNT`）和 `ESP32-C3`（备选，Tach 用 GPIO 边沿中断 + `esp_timer`）：
- `CH0 PWM`（左扇 / 水泵）：`GPIO 4`（LEDC 25 kHz，8-bit 或 10-bit；外接 `1kΩ` + `S8050`/`2N7002` 反相开漏，需支持 `PWM_INVERTED` 配置）
- `CH1 PWM`（右扇 / 冷排扇）：`GPIO 5`（同上）
- `CH0 TACH`（左扇 / 水泵测速）：`GPIO 6`（10kΩ 上拉到 3.3V，2 脉冲/转：`RPM = Hz * 30`）
- `CH1 TACH`（右扇 / 冷排扇测速）：`GPIO 7`（同上；若未接测速或超时无脉冲可配置返回 `0xFFFF`）
- `NTC ADC`（仅水冷水温）：S3 用 `GPIO 1` (`ADC1_CH0`)，C3 用 `GPIO 3` (`ADC1_CH3`)；`3.3V -> 10kΩ -> ADC -> 10K B3950 NTC -> GND`；未接传感器时返回 `-32768` (`0x8000`)

## 2. 通信方式与统一二进制协议（小端序，CRC-8/MAXIM）
上位机（Linux `jlpower_cooler_bridge.py`）已实现，必须严格对齐以下帧格式（先跑通 USB-CDC / USB-Serial-JTAG，并预留同一套帧解析器给 Wi-Fi UDP 切换）：

帧格式：
`SOF(2B: 0xAA 0x55) | VER_FLAGS(1B: 0x01) | SEQ(1B) | CMD(1B) | LEN(1B, 0..32) | PAYLOAD(LEN B) | CRC8(1B)`
- `CRC8` 为 **CRC-8/MAXIM**（多项式 `0x31` / 反射 `0x8C`，初值 `0x00`，输入输出反射，XorOut `0x00`；校验范围 `VER_FLAGS .. PAYLOAD 末尾`，不含 `SOF`；标准测试 `"123456789"` -> `0xA1`）。

命令字：
1. `CMD = 0x01` (`PING_INFO`, `LEN = 0`)：收到后立即回复一帧 `0x82`。
2. `CMD = 0x02` (`SET_OUTPUT`, `LEN = 6`)：
   ```c
   typedef struct __attribute__((packed)) {
       uint8_t mode;     // 0=HOST_AUTO, 1=LOCAL_FALLBACK, 2=MANUAL_TEST
       uint8_t ttl_sec;  // 心跳超时(秒), 0=默认10s
       uint8_t duty[4];  // 0..100 (%), 0xFF=保持不变
   } cmd_set_output_t;
   ```
3. `CMD = 0x82` (`TELEMETRY`, `LEN = 18`，1Hz 定时上报 + 收到 `0x01`/`0x02` 立即回复)：
   ```c
   typedef struct __attribute__((packed)) {
       uint8_t  dev_type;    // 0x01=BLOWER, 0x02=WATER
       uint8_t  dev_id;      // eFuse MAC 末字节
       uint8_t  run_state;   // 0=HOST_CTRL, 1=LOCAL_FALLBACK, 2=FAULT_SAFE
       uint8_t  fault_bits;  // bit0: CH0 0 RPM堵转, bit1: CH1异常, bit2: 心跳曾超时, bit3: NTC异常或水温>55℃
       uint8_t  duty[4];     // 当前实际生效占空比 (0..100)
       uint16_t rpm[4];      // 实测 RPM (未接通道填 0xFFFF)
       int16_t  temp_x10;    // 水温 0.1℃ (未接填 -32768)
   } rsp_telemetry_t;
   ```

## 3. 安全硬底线
- `NODE_WATER` 下：`HOST_AUTO` 与 `LOCAL_FALLBACK` 模式对 `CH0`（水泵）硬钳位 **最低 `45%`**；心跳超时（默认 10s）后水泵拉到 `70%`，冷排扇按本地 NTC 水温闭环调速（无 NTC 时 `55%`）；若 `CH0` 占空比 `>= 30%` 且连续 3 秒 `0 RPM`（且非 `0xFFFF` 未接线状态），置 `fault_bits |= 0x01`。
- `NODE_BLOWER` 下：心跳超时后回退到 `45%` 静音占空比。
```
