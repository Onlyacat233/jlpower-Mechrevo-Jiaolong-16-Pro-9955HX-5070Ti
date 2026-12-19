"""60 点环形缓冲实时图表（PyQtGraph）。

特性：

* 固定 60 点 / 同步时间轴（x = -59..0 秒，最新在右端），所有曲线同一时刻推进；
* 自绘可勾选图例（勾选显示 / 取消隐藏单条曲线）；
* 鼠标悬停十字准星 + 读数浮层（只显示可见曲线）；
* 实现 ``apply_theme(pg_colors)`` 钩子并注册到 ``ThemeManager``：主题切换时
  原地更新背景、坐标轴、网格、曲线笔色与准星颜色，不重建控件、不重置数据。
"""

from __future__ import annotations

from collections import deque
from typing import Any, NamedTuple

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ..theme import ThemeManager

MAX_POINTS = 60
LEGEND_COLUMNS = 3


class SeriesSpec(NamedTuple):
    """一条曲线的定义。"""

    key: str
    label: str
    unit: str = ""
    digits: int = 1


class _LegendItem(QWidget):
    """图例项：色块 + 复选框。"""

    def __init__(
        self,
        spec: SeriesSpec,
        color: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.spec = spec
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(3)
        self.swatch = QLabel(self)
        self.swatch.setFixedSize(10, 10)
        self.swatch.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.checkbox = QCheckBox(spec.label, self)
        self.checkbox.setObjectName("LegendCheck")
        self.checkbox.setChecked(True)
        self.checkbox.setToolTip(
            f"勾选显示 / 取消隐藏「{spec.label}」曲线"
        )
        layout.addWidget(self.swatch)
        layout.addWidget(self.checkbox)
        layout.addStretch(1)
        self.set_color(color)

    def set_color(self, color: str) -> None:
        self.swatch.setStyleSheet(
            f"background-color: {color}; border-radius: 2px;"
        )


class RollingChart(QFrame):
    """60 秒滚动多曲线图表卡片。"""

    def __init__(
        self,
        title: str,
        series: list[SeriesSpec],
        theme: ThemeManager,
        *,
        subtitle: str = "60s · 1Hz",
        y_label: str = "",
        max_points: int = MAX_POINTS,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("ChartCard")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMinimumHeight(170)

        self._theme = theme
        self._series: list[SeriesSpec] = list(series)
        self._max_points = max(2, int(max_points))
        self._y_label = y_label
        self._colors: dict[str, Any] = theme.pg_colors()
        self._buffers: dict[str, deque[float | None]] = {
            spec.key: deque([None] * self._max_points, maxlen=self._max_points)
            for spec in self._series
        }
        self._visible: dict[str, bool] = {spec.key: True for spec in self._series}
        self._x = np.arange(-(self._max_points - 1), 1, dtype=float)
        self._legend_items: dict[str, _LegendItem] = {}
        self._curves: dict[str, pg.PlotDataItem] = {}
        self._hover_slot: int | None = None
        self._hover_y: float = 0.0

        self._build_ui(title, subtitle)
        self.apply_theme(self._colors)
        # 注册到 ThemeManager：主题切换时调用 apply_theme() 原地更新配色
        self._theme.register_plot(self)

    # ---------------------------------------------------------- 构建 ----
    def _build_ui(self, title: str, subtitle: str) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(4)

        header = QHBoxLayout()
        header.setSpacing(6)
        self._title_label = QLabel(title, self)
        self._title_label.setObjectName("ChartTitle")
        self._subtitle_label = QLabel(subtitle, self)
        self._subtitle_label.setObjectName("ChartSub")
        header.addWidget(self._title_label)
        header.addStretch(1)
        header.addWidget(self._subtitle_label)
        layout.addLayout(header)

        legend_wrap = QWidget(self)
        legend_layout = QGridLayout(legend_wrap)
        legend_layout.setContentsMargins(0, 0, 0, 0)
        legend_layout.setHorizontalSpacing(8)
        legend_layout.setVerticalSpacing(1)
        for column in range(LEGEND_COLUMNS):
            legend_layout.setColumnStretch(column, 1)
        for index, spec in enumerate(self._series):
            color = self._colors["series"][index % len(self._colors["series"])]
            item = _LegendItem(spec, color, legend_wrap)
            item.checkbox.toggled.connect(
                lambda checked, key=spec.key: self.set_series_visible(key, checked)
            )
            self._legend_items[spec.key] = item
            legend_layout.addWidget(
                item, index // LEGEND_COLUMNS, index % LEGEND_COLUMNS
            )
        layout.addWidget(legend_wrap)

        self._plot_widget = pg.PlotWidget(parent=self)
        self._plot_widget.setMinimumHeight(105)
        self._plot_widget.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        self._plot_item = self._plot_widget.getPlotItem()
        self._plot_item.setMenuEnabled(False)
        self._plot_item.hideButtons()
        self._plot_item.setMouseEnabled(x=False, y=False)
        self._plot_item.enableAutoRange(axis="x", enable=False)
        self._plot_item.enableAutoRange(axis="y", enable=True)
        self._plot_item.setXRange(-float(self._max_points), 0.0, padding=0.0)
        # 仅纵向轴设置固定宽度，避免横向轴被压缩后刻度挤在一起
        left_axis = self._plot_item.getAxis("left")
        if left_axis is not None:
            left_axis.setWidth(42)
        layout.addWidget(self._plot_widget, 1)

        # 曲线（connect='finite' 让 None 形成断点，D3cold 时曲线自然断开）
        for index, spec in enumerate(self._series):
            color = self._colors["series"][index % len(self._colors["series"])]
            curve = self._plot_item.plot(
                pen=pg.mkPen(color=color, width=1.8),
                connect="finite",
            )
            curve.setZValue(5)
            self._curves[spec.key] = curve

        # 十字准星
        pen = pg.mkPen(
            color=self._colors["crosshair"],
            width=1,
            style=Qt.PenStyle.DashLine,
        )
        self._vline = pg.InfiniteLine(angle=90, movable=False, pen=pen)
        self._hline = pg.InfiniteLine(angle=0, movable=False, pen=pen)
        self._vline.setZValue(20)
        self._hline.setZValue(20)
        self._vline.hide()
        self._hline.hide()
        self._plot_item.addItem(self._vline, ignoreBounds=True)
        self._plot_item.addItem(self._hline, ignoreBounds=True)

        # 读数浮层
        self._readout = QLabel(self._plot_widget)
        self._readout.setObjectName("ChartReadout")
        self._readout.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents, True
        )
        self._readout.hide()

        self._plot_widget.scene().sigMouseMoved.connect(self._on_mouse_moved)
        self._plot_widget.viewport().installEventFilter(self)

    # ---------------------------------------------------------- 主题 ----
    def apply_theme(self, pg_colors: dict[str, Any]) -> None:
        """原地切换配色（无重建、无数据清空）。"""
        self._colors = pg_colors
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
            item.setLabel("bottom", "最近 60 秒", color=pg_colors["axis_text"])
            item.showGrid(x=True, y=True, alpha=pg_colors["grid_alpha"])

            series_palette = pg_colors["series"]
            for index, spec in enumerate(self._series):
                color = series_palette[index % len(series_palette)]
                self._curves[spec.key].setPen(pg.mkPen(color, width=1.8))
                legend_item = self._legend_items.get(spec.key)
                if legend_item is not None:
                    legend_item.set_color(color)

            crosshair_pen = pg.mkPen(
                color=pg_colors["crosshair"],
                width=1,
                style=Qt.PenStyle.DashLine,
            )
            self._vline.setPen(crosshair_pen)
            self._hline.setPen(crosshair_pen)
        finally:
            widget.setUpdatesEnabled(True)

    # ---------------------------------------------------------- 数据 ----
    def append(self, values: dict[str, Any]) -> None:
        """推进 1 个采样槽位；缺失 / None 的序列写入 None 形成断点。"""
        for spec in self._series:
            raw = values.get(spec.key)
            if isinstance(raw, bool) or raw is None:
                value: float | None = None
            elif isinstance(raw, (int, float)):
                number = float(raw)
                value = number if number == number else None
            else:
                value = None
            self._buffers[spec.key].append(value)
            y = np.array(
                [np.nan if v is None else v for v in self._buffers[spec.key]],
                dtype=float,
            )
            self._curves[spec.key].setData(self._x, y)
        if self._hover_slot is not None and self._readout.isVisible():
            self._update_readout(self._hover_slot, self._hover_y)

    def clear(self) -> None:
        for spec in self._series:
            buffer = self._buffers[spec.key]
            buffer.clear()
            buffer.extend([None] * self._max_points)
            self._curves[spec.key].setData(
                self._x, np.full(self._max_points, np.nan, dtype=float)
            )
        self._hide_crosshair()

    def values_at(self, slot: int) -> dict[str, float | None]:
        """读取指定槽位（0 = 最早，max_points-1 = 最新）的各曲线值。"""
        if not (0 <= slot < self._max_points):
            return {}
        return {
            spec.key: self._buffers[spec.key][slot] for spec in self._series
        }

    # ---------------------------------------------------------- 图例 ----
    def set_series_visible(self, key: str, visible: bool) -> None:
        if key not in self._curves:
            return
        visible = bool(visible)
        self._visible[key] = visible
        self._curves[key].setVisible(visible)
        legend_item = self._legend_items.get(key)
        if legend_item is not None and legend_item.checkbox.isChecked() != visible:
            legend_item.checkbox.blockSignals(True)
            legend_item.checkbox.setChecked(visible)
            legend_item.checkbox.blockSignals(False)
        if self._hover_slot is not None and self._readout.isVisible():
            self._update_readout(self._hover_slot, self._hover_y)

    def is_series_visible(self, key: str) -> bool:
        return bool(self._visible.get(key, False))

    # ---------------------------------------------------------- 悬停 ----
    def _format_value(self, spec: SeriesSpec, value: float | None) -> str:
        if value is None:
            return "—"
        text = f"{value:.{max(0, int(spec.digits))}f}"
        return f"{text} {spec.unit}".strip()

    def _on_mouse_moved(self, pos: QPointF) -> None:
        view_box = self._plot_item.getViewBox()
        if not view_box.sceneBoundingRect().contains(pos):
            self._hide_crosshair()
            return
        mouse_point = view_box.mapSceneToView(pos)
        x_value = float(mouse_point.x())
        slot_x = int(round(x_value))
        slot_x = max(-(self._max_points - 1), min(0, slot_x))
        slot = slot_x + (self._max_points - 1)
        self._hover_slot = slot
        self._hover_y = float(mouse_point.y())

        self._vline.setPos(float(slot_x))
        self._hline.setPos(self._hover_y)
        self._vline.show()
        self._hline.show()
        self._update_readout(slot, self._hover_y)

        if self._readout.isVisible():
            cursor = self._plot_widget.mapFromScene(pos)
            hint = self._readout.sizeHint()
            x = cursor.x() + 14
            y = cursor.y() + 14
            if x + hint.width() > self._plot_widget.width():
                x = cursor.x() - hint.width() - 14
            if y + hint.height() > self._plot_widget.height():
                y = cursor.y() - hint.height() - 14
            x = max(0, min(self._plot_widget.width() - hint.width(), x))
            y = max(0, min(self._plot_widget.height() - hint.height(), y))
            self._readout.move(int(x), int(y))

    def _update_readout(self, slot: int, y_value: float) -> None:
        slot_x = slot - (self._max_points - 1)
        time_label = "现在" if slot_x == 0 else f"{slot_x}s"
        lines = [time_label]
        for spec in self._series:
            if not self._visible.get(spec.key, True):
                continue
            value = self._buffers[spec.key][slot]
            lines.append(f"{spec.label}: {self._format_value(spec, value)}")
        self._readout.setText("\n".join(lines))
        self._readout.adjustSize()
        self._readout.show()
        self._readout.raise_()

    def _hide_crosshair(self) -> None:
        self._hover_slot = None
        self._vline.hide()
        self._hline.hide()
        self._readout.hide()

    def eventFilter(self, watched: Any, event: QEvent) -> bool:
        if (
            watched is self._plot_widget.viewport()
            and event.type() == QEvent.Type.Leave
        ):
            self._hide_crosshair()
        return super().eventFilter(watched, event)
