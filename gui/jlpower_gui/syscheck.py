"""只读系统优化自检（zenergy / uniwill_laptop 物理键守护 / tcp_bbr / NVMe kyber）。

全部只读 sysfs / proc / 已有 probe.json，不写任何硬件节点、不调用
``/proc/acpi/call``、不调用 ``nvidia-smi``。
"""

from __future__ import annotations

import json
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class CheckItem:
    key: str
    title: str
    status: str  # ok | warn | danger | info
    detail: str


def _read_text(path: Path) -> str | None:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def _find_hwmon(hwmon_root: Path, name: str) -> Path | None:
    try:
        entries = sorted(Path(hwmon_root).glob("hwmon*"))
    except OSError:
        return None
    for entry in entries:
        if _read_text(entry / "name") == name:
            return entry
    return None


def check_zenergy(hwmon_root: Path = Path("/sys/class/hwmon")) -> CheckItem:
    hw = _find_hwmon(hwmon_root, "zenergy")
    if hw is None:
        return CheckItem(
            "zenergy",
            "zenergy 核心能耗",
            "warn",
            "未检测到 zenergy hwmon；CPU 核心功耗与 SoC 功耗不可用",
        )
    try:
        labels = sorted(hw.glob("energy*_label"))
    except OSError:
        labels = []
    ecore = 0
    for label_path in labels:
        label = _read_text(label_path) or ""
        if label.startswith("Ecore"):
            ecore += 1
    if ecore:
        return CheckItem(
            "zenergy",
            "zenergy 核心能耗",
            "ok",
            f"zenergy 已加载（{ecore} 个 Ecore 通道，非 root 可读）",
        )
    return CheckItem(
        "zenergy", "zenergy 核心能耗", "warn", "找到 zenergy hwmon 但没有 Ecore 通道"
    )


