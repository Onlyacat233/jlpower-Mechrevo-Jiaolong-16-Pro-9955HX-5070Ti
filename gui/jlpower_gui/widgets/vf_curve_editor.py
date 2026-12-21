"""微星小飞机（MSI Afterburner）风格 NVIDIA V/F 曲线编辑器（PyQtGraph）。

以真实 ``频率 (MHz) vs 电压 (mV)`` 坐标显示显卡 Graphics 域 V/F 点表：

* 底层直接复用 :func:`jlpower.nvapi_vf.plan_segmented_vf_offsets`，编辑时所见即实际下发值；
* 出厂基准曲线以虚线展示，当前配置曲线以方块节点（``symbol="s"``）呈现，附带十字准线与悬停/选中读数；
* 支持小飞机核心交互：
  - **左键上下拖拽单点**：按硬件频率步进（默认 ``7.5 MHz``）调整该电压点偏移（``point_deltas``）；
  - **Shift + 左键拖拽**：整条有效曲线同步上下平移；
  - **双击节点 /「从此点拉平」**：按选中点频率设置头部/尾部封顶拉平（``cap_mhz``），一键定压超频；
  - **右键节点**：打开快捷菜单（从此点拉平 / 恢复该点到基准插值 / 全部重置为出厂）；
* 支持 ``dark`` / ``light`` 双主题原地切换与 ``D3cold`` 只读锁定。
"""

from __future__ import annotations

import copy
import math
from pathlib import Path
import sys
from typing import Any

import pyqtgraph as pg
from PySide6.QtCore import QEvent, QPointF, Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ..theme import DARK, ThemeManager, build_pg_colors

# 确保独立导入时也能找到 jlpower.nvapi_vf
_REPO_LIB = Path(__file__).resolve().parents[3] / "lib"
if _REPO_LIB.is_dir() and str(_REPO_LIB) not in sys.path:
    sys.path.insert(0, str(_REPO_LIB))

from jlpower.nvapi_vf import (  # noqa: E402
    DEFAULT_STEP_KHZ,
    MAX_SAFE_DELTA_KHZ,
    MIN_SAFE_DELTA_KHZ,
    VfPoint,
    plan_segmented_vf_offsets,
)

_HIT_RADIUS_PX = 16.0
DEFAULT_X_RANGE = (640, 1255)
DEFAULT_Y_RANGE = (500, 3500)
DEFAULT_SHIFT_STEP_MHZ = 15.0

# RTX 5070 Ti Laptop 实卡 127 点出厂 Graphics V/F 基准（D3cold 或离线测试兜底）
_RAW_RTX5070TI_STOCK_POINTS: tuple[tuple[int, int, int], ...] = (
    (0, 450000, 180000), (1, 460000, 180000), (2, 465000, 180000),
    (3, 470000, 180000), (4, 475000, 180000), (5, 485000, 180000),
    (6, 490000, 180000), (7, 495000, 180000), (8, 500000, 180000),
    (9, 510000, 180000), (10, 515000, 180000), (11, 520000, 180000),
    (12, 525000, 180000), (13, 535000, 180000), (14, 540000, 180000),
    (15, 545000, 180000), (16, 550000, 180000), (17, 560000, 180000),
    (18, 565000, 180000), (19, 570000, 180000), (20, 575000, 180000),
    (21, 585000, 180000), (22, 590000, 180000), (23, 595000, 180000),
    (24, 600000, 180000), (25, 610000, 180000), (26, 615000, 180000),
    (27, 620000, 307000), (28, 625000, 480000), (29, 635000, 652000),
    (30, 640000, 825000), (31, 645000, 997000), (32, 650000, 1170000),
    (33, 660000, 1312000), (34, 665000, 1335000), (35, 670000, 1365000),
    (36, 675000, 1395000), (37, 685000, 1425000), (38, 690000, 1455000),
    (39, 695000, 1485000), (40, 700000, 1507000), (41, 710000, 1537000),
    (42, 715000, 1567000), (43, 720000, 1590000), (44, 725000, 1620000),
    (45, 735000, 1642000), (46, 740000, 1672000), (47, 745000, 1702000),
    (48, 750000, 1747000), (49, 760000, 1770000), (50, 765000, 1792000),
    (51, 770000, 1815000), (52, 775000, 1837000), (53, 785000, 1860000),
    (54, 790000, 1882000), (55, 795000, 1905000), (56, 800000, 1927000),
    (57, 810000, 2047000), (58, 815000, 2077000), (59, 820000, 2107000),
    (60, 825000, 2130000), (61, 835000, 2160000), (62, 840000, 2182000),
    (63, 845000, 2212000), (64, 850000, 2235000), (65, 860000, 2257000),
    (66, 865000, 2280000), (67, 870000, 2302000), (68, 875000, 2325000),
    (69, 885000, 2347000), (70, 890000, 2377000), (71, 895000, 2392000),
    (72, 900000, 2422000), (73, 910000, 2437000), (74, 915000, 2460000),
    (75, 920000, 2482000), (76, 925000, 2505000), (77, 935000, 2527000),
    (78, 940000, 2542000), (79, 945000, 2565000), (80, 950000, 2587000),
    (81, 960000, 2602000), (82, 965000, 2625000), (83, 970000, 2640000),
    (84, 975000, 2662000), (85, 985000, 2677000), (86, 990000, 2692000),
    (87, 995000, 2715000), (88, 1000000, 2760000), (89, 1010000, 2767000),
    (90, 1015000, 2782000), (91, 1020000, 2797000), (92, 1025000, 2805000),
    (93, 1035000, 2820000), (94, 1040000, 2827000), (95, 1045000, 2842000),
    (96, 1050000, 2857000), (97, 1060000, 2865000), (98, 1065000, 2872000),
    (99, 1070000, 2887000), (100, 1075000, 2895000), (101, 1085000, 2910000),
    (102, 1090000, 2917000), (103, 1095000, 2932000), (104, 1100000, 2940000),
    (105, 1110000, 2947000), (106, 1115000, 2962000), (107, 1120000, 2970000),
    (108, 1125000, 2977000), (109, 1135000, 2992000), (110, 1140000, 3000000),
    (111, 1145000, 3007000), (112, 1150000, 3015000), (113, 1160000, 3030000),
    (114, 1165000, 3037000), (115, 1170000, 3045000), (116, 1175000, 3052000),
    (117, 1185000, 3060000), (118, 1190000, 3067000), (119, 1195000, 3075000),
    (120, 1200000, 3082000), (121, 1210000, 3097000), (122, 1215000, 3105000),
    (123, 1220000, 3112000), (124, 1225000, 3120000), (125, 1235000, 3127000),
    (126, 1240000, 3127000),
)


