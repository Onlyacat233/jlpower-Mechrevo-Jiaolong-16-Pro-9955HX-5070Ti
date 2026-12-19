# jlpower —— 蛟龙16 Pro 场景化功耗控制

给 **MECHREVO 蛟龙16 Pro（X6xR55xK / Ryzen 9 9955HX / RTX 5070 Ti Laptop）** 做的一套
Linux（Arch + KDE Plasma 6）功耗控制：按场景切功耗档，插拔电自动切，游戏手动一键切，
显卡模式（独显直连 / 混合）可在命令行里切并重启生效，另附 CPU 降压（Curve Optimizer）调优脚手架。

> 这台机器的关键事实：BIOS 里能切 MUX，但**没有**任何 Linux 驱动能替你切风扇/性能档/
> 显卡模式。所以本项目的本质是：**用 EC 寄存器 + EFI 变量 + amd-pstate + ryzenadj，
> 把 Windows「控制中心」能做的那部分在 Linux 上重做一遍。**

---

## 它到底改什么、不改什么

| 改 | 怎么改 | 备注 |
|---|---|---|
| EC 性能档（办公/均衡/狂暴）+ 静音位 | ACPI `ECRR/ECRW` 写 EC RAM | 需要 `acpi_call` |
| CPU EPP / boost / 频率上限 | `amd-pstate-epp` sysfs | 原生通道，最安全 |
| CPU PPT / Tctl 温度墙 / CO 降压 | `ryzenadj` → SMU | 需要 AUR 包，可失败 |
| dGPU Dynamic Boost / cTGP | `nvidia-powerd` + `ctgp_offset`（或 EC 0x0744） | 需标定 |
| 独显直连 / 混合（MUX） | 写 EFI 变量 `OemMagicVariable` | **必须重启** |

**明确不改**（按你的要求）：屏幕刷新率、亮度、充电阈值、蓝牙、键盘灯、外设供电。

---

## 安装

```bash
cd jiaolong-power
sudo ./install.sh            # 幂等；会关掉 TLP
sudo jlpower-probe           # 第一步：确认四条通道都通
```

依赖：`acpi_call`（pacman）、`ryzenadj`（AUR）、`stress-ng`（调优用）。
GUI 部分**不需要额外包**：用的是系统的 python-gobject + AyatanaAppIndicator3。

---

## 日常用法

```bash
jlpower status          # 当前档位 / 电源 / 显卡模式 / 温度 / 风扇
jlpower game            # 切游戏档（ai / office / battery / silent / present / dorm / dorm_game / unlimited 同理）
jlpower auto            # 按插拔电自动选档
jlpower restore         # 全部回到出厂默认（不动显卡模式）
jlpower list            # 看所有档位
```

**三个入口**：

1. 命令行：上面的 `jlpower`
2. 全局快捷键：`Meta+Shift+F1..F6` 对应六个档位，`F7` = 自动
   （系统设置 → 键盘 → 快捷键 里搜 `jlpower` 可改键）
3. KDE 托盘 + 电池面板原生桥接：装完自动启动托盘，`jlpowerd` 同时托管 `org.freedesktop.UPower.PowerProfiles` / `net.hadess.PowerProfiles`，可在 KDE 电池面板直接切档（不需安装 `power-profiles-daemon`）

热键走的是 `KWin 脚本 → jlpower-user（会话总线）→ jlpowerd（系统总线）` 这条链。
`jlpower-user` 由自启动拉起；如果热键按了没反应，先查它：

```bash
pgrep -af jlpower-user          # 应该有一个进程
gdbus call --session --dest org.jlpower.User --object-path /org/jlpower/User \
  --method org.jlpower.User.GetStatus | head -c 80
```

### 档位表

| 档位 | 键 | EC 模式 | CPU | dGPU | MUX |
|---|---|---|---|---|---|
| `game` 游戏/重载 | F1 | 狂暴 | EPP=performance，boost 开，不限频 | Dynamic Boost 开，V/F +300/+1500（上限 3150MHz） | 独显直连 |
| `ai` AI/渲染 | F2 | 狂暴 | EPP=balance_performance，PPT 45/55/50W | Boost 开，cTGP+10，V/F 逐点 +330~+375/+1500（上限 3050MHz） | 独显直连（混合插电可锁频） |
| `office` 插电办公 | F3 | 均衡 | EPP=balance_performance，boost 开 | Boost 开 | 混合 |
| `present` 会议/演示 | F4 | 均衡 | EPP=balance_power，限 3.0GHz | Boost 开 | 不动 |
| `silent` 夜深静音 | F5 | 办公+静音 | EPP=power，boost 关，限 2.4GHz，PPT 25W | Boost 关 | 混合 |
| `battery` 拔电续航 | F6 | 办公+静音 | EPP=power，boost 关，限 3.2GHz，PPT 35W | Boost 关 | 混合 |
| `dorm` 宿舍日常 | — | 办公 | EPP=balance_power，限 3.8GHz，PPT 25W | Boost 关，锁 1200/810MHz | 不动 |
| `dorm_game` 宿舍游戏 | — | 均衡 | EPP=balance_performance，限 4.2GHz，PPT 32W | Boost 关，锁 ≤1950MHz | 不动 |
| `unlimited` 极限解锁 | — | 狂暴 | EPP=performance，不限频，PPT 160/180W | Dynamic Boost 开，cTGP+60，+300/+1500 | 不动 |

