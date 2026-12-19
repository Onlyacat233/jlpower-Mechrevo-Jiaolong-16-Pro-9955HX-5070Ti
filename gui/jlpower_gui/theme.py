"""jlpower-gui 主题系统。

三态主题（``auto`` 跟随系统 / ``dark`` 深色 / ``light`` 浅色）持久化到
``~/.config/jlpower-gui/settings.toml``。每次切换都会同步：

* ``QApplication.setPalette(...)`` 与 ``setStyleSheet(...)``（QSS）；
* 所有已注册的 PyQtGraph 图表背景、坐标轴、网格与图例配色；
* 可选的自定义图表钩子 ``plot.apply_theme(pg_colors)``。
"""

from __future__ import annotations

import json
import os
import re
import sys
import tomllib
from pathlib import Path
from string import Template
from typing import Any

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QColor, QGuiApplication, QPalette
from PySide6.QtWidgets import QApplication

# ---------------------------------------------------------------- 常量 ----
THEME_AUTO = "auto"
THEME_DARK = "dark"
THEME_LIGHT = "light"
THEME_MODES = (THEME_AUTO, THEME_DARK, THEME_LIGHT)
THEME_LABELS = {
    THEME_AUTO: "跟随系统",
    THEME_DARK: "深色",
    THEME_LIGHT: "浅色",
}

DARK = "dark"
LIGHT = "light"
RESOLVED_SCHEMES = (DARK, LIGHT)

# 统一色彩 Token（docs/09 §3.1 表格中的值严格一致，其余为派生辅助色）
DARK_TOKENS: dict[str, str] = {
    "bg_window": "#111418",
    "bg_sidebar": "#171B21",
    "bg_card": "#1E242D",
    "bg_input": "#151A21",
    "bg_hover": "#252E3A",
    "bg_active": "#2C3747",
    "border": "#2D3542",
    "border_strong": "#3E4A5C",
    "text_main": "#E8EDF5",
    "text_muted": "#8E9BAE",
    "text_dim": "#6A7688",
    "accent": "#3B82F6",
    "accent_hover": "#60A5FA",
    "accent_soft": "rgba(59, 130, 246, 0.18)",
    "on_accent": "#FFFFFF",
    "ok": "#22C55E",
    "warn": "#F59E0B",
    "danger": "#EF4444",
    "danger_soft": "rgba(239, 68, 68, 0.15)",
}

LIGHT_TOKENS: dict[str, str] = {
    "bg_window": "#F4F6F9",
    "bg_sidebar": "#EBEEF3",
    "bg_card": "#FFFFFF",
    "bg_input": "#FFFFFF",
    "bg_hover": "#EEF2F8",
    "bg_active": "#E2E9F3",
    "border": "#D7DEE8",
    "border_strong": "#B9C4D3",
    "text_main": "#1A202C",
    "text_muted": "#5E6B7E",
    "text_dim": "#8B97A8",
    "accent": "#2563EB",
    "accent_hover": "#1D4ED8",
    "accent_soft": "rgba(37, 99, 235, 0.10)",
    "on_accent": "#FFFFFF",
    "ok": "#16A34A",
    "warn": "#D97706",
    "danger": "#DC2626",
    "danger_soft": "rgba(220, 38, 38, 0.10)",
}

TOKENS: dict[str, dict[str, str]] = {DARK: DARK_TOKENS, LIGHT: LIGHT_TOKENS}

_SERIES_DARK = (
    "#60A5FA", "#34D399", "#FBBF24", "#F87171",
    "#A78BFA", "#22D3EE", "#FB923C", "#F472B6",
)
_SERIES_LIGHT = (
    "#2563EB", "#059669", "#D97706", "#DC2626",
    "#7C3AED", "#0891B2", "#EA580C", "#DB2777",
)

