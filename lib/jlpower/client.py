"""D-Bus 客户端：CLI 与托盘共用。"""

from __future__ import annotations

import json
import time
from typing import Any

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

from .iface import BUS_NAME, IFACE, OBJ_PATH, XML  # noqa: E402


class DaemonUnavailable(RuntimeError):
    pass


class Client:
    def __init__(self, timeout_ms: int = 30000):
        self.timeout = timeout_ms
        self._proxy: Gio.DBusProxy | None = None
        self._iface = Gio.DBusNodeInfo.new_for_xml(XML).interfaces[0]

    # ------------------------------------------------------------ proxy ----
    @property
    def proxy(self) -> Gio.DBusProxy:
        if self._proxy is None:
            try:
                bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
                self._proxy = Gio.DBusProxy.new_sync(
                    bus, Gio.DBusProxyFlags.NONE, self._iface,
                    BUS_NAME, OBJ_PATH, IFACE, None)
            except GLib.Error as exc:
                raise DaemonUnavailable(f"连不上系统总线: {exc.message}") from exc
        return self._proxy

    def available(self) -> bool:
        try:
            self.proxy
            r = self.call("GetMux")
            return bool(r)
        except (DaemonUnavailable, GLib.Error, KeyError):
            return False

    # ------------------------------------------------------------- call ----
    def call(self, method: str, arg: str | None = None) -> Any:
        params = GLib.Variant("(s)", (arg,)) if arg is not None else None
        deadline = time.monotonic() + 4.0
        while True:
            try:
                res = self.proxy.call_sync(method, params, Gio.DBusCallFlags.NONE,
                                           self.timeout, None)
                break
            except GLib.Error as exc:
                msg = exc.message or ""
                if ("ServiceUnknown" in msg or "NameHasNoOwner" in msg) and time.monotonic() < deadline:
                    self._proxy = None
                    time.sleep(0.25)
                    continue
                hint = "（守护进程可能仍在后台执行）" if "Timed out" in msg else ""
                raise DaemonUnavailable(f"{method} 失败: {msg}{hint}") from exc
        if res is None:
            return None
        payload = res.unpack()[0]
        try:
            return json.loads(payload)
        except (TypeError, json.JSONDecodeError):
            return payload

    # ------------------------------------------------------- convenience ---
    def status(self) -> dict[str, Any]:
        return self.call("GetStatus")

    def set_profile(self, name: str) -> dict[str, Any]:
        return self.call("SetProfile", name)

    def set_fan(self, value: str | int) -> dict[str, Any]:
        return self.call("SetFan", str(value))

    def get_fan(self) -> dict[str, Any]:
        return self.call("GetFan")

    def set_mux(self, mode: str) -> dict[str, Any]:
        return self.call("SetMux", mode)

    def reapply(self) -> dict[str, Any]:
        return self.call("Reapply")

    def mux_snapshot(self) -> dict[str, Any]:
        return self.call("MuxSnapshot")

    def mux_diff(self) -> dict[str, Any]:
        return self.call("MuxDiff")

    def restore_mux(self) -> dict[str, Any]:
        return self.call("RestoreMux")

    def auto(self) -> dict[str, Any]:
        return self.call("ApplyAuto")

    def restore(self) -> dict[str, Any]:
        return self.call("Restore")

    def reload(self) -> dict[str, Any]:
        return self.call("Reload")

    def set_kbd(self, spec: str) -> dict[str, Any]:
        return self.call("SetKbd", spec)

    def set_battery_limit(self, pct: int) -> dict[str, Any]:
        return self.call("SetBatteryLimit", int(pct))

    def set_aux_switch(self, spec: str) -> dict[str, Any]:
        return self.call("SetAuxSwitch", spec)

    def smu_co(self) -> dict[str, Any]:
        return self.call("GetSmuCo")

    def set_curve_shaper(self, spec: str) -> dict[str, Any]:
        return self.call("SetCurveShaper", spec)

    def set_ec_unlock(self, spec: str) -> dict[str, Any]:
        return self.call("SetEcUnlock", spec)

    def on_signal(self, name: str, cb) -> int:
        return self.proxy.connect(f"g-signal", self._wrap(name, cb))

    @staticmethod
    def _wrap(name: str, cb):
        def handler(_proxy, _sender, signal_name, params):
            if signal_name == name:
                cb(*params.unpack())
        return handler
