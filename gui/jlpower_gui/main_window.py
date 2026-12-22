"""主窗口：左侧导航 + 顶部全局状态栏 + 页面堆栈。

Phase 1 只包含 5 个页面的占位页与全局状态栏；后续阶段会把
``pages/`` 下的真实页面替换进 ``self._stack``。
"""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QStatusBar,
    QStyle,
    QVBoxLayout,
    QWidget,
)

from .dbus_bridge import DbusBridge
from .pages.cpu_page import CpuPage
from .pages.dashboard import DashboardPage
from .pages.gpu_page import GpuPage
from .pages.system_page import SystemPage
from .telemetry import TelemetryService
from .theme import THEME_LABELS, THEME_MODES, ThemeManager

APP_TITLE = "jlpower 控制面板"

#: (页面 key, 导航文字, 图标主题名, 标准图标回退)
NAV_ITEMS: tuple[tuple[str, str, str, QStyle.StandardPixmap], ...] = (
    (
        "overview",
        "总览与监控",
        "utilities-system-monitor",
        QStyle.StandardPixmap.SP_ComputerIcon,
    ),
    (
        "cpu",
        "CPU & SMU",
        "cpu",
        QStyle.StandardPixmap.SP_FileDialogDetailedView,
    ),
    (
        "gpu",
        "NVIDIA 显卡",
        "video-display",
        QStyle.StandardPixmap.SP_MediaPlay,
    ),
    (
        "cooling",
        "散热与水冷",
        "weather-windy",
        QStyle.StandardPixmap.SP_BrowserReload,
    ),
    (
        "system",
        "系统与自动化",
        "preferences-system",
        QStyle.StandardPixmap.SP_FileDialogContentsView,
    ),
)

#: 页面 key -> (标题, 简介, 计划阶段, 规划功能)
PAGE_PLACEHOLDERS: dict[str, tuple[str, str, str, str]] = {
    "overview": (
        "总览与实时监控",
        "8 个场景档位卡片一键切换，下方 60 秒滚动窗口同屏显示整机功耗、核心温度与频率 / 风扇曲线。",
        "Phase 2",
        "8 档卡片网格 · 功耗 / 温度 / 频率与风扇 3 组 PyQtGraph 实时曲线 · 1s 只读遥测",
    ),
    "cpu": (
        "CPU & SMU 调优",
        "STAPM / Slow / Fast PPT、Tctl 温度墙、最大频率、EPP、核心数，以及 Curve Optimizer 与 Curve Shaper。",
        "Phase 3",
        "PPT / Tctl / 频率上限 / EPP / 在线核心数 · 全局 CO 滑块 · Curve Shaper 5 频段矩阵",
    ),
    "gpu": (
        "NVIDIA 显卡调优",
        "Dynamic Boost、cTGP Offset、核心与显存偏移，以及微星小飞机风格 频率/电压 V/F 曲线编辑器；D3cold 时自动锁定为只读。",
        "Phase 3",
        "Dynamic Boost / cTGP 滑块 · Core / Memory Offset · 微星小飞机风格 V/F 点表曲线与锁频拉平",
    ),
    "cooling": (
        "散热与外置水冷协同",
        "内置双风扇模式与曲线预览，以及外置 240 水冷泵与压风双节点遥测联动。",
        "Phase 4",
        "SetFan 模式 / 曲线预览 · 水泵 45% 最低占空比钳位 · 0 RPM 堵转告警 · 自动联动 / 手动滑块",
    ),
    "system": (
        "系统、外设与自动化",
        "电池限充、键盘背光、辅助开关、MUX 切换与内核优化自检，以及进程感知规则编辑。",
        "Phase 5",
        "电池限充 · SetKbd · SetAuxSwitch · MUX 状态与重启切换 · 内核自检 · [watcher] 规则编辑",
    ),
}


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        result = float(value)
        return result if result == result else None
    if isinstance(value, str):
        try:
            result = float(value.strip())
        except ValueError:
            return None
        return result if result == result else None
    return None


