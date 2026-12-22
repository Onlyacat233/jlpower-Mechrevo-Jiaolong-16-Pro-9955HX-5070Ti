"""页面 5：系统、外设与自动化。

包含：
* 电池限充（``SetBatteryLimit``：0 / 50–100%）与只读 ``BAT0/charge_types``；
* 键盘背光亮度 + RGB 颜色选择器（``SetKbd``）；
* EC 辅助开关 Fn Lock / Camera / AC Recovery（``SetAuxSwitch``）；
* MUX 模式状态（``GetMux`` / ``SetMux`` / ``RestoreMux``）与重启切换引导；
* 只读系统优化自检（zenergy / uniwill_laptop 物理键守护 / tcp_bbr / NVMe kyber）；
* ``[watcher]`` 进程感知自动切档规则查看、编辑与 Reload。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QCheckBox,
    QColorDialog,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSlider,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ..dbus_bridge import DbusBridge
from ..profile_store import (
    SectionSaveDispatcher,
    SaveResult,
    load_main_config,
    load_profile_defs,
    main_config_candidates,
    main_config_path,
)
from ..syscheck import CheckItem, run_self_check
from ..telemetry import TelemetryService
from ..theme import ThemeManager
from ..widgets.cards import StatusBadge

CHARGE_TYPES_PATH = Path("/sys/class/power_supply/BAT0/charge_types")

AUX_SWITCHES: tuple[tuple[str, str, str], ...] = (
    ("fn_lock", "Fn Lock（功能键锁定）", "EC 0x074E bit0 · SetAuxSwitch fn_lock:0/1"),
    ("camera_cutoff", "摄像头断电（camera_cutoff）", "EC 0x0727 bit0 · SetAuxSwitch camera_cutoff:0/1"),
    ("ac_recovery", "插电自动开机（ac_recovery）", "EC 0x0726 bit0 · SetAuxSwitch ac_recovery:0/1"),
)
AUX_LABELS = {name: label for name, label, _tip in AUX_SWITCHES}

MUX_LABELS = {
    "direct": "独显直连",
    "hybrid": "混合模式",
    "unknown": "未知",
}

SELF_CHECK_KEYS: tuple[tuple[str, str], ...] = (
    ("zenergy", "zenergy 核心能耗"),
    ("ryzen_pmtable", "Fire Range PM Table"),
    ("uniwill_laptop", "物理键守护（0x0741）"),
    ("tcp_bbr", "TCP 拥塞控制 bbr"),
    ("nvme_kyber", "NVMe 调度器 kyber"),
)

STATUS_TEXT = {"ok": "通过", "warn": "注意", "danger": "异常", "info": "信息"}


def _step_detail(result: Any) -> str:
    if not isinstance(result, dict):
        return str(result or "")
    step = result.get("step")
    if isinstance(step, dict):
        return str(step.get("detail") or step.get("name") or "")
    return str(result.get("detail") or result.get("error") or "")


class SystemPage(QWidget):
    """系统、外设与自动化页。"""

    message = Signal(str)

    def __init__(
        self,
        theme: ThemeManager,
        bridge: DbusBridge,
        telemetry: TelemetryService | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("PageRoot")
        self.theme = theme
        self.bridge = bridge
        self.telemetry = telemetry

        self._online: bool | None = None
        self._status: dict[str, Any] = {}
        self._loading = False

        # 电池
        self._battery_dirty = False
        self._battery_busy = False
        self._last_battery_limit: dict[str, Any] = {}

        # 键盘
        self._kbd_dirty = False
        self._kbd_busy = False
        self._kbd_updating = False
        self._kbd_available: bool | None = None
        self._kbd_last: dict[str, Any] = {}

        # 辅助开关
        self._aux_inflight: set[str] = set()
        self._aux_last: dict[str, bool | None] = {
            name: None for name, _label, _tip in AUX_SWITCHES
        }

        # EC 工程解锁
        self._ecu_busy = False
        self._ecu_smu = False
        self._ecu_gpb2 = False

        # MUX
        self._mux_current: str | None = None
        self._mux_intent: str | None = None
        self._mux_busy = False

        # watcher
        self._watcher_initial: dict[str, Any] = {}
        self._watcher_source: Path | None = None
        self._saving_watcher = False

        self._selfcheck_badges: dict[str, StatusBadge] = {}
        self._selfcheck_details: dict[str, QLabel] = {}

        self._save_dispatcher = SectionSaveDispatcher(self)

        self._build_ui()
        self._connect_signals()
        self._load_watcher_config()
        self._refresh_charge_types()
        self._refresh_self_check()
        self._render_mux_status()
        self._update_kbd_state_label()
        self._update_action_state()

    # ---------------------------------------------------------- 构建 ----
    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setObjectName("PageScroll")
        content = QWidget()
        content.setObjectName("PageRoot")
        layout = QVBoxLayout(content)
        layout.setContentsMargins(18, 12, 18, 16)
        layout.setSpacing(10)
        scroll.setWidget(content)
        outer.addWidget(scroll)
        self._content = content

        header = QHBoxLayout()
        header.setSpacing(8)
        title = QLabel("系统、外设与自动化", content)
        title.setObjectName("PageTitle")
        self.conn_badge = StatusBadge("连接中…", "muted", content)
        hint = QLabel("D-Bus 控制 · 修改即时生效", content)
        hint.setObjectName("SectionHint")
        header.addWidget(title)
        header.addWidget(self.conn_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        header.addStretch(1)
        header.addWidget(hint)
        layout.addLayout(header)

        self.offline_banner = QFrame(content)
        self.offline_banner.setObjectName("OfflineBanner")
        offline_layout = QHBoxLayout(self.offline_banner)
        offline_layout.setContentsMargins(12, 6, 12, 6)
        self.offline_text = QLabel(
            "守护进程未连接：电池 / 键盘 / 辅助开关 / MUX / watcher 修改均无法生效；"
            "系统自检与配置查看仍可用。",
            self.offline_banner,
        )
        self.offline_text.setObjectName("OfflineBannerText")
        self.offline_text.setWordWrap(True)
        offline_layout.addWidget(self.offline_text)
        self.offline_banner.hide()
        layout.addWidget(self.offline_banner)

        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(10)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)

        grid.addWidget(self._build_battery_card(content), 0, 0)
        grid.addWidget(self._build_kbd_card(content), 0, 1)
        grid.addWidget(self._build_aux_card(content), 1, 0)
        grid.addWidget(self._build_mux_card(content), 1, 1)
        grid.addWidget(self._build_ec_unlock_card(content), 2, 0, 1, 2)
        grid.addWidget(self._build_selfcheck_card(content), 3, 0, 1, 2)
        grid.addWidget(self._build_watcher_card(content), 4, 0, 1, 2)
        layout.addLayout(grid)
        layout.addStretch(1)

    @staticmethod
    def _card(parent: QWidget) -> tuple[QFrame, QVBoxLayout]:
        card = QFrame(parent)
        card.setObjectName("PageCard")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(14, 12, 14, 14)
        layout.setSpacing(8)
        return card, layout

    @staticmethod
    def _card_title(text: str, parent: QWidget) -> QLabel:
        label = QLabel(text, parent)
        label.setObjectName("SectionTitle")
        return label

    def _build_battery_card(self, parent: QWidget) -> QFrame:
        card, layout = self._card(parent)
        head = QHBoxLayout()
        head.addWidget(self._card_title("电池限充", card))
        head.addStretch(1)
        tag = QLabel("SetBatteryLimit", card)
        tag.setObjectName("SectionHint")
        head.addWidget(tag)
        layout.addLayout(head)

        row = QHBoxLayout()
        row.setSpacing(8)
        label = QLabel("限充上限", card)
        label.setObjectName("FieldLabel")
        self.battery_combo = QComboBox(card)
        self.battery_combo.setMinimumWidth(170)
        self.battery_combo.addItem("关闭限充（0）", 0)
        for pct in range(50, 101):
            self.battery_combo.addItem(f"{pct}%", pct)
        self.battery_combo.activated.connect(self._on_battery_combo_activated)
        self.battery_apply_btn = QPushButton("应用电池限充", card)
        self.battery_apply_btn.clicked.connect(self._on_battery_apply)
        row.addWidget(label)
        row.addWidget(self.battery_combo, 1)
        row.addWidget(self.battery_apply_btn)
        layout.addLayout(row)

        self.battery_status_label = QLabel("等待守护进程状态…", card)
        self.battery_status_label.setObjectName("SectionHint")
        self.battery_status_label.setWordWrap(True)
        layout.addWidget(self.battery_status_label)

        charge_row = QHBoxLayout()
        charge_row.setSpacing(6)
        charge_label = QLabel("BAT0/charge_types", card)
        charge_label.setObjectName("FieldLabel")
        self.charge_types_label = QLabel("—", card)
        self.charge_types_label.setObjectName("MonoValue")
        self.charge_types_label.setWordWrap(True)
        self.charge_types_label.setToolTip(str(CHARGE_TYPES_PATH))
        charge_row.addWidget(charge_label)
        charge_row.addWidget(self.charge_types_label, 1)
        layout.addLayout(charge_row)

        self.battery_msg = QLabel("", card)
        self.battery_msg.setObjectName("InlineStatus")
        self.battery_msg.setWordWrap(True)
        layout.addWidget(self.battery_msg)
        return card

    def _build_kbd_card(self, parent: QWidget) -> QFrame:
        card, layout = self._card(parent)
        head = QHBoxLayout()
        head.addWidget(self._card_title("键盘背光", card))
        head.addStretch(1)
        tag = QLabel("SetKbd", card)
        tag.setObjectName("SectionHint")
        head.addWidget(tag)
        layout.addLayout(head)

        bright_row = QHBoxLayout()
        bright_row.setSpacing(8)
        bright_label = QLabel("亮度", card)
        bright_label.setObjectName("FieldLabel")
        self.kbd_brightness_slider = QSlider(Qt.Orientation.Horizontal, card)
        self.kbd_brightness_slider.setRange(0, 4)
        self.kbd_brightness_slider.setSingleStep(1)
        self.kbd_brightness_spin = QSpinBox(card)
        self.kbd_brightness_spin.setRange(0, 4)
        self.kbd_brightness_spin.setFixedWidth(56)
        self.kbd_brightness_slider.valueChanged.connect(self._on_kbd_slider_changed)
        self.kbd_brightness_spin.valueChanged.connect(self._on_kbd_spin_changed)
        bright_row.addWidget(bright_label)
        bright_row.addWidget(self.kbd_brightness_slider, 1)
        bright_row.addWidget(self.kbd_brightness_spin)
        layout.addLayout(bright_row)

        rgb_row = QHBoxLayout()
        rgb_row.setSpacing(6)
        rgb_label = QLabel("RGB", card)
        rgb_label.setObjectName("FieldLabel")
        self.rgb_preview = QLabel(card)
        self.rgb_preview.setFixedSize(26, 26)
        self.r_spin = self._rgb_spin(card)
        self.g_spin = self._rgb_spin(card)
        self.b_spin = self._rgb_spin(card)
        self.color_btn = QPushButton("选择颜色…", card)
        self.color_btn.setObjectName("SmallButton")
        self.color_btn.clicked.connect(self._choose_color)
        rgb_row.addWidget(rgb_label)
        rgb_row.addWidget(self.rgb_preview)
        for letter, spin in (("R", self.r_spin), ("G", self.g_spin), ("B", self.b_spin)):
            mini = QLabel(letter, card)
            mini.setObjectName("FieldLabel")
            rgb_row.addWidget(mini)
            rgb_row.addWidget(spin)
        rgb_row.addWidget(self.color_btn)
        rgb_row.addStretch(1)
        layout.addLayout(rgb_row)

        self.kbd_state_label = QLabel("当前：—", card)
        self.kbd_state_label.setObjectName("SectionHint")
        layout.addWidget(self.kbd_state_label)

        row = QHBoxLayout()
        row.setSpacing(8)
        self.kbd_apply_btn = QPushButton("应用键盘背光", card)
        self.kbd_apply_btn.clicked.connect(self._on_kbd_apply)
        self.kbd_msg = QLabel("", card)
        self.kbd_msg.setObjectName("InlineStatus")
        self.kbd_msg.setWordWrap(True)
        row.addWidget(self.kbd_apply_btn)
        row.addWidget(self.kbd_msg, 1)
        layout.addLayout(row)
        return card

    def _rgb_spin(self, parent: QWidget) -> QSpinBox:
        spin = QSpinBox(parent)
        spin.setRange(0, 255)
        spin.setFixedWidth(58)
        spin.valueChanged.connect(self._on_rgb_changed)
        return spin

    def _build_aux_card(self, parent: QWidget) -> QFrame:
        card, layout = self._card(parent)
        head = QHBoxLayout()
        head.addWidget(self._card_title("辅助开关（EC）", card))
        head.addStretch(1)
        tag = QLabel("SetAuxSwitch", card)
        tag.setObjectName("SectionHint")
        head.addWidget(tag)
        layout.addLayout(head)

        self.aux_boxes: dict[str, QCheckBox] = {}
        for name, label, tooltip in AUX_SWITCHES:
            box = QCheckBox(label, card)
            box.setToolTip(tooltip)
            box.setEnabled(False)
            box.toggled.connect(lambda checked, key=name: self._on_aux_toggled(key, checked))
            self.aux_boxes[name] = box
            layout.addWidget(box)
        self.aux_msg = QLabel("", card)
        self.aux_msg.setObjectName("InlineStatus")
        self.aux_msg.setWordWrap(True)
        layout.addWidget(self.aux_msg)
        layout.addStretch(1)
        return card

    def _build_ec_unlock_card(self, parent: QWidget) -> QFrame:
        card, layout = self._card(parent)
        head = QHBoxLayout()
        head.addWidget(self._card_title("EC 工程解锁与 DC-IN 功率计", card))
        head.addStretch(1)
        tag = QLabel("SetEcUnlock", card)
        tag.setObjectName("SectionHint")
        head.addWidget(tag)
        layout.addLayout(head)

        status_row = QHBoxLayout()
        status_row.setSpacing(8)
        self.ecu_badge = StatusBadge("原厂接管", "muted", card)
        self.ecu_detail = QLabel("等待守护进程状态…", card)
        self.ecu_detail.setObjectName("SectionHint")
        self.ecu_detail.setWordWrap(True)
        status_row.addWidget(self.ecu_badge, 0, Qt.AlignmentFlag.AlignTop)
        status_row.addWidget(self.ecu_detail, 1)
        layout.addLayout(status_row)

        self.ecu_smu_box = QCheckBox(
            "解除 EC 温度/功耗限制 (0x09EE bit5：屏蔽 85℃ 墙与 -5W 步降，保留物理性能键)",
            card,
        )
        self.ecu_smu_box.setEnabled(False)
        self.ecu_smu_box.toggled.connect(self._on_ec_unlock_toggled)
        layout.addWidget(self.ecu_smu_box)

        self.ecu_gpb2_box = QCheckBox(
            "屏蔽 EC GPB2 引脚 (0x09EE bit0，注意 280W 电源余量；硬件 ACPROCHOT 仍兜底)",
            card,
        )
        self.ecu_gpb2_box.setEnabled(False)
        self.ecu_gpb2_box.toggled.connect(self._on_ec_unlock_toggled)
        layout.addWidget(self.ecu_gpb2_box)

        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(QLabel("GPU cTGP 偏置(W):", card))
        self.ecu_ctgp_spin = QSpinBox(card)
        self.ecu_ctgp_spin.setRange(0, 100)
        self.ecu_ctgp_spin.setEnabled(False)
        row.addWidget(self.ecu_ctgp_spin)
        row.addWidget(QLabel("DB 偏置(W):", card))
        self.ecu_db_spin = QSpinBox(card)
        self.ecu_db_spin.setRange(0, 50)
        self.ecu_db_spin.setEnabled(False)
        row.addWidget(self.ecu_db_spin)
        self.ecu_gpu_btn = QPushButton("应用 GPU 偏置", card)
        self.ecu_gpu_btn.setObjectName("SmallButton")
        self.ecu_gpu_btn.setEnabled(False)
        self.ecu_gpu_btn.clicked.connect(self._on_ec_gpu_apply)
        row.addWidget(self.ecu_gpu_btn)
        row.addStretch(1)
        self.ecu_off_btn = QPushButton("恢复原厂 (off)", card)
        self.ecu_off_btn.setObjectName("SmallButton")
        self.ecu_off_btn.setEnabled(False)
        self.ecu_off_btn.clicked.connect(self._on_ec_unlock_off)
        row.addWidget(self.ecu_off_btn)
        self.ecu_refresh_btn = QPushButton("刷新", card)
        self.ecu_refresh_btn.setObjectName("SmallButton")
        self.ecu_refresh_btn.setEnabled(False)
        self.ecu_refresh_btn.clicked.connect(self._on_ec_unlock_refresh)
        row.addWidget(self.ecu_refresh_btn)
        layout.addLayout(row)

        self.ecu_msg = QLabel("", card)
        self.ecu_msg.setObjectName("InlineStatus")
        self.ecu_msg.setWordWrap(True)
        layout.addWidget(self.ecu_msg)
        return card

    def _build_mux_card(self, parent: QWidget) -> QFrame:
        card, layout = self._card(parent)
        head = QHBoxLayout()
        head.addWidget(self._card_title("MUX 显卡模式", card))
        head.addStretch(1)
        tag = QLabel("GetMux / SetMux / RestoreMux", card)
        tag.setObjectName("SectionHint")
        head.addWidget(tag)
        layout.addLayout(head)

        status_row = QHBoxLayout()
        status_row.setSpacing(8)
        self.mux_badge = StatusBadge("读取中…", "muted", card)
        self.mux_detail = QLabel("等待守护进程状态…", card)
        self.mux_detail.setObjectName("SectionHint")
        self.mux_detail.setWordWrap(True)
        status_row.addWidget(self.mux_badge, 0, Qt.AlignmentFlag.AlignTop)
        status_row.addWidget(self.mux_detail, 1)
        layout.addLayout(status_row)

        guidance = QLabel(
            "切换 MUX 属于 BIOS 级硬件通路切换：写入 EFI 变量后必须重启才生效；"
            "修改前会自动备份变量，可用「从备份恢复」回退。",
            card,
        )
        guidance.setObjectName("SectionHint")
        guidance.setWordWrap(True)
        layout.addWidget(guidance)

        buttons = QHBoxLayout()
        buttons.setSpacing(6)
        self.mux_direct_btn = QPushButton("切到独显直连", card)
        self.mux_hybrid_btn = QPushButton("切到混合模式", card)
        self.mux_restore_btn = QPushButton("从备份恢复", card)
        self.mux_refresh_btn = QPushButton("刷新 GetMux", card)
        self.mux_refresh_btn.setObjectName("SmallButton")
        self.mux_direct_btn.clicked.connect(lambda: self._on_mux_clicked("direct"))
        self.mux_hybrid_btn.clicked.connect(lambda: self._on_mux_clicked("hybrid"))
        self.mux_restore_btn.clicked.connect(self._on_mux_restore_clicked)
        self.mux_refresh_btn.clicked.connect(self._request_mux)
        for button in (
            self.mux_direct_btn,
            self.mux_hybrid_btn,
            self.mux_restore_btn,
            self.mux_refresh_btn,
        ):
            buttons.addWidget(button)
        buttons.addStretch(1)
        layout.addLayout(buttons)

        self.mux_msg = QLabel("", card)
        self.mux_msg.setObjectName("InlineStatus")
        self.mux_msg.setWordWrap(True)
        layout.addWidget(self.mux_msg)
        layout.addStretch(1)
        return card

    def _build_ec_unlock_card(self, parent: QWidget) -> QFrame:
        card, layout = self._card(parent)
        head = QHBoxLayout()
        head.addWidget(self._card_title("EC 工程解锁与 DC-IN 功率计", card))
        head.addStretch(1)
        tag = QLabel("SetEcUnlock", card)
        tag.setObjectName("SectionHint")
        head.addWidget(tag)
        layout.addLayout(head)

        status_row = QHBoxLayout()
        status_row.setSpacing(8)
        self.ecu_badge = StatusBadge("原厂接管", "muted", card)
        self.ecu_detail = QLabel("等待守护进程状态…", card)
        self.ecu_detail.setObjectName("SectionHint")
        self.ecu_detail.setWordWrap(True)
        status_row.addWidget(self.ecu_badge, 0, Qt.AlignmentFlag.AlignTop)
        status_row.addWidget(self.ecu_detail, 1)
        layout.addLayout(status_row)

        self.ecu_smu_box = QCheckBox(
            "解除 EC 温度/功耗限制 (0x09EE bit5：屏蔽 85℃ 墙与 -5W 步降，保留物理性能键)",
            card,
        )
        self.ecu_smu_box.setEnabled(False)
        self.ecu_smu_box.toggled.connect(self._on_ec_unlock_toggled)
        layout.addWidget(self.ecu_smu_box)

        self.ecu_gpb2_box = QCheckBox(
            "屏蔽 EC GPB2 引脚 (0x09EE bit0，注意 280W 电源余量；硬件 ACPROCHOT 仍兜底)",
            card,
        )
        self.ecu_gpb2_box.setEnabled(False)
        self.ecu_gpb2_box.toggled.connect(self._on_ec_unlock_toggled)
        layout.addWidget(self.ecu_gpb2_box)

        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(QLabel("GPU cTGP 偏置(W):", card))
        self.ecu_ctgp_spin = QSpinBox(card)
        self.ecu_ctgp_spin.setRange(0, 100)
        self.ecu_ctgp_spin.setEnabled(False)
        row.addWidget(self.ecu_ctgp_spin)
        row.addWidget(QLabel("DB 偏置(W):", card))
        self.ecu_db_spin = QSpinBox(card)
        self.ecu_db_spin.setRange(0, 50)
        self.ecu_db_spin.setEnabled(False)
        row.addWidget(self.ecu_db_spin)
        self.ecu_gpu_btn = QPushButton("应用 GPU 偏置", card)
        self.ecu_gpu_btn.setObjectName("SmallButton")
        self.ecu_gpu_btn.setEnabled(False)
        self.ecu_gpu_btn.clicked.connect(self._on_ec_gpu_apply)
        row.addWidget(self.ecu_gpu_btn)
        row.addStretch(1)
        self.ecu_off_btn = QPushButton("恢复原厂 (off)", card)
        self.ecu_off_btn.setObjectName("SmallButton")
        self.ecu_off_btn.setEnabled(False)
        self.ecu_off_btn.clicked.connect(self._on_ec_unlock_off)
        row.addWidget(self.ecu_off_btn)
        self.ecu_refresh_btn = QPushButton("刷新", card)
        self.ecu_refresh_btn.setObjectName("SmallButton")
        self.ecu_refresh_btn.setEnabled(False)
        self.ecu_refresh_btn.clicked.connect(self._on_ec_unlock_refresh)
        row.addWidget(self.ecu_refresh_btn)
        layout.addLayout(row)

        self.ecu_msg = QLabel("", card)
        self.ecu_msg.setObjectName("InlineStatus")
        self.ecu_msg.setWordWrap(True)
        layout.addWidget(self.ecu_msg)
        return card

    def _build_selfcheck_card(self, parent: QWidget) -> QFrame:
        card, layout = self._card(parent)
        head = QHBoxLayout()
        head.addWidget(self._card_title("系统优化自检（只读）", card))
        head.addStretch(1)
        self.selfcheck_refresh_btn = QPushButton("重新自检", card)
        self.selfcheck_refresh_btn.setObjectName("SmallButton")
        self.selfcheck_refresh_btn.clicked.connect(self._refresh_self_check)
        head.addWidget(self.selfcheck_refresh_btn)
        layout.addLayout(head)

        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(6)
        grid.setColumnStretch(2, 1)
        for row, (key, title) in enumerate(SELF_CHECK_KEYS):
            title_label = QLabel(title, card)
            title_label.setObjectName("FieldLabel")
            badge = StatusBadge("—", "muted", card)
            detail = QLabel("", card)
            detail.setObjectName("SectionHint")
            detail.setWordWrap(True)
            self._selfcheck_badges[key] = badge
            self._selfcheck_details[key] = detail
            grid.addWidget(title_label, row, 0)
            grid.addWidget(badge, row, 1, Qt.AlignmentFlag.AlignVCenter)
            grid.addWidget(detail, row, 2)
        layout.addLayout(grid)
        return card

    def _build_watcher_card(self, parent: QWidget) -> QFrame:
        card, layout = self._card(parent)
        head = QHBoxLayout()
        head.addWidget(self._card_title("进程感知自动切档 [watcher]", card))
        head.addStretch(1)
        tag = QLabel("仅 auto 且插电时生效", card)
        tag.setObjectName("SectionHint")
        head.addWidget(tag)
        layout.addLayout(head)

        row = QHBoxLayout()
        row.setSpacing(8)
        self.watcher_enabled = QCheckBox("启用进程感知切档", card)
        self.watcher_profile = QComboBox(card)
        self.watcher_profile.setMinimumWidth(130)
        profile_label = QLabel("目标档位", card)
        profile_label.setObjectName("FieldLabel")
        self.watcher_path_label = QLabel("", card)
        self.watcher_path_label.setObjectName("SectionHint")
        row.addWidget(self.watcher_enabled)
        row.addWidget(profile_label)
        row.addWidget(self.watcher_profile)
        row.addStretch(1)
        row.addWidget(self.watcher_path_label)
        layout.addLayout(row)

        procs_label = QLabel(
            "游戏进程关键字（匹配 /proc/*/comm，大小写不敏感子串，例如 GameThread / steam_app_）",
            card,
        )
        procs_label.setObjectName("FieldLabel")
        procs_label.setWordWrap(True)
        layout.addWidget(procs_label)

        self.procs_list = QListWidget(card)
        self.procs_list.setMaximumHeight(96)
        layout.addWidget(self.procs_list)

        proc_row = QHBoxLayout()
        proc_row.setSpacing(6)
        self.proc_input = QLineEdit(card)
        self.proc_input.setPlaceholderText("输入进程名关键字后回车或点「添加」")
        self.proc_input.returnPressed.connect(self._on_proc_add)
        self.proc_add_btn = QPushButton("添加", card)
        self.proc_add_btn.setObjectName("SmallButton")
        self.proc_add_btn.clicked.connect(self._on_proc_add)
        self.proc_remove_btn = QPushButton("删除选中", card)
        self.proc_remove_btn.setObjectName("SmallButton")
        self.proc_remove_btn.clicked.connect(self._on_proc_remove)
        proc_row.addWidget(self.proc_input, 1)
        proc_row.addWidget(self.proc_add_btn)
        proc_row.addWidget(self.proc_remove_btn)
        layout.addLayout(proc_row)

        save_row = QHBoxLayout()
        save_row.setSpacing(8)
        self.watcher_msg = QLabel("", card)
        self.watcher_msg.setObjectName("InlineStatus")
        self.watcher_msg.setWordWrap(True)
        self.watcher_save_btn = QPushButton("保存 [watcher] 并 Reload", card)
        self.watcher_save_btn.setObjectName("PrimaryButton")
        self.watcher_save_btn.clicked.connect(self._on_watcher_save)
        save_row.addWidget(self.watcher_msg, 1)
        save_row.addWidget(self.watcher_save_btn)
        layout.addLayout(save_row)
        return card

    # ---------------------------------------------------------- 信号 ----
    def _connect_signals(self) -> None:
        self.bridge.status_updated.connect(self._on_status)
        self.bridge.connection_changed.connect(self._on_connection_changed)
        self.bridge.mux_change_pending.connect(self._on_mux_pending)
        self._save_dispatcher.finished.connect(self._on_watcher_saved)

    # ---------------------------------------------------------- 通用 ----
    @staticmethod
    def _set_msg(label: QLabel, text: str, tone: str = "muted") -> None:
        label.setText(text)
        label.setProperty("tone", tone)
        style = label.style()
        style.unpolish(label)
        style.polish(label)
        label.update()

    def _update_action_state(self) -> None:
        online = self._online is True
        self.battery_apply_btn.setEnabled(online and not self._battery_busy)
        kbd_ok = self._kbd_available is not False
        self.kbd_apply_btn.setEnabled(online and kbd_ok and not self._kbd_busy)
        for name, box in self.aux_boxes.items():
            known = isinstance(self._aux_last.get(name), bool)
            box.setEnabled(online and known and name not in self._aux_inflight)
        for button in (self.mux_direct_btn, self.mux_hybrid_btn, self.mux_restore_btn):
            button.setEnabled(online and not self._mux_busy)
        self.mux_refresh_btn.setEnabled(online and not self._mux_busy)
        for w in (
            self.ecu_smu_box,
            self.ecu_gpb2_box,
            self.ecu_ctgp_spin,
            self.ecu_db_spin,
            self.ecu_gpu_btn,
            self.ecu_off_btn,
            self.ecu_refresh_btn,
        ):
            w.setEnabled(online and not self._ecu_busy)
        self.watcher_save_btn.setEnabled(online and not self._saving_watcher)
        for widget in (
            self.kbd_brightness_slider,
            self.kbd_brightness_spin,
            self.r_spin,
            self.g_spin,
            self.b_spin,
            self.color_btn,
        ):
            widget.setEnabled(kbd_ok)

    # ---------------------------------------------------------- 连接状态 ----
    def _on_connection_changed(self, online: bool, message: str) -> None:
        self._online = bool(online)
        if online:
            self.conn_badge.set_state("已连接 jlpowerd", "ok")
            self.offline_banner.hide()
        else:
            self.conn_badge.set_state("守护进程未连接", "danger")
            detail = (message or "").strip()
            if detail and detail != "守护进程未连接":
                self.offline_text.setText(
                    f"守护进程未连接：电池 / 键盘 / 辅助开关 / MUX / watcher 修改均无法生效（{detail}）；"
                    "系统自检与配置查看仍可用。"
                )
            else:
                self.offline_text.setText(
                    "守护进程未连接：电池 / 键盘 / 辅助开关 / MUX / watcher 修改均无法生效；"
                    "系统自检与配置查看仍可用。"
                )
            self.offline_banner.show()
        self._update_action_state()
        if online:
            self._request_mux()

    def _on_status(self, status: dict) -> None:
        if not isinstance(status, dict):
            return
        self._status = status
        self._update_battery_status(status)
        self._update_kbd_status(status)
        self._update_aux_status(status)
        self._update_mux_status(status)
        self._update_ec_unlock_status(status)

    # ---------------------------------------------------------- 电池 ----
    def _refresh_charge_types(self) -> None:
        try:
            text = CHARGE_TYPES_PATH.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            text = ""
        self.charge_types_label.setText(text or "—")

    def _on_battery_combo_activated(self, _index: int) -> None:
        self._battery_dirty = True

    def _update_battery_status(self, status: dict) -> None:
        bl = status.get("battery_limit") if isinstance(status.get("battery_limit"), dict) else {}
        self._last_battery_limit = bl
        self._apply_battery_limit_status(bl)

    def _apply_battery_limit_status(self, bl: dict, *, force: bool = False) -> None:
        if not isinstance(bl, dict) or not bl.get("available", False):
            self.battery_status_label.setText("电池限充状态：不可用（EC / 守护进程未就绪）")
            return
        parts: list[str] = []
        pct = bl.get("limit_pct")
        if isinstance(pct, int) and not isinstance(pct, bool):
            parts.append(f"0x07B9 限充上限 = {pct}%")
            if force or not self._battery_dirty:
                index = self.battery_combo.findData(pct)
                if index < 0:
                    self.battery_combo.addItem(f"{pct}%（当前）", pct)
                    index = self.battery_combo.findData(pct)
                if index >= 0:
                    self.battery_combo.setCurrentIndex(index)
        else:
            parts.append("0x07B9 读取失败")
        for key, label in (
            ("protection_mode", "0x07A6 保护模式"),
            ("gate_status", "0x0742 gate"),
            ("platform_override", "0x0770 平台覆盖"),
        ):
            value = bl.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                parts.append(f"{label}=0x{value:02X}")
        self.battery_status_label.setText(" · ".join(parts))

    def _on_battery_apply(self) -> None:
        if self._battery_busy:
            return
        if self._online is not True:
            self._set_msg(self.battery_msg, "守护进程未连接，无法设置电池限充。", "warn")
            self.message.emit("守护进程未连接，无法设置电池限充")
            return
        pct = self.battery_combo.currentData()
        if not isinstance(pct, int) or isinstance(pct, bool):
            pct = 0
        if not (pct == 0 or 50 <= pct <= 100):
            self._set_msg(
                self.battery_msg, f"非法限充值 {pct}%（只允许 0 或 50–100%）", "danger"
            )
            return
        self._battery_busy = True
        self._update_action_state()
        self._set_msg(self.battery_msg, f"正在设置电池限充 {pct}%…", "muted")
        self.bridge.call_async(
            "SetBatteryLimit",
            pct,
            callback=self._on_battery_result,
            err_callback=self._on_battery_error,
        )

    def _on_battery_result(self, result: Any) -> None:
        self._battery_busy = False
        self._update_action_state()
        if isinstance(result, dict) and result.get("ok") is False:
            detail = result.get("detail") or result.get("error") or "未知错误"
            self._battery_dirty = False
            self._apply_battery_limit_status(self._last_battery_limit, force=True)
            self._set_msg(self.battery_msg, f"设置失败：{detail}", "danger")
            self.message.emit(f"电池限充设置失败：{detail}")
            return
        self._battery_dirty = False
        bl = result.get("battery_limit") if isinstance(result, dict) else None
        if isinstance(bl, dict):
            self._last_battery_limit = bl
            self._apply_battery_limit_status(bl, force=True)
        pct = self.battery_combo.currentData()
        text = "已取消电池限充" if pct == 0 else f"电池限充已设为 {pct}%"
        self._set_msg(self.battery_msg, text, "ok")
        self.message.emit(text)

    def _on_battery_error(self, message: str) -> None:
        self._battery_busy = False
        self._battery_dirty = False
        self._apply_battery_limit_status(self._last_battery_limit, force=True)
        self._update_action_state()
        self._set_msg(self.battery_msg, f"设置失败：{message}", "danger")
        self.message.emit(f"电池限充设置失败：{message}")

    # ---------------------------------------------------------- 键盘 ----
    def _on_kbd_slider_changed(self, value: int) -> None:
        if self._kbd_updating:
            return
        self._kbd_updating = True
        try:
            self.kbd_brightness_spin.setValue(int(value))
        finally:
            self._kbd_updating = False
        self._kbd_dirty = True
        self._update_kbd_state_label()

    def _on_kbd_spin_changed(self, value: int) -> None:
        if self._kbd_updating:
            return
        self._kbd_updating = True
        try:
            self.kbd_brightness_slider.setValue(int(value))
        finally:
            self._kbd_updating = False
        self._kbd_dirty = True
        self._update_kbd_state_label()

    def _on_rgb_changed(self, *_args: Any) -> None:
        if self._kbd_updating:
            return
        self._kbd_dirty = True
        self._update_rgb_preview()
        self._update_kbd_state_label()

    def _set_rgb_widgets(self, rgb: Any) -> None:
        if not isinstance(rgb, (list, tuple)) or len(rgb) < 3:
            return
        self._kbd_updating = True
        try:
            for spin, value in zip((self.r_spin, self.g_spin, self.b_spin), rgb[:3]):
                try:
                    spin.setValue(max(0, min(255, int(value))))
                except (TypeError, ValueError):
                    spin.setValue(0)
        finally:
            self._kbd_updating = False
        self._update_rgb_preview()
        self._update_kbd_state_label()

    def _update_rgb_preview(self) -> None:
        r = int(self.r_spin.value())
        g = int(self.g_spin.value())
        b = int(self.b_spin.value())
        self.rgb_preview.setStyleSheet(
            f"background-color: rgb({r}, {g}, {b}); border: 1px solid #666; border-radius: 4px;"
        )
        self.rgb_preview.setToolTip(f"#{r:02X}{g:02X}{b:02X}")

    def _update_kbd_state_label(self) -> None:
        self.kbd_state_label.setText(
            f"当前：亮度 {int(self.kbd_brightness_spin.value())}/{int(self.kbd_brightness_spin.maximum())} · "
            f"RGB #{int(self.r_spin.value()):02X}{int(self.g_spin.value()):02X}{int(self.b_spin.value()):02X}"
        )

    def _choose_color(self) -> None:
        current = QColor(int(self.r_spin.value()), int(self.g_spin.value()), int(self.b_spin.value()))
        color = QColorDialog.getColor(current, self, "选择键盘 RGB 颜色")
        if color.isValid():
            self._set_rgb_widgets([color.red(), color.green(), color.blue()])
            self._kbd_dirty = True

    def _apply_kbd_status(self, kbd: dict, *, force: bool = False) -> None:
        if not kbd.get("available", False):
            self._kbd_available = False
            self._set_msg(self.kbd_msg, "未检测到 uniwill 键盘背光节点（离线）", "warn")
            self._update_action_state()
            return
        self._kbd_available = True
        max_b = kbd.get("max_brightness")
        if not isinstance(max_b, int) or isinstance(max_b, bool) or max_b <= 0:
            max_b = 4
        if force or not self._kbd_dirty:
            self._kbd_updating = True
            try:
                self.kbd_brightness_spin.setRange(0, max_b)
                self.kbd_brightness_slider.setRange(0, max_b)
                brightness = kbd.get("brightness")
                if isinstance(brightness, int) and not isinstance(brightness, bool):
                    b = max(0, min(max_b, brightness))
                    self.kbd_brightness_spin.setValue(b)
                    self.kbd_brightness_slider.setValue(b)
            finally:
                self._kbd_updating = False
            self._set_rgb_widgets(kbd.get("rgb"))
        self._update_kbd_state_label()
        self._update_action_state()

    def _update_kbd_status(self, status: dict) -> None:
        kbd = status.get("kbd") if isinstance(status.get("kbd"), dict) else None
        if not isinstance(kbd, dict):
            return
        self._kbd_last = dict(kbd)
        self._apply_kbd_status(kbd)

    def _on_kbd_apply(self) -> None:
        if self._kbd_busy:
            return
        if self._online is not True:
            self._set_msg(self.kbd_msg, "守护进程未连接，无法设置键盘背光。", "warn")
            self.message.emit("守护进程未连接，无法设置键盘背光")
            return
        if self._kbd_available is False:
            self._set_msg(self.kbd_msg, "未检测到 uniwill 键盘背光节点。", "warn")
            return
        brightness = int(self.kbd_brightness_spin.value())
        rgb = [int(self.r_spin.value()), int(self.g_spin.value()), int(self.b_spin.value())]
        spec = json.dumps({"brightness": brightness, "rgb": rgb}, ensure_ascii=False)
        self._kbd_busy = True
        self._update_action_state()
        self._set_msg(self.kbd_msg, "正在应用键盘背光…", "muted")
        self.bridge.call_async(
            "SetKbd",
            spec,
            callback=self._on_kbd_result,
            err_callback=self._on_kbd_error,
        )

    def _on_kbd_result(self, result: Any) -> None:
        self._kbd_busy = False
        if isinstance(result, dict) and result.get("ok") is False:
            self._update_action_state()
            detail = result.get("detail") or result.get("error") or "未知错误"
            self._set_msg(self.kbd_msg, f"应用失败：{detail}", "danger")
            self.message.emit(f"键盘背光应用失败：{detail}")
            return
        kbd = result.get("kbd") if isinstance(result, dict) else None
        self._kbd_dirty = False
        if isinstance(kbd, dict):
            self._kbd_last = dict(kbd)
            self._apply_kbd_status(kbd, force=True)
        detail = result.get("detail") if isinstance(result, dict) else ""
        self._update_action_state()
        self._set_msg(
            self.kbd_msg,
            f"键盘背光已应用{('：' + str(detail)) if detail else ''}",
            "ok",
        )
        self.message.emit("键盘背光已应用")

    def _on_kbd_error(self, message: str) -> None:
        self._kbd_busy = False
        self._update_action_state()
        self._set_msg(self.kbd_msg, f"应用失败：{message}", "danger")
        self.message.emit(f"键盘背光应用失败：{message}")

    # ---------------------------------------------------------- 辅助开关 ----
    def _update_aux_status(self, status: dict) -> None:
        aux = status.get("aux_switches") if isinstance(status.get("aux_switches"), dict) else None
        if aux is None:
            return
        for name, box in self.aux_boxes.items():
            if name in self._aux_inflight:
                continue
            value = aux.get(name)
            self._aux_last[name] = value if isinstance(value, bool) else None
            self._loading = True
            try:
                if isinstance(value, bool):
                    box.setChecked(value)
            finally:
                self._loading = False
        self._update_action_state()

    def _revert_aux(self, name: str) -> None:
        box = self.aux_boxes.get(name)
        if box is None:
            return
        self._loading = True
        try:
            box.setChecked(bool(self._aux_last.get(name)))
        finally:
            self._loading = False

    def _on_aux_toggled(self, name: str, checked: bool) -> None:
        if self._loading:
            return
        label = AUX_LABELS.get(name, name)
        if self._online is not True:
            self._revert_aux(name)
            self._set_msg(self.aux_msg, "守护进程未连接，无法写入辅助开关。", "warn")
            self.message.emit("守护进程未连接，无法写入辅助开关")
            return
        if name in self._aux_inflight:
            return
        self._aux_inflight.add(name)
        self._update_action_state()
        self._set_msg(self.aux_msg, f"正在设置 {label}…", "muted")
        spec = f"{name}:{1 if checked else 0}"
        self.bridge.call_async(
            "SetAuxSwitch",
            spec,
            callback=lambda result, n=name, c=checked: self._on_aux_result(n, c, result),
            err_callback=lambda msg, n=name, c=checked: self._on_aux_error(n, c, msg),
        )

    def _on_aux_result(self, name: str, checked: bool, result: Any) -> None:
        self._aux_inflight.discard(name)
        label = AUX_LABELS.get(name, name)
        if isinstance(result, dict) and result.get("ok") is False:
            detail = result.get("detail") or result.get("error") or "未知错误"
            self._revert_aux(name)
            self._update_action_state()
            self._set_msg(self.aux_msg, f"设置 {label} 失败：{detail}", "danger")
            self.message.emit(f"设置 {label} 失败：{detail}")
            return
        aux = result.get("aux_switches") if isinstance(result, dict) else None
        if isinstance(aux, dict) and isinstance(aux.get(name), bool):
            self._aux_last[name] = aux[name]
            self._loading = True
            try:
                self.aux_boxes[name].setChecked(aux[name])
            finally:
                self._loading = False
        else:
            self._aux_last[name] = checked
        self._update_action_state()
        text = f"{label} 已{'开启' if checked else '关闭'}"
        self._set_msg(self.aux_msg, text, "ok")
        self.message.emit(text)

    # ---------------------------------------------------------- EC 工程解锁 ----
    def _update_ec_unlock_status(self, payload: dict) -> None:
        ecu = payload.get("ec_unlock") if isinstance(payload.get("ec_unlock"), dict) else None
        if ecu is None:
            return
        smu = bool(ecu.get("smu_disabled"))
        gpb2 = bool(ecu.get("gpb2_disabled"))
        self._ecu_smu = smu
        self._ecu_gpb2 = gpb2
        self._loading = True
        try:
            self.ecu_smu_box.setChecked(smu)
            self.ecu_gpb2_box.setChecked(gpb2)
            gpu = ecu.get("gpu") if isinstance(ecu.get("gpu"), dict) else {}
            if gpu.get("ctgp_offset") is not None:
                self.ecu_ctgp_spin.setValue(int(gpu["ctgp_offset"]))
            if gpu.get("db_offset") is not None:
                self.ecu_db_spin.setValue(int(gpu["db_offset"]))
        finally:
            self._loading = False
        if smu and gpb2:
            self.ecu_badge.set_state("全解锁 (0x21)", "warn")
        elif smu:
            self.ecu_badge.set_state("已解锁 SMU (0x20)", "ok")
        else:
            self.ecu_badge.set_state("原厂接管", "muted")
        dcp = ecu.get("dc_power") if isinstance(ecu.get("dc_power"), dict) else {}
        if not dcp and isinstance(payload.get("ec_power"), dict):
            dcp = payload["ec_power"]
        r41 = ecu.get("reg_0741")
        r41_s = f"0x0741=0x{int(r41):02X}" if r41 is not None else "0x0741=?"
        if dcp.get("available"):
            self.ecu_detail.setText(
                f"DC-IN {dcp.get('dc_in_w')}W · 系统 {dcp.get('sys_w')}W · "
                f"{dcp.get('adapter_v')}V/{dcp.get('adapter_a')}A · {r41_s}"
            )
        else:
            self.ecu_detail.setText(f"{r41_s} · 物理性能键保留")

    def _send_ec_unlock(self, spec: str) -> None:
        if self._online is not True or self._ecu_busy:
            return
        self._ecu_busy = True
        self._update_action_state()
        self.ecu_msg.setText(f"正在执行 {spec}…")
        self.bridge.set_ec_unlock(
            spec,
            callback=lambda res: self._on_ec_unlock_done(res, spec),
            err_callback=lambda err: self._on_ec_unlock_err(err),
        )

    def _on_ec_unlock_toggled(self, _checked: bool) -> None:
        if self._loading:
            return
        smu = self.ecu_smu_box.isChecked()
        gpb2 = self.ecu_gpb2_box.isChecked()
        if smu and gpb2:
            spec = "full"
        elif smu:
            spec = "on"
        else:
            spec = "off"
        self._send_ec_unlock(spec)

    def _on_ec_gpu_apply(self) -> None:
        self._send_ec_unlock(
            f"gpu ctgp={self.ecu_ctgp_spin.value()} db={self.ecu_db_spin.value()}"
        )

    def _on_ec_unlock_off(self) -> None:
        self._send_ec_unlock("off")

    def _on_ec_unlock_refresh(self) -> None:
        self._send_ec_unlock("status")

    def _on_ec_unlock_done(self, result: Any, spec: str) -> None:
        self._ecu_busy = False
        if isinstance(result, dict):
            self._update_ec_unlock_status(result)
            detail = result.get("detail") or spec
            self.ecu_msg.setText(f"已完成：{detail}" if result.get("ok") else f"失败：{detail}")
        self._update_action_state()

    def _on_ec_unlock_err(self, err: str) -> None:
        self._ecu_busy = False
        self.ecu_msg.setText(f"失败：{err}")
        self._update_action_state()

    def _on_aux_error(self, name: str, checked: bool, message: str) -> None:
        self._aux_inflight.discard(name)
        label = AUX_LABELS.get(name, name)
        self._revert_aux(name)
        self._update_action_state()
        self._set_msg(self.aux_msg, f"设置 {label} 失败：{message}", "danger")
        self.message.emit(f"设置 {label} 失败：{message}")

    # ---------------------------------------------------------- MUX ----
    def _update_mux_status(self, status: dict) -> None:
        mux = status.get("mux")
        if isinstance(mux, str) and mux:
            self._mux_current = mux
        intent = status.get("mux_intent")
        if isinstance(intent, str) and intent in ("direct", "hybrid"):
            self._mux_intent = intent
        else:
            pending = status.get("mux_pending")
            if isinstance(pending, str) and pending in ("direct", "hybrid"):
                self._mux_intent = pending
        self._render_mux_status()

    def _render_mux_status(self) -> None:
        current = self._mux_current or "unknown"
        label = MUX_LABELS.get(current, current)
        tone = "info" if current in ("direct", "hybrid") else "warn"
        pending = (
            self._mux_intent
            if self._mux_intent in ("direct", "hybrid") and self._mux_intent != current
            else None
        )
        badge_text = label
        if pending is not None:
            badge_text = f"{label} → 待重启 {MUX_LABELS.get(pending, pending)}"
        self.mux_badge.set_state(badge_text, tone)

        status = self._status
        parts: list[str] = []
        snapshots = status.get("mux_snapshots")
        if isinstance(snapshots, list) and snapshots:
            parts.append("快照：" + ", ".join(str(item) for item in snapshots))
        else:
            parts.append("快照：缺少（需 jlpower mux snapshot）")
        diff = status.get("mux_diff_positions")
        if isinstance(diff, list):
            if diff:
                shown = ", ".join(str(item) for item in diff[:6])
                more = "…" if len(diff) > 6 else ""
                parts.append(f"差异字节：{shown}{more}")
            else:
                parts.append("差异字节：未确定")
        verified = status.get("mux_verified")
        if isinstance(verified, bool):
            parts.append("单字节标定：" + ("已验证" if verified else "未标定"))
        offset = status.get("mux_offset")
        if isinstance(offset, int) and not isinstance(offset, bool):
            parts.append(f"offset=0x{offset:02X}")
        if pending is not None:
            parts.append(f"目标={pending}（重启后生效）")
        self.mux_detail.setText(" · ".join(parts))

    def _request_mux(self) -> None:
        if self._online is not True:
            return
        self.bridge.call_async(
            "GetMux",
            callback=self._on_get_mux,
            err_callback=self._on_get_mux_error,
        )

    def _on_get_mux(self, result: Any) -> None:
        mux: Any = None
        if isinstance(result, dict):
            mux = result.get("mux")
        elif isinstance(result, str):
            mux = result
        if isinstance(mux, str) and mux:
            self._mux_current = mux
            self._render_mux_status()

    def _on_get_mux_error(self, message: str) -> None:
        self._set_msg(self.mux_msg, f"GetMux 失败：{message}", "danger")

    def _confirm_mux(self, title: str, text: str, informative: str, ok_text: str) -> bool:
        box = QMessageBox(self)
        box.setWindowTitle(title)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setText(text)
        box.setInformativeText(informative)
        box.setStandardButtons(
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        box.setDefaultButton(QMessageBox.StandardButton.No)
        yes_button = box.button(QMessageBox.StandardButton.Yes)
        no_button = box.button(QMessageBox.StandardButton.No)
        if yes_button is not None:
            yes_button.setText(ok_text)
        if no_button is not None:
            no_button.setText("取消")
        return box.exec() == QMessageBox.StandardButton.Yes

    def _on_mux_clicked(self, mode: str) -> None:
        if self._mux_busy:
            return
        if self._online is not True:
            self._set_msg(self.mux_msg, "守护进程未连接，无法切换 MUX。", "warn")
            self.message.emit("守护进程未连接，无法切换 MUX")
            return
        label = MUX_LABELS.get(mode, mode)
        current = MUX_LABELS.get(self._mux_current or "unknown", self._mux_current or "未知")
        if not self._confirm_mux(
            "切换 MUX 显卡模式",
            f"切换到「{label}」？",
            "这是 BIOS 级硬件通路切换：写入 EFI 变量后必须重启才能生效。\n"
            "修改前会自动备份变量，可用「从备份恢复」回退。\n"
            f"当前模式：{current}",
            f"切换到{label}",
        ):
            return
        self._mux_busy = True
        self._update_action_state()
        self._set_msg(self.mux_msg, f"正在写入 MUX 变量（{label}）…", "muted")
        self.bridge.call_async(
            "SetMux",
            mode,
            callback=lambda result, m=mode: self._on_mux_result(m, result),
            err_callback=self._on_mux_error,
        )

    def _on_mux_result(self, mode: str, result: Any) -> None:
        self._mux_busy = False
        self._update_action_state()
        if not isinstance(result, dict) or result.get("ok") is False:
            detail = _step_detail(result) or "未知错误"
            self._set_msg(self.mux_msg, f"切换 MUX 失败：{detail}", "danger")
            self.message.emit(f"切换 MUX 失败：{detail}")
            return
        detail = _step_detail(result)
        text = f"MUX 已写入：{detail}" if detail else "MUX 变量已写入，重启后生效。"
        self._set_msg(self.mux_msg, text, "ok")
        self.message.emit("MUX 变量已写入，重启后生效")
        self._mux_intent = mode
        self._render_mux_status()
        QMessageBox.information(
            self,
            "MUX 已写入，需重启生效",
            "EFI 变量已写入，请保存工作后手动重启系统使其生效。\n\n" + (detail or ""),
        )
        self.bridge.refresh_status()
        self._request_mux()

    def _on_mux_restore_clicked(self) -> None:
        if self._mux_busy:
            return
        if self._online is not True:
            self._set_msg(self.mux_msg, "守护进程未连接，无法恢复 MUX。", "warn")
            self.message.emit("守护进程未连接，无法恢复 MUX")
            return
        if not self._confirm_mux(
            "从备份恢复 MUX 变量",
            "从备份恢复 MUX EFI 变量？",
            "将写回最近一次自动备份的变量内容，同样需要重启才能生效。\n"
            "请确认备份对应的是期望的显卡模式。",
            "从备份恢复",
        ):
            return
        self._mux_busy = True
        self._update_action_state()
        self._set_msg(self.mux_msg, "正在从备份恢复 MUX 变量…", "muted")
        self.bridge.call_async(
            "RestoreMux",
            callback=self._on_mux_restore_result,
            err_callback=self._on_mux_error,
        )

    def _on_mux_restore_result(self, result: Any) -> None:
        self._mux_busy = False
        self._update_action_state()
        if not isinstance(result, dict) or result.get("ok") is False:
            detail = _step_detail(result) or "未知错误"
            self._set_msg(self.mux_msg, f"恢复 MUX 失败：{detail}", "danger")
            self.message.emit(f"恢复 MUX 失败：{detail}")
            return
        detail = _step_detail(result)
        text = f"MUX 已从备份恢复：{detail}" if detail else "MUX 已从备份恢复，重启后生效。"
        self._set_msg(self.mux_msg, text, "ok")
        self.message.emit("MUX 已从备份恢复，重启后生效")
        QMessageBox.information(
            self,
            "MUX 已恢复，需重启生效",
            "EFI 变量已写回备份，请保存工作后手动重启系统使其生效。\n\n" + (detail or ""),
        )
        self.bridge.refresh_status()
        self._request_mux()

    def _on_mux_error(self, message: str) -> None:
        self._mux_busy = False
        self._update_action_state()
        self._set_msg(self.mux_msg, f"MUX 操作失败：{message}", "danger")
        self.message.emit(f"MUX 操作失败：{message}")

    def _on_mux_pending(self, current: str, wanted: str) -> None:
        if current:
            self._mux_current = current
        if wanted in ("direct", "hybrid"):
            self._mux_intent = wanted
        self._render_mux_status()
        self._set_msg(
            self.mux_msg,
            f"MUX 待重启切换：{MUX_LABELS.get(current, current or '?')} → "
            f"{MUX_LABELS.get(wanted, wanted or '?')}（重启后生效）",
            "warn",
        )

    # ---------------------------------------------------------- 自检 ----
    def _refresh_self_check(self) -> None:
        _data, path, _error = load_main_config()
        items = run_self_check(config_path=path)
        by_key: dict[str, CheckItem] = {item.key: item for item in items}
        for key, title in SELF_CHECK_KEYS:
            item = by_key.get(key)
            if item is None:
                item = CheckItem(key, title, "info", "未执行")
            tone = item.status if item.status in ("ok", "warn", "danger", "info") else "muted"
            badge = self._selfcheck_badges[key]
            badge.set_state(STATUS_TEXT.get(tone, "—"), tone)
            self._selfcheck_details[key].setText(item.detail)

    # ---------------------------------------------------------- watcher ----
    def _load_watcher_config(self) -> None:
        data, source, error = load_main_config()
        self._watcher_source = source
        watcher = (
            data.get("watcher")
            if isinstance(data, dict) and isinstance(data.get("watcher"), dict)
            else {}
        )
        enabled = bool(watcher.get("enabled", False))
        game_profile = str(watcher.get("game_profile", "game") or "game")
        raw_procs = watcher.get("game_procs")
        procs = (
            [str(item) for item in raw_procs if str(item).strip()]
            if isinstance(raw_procs, list)
            else []
        )

        self._loading = True
        try:
            self.watcher_enabled.setChecked(enabled)
            self.watcher_profile.clear()
            profiles, _path, _err = load_profile_defs()
            names = [name for name, _profile in profiles]
            for name in names:
                self.watcher_profile.addItem(name)
            index = self.watcher_profile.findText(game_profile)
            if index < 0:
                self.watcher_profile.addItem(game_profile)
                index = self.watcher_profile.findText(game_profile)
            self.watcher_profile.setCurrentIndex(max(0, index))
            self.procs_list.clear()
            for proc in procs:
                self.procs_list.addItem(proc)
        finally:
            self._loading = False
        self._watcher_initial = {
            "enabled": enabled,
            "game_profile": game_profile,
            "game_procs": list(procs),
        }
        target = main_config_path()
        self.watcher_path_label.setText(f"配置：{target}")
        if source is not None:
            self.watcher_path_label.setToolTip(f"已读取：{source}")
        if error:
            self._set_msg(self.watcher_msg, f"读取配置失败：{error}", "warn")

    def _watcher_current(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.watcher_enabled.isChecked()),
            "game_profile": self.watcher_profile.currentText().strip() or "game",
            "game_procs": [
                self.procs_list.item(index).text()
                for index in range(self.procs_list.count())
            ],
        }

    def _on_proc_add(self) -> None:
        text = self.proc_input.text().strip()
        if not text:
            return
        existing = [
            self.procs_list.item(index).text().lower()
            for index in range(self.procs_list.count())
        ]
        if text.lower() in existing:
            self._set_msg(self.watcher_msg, f"列表已包含 {text}", "warn")
            self.proc_input.clear()
            return
        self.procs_list.addItem(text)
        self.proc_input.clear()

    def _on_proc_remove(self) -> None:
        row = self.procs_list.currentRow()
        if row < 0:
            self._set_msg(self.watcher_msg, "请先选中要删除的行。", "warn")
            return
        item = self.procs_list.takeItem(row)
        if item is not None:
            item = None  # 释放 Qt 对象

    def _build_watcher_updates(self) -> dict[str, Any] | None:
        current = self._watcher_current()
        if not current["game_profile"]:
            self._set_msg(self.watcher_msg, "目标档位不能为空。", "danger")
            return None
        if current["enabled"] and not current["game_procs"]:
            self._set_msg(
                self.watcher_msg, "启用进程感知时至少需要填写一个进程关键字。", "danger"
            )
            return None
        updates: dict[str, Any] = {}
        for key in ("enabled", "game_profile", "game_procs"):
            if current[key] != self._watcher_initial.get(key):
                updates[key] = current[key]
        return updates

    def _on_watcher_save(self) -> None:
        if self._saving_watcher:
            return
        if self._online is not True:
            self._set_msg(self.watcher_msg, "守护进程未连接，无法保存并 Reload。", "warn")
            self.message.emit("守护进程未连接，无法保存 watcher 配置")
            return
        updates = self._build_watcher_updates()
        if updates is None:
            return
        if not updates:
            self._set_msg(self.watcher_msg, "没有需要保存的改动。", "muted")
            self.message.emit("没有需要保存的改动")
            return
        self._saving_watcher = True
        self._update_action_state()
        self._set_msg(self.watcher_msg, "正在保存 [watcher]…", "muted")
        self._save_dispatcher.save(
            "watcher",
            updates,
            target_path=main_config_path(),
            base_path=self._watcher_source,
            fallback_paths=main_config_candidates(),
        )

    def _on_watcher_saved(self, result: Any) -> None:
        if not isinstance(result, SaveResult):
            result = SaveResult(False, main_config_path(), str(result))
        if not result.ok:
            self._saving_watcher = False
            self._update_action_state()
            self._set_msg(self.watcher_msg, f"保存失败：{result.message}", "danger")
            self.message.emit(f"保存 watcher 失败：{result.message}")
            return
        self._set_msg(self.watcher_msg, f"已保存（{result.message}），正在 Reload…", "muted")
        self.message.emit("[watcher] 已保存，正在 Reload…")
        self.bridge.call_async(
            "Reload",
            callback=self._on_watcher_reload_done,
            err_callback=self._on_watcher_reload_error,
        )

    def _on_watcher_reload_done(self, result: Any) -> None:
        if isinstance(result, dict) and result.get("ok") is False:
            detail = result.get("error") or "未知错误"
            self._finish_watcher(False, f"已保存，但 Reload 失败：{detail}")
            return
        self._finish_watcher(True, "[watcher] 规则已保存并 Reload 生效。")

    def _on_watcher_reload_error(self, message: str) -> None:
        self._finish_watcher(False, f"已保存，但 Reload 失败：{message}")

    def _finish_watcher(self, ok: bool, message: str) -> None:
        self._saving_watcher = False
        self._update_action_state()
        self._set_msg(self.watcher_msg, message, "ok" if ok else "danger")
        self.message.emit(message)
        if ok:
            self._watcher_initial = self._watcher_current()
