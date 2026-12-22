"""D-Bus 异步桥。

把 ``jlpower.client.Client`` 的阻塞调用统一放到后台 ``QThread`` 中执行，
主线程只收发 Qt 信号，绝不阻塞 Qt 事件循环。

约束（与 ``docs/09-控制面板设计方案.md`` 对齐）：

* 只允许调用 ``org.jlpower.Control`` 的真实方法（见 ``ALLOWED_METHODS``）；
* 统一复用 ``jlpower.client.Client`` / ``DaemonUnavailable``；
* 监听 ``ProfileChanged`` / ``MuxChangePending`` 信号；
* daemon 离线时只更新状态并发出 ``connection_changed(False, ...)``，
  不弹窗、不进入重试死循环。
"""

from __future__ import annotations

import json
import sys
import traceback
from typing import Any, Callable

from PySide6.QtCore import QObject, QThread, QTimer, Signal, Slot

# ------------------------------------------------------------ D-Bus 导入 ----
try:
    from jlpower.client import Client, DaemonUnavailable

    _CLIENT_IMPORT_ERROR: str | None = None
except Exception as exc:  # noqa: BLE001 - 缺 gi / 路径错误时也要能启动界面
    Client = None  # type: ignore[assignment]

    class DaemonUnavailable(RuntimeError):  # type: ignore[no-redef]
        pass

    _CLIENT_IMPORT_ERROR = f"{type(exc).__name__}: {exc}"

try:
    import gi

    gi.require_version("Gio", "2.0")
    gi.require_version("GLib", "2.0")
    from gi.repository import Gio, GLib

    _GLIB_IMPORT_ERROR: str | None = None
except Exception as exc:  # noqa: BLE001
    Gio = None  # type: ignore[assignment]
    GLib = None  # type: ignore[assignment]
    _GLIB_IMPORT_ERROR = f"{type(exc).__name__}: {exc}"

try:
    from jlpower.iface import BUS_NAME
except Exception:  # noqa: BLE001
    BUS_NAME = "org.jlpower"

# ------------------------------------------------------ 方法白名单 ----
NOARG_METHODS: frozenset[str] = frozenset(
    {
        "ApplyAuto",
        "Restore",
        "GetStatus",
        "GetMux",
        "RestoreMux",
        "GetFan",
        "Reapply",
        "MuxSnapshot",
        "MuxDiff",
        "Reload",
        "GetSmuCo",
    }
)
STR_ARG_METHODS: frozenset[str] = frozenset(
    {
        "SetProfile",
        "SetMux",
        "SetFan",
        "SetKbd",
        "SetAuxSwitch",
        "SetCurveShaper",
        "SetEcUnlock",
    }
)
INT_ARG_METHODS: frozenset[str] = frozenset({"SetBatteryLimit"})
ALLOWED_METHODS: frozenset[str] = NOARG_METHODS | STR_ARG_METHODS | INT_ARG_METHODS

_OFFLINE_MESSAGE = "守护进程未连接"
_POLL_OK_MS = 3000
_POLL_OFFLINE_MS = 8000
_GLIB_PUMP_MS = 120
_DAEMON_BUS_TIMEOUT_MS = 800


def validate_call(method: Any, arg: Any = None) -> str | None:
    """校验方法名与参数类型；合法返回 ``None``，否则返回中文错误。"""
    if not isinstance(method, str) or method not in ALLOWED_METHODS:
        return f"不支持的方法：{method!r}"
    if method in NOARG_METHODS:
        if arg is not None:
            return f"{method} 不接受参数"
        return None
    if method in STR_ARG_METHODS:
        if not isinstance(arg, str):
            return f"{method} 需要字符串参数"
        return None
    # INT_ARG_METHODS
    if isinstance(arg, bool) or arg is None:
        return f"{method} 需要整型参数"
    if isinstance(arg, int):
        return None
    if isinstance(arg, str):
        try:
            int(arg)
        except ValueError:
            return f"{method} 需要整型参数"
        return None
    return f"{method} 需要整型参数"


