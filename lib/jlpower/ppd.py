"""KDE / UPower PowerProfiles D-Bus 桥接层。

将 org.freedesktop.UPower.PowerProfiles 与 net.hadess.PowerProfiles
映射到 jlpower 的场景档位，消除 KDE 电池面板对 power-profiles-daemon 的提示。
"""

from __future__ import annotations

from typing import Any

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

from .core import log  # noqa: E402
from .iface import (  # noqa: E402
    PPD_IFACE,
    PPD_LEGACY_IFACE,
    PPD_LEGACY_OBJ_PATH,
    PPD_OBJ_PATH,
    ppd_xml,
)

PPD_PROFILE_ORDER = ("power-saver", "balanced", "performance")

_JLPOWER_TO_PPD = {
    "battery": "power-saver",
    "silent": "power-saver",
    "office": "balanced",
    "present": "balanced",
    "dorm": "power-saver",
    "dorm_game": "balanced",
    "unlimited": "performance",
    "game": "performance",
    "ai": "performance",
}


def jlpower_to_ppd(profile: str | None) -> str:
    return _JLPOWER_TO_PPD.get(str(profile or ""), "balanced")


def ppd_to_jlpower(ppd_profile: str, ac_online: bool | None) -> str:
    if ppd_profile == "power-saver":
        return "silent" if ac_online is True else "battery"
    if ppd_profile == "balanced":
        return "office"
    if ppd_profile == "performance":
        return "game"
    raise ValueError(f"未知 PowerProfiles 档位: {ppd_profile}")