# ---------------------------------------------------------------- QSS ----
_QSS_TEMPLATE = Template(
    """
* { outline: none; }
QWidget { color: $text_main; font-size: 13px; }
QMainWindow, QWidget#Root { background-color: $bg_window; }

/* ---------- 左侧导航 ---------- */
QFrame#Sidebar { background-color: $bg_sidebar; border-right: 1px solid $border; }
QLabel#BrandTitle { font-size: 19px; font-weight: 700; color: $text_main; }
QLabel#BrandSub { font-size: 11px; color: $text_muted; }
QLabel#SidebarFoot { font-size: 10px; color: $text_dim; }
QPushButton#NavButton {
    text-align: left;
    padding: 9px 12px 9px 15px;
    border: none;
    border-left: 3px solid transparent;
    border-radius: 0px;
    background-color: transparent;
    color: $text_muted;
    font-size: 13px;
}
QPushButton#NavButton:hover { background-color: $bg_hover; color: $text_main; }
QPushButton#NavButton:checked {
    background-color: $accent_soft;
    color: $text_main;
    border-left: 3px solid $accent;
    font-weight: 600;
}

/* ---------- 顶部状态栏 ---------- */
QFrame#TopBar { background-color: $bg_card; border-bottom: 1px solid $border; }
QFrame#ProfileBadge {
    background-color: $accent_soft;
    border: 1px solid $border;
    border-radius: 8px;
}
QFrame#ProfileBadge[offline="true"] {
    background-color: $danger_soft;
    border: 1px solid $danger;
}
QLabel#BadgeName { font-size: 14px; font-weight: 700; color: $accent; }
QLabel#BadgeName[offline="true"] { color: $danger; }
QLabel#BadgeLabel { font-size: 14px; font-weight: 600; color: $text_main; }
QLabel#BadgeSep { color: $text_muted; }
QFrame#Chip {
    background-color: $bg_window;
    border: 1px solid $border;
    border-radius: 8px;
}
QLabel#ChipTitle { font-size: 10px; font-weight: 600; color: $text_muted; }
QLabel#ChipValue {
    font-size: 12px;
    font-weight: 600;
    color: $text_main;
    font-family: "JetBrains Mono", "DejaVu Sans Mono", "Noto Sans Mono", monospace;
}

/* ---------- 通用控件 ---------- */
QComboBox {
    background-color: $bg_input;
    color: $text_main;
    border: 1px solid $border;
    border-radius: 6px;
    padding: 5px 10px;
    min-height: 20px;
}
QComboBox:hover { border-color: $border_strong; }
QComboBox:focus { border-color: $accent; }
QComboBox::drop-down { border: none; width: 20px; }
QComboBox QAbstractItemView {
    background-color: $bg_card;
    color: $text_main;
    border: 1px solid $border;
    selection-background-color: $accent;
    selection-color: $on_accent;
    outline: none;
}
QPushButton {
    background-color: $bg_input;
    color: $text_main;
    border: 1px solid $border;
    border-radius: 6px;
    padding: 6px 14px;
}
QPushButton:hover { background-color: $bg_hover; border-color: $border_strong; }
QPushButton:pressed { background-color: $bg_active; }
QPushButton:disabled { color: $text_dim; border-color: $border; }
QPushButton#PrimaryButton {
    background-color: $accent;
    border: 1px solid $accent;
    color: $on_accent;
    font-weight: 600;
}
QPushButton#PrimaryButton:hover { background-color: $accent_hover; border-color: $accent_hover; }
QPushButton#PrimaryButton:pressed { background-color: $accent; }
QPushButton#PrimaryButton:disabled { background-color: $bg_active; border-color: $border; color: $text_dim; }
QPushButton#DangerButton {
    background-color: transparent;
    border: 1px solid $danger;
    color: $danger;
    font-weight: 600;
}
QPushButton#DangerButton:hover { background-color: $danger; color: $on_accent; }
QPushButton#DangerButton:pressed { background-color: $danger; color: $on_accent; }
QPushButton#DangerButton:disabled { border-color: $border; color: $text_dim; }
QLineEdit, QSpinBox, QDoubleSpinBox {
    background-color: $bg_input;
    color: $text_main;
    border: 1px solid $border;
    border-radius: 6px;
    padding: 4px 8px;
    selection-background-color: $accent;
    selection-color: $on_accent;
}
QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus { border-color: $accent; }
QLineEdit:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled { color: $text_dim; }
QCheckBox { color: $text_main; spacing: 8px; }
QCheckBox::indicator {
    width: 15px;
    height: 15px;
    border: 1px solid $border_strong;
    border-radius: 4px;
    background-color: $bg_input;
}
QCheckBox::indicator:checked { background-color: $accent; border-color: $accent; }
QSlider::groove:horizontal { height: 4px; background-color: $border; border-radius: 2px; }
QSlider::sub-page:horizontal { background-color: $accent; border-radius: 2px; }
QSlider::handle:horizontal {
    width: 14px;
    height: 14px;
    margin: -6px 0;
    border-radius: 7px;
    background-color: $accent;
    border: 2px solid $bg_card;
}
QGroupBox {
    border: 1px solid $border;
    border-radius: 8px;
    margin-top: 10px;
    padding-top: 8px;
    color: $text_main;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 4px;
    color: $text_muted;
    font-weight: 600;
}
QScrollArea { background: transparent; border: none; }
QScrollBar:vertical { background: transparent; width: 10px; margin: 0; }
QScrollBar::handle:vertical {
    background-color: $border_strong;
    min-height: 24px;
    border-radius: 5px;
}
QScrollBar::handle:vertical:hover { background-color: $text_dim; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar:horizontal { background: transparent; height: 10px; margin: 0; }
QScrollBar::handle:horizontal {
    background-color: $border_strong;
    min-width: 24px;
    border-radius: 5px;
}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }

/* ---------- 页面与卡片 ---------- */
QWidget#PageRoot { background-color: $bg_window; }
QLabel#PageTitle { font-size: 20px; font-weight: 700; color: $text_main; }
QLabel#PageDesc { font-size: 13px; color: $text_muted; }
QFrame#PageCard {
    background-color: $bg_card;
    border: 1px solid $border;
    border-radius: 10px;
}
QLabel#PhaseTag {
    background-color: $accent_soft;
    color: $accent;
    border-radius: 4px;
    padding: 2px 8px;
    font-size: 11px;
    font-weight: 600;
}
QLabel#PlaceholderTitle { font-size: 15px; font-weight: 600; color: $text_main; }
QLabel#PlaceholderText { color: $text_muted; font-size: 13px; }
QLabel#SectionTitle { font-size: 14px; font-weight: 700; color: $text_main; }
QLabel#ProfileTag {
    background-color: $accent_soft;
    color: $accent;
    border: 1px solid $border;
    border-radius: 8px;
    padding: 3px 10px;
    font-size: 12px;
    font-weight: 600;
}
QLabel#FieldLabel { color: $text_muted; font-size: 12px; }
QLabel#InlineStatus { font-size: 11px; color: $text_muted; }
QLabel#InlineStatus[tone="ok"] { color: $ok; }
QLabel#InlineStatus[tone="warn"] { color: $warn; }
QLabel#InlineStatus[tone="danger"] { color: $danger; }
QLabel#MonoValue {
    font-family: "JetBrains Mono", "DejaVu Sans Mono", "Noto Sans Mono", monospace;
    font-size: 11px;
    color: $text_main;
}
QPushButton#SmallButton { padding: 4px 9px; font-size: 11px; }
QListWidget {
    background-color: $bg_input;
    color: $text_main;
    border: 1px solid $border;
    border-radius: 6px;
    outline: none;
}
QListWidget::item { padding: 3px 6px; }
QListWidget::item:selected {
    background-color: $accent_soft;
    color: $text_main;
}
QLabel#SafetyWarning {
    background-color: $bg_window;
    color: $warn;
    border: 1px solid $warn;
    border-radius: 6px;
    padding: 6px 10px;
    font-size: 12px;
    font-weight: 600;
}
QFrame#D3coldBanner {
    background-color: $accent_soft;
    border: 1px solid $accent;
    border-radius: 8px;
}
QLabel#D3coldBannerText { color: $text_main; font-size: 12px; font-weight: 600; }
QLabel#DormHint {
    background-color: $bg_window;
    color: $warn;
    border: 1px solid $warn;
    border-radius: 6px;
    padding: 6px 10px;
    font-size: 12px;
    font-weight: 600;
}

/* ---------- 总览：档位卡片 / 指标卡 / 图表 ---------- */
QFrame#ProfileCard {
    background-color: $bg_card;
    border: 1px solid $border;
    border-radius: 10px;
}
QFrame#ProfileCard:hover { border-color: $accent; background-color: $bg_hover; }
QFrame#ProfileCard[active="true"] {
    border: 1px solid $accent;
    background-color: $accent_soft;
}
QFrame#ProfileCard[inactive="true"] { background-color: $bg_window; }
QFrame#ProfileCard[inactive="true"]:hover {
    border-color: $border;
    background-color: $bg_window;
}
QLabel#CardName {
    font-family: "JetBrains Mono", "DejaVu Sans Mono", "Noto Sans Mono", monospace;
    font-size: 11px;
    font-weight: 700;
    color: $accent;
}
QLabel#CardTitle { font-size: 14px; font-weight: 700; color: $text_main; }
QLabel#CardDesc { font-size: 11px; color: $text_muted; }
QLabel#CardTag {
    background-color: $bg_window;
    color: $text_muted;
    border: 1px solid $border;
    border-radius: 4px;
    padding: 1px 5px;
    font-size: 10px;
    font-family: "JetBrains Mono", "DejaVu Sans Mono", "Noto Sans Mono", monospace;
}
QLabel#ActiveTag {
    background-color: $accent;
    color: $on_accent;
    border-radius: 4px;
    padding: 1px 6px;
    font-size: 10px;
    font-weight: 700;
}
QFrame#MetricCard {
    background-color: $bg_card;
    border: 1px solid $border;
    border-radius: 8px;
}
QLabel#MetricTitle { font-size: 10px; font-weight: 600; color: $text_muted; }
QLabel#MetricUnit { font-size: 10px; color: $text_dim; }
QLabel#MetricValue {
    font-size: 17px;
    font-weight: 700;
    color: $text_main;
    font-family: "JetBrains Mono", "DejaVu Sans Mono", "Noto Sans Mono", monospace;
}
QLabel#MetricValue[tone="ok"] { color: $ok; }
QLabel#MetricValue[tone="warn"] { color: $warn; }
QLabel#MetricValue[tone="danger"] { color: $danger; }
QLabel#MetricSub {
    font-size: 10px;
    color: $text_dim;
    font-family: "JetBrains Mono", "DejaVu Sans Mono", "Noto Sans Mono", monospace;
}
QFrame#ChartCard {
    background-color: $bg_card;
    border: 1px solid $border;
    border-radius: 10px;
}
QLabel#ChartTitle { font-size: 13px; font-weight: 700; color: $text_main; }
QLabel#ChartSub { font-size: 10px; color: $text_muted; }
QLabel#ChartReadout {
    background-color: $bg_window;
    color: $text_main;
    border: 1px solid $border;
    border-radius: 4px;
    padding: 3px 6px;
    font-size: 10px;
    font-family: "JetBrains Mono", "DejaVu Sans Mono", "Noto Sans Mono", monospace;
}
QCheckBox#LegendCheck { font-size: 10px; color: $text_muted; spacing: 4px; }
QCheckBox#LegendCheck::indicator { width: 11px; height: 11px; border-radius: 3px; }
QCheckBox#LegendCheck:checked { color: $text_main; }
QLabel#StatusBadge {
    border: 1px solid $border;
    border-radius: 9px;
    padding: 2px 9px;
    color: $text_muted;
    font-size: 11px;
    font-weight: 600;
}
QLabel#StatusBadge[tone="ok"] { color: $ok; border-color: $ok; }
QLabel#StatusBadge[tone="warn"] { color: $warn; border-color: $warn; }
QLabel#StatusBadge[tone="danger"] { color: $danger; border-color: $danger; }
QLabel#StatusBadge[tone="info"] { color: $accent; border-color: $accent; }
QLabel#StatusBadge[tone="muted"] { color: $text_muted; border-color: $border; }
QFrame#OfflineBanner {
    background-color: $danger_soft;
    border: 1px solid $danger;
    border-radius: 8px;
}
QLabel#OfflineBannerText { color: $danger; font-size: 12px; font-weight: 600; }
QLabel#SectionHint { font-size: 11px; color: $text_muted; }

/* ---------- 状态栏 / 菜单 / 表格 ---------- */
QStatusBar {
    background-color: $bg_sidebar;
    color: $text_muted;
    border-top: 1px solid $border;
}
QStatusBar::item { border: none; }
QLabel#ConnLabel { font-weight: 600; color: $text_muted; padding: 0 6px; }
QLabel#ConnLabel[state="ok"] { color: $ok; }
QLabel#ConnLabel[state="off"] { color: $danger; }
QToolTip {
    background-color: $bg_card;
    color: $text_main;
    border: 1px solid $border;
    padding: 4px 6px;
}
QMenu { background-color: $bg_card; color: $text_main; border: 1px solid $border; padding: 4px; }
QMenu::item { padding: 5px 22px 5px 12px; border-radius: 4px; }
QMenu::item:selected { background-color: $accent_soft; }
QHeaderView::section {
    background-color: $bg_sidebar;
    color: $text_muted;
    border: none;
    border-bottom: 1px solid $border;
    padding: 6px 8px;
}
QTableWidget, QTableView {
    background-color: $bg_card;
    alternate-background-color: $bg_window;
    color: $text_main;
    gridline-color: $border;
    border: 1px solid $border;
    border-radius: 6px;
}
"""
)


