# jiaolong-power (`jlpower`)

面向 **机械革命 蛟龙 16 Pro 2025（MECHREVO X6xR55xK / Ryzen 9 9955HX / RTX 5070 Ti Laptop，同方模具）** 的 Linux（Arch Linux + KDE Plasma 6）功耗与硬件控制套件。

这个项目的目标很单纯：在 Linux 下接管原本只有 Windows 控制中心才能做的功能，同时**尽量保留机身原有硬件逻辑**——不抢物理性能按键，不盲写未知 EC 地址，把每一项改动做到可查、可测、可一键回退。

> **硬件与安全提示**
>
> 本仓库默认启用 DMI 机型校验（`/etc/jlpower/jlpower.toml` 中的 `[hardware] enforce = true`），非目标机型会自动拒绝启动。
> 如需移植到其它同方/Uniwill 模具，请先核对自己的 DSDT、`EC` 地址与 EFI `OemMagicVariable` 偏移，切勿直接套用他人寄存器或 MUX 快照。

---

## 功能概览

| 模块 | 实现通道 | 说明 |
|---|---|---|
| **EC 性能档与风扇控制** | `acpi_call`（`\_SB.INOU.ECRR/ECRW` + WMI `\_SB.AMW0.WMBC`） | 读取物理键状态（`0x0751`），通过 `0x0751 bit6` + `0x1804/0x1809` 下发软件温控风扇曲线（支持水冷低温停转），不置位 `0x0741 bit0`，按物理键即刻交还 EC 控制 |
| **CPU 调度与 SMU 调压** | `amd-pstate-epp` sysfs + `ryzenadj` + 自研 `SmnMailbox` | 控制核上线数、EPP、Boost、最高频、PPT/TDC/Tctl、Curve Optimizer 与 Zen 5 Curve Shaper（`0xA6`） |
| **SMU 遥测内核模块** | 内建 [`tools/ryzen-pmtable-dkms`](tools/ryzen-pmtable-dkms/) | 串口锁定 RSMU 邮箱并定时刷新 Fire Range `0x00621202` PM Table 到 `/sys/kernel/ryzen_pmtable/` 与 `hwmon` |
| **定制版 Uniwill 驱动** | 内建 [`tools/uniwill-laptop-dkms`](tools/uniwill-laptop-dkms/) | 为 `X6xR55xK` 拆分独立描述符：默认 `enable_manual_ctrl=0` 保留物理键，原生暴露 `ctgp_offset`、`BAT0/charge_types`（`0x07A6`）与 RGB 键盘背光 |
| **dGPU 功耗、V/F 与休眠** | `nvidia-powerd` / `nvidia-smi -pl` + NVAPI V/F + `pciehp` 守卫 | 支持动态升压与解锁 VBIOS 下的 `-pl` 直调上限、分段/逐点 V/F 曲线（`jlpower-vf`）、混合模式下 `D3cold` 守卫（严禁在休眠态轮询 NVML） |
| **MUX 独显直连 / 混合切换** | `efivarfs`（`OemMagicVariable`） | 仅写入两份实机快照之间的已知差异字节，写前备份、写后读回校验，确认后重启生效 |
| **监控、托盘与桌面面板** | `jlpower-top` / `jlpower-powerstat` / `jlpower-gui` / KDE 托盘 | 终端实时看板、两点墙插功率估算与标定、PySide6 图形控制面板（含 Afterburner 风格 V/F 编辑器）、UPower `PowerProfiles` D-Bus 桥接与 KWin 快捷键 |
| **dGPU 功耗墙解锁（140→200 W）** | `nvidia-vbios-vix-editor` + `vix-loader` | 支持内存级 GSP VBIOS 注入解锁 200 W 与运行时 `-pl`（无需刷物理闪存，详见 [docs/11-RTX5070Ti功耗解锁指南.md](docs/11-RTX5070Ti功耗解锁指南.md)） |
| **外置散热器生态（可选）** | [`tools/pressurized-cooler`](tools/pressurized-cooler/) · [`tools/cooler-pwm-bridge`](tools/cooler-pwm-bridge/) · [`embedded`](embedded/) | 3D 打印下压压风风道/可调支架、外置 240 水冷 ESP32-S3/Arduino PWM 桥接，按当前电源档位联动泵/扇转速 |

