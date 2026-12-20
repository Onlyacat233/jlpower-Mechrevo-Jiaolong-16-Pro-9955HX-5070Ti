"""蛟龙16 Pro (Uniwill EC) 自定义风扇曲线控制器。

参考 mechrevo-wujie14-ec (wujie_fand.py) 的插值 / 停转滞回 / 启动脉冲 / 变化率限制，
并适配本机实测确认的 Uniwill EC 控制通道：
  - 置 0x0751 bit6 (0x40) 进入 PWM 直控态（绝不置 0x0741 bit0，完整保留物理模式键）
  - 通过 \\_SB.AMW0.WMBC 写 0x1804 (CPU) / 0x1809 (GPU)，刻度 0-200（0 映射到 1 停转）
  - 初始切入 0x40 时 EC 会短暂回刷 200，控制器通过回读检测在下一拍自动纠正锁定
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any

from .core import Config, Step, clamp, log

FAN_PWM_MAX = 200
FAN_PWM_MIN_RUN = 40

PRESET_CURVES: dict[str, list[list[float]]] = {
    "quiet": [[48, 0], [56, 42], [65, 62], [75, 95], [84, 145], [90, 200]],
    "water": [[60, 0], [68, 42], [78, 70], [85, 130], [90, 200]],
    "balanced": [[45, 40], [58, 55], [68, 85], [78, 125], [85, 165], [90, 200]],
    "cool": [[45, 55], [58, 85], [68, 120], [78, 160], [85, 200]],
}


def normalize_points(points: list[Any]) -> list[list[float]]:
    """校验并按温度升序整理 [[temp_c, duty_0_200], ...] 曲线点。"""
    cleaned: list[list[float]] = []
    for item in points or []:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise ValueError(f"曲线点格式无效: {item!r}")
        t = float(item[0])
        p = float(clamp(int(round(float(item[1]))), 0, FAN_PWM_MAX))
        cleaned.append([t, p])
    if len(cleaned) < 2:
        raise ValueError("风扇曲线至少需要 2 个点")
    cleaned.sort(key=lambda pt: pt[0])
    return cleaned


def interpolate_pwm(temp: float, points: list[list[float]]) -> int:
    """分段线性插值计算目标 PWM (0-200)。"""
    if temp <= points[0][0]:
        return int(round(points[0][1]))
    if temp >= points[-1][0]:
        return int(round(points[-1][1]))
    for i in range(len(points) - 1):
        t0, p0 = points[i]
        t1, p1 = points[i + 1]
        if t0 <= temp <= t1:
            if t1 == t0:
                return int(round(p1))
            frac = (temp - t0) / (t1 - t0)
            return clamp(int(round(p0 + (p1 - p0) * frac)), 0, FAN_PWM_MAX)
    return int(round(points[-1][1]))


def parse_curve_spec(spec: str, cfg: Config) -> tuple[str, list[list[float]], list[list[float]]]:
    """解析 'curve' / 'curve:quiet' / 'curve:[[...]]' 为 (名称, cpu曲线, gpu曲线)。"""
    raw = spec.split(":", 1)[1].strip() if ":" in spec else ""
    fan_sec = cfg.section("fan")
    if raw.startswith("["):
        pts = normalize_points(json.loads(raw))
        return "custom", pts, pts

    preset = raw.lower() if raw else str(fan_sec.get("default_curve", "balanced")).lower()
    if raw:
        if preset in PRESET_CURVES:
            pts = normalize_points(PRESET_CURVES[preset])
            return preset, pts, pts
        cfg_curves = fan_sec.get("curves") or {}
        if preset in cfg_curves:
            c = cfg_curves[preset]
            if isinstance(c, dict):
                cpu_pts = normalize_points(c.get("cpu") or c.get("points") or PRESET_CURVES["balanced"])
                gpu_pts = normalize_points(c.get("gpu") or cpu_pts)
                return preset, cpu_pts, gpu_pts
            pts = normalize_points(c)
            return preset, pts, pts
        raise ValueError(f"未知风扇曲线预设: {preset}（可选：{', '.join(PRESET_CURVES)}）")

    cpu_raw = fan_sec.get("points") or PRESET_CURVES.get(preset, PRESET_CURVES["balanced"])
    gpu_raw = fan_sec.get("gpu_points") or cpu_raw
    return preset, normalize_points(cpu_raw), normalize_points(gpu_raw)


@dataclass
class ChannelState:
    running: bool = False
    pwm: int | None = None
    kick_until: float = 0.0


class FanCurveController:
    """支持固定 PWM 或温控曲线的 Uniwill 风扇控制器。"""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.mode: str = "auto"      # "auto" | "fixed" | "curve"
        self.preset: str = "auto"
        self.cpu_points: list[list[float]] = normalize_points(PRESET_CURVES["balanced"])
        self.gpu_points: list[list[float]] = normalize_points(PRESET_CURVES["balanced"])
        self.fixed_cpu: int = 0
        self.fixed_gpu: int = 0
        self.ch_cpu = ChannelState()
        self.ch_gpu = ChannelState()
        self.armed_at: float = 0.0
        self.last_written: tuple[int, int] | None = None
        self.last_verify_at: float = 0.0

    def reload_config(self, cfg: Config) -> None:
        self.cfg = cfg
        if self.mode == "curve" and self.preset != "custom":
            try:
                _, cpu_p, gpu_p = parse_curve_spec(f"curve:{self.preset}", cfg)
                self.cpu_points, self.gpu_points = cpu_p, gpu_p
            except ValueError:
                pass

    def _param(self, key: str, default: float) -> float:
        return float((self.cfg.section("fan") or {}).get(key, default))

    def status_dict(self) -> dict[str, Any]:
        return {
            "fan_mode": self.mode,
            "preset": self.preset if self.mode == "curve" else None,
            "target_cpu": self.ch_cpu.pwm if self.mode != "auto" else None,
            "target_gpu": self.ch_gpu.pwm if self.mode != "auto" else None,
            "points_cpu": self.cpu_points if self.mode == "curve" else None,
            "points_gpu": self.gpu_points if self.mode == "curve" else None,
        }

    def start_fixed(self, cpu_duty: int, gpu_duty: int | None, ec, now: float | None = None):
        t = time.monotonic() if now is None else now
        c = clamp(int(cpu_duty), 0, FAN_PWM_MAX)
        g = clamp(int(cpu_duty if gpu_duty is None else gpu_duty), 0, FAN_PWM_MAX)
        self.mode = "fixed"
        self.preset = f"pwm:{c}"
        self.fixed_cpu, self.fixed_gpu = c, g
        self.ch_cpu = ChannelState(running=c > 0, pwm=c)
        self.ch_gpu = ChannelState(running=g > 0, pwm=g)
        self.armed_at = t
        self.last_written = None
        step = ec.set_fan_pwm(c, g, force_rearm=True)
        if step.ok:
            self.last_written = (c, g)
        return step

    def start_curve(self, spec: str, cpu_temp: float | None, gpu_temp: float | None,
                    ec, now: float | None = None):
        t = time.monotonic() if now is None else now
        name, cpu_pts, gpu_pts = parse_curve_spec(spec, self.cfg)
        self.mode = "curve"
        self.preset = name
        self.cpu_points = cpu_pts
        self.gpu_points = gpu_pts
        self.ch_cpu = ChannelState()
        self.ch_gpu = ChannelState()
        self.armed_at = t
        self.last_written = None

        c_t, g_t = self._eval_targets(cpu_temp, gpu_temp, t, bypass_slew=True)
        step = ec.set_fan_pwm(c_t, g_t, force_rearm=True)
        if step.ok:
            self.last_written = (c_t, g_t)
        return step

    def stop(self, ec):
        was = self.mode
        self.mode = "auto"
        self.preset = "auto"
        self.last_written = None
        self.ch_cpu = ChannelState()
        self.ch_gpu = ChannelState()
        if was == "auto":
            return Step("EC.fan_pwm=auto", True, "未启用自定义风扇", skipped=True)
        return ec.set_fan_pwm_auto()

    def _compute_channel(self, ch: ChannelState, temp: float | None,
                         points: list[list[float]], now: float,
                         *, bypass_slew: bool = False) -> int:
        critical = self._param("critical_c", 92.0)
        if temp is None or temp >= critical:
            ch.running = True
            ch.pwm = FAN_PWM_MAX
            return FAN_PWM_MAX

        hyst = self._param("hysteresis_c", 4.0)
        min_pwm = int(self._param("min_pwm", FAN_PWM_MIN_RUN))
        kick_pwm = int(self._param("spinup_kick", 60))
        kick_hold = self._param("spinup_hold_s", 2.0)
        max_step = int(self._param("max_step", 15))
        zero_t = points[0][0] if points[0][1] == 0 else None

        was_stopped = (ch.pwm or 0) == 0
        if zero_t is not None:
            if not ch.running:
                if temp >= zero_t + hyst:
                    ch.running = True
                    ch.kick_until = now + kick_hold
                    tgt = max(interpolate_pwm(temp, points), kick_pwm)
                else:
                    tgt = 0
            else:
                if temp < zero_t:
                    ch.running = False
                    tgt = 0
                else:
                    tgt = interpolate_pwm(temp, points)
                    if now < ch.kick_until:
                        tgt = max(tgt, kick_pwm)
                    else:
                        tgt = max(tgt, min_pwm)
        else:
            ch.running = True
            tgt = max(interpolate_pwm(temp, points), min_pwm)

        # 仅在已在运转中平滑限速（从 0 起转直达 spinup_kick，避免卡在 <40 失速区）
        if not bypass_slew and not was_stopped and tgt > 0 and ch.pwm is not None:
            if abs(tgt - ch.pwm) > max_step:
                step = max_step if tgt > ch.pwm else -max_step
                tgt = clamp(ch.pwm + step, min_pwm, FAN_PWM_MAX)

        tgt = clamp(int(tgt), 0, FAN_PWM_MAX)
        ch.pwm = tgt
        return tgt

    def _eval_targets(self, cpu_temp: float | None, gpu_temp: float | None,
                      now: float, *, bypass_slew: bool = False) -> tuple[int, int]:
        if self.mode == "fixed":
            critical = self._param("critical_c", 92.0)
            if (cpu_temp is not None and cpu_temp >= critical) or (
                gpu_temp is not None and gpu_temp >= 87.0
            ):
                return FAN_PWM_MAX, FAN_PWM_MAX
            return self.fixed_cpu, self.fixed_gpu

        c = self._compute_channel(self.ch_cpu, cpu_temp, self.cpu_points, now, bypass_slew=bypass_slew)
        g_temp = gpu_temp if gpu_temp is not None else 0.0
        g = self._compute_channel(self.ch_gpu, g_temp, self.gpu_points, now, bypass_slew=bypass_slew)
        return c, g

    def tick(self, ec, cpu_temp: float | None, gpu_temp: float | None,
             now: float | None = None) -> dict[str, Any]:
        """周期刷新风扇 PWM；检测到物理键清掉 0x40 时主动交还给 EC。"""
        if self.mode == "auto" or not ec.available:
            return {"active": False}

        t = time.monotonic() if now is None else now
        cur_mode = ec.current_mode()
        val = cur_mode.get("value")
        # 物理键切换到 办公/均衡/狂暴 时会清掉 0x0751 bit6；若已切离自定义态，顺从物理键退出曲线
        if val is not None and not (int(val) & ec.BIT_FULL_FAN):
            if t - self.armed_at > 1.0:
                log().info("检测到物理键切换 EC 模式 (0x%02X)，退出自定义风扇%s", val, self.mode)
                self.mode = "auto"
                self.preset = "auto"
                self.last_written = None
                return {"active": False, "yielded": True}

        tgt_c, tgt_g = self._eval_targets(cpu_temp, gpu_temp, t)
        need_write = self.last_written != (tgt_c, tgt_g)
        # 切入 0x40 的前 5 秒及之后每 60 秒回读 0x1804/0x1809，防止 EC 初期爬坡覆写成 200
        if not need_write and ((t - self.armed_at) <= 5.0 or (t - self.last_verify_at) >= 60.0):
            hw = ec.read_fan_pwm()
            self.last_verify_at = t
            if hw.get("pwm_cpu") != tgt_c or hw.get("pwm_gpu") != tgt_g:
                need_write = True

        if need_write:
            st = ec.set_fan_pwm(tgt_c, tgt_g)
            if st.ok:
                self.last_written = (tgt_c, tgt_g)
                self.last_verify_at = t
            return {"active": True, "wrote": True, "ok": st.ok, "cpu": tgt_c, "gpu": tgt_g}
        return {"active": True, "wrote": False, "cpu": tgt_c, "gpu": tgt_g}


def build_ramfan1p5_entries(
    cpu_points: list[tuple[float, float]],
    gpu_points: list[tuple[float, float]],
    hyst_c: int = 3,
) -> list[tuple[int, int]]:
    """构造同方 RamFan1p5 (0x0F00..0x0F5F) 16 阶硬件风扇表写入序列。

    关键防坑（参考 open-revo fan_table.rs）：
    - 0x0F5F (ADDR_RAMFAN_TABLE_CTRL) 绝不能写 0，否则触发 EC 5000+ RPM 暴走保护；
      至少钳位到 0xA0 (160) 或 max_gpu_duty。
    - 硬件 duty 刻度为 0..200。
    """
    def _build_16(pts: list[tuple[float, float]]) -> tuple[list[int], list[int], list[int]]:
        up_t, dn_t, duties = [], [], []
        for i in range(16):
            temp_c = 35 + i * 4
            up_t.append(temp_c)
            dn_t.append(max(25, temp_c - hyst_c))
            if i == 0:
                duties.append(0)
            else:
                duties.append(clamp(interpolate_pwm(float(temp_c), pts), 0, FAN_PWM_MAX))
        return up_t, dn_t, duties

    c_up, c_dn, c_du = _build_16(cpu_points)
    g_up, g_dn, g_du = _build_16(gpu_points)
    entries: list[tuple[int, int]] = []
    for i in range(16):
        entries.append((0x0F00 + i, c_up[i]))
        entries.append((0x0F10 + i, c_dn[i]))
        entries.append((0x0F20 + i, c_du[i]))
        entries.append((0x0F30 + i, g_up[i]))
        entries.append((0x0F40 + i, g_dn[i]))
    for i in range(13):
        entries.append((0x0F50 + i, g_du[i]))
    max_gpu = max(g_du)
    ctrl_val = max(max_gpu, 0xA0)
    entries.append((0x0F5D, max_gpu))
    entries.append((0x0F5E, max_gpu))
    entries.append((0x0F5F, ctrl_val))
    return entries