改档位参数：编 `/etc/jlpower/profiles.toml`，然后 `jlpower reload`。

---

## 自动切换的边界

- **自动**：插电 ↔ 拔电。插电套 `on_ac`（默认 office），拔电套 `on_battery`（默认 battery）。
- **手动**：游戏 / AI / 静音 / 会议。
- **MUX 永不自动写**：切档时如果目标档位要求另一种显卡模式，daemon 只发 D-Bus 信号；
  托盘会弹一个 **30 秒倒计时** 的对话框，超时视为放弃（不重启）。你没点同意就绝不会写 EFI 变量。

为什么 MUX 不能热切：独显直连是硬件通路，改完必须完整重启。**别相信任何号称能热切的工具。**

---

## CPU 降压（Curve Optimizer）

9955HX 走不了 `intel-undervolt`（Intel 专用）也走不了 `amdctl`（只到 Zen3），
唯一通道是 **SMU 的 CO 偏移**：

```bash
sudo jlpower-tune status              # 看通道是否可用
sudo jlpower-tune verify -10          # 写入 -10 并跑一轮完整验证
sudo jlpower-tune sweep --from -5 --step -5 --to -40   # 逐档扫到失败
sudo jlpower-tune report              # 结果表
```

判据不是「能开机」，而是：空闲 5 分钟无 MCE/WHEA + 满载 + 单核三轮全过。
**CO 不稳的典型症状是低负载随机崩，不是跑分时崩。**

扫出来的稳定值写进 `/etc/jlpower/profiles.toml` 的 `cpu_co` 字段，daemon 每次切档会重放
（SMU 写入不持久，重启会丢）。

详见 `docs/03-调参指南.md`。

---

## 显卡模式（MUX）

**支持快照 diff 标定**（当前默认 `verified = false`）。原理不是"改某个字节"，而是用 BIOS 自己产生的两种模式快照做模板，
切换时**只改两份快照之间已知会变的那几个字节**，其余字节一个都不碰。

> 混合模式现已可用：主线 `linux 7.3.7` + `nvidia-open 620.85.02` 已修复上游 #1507/#1535 回归（同时保留 `arch-linux-lts.efi` 兜底）；配合 `UPEPRPL` SSDT 补丁、`jlpower-pciehp` 与 `80-nvidia-pm.rules`，拔电可实现 dGPU `D3cold`（0 W）+ 核显 `low` + ASPM `powersave`（整机 ~20 W，约 3.5 小时续航）。注意外接 DP/HDMI 仍物理接在独显上。

在 `N.1.15MRO19` 实测 direct 与 hybrid 只差 2 个字节：

| 文件偏移 | payload 偏移 | direct | hybrid |
|---|---|---|---|
| `0x33` | `0x2F` | `0x01` | `0x00` |
| `0x66` | `0x62` | `0x01` | `0x00` |

日常用法：

```bash
jlpower mux status       # 当前生效 / 变量记录 / 快照 / 差异位置
jlpower mux direct       # 切独显直连（问你是否重启）
jlpower mux hybrid       # 切混合（问你是否重启）
jlpower mux restore      # 从自动备份回退
```

换过 BIOS 版本之后要**重新采集快照**（老快照可能不再匹配）：

```bash
# 在模式 A 下
jlpower mux snapshot
# 进 BIOS 切到模式 B 并重启
jlpower mux snapshot
jlpower mux diff        # 确认差异位置没变
```

安全措施：写前自动备份到 `/var/lib/jlpower/mux-backups/`，只改差异字节，
写完读回校验，写后恢复 immutable 标志。

**最坏情况**（写坏变量导致无法 POST）见 `docs/02-风险与回退.md`，先读再动手。

## 已知限制

1. **MUX 必须重启**，没有热切换。
2. **dGPU `D3cold` 已在主线 `linux 7.3.7` 恢复打通**：上游 `NVIDIA/open-gpu-kernel-modules` Issue #1507/#1535（`kthread` `nullfs` 回归）已于 `620.85.02` 修复（`Runtime D3 status: Enabled (fine-grained)`），已切回主线 `arch-linux.efi` 并保留 `arch-linux-lts.efi` 作为兜底；`battery`/`silent` 档位会同时把核显 DPM 设为 `low`、PCIe ASPM 设为 `powersave`（并在 `50-jlpower-resume.sh` 睡前切回 `performance` 保 `s2idle`）。
3. **`ryzenadj -i` 读不到功耗**：Fire Range 的 PM table 版本（`0x00621202`）未被驱动识别，
   写入可能有效但读不回来 —— 所以判据全部靠"行为"而不是"读数"。
