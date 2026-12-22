"""后台只读遥测采集（1s 周期，QTimer 工作在子线程）。

硬件安全约束（AGENTS.md / docs/09）：

* 读取独显数据前必须先只读 ``power_state``；只要不是 ``"D0"``（``D3hot`` / ``D3cold`` /
  读取失败）就绝不调用 ``nvmlInit_v2()`` 或 ``nvidia-smi``，直接返回
  ``{"state": state, "sleeping": True}``；
* 混合模式下独显持续空闲（``util/enc/dec == 0`` 且功耗 ``< 15 W``）时立即
  ``nvmlShutdown()`` 并退避 10 秒，避免重置 NVIDIA RTD3 空闲计时器；
* 只读 sysfs / hwmon / HUD 缓存；不写任何硬件节点，不写 EC，不调用
  ``/proc/acpi/call``；
* 每个传感器独立容错（``OSError`` / ``ValueError``），缺失返回 ``None``。
"""

from __future__ import annotations

import ctypes
import math
import os
import re
import sys
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import QObject, QThread, QTimer, Signal, Slot

_REPO_LIB = Path(__file__).resolve().parents[2] / "lib"
if _REPO_LIB.is_dir() and str(_REPO_LIB) not in sys.path:
    sys.path.insert(0, str(_REPO_LIB))

from jlpower.core import (  # noqa: E402
    DEFAULT_AC_EFFICIENCY,
    DEFAULT_PLATFORM_OVERHEAD_W,
    estimate_ac_wall_w,
    read_wall_power_params,
)

# ---------------------------------------------------------------- 常量 ----
RAPL_DEFAULT_RANGE_UJ = 65532610987
HUD_MAX_AGE_S = 15.0
NVME_REFRESH_S = 5.0
NVML_IDLE_POWER_W = 15.0
NVML_COOLDOWN_S = 10.0

_RE_HUD_MODE = re.compile(r"\[([^\]]+)\]")
_RE_HUD_FAN = re.compile(r"CPU\s+(\d+|-)\s*/\s*GPU\s+(\d+|-)\s*RPM")
_HUD_EC_LABELS = {"Office": "办公", "Balanced": "均衡", "Beast": "狂暴"}

#: 独显 PCI 设备（RTX 5070 Ti Laptop）
DGPU_POWER_STATE_PATH = Path("/sys/bus/pci/devices/0000:01:00.0/power_state")


@dataclass(frozen=True)
class TelemetryPaths:
    """全部只读采集路径（可注入，便于离线单元测试）。"""

    rapl_package: Path = Path("/sys/class/powercap/intel-rapl:0/energy_uj")
    rapl_max_range: Path = Path("/sys/class/powercap/intel-rapl:0/max_energy_range_uj")
    rapl_core: Path = Path("/sys/class/powercap/intel-rapl:0:0/energy_uj")
    hwmon_root: Path = Path("/sys/class/hwmon")
    cpu_freq: Path = Path("/sys/devices/system/cpu/cpufreq/policy0/scaling_cur_freq")
    hud_mode: Path = Path("/run/jlpower/hud_mode.txt")
    hud_fan: Path = Path("/run/jlpower/hud_fan.txt")
    hud_power: Path = Path("/run/jlpower/hud_power.txt")
    power_state: Path = DGPU_POWER_STATE_PATH
    nvme_root: Path = Path("/sys/class/nvme")
    battery_status: Path = Path("/sys/class/power_supply/BAT0/status")
    battery_current: Path = Path("/sys/class/power_supply/BAT0/current_now")
    battery_voltage: Path = Path("/sys/class/power_supply/BAT0/voltage_now")
    jlpower_toml: Path = Path("/etc/jlpower/jlpower.toml")
    drm_root: Path = Path("/sys/class/drm")


# ------------------------------------------------------------ 只读工具 ----
def _read_text(path: Path) -> str | None:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    except ValueError:
        return None


def _read_float(path: Path) -> float | None:
    text = _read_text(path)
    if text is None or text == "":
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def _read_int(path: Path) -> int | None:
    text = _read_text(path)
    if text is None or text == "":
        return None
    try:
        return int(text)
    except ValueError:
        try:
            return int(float(text))
        except ValueError:
            return None


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    if isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
        return number if math.isfinite(number) else None
    return None