class PowerProfilesBridge:
    """把标准 PowerProfiles D-Bus 接口桥接到 jlpowerd。"""

    def __init__(self, daemon: Any):
        self.daemon = daemon
        self._conn: Gio.DBusConnection | None = None
        self._battery_aware: bool = True
        self._next_cookie: int = 1
        self._holds: dict[int, dict[str, str]] = {}
        self._last_active: str | None = None
        self._nodes = {
            PPD_IFACE: Gio.DBusNodeInfo.new_for_xml(ppd_xml(PPD_IFACE)),
            PPD_LEGACY_IFACE: Gio.DBusNodeInfo.new_for_xml(ppd_xml(PPD_LEGACY_IFACE)),
        }

    def register(self, conn: Gio.DBusConnection) -> None:
        self._conn = conn
        for obj_path, iface_name in (
            (PPD_OBJ_PATH, PPD_IFACE),
            (PPD_LEGACY_OBJ_PATH, PPD_LEGACY_IFACE),
        ):
            conn.register_object(
                obj_path,
                self._nodes[iface_name].interfaces[0],
                self._on_method,
                self._get_property,
                self._set_property,
            )
        self._last_active = self.active_profile()

    def active_profile(self) -> str:
        return jlpower_to_ppd(getattr(self.daemon.engine.state, "profile", "office"))

    def _profiles_variant(self) -> GLib.Variant:
        items = [
            {
                "Profile": GLib.Variant("s", p),
                "Driver": GLib.Variant("s", "jlpower"),
            }
            for p in PPD_PROFILE_ORDER
        ]
        return GLib.Variant("aa{sv}", items)

    def _holds_variant(self) -> GLib.Variant:
        items = [
            {
                "Profile": GLib.Variant("s", h["profile"]),
                "Reason": GLib.Variant("s", h["reason"]),
                "ApplicationId": GLib.Variant("s", h["application_id"]),
            }
            for h in self._holds.values()
        ]
        return GLib.Variant("aa{sv}", items)

    def _apply_ppd_profile(self, ppd_profile: str) -> None:
        if ppd_profile not in PPD_PROFILE_ORDER:
            raise ValueError(f"无效档位: {ppd_profile}")
        cur_jl = getattr(self.daemon.engine.state, "profile", "office")
        if jlpower_to_ppd(cur_jl) == ppd_profile:
            return
        ac_online = self.daemon.engine.detect.ac_online()
        target = ppd_to_jlpower(ppd_profile, ac_online)
        log().info("PowerProfiles 请求切档：%s -> jlpower %s", ppd_profile, target)
        self.daemon.apply_from_ppd(target)

    def _get_property(self, conn, sender, path, iface, prop) -> GLib.Variant | None:
        if prop == "ActiveProfile":
            return GLib.Variant("s", self.active_profile())
        if prop == "PerformanceInhibited":
            return GLib.Variant("s", "")
        if prop == "PerformanceDegraded":
            return GLib.Variant("s", "")
        if prop == "Profiles":
            return self._profiles_variant()
        if prop == "Actions":
            return GLib.Variant("as", [])
        if prop == "ActiveProfileHolds":
            return self._holds_variant()
        if prop == "Version":
            return GLib.Variant("s", "0.23-jlpower")
        if prop == "BatteryAware":
            return GLib.Variant("b", self._battery_aware)
        return None

    def _set_property(self, conn, sender, path, iface, prop, value: GLib.Variant) -> bool:
        if prop == "ActiveProfile":
            req = str(value.unpack())
            try:
                self._apply_ppd_profile(req)
            except Exception:  # noqa: BLE001
                log().exception("PowerProfiles 设置 ActiveProfile=%s 失败", req)
                return False
            return True
        if prop == "BatteryAware":
            self._battery_aware = bool(value.unpack())
            self._emit_properties_changed({"BatteryAware": GLib.Variant("b", self._battery_aware)})
            return True
        return False

    def _on_method(self, conn, sender, path, iface, method, params, invocation) -> None:
        try:
            args = params.unpack()
        except Exception:  # noqa: BLE001
            args = ()
        try:
            if method == "HoldProfile":
                profile, reason, app_id = str(args[0]), str(args[1]), str(args[2])
                if profile not in PPD_PROFILE_ORDER:
                    invocation.return_dbus_error(
                        "org.freedesktop.DBus.Error.InvalidArgs",
                        f"Unknown profile: {profile}",
                    )
                    return
                cookie = self._next_cookie
                self._next_cookie += 1
                self._holds[cookie] = {
                    "profile": profile,
                    "reason": reason,
                    "application_id": app_id,
                }
                self._emit_properties_changed({"ActiveProfileHolds": self._holds_variant()})
                invocation.return_value(GLib.Variant("(u)", (cookie,)))
                return
            if method == "ReleaseProfile":
                cookie = int(args[0])
                removed = self._holds.pop(cookie, None)
                if removed is None:
                    invocation.return_dbus_error(
                        "org.freedesktop.DBus.Error.InvalidArgs",
                        f"Unknown hold cookie: {cookie}",
                    )
                    return
                self._emit_properties_changed({"ActiveProfileHolds": self._holds_variant()})
                self._emit_signal("ProfileReleased", GLib.Variant("(u)", (cookie,)))
                invocation.return_value(None)
                return
            if method == "SetActionEnabled":
                invocation.return_value(None)
                return
            invocation.return_dbus_error(
                "org.freedesktop.DBus.Error.UnknownMethod",
                f"Unknown method: {method}",
            )
        except Exception as exc:  # noqa: BLE001
            log().exception("PowerProfiles 方法 %s 失败", method)
            invocation.return_dbus_error("org.freedesktop.DBus.Error.Failed", str(exc))

    def _emit_signal(self, signal_name: str, variant: GLib.Variant) -> None:
        if self._conn is None:
            return
        for obj_path, iface_name in (
            (PPD_OBJ_PATH, PPD_IFACE),
            (PPD_LEGACY_OBJ_PATH, PPD_LEGACY_IFACE),
        ):
            self._conn.emit_signal(None, obj_path, iface_name, signal_name, variant)

    def _emit_properties_changed(self, changed: dict[str, GLib.Variant]) -> None:
        if self._conn is None or not changed:
            return
        for obj_path, iface_name in (
            (PPD_OBJ_PATH, PPD_IFACE),
            (PPD_LEGACY_OBJ_PATH, PPD_LEGACY_IFACE),
        ):
            self._conn.emit_signal(
                None,
                obj_path,
                "org.freedesktop.DBus.Properties",
                "PropertiesChanged",
                GLib.Variant("(sa{sv}as)", (iface_name, changed, [])),
            )

    def notify_profile_changed(self) -> None:
        cur = self.active_profile()
        if cur != self._last_active:
            self._last_active = cur
            self._emit_properties_changed({"ActiveProfile": GLib.Variant("s", cur)})