# ------------------------------------------------------------ 设置路径 ----
def default_settings_path() -> Path:
    """``~/.config/jlpower-gui/settings.toml``（尊重 XDG_CONFIG_HOME 与测试覆盖）。"""
    override = os.environ.get("JLPOWER_GUI_SETTINGS")
    if override:
        return Path(override).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(
        os.path.expanduser("~"), ".config"
    )
    return Path(base) / "jlpower-gui" / "settings.toml"


_BARE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _toml_key(key: str) -> str:
    key = str(key)
    return key if _BARE_KEY_RE.match(key) else json.dumps(key, ensure_ascii=False)


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError("TOML 不支持 NaN / Inf")
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    raise TypeError(f"无法序列化为 TOML: {type(value).__name__}")


def _dump_toml(data: dict[str, Any]) -> str:
    """最小 TOML 序列化器（仅标量 / 标量数组 / 一层以上子表），保留未知字段。"""
    lines: list[str] = []
    scalars = {k: v for k, v in data.items() if not isinstance(v, dict)}
    tables = {k: v for k, v in data.items() if isinstance(v, dict)}
    for key, value in scalars.items():
        lines.append(f"{_toml_key(key)} = {_toml_value(value)}")

    def emit_table(path: list[str], table: dict[str, Any]) -> None:
        nested = {k: v for k, v in table.items() if isinstance(v, dict)}
        plain = {k: v for k, v in table.items() if not isinstance(v, dict)}
        if not plain and not nested:
            return
        lines.append("")
        lines.append("[" + ".".join(_toml_key(p) for p in path) + "]")
        for key, value in plain.items():
            lines.append(f"{_toml_key(key)} = {_toml_value(value)}")
        for key, value in nested.items():
            emit_table(path + [key], value)

    for key, value in tables.items():
        emit_table([key], value)
    return "\n".join(lines).strip() + "\n"