def _result_detail(result: dict[str, Any]) -> str:
    error = result.get("error")
    if error:
        return str(error)
    steps = result.get("steps")
    if isinstance(steps, list):
        for step in steps:
            if (
                isinstance(step, dict)
                and step.get("ok") is False
                and not step.get("skipped")
            ):
                name = step.get("name") or "步骤"
                detail = step.get("detail") or ""
                return f"{name} {detail}".strip()
    step = result.get("step")
    if isinstance(step, dict) and step.get("ok") is False:
        return str(step.get("detail") or step.get("name") or "未知错误")
    return "未知错误"


class _Chip(QFrame):
    """顶部栏的小指标卡。"""

    def __init__(self, title: str, value: str = "—", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("Chip")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 4, 10, 4)
        layout.setSpacing(0)
        self.title_label = QLabel(title, self)
        self.title_label.setObjectName("ChipTitle")
        self.value_label = QLabel(value, self)
        self.value_label.setObjectName("ChipValue")
        layout.addWidget(self.title_label)
        layout.addWidget(self.value_label)

    def set_value(self, text: str) -> None:
        self.value_label.setText(text)


class TopBar(QFrame):
    """顶部全局状态栏：档位徽章、关键芯片、主题切换与全局动作。"""

    reapply_requested = Signal()
    restore_requested = Signal()
    theme_mode_selected = Signal(str)

    def __init__(self, theme: ThemeManager, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("TopBar")
        self.setFixedHeight(66)
        self._theme = theme
        self.chips: dict[str, QLabel] = {}
        self._build_ui()
        self.set_connecting_badge()

    # ---------------------------------------------------------- 构建 ----
    def _build_ui(self) -> None:
        layout = QHBoxLayout(self)
        layout.setContentsMargins(18, 8, 18, 8)
        layout.setSpacing(10)

        # 当前生效档位徽章
        self.badge = QFrame(self)
        self.badge.setObjectName("ProfileBadge")
        badge_layout = QHBoxLayout(self.badge)
        badge_layout.setContentsMargins(12, 5, 12, 5)
        badge_layout.setSpacing(6)
        self.badge_name = QLabel("正在连接…", self.badge)
        self.badge_name.setObjectName("BadgeName")
        self.badge_sep = QLabel("·", self.badge)
        self.badge_sep.setObjectName("BadgeSep")
        self.badge_label = QLabel("", self.badge)
        self.badge_label.setObjectName("BadgeLabel")
        badge_layout.addWidget(self.badge_name)
        badge_layout.addWidget(self.badge_sep)
        badge_layout.addWidget(self.badge_label)
        layout.addWidget(self.badge)

        layout.addSpacing(4)

        # 关键芯片
        for key, title in (
            ("power", "电源"),
            ("ec", "EC 物理键"),
            ("dgpu", "dGPU"),
            ("wall", "整机功耗"),
        ):
            chip = _Chip(title, "—", self)
            self.chips[key] = chip.value_label
            layout.addWidget(chip)

        layout.addStretch(1)

        # 主题三态切换
        self.theme_combo = QComboBox(self)
        self.theme_combo.setToolTip("主题：跟随系统 / 深色 / 浅色")
        self.theme_combo.setMinimumWidth(98)
        for mode in THEME_MODES:
            self.theme_combo.addItem(THEME_LABELS[mode], mode)
        self.sync_theme_mode(self._theme.mode)
        self.theme_combo.currentIndexChanged.connect(self._on_theme_index_changed)
        layout.addWidget(self.theme_combo)

        self.reapply_btn = QPushButton("重新应用", self)
        self.reapply_btn.setObjectName("PrimaryButton")
        self.reapply_btn.setToolTip("Reapply：重新下发当前档位的全部设置（不切换档位）")
        self.reapply_btn.clicked.connect(self.reapply_requested.emit)
        layout.addWidget(self.reapply_btn)

        self.restore_btn = QPushButton("恢复出厂", self)
        self.restore_btn.setObjectName("DangerButton")
        self.restore_btn.setToolTip("Restore：恢复出厂安全功耗设置")
        self.restore_btn.clicked.connect(self.restore_requested.emit)
        layout.addWidget(self.restore_btn)

    # ---------------------------------------------------------- 对外 ----
    def sync_theme_mode(self, mode: str) -> None:
        index = self.theme_combo.findData(mode)
        if index >= 0 and index != self.theme_combo.currentIndex():
            self.theme_combo.blockSignals(True)
            self.theme_combo.setCurrentIndex(index)
            self.theme_combo.blockSignals(False)

    def set_chip(self, key: str, text: str) -> None:
        label = self.chips.get(key)
        if label is not None:
            label.setText(text)

    def reset_chips(self) -> None:
        for label in self.chips.values():
            label.setText("—")

    def set_profile_badge(self, name: str, label: str = "") -> None:
        self.badge.setProperty("offline", False)
        self.badge_name.setProperty("offline", False)
        self.badge_name.setText(name or "—")
        self.badge_label.setText(label or "")
        has_label = bool(label)
        self.badge_sep.setVisible(has_label)
        self.badge_label.setVisible(has_label)
        self._repolish_badge()

    def set_connecting_badge(self) -> None:
        self.badge.setProperty("offline", False)
        self.badge_name.setProperty("offline", False)
        self.badge_name.setText("正在连接…")
        self.badge_label.setText("")
        self.badge_sep.setVisible(False)
        self.badge_label.setVisible(False)
        self._repolish_badge()

    def set_online(self, online: bool) -> None:
        if not online:
            return
        self.badge.setProperty("offline", False)
        self.badge_name.setProperty("offline", False)
        self._repolish_badge()

    def set_offline_badge(self) -> None:
        self.badge.setProperty("offline", True)
        self.badge_name.setProperty("offline", True)
        self.badge_name.setText("守护进程未连接")
        self.badge_label.setText("")
        self.badge_sep.setVisible(False)
        self.badge_label.setVisible(False)
        self._repolish_badge()
        self.reset_chips()

    # ---------------------------------------------------------- 内部 ----
    def _on_theme_index_changed(self, index: int) -> None:
        mode = self.theme_combo.itemData(index)
        if isinstance(mode, str) and mode:
            self.theme_mode_selected.emit(mode)

    def _repolish_badge(self) -> None:
        for widget in (self.badge, self.badge_name):
            style = widget.style()
            style.unpolish(widget)
            style.polish(widget)
            widget.update()


class MainWindow(QMainWindow):
    """主窗口。"""

    def __init__(
        self,
        theme: ThemeManager,
        bridge: DbusBridge,
        telemetry: TelemetryService | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.theme = theme
        self.bridge = bridge
        self.telemetry = telemetry
        self._status: dict[str, Any] = {}
        self._online: bool | None = None
        self._wall_w: float | None = None
        self._dc_in_w: float | None = None
        self._nav_buttons: list[QPushButton] = []

        self.setWindowTitle(APP_TITLE)
        self.setMinimumSize(1200, 720)
        self.resize(1400, 880)

        self._build_ui()
        self._connect_signals()
        self._init_state()

    # ---------------------------------------------------------- 构建 ----
    def _build_ui(self) -> None:
        root = QWidget(self)
        root.setObjectName("Root")
        self.setCentralWidget(root)
        outer = QHBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        outer.addWidget(self._build_sidebar())

        right = QWidget(root)
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(0)

        self.topbar = TopBar(self.theme, right)
        right_layout.addWidget(self.topbar)

        self._stack = QStackedWidget(right)
        self._stack.setObjectName("Pages")
        for key, _title, _icon, _fallback in NAV_ITEMS:
            if key == "overview":
                self.dashboard = DashboardPage(
                    self.theme, self.bridge, self.telemetry, self._stack
                )
                self._stack.addWidget(self.dashboard)
            elif key == "cpu":
                self.cpu_page = CpuPage(
                    self.theme, self.bridge, self.telemetry, self._stack
                )
                self._stack.addWidget(self.cpu_page)
            elif key == "gpu":
                self.gpu_page = GpuPage(
                    self.theme, self.bridge, self.telemetry, self._stack
                )
                self._stack.addWidget(self.gpu_page)
            elif key == "system":
                self.system_page = SystemPage(
                    self.theme, self.bridge, self.telemetry, self._stack
                )
                self._stack.addWidget(self.system_page)
            else:
                self._stack.addWidget(self._build_placeholder_page(key))
        right_layout.addWidget(self._stack, 1)

        outer.addWidget(right, 1)

        status_bar = QStatusBar(self)
        status_bar.setSizeGripEnabled(False)
        self._status_bar = status_bar
        self.setStatusBar(status_bar)
        self._conn_label = QLabel("正在连接 jlpowerd…", status_bar)
        self._conn_label.setObjectName("ConnLabel")
        status_bar.addPermanentWidget(self._conn_label)
        status_bar.showMessage("正在连接 jlpowerd…")
        self.dashboard.message.connect(self._show_dashboard_message)
        self.cpu_page.message.connect(self._show_dashboard_message)
        self.gpu_page.message.connect(self._show_dashboard_message)
        self.system_page.message.connect(self._show_dashboard_message)

        self._select_page(0)

    def _build_sidebar(self) -> QFrame:
        sidebar = QFrame(self)
        sidebar.setObjectName("Sidebar")
        sidebar.setFixedWidth(208)
        layout = QVBoxLayout(sidebar)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        brand = QVBoxLayout()
        brand.setContentsMargins(18, 18, 18, 12)
        brand.setSpacing(2)
        title = QLabel("jlpower", sidebar)
        title.setObjectName("BrandTitle")
        subtitle = QLabel("蛟龙 16 Pro 控制中心", sidebar)
        subtitle.setObjectName("BrandSub")
        brand.addWidget(title)
        brand.addWidget(subtitle)
        layout.addLayout(brand)

        self._nav_group = QButtonGroup(self)
        self._nav_group.setExclusive(True)
        nav_layout = QVBoxLayout()
        nav_layout.setContentsMargins(0, 4, 0, 0)
        nav_layout.setSpacing(2)
        for index, (key, nav_title, icon_name, fallback) in enumerate(NAV_ITEMS):
            button = QPushButton(nav_title, sidebar)
            button.setObjectName("NavButton")
            button.setCheckable(True)
            button.setIcon(self._nav_icon(icon_name, fallback))
            button.setIconSize(QSize(18, 18))
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setToolTip(f"{nav_title}（{PAGE_PLACEHOLDERS[key][2]}）")
            button.clicked.connect(
                lambda _checked=False, i=index: self._select_page(i)
            )
            self._nav_group.addButton(button, index)
            nav_layout.addWidget(button)
            self._nav_buttons.append(button)
        layout.addLayout(nav_layout)
        layout.addStretch(1)

        foot = QLabel("D-Bus · org.jlpower.Control\n非 root 前端", sidebar)
        foot.setObjectName("SidebarFoot")
        foot.setContentsMargins(18, 0, 18, 14)
        foot.setWordWrap(True)
        layout.addWidget(foot)
        return sidebar

    def _nav_icon(self, theme_name: str, fallback: QStyle.StandardPixmap) -> QIcon:
        icon = QIcon.fromTheme(theme_name)
        if icon.isNull():
            icon = self.style().standardIcon(fallback)
        return icon

    def _build_placeholder_page(self, key: str) -> QWidget:
        title, desc, phase, features = PAGE_PLACEHOLDERS[key]
        page = QWidget(self)
        page.setObjectName("PageRoot")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)

        head = QHBoxLayout()
        head.setSpacing(10)
        title_label = QLabel(title, page)
        title_label.setObjectName("PageTitle")
        phase_tag = QLabel(phase, page)
        phase_tag.setObjectName("PhaseTag")
        head.addWidget(title_label)
        head.addWidget(phase_tag, 0, Qt.AlignmentFlag.AlignVCenter)
        head.addStretch(1)
        layout.addLayout(head)

        desc_label = QLabel(desc, page)
        desc_label.setObjectName("PageDesc")
        desc_label.setWordWrap(True)
        layout.addWidget(desc_label)

        card = QFrame(page)
        card.setObjectName("PageCard")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(28, 26, 28, 26)
        card_layout.setSpacing(10)
        card_title = QLabel(f"{phase} 将在此实现", card)
        card_title.setObjectName("PlaceholderTitle")
        card_text = QLabel(features, card)
        card_text.setObjectName("PlaceholderText")
        card_text.setWordWrap(True)
        hint = QLabel(
            "当前为 Phase 1 骨架占位页：左侧导航、顶部状态栏、三态主题切换与 D-Bus 异步桥已就绪。",
            card,
        )
        hint.setObjectName("PlaceholderText")
        hint.setWordWrap(True)
        card_layout.addWidget(card_title)
        card_layout.addWidget(card_text)
        card_layout.addWidget(hint)
        card_layout.addStretch(1)
        layout.addWidget(card, 1)
        return page

    # ---------------------------------------------------------- 信号 ----
    def _connect_signals(self) -> None:
        self.topbar.reapply_requested.connect(self._on_reapply)
        self.topbar.restore_requested.connect(self._on_restore)
        self.topbar.theme_mode_selected.connect(self._on_theme_mode_selected)
        self.theme.mode_changed.connect(self.topbar.sync_theme_mode)

        self.bridge.status_updated.connect(self._on_status_updated)
        self.bridge.profile_changed.connect(self._on_profile_changed)
        self.bridge.connection_changed.connect(self._on_connection_changed)
        self.bridge.mux_change_pending.connect(self._on_mux_change_pending)
        if self.telemetry is not None:
            self.telemetry.sample.connect(self._on_telemetry_sample)

    def _init_state(self) -> None:
        self.topbar.set_connecting_badge()
        self._set_conn_label("正在连接 jlpowerd…", "idle")
        self._online = None

    # ---------------------------------------------------------- 导航 ----
    def _select_page(self, index: int) -> None:
        if not (0 <= index < self._stack.count()):
            return
        self._stack.setCurrentIndex(index)
        button = self._nav_buttons[index]
        if not button.isChecked():
            button.setChecked(True)

    # ---------------------------------------------------------- 主题 ----
    def _on_theme_mode_selected(self, mode: str) -> None:
        self.theme.set_mode(mode)
        label = THEME_LABELS.get(mode, mode)
        self._status_bar.showMessage(f"主题：{label}", 2500)

    # ---------------------------------------------------------- 状态栏 ----
    def _set_conn_label(self, text: str, state: str) -> None:
        self._conn_label.setText(text)
        self._conn_label.setProperty("state", state)
        style = self._conn_label.style()
        style.unpolish(self._conn_label)
        style.polish(self._conn_label)
        self._conn_label.update()

    def _on_connection_changed(self, online: bool, message: str) -> None:
        self._online = bool(online)
        if online:
            self.topbar.set_online(True)
            self._set_conn_label("● 已连接 jlpowerd", "ok")
            self._status_bar.showMessage("已连接 jlpowerd", 3000)
            self.bridge.refresh_status()
            return
        self.topbar.set_offline_badge()
        self._set_conn_label("● 守护进程未连接", "off")
        detail = (message or "").strip()
        if detail and detail != "守护进程未连接":
            text = f"守护进程未连接 — {detail}"
        else:
            text = "守护进程未连接"
        self._status_bar.showMessage(text[:200], 8000)

    def _on_status_updated(self, status: dict) -> None:
        if not isinstance(status, dict) or not status:
            return
        self._status = status
        self._update_topbar(status)

    def _update_topbar(self, status: dict[str, Any]) -> None:
        # 当前档位徽章
        profile = status.get("profile")
        label = status.get("profile_label")
        if isinstance(profile, str) and profile:
            self.topbar.set_profile_badge(profile, str(label or ""))
        else:
            self.topbar.set_profile_badge("—", "")

        # 电源 / 电池
        ac_online = status.get("ac_online")
        battery = status.get("battery") if isinstance(status.get("battery"), dict) else {}
        capacity = _to_float(battery.get("capacity"))
        cap_txt = f"{capacity:.0f}%" if capacity is not None else "—"
        if ac_online is True:
            power_txt = f"AC 插电 · {cap_txt}"
        elif ac_online is False:
            runtime = status.get("runtime") if isinstance(status.get("runtime"), dict) else {}
            power_w = _to_float(runtime.get("power_w"))
            power_txt = (
                f"电池 {power_w:.1f} W · {cap_txt}"
                if power_w is not None
                else f"电池 · {cap_txt}"
            )
        else:
            power_txt = "—"
        self.topbar.set_chip("power", power_txt)

        # EC 物理键模式
        ec = status.get("ec") if isinstance(status.get("ec"), dict) else {}
        ec_txt = "—"
        if ec.get("available") is False:
            ec_txt = "不可用"
        else:
            mode = ec.get("mode")
            mode_label: str | None = None
            mode_value: int | None = None
            if isinstance(mode, dict):
                raw_label = mode.get("label")
                mode_label = str(raw_label) if raw_label else None
                raw_value = mode.get("value")
                if isinstance(raw_value, int) and not isinstance(raw_value, bool):
                    mode_value = raw_value & 0xFF
            elif isinstance(mode, str) and mode:
                mode_label = mode
            if mode_label:
                ec_txt = (
                    f"{mode_label} 0x{mode_value:02X}"
                    if mode_value is not None
                    else mode_label
                )
        self.topbar.set_chip("ec", ec_txt)

        # dGPU 电源状态（只消费 daemon 已读取的数据，本进程不探测 GPU）
        state = status.get("dgpu_power_state")
        state_txt = state if isinstance(state, str) else ""
        dgpu = status.get("dgpu") if isinstance(status.get("dgpu"), dict) else {}
        if state_txt in ("D3hot", "D3cold") or dgpu.get("suspended") is True:
            dgpu_txt = f"{state_txt or 'D3cold'} 休眠"
        elif state_txt:
            temperature = _to_float(dgpu.get("temp_c"))
            if dgpu.get("present") is False:
                dgpu_txt = f"{state_txt} · 未检测到"
            elif temperature is not None:
                dgpu_txt = f"{state_txt} {temperature:.0f}℃"
            else:
                dgpu_txt = state_txt
        else:
            dgpu_txt = "—"
        self.topbar.set_chip("dgpu", dgpu_txt)

        # 整机功耗（telemetry 每秒更新；status 里若带 wall_w 则仅在无 DC-IN 时采用）
        wall = _to_float(status.get("wall_w"))
        if wall is not None:
            self._wall_w = wall
        if self._dc_in_w is None:
            self.topbar.set_chip(
                "wall", f"{self._wall_w:.1f} W (估)" if self._wall_w is not None else "— W"
            )

    def set_wall_power(self, watts: float | None) -> None:
        """由 telemetry 更新顶部「整机功耗」芯片。"""
        self._wall_w = watts
        if self._dc_in_w is None:
            self.topbar.set_chip(
                "wall", f"{watts:.1f} W (估)" if watts is not None else "— W"
            )

    def _on_telemetry_sample(self, data: dict) -> None:
        if not isinstance(data, dict):
            return
        watts = _to_float(data.get("wall_w"))
        self._wall_w = watts
        ecp = data.get("ec_power") if isinstance(data.get("ec_power"), dict) else {}
        dc_in = _to_float(ecp.get("dc_in_w"))
        self._dc_in_w = dc_in
        if dc_in is not None:
            self.topbar.set_chip("wall", f"{dc_in:.0f} W (DC)")
        elif watts is not None:
            self.topbar.set_chip("wall", f"{watts:.1f} W (估)")
        else:
            self.topbar.set_chip("wall", "— W")

    def _show_dashboard_message(self, text: str) -> None:
        self._status_bar.showMessage(str(text)[:200], 6000)

    # ---------------------------------------------------------- 档位事件 ----
    def _on_profile_changed(self, data: dict) -> None:
        if not isinstance(data, dict):
            return
        if data.get("ok") is False:
            detail = _result_detail(data)
            self._status_bar.showMessage(f"档位应用失败：{detail}"[:200], 8000)
        elif isinstance(data.get("profile"), str) and data.get("profile"):
            label = data.get("label") or data.get("profile_label") or ""
            self.topbar.set_profile_badge(str(data["profile"]), str(label))
            if label:
                self._status_bar.showMessage(f"已切换档位：{label}", 4000)
        self.bridge.refresh_status()

    def _on_mux_change_pending(self, current: str, wanted: str) -> None:
        message = f"MUX 待重启切换：{current or '?'} → {wanted or '?'}"
        self._status_bar.showMessage(message, 8000)

    # ---------------------------------------------------------- 动作 ----
    def _on_reapply(self) -> None:
        self.topbar.reapply_btn.setEnabled(False)
        self._status_bar.showMessage("正在重新应用当前档位…")

        def done(result: Any) -> None:
            self.topbar.reapply_btn.setEnabled(True)
            if isinstance(result, dict) and result.get("ok") is False:
                detail = _result_detail(result)
                self._status_bar.showMessage(f"重新应用失败：{detail}"[:200], 8000)
            else:
                self._status_bar.showMessage("已重新应用当前档位", 4000)
            self.bridge.refresh_status()

        def failed(message: str) -> None:
            self.topbar.reapply_btn.setEnabled(True)
            self._status_bar.showMessage(f"重新应用失败：{message}"[:200], 8000)

        self.bridge.call_async("Reapply", callback=done, err_callback=failed)

    def _on_restore(self) -> None:
        box = QMessageBox(self)
        box.setWindowTitle("恢复出厂设置")
        box.setIcon(QMessageBox.Icon.Warning)
        box.setText("恢复出厂安全功耗设置？")
        box.setInformativeText(
            "将退出当前档位并回到默认功耗 / 风扇 / 显卡状态。\n"
            "该操作不会修改配置文件与 MUX 设置。"
        )
        box.setStandardButtons(
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        box.setDefaultButton(QMessageBox.StandardButton.No)
        yes_button = box.button(QMessageBox.StandardButton.Yes)
        no_button = box.button(QMessageBox.StandardButton.No)
        if yes_button is not None:
            yes_button.setText("恢复出厂")
        if no_button is not None:
            no_button.setText("取消")
        if box.exec() != QMessageBox.StandardButton.Yes:
            return

        self.topbar.restore_btn.setEnabled(False)
        self._status_bar.showMessage("正在恢复出厂设置…")

        def done(result: Any) -> None:
            self.topbar.restore_btn.setEnabled(True)
            if isinstance(result, dict) and result.get("ok") is False:
                detail = _result_detail(result)
                self._status_bar.showMessage(f"恢复出厂失败：{detail}"[:200], 8000)
            else:
                self._status_bar.showMessage("已恢复出厂安全设置", 4000)
            self.bridge.refresh_status()

        def failed(message: str) -> None:
            self.topbar.restore_btn.setEnabled(True)
            self._status_bar.showMessage(f"恢复出厂失败：{message}"[:200], 8000)

        self.bridge.call_async("Restore", callback=done, err_callback=failed)
