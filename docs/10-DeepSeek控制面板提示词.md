# DeepSeek 开发 `jlpower-gui` 专用提示词模板

> 使用方式：先向 DeepSeek 发送 **「全局约束与接口契约」**，再按 **Phase 1 → Phase 5** 逐阶段派发任务；每个阶段通过验收后再发下一阶段，不要一次性全量生成。

---

## 一、全局约束与接口契约（第 1 轮必发）

```text
你正在为仓库 `/home/NekoMiao/SingleSession/jiaolong-power` 开发图形化控制面板 `jlpower-gui`（技术栈：Python 3 + PySide6 + PyQtGraph）。

【开始写代码前，先只读阅读以下文件】
1. `AGENTS.md`（硬件不变量与测试约束）
2. `docs/09-控制面板设计方案.md`（整体架构、双主题规范、5大页面设计）
3. `lib/jlpower/iface.py` 和 `lib/jlpower/client.py`（真实的 D-Bus 接口定义）
4. `etc/profiles.toml`（现有 8 个档位字段结构）

【必须严格遵守的工程与鲁棒性红线】
1. 绝对禁止修改 `lib/jlpower/`、`bin/jlpower`、`bin/jlpower-top`、`tests/test_offline.py` 的现有逻辑；所有新代码全部放在 `gui/jlpower_gui/` 和启动脚本 `bin/jlpower-gui` 中。
2. D-Bus 接口白名单（严禁编造不存在的方法！只能调用 `org.jlpower.Control` 的真实方法）：
   - 无参：`ApplyAuto()`, `Restore()`, `GetStatus()`, `GetMux()`, `RestoreMux()`, `GetFan()`, `Reapply()`, `MuxSnapshot()`, `MuxDiff()`, `Reload()`, `GetSmuCo()`
   - 单字符串参数 `(s)`：`SetProfile(name)`, `SetMux(mode)`, `SetFan(value)`, `SetKbd(spec)`, `SetAuxSwitch(spec)`, `SetCurveShaper(spec)`
   - 单整型参数 `(i)`：`SetBatteryLimit(pct)`
   - 信号：`ProfileChanged(json)`, `MuxChangePending(current, wanted)`
   - 调用统一复用 `from jlpower.client import Client, DaemonUnavailable`，且必须在后台 `QThread` / `QRunnable` 中执行，严禁阻塞 Qt 主线程；daemon 离线时优雅降级显示“守护进程未连接”，绝不允许崩溃退出。
3. 独显 `D3cold` 保护（最高优先级）：
   - 读取任何独显数据前，必须先只读 `/sys/bus/pci/devices/0000:01:00.0/power_state`；
   - 若值不是 `"D0"`（如 `"D3hot"` / `"D3cold"`），严禁调用 `nvidia-smi` 或 `nvmlInit_v2()`，直接返回 `{"state": state, "sleeping": True}`；
   - 混合模式下即使处于 `D0`，若连续空闲（`util == 0 and enc == 0 and dec == 0 and power < 15`）应立即 `nvmlShutdown()` 并冷却退避 10 秒。
4. 传感器容错：
   - 读取 `zenergy`、`uniwill` hwmon、`/run/jlpower/hud_*.txt`、`k10temp`、`nvme`、`amdgpu` 时，每个传感器独立 `try/except (OSError, ValueError)`，单个节点缺失返回 `None`，UI 显示 `—`。
5. 深色 / 浅色双主题：
   - 支持「跟随系统 / 深色 / 浅色」三态切换，必须同步更新 QSS 与所有 `PyQtGraph` 图表的背景、坐标轴和网格颜色，并持久化到 `~/.config/jlpower-gui/settings.toml`。
6. 每完成一个阶段，必须运行：
   - `python3 -m py_compile gui/jlpower_gui/**/*.py`（或对应新建文件）
   - `python3 -m unittest discover -s tests -p 'test_*.py'`（确保现有 70 项测试依然全部通过）
   - `QT_QPA_PLATFORM=offscreen timeout 3 python3 bin/jlpower-gui`（验证无导入/初始化异常）

请先回复“已阅读规范并确认接口约束”，等待我发 Phase 1 指令。
```

