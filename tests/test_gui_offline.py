"""jlpower-gui 离线集成测试（QT_QPA_PLATFORM=offscreen + mock Client）。

覆盖：
* 5 个页面初始化与导航；
* 深色 / 浅色主题切换（QSS + PyQtGraph 图表 + settings.toml）；
* D3cold 时 GPU 页锁定、D0 时解锁；
* CurveEditor 数据边界；
* 系统页状态展示与电池 / 键盘 / 辅助开关 / watcher 动作（mock Client）。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "lib") not in sys.path:
    sys.path.insert(0, str(ROOT / "lib"))
if str(ROOT / "gui") not in sys.path:
    sys.path.insert(0, str(ROOT / "gui"))

from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

_APP = QApplication.instance() or QApplication([])

from jlpower_gui.dbus_bridge import DbusBridge  # noqa: E402
from jlpower_gui.main_window import MainWindow  # noqa: E402
from jlpower_gui.pages.cpu_page import CpuPage  # noqa: E402
from jlpower_gui.pages.dashboard import DashboardPage  # noqa: E402
from jlpower_gui.pages.gpu_page import GpuPage  # noqa: E402
from jlpower_gui.pages.system_page import SystemPage  # noqa: E402
from jlpower_gui.telemetry import TelemetryService  # noqa: E402
from jlpower_gui.theme import ThemeManager  # noqa: E402
from jlpower_gui.widgets.curve_editor import CurveEditor  # noqa: E402


def wait_until(pred, timeout: float = 5.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        _APP.processEvents()
        if pred():
            return True
        time.sleep(0.01)
    _APP.processEvents()
    return bool(pred())


class _FakeVariantResult:
    def __init__(self, text: str) -> None:
        self._text = text

    def unpack(self):
        return (self._text,)


class _FakeProxy:
    """为 SetBatteryLimit(i) 整型签名提供 mock proxy。"""

    def __init__(self, client: "MockClient") -> None:
        self._client = client

    def call_sync(self, method, params, flags, timeout, cancellable=None):
        if method == "SetBatteryLimit":
            pct = int(params.unpack()[0])
            self._client.calls.append((method, pct))
            battery_limit = {
                "available": True,
                "limit_pct": pct,
                "protection_mode": 0,
                "gate_status": 0,
                "platform_override": 5,
            }
            self._client.status["battery_limit"] = dict(battery_limit)
            payload = {
                "ok": True,
                "detail": f"mock set {pct}%",
                "battery_limit": battery_limit,
            }
            return _FakeVariantResult(json.dumps(payload, ensure_ascii=False))
        return _FakeVariantResult(json.dumps({"ok": True}))


class MockClient:
    """替代 jlpower.client.Client 的离线 mock。"""

    def __init__(self) -> None:
        self.timeout = 1000
        self.calls: list[tuple[str, object]] = []
        self.signals: dict[str, object] = {}
        self.proxy = _FakeProxy(self)
        self.status: dict = {
            "profile": "ai",
            "profile_label": "AI / 渲染",
            "ac_online": True,
            "battery": {"capacity": 88.0},
            "runtime": {},
            "dgpu_power_state": "D3cold",
            "dgpu": {"present": True, "suspended": True},
            "ec": {
                "available": True,
                "mode": {"value": 0x30, "label": "狂暴"},
                "perf_owner": "key",
            },
            "cpu": {
                "epp": ["balance_performance"],
                "boost": 1,
                "scaling_max_mhz": 3050,
                "cur_mhz": 3800,
            },
            "battery_limit": {
                "available": True,
                "limit_pct": 80,
                "protection_mode": 0,
                "gate_status": 0,
                "platform_override": 5,
            },
            "kbd": {
                "available": True,
                "brightness": 2,
                "max_brightness": 4,
                "rgb": [255, 128, 0],
            },
            "aux_switches": {
                "fn_lock": False,
                "camera_cutoff": True,
                "ac_recovery": False,
            },
            "mux": "direct",
            "mux_intent": "direct",
            "mux_pending": "",
            "mux_snapshots": ["direct", "hybrid"],
            "mux_diff_positions": ["0x33", "0x66"],
            "mux_verified": False,
            "mux_offset": 0x66,
        }

    def on_signal(self, name: str, callback) -> None:
        self.signals[name] = callback

    def call(self, method: str, arg=None):
        self.calls.append((method, arg))
        if method == "GetStatus":
            return dict(self.status)
        if method == "GetMux":
            return {"ok": True, "mux": self.status.get("mux", "direct")}
        if method == "GetSmuCo":
            return {"ok": True, "core_co": [-15] * 8}
        if method == "SetProfile":
            self.status["profile"] = str(arg)
            return {"ok": True, "profile": str(arg)}
        if method == "SetKbd":
            try:
                spec = json.loads(str(arg))
            except ValueError:
                spec = {}
            kbd = {
                "available": True,
                "brightness": int(spec.get("brightness", 0)),
                "max_brightness": 4,
                "rgb": list(spec.get("rgb", [0, 0, 0])),
            }
            self.status["kbd"] = kbd
            return {"ok": True, "detail": "mock kbd", "kbd": kbd}
        if method == "SetAuxSwitch":
            name, _, value = str(arg).partition(":")
            aux = dict(self.status.get("aux_switches") or {})
            aux[name] = value.lower() in ("1", "true", "on")
            self.status["aux_switches"] = aux
            return {"ok": True, "detail": "mock aux", "aux_switches": aux}
        if method == "SetMux":
            return {
                "ok": True,
                "step": {"name": "MUX", "ok": True, "detail": "mock 写入", "skipped": False},
            }
        if method == "RestoreMux":
            return {
                "ok": True,
                "step": {"name": "MUX restore", "ok": True, "detail": "mock 恢复", "skipped": False},
            }
        if method == "Reload":
            return {"ok": True, "profiles": ["game"]}
        if method == "Reapply":
            return {"ok": True, "profile": self.status.get("profile"), "steps": []}
        return {"ok": True, "echo": [method, arg]}


class FakeTelemetryCollector:
    def __init__(self) -> None:
        self.sample = {
            "ts": 1.0,
            "cpu": {"pkg_w": 20.0, "core_w": 5.0, "soc_w": 15.0, "freq_mhz": 3800.0},
            "temps": {"tctl": 55.0, "tccd1": 48.0, "tccd2": 42.0},
            "dgpu": {"state": "D3cold", "sleeping": True},
            "igpu": {"power_w": 0.1, "temp_c": 50.0},
            "nvme": [{"name": "A", "temp_c": 35.0}, {"name": "B", "temp_c": 41.0}],
            "fans": {"cpu_rpm": 2400, "gpu_rpm": 2450},
            "ec_mode": "狂暴",
            "wall_w": 60.0,
        }

    def collect(self) -> dict:
        return dict(self.sample)

    def close(self) -> None:
        pass


class TestGuiOffline(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        shutil.copyfile(ROOT / "etc" / "profiles.toml", self.tmp / "profiles.toml")
        shutil.copyfile(ROOT / "etc" / "jlpower.toml", self.tmp / "jlpower.toml")
        self._env = patch.dict(
            os.environ,
            {
                "JLPOWER_PROFILES": str(self.tmp / "profiles.toml"),
                "JLPOWER_CONFIG": str(self.tmp / "jlpower.toml"),
                "JLPOWER_RUN": str(self.tmp / "run"),
            },
        )
        self._env.start()
        self.addCleanup(self._env.stop)

        self.theme = ThemeManager(settings_path=self.tmp / "settings.toml")
        self.client = MockClient()
        self.bridge = DbusBridge(
            client_factory=lambda: self.client, bus_check=lambda: True
        )
        self.collector = FakeTelemetryCollector()
        self.telemetry = TelemetryService(collector=self.collector, interval_ms=60)
        self.window = MainWindow(self.theme, self.bridge, self.telemetry)
        self.window.resize(1400, 880)
        self.window.show()
        self.bridge.start()
        self.telemetry.start()
        self.addCleanup(self._teardown)

    def _teardown(self) -> None:
        try:
            self.telemetry.stop()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.bridge.stop()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.window.close()
        except Exception:  # noqa: BLE001
            pass
        _APP.processEvents()

    # ---------------------------------------------------------- 1. 5 页 ----
    def test_five_pages_initialize(self) -> None:
        window = self.window
        self.assertEqual(window._stack.count(), 5)
        self.assertEqual(len(window._nav_buttons), 5)
        self.assertIsInstance(window.dashboard, DashboardPage)
        self.assertIsInstance(window.cpu_page, CpuPage)
        self.assertIsInstance(window.gpu_page, GpuPage)
        self.assertIsInstance(window.system_page, SystemPage)
        self.assertIsInstance(window._stack.widget(3), QWidget)  # 散热占位页

        for index in range(5):
            window._select_page(index)
            self.assertEqual(window._stack.currentIndex(), index)
            self.assertTrue(window._nav_buttons[index].isChecked())

        self.assertTrue(
            wait_until(
                lambda: window.dashboard._active_profile == "ai"
                and window.cpu_page._active_profile == "ai"
                and window.gpu_page._active_profile == "ai",
                5,
            )
        )
        self.assertEqual(len(window.dashboard._cards), 9)
        self.assertIn("dorm", window.dashboard._cards)
        self.assertIn("dorm_game", window.dashboard._cards)
        self.assertIn("unlimited", window.dashboard._cards)
        for key in (
            "ppt",
            "tctl_wall",
            "max_freq",
            "cores",
            "boost",
            "epp",
            "co",
            "shaper",
        ):
            self.assertIn(key, window.cpu_page._metrics)
        self.assertGreaterEqual(window.gpu_page.editor.point_count(), 2)
        system = window.system_page
        self.assertEqual(system.battery_combo.count(), 52)
        self.assertEqual(len(system.aux_boxes), 3)
        self.assertEqual(len(system._selfcheck_badges), 5)
        self.assertEqual(len(system._selfcheck_details), 5)
        self.assertGreaterEqual(system.procs_list.count(), 1)
        self.assertEqual(
            [system.procs_list.item(i).text() for i in range(system.procs_list.count())][0],
            "GameThread",
        )

    # ---------------------------------------------------------- 2. 主题 ----
    def test_theme_switching_updates_qss_and_pyqtgraph(self) -> None:
        theme = self.theme
        window = self.window
        chart = window.dashboard.power_chart
        editor = window.gpu_page.editor

        theme.set_mode("light")
        _APP.processEvents()
        self.assertEqual(theme.resolved, "light")
        self.assertEqual(theme.colors()["bg_window"], "#F4F6F9")
        self.assertIn("#F4F6F9", _APP.styleSheet())
        self.assertEqual(
            chart._plot_widget.backgroundBrush().color().name().upper(), "#FFFFFF"
        )
        self.assertEqual(
            chart._plot_item.getAxis("left").pen().color().name().upper(), "#5E6B7E"
        )
        self.assertEqual(
            editor._plot_widget.backgroundBrush().color().name().upper(), "#FFFFFF"
        )
        self.assertEqual(
            editor._plot_item.getAxis("left").pen().color().name().upper(), "#5E6B7E"
        )
        settings_text = (self.tmp / "settings.toml").read_text(encoding="utf-8")
        self.assertIn('theme = "light"', settings_text)

        theme.set_mode("dark")
        _APP.processEvents()
        self.assertEqual(theme.resolved, "dark")
        self.assertEqual(theme.colors()["bg_window"], "#111418")
        self.assertIn("#111418", _APP.styleSheet())
        self.assertEqual(
            chart._plot_widget.backgroundBrush().color().name().upper(), "#1E242D"
        )
        self.assertEqual(
            chart._plot_item.getAxis("left").pen().color().name().upper(), "#8E9BAE"
        )
        self.assertEqual(
            editor._plot_widget.backgroundBrush().color().name().upper(), "#1E242D"
        )
        self.assertIn(
            'theme = "dark"', (self.tmp / "settings.toml").read_text(encoding="utf-8")
        )
        self.assertIn("#1E242D", _APP.styleSheet())

    # ---------------------------------------------------------- 3. D3cold ----
    def test_d3cold_protection_flows_to_gpu_page(self) -> None:
        gpu = self.window.gpu_page
        self.assertTrue(wait_until(lambda: gpu._dgpu_sleeping is True, 4))
        _APP.processEvents()
        self.assertFalse(gpu.d3cold_banner.isHidden())
        self.assertIn("D3cold", gpu.d3cold_text.text())
        self.assertFalse(gpu.save_btn.isEnabled())
        self.assertFalse(gpu.vf_enable.isEnabled())
        self.assertFalse(gpu.ctgp_spin.isEnabled())
        self.assertTrue(gpu.editor.is_read_only())
        # AI 档带 dgpu_vf；即使选中了曲线复选框，D3cold 下编辑器也必须只读
        self.assertTrue(gpu.vf_enable.isChecked())

        self.collector.sample["dgpu"] = {
            "state": "D0",
            "sleeping": False,
            "power_w": 45.0,
            "temp_c": 50.0,
        }
        self.assertTrue(wait_until(lambda: gpu._dgpu_sleeping is False, 4))
        _APP.processEvents()
        self.assertTrue(gpu.d3cold_banner.isHidden())
        self.assertTrue(gpu.save_btn.isEnabled())
        self.assertTrue(gpu.vf_enable.isEnabled())
        self.assertTrue(gpu.ctgp_spin.isEnabled())
        self.assertFalse(gpu.editor.is_read_only())

        # 再次回到 D3cold：重新锁定
        self.collector.sample["dgpu"] = {"state": "D3cold", "sleeping": True}
        self.assertTrue(wait_until(lambda: gpu._dgpu_sleeping is True, 4))
        _APP.processEvents()
        self.assertTrue(gpu.editor.is_read_only())
        self.assertFalse(gpu.save_btn.isEnabled())

    # ---------------------------------------------------------- 4. 编辑器 ----
    def test_curve_editor_bounds(self) -> None:
        editor = CurveEditor(
            x_range=(650, 1050),
            y_range=(-100, 500),
            min_points=2,
            max_points=4,
            snap=5,
        )
        editor.resize(520, 300)
        editor.show()
        _APP.processEvents()
        try:
            events: list[list[list[int]]] = []
            editor.pointsChanged.connect(lambda points: events.append(points))

            editor.set_points(
                [[600, 999], [1100, -999], [750, 330], [750, 500], [700, 335]]
            )
            self.assertEqual(
                editor.points(),
                [[650, 500], [700, 335], [750, 330], [1050, -100]],
            )
            self.assertEqual(events[-1], editor.points())

            self.assertEqual(editor.add_point(700, 0), -1)  # X 重复
            self.assertEqual(editor.add_point(900, 0), -1)  # 超过 max_points=4
            self.assertTrue(editor.remove_point(1))
            self.assertEqual(editor.add_point(700, 900), 1)  # 夹紧 Y=500
            self.assertEqual(editor.points()[1], [700, 500])
            editor.set_points([[650, 0], [850, 100], [1050, 200]])
            self.assertTrue(editor.move_point(1, 2000, -999))
            self.assertEqual(editor.points()[1], [1045, -100])  # 不越过右邻点
            self.assertTrue(editor.move_point(1, 100, 100))
            self.assertEqual(editor.points()[1], [655, 100])  # 不越过左邻点

            editor.set_points([[650, 0], [1050, 375]])
            editor.set_cap(3050)
            self.assertEqual(editor.cap(), 3050)
            self.assertTrue(editor._cap_line.isVisible())
            self.assertIn("cap 3050 MHz", editor._info_label.text())

            editor.set_read_only(True)
            snapshot = editor.points()
            self.assertEqual(editor.add_point(800, 10), -1)
            self.assertFalse(editor.remove_point(0))
            self.assertFalse(editor.move_point(0, 800, 10))
            self.assertEqual(editor.points(), snapshot)
        finally:
            editor.close()
            editor.deleteLater()
            _APP.processEvents()

    # ---------------------------------------------------------- 5. 系统页 ----
    def test_system_page_status_and_actions(self) -> None:
        system = self.window.system_page
        self.assertTrue(
            wait_until(
                lambda: system._online is True
                and "80%" in system.battery_status_label.text()
                and system._mux_current is not None,
                5,
            )
        )
        _APP.processEvents()

        # 只读状态展示
        self.assertEqual(system.battery_combo.currentData(), 80)
        self.assertIn("0x07B9 限充上限 = 80%", system.battery_status_label.text())
        self.assertNotEqual(system.charge_types_label.text(), "")
        self.assertEqual(system.kbd_brightness_spin.value(), 2)
        self.assertEqual(system.kbd_brightness_spin.maximum(), 4)
        self.assertEqual(system.r_spin.value(), 255)
        self.assertEqual(system.g_spin.value(), 128)
        self.assertEqual(system.b_spin.value(), 0)
        self.assertFalse(system.aux_boxes["fn_lock"].isChecked())
        self.assertTrue(system.aux_boxes["camera_cutoff"].isChecked())
        self.assertFalse(system.aux_boxes["ac_recovery"].isChecked())
        self.assertTrue(system.aux_boxes["fn_lock"].isEnabled())
        self.assertEqual(system._mux_current, "direct")
        self.assertIn("独显直连", system.mux_badge.text())
        for key in ("zenergy", "ryzen_pmtable", "uniwill_laptop", "tcp_bbr", "nvme_kyber"):
            self.assertIn(
                system._selfcheck_badges[key].text(),
                ("通过", "注意", "异常", "信息"),
            )
            self.assertNotEqual(system._selfcheck_details[key].text(), "")
        self.assertTrue(system.watcher_enabled.isChecked())
        self.assertEqual(system.watcher_profile.currentText(), "game")

        # 电池限充动作（SetBatteryLimit 走整型签名）
        index = system.battery_combo.findData(60)
        self.assertGreaterEqual(index, 0)
        system.battery_combo.setCurrentIndex(index)
        system._on_battery_combo_activated(index)
        system._on_battery_apply()
        self.assertTrue(
            wait_until(
                lambda: ("SetBatteryLimit", 60) in self.client.calls
                and "60%" in system.battery_msg.text()
                and "0x07B9 限充上限 = 60%" in system.battery_status_label.text(),
                8,
            )
        )
        self.assertEqual(system.battery_combo.currentData(), 60)

        # 键盘背光动作（SetKbd JSON spec）
        system.kbd_brightness_spin.setValue(3)
        system.r_spin.setValue(10)
        system.g_spin.setValue(20)
        system.b_spin.setValue(30)
        system._on_kbd_apply()
        self.assertTrue(
            wait_until(
                lambda: any(
                    method == "SetKbd" for method, _arg in self.client.calls
                ),
                4,
            )
        )
        kbd_call = [arg for method, arg in self.client.calls if method == "SetKbd"][-1]
        self.assertEqual(
            json.loads(str(kbd_call)),
            {"brightness": 3, "rgb": [10, 20, 30]},
        )
        self.assertTrue(wait_until(lambda: "已应用" in system.kbd_msg.text(), 3))

        # 辅助开关动作（SetAuxSwitch）
        system.aux_boxes["fn_lock"].setChecked(True)
        self.assertTrue(
            wait_until(
                lambda: ("SetAuxSwitch", "fn_lock:1") in self.client.calls
                and "已开启" in system.aux_msg.text(),
                4,
            )
        )

        # [watcher] 编辑并保存 + Reload
        system.proc_input.setText("test_app")
        system._on_proc_add()
        self.assertIn(
            "test_app",
            [
                system.procs_list.item(i).text()
                for i in range(system.procs_list.count())
            ],
        )
        before_reload = sum(1 for method, _ in self.client.calls if method == "Reload")
        system._on_watcher_save()
        self.assertTrue(
            wait_until(
                lambda: sum(1 for method, _ in self.client.calls if method == "Reload")
                == before_reload + 1
                and "生效" in system.watcher_msg.text(),
                5,
            ),
            system.watcher_msg.text(),
        )
        saved = tomllib.loads((self.tmp / "jlpower.toml").read_text(encoding="utf-8"))
        self.assertIn("test_app", saved["watcher"]["game_procs"])
        self.assertTrue(saved["watcher"]["enabled"])
        self.assertEqual(saved["watcher"]["game_profile"], "game")
        self.assertIn("hardware", saved)  # 其它配置段保持不变

    def test_system_page_ec_unlock_card_sync_and_dispatch(self) -> None:
        system = self.window.system_page
        system._on_connection_changed(True, "")
        system._on_status({
            "ec_unlock": {
                "available": True,
                "raw": 0x20,
                "smu_disabled": True,
                "gpb2_disabled": False,
                "reg_0741": 0x04,
                "gpu": {"ctgp_offset": 60, "db_offset": 25},
                "dc_power": {"available": True, "dc_in_w": 104, "sys_w": 93, "adapter_v": 20.0, "adapter_a": 5.2},
            }
        })
        self.assertEqual(system.ecu_badge.text(), "已解锁 SMU (0x20)")
        self.assertTrue(system.ecu_smu_box.isChecked())
        self.assertFalse(system.ecu_gpb2_box.isChecked())
        self.assertEqual(system.ecu_ctgp_spin.value(), 60)
        self.assertEqual(system.ecu_db_spin.value(), 25)
        self.assertIn("DC-IN 104W", system.ecu_detail.text())

        system.ecu_gpb2_box.setChecked(True)
        self.assertTrue(wait_until(lambda: ("SetEcUnlock", "full") in self.client.calls, 3))
        system._on_ec_unlock_done({"ok": True, "detail": "0x09EE=0x21", "ec_unlock": {"smu_disabled": True, "gpb2_disabled": True}}, "full")
        self.assertEqual(system.ecu_badge.text(), "全解锁 (0x21)")

        system.ecu_ctgp_spin.setValue(45)
        system.ecu_db_spin.setValue(20)
        system.ecu_gpu_btn.click()
        self.assertTrue(wait_until(lambda: ("SetEcUnlock", "gpu ctgp=45 db=20") in self.client.calls, 3))
        system._on_ec_unlock_done({"ok": True, "detail": "ctgp=45W db=20W"}, "gpu")

        system.ecu_off_btn.click()
        self.assertTrue(wait_until(lambda: ("SetEcUnlock", "off") in self.client.calls, 3))

        # 适配器限流档位联动同步与下发
        system._on_status({
            "ec_unlock": {
                "available": True,
                "smu_disabled": True,
                "gpb2_disabled": False,
                "reg_0741": 0x04,
                "gpu": {"ctgp_offset": 60, "db_offset": 25},
                "dc_power": {"available": True, "dc_in_w": 240, "sys_w": 230, "adapter_v": 20.0, "adapter_a": 12.0, "adapter_w": 330},
                "adapter": {"available": True, "tier": "330", "watt_w": 330, "input_current_hex": "0x0A00", "is_overridden": True},
            }
        })
        self.assertEqual(system.ecu_adapter_combo.currentData(), "330")
        self.assertIn("330W", system.ecu_badge.text())
        self.assertIn("限流 330W (0x0A00)", system.ecu_detail.text())
        idx420 = system.ecu_adapter_combo.findData("420")
        system.ecu_adapter_combo.setCurrentIndex(idx420)
        system.ecu_adapter_btn.click()
        self.assertTrue(wait_until(lambda: ("SetEcUnlock", "adapter 420") in self.client.calls, 3))

    def test_dashboard_ec_power_and_cpu_gpu_card(self) -> None:
        dash = self.window.dashboard
        self.assertEqual(dash._metrics["wall"].title_label.text(), "整机功耗")
        self.assertEqual(dash._metrics["chips"].title_label.text(), "CPU+GPU")

        # 1. 有 EC DC-IN 且独显活跃 (D0)
        sample_d0 = {
            "ts": 2.0,
            "cpu": {"pkg_w": 55.2, "core_w": 35.0, "soc_w": 6.0, "freq_mhz": 4800.0},
            "temps": {"tctl": 75.0, "tccd1": 70.0, "tccd2": 68.0},
            "dgpu": {"state": "D0", "sleeping": False, "power_w": 150.5, "temp_c": 72.0, "clock_mhz": 2650.0},
            "igpu": {"power_w": 0.1, "temp_c": 50.0},
            "nvme": [],
            "fans": {"cpu_rpm": 4500, "gpu_rpm": 4600},
            "ec_mode": "狂暴",
            "wall_w": 220.0,
            "ec_power": {"dc_in_w": 245.0, "sys_w": 230.0},
        }
        dash._on_sample(sample_d0)
        self.window._on_telemetry_sample(sample_d0)
        self.assertEqual(dash._metrics["wall"].value_label.text(), "245.0")
        self.assertIn("EC DC-IN", dash._metrics["wall"].sub_label.text())
        self.assertIn("系统 230W", dash._metrics["wall"].sub_label.text())
        self.assertEqual(dash._metrics["chips"].value_label.text(), "205.7")
        self.assertEqual(dash._metrics["chips"].sub_label.text(), "CPU 55.2W + GPU 150.5W")
        self.assertEqual(self.window.topbar.chips["wall"].text(), "245 W (DC)")

        # 2. 无 EC DC-IN 且独显休眠 (D3cold) -> 回退墙插估算，GPU 记 0W
        sample_d3 = {
            "ts": 3.0,
            "cpu": {"pkg_w": 20.0, "core_w": 5.0, "soc_w": 6.0, "freq_mhz": 3800.0},
            "temps": {"tctl": 55.0, "tccd1": 48.0, "tccd2": 42.0},
            "dgpu": {"state": "D3cold", "sleeping": True},
            "igpu": {"power_w": 0.1, "temp_c": 50.0},
            "nvme": [],
            "fans": {"cpu_rpm": 2400, "gpu_rpm": 2450},
            "ec_mode": "狂暴",
            "wall_w": 60.0,
        }
        dash._on_sample(sample_d3)
        self.window._on_telemetry_sample(sample_d3)
        self.assertEqual(dash._metrics["wall"].value_label.text(), "60.0")
        self.assertEqual(dash._metrics["wall"].sub_label.text(), "墙插估算")
        self.assertEqual(dash._metrics["chips"].value_label.text(), "20.0")
        self.assertEqual(dash._metrics["chips"].sub_label.text(), "CPU 20.0W + GPU 休眠")
        self.assertEqual(self.window.topbar.chips["wall"].text(), "60.0 W (估)")


if __name__ == "__main__":
    unittest.main()
