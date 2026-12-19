# 外置散热器单片机 + `jlpower` 多节点温控桥接（压风 + 水冷独立/协同）

让笔记本通过 **USB-CDC 串口** 或 **Wi-Fi UDP** 连接外置 `12V 四线 PWM` 散热节点（**压风底座 `0x01`** 与 **全铜水冷 `0x02`** 可单独运行，也可同时在线协同工作），随 `jlpower` 档位（`silent` / `office` / `game` / `ai`）与 CPU/GPU/水温自动调速。

---

## 1. 硬件接线与引脚（`ESP32-S3` / `ESP32-C3`）

12V 4 线风扇/水泵蓝线（PWM）内部通常上拉到 `+5V`，强烈建议串一颗 **NPN 三极管（`S8050` / `2N2222`）或 NMOS（`2N7002`）** 做反相开漏隔离；`Tach` 测速线通过 `10kΩ` 上拉到 `3.3V` 接入 GPIO。

| 信号 | `ESP32-S3` | `ESP32-C3` | 说明 |
| :--- | :--- | :--- | :--- |
| `CH0 PWM`（左扇 / 水泵） | `GPIO 4` | `GPIO 4` | `1kΩ` + `S8050`/`2N7002` 开漏，`25 kHz` |
| `CH1 PWM`（右扇 / 冷排扇） | `GPIO 5` | `GPIO 5` | `1kΩ` + `S8050`/`2N7002` 开漏，`25 kHz` |
| `CH0 TACH`（左扇 / 水泵） | `GPIO 6` | `GPIO 6` | `10kΩ` 上拉到 `3.3V`（`RPM = Hz × 30`） |
| `CH1 TACH`（右扇 / 冷排扇） | `GPIO 7` | `GPIO 7` | `10kΩ` 上拉到 `3.3V` |
| `NTC ADC`（水冷水温） | `GPIO 1` (`ADC1_CH0`) | `GPIO 3` (`ADC1_CH3`) | `3.3V ─ 10kΩ ─┬─ GPIO`；`10K B3950 NTC ─ GND` |

---

## 2. 统一二进制协议（`CRC-8/MAXIM`，小端序）

```text
+---------+-----------+-----+-----+-----+-------------------+--------+
| SOF (2) | VER_FLAGS | SEQ | CMD | LEN | PAYLOAD (0..32 B) | CRC8   |
| 0xAA 55 | 0x01      | u8  | u8  | u8  | 见命令定义        | u8     |
+---------+-----------+-----+-----+-----+-------------------+--------+
          └────────── CRC-8/MAXIM 校验范围 (不含 SOF) ──────┘
```

- `CMD = 0x01` (`PING_INFO`, `LEN=0`)：上位机查询设备身份，MCU 立即回复 `0x82`。
- `CMD = 0x02` (`SET_OUTPUT`, `LEN=6`)：`<BB4B>` → `mode, ttl_sec, duty[4]`（`0..100` 或 `0xFF` 保持）。
- `CMD = 0x82` (`TELEMETRY`, `LEN=18`)：`<BBBB4B4Hh>` → `dev_type, dev_id, run_state, fault_bits, duty[4], rpm[4], temp_x10`（未接 Tach 填 `0xFFFF`，未接 NTC 填 `-32768`）。

---

## 3. Linux 主机端联调与运行

宿主脚本 [jlpower_cooler_bridge.py](jlpower_cooler_bridge.py) 仅用 Python 3 标准库（零第三方依赖），严格遵守 `AGENTS.md`（先查 `power_state == 'D0'` 再调 `nvidia-smi`、复用 `/run/jlpower/hud_*.txt`、缓存 `k10temp` 路径）。

```bash
# 1. 不插单片机干跑测试（同时预览压风与水冷目标占空比）
python3 /home/NekoMiao/SingleSession/jiaolong-power/tools/cooler-pwm-bridge/jlpower_cooler_bridge.py --dry-run --once

# 2. 自动发现所有在线 USB-CDC 串口节点（单节点或压风+水冷双节点）
python3 /home/NekoMiao/SingleSession/jiaolong-power/tools/cooler-pwm-bridge/jlpower_cooler_bridge.py

# 3. 手动指定串口 + Wi-Fi UDP 节点
python3 /home/NekoMiao/SingleSession/jiaolong-power/tools/cooler-pwm-bridge/jlpower_cooler_bridge.py -p /dev/ttyACM0 --udp 192.168.1.50:9000

# 4. 兼容旧版单路 ASCII 固件
python3 /home/NekoMiao/SingleSession/jiaolong-power/tools/cooler-pwm-bridge/jlpower_cooler_bridge.py --protocol ascii
```

### 协同与保护策略
- **单水冷在线**：水泵硬钳位 `>= 45%`，按 `jlpower` 档位与 `NTC` 水温平滑调速；检测到水泵 `0 RPM` 堵转（`fault_bits & 0x01`）时桌面弹窗告警并自动执行 `jlpower silent`（可用 `--no-auto-fallback` 关闭）。
- **压风 + 水冷双开协同**：芯片与水温未达高负载阈值（`< 78℃` 且水温 `< 38℃`）时，压风自动降为 `20%–32%` 低噪扫风兼顾 VRM/SSD；高负载时自动协同拉高补压。

---

## 4. 嵌入式固件交接提示词

见 [EMBEDDED_PROMPT.md](EMBEDDED_PROMPT.md)，可直接复制给独立的 `ESP-IDF` 开发会话使用。