---

## 二、分阶段任务提示词（逐个发送）

### Phase 1：应用骨架 + 深/浅色双主题 + D-Bus 异步桥接
```text
开始执行 Phase 1：搭建 `gui/jlpower_gui/` 基础骨架与主题系统。
需要创建的文件：
1. `gui/jlpower_gui/__init__.py`
2. `gui/jlpower_gui/theme.py`：实现 `ThemeManager`，包含 `DARK` / `LIGHT` 两套高对比度 QPalette/QSS Token、以及 `PyQtGraph` 配色字典；支持 `auto`（监听 `QGuiApplication.styleHints().colorSchemeChanged`）、`dark`、`light` 三态切换并持久化到 `~/.config/jlpower-gui/settings.toml`。
3. `gui/jlpower_gui/dbus_bridge.py`：基于 `QObject` + `QThread` 异步封装 `jlpower.client.Client`，提供线程安全的 `call_async(method, arg, callback, err_callback)` 与 `status_updated` / `profile_changed` Qt 信号；处理 `DaemonUnavailable` 不弹窗死循环。
4. `gui/jlpower_gui/main_window.py`：左侧固定宽度导航栏（5 个页面图标+文字，暂时放占位页）+ 顶部全局状态栏（当前档位徽章、AC/电池、EC 物理键模式、dGPU 状态、主题切换下拉框、Reapply/Restore 按钮）。
5. `gui/jlpower_gui/app.py` 与 `bin/jlpower-gui`（加可执行权限，自动把 `lib/` 与 `gui/` 加入 `sys.path`）。

验收：贴出验证命令与结果（`py_compile`、70 项单测、以及 `QT_QPA_PLATFORM=offscreen` 启动自检）。
```

### Phase 2：1s 只读遥测 + 总览页（8 档切换 & 60s 多曲线图）
```text
开始执行 Phase 2：实现 `telemetry.py`、`widgets/charts.py`、`widgets/cards.py` 与 `pages/dashboard.py`。
要求：
1. `telemetry.py`：后台 `QTimer`（1s 周期，工作在子线程）采集：
   - CPU 封装功耗（`/sys/class/powercap/intel-rapl:0/energy_uj` 差分）；
   - CPU 核心功耗：优先读 `zenergy` hwmon 中 `Ecore*`（非 root 可读！注意跳过 `Esocket*`，直接做差值不截断 32 位）；`SoC = max(0, pkg - core)`；
   - CPU 频率（`cpufreq/policy0/scaling_cur_freq`）、温度（`k10temp`：`Tctl`/`Tccd1`/`Tccd2`）；
   - 风扇与 EC 模式：优先读 `/run/jlpower/hud_mode.txt` 和 `/run/jlpower/hud_fan.txt`，若风扇为空则用 `uniwill` hwmon（`fan1_input`/`fan2_input`）兜底；
   - dGPU：严格遵守 `power_state == "D0"` 检查 + 混合模式冷却退避的 `ctypes` NVML 采集；
   - 核显（`amdgpu` `power1_input` / `temp1_input`）与双 NVMe 温度（5s 降频缓存）。
2. `widgets/charts.py`：基于 `PyQtGraph` 实现 60 点环形缓冲同步时间轴图表组件，支持图例勾选隐藏单条曲线、鼠标悬停十字准星读数，并在 `ThemeManager.theme_changed` 信号触发时无闪烁切换背景与坐标轴配色。
3. `pages/dashboard.py`：
   - 上半区：读取 `etc/profiles.toml`（优先 `/etc/jlpower/profiles.toml`）生成 8 个档位卡片（含 `dorm`、`dorm_game`），点击通过 `dbus_bridge` 切换；
   - 下半区：3 组实时图表（功耗、温度、频率与风扇转速）。

验收：贴出针对 `telemetry.py` 在 `D3cold` 状态下不调用 NVML 的离线单元测试，并运行全量 `unittest`。
```

