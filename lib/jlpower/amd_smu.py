"""AMD Zen 4/5 (Fire Range / Granite Ridge) RSMU 邮箱与 Curve Shaper 后端。

通过 root 读写 `/sys/bus/pci/devices/0000:00:00.0/config` 的 PCI SMN 窗口
（`0x60` 索引 / `0x64` 数据）直接与 RSMU 通信，无需额外 `ryzen_smu` 内核模块。
参考 ZenStates-Core `Zen4Settings.cs` 与 `SetCurveShaperMargin.cs` 实现。
"""

from __future__ import annotations

import contextlib
import fcntl
import math
import os
import struct
import time
from typing import Any

from .core import clamp

PCI_CFG_PATH = "/sys/bus/pci/devices/0000:00:00.0/config"
SMN_LOCK_PATH = "/run/jlpower/smn.lock"
PMTABLE_PAUSED_PATH = "/sys/kernel/ryzen_pmtable/paused"

RSMU_MSG = 0x03B10524
RSMU_RSP = 0x03B10570
RSMU_ARG = 0x03B10A40

MSG_GET_CO_PER_CORE = 0xD5
MSG_SET_CURVE_SHAPER = 0xA6


def encode_co_core_id(core_idx: int) -> int:
    """将逻辑核心索引 (0..15) 编码为 Zen 4/5 RSMU 核心 ID: ((ccd << 8) | core_in_ccd)。"""
    idx = int(core_idx)
    if idx < 0:
        raise ValueError(f"核心索引不能为负: {idx}")
    return ((idx // 8) << 8) | (idx % 8)

TIERS: dict[str, int] = {
    "min": 0,
    "minimum": 0,
    "low": 1,
    "med": 2,
    "medium": 2,
    "high": 3,
    "max": 4,
    "maximum": 4,
}


def encode_curve_shaper_arg(
    tier: int,
    low: int = 0,
    med: int = 0,
    high: int = 0,
    enable: bool = True,
) -> int:
    """编码 0xA6 参数: [high:8][med:8][low:8][en:1][tier:7]。"""
    if not (0 <= tier <= 4):
        raise ValueError(f"Curve Shaper 频段索引越界: {tier}（应为 0..4）")
    lo_b = clamp(int(low), -50, 30) & 0xFF
    md_b = clamp(int(med), -50, 30) & 0xFF
    hi_b = clamp(int(high), -50, 30) & 0xFF
    en_bit = (1 << 7) if enable else 0
    return (hi_b << 24) | (md_b << 16) | (lo_b << 8) | en_bit | (tier & 0x7F)


def parse_curve_shaper_cfg(cfg: dict[str, Any]) -> list[tuple[int, int, int, int]]:
    """把配置字典解析为 [(tier, low, med, high), ...]。"""
    out: list[tuple[int, int, int, int]] = []
    for k, v in cfg.items():
        key = str(k).strip().lower()
        if key not in TIERS:
            continue
        tier = TIERS[key]
        if isinstance(v, (int, float)):
            iv = int(v)
            out.append((tier, iv, iv, iv))
        elif isinstance(v, (list, tuple)) and len(v) >= 3:
            out.append((tier, int(v[0]), int(v[1]), int(v[2])))
        elif isinstance(v, dict):
            out.append((
                tier,
                int(v.get("low", 0)),
                int(v.get("med", v.get("medium", 0))),
                int(v.get("high", 0)),
            ))
    out.sort(key=lambda x: x[0])
    return out


@contextlib.contextmanager
def smn_transaction(
    lock_path: str = SMN_LOCK_PATH,
    pause_path: str = PMTABLE_PAUSED_PATH,
):
    """串行化 SMN/RSMU 访问，并在需要时短暂暂停 ryzen_pmtable 刷表以防与用户态竞争。"""
    import tempfile

    lk = None
    locked = False
    for cand in (
        lock_path,
        os.path.join(tempfile.gettempdir(), f"jlpower-smn-{os.geteuid()}.lock"),
    ):
        try:
            parent = os.path.dirname(cand)
            if parent:
                os.makedirs(parent, exist_ok=True)
            lk = open(cand, "w", encoding="utf-8")
            fcntl.flock(lk, fcntl.LOCK_EX)
            locked = True
            break
        except OSError:
            if lk is not None:
                lk.close()
                lk = None
    did_pause = False
    try:
        if pause_path and os.path.exists(pause_path):
            try:
                with open(pause_path, "r+", encoding="utf-8") as pf:
                    cur = pf.read().strip()
                    if cur == "0":
                        pf.seek(0)
                        pf.write("1\n")
                        pf.flush()
                        did_pause = True
            except OSError:
                pass
        yield
    finally:
        if did_pause:
            try:
                with open(pause_path, "w", encoding="utf-8") as pf:
                    pf.write("0\n")
            except OSError:
                pass
        if lk is not None:
            try:
                if locked:
                    fcntl.flock(lk, fcntl.LOCK_UN)
            finally:
                lk.close()


class SmnMailbox:
    """串行化 PCI SMN RSMU 访问。"""

    def __init__(self, pci_cfg_path: str = PCI_CFG_PATH, lock_path: str = SMN_LOCK_PATH):
        self.pci_cfg_path = pci_cfg_path
        self.lock_path = lock_path

    @staticmethod
    def _smn_read(fd: int, addr: int) -> int:
        os.pwrite(fd, struct.pack("<I", addr), 0x60)
        return struct.unpack("<I", os.pread(fd, 4, 0x64))[0]

    @staticmethod
    def _smn_write(fd: int, addr: int, val: int) -> None:
        os.pwrite(fd, struct.pack("<I", addr), 0x60)
        os.pwrite(fd, struct.pack("<I", val & 0xFFFFFFFF), 0x64)

    def send_rsmu_full(self, msg: int, *args: int) -> tuple[int, list[int]]:
        with smn_transaction(self.lock_path):
            with open(self.pci_cfg_path, "r+b", buffering=0) as f:
                fd = f.fileno()
                self._smn_write(fd, RSMU_RSP, 0)
                for i in range(6):
                    val = int(args[i]) & 0xFFFFFFFF if i < len(args) else 0
                    self._smn_write(fd, RSMU_ARG + i * 4, val)
                self._smn_write(fd, RSMU_MSG, msg)
                rsp = 0
                for _ in range(1000):
                    rsp = self._smn_read(fd, RSMU_RSP)
                    if rsp != 0:
                        break
                    time.sleep(0.001)
                out = [self._smn_read(fd, RSMU_ARG + i * 4) for i in range(6)]
                return rsp, out

    def send_rsmu(self, msg: int, *args: int) -> tuple[int, int]:
        rsp, out = self.send_rsmu_full(msg, *args)
        return rsp, out[0]

    def get_core_co(self, core_idx: int) -> int | None:
        rsp, raw = self.send_rsmu(MSG_GET_CO_PER_CORE, encode_co_core_id(core_idx) << 20)
        if rsp != 1:
            return None
        return struct.unpack("<i", struct.pack("<I", raw))[0]

    def set_curve_shaper(
        self,
        tier: int,
        low: int = 0,
        med: int = 0,
        high: int = 0,
        enable: bool = True,
    ) -> tuple[bool, str]:
        arg0 = encode_curve_shaper_arg(tier, low, med, high, enable=enable)
        rsp, _ = self.send_rsmu(MSG_SET_CURVE_SHAPER, arg0)
        if rsp != 1:
            return False, f"RSMU 0xA6 返回 0x{rsp:02X}"
        return True, f"tier={tier}({low}/{med}/{high})"

    def apply_curve_shaper(self, cfg: dict[str, Any]) -> tuple[bool, str]:
        items = parse_curve_shaper_cfg(cfg)
        if not items:
            return True, "空配置"
        applied: list[str] = []
        for tier, lo, md, hi in items:
            ok, msg = self.set_curve_shaper(tier, lo, md, hi, enable=True)
            if not ok:
                return False, msg
            applied.append(msg)
        return True, " ".join(applied)

    def clear_curve_shaper(self) -> tuple[bool, str]:
        for tier in range(5):
            ok, msg = self.set_curve_shaper(tier, 0, 0, 0, enable=False)
            if not ok:
                return False, msg
        return True, "已清零 5 个 Curve Shaper 频段"


class PmTableBackend:
    """读取 ryzen_pmtable 内核模块导出的 Fire Range (0x00621202) PM Table 遥测。"""

    SYSFS_DIR = "/sys/kernel/ryzen_pmtable"
    EXPECTED_VER = 0x00621202
    EXPECTED_SIZE = 0x0994
    NUM_CORES = 16

    @staticmethod
    def _f32(raw: bytes, off: int, digits: int = 3) -> float | None:
        if off < 0 or off + 4 > len(raw):
            return None
        val = struct.unpack_from("<f", raw, off)[0]
        if not math.isfinite(val):
            return None
        return round(val, digits)

    @classmethod
    def read_meta(cls, sysfs_dir: str = SYSFS_DIR) -> dict[str, Any]:
        if not os.path.isdir(sysfs_dir):
            return {"available": False}
        out: dict[str, Any] = {"available": True, "path": sysfs_dir}
        for key, fname in (
            ("smu_version", "smu_version"),
            ("pm_table_version", "pm_table_version"),
            ("pm_table_size", "pm_table_size"),
            ("min_interval_ms", "min_interval_ms"),
        ):
            try:
                with open(os.path.join(sysfs_dir, fname), encoding="utf-8") as fh:
                    txt = fh.read().strip()
                out[key] = int(txt, 0) if key in ("pm_table_size", "min_interval_ms") else txt
            except (OSError, ValueError):
                out[key] = None
        return out

    @classmethod
    def parse_pm_table(cls, raw: bytes, ver: int = EXPECTED_VER) -> dict[str, Any]:
        if len(raw) < cls.EXPECTED_SIZE or ver != cls.EXPECTED_VER:
            return {}
        f = cls._f32
        cores: list[dict[str, Any]] = []
        for i in range(cls.NUM_CORES):
            step = i * 4
            cores.append({
                "id": i,
                "power_w": f(raw, 0x04B4 + step, 3),
                "volt_v": f(raw, 0x04F4 + step, 3),
                "temp_c": f(raw, 0x0534 + step, 2),
                "freq_ghz": f(raw, 0x0574 + step, 3),
                "c0_pct": f(raw, 0x05F4 + step, 2),
                "cc6_pct": f(raw, 0x0634 + step, 2),
                "eff_mhz": f(raw, 0x07B4 + step, 1),
            })
        return {
            "stapm_limit_w": f(raw, 0x0000, 1),
            "stapm_w": f(raw, 0x0004, 2),
            "ppt_limit_w": f(raw, 0x0008, 1),
            "pkg_w": f(raw, 0x000C, 2),
            "ppt_slow_limit_w": f(raw, 0x0010, 1),
            "vdd_tdc_limit_a": f(raw, 0x0020, 1),
            "vdd_tdc_a": f(raw, 0x0024, 2),
            "tctl_limit_c": f(raw, 0x0028, 1),
            "tctl_c": f(raw, 0x002C, 2),
            "vcore_peak_v": f(raw, 0x0048, 3),
            "vcore_avg_v": f(raw, 0x004C, 3),
            "vddcr_vdd_w": f(raw, 0x0050, 2),
            "vddcr_soc_w": f(raw, 0x0054, 2),
            "vdd_misc_w": f(raw, 0x0058, 2),
            "vddio_mem_w": f(raw, 0x005C, 2),
            "vdd_edc_limit_a": f(raw, 0x00FC, 1),
            "vdd_edc_a": f(raw, 0x0100, 2),
            "tccd1_c": f(raw, 0x094C, 2),
            "tccd2_c": f(raw, 0x0950, 2),
            "cores": cores,
        }

    @classmethod
    def read_snapshot(cls, sysfs_dir: str = SYSFS_DIR) -> dict[str, Any] | None:
        tbl_path = os.path.join(sysfs_dir, "pm_table")
        if not os.path.exists(tbl_path):
            return None
        meta = cls.read_meta(sysfs_dir)
        ver_raw = meta.get("pm_table_version")
        if not ver_raw:
            return {**meta, "supported": False}
        try:
            ver = int(ver_raw, 16) if isinstance(ver_raw, str) else int(ver_raw)
        except ValueError:
            return {**meta, "supported": False}
        try:
            with open(tbl_path, "rb") as fh:
                raw = fh.read()
        except OSError:
            return None
        parsed = cls.parse_pm_table(raw, ver=ver)
        if not parsed:
            return {**meta, "supported": False}
        return {**meta, "supported": True, **parsed}

    @classmethod
    def read_summary(cls, sysfs_dir: str = SYSFS_DIR) -> dict[str, Any]:
        snap = cls.read_snapshot(sysfs_dir)
        if not snap or not snap.get("supported"):
            return {"available": False}
        return {
            "available": True,
            "smu_version": snap.get("smu_version"),
            "pm_table_version": snap.get("pm_table_version"),
            "stapm_limit_w": snap.get("stapm_limit_w"),
            "stapm_w": snap.get("stapm_w"),
            "ppt_limit_w": snap.get("ppt_limit_w"),
            "ppt_slow_limit_w": snap.get("ppt_slow_limit_w"),
            "pkg_w": snap.get("pkg_w"),
            "vdd_tdc_limit_a": snap.get("vdd_tdc_limit_a"),
            "vdd_tdc_a": snap.get("vdd_tdc_a"),
            "vdd_edc_limit_a": snap.get("vdd_edc_limit_a"),
            "vdd_edc_a": snap.get("vdd_edc_a"),
            "vddcr_vdd_w": snap.get("vddcr_vdd_w"),
            "vddcr_soc_w": snap.get("vddcr_soc_w"),
            "vdd_misc_w": snap.get("vdd_misc_w"),
            "vddio_mem_w": snap.get("vddio_mem_w"),
            "vcore_peak_v": snap.get("vcore_peak_v"),
            "vcore_avg_v": snap.get("vcore_avg_v"),
            "tctl_c": snap.get("tctl_c"),
            "tccd1_c": snap.get("tccd1_c"),
            "tccd2_c": snap.get("tccd2_c"),
        }
