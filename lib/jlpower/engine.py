"""编排层：把 profile 翻译成一串动作并执行（系统里唯一的写者）。"""

from __future__ import annotations

import errno
import glob
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from .amd_smu import PmTableBackend
from .backends import CpuBackend, Detect, ECBackend, GpuBackend, KbdBackend, MuxBackend
from .core import Config, State, Step, log, read_text, write_text

EPP_RANK = {"power": 0, "balance_power": 1, "balance_performance": 2, "performance": 3}
ASPM_POLICIES = ("default", "performance", "powersave", "powersupersave")
ASPM_POLICY_PATH = "/sys/module/pcie_aspm/parameters/policy"
IGPU_DPM_LEVELS = ("auto", "low", "high")
VM_DIRTY_WRITEBACK_PATH = "/proc/sys/vm/dirty_writeback_centisecs"
VM_LAPTOP_MODE_PATH = "/proc/sys/vm/laptop_mode"
KSM_DIR = "/sys/kernel/mm/ksm"


class Engine:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.ec = ECBackend(cfg)
        self.mux = MuxBackend(cfg)
        self.cpu = CpuBackend(cfg)
        self.gpu = GpuBackend(cfg, self.ec)
        self.detect = Detect(cfg, self.ec, self.mux)
        self._bat_hist: list[tuple[float, float]] = []   # (时间戳, Wh)
        self._bat_last_status: str = ""
        self.state = State.load(cfg)
        if not self.state.profile:
            self.state.profile = self.cfg.get("general.on_ac", "office")

    # -------------------------------------------------------------- apply --
    def apply(self, name: str, dry_run: bool = False) -> dict[str, Any]:
        prof = self.cfg.profile(name)
        log().info("应用 profile: %s (%s)%s", name, prof.get("label", ""),
                   " [dry-run]" if dry_run else "")
        steps: list[Step] = []

        def do(label: str, fn: Callable[[], Step]) -> None:
            if dry_run:
                steps.append(Step(label, True, "dry-run，未执行", skipped=True))
            else:
                steps.append(fn())

        # 1) EC：性能模式 / 静音位
        if "ec_perf" in prof:
            def _do_ec_perf() -> Step:
                st = self.ec.set_perf_mode(prof["ec_perf"])
                if st.skipped and prof["ec_perf"] == "beast" and self.ec.available:
                    cur_ec = self.ec.current_mode()
                    beast_val = int(self.cfg.get("ec.perf_beast", 0x30))
                    if cur_ec.get("value") not in (beast_val, 0x10):
                        st.detail = (f"{st.detail}；当前为 {cur_ec.get('label')}，"
                                     "建议按物理性能键切到狂暴 (0x30) 解锁满额 TGP")
                return st
            do(f"EC.perf={prof['ec_perf']}", _do_ec_perf)
        if "ec_quiet" in prof:
            do(f"EC.quiet={int(prof['ec_quiet'])}",
               lambda: self.ec.set_quiet_boost(int(prof["ec_quiet"])))

        # 2) CPU：核心上线 / EPP / boost / 频率上限 / PPT / CO
        online_cores = int(prof.get("cpu_online_cores", 0))
        do(f"CPU.cores={online_cores or 'all'}",
           lambda: self.cpu.set_online_cores(online_cores))
        if "cpu_epp" in prof:
            ec_val = None
            if self.cfg.get("ec.sync_cpu_with_key", True) and self.ec.available:
                ec_val = self.ec.current_mode().get("value")
            target_epp, reason = self.effective_epp(name, ec_val)
            if target_epp:
                if reason == "key":
                    steps.append(Step(f"CPU.epp={prof['cpu_epp']}", True,
                                      f"由物理键同步（{target_epp}），跳过", skipped=True))
                else:
                    do(f"CPU.epp={target_epp}", lambda: self.cpu.set_epp(target_epp))
        if "cpu_boost" in prof:
            do(f"CPU.boost={int(prof['cpu_boost'])}",
               lambda: self.cpu.set_boost(bool(prof["cpu_boost"])))
        if "cpu_max_mhz" in prof:
            do(f"CPU.max={prof['cpu_max_mhz']}MHz",
               lambda: self.cpu.set_max_mhz(int(prof["cpu_max_mhz"])))
        if prof.get("cpu_ppt"):
            def _do_ppt() -> Step:
                st = self.cpu.apply_ppt(prof.get("cpu_ppt"))
                if st.ok and not st.skipped:
                    self.state.ppt_modified = True
                return st
            do("CPU.ppt", _do_ppt)
        elif self.state.ppt_modified:
            do("CPU.ppt", self._reset_ppt)
        if "cpu_co" in prof:
            co = prof["cpu_co"]
            do(f"CPU.co={co}", lambda: self.cpu.apply_co(co))
        if "cpu_curve_shaper" in prof:
            cs = prof["cpu_curve_shaper"]
            do("CPU.curve_shaper", lambda: self.cpu.apply_curve_shaper(cs))
        if "ec_unlock" in prof:
            mode = str(prof["ec_unlock"] or "off").strip().lower()
            if mode == "full":
                do("EC.unlock=full", lambda: self.ec.set_ec_unlock(True, True))
            elif mode == "on":
                do("EC.unlock=on", lambda: self.ec.set_ec_unlock(True, False))
            else:
                do("EC.unlock=off", lambda: self.ec.set_ec_unlock(False, False))
        if "ec_adapter_tier" in prof:
            tier = str(prof["ec_adapter_tier"] or "auto").strip().lower()
            do(f"EC.adapter={tier}", lambda: self.ec.set_adapter_limit(tier))

        # 3) GPU：Dynamic Boost / cTGP / V/F 频率偏移与逐点曲线
        if "dgpu_powerd" in prof:
            do(f"GPU.powerd={bool(prof['dgpu_powerd'])}",
               lambda: self.gpu.set_powerd(bool(prof["dgpu_powerd"])))
        if "ctgp_offset" in prof:
            do(f"GPU.ctgp={prof['ctgp_offset']}",
               lambda: self.gpu.set_ctgp(int(prof["ctgp_offset"])))

        current = self.detect.mux_actual()
        ac_on = self.detect.ac_online()
        core_off = int(prof.get("dgpu_core_offset") or 0)
        mem_off = int(prof.get("dgpu_mem_offset") or 0)
        core_max = prof.get("dgpu_core_max")
        mem_max = prof.get("dgpu_mem_max")
        mem_min = prof.get("dgpu_mem_min")
        power_limit_w = prof.get("dgpu_power_limit")
        vf_cfg = prof.get("dgpu_vf")
        use_vf_curve = isinstance(vf_cfg, dict) and bool(vf_cfg)
        hybrid_gpu_allowed = (current != "hybrid") or (
            bool(prof.get("dgpu_lock_in_hybrid")) and ac_on is not False
        )
        if power_limit_w is not None and int(power_limit_w) > 0:
            if not hybrid_gpu_allowed:
                steps.append(Step(f"GPU.功耗墙={int(power_limit_w)}W", True,
                                  "混合模式下交由 RTD3/D3cold 休眠，跳过 -pl", skipped=True))
            else:
                def _do_pl() -> Step:
                    st = self.gpu.set_power_limit(int(power_limit_w))
                    if st.ok and not st.skipped:
                        self.state.pl_modified = True
                    return st
                do(f"GPU.功耗墙={int(power_limit_w)}W", _do_pl)
        elif self.state.pl_modified and hybrid_gpu_allowed:
            def _reset_pl() -> Step:
                st = self.gpu.set_power_limit(None)
                if st.ok and not st.skipped:
                    self.state.pl_modified = False
                return st
            do("GPU.恢复默认功耗墙", _reset_pl)

        # 显存偏移前置且与逐点曲线模式下 NVML 核心偏置互斥归零，避免互相覆盖或叠加
        nvml_core_off = 0 if use_vf_curve else core_off
        do(f"GPU.偏移({nvml_core_off:+d}/{mem_off:+d}MHz)",
           lambda: self.gpu.set_clock_offsets(nvml_core_off, mem_off))

        # 3.1) 逐点 V/F 曲线与 3.2) iGPU/PCIe/VM 调优前先确认过渡护栏
        guard_locked_cap = None
        if use_vf_curve:
            if not hybrid_gpu_allowed:
                steps.append(Step("GPU.VF曲线", True,
                                  "混合模式下交由 RTD3/D3cold 休眠，跳过 NVAPI V/F", skipped=True))
            else:
                guard_cap = vf_cfg.get("cap_mhz", core_max)
                if guard_cap:
                    guard_locked_cap = int(guard_cap)
                    do(f"GPU.过渡锁顶 core≤{guard_locked_cap}",
                       lambda: self._lock_gpu(guard_locked_cap, None, None))

                def _do_vf() -> Step:
                    st = self.gpu.apply_vf_curve(vf_cfg, cap_mhz=core_max)
                    if st.ok and not st.skipped:
                        self.state.vf_modified = True
                    elif st.skipped and "libnvidia-api" in st.detail and core_off:
                        fb = self.gpu.set_clock_offsets(core_off, mem_off)
                        return Step(st.name, fb.ok, f"{st.detail}；已回退 NVML 偏移: {fb.detail}",
                                    skipped=fb.skipped)
                    return st
                do("GPU.VF曲线", _do_vf)
        elif self.state.vf_modified:
            def _reset_vf() -> Step:
                st = self.gpu.apply_vf_curve(None, reset=True)
                if st.ok and not st.skipped:
                    self.state.vf_modified = False
                return st
            do("GPU.VF清零", _reset_vf)

        # 3.2) iGPU DPM、面板 ABM 省电、PCIe ASPM 与 VM 脏页回写策略
        if "igpu_dpm" in prof:
            do(f"iGPU.dpm={prof['igpu_dpm']}",
               lambda: self._set_igpu_dpm(str(prof["igpu_dpm"])))
        pps = int(prof.get("panel_power_savings", 0))
        do(f"iGPU.abm={pps}", lambda: self._set_panel_power_savings(pps))
        if "pcie_aspm" in prof:
            do(f"PCIe.aspm={prof['pcie_aspm']}",
               lambda: self._set_pcie_aspm(str(prof["pcie_aspm"])))
        if "wifi_power_save" in prof:
            wps = bool(prof["wifi_power_save"])
            do(f"WiFi.ps={'on' if wps else 'off'}", lambda: self._set_wifi_power_save(wps))
        if "vm_dirty_writeback" in prof or "vm_laptop_mode" in prof:
            dirty_cs = int(prof["vm_dirty_writeback"]) if "vm_dirty_writeback" in prof else None
            laptop_m = int(prof["vm_laptop_mode"]) if "vm_laptop_mode" in prof else None
            do("VM.回写策略", lambda: self._set_vm_tuning(dirty_cs, laptop_m))
        if "ksm" in prof:
            ksm_on = bool(prof["ksm"])
            do(f"VM.ksm={'on' if ksm_on else 'off'}", lambda: self._set_ksm(ksm_on))
        if "kbd_brightness" in prof or "kbd_rgb" in prof:
            kb_b = int(prof["kbd_brightness"]) if "kbd_brightness" in prof else None
            kb_rgb = prof.get("kbd_rgb")
            do("KBD.backlight", lambda: KbdBackend.set_backlight(kb_b, kb_rgb))

        # 3.5) 显示刷新率与 GPU 锁频（混合模式下默认不调 nvidia-smi，避免把独显从 D3cold 唤醒；
        # 若档位显式设置 dgpu_lock_in_hybrid=true 且处于插电态，允许施加/解除锁频以服务 AI/渲染）
        has_lock = bool(core_max or mem_max or mem_min)
        if current == "hybrid":
            if has_lock and prof.get("dgpu_lock_in_hybrid") and ac_on is not False:
                if guard_locked_cap is not None and core_max == guard_locked_cap and not (mem_max or mem_min):
                    pass
                else:
                    parts = []
                    if core_max:
                        parts.append(f"core≤{core_max}")
                    if mem_min and not mem_max:
                        parts.append(f"mem≥{mem_min}")
                    elif mem_max:
                        parts.append(f"mem≤{mem_max}")
                    do("GPU.锁频 " + " ".join(parts),
                       lambda: self._lock_gpu(core_max, mem_max, mem_min))
            elif not has_lock and (guard_locked_cap is not None or (ac_on is True and GpuBackend.power_state() == "D0")):
                do("GPU.解除锁频", self._unlock_gpu)
            else:
                steps.append(Step("GPU.锁频", True,
                                  "混合模式下交由 RTD3/D3cold 休眠，跳过 nvidia-smi", skipped=True))
        elif has_lock:
            if guard_locked_cap is not None and core_max == guard_locked_cap and not (mem_max or mem_min):
                pass
            else:
                parts = []
                if core_max:
                    parts.append(f"core≤{core_max}")
                if mem_min and not mem_max:
                    parts.append(f"mem≥{mem_min}")
                elif mem_max:
                    parts.append(f"mem≤{mem_max}")
                do("GPU.锁频 " + " ".join(parts),
                   lambda: self._lock_gpu(core_max, mem_max, mem_min))
        else:
            # 无锁频配置的档位（插电场景）一律解除锁频（同时释放过渡护栏）
            do("GPU.解除锁频", self._unlock_gpu)

        refresh_hz = prof.get("refresh_hz")
        if refresh_hz:
            steps.append(Step(f"显示={refresh_hz}Hz", True,
                              "由客户端应用（daemon 无会话上下文）", skipped=True))

        # 4) MUX：只算意图，不在这里写（要重启，必须经用户确认）
        want = prof.get("mux")
        mux_pending = ""
        if want in ("direct", "hybrid") and want != current:
            mux_pending = want
            steps.append(Step(f"MUX 期望={want}", True,
                              f"当前 {current}，需重启生效（等待确认）", skipped=True))
        else:
            steps.append(Step("MUX 保持", True, current, skipped=True))

        ok = all(s.ok or s.skipped for s in steps)
        if not dry_run:
            self.state.applied = ok
            if ok:
                self.state.profile = name
            self.state.auto = False
            self.state.steps = [s.as_dict() for s in steps]
            self.state.mux_actual = current
            self.state.mux_pending = mux_pending
            self.state.save(self.cfg)

        return {
            "profile": name,
            "label": prof.get("label", name),
            "ok": ok,
            "dry_run": dry_run,
            "mux_pending": mux_pending,
            "refresh_hz": refresh_hz,
            "steps": [s.as_dict() for s in steps],
            "at": time.time(),
        }

    # ------------------------------------------------------------- restore --
    def restore(self) -> dict[str, Any]:
        """回到出厂风格的安全状态（不改 MUX）。"""
        skip_unlock = (self.detect.mux_actual() == "hybrid"
                       and GpuBackend.power_state() in ("D3hot", "D3cold"))
        vf_reset_step = (
            Step("GPU.VF清零", True, "混合模式独显休眠中，跳过 NVAPI V/F", skipped=True)
            if skip_unlock else self.gpu.apply_vf_curve(None, reset=True)
        )
        steps = [
            self.cpu.set_online_cores(0),
            self.ec.set_quiet_boost(0),
            self.ec.set_ec_unlock(False, False),
            self.ec.set_adapter_limit("auto"),
            self.ec.set_perf_mode("balanced", force=True),
            self.cpu.set_epp("balance_performance"),
            self.cpu.set_boost(True),
            self.cpu.set_max_mhz(0),
            self._reset_ppt() if self.state.ppt_modified else self.cpu.apply_ppt(None),
            self.cpu.apply_co(0),
            self.cpu.apply_curve_shaper(None),
            self.gpu.set_powerd(False),
            self.gpu.set_ctgp(0),
            *(
                [self.gpu.set_power_limit(None)]
                if (self.state.pl_modified and not skip_unlock)
                else []
            ),
            self.gpu.set_clock_offsets(0, 0),
            vf_reset_step,
            (Step("GPU.解除锁频", True, "混合模式独显休眠中，跳过 nvidia-smi", skipped=True)
             if skip_unlock else self._unlock_gpu()),
            self._set_igpu_dpm("auto"),
            self._set_panel_power_savings(0),
            self._set_pcie_aspm("performance"),
            self._set_wifi_power_save(False),
            self._set_vm_tuning(500, None),
            self._set_ksm(False),
        ]
        if not skip_unlock and vf_reset_step.ok and not vf_reset_step.skipped:
            self.state.vf_modified = False
        if not skip_unlock:
            self.state.pl_modified = False
        ok = all(s.ok or s.skipped for s in steps)
        on_ac = self.cfg.get("general.on_ac", "office")
        refresh_hz = (self.cfg.profiles.get(on_ac) or {}).get("refresh_hz", 240)
        self.state.profile = "restore"
        self.state.applied = ok
        self.state.auto = False
        self.state.steps = [s.as_dict() for s in steps]
        self.state.save(self.cfg)
        return {"profile": "restore", "label": "恢复默认",
                "ok": ok,
                "refresh_hz": refresh_hz,
                "steps": [s.as_dict() for s in steps]}

    def _reset_ppt(self) -> Step:
        """恢复默认 PPT（需配置 [cpu] default_ppt；未配置则明确提示需重启）。"""
        default_ppt = self.cfg.get("cpu.default_ppt")
        if isinstance(default_ppt, dict) and default_ppt:
            st = self.cpu.apply_ppt(default_ppt)
            if st.ok and not st.skipped:
                self.state.ppt_modified = False
            return st
        return Step("CPU.ppt", True, "未配置 cpu.default_ppt，先前写入的 PPT 需重启恢复", skipped=True)

    # -------------------------------------------------------------- status --
    @staticmethod
    def _nvsmi(*args: str) -> subprocess.CompletedProcess | None:
        exe = shutil.which("nvidia-smi") or "/usr/bin/nvidia-smi"
        try:
            return subprocess.run([exe, *args], capture_output=True, text=True, timeout=8)
        except (OSError, subprocess.TimeoutExpired):
            return None

    def effective_epp(self, profile_name: str, ec_val: int | None) -> tuple[str | None, str]:
        """计算当前档位 + EC 状态下的有效 EPP。

        返回 (epp, source):
          - sync_cpu_with_key=false: 直接用档位 cpu_epp
          - 档位为省电封顶 (cpu_epp == "power"): 强制 "power"，避免物理键均衡/EC 0x00 拉高功耗
          - 其余情况: 优先按物理键 (0xA0/0x20/0x30) 映射；若设置了 cpu_epp_floor=true
            且物理键 EPP 低于档位 cpu_epp，则保底使用档位 cpu_epp；若 EC 在非标准态则回退档位 cpu_epp
        """
        prof = self.cfg.profiles.get(profile_name) or {}
        prof_epp = prof.get("cpu_epp")
        if not self.cfg.get("ec.sync_cpu_with_key", True):
            return prof_epp, "profile"
        if prof_epp == "power":
            return "power", "省电档位封顶 power"
        mapping = {
            int(self.cfg.get("ec.perf_office", 0xA0)): self.cfg.get("ec.sync_office_epp", "power"),
            int(self.cfg.get("ec.perf_balanced", 0x20)): self.cfg.get("ec.sync_balanced_epp", "balance_performance"),
            int(self.cfg.get("ec.perf_beast", 0x30)): self.cfg.get("ec.sync_turbo_epp", "performance"),
        }
        key_epp = mapping.get(ec_val) if ec_val is not None else None
        if key_epp:
            if prof.get("cpu_epp_floor") and prof_epp in EPP_RANK and key_epp in EPP_RANK:
                if EPP_RANK[key_epp] < EPP_RANK[prof_epp]:
                    return prof_epp, f"重载档位保底 {prof_epp}"
            return key_epp, "key"
        if prof_epp:
            return prof_epp, "EC 非标准态，回退档位 EPP"
        return None, ""

    @staticmethod
    def _find_igpu_dpm_path() -> str | None:
        """定位 AMD 核显（vendor 0x1002）的 power_dpm_force_performance_level 节点。"""
        for card in sorted(glob.glob("/sys/class/drm/card*/device")):
            vendor_p = Path(card) / "vendor"
            dpm_p = Path(card) / "power_dpm_force_performance_level"
            try:
                if vendor_p.read_text().strip().lower() == "0x1002" and dpm_p.exists():
                    return str(dpm_p)
            except OSError:
                continue
        fallback = Path("/sys/bus/pci/devices/0000:06:00.0/power_dpm_force_performance_level")
        if fallback.exists():
            return str(fallback)
        return None

    @staticmethod
    def _set_igpu_dpm(level: str) -> Step:
        level = level.strip()
        if level not in IGPU_DPM_LEVELS:
            return Step(f"iGPU.dpm={level}", False, f"非法档位（可选 {IGPU_DPM_LEVELS}）")
        path = Engine._find_igpu_dpm_path()
        if not path:
            return Step(f"iGPU.dpm={level}", True, "未检测到 AMD 核显 DPM 节点，跳过", skipped=True)
        try:
            write_text(path, level)
            cur = read_text(path)
        except (FileNotFoundError, PermissionError):
            return Step(f"iGPU.dpm={level}", True, "核显 DPM 节点不可写，跳过", skipped=True)
        except OSError as exc:
            return Step(f"iGPU.dpm={level}", False, str(exc))
        return Step(f"iGPU.dpm={level}", cur == level, cur)

    @staticmethod
    def _find_panel_power_savings_path() -> str | None:
        for p in sorted(glob.glob("/sys/class/drm/card*-eDP-*/amdgpu/panel_power_savings")):
            if Path(p).exists():
                return p
        return None

    @staticmethod
    def _set_panel_power_savings(level: int) -> Step:
        if level < 0 or level > 4:
            return Step(f"iGPU.abm={level}", False, "非法 ABM 档位（可选 0..4）")
        path = Engine._find_panel_power_savings_path()
        if not path:
            return Step(f"iGPU.abm={level}", True, "未检测到 AMD 面板省电节点，跳过", skipped=True)
        try:
            write_text(path, int(level))
            cur = read_text(path)
        except (FileNotFoundError, PermissionError):
            return Step(f"iGPU.abm={level}", True, "AMD 面板省电节点不可写，跳过", skipped=True)
        except OSError as exc:
            if exc.errno == errno.EBUSY:
                return Step(f"iGPU.abm={level}", True, "DRM 主控占用，由桌面色彩电源偏好管理，跳过", skipped=True)
            return Step(f"iGPU.abm={level}", False, str(exc))
        return Step(f"iGPU.abm={level}", cur == str(level), cur)

    @staticmethod
    def _set_wifi_power_save(on: bool) -> Step:
        name = f"WiFi.ps={'on' if on else 'off'}"
        iw = shutil.which("iw")
        if not iw:
            return Step(name, True, "未安装 iw，跳过", skipped=True)
        ifaces = sorted(Path(p).parent.name for p in glob.glob("/sys/class/net/*/wireless"))
        if not ifaces:
            return Step(name, True, "未检测到无线网卡，跳过", skipped=True)
        val = "on" if on else "off"
        errs: list[str] = []
        for iface in ifaces:
            try:
                r = subprocess.run([iw, "dev", iface, "set", "power_save", val],
                                   capture_output=True, text=True, timeout=3, check=False)
                if r.returncode != 0:
                    msg = (r.stderr or r.stdout).strip()
                    if "not permitted" in msg.lower() or "permission" in msg.lower():
                        return Step(name, True, f"无权限设置 Wi-Fi 省电（{msg}），跳过", skipped=True)
                    errs.append(f"{iface}:{msg}")
            except PermissionError:
                return Step(name, True, "无权限设置 Wi-Fi 省电，跳过", skipped=True)
            except OSError as exc:
                errs.append(f"{iface}:{exc}")
        if errs:
            return Step(name, False, "; ".join(errs))
        return Step(name, True, ",".join(ifaces))

    @staticmethod
    def _set_pcie_aspm(policy: str) -> Step:
        policy = policy.strip()
        if policy not in ASPM_POLICIES:
            return Step(f"PCIe.aspm={policy}", False, f"非法策略（可选 {ASPM_POLICIES}）")
        try:
            write_text(ASPM_POLICY_PATH, policy)
            cur = read_text(ASPM_POLICY_PATH)
        except (FileNotFoundError, PermissionError):
            return Step(f"PCIe.aspm={policy}", True, "内核未开启或未暴露 ASPM 参数，跳过", skipped=True)
        except OSError as exc:
            return Step(f"PCIe.aspm={policy}", False, str(exc))
        ok = f"[{policy}]" in cur
        return Step(f"PCIe.aspm={policy}", ok, cur)

    @staticmethod
    def _set_vm_tuning(dirty_cs: int | None, laptop_mode: int | None) -> Step:
        parts: list[str] = []
        try:
            if dirty_cs is not None:
                try:
                    write_text(VM_DIRTY_WRITEBACK_PATH, int(dirty_cs))
                    parts.append(f"dirty={int(dirty_cs)}")
                except FileNotFoundError:
                    pass
            if laptop_mode is not None:
                try:
                    write_text(VM_LAPTOP_MODE_PATH, int(laptop_mode))
                    parts.append(f"laptop={int(laptop_mode)}")
                except FileNotFoundError:
                    pass
        except OSError as exc:
            return Step("VM.回写策略", False, str(exc))
        if not parts:
            return Step("VM.回写策略", True, "无可用 sysctl 节点，跳过", skipped=True)
        return Step("VM.回写策略", True, " ".join(parts))

    @staticmethod
    def _set_ksm(enabled: bool) -> Step:
        ksm_dir = Path(KSM_DIR)
        if not ksm_dir.exists():
            return Step("VM.ksm", True, "内核未启用 KSM", skipped=True)
        try:
            if enabled:
                for key, val in (
                    ("sleep_millisecs", "200"),
                    ("pages_to_scan", "100"),
                    ("use_zero_pages", "1"),
                    ("smart_scan", "1"),
                ):
                    p = ksm_dir / key
                    if p.exists():
                        write_text(str(p), val)
                write_text(str(ksm_dir / "run"), "1")
                return Step("VM.ksm=on", True, "run=1 (sleep=200ms, scan=100)")
            write_text(str(ksm_dir / "run"), "0")
            return Step("VM.ksm=off", True, "run=0")
        except (FileNotFoundError, PermissionError) as exc:
            return Step("VM.ksm", True, f"跳过 ({exc})", skipped=True)
        except OSError as exc:
            return Step("VM.ksm", False, str(exc))

    def _lock_gpu(self, core_max, mem_max, mem_min=None) -> Step:
        if not shutil.which("nvidia-smi"):
            return Step("GPU.锁频", True, "无 nvidia-smi", skipped=True)
        errs = []
        if core_max:
            lo_core = min(180, int(core_max))
            r1 = self._nvsmi("-lgc", f"{lo_core},{int(core_max)}")
            if r1 is None or r1.returncode != 0:
                errs.append((r1.stderr or r1.stdout or "lgc 失败").strip() if r1 else "lgc 超时")
        else:
            r1 = self._nvsmi("-rgc")
            if r1 is None or r1.returncode != 0:
                errs.append((r1.stderr or r1.stdout or "rgc 失败").strip() if r1 else "rgc 超时")
        if mem_max or mem_min:
            lo_mem = int(mem_min) if mem_min else min(405, int(mem_max))
            hi_mem = int(mem_max) if mem_max else max(17000, lo_mem)
            r2 = self._nvsmi("-lmc", f"{lo_mem},{hi_mem}")
            if r2 is None or r2.returncode != 0:
                errs.append((r2.stderr or r2.stdout or "lmc 失败").strip() if r2 else "lmc 超时")
        if errs:
            return Step("GPU.锁频", False, "; ".join(errs)[:200])
        r = self._nvsmi("--query-gpu=clocks.sm,clocks.mem,power.draw",
                        "--format=csv,noheader,nounits")
        cur = r.stdout.strip() if r else ""
        return Step("GPU.锁频", bool(cur), cur or "nvidia-smi 无返回")

    def _unlock_gpu(self) -> Step:
        if not shutil.which("nvidia-smi"):
            return Step("GPU.解除锁频", True, "无 nvidia-smi", skipped=True)
        errs = []
        for flag in ("-rgc", "-rmc"):
            r = self._nvsmi(flag)
            if r is None or r.returncode != 0:
                errs.append((r.stderr or r.stdout or f"{flag} 失败").strip() if r else f"{flag} 超时")
        if errs:
            return Step("GPU.解除锁频", False, "; ".join(errs)[:200])
        r = self._nvsmi("--query-gpu=clocks.sm,clocks.mem",
                        "--format=csv,noheader,nounits")
        cur = r.stdout.strip() if r else ""
        return Step("GPU.解除锁频", True, cur or "已恢复自动")

    def _runtime(self, bat: dict | None) -> dict:
        """剩余续航估算：能量 = 电荷 × 电压，除以平滑后的放电功率。"""
        if not bat:
            return {}
        out: dict[str, Any] = {}
        e_now = bat.get("energy_now_wh")
        power = bat.get("power_w")
        status = (bat.get("status") or "")
        if e_now is None:
            return out

        # 用能量差分算平均功率：比瞬时采样可靠得多（实测差 10%）。
        now = time.time()
        hist = self._bat_hist
        if status != self._bat_last_status:
            hist.clear()
            self._bat_last_status = status
        if status in ("Discharging", "Charging"):
            hist.append((now, float(e_now)))
            while len(hist) > 2 and now - hist[0][0] > 600:
                hist.pop(0)
            if len(hist) >= 2 and now - hist[0][0] >= 180:
                dt = now - hist[0][0]
                de = hist[0][1] - hist[-1][1]
                rate_e = de if status == "Discharging" else -de
                if dt > 0 and rate_e > 0:
                    power = round(rate_e / dt * 3600, 2)
                    out["power_source"] = "energy-delta"
        if power is None:
            return out
        out["energy_wh"] = round(e_now, 2)
        out["power_w"] = round(power, 2)
        if status == "Discharging" and power > 0.5:
            out["hours"] = round(e_now / power, 2)
            out["mode"] = "discharge"
        elif status == "Charging" and bat.get("energy_full_wh") and power > 0.5:
            left = max(0.0, bat["energy_full_wh"] - e_now)
            out["hours"] = round(left / power, 2)
            out["mode"] = "charge"
        elif status == "Full":
            out["mode"] = "full"
        return out

    def _mux_consistent(self) -> bool:
        """EFI 变量里的模式是否与当前实际驱动的显卡一致。

        BIOS 可能静默回退变量（2026-11-18 出现过），依赖该变量的配置
        （如 KWin 只用核显）会因此把桌面搞黑。
        """
        try:
            var = self.mux.current()
            act = self.detect.mux_actual()
            if var not in ("direct", "hybrid") or act == "unknown":
                return True
            return var == act
        except Exception:  # noqa: BLE001
            return True

    def status(self) -> dict[str, Any]:
        snap = self.detect.snapshot()
        disp = snap.get("displays") or {}
        prof = self.cfg.profiles.get(self.state.profile, {})
        return {
            "profile": self.state.profile,
            "profile_label": prof.get("label", "恢复默认" if self.state.profile == "restore" else self.state.profile),
            "applied": self.state.applied,
            "auto": self.state.auto,
            "mux": snap.get("mux"),
            "mux_intent": snap.get("mux_intent"),
            "mux_pending": self.state.mux_pending,
            "refresh_hz": (self.cfg.profiles.get(self.state.profile) or {}).get("refresh_hz"),
            "mux_consistent": self._mux_consistent(),
            "mux_verified": self.mux.verified,
            "mux_snapshots": list(self.mux.snapshots()),
            "mux_diff_positions": [f"0x{i:02X}" for i in self.mux.diff_positions()],
            "mux_offset": self.mux.offset,
            "ac_online": snap.get("ac_online"),
            "battery": snap.get("battery"),
            "runtime": self._runtime(snap.get("battery")),
            "displays": disp,
            "thermals": snap.get("thermals"),
            "fans": snap.get("fans"),
            "dgpu_power_state": snap.get("dgpu_power_state"),
            "dgpu": self.gpu.nvidia_smi(),
            "igpu": snap.get("igpu"),
            "cpu": self.cpu.info(),
            "epp_choices": self.cpu.epp_choices(),
            "ryzenadj": {"installed": bool(shutil.which(self.cpu.ryzenadj))},
            "ec": {"available": self.ec.available, "error": self.ec.error,
                   "mode": self.ec.current_mode() if self.ec.available else None,
                   "perf_owner": self.ec.perf_owner},
            "kbd": (KbdBackend.status() if KbdBackend.status().get("available") else self.ec.kbd_ec_status()),
            "ec_power": self.ec.read_dc_power(),
            "ec_unlock": self.ec.ec_unlock_status(),
            "pmtable": PmTableBackend.read_summary(),
            "battery_limit": self.ec.battery_limit_status(),
            "aux_switches": self.ec.aux_switches_status(),
            "ctgp_path": self.gpu.ctgp_path(),
            "steps": self.state.steps,
            "profiles": [{"name": n, "label": p.get("label", n), "desc": p.get("desc", "")}
                         for n, p in self.cfg.profiles.items()],
            "updated": self.state.updated,
        }

    # --------------------------------------------------------------- auto --
    def auto_profile(self) -> str:
        ac = self.detect.ac_online()
        if ac is None:
            return self.cfg.get("general.on_ac", "office")
        return self.cfg.get("general.on_ac", "office") if ac else self.cfg.get(
            "general.on_battery", "battery")

    def set_kbd(self, brightness: int | None = None, rgb: list[int] | None = None) -> dict[str, Any]:
        if KbdBackend.status().get("available"):
            st = KbdBackend.set_backlight(brightness, rgb)
            return {"ok": st.ok, "detail": st.detail, "kbd": KbdBackend.status()}
        st = self.ec.set_kbd_ec(brightness, rgb)
        return {"ok": st.ok, "detail": st.detail, "kbd": self.ec.kbd_ec_status()}

    def set_ec_unlock(self, spec: str = "status") -> dict[str, Any]:
        tokens = [t.strip() for t in str(spec or "status").split() if t.strip()]
        cmd = tokens[0].lower() if tokens else "status"
        if cmd == "status":
            return {"ok": True, "ec_unlock": self.ec.ec_unlock_status()}
        if cmd == "on":
            st = self.ec.set_ec_unlock(True, False)
            return {"ok": st.ok, "detail": st.detail, "ec_unlock": self.ec.ec_unlock_status()}
        if cmd == "full":
            st = self.ec.set_ec_unlock(True, True)
            return {"ok": st.ok, "detail": st.detail, "ec_unlock": self.ec.ec_unlock_status()}
        if cmd == "off":
            st = self.ec.set_ec_unlock(False, False)
            st_a = self.ec.set_adapter_limit("auto")
            ok = st.ok and st_a.ok
            detail = f"{st.detail}; {st_a.detail}" if st_a.detail else st.detail
            return {"ok": ok, "detail": detail, "ec_unlock": self.ec.ec_unlock_status()}
        if cmd == "adapter":
            tier = tokens[1] if len(tokens) > 1 else "auto"
            st = self.ec.set_adapter_limit(tier)
            return {"ok": st.ok, "detail": st.detail, "ec_unlock": self.ec.ec_unlock_status()}
        if cmd == "gpu":
            ctgp = db = None
            for tok in tokens[1:]:
                if tok.startswith("ctgp="):
                    ctgp = int(tok.split("=", 1)[1])
                elif tok.startswith("db="):
                    db = int(tok.split("=", 1)[1])
            st = self.ec.set_gpu_ec_offset(ctgp=ctgp, db=db)
            return {"ok": st.ok, "detail": st.detail, "ec_unlock": self.ec.ec_unlock_status()}
        return {"ok": False, "detail": f"未知子命令: {cmd}", "ec_unlock": self.ec.ec_unlock_status()}

    def set_battery_limit(self, pct: int) -> dict[str, Any]:
        st = self.ec.set_battery_limit(pct)
        return {"ok": st.ok, "detail": st.detail, "battery_limit": self.ec.battery_limit_status()}

    def set_aux_switch(self, name: str, enabled: bool) -> dict[str, Any]:
        st = self.ec.set_aux_switch(name, enabled)
        return {"ok": st.ok, "detail": st.detail, "aux_switches": self.ec.aux_switches_status()}

    def smu_co(self) -> dict[str, Any]:
        return {"ok": True, "core_co": self.cpu.read_core_cos(16)}

    def set_curve_shaper(self, cfg: dict[str, Any] | None) -> dict[str, Any]:
        st = self.cpu.apply_curve_shaper(cfg)
        return {"ok": st.ok, "detail": st.detail}

    def apply_auto(self) -> dict[str, Any]:
        name = self.auto_profile()
        res = self.apply(name)
        self.state.auto = True
        self.state.ac_online = self.detect.ac_online()
        self.state.save(self.cfg)
        return res
