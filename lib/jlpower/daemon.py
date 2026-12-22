"""jlpowerd —— 系统 D-Bus 守护进程。

职责：
  * 唯一写者：所有 EC / CPU / GPU / MUX 写入都经这里
  * 监听插拔电，自动切档
  * 通过 org.jlpower 暴露方法给 CLI / 托盘 / KWin 快捷键
"""

from __future__ import annotations

import json
import os
import signal
import sys
import time
from typing import Any

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

from .backends import GpuBackend  # noqa: E402
from .core import Config, Step, hardware_check, load_config, log, run_dir, setup_logging, state_dir  # noqa: E402
from .engine import Engine  # noqa: E402
from .fan_curve import FanCurveController  # noqa: E402

from .iface import BUS_NAME, IFACE, OBJ_PATH, PPD_BUS_NAME, PPD_LEGACY_BUS_NAME, XML  # noqa: E402
from .ppd import PowerProfilesBridge  # noqa: E402


class Daemon:
    def __init__(self, etc: str | None = None):
        self.etc = etc
        self.cfg: Config = load_config(etc)
        log_file = self.cfg.get("general.log_file", "/var/log/jlpower.log")
        setup_logging(log_file)
        self.engine = Engine(self.cfg)
        self.node = Gio.DBusNodeInfo.new_for_xml(XML)
        self.conn: Gio.DBusConnection | None = None
        self.loop = GLib.MainLoop()
        self._last_ac: bool | None = None
        self._ac_candidate: bool | None = None
        self._ac_streak = 0
        self._last_ec_mode: int | None = None
        self._last_epp_err: str = ""
        self._last_gpu_err: str = ""
        self._hot_streak = 0
        self._cool_streak = 0
        self._thermal_prev_profile: str | None = None
        self._thermal_prev_auto: bool = False
        self._proc_prev_profile: str | None = None
        self._hist_e: int | None = None
        self._hist_t: float = 0.0
        self.fan_ctl = FanCurveController(self.cfg)
        self.ppd = PowerProfilesBridge(self)

    # ------------------------------------------------------------ bus ------
    def _publish(self, obj: dict[str, Any], signal: str = "ProfileChanged",
                 trigger: str = "manual") -> str:
        if isinstance(obj, dict) and "trigger" not in obj:
            obj = {**obj, "trigger": trigger}
        if self.conn is not None and not signal.startswith("__"):
            self.conn.emit_signal(None, OBJ_PATH, IFACE, signal,
                                  GLib.Variant("(s)", (json.dumps(obj, ensure_ascii=False),)))
            if signal == "ProfileChanged":
                self.ppd.notify_profile_changed()
                self._write_hud()
        return json.dumps(obj, ensure_ascii=False)

    def _write_hud(self) -> None:
        """导出供 MangoHud 读取的轻量纯 ASCII 状态文件（不碰 nvidia-smi，保住 D3cold）。"""
        try:
            profile = str(self.engine.state.profile or "unknown")
            ec_tag = "N/A"
            fans: dict[str, Any] = {}
            if self.engine.ec.available:
                val = (self.engine.ec.current_mode() or {}).get("value")
                ec_map = {0xA0: "Office", 0x20: "Balanced", 0x30: "Beast", 0x10: "Beast"}
                if val is not None:
                    ec_tag = ec_map.get(int(val), f"0x{int(val):02X}")
                fans = self.engine.ec.fan_level() or {}
            ksm_tag = "off"
            try:
                with open("/sys/kernel/mm/ksm/run", encoding="utf-8") as fh:
                    if fh.read().strip() == "1":
                        ksm_tag = "on"
            except OSError:
                pass
            cpu_rpm = fans.get("cpu")
            gpu_rpm = fans.get("gpu")
            fan_txt = (
                f"CPU {cpu_rpm if cpu_rpm is not None else '-'} / "
                f"GPU {gpu_rpm if gpu_rpm is not None else '-'} RPM"
                if (cpu_rpm is not None or gpu_rpm is not None)
                else "N/A"
            )
            rdir = run_dir(self.cfg)
            rdir.mkdir(parents=True, exist_ok=True)
            files = [
                ("hud_mode.txt", f"{profile} [{ec_tag}] KSM:{ksm_tag}\n"),
                ("hud_fan.txt", f"{fan_txt}\n"),
            ]
            if self.engine.ec.available:
                dcp = self.engine.ec.read_dc_power()
                if dcp.get("available"):
                    adpt_s = f" ADPT_W={dcp['adapter_w']}" if dcp.get("adapter_w") else ""
                    files.append((
                        "hud_power.txt",
                        f"DC_IN={dcp['dc_in_w']} SYS={dcp['sys_w']} "
                        f"V={dcp['adapter_v']} A={dcp['adapter_a']}{adpt_s}\n",
                    ))
            for fname, content in files:
                tmp = rdir / f".{fname}.tmp"
                tmp.write_text(content, encoding="utf-8")
                os.chmod(tmp, 0o644)
                os.replace(tmp, rdir / fname)
        except Exception:  # noqa: BLE001
            pass

    def _on_bus_acquired(self, conn: Gio.DBusConnection, name: str) -> None:
        self.conn = conn
        conn.register_object(OBJ_PATH, self.node.interfaces[0], self._on_method, None, None)
        self.ppd.register(conn)
        log().info("D-Bus 已注册：%s %s", BUS_NAME, OBJ_PATH)

    def apply_from_ppd(self, target_profile: str) -> dict[str, Any]:
        self._thermal_prev_profile = None
        self._thermal_prev_auto = False
        self._cool_streak = 0
        res = self.engine.apply(target_profile)
        self._maybe_mux(res, trigger="manual")
        self._publish(res, trigger="ppd")
        return res

    def _on_name_lost(self, conn, name: str) -> None:
        log().error("拿不到总线名 %s，退出", name)
        self.loop.quit()

    # --------------------------------------------------------- methods -----
    def _on_method(self, conn, sender, path, iface, method, params, invocation) -> None:
        try:
            args = params.unpack()
        except Exception:  # noqa: BLE001
            args = ()
        try:
            out = self._dispatch(method, args)
            invocation.return_value(GLib.Variant("(s)", (out,)))
        except Exception as exc:  # noqa: BLE001
            log().exception("方法 %s 失败", method)
            err = json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"},
                             ensure_ascii=False)
            try:
                invocation.return_value(GLib.Variant("(s)", (err,)))
            except Exception:  # noqa: BLE001
                invocation.return_dbus_error("org.jlpower.Error", str(exc))

    def _dispatch(self, method: str, args: tuple) -> str:
        if method == "SetProfile":
            self._thermal_prev_profile = None
            self._thermal_prev_auto = False
            self._cool_streak = 0
            res = self.engine.apply(str(args[0]))
            self._maybe_mux(res)
            return self._publish(res)
        if method == "ApplyAuto":
            self._thermal_prev_profile = None
            self._thermal_prev_auto = False
            self._cool_streak = 0
            res = self.engine.apply_auto()
            self._maybe_mux(res, trigger="auto")
            return self._publish(res)
        if method == "Restore":
            self._thermal_prev_profile = None
            self._thermal_prev_auto = False
            self._cool_streak = 0
            if self.fan_ctl.mode != "auto" and self.engine.ec.available:
                self.fan_ctl.stop(self.engine.ec)
            return self._publish(self.engine.restore())
        if method == "GetStatus":
            st = self.engine.status()
            st["fan_manual"] = (
                self.fan_ctl.status_dict() if self.fan_ctl.mode != "auto" else None
            )
            return self._publish(st, signal="__none__")
        if method == "SetFan":
            return self.SetFan(str(args[0]))
        if method == "GetFan":
            return self.GetFan()
        if method == "SetKbd":
            data = json.loads(str(args[0])) if str(args[0]).startswith("{") else {}
            if not data and str(args[0]).isdigit():
                data = {"brightness": int(args[0])}
            res = self.engine.set_kbd(data.get("brightness"), data.get("rgb"))
            return json.dumps(res, ensure_ascii=False)
        if method == "SetBatteryLimit":
            res = self.engine.set_battery_limit(int(args[0]))
            return json.dumps(res, ensure_ascii=False)
        if method == "SetAuxSwitch":
            parts = str(args[0]).split(":", 1)
            res = self.engine.set_aux_switch(parts[0], parts[1].lower() in ("1", "true", "on"))
            return json.dumps(res, ensure_ascii=False)
        if method == "GetSmuCo":
            return json.dumps(self.engine.smu_co(), ensure_ascii=False)
        if method == "SetCurveShaper":
            raw = str(args[0]).strip()
            cfg = None if raw in ("", "clear", "null") else json.loads(raw)
            return json.dumps(self.engine.set_curve_shaper(cfg), ensure_ascii=False)
        if method == "SetEcUnlock":
            return json.dumps(self.engine.set_ec_unlock(str(args[0])), ensure_ascii=False)
        if method == "GetMux":
            return json.dumps({"ok": True, "mux": self.engine.detect.mux_actual()},
                              ensure_ascii=False)
        if method == "SetMux":
            step = self.engine.mux.set_mode(str(args[0]))
            self.engine.state.mux_actual = self.engine.detect.mux_actual()
            self.engine.state.save(self.cfg)
            if step.ok:
                self.engine.state.mux_pending = ""
                self.engine.state.save(self.cfg)
            return self._publish({"ok": step.ok, "step": step.as_dict()}, signal="__none__")
        if method == "RestoreMux":
            step = self.engine.mux.restore_latest()
            return self._publish({"ok": step.ok, "step": step.as_dict()}, signal="__none__")
        if method == "Reapply":
            if self.engine.state.auto:
                res = self.engine.apply_auto()
                log().info("重放自动档位 %s（唤醒后恢复 SMU/EPP 设置）", res.get("profile"))
            elif self.engine.state.profile == "restore":
                res = self.engine.restore()
                log().info("重放恢复默认状态（唤醒后恢复 SMU/EPP 设置）")
            else:
                name = self.engine.state.profile or self.engine.auto_profile()
                res = self.engine.apply(name)
                log().info("重放档位 %s（唤醒后恢复 SMU/EPP 设置）", name)
            self._rearm_fan_after_resume()
            return self._publish(res, signal="__none__")
        if method == "MuxSnapshot":
            mode = self.engine.detect.mux_actual()
            step = self.engine.mux.snapshot(mode)
            return self._publish({"ok": step.ok, "mode": mode, "step": step.as_dict()}, signal="__none__")
        if method == "MuxDiff":
            step = self.engine.mux.diff()
            return self._publish({"ok": step.ok, "step": step.as_dict()}, signal="__none__")
        if method == "Reload":
            new_cfg = load_config(self.etc)
            new_engine = Engine(new_cfg)
            self.cfg = new_cfg
            self.engine = new_engine
            self.fan_ctl.reload_config(new_cfg)
            return json.dumps({"ok": True, "profiles": list(self.cfg.profiles)}, ensure_ascii=False)
        raise KeyError(f"未知方法 {method}")

    def _maybe_mux(self, res: dict[str, Any], trigger: str = "manual") -> None:
        """profile 要求的 MUX 与当前不一致时，只发信号让 UI 去问，绝不自己写。

        trigger=manual 才会弹；auto（插拔电）和 startup 只记录，避免每次开机/拔电、
        都提示你重启。
        """
        policy = str(self.cfg.get("general.mux_prompt_on", "manual")).lower()
        if policy == "off":
            return
        if trigger != "manual" and policy != "always":
            return
        want = res.get("mux_pending") or ""
        if not want:
            return
        current = self.engine.detect.mux_actual()
        if want == current:
            return
        if not self.cfg.get("general.mux_auto_prompt", True):
            log().info("MUX 需要 %s（当前 %s），自动提示已关闭", want, current)
            return
        log().info("请求 UI 确认 MUX 切换：%s -> %s", current, want)
        if self.conn is not None:
            self.conn.emit_signal(None, OBJ_PATH, IFACE, "MuxChangePending",
                                  GLib.Variant("(ss)", (current, want)))

    # ----------------------------------------------------------- ac poll ---
    def _poll_ac(self) -> bool:
        try:
            ac = self.engine.detect.ac_online()
        except Exception:  # noqa: BLE001
            return True
        if self._last_ac is None:
            self._last_ac = ac
            return True
        # 防抖：连续两次采样一致才认，避免开机瞬间误判为"拔电"
        if ac == self._last_ac:
            self._ac_candidate = None
            self._ac_streak = 0
            return True
        if ac == self._ac_candidate:
            self._ac_streak += 1
        else:
            self._ac_candidate = ac
            self._ac_streak = 1
        if self._ac_streak < 2:
            log().info("电源状态抖动（候选 %s，第 %d 次），暂不切换",
                       "插电" if ac else "拔电", self._ac_streak)
            return True
        self._last_ac = ac
        self._ac_candidate = None
        self._ac_streak = 0
        if self.cfg.get("general.auto_switch", True):
            log().info("电源状态变化：%s → 自动应用 %s",
                       "插电" if ac else "拔电", self.engine.auto_profile())
            res = self.engine.apply_auto()
            self._maybe_mux(res, trigger="auto")
            self._publish(res, trigger="auto")
        else:
            log().info("电源状态变化（自动切换已关）")
        return True

    # -------------------------------------------------- key sync / guard ---
    def _poll_ec_sync(self) -> bool:
        """物理键换了 EC 档位 → 自动把 CPU 策略也匹配上（可关）。"""
        try:
            if not self.cfg.get("ec.sync_cpu_with_key", True):
                return True
            if not self.engine.ec.available:
                return True
            cur = self.engine.ec.current_mode()
            val = cur.get("value")
            if val is None:
                return True
            base_val = int(cur.get("base", int(val) & ~self.engine.ec.BIT_FULL_FAN))
            # 改为每次轮询都校正：即使 EPP 被别的组件改掉，也会被拉回来
            changed = base_val != self._last_ec_mode
            self._last_ec_mode = base_val
            epp, reason = self.engine.effective_epp(self.engine.state.profile, base_val)
            if not epp:
                if changed:
                    log().info("物理键处于 %s (0x%02X)，无对应 EPP 策略（跳过同步）", cur.get("label"), val)
                return True
            policies = self.engine.cpu.policies()
            cur_epp = set()
            for pol in policies:
                try:
                    with open(f"{pol}/energy_performance_preference", encoding="utf-8") as fh:
                        cur_epp.add(fh.read().strip())
                except OSError:
                    pass
            if cur_epp == {epp}:
                self._last_epp_err = ""
                return True                      # 已经一致，不动
            step = self.engine.cpu.set_epp(epp)
            if step.ok:
                self._last_epp_err = ""
                log().info("EC %s (0x%02X)%s：校正 EPP=%s 成功（来源：%s）",
                           cur.get("label"), val,
                           "（档位变化）" if changed else "（EPP 被外部改动）", epp, reason)
            else:
                err_key = f"{val}:{epp}:{step.detail}"
                if err_key != self._last_epp_err:
                    self._last_epp_err = err_key
                    log().warning("EC %s (0x%02X)：校正 EPP=%s 失败 %s",
                                  cur.get("label"), val, epp, step.detail)
                return True
            if self.conn is not None and changed and reason == "key":
                self.conn.emit_signal(None, OBJ_PATH, IFACE, "ProfileChanged",
                                      GLib.Variant("(s)", (json.dumps({
                                          "profile": self.engine.state.profile,
                                          "label": f"物理键 → {cur.get('label')}（EPP={epp}）",
                                      }, ensure_ascii=False),)))
        except Exception:  # noqa: BLE001
            log().exception("物理键同步异常")
        finally:
            self._write_hud()
        return True

    def _poll_gpu_guard(self) -> bool:
        """若当前档位设置了非零 GPU 频率偏移/VF 曲线但外部将其清零，则自动恢复。"""
        try:
            pname = self.engine.state.profile or ""
            prof = self.engine.cfg.profiles.get(pname)
            if not prof:
                return True
            vf_cfg = prof.get("dgpu_vf")
            use_vf_curve = isinstance(vf_cfg, dict) and bool(vf_cfg)
            want_core = 0 if use_vf_curve else int(prof.get("dgpu_core_offset", 0) or 0)
            want_mem = int(prof.get("dgpu_mem_offset", 0) or 0)
            if (want_core, want_mem) == (0, 0):
                self._last_gpu_err = ""
                return True
            if GpuBackend.power_state() != "D0":
                return True
            cur = self.engine.gpu.get_clock_offsets()
            if cur is None or cur != (0, 0):
                self._last_gpu_err = ""
                return True
            step = self.engine.gpu.set_clock_offsets(want_core, want_mem)
            if step.ok and use_vf_curve:
                core_max = prof.get("dgpu_core_max")
                guard_cap = vf_cfg.get("cap_mhz", core_max)
                if guard_cap:
                    self.engine._lock_gpu(int(guard_cap), None, None)
                vf_step = self.engine.gpu.apply_vf_curve(vf_cfg, cap_mhz=core_max)
                if vf_step.skipped and "libnvidia-api" in vf_step.detail and prof.get("dgpu_core_offset"):
                    step = self.engine.gpu.set_clock_offsets(
                        int(prof.get("dgpu_core_offset") or 0), want_mem)
                elif not vf_step.ok:
                    step = vf_step
                elif not vf_step.skipped:
                    step = Step(step.name, True, f"{step.detail}; {vf_step.detail}")
            if step.ok:
                self._last_gpu_err = ""
                log().info("档位 %s：检测到 GPU 偏移被外部清零，已自动恢复 %s", pname, step.detail)
            else:
                err_key = f"{pname}:{step.detail}"
                if err_key != self._last_gpu_err:
                    self._last_gpu_err = err_key
                    log().warning("档位 %s：恢复 GPU 偏移失败 %s", pname, step.detail)
        except Exception:  # noqa: BLE001
            log().exception("GPU 偏移守卫异常")
        return True

    def _poll_thermal(self) -> bool:
        """温度看门狗：持续超阈值自动降档，降温后自动恢复原档位。"""
        try:
            if not self.cfg.get("general.thermal_guard", True):
                return True
            pname = self.engine.state.profile or ""
            prof = self.engine.cfg.profiles.get(pname) or {}
            if prof.get("thermal_guard") is False:
                self._hot_streak = 0
                return True
            prof_limit = prof.get("thermal_limit_c")
            limit = float(prof_limit if prof_limit is not None else self.cfg.get("general.thermal_limit_c", 95))
            if prof_limit is None and isinstance(prof.get("cpu_ppt"), dict):
                tctl = prof["cpu_ppt"].get("tctl")
                if tctl is not None:
                    # 避免档位自身 tctl 墙与看门狗阈值同值导致 PID 过冲误切 silent
                    limit = max(limit, float(tctl) + 5.0)
            need = int(self.cfg.get("general.thermal_samples", 3))
            action = self.cfg.get("general.thermal_action", "silent")
            t = (self.engine.detect.thermals() or {}).get("cpu_Tctl")
            if t is None:
                return True
            if t >= limit:
                self._hot_streak += 1
                self._cool_streak = 0
                if self._hot_streak >= need and self.engine.state.profile != action:
                    self._thermal_prev_profile = self.engine.state.profile
                    self._thermal_prev_auto = self.engine.state.auto
                    log().warning("Tctl %.1f℃ 连续 %d 次超过 %.0f℃，自动降到 %s 档",
                                  t, self._hot_streak, limit, action)
                    res = self.engine.apply(action)
                    self._publish(res, trigger="thermal")
                    self._hot_streak = 0
            else:
                self._hot_streak = 0
                if self.engine.state.profile != action:
                    self._thermal_prev_profile = None
                    self._thermal_prev_auto = False
                    self._cool_streak = 0
                elif self._thermal_prev_profile and t < limit - 10:
                    self._cool_streak += 1
                    if self._cool_streak >= max(10, need * 3):
                        prev = self._thermal_prev_profile
                        prev_auto = self._thermal_prev_auto
                        self._thermal_prev_profile = None
                        self._thermal_prev_auto = False
                        self._cool_streak = 0
                        log().info("Tctl %.1f℃ 已回落，恢复热保护前档位 %s", t, prev)
                        if prev_auto:
                            res = self.engine.apply_auto()
                        elif prev == "restore":
                            res = self.engine.restore()
                        else:
                            res = self.engine.apply(prev)
                        self._publish(res, trigger="thermal")
                else:
                    self._cool_streak = 0
        except Exception:  # noqa: BLE001
            log().exception("温度看门狗异常")
        return True

    # --------------------------------------------------------------- fan ---
    FAN_MODES = {
        "quiet":  (0xA0, 1),   # EC 办公档 + 静音位
        "normal": (0x20, 0),
        "max":    (0x30, 0),
    }

    def _read_fan_temps(self) -> tuple[float | None, float | None]:
        """读取 CPU 温度与（仅 D0 时）EC GPU 温度，绝不唤醒休眠独显。"""
        th = self.engine.detect.thermals() or {}
        cands = [th.get(k) for k in ("cpu_Tctl", "cpu_Tccd1", "cpu_Tccd2") if th.get(k) is not None]
        cpu_t = max(float(x) for x in cands) if cands else None
        gpu_t: float | None = 0.0
        if GpuBackend.power_state() == "D0" and self.engine.ec.available:
            ok, v = self.engine.ec.read_reg(self.engine.ec.REG_TEMP_GPU)
            if ok and 0 < (int(v) & 0xFF) < 120:
                gpu_t = float(int(v) & 0xFF)
        return cpu_t, gpu_t

    def _rearm_fan_after_resume(self) -> None:
        if self.fan_ctl.mode == "fixed":
            self.fan_ctl.start_fixed(self.fan_ctl.fixed_cpu, self.fan_ctl.fixed_gpu, self.engine.ec)
        elif self.fan_ctl.mode == "curve":
            cpu_t, gpu_t = self._read_fan_temps()
            spec = f"curve:{self.fan_ctl.preset}" if self.fan_ctl.preset != "custom" else "curve"
            self.fan_ctl.start_curve(spec, cpu_t, gpu_t, self.engine.ec)

    @staticmethod
    def _parse_pwm_token(tok: str) -> int:
        s = tok.strip()
        if s.endswith("%"):
            pct = max(0.0, min(100.0, float(s[:-1])))
            return int(round(pct * 2.0))
        return int(round(float(s)))

    def SetFan(self, value) -> str:
        """风扇控制：quiet / normal / max / auto / curve[:name|json] / pwm:<0-200|0-100%>。

        曲线与直控 PWM 通过 0x0751 bit6 + WMI 0x1804/0x1809 实现（不碰 0x0741 bit0，
        物理模式按键继续可用）；退出或按物理键时交还给 EC 原厂自动曲线。
        """
        raw = str(value).strip()
        v = raw.lower()
        if v == "auto":
            s_pwm = self.fan_ctl.stop(self.engine.ec)
            s_q = self.engine.ec.set_quiet_boost(0)
            cur = self.engine.ec.current_mode()
            c_val = cur.get("value")
            c_str = f"0x{c_val:02X}" if c_val is not None else "未知"
            detail = f"已恢复 EC 自动风扇；EC 性能档为 {cur.get('label', '?')} ({c_str})"
            ok = (s_pwm.ok or s_pwm.skipped) and (s_q.ok or s_q.skipped)
            if ok:
                log().info("风扇：%s", detail)
            else:
                log().warning("风扇恢复失败：pwm=%s quiet=%s", s_pwm.detail, s_q.detail)
            return self._publish({"ok": ok, "fan": "auto", "fan_mode": "auto",
                                  "detail": detail, "steps": [s_pwm.as_dict(), s_q.as_dict()]},
                                 signal="__none__")

        if v == "curve" or v.startswith("curve:"):
            cpu_t, gpu_t = self._read_fan_temps()
            s_q = self.engine.ec.set_quiet_boost(0)
            try:
                step = self.fan_ctl.start_curve(raw, cpu_t, gpu_t, self.engine.ec)
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                raise ValueError(str(exc)) from exc
            ok = step.ok or step.skipped
            if ok:
                log().info("风扇：启动曲线 %s（%s）", self.fan_ctl.preset, step.detail)
            else:
                self.fan_ctl.stop(self.engine.ec)
                log().warning("风扇曲线 %s 启动失败：%s", self.fan_ctl.preset, step.detail)
            return self._publish({"ok": ok, "fan": f"curve:{self.fan_ctl.preset}",
                                  "fan_mode": self.fan_ctl.mode,
                                  "fan_manual": self.fan_ctl.status_dict(),
                                  "steps": [s_q.as_dict(), step.as_dict()]}, signal="__none__")

        if v.startswith("pwm:") or v.endswith("%") or v.isdigit():
            payload = raw.split(":", 1)[1] if ":" in raw else raw
            parts = [p for p in payload.split(",") if p.strip()]
            if not parts or len(parts) > 2:
                raise ValueError(f"无效风扇 PWM 参数: {value}")
            c_duty = self._parse_pwm_token(parts[0])
            g_duty = self._parse_pwm_token(parts[1]) if len(parts) == 2 else c_duty
            s_q = self.engine.ec.set_quiet_boost(0)
            step = self.fan_ctl.start_fixed(c_duty, g_duty, self.engine.ec)
            ok = step.ok or step.skipped
            if ok:
                log().info("风扇：固定 PWM cpu=%d gpu=%d", self.fan_ctl.fixed_cpu, self.fan_ctl.fixed_gpu)
            else:
                self.fan_ctl.stop(self.engine.ec)
                log().warning("风扇固定 PWM 失败：%s", step.detail)
            return self._publish({"ok": ok, "fan": f"pwm:{self.fan_ctl.fixed_cpu}",
                                  "fan_mode": self.fan_ctl.mode,
                                  "fan_manual": self.fan_ctl.status_dict(),
                                  "steps": [s_q.as_dict(), step.as_dict()]}, signal="__none__")

        if v not in self.FAN_MODES:
            raise ValueError(f"未知风扇模式: {value}")
        if self.fan_ctl.mode != "auto":
            self.fan_ctl.stop(self.engine.ec)
        perf, quiet = self.FAN_MODES[v]
        s_p = self.engine.ec.write_reg(0x0751, perf, verify=False)
        s_q = self.engine.ec.set_quiet_boost(quiet)
        ok = (s_p.ok or s_p.skipped) and (s_q.ok or s_q.skipped)
        if ok:
            log().info("风扇：%s（性能档 0x%02X，静音位 %d）", v, perf, quiet)
        else:
            log().warning("风扇 %s 写入失败：perf=%s quiet=%s", v, s_p.detail, s_q.detail)
        return self._publish({"ok": ok, "fan": v, "perf": f"0x{perf:02X}",
                              "steps": [s_p.as_dict(), s_q.as_dict()]}, signal="__none__")

    def GetFan(self) -> str:
        levels = self.engine.ec.fan_level() if self.engine.ec.available else {}
        out: dict[str, Any] = {
            "cpu_rpm": levels.get("cpu"),
            "gpu_rpm": levels.get("gpu"),
        }
        if self.fan_ctl.mode != "auto":
            out.update(self.fan_ctl.status_dict())
            if self.engine.ec.available:
                out.update(self.engine.ec.read_fan_pwm())
        return json.dumps(out, ensure_ascii=False)

    def _poll_fan_curve(self) -> bool:
        try:
            if self.fan_ctl.mode != "auto" and self.engine.ec.available:
                cpu_t, gpu_t = self._read_fan_temps()
                self.fan_ctl.tick(self.engine.ec, cpu_t, gpu_t)
        except Exception:  # noqa: BLE001
            log().exception("风扇曲线轮询异常")
        return True

    def _poll_fan_hint(self) -> bool:
        return True

    # ----------------------------------------------------------- history ---
    @staticmethod
    def _scan_proc_comms() -> set[str]:
        comms: set[str] = set()
        try:
            with os.scandir("/proc") as it:
                for ent in it:
                    if not ent.name.isdigit():
                        continue
                    try:
                        with open(f"/proc/{ent.name}/comm", encoding="utf-8", errors="ignore") as fh:
                            c = fh.read().strip().lower()
                            if c:
                                comms.add(c)
                    except OSError:
                        pass
        except OSError:
            pass
        return comms

    def _poll_proc_watcher(self) -> bool:
        """前台/后台进程感知自动切档（仅 auto 且插电时生效，不覆盖手动锁档与高温保护）。"""
        wcfg = self.cfg.section("watcher") or {}
        if not wcfg.get("enabled", False):
            return True
        if not self.engine.state.auto or self._thermal_prev_profile is not None:
            return True
        try:
            if not self.engine.detect.ac_online():
                if self._proc_prev_profile is not None:
                    self._proc_prev_profile = None
                return True
            raw_list = wcfg.get("game_procs") or ["gamethread"]
            targets = {str(p).strip().lower() for p in raw_list if str(p).strip()}
            comms = self._scan_proc_comms()
            matched = any(t in c for c in comms for t in targets)
            target_prof = str(wcfg.get("game_profile", "game"))
            cur_prof = self.engine.state.profile
            if matched and cur_prof != target_prof and self._proc_prev_profile is None:
                self._proc_prev_profile = cur_prof
                log().info("进程感知命中，自动切档 %s -> %s", cur_prof, target_prof)
                res = self.engine.apply(target_prof)
                self._maybe_mux(res, trigger="watcher")
                self._publish(res, trigger="watcher")
            elif not matched and self._proc_prev_profile is not None:
                prev = self._proc_prev_profile
                self._proc_prev_profile = None
                if cur_prof == target_prof:
                    log().info("目标进程已退出，恢复 %s", prev)
                    res = self.engine.apply(prev)
                    self._maybe_mux(res, trigger="watcher")
                    self._publish(res, trigger="watcher")
        except Exception:  # noqa: BLE001
            log().exception("进程感知切档异常")
        return True

    def _poll_history(self) -> bool:
        """每分钟记一条：功耗/温度/档位/EC 模式，供长期观察与故障回溯。"""
        if not self.cfg.get("general.history", True):
            return True
        try:
            import time as _t
            now = _t.time()
            e = None
            try:
                with open("/sys/class/powercap/intel-rapl:0/energy_uj", encoding="utf-8") as fh:
                    e = int(fh.read())
            except (OSError, ValueError):
                pass
            cpu_w = None
            if e is not None and self._hist_e is not None and now > self._hist_t:
                de = e - self._hist_e
                if de < 0:
                    de += 65532610987
                cpu_w = round(de / (now - self._hist_t) / 1e6, 2)
            self._hist_e, self._hist_t = e, now

            st = self.engine.status()
            rec = {
                "t": _t.strftime("%Y-%m-%dT%H:%M:%S"),
                "profile": st.get("profile"),
                "ec": ((st.get("ec") or {}).get("mode") or {}).get("label"),
                "ac": 1 if st.get("ac_online") else 0,
                "cpu_w": cpu_w,
                "dgpu_w": (st.get("dgpu") or {}).get("power_w"),
                "tctl": (st.get("thermals") or {}).get("cpu_Tctl"),
                "mhz": (st.get("cpu") or {}).get("cur_mhz"),
                "bat": (st.get("battery") or {}).get("capacity"),
                "mux": st.get("mux"),
            }
            path = str(state_dir(self.cfg) / "history.jsonl")
            try:
                if os.path.getsize(path) > 5 << 20:
                    os.replace(path, path + ".1")
            except OSError:
                pass
            with open(path, "a") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001
            log().exception("写历史失败")
        return True

    # ------------------------------------------------------------ start ----
    def run(self) -> int:
        if os.geteuid() != 0:
            log().error("jlpowerd 需要 root（要写 sysfs/EFI/EC）")
            return 1

        ok, msg = hardware_check(self.cfg)
        if not ok:
            log().error("拒绝启动——%s", msg)
            log().error("本程序只针对特定机型，不会在其他机器上做任何写入。"
                        "如确认无误，把 /etc/jlpower/jlpower.toml 的 [hardware] enforce 改成 false")
            return 0   # 返回 0 避免 systemd 反复重启
        Gio.bus_own_name(Gio.BusType.SYSTEM, BUS_NAME, Gio.BusNameOwnerFlags.NONE,
                         self._on_bus_acquired, None, self._on_name_lost)
        for ppd_name in (PPD_BUS_NAME, PPD_LEGACY_BUS_NAME):
            Gio.bus_own_name(
                Gio.BusType.SYSTEM,
                ppd_name,
                Gio.BusNameOwnerFlags.NONE,
                None,
                lambda _c, n: log().info("D-Bus 已注册 PowerProfiles 桥接：%s", n),
                lambda _c, n: log().warning("未能占用 %s（忽略，不影响 jlpowerd）", n),
            )

        # 启动时先等电源状态稳定，再决定套哪个档（开机瞬间 AC 可能还没就绪）
        try:
            prev = self.engine.detect.ac_online()
            for _ in range(10):
                time.sleep(1)
                cur = self.engine.detect.ac_online()
                if cur == prev and cur is not None:
                    break
                prev = cur
        except Exception:  # noqa: BLE001
            pass

        # 启动时按当前电源状态应用一次
        try:
            res = self.engine.apply_auto()
            self._last_ac = self.engine.detect.ac_online()
            self._write_hud()
            log().info("启动应用：%s", res.get("profile"))
        except Exception:  # noqa: BLE001
            log().exception("启动时应用 profile 失败")

        interval = int(self.cfg.get("general.poll_ms", 3000))
        fan_interval = int(self.cfg.get("fan.interval_ms", 1500))
        if self.cfg.get("fan.auto_curve", False):
            try:
                cpu_t, gpu_t = self._read_fan_temps()
                st_fan = self.fan_ctl.start_curve("curve", cpu_t, gpu_t, self.engine.ec)
                log().info("启动自动风扇曲线 %s：%s", self.fan_ctl.preset, st_fan.detail)
            except Exception:  # noqa: BLE001
                log().exception("启动自动风扇曲线失败")

        GLib.timeout_add(interval, self._poll_ac)
        GLib.timeout_add(interval, self._poll_ec_sync)
        GLib.timeout_add(interval, self._poll_gpu_guard)
        GLib.timeout_add(interval, self._poll_thermal)
        GLib.timeout_add(interval, self._poll_proc_watcher)
        GLib.timeout_add(fan_interval, self._poll_fan_curve)
        GLib.timeout_add_seconds(60, self._poll_history)

        for sig in (signal.SIGINT, signal.SIGTERM):
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, self._quit)

        log().info("jlpowerd 就绪")
        self.loop.run()
        return 0

    def _quit(self) -> bool:
        log().info("收到退出信号")
        if self.fan_ctl.mode != "auto" and self.engine.ec.available:
            self.fan_ctl.stop(self.engine.ec)
        self.loop.quit()
        return False


def main(argv: list[str] | None = None) -> int:
    argv = argv or sys.argv[1:]
    etc = None
    if "--etc" in argv:
        idx = argv.index("--etc")
        if idx + 1 >= len(argv):
            print("错误: --etc 需要指定目录路径", file=sys.stderr)
            return 2
        etc = argv[idx + 1]
    return Daemon(etc).run()


if __name__ == "__main__":
    raise SystemExit(main())
