"""页面 2：CPU & SMU 调优。

展示当前档位的 PPT（STAPM / Slow / Fast）、Tctl 墙、最大频率、Boost、EPP、
在线核心数、CO 与 Curve Shaper；可编辑后保存到 ``profiles.toml``
（无权限时通过 ``pkexec`` 原子写入）并触发 ``Reload`` + ``Reapply``。

Curve Shaper 5 频段（min/low/med/high/max）修改后经 350ms 防抖自动调用
``SetCurveShaper`` 实时下发；当等效负压（CO + 最小频段值）< -15 时显示醒目
警示并弹窗确认。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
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
    ProfileSaveDispatcher,
    SaveResult,
    load_profile_defs,
)
from ..telemetry import TelemetryService
from ..theme import ThemeManager
from ..widgets.cards import MetricCard, StatusBadge

EPP_CHOICES = (
    "performance",
    "balance_performance",
    "balance_power",
    "power",
)
CORE_CHOICES: tuple[tuple[str, int], ...] = (
    ("全部", 0),
    ("8 核", 8),
    ("4 核", 4),
)
SHAPER_KEYS = ("min", "low", "med", "high", "max")
#: 未设置 cpu_ppt 的档位在 UI 中的初始显示值（不保存则不会写入）
DEFAULT_PPT = (42, 52, 48, 85)  # (stapm, fast, slow, tctl)
#: 等效负压安全阈值（CO + 最小 Curve Shaper 频段值）
UNSAFE_THRESHOLD = -15
SHAPER_DEBOUNCE_MS = 350


def _as_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value))
        except ValueError:
            return default
    return default


def _clamp_int(value: int, low: int, high: int) -> int:
    return low if value < low else high if value > high else value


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


class CpuPage(QWidget):
    """CPU & SMU 调优页。"""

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
        self._profiles: dict[str, dict[str, Any]] = {}
        self._profile_source: Path | None = None
        self._profile_error: str | None = None
        self._active_profile: str | None = None
        self._active_profile_dict: dict[str, Any] = {}
        self._loading = False
        self._saving = False
        self._unsafe_ack = False
        self._accepted_co = 0
        self._accepted_shaper = {key: 0 for key in SHAPER_KEYS}
        self._initial_ppt: tuple[int, int, int, int] = DEFAULT_PPT
        self._ppt_present = False
        self._smu_co_text = "SMU 实测：—"
        self._shaper_pending = False
        self._metrics: dict[str, MetricCard] = {}
        self._shaper_spins: dict[str, QSpinBox] = {}

        self._shaper_timer = QTimer(self)
        self._shaper_timer.setSingleShot(True)
        self._shaper_timer.setInterval(SHAPER_DEBOUNCE_MS)
        self._shaper_timer.timeout.connect(self._on_shaper_debounce)

        self._save_dispatcher = ProfileSaveDispatcher(self)

        self._build_ui()
        self._connect_signals()

        self._load_profiles_from_disk()
        guess = self._guess_current_profile()
        if guess:
            self._load_profile(guess)
        else:
            self.profile_tag.setText("当前档位：—")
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

        # 标题行
        header = QHBoxLayout()
        header.setSpacing(8)
        title = QLabel("CPU & SMU 调优", content)
        title.setObjectName("PageTitle")
        self.conn_badge = StatusBadge("连接中…", "muted", content)
        self.profile_tag = QLabel("当前档位：—", content)
        self.profile_tag.setObjectName("ProfileTag")
        hint = QLabel("保存将写入 profiles.toml 并触发 Reload + Reapply", content)
        hint.setObjectName("SectionHint")
        header.addWidget(title)
        header.addWidget(self.conn_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        header.addWidget(self.profile_tag, 0, Qt.AlignmentFlag.AlignVCenter)
        header.addStretch(1)
        header.addWidget(hint)
        layout.addLayout(header)

        # 离线横幅
        self.offline_banner = QFrame(content)
        self.offline_banner.setObjectName("OfflineBanner")
        banner_layout = QHBoxLayout(self.offline_banner)
        banner_layout.setContentsMargins(12, 6, 12, 6)
        self.offline_text = QLabel(
            "守护进程未连接：Curve Shaper 无法下发，保存后也无法 Reload / Reapply；"
            "仍可浏览当前档位配置。",
            self.offline_banner,
        )
        self.offline_text.setObjectName("OfflineBannerText")
        self.offline_text.setWordWrap(True)
        banner_layout.addWidget(self.offline_text)
        self.offline_banner.hide()
        layout.addWidget(self.offline_banner)

        # 当前档位指标卡（2 行 × 4 列）
        metrics_grid = QGridLayout()
        metrics_grid.setHorizontalSpacing(8)
        metrics_grid.setVerticalSpacing(8)
        metric_specs = (
            ("ppt", "PPT（STAPM / Slow / Fast）", "W"),
            ("tctl_wall", "Tctl 温度墙", "°C"),
            ("max_freq", "最大频率", "MHz"),
            ("cores", "在线核心数", ""),
            ("boost", "Boost", ""),
            ("epp", "EPP", ""),
            ("co", "CO 偏移", ""),
            ("shaper", "Curve Shaper", ""),
        )
        for index, (key, title_text, unit) in enumerate(metric_specs):
            card = MetricCard(title_text, unit, content)
            self._metrics[key] = card
            metrics_grid.addWidget(card, index // 4, index % 4)
        for column in range(4):
            metrics_grid.setColumnStretch(column, 1)
        layout.addLayout(metrics_grid)

        # 编辑卡片
        edit_card = QFrame(content)
        edit_card.setObjectName("PageCard")
        edit_layout = QVBoxLayout(edit_card)
        edit_layout.setContentsMargins(14, 12, 14, 14)
        edit_layout.setSpacing(10)

        edit_head = QHBoxLayout()
        edit_title = QLabel("档位参数编辑", edit_card)
        edit_title.setObjectName("SectionTitle")
        self.ppt_note = QLabel("", edit_card)
        self.ppt_note.setObjectName("SectionHint")
        self.ppt_note.setWordWrap(True)
        edit_head.addWidget(edit_title)
        edit_head.addStretch(1)
        edit_head.addWidget(self.ppt_note)
        edit_layout.addLayout(edit_head)

        self.stapm_spin = self._spin(5, 120, 42, " W")
        self.fast_spin = self._spin(5, 150, 52, " W")
        self.slow_spin = self._spin(5, 150, 48, " W")
        self.tctl_spin = self._spin(60, 110, 85, " ℃")
        self.max_freq_spin = self._spin(0, 6000, 0, " MHz")
        self.max_freq_spin.setSpecialValueText("不限")
        self.boost_check = QCheckBox("开启 CPU Boost", content)
        self.boost_check.setToolTip(
            "cpu_boost：0 关闭 CPB / 1 开启；关闭 Boost 会把 cpuinfo_max_freq 拉低到基准频率"
        )
        self.epp_combo = QComboBox(content)
        self.epp_combo.setMinimumWidth(150)
        for choice in EPP_CHOICES:
            self.epp_combo.addItem(choice)
        self.cores_combo = QComboBox(content)
        for label, value in CORE_CHOICES:
            self.cores_combo.addItem(label, value)

        self.co_slider = QSlider(Qt.Orientation.Horizontal, content)
        self.co_slider.setRange(-30, 0)
        self.co_slider.setSingleStep(1)
        self.co_slider.setPageStep(5)
        self.co_spin = QSpinBox(content)
        self.co_spin.setRange(-30, 0)
        self.co_spin.setSingleStep(1)
        self.co_spin.setFixedWidth(68)
        co_row = QWidget(content)
        co_layout = QHBoxLayout(co_row)
        co_layout.setContentsMargins(0, 0, 0, 0)
        co_layout.setSpacing(6)
        co_layout.addWidget(self.co_slider, 1)
        co_layout.addWidget(self.co_spin)

        form = QGridLayout()
        form.setHorizontalSpacing(10)
        form.setVerticalSpacing(8)
        form.addWidget(self._field("STAPM (W)", self.stapm_spin), 0, 0)
        form.addWidget(self._field("Fast (W)", self.fast_spin), 0, 1)
        form.addWidget(self._field("Slow (W)", self.slow_spin), 0, 2)
        form.addWidget(self._field("Tctl 温度墙 (℃)", self.tctl_spin), 0, 3)
        form.addWidget(self._field("最大频率 (MHz，0=不限)", self.max_freq_spin), 1, 0)
        form.addWidget(self._field("Boost", self.boost_check), 1, 1)
        form.addWidget(self._field("EPP", self.epp_combo), 1, 2)
        form.addWidget(self._field("在线核心数", self.cores_combo), 1, 3)
        form.addWidget(self._field("CO 偏移（-30 ~ 0，负值=降压）", co_row), 2, 0, 1, 2)
        for column in range(4):
            form.setColumnStretch(column, 1)
        edit_layout.addLayout(form)

        save_row = QHBoxLayout()
        save_row.setSpacing(8)
        self.status_label = QLabel("", edit_card)
        self.status_label.setObjectName("InlineStatus")
        self.status_label.setWordWrap(True)
        self.save_btn = QPushButton("保存并应用（Reload + Reapply）", edit_card)
        self.save_btn.setObjectName("PrimaryButton")
        self.save_btn.setToolTip(
            "仅把发生改动的字段写入 profiles.toml（无写权限时调用 pkexec 原子写入），"
            "然后依次调用 D-Bus Reload 与 Reapply"
        )
        save_row.addWidget(self.status_label, 1)
        save_row.addWidget(self.save_btn)
        edit_layout.addLayout(save_row)
        layout.addWidget(edit_card)

        # Curve Shaper 卡片
        shaper_card = QFrame(content)
        shaper_card.setObjectName("PageCard")
        shaper_layout = QVBoxLayout(shaper_card)
        shaper_layout.setContentsMargins(14, 12, 14, 14)
        shaper_layout.setSpacing(10)

        shaper_head = QHBoxLayout()
        shaper_title = QLabel("Curve Shaper（5 频段 · SetCurveShaper 实时下发）", shaper_card)
        shaper_title.setObjectName("SectionTitle")
        shaper_hint = QLabel("负值 = 降压 · 修改后自动下发", shaper_card)
        shaper_hint.setObjectName("SectionHint")
        shaper_head.addWidget(shaper_title)
        shaper_head.addStretch(1)
        shaper_head.addWidget(shaper_hint)
        shaper_layout.addLayout(shaper_head)

        shaper_grid = QGridLayout()
        shaper_grid.setHorizontalSpacing(10)
        shaper_grid.setVerticalSpacing(8)
        for column, key in enumerate(SHAPER_KEYS):
            spin = QSpinBox(shaper_card)
            spin.setRange(-30, 0)
            spin.setSingleStep(1)
            spin.setValue(0)
            spin.setToolTip(
                f"Curve Shaper {key} 频段（-30 ~ 0；负值=降压）"
            )
            spin.valueChanged.connect(self._on_shaper_edited)
            self._shaper_spins[key] = spin
            shaper_grid.addWidget(self._field(key, spin), 0, column)
            shaper_grid.setColumnStretch(column, 1)
        shaper_layout.addLayout(shaper_grid)

        self.safety_warning = QLabel("", shaper_card)
        self.safety_warning.setObjectName("SafetyWarning")
        self.safety_warning.setWordWrap(True)
        self.safety_warning.hide()
        shaper_layout.addWidget(self.safety_warning)

        shaper_row = QHBoxLayout()
        shaper_row.setSpacing(8)
        self.apply_shaper_btn = QPushButton("立即下发 Curve Shaper", shaper_card)
        self.apply_shaper_btn.setToolTip(
            "将当前 5 频段数值以 JSON 形式发送给 SetCurveShaper（立即生效，重启后失效，"
            "持久化需保存到 profiles.toml）"
        )
        self.shaper_status = QLabel("", shaper_card)
        self.shaper_status.setObjectName("InlineStatus")
        self.shaper_status.setWordWrap(True)
        shaper_row.addWidget(self.apply_shaper_btn)
        shaper_row.addWidget(self.shaper_status, 1)
        shaper_layout.addLayout(shaper_row)
        layout.addWidget(shaper_card)

        layout.addStretch(1)

    def _spin(
        self, minimum: int, maximum: int, value: int, suffix: str = ""
    ) -> QSpinBox:
        spin = QSpinBox(self)
        spin.setRange(minimum, maximum)
        spin.setValue(_clamp_int(value, minimum, maximum))
        if suffix:
            spin.setSuffix(suffix)
        return spin

    def _field(self, title: str, widget: QWidget) -> QWidget:
        box = QWidget(self)
        box_layout = QVBoxLayout(box)
        box_layout.setContentsMargins(0, 0, 0, 0)
        box_layout.setSpacing(2)
        label = QLabel(title, box)
        label.setObjectName("FieldLabel")
        box_layout.addWidget(label)
        box_layout.addWidget(widget)
        return box

    # ---------------------------------------------------------- 信号 ----
    def _connect_signals(self) -> None:
        self.bridge.status_updated.connect(self._on_status)
        self.bridge.profile_changed.connect(self._on_profile_changed)
        self.bridge.connection_changed.connect(self._on_connection_changed)
        self._save_dispatcher.finished.connect(self._on_save_finished)

        self.stapm_spin.valueChanged.connect(self._on_form_edited)
        self.fast_spin.valueChanged.connect(self._on_form_edited)
        self.slow_spin.valueChanged.connect(self._on_form_edited)
        self.tctl_spin.valueChanged.connect(self._on_form_edited)
        self.max_freq_spin.valueChanged.connect(self._on_form_edited)
        self.boost_check.toggled.connect(self._on_form_edited)
        self.epp_combo.currentIndexChanged.connect(self._on_form_edited)
        self.cores_combo.currentIndexChanged.connect(self._on_form_edited)
        self.co_spin.valueChanged.connect(self._on_co_spin_changed)
        self.co_slider.valueChanged.connect(self._on_co_slider_changed)
        self.save_btn.clicked.connect(self._on_save_clicked)
        self.apply_shaper_btn.clicked.connect(self._on_apply_shaper_clicked)

    # ---------------------------------------------------------- 档位加载 ----
    def _load_profiles_from_disk(self) -> None:
        profiles, source, error = load_profile_defs()
        self._profiles = {name: profile for name, profile in profiles}
        self._profile_source = source
        self._profile_error = error

    def _guess_current_profile(self) -> str | None:
        run_dir = Path(os.environ.get("JLPOWER_RUN", "/run/jlpower"))
        try:
            data = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
            name = data.get("profile") if isinstance(data, dict) else None
            if isinstance(name, str) and name in self._profiles:
                return name
        except (OSError, ValueError):
            pass
        return next(iter(self._profiles), None)

    def _profile_label(self, name: str) -> str:
        profile = self._profiles.get(name, {})
        label = profile.get("label")
        return f"{name} · {label}" if label else name

    def _load_profile(self, name: str, *, force: bool = False) -> None:
        if not force and name == self._active_profile and self._active_profile_dict:
            return
        profile = self._profiles.get(name)
        if profile is None:
            self._load_profiles_from_disk()
            profile = self._profiles.get(name)
        self._active_profile = name
        if profile is None:
            self._active_profile_dict = {}
            self.profile_tag.setText(f"当前档位：{name}（未定义）")
            return
        self._active_profile_dict = dict(profile)
        self._loading = True
        try:
            self.profile_tag.setText(f"当前档位：{self._profile_label(name)}")

            ppt = profile.get("cpu_ppt") if isinstance(profile.get("cpu_ppt"), dict) else None
            self._ppt_present = ppt is not None
            if ppt is not None:
                ppt_values = (
                    _as_int(ppt.get("stapm"), DEFAULT_PPT[0]),
                    _as_int(ppt.get("fast"), DEFAULT_PPT[1]),
                    _as_int(ppt.get("slow"), DEFAULT_PPT[2]),
                    _as_int(ppt.get("tctl"), DEFAULT_PPT[3]),
                )
            else:
                ppt_values = DEFAULT_PPT
            self.stapm_spin.setValue(_clamp_int(ppt_values[0], 5, 120))
            self.fast_spin.setValue(_clamp_int(ppt_values[1], 5, 150))
            self.slow_spin.setValue(_clamp_int(ppt_values[2], 5, 150))
            self.tctl_spin.setValue(_clamp_int(ppt_values[3], 60, 110))
            self._initial_ppt = (
                int(self.stapm_spin.value()),
                int(self.fast_spin.value()),
                int(self.slow_spin.value()),
                int(self.tctl_spin.value()),
            )

            max_mhz = _clamp_int(_as_int(profile.get("cpu_max_mhz"), 0), 0, 6000)
            self.max_freq_spin.setValue(max_mhz)
            self.boost_check.setChecked(bool(_as_int(profile.get("cpu_boost"), 0)))

            epp = profile.get("cpu_epp")
            if isinstance(epp, str) and epp:
                index = self.epp_combo.findText(epp)
                if index < 0:
                    self.epp_combo.addItem(epp)
                    index = self.epp_combo.findText(epp)
                self.epp_combo.setCurrentIndex(index)

            cores = _as_int(profile.get("cpu_online_cores"), 0)
            index = self.cores_combo.findData(cores)
            if index < 0:
                self.cores_combo.addItem(f"{cores} 核", cores)
                index = self.cores_combo.findData(cores)
            self.cores_combo.setCurrentIndex(index)

            raw_co = profile.get("cpu_co")
            if isinstance(raw_co, list) and raw_co:
                co = _clamp_int(round(sum(int(x) for x in raw_co) / len(raw_co)), -30, 0)
            elif isinstance(raw_co, dict) and raw_co:
                vals = [int(v) for v in raw_co.values()]
                co = _clamp_int(round(sum(vals) / len(vals)), -30, 0)
            else:
                co = _clamp_int(_as_int(raw_co, 0), -30, 0)
            self.co_spin.setValue(co)
            self.co_slider.setValue(co)

            shaper = profile.get("cpu_curve_shaper")
            shaper_values: dict[str, int] = {}
            for key in SHAPER_KEYS:
                if isinstance(shaper, dict):
                    raw = shaper.get(key, 0)
                elif isinstance(shaper, (int, float)) and not isinstance(shaper, bool):
                    raw = shaper
                else:
                    raw = 0
                value = _clamp_int(_as_int(raw, 0), -30, 0)
                shaper_values[key] = value
                self._shaper_spins[key].setValue(value)
            self._accepted_co = co
            self._accepted_shaper = dict(shaper_values)
            self._unsafe_ack = False
            self._shaper_pending = False
        finally:
            self._loading = False

        self.ppt_note.setText(
            ""
            if self._ppt_present
            else "未设置 cpu_ppt（保持上次）；修改任一 PPT 数值并保存后才会写入。"
        )
        self._update_safety_banner()
        self._update_metrics()
        self._update_action_state()
        self._request_smu_co()

    # ---------------------------------------------------------- D-Bus 状态 ----
    def _on_status(self, status: dict) -> None:
        if not isinstance(status, dict):
            return
        self._status = status
        profile = status.get("profile")
        if isinstance(profile, str) and profile:
            if profile != self._active_profile or not self._active_profile_dict:
                self._load_profile(profile)
        self._update_metrics()

    def _on_profile_changed(self, data: dict) -> None:
        if not isinstance(data, dict) or data.get("ok") is False:
            return
        profile = data.get("profile")
        if isinstance(profile, str) and profile and profile != self._active_profile:
            self._load_profile(profile)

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
                    f"守护进程未连接：Curve Shaper 无法下发，保存后也无法 Reload / Reapply（{detail}）。"
                )
            else:
                self.offline_text.setText(
                    "守护进程未连接：Curve Shaper 无法下发，保存后也无法 Reload / Reapply；"
                    "仍可浏览当前档位配置。"
                )
            self.offline_banner.show()
        self._update_action_state()
        if online:
            self._request_smu_co()
            if self._shaper_pending:
                self._send_shaper_now(auto=True)

    def _update_action_state(self) -> None:
        can_act = self._online is True
        self.save_btn.setEnabled(can_act and not self._saving)
        self.apply_shaper_btn.setEnabled(can_act)

    # ---------------------------------------------------------- 指标卡 ----
    def _ppt_values(self) -> tuple[int, int, int, int]:
        return (
            int(self.stapm_spin.value()),
            int(self.fast_spin.value()),
            int(self.slow_spin.value()),
            int(self.tctl_spin.value()),
        )

    def _shaper_values(self) -> dict[str, int]:
        return {key: int(spin.value()) for key, spin in self._shaper_spins.items()}

    def _effective_negative(self) -> int:
        shaper = self._shaper_values()
        return int(self.co_spin.value()) + min(shaper.values(), default=0)

    def _update_metrics(self) -> None:
        ppt = self._ppt_values()
        ppt_card = self._metrics["ppt"]
        modified_ppt = tuple(ppt) != self._initial_ppt
        if self._ppt_present or modified_ppt:
            ppt_card.set_value(f"{ppt[0]} / {ppt[2]} / {ppt[1]}")
            ppt_card.set_subtitle(
                "STAPM / Slow / Fast"
                if self._ppt_present
                else "STAPM / Slow / Fast · 修改后写入"
            )
        else:
            ppt_card.set_value("—")
            ppt_card.set_subtitle("未设置（保持上次）")
        self._metrics["tctl_wall"].set_value(str(ppt[3]))
        self._metrics["tctl_wall"].set_subtitle(
            "当前档位配置" if (self._ppt_present or modified_ppt) else "未设置"
        )

        max_value = int(self.max_freq_spin.value())
        self._metrics["max_freq"].set_value("不限" if max_value == 0 else str(max_value))
        cpu_status = self._status.get("cpu") if isinstance(self._status.get("cpu"), dict) else {}
        scaling_max = _as_int(cpu_status.get("scaling_max_mhz"), 0)
        cur_mhz = _as_int(cpu_status.get("cur_mhz"), 0)
        live_parts: list[str] = []
        if scaling_max:
            live_parts.append(f"实际上限 {scaling_max} MHz")
        if cur_mhz:
            live_parts.append(f"当前 {cur_mhz} MHz")
        self._metrics["max_freq"].set_subtitle(" · ".join(live_parts))

        cores = int(self.cores_combo.currentData() or 0)
        self._metrics["cores"].set_value("全部" if cores == 0 else f"{cores} 核")
        self._metrics["cores"].set_subtitle("全部 16c/32t" if cores == 0 else f"下线至 {cores} 核")

        boost_on = self.boost_check.isChecked()
        boost_live = cpu_status.get("boost")
        boost_sub = ""
        if isinstance(boost_live, int) and not isinstance(boost_live, bool):
            boost_sub = f"实际 {'开' if boost_live else '关'}"
        self._metrics["boost"].set_value("开" if boost_on else "关")
        self._metrics["boost"].set_subtitle(boost_sub)

        epp_value = self.epp_combo.currentText() or "—"
        epp_live = cpu_status.get("epp")
        epp_sub = ""
        if isinstance(epp_live, list) and epp_live:
            epp_sub = "实际 " + ", ".join(str(item) for item in epp_live[:3])
        self._metrics["epp"].set_value(epp_value)
        self._metrics["epp"].set_subtitle(epp_sub)

        effective = self._effective_negative()
        tone = "warn" if effective < UNSAFE_THRESHOLD else "normal"
        self._metrics["co"].set_value(str(int(self.co_spin.value())), tone)
        self._metrics["co"].set_subtitle(self._smu_co_text)

        shaper = self._shaper_values()
        self._metrics["shaper"].set_subtitle("min / low / med / high / max")
        self._metrics["shaper"].set_value(
            "/".join(str(shaper[key]) for key in SHAPER_KEYS), tone
        )

    def _request_smu_co(self) -> None:
        if self._online is not True:
            self._smu_co_text = "SMU 实测：未连接"
            self._update_metrics()
            return
        self.bridge.call_async(
            "GetSmuCo",
            callback=self._on_smu_co,
            err_callback=self._on_smu_co_failed,
        )

    def _on_smu_co(self, result: Any) -> None:
        values: list[int] = []
        if isinstance(result, dict):
            raw = result.get("core_co")
            if isinstance(raw, list):
                for item in raw:
                    if isinstance(item, int) and not isinstance(item, bool):
                        values.append(item)
        if values:
            if len(set(values)) == 1:
                self._smu_co_text = f"SMU 实测：{values[0]} ×{len(values)} 核"
            else:
                self._smu_co_text = (
                    f"SMU 实测：{min(values)}…{max(values)}（{len(values)} 核）"
                )
        else:
            self._smu_co_text = "SMU 实测：不可用"
        self._update_metrics()

    def _on_smu_co_failed(self, message: str) -> None:
        self._smu_co_text = "SMU 实测：不可用"
        self._update_metrics()

    # ---------------------------------------------------------- 负压安全 ----
    def _revert_negative_inputs(self) -> None:
        self._loading = True
        try:
            self.co_spin.setValue(self._accepted_co)
            self.co_slider.setValue(self._accepted_co)
            for key, spin in self._shaper_spins.items():
                spin.setValue(self._accepted_shaper.get(key, 0))
        finally:
            self._loading = False

    def _confirm_unsafe_edit(self, effective: int) -> bool:
        box = QMessageBox(self)
        box.setWindowTitle("激进负压安全警示")
        box.setIcon(QMessageBox.Icon.Warning)
        box.setText(
            f"等效负压 {effective} 低于安全阈值 {UNSAFE_THRESHOLD}。"
            "继续可能造成轻载 C6 唤醒瞬态掉压、进程崩溃或直接重启。"
        )
        box.setInformativeText(
            "本机实测：CO -20 叠加 Curve Shaper -5/-10 曾触发 Core 13 segfault "
            "与 BTRFS zstd 解压报错。\n建议保持 CO + Curve Shaper 等效负压不低于 -15。"
        )
        box.setStandardButtons(
            QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel
        )
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        ok_button = box.button(QMessageBox.StandardButton.Ok)
        cancel_button = box.button(QMessageBox.StandardButton.Cancel)
        if ok_button is not None:
            ok_button.setText("仍然应用")
        if cancel_button is not None:
            cancel_button.setText("撤销修改")
        return box.exec() == QMessageBox.StandardButton.Ok

    def _update_safety_banner(self) -> None:
        effective = self._effective_negative()
        if effective < UNSAFE_THRESHOLD:
            shaper = self._shaper_values()
            worst_key = min(SHAPER_KEYS, key=lambda key: shaper[key])
            co = int(self.co_spin.value())
            self.safety_warning.setText(
                f"⚠ 等效负压 {effective} 低于安全阈值 {UNSAFE_THRESHOLD}"
                f"（CO {co} + Curve Shaper {shaper[worst_key]}）。\n"
                "本机实测 CO -20 叠加 Curve Shaper -5/-10 曾触发 Core 13 segfault 与 "
                "BTRFS zstd 解压报错；轻载 C6 唤醒瞬态掉压可能直接重启。"
            )
            self.safety_warning.show()
        else:
            self.safety_warning.hide()

    def _accept_negative_or_revert(self) -> bool:
        """检查当前负压是否安全；不安全时弹窗确认，取消则回滚。"""
        effective = self._effective_negative()
        if effective < UNSAFE_THRESHOLD and not self._unsafe_ack:
            if not self._confirm_unsafe_edit(effective):
                self._revert_negative_inputs()
                self._update_safety_banner()
                self._update_metrics()
                return False
            self._unsafe_ack = True
        elif effective >= UNSAFE_THRESHOLD:
            self._unsafe_ack = False
        self._accepted_co = int(self.co_spin.value())
        self._accepted_shaper = self._shaper_values()
        self._update_safety_banner()
        self._update_metrics()
        return True

    # ---------------------------------------------------------- 编辑事件 ----
    def _on_form_edited(self, *_args: Any) -> None:
        if self._loading:
            return
        self._update_metrics()

    def _on_co_spin_changed(self, value: int) -> None:
        if self._loading:
            return
        self.co_slider.blockSignals(True)
        self.co_slider.setValue(int(value))
        self.co_slider.blockSignals(False)
        if self._accept_negative_or_revert():
            self._set_inline_status("CO 改动已记录；点击「保存并应用」后生效。", "muted")

    def _on_co_slider_changed(self, value: int) -> None:
        if self._loading:
            return
        self.co_spin.blockSignals(True)
        self.co_spin.setValue(int(value))
        self.co_spin.blockSignals(False)
        if self._accept_negative_or_revert():
            self._set_inline_status("CO 改动已记录；点击「保存并应用」后生效。", "muted")

    def _on_shaper_edited(self, *_args: Any) -> None:
        if self._loading:
            return
        if not self._accept_negative_or_revert():
            self._shaper_pending = False
            return
        current = self._shaper_values()
        if current != self._accepted_shaper:
            return
        self._shaper_pending = True
        if self._online is True:
            self._shaper_timer.start()
        else:
            self._set_inline_status(
                "守护进程未连接：Curve Shaper 修改尚未下发，重连后自动同步。", "warn"
            )

    def _on_shaper_debounce(self) -> None:
        self._send_shaper_now(auto=True)

    def _on_apply_shaper_clicked(self) -> None:
        self._send_shaper_now(auto=False)

    def _send_shaper_now(self, *, auto: bool) -> None:
        if self._loading:
            return
        effective = self._effective_negative()
        if effective < UNSAFE_THRESHOLD and not self._unsafe_ack:
            if auto:
                return
            if not self._confirm_unsafe_edit(effective):
                return
            self._unsafe_ack = True
            self._update_safety_banner()
            self._accepted_co = int(self.co_spin.value())
            self._accepted_shaper = self._shaper_values()
        if self._online is not True:
            self._shaper_pending = True
            self._set_inline_status("守护进程未连接，Curve Shaper 未下发。", "warn")
            if not auto:
                self.message.emit("守护进程未连接，Curve Shaper 未下发")
            return
        spec = json.dumps(self._shaper_values(), ensure_ascii=False)
        self._shaper_pending = False
        self._set_shaper_status("正在下发 Curve Shaper…", "muted")
        self.bridge.call_async(
            "SetCurveShaper",
            spec,
            callback=self._on_shaper_sent,
            err_callback=self._on_shaper_failed,
        )

    def _on_shaper_sent(self, result: Any) -> None:
        if isinstance(result, dict) and result.get("ok") is False:
            detail = result.get("detail") or result.get("error") or "未知错误"
            self._set_shaper_status(f"Curve Shaper 下发失败：{detail}", "danger")
            self.message.emit(f"Curve Shaper 下发失败：{detail}")
            return
        detail = result.get("detail") if isinstance(result, dict) else ""
        text = f"Curve Shaper 已下发{('：' + str(detail)) if detail else ''}"
        self._set_shaper_status(text[:160], "ok")

    def _on_shaper_failed(self, message: str) -> None:
        self._set_shaper_status(f"Curve Shaper 下发失败：{message}", "danger")
        self.message.emit(f"Curve Shaper 下发失败：{message}")

    def _set_shaper_status(self, text: str, tone: str = "muted") -> None:
        self.shaper_status.setText(text)
        self.shaper_status.setProperty("tone", tone)
        style = self.shaper_status.style()
        style.unpolish(self.shaper_status)
        style.polish(self.shaper_status)
        self.shaper_status.update()

    def _set_inline_status(self, text: str, tone: str = "muted") -> None:
        self.status_label.setText(text)
        self.status_label.setProperty("tone", tone)
        style = self.status_label.style()
        style.unpolish(self.status_label)
        style.polish(self.status_label)
        self.status_label.update()

    # ---------------------------------------------------------- 保存并应用 ----
    def _build_updates(self) -> dict[str, Any] | None:
        profile = self._active_profile_dict
        if not profile:
            self._set_inline_status("当前档位未定义，无法保存。", "danger")
            return None
        updates: dict[str, Any] = {}
        ppt = self._ppt_values()
        if ppt != self._initial_ppt:
            updates["cpu_ppt"] = {
                "stapm": ppt[0],
                "fast": ppt[1],
                "slow": ppt[2],
                "tctl": ppt[3],
            }
        max_value = int(self.max_freq_spin.value())
        if max_value != _as_int(profile.get("cpu_max_mhz"), 0):
            updates["cpu_max_mhz"] = max_value
        boost = 1 if self.boost_check.isChecked() else 0
        if boost != _as_int(profile.get("cpu_boost"), 0):
            updates["cpu_boost"] = boost
        epp = self.epp_combo.currentText()
        if epp and epp != str(profile.get("cpu_epp") or ""):
            updates["cpu_epp"] = epp
        cores = int(self.cores_combo.currentData() or 0)
        if cores != _as_int(profile.get("cpu_online_cores"), 0):
            updates["cpu_online_cores"] = cores
        co = int(self.co_spin.value())
        raw_co = profile.get("cpu_co")
        if isinstance(raw_co, (list, dict)):
            if co != self._accepted_co:
                updates["cpu_co"] = co
        elif co != _as_int(raw_co, 0):
            updates["cpu_co"] = co
        shaper = self._shaper_values()
        existing = profile.get("cpu_curve_shaper")
        if isinstance(existing, dict):
            initial_shaper = {
                key: _clamp_int(_as_int(existing.get(key, 0), 0), -30, 0)
                for key in SHAPER_KEYS
            }
        elif isinstance(existing, (int, float)) and not isinstance(existing, bool):
            value = _clamp_int(_as_int(existing, 0), -30, 0)
            initial_shaper = {key: value for key in SHAPER_KEYS}
        else:
            initial_shaper = {key: 0 for key in SHAPER_KEYS}
        if shaper != initial_shaper:
            updates["cpu_curve_shaper"] = shaper
        return updates

    def _on_save_clicked(self) -> None:
        if self._saving:
            return
        if self._online is not True:
            self._set_inline_status("守护进程未连接，无法保存并应用。", "warn")
            self.message.emit("守护进程未连接，无法保存并应用")
            return
        if not self._active_profile:
            self._set_inline_status("尚未确定当前档位。", "warn")
            return
        updates = self._build_updates()
        if updates is None:
            return
        if not updates:
            self._set_inline_status("没有需要保存的改动。", "muted")
            self.message.emit("没有需要保存的改动")
            return
        effective = self._effective_negative()
        if effective < UNSAFE_THRESHOLD and not self._unsafe_ack:
            if not self._confirm_unsafe_edit(effective):
                return
            self._unsafe_ack = True
            self._update_safety_banner()
        self._saving = True
        self._update_action_state()
        self._set_inline_status(f"正在保存档位 {self._active_profile} 到 profiles.toml…", "muted")
        self._save_dispatcher.save(self._active_profile, updates)

    def _on_save_finished(self, result: Any) -> None:
        if not isinstance(result, SaveResult):
            result = SaveResult(False, Path("?"), str(result))
        if not result.ok:
            self._saving = False
            self._update_action_state()
            self._set_inline_status(f"保存失败：{result.message}", "danger")
            self.message.emit(f"保存 profiles.toml 失败：{result.message}")
            return
        self._set_inline_status(
            f"已保存（{result.message}），正在 Reload + Reapply…", "muted"
        )
        self.message.emit("profiles.toml 已保存，正在重载并重新应用…")
        self.bridge.call_async(
            "Reload",
            callback=self._on_reload_done,
            err_callback=self._on_reload_error,
        )

    def _on_reload_done(self, result: Any) -> None:
        if isinstance(result, dict) and result.get("ok") is False:
            detail = result.get("error") or _result_detail(result)
            self._finish_save(False, f"Reload 失败：{detail}")
            return
        self.bridge.call_async(
            "Reapply",
            callback=self._on_reapply_done,
            err_callback=self._on_reapply_error,
        )

    def _on_reload_error(self, message: str) -> None:
        self._finish_save(False, f"Reload 失败：{message}")

    def _on_reapply_done(self, result: Any) -> None:
        if isinstance(result, dict) and result.get("ok") is False:
            self._finish_save(False, f"Reapply 失败：{_result_detail(result)}")
            return
        self._finish_save(True, "已保存并重新应用档位配置。")

    def _on_reapply_error(self, message: str) -> None:
        self._finish_save(False, f"Reapply 失败：{message}")

    def _finish_save(self, ok: bool, message: str) -> None:
        self._saving = False
        self._update_action_state()
        self._set_inline_status(message, "ok" if ok else "danger")
        self.message.emit(message)
        if ok:
            self._load_profiles_from_disk()
            if self._active_profile:
                self._load_profile(self._active_profile, force=True)