---

## 快速开始

### 1. 依赖

- 基础运行：`python`（3.12+）、`python-gobject`、`acpi_call`（或 `acpi_call-dkms`）、`ryzenadj`（AUR）
- 图形面板与托盘（可选）：`pyside6`、`python-pyqtgraph`、`libayatana-appindicator`
- 降压稳定性测试（可选）：`stress-ng`、`mprime` 等烤机工具

### 2. 安装与自检

```bash
git clone https://github.com/<your-username>/jiaolong-power.git
cd jiaolong-power

# 安装 daemon、CLI、udev/sysctl 规则、systemd 服务、shell 补全与托盘/快捷键（幂等，不覆盖已有 /etc/jlpower 配置）
sudo ./install.sh --with-gui

# 1. 探测 EC / MUX / CPU / GPU 通道是否正常
sudo jlpower-probe

# 2. 运行离线与本机通道自检
jlpower selftest

# 3. 查看当前硬件状态与遥测
jlpower status
jlpower smu pmt
```

安装脚本会自动停用与本工具争抢 sysfs 的 `tlp`。如需自定义配置，修改 `/etc/jlpower/jlpower.toml` 或 `/etc/jlpower/profiles.toml` 后执行 `jlpower reload` 即可。

### 3. 卸载与还原

```bash
# 先执行 restore 恢复硬件默认，再移除服务与文件（连配置一并清理）
sudo ./uninstall.sh

# 保留 /etc/jlpower 配置仅卸载程序
sudo ./uninstall.sh --keep-config
```

---

## 日常命令

```bash
jlpower status                     # 当前档位、EC 模式、MUX、温度、风扇转速与电池估算
jlpower <profile>                  # 手动切档（见下表）
jlpower auto                       # 按当前插/拔电状态自动选档
jlpower restore                    # 恢复默认设置（不动 MUX）
jlpower reload                     # 热重载 /etc/jlpower/*.toml

jlpower smu pmt                    # 输出 Fire Range PM Table（PPT/STAPM/TDC/EDC/双CCD/每核频率温度）
jlpower fan curve water            # 切换软件风扇曲线预设（quiet / balanced / cool / water / auto）
jlpower battery-limit Long_Life    # 写入充电策略（Standard / Long_Life / Trickle）
jlpower kbd 3 255,180,80           # 设置键盘背光亮度与 RGB
```

其它常用工具：

- **`jlpower-top`**：终端实时监控（支持 `--once`、`--portrait`、`--calibrate-wall`），自动在混合模式独显 `D3cold` 下避让 NVML。
- **`jlpower-powerstat`**：分源功耗统计与墙插功率两点标定（`sudo jlpower-powerstat --calibrate-wall 90:140 250:330 --save`）。
- **`jlpower-gui`**：图形控制面板（Dashboard / CPU / GPU Afterburner V/F 编辑器 / System）。
- **`jlpower-tune`**：CPU Curve Optimizer 自动化扫档与稳定性验证（`status` / `verify -15` / `sweep` / `report`）。
- **`jlpower-vf`**：NVIDIA V/F 曲线调试工具（`dump` / `preview` / `apply` / `reset`）。
- **全局快捷键**：安装后在 KDE 中默认绑定 `Meta+Shift+F1` ~ `F7`（对应主力档位及 `auto`），可在系统设置中修改。

---

## 预设档位（`etc/profiles.toml`）