### Phase 3：CPU/SMU 调优页 + NVIDIA V/F 可拖拽曲线页
```text
开始执行 Phase 3：实现 `widgets/curve_editor.py`、`pages/cpu_page.py`、`pages/gpu_page.py`。
要求：
1. `widgets/curve_editor.py`：基于 `PyQtGraph` 的通用可拖拽折线编辑器（限制 X/Y 合法边界、支持拖拽控制点、双击/右键增删断点、可选水平上限参考线 `cap_mhz`、实时输出 `[[x, y], ...]` 数据）。
2. `pages/cpu_page.py`：
   - 展示当前档位 PPT（`STAPM / Slow / Fast`）、`Tctl` 墙、最大频率、`Boost`、`EPP`、`在线核心数` 与当前 `CO`、`Curve Shaper`；
   - 提供 Curve Shaper 5 频段（`min/low/med/high/max`）交互修改并通过 `SetCurveShaper` 实时下发（当等效负压 < -15 时弹出醒目安全警示）；
   - 修改档位参数后可保存到 `/etc/jlpower/profiles.toml`（若无写权限则调用 `pkexec` 提权原子写入）并触发 `Reload` + `Reapply`。
3. `pages/gpu_page.py`：
   - 当独显处于 `D3cold` 时自动禁用写操作并显示休眠占位条；
   - 支持 `Dynamic Boost`、`cTGP Offset`、`Core/Mem Offset`、`cap_mhz` 与 `CurveEditor` 拖拽编辑 `knots` 断点；
   - 对 `dorm` 档默认提示不要锁 `dgpu_mem_max` 以防退出卡 P5。

验收：补充 `CurveEditor` 数据边界与 TOML 序列化单元测试，全量 `unittest` 通过。
```

### Phase 4：散热与外置 240 水冷 / 压风协同页
```text
开始执行 Phase 4：实现 `pages/cooling_page.py`。
要求：
1. 展示内置 CPU/GPU 双风扇实时 RPM 与当前 EC 模式（`SetFan`：`auto` / `cool` / `silent` / 手动百分比滑块）。
2. 预留/对接外置水冷与压风双节点遥测区（从 `tools/cooler-pwm-bridge` 约定的本地状态/UDP 遥测或配置读取 `WATER 0x02` 与 `BLOWER 0x01` 在线状态、PWM%、RPM）：
   - 强制 UI 滑块下限保护：水冷泵最低 `45%` 钳位（禁止拉到 0%）；
   - 当水泵在线且 `RPM == 0` 时，页面顶部显示红色堵转告警横幅；
   - 无外置硬件连接时优雅显示“未检测到外置水冷/压风节点（离线）”，不影响其余页面使用。
```

### Phase 5：系统外设页 + 桌面集成 + 全量测试
```text
开始执行 Phase 5：实现 `pages/system_page.py` 与桌面启动集成。
要求：
1. `pages/system_page.py`：
   - 电池限充设置（`SetBatteryLimit`：`0` / `50–100%`）与只读显示 `BAT0/charge_types`；
   - 键盘背光亮度与 RGB 颜色选择器（`SetKbd`）、`Fn Lock / Camera / AC Recovery` 开关（`SetAuxSwitch`）；
   - MUX 模式状态（`GetMux`）与重启切换引导；
   - 只读系统优化自检卡片：检测 `zenergy`、`uniwill_laptop`（验证 `0x0741` 物理键未屏蔽）、`tcp_bbr`、NVMe `kyber` 状态；
   - `[watcher]` 进程感知规则列表查看与编辑。
2. 在 `install.sh` 中增加 `jlpower-gui` 安装选项与 `.desktop` 快捷方式（Icon 可复用托盘图标），不破坏原有静默安装流程。
3. 编写 `tests/test_gui_offline.py`（使用 `QT_QPA_PLATFORM=offscreen` + mock `Client` 验证 5 个页面初始化、主题切换、`D3cold` 保护、CurveEditor 边界）。
4. 运行 `python3 -m unittest discover -s tests -p 'test_*.py' -v`，确保全部通过且无任何遗留语法错误。
```