def default_stock_points() -> list[VfPoint]:
    """返回内置 RTX 5070 Ti Laptop 出厂 Graphics V/F 点表副本。"""
    return [
        VfPoint(index=idx, volt_uv=v_uv, freq_khz=f_khz, delta_khz=0)
        for idx, v_uv, f_khz in _RAW_RTX5070TI_STOCK_POINTS
    ]


def _clean_num(value: float) -> int | float:
    rounded = round(float(value), 1)
    if abs(rounded - round(rounded)) < 1e-6:
        return int(round(rounded))
    return rounded


def _fmt_mhz(value: float) -> str:
    if abs(value - round(value)) < 0.05:
        return str(int(round(value)))
    return f"{value:.1f}"


class VfCurveEditor(QFrame):
    """MSI Afterburner 风格电压-频率曲线编辑器。"""

    curveChanged = Signal(dict)
    capChanged = Signal(int)
    refreshRequested = Signal()

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        stock_points: list[VfPoint] | None = None,
        theme: ThemeManager | None = None,
        read_only: bool = False,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("CurveEditor")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        self._theme = theme
        self._read_only = bool(read_only)
        self._stock_points: list[VfPoint] = list(stock_points or default_stock_points())
        self._stock_source: str = "reference"
        self._vf_cfg: dict[str, Any] = {}
        self._fallback_cap_mhz: int | None = None

        self._active_points: list[VfPoint] = []
        self._targets_khz: dict[int, int] = {}
        self._xs: list[float] = []
        self._stock_ys: list[float] = []
        self._target_ys: list[float] = []
        self._x_range: tuple[int, int] = DEFAULT_X_RANGE
        self._y_range: tuple[int, int] = DEFAULT_Y_RANGE

        self._selected_pos: int | None = None
        self._hover_pos: int | None = None
        self._dragging_pos: int | None = None
        self._drag_shift_mode: bool = False
        self._drag_start_view_y: float = 0.0
        self._drag_start_cfg: dict[str, Any] = {}
        self._live_clock_mhz: float | None = None
        self._colors: dict[str, Any] = (
            theme.pg_colors() if theme is not None else build_pg_colors(DARK)
        )

        self._build_ui()
        self.apply_theme(self._colors)
        self._recompute_curve(emit_signal=False)
        if theme is not None:
            theme.register_plot(self)

    # ---------------------------------------------------------- 构建 ----
    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        header = QHBoxLayout()
        header.setSpacing(8)
        self._readout_label = QLabel("点击或拖动方块节点调整对应电压频率", self)
        self._readout_label.setObjectName("SectionHint")
        self._info_label = QLabel("", self)
        self._info_label.setObjectName("SectionHint")
        header.addWidget(self._readout_label, 1)
        header.addWidget(self._info_label)
        layout.addLayout(header)

        toolbar = QHBoxLayout()
        toolbar.setSpacing(6)
        self._hint_label = QLabel(
            "左键拖点=单点调频 · Shift+拖点=整体平移 · 双击/右键=锁频拉平",
            self,
        )
        self._hint_label.setObjectName("SectionHint")

        self.shift_down_btn = QPushButton("-15 MHz", self)
        self.shift_down_btn.setToolTip("整条有效曲线整体下移 15 MHz")
        self.shift_up_btn = QPushButton("+15 MHz", self)
        self.shift_up_btn.setToolTip("整条有效曲线整体上移 15 MHz")
        self.flatten_btn = QPushButton("从此点拉平", self)
        self.flatten_btn.setToolTip("以当前选中节点频率作为 cap_mhz，拉平右侧曲线")
        self.reset_btn = QPushButton("重置为出厂", self)
        self.reset_btn.setToolTip("清空当前曲线偏移与封顶，恢复为出厂曲线")
        self.refresh_btn = QPushButton("读取实卡点表", self)
        self.refresh_btn.setToolTip("在 D0 活跃态下通过短生命 NVAPI 会话刷新真实 V/F 点表")

        for btn in (
            self.shift_down_btn,
            self.shift_up_btn,
            self.flatten_btn,
            self.reset_btn,
            self.refresh_btn,
        ):
            btn.setObjectName("SmallButton")
            btn.setAutoDefault(False)

        toolbar.addWidget(self._hint_label, 1)
        toolbar.addWidget(self.shift_down_btn)
        toolbar.addWidget(self.shift_up_btn)
        toolbar.addWidget(self.flatten_btn)
        toolbar.addWidget(self.reset_btn)
        toolbar.addWidget(self.refresh_btn)
        layout.addLayout(toolbar)

        self._plot_widget = pg.PlotWidget(parent=self)
        self._plot_widget.setMinimumHeight(290)
        self._plot_widget.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        self._plot_item = self._plot_widget.getPlotItem()
        self._plot_item.setMenuEnabled(False)
        self._plot_item.hideButtons()
        self._plot_item.setMouseEnabled(x=False, y=False)
        self._plot_item.enableAutoRange(axis="x", enable=False)
        self._plot_item.enableAutoRange(axis="y", enable=False)

        left_axis = self._plot_item.getAxis("left")
        if left_axis is not None:
            left_axis.setWidth(54)
            left_axis.setTickSpacing(major=200, minor=100)
        bottom_axis = self._plot_item.getAxis("bottom")
        if bottom_axis is not None:
            bottom_axis.setTickSpacing(major=50, minor=25)
        layout.addWidget(self._plot_widget, 1)

        # 出厂基准虚线
        self._stock_line = self._plot_item.plot(pen=pg.mkPen(width=1.2), connect="finite")
        self._stock_line.setZValue(3)

        # 目标曲线折线与小飞机方块节点
        self._line = self._plot_item.plot(pen=pg.mkPen(width=2.0), connect="finite")
        self._line.setZValue(6)
        self._scatter = pg.ScatterPlotItem(size=8, symbol="s")
        self._scatter.setZValue(10)
        self._plot_item.addItem(self._scatter)

        self._highlight_scatter = pg.ScatterPlotItem(size=12, symbol="s")
        self._highlight_scatter.setZValue(14)
        self._plot_item.addItem(self._highlight_scatter)

        # 十字准线与封顶线 / 实时频率线
        self._vline = pg.InfiniteLine(angle=90, movable=False)
        self._vline.setZValue(12)
        self._vline.hide()
        self._plot_item.addItem(self._vline, ignoreBounds=True)

        self._hline = pg.InfiniteLine(angle=0, movable=False)
        self._hline.setZValue(12)
        self._hline.hide()
        self._plot_item.addItem(self._hline, ignoreBounds=True)

        self._cap_line = pg.InfiniteLine(angle=0, movable=False)
        self._cap_line.setZValue(15)
        self._cap_line.hide()
        self._plot_item.addItem(self._cap_line, ignoreBounds=True)

        self._live_line = pg.InfiniteLine(angle=0, movable=False)
        self._live_line.setZValue(13)
        self._live_line.hide()
        self._plot_item.addItem(self._live_line, ignoreBounds=True)

        viewport = self._plot_widget.viewport()
        viewport.setMouseTracking(True)
        viewport.installEventFilter(self)

        self.shift_down_btn.clicked.connect(lambda: self.shift_curve(-DEFAULT_SHIFT_STEP_MHZ))
        self.shift_up_btn.clicked.connect(lambda: self.shift_curve(DEFAULT_SHIFT_STEP_MHZ))
        self.flatten_btn.clicked.connect(self.flatten_from_selected)
        self.reset_btn.clicked.connect(self.reset_curve)
        self.refresh_btn.clicked.connect(self.refreshRequested.emit)
        self._update_button_states()

    # ---------------------------------------------------------- 主题 ----
    def apply_theme(self, pg_colors: dict[str, Any]) -> None:
        self._colors = dict(pg_colors)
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
            item.setLabel("left", "Frequency, MHz", color=pg_colors["axis_text"])
            item.setLabel("bottom", "Voltage, mV", color=pg_colors["axis_text"])
            item.showGrid(x=True, y=True, alpha=max(0.22, float(pg_colors.get("grid_alpha", 0.25))))

            series = pg_colors.get("series") or ["#60A5FA", "#34D399", "#FBBF24"]
            curve_color = series[0]
            live_color = series[1] if len(series) > 1 else "#34D399"
            warn_color = pg_colors.get("warn", "#F59E0B")
            muted_color = pg_colors.get("axis", "#6A7688")

            self._stock_line.setPen(
                pg.mkPen(muted_color, width=1.2, style=Qt.PenStyle.DashLine)
            )
            self._line.setPen(pg.mkPen(curve_color, width=2.0))
            self._scatter.setPen(pg.mkPen(pg_colors["background"], width=1.0))
            self._scatter.setBrush(pg.mkBrush(curve_color))
            self._highlight_scatter.setPen(pg.mkPen(pg_colors["axis_text"], width=1.6))
            self._highlight_scatter.setBrush(pg.mkBrush(warn_color))

            cross_pen = pg.mkPen(muted_color, width=1.0, style=Qt.PenStyle.DotLine)
            self._vline.setPen(cross_pen)
            self._hline.setPen(cross_pen)
            self._cap_line.setPen(
                pg.mkPen(warn_color, width=1.3, style=Qt.PenStyle.DashLine)
            )
            self._live_line.setPen(
                pg.mkPen(live_color, width=1.1, style=Qt.PenStyle.DotLine)
            )
        finally:
            widget.setUpdatesEnabled(True)

    # ---------------------------------------------------------- 数据接口 ----
    def point_count(self) -> int:
        return len(self._active_points)

    def stock_source(self) -> str:
        return self._stock_source

    def set_stock_points(
        self,
        points: list[VfPoint],
        *,
        source: str = "live",
    ) -> None:
        cleaned = [
            VfPoint(
                index=int(p.index),
                freq_khz=max(180000, int(p.freq_khz)),
                volt_uv=int(p.volt_uv),
                delta_khz=0,
            )
            for p in (points or [])
            if int(p.volt_uv) > 0 and int(p.freq_khz) > 0
        ]
        if not cleaned:
            return
        self._stock_points = cleaned
        self._stock_source = source
        self._recompute_curve(emit_signal=False)

    def set_config(
        self,
        vf_cfg: dict[str, Any] | None,
        *,
        fallback_cap_mhz: int | None = None,
    ) -> None:
        self._vf_cfg = copy.deepcopy(vf_cfg) if isinstance(vf_cfg, dict) else {}
        self._fallback_cap_mhz = (
            int(fallback_cap_mhz) if fallback_cap_mhz and int(fallback_cap_mhz) > 0 else None
        )
        self._dragging_pos = None
        self._recompute_curve(emit_signal=False)

    def vf_config(self) -> dict[str, Any]:
        return copy.deepcopy(self._vf_cfg)

    def set_cap_split(
        self,
        cap_mhz: int | float | None,
        fallback_cap_mhz: int | float | None = None,
    ) -> None:
        """分别更新显式 ``cap_mhz`` 与回退封顶 ``dgpu_core_max``。"""
        if cap_mhz is None or int(cap_mhz) <= 0:
            self._vf_cfg.pop("cap_mhz", None)
        else:
            self._vf_cfg["cap_mhz"] = int(cap_mhz)
        self._fallback_cap_mhz = (
            int(fallback_cap_mhz)
            if fallback_cap_mhz is not None and int(fallback_cap_mhz) > 0
            else None
        )
        self._recompute_curve(emit_signal=False)

    def set_cap(self, value: int | float | None) -> None:
        """同步 ``cap_mhz``（0 或 None 表示清除显式 cap_mhz）。"""
        if value is None or int(value) <= 0:
            self._vf_cfg.pop("cap_mhz", None)
        else:
            self._vf_cfg["cap_mhz"] = int(value)
        self._recompute_curve(emit_signal=False)

    def set_fallback_cap(self, value: int | None) -> None:
        self._fallback_cap_mhz = int(value) if value and int(value) > 0 else None
        self._recompute_curve(emit_signal=False)

    def cap(self) -> int | None:
        raw = self._vf_cfg.get("cap_mhz")
        if raw is not None and int(raw) > 0:
            return int(raw)
        return self._fallback_cap_mhz

    def set_live_clock_mhz(self, clock_mhz: float | None) -> None:
        val = float(clock_mhz) if clock_mhz is not None and clock_mhz > 0 else None
        if val == self._live_clock_mhz:
            return
        self._live_clock_mhz = val
        if val is None:
            self._live_line.hide()
        else:
            self._live_line.setPos(val)
            self._live_line.show()

    def set_read_only(self, read_only: bool) -> None:
        self._read_only = bool(read_only)
        if self._read_only:
            self._dragging_pos = None
            self._plot_widget.viewport().setCursor(Qt.CursorShape.ArrowCursor)
        self._update_button_states()
        self._update_info()

    def is_read_only(self) -> bool:
        return self._read_only

    def set_refresh_enabled(self, enabled: bool) -> None:
        self.refresh_btn.setEnabled(bool(enabled))

    # ---------------------------------------------------------- 编辑动作 ----
    def _step_mhz(self) -> float:
        step_khz = max(1, int(self._vf_cfg.get("step_khz", DEFAULT_STEP_KHZ)))
        return step_khz / 1000.0

    def _snap_mhz(self, delta_mhz: float) -> float:
        step_khz = max(1, int(self._vf_cfg.get("step_khz", DEFAULT_STEP_KHZ)))
        snapped_khz = int(round((delta_mhz * 1000.0) / step_khz)) * step_khz
        min_khz = MIN_SAFE_DELTA_KHZ
        max_khz = MAX_SAFE_DELTA_KHZ
        if snapped_khz < min_khz:
            snapped_khz = min_khz
        elif snapped_khz > max_khz:
            snapped_khz = max_khz
        return snapped_khz / 1000.0

    def _unmodified_base_deltas(self) -> dict[int, int]:
        base_cfg = {
            k: v for k, v in self._vf_cfg.items() if k not in ("point_deltas", "cap_mhz")
        }
        return plan_segmented_vf_offsets(self._stock_points, base_cfg, fallback_cap_mhz=None)

    def move_point_frequency(self, pos: int, target_freq_mhz: float) -> bool:
        """按 Afterburner 方式垂直拖动第 ``pos`` 个有效节点到 ``target_freq_mhz``。"""
        if self._read_only or not (0 <= pos < len(self._active_points)):
            return False
        pt = self._active_points[pos]
        desired_delta = self._snap_mhz(float(target_freq_mhz) - pt.freq_mhz)
        self._apply_single_point_delta(pt, desired_delta)
        self._selected_pos = pos
        self._recompute_curve(emit_signal=True)
        return True

    def _apply_single_point_delta(self, pt: VfPoint, delta_mhz: float) -> None:
        base_map = self._unmodified_base_deltas()
        base_delta_mhz = base_map.get(pt.index, 0) / 1000.0
        pdeltas = self._vf_cfg.setdefault("point_deltas", {})
        if not isinstance(pdeltas, dict):
            pdeltas = {}
            self._vf_cfg["point_deltas"] = pdeltas
        key = str(pt.index)
        if abs(delta_mhz - base_delta_mhz) < 0.05:
            pdeltas.pop(key, None)
            if not pdeltas:
                self._vf_cfg.pop("point_deltas", None)
        else:
            pdeltas[key] = _clean_num(delta_mhz)
        # 若单点拉高超过原 cap_mhz，避免拖拽看似被锁死时无反馈：保持 cap 线提示，
        # 如果该点高于当前 cap_mhz，让用户决定是否拉平或清除 cap_mhz
        cap = self._vf_cfg.get("cap_mhz")
        if cap is not None and int(cap) > 0 and pt.freq_mhz + delta_mhz > int(cap) + 1.0:
            self._vf_cfg.pop("cap_mhz", None)
            self.capChanged.emit(0)

    def shift_curve(self, delta_mhz: float) -> bool:
        """整体上下平移有效曲线 ``delta_mhz``（等价 Afterburner Shift+拖拽）。"""
        if self._read_only or not self._active_points:
            return False
        step = self._snap_mhz(delta_mhz)
        if abs(step) < 0.05:
            return False
        min_mhz = MIN_SAFE_DELTA_KHZ / 1000.0
        max_mhz = MAX_SAFE_DELTA_KHZ / 1000.0
        protect_mv = float(self._vf_cfg.get("protect_below_mv", 650))

        knots = self._vf_cfg.get("knots")
        has_knots = isinstance(knots, list) and len(knots) >= 2
        if has_knots:
            new_knots: list[list[Any]] = []
            for item in knots:
                if not isinstance(item, (list, tuple)) or len(item) < 2:
                    continue
                v_mv = float(item[0])
                off = float(item[1])
                if v_mv > protect_mv:
                    off = max(min_mhz, min(max_mhz, self._snap_mhz(off + step)))
                new_knots.append([_clean_num(v_mv), _clean_num(off)])
            if new_knots:
                self._vf_cfg["knots"] = new_knots
        else:
            cur_off = float(self._vf_cfg.get("offset_mhz", 0))
            new_off = max(min_mhz, min(max_mhz, self._snap_mhz(cur_off + step)))
            if abs(new_off) < 0.05:
                self._vf_cfg.pop("offset_mhz", None)
            else:
                self._vf_cfg["offset_mhz"] = _clean_num(new_off)

        pdeltas = self._vf_cfg.get("point_deltas")
        if isinstance(pdeltas, dict) and pdeltas:
            shifted: dict[str, Any] = {}
            for k, v in pdeltas.items():
                nv = max(min_mhz, min(max_mhz, self._snap_mhz(float(v) + step)))
                shifted[str(k)] = _clean_num(nv)
            self._vf_cfg["point_deltas"] = shifted

        if "protect_below_mv" not in self._vf_cfg:
            self._vf_cfg["protect_below_mv"] = int(protect_mv)
        self._recompute_curve(emit_signal=True)
        return True

    def flatten_from_selected(self) -> bool:
        """以当前选中节点为起点向高电压拉平（设置 ``cap_mhz`` 并清理右侧低点）。"""
        if self._read_only or self._selected_pos is None:
            return False
        if not (0 <= self._selected_pos < len(self._active_points)):
            return False
        target_mhz = int(round(self._target_ys[self._selected_pos]))
        sel_mv = self._active_points[self._selected_pos].volt_mv
        pdeltas = self._vf_cfg.get("point_deltas")
        if isinstance(pdeltas, dict):
            for pt in self._active_points:
                if pt.volt_mv >= sel_mv and str(pt.index) in pdeltas:
                    pdeltas.pop(str(pt.index), None)
            if not pdeltas:
                self._vf_cfg.pop("point_deltas", None)
        self._vf_cfg["cap_mhz"] = target_mhz
        if "protect_below_mv" not in self._vf_cfg:
            self._vf_cfg["protect_below_mv"] = 650
        self.capChanged.emit(target_mhz)
        self._recompute_curve(emit_signal=True)
        return True

    def reset_point(self, pos: int) -> bool:
        """恢复单个节点的自定义偏移，回到分段基准曲线。"""
        if self._read_only or not (0 <= pos < len(self._active_points)):
            return False
        pdeltas = self._vf_cfg.get("point_deltas")
        if isinstance(pdeltas, dict):
            pdeltas.pop(str(self._active_points[pos].index), None)
            if not pdeltas:
                self._vf_cfg.pop("point_deltas", None)
        self._recompute_curve(emit_signal=True)
        return True

    def reset_curve(self) -> None:
        """清空所有偏移与封顶，恢复出厂曲线。"""
        if self._read_only:
            return
        protect_mv = self._vf_cfg.get("protect_below_mv", 650)
        self._vf_cfg = {"protect_below_mv": protect_mv}
        self.capChanged.emit(0)
        self._recompute_curve(emit_signal=True)

    # ---------------------------------------------------------- 重算与渲染 ----
    def _recompute_curve(self, *, emit_signal: bool) -> None:
        protect_mv = float(self._vf_cfg.get("protect_below_mv", 650))
        self._active_points = [
            p
            for p in self._stock_points
            if p.volt_mv >= protect_mv and p.freq_khz > 500000
        ]
        if not self._active_points:
            self._active_points = list(self._stock_points)

        self._targets_khz = plan_segmented_vf_offsets(
            self._stock_points,
            self._vf_cfg,
            fallback_cap_mhz=self._fallback_cap_mhz,
        )
        self._xs = [p.volt_mv for p in self._active_points]
        self._stock_ys = [p.freq_mhz for p in self._active_points]
        self._target_ys = [
            (p.freq_khz + self._targets_khz.get(p.index, 0)) / 1000.0
            for p in self._active_points
        ]

        if self._selected_pos is not None and not (
            0 <= self._selected_pos < len(self._active_points)
        ):
            self._selected_pos = None
        if self._hover_pos is not None and not (
            0 <= self._hover_pos < len(self._active_points)
        ):
            self._hover_pos = None

        self._refresh_visuals()
        self._update_button_states()
        if emit_signal:
            self.curveChanged.emit(self.vf_config())

    def _refresh_visuals(self) -> None:
        x_lo = int(min(self._xs) - 15) if self._xs else DEFAULT_X_RANGE[0]
        x_hi = int(max(self._xs) + 15) if self._xs else DEFAULT_X_RANGE[1]
        x_lo = min(x_lo, DEFAULT_X_RANGE[0])
        x_hi = max(x_hi, DEFAULT_X_RANGE[1])

        max_y = max(self._target_ys + self._stock_ys, default=3150.0)
        eff_cap = self.cap()
        if eff_cap is not None:
            max_y = max(max_y, float(eff_cap))
        y_lo = DEFAULT_Y_RANGE[0]
        y_hi = max(DEFAULT_Y_RANGE[1], int(math.ceil((max_y + 150.0) / 100.0) * 100))

        self._x_range = (x_lo, x_hi)
        self._y_range = (y_lo, y_hi)
        self._plot_item.setXRange(x_lo, x_hi, padding=0.015)
        self._plot_item.setYRange(y_lo, y_hi, padding=0.025)

        self._stock_line.setData(self._xs, self._stock_ys)
        self._line.setData(self._xs, self._target_ys)
        self._scatter.setData(x=self._xs, y=self._target_ys)

        focus_pos = self._dragging_pos if self._dragging_pos is not None else (
            self._hover_pos if self._hover_pos is not None else self._selected_pos
        )
        if focus_pos is not None and 0 <= focus_pos < len(self._active_points):
            fx = self._xs[focus_pos]
            fy = self._target_ys[focus_pos]
            self._highlight_scatter.setData(x=[fx], y=[fy])
            self._vline.setPos(fx)
            self._hline.setPos(fy)
            self._vline.show()
            self._hline.show()
        else:
            self._highlight_scatter.setData(x=[], y=[])
            self._vline.hide()
            self._hline.hide()

        if eff_cap is None:
            self._cap_line.hide()
        else:
            self._cap_line.setPos(float(eff_cap))
            self._cap_line.show()

        self._update_readout(focus_pos)
        self._update_info()
        self._update_button_states()

    def _update_readout(self, pos: int | None) -> None:
        if pos is None or not (0 <= pos < len(self._active_points)):
            self._readout_label.setText(
                "点击或拖动方块节点调整对应电压频率（可配合 Shift 整体上下移动）"
            )
            return
        pt = self._active_points[pos]
        target = self._target_ys[pos]
        delta = target - pt.freq_mhz
        sign = "+" if delta >= 0 else ""
        self._readout_label.setText(
            f"节点 #{pt.index}: {int(round(pt.volt_mv))} mV → "
            f"{_fmt_mhz(target)} MHz（出厂 {_fmt_mhz(pt.freq_mhz)}, {sign}{_fmt_mhz(delta)} MHz）"
        )

    def _update_info(self) -> None:
        src_text = "实卡点表" if self._stock_source == "live" else "参考点表"
        parts = [f"{src_text} {len(self._active_points)} 点"]
        eff_cap = self.cap()
        if eff_cap is not None:
            parts.append(f"cap {eff_cap} MHz")
        if self._read_only:
            parts.append("只读")
        self._info_label.setText(" · ".join(parts))

    def _update_button_states(self) -> None:
        editable = not self._read_only and bool(self._active_points)
        self.shift_down_btn.setEnabled(editable)
        self.shift_up_btn.setEnabled(editable)
        self.reset_btn.setEnabled(editable)
        has_sel = (
            editable
            and self._selected_pos is not None
            and 0 <= self._selected_pos < len(self._active_points)
        )
        self.flatten_btn.setEnabled(has_sel)

    # ---------------------------------------------------------- 鼠标交互 ----
    def _event_scene_pos(self, event: Any) -> QPointF:
        return self._plot_widget.mapToScene(event.position().toPoint())

    def _event_view_pos(self, event: Any) -> QPointF:
        return self._plot_item.getViewBox().mapSceneToView(self._event_scene_pos(event))

    def _nearest_index(self, event: Any, radius_px: float = _HIT_RADIUS_PX) -> int | None:
        if not self._active_points:
            return None
        scene_pos = self._event_scene_pos(event)
        view_box = self._plot_item.getViewBox()
        best: int | None = None
        best_dist = radius_px
        for pos, (vx, vy) in enumerate(zip(self._xs, self._target_ys)):
            pt_scene = view_box.mapViewToScene(QPointF(vx, vy))
            dist = math.hypot(pt_scene.x() - scene_pos.x(), pt_scene.y() - scene_pos.y())
            if dist <= best_dist:
                best_dist = dist
                best = pos
        return best

    def _handle_press(self, event: Any) -> bool:
        pos = self._nearest_index(event)
        button = event.button()
        if button == Qt.MouseButton.LeftButton:
            if pos is not None:
                self._selected_pos = pos
                self._update_button_states()
                if self._read_only:
                    self._refresh_visuals()
                    event.accept()
                    return True
                self._dragging_pos = pos
                self._drag_shift_mode = bool(
                    event.modifiers() & Qt.KeyboardModifier.ShiftModifier
                )
                self._drag_start_view_y = float(self._event_view_pos(event).y())
                self._drag_start_cfg = copy.deepcopy(self._vf_cfg)
                self._plot_widget.viewport().setCursor(Qt.CursorShape.SizeVerCursor)
                self._refresh_visuals()
                event.accept()
                return True
            if self._selected_pos is not None:
                self._selected_pos = None
                self._update_button_states()
                self._refresh_visuals()
        elif button == Qt.MouseButton.RightButton and not self._read_only and pos is not None:
            self._selected_pos = pos
            self._update_button_states()
            self._refresh_visuals()
            self._show_context_menu(event, pos)
            event.accept()
            return True
        return False

    def _show_context_menu(self, event: Any, pos: int) -> None:
        if not (0 <= pos < len(self._active_points)):
            return
        pt = self._active_points[pos]
        target_mhz = int(round(self._target_ys[pos]))
        menu = QMenu(self)
        act_flat = menu.addAction(
            f"从 {int(round(pt.volt_mv))} mV 锁频拉平（cap = {target_mhz} MHz）"
        )
        act_reset_pt = menu.addAction("恢复此点到分段基准")
        act_reset_all = menu.addAction("重置全部点位为出厂曲线")
        pdeltas = self._vf_cfg.get("point_deltas")
        if not isinstance(pdeltas, dict) or str(pt.index) not in pdeltas:
            act_reset_pt.setEnabled(False)
        chosen = menu.exec(event.globalPosition().toPoint())
        if chosen is act_flat:
            self.flatten_from_selected()
        elif chosen is act_reset_pt:
            self.reset_point(pos)
        elif chosen is act_reset_all:
            self.reset_curve()

    def _handle_double_click(self, event: Any) -> bool:
        if self._read_only or event.button() != Qt.MouseButton.LeftButton:
            return False
        pos = self._nearest_index(event)
        if pos is None:
            return False
        self._selected_pos = pos
        self._update_button_states()
        self.flatten_from_selected()
        event.accept()
        return True

    def _handle_move(self, event: Any) -> bool:
        if self._dragging_pos is not None and not self._read_only:
            view_y = float(self._event_view_pos(event).y())
            if self._drag_shift_mode:
                # 从拖拽起点快照整体偏移，避免累计四舍五入误差
                delta = view_y - self._drag_start_view_y
                had_diff = self._vf_cfg != self._drag_start_cfg
                self._vf_cfg = copy.deepcopy(self._drag_start_cfg)
                if not self.shift_curve(delta) and had_diff:
                    self._recompute_curve(emit_signal=True)
            else:
                self.move_point_frequency(self._dragging_pos, view_y)
            event.accept()
            return True

        pos = self._nearest_index(event)
        if pos != self._hover_pos:
            self._hover_pos = pos
            self._refresh_visuals()
        cursor = (
            Qt.CursorShape.SizeVerCursor
            if (pos is not None and not self._read_only)
            else Qt.CursorShape.PointingHandCursor
            if pos is not None
            else Qt.CursorShape.ArrowCursor
        )
        self._plot_widget.viewport().setCursor(cursor)
        return False

    def eventFilter(self, watched: Any, event: QEvent) -> bool:  # noqa: N802
        if watched is self._plot_widget.viewport():
            etype = event.type()
            if etype == QEvent.Type.MouseButtonPress:
                if self._handle_press(event):
                    return True
            elif etype == QEvent.Type.MouseButtonDblClick:
                if self._handle_double_click(event):
                    return True
            elif etype == QEvent.Type.MouseMove:
                if self._handle_move(event):
                    return True
            elif etype == QEvent.Type.MouseButtonRelease:
                if self._dragging_pos is not None:
                    self._dragging_pos = None
                    self._drag_shift_mode = False
                    self._drag_start_cfg = {}
                    self._plot_widget.viewport().setCursor(Qt.CursorShape.ArrowCursor)
                    self._refresh_visuals()
                    return True
            elif etype == QEvent.Type.Leave:
                if self._dragging_pos is None and self._hover_pos is not None:
                    self._hover_pos = None
                    self._plot_widget.viewport().setCursor(Qt.CursorShape.ArrowCursor)
                    self._refresh_visuals()
        return super().eventFilter(watched, event)