| 档位 | 用途 | EC 模式 | CPU 策略 | dGPU 策略 | 显示与平台 |
|---|---|---|---|---|---|
| `game` | 游戏 / 重载 | `beast` | 全核 ≤4.5 GHz，PPT 52/65/58 W（88 ℃），CO `-15`，EPP `performance` | `powerd` 开，`cTGP +60`，`+300/+1500 MHz`（≤3200 MHz） | 300 Hz，要求独显直连 |
| `ai` | AI / 渲染 | `beast` | 全核不限频，PPT 50/60/55 W（88 ℃），CO `-15`，EPP `balance_performance` | `powerd` 开，`cTGP +60`，逐点 V/F `+330~+375/+1500 MHz`（≤3150 MHz） | 300 Hz，直连（混模插电可锁频） |
| `office` | 插电办公 | `balanced` | 全核不限频，Boost 开，CO `-15`，EPP `balance_performance` | `powerd` 开，`cTGP +0` | 240 Hz |
| `present` | 会议 / 演示 | `balanced` + 静音 | 全核 ≤3.0 GHz，CO `-15`，EPP `balance_power` | `powerd` 开，锁频 ≤1200/810 MHz | 240 Hz |
| `dorm` | 宿舍日常 | `office` | 全核 ≤3.8 GHz，PPT 25/32/28 W（80 ℃），EPP `balance_power` | `powerd` 关，锁频 ≤1200/810 MHz | 240 Hz，墙插目标 ≤85 W |
| `dorm_game` | 宿舍游戏 | `balanced` | 全核 ≤4.2 GHz，PPT 32/40/36 W（82 ℃），EPP `balance_performance` | `powerd` 关，锁频 ≤1950 MHz | 240 Hz，墙插目标 ≤145 W |
| `unlimited` | 极限解锁 | `beast` | 不限频，PPT 160/180/170 W，TDC 140 A（95 ℃，看门狗 102 ℃） | `powerd` 开，`cTGP +60`，`+350/+1500 MHz` | 300 Hz，外接散热测试用 |
| `silent` | 夜深静音 | `office` + 静音 | 关 Boost，≤2.4 GHz，PPT 25/35/30 W（80 ℃），EPP `power` | `powerd` 关，锁频 ≤1200/810 MHz | 60 Hz，ASPM `powersave` |
| `battery` | 拔电续航 | `office` + 静音 | `4c/8t`，≤3.6 GHz，PPT 25/32/28 W（78 ℃），EPP `power` | `powerd` 关，锁频 ≤1200/810 MHz（混模交由 `D3cold`） | 60 Hz，ABM 2，ASPM `powersupersave` |

---

## MUX 显卡模式切换

MUX 切换通过修改 BIOS 的 `OemMagicVariable` 实现，**必须完整重启后生效**。换过 BIOS 版本后变量布局可能发生变化（例如 `N.1.15` 差异为 2 字节，升级至 `N.1.40` 后变为 1 字节），因此请先采集实机快照再启用写开关：

```bash
# 1. 在当前模式下保存一份快照
jlpower mux snapshot

# 2. 进 BIOS 切换到另一种显卡模式并重启，再保存第二份快照
jlpower mux snapshot

# 3. 核对差异字节偏移，确认后将 /etc/jlpower/jlpower.toml 中 [mux] verified 改为 true
jlpower mux diff
```

之后可通过 `jlpower mux direct` / `jlpower mux hybrid` / `jlpower mux restore` 安全切换。

---

## 仓库结构

```text
.
├── bin/                   # CLI 入口、守护进程 jlpowerd、监控、调优与补丁工具
├── lib/jlpower/           # 核心引擎、SMU/EC/GPU/MUX 后端、风扇曲线、PPD 桥接
├── gui/jlpower_gui/       # PySide6 图形控制面板与 Afterburner 风格 V/F 编辑器
├── tray/                  # 系统托盘程序
├── etc/                   # 主配置、档位表、udev / sysctl / modprobe / Plasma env
├── systemd/               # systemd 服务与唤醒重放 hook
├── completions/           # fish / bash / zsh 自动补全生成与产物
├── kwin/                  # KDE KWin 全局快捷键脚本
├── tools/
│   ├── ryzen-pmtable-dkms/# Fire Range PM Table 只读内核模块
│   ├── uniwill-laptop-dkms/# X6xR55xK 适配补丁版 uniwill-laptop DKMS
│   ├── pressurized-cooler/# 3D 打印压风散热器模型（STL / 3MF / 参数化脚本）
│   ├── cooler-pwm-bridge/ # 宿主机 <-> 外置水冷/风扇控制器串口/UDP 桥接
│   └── vram-swap/         # 按需开启的显存 NBD Swap 工具
├── embedded/              # ESP32-S3 水冷/风机控制器 ESP-IDF 固件
├── tests/                 # 离线单元测试（共 110 项，无需 root 或实机硬件）
└── docs/                  # 详细设计与实测记录
```

