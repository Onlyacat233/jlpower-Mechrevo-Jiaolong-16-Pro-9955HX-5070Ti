"""底层动作层：EC / MUX / CPU / GPU / 状态检测。

每个后端都遵守两条纪律：
  1. 只做「一次一个动作」，不猜测、不批量盲写；
  2. 写操作尽量读回校验，失败立即报告（不吞异常）。
"""

from __future__ import annotations

import fcntl
import glob
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from .core import Config, Step, clamp, log, parse_hex_response, read_text, write_text

# =============================================================== EC ==========
class ECBackend:
    """通过 acpi_call 调 ACPI 方法读写 EC RAM。

    本机 EC 的 ACPI 入口是 INOU0000 设备上的 ECRR / ECRW 方法，
    地址空间是 16 位扩展寻址（0x0751 这类），不是传统 0x62/0x66 端口。
    """

    LOCK = "/run/jlpower/ec.lock"

    def __init__(self, cfg: Config):
        self.cfg = cfg
        sec = cfg.section("ec")
        self.enabled = bool(sec.get("enabled", True))
        self.path = sec.get("acpi_call", "/proc/acpi/call")
        self.read_m = self._norm(sec.get("read_method", "\\_SB.INOU.ECRR"))
        self.write_m = self._norm(sec.get("write_method", "\\_SB.INOU.ECRW"))
        self.wmi_m = self._norm(sec.get("wmi_method", "\\_SB.AMW0.WMBC"))
        self.verify = bool(sec.get("verify_readback", True))
        # 关键：EC 性能模式归谁管
        #   "key" = 物理键管，OS 只读不写（默认）
        #   "os"  = daemon 写
        self.perf_owner = str(sec.get("perf_mode_owner", "key")).lower()
        # 置 0x0741 bit0 会让 EC 进入"软件接管"，物理键失效——默认绝不碰
        self.set_cc_online = bool(sec.get("set_cc_online", False))
        self._available: bool | None = None
        self._err = ""

    @staticmethod
    def _norm(m: str) -> str:
        m = m.strip()
        return m if m.startswith("\\") else "\\" + m

    # -- 基础 -------------------------------------------------------------
    @property
    def available(self) -> bool:
        if self._available is None:
            self._available = self._ensure()
        return self._available

    def _ensure(self) -> bool:
        if not self.enabled:
            self._err = "配置中已禁用 EC"
            return False
        if not os.path.exists(self.path):
            for mod in ("acpi_call",):
                subprocess.run(["modprobe", mod], capture_output=True, check=False)
            if not os.path.exists(self.path):
                self._err = "acpi_call 未加载（/proc/acpi/call 不存在）"
                return False
        ok, msg = self.read_reg(0x0751)
        if not ok:
            self._err = f"EC 不可读: {msg}"
            return False
        return True

    @property
    def error(self) -> str:
        return self._err

    def _acpi(self, call: str) -> int | None:
        """串行化调用 /proc/acpi/call。"""
        os.makedirs(os.path.dirname(self.LOCK), exist_ok=True)
        with open(self.LOCK, "w") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            try:
                with open(self.path, "w", encoding="utf-8") as fh:
                    fh.write(call)
                raw = read_text(self.path)
            finally:
                fcntl.flock(lk, fcntl.LOCK_UN)
        return parse_hex_response(raw)

    # -- 读写 -------------------------------------------------------------
    def read_reg(self, addr: int) -> tuple[bool, Any]:
        if not self.enabled:
            return False, "disabled"
        try:
            val = self._acpi(f"{self.read_m} 0x{addr:04X}")
        except (RuntimeError, OSError) as exc:
            return False, str(exc)
        if val is None:
            return False, "空返回"
        return True, val

    REG_AP_OEM = 0x0741
    REG_BAT_GATE = 0x0742
    REG_FN_LOCK = 0x074E
    REG_AC_RECOVERY = 0x0726
    REG_CAMERA_CUTOFF = 0x0727
    REG_BAT_PLAT = 0x0770
    REG_BAT_PROT = 0x07A6
    REG_BAT_LIMIT_UP = 0x07B9
    REG_BAT_LIMIT_DN = 0x07D0
    REG_FAN_LATCH = 0x07C6
    REG_RAMFAN_CTRL = 0x0F5F
    REG_DC_IN_HI = 0x0700
    REG_DC_IN_LO = 0x0701
    REG_SYS_W_HI = 0x0702
    REG_SYS_W_LO = 0x0703
    REG_ADP_V = 0x0448
    REG_ADP_A = 0x0449
    REG_EC_UNLOCK = 0x09EE
    BIT_EC_UNLOCK_SMU = 0x20
    BIT_EC_UNLOCK_GPB2 = 0x01
    REG_ADPT_HW = 0x049F
    REG_ADPT_WATT_BCD = 0x08B8
    REG_CHG_IIN_LO = 0x083A
    REG_CHG_IIN_HI = 0x083B
    REG_ADPT_OVR_MAGIC = 0x0DFF
    REG_ADPT_OVR_CASE = 0x0D42
    ADAPTER_TIER_CASES: dict[str, int] = {"280": 0x08, "330": 0x00, "420": 0x0B}
    ADAPTER_CASE_LABELS: dict[int, str] = {0x08: "280", 0x00: "330", 0x0B: "420"}
    REG_CTGP_CTRL = 0x0743
    REG_CTGP_OFFSET = 0x0744
    REG_TPP_OFFSET = 0x0745
    REG_DB_OFFSET = 0x0746
    REG_GPU_CTGP_CUR = 0x09EA
    REG_GPU_TPP_CUR = 0x09EB
    REG_GPU_DB_CUR = 0x09EC
    REG_SUPPORT_2 = 0x0766
    REG_RGB_TRIGGER = 0x0767
    REG_RGB_R = 0x0769
    REG_RGB_G = 0x076A
    REG_RGB_B = 0x076B
    REG_KBD_STATUS = 0x078C
    AUX_SWITCHES = {
        "fn_lock": REG_FN_LOCK,
        "camera_cutoff": REG_CAMERA_CUTOFF,
        "ac_recovery": REG_AC_RECOVERY,
    }

    def validate_write(self, addr: int, value: int) -> tuple[bool, str]:
        """EC 硬件防爆盾（Hardware Blast Shield）：拦截越界地址与危险写入。"""
        if not (0 <= addr <= 0x0FFF):
            return False, f"防爆盾拦截越界 EC 地址 0x{addr:04X}"
        if not (0 <= value <= 0xFF):
            return False, f"防爆盾拦截越界字节值 0x{value:X}"
        if addr == self.REG_RAMFAN_CTRL and value == 0:
            return False, "防爆盾拦截 0x0F5F=0（会触发 EC 5000+ RPM 暴走保护）"
        if addr == self.REG_AP_OEM and self.perf_owner == "key" and not self.set_cc_online and (value & 0x01):
            return False, "防爆盾拦截 0x0741 bit0（物理键模式下禁止接管）"
        if addr == self.REG_BAT_LIMIT_UP and value > 100:
            return False, f"防爆盾拦截电池限充越界值 {value}%（允许 0..100）"
        return True, "ok"

    def write_reg(self, addr: int, value: int, verify: bool | None = None) -> Step:
        name = f"EC[0x{addr:04X}]=0x{value:02X}"
        ok_shield, reason = self.validate_write(addr, value)
        if not ok_shield:
            return Step(name, False, reason)
        if not self.enabled:
            return Step(name, True, "已禁用", skipped=True)
        if not self.available:
            return Step(name, False, self._err)
        try:
            ret = self._acpi(f"{self.write_m} 0x{addr:04X} 0x{value:02X}")
        except (RuntimeError, OSError) as exc:
            return Step(name, False, f"写失败: {exc}")

        # ECRW 的返回值不可靠：本机恒返回 0xFFFFFFFE，但写入确实生效。
        # 所以只把「读回值」当判据，返回值仅用于诊断记录。
        note = f"（方法返回 0x{ret:X}，已忽略）" if ret not in (None, 0) else ""

        if verify if verify is not None else self.verify:
            for _ in range(3):
                time.sleep(0.02)
                ok, back = self.read_reg(addr)
                if not ok:
                    continue
                if int(back) & 0xFF == value & 0xFF:
                    return Step(name, True, f"读回 0x{int(back):02X}{note}")
                time.sleep(0.03)
            ok, back = self.read_reg(addr)
            got = f"0x{int(back):02X}" if ok else "读失败"
            return Step(name, False, f"读回 {got} ≠ 写入 0x{value:02X}{note}")
        return Step(name, True, f"已写{note}")

    # -- 语义化动作 -------------------------------------------------------
    # 官方三档（物理键实际使用的值）：办公 A0 / 均衡 20 / 狂暴 30
    MODE_LABEL = {0xA0: "办公", 0x20: "均衡", 0x30: "狂暴",
                  0x00: "内部0", 0x10: "内部1"}
    FAN_PWM_MAX = 200
    FAN_PWM_MIN_RUN = 40
    REG_PWM_CPU = 0x1804
    REG_PWM_GPU = 0x1809
    REG_TEMP_CPU = 0x043E
    REG_TEMP_GPU = 0x044F
    BIT_FULL_FAN = 0x40

    def current_mode(self) -> dict:
        ok, v = self.read_reg(int(self.cfg.section("ec").get("reg_perf_mode", 0x0751)))
        if not ok:
            return {"value": None, "label": "读失败"}
        val = int(v) & 0xFF
        base = val & ~self.BIT_FULL_FAN
        return {
            "value": val,
            "base": base,
            "full_fan": bool(val & self.BIT_FULL_FAN),
            "label": self.MODE_LABEL.get(base, f"未知0x{val:02X}"),
        }

    def set_perf_mode(self, mode_name: str, force: bool = False) -> Step:
        """写 EC 性能档。

        force=True 用于 jlpower restore —— 即使用户把控制权交给物理键，
        恢复出厂时也必须把 EC 写回官方值，否则会停留在内部态（实测 0x00）。
        """
        sec = self.cfg.section("ec")
        if self.perf_owner == "key" and not force:
            cur = self.current_mode()
            val = cur.get("value")
            val_s = f"0x{val:02X}" if val is not None else "N/A"
            return Step(f"EC.perf={mode_name}", True,
                        f"由物理键管理（当前 {cur['label']} {val_s}），OS 不写",
                        skipped=True)
        table = {
            "office": int(sec.get("perf_office", 0xA0)),
            "balanced": int(sec.get("perf_balanced", 0x20)),
            "beast": int(sec.get("perf_beast", 0x30)),
        }
        if mode_name not in table:
            return Step(f"EC.perf={mode_name}", False, f"未知模式（可选 {list(table)}）")
        # ⚠️ 0x0741 bit0 = "软件接管"。置 1 后物理键失效（实测），所以默认不动它。
        online = int(sec.get("reg_cc_online", 0x0741))
        ok, cur = self.read_reg(online)
        if ok and self.set_cc_online and not (int(cur) & 0x01):
            log().warning("置 0x0741 bit0 会屏蔽物理键，仅因 set_cc_online=true 才写入")
            self.write_reg(online, int(cur) | 0x01)
        return self.write_reg(int(sec.get("reg_perf_mode", 0x0751)), table[mode_name])

    def set_quiet_boost(self, on: int) -> Step:
        reg = int(self.cfg.section("ec").get("reg_quiet_boost", 0x0728))
        return self.write_reg(reg, 0x01 if on else 0x00)

    def fan_level(self) -> dict[str, Any]:
        sec = self.cfg.section("ec")
        out: dict[str, Any] = {}
        for key, reg, be in (("cpu", sec.get("reg_rpm_cpu", 0x0464), True),
                             ("gpu", sec.get("reg_rpm_gpu", 0x046C), True)):
            ok1, hi = self.read_reg(int(reg))
            ok2, lo = self.read_reg(int(reg) + 1)
            if ok1 and ok2:
                a, b = int(hi) & 0xFF, int(lo) & 0xFF
                out[key] = (a << 8 | b) if be else (b << 8 | a)
        for key, reg in (("level_cpu", sec.get("reg_fan_cpu", 0x075B)),
                         ("level_gpu", sec.get("reg_fan_gpu", 0x075C))):
            ok, v = self.read_reg(int(reg))
            if ok:
                out[key] = int(v) & 0xFF
        return out

    # -- WMI (AMW0.WMBC -> RKBC/WKBC) 直控 0x1804/0x1809 风扇 PWM ----------
    @staticmethod
    def _wmi_buf(addr: int, value: int | None = None) -> str:
        buf = bytearray(40)
        buf[0] = addr & 0xFF
        buf[1] = (addr >> 8) & 0xFF
        if value is None:
            buf[5] = 0x01
        else:
            buf[2] = value & 0xFF
        return "b" + buf.hex()

    def wmi_read_reg(self, addr: int) -> tuple[bool, Any]:
        """经 \\_SB.AMW0.WMBC 读取 EC 全地址空间（可访问 0x1804/0x1809）。"""
        if not self.enabled:
            return False, "disabled"
        if not self.available:
            return False, self._err
        try:
            val = self._acpi(f"{self.wmi_m} 0 2 {self._wmi_buf(addr)}")
        except (RuntimeError, OSError) as exc:
            return False, str(exc)
        if val is None or val in (0xFFFFFFFF, 0xFEFEFEFE):
            return False, "WMI 读取超时或空返回"
        return True, int(val) & 0xFF

    def wmi_write_reg(self, addr: int, value: int) -> Step:
        """经 \\_SB.AMW0.WMBC 写 EC 全地址空间，不碰 0x0741 bit0。"""
        name = f"WMI_EC[0x{addr:04X}]=0x{value & 0xFF:02X}"
        if not self.enabled:
            return Step(name, True, "已禁用", skipped=True)
        if not self.available:
            return Step(name, False, self._err)
        try:
            ret = self._acpi(f"{self.wmi_m} 0 2 {self._wmi_buf(addr, value)}")
        except (RuntimeError, OSError) as exc:
            return Step(name, False, f"WMI 写失败: {exc}")
        if ret in (0xFFFFFFFF, 0xFEFEFEFE):
            return Step(name, False, f"WMI 写超时: 0x{ret:X}")
        return Step(name, True, f"已写 0x{value & 0xFF:02X}")

    def read_fan_pwm(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for key, addr in (("pwm_cpu", self.REG_PWM_CPU), ("pwm_gpu", self.REG_PWM_GPU)):
            ok, v = self.wmi_read_reg(addr)
            if ok:
                raw = int(v) & 0xFF
                out[key] = 0 if raw == 1 else raw
        return out

    @classmethod
    def _encode_fan_duty(cls, duty: int) -> int:
        d = clamp(int(duty), 0, cls.FAN_PWM_MAX)
        # 与 tuxedo-drivers 一致：1 代表停转，避免写 0 触发 EC 30% 转 3 分钟行为
        return 1 if d == 0 else d

    def set_fan_pwm(self, cpu_duty: int, gpu_duty: int | None = None,
                    *, force_rearm: bool = False) -> Step:
        """通过 0x0751 bit6 + WMI 0x1804/0x1809 设置双风扇 PWM (0-200)，保留物理键。"""
        name = "EC.fan_pwm"
        if not self.enabled:
            return Step(name, True, "已禁用", skipped=True)
        if not self.available:
            return Step(name, False, self._err)
        reg_mode = int(self.cfg.section("ec").get("reg_perf_mode", 0x0751))
        ok, cur = self.read_reg(reg_mode)
        if not ok:
            return Step(name, False, f"读 0x{reg_mode:04X} 失败: {cur}")
        cur_b = int(cur) & 0xFF
        if force_rearm or not (cur_b & self.BIT_FULL_FAN):
            st_arm = self.write_reg(reg_mode, cur_b | self.BIT_FULL_FAN, verify=False)
            if not st_arm.ok:
                return st_arm

        c_hw = self._encode_fan_duty(cpu_duty)
        g_hw = self._encode_fan_duty(cpu_duty if gpu_duty is None else gpu_duty)
        s1 = self.wmi_write_reg(self.REG_PWM_CPU, c_hw)
        s2 = self.wmi_write_reg(self.REG_PWM_GPU, g_hw)
        ok_all = s1.ok and s2.ok
        detail = f"cpu={cpu_duty} gpu={cpu_duty if gpu_duty is None else gpu_duty}"
        if not ok_all:
            detail = f"{detail} ({s1.detail}; {s2.detail})"
        return Step(name, ok_all, detail)

    def set_fan_pwm_auto(self) -> Step:
        """清除 0x0751 bit6，把风扇控制交还给 EC 原厂自动曲线。"""
        name = "EC.fan_pwm=auto"
        if not self.enabled:
            return Step(name, True, "已禁用", skipped=True)
        if not self.available:
            return Step(name, False, self._err)
        reg_mode = int(self.cfg.section("ec").get("reg_perf_mode", 0x0751))
        ok, cur = self.read_reg(reg_mode)
        if not ok:
            return Step(name, False, f"读 0x{reg_mode:04X} 失败: {cur}")
        cur_b = int(cur) & 0xFF
        if not (cur_b & self.BIT_FULL_FAN):
            return Step(name, True, "已处于 EC 自动", skipped=True)
        return self.write_reg(reg_mode, cur_b & ~self.BIT_FULL_FAN)

    def battery_limit_status(self) -> dict[str, Any]:
        """读取同方 EC 电池限充状态（0x07B9 / 0x07A6 / 0x0742 / 0x0770）。"""
        if not self.enabled or not self.available:
            return {"available": False}
        out: dict[str, Any] = {"available": True}
        for key, addr in (
            ("limit_pct", self.REG_BAT_LIMIT_UP),
            ("protection_mode", self.REG_BAT_PROT),
            ("gate_status", self.REG_BAT_GATE),
            ("platform_override", self.REG_BAT_PLAT),
        ):
            ok, v = self.read_reg(addr)
            out[key] = (int(v) & 0xFF) if ok else None
        return out

    def set_battery_limit(self, pct: int, pin_val: int = 5) -> Step:
        """设置硬件级电池限充（0=取消限充，1..100=限充百分比）。"""
        name = f"EC.battery_limit={pct}%"
        if not self.enabled:
            return Step(name, True, "已禁用", skipped=True)
        if not self.available:
            return Step(name, False, self._err)
        if not (0 <= pct <= 100):
            return Step(name, False, f"无效百分比 {pct}（应为 0..100）")
        if pct == 0 or pct == 100:
            s = self.write_reg(self.REG_BAT_LIMIT_UP, 0)
            if not s.ok:
                return s
            self.write_reg(self.REG_BAT_PLAT, 0xFF, verify=False)
            return Step(name, True, "已取消硬件限充（0x07B9=0）")
        s1 = self.write_reg(self.REG_BAT_LIMIT_UP, pct)
        if not s1.ok:
            return s1
        self.write_reg(self.REG_BAT_PLAT, pin_val, verify=False)
        s2 = self.write_reg(self.REG_BAT_LIMIT_UP, pct)
        ok_g, gate_v = self.read_reg(self.REG_BAT_GATE)
        gate_s = f" gate=0x{int(gate_v):02X}" if ok_g else ""
        return Step(name, s2.ok, f"0x07B9={pct}%{gate_s}")

    def read_dc_power(self) -> dict[str, Any]:
        """读取 EC 硬件 DC-IN 功率计（0x0700..0x0703 / 0x0448 / 0x0449）。"""
        if not self.enabled or not self.available:
            return {"available": False}
        vals: dict[int, int] = {}
        for addr in (
            self.REG_DC_IN_HI,
            self.REG_DC_IN_LO,
            self.REG_SYS_W_HI,
            self.REG_SYS_W_LO,
            self.REG_ADP_V,
            self.REG_ADP_A,
        ):
            ok, v = self.wmi_read_reg(addr)
            if not ok:
                return {"available": False}
            vals[addr] = int(v) & 0xFF
        res: dict[str, Any] = {
            "available": True,
            "dc_in_w": (vals[self.REG_DC_IN_HI] << 8) | vals[self.REG_DC_IN_LO],
            "sys_w": (vals[self.REG_SYS_W_HI] << 8) | vals[self.REG_SYS_W_LO],
            "adapter_v": round(vals[self.REG_ADP_V] / 10.0, 1),
            "adapter_a": round(vals[self.REG_ADP_A] / 10.0, 1),
        }
        try:
            ok_w, v_w = self.wmi_read_reg(self.REG_ADPT_WATT_BCD)
        except KeyError:
            ok_w, v_w = False, None
        if ok_w:
            b = int(v_w) & 0xFF
            hi, lo = (b >> 4) & 0x0F, b & 0x0F
            if hi <= 9 and lo <= 9 and (hi or lo):
                res["adapter_w"] = (hi * 10 + lo) * 10
        return res

    def adapter_limit_status(self) -> dict[str, Any]:
        """读取 EC 适配器档位覆写（0x0DFF/0x0D42）、BCD 功率（0x08B8）与充电芯片限流（0x083A..0x083B）。"""
        if not self.enabled or not self.available:
            return {"available": False}
        vals: dict[int, int] = {}
        for addr in (
            self.REG_ADPT_HW,
            self.REG_ADPT_OVR_MAGIC,
            self.REG_ADPT_OVR_CASE,
            self.REG_ADPT_WATT_BCD,
            self.REG_CHG_IIN_LO,
            self.REG_CHG_IIN_HI,
        ):
            ok, v = self.wmi_read_reg(addr)
            if ok:
                vals[addr] = int(v) & 0xFF
        if not vals:
            return {"available": False}
        hw_case = ((vals[self.REG_ADPT_HW] >> 3) & 0x0F) if self.REG_ADPT_HW in vals else None
        magic = vals.get(self.REG_ADPT_OVR_MAGIC)
        cur_case = vals.get(self.REG_ADPT_OVR_CASE)
        watt_w: int | None = None
        if self.REG_ADPT_WATT_BCD in vals:
            b = vals[self.REG_ADPT_WATT_BCD]
            hi, lo = (b >> 4) & 0x0F, b & 0x0F
            if hi <= 9 and lo <= 9 and (hi or lo):
                watt_w = (hi * 10 + lo) * 10
        reg3f = (
            ((vals[self.REG_CHG_IIN_HI] << 8) | vals[self.REG_CHG_IIN_LO])
            if (self.REG_CHG_IIN_HI in vals and self.REG_CHG_IIN_LO in vals)
            else None
        )
        tier = (
            self.ADAPTER_CASE_LABELS.get(cur_case, f"case_{cur_case}")
            if cur_case is not None
            else None
        )
        return {
            "available": True,
            "hw_case": hw_case,
            "override_active": magic == 0xA5,
            "case": cur_case,
            "tier": tier,
            "watt_w": watt_w,
            "input_current_raw": reg3f,
            "input_current_hex": f"0x{reg3f:04X}" if reg3f is not None else None,
            "is_overridden": bool(
                magic == 0xA5
                and hw_case is not None
                and cur_case is not None
                and cur_case != hw_case
            ),
        }

    def set_adapter_limit(self, tier: str = "auto") -> Step:
        """通过 0x0DFF=0xA5 + 0x0D42 切换 EC 适配器档位与充电芯片输入限流，不触碰 0x0741。"""
        name = f"EC.adapter_limit({tier})"
        if not self.enabled:
            return Step(name, True, "已禁用", skipped=True)
        if not self.available:
            return Step(name, False, self._err)
        key = str(tier or "auto").strip().lower()
        if key in ("auto", "default", "off", "restore"):
            ok_hw, v_hw = self.wmi_read_reg(self.REG_ADPT_HW)
            target_case = ((int(v_hw) >> 3) & 0x0F) if ok_hw else 0x08
            label = "auto"
        elif key in self.ADAPTER_TIER_CASES:
            target_case = self.ADAPTER_TIER_CASES[key]
            label = f"{key}W"
        else:
            return Step(name, False, f"不支持的适配器档位: {tier}（支持 auto/280/330/420）")
        ok_m, cur_m = self.wmi_read_reg(self.REG_ADPT_OVR_MAGIC)
        if not ok_m or (int(cur_m) & 0xFF) != 0xA5:
            st_m = self.wmi_write_reg(self.REG_ADPT_OVR_MAGIC, 0xA5)
            if not st_m.ok:
                return Step(name, False, f"写 0x0DFF 失败: {st_m.detail}")
        st = self.wmi_write_reg(self.REG_ADPT_OVR_CASE, target_case)
        return Step(name, st.ok, f"0x0D42=0x{target_case:02X} ({label})" if st.ok else st.detail)

    def ec_unlock_status(self) -> dict[str, Any]:
        """读取 0x09EE 解锁位、0x0741、GPU cTGP/DB 偏置与 DC-IN 功率计。"""
        if not self.enabled or not self.available:
            return {"available": False}
        ok9, v9 = self.wmi_read_reg(self.REG_EC_UNLOCK)
        ok41, v41 = self.wmi_read_reg(self.REG_AP_OEM)
        if not ok9:
            return {"available": False}
        raw9 = int(v9) & 0xFF
        raw41 = (int(v41) & 0xFF) if ok41 else None
        gpu_regs: dict[str, int | None] = {}
        for key, addr in (
            ("ctgp_ctrl", self.REG_CTGP_CTRL),
            ("ctgp_offset", self.REG_CTGP_OFFSET),
            ("db_offset", self.REG_DB_OFFSET),
            ("gpu_ctgp_cur", self.REG_GPU_CTGP_CUR),
            ("gpu_db_cur", self.REG_GPU_DB_CUR),
        ):
            ok, val = self.wmi_read_reg(addr)
            gpu_regs[key] = (int(val) & 0xFF) if ok else None
        return {
            "available": True,
            "raw": raw9,
            "smu_disabled": bool(raw9 & self.BIT_EC_UNLOCK_SMU),
            "gpb2_disabled": bool(raw9 & self.BIT_EC_UNLOCK_GPB2),
            "reg_0741": raw41,
            "gpu": gpu_regs,
            "dc_power": self.read_dc_power(),
            "adapter": self.adapter_limit_status(),
        }

    def set_ec_unlock(self, smu_disable: bool, gpb2_disable: bool = False) -> Step:
        """设置 0x09EE bit5(禁用EC->SMU限制)/bit0(跳过GPB2)，不触碰 0x0741。"""
        name = f"EC.unlock(smu={int(smu_disable)},gpb2={int(gpb2_disable)})"
        if not self.enabled:
            return Step(name, True, "已禁用", skipped=True)
        if not self.available:
            return Step(name, False, self._err)
        ok, cur = self.wmi_read_reg(self.REG_EC_UNLOCK)
        if not ok:
            return Step(name, False, f"读 0x09EE 失败: {cur}")
        nxt = int(cur) & ~(self.BIT_EC_UNLOCK_SMU | self.BIT_EC_UNLOCK_GPB2)
        if smu_disable:
            nxt |= self.BIT_EC_UNLOCK_SMU
        if gpb2_disable:
            nxt |= self.BIT_EC_UNLOCK_GPB2
        st = self.wmi_write_reg(self.REG_EC_UNLOCK, nxt)
        return Step(name, st.ok, f"0x09EE=0x{nxt:02X}" if st.ok else st.detail)

    def set_gpu_ec_offset(self, ctgp: int | None = None, db: int | None = None) -> Step:
        """设置 EC GPU cTGP/Dynamic Boost 偏置（0x0743..0x0746）。"""
        name = "EC.gpu_offset"
        if not self.enabled:
            return Step(name, True, "已禁用", skipped=True)
        if not self.available:
            return Step(name, False, self._err)
        ok_c, cur_c = self.wmi_read_reg(self.REG_CTGP_CTRL)
        ctrl = (int(cur_c) & 0xFF) if ok_c else 0x07
        parts: list[str] = []
        if ctgp is not None:
            cv = clamp(int(ctgp), 0, 100)
            st = self.wmi_write_reg(self.REG_CTGP_OFFSET, cv)
            if not st.ok:
                return Step(name, False, st.detail)
            ctrl |= 0x04
            parts.append(f"ctgp={cv}W")
        if db is not None:
            dv = clamp(int(db), 0, 50)
            st = self.wmi_write_reg(self.REG_DB_OFFSET, dv)
            if not st.ok:
                return Step(name, False, st.detail)
            ctrl |= 0x03
            parts.append(f"db={dv}W")
        if parts:
            st_c = self.wmi_write_reg(self.REG_CTGP_CTRL, ctrl)
            if not st_c.ok:
                return Step(name, False, st_c.detail)
        return Step(name, True, " ".join(parts) if parts else "无变更")

    def kbd_ec_status(self) -> dict[str, Any]:
        """当无 sysfs LED 节点时，直接从 EC 读取键盘 RGB 与亮度状态。"""
        if not self.enabled or not self.available:
            return {"available": False}
        ok_s, sup2 = self.wmi_read_reg(self.REG_SUPPORT_2)
        if not ok_s or not (int(sup2) & 0x04):
            return {"available": False}
        rgb: list[int] = []
        for addr in (self.REG_RGB_R, self.REG_RGB_G, self.REG_RGB_B):
            ok, v = self.wmi_read_reg(addr)
            if not ok:
                return {"available": False}
            rgb.append(int(v) & 0xFF)
        ok_k, kst = self.wmi_read_reg(self.REG_KBD_STATUS)
        kval = (int(kst) & 0xFF) if ok_k else 0
        bright = 0 if (kval & 0x02) else ((kval >> 5) & 0x07)
        return {
            "available": True,
            "source": "ec",
            "brightness": clamp(bright, 0, 4),
            "max_brightness": 4,
            "rgb": rgb,
            "max_intensity": [50, 50, 50],
        }

    def set_kbd_ec(self, brightness: int | None = None, rgb: list[int] | tuple[int, int, int] | None = None) -> Step:
        """经 EC 直接设置键盘 RGB（0..50 原生或 0..255 自动缩放）与亮度（0..4）。"""
        name = "EC.kbd_backlight"
        if not self.enabled:
            return Step(name, True, "已禁用", skipped=True)
        if not self.available:
            return Step(name, False, self._err)
        parts: list[str] = []
        if rgb is not None and len(rgb) >= 3:
            raw = [clamp(int(c), 0, 255) for c in rgb[:3]]
            vals = [clamp(round(c * 50 / 255.0), 0, 50) for c in raw] if any(c > 50 for c in raw) else raw
            for addr, v in zip((self.REG_RGB_R, self.REG_RGB_G, self.REG_RGB_B), vals):
                st = self.wmi_write_reg(addr, v)
                if not st.ok:
                    return Step(name, False, st.detail)
            ok_t, cur_t = self.wmi_read_reg(self.REG_RGB_TRIGGER)
            trig = ((int(cur_t) & 0xFF) if ok_t else 0) | 0x20
            st_t = self.wmi_write_reg(self.REG_RGB_TRIGGER, trig)
            if not st_t.ok:
                return Step(name, False, st_t.detail)
            parts.append(f"rgb={vals[0]},{vals[1]},{vals[2]}")
        if brightness is not None:
            b = clamp(int(brightness), 0, 4)
            ok_k, cur_k = self.wmi_read_reg(self.REG_KBD_STATUS)
            kval = ((int(cur_k) & 0x0D) if ok_k else 0) | ((b & 0x07) << 5) | 0x10
            if b == 0:
                kval |= 0x02
            st_k = self.wmi_write_reg(self.REG_KBD_STATUS, kval)
            if not st_k.ok:
                return Step(name, False, st_k.detail)
            parts.append(f"brightness={b}")
        return Step(name, True, " ".join(parts) if parts else "无变更")

    def aux_switches_status(self) -> dict[str, bool | None]:
        """读取 EC 辅助开关（fn_lock / camera_cutoff / ac_recovery）。"""
        out: dict[str, bool | None] = {}
        if not self.enabled or not self.available:
            return {k: None for k in self.AUX_SWITCHES}
        for key, addr in self.AUX_SWITCHES.items():
            ok, v = self.read_reg(addr)
            out[key] = bool(int(v) & 0x01) if ok else None
        return out

    def set_aux_switch(self, switch_name: str, enabled: bool) -> Step:
        """设置 EC 辅助开关（fn_lock / camera_cutoff / ac_recovery）。"""
        name = f"EC.switch.{switch_name}={'on' if enabled else 'off'}"
        addr = self.AUX_SWITCHES.get(switch_name)
        if addr is None:
            return Step(name, False, f"未知开关 {switch_name}（可选：{', '.join(self.AUX_SWITCHES)}）")
        if not self.enabled:
            return Step(name, True, "已禁用", skipped=True)
        if not self.available:
            return Step(name, False, self._err)
        ok, cur = self.read_reg(addr)
        cur_b = (int(cur) & 0xFF) if ok else 0
        nxt = (cur_b | 0x01) if enabled else (cur_b & ~0x01)
        return self.write_reg(addr, nxt)

    def apply_ramfan1p5(self, entries: list[tuple[int, int]]) -> Step:
        """写入 RamFan1p5 硬件风扇表（0x0F00..0x0F5F）并锁存 0x07C6=0x04。"""
        name = "EC.ramfan1p5"
        if not self.enabled:
            return Step(name, True, "已禁用", skipped=True)
        if not self.available:
            return Step(name, False, self._err)
        for addr, val in entries:
            ok_s, msg = self.validate_write(addr, val)
            if not ok_s:
                return Step(name, False, msg)
        for addr, val in entries:
            st = self.write_reg(addr, val, verify=False)
            if not st.ok:
                return st
        return self.write_reg(self.REG_FAN_LATCH, 0x04, verify=False)


# ============================================================== KBD ==========
class KbdBackend:
    """Uniwill 键盘背光与状态灯条（支持 uniwill:rgb / multicolor / white）。"""

    KBD_DIR = "/sys/class/leds/uniwill:rgb:kbd_backlight"
    KBD_FALLBACK_DIRS = (
        "/sys/class/leds/uniwill:rgb:kbd_backlight",
        "/sys/class/leds/uniwill:multicolor:kbd_backlight",
        "/sys/class/leds/uniwill:white:kbd_backlight",
    )
    STATUS_DIR = "/sys/class/leds/uniwill:multicolor:status"

    @classmethod
    def _resolve_dir(cls) -> str | None:
        if os.path.isdir(cls.KBD_DIR):
            return cls.KBD_DIR
        for d in cls.KBD_FALLBACK_DIRS:
            if os.path.isdir(d):
                return d
        return None

    @staticmethod
    def _read_max_intensity(kbd_dir: str) -> list[int] | None:
        try:
            vals = [int(x) for x in read_text(f"{kbd_dir}/multi_max_intensity").split()[:3]]
            return vals if len(vals) == 3 and all(v > 0 for v in vals) else None
        except (OSError, ValueError):
            return None

    @classmethod
    def status(cls) -> dict[str, Any]:
        kbd_dir = cls._resolve_dir()
        if not kbd_dir:
            return {"available": False}
        out: dict[str, Any] = {"available": True, "path": kbd_dir}
        for key, fname in (("brightness", "brightness"), ("max_brightness", "max_brightness")):
            try:
                out[key] = int(read_text(f"{kbd_dir}/{fname}"))
            except (OSError, ValueError):
                out[key] = None
        try:
            out["rgb"] = [int(x) for x in read_text(f"{kbd_dir}/multi_intensity").split()[:3]]
        except (OSError, ValueError):
            out["rgb"] = None
        max_i = cls._read_max_intensity(kbd_dir)
        if max_i is not None:
            out["max_intensity"] = max_i
        return out

    @classmethod
    def set_backlight(cls, brightness: int | None = None, rgb: list[int] | tuple[int, int, int] | None = None) -> Step:
        name = "KBD.backlight"
        kbd_dir = cls._resolve_dir()
        if not kbd_dir:
            return Step(name, True, "无 uniwill 键盘背光节点", skipped=True)
        parts: list[str] = []
        try:
            if rgb is not None:
                raw = [clamp(int(c), 0, 255) for c in rgb[:3]]
                if len(raw) == 3:
                    max_i = cls._read_max_intensity(kbd_dir)
                    if max_i is not None:
                        # 兼容 0..255 标准 RGB（如 QColorDialog）与原生 0..50 刻度
                        if any(raw[i] > max_i[i] for i in range(3)):
                            vals = [clamp(round(raw[i] * max_i[i] / 255.0), 0, max_i[i]) for i in range(3)]
                        else:
                            vals = [clamp(raw[i], 0, max_i[i]) for i in range(3)]
                    else:
                        vals = raw
                    write_text(f"{kbd_dir}/multi_intensity", f"{vals[0]} {vals[1]} {vals[2]}")
                    parts.append(f"rgb={vals[0]},{vals[1]},{vals[2]}")
            if brightness is not None:
                try:
                    mx = int(read_text(f"{kbd_dir}/max_brightness"))
                except (OSError, ValueError):
                    mx = 4
                b = clamp(int(brightness), 0, mx)
                write_text(f"{kbd_dir}/brightness", str(b))
                parts.append(f"brightness={b}/{mx}")
        except OSError as exc:
            return Step(name, False, str(exc))
        if not parts:
            return Step(name, True, "未变更", skipped=True)
        return Step(name, True, " ".join(parts))


# ============================================================== MUX ==========
class MuxBackend:
    """独显直连 / 混合 的 EFI 变量读写。

    实现策略（2026-11-15 实测后确定）：
      不再假设"某个字节 = MUX"，而是用 BIOS 自己产生的两种模式的完整快照做模板，
      只改动两份快照之间**已知会变**的那几个字节，其余字节原样保留。

    实测本机（N.1.15MRO19）direct vs hybrid 只有 2 个字节不同：
      文件偏移 0x33 (payload 0x2F) 和 0x66 (payload 0x62)，direct=0x01 hybrid=0x00。

    没有该模式快照时，退回单字节 offset 模式，但必须 verified=true 才允许写。
    """

    def __init__(self, cfg: Config):
        self.cfg = cfg
        sec = cfg.section("mux")
        self.enabled = bool(sec.get("enabled", True))
        pattern = sec.get(
            "var_glob",
            "/sys/firmware/efi/efivars/OemMagicVariable-9f33f85c-13ca-4fd1-9c4a-96217722c593",
        )
        self.path = (glob.glob(pattern) or [""])[0]
        self.offset = int(sec.get("offset", 0x66))
        self.verified = bool(sec.get("verified", False))
        self.v_direct = int(sec.get("direct", 0x01))
        self.v_hybrid = int(sec.get("hybrid", 0x00))

    @property
    def available(self) -> bool:
        return self.enabled and bool(self.path) and os.path.exists(self.path)

    @property
    def error(self) -> str:
        return "" if self.available else f"找不到 MUX 变量（{self.path or 'glob 未命中'}）"

    # ---------------------------------------------------------------- 读 --
    def read_raw(self) -> bytes:
        with open(self.path, "rb") as fh:
            return fh.read()

    def byte_at(self, offset: int) -> int | None:
        try:
            data = self.read_raw()
        except OSError:
            return None
        return data[offset] if len(data) > offset else None

    def _snap_dir(self) -> Path:
        from .core import state_dir
        d = state_dir(self.cfg) / "mux-snapshots"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def snapshots(self) -> dict[str, bytes]:
        """每种模式最新的那份快照。"""
        out: dict[str, bytes] = {}
        for f in sorted(self._snap_dir().glob("*.bin"), key=os.path.getmtime):
            mode = f.name.split("-")[0]
            if mode in ("direct", "hybrid"):
                out[mode] = f.read_bytes()
        return out

    def diff_positions(self) -> list[int]:
        snaps = self.snapshots()
        if len(snaps) < 2:
            return []
        a, b = list(snaps.values())[:2]
        if len(a) != len(b):
            return []
        return [i for i in range(len(a)) if a[i] != b[i]]

    def current(self) -> str:
        """变量当前对应哪种模式：跟快照在"已知会变的位置"上比对。"""
        if not self.available:
            return "unknown"
        try:
            data = self.read_raw()
        except OSError:
            return "unknown"
        snaps = self.snapshots()
        pos = self.diff_positions()
        if snaps and pos:
            for mode, snap in snaps.items():
                if len(snap) == len(data) and all(data[i] == snap[i] for i in pos):
                    return mode
            return "unknown"
        # 没有快照：未标定时不把单字节当可信结论
        if not self.verified:
            return "unknown"
        val = data[self.offset] if len(data) > self.offset else None
        if val == self.v_direct:
            return "direct"
        if val == self.v_hybrid:
            return "hybrid"
        return f"unknown(0x{val:02X})" if val is not None else "unknown"

    # ------------------------------------------------------------- 快照 --
    def snapshot(self, mode: str) -> Step:
        if not self.available:
            return Step("MUX snapshot", False, self.error)
        if mode not in ("direct", "hybrid"):
            return Step("MUX snapshot", False, f"当前模式为 {mode}，仅支持在 direct 或 hybrid 下采集快照")
        data = self.read_raw()
        ts = time.strftime("%Y%m%d-%H%M%S")
        p = self._snap_dir() / f"{mode}-{ts}.bin"
        p.write_bytes(data)
        return Step("MUX snapshot", True, f"{mode} → {p.name}（{len(data)} B）")

    def diff(self) -> Step:
        snaps = self.snapshots()
        if len(snaps) < 2:
            return Step("MUX diff", False,
                        f"只有 {list(snaps)} 的快照；需要在两种模式下各跑一次 snapshot")
        modes = list(snaps)
        a, b = snaps[modes[0]], snaps[modes[1]]
        if len(a) != len(b):
            return Step("MUX diff", False, f"两份快照长度不同：{len(a)} vs {len(b)}")
        diffs = [i for i in range(len(a)) if a[i] != b[i]]
        if not diffs:
            return Step("MUX diff", False, "两份快照完全相同——变量可能不是模式位")
        lines = [f"{modes[0]} vs {modes[1]}：{len(diffs)} 处不同"]
        for i in diffs[:16]:
            lines.append(f"  文件偏移 0x{i:02X} (payload 0x{i - 4:02X}): "
                         f"{modes[0]}=0x{a[i]:02X}  {modes[1]}=0x{b[i]:02X}")
        if len(diffs) > 16:
            lines.append(f"  …还有 {len(diffs) - 16} 处")
        lines.append("")
        lines.append("→ 切换模式时只会改动上面这些位置，其余字节一律不动。")
        lines.append(f"→ 当前记录的模式：{self.current()}")
        return Step("MUX diff", True, "\n".join(lines))

    # -------------------------------------------------------------- 计划 --
    def plan(self, mode: str) -> tuple[list[tuple[int, int]], str]:
        """返回 (要改的 [(offset, value)], 来源说明)。不写任何东西。"""
        if mode not in ("direct", "hybrid"):
            return [], "mode 只能是 direct / hybrid"
        snaps = self.snapshots()
        if mode in snaps:
            cur = self.read_raw()
            tgt = snaps[mode]
            if len(tgt) != len(cur):
                return [], f"快照长度 {len(tgt)} 与变量长度 {len(cur)} 不符"
            patch = [(i, tgt[i]) for i in range(len(cur)) if tgt[i] != cur[i]]
            return patch, f"快照 {mode}（{len(patch)} 处改动）"
        # 无快照 → 单字节模式，必须标定过
        if not self.verified:
            return [], (f"没有 {mode} 的快照，且单字节模式未标定（verified=false）；"
                        f"先在 {mode} 模式下跑一次 `jlpower mux snapshot`")
        val = {"direct": self.v_direct, "hybrid": self.v_hybrid}[mode]
        return [(self.offset, val)], f"单字节 offset=0x{self.offset:02X}"

    # ---------------------------------------------------------------- 写 --
    def _backup(self, data: bytes) -> Path | None:
        from .core import state_dir
        try:
            d = state_dir(self.cfg) / "mux-backups"
            d.mkdir(parents=True, exist_ok=True)
            bios = read_text("/sys/class/dmi/id/bios_version").replace("/", "_")
            ts = time.strftime("%Y%m%d-%H%M%S")
            p = d / f"{bios}-{ts}.bin"
            p.write_bytes(data)
            (d / "latest.bin").write_bytes(data)
            return p
        except OSError as exc:
            log().warning("MUX 备份失败: %s", exc)
            return None

    def set_mode(self, mode: str, dry_run: bool = False) -> Step:
        label = f"MUX -> {mode}"
        if not self.available:
            return Step(label, False, self.error)
        patch, why = self.plan(mode)
        if not patch:
            if self.current() == mode:
                return Step(label, True, "已经是目标模式")
            return Step(label, False, why)

        data = bytearray(self.read_raw())
        for off, val in patch:
            data[off] = val
        preview = ", ".join(f"0x{o:02X}:0x{data[o]:02X}" for o, _ in patch[:6])
        if dry_run:
            return Step(label, True, f"dry-run：将改 {len(patch)} 处（{preview}），来源 {why}")

        backup = self._backup(bytes(self.read_raw()))
        subprocess.run(["chattr", "-i", self.path], capture_output=True, check=False)
        try:
            with open(self.path, "wb") as fh:
                fh.write(bytes(data))
        except OSError as exc:
            subprocess.run(["chattr", "+i", self.path], capture_output=True, check=False)
            return Step(label, False, f"写 EFI 变量失败: {exc}")

        time.sleep(0.05)
        ok = True
        try:
            back = self.read_raw()
        except OSError as exc:
            ok = False
            back = b""
            detail = f"读回失败: {exc}"
        if ok:
            bad = [off for off, _ in patch if len(back) <= off or back[off] != data[off]]
            ok = not bad
            detail = (f"改 {len(patch)} 处（{preview}），读回一致，重启后生效"
                      if ok else f"读回不符，位置 {[hex(b) for b in bad[:5]]}")
        subprocess.run(["chattr", "+i", self.path], capture_output=True, check=False)
        if backup and ok:
            detail += f"；备份 {backup.name}"
        return Step(label, ok, detail, )

    def restore_latest(self, dry_run: bool = False) -> Step:
        from .core import state_dir
        if not self.available:
            return Step("MUX restore", False, self.error)
        p = state_dir(self.cfg) / "mux-backups" / "latest.bin"
        if not p.exists():
            return Step("MUX restore", False, "没有备份文件")
        saved = p.read_bytes()
        try:
            cur = self.read_raw()
        except OSError as exc:
            return Step("MUX restore", False, f"读当前 EFI 变量失败: {exc}")
        if len(saved) != len(cur):
            return Step("MUX restore", False,
                        f"备份长度 {len(saved)} 与变量长度 {len(cur)} 不符，拒绝写入")
        if dry_run:
            return Step("MUX restore", True, f"dry-run：将写入 {len(saved)} 字节备份")
        subprocess.run(["chattr", "-i", self.path], capture_output=True, check=False)
        try:
            with open(self.path, "wb") as fh:
                fh.write(saved)
        except OSError as exc:
            subprocess.run(["chattr", "+i", self.path], capture_output=True, check=False)
            return Step("MUX restore", False, str(exc))
        time.sleep(0.05)
        try:
            back = self.read_raw()
        except OSError as exc:
            subprocess.run(["chattr", "+i", self.path], capture_output=True, check=False)
            return Step("MUX restore", False, f"写后读回失败: {exc}")
        subprocess.run(["chattr", "+i", self.path], capture_output=True, check=False)
        if back != saved:
            return Step("MUX restore", False, "读回与备份不一致，请检查其它历史备份")
        return Step("MUX restore", True, f"已恢复 {p.name}（读回校验一致），重启后生效")


# ============================================================== CPU ==========
class CpuBackend:
    """amd-pstate-epp 的 EPP / boost / 频率上限，以及可选的 ryzenadj PPT。"""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        sec = cfg.section("cpu")
        self.boost_path = sec.get("boost_path", "/sys/devices/system/cpu/cpufreq/boost")
        self.cpu_sysfs_dir = sec.get("cpu_sysfs_dir", "/sys/devices/system/cpu")
        self.ryzenadj = sec.get("ryzenadj", "ryzenadj")
        self.co_owner = sec.get("co_owner", "os")
        self._orig: dict[str, Any] = {}

    # -- 枚举 -------------------------------------------------------------
    @staticmethod
    def policies() -> list[str]:
        out: list[str] = []
        for pol in sorted(glob.glob("/sys/devices/system/cpu/cpufreq/policy*")):
            aff = Path(pol) / "affected_cpus"
            try:
                if aff.exists() and not aff.read_text(encoding="utf-8").strip():
                    continue
            except OSError:
                continue
            out.append(pol)
        return out

    def epp_choices(self) -> list[str]:
        for pol in self.policies():
            p = Path(pol) / "energy_performance_available_preferences"
            if p.exists():
                return read_text(p).split()
        return []

    def info(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "driver": "",
            "governor": "",
            "epp": [],
            "boost": None,
            "cur_mhz": 0,
            "max_mhz": 0,
            "scaling_max_mhz": 0,
            "policies": len(self.policies()),
        }
        pols = self.policies()
        if not pols:
            return out
        p0 = Path(pols[0])
        try:
            out["driver"] = read_text(p0 / "scaling_driver")
        except OSError:
            pass
        try:
            out["governor"] = read_text(p0 / "scaling_governor")
        except OSError:
            pass
        epps = []
        for pol in pols:
            try:
                epps.append(read_text(Path(pol) / "energy_performance_preference"))
            except OSError:
                pass
        out["epp"] = sorted(set(epps))
        try:
            out["boost"] = int(read_text(self.boost_path))
        except (OSError, ValueError):
            pass
        try:
            out["cur_mhz"] = int(read_text(p0 / "scaling_cur_freq")) // 1000
        except (OSError, ValueError):
            pass
        try:
            out["max_mhz"] = int(read_text(p0 / "cpuinfo_max_freq")) // 1000
        except (OSError, ValueError):
            pass
        try:
            out["scaling_max_mhz"] = int(read_text(p0 / "scaling_max_freq")) // 1000
        except (OSError, ValueError):
            pass
        return out

    # -- 写 ---------------------------------------------------------------
    def set_epp(self, value: str) -> Step:
        if value not in self.epp_choices():
            return Step(f"CPU.epp={value}", False, f"不支持，可选 {self.epp_choices()}")
        failed = []
        for pol in self.policies():
            try:
                write_text(Path(pol) / "energy_performance_preference", value)
            except OSError as exc:
                failed.append(f"{os.path.basename(pol)}:{exc}")
        if failed:
            return Step(f"CPU.epp={value}", False, "; ".join(failed[:3]))
        return Step(f"CPU.epp={value}", True, f"{len(self.policies())} 个 policy")

    def set_boost(self, on: bool) -> Step:
        try:
            write_text(self.boost_path, 1 if on else 0)
            back = int(read_text(self.boost_path))
            if bool(back) != bool(on):
                return Step(f"CPU.boost={int(on)}", False, f"读回 {back}")
            return Step(f"CPU.boost={int(on)}", True, "")
        except (OSError, ValueError) as exc:
            return Step(f"CPU.boost={int(on)}", False, str(exc))

    def set_max_mhz(self, mhz: int) -> Step:
        pols = self.policies()
        if not pols:
            return Step("CPU.max_freq", False, "没有 cpufreq policy")
        if mhz <= 0:
            # 0 = 解除限制，恢复到硬件上限
            ok_cnt = 0
            for pol in pols:
                try:
                    hw = int(read_text(Path(pol) / "cpuinfo_max_freq"))
                    write_text(Path(pol) / "scaling_max_freq", hw)
                    ok_cnt += 1
                except (OSError, ValueError):
                    pass
            if ok_cnt == 0:
                return Step("CPU.max_freq=不限", False, "写入失败")
            return Step("CPU.max_freq=不限", True, "")
        target = mhz * 1000
        clamped = []
        for pol in pols:
            try:
                hw = int(read_text(Path(pol) / "cpuinfo_max_freq"))
                mn = int(read_text(Path(pol) / "cpuinfo_min_freq"))
                val = clamp(target, mn, hw)
                write_text(Path(pol) / "scaling_max_freq", val)
                clamped.append(val)
            except (OSError, ValueError):
                pass
        if not clamped:
            return Step(f"CPU.max_freq={mhz}MHz", False, "写入失败")
        eff = max(clamped) // 1000
        return Step(f"CPU.max_freq={mhz}MHz", True, f"实际 {eff}MHz")

    def set_online_cores(self, cores: int) -> Step:
        """动态控制上线物理核心数（<=0 恢复全部在线；>0 保留前 N 个物理核及其 SMT 兄弟）。"""
        root = Path(self.cpu_sysfs_dir)
        cpu_dirs: list[tuple[int, Path]] = []
        for p in root.glob("cpu[0-9]*"):
            suffix = p.name[3:]
            if suffix.isdigit() and (p / "online").exists():
                cpu_dirs.append((int(suffix), p))
        cpu_dirs.sort(key=lambda x: x[0])
        if not cpu_dirs:
            return Step("CPU.cores", True, "无热插拔核心接口，跳过", skipped=True)

        def _topo_key(cid: int, cdir: Path) -> tuple[int, int]:
            try:
                pkg = int(read_text(cdir / "topology/physical_package_id"))
                core = int(read_text(cdir / "topology/core_id"))
                return (pkg, core)
            except (OSError, ValueError):
                return (0, cid)

        if cores <= 0:
            try:
                changed = 0
                for _cid, cdir in cpu_dirs:
                    if read_text(cdir / "online") != "1":
                        write_text(cdir / "online", 1)
                        changed += 1
                return Step("CPU.cores=all", True, f"恢复 {changed} 个线程" if changed else "已全开")
            except PermissionError:
                return Step("CPU.cores=all", True, "无权限写 cpu/online，跳过", skipped=True)
            except OSError as exc:
                return Step("CPU.cores=all", False, str(exc))

        try:
            # 先确保全部上线一次以读取完整拓扑（离线核的 topology 目录会被内核移除）
            for _cid, cdir in cpu_dirs:
                if read_text(cdir / "online") != "1":
                    write_text(cdir / "online", 1)

            groups: dict[tuple[int, int], list[tuple[int, Path]]] = {}
            cpu0_dir = root / "cpu0"
            if cpu0_dir.exists():
                groups.setdefault(_topo_key(0, cpu0_dir), [])
            for cid, cdir in cpu_dirs:
                groups.setdefault(_topo_key(cid, cdir), []).append((cid, cdir))

            ordered_keys = list(groups.keys())
            keep_keys = set(ordered_keys[:cores])
            off_cnt = 0
            on_cnt = 1 if cpu0_dir.exists() else 0
            for key, members in groups.items():
                want = 1 if key in keep_keys else 0
                for _cid, cdir in members:
                    write_text(cdir / "online", want)
                    if want:
                        on_cnt += 1
                    else:
                        off_cnt += 1
            return Step(f"CPU.cores={cores}", True, f"保留 {len(keep_keys)} 核/{on_cnt} 线程，下线 {off_cnt} 线程")
        except PermissionError:
            return Step(f"CPU.cores={cores}", True, "无权限写 cpu/online，跳过", skipped=True)
        except OSError as exc:
            return Step(f"CPU.cores={cores}", False, str(exc))

    def apply_ppt(self, ppt: dict[str, Any] | None) -> Step:
        if not ppt:
            return Step("CPU.ppt", True, "不限制", skipped=True)
        if not shutil.which(self.ryzenadj):
            return Step("CPU.ppt", False, "未安装 ryzenadj（AUR: ryzenadj）")
        args = [self.ryzenadj]
        mapping = {"stapm": "--stapm-limit", "fast": "--fast-limit",
                   "slow": "--slow-limit", "tctl": "--tctl-temp",
                   "tdc": "--vrm-current"}
        for key, flag in mapping.items():
            if key in ppt and ppt[key]:
                val = int(ppt[key])
                args.append(f"{flag}={val}" if key == "tctl" else f"{flag}={val * 1000}")
        if len(args) == 1:
            return Step("CPU.ppt", True, "空配置", skipped=True)
        from .amd_smu import smn_transaction
        try:
            with smn_transaction():
                r = subprocess.run(args, capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return Step("CPU.ppt", False, str(exc))
        out = (r.stdout + r.stderr).strip()
        if r.returncode != 0:
            return Step("CPU.ppt", False, out[-400:] or f"exit {r.returncode}")
        return Step("CPU.ppt", True, " ".join(args[1:]))

    def apply_co(self, offset: int | dict[Any, int] | list[int] | None) -> Step:
        """曲线降压（Curve Optimizer 全核 --set-coall 或逐核 --set-coper）。负值 = 降压。"""
        if offset is None:
            return Step("CPU.co", True, "未配置", skipped=True)
        if self.co_owner == "bios":
            return Step("CPU.co", True, "由 BIOS 管理，OS 侧不写", skipped=True)
        if not shutil.which(self.ryzenadj):
            return Step(f"CPU.co={offset}", False, "未安装 ryzenadj")
        from .amd_smu import encode_co_core_id, smn_transaction
        cmds: list[list[str]] = []
        if isinstance(offset, dict):
            for k, v in sorted(offset.items(), key=lambda kv: int(kv[0])):
                enc = (encode_co_core_id(int(k)) << 20) | (int(v) & 0xFFFFF)
                cmds.append([self.ryzenadj, f"--set-coper={enc}"])
        elif isinstance(offset, (list, tuple)):
            for idx, v in enumerate(offset):
                enc = (encode_co_core_id(idx) << 20) | (int(v) & 0xFFFFF)
                cmds.append([self.ryzenadj, f"--set-coper={enc}"])
        else:
            cmds.append([self.ryzenadj, f"--set-coall={int(offset)}"])
        if not cmds:
            return Step("CPU.co", True, "空配置", skipped=True)
        try:
            with smn_transaction():
                for args in cmds:
                    r = subprocess.run(args, capture_output=True, text=True, timeout=25)
                    if r.returncode != 0:
                        out = (r.stdout + r.stderr).strip()
                        return Step(f"CPU.co={offset}", False, out[-300:] or f"exit {r.returncode}")
        except (OSError, subprocess.TimeoutExpired) as exc:
            return Step(f"CPU.co={offset}", False, str(exc))
        return Step(f"CPU.co={offset}", True, "已写 SMU（重启后失效，由 daemon 每次重放）")

    def apply_curve_shaper(self, cfg: dict[str, Any] | None) -> Step:
        """Zen 5 Curve Shaper 分频段降压（RSMU 0xA6）；None 表示清零。"""
        if self.co_owner == "bios":
            return Step("CPU.curve_shaper", True, "由 BIOS 管理，OS 侧不写", skipped=True)
        from .amd_smu import SmnMailbox
        mb = SmnMailbox()
        try:
            if cfg is None:
                ok, msg = mb.clear_curve_shaper()
            else:
                ok, msg = mb.apply_curve_shaper(cfg)
            return Step("CPU.curve_shaper", ok, msg)
        except OSError as exc:
            return Step("CPU.curve_shaper", False, str(exc))

    @staticmethod
    def read_core_cos(cores: int = 16) -> list[int | None]:
        from .amd_smu import SmnMailbox
        mb = SmnMailbox()
        try:
            return [mb.get_core_co(i) for i in range(cores)]
        except OSError:
            return []

    def ryzenadj_info(self) -> dict[str, Any]:
        if not shutil.which(self.ryzenadj):
            return {"installed": False}
        from .amd_smu import smn_transaction
        try:
            with smn_transaction():
                r = subprocess.run([self.ryzenadj, "-i"], capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {"installed": True, "error": str(exc)}
        out = r.stdout + r.stderr
        data: dict[str, Any] = {"installed": True, "raw": out.strip()[:2000]}
        for key, pat in (("stapm_mw", r"STAPM LIMIT\s*\|?\s*([\d.]+)"),
                         ("fast_mw", r"FAST LIMIT\s*\|?\s*([\d.]+)"),
                         ("slow_mw", r"SLOW LIMIT\s*\|?\s*([\d.]+)"),
                         ("tctl_c", r"TCTL TEMP\s*\|?\s*([\d.]+)")):
            m = re.search(pat, out)
            if m:
                data[key] = float(m.group(1))
        return data


# ============================================================== GPU ==========
class GpuBackend:
    """dGPU：Dynamic Boost(nvidia-powerd)、cTGP 偏移与功耗上限 (-pl)。

    原厂 VBIOS 下 `nvidia-smi -pl` 被固件拒绝，TGP 旋钮在 EC；
    优先用 uniwill-laptop 暴露的 ctgp_offset，没有则直接写 EC 0x0744。
    若 VBIOS 已启用 runtime_power_limit_unlock，可在关闭 nvidia-powerd 时通过 `-pl` 直调 TGP。
    """

    CTGP_EC_REG = 0x0744  # uniwill-laptop 驱动 init 时写入的 CTGP offset

    def __init__(self, cfg: Config, ec: ECBackend):
        self.cfg = cfg
        self.ec = ec
        sec = cfg.section("gpu")
        self.service = sec.get("powerd_service", "nvidia-powerd.service")
        self.ctgp_max = int(sec.get("ctgp_max", 60))
        # 直接写 EC 0x0744 属于未经驱动确认的实验路径，默认关闭
        self.ec_fallback = bool(sec.get("ec_fallback", False))
        self._ctgp_path: str | None | bool = False

    # -- 探测 -------------------------------------------------------------
    def ctgp_path(self) -> str | None:
        if self._ctgp_path is not False:
            return self._ctgp_path  # type: ignore[return-value]
        cands: list[str] = []
        for root in ("/sys/devices/platform", "/sys/bus/platform/devices"):
            cands += glob.glob(f"{root}/*/ctgp_offset")
        for extra in ("/sys/bus/acpi/devices/UNIW0001:00",):
            cands += glob.glob(f"{extra}/ctgp_offset")
        self._ctgp_path = cands[0] if cands else None
        return self._ctgp_path

    @staticmethod
    def nvidia_smi() -> dict[str, Any]:
        exe = shutil.which("nvidia-smi")
        if not exe:
            return {"present": False}
        ps = GpuBackend.power_state()
        if ps in ("D3hot", "D3cold"):
            return {"present": True, "power_state": ps, "suspended": True}
        q = ("name,power.draw,enforced.power.limit,power.max_limit,power.default_limit,"
             "temperature.gpu,utilization.gpu,display_active")
        try:
            r = subprocess.run([exe, f"--query-gpu={q}", "--format=csv,noheader,nounits"],
                               capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {"present": True, "error": str(exc)}
        line = (r.stdout or "").strip().splitlines()
        if not line:
            return {"present": True, "error": (r.stderr or "无输出").strip()[:300]}
        parts = [p.strip() for p in line[0].split(",")]
        keys = ["name", "power_w", "limit_w", "max_limit_w", "default_limit_w",
                "temp_c", "util_pct", "display_active"]
        out: dict[str, Any] = {"present": True}
        for k, v in zip(keys, parts):
            if k == "name":
                out[k] = v
                continue
            m = re.match(r"-?[\d.]+", v)
            out[k] = float(m.group()) if m else v
        return out

    @staticmethod
    def power_state() -> str:
        try:
            return read_text("/sys/bus/pci/devices/0000:01:00.0/power_state")
        except OSError:
            return "unknown"

    @staticmethod
    def driver_params() -> dict[str, str]:
        out: dict[str, str] = {}
        p = "/proc/driver/nvidia/params"
        if not os.path.exists(p):
            return out
        for line in read_text(p).splitlines():
            if ":" in line:
                k, _, v = line.partition(":")
                out[k.strip()] = v.strip()
        return out

    # -- 动作 -------------------------------------------------------------
    def set_powerd(self, on: bool) -> Step:
        act = "start" if on else "stop"
        try:
            r = subprocess.run(["systemctl", act, self.service],
                               capture_output=True, text=True, timeout=25)
            # nvidia-powerd.service 上游带 StartLimitIntervalSec=infinity + StartLimitBurst=5，
            # 单次开机内插拔电超过 5 次会触发 start-limit-hit；自动 reset-failed 后重试一次。
            if on and r.returncode != 0:
                subprocess.run(["systemctl", "reset-failed", self.service],
                               capture_output=True, text=True, timeout=10)
                subprocess.run(["systemctl", "start", self.service],
                               capture_output=True, text=True, timeout=25)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return Step(f"GPU.powerd={on}", False, str(exc))
        state = subprocess.run(["systemctl", "is-active", self.service],
                               capture_output=True, text=True, timeout=10).stdout.strip()
        ok = (state == "active") if on else (state != "active")
        return Step(f"GPU.powerd={on}", ok, f"状态 {state}")

    def set_ctgp(self, offset: int) -> Step:
        offset = clamp(int(offset), 0, self.ctgp_max)
        path = self.ctgp_path()
        if path:
            try:
                write_text(path, offset)
                back = int(read_text(path))
                if back != offset:
                    return Step(f"GPU.ctgp={offset}", False, f"读回 {back}")
                return Step(f"GPU.ctgp={offset}", True, f"sysfs {path}")
            except (OSError, ValueError) as exc:
                return Step(f"GPU.ctgp={offset}", False, f"sysfs 写失败: {exc}")
        # 回退：直接写 EC（默认关闭，需配置显式开启）
        if not self.ec_fallback:
            return Step(f"GPU.ctgp={offset}", True,
                        "无 ctgp_offset sysfs 且 EC 回退已关闭，跳过", skipped=True)
        if self.ec.available:
            step = self.ec.write_reg(self.CTGP_EC_REG, offset)
            step.name = f"GPU.ctgp={offset}(EC)"
            return step
        return Step(f"GPU.ctgp={offset}", False, "既没有 ctgp_offset 也无法访问 EC")

    @staticmethod
    def set_power_limit(watts: int | None) -> Step:
        """通过 nvidia-smi -pl 设置或恢复 dGPU 功耗墙（需解锁 VBIOS 运行时功耗限制）。"""
        label = f"GPU.功耗墙={int(watts)}W" if watts and int(watts) > 0 else "GPU.恢复默认功耗墙"
        ps = GpuBackend.power_state()
        if ps in ("D3hot", "D3cold"):
            return Step(label, True, f"独显 {ps}，跳过 nvidia-smi -pl", skipped=True)
        exe = shutil.which("nvidia-smi")
        if not exe:
            return Step(label, True, "无 nvidia-smi，跳过", skipped=True)
        try:
            qr = subprocess.run(
                [exe, "--query-gpu=power.min_limit,power.max_limit,power.default_limit",
                 "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=10,
            )
            if qr.returncode != 0 or not (qr.stdout or "").strip():
                err = (qr.stderr or qr.stdout or f"exit {qr.returncode}").strip()[:200]
                return Step(label, False, f"查询功耗范围失败: {err}")
            vals: list[float] = []
            for part in qr.stdout.strip().splitlines()[0].split(","):
                m = re.match(r"-?[\d.]+", part.strip())
                if m:
                    vals.append(float(m.group()))
            if len(vals) < 3:
                return Step(label, False, f"解析功耗范围失败: {qr.stdout.strip()[:120]}")
            min_w, max_w, def_w = vals[0], vals[1], vals[2]
            req = int(round(def_w)) if not watts or int(watts) <= 0 else int(watts)
            target = int(clamp(req, int(round(min_w)), int(round(max_w))))
            wr = subprocess.run([exe, "-pl", str(target)], capture_output=True, text=True, timeout=10)
            if wr.returncode != 0:
                msg = (wr.stderr or wr.stdout or f"exit {wr.returncode}").strip()
                if "not supported" in msg.lower():
                    return Step(label, True, "固件未解锁运行时 -pl，跳过", skipped=True)
                return Step(label, False, msg[:240])
            note = "（已夹紧）" if target != req else ""
            return Step(label, True, f"{target} W{note}")
        except (OSError, subprocess.TimeoutExpired) as exc:
            return Step(label, False, str(exc))

    @staticmethod
    def _nvml_call(fn) -> tuple[Any, str | None]:
        """加载 libnvidia-ml 并对 GPU 0 执行回调，返回 (结果, 错误信息)。"""
        import ctypes

        try:
            nvml = ctypes.CDLL("libnvidia-ml.so.1")
        except OSError as exc:
            return None, f"未加载 libnvidia-ml ({exc})"

        inited = False
        try:
            rc = nvml.nvmlInit_v2()
            if rc != 0:
                return None, f"nvmlInit_v2 返回 {rc}"
            inited = True
            dev = ctypes.c_void_p()
            rc = nvml.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(dev))
            if rc != 0:
                return None, f"nvmlDeviceGetHandleByIndex_v2 返回 {rc}"
            return fn(ctypes, nvml, dev), None
        except (AttributeError, OSError) as exc:
            return None, f"NVML 调用异常: {exc}"
        finally:
            if inited:
                try:
                    nvml.nvmlShutdown()
                except Exception:
                    pass

    @staticmethod
    def get_clock_offsets() -> tuple[int, int] | None:
        """读取当前核心/显存 V/F 曲线偏移 (MHz)；独显休眠或不可用时返回 None。"""
        if GpuBackend.power_state() in ("D3hot", "D3cold"):
            return None

        def _read(ctypes, nvml, dev):
            c_back, m_back = ctypes.c_int(), ctypes.c_int()
            rc_c = nvml.nvmlDeviceGetGpcClkVfOffset(dev, ctypes.byref(c_back))
            rc_m = nvml.nvmlDeviceGetMemClkVfOffset(dev, ctypes.byref(m_back))
            if rc_c != 0 or rc_m != 0:
                return None
            return (int(c_back.value), int(m_back.value))

        res, _err = GpuBackend._nvml_call(_read)
        return res

    @staticmethod
    def set_clock_offsets(core_mhz: int, mem_mhz: int) -> Step:
        """通过 NVML 设置核心/显存 V/F 曲线偏移（MHz）。"""
        core_req, mem_req = int(core_mhz), int(mem_mhz)
        core = clamp(core_req, -400, 400)
        mem = clamp(mem_req, -500, 2000)
        label = f"GPU.偏移({core:+d}/{mem:+d}MHz)"

        if core == 0 and mem == 0 and GpuBackend.power_state() in ("D3hot", "D3cold"):
            return Step(label, True, "独显休眠中，跳过 NVML 复位", skipped=True)

        def _write(ctypes, nvml, dev):
            rc_c = nvml.nvmlDeviceSetGpcClkVfOffset(dev, ctypes.c_int(core))
            rc_m = nvml.nvmlDeviceSetMemClkVfOffset(dev, ctypes.c_int(mem))
            if rc_c != 0 or rc_m != 0:
                return (False, f"NVML 写入失败 core_rc={rc_c} mem_rc={rc_m}")
            c_back, m_back = ctypes.c_int(), ctypes.c_int()
            nvml.nvmlDeviceGetGpcClkVfOffset(dev, ctypes.byref(c_back))
            nvml.nvmlDeviceGetMemClkVfOffset(dev, ctypes.byref(m_back))
            ok = (c_back.value == core and m_back.value == mem)
            clamped_note = "（已夹紧）" if (core != core_req or mem != mem_req) else ""
            return (ok, f"core={c_back.value:+d}MHz mem={m_back.value:+d}MHz{clamped_note}")

        res, err = GpuBackend._nvml_call(_write)
        if err is not None:
            skipped = err.startswith("未加载 libnvidia-ml")
            return Step(label, skipped, f"{err}，跳过" if skipped else err, skipped=skipped)
        ok, detail = res
        return Step(label, ok, detail)

    @staticmethod
    def apply_vf_curve(
        vf_cfg: dict[str, Any] | None,
        cap_mhz: int | None = None,
        reset: bool = False,
    ) -> Step:
        """通过隔离的 libnvidia-api.so.1 会话写入或清零核心 V/F 曲线。"""
        from . import nvapi_vf

        if reset or not vf_cfg:
            label = "GPU.VF清零"
        else:
            off = vf_cfg.get("offset_mhz")
            if off is None and isinstance(vf_cfg.get("knots"), (list, tuple)) and vf_cfg["knots"]:
                off = max(int(round(float(k[1]))) for k in vf_cfg["knots"] if isinstance(k, (list, tuple)) and len(k) >= 2)
            off = 0 if off is None else off
            cap = vf_cfg.get("cap_mhz", cap_mhz or 0)
            label = f"GPU.VF曲线(+{off}/≤{cap}MHz)"

        ps = GpuBackend.power_state()
        if ps in ("D3hot", "D3cold"):
            return Step(label, True, f"独显 {ps}，跳过 NVAPI V/F 曲线", skipped=True)

        action = "reset" if (reset or not vf_cfg) else "apply"
        payload = None if action == "reset" else {"vf_cfg": dict(vf_cfg), "cap_mhz": cap_mhz}
        res = nvapi_vf.run_isolated(action, payload)
        return Step(
            label,
            bool(res.get("ok")),
            str(res.get("detail", "")),
            skipped=bool(res.get("skipped", False)),
        )


# ============================================================ detect =========
class Detect:
    def __init__(self, cfg: Config, ec: ECBackend, mux: MuxBackend):
        self.cfg = cfg
        self.ec = ec
        self.mux = mux

    def ac_online(self) -> bool | None:
        try:
            return read_text(self.cfg.get("general.ac_supply")) == "1"
        except OSError:
            return None

    def battery(self) -> dict[str, Any]:
        base = "/sys/class/power_supply/BAT0"
        out: dict[str, Any] = {}
        for key, f in (("capacity", "capacity"), ("status", "status")):
            try:
                v = read_text(f"{base}/{f}")
                out[key] = int(v) if key == "capacity" else v
            except (OSError, ValueError):
                pass
        try:
            ch_now = int(read_text(f"{base}/charge_now"))
            ch_full = int(read_text(f"{base}/charge_full"))
            v_nom = int(read_text(f"{base}/voltage_min_design"))
            out["energy_now_wh"] = round(ch_now / 1e6 * v_nom / 1e6, 2)
            out["energy_full_wh"] = round(ch_full / 1e6 * v_nom / 1e6, 2)
        except (OSError, ValueError):
            pass
        try:
            out["power_w"] = round(int(read_text(f"{base}/power_now")) / 1e6, 2)
        except (OSError, ValueError):
            try:
                out["power_w"] = round(abs(int(read_text(f"{base}/current_now"))) / 1e6
                                       * int(read_text(f"{base}/voltage_now")) / 1e6, 2)
            except (OSError, ValueError):
                pass
        return out

    def displays(self) -> dict[str, Any]:
        connected, eDP_owner = [], None
        for conn in sorted(glob.glob("/sys/class/drm/card*-*")):
            try:
                if read_text(f"{conn}/status") != "connected":
                    continue
            except OSError:
                continue
            name = os.path.basename(conn)
            connected.append(name)
            if "-eDP-" in name:
                card = name.split("-")[0]
                try:
                    dev = os.path.realpath(f"{conn}/device")
                except OSError:
                    dev = ""
                eDP_owner = "nvidia" if "0000:01:00.0" in dev else ("igpu" if "0000:06:00.0" in dev else "?")
                _ = card
        return {"connected": connected, "edp_owner": eDP_owner,
                "external": any(("HDMI" in c or "DP-" in c) and "eDP" not in c for c in connected)}

    def mux_intent(self) -> str:
        """EFI 变量里的值 = 下次重启后会生效的模式。"""
        return self.mux.current()

    def mux_actual(self) -> str:
        """当前真正生效的模式：以内屏挂在谁身上为准。

        写完 EFI 变量到重启之间，intent 已经变了但 actual 没变，
        两者必须分开，否则会误报“已生效”。
        """
        owner = self.displays().get("edp_owner")
        if owner == "nvidia":
            return "direct"
        if owner == "igpu":
            return "hybrid"
        return "unknown"

    def thermals(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for h in glob.glob("/sys/class/hwmon/hwmon*"):
            try:
                name = read_text(f"{h}/name")
            except OSError:
                continue
            if name == "k10temp":
                for t in sorted(glob.glob(f"{h}/temp*_input")):
                    try:
                        lbl = read_text(t.replace("_input", "_label"))
                    except OSError:
                        lbl = os.path.basename(t)
                    try:
                        out[f"cpu_{lbl}"] = round(int(read_text(t)) / 1000, 1)
                    except (OSError, ValueError):
                        pass
            elif name == "amdgpu" and "igpu_temp_c" not in out:
                try:
                    out["igpu_temp_c"] = round(int(read_text(f"{h}/temp1_input")) / 1000, 1)
                except (OSError, ValueError):
                    pass
        return out

    def igpu(self) -> dict[str, Any]:
        """读取核显 (amdgpu) 功耗、温度、频率与占用（不触发独显唤醒）。"""
        out: dict[str, Any] = {}
        for h in glob.glob("/sys/class/hwmon/hwmon*"):
            try:
                if read_text(f"{h}/name") != "amdgpu":
                    continue
            except OSError:
                continue
            for key, fname, div, digits in (
                ("power_w", "power1_input", 1e6, 2),
                ("temp_c", "temp1_input", 1e3, 1),
                ("sclk_mhz", "freq1_input", 1e6, 0),
            ):
                p = f"{h}/{fname}"
                if os.path.exists(p):
                    try:
                        val = int(read_text(p)) / div
                        out[key] = int(round(val)) if digits == 0 else round(val, digits)
                    except (OSError, ValueError):
                        pass
            busy = f"{h}/device/gpu_busy_percent"
            if os.path.exists(busy):
                try:
                    out["busy_pct"] = int(read_text(busy))
                except (OSError, ValueError):
                    pass
            break
        return out

    def snapshot(self) -> dict[str, Any]:
        return {
            "ac_online": self.ac_online(),
            "battery": self.battery(),
            "displays": self.displays(),
            "mux": self.mux_actual(),
            "mux_intent": self.mux_intent(),
            "dgpu_power_state": GpuBackend.power_state(),
            "igpu": self.igpu(),
            "thermals": self.thermals(),
            "fans": self.ec.fan_level() if self.ec.available else {},
        }