# ---------------------------------------------------------------- NVML ----
class _NvmlUtil(ctypes.Structure):
    _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]


def _load_nvml_library() -> Any:
    lib = ctypes.CDLL("libnvidia-ml.so.1")
    lib.nvmlInit_v2.restype = ctypes.c_int
    lib.nvmlShutdown.restype = ctypes.c_int
    lib.nvmlDeviceGetHandleByIndex_v2.argtypes = [
        ctypes.c_uint,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    lib.nvmlDeviceGetHandleByIndex_v2.restype = ctypes.c_int
    return lib


class NvmlReader:
    """按需初始化 / 立刻释放的 NVML 采集器（严格 D3cold 保护）。

    使用流程：调用方先只读 ``power_state``，再把结果传入 :meth:`read`。
    ``power_state != "D0"`` 时返回休眠占位，绝不加载或初始化 NVML。
    """

    def __init__(
        self,
        *,
        lib_loader: Callable[[], Any] | None = None,
        clock: Callable[[], float] | None = None,
        idle_power_w: float = NVML_IDLE_POWER_W,
        cooldown_s: float = NVML_COOLDOWN_S,
        idle_streak_limit: int = 1,
    ) -> None:
        self._lib_loader = lib_loader or _load_nvml_library
        self._clock = clock or time.monotonic
        self._idle_power_w = float(idle_power_w)
        self._cooldown_s = float(cooldown_s)
        self._idle_streak_limit = max(1, int(idle_streak_limit))
        self._lib: Any = None
        self._load_failed = False
        self._inited = False
        self._dev: ctypes.c_void_p | None = None
        self._idle_streak = 0
        self._cooldown_until = 0.0
        self._last_sample: dict[str, Any] = {}

    # ---------------------------------------------------------- 只读属性 ----
    @property
    def initialized(self) -> bool:
        return self._inited

    @property
    def cooldown_until(self) -> float:
        return self._cooldown_until

    # ---------------------------------------------------------- 生命周期 ----
    def shutdown(self) -> None:
        """只释放已初始化的 NVML 句柄；未初始化时不会加载库。"""
        if self._inited and self._lib is not None:
            try:
                self._lib.nvmlShutdown()
            except Exception:  # noqa: BLE001
                pass
        self._inited = False
        self._dev = None

    def _release(self) -> None:
        """进入休眠态：释放句柄并清空冷却与缓存。"""
        self.shutdown()
        self._idle_streak = 0
        self._cooldown_until = 0.0
        self._last_sample = {}

    def _ensure_lib(self) -> bool:
        if self._lib is not None:
            return True
        if self._load_failed:
            return False
        try:
            self._lib = self._lib_loader()
        except Exception:  # noqa: BLE001
            self._load_failed = True
            return False
        return True

    def _ensure_handle(self) -> bool:
        if not self._ensure_lib():
            return False
        if self._inited and self._dev is not None:
            return True
        try:
            if int(self._lib.nvmlInit_v2()) != 0:
                return False
            self._inited = True
            dev = ctypes.c_void_p()
            if int(self._lib.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(dev))) != 0:
                self.shutdown()
                return False
            self._dev = dev
            return True
        except Exception:  # noqa: BLE001
            self.shutdown()
            return False

    # ---------------------------------------------------------- 查询 ----
    def _query(self) -> dict[str, Any] | None:
        lib = self._lib
        if lib is None or self._dev is None:
            return None
        dev = self._dev

        def _call(name: str, *args: Any) -> bool:
            fn = getattr(lib, name, None)
            if fn is None:
                return False
            try:
                return int(fn(dev, *args)) == 0
            except Exception:  # noqa: BLE001
                return False

        u32 = ctypes.c_uint
        pwr, temp = u32(), u32()
        clk_sm, clk_mem = u32(), u32()
        util = _NvmlUtil()
        enc_u, enc_s = u32(), u32()
        dec_u, dec_s = u32(), u32()

        if not _call("nvmlDeviceGetPowerUsage", ctypes.byref(pwr)):
            return None
        _call("nvmlDeviceGetTemperature", u32(0), ctypes.byref(temp))
        has_sm = _call("nvmlDeviceGetClockInfo", u32(1), ctypes.byref(clk_sm))
        has_mem = _call("nvmlDeviceGetClockInfo", u32(2), ctypes.byref(clk_mem))
        has_util = _call("nvmlDeviceGetUtilizationRates", ctypes.byref(util))
        has_enc = _call(
            "nvmlDeviceGetEncoderUtilization", ctypes.byref(enc_u), ctypes.byref(enc_s)
        )
        has_dec = _call(
            "nvmlDeviceGetDecoderUtilization", ctypes.byref(dec_u), ctypes.byref(dec_s)
        )
        return {
            "power_w": round(pwr.value / 1000.0, 2),
            "temp_c": float(temp.value) if temp.value else None,
            "util": float(util.gpu) if has_util else None,
            "enc": float(enc_u.value) if has_enc else None,
            "dec": float(dec_u.value) if has_dec else None,
            "clock_mhz": float(clk_sm.value) if has_sm else None,
            "mem_mhz": float(clk_mem.value) if has_mem else None,
        }

    # ---------------------------------------------------------- 对外 ----
    def read(self, power_state: str | None, mux: str) -> dict[str, Any]:
        """读取独显状态。``power_state`` 必须来自只读的 PCI ``power_state`` 文件。"""
        if power_state != "D0":
            self._release()
            return {"state": power_state, "sleeping": True}

        now = self._clock()
        hybrid = mux != "direct"

        # 冷却期内完全不触碰 NVML，直接复用上次读数
        if hybrid and now < self._cooldown_until and self._last_sample:
            cached = dict(self._last_sample)
            cached["state"] = "D0"
            cached["sleeping"] = False
            cached["cooldown"] = True
            return cached

        if not self._ensure_handle():
            return {"state": "D0", "sleeping": False}

        sample = self._query()
        if sample is None:
            self.shutdown()
            return {"state": "D0", "sleeping": False}
        sample["state"] = "D0"
        sample["sleeping"] = False
        self._last_sample = dict(sample)

        if hybrid:
            util = _finite_number(sample.get("util")) or 0.0
            enc = _finite_number(sample.get("enc")) or 0.0
            dec = _finite_number(sample.get("dec")) or 0.0
            power_w = _finite_number(sample.get("power_w")) or 0.0
            idle = util <= 0.0 and enc <= 0.0 and dec <= 0.0 and power_w < self._idle_power_w
            if idle:
                self._idle_streak += 1
                if self._idle_streak >= self._idle_streak_limit:
                    # 立刻释放 /dev/nvidia* 与 renderD*，并退避 cooldown_s 秒
                    self.shutdown()
                    self._cooldown_until = now + self._cooldown_s
            else:
                self._idle_streak = 0
                self._cooldown_until = 0.0
        return sample


