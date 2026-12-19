"""配置、日志、状态、通用工具。"""

from __future__ import annotations

import json
import logging
import re
import os
import sys
import time
import tomllib
from dataclasses import dataclass, field
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

ETC_DIR = Path(os.environ.get("JLPOWER_ETC", "/etc/jlpower"))
LIB_DIR = Path(__file__).resolve().parent


# ---------------------------------------------------------------- logging ----
class _Formatter(logging.Formatter):
    def format(self, rec: logging.LogRecord) -> str:
        rec.asctime_ = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(rec.created))
        return f"{rec.asctime_} {rec.levelname:<7} {rec.name:<18} {rec.getMessage()}"


def setup_logging(log_file: str | None, level: int = logging.INFO, quiet: bool = False) -> logging.Logger:
    root = logging.getLogger("jlpower")
    root.setLevel(level)
    root.handlers.clear()
    fmt = _Formatter()

    if not quiet:
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(fmt)
        root.addHandler(sh)

    if log_file:
        try:
            Path(log_file).parent.mkdir(parents=True, exist_ok=True)
            fh = RotatingFileHandler(log_file, maxBytes=2 << 20, backupCount=3, encoding="utf-8")
            fh.setFormatter(fmt)
            root.addHandler(fh)
        except OSError:
            pass
    return root


def log() -> logging.Logger:
    return logging.getLogger("jlpower")


# ----------------------------------------------------------------- config ----
@dataclass
class Config:
    main: dict[str, Any]
    profiles: dict[str, dict[str, Any]]
    path: str = ""

    # -- 便捷访问 ---------------------------------------------------------
    def section(self, name: str) -> dict[str, Any]:
        return self.main.get(name, {}) or {}

    def get(self, dotted: str, default: Any = None) -> Any:
        node: Any = self.main
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    @property
    def profile_names(self) -> list[str]:
        return list(self.profiles)

    def profile(self, name: str) -> dict[str, Any]:
        if name not in self.profiles:
            raise KeyError(f"未定义的 profile: {name}（可选：{', '.join(self.profiles)}）")
        p = dict(self.profiles[name])
        p.setdefault("name", name)
        return p


def _read_toml(path: Path) -> dict[str, Any]:
    with open(path, "rb") as fh:
        return tomllib.load(fh)


def load_config(etc_dir: Path | None = None) -> Config:
    etc = Path(etc_dir or ETC_DIR)
    main_path = etc / "jlpower.toml"
    prof_path = etc / "profiles.toml"
    if not main_path.exists():
        raise FileNotFoundError(f"缺少主配置 {main_path}")
    main = _read_toml(main_path)
    profiles: dict[str, dict[str, Any]] = {}
    if prof_path.exists():
        profiles = dict(_read_toml(prof_path).get("profiles", {}))
    return Config(main=main, profiles=profiles, path=str(main_path))


# ------------------------------------------------------------- sysfs io ------
def read_text(path: str | Path) -> str:
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        return fh.read().strip()


def write_text(path: str | Path, value: Any) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(str(value))


@dataclass
class Step:
    """一个可执行动作的结果。"""
    name: str
    ok: bool
    detail: str = ""
    skipped: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "ok": self.ok, "detail": self.detail, "skipped": self.skipped}


# ------------------------------------------------------------------ state ----
def _fallback_dir(preferred: str) -> Path:
    """优先用系统目录；非 root 无权限时退到安全的用户临时目录，root 直接失败。"""
    p = Path(preferred)
    try:
        p.mkdir(parents=True, exist_ok=True)
        return p
    except OSError:
        if os.geteuid() == 0:
            raise
        import tempfile
        alt = Path(tempfile.gettempdir()) / f"jlpower-{os.getuid()}" / p.name
        if alt.is_symlink():
            raise PermissionError(f"不安全的符号链接: {alt}")
        alt.mkdir(parents=True, exist_ok=True, mode=0o700)
        if alt.stat().st_uid != os.getuid():
            raise PermissionError(f"目录属主不匹配: {alt}")
        return alt


def state_dir(cfg: Config) -> Path:
    return _fallback_dir(os.environ.get("JLPOWER_STATE")
                         or cfg.get("general.state_dir", "/var/lib/jlpower"))


def run_dir(cfg: Config) -> Path:
    return _fallback_dir(os.environ.get("JLPOWER_RUN")
                         or cfg.get("general.run_dir", "/run/jlpower"))


@dataclass
class State:
    profile: str = ""
    applied: bool = True
    ppt_modified: bool = False
    vf_modified: bool = False
    auto: bool = True
    ac_online: bool | None = None
    mux_actual: str = "unknown"
    mux_pending: str = ""
    steps: list[dict[str, Any]] = field(default_factory=list)
    updated: float = 0.0
    version: str = ""

    def save(self, cfg: Config) -> None:
        self.updated = time.time()
        target = run_dir(cfg) / "state.json"
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.__dict__, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(target)

    @classmethod
    def load(cls, cfg: Config) -> "State":
        p = run_dir(cfg) / "state.json"
        st = cls(version="")
        if p.exists():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                for k, v in data.items():
                    if hasattr(st, k):
                        setattr(st, k, v)
            except (OSError, json.JSONDecodeError):
                pass
        return st


# -------------------------------------------------------------- hardware ---
def dmi(field: str) -> str:
    try:
        return read_text(f"/sys/class/dmi/id/{field}")
    except OSError:
        return ""


def hardware_check(cfg: "Config") -> tuple[bool, str]:
    """确认当前机器就是目标机器。

    没有这道门禁，把硬盘插到别的电脑上时 daemon 会照样启动，
    并往那台机器的 CPU/EC/GPU 写入 —— 这是真实发生过的事故。
    """
    if not cfg.get("hardware.enforce", True):
        return True, "硬件校验未启用（不推荐）"

    actual = {
        "vendor": dmi("sys_vendor"),
        "product": dmi("product_name"),
        "board": dmi("board_name"),
        "bios": dmi("bios_version"),
    }
    rules = [
        ("vendor", cfg.get("hardware.vendor", ""), True),
        ("product", cfg.get("hardware.product_contains", ""), False),
        ("board", cfg.get("hardware.board_contains", ""), False),
    ]
    for key, want, exact in rules:
        if not want:
            continue
        got = actual[key]
        ok = (got == want) if exact else (want.lower() in got.lower())
        if not ok:
            return False, (f"机型不匹配：期望 hardware.{key}="
                           f"{'==' if exact else '包含'} {want!r}，实际 {got!r}\n"
                           f"  实际机器：{actual['vendor']} / {actual['product']} / {actual['board']}")
    return True, f"{actual['vendor']} / {actual['product']} / {actual['board']}"


# ----------------------------------------------------------------- helpers ---
def clamp(v: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, v))


def parse_hex_response(text: str) -> int | None:
    """解析 acpi_call 的返回值。

    /proc/acpi/call 返回的是一段带 NUL 终止符的字符串，样式很杂：
      "0xa0\x00"                 整数返回值
      "0x0\x00"                  方法无返回值
      "Error: AE_NOT_FOUND\x00"  失败
    所以用正则捞第一个十六进制数，而不是要求整串都干净。
    """
    t = (text or "").replace("\x00", "").strip().strip('"').strip()
    if not t:
        return None
    if t.lower().startswith("error"):
        raise RuntimeError(t)
    m = re.search(r"0[xX]([0-9a-fA-F]+)", t)
    if m:
        return int(m.group(1), 16)
    m = re.search(r"-?\d+", t)
    if m:
        return int(m.group(0))
    return None
