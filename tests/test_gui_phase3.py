"""Phase 3 离线单元测试：CurveEditor 数据边界与 profiles.toml TOML 序列化。"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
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

from PySide6.QtCore import QEvent, QPointF, Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

_APP = QApplication.instance() or QApplication([])

from jlpower_gui import profile_store  # noqa: E402
from jlpower_gui.profile_store import (  # noqa: E402
    REMOVE,
    ProfileStoreError,
    format_toml_value,
    save_profile_updates,
    update_profile_text,
)
from jlpower_gui.widgets.curve_editor import CurveEditor  # noqa: E402

SAMPLE_PROFILES = '''# 场景档位定义
[profiles.game]
label = "游戏 / 重载"
ec_perf = "beast"
cpu_ppt       = { stapm = 42, fast = 52, slow = 48, tctl = 85 }  # 功耗墙
cpu_co        = -15   # 稳定收敛值
dgpu_vf = { protect_below_mv = 650, knots = [[650, 0], [750, 330]], cap_mhz = 3050 }
custom_note = "keep me"

[profiles.dorm]
label = "宿舍日常"
cpu_ppt = { stapm = 25, fast = 32, slow = 28, tctl = 80 }
cpu_co = -15
'''


class _FakeMouseEvent:
    def __init__(self, pos: QPointF, button: Any, event_type: Any) -> None:
        self._pos = pos
        self._button = button
        self._type = event_type
        self.accepted = False

    def position(self) -> QPointF:
        return self._pos

    def button(self) -> Any:
        return self._button

    def type(self) -> Any:
        return self._type

    def accept(self) -> None:
        self.accepted = True

    def ignore(self) -> None:
        pass


def _mouse_event(
    editor: CurveEditor,
    view_x: float,
    view_y: float,
    *,
    button: Any = Qt.MouseButton.LeftButton,
    event_type: Any = QEvent.Type.MouseButtonPress,
) -> _FakeMouseEvent:
    view_box = editor._plot_item.getViewBox()
    scene_pos = view_box.mapViewToScene(QPointF(view_x, view_y))
    viewport_pos = editor._plot_widget.mapFromScene(scene_pos)
    return _FakeMouseEvent(QPointF(viewport_pos), button, event_type)


class TestCurveEditorData(unittest.TestCase):
    def setUp(self) -> None:
        self.editor = CurveEditor(
            x_range=(650, 1050),
            y_range=(-100, 500),
            min_points=2,
            max_points=4,
            snap=5,
        )
        self.editor.resize(560, 320)
        self.editor.show()
        _APP.processEvents()

    def tearDown(self) -> None:
        self.editor.close()
        self.editor.deleteLater()
        _APP.processEvents()

    def test_set_points_clamps_sorts_and_snaps(self) -> None:
        self.editor.set_points(
            [[600, 999], [1100, -999], [750, 330], [750, 500], [700, 335]]
        )
        points = self.editor.points()
        self.assertEqual(
            points, [[650, 500], [700, 335], [750, 330], [1050, -100]]
        )
        # 始终在合法边界内且按 X 严格递增
        for point in points:
            self.assertIsInstance(point, list)
            self.assertTrue(650 <= point[0] <= 1050)
            self.assertTrue(-100 <= point[1] <= 500)
            self.assertEqual(len(point), 2)
        self.assertEqual([p[0] for p in points], sorted({p[0] for p in points}))

    def test_add_point_limits_duplicates_and_min_points(self) -> None:
        self.editor.set_points([[650, 0], [1050, 0]])
        self.assertEqual(self.editor.add_point(700, 999), 1)
        self.assertEqual(self.editor.points()[1], [700, 500])  # Y 夹紧
        self.assertEqual(self.editor.add_point(700, 0), -1)  # X 重复拒绝
        self.assertEqual(self.editor.add_point(900, -999), 2)
        self.assertEqual(self.editor.points()[2], [900, -100])
        self.assertEqual(self.editor.add_point(800, 0), -1)  # 超过 max_points=4

        self.assertTrue(self.editor.remove_point(1))
        self.assertEqual(len(self.editor.points()), 3)
        self.assertTrue(self.editor.remove_point(0))
        self.assertEqual(len(self.editor.points()), 2)
        self.assertFalse(self.editor.remove_point(0))  # 至少保留 min_points=2
        self.assertEqual(len(self.editor.points()), 2)
        self.assertFalse(self.editor.remove_point(99))

    def test_move_point_keeps_bounds_and_neighbor_order(self) -> None:
        self.editor.set_points([[650, 0], [850, 100], [1050, 200]])
        self.assertTrue(self.editor.move_point(1, 100, 999))
        self.assertEqual(self.editor.points()[1], [655, 500])  # 不能越过左邻点
        self.assertTrue(self.editor.move_point(1, 2000, -999))
        self.assertEqual(self.editor.points()[1], [1045, -100])  # 不能越过右邻点
        self.assertTrue(self.editor.move_point(0, 2000, -999))
        self.assertEqual(self.editor.points()[0], [1040, -100])
        self.assertTrue(self.editor.move_point(2, 100, 999))
        self.assertEqual(self.editor.points()[2], [1050, 500])
        self.assertFalse(self.editor.move_point(9, 700, 100))
        self.assertFalse(self.editor.move_point(-1, 700, 100))

    def test_read_only_blocks_edits_and_signal_reports_realtime(self) -> None:
        events: list[list[list[int]]] = []
        self.editor.pointsChanged.connect(lambda pts: events.append(pts))
        self.editor.set_points([[650, 0], [750, 330], [1050, 375]])
        self.assertTrue(events)
        self.assertEqual(events[-1], [[650, 0], [750, 330], [1050, 375]])
        for point in events[-1]:
            self.assertIsInstance(point, list)
            self.assertTrue(all(isinstance(value, int) for value in point))

        self.assertEqual(self.editor.add_point(900, 100), 2)
        self.assertEqual(events[-1][2], [900, 100])
        self.assertTrue(self.editor.move_point(0, 700, 50))
        self.assertEqual(events[-1][0], [700, 50])
        self.assertTrue(self.editor.remove_point(1))
        self.assertEqual(events[-1], self.editor.points())

        self.editor.set_read_only(True)
        self.assertTrue(self.editor.is_read_only())
        snapshot = self.editor.points()
        event_count = len(events)
        self.assertEqual(self.editor.add_point(800, 20), -1)
        self.assertFalse(self.editor.remove_point(0))
        self.assertFalse(self.editor.move_point(0, 700, 60))
        self.assertEqual(self.editor.points(), snapshot)
        self.assertEqual(len(events), event_count)

    def test_cap_reference_line(self) -> None:
        self.editor.set_points([[650, 0], [1050, 375]])
        self.assertIsNone(self.editor.cap())
        self.assertFalse(self.editor._cap_line.isVisible())
        self.editor.set_cap(350)
        self.assertEqual(self.editor.cap(), 350)
        self.assertTrue(self.editor._cap_line.isVisible())
        self.assertAlmostEqual(self.editor._cap_line.value(), 350.0)
        self.assertIn("cap 350 MHz", self.editor._info_label.text())
        # cap 超出可视 Y 范围时贴顶显示，但信息里保留真实值
        self.editor.set_cap(3050)
        self.assertTrue(self.editor._cap_line.isVisible())
        self.assertAlmostEqual(self.editor._cap_line.value(), 500.0)
        self.assertIn("cap 3050 MHz", self.editor._info_label.text())
        self.editor.set_cap(None)
        self.assertIsNone(self.editor.cap())
        self.assertFalse(self.editor._cap_line.isVisible())

    def test_mouse_drag_double_click_and_right_click(self) -> None:
        self.editor.set_points([[650, 0], [750, 330], [1050, 375]])
        _APP.processEvents()

        press = _mouse_event(self.editor, 650, 0)
        self.assertEqual(self.editor._nearest_index(press), 0)
        self.assertTrue(self.editor._handle_press(press))
        self.assertEqual(self.editor._dragging, 0)

        move = _mouse_event(
            self.editor, 700, 120, event_type=QEvent.Type.MouseMove
        )
        self.assertTrue(self.editor._handle_move(move))
        self.assertEqual(self.editor.points()[0], [700, 120])

        release = _mouse_event(
            self.editor, 700, 120, event_type=QEvent.Type.MouseButtonRelease
        )
        self.assertTrue(self.editor.eventFilter(self.editor._plot_widget.viewport(), release))
        self.assertIsNone(self.editor._dragging)

        double_click = _mouse_event(
            self.editor, 900, 200, event_type=QEvent.Type.MouseButtonDblClick
        )
        self.assertTrue(self.editor._handle_double_click(double_click))
        self.assertIn([900, 200], self.editor.points())

        right_click = _mouse_event(
            self.editor, 900, 200, button=Qt.MouseButton.RightButton
        )
        self.assertTrue(self.editor._handle_press(right_click))
        self.assertNotIn([900, 200], self.editor.points())


class TestProfileTomlSerialization(unittest.TestCase):
    def test_format_toml_value_roundtrip(self) -> None:
        cases = [
            True,
            False,
            42,
            -15,
            1.5,
            "performance",
            'a"b#c',
            [1, 2, 3],
            [[650, 0], [750, 330]],
            {"stapm": 42, "fast": 52, "slow": 48, "tctl": 85},
            {
                "protect_below_mv": 650,
                "knots": [[650, 0], [750, 330]],
                "cap_mhz": 3050,
            },
            {"min": -5, "low": -5, "med": -10, "high": -5, "max": 0},
        ]
        for value in cases:
            text = format_toml_value(value)
            parsed = tomllib.loads("v = " + text)["v"]
            self.assertEqual(parsed, value, text)
        self.assertEqual(format_toml_value(True), "true")
        self.assertEqual(format_toml_value(False), "false")
        self.assertEqual(
            format_toml_value({"stapm": 42, "fast": 52, "slow": 48, "tctl": 85}),
            "{ stapm = 42, fast = 52, slow = 48, tctl = 85 }",
        )
        self.assertEqual(
            format_toml_value([[650, 0], [750, 330]]),
            "[[650, 0], [750, 330]]",
        )
        with self.assertRaises(TypeError):
            format_toml_value(None)

    def test_update_profile_text_updates_and_preserves_comments(self) -> None:
        updates = {
            "cpu_ppt": {"stapm": 40, "fast": 50, "slow": 46, "tctl": 83},
            "cpu_co": -20,
            "dgpu_vf": {
                "protect_below_mv": 650,
                "knots": [[650, 0], [800, 300], [1050, 380]],
                "cap_mhz": 3000,
            },
            "cpu_online_cores": 8,
            "dgpu_core_offset": 350,
            "cpu_curve_shaper": {
                "min": -5,
                "low": -5,
                "med": -10,
                "high": -5,
                "max": 0,
            },
        }
        new_text = update_profile_text(SAMPLE_PROFILES, "game", updates)
        parsed = tomllib.loads(new_text)
        game = parsed["profiles"]["game"]
        self.assertEqual(game["cpu_ppt"], updates["cpu_ppt"])
        self.assertEqual(game["cpu_co"], -20)
        self.assertEqual(game["dgpu_vf"], updates["dgpu_vf"])
        self.assertEqual(game["cpu_online_cores"], 8)
        self.assertEqual(game["dgpu_core_offset"], 350)
        self.assertEqual(game["cpu_curve_shaper"], updates["cpu_curve_shaper"])
        # 未修改的字段、注释与其他档位保持不变
        self.assertEqual(game["ec_perf"], "beast")
        self.assertEqual(game["custom_note"], "keep me")
        self.assertEqual(parsed["profiles"]["dorm"]["label"], "宿舍日常")
        self.assertIn("# 功耗墙", new_text)
        self.assertIn("# 稳定收敛值", new_text)
        self.assertIn("# 场景档位定义", new_text)

    def test_update_profile_text_remove_and_missing_section(self) -> None:
        removed = update_profile_text(
            SAMPLE_PROFILES, "game", {"dgpu_vf": REMOVE, "custom_note": REMOVE}
        )
        game = tomllib.loads(removed)["profiles"]["game"]
        self.assertNotIn("dgpu_vf", game)
        self.assertNotIn("custom_note", game)
        self.assertEqual(game["ec_perf"], "beast")
        with self.assertRaises(ProfileStoreError):
            update_profile_text(SAMPLE_PROFILES, "nonexistent", {"cpu_co": -10})

    def test_save_profile_updates_atomic_direct(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "profiles.toml"
            target.write_text(SAMPLE_PROFILES, encoding="utf-8")
            result = save_profile_updates(
                "game",
                {
                    "cpu_co": -18,
                    "cpu_ppt": {"stapm": 41, "fast": 51, "slow": 47, "tctl": 84},
                },
                target_path=target,
            )
            self.assertTrue(result.ok, result.message)
            self.assertFalse(result.used_pkexec)
            self.assertEqual(result.path, target)
            parsed = tomllib.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(parsed["profiles"]["game"]["cpu_co"], -18)
            self.assertEqual(
                parsed["profiles"]["game"]["cpu_ppt"],
                {"stapm": 41, "fast": 51, "slow": 47, "tctl": 84},
            )
            # 原子写入不留下临时文件
            leftovers = [p.name for p in Path(td).iterdir() if p.name != "profiles.toml"]
            self.assertEqual(leftovers, [])

    def test_save_profile_updates_pkexec_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "profiles.toml"
            calls: list[list[str]] = []
            captured: dict[str, str] = {}

            def fake_runner(cmd: list[str]):
                calls.append(cmd)
                source = Path(cmd[-2])
                captured["text"] = source.read_text(encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with patch.object(
                profile_store,
                "_atomic_write_text",
                side_effect=PermissionError("denied"),
            ):
                result = save_profile_updates(
                    "game",
                    {"cpu_co": -19},
                    target_path=target,
                    base_path=ROOT / "etc" / "profiles.toml",
                    runner=fake_runner,
                )
            self.assertTrue(result.ok, result.message)
            self.assertTrue(result.used_pkexec)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0], "pkexec")
            self.assertEqual(calls[0][1], sys.executable)
            self.assertIn("cpu_co = -19", captured["text"])
            self.assertIn("[profiles.game]", captured["text"])
            source_path = Path(calls[0][-2])
            self.assertFalse(source_path.exists())  # 用户侧临时文件已清理

    def test_save_profile_updates_pkexec_cancelled(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "profiles.toml"

            def fake_runner(cmd: list[str]):
                return subprocess.CompletedProcess(cmd, 126, "", "dismissed")

            with patch.object(
                profile_store,
                "_atomic_write_text",
                side_effect=PermissionError("denied"),
            ):
                result = save_profile_updates(
                    "game",
                    {"cpu_co": -19},
                    target_path=target,
                    base_path=ROOT / "etc" / "profiles.toml",
                    runner=fake_runner,
                )
            self.assertFalse(result.ok)
            self.assertTrue(result.used_pkexec)
            self.assertIn("126", result.message)


if __name__ == "__main__":
    unittest.main()
