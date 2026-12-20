# jiaolong-power 工程约束与硬件不变量

## 1. 独显 RTD3（`D3cold`）保护
- 读取或轮询独显状态前，必须先只读检查 `/sys/bus/pci/devices/0000:01:00.0/power_state`；处于 `D3hot` / `D3cold` 时严禁调用 `nvidia-smi` 或 NVML。
- 在混合模式（`mux != "direct"`）下，任何监控工具不得保持持久 NVML 句柄（`/dev/nvidia*` 与 `/dev/dri/renderD129` 会阻断休眠）；当显卡持续空闲（`util/enc/dec == 0` 且功耗 `< 15 W`）时应立即 `nvmlShutdown()` 并退避（例如 `10s`），避免每秒重置 NVIDIA RTD3 空闲计时器。
- 验证独显是否休眠只能读取 `/sys/bus/pci/devices/0000:01:00.0/power_state` 或 `power/runtime_status`，禁止用 `nvidia-smi` 探测休眠状态。

## 2. 低开销采集与 `/proc/acpi/call` 约束
- `jlpowerd` 每 3 秒已将 EC 模式与双风扇 RPM 原子写入 `/run/jlpower/hud_mode.txt` 和 `/run/jlpower/hud_fan.txt`（`0o644`）。常驻监控（如 `jlpower-top`）应优先在文件新鲜时直接复用 HUD 缓存，仅在缺失/过期或单次诊断时才回退到加锁（`/run/jlpower/ec.lock`）的 `/proc/acpi/call`，并跳过面板未展示的 EC 寄存器（如 `0x075B`/`0x075C`）。
- 常驻采样需缓存 `hwmon` 路径与只读硬件常量（如 MSR `0xC0010299`），对慢变外设（NVMe 温度、SPD、WiFi）降频采样，减少内核态 IPI 与硬件唤醒。

## 3. 测试与系统安装同步
- 修改 `bin/jlpower-top` 等采集逻辑时，必须保留 `collect()` 对 `tests/test_offline.py` 中 `patch.object(mod, ...)`（`time.time`、`num`、`rd`、`hwmon`、`ec_read`、`_read_amd_msr_cores`、`mod._prev` 键）的兼容。
- 每次改动后运行：
  `python3 -m unittest discover -s tests -p 'test_*.py' -v`
- 注意仓库文件与 `/usr/local/bin/`、`/usr/lib/jlpower/` 独立；改动了已安装的二进制/库且未执行 root 安装时，须明确提醒用户同步安装（如 `sudo install -m 755 ...` 或 `sudo ./install.sh`）并重启旧常驻进程。

## 4. EC / ACPI 安全与内核模块约束
- **严禁触发 `OEMG(0x0300)` / `IGPS`**：在独显直连或无前置检查时，不得触发独显 PCIe 热拔出/D3 断电。
- **严禁向未知 EC 地址盲写**：任何 `WKBC` / `SCMD` / `ECRW` 写入前，必须先通过 DSDT/驱动源码核对或只读差分确认位掩码与合法值；所有软件风扇与辅助控制优先经由 BIOS `ECMX` 互斥通道（`\_SB.AMW0.RKBC`/`WKBC`）或已验证驱动 sysfs 执行，不得裸写 `/sys/kernel/debug/ec/ec0/io` 造成端口竞争。
- **DKMS 驱动补丁原则**：本地定制 `uniwill-laptop` DKMS 源码与补丁须同步归档至仓库 `tools/` 目录；任何版本更新不得重新放开 `0x0741 bit0`（`enable_manual_ctrl` 默认必须为 `0`），确保物理性能切换键不受屏蔽。

## 5. Git 分支工作流与迭代开发规范
- **分支策略**：禁止在 `main` 上直接堆积未验证代码；所有新特性、缺陷修复、调优实验与文档大改均需从 `main` 切出短寿命分支：
  - `feat/<topic>`（新功能/驱动适配）
  - `fix/<topic>`（Bug 修复）
  - `tune/<topic>`（功耗/频率/V-F 甜点标定）
  - `docs/<topic>`（文档更新）
- **提交规范（Conventional Commits）**：使用 `feat:`、`fix:`、`perf:`、`tune:`、`refactor:`、`test:`、`docs:`、`chore:` 前缀；单笔 commit 聚焦单一逻辑主题、可独立回滚；禁止提交临时产物（如 `result.json`、`*.log`、DSDT 裸转储）与凭据。
- **标准五步迭代闭环**：
  1. **只读侦察 & 切分支**：先查阅相关源码/文档/DSDT/DKMS 现状，再 `git checkout -b <type>/<topic>`；
  2. **最小增量开发 + 补丁单测**：保持逻辑简洁不重复，新增或修改逻辑同步在 `tests/` 补充离线测试；
  3. **离线全量验收**：运行 `python3 -m unittest discover -s tests -p 'test_*.py' -v`，确保全部通过；
  4. **实机验证 & 同步安装**：将改动同步至 `/etc/jlpower/`、`/usr/local/bin/`、`/usr/lib/jlpower/`（或 DKMS），重启 `jlpowerd` 实测确认物理键、`D3cold` 与核心功能正常；
  5. **文档 & Git 合入**：更新 `docs/` 对应章节及 `docs/07-交接文档.md` 迭代记录 → `git commit` → 以 `git merge --no-ff <branch>` 合回 `main` 并清理已合并分支。