# ---------------------------------------------------------- 配色构建器 ----
def tokens_for(scheme: str) -> dict[str, str]:
    return TOKENS[DARK if scheme == DARK else LIGHT]


def build_qss(scheme: str) -> str:
    return _QSS_TEMPLATE.substitute(tokens_for(scheme))


def build_palette(scheme: str) -> QPalette:
    t = tokens_for(scheme)
    role = QPalette.ColorRole
    group = QPalette.ColorGroup
    palette = QPalette()
    palette.setColor(role.Window, QColor(t["bg_window"]))
    palette.setColor(role.WindowText, QColor(t["text_main"]))
    palette.setColor(role.Base, QColor(t["bg_input"]))
    palette.setColor(role.AlternateBase, QColor(t["bg_card"]))
    palette.setColor(role.ToolTipBase, QColor(t["bg_card"]))
    palette.setColor(role.ToolTipText, QColor(t["text_main"]))
    palette.setColor(role.Text, QColor(t["text_main"]))
    palette.setColor(role.Button, QColor(t["bg_card"]))
    palette.setColor(role.ButtonText, QColor(t["text_main"]))
    palette.setColor(role.BrightText, QColor(t["on_accent"]))
    palette.setColor(role.Link, QColor(t["accent"]))
    palette.setColor(role.Highlight, QColor(t["accent"]))
    palette.setColor(role.HighlightedText, QColor(t["on_accent"]))
    palette.setColor(role.PlaceholderText, QColor(t["text_dim"]))
    palette.setColor(role.Mid, QColor(t["border"]))
    palette.setColor(role.Dark, QColor(t["border_strong"]))
    palette.setColor(role.Light, QColor(t["bg_hover"]))
    palette.setColor(role.Shadow, QColor("#000000"))
    for disabled_role in (role.Text, role.ButtonText, role.WindowText, role.PlaceholderText):
        palette.setColor(group.Disabled, disabled_role, QColor(t["text_dim"]))
    palette.setColor(group.Disabled, role.Highlight, QColor(t["border"]))
    palette.setColor(group.Disabled, role.HighlightedText, QColor(t["text_dim"]))
    return palette