4. **EC 通道依赖 `acpi_call`**：内核升级后要重新 `modprobe acpi_call`（DKMS 包会处理）。
5. **风扇曲线控制方式**：已通过 `0x0751 bit6` 门控 + Uniwill WMI（`\_SB.AMW0.WMBC` 写 `0x1804`/`0x1809`，`0–200` 刻度，`1` 代表停转）实现连续软件温控曲线（`jlpower fan curve [quiet|balanced|cool|JSON]`）与双风扇独立 PWM 设定，全程不置位 `0x0741 bit0`，按机身物理性能键即刻交还 EC 自动控制；上游 `uniwill-laptop` 因加载即置位 `0x0741 bit0` 屏蔽物理键仍明确不加载。

---

## 文件位置

| 路径 | 内容 |
|---|---|
| `/etc/jlpower/jlpower.toml` | 主配置（EV/AC 设备、EC 方法路径、寄存器地址） |
| `/etc/jlpower/profiles.toml` | 六个档位定义（含插电轻量 `ksm` 与双 CCD 保守 `cpu_co = -20`） |
| `/var/lib/jlpower/` | MUX 快照、备份、调优结果、状态 |
| `/run/jlpower/state.json` | 运行时状态 |
| `/run/jlpower/hud_mode.txt`、`hud_fan.txt` | 供 MangoHud 读取的纯 ASCII 实时遥测（见 `etc/MangoHud.conf.example`） |
| `/var/log/jlpower/jlpower.log` | 日志 |
| `~/.local/state/jlpower/tray.log` | 托盘日志（超 1 MiB 自动轮转为 `tray.log.1`） |
| `journalctl -u jlpowerd -f` | 服务日志 |

卸载：`sudo ./install.sh --uninstall`（保留 `/etc/jlpower`）。
- 离线单元测试：`PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p 'test_*.py' -v`（58 项）。
- NVIDIA V/F 曲线工具：`jlpower-vf dump / preview / apply / reset`（支持分段/逐点 `knots` 与 `point_deltas`，`D3cold` 下自动跳过）。
- 独显根端口 `pciehp` 睡眠守卫：`jlpower-pciehp --scan / --status / --unbind`（由 `jlpower-pciehp.service` 在开机和睡前自动解绑）。
- 可选 ACPI/SSDT 补丁工具：`sudo jlpower-acpi-patch status / build / install / rollback`（修补 `CPMACPV4` 声卡唤醒门控与 `UPEPRPL` `RTAC` 缺省保护）。
- 按需应急显存 Swap：`tools/vram-swap/`（已装至 `/usr/local/bin/vram-swap`，仅建议插电跑超大工程时手动 `sudo vram-swap on [1-8]`）。

## 一键安装 / 一键恢复原样

```bash
# 安装（幂等，可重复跑）
sudo ./install.sh

# 彻底恢复原样（先恢复硬件默认，再卸载全部组件与配置）
sudo ./uninstall.sh

# 保留配置的卸载
sudo ./uninstall.sh --keep-config

# 顺带把 TLP 重新启用
sudo ./uninstall.sh --with-tlp
```

`install.sh` 还会安装：systemd 单元、D-Bus 策略、唤醒 hook、udev 节能规则、
sysctl 配置、Plasma 会话守卫脚本、KWin 快捷键脚本、shell 补全、文档。

`uninstall.sh` 不会碰：EFI 变量（MUX）、`/etc/cmdline.d`（你自己的内核参数）、
KDE 输出配置。（注意：卸载前会先执行一次 `jlpower restore`，把 `0x0728` 静音位清零并将 `0x0751` 恢复为 `balanced`，按物理性能键可随时接管。）

## 文档

| 文档 | 内容 |
|---|---|
| [docs/00-速查.md](docs/00-速查.md) | 一页纸日常速查 |
| [docs/01-架构与原理.md](docs/01-架构与原理.md) | 模块划分与数据流 |
| [docs/02-风险与回退.md](docs/02-风险与回退.md) | 风险清单与救援流程 |
| [docs/03-调参指南.md](docs/03-调参指南.md) | CO 降压、功耗调优、电池实测 |
| [docs/04-EC寄存器表.md](docs/04-EC寄存器表.md) | EC 寄存器语义与实测值 |
| [docs/05-验收清单.md](docs/05-验收清单.md) | 安装/改动后的验证步骤 |
| [docs/06-档位详解与电池报告.md](docs/06-档位详解与电池报告.md) | 六档参数与设计理由 |
| **[docs/07-交接文档.md](docs/07-交接文档.md)** | **接手项目先看这个** |