# ------------------------------------------------------------ 采集器 ----
class TelemetryCollector:
    """无 Qt 依赖的纯读采集器（可在测试中注入路径 / 时钟 / NVML）。"""

    def __init__(
        self,
        paths: TelemetryPaths | None = None,
        *,
        nvml: NvmlReader | None = None,
        mux: str | None = None,
        hud_max_age: float = HUD_MAX_AGE_S,
        nvme_refresh_s: float = NVME_REFRESH_S,
    ) -> None:
        self.paths = paths or TelemetryPaths()
        self.nvml = nvml or NvmlReader()
        self._mux_override = mux
        self._hud_max_age = float(hud_max_age)
        self._nvme_refresh_s = float(nvme_refresh_s)

        self._hwmon_map: dict[str, Path] | None = None
        self._hwmon_scan_t = -1e18
        self._zenergy_paths: list[Path] | None = None
        self._k10temp_cache: dict[str, Path] | None = None
        self._rapl_range: int | None = None
        self._prev_pkg: tuple[int, float] | None = None
        self._prev_rapl_core: tuple[int, float] | None = None
        self._prev_zenergy: dict[str, int] | None = None
        self._prev_z_time: float | None = None
        self._nvme_cache: list[dict[str, Any]] | None = None
        self._nvme_time = -1e18
        self._mux_cache: str | None = None
        self._overhead: float | None = None
        self._wall_params: tuple[float, float] | None = None

    def close(self) -> None:
        """释放 NVML 句柄（线程退出时调用）。"""
        try:
            self.nvml.shutdown()
        except Exception:  # noqa: BLE001
            pass

    # ---------------------------------------------------------- 硬件发现 ----
    def _scan_hwmon(self, *, force: bool = False) -> dict[str, Path]:
        if self._hwmon_map is not None and not force:
            return self._hwmon_map
        mapping: dict[str, Path] = {}
        try:
            entries = sorted(self.paths.hwmon_root.glob("hwmon*"))
        except OSError:
            entries = []
        for entry in entries:
            name = _read_text(entry / "name")
            if name and name not in mapping:
                mapping[name] = entry
        self._hwmon_map = mapping
        self._hwmon_scan_t = time.monotonic()
        return mapping

    def _hwmon_dir(self, name: str) -> Path | None:
        mapping = self._scan_hwmon()
        path = mapping.get(name)
        if path is not None:
            if path.exists():
                return path
            mapping = self._scan_hwmon(force=True)
            path = mapping.get(name)
            if path is not None:
                return path
        if name == "uniwill":
            for key, p in mapping.items():
                if "uniwill" in key and p.exists():
                    return p
        if name == "ryzen_pmtable" and (time.monotonic() - self._hwmon_scan_t) >= 15.0:
            mapping = self._scan_hwmon(force=True)
            return mapping.get(name)
        return None

    def _zenergy_channels(self) -> list[Path]:
        if self._zenergy_paths is not None:
            return self._zenergy_paths
        hw = self._hwmon_dir("zenergy")
        channels: list[Path] = []
        if hw is not None:
            try:
                label_files = sorted(hw.glob("energy*_label"))
            except OSError:
                label_files = []
            for label_path in label_files:
                label = _read_text(label_path)
                if not label or not label.startswith("Ecore"):
                    continue  # 跳过 Esocket*，只统计物理核心
                input_path = label_path.with_name(label_path.name[:-6] + "_input")
                try:
                    exists = input_path.exists()
                except OSError:
                    exists = False
                if exists:
                    channels.append(input_path)
        self._zenergy_paths = channels
        return channels

    def _k10temp_paths(self) -> dict[str, Path]:
        if self._k10temp_cache is not None:
            return self._k10temp_cache
        mapping: dict[str, Path] = {}
        hw = self._hwmon_dir("k10temp")
        if hw is not None:
            try:
                label_files = sorted(hw.glob("temp*_label"))
            except OSError:
                label_files = []
            for label_path in label_files:
                label = _read_text(label_path)
                if label not in ("Tctl", "Tccd1", "Tccd2"):
                    continue
                input_path = label_path.with_name(label_path.name[:-6] + "_input")
                try:
                    if input_path.exists():
                        mapping[label] = input_path
                except OSError:
                    pass
            if not mapping:
                # 没有 label 文件的旧内核：回退到已知索引
                for label, filename in (
                    ("Tctl", "temp1_input"),
                    ("Tccd1", "temp3_input"),
                    ("Tccd2", "temp4_input"),
                ):
                    candidate = hw / filename
                    try:
                        if candidate.exists():
                            mapping[label] = candidate
                    except OSError:
                        pass
        self._k10temp_cache = mapping
        return mapping

    def _max_energy_range(self) -> int:
        if self._rapl_range is None:
            value = _read_int(self.paths.rapl_max_range)
            self._rapl_range = value if value and value > 0 else RAPL_DEFAULT_RANGE_UJ
        return self._rapl_range

    def _detect_mux(self) -> str:
        if self._mux_override is not None:
            return self._mux_override
        if self._mux_cache in ("direct", "hybrid"):
            return self._mux_cache
        try:
            connectors = sorted(self.paths.drm_root.glob("card*-eDP-*"))
        except OSError:
            connectors = []
        for connector in connectors:
            try:
                if _read_text(connector / "status") != "connected":
                    continue
                device = os.path.realpath(connector / "device")
            except OSError:
                continue
            owner = (
                "direct"
                if "01:00.0" in device
                else ("hybrid" if "06:00.0" in device else "?")
            )
            if owner in ("direct", "hybrid"):
                self._mux_cache = owner
            return owner
        return "?"

    # ---------------------------------------------------------- CPU ----
    def _collect_cpu(self, now_mono: float) -> dict[str, Any]:
        pkg_w: float | None = None
        pkg = _read_int(self.paths.rapl_package)
        if pkg is not None:
            if self._prev_pkg is not None:
                prev_value, prev_t = self._prev_pkg
                dt = now_mono - prev_t
                if dt > 0:
                    delta = pkg - prev_value
                    if delta < 0:
                        delta += self._max_energy_range()
                    if delta >= 0:
                        pkg_w = round(delta / dt / 1e6, 2)
            self._prev_pkg = (pkg, now_mono)

        core_w = self._collect_zenergy_w(now_mono)
        if core_w is None:
            core_w = self._collect_rapl_core_w(now_mono)

        soc_w = (
            round(max(0.0, pkg_w - core_w), 2)
            if pkg_w is not None and core_w is not None
            else None
        )

        freq_mhz: float | None = None
        raw_freq = _read_float(self.paths.cpu_freq)
        if raw_freq is not None:
            freq_mhz = round(raw_freq / 1000.0, 1)

        return {
            "pkg_w": pkg_w,
            "core_w": core_w,
            "soc_w": soc_w,
            "freq_mhz": freq_mhz,
        }

    def _collect_zenergy_w(self, now_mono: float) -> float | None:
        """zenergy Ecore* 通道差分：直接做 64 位范围内的差值，不截断 32 位。"""
        channels = self._zenergy_channels()
        if not channels:
            return None
        current: dict[str, int] = {}
        for channel in channels:
            value = _read_int(channel)
            if value is not None:
                current[str(channel)] = value
        if not current:
            return None
        core_w: float | None = None
        if self._prev_zenergy is not None and self._prev_z_time is not None:
            dt = now_mono - self._prev_z_time
            if dt > 0:
                total_uj = 0
                valid = 0
                for key, value in current.items():
                    previous = self._prev_zenergy.get(key)
                    if previous is None:
                        continue
                    diff = value - previous  # 直接差值，不 & 0xFFFFFFFF
                    if diff < 0:
                        continue  # 计数器重置 / 回绕，跳过该通道
                    total_uj += diff
                    valid += 1
                if valid:
                    core_w = round(total_uj / dt / 1e6, 2)
        self._prev_zenergy = current
        self._prev_z_time = now_mono
        return core_w

    def _collect_rapl_core_w(self, now_mono: float) -> float | None:
        """zenergy 缺失时的回退：intel-rapl:0:0（AMD 上通常只含 cpu0，仅作兜底）。"""
        core = _read_int(self.paths.rapl_core)
        if core is None:
            return None
        core_w: float | None = None
        if self._prev_rapl_core is not None:
            prev_value, prev_t = self._prev_rapl_core
            dt = now_mono - prev_t
            if dt > 0:
                delta = core - prev_value
                if delta < 0:
                    delta += self._max_energy_range()
                if delta >= 0:
                    core_w = round(delta / dt / 1e6, 2)
        self._prev_rapl_core = (core, now_mono)
        return core_w

    # ---------------------------------------------------------- 温度 ----
    def _collect_temps(self) -> dict[str, float | None]:
        paths = self._k10temp_paths()
        result: dict[str, float | None] = {"tctl": None, "tccd1": None, "tccd2": None}
        for key, label in (("tctl", "Tctl"), ("tccd1", "Tccd1"), ("tccd2", "Tccd2")):
            path = paths.get(label)
            if path is None:
                continue
            raw = _read_float(path)
            if raw is not None:
                result[key] = round(raw / 1000.0, 1)
        return result

    # -------------------------------------------------------- PM Table --
    def _collect_pmtable(self) -> dict[str, float | None]:
        hw = self._hwmon_dir("ryzen_pmtable")
        if hw is None:
            return {}
        out: dict[str, float | None] = {}
        for key, fname, div in (
            ("pkg_w", "power1_input", 1_000_000.0),
            ("vddcr_vdd_w", "power2_input", 1_000_000.0),
            ("vddcr_soc_w", "power3_input", 1_000_000.0),
            ("vdd_misc_w", "power4_input", 1_000_000.0),
            ("vddio_mem_w", "power5_input", 1_000_000.0),
            ("vcore_peak_v", "in0_input", 1000.0),
            ("vcore_avg_v", "in1_input", 1000.0),
        ):
            raw = _read_float(hw / fname)
            if raw is not None:
                digits = 3 if key.endswith("_v") else 2
                out[key] = round(raw / div, digits)
        return out

    # ---------------------------------------------------------- 核显 ----
    def _collect_igpu(self) -> dict[str, float | None]:
        result: dict[str, float | None] = {"power_w": None, "temp_c": None}
        hw = self._hwmon_dir("amdgpu")
        if hw is None:
            return result
        power = _read_float(hw / "power1_input")
        if power is not None:
            result["power_w"] = round(power / 1e6, 3)
        temp = _read_float(hw / "temp1_input")
        if temp is not None:
            result["temp_c"] = round(temp / 1000.0, 1)
        return result

    # ---------------------------------------------------------- 风扇 / HUD ----
    def _file_fresh(self, path: Path, now_wall: float) -> bool:
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return False
        if now_wall is None:
            now_wall = time.time()
        return abs(now_wall - mtime) <= self._hud_max_age

    def _collect_hud(self, now_wall: float) -> tuple[str | None, dict[str, int | None]]:
        ec_mode: str | None = None
        if self._file_fresh(self.paths.hud_mode, now_wall):
            text = _read_text(self.paths.hud_mode) or ""
            match = _RE_HUD_MODE.search(text)
            if match:
                raw = match.group(1).strip()
                if raw and raw != "N/A":
                    ec_mode = _HUD_EC_LABELS.get(raw, raw)

        fans: dict[str, int | None] = {"cpu_rpm": None, "gpu_rpm": None}
        if self._file_fresh(self.paths.hud_fan, now_wall):
            text = _read_text(self.paths.hud_fan) or ""
            match = _RE_HUD_FAN.search(text)
            if match:
                if match.group(1) != "-":
                    fans["cpu_rpm"] = int(match.group(1))
                if match.group(2) != "-":
                    fans["gpu_rpm"] = int(match.group(2))

        # 风扇缓存缺失 / 过期 / 空值时，用 uniwill hwmon 兜底
        if fans["cpu_rpm"] is None or fans["gpu_rpm"] is None:
            hw = self._hwmon_dir("uniwill")
            if hw is not None:
                if fans["cpu_rpm"] is None:
                    value = _read_float(hw / "fan1_input")
                    if value is not None:
                        fans["cpu_rpm"] = int(round(value))
                if fans["gpu_rpm"] is None:
                    value = _read_float(hw / "fan2_input")
                    if value is not None:
                        fans["gpu_rpm"] = int(round(value))
        return ec_mode, fans

    def _collect_hud_power(self, now_wall: float) -> dict[str, Any] | None:
        if not self._file_fresh(self.paths.hud_power, now_wall):
            return None
        text = _read_text(self.paths.hud_power) or ""
        if not text:
            return None
        out: dict[str, float | int] = {}
        for tok in text.split():
            if "=" not in tok:
                continue
            k, v = tok.split("=", 1)
            try:
                out[k] = int(v) if k in ("DC_IN", "SYS") else float(v)
            except ValueError:
                pass
        if "DC_IN" not in out:
            return None
        res = {
            "dc_in_w": out["DC_IN"],
            "sys_w": out.get("SYS"),
            "adapter_v": out.get("V"),
            "adapter_a": out.get("A"),
        }
        if "ADPT_W" in out:
            res["adapter_w"] = out["ADPT_W"]
        return res

    # ---------------------------------------------------------- NVMe ----
    def _collect_nvme(self, now_mono: float) -> list[dict[str, Any]]:
        if (
            self._nvme_cache is None
            or now_mono - self._nvme_time >= self._nvme_refresh_s
        ):
            entries: list[dict[str, Any]] = []
            try:
                devices = sorted(self.paths.nvme_root.glob("nvme*"))
            except OSError:
                devices = []
            for device in devices:
                try:
                    if not device.is_dir():
                        continue
                except OSError:
                    continue
                model = _read_text(device / "model") or device.name
                temp_c: float | None = None
                try:
                    temp_paths = sorted(device.glob("hwmon*/temp1_input"))
                except OSError:
                    temp_paths = []
                for temp_path in temp_paths:
                    raw = _read_float(temp_path)
                    if raw is not None:
                        temp_c = round(raw / 1000.0, 1)
                        break
                entries.append({"name": model.strip(), "temp_c": temp_c})
                if len(entries) >= 2:
                    break
            self._nvme_cache = entries
            self._nvme_time = now_mono
        return [dict(entry) for entry in (self._nvme_cache or [])]

    # ---------------------------------------------------------- 独显 ----
    def _collect_dgpu(self) -> dict[str, Any]:
        state = _read_text(self.paths.power_state) or None
        mux = self._detect_mux()
        try:
            return self.nvml.read(state, mux)
        except Exception as exc:  # noqa: BLE001
            return {
                "state": state,
                "sleeping": state != "D0",
                "error": f"{type(exc).__name__}: {exc}",
            }

    # ---------------------------------------------------------- 整机估算 ----
    def _wall_power_params(self) -> tuple[float, float]:
        if self._wall_params is not None:
            return self._wall_params
        overhead, eff = read_wall_power_params(toml_path=self.paths.jlpower_toml)
        if self._overhead is not None:
            overhead = self._overhead
        self._wall_params = (overhead, eff)
        return self._wall_params

    def _platform_overhead_w(self) -> float:
        return self._wall_power_params()[0]

    def _battery_power_w(self) -> tuple[str | None, float | None]:
        try:
            status = _read_text(self.paths.battery_status)
            if status not in ("Discharging", "Charging"):
                return status, None
            current = _read_float(self.paths.battery_current)
            voltage = _read_float(self.paths.battery_voltage)
            if current is None or voltage is None:
                return status, None
            return status, round(abs(current) / 1e6 * voltage / 1e6, 2)
        except (OSError, ValueError):
            return None, None

    def _battery_discharge_w(self) -> float | None:
        status, watts = self._battery_power_w()
        return watts if status == "Discharging" else None

    def _compute_wall_w(
        self,
        cpu: dict[str, Any],
        dgpu: dict[str, Any],
        igpu: dict[str, Any],
    ) -> float | None:
        bat_status, bat_w = self._battery_power_w()
        if bat_status == "Discharging" and bat_w is not None:
            return bat_w
        pkg_w = _finite_number(cpu.get("pkg_w"))
        if pkg_w is None:
            return None
        dgpu_w = 0.0
        if not dgpu.get("sleeping"):
            value = _finite_number(dgpu.get("power_w"))
            if value is not None:
                dgpu_w = value
        igpu_w = _finite_number(igpu.get("power_w")) or 0.0
        charge_w = bat_w if (bat_status == "Charging" and bat_w is not None) else 0.0
        overhead_w, ac_efficiency = self._wall_power_params()
        return estimate_ac_wall_w(
            pkg_w + dgpu_w + igpu_w,
            charge_w=charge_w,
            overhead_w=overhead_w,
            ac_efficiency=ac_efficiency,
        )

    # ---------------------------------------------------------- 入口 ----
    def collect(
        self,
        *,
        now_mono: float | None = None,
        now_wall: float | None = None,
    ) -> dict[str, Any]:
        """返回一次完整只读快照；任何单节点失败都只让对应字段为 ``None``。"""
        mono = time.monotonic() if now_mono is None else float(now_mono)
        wall = time.time() if now_wall is None else float(now_wall)

        try:
            cpu = self._collect_cpu(mono)
        except Exception:  # noqa: BLE001
            cpu = {"pkg_w": None, "core_w": None, "soc_w": None, "freq_mhz": None}
        try:
            temps = self._collect_temps()
        except Exception:  # noqa: BLE001
            temps = {"tctl": None, "tccd1": None, "tccd2": None}
        try:
            dgpu = self._collect_dgpu()
        except Exception:  # noqa: BLE001
            dgpu = {"state": None, "sleeping": True}
        try:
            igpu = self._collect_igpu()
        except Exception:  # noqa: BLE001
            igpu = {"power_w": None, "temp_c": None}
        try:
            nvme = self._collect_nvme(mono)
        except Exception:  # noqa: BLE001
            nvme = []
        try:
            ec_mode, fans = self._collect_hud(wall)
        except Exception:  # noqa: BLE001
            ec_mode, fans = None, {"cpu_rpm": None, "gpu_rpm": None}
        try:
            wall_w = self._compute_wall_w(cpu, dgpu, igpu)
        except Exception:  # noqa: BLE001
            wall_w = None
        try:
            pmtable = self._collect_pmtable()
        except Exception:  # noqa: BLE001
            pmtable = {}

        return {
            "ts": wall,
            "cpu": cpu,
            "temps": temps,
            "dgpu": dgpu,
            "igpu": igpu,
            "nvme": nvme,
            "fans": fans,
            "ec_mode": ec_mode,
            "ec_power": self._collect_hud_power(now_wall),
            "wall_w": wall_w,
            "pmtable": pmtable,
        }