def _system_bus_has_owner() -> bool:
    """快速检查系统总线上是否存在 ``org.jlpower``（不调用 Control 方法）。"""
    if Gio is None or GLib is None:
        return False
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        res = bus.call_sync(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "NameHasOwner",
            GLib.Variant("(s)", (BUS_NAME,)),
            GLib.VariantType.new("(b)"),
            Gio.DBusCallFlags.NONE,
            _DAEMON_BUS_TIMEOUT_MS,
            None,
        )
        return bool(res.unpack()[0])
    except Exception:  # noqa: BLE001 - 没有系统总线时按离线处理
        return False


def _parse_json_payload(payload: Any) -> Any:
    if isinstance(payload, (bytes, bytearray)):
        try:
            payload = payload.decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            return payload
    if isinstance(payload, str):
        try:
            return json.loads(payload)
        except (TypeError, ValueError):
            return payload
    return payload


class _BridgeWorker(QObject):
    """常驻后台线程的工作对象：持有 Client、轮询状态、订阅信号。"""

    status_updated = Signal(dict)
    profile_changed = Signal(dict)
    mux_change_pending = Signal(str, str)
    connection_changed = Signal(bool, str)
    call_result = Signal(int, bool, object, str)

    def __init__(
        self,
        client_factory: Callable[[], Any] | None,
        bus_check: Callable[[], bool] | None = None,
    ) -> None:
        super().__init__()
        self._client_factory = client_factory
        self._bus_check = bus_check or _system_bus_has_owner
        self._client: Any = None
        self._client_error: str = _CLIENT_IMPORT_ERROR or ""
        self._subscribed = False
        self._stopping = False
        self._online = False
        self._last_conn: tuple[bool, str] | None = None
        self._last_profile_key: tuple[str, str] | None = None
        self._poll_timer: QTimer | None = None
        self._glib_timer: QTimer | None = None

    # ---------------------------------------------------------- 生命周期 ----
    @Slot()
    def start(self) -> None:
        if self._poll_timer is None:
            self._poll_timer = QTimer()
            self._poll_timer.setSingleShot(True)
            self._poll_timer.timeout.connect(self._tick)
        if self._glib_timer is None:
            self._glib_timer = QTimer()
            self._glib_timer.setInterval(_GLIB_PUMP_MS)
            self._glib_timer.timeout.connect(self._pump_glib)
            self._glib_timer.start()
        self._schedule(0)

    @Slot()
    def shutdown(self) -> None:
        self._stopping = True
        for timer in (self._poll_timer, self._glib_timer):
            if timer is not None:
                try:
                    timer.stop()
                except Exception:  # noqa: BLE001
                    pass
        self._client = None

    # ---------------------------------------------------------- 定时器 ----
    def _schedule(self, delay_ms: int) -> None:
        if self._stopping or self._poll_timer is None:
            return
        try:
            self._poll_timer.start(max(0, int(delay_ms)))
        except Exception:  # noqa: BLE001
            pass

    @Slot()
    def request_refresh(self) -> None:
        self._schedule(0)

    def _pump_glib(self) -> None:
        """驱动 GLib 主上下文，让 GDBusProxy 的 g-signal 回调得以派发。"""
        if GLib is None or self._stopping:
            return
        try:
            ctx = GLib.MainContext.default()
            for _ in range(16):
                if not ctx.pending():
                    break
                ctx.iteration(False)
        except Exception:  # noqa: BLE001
            pass

    # ---------------------------------------------------------- 客户端 ----
    def _ensure_client(self) -> Any:
        if self._client is not None:
            return self._client
        if self._client_factory is None:
            self._client_error = _CLIENT_IMPORT_ERROR or "无法加载 jlpower.client"
            return None
        try:
            self._client = self._client_factory()
        except Exception as exc:  # noqa: BLE001
            self._client_error = f"无法创建 D-Bus 客户端：{type(exc).__name__}: {exc}"
            self._client = None
        return self._client

    def _ensure_subscribed(self, client: Any) -> None:
        if self._subscribed or client is None:
            return
        try:
            client.on_signal("ProfileChanged", self._on_profile_signal)
            client.on_signal("MuxChangePending", self._on_mux_signal)
            self._subscribed = True
        except Exception:  # noqa: BLE001 - 订阅失败时由轮询兜底
            self._subscribed = False

    # ---------------------------------------------------------- D-Bus 信号 ----
    def _on_profile_signal(self, payload: Any) -> None:
        data = _parse_json_payload(payload)
        if isinstance(data, dict):
            profile = data.get("profile")
            if isinstance(profile, str) and profile and data.get("ok", True) is not False:
                label = data.get("label") or data.get("profile_label") or ""
                self._last_profile_key = (profile, str(label))
            self.profile_changed.emit(data)
        else:
            self.profile_changed.emit({"raw": payload})
        self._schedule(50)

    def _on_mux_signal(self, current: Any, wanted: Any) -> None:
        self.mux_change_pending.emit(str(current or ""), str(wanted or ""))
        self._schedule(50)

    # ---------------------------------------------------------- 连接状态 ----
    def _set_online(self, online: bool, message: str = "") -> None:
        online = bool(online)
        detail = "" if online else (message or _OFFLINE_MESSAGE)
        key = (online, detail)
        self._online = online
        if key == self._last_conn:
            return
        self._last_conn = key
        self.connection_changed.emit(online, "" if online else detail)

    # ---------------------------------------------------------- 调用实现 ----
    def _call(self, client: Any, method: str, arg: Any) -> tuple[bool, Any, str, bool]:
        """返回 ``(ok, payload, error, daemon_down)``。"""
        try:
            if method in INT_ARG_METHODS:
                try:
                    value = int(arg)
                except (TypeError, ValueError):
                    return False, None, f"{method} 需要整型参数", False
                result = self._call_int(client, method, value)
            elif method in NOARG_METHODS:
                result = client.call(method)
            else:
                result = client.call(method, str(arg))
            return True, result, "", False
        except DaemonUnavailable as exc:
            return False, None, str(exc) or _OFFLINE_MESSAGE, True
        except Exception as exc:  # noqa: BLE001
            return False, None, f"{type(exc).__name__}: {exc}", False

    @staticmethod
    def _call_int(client: Any, method: str, value: int) -> Any:
        """``SetBatteryLimit(i)`` 需要整型签名；Client.call 只打包 (s)，这里走同一 proxy。"""
        if Gio is None or GLib is None:
            raise DaemonUnavailable(_GLIB_IMPORT_ERROR or "缺少 python-gi")
        params = GLib.Variant("(i)", (int(value),))
        try:
            res = client.proxy.call_sync(
                method, params, Gio.DBusCallFlags.NONE, client.timeout, None
            )
        except GLib.Error as exc:
            msg = exc.message or ""
            raise DaemonUnavailable(f"{method} 失败: {msg}") from exc
        payload = res.unpack()[0] if res is not None else None
        return _parse_json_payload(payload)

    # ---------------------------------------------------------- 轮询 ----
    def _tick(self) -> None:
        if self._stopping:
            return
        if not self._bus_check():
            self._set_online(False, _OFFLINE_MESSAGE)
            self.status_updated.emit({})
            self._schedule(_POLL_OFFLINE_MS)
            return
        client = self._ensure_client()
        if client is None:
            self._set_online(False, self._client_error or _OFFLINE_MESSAGE)
            self.status_updated.emit({})
            self._schedule(_POLL_OFFLINE_MS)
            return
        self._ensure_subscribed(client)
        ok, payload, error, _down = self._call(client, "GetStatus", None)
        if ok and isinstance(payload, dict):
            self._set_online(True)
            self.status_updated.emit(payload)
            self._track_profile(payload)
            self._schedule(_POLL_OK_MS)
        else:
            self._set_online(False, error or _OFFLINE_MESSAGE)
            self.status_updated.emit({})
            self._schedule(_POLL_OFFLINE_MS)

    def _track_profile(self, status: dict[str, Any]) -> None:
        profile = status.get("profile")
        if not isinstance(profile, str) or not profile:
            return
        key = (profile, str(status.get("profile_label") or ""))
        if self._last_profile_key is None:
            self._last_profile_key = key
        elif key != self._last_profile_key:
            self._last_profile_key = key
            self.profile_changed.emit(
                {"profile": profile, "label": key[1], "source": "poll"}
            )

    # ---------------------------------------------------------- 调用入口 ----
    @Slot(int, str, object)
    def handle_call(self, req_id: int, method: str, arg: Any) -> None:
        if self._stopping:
            self.call_result.emit(req_id, False, None, "已停止")
            return
        if not self._bus_check():
            self._set_online(False, _OFFLINE_MESSAGE)
            self.call_result.emit(req_id, False, None, _OFFLINE_MESSAGE)
            self._schedule(_POLL_OFFLINE_MS)
            return
        client = self._ensure_client()
        if client is None:
            message = self._client_error or _OFFLINE_MESSAGE
            self._set_online(False, message)
            self.call_result.emit(req_id, False, None, message)
            self._schedule(_POLL_OFFLINE_MS)
            return
        self._ensure_subscribed(client)
        ok, payload, error, down = self._call(client, method, arg)
        if ok:
            if not self._online:
                self._set_online(True)
            self.call_result.emit(req_id, True, payload, "")
            self._schedule(30)
        else:
            if down:
                self._set_online(False, error or _OFFLINE_MESSAGE)
                self._schedule(_POLL_OFFLINE_MS)
            self.call_result.emit(req_id, False, None, error)
            # 失败后尽快刷新一次状态，避免顶部栏停留在旧数据
            if not down:
                self._schedule(200)


