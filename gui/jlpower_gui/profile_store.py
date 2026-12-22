"""profiles.toml 的只读解析、局部原子更新与提权写入。

* 读取顺序：``JLPOWER_PROFILES`` → ``$JLPOWER_ETC/profiles.toml`` → ``/etc/jlpower/profiles.toml``
  → 仓库 ``etc/profiles.toml``；
* 写入目标：``JLPOWER_PROFILES`` → ``$JLPOWER_ETC/profiles.toml`` → ``/etc/jlpower/profiles.toml``；
* 更新采用「按行局部替换」：只改动目标档位的指定键，保留注释、键顺序与其他档位；
* 写入先尝试同目录临时文件 + ``os.replace`` 原子替换；无权限时通过 ``pkexec``
  调用 root 侧 Python 辅助脚本做同样的原子替换（前端不直接以 root 运行）。
"""

from __future__ import annotations

import errno
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal

# ---------------------------------------------------------------- 档位常量 ----
PROFILE_ORDER = (
    "game",
    "ai",
    "office",
    "present",
    "dorm",
    "dorm_game",
    "unlimited",
    "silent",
    "battery",
)

DEFAULT_PROFILE_DEFS: dict[str, dict[str, Any]] = {
    "game": {
        "label": "游戏 / 重载",
        "desc": "独显直连 + 狂暴 + 满 TGP。插电打 3A / 竞技网游。",
    },
    "ai": {
        "label": "AI / 渲染",
        "desc": "dGPU V/F 曲线降压超频，CPU 降功耗让出热 / 电预算。",
    },
    "office": {
        "label": "插电办公",
        "desc": "写代码 / 编译 / 多开，性能够用，功耗和噪音收敛。",
    },
    "present": {
        "label": "会议 / 演示",
        "desc": "外接 HDMI 或投影，低噪、稳定、不降频。",
    },
    "dorm": {
        "label": "宿舍日常",
        "desc": "宿舍 700W 限电防跳闸：整机墙上 ≤85W。",
    },
    "dorm_game": {
        "label": "宿舍游戏",
        "desc": "宿舍 700W 限电开黑：整机墙上 ≤145W。",
    },
    "unlimited": {
        "label": "极限解锁",
        "desc": "无任何功耗 / 频率限制，用于解热能力极限测试。",
    },
    "silent": {
        "label": "夜深静音",
        "desc": "看片 / 写作，风扇压到最低，温度优先。",
    },
    "battery": {
        "label": "拔电续航",
        "desc": "混合模式核显出图、dGPU 休眠，4c/8t 甜点频率。",
    },
}

EC_PERF_LABELS = {"office": "办公", "balanced": "均衡", "beast": "狂暴"}

#: 传入 ``update_profile_text`` / ``save_profile_updates`` 表示删除该键
REMOVE = object()


class ProfileStoreError(RuntimeError):
    """profiles.toml 结构不符合预期或无法生成合法内容。"""


@dataclass
class SaveResult:
    ok: bool
    path: Path
    message: str
    used_pkexec: bool = False


# ---------------------------------------------------------------- 路径 ----
def _etc_profiles_path() -> Path:
    etc = os.environ.get("JLPOWER_ETC")
    if etc:
        return Path(etc).expanduser() / "profiles.toml"
    return Path("/etc/jlpower/profiles.toml")


def profile_target_path() -> Path:
    """写入目标（与 jlpowerd 实际读取的配置目录保持一致）。"""
    override = os.environ.get("JLPOWER_PROFILES")
    if override:
        return Path(override).expanduser()
    return _etc_profiles_path()


