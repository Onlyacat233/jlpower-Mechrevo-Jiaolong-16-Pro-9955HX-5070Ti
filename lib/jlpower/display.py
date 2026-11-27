"""显示刷新率控制（在**用户会话**里执行）。

daemon 是 root 且受 ProtectHome 限制，不能直接跑 kscreen-doctor，
所以刷新率由客户端（CLI / 会话转发器）在用户态应用，
daemon 只在 ProfileChanged 里下发期望值。
"""

from __future__ import annotations

import json
import subprocess

MODES = ("2560x1600@300", "2560x1600@240", "2560x1600@60")


def _ks(*args: str) -> str:
    try:
        return subprocess.run(["kscreen-doctor", *args],
                              capture_output=True, text=True, timeout=8).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def list_modes() -> list[dict]:
    try:
        d = json.loads(_ks("-j") or "{}")
    except json.JSONDecodeError:
        return []
    for o in d.get("outputs", []):
        out_name = o.get("name", "")
        if out_name.startswith("eDP") and o.get("connected", True):
            cur = o.get("currentModeId")
            modes = o.get("modes", [])
            cur_mode = next((m for m in modes if m.get("id") == cur), None)
            res_prefix = str(cur_mode.get("name", "")).split("@")[0] if cur_mode else "2560x1600"
            return [{"output": out_name, "name": m.get("name"),
                     "hz": round(float(m.get("refreshRate", 0))),
                     "current": m.get("id") == cur}
                    for m in modes
                    if str(m.get("name", "")).startswith(res_prefix + "@")]
    return []


def current_hz() -> int | None:
    for m in list_modes():
        if m["current"]:
            return m["hz"]
    return None


def set_refresh(hz: int) -> tuple[bool, str]:
    """切到最接近 hz 的可用刷新率。必须在用户会话里调用。"""
    modes = list_modes()
    if not modes:
        return False, "拿不到显示模式（不在 Wayland 会话里？）"
    best = min(modes, key=lambda m: abs(m["hz"] - hz))
    if best["current"]:
        return True, f"已经是 {best['hz']}Hz"
    _ks(f"output.{best['output']}.mode.{best['name']}")
    now = current_hz()
    if now == best["hz"]:
        return True, f"已切到 {best['hz']}Hz（目标 {hz}Hz）"
    return False, f"切换后读回 {now}Hz（目标 {best['hz']}Hz）"
