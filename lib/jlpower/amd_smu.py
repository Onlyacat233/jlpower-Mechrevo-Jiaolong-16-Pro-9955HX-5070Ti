"""AMD Zen 4/5 (Fire Range / Granite Ridge) RSMU 邮箱与 Curve Shaper 后端。

通过 root 读写 `/sys/bus/pci/devices/0000:00:00.0/config` 的 PCI SMN 窗口
（`0x60` 索引 / `0x64` 数据）直接与 RSMU 通信，无需额外 `ryzen_smu` 内核模块。
参考 ZenStates-Core `Zen4Settings.cs` 与 `SetCurveShaperMargin.cs` 实现。
"""

from __future__ import annotations

import fcntl
import os
import struct
import time
from typing import Any

from .core import clamp

PCI_CFG_PATH = "/sys/bus/pci/devices/0000:00:00.0/config"
SMN_LOCK_PATH = "/run/jlpower/smn.lock"

RSMU_MSG = 0x03B10524
RSMU_RSP = 0x03B10570
RSMU_ARG = 0x03B10A40

MSG_GET_CO_PER_CORE = 0xD5
MSG_SET_CURVE_SHAPER = 0xA6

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

    def send_rsmu(self, msg: int, arg0: int = 0) -> tuple[int, int]:
        os.makedirs(os.path.dirname(self.lock_path), exist_ok=True)
        with open(self.lock_path, "w", encoding="utf-8") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            try:
                with open(self.pci_cfg_path, "r+b", buffering=0) as f:
                    fd = f.fileno()
                    self._smn_write(fd, RSMU_RSP, 0)
                    for i in range(6):
                        self._smn_write(fd, RSMU_ARG + i * 4, arg0 if i == 0 else 0)
                    self._smn_write(fd, RSMU_MSG, msg)
                    rsp = 0
                    for _ in range(1000):
                        rsp = self._smn_read(fd, RSMU_RSP)
                        if rsp != 0:
                            break
                        time.sleep(0.001)
                    out0 = self._smn_read(fd, RSMU_ARG)
                    return rsp, out0
            finally:
                fcntl.flock(lk, fcntl.LOCK_UN)

    def get_core_co(self, core_idx: int) -> int | None:
        rsp, raw = self.send_rsmu(MSG_GET_CO_PER_CORE, int(core_idx) << 20)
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