# ------------------------------------------------------------ Qt 服务 ----
class _TelemetryWorker(QObject):
    sample = Signal(dict)

    def __init__(self, collector: TelemetryCollector, interval_ms: int = 1000) -> None:
        super().__init__()
        self._collector = collector
        self._interval_ms = max(100, int(interval_ms))
        self._timer: QTimer | None = None
        self._stopping = False

    @Slot()
    def start(self) -> None:
        if self._timer is None:
            self._timer = QTimer()
            self._timer.setInterval(self._interval_ms)
            self._timer.timeout.connect(self._tick)
        self._timer.start()
        self._tick()

    @Slot()
    def stop(self) -> None:
        self._stopping = True
        if self._timer is not None:
            try:
                self._timer.stop()
            except Exception:  # noqa: BLE001
                pass
        self._collector.close()

    def _tick(self) -> None:
        if self._stopping:
            return
        try:
            data = self._collector.collect()
        except Exception as exc:  # noqa: BLE001 - 采集异常绝不终止线程
            data = {"ts": time.time(), "error": f"{type(exc).__name__}: {exc}"}
        self.sample.emit(data)


class TelemetryService(QObject):
    """把 1s 采集放到独立 QThread，通过 ``sample`` 信号把 dict 发回主线程。"""

    sample = Signal(dict)
    _stop_requested = Signal()

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        collector: TelemetryCollector | None = None,
        interval_ms: int = 1000,
    ) -> None:
        super().__init__(parent)
        self._collector = collector or TelemetryCollector()
        self._thread = QThread(self)
        self._thread.setObjectName("jlpower-telemetry")
        self._worker = _TelemetryWorker(self._collector, interval_ms)
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.start)
        self._stop_requested.connect(self._worker.stop)
        self._worker.sample.connect(self._on_worker_sample)

    @property
    def collector(self) -> TelemetryCollector:
        return self._collector

    @property
    def thread(self) -> QThread:
        return self._thread

    @Slot(dict)
    def _on_worker_sample(self, data: dict) -> None:
        self.sample.emit(data)

    def start(self) -> None:
        if not self._thread.isRunning():
            self._thread.start()

    def stop(self) -> None:
        if self._thread.isRunning():
            self._stop_requested.emit()
            self._thread.quit()
            if not self._thread.wait(2500):
                self._stop_requested.emit()
                self._thread.wait(2500)
        # 若 stop 槽未能在事件循环退出前执行，这里兜底释放 NVML 句柄
        self._collector.close()