运行离线单元测试：

```bash
python3 -m unittest discover -s tests -p 'test_*.py' -v
```

---

## 已知边界与实机实测记录

1. **280 W 原装适配器与双烤供电分配**：整机实测直流上限约 `278 W`（墙插 ~`330 W`）。开启 `nvidia-powerd` 时，GPU 跑满 `195–200 W` 会触发 NVPCF 将 CPU 压低至 ~`35 W`；关闭 `nvidia-powerd` 且在解锁运行时功耗限制的 VBIOS 下，可通过 `dgpu_power_limit = 150`（底层调用 `nvidia-smi -pl`）跑出 `150 W GPU + 80 W CPU` 的均衡双烤，防止 EC 触发 `60 W / 80 A` 电源保底钳位。
2. **双 CCD 小芯片与热流密度**：`9955HX` 在笔记本热管 + 外置水冷条件下，持续供电甜点约在 `95–115 W`（`~80–88 ℃`）；单烤拉至 `150 W` 会因微小 CCD 裸晶界面热阻快速撞及 `~98 ℃` 温墙。
3. **混合模式外接显示**：本机 HDMI / Type-C 视频输出物理直连独显；混合模式下外接显示器会使 dGPU 保持唤醒并退出 `D3cold`。
4. **SMU 写入持久性**：`ryzenadj` 与 Curve Shaper 参数在重启与深度休眠后会丢失，已由 `systemd/50-jlpower-resume.sh` 和 `jlpowerd` 切档流程自动重放。

---

## 文档导航

| 文档 | 内容 |
|---|---|
| [docs/00-速查.md](docs/00-速查.md) | 常用命令与日常操作速查 |
| [docs/01-架构与原理.md](docs/01-架构与原理.md) | 模块边界、权限模型与控制链路 |
| [docs/02-风险与回退.md](docs/02-风险与回退.md) | 风险项与救援回退流程 |
| [docs/03-调参指南.md](docs/03-调参指南.md) | CO 降压、PPT / TDC / Tctl、dGPU 功耗与频率标定 |
| [docs/04-EC寄存器表.md](docs/04-EC寄存器表.md) | `X6xR55xK` 实测 EC 寄存器映射与约束 |
| [docs/05-验收清单.md](docs/05-验收清单.md) | 安装与改动后的核验项 |
| [docs/06-档位详解与电池报告.md](docs/06-档位详解与电池报告.md) | 9 套档位参数说明与续航实测 |
| [docs/07-交接文档.md](docs/07-交接文档.md) | 调试历程与各阶段变更记录 |
| [docs/08-外置240水冷装机实操手册.md](docs/08-外置240水冷装机实操手册.md) | 外置 240 水冷改装与注液排气说明 |
| [docs/09-控制面板设计方案.md](docs/09-控制面板设计方案.md) | `jlpower-gui` 界面与架构设计 |
| [docs/11-RTX5070Ti功耗解锁指南.md](docs/11-RTX5070Ti功耗解锁指南.md) | RTX 5070 Ti 内存级 VBIOS 140 W → 200 W 解锁与回退流程 |

---

## 开源协议

本项目主体代码与文档采用 **[GNU General Public License v3.0 (GPL-3.0)](LICENSE)** 开源协议。

仓库内包含以下特定许可的子组件（保留其原有许可协议）：
- [`tools/uniwill-laptop-dkms/`](tools/uniwill-laptop-dkms/)：遵循上游内核驱动的 `GPL-2.0-or-later`
- [`tools/ryzen-pmtable-dkms/`](tools/ryzen-pmtable-dkms/)：`GPL-2.0`
- [`kwin/jlpower-shortcuts/`](kwin/jlpower-shortcuts/)：`MIT`