def check_uniwill_guard(
    module_dir: Path = Path("/sys/module/uniwill_laptop"),
    probe_path: Path = Path("/var/lib/jlpower/probe.json"),
    config_path: Path | None = None,
    config_data: dict[str, Any] | None = None,
) -> CheckItem:
    """验证 0x0741 bit0（软件接管位）没有屏蔽物理性能键。

    判据（全部只读）：
      * 补丁版 ``uniwill_laptop`` 的 ``enable_manual_ctrl`` 参数必须为 N；
      * 主线未打补丁模块缺少该参数（会无条件置位 0x0741 bit0）；
      * ``probe.json`` 若记录了 0x0741 数值，则 bit0 必须为 0；
      * jlpower.toml 的 ``ec.perf_mode_owner = "key"`` 且 ``set_cc_online = false``。
    """
    module_loaded = Path(module_dir).exists()
    param = _read_text(Path(module_dir) / "parameters" / "enable_manual_ctrl")
    module_ok = True
    if module_loaded:
        if param is None:
            module_ok = False
            module_detail = (
                "uniwill_laptop 已加载但缺少 enable_manual_ctrl 参数"
                "（主线模块会置位 0x0741 bit0，物理键可能被屏蔽）"
            )
        elif param.lower() in ("n", "0", "false", "no", "off"):
            module_detail = f"uniwill_laptop 补丁版已加载（enable_manual_ctrl={param}）"
        else:
            module_ok = False
            module_detail = (
                f"uniwill_laptop 已加载且 enable_manual_ctrl={param}，"
                "会置位 0x0741 bit0 屏蔽物理键"
            )
    else:
        module_detail = "uniwill_laptop 未加载（模块不会置位 0x0741 bit0）"

    details = [module_detail]
    probe_ok = True
    probe_value: int | None = None
    data: Any = None
    try:
        data = json.loads(Path(probe_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None
    if isinstance(data, dict):
        registers = (data.get("ec") or {}).get("registers") if isinstance(data.get("ec"), dict) else None
        reg = registers.get("0x0741") if isinstance(registers, dict) else None
        if isinstance(reg, dict):
            raw = reg.get("value")
            if isinstance(raw, int) and not isinstance(raw, bool):
                probe_value = raw & 0xFF
    if probe_value is not None:
        if probe_value & 0x01:
            probe_ok = False
            details.append(
                f"probe.json 记录 0x0741=0x{probe_value:02X}（bit0=1，软件接管，物理键被屏蔽）"
            )
        else:
            details.append(
                f"probe.json 记录 0x0741=0x{probe_value:02X}（bit0=0，物理键正常）"
            )
    else:
        details.append("未找到 0x0741 探测快照（可运行 sudo jlpower-probe 更新）")

    config_ok = True
    cfg = config_data
    if cfg is None and config_path is not None:
        try:
            with open(config_path, "rb") as fh:
                cfg = tomllib.load(fh)
        except (OSError, tomllib.TOMLDecodeError, ValueError):
            cfg = None
    if isinstance(cfg, dict):
        ec = cfg.get("ec") if isinstance(cfg.get("ec"), dict) else {}
        perf_owner = str(ec.get("perf_mode_owner", "key")).lower()
        set_cc_online = bool(ec.get("set_cc_online", False))
        if set_cc_online:
            config_ok = False
            details.append("jlpower.toml 设置 set_cc_online=true（允许置位 0x0741 bit0）")
        elif perf_owner != "key":
            config_ok = False
            details.append(f"jlpower.toml 的 perf_mode_owner={perf_owner}（非 key）")
        else:
            details.append("jlpower.toml：perf_mode_owner=key / set_cc_online=false")

    if not module_ok or not probe_ok or not config_ok:
        status = "danger"
    else:
        status = "ok"
    return CheckItem(
        "uniwill_laptop",
        "物理键守护（0x0741）",
        status,
        "；".join(details),
    )


def check_tcp_bbr(
    sysctl_path: Path = Path("/proc/sys/net/ipv4/tcp_congestion_control"),
    module_root: Path = Path("/sys/module/tcp_bbr"),
) -> CheckItem:
    cc = _read_text(sysctl_path)
    if cc == "bbr":
        module = "tcp_bbr 模块已加载" if Path(module_root).exists() else "tcp_bbr 无独立模块（内核内置）"
        return CheckItem("tcp_bbr", "TCP 拥塞控制 bbr", "ok", f"当前 = bbr；{module}")
    return CheckItem(
        "tcp_bbr",
        "TCP 拥塞控制 bbr",
        "warn",
        f"当前 = {cc or '未知'}（期望 bbr）",
    )


def check_nvme_kyber(block_root: Path = Path("/sys/block")) -> CheckItem:
    try:
        devices = sorted(Path(block_root).glob("nvme*n1"))
    except OSError:
        devices = []
    if not devices:
        return CheckItem("nvme_kyber", "NVMe 调度器 kyber", "info", "未检测到 NVMe 块设备")
    good: list[str] = []
    bad: list[str] = []
    for device in devices:
        scheduler = _read_text(device / "queue" / "scheduler")
        name = device.name
        if scheduler is None:
            bad.append(f"{name}(无法读取)")
            continue
        active = None
        for token in scheduler.split():
            if token.startswith("[") and token.endswith("]"):
                active = token[1:-1]
                break
        if active == "kyber":
            good.append(name)
        else:
            bad.append(f"{name}({active or '未知'})")
    if not bad:
        return CheckItem(
            "nvme_kyber",
            "NVMe 调度器 kyber",
            "ok",
            f"{len(good)}/{len(devices)} 块 NVMe 调度器 = kyber",
        )
    return CheckItem(
        "nvme_kyber",
        "NVMe 调度器 kyber",
        "warn",
        f"{len(good)}/{len(devices)} 使用 kyber；未启用：{', '.join(bad)}",
    )


def check_ryzen_pmtable(
    sysfs_dir: Path = Path("/sys/kernel/ryzen_pmtable"),
    hwmon_root: Path = Path("/sys/class/hwmon"),
) -> CheckItem:
    ver = _read_text(Path(sysfs_dir) / "pm_table_version")
    size = _read_text(Path(sysfs_dir) / "pm_table_size")
    hw = _find_hwmon(hwmon_root, "ryzen_pmtable")
    if ver and (Path(sysfs_dir) / "pm_table").exists():
        hw_tag = f" + {hw.name}" if hw else ""
        return CheckItem(
            "ryzen_pmtable",
            "Fire Range PM Table",
            "ok",
            f"ryzen_pmtable 已就绪（ver={ver}, size={size or '?'}B{hw_tag}，非 root 可读）",
        )
    return CheckItem(
        "ryzen_pmtable",
        "Fire Range PM Table",
        "info",
        "未加载 ryzen_pmtable（可选增强模块：提供逐核温度/电压与分轨功耗）",
    )


def run_self_check(
    *,
    hwmon_root: Path = Path("/sys/class/hwmon"),
    module_dir: Path = Path("/sys/module/uniwill_laptop"),
    probe_path: Path = Path("/var/lib/jlpower/probe.json"),
    config_path: Path | None = None,
    sysctl_path: Path = Path("/proc/sys/net/ipv4/tcp_congestion_control"),
    bbr_module_root: Path = Path("/sys/module/tcp_bbr"),
    block_root: Path = Path("/sys/block"),
    pmtable_dir: Path = Path("/sys/kernel/ryzen_pmtable"),
) -> list[CheckItem]:
    return [
        check_zenergy(hwmon_root),
        check_ryzen_pmtable(pmtable_dir, hwmon_root),
        check_uniwill_guard(module_dir, probe_path, config_path),
        check_tcp_bbr(sysctl_path, bbr_module_root),
        check_nvme_kyber(block_root),
    ]
