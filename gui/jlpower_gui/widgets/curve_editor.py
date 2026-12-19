"""通用可拖拽折线编辑器（PyQtGraph）。

用于 NVIDIA V/F ``knots``（``[[volt_mv, offset_mhz], ...]``）等曲线断点编辑：

* X / Y 坐标始终被限制在构造时给出的合法边界内，并保持 X 严格递增；
* 左键拖拽控制点；双击空白区域新增断点；右键点击控制点删除断点；
* 可选水平上限参考线 ``cap``（如 ``cap_mhz``）；当 cap 超出可视 Y 范围时，
  参考线贴在图顶显示，并在右上角信息里给出真实数值；
* 每次修改实时通过 ``pointsChanged(list)`` 信号输出 ``[[x, y], ...]``，
  也可随时用 :meth:`points` 读取当前数据；
* 实现 ``apply_theme(pg_colors)`` 并注册到 ``ThemeManager``，主题切换无闪烁；
* ``set_read_only(True)`` 用于 D3cold 锁定。
"""

from __future__ import annotations

import math
from typing import Any, Iterable

import pyqtgraph as pg
from PySide6.QtCore import QEvent, QPointF, Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ..theme import DARK, ThemeManager, build_pg_colors

_HIT_RADIUS_PX = 14.0


class CurveEditor(QFrame):
    """可拖拽折线控制点编辑器。"""

    pointsChanged = Signal(list)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        x_range: tuple[int, int] = (650, 1050),
        y_range: tuple[int, int] = (-100, 500),
        min_points: int = 2,
        max_points: int = 8,
        snap: int = 5,
        cap: int | None = None,
        cap_unit: str = "MHz",
        x_label: str = "电压 (mV)",
        y_label: str = "偏移 (MHz)",
        points: Iterable[Any] | None = None,
        theme: ThemeManager | None = None,
        read_only: bool = False,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("CurveEditor")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        x_lo, x_hi = int(x_range[0]), int(x_range[1])
        y_lo, y_hi = int(y_range[0]), int(y_range[1])
        if x_hi <= x_lo:
            raise ValueError(f"x_range 非法: {x_range!r}")
        if y_hi <= y_lo:
            raise ValueError(f"y_range 非法: {y_range!r}")
        self._x_range = (x_lo, x_hi)
        self._y_range = (y_lo, y_hi)
        self._x_label = str(x_label)
        self._y_label = str(y_label)
        self._cap_unit = str(cap_unit)
        self._snap = max(1, int(snap))
        self._min_points = max(1, int(min_points))
        self._max_points = max(self._min_points, int(max_points))
        self._read_only = bool(read_only)
        self._cap_value: int | None = int(cap) if cap is not None else None

        self._points: list[list[int]] = []
        self._dragging: int | None = None
        self._theme = theme

        self._build_ui()
        initial_colors = (
            theme.pg_colors() if theme is not None else build_pg_colors(DARK)
        )
        self.apply_theme(initial_colors)
        self.set_points(points or [])
        if theme is not None:
            theme.register_plot(self)

    # ---------------------------------------------------------- 构建 ----
    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        header = QHBoxLayout()
        header.setSpacing(6)
        self._hint_label = QLabel("拖拽节点 · 双击空白新增 · 右键节点删除", self)
        self._hint_label.setObjectName("SectionHint")
        self._info_label = QLabel("", self)
        self._info_label.setObjectName("SectionHint")
        header.addWidget(self._hint_label)
        header.addStretch(1)
        header.addWidget(self._info_label)
        layout.addLayout(header)

        self._plot_widget = pg.PlotWidget(parent=self)
        self._plot_widget.setMinimumHeight(210)
        self._plot_widget.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        self._plot_item = self._plot_widget.getPlotItem()
        self._plot_item.setMenuEnabled(False)
        self._plot_item.hideButtons()
        self._plot_item.setMouseEnabled(x=False, y=False)
        self._plot_item.enableAutoRange(axis="x", enable=False)
        self._plot_item.enableAutoRange(axis="y", enable=False)
        self._plot_item.setXRange(self._x_range[0], self._x_range[1], padding=0.03)
        self._plot_item.setYRange(self._y_range[0], self._y_range[1], padding=0.06)
        left_axis = self._plot_item.getAxis("left")
        if left_axis is not None:
            left_axis.setWidth(48)
        layout.addWidget(self._plot_widget, 1)

        self._line = self._plot_item.plot(pen=pg.mkPen(width=2.0), connect="finite")
        self._line.setZValue(5)
        self._scatter = pg.ScatterPlotItem(size=11, symbol="o")
        self._scatter.setZValue(10)
        self._plot_item.addItem(self._scatter)

        self._cap_line = pg.InfiniteLine(angle=0, movable=False)
        self._cap_line.setZValue(15)
        self._cap_line.hide()
        self._plot_item.addItem(self._cap_line, ignoreBounds=True)

        viewport = self._plot_widget.viewport()
        viewport.setMouseTracking(True)
        viewport.installEventFilter(self)

    # ---------------------------------------------------------- 主题 ----
    def apply_theme(self, pg_colors: dict[str, Any]) -> None:
        """原地切换背景 / 坐标轴 / 网格 / 曲线与参考线颜色。"""
        widget = self._plot_widget
        widget.setUpdatesEnabled(False)
        try:
            widget.setBackground(pg_colors["background"])
            item = self._plot_item
            for axis_name in ("left", "bottom", "right", "top"):
                axis = item.getAxis(axis_name)
                if axis is None:
                    continue
                axis.setPen(pg.mkPen(pg_colors["axis"]))
                if hasattr(axis, "setTextPen"):
                    axis.setTextPen(pg.mkPen(pg_colors["axis_text"]))
            item.setLabel("left", self._y_label, color=pg_colors["axis_text"])
            item.setLabel("bottom", self._x_label, color=pg_colors["axis_text"])
            item.showGrid(x=True, y=True, alpha=pg_colors["grid_alpha"])

            series = pg_colors.get("series") or ["#60A5FA"]
            curve_color = series[0]
            self._line.setPen(pg.mkPen(curve_color, width=2.0))
            self._scatter.setPen(pg.mkPen(pg_colors["background"], width=1.5))
            self._scatter.setBrush(pg.mkBrush(curve_color))
            self._cap_line.setPen(
                pg.mkPen(
                    pg_colors.get("warn", "#F59E0B"),
                    width=1.2,
                    style=Qt.PenStyle.DashLine,
                )
            )
        finally:
            widget.setUpdatesEnabled(True)

    # ---------------------------------------------------------- 数据 ----
    def points(self) -> list[list[int]]:
        """实时输出 ``[[x, y], ...]``（始终排序、已夹紧到合法边界）。"""
        return [[int(point[0]), int(point[1])] for point in self._points]

    def point_count(self) -> int:
        return len(self._points)

    def bounds(self) -> tuple[tuple[int, int], tuple[int, int]]:
        return self._x_range, self._y_range

    def set_points(self, points: Iterable[Any]) -> None:
        normalized: list[list[int]] = []
        for item in points or []:
            if not isinstance(item, (list, tuple)) or len(item) < 2:
                continue
            try:
                x = float(item[0])
                y = float(item[1])
            except (TypeError, ValueError):
                continue
            if x != x or y != y:
                continue
            normalized.append(self._normalize_point(x, y))
        normalized.sort(key=lambda point: point[0])
        deduped: list[list[int]] = []
        for point in normalized:
            if deduped and point[0] == deduped[-1][0]:
                continue
            deduped.append(point)
        self._points = deduped[: self._max_points]
        self._dragging = None
        self._refresh_visuals()
        self.pointsChanged.emit(self.points())

    def set_bounds(
        self,
        x_range: tuple[int, int] | None = None,
        y_range: tuple[int, int] | None = None,
    ) -> None:
        if x_range is not None:
            x_lo, x_hi = int(x_range[0]), int(x_range[1])
            if x_hi <= x_lo:
                raise ValueError(f"x_range 非法: {x_range!r}")
            self._x_range = (x_lo, x_hi)
        if y_range is not None:
            y_lo, y_hi = int(y_range[0]), int(y_range[1])
            if y_hi <= y_lo:
                raise ValueError(f"y_range 非法: {y_range!r}")
            self._y_range = (y_lo, y_hi)
        self._plot_item.setXRange(self._x_range[0], self._x_range[1], padding=0.03)
        self._plot_item.setYRange(self._y_range[0], self._y_range[1], padding=0.06)
        self.set_points(self._points)

    def add_point(self, x: float, y: float) -> int:
        """新增断点；越界坐标先夹紧，同 X 已存在或已达上限则拒绝（返回 -1）。"""
        if self._read_only or len(self._points) >= self._max_points:
            return -1
        point = self._normalize_point(x, y)
        if any(existing[0] == point[0] for existing in self._points):
            return -1
        index = 0
        while index < len(self._points) and self._points[index][0] < point[0]:
            index += 1
        self._points.insert(index, point)
        self._refresh_visuals()
        self.pointsChanged.emit(self.points())
        return index

    def remove_point(self, index: int) -> bool:
        if self._read_only:
            return False
        if not (0 <= index < len(self._points)):
            return False
        if len(self._points) <= self._min_points:
            return False
        del self._points[index]
        self._refresh_visuals()
        self.pointsChanged.emit(self.points())
        return True

    def move_point(self, index: int, x: float, y: float) -> bool:
        """移动第 ``index`` 个断点（限制在边界内且不越过相邻节点）。"""
        if self._read_only:
            return False
        if not (0 <= index < len(self._points)):
            return False
        point = self._normalize_point(x, y)
        step = self._snap
        if index > 0:
            point[0] = max(point[0], self._points[index - 1][0] + step)
        else:
            point[0] = max(point[0], self._x_range[0])
        if index < len(self._points) - 1:
            point[0] = min(point[0], self._points[index + 1][0] - step)
        else:
            point[0] = min(point[0], self._x_range[1])
        point[0] = self._clamp(point[0], self._x_range[0], self._x_range[1])
        point[1] = self._clamp(point[1], self._y_range[0], self._y_range[1])
        if point == self._points[index]:
            return True
        self._points[index] = point
        self._refresh_visuals()
        self.pointsChanged.emit(self.points())
        return True

    # ---------------------------------------------------------- 参考线 / 只读 ----
    def set_cap(self, value: int | float | None) -> None:
        self._cap_value = None if value is None else int(value)
        self._refresh_visuals()

    def cap(self) -> int | None:
        return self._cap_value

    def set_read_only(self, read_only: bool) -> None:
        self._read_only = bool(read_only)
        if self._read_only:
            self._dragging = None
            self._plot_widget.viewport().setCursor(Qt.CursorShape.ArrowCursor)
        self._refresh_visuals()

    def is_read_only(self) -> bool:
        return self._read_only

    # ---------------------------------------------------------- 内部 ----
    @staticmethod
    def _clamp(value: int, low: int, high: int) -> int:
        return low if value < low else high if value > high else value

    def _snap_value(self, value: float) -> int:
        return int(round(float(value) / self._snap)) * self._snap

    def _normalize_point(self, x: float, y: float) -> list[int]:
        x_int = self._clamp(self._snap_value(x), self._x_range[0], self._x_range[1])
        y_int = self._clamp(self._snap_value(y), self._y_range[0], self._y_range[1])
        return [int(x_int), int(y_int)]

    def _refresh_visuals(self) -> None:
        xs = [point[0] for point in self._points]
        ys = [point[1] for point in self._points]
        self._line.setData(xs, ys)
        self._scatter.setData(x=xs, y=ys)
        if self._cap_value is None:
            self._cap_line.hide()
        else:
            y_lo, y_hi = self._y_range
            display_y = self._cap_value
            if display_y > y_hi:
                display_y = y_hi
            elif display_y < y_lo:
                display_y = y_lo
            self._cap_line.setPos(float(display_y))
            self._cap_line.show()
        self._update_info()

    def _update_info(self) -> None:
        parts = [f"节点 {len(self._points)}"]
        if self._cap_value is not None:
            unit = f" {self._cap_unit}".rstrip()
            parts.append(f"cap {self._cap_value}{unit}")
        if self._read_only:
            parts.append("只读")
        self._info_label.setText(" · ".join(parts))

    # ---------------------------------------------------------- 鼠标交互 ----
    def _event_scene_pos(self, event: Any) -> QPointF:
        return self._plot_widget.mapToScene(event.position().toPoint())

    def _event_view_pos(self, event: Any) -> QPointF:
        return self._plot_item.getViewBox().mapSceneToView(self._event_scene_pos(event))

    def _nearest_index(self, event: Any, radius_px: float = _HIT_RADIUS_PX) -> int | None:
        if not self._points:
            return None
        scene_pos = self._event_scene_pos(event)
        view_box = self._plot_item.getViewBox()
        best: int | None = None
        best_distance = radius_px
        for index, (px, py) in enumerate(self._points):
            point_scene = view_box.mapViewToScene(QPointF(float(px), float(py)))
            distance = math.hypot(
                point_scene.x() - scene_pos.x(), point_scene.y() - scene_pos.y()
            )
            if distance <= best_distance:
                best_distance = distance
                best = index
        return best

    def _handle_press(self, event: Any) -> bool:
        if self._read_only:
            return False
        button = event.button()
        if button == Qt.MouseButton.LeftButton:
            index = self._nearest_index(event)
            if index is not None:
                self._dragging = index
                self._plot_widget.viewport().setCursor(
                    Qt.CursorShape.ClosedHandCursor
                )
                event.accept()
                return True
        elif button == Qt.MouseButton.RightButton:
            index = self._nearest_index(event)
            if index is not None:
                self.remove_point(index)
                event.accept()
                return True
        return False

    def _handle_double_click(self, event: Any) -> bool:
        if self._read_only:
            return False
        if event.button() != Qt.MouseButton.LeftButton:
            return False
        if self._nearest_index(event) is not None:
            return False
        view_box = self._plot_item.getViewBox()
        if not view_box.sceneBoundingRect().contains(self._event_scene_pos(event)):
            return False
        view_pos = self._event_view_pos(event)
        if self.add_point(view_pos.x(), view_pos.y()) >= 0:
            event.accept()
            return True
        return False

    def _handle_move(self, event: Any) -> bool:
        if self._read_only:
            return False
        if self._dragging is not None:
            view_pos = self._event_view_pos(event)
            self.move_point(self._dragging, view_pos.x(), view_pos.y())
            event.accept()
            return True
        index = self._nearest_index(event)
        cursor = (
            Qt.CursorShape.PointingHandCursor
            if index is not None
            else Qt.CursorShape.ArrowCursor
        )
        self._plot_widget.viewport().setCursor(cursor)
        return False

    def eventFilter(self, watched: Any, event: QEvent) -> bool:  # noqa: N802
        if watched is self._plot_widget.viewport():
            event_type = event.type()
            if event_type == QEvent.Type.MouseButtonPress:
                if self._handle_press(event):
                    return True
            elif event_type == QEvent.Type.MouseButtonDblClick:
                if self._handle_double_click(event):
                    return True
            elif event_type == QEvent.Type.MouseMove:
                if self._handle_move(event):
                    return True
            elif event_type == QEvent.Type.MouseButtonRelease:
                if self._dragging is not None:
                    self._dragging = None
                    self._plot_widget.viewport().setCursor(
                        Qt.CursorShape.ArrowCursor
                    )
                    return True
            elif event_type == QEvent.Type.Leave:
                if self._dragging is None:
                    self._plot_widget.viewport().setCursor(
                        Qt.CursorShape.ArrowCursor
                    )
        return super().eventFilter(watched, event)