def build_pg_colors(scheme: str) -> dict[str, Any]:
    """PyQtGraph 配色字典：背景 / 坐标轴 / 网格 / 图例 / 曲线色板。"""
    t = tokens_for(scheme)
    dark = scheme == DARK
    return {
        "scheme": scheme,
        "background": t["bg_card"],
        "foreground": t["text_main"],
        "axis": t["text_muted"],
        "axis_text": t["text_muted"],
        "grid": t["border"],
        "grid_alpha": 0.50 if dark else 0.65,
        "title": t["text_main"],
        "label": t["text_muted"],
        "legend_bg": t["bg_card"],
        "legend_border": t["border"],
        "crosshair": t["text_muted"],
        "series": list(_SERIES_DARK if dark else _SERIES_LIGHT),
        "accent": t["accent"],
        "ok": t["ok"],
        "warn": t["warn"],
        "danger": t["danger"],
    }


# ------------------------------------------------------------ 主题管理 ----
class ThemeManager(QObject):
    """三态主题管理器（跟随系统 / 深色 / 浅色）。"""

    #: 解析后的实际配色切换时发出（"dark" / "light"）
    theme_changed = Signal(str)
    #: 用户选择的三态模式变化时发出（"auto" / "dark" / "light"）
    mode_changed = Signal(str)

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        settings_path: str | os.PathLike[str] | None = None,
    ) -> None:
        super().__init__(parent)
        self._settings_path = (
            Path(settings_path).expanduser()
            if settings_path is not None
            else default_settings_path()
        )
        self._plots: list[Any] = []
        self._hints: Any = None
        self._resolved: str | None = None
        self._mode = self._load_mode()
        self._bind_color_scheme()
        self._apply_resolved()

    # ---------------------------------------------------------- 属性 ----
    @property
    def settings_path(self) -> Path:
        return self._settings_path

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def resolved(self) -> str:
        return self._resolved or self._resolve_scheme()

    @property
    def is_dark(self) -> bool:
        return self.resolved == DARK

    def colors(self, scheme: str | None = None) -> dict[str, str]:
        return dict(tokens_for(scheme or self.resolved))

    def pg_colors(self, scheme: str | None = None) -> dict[str, Any]:
        return build_pg_colors(scheme or self.resolved)

    def series_colors(self, scheme: str | None = None) -> list[str]:
        return list(build_pg_colors(scheme or self.resolved)["series"])

    def palette(self, scheme: str | None = None) -> QPalette:
        return build_palette(scheme or self.resolved)

    def qss(self, scheme: str | None = None) -> str:
        return build_qss(scheme or self.resolved)

    # ---------------------------------------------------------- 切换 ----
    def set_mode(self, mode: str) -> None:
        if mode not in THEME_MODES:
            mode = THEME_AUTO
        if mode == self._mode:
            return
        self._mode = mode
        self._save_mode(mode)
        self.mode_changed.emit(mode)
        self._apply_resolved()

    def refresh(self) -> None:
        """强制重新应用当前主题（设置变更或系统风格变化后调用）。"""
        self._apply_resolved()

    # ------------------------------------------------------ 图表注册 ----
    def register_plot(self, plot: Any) -> None:
        """注册 PyQtGraph 图表（PlotWidget / PlotItem / 自定义图表）。

        主题切换时自动更新其背景、坐标轴与网格；若对象提供
        ``apply_theme(pg_colors)`` 方法则优先调用（可同步曲线颜色）。
        """
        if plot is None:
            return
        if not any(p is plot for p in self._plots):
            self._plots.append(plot)
        self._apply_plot_theme(plot, self.resolved)

    def unregister_plot(self, plot: Any) -> None:
        self._plots = [p for p in self._plots if p is not plot]

    def plots(self) -> list[Any]:
        return list(self._plots)

    # ------------------------------------------------------ 系统监听 ----
    def _bind_color_scheme(self) -> None:
        try:
            hints = QGuiApplication.styleHints()
        except Exception:  # noqa: BLE001
            hints = None
        self._hints = hints
        if hints is None:
            return
        signal = getattr(hints, "colorSchemeChanged", None)
        if signal is not None:
            try:
                signal.connect(self._on_system_color_scheme)
            except Exception:  # noqa: BLE001
                pass

    def _on_system_color_scheme(self, *_args: Any) -> None:
        if self._mode == THEME_AUTO:
            self._apply_resolved()

    def _system_scheme(self) -> str:
        hints = self._hints
        if hints is None:
            return DARK
        try:
            scheme = hints.colorScheme()
        except Exception:  # noqa: BLE001
            return DARK
        if scheme == Qt.ColorScheme.Dark:
            return DARK
        if scheme == Qt.ColorScheme.Light:
            return LIGHT
        # Qt 无法判断（无桌面环境 / 旧 compositor）时回退深色
        return DARK

    def _resolve_scheme(self) -> str:
        if self._mode == THEME_DARK:
            return DARK
        if self._mode == THEME_LIGHT:
            return LIGHT
        return self._system_scheme()

    # ---------------------------------------------------------- 应用 ----
    def _apply_resolved(self) -> None:
        scheme = self._resolve_scheme()
        changed = scheme != self._resolved
        self._resolved = scheme
        self._apply_to_app(scheme)
        self._apply_pg_defaults(scheme)
        for plot in list(self._plots):
            self._apply_plot_theme(plot, scheme)
        if changed:
            self.theme_changed.emit(scheme)

    def _apply_to_app(self, scheme: str) -> None:
        app = QApplication.instance()
        if app is None:
            return
        try:
            if hasattr(app, "setPalette"):
                app.setPalette(self.palette(scheme))
            if hasattr(app, "setStyleSheet"):
                app.setStyleSheet(self.qss(scheme))
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _apply_pg_defaults(scheme: str) -> None:
        pg_colors = build_pg_colors(scheme)
        try:
            import pyqtgraph as pg

            pg.setConfigOption("background", pg_colors["background"])
            pg.setConfigOption("foreground", pg_colors["foreground"])
            pg.setConfigOption("antialias", True)
        except Exception:  # noqa: BLE001
            pass

    def _apply_plot_theme(self, plot: Any, scheme: str) -> None:
        pg_colors = build_pg_colors(scheme)
        custom = getattr(plot, "apply_theme", None)
        if callable(custom):
            try:
                custom(pg_colors)
                return
            except Exception:  # noqa: BLE001
                pass
        try:
            item = plot.getPlotItem() if hasattr(plot, "getPlotItem") else plot
            view = plot if hasattr(plot, "setBackground") else None
            if view is not None:
                view.setBackground(pg_colors["background"])
            elif hasattr(item, "getViewBox"):
                item.getViewBox().setBackgroundColor(pg_colors["background"])
            if hasattr(item, "getAxis"):
                for name in ("left", "bottom", "right", "top"):
                    try:
                        axis = item.getAxis(name)
                    except Exception:  # noqa: BLE001
                        axis = None
                    if axis is None:
                        continue
                    try:
                        axis.setPen(pg_colors["axis"])
                    except Exception:  # noqa: BLE001
                        pass
                    try:
                        if hasattr(axis, "setTextPen"):
                            axis.setTextPen(pg_colors["axis_text"])
                    except Exception:  # noqa: BLE001
                        pass
                if hasattr(item, "showGrid"):
                    item.showGrid(x=True, y=True, alpha=pg_colors["grid_alpha"])
            legend = getattr(item, "legend", None)
            if legend is not None and hasattr(legend, "setBrush"):
                try:
                    legend.setBrush(pg_colors["legend_bg"])
                    legend.setPen(pg_colors["legend_border"])
                    if hasattr(legend, "setLabelTextColor"):
                        legend.setLabelTextColor(pg_colors["foreground"])
                except Exception:  # noqa: BLE001
                    pass
        except Exception:  # noqa: BLE001
            pass

    # ---------------------------------------------------------- 持久化 ----
    def _load_mode(self) -> str:
        try:
            with open(self._settings_path, "rb") as fh:
                data = tomllib.load(fh)
        except (OSError, tomllib.TOMLDecodeError):
            return THEME_AUTO
        if not isinstance(data, dict):
            return THEME_AUTO
        mode = data.get("theme", THEME_AUTO)
        return mode if mode in THEME_MODES else THEME_AUTO

    def _save_mode(self, mode: str) -> None:
        existing: dict[str, Any] = {}
        try:
            with open(self._settings_path, "rb") as fh:
                loaded = tomllib.load(fh)
            if isinstance(loaded, dict):
                existing = loaded
        except (OSError, tomllib.TOMLDecodeError):
            existing = {}
        existing["theme"] = mode
        try:
            text = "# jlpower-gui 用户设置（由界面自动生成）\n" + _dump_toml(existing)
            self._settings_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._settings_path.with_name(self._settings_path.name + ".tmp")
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, self._settings_path)
        except (OSError, TypeError, ValueError) as exc:
            print(
                f"jlpower-gui: 无法保存主题设置 {self._settings_path}: {exc}",
                file=sys.stderr,
            )
