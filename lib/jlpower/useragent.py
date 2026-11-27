"""jlpower-user —— 会话总线上的转发器。

为什么需要它：
  KWin 脚本的 callDBus 只能走**用户会话总线**，而 jlpowerd 在**系统总线**上（要 root）。
  这个进程挂在会话总线，把调用转给系统总线上的 daemon。

这样全局快捷键才能真正落到 daemon 上。
"""

from __future__ import annotations

import json
import sys
import threading
from typing import Any

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

from . import display  # noqa: E402
from .client import Client, DaemonUnavailable  # noqa: E402

BUS_NAME = "org.jlpower.User"
OBJ_PATH = "/org/jlpower/User"
IFACE = "org.jlpower.User"

XML = f"""<node>
  <interface name="{IFACE}">
    <method name="SetProfile">
      <arg type="s" direction="in"  name="name"/>
      <arg type="s" direction="out" name="json"/>
    </method>
    <method name="ApplyAuto">
      <arg type="s" direction="out" name="json"/>
    </method>
    <method name="SetMux">
      <arg type="s" direction="in"  name="mode"/>
      <arg type="s" direction="out" name="json"/>
    </method>
    <method name="RestoreMux">
      <arg type="s" direction="out" name="json"/>
    </method>
    <method name="GetStatus">
      <arg type="s" direction="out" name="json"/>
    </method>
  </interface>
</node>"""


class UserAgent:
    def __init__(self) -> None:
        self.client = Client()
        self.node = Gio.DBusNodeInfo.new_for_xml(XML)
        self.conn: Gio.DBusConnection | None = None
        self.loop = GLib.MainLoop()

    def _on_bus(self, conn: Gio.DBusConnection, name: str) -> None:
        self.conn = conn
        conn.register_object(OBJ_PATH, self.node.interfaces[0], self._on_method, None, None)

    def _on_method(self, conn, sender, path, iface, method, params, inv) -> None:
        args = params.unpack() if params is not None else ()
        try:
            if method == "SetProfile":
                out = self.client.set_profile(str(args[0]))
            elif method == "ApplyAuto":
                out = self.client.auto()
            elif method == "SetMux":
                out = self.client.set_mux(str(args[0]))
            elif method == "RestoreMux":
                out = self.client.restore_mux()
            elif method == "GetStatus":
                out = self.client.status()
            else:
                raise KeyError(method)
        except (DaemonUnavailable, KeyError, IndexError) as exc:
            out = {"ok": False, "error": str(exc)}
        inv.return_value(GLib.Variant("(s)", (json.dumps(out, ensure_ascii=False),)))

    def _catchup_refresh_once(self) -> bool:
        self._catchup_refresh()
        return False

    def _catchup_refresh(self) -> None:
        """启动时补偿：daemon 可能在本进程起来之前就应用过档位了。"""
        try:
            st = self.client.status() or {}
            hz = st.get("refresh_hz")
            if hz:
                ok, msg = display.set_refresh(int(hz))
                print(f"启动补偿：显示={hz}Hz {msg}", file=sys.stderr, flush=True)
        except Exception:  # noqa: BLE001
            pass

    def _watch_profiles(self) -> None:
        """订阅 daemon 的 ProfileChanged，在会话里应用刷新率。"""
        try:
            def cb(payload: str) -> None:
                try:
                    d = json.loads(payload)
                except json.JSONDecodeError:
                    return
                hz = d.get("refresh_hz")
                if not hz:
                    return
                # 注：曾经因为误以为 KScreen 会弹确认框而跳过 auto 触发，
                # 实际确认那个弹窗是 jlpower 自己的 MUX 询问，刷新率切换不会弹。
                # 所以自动切档也要降刷新率——拔电后留在 300Hz 会白耗 30W。
                threading.Thread(target=display.set_refresh, args=(int(hz),), daemon=True).start()
            self.client.on_signal("ProfileChanged", cb)
        except Exception:  # noqa: BLE001
            pass

    def run(self) -> int:
        self._watch_profiles()
        GLib.timeout_add_seconds(2, self._catchup_refresh_once)
        Gio.bus_own_name(Gio.BusType.SESSION, BUS_NAME, Gio.BusNameOwnerFlags.REPLACE,
                         self._on_bus, None, None)
        for sig in (2, 15):  # SIGINT / SIGTERM
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, self._quit)
        self.loop.run()
        return 0

    def _quit(self) -> bool:
        self.loop.quit()
        return False


def main() -> int:
    return UserAgent().run()


if __name__ == "__main__":
    raise SystemExit(main())
