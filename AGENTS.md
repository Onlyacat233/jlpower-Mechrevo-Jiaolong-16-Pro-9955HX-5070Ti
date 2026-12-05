# jiaolong-power 工程约束与硬件不变量

## 1. 独显 RTD3（`D3cold`）保护
- 读取或轮询独显状态前，必须先只读检查 `/sys/bus/pci/devices/0000:01:00.0/power_state`；处于 `D3hot` / `D3cold` 时严禁调用 `nvidia-smi` 或 NVML。
- 在混合模式（`mux != "direct"`）下，任何监控工具不得保持持久 NVML 句柄（`/dev/nvidia*` 与 `/dev/dri/renderD129` 会阻断休眠）；当显卡持续空闲（`util/enc/dec == 0` 且功耗 `< 15 W`）时应立即 `nvmlShutdown()` 并退避（例如 `10s`），避免每秒重置 NVIDIA RTD3 空闲计时器。
- 验证独显是否休眠只能读取 `/sys/bus/pci/devices/0000:01:00.0/power_state` 或 `power/runtime_status`，禁止用 `nvidia-smi` 探测休眠状态。

## 2. 低开销采集与 `/proc/acpi/call` 约束
- `jlpowerd` 每 3 秒已将 EC 模式与双风扇 RPM 原子写入 `/run/jlpower/hud_mode.txt` 和 `/run/jlpower/hud_fan.txt`（`0o644`）。常驻监控（如 `jlpower-top`）应优先在文件新鲜时直接复用 HUD 缓存，仅在缺失/过期或单次诊断时才回退到加锁（`/run/jlpower/ec.lock`）的 `/proc/acpi/call`，并跳过面板未展示的 EC 寄存器（如 `0x075B`/`0x075C`）。
- 常驻采样需缓存 `hwmon` 路径与只读硬件常量（如 MSR `0xC0010299`），对慢变外设（NVMe 温度、SPD、WiFi）降频采样，减少内核态 IPI 与硬件唤醒。

## 3. 硬件安全红线
- 禁止生成或引入绕过 VBIOS/固件功率限制（如 `nvbios`、`ec_fallback` 盲写未确认寄存器）或置位 EC `0x0741` bit0（会屏蔽物理模式按键）的改动。

## 4. 测试与系统安装同步
- 修改 `bin/jlpower-top` 等采集逻辑时，必须保留 `collect()` 对 `tests/test_offline.py` 中 `patch.object(mod, ...)`（`time.time`、`num`、`rd`、`hwmon`、`ec_read`、`_read_amd_msr_cores`、`mod._prev` 键）的兼容。
- 每次改动后运行：
  `python3 -m unittest discover -s tests -p 'test_*.py' -v`
- 注意仓库文件与 `/usr/local/bin/`、`/usr/lib/jlpower/` 独立；改动了已安装的二进制/库且未执行 root 安装时，须明确提醒用户同步安装（如 `sudo install -m 755 ...` 或 `sudo ./install.sh`）并重启旧常驻进程。