def profile_candidates() -> list[Path]:
    """profiles.toml 候选路径（按优先级去重）。"""
    candidates: list[Path] = []
    override = os.environ.get("JLPOWER_PROFILES")
    if override:
        candidates.append(Path(override).expanduser())
    candidates.append(_etc_profiles_path())
    candidates.append(Path("/etc/jlpower/profiles.toml"))
    # gui/jlpower_gui/profile_store.py -> 仓库根目录/etc/profiles.toml
    candidates.append(Path(__file__).resolve().parents[2] / "etc" / "profiles.toml")
    unique: list[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        key = str(candidate)
        if key not in seen:
            seen.add(key)
            unique.append(candidate)
    return unique


def main_config_path() -> Path:
    """jlpower.toml 写入目标（``JLPOWER_CONFIG`` / ``JLPOWER_ETC`` / ``/etc/jlpower``）。"""
    override = os.environ.get("JLPOWER_CONFIG")
    if override:
        return Path(override).expanduser()
    etc = os.environ.get("JLPOWER_ETC")
    if etc:
        return Path(etc).expanduser() / "jlpower.toml"
    return Path("/etc/jlpower/jlpower.toml")


def main_config_candidates() -> list[Path]:
    candidates: list[Path] = []
    override = os.environ.get("JLPOWER_CONFIG")
    if override:
        candidates.append(Path(override).expanduser())
    candidates.append(main_config_path())
    candidates.append(Path("/etc/jlpower/jlpower.toml"))
    # gui/jlpower_gui/profile_store.py -> 仓库根目录/etc/jlpower.toml
    candidates.append(Path(__file__).resolve().parents[2] / "etc" / "jlpower.toml")
    unique: list[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        key = str(candidate)
        if key not in seen:
            seen.add(key)
            unique.append(candidate)
    return unique


def load_main_config() -> tuple[dict[str, Any], Path | None, str | None]:
    """读取 jlpower.toml；用于只读展示与编辑 ``[watcher]``。"""
    last_error: str | None = None
    for path in main_config_candidates():
        try:
            with open(path, "rb") as fh:
                data = tomllib.load(fh)
        except OSError:
            continue
        except (tomllib.TOMLDecodeError, ValueError) as exc:
            last_error = f"{path}: {exc}"
            continue
        if isinstance(data, dict):
            return data, path, None
    return {}, None, last_error or "未找到 jlpower.toml"


# ---------------------------------------------------------------- 读取 ----
def default_profile_defs() -> list[tuple[str, dict[str, Any]]]:
    return [(name, dict(DEFAULT_PROFILE_DEFS[name])) for name in PROFILE_ORDER]


def load_profile_defs() -> tuple[list[tuple[str, dict[str, Any]]], Path | None, str | None]:
    """读取档位定义；全部失败时返回内置 8 档兜底与错误信息。"""
    last_error: str | None = None
    for path in profile_candidates():
        try:
            with open(path, "rb") as fh:
                data = tomllib.load(fh)
        except OSError:
            continue
        except (tomllib.TOMLDecodeError, ValueError) as exc:
            last_error = f"{path}: {exc}"
            continue
        profiles = data.get("profiles") if isinstance(data, dict) else None
        if not isinstance(profiles, dict) or not profiles:
            last_error = f"{path}: 缺少 [profiles] 表"
            continue
        names = [name for name in PROFILE_ORDER if name in profiles]
        names += [name for name in profiles if name not in PROFILE_ORDER]
        defs: list[tuple[str, dict[str, Any]]] = []
        for name in names:
            profile = profiles.get(name)
            if isinstance(profile, dict):
                defs.append((name, dict(profile)))
        if defs:
            return defs, path, None
    return default_profile_defs(), None, last_error or "未找到可用的 profiles.toml"


def profile_tags(profile: dict[str, Any]) -> list[str]:
    """档位卡片上的紧凑标签：刷新率 + 功耗 / 显卡标签。"""
    tags: list[str] = []

    def _as_int(value: Any) -> int | None:
        if isinstance(value, bool) or value is None:
            return None
        if isinstance(value, (int, float)):
            return int(value)
        if isinstance(value, str):
            try:
                return int(float(value))
            except ValueError:
                return None
        return None

    refresh = _as_int(profile.get("refresh_hz"))
    if refresh:
        tags.append(f"{refresh}Hz")

    has_power_tag = False
    ppt = profile.get("cpu_ppt")
    if isinstance(ppt, dict):
        stapm = _as_int(ppt.get("stapm"))
        if stapm is not None:
            tags.append(f"CPU {stapm}W")
            has_power_tag = True

    core_max = _as_int(profile.get("dgpu_core_max"))
    if core_max:
        tags.append(f"GPU {core_max}MHz")

    ctgp = _as_int(profile.get("ctgp_offset"))
    if ctgp is not None and ctgp > 0:
        tags.append(f"cTGP +{ctgp}W")
        has_power_tag = True

    dgpu_pl = _as_int(profile.get("dgpu_power_limit"))
    if dgpu_pl is not None and dgpu_pl > 0:
        tags.append(f"GPU {dgpu_pl}W")
        has_power_tag = True

    if not has_power_tag:
        ec_perf = profile.get("ec_perf")
        if isinstance(ec_perf, str) and ec_perf in EC_PERF_LABELS:
            tags.append(f"EC {EC_PERF_LABELS[ec_perf]}")
    return tags


# ------------------------------------------------------------ TOML 序列化 ----
_BARE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _toml_key(key: str) -> str:
    key = str(key)
    return key if _BARE_KEY_RE.match(key) else json.dumps(key, ensure_ascii=False)


def format_toml_value(value: Any) -> str:
    """把 Python 值格式化为一行的 TOML 值（支持内联表 / 嵌套数组）。"""
    if value is None:
        raise TypeError("TOML 不支持 None；删除键请使用 REMOVE")
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError("TOML 不支持 NaN / Inf")
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(format_toml_value(item) for item in value) + "]"
    if isinstance(value, Mapping):
        items = ", ".join(
            f"{_toml_key(str(k))} = {format_toml_value(v)}" for k, v in value.items()
        )
        return "{ " + items + " }"
    raise TypeError(f"无法序列化为 TOML: {type(value).__name__}")


# ------------------------------------------------------------ 文本级更新 ----
_SECTION_RE = re.compile(r"^\s*\[profiles\.([A-Za-z0-9_-]+)\]\s*(?:#.*)?$")
_ANY_TABLE_RE = re.compile(r"^\s*\[")
_KEY_LINE_RE = re.compile(r"^\s*([A-Za-z0-9_-]+)\s*=")


def _split_inline_comment(line: str) -> tuple[str, str]:
    """拆出行尾注释（忽略引号字符串里的 #）。返回 ``(代码部分, 注释部分)``。"""
    quote: str | None = None
    escaped = False
    for index, char in enumerate(line):
        if escaped:
            escaped = False
            continue
        if char == "\\" and quote == '"':
            escaped = True
            continue
        if char in ('"', "'"):
            if quote is None:
                quote = char
            elif quote == char:
                quote = None
        elif char == "#" and quote is None:
            return line[:index], line[index:]
    return line, ""


def _line_ending(line: str) -> str:
    stripped = line.rstrip("\r\n")
    return line[len(stripped) :] or "\n"


def _find_section(lines: list[str], table_name: str) -> tuple[int, int]:
    """返回 ``[table_name]`` 段的 ``(header_index, section_end)``。"""
    header_re = re.compile(r"^\s*\[" + re.escape(table_name) + r"\]\s*(?:#.*)?$")
    header_index = -1
    for index, line in enumerate(lines):
        if header_re.match(line.rstrip("\r\n")):
            header_index = index
            break
    if header_index < 0:
        raise ProfileStoreError(f"配置中不存在 [{table_name}]")
    end = len(lines)
    for index in range(header_index + 1, len(lines)):
        stripped = lines[index].lstrip()
        if _ANY_TABLE_RE.match(lines[index]) and not stripped.startswith("#"):
            end = index
            break
    return header_index, end


def update_section_text(
    text: str,
    table_name: str,
    updates: Mapping[str, Any],
) -> str:
    """局部更新 ``[table_name]`` 下的若干键，保留注释与其它的行。"""
    lines = text.splitlines(keepends=True)
    header_index, section_end = _find_section(lines, table_name)

    # 先定位已有的键行
    key_positions: dict[str, int] = {}
    for index in range(header_index + 1, section_end):
        match = _KEY_LINE_RE.match(lines[index])
        if match:
            key = match.group(1)
            if key not in key_positions:
                key_positions[key] = index

    inserts: list[str] = []
    for key, value in updates.items():
        if key not in key_positions:
            if value is REMOVE:
                continue
            try:
                formatted = format_toml_value(value)
            except (TypeError, ValueError) as exc:
                raise ProfileStoreError(f"无法序列化字段 {key}: {exc}") from exc
            inserts.append(f"{_toml_key(key)} = {formatted}\n")
            continue

        line_index = key_positions[key]
        old_line = lines[line_index]
        if value is REMOVE:
            lines[line_index] = ""
            continue
        try:
            formatted = format_toml_value(value)
        except (TypeError, ValueError) as exc:
            raise ProfileStoreError(f"无法序列化字段 {key}: {exc}") from exc
        _code, comment = _split_inline_comment(old_line.rstrip("\r\n"))
        new_line = f"{_toml_key(key)} = {formatted}"
        if comment:
            new_line += "  " + comment
        lines[line_index] = new_line + _line_ending(old_line)

    if inserts:
        # 插到段尾的空行之前，保持段落整洁
        insert_at = section_end
        while insert_at > header_index + 1 and lines[insert_at - 1].strip() == "":
            insert_at -= 1
        lines[insert_at:insert_at] = inserts

    return "".join(lines)


def update_profile_text(
    text: str,
    profile_name: str,
    updates: Mapping[str, Any],
) -> str:
    """局部更新 ``[profiles.<name>]`` 下的若干键，保留注释与其它的行。"""
    return update_section_text(text, f"profiles.{profile_name}", updates)


# ------------------------------------------------------------ 原子写入 ----
def _is_permission_error(exc: OSError) -> bool:
    return isinstance(exc, PermissionError) or exc.errno in (
        errno.EACCES,
        errno.EPERM,
        errno.EROFS,
        errno.ENOENT,
    )


def _atomic_write_text(target: Path, text: str) -> None:
    directory = target.parent
    directory.mkdir(parents=True, exist_ok=True)
    try:
        mode = target.stat().st_mode & 0o777
    except OSError:
        mode = 0o644
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=str(directory)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, target)
        try:
            dir_fd = os.open(str(directory), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


#: 由 pkexec 以 root 身份执行的原子替换脚本（argv: src dst）
_PKEXEC_WRITE_SCRIPT = r"""
import os, shutil, sys, tempfile
src, dst = sys.argv[1], sys.argv[2]
directory = os.path.dirname(dst) or "."
os.makedirs(directory, exist_ok=True)
fd, tmp = tempfile.mkstemp(prefix=".profiles.toml.", suffix=".tmp", dir=directory)
try:
    with os.fdopen(fd, "wb") as out, open(src, "rb") as inp:
        shutil.copyfileobj(inp, out)
        out.flush()
        os.fsync(out.fileno())
    os.chmod(tmp, 0o644)
    os.replace(tmp, dst)
    dfd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)
except BaseException:
    try:
        os.unlink(tmp)
    except OSError:
        pass
    raise
"""


def _default_pkexec_runner(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=120)


def _base_text_for_write(
    target: Path,
    base_path: Path | None,
    fallback_paths: list[Path] | None = None,
) -> str:
    if target.exists():
        return target.read_text(encoding="utf-8")
    candidates: list[Path] = []
    if base_path is not None:
        candidates.append(base_path)
    candidates.extend(fallback_paths if fallback_paths is not None else profile_candidates())
    for candidate in candidates:
        try:
            if candidate.exists():
                return candidate.read_text(encoding="utf-8")
        except OSError:
            continue
    raise FileNotFoundError(f"找不到基准配置文件：{target}")


def _toml_table(parsed: Any, table_name: str) -> Any:
    current = parsed
    for part in table_name.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def save_section_updates(
    table_name: str,
    updates: Mapping[str, Any],
    *,
    target_path: Path | str | None = None,
    base_path: Path | str | None = None,
    fallback_paths: list[Path] | None = None,
    runner: Callable[[list[str]], Any] | None = None,
) -> SaveResult:
    """把 ``[table_name]`` 下的字段更新原子写入 TOML；无权限时自动走 pkexec。"""
    target = (
        Path(target_path).expanduser()
        if target_path is not None
        else profile_target_path()
    )
    base = Path(base_path).expanduser() if base_path is not None else None
    try:
        base_text = _base_text_for_write(target, base, fallback_paths)
    except OSError as exc:
        return SaveResult(False, target, f"读取基准配置失败：{exc}")
    try:
        new_text = update_section_text(base_text, table_name, updates)
    except ProfileStoreError as exc:
        return SaveResult(False, target, str(exc))
    try:
        parsed = tomllib.loads(new_text)
    except tomllib.TOMLDecodeError as exc:
        return SaveResult(False, target, f"生成的内容不是合法 TOML：{exc}")
    if not isinstance(_toml_table(parsed, table_name), dict):
        return SaveResult(False, target, f"生成的内容缺少 [{table_name}]")

    try:
        _atomic_write_text(target, new_text)
        return SaveResult(True, target, f"已保存到 {target}", False)
    except OSError as exc:
        if not _is_permission_error(exc):
            return SaveResult(False, target, f"写入 {target} 失败：{exc}")

    # 无写权限：由 pkexec 以 root 身份执行同样的原子替换
    src_name: str | None = None
    try:
        fd, src_name = tempfile.mkstemp(prefix="jlpower-profiles-", suffix=".toml")
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(new_text)
            fh.flush()
            os.fsync(fh.fileno())
        cmd = [
            "pkexec",
            sys.executable,
            "-c",
            _PKEXEC_WRITE_SCRIPT,
            src_name,
            str(target),
        ]
        try:
            proc = (runner or _default_pkexec_runner)(cmd)
        except FileNotFoundError:
            return SaveResult(False, target, "未找到 pkexec，无法提权保存", True)
        except subprocess.TimeoutExpired:
            return SaveResult(False, target, "pkexec 提权保存超时（可能等待授权弹窗）", True)
        except OSError as exc:
            return SaveResult(False, target, f"调用 pkexec 失败：{exc}", True)
        returncode = int(getattr(proc, "returncode", 1))
        if returncode == 0:
            return SaveResult(
                True, target, f"已通过 pkexec 原子保存到 {target}", True
            )
        stderr = str(getattr(proc, "stderr", "") or "").strip()
        stdout = str(getattr(proc, "stdout", "") or "").strip()
        detail = (stderr or stdout).splitlines()[-1] if (stderr or stdout) else ""
        if returncode in (126, 127):
            reason = "授权被取消，或系统缺少 pkexec / polkit 鉴权代理"
        else:
            reason = detail or "未知错误"
        return SaveResult(
            False, target, f"提权保存失败（pkexec 退出码 {returncode}）：{reason}", True
        )
    finally:
        if src_name is not None:
            try:
                os.unlink(src_name)
            except OSError:
                pass


def save_profile_updates(
    profile_name: str,
    updates: Mapping[str, Any],
    *,
    target_path: Path | str | None = None,
    base_path: Path | str | None = None,
    runner: Callable[[list[str]], Any] | None = None,
) -> SaveResult:
    """把档位字段更新原子写入 profiles.toml；无权限时自动走 pkexec。"""
    return save_section_updates(
        f"profiles.{profile_name}",
        updates,
        target_path=target_path,
        base_path=base_path,
        fallback_paths=profile_candidates(),
        runner=runner,
    )


# ------------------------------------------------------------ 异步保存 ----
class _SaveRunnable(QRunnable):
    def __init__(
        self,
        dispatcher: "ProfileSaveDispatcher",
        profile_name: str,
        updates: dict[str, Any],
        target_path: str | None,
        base_path: str | None,
    ) -> None:
        super().__init__()
        self._dispatcher = dispatcher
        self._profile_name = profile_name
        self._updates = updates
        self._target_path = target_path
        self._base_path = base_path

    def run(self) -> None:
        try:
            result = save_profile_updates(
                self._profile_name,
                self._updates,
                target_path=self._target_path,
                base_path=self._base_path,
            )
        except Exception as exc:  # noqa: BLE001
            target = (
                Path(self._target_path)
                if self._target_path
                else profile_target_path()
            )
            result = SaveResult(False, target, f"{type(exc).__name__}: {exc}")
        try:
            self._dispatcher.finished.emit(result)
        except RuntimeError:
            pass


class ProfileSaveDispatcher(QObject):
    """在 QThreadPool 中执行保存 + pkexec，回调通过 ``finished`` 回到主线程。"""

    finished = Signal(object)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)

    def save(
        self,
        profile_name: str,
        updates: Mapping[str, Any],
        *,
        target_path: Path | str | None = None,
        base_path: Path | str | None = None,
        runner: Callable[[list[str]], Any] | None = None,
    ) -> None:
        if runner is not None:
            # 测试注入同步 runner 时直接在当前线程执行，保持可测试性
            def _run() -> None:
                try:
                    result = save_profile_updates(
                        profile_name,
                        dict(updates),
                        target_path=target_path,
                        base_path=base_path,
                        runner=runner,
                    )
                except Exception as exc:  # noqa: BLE001
                    target = (
                        Path(target_path) if target_path else profile_target_path()
                    )
                    result = SaveResult(False, target, f"{type(exc).__name__}: {exc}")
                self.finished.emit(result)

            _run()
            return
        QThreadPool.globalInstance().start(
            _SaveRunnable(
                self,
                profile_name,
                dict(updates),
                str(target_path) if target_path is not None else None,
                str(base_path) if base_path is not None else None,
            )
        )


class _SectionSaveRunnable(QRunnable):
    def __init__(
        self,
        dispatcher: "SectionSaveDispatcher",
        table_name: str,
        updates: dict[str, Any],
        target_path: str | None,
        base_path: str | None,
        fallback_paths: list[str] | None,
    ) -> None:
        super().__init__()
        self._dispatcher = dispatcher
        self._table_name = table_name
        self._updates = updates
        self._target_path = target_path
        self._base_path = base_path
        self._fallback_paths = fallback_paths

    def run(self) -> None:
        try:
            result = save_section_updates(
                self._table_name,
                self._updates,
                target_path=self._target_path,
                base_path=self._base_path,
                fallback_paths=(
                    [Path(item) for item in self._fallback_paths]
                    if self._fallback_paths is not None
                    else None
                ),
            )
        except Exception as exc:  # noqa: BLE001
            target = (
                Path(self._target_path)
                if self._target_path
                else profile_target_path()
            )
            result = SaveResult(False, target, f"{type(exc).__name__}: {exc}")
        try:
            self._dispatcher.finished.emit(result)
        except RuntimeError:
            pass


class SectionSaveDispatcher(QObject):
    """通用 TOML 段保存分发器（用于 ``[watcher]`` 等 jlpower.toml 编辑）。"""

    finished = Signal(object)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)

    def save(
        self,
        table_name: str,
        updates: Mapping[str, Any],
        *,
        target_path: Path | str | None = None,
        base_path: Path | str | None = None,
        fallback_paths: list[Path] | None = None,
        runner: Callable[[list[str]], Any] | None = None,
    ) -> None:
        if runner is not None:
            try:
                result = save_section_updates(
                    table_name,
                    dict(updates),
                    target_path=target_path,
                    base_path=base_path,
                    fallback_paths=fallback_paths,
                    runner=runner,
                )
            except Exception as exc:  # noqa: BLE001
                target = Path(target_path) if target_path else profile_target_path()
                result = SaveResult(False, target, f"{type(exc).__name__}: {exc}")
            self.finished.emit(result)
            return
        QThreadPool.globalInstance().start(
            _SectionSaveRunnable(
                self,
                table_name,
                dict(updates),
                str(target_path) if target_path is not None else None,
                str(base_path) if base_path is not None else None,
                [str(path) for path in fallback_paths]
                if fallback_paths is not None
                else None,
            )
        )