class DbusBridge(QObject):
    """主线程门面：线程安全的异步调用 + Qt 信号转发。"""

    status_updated = Signal(dict)
    profile_changed = Signal(dict)
    mux_change_pending = Signal(str, str)
    connection_changed = Signal(bool, str)

    _request_call = Signal(int, str, object)
    _request_refresh = Signal()
    _request_stop = Signal()

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        client_factory: Callable[[], Any] | None = None,
        bus_check: Callable[[], bool] | None = None,
    ) -> None:
        super().__init__(parent)
        self._pending: dict[
            int,
            tuple[Callable[[Any], None] | None, Callable[[str], None] | None],
        ] = {}
        self._next_id = 1
        self._online = False

        self._thread = QThread(self)
        self._thread.setObjectName("jlpower-dbus")
        self._worker = _BridgeWorker(
            client_factory if client_factory is not None else Client,
            bus_check=bus_check,
        )
        self._worker.moveToThread(self._thread)

        self._thread.started.connect(self._worker.start)
        self._request_call.connect(self._worker.handle_call)
        self._request_refresh.connect(self._worker.request_refresh)
        self._request_stop.connect(self._worker.shutdown)

        self._worker.status_updated.connect(self._on_worker_status)
        self._worker.profile_changed.connect(self._on_worker_profile)
        self._worker.mux_change_pending.connect(self._on_worker_mux)
        self._worker.connection_changed.connect(self._on_worker_connection)
        self._worker.call_result.connect(self._on_call_result)

    # ---------------------------------------------------------- 属性 ----
    @property
    def online(self) -> bool:
        return self._online

    @property
    def thread(self) -> QThread:
        return self._thread

    # ---------------------------------------------------------- 启停 ----
    def start(self) -> None:
        if not self._thread.isRunning():
            self._thread.start()

    def stop(self) -> None:
        if self._thread.isRunning():
            self._request_stop.emit()
            self._thread.quit()
            if not self._thread.wait(2500):
                self._request_stop.emit()
                if not self._thread.wait(2500):
                    print(
                        "jlpower-gui: D-Bus 后台线程未能及时退出，强制结束。",
                        file=sys.stderr,
                    )
                    self._thread.terminate()
                    self._thread.wait(500)
        callbacks = list(self._pending.values())
        self._pending.clear()
        for _cb, err_cb in callbacks:
            if err_cb is not None:
                try:
                    err_cb("已退出")
                except Exception:  # noqa: BLE001
                    traceback.print_exc()

    # ---------------------------------------------------------- 调用 ----
    def call_async(
        self,
        method: str,
        arg: Any = None,
        callback: Callable[[Any], None] | None = None,
        err_callback: Callable[[str], None] | None = None,
    ) -> int:
        """异步调用白名单方法；回调在 Qt 主线程执行。返回请求 id（失败为 -1）。"""
        error = validate_call(method, arg)
        if error is not None:
            if err_callback is not None:
                QTimer.singleShot(0, lambda: err_callback(error))
            return -1
        if method in INT_ARG_METHODS and isinstance(arg, str):
            arg = int(arg)
        if not self._thread.isRunning():
            message = "D-Bus 后台线程未启动"
            if err_callback is not None:
                QTimer.singleShot(0, lambda: err_callback(message))
            return -1
        req_id = self._next_id
        self._next_id += 1
        self._pending[req_id] = (callback, err_callback)
        self._request_call.emit(req_id, method, arg)
        return req_id

    def refresh_status(self) -> None:
        if self._thread.isRunning():
            self._request_refresh.emit()

    # ---------------------------------------------------------- 转发 ----
    @Slot(dict)
    def _on_worker_status(self, status: dict) -> None:
        self.status_updated.emit(status)

    @Slot(dict)
    def _on_worker_profile(self, data: dict) -> None:
        self.profile_changed.emit(data)

    @Slot(str, str)
    def _on_worker_mux(self, current: str, wanted: str) -> None:
        self.mux_change_pending.emit(current, wanted)

    @Slot(bool, str)
    def _on_worker_connection(self, online: bool, message: str) -> None:
        self._online = online
        self.connection_changed.emit(online, message)

    @Slot(int, bool, object, str)
    def _on_call_result(
        self, req_id: int, ok: bool, payload: Any, error: str
    ) -> None:
        callback, err_callback = self._pending.pop(req_id, (None, None))
        if ok:
            if callback is not None:
                try:
                    callback(payload)
                except Exception:  # noqa: BLE001
                    traceback.print_exc()
        elif err_callback is not None:
            try:
                err_callback(error)
            except Exception:  # noqa: BLE001
                traceback.print_exc()

    # ---------------------------------------------------------- 便捷封装 ----
    def status(self, callback=None, err_callback=None) -> int:
        return self.call_async("GetStatus", None, callback, err_callback)

    def set_profile(self, name: str, callback=None, err_callback=None) -> int:
        return self.call_async("SetProfile", str(name), callback, err_callback)

    def apply_auto(self, callback=None, err_callback=None) -> int:
        return self.call_async("ApplyAuto", None, callback, err_callback)

    def restore(self, callback=None, err_callback=None) -> int:
        return self.call_async("Restore", None, callback, err_callback)

    def get_mux(self, callback=None, err_callback=None) -> int:
        return self.call_async("GetMux", None, callback, err_callback)

    def set_mux(self, mode: str, callback=None, err_callback=None) -> int:
        return self.call_async("SetMux", str(mode), callback, err_callback)

    def restore_mux(self, callback=None, err_callback=None) -> int:
        return self.call_async("RestoreMux", None, callback, err_callback)

    def get_fan(self, callback=None, err_callback=None) -> int:
        return self.call_async("GetFan", None, callback, err_callback)

    def set_fan(self, value: str | int, callback=None, err_callback=None) -> int:
        return self.call_async("SetFan", str(value), callback, err_callback)

    def reapply(self, callback=None, err_callback=None) -> int:
        return self.call_async("Reapply", None, callback, err_callback)

    def mux_snapshot(self, callback=None, err_callback=None) -> int:
        return self.call_async("MuxSnapshot", None, callback, err_callback)

    def mux_diff(self, callback=None, err_callback=None) -> int:
        return self.call_async("MuxDiff", None, callback, err_callback)

    def reload(self, callback=None, err_callback=None) -> int:
        return self.call_async("Reload", None, callback, err_callback)

    def set_kbd(self, spec: str, callback=None, err_callback=None) -> int:
        return self.call_async("SetKbd", str(spec), callback, err_callback)

    def set_battery_limit(self, pct: int, callback=None, err_callback=None) -> int:
        return self.call_async("SetBatteryLimit", int(pct), callback, err_callback)

    def set_aux_switch(self, spec: str, callback=None, err_callback=None) -> int:
        return self.call_async("SetAuxSwitch", str(spec), callback, err_callback)

    def get_smu_co(self, callback=None, err_callback=None) -> int:
        return self.call_async("GetSmuCo", None, callback, err_callback)

    def set_curve_shaper(self, spec: str, callback=None, err_callback=None) -> int:
        return self.call_async("SetCurveShaper", str(spec), callback, err_callback)

    def set_ec_unlock(self, spec: str, callback=None, err_callback=None) -> int:
        return self.call_async("SetEcUnlock", str(spec), callback, err_callback)
