"""页面 3：NVIDIA 显卡调优。

* 当独显处于 ``D3cold`` / ``D3hot``（或尚未确认 ``D0``）时自动禁用全部写入控件，
  并在页面顶部显示休眠占位条；
* 支持编辑 Dynamic Boost（``dgpu_powerd``）、cTGP Offset（``ctgp_offset``）、
  Core / Mem Offset、Core Max（``dgpu_core_max``）、``dgpu_vf.cap_mhz`` 与
  微星小飞机风格 ``频率 vs 电压`` V/F 曲线编辑器（:class:`VfCurveEditor`）；
* 保存写入 ``profiles.toml``（无权限时 ``pkexec`` 原子写入）并触发
  ``Reload`` + ``Reapply``；
* 当前档位为宿舍档（``dorm`` / ``dorm_game``）时提示不要锁 ``dgpu_mem_max``
  以防退出游戏卡在 P5。
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import sys
from typing import Any, Callable

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSlider,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ..dbus_bridge import DbusBridge
from ..profile_store import (
    REMOVE,
    ProfileSaveDispatcher,
    SaveResult,
    load_profile_defs,
)
from ..telemetry import TelemetryService
from ..theme import ThemeManager
from ..widgets.cards import MetricCard, StatusBadge
from ..widgets.vf_curve_editor import VfCurveEditor

_REPO_LIB = Path(__file__).resolve().parents[3] / "lib"
if _REPO_LIB.is_dir() and str(_REPO_LIB) not in sys.path:
    sys.path.insert(0, str(_REPO_LIB))

from jlpower import nvapi_vf  # noqa: E402
from jlpower.nvapi_vf import VfPoint  # noqa: E402

DEFAULT_PROTECT_BELOW_MV = 650


class _VfDumpSignals(QObject):
    finished = Signal(dict)


class _VfDumpTask(QRunnable):
    def __init__(
        self,
        fn: Callable[[], dict[str, Any]],
        signals: _VfDumpSignals,
    ) -> None:
        super().__init__()
        self._fn = fn
        self._signals = signals

    def run(self) -> None:
        try:
            res = self._fn()
        except Exception as exc:  # noqa: BLE001
            res = {"ok": False, "skipped": False, "detail": str(exc), "points": []}
        try:
            self._signals.finished.emit(res if isinstance(res, dict) else {"ok": False})
        except RuntimeError:
            pass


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


class GpuPage(QWidget):
    """NVIDIA 显卡调优页。"""

    message = Signal(str)

    def __init__(
        self,
        theme: ThemeManager,
        bridge: DbusBridge,
        telemetry: TelemetryService | None = None,
        parent: QWidget | None = None,
        *,
        vf_dumper: Callable[[], dict[str, Any]] | None = None,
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

        self._dgpu_state: str | None = None
        self._dgpu_sleeping: bool | None = None
        self._vf_draft: dict[str, Any] = {}
        self._vf_dumper = vf_dumper or (lambda: nvapi_vf.run_isolated("dump"))
        self._vf_dump_inflight = False
        self._vf_live_synced = False
        self._vf_dump_signals = _VfDumpSignals(self)
        self._vf_dump_signals.finished.connect(self._on_vf_dump_finished)
        self._metrics: dict[str, MetricCard] = {}
        self._edit_widgets: list[QWidget] = []

        self._save_dispatcher = ProfileSaveDispatcher(self)

        self._build_ui()
        self._connect_signals()

        self._load_profiles_from_disk()
        guess = self._guess_current_profile()
        if guess:
            self._load_profile(guess)
        else:
            self.profile_tag.setText("当前档位：—")
        self._update_write_lock()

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

        # 标题行
        header = QHBoxLayout()
        header.setSpacing(8)
        title = QLabel("NVIDIA 显卡调优", content)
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
        offline_layout = QHBoxLayout(self.offline_banner)
        offline_layout.setContentsMargins(12, 6, 12, 6)
        self.offline_text = QLabel(
            "守护进程未连接：保存后无法 Reload / Reapply；仍可浏览当前档位配置。",
            self.offline_banner,
        )
        self.offline_text.setObjectName("OfflineBannerText")
        self.offline_text.setWordWrap(True)
        offline_layout.addWidget(self.offline_text)
        self.offline_banner.hide()
        layout.addWidget(self.offline_banner)

        # D3cold 休眠占位条
        self.d3cold_banner = QFrame(content)
        self.d3cold_banner.setObjectName("D3coldBanner")
        d3cold_layout = QHBoxLayout(self.d3cold_banner)
        d3cold_layout.setContentsMargins(12, 6, 12, 6)
        self.d3cold_text = QLabel(
            "正在确认独显电源状态，写入控件暂锁定…", self.d3cold_banner
        )
        self.d3cold_text.setObjectName("D3coldBannerText")
        self.d3cold_text.setWordWrap(True)
        d3cold_layout.addWidget(self.d3cold_text)
        layout.addWidget(self.d3cold_banner)

        # 宿舍档提示
        self.dorm_hint = QLabel("", content)
        self.dorm_hint.setObjectName("DormHint")
        self.dorm_hint.setWordWrap(True)
        self.dorm_hint.hide()
        layout.addWidget(self.dorm_hint)

        # 指标卡
        metrics_row = QHBoxLayout()
        metrics_row.setSpacing(8)
        metric_specs = (
            ("dgpu", "dGPU 状态", ""),
            ("powerd", "Dynamic Boost", ""),
            ("ctgp", "cTGP Offset", "W"),
            ("vf_cap", "V/F 封顶 cap", "MHz"),
        )
        for key, title_text, unit in metric_specs:
            card = MetricCard(title_text, unit, content)
            self._metrics[key] = card
            metrics_row.addWidget(card, 1)
        layout.addLayout(metrics_row)

        # 参数卡片
        form_card = QFrame(content)
        form_card.setObjectName("PageCard")
        form_layout = QVBoxLayout(form_card)
        form_layout.setContentsMargins(14, 12, 14, 14)
        form_layout.setSpacing(10)

        form_head = QHBoxLayout()
        form_title = QLabel("显卡参数", form_card)
        form_title.setObjectName("SectionTitle")
        self.missing_note = QLabel("", form_card)
        self.missing_note.setObjectName("SectionHint")
        self.missing_note.setWordWrap(True)
        form_head.addWidget(form_title)
        form_head.addStretch(1)
        form_head.addWidget(self.missing_note)
        form_layout.addLayout(form_head)

        self.powerd_check = QCheckBox("开启 Dynamic Boost（nvidia-powerd）", content)
        self.powerd_check.setToolTip(
            "dgpu_powerd：true 启动 nvidia-powerd（Dynamic Boost），false 停止"
        )

        self.ctgp_slider = QSlider(Qt.Orientation.Horizontal, content)
        self.ctgp_slider.setRange(0, 60)
        self.ctgp_slider.setSingleStep(1)
        self.ctgp_slider.setPageStep(5)
        self.ctgp_spin = QSpinBox(content)
        self.ctgp_spin.setRange(0, 60)
        self.ctgp_spin.setSuffix(" W")
        self.ctgp_spin.setFixedWidth(74)
        ctgp_row = QWidget(content)
        ctgp_layout = QHBoxLayout(ctgp_row)
        ctgp_layout.setContentsMargins(0, 0, 0, 0)
        ctgp_layout.setSpacing(6)
        ctgp_layout.addWidget(self.ctgp_slider, 1)
        ctgp_layout.addWidget(self.ctgp_spin)

        self.core_offset_spin = QSpinBox(content)
        self.core_offset_spin.setRange(-400, 400)
        self.core_offset_spin.setSingleStep(5)
        self.core_offset_spin.setSuffix(" MHz")
        self.core_offset_spin.setToolTip(
            "dgpu_core_offset：核心 V/F 偏移（-400 ~ +400 MHz）；使用 dgpu_vf 时会被曲线取代"
        )
        self.mem_offset_spin = QSpinBox(content)
        self.mem_offset_spin.setRange(-500, 2000)
        self.mem_offset_spin.setSingleStep(50)
        self.mem_offset_spin.setSuffix(" MHz")
        self.mem_offset_spin.setToolTip(
            "dgpu_mem_offset：显存偏移（-500 ~ +2000 MHz）；本机甜点约 +1500 MHz"
        )
        self.core_max_spin = QSpinBox(content)
        self.core_max_spin.setRange(0, 5000)
        self.core_max_spin.setSingleStep(50)
        self.core_max_spin.setSuffix(" MHz")
        self.core_max_spin.setSpecialValueText("不限")
        self.core_max_spin.setToolTip(
            "dgpu_core_max：核心频率上限（0=不限）；也作为 dgpu_vf 未写 cap_mhz 时的回退封顶"
        )

        form_grid = QGridLayout()
        form_grid.setHorizontalSpacing(10)
        form_grid.setVerticalSpacing(8)
        form_grid.addWidget(self._field("Dynamic Boost", self.powerd_check), 0, 0)
        form_grid.addWidget(self._field("cTGP Offset（0 ~ 60 W）", ctgp_row), 0, 1)
        form_grid.addWidget(self._field("Core Offset（-400 ~ +400 MHz）", self.core_offset_spin), 0, 2)
        form_grid.addWidget(self._field("Mem Offset（-500 ~ +2000 MHz）", self.mem_offset_spin), 0, 3)
        form_grid.addWidget(self._field("Core Max（0=不限）", self.core_max_spin), 1, 0)
        for column in range(4):
            form_grid.setColumnStretch(column, 1)
        form_layout.addLayout(form_grid)

        save_row = QHBoxLayout()
        save_row.setSpacing(8)
        self.status_label = QLabel("", form_card)
        self.status_label.setObjectName("InlineStatus")
        self.status_label.setWordWrap(True)
        self.save_btn = QPushButton("保存并应用（Reload + Reapply）", form_card)
        self.save_btn.setObjectName("PrimaryButton")
        self.save_btn.setToolTip(
            "仅把发生改动的字段写入 profiles.toml（无写权限时调用 pkexec 原子写入），"
            "然后依次调用 D-Bus Reload 与 Reapply"
        )
        save_row.addWidget(self.status_label, 1)
        save_row.addWidget(self.save_btn)
        form_layout.addLayout(save_row)
        layout.addWidget(form_card)

        # V/F 曲线卡片
        vf_card = QFrame(content)
        vf_card.setObjectName("PageCard")
        vf_layout = QVBoxLayout(vf_card)
        vf_layout.setContentsMargins(14, 12, 14, 14)
        vf_layout.setSpacing(8)

        vf_head = QHBoxLayout()
        vf_head.setSpacing(8)
        vf_title = QLabel("V/F 曲线编辑器（微星小飞机模式 · dgpu_vf）", vf_card)
        vf_title.setObjectName("SectionTitle")
        self.vf_enable = QCheckBox("启用 dgpu_vf 曲线", vf_card)
        self.vf_enable.setToolTip(
            "勾选后保存会写入 dgpu_vf；取消勾选仅按 Core Offset + Core Max 预览，保存会移除 dgpu_vf"
        )
        cap_label = QLabel("cap_mhz", vf_card)
        cap_label.setObjectName("FieldLabel")
        self.cap_spin = QSpinBox(vf_card)
        self.cap_spin.setRange(0, 5000)
        self.cap_spin.setSingleStep(15)
        self.cap_spin.setSuffix(" MHz")
        self.cap_spin.setSpecialValueText("回退 Core Max")
        self.cap_spin.setFixedWidth(130)
        self.cap_spin.setToolTip(
            "dgpu_vf.cap_mhz：尾部拉平封顶频率（MHz）；0 = 不写 cap_mhz，由 dgpu_core_max 回退"
        )
        vf_head.addWidget(vf_title)
        vf_head.addStretch(1)
        vf_head.addWidget(self.vf_enable)
        vf_head.addWidget(cap_label)
        vf_head.addWidget(self.cap_spin)
        vf_layout.addLayout(vf_head)

        self.editor = VfCurveEditor(
            vf_card,
            theme=self.theme,
        )
        vf_layout.addWidget(self.editor, 1)

        self.knots_label = QLabel("dgpu_vf: —", vf_card)
        self.knots_label.setObjectName("SectionHint")
        self.knots_label.setWordWrap(True)
        vf_layout.addWidget(self.knots_label)
        layout.addWidget(vf_card, 1)

        layout.addStretch(1)

        self._edit_widgets = [
            self.powerd_check,
            self.ctgp_slider,
            self.ctgp_spin,
            self.core_offset_spin,
            self.mem_offset_spin,
            self.core_max_spin,
            self.vf_enable,
        ]
        # 连接编辑事件
        self.powerd_check.toggled.connect(self._on_form_edited)
        self.ctgp_slider.valueChanged.connect(self._on_ctgp_slider_changed)
        self.ctgp_spin.valueChanged.connect(self._on_ctgp_spin_changed)
        self.core_offset_spin.valueChanged.connect(self._on_form_edited)
        self.mem_offset_spin.valueChanged.connect(self._on_form_edited)
        self.core_max_spin.valueChanged.connect(self._on_form_edited)
        self.vf_enable.toggled.connect(self._on_vf_toggle)
        self.cap_spin.valueChanged.connect(self._on_cap_changed)
        self.editor.curveChanged.connect(self._on_vf_curve_changed)
        self.editor.capChanged.connect(self._on_editor_cap_changed)
        self.editor.refreshRequested.connect(self._request_vf_dump)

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
        self.save_btn.clicked.connect(self._on_save_clicked)
        if self.telemetry is not None:
            self.telemetry.sample.connect(self._on_telemetry)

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

            self.powerd_check.setChecked(bool(profile.get("dgpu_powerd", False)))
            ctgp = _clamp_int(_as_int(profile.get("ctgp_offset"), 0), 0, 60)
            self.ctgp_spin.setValue(ctgp)
            self.ctgp_slider.setValue(ctgp)
            self.core_offset_spin.setValue(
                _clamp_int(_as_int(profile.get("dgpu_core_offset"), 0), -400, 400)
            )
            self.mem_offset_spin.setValue(
                _clamp_int(_as_int(profile.get("dgpu_mem_offset"), 0), -500, 2000)
            )
            core_max = _clamp_int(_as_int(profile.get("dgpu_core_max"), 0), 0, 5000)
            self.core_max_spin.setValue(core_max)

            vf = profile.get("dgpu_vf") if isinstance(profile.get("dgpu_vf"), dict) else None
            self.vf_enable.setChecked(bool(vf))
            if vf:
                self._vf_draft = copy.deepcopy(vf)
                if "protect_below_mv" not in self._vf_draft:
                    self._vf_draft["protect_below_mv"] = DEFAULT_PROTECT_BELOW_MV
            else:
                self._vf_draft = self._seed_vf_from_form(
                    core_offset=int(self.core_offset_spin.value())
                )
            cap = _clamp_int(_as_int((vf or {}).get("cap_mhz"), 0), 0, 5000)
            self.cap_spin.setValue(cap)
            self._sync_editor_from_state()
        finally:
            self._loading = False

        missing: list[str] = []
        for key, label in (
            ("dgpu_powerd", "Dynamic Boost"),
            ("ctgp_offset", "cTGP Offset"),
            ("dgpu_core_offset", "Core Offset"),
            ("dgpu_mem_offset", "Mem Offset"),
            ("dgpu_core_max", "Core Max"),
        ):
            if key not in profile:
                missing.append(label)
        if missing:
            self.missing_note.setText(
                "该档位未设置 " + "、".join(missing) + "（保持上次）；修改后才会写入。"
            )
        else:
            self.missing_note.setText("")

        if name in ("dorm", "dorm_game"):
            self.dorm_hint.setText(
                "宿舍档提示：不要锁定 dgpu_mem_max（本页不提供该字段），"
                "否则退出游戏时可能卡在 P5；当前档位保留 profiles.toml 中已有配置。"
            )
            self.dorm_hint.show()
        else:
            self.dorm_hint.hide()

        self._update_vf_summary()
        self._update_vf_enabled_state()
        self._update_metrics()
        self._update_action_state()

    # ---------------------------------------------------------- D-Bus / 遥测 ----
    def _on_status(self, status: dict) -> None:
        if not isinstance(status, dict):
            return
        self._status = status
        profile = status.get("profile")
        if isinstance(profile, str) and profile:
            if profile != self._active_profile or not self._active_profile_dict:
                self._load_profile(profile)
        state = status.get("dgpu_power_state")
        if isinstance(state, str) and state:
            if self.telemetry is None or self._dgpu_state is None:
                self._set_dgpu_state(state, state != "D0")

    def _on_profile_changed(self, data: dict) -> None:
        if not isinstance(data, dict) or data.get("ok") is False:
            return
        profile = data.get("profile")
        if isinstance(profile, str) and profile and profile != self._active_profile:
            self._load_profile(profile)

    def _on_telemetry(self, data: dict) -> None:
        if not isinstance(data, dict):
            return
        dgpu = data.get("dgpu") if isinstance(data.get("dgpu"), dict) else {}
        state = dgpu.get("state")
        sleeping = dgpu.get("sleeping")
        if isinstance(sleeping, bool):
            state_text = state if isinstance(state, str) and state else (
                "D3cold" if sleeping else "D0"
            )
            self._set_dgpu_state(state_text, sleeping)
        elif isinstance(state, str) and state:
            self._set_dgpu_state(state, state != "D0")
        clk = dgpu.get("clock_mhz") if not self._dgpu_sleeping else None
        self.editor.set_live_clock_mhz(
            float(clk) if isinstance(clk, (int, float)) and clk > 0 else None
        )

    def _set_dgpu_state(self, state: str, sleeping: bool) -> None:
        was_sleeping = self._dgpu_sleeping
        if state == self._dgpu_state and bool(sleeping) == self._dgpu_sleeping:
            return
        self._dgpu_state = state
        self._dgpu_sleeping = bool(sleeping)
        if self._dgpu_sleeping:
            self.editor.set_live_clock_mhz(None)
        elif was_sleeping is not False and not self._vf_live_synced:
            self._request_vf_dump()
        self._update_write_lock()
        self._update_metrics()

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
                    f"守护进程未连接：保存后无法 Reload / Reapply（{detail}）；仍可浏览当前档位配置。"
                )
            else:
                self.offline_text.setText(
                    "守护进程未连接：保存后无法 Reload / Reapply；仍可浏览当前档位配置。"
                )
            self.offline_banner.show()
        self._update_action_state()

    # ---------------------------------------------------------- D3cold 锁定 ----
    def _is_locked(self) -> bool:
        """未确认 D0 或处于 D3hot/D3cold 时一律锁定写入。"""
        return self._dgpu_sleeping is not False

    def _update_write_lock(self) -> None:
        locked = self._is_locked()
        state = self._dgpu_state
        if locked:
            if state in ("D3hot", "D3cold"):
                self.d3cold_text.setText(
                    f"独显已深度休眠（{state} · 0 W）：写入控件已锁定；"
                    "独显唤醒到 D0 后自动解锁。"
                )
            else:
                self.d3cold_text.setText("正在确认独显电源状态，写入控件暂锁定…")
            self.d3cold_banner.show()
        else:
            self.d3cold_banner.hide()
        for widget in self._edit_widgets:
            widget.setEnabled(not locked)
        self._update_vf_enabled_state()
        self._update_action_state()
        self._update_metrics()

    def _update_action_state(self) -> None:
        self.save_btn.setEnabled(
            self._online is True and not self._saving and not self._is_locked()
        )

    # ---------------------------------------------------------- 指标 / 预览 ----
    def _seed_vf_from_form(self, *, core_offset: int) -> dict[str, Any]:
        seeded: dict[str, Any] = {"protect_below_mv": DEFAULT_PROTECT_BELOW_MV}
        if core_offset:
            seeded["offset_mhz"] = int(core_offset)
        return seeded

    def _normalized_vf_dict(self, raw: dict[str, Any]) -> dict[str, Any]:
        merged = copy.deepcopy(raw) if isinstance(raw, dict) else {}
        if "protect_below_mv" not in merged:
            merged["protect_below_mv"] = DEFAULT_PROTECT_BELOW_MV
        cap = int(merged.get("cap_mhz") or 0)
        if cap > 0:
            merged["cap_mhz"] = cap
        else:
            merged.pop("cap_mhz", None)
        pdeltas = merged.get("point_deltas")
        if isinstance(pdeltas, dict):
            cleaned_pd: dict[str, int | float] = {}
            for k, v in sorted(pdeltas.items(), key=lambda kv: int(kv[0])):
                cleaned_pd[str(k)] = int(v) if abs(float(v) - round(float(v))) < 1e-6 else round(float(v), 1)
            if cleaned_pd:
                merged["point_deltas"] = cleaned_pd
            else:
                merged.pop("point_deltas", None)
        order = (
            "protect_below_mv",
            "ramp_end_mv",
            "offset_mhz",
            "knots",
            "cap_mhz",
            "point_deltas",
            "step_khz",
        )
        ordered: dict[str, Any] = {}
        for key in order:
            if key in merged:
                ordered[key] = merged[key]
        for key, value in merged.items():
            if key not in ordered:
                ordered[key] = value
        return ordered

    def _sync_editor_from_state(self) -> None:
        core_max = int(self.core_max_spin.value())
        fallback = core_max if core_max > 0 else None
        if self.vf_enable.isChecked():
            cfg = self._normalized_vf_dict(self._vf_draft)
            cap = int(self.cap_spin.value())
            if cap > 0:
                cfg["cap_mhz"] = cap
            else:
                cfg.pop("cap_mhz", None)
            self._vf_draft = cfg
            self.editor.set_config(cfg, fallback_cap_mhz=fallback)
        else:
            preview_cfg = self._seed_vf_from_form(
                core_offset=int(self.core_offset_spin.value())
            )
            self.editor.set_config(preview_cfg, fallback_cap_mhz=fallback)

    def _request_vf_dump(self) -> None:
        if self._vf_dump_inflight or self._dgpu_sleeping is not False:
            return
        self._vf_dump_inflight = True
        self.editor.set_refresh_enabled(False)
        task = _VfDumpTask(self._vf_dumper, self._vf_dump_signals)
        QThreadPool.globalInstance().start(task)

    def _on_vf_dump_finished(self, res: dict[str, Any]) -> None:
        self._vf_dump_inflight = False
        self.editor.set_refresh_enabled(not self._is_locked())
        if not isinstance(res, dict) or not res.get("ok") or res.get("skipped"):
            return
        raw_pts = res.get("points")
        if not isinstance(raw_pts, list) or not raw_pts:
            return
        stock_pts: list[VfPoint] = []
        for item in raw_pts:
            if not isinstance(item, dict):
                continue
            try:
                freq = int(item["freq_khz"]) - int(item.get("delta_khz", 0))
                stock_pts.append(
                    VfPoint(
                        index=int(item["index"]),
                        freq_khz=max(180000, freq),
                        volt_uv=int(item["volt_uv"]),
                        delta_khz=0,
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue
        if stock_pts:
            self._vf_live_synced = True
            self.editor.set_stock_points(stock_pts, source="live")

    def _effective_cap(self) -> int | None:
        cap = int(self.cap_spin.value())
        if cap > 0:
            return cap
        core_max = int(self.core_max_spin.value())
        return core_max if core_max > 0 else None

    def _update_vf_summary(self) -> None:
        if not self.vf_enable.isChecked():
            core_off = int(self.core_offset_spin.value())
            core_max = int(self.core_max_spin.value())
            cap_txt = f"{core_max} MHz" if core_max > 0 else "不限"
            self.knots_label.setText(
                f"dgpu_vf 未启用（预览当前 NVML 全局偏移 {core_off:+d} MHz · 封顶 {cap_txt}）"
            )
            return
        cfg = self._normalized_vf_dict(self._vf_draft)
        parts: list[str] = []
        knots = cfg.get("knots")
        if isinstance(knots, list) and knots:
            parts.append(f"knots={len(knots)} 段（{knots[0][0]}→{knots[-1][0]} mV）")
        elif "offset_mhz" in cfg:
            parts.append(f"基础偏移 {cfg['offset_mhz']:+} MHz")
        pdeltas = cfg.get("point_deltas")
        if isinstance(pdeltas, dict) and pdeltas:
            parts.append(f"逐点精调 {len(pdeltas)} 点")
        cap = cfg.get("cap_mhz")
        if cap:
            parts.append(f"cap={cap} MHz")
        else:
            core_max = int(self.core_max_spin.value())
            parts.append(f"回退 Core Max={core_max} MHz" if core_max > 0 else "无封顶")
        self.knots_label.setText("dgpu_vf：" + " · ".join(parts))

    def _on_vf_curve_changed(self, cfg: dict[str, Any]) -> None:
        if self._loading:
            return
        self._vf_draft = self._normalized_vf_dict(cfg)
        self._update_vf_summary()
        self._update_metrics()

    def _on_editor_cap_changed(self, cap: int) -> None:
        if self._loading:
            return
        self.cap_spin.blockSignals(True)
        self.cap_spin.setValue(_clamp_int(int(cap), 0, 5000))
        self.cap_spin.blockSignals(False)
        self._update_vf_summary()
        self._update_metrics()

    def _update_cap_line(self) -> None:
        core_max = int(self.core_max_spin.value())
        fallback = core_max if core_max > 0 else None
        if self.vf_enable.isChecked():
            cap = int(self.cap_spin.value())
            self.editor.set_cap_split(cap if cap > 0 else None, fallback)
        else:
            self._sync_editor_from_state()

    def _update_vf_enabled_state(self) -> None:
        locked = self._is_locked()
        enabled = self.vf_enable.isChecked()
        self.cap_spin.setEnabled(not locked and enabled)
        self.editor.set_read_only(locked or not enabled)
        self.editor.set_refresh_enabled(not locked and not self._vf_dump_inflight)
        self._update_vf_summary()

    def _update_metrics(self) -> None:
        state = self._dgpu_state
        sleeping = self._dgpu_sleeping
        dgpu_card = self._metrics["dgpu"]
        if sleeping is True:
            dgpu_card.set_value("休眠")
            dgpu_card.set_subtitle(f"{state or 'D3cold'} · 0 W · 写入锁定")
        elif sleeping is False:
            dgpu_card.set_value(state or "D0")
            dgpu_card.set_subtitle("已唤醒 · 可写入")
        else:
            dgpu_card.set_value("—")
            dgpu_card.set_subtitle("检测中")

        self._metrics["powerd"].set_value(
            "开" if self.powerd_check.isChecked() else "关"
        )
        self._metrics["powerd"].set_subtitle("nvidia-powerd")

        self._metrics["ctgp"].set_value(f"+{int(self.ctgp_spin.value())}")
        self._metrics["ctgp"].set_subtitle("0 ~ 60 W")

        if not self.vf_enable.isChecked():
            self._metrics["vf_cap"].set_unit("")
            self._metrics["vf_cap"].set_value("未启用")
            self._metrics["vf_cap"].set_subtitle("dgpu_vf 未写入")
        else:
            effective = self._effective_cap()
            self._metrics["vf_cap"].set_unit("MHz")
            self._metrics["vf_cap"].set_value(
                str(effective) if effective is not None else "—"
            )
            if int(self.cap_spin.value()) > 0:
                sub = "cap_mhz"
            elif effective is not None:
                sub = "回退 Core Max"
            else:
                sub = "无封顶"
            self._metrics["vf_cap"].set_subtitle(sub)

    # ---------------------------------------------------------- 编辑事件 ----
    def _on_form_edited(self, *_args: Any) -> None:
        if self._loading:
            return
        self._update_cap_line()
        self._update_vf_summary()
        self._update_metrics()

    def _on_ctgp_slider_changed(self, value: int) -> None:
        if self._loading:
            return
        self.ctgp_spin.blockSignals(True)
        self.ctgp_spin.setValue(int(value))
        self.ctgp_spin.blockSignals(False)
        self._update_metrics()

    def _on_ctgp_spin_changed(self, value: int) -> None:
        if self._loading:
            return
        self.ctgp_slider.blockSignals(True)
        self.ctgp_slider.setValue(int(value))
        self.ctgp_slider.blockSignals(False)
        self._update_metrics()

    def _on_vf_toggle(self, checked: bool) -> None:
        if self._loading:
            return
        if checked and not self._vf_draft:
            self._vf_draft = self._seed_vf_from_form(
                core_offset=int(self.core_offset_spin.value())
            )
        self._sync_editor_from_state()
        self._update_vf_enabled_state()
        self._update_metrics()

    def _on_cap_changed(self, _value: int) -> None:
        if self._loading:
            return
        cap = int(self.cap_spin.value())
        if cap > 0:
            self._vf_draft["cap_mhz"] = cap
        else:
            self._vf_draft.pop("cap_mhz", None)
        self._update_cap_line()
        self._update_vf_summary()
        self._update_metrics()

    # ---------------------------------------------------------- 保存并应用 ----
    def _build_updates(self) -> dict[str, Any] | None:
        profile = self._active_profile_dict
        if not profile:
            self._set_inline_status("当前档位未定义，无法保存。", "danger")
            return None
        updates: dict[str, Any] = {}

        powerd = bool(self.powerd_check.isChecked())
        if powerd != bool(profile.get("dgpu_powerd", False)) or (
            "dgpu_powerd" not in profile and powerd
        ):
            updates["dgpu_powerd"] = powerd

        ctgp = int(self.ctgp_spin.value())
        if ctgp != _as_int(profile.get("ctgp_offset"), 0):
            updates["ctgp_offset"] = ctgp

        core_offset = int(self.core_offset_spin.value())
        if core_offset != _as_int(profile.get("dgpu_core_offset"), 0):
            updates["dgpu_core_offset"] = core_offset

        mem_offset = int(self.mem_offset_spin.value())
        if mem_offset != _as_int(profile.get("dgpu_mem_offset"), 0):
            updates["dgpu_mem_offset"] = mem_offset

        core_max = int(self.core_max_spin.value())
        if core_max != _as_int(profile.get("dgpu_core_max"), 0):
            updates["dgpu_core_max"] = core_max

        existing_vf = (
            profile.get("dgpu_vf") if isinstance(profile.get("dgpu_vf"), dict) else None
        )
        if self.vf_enable.isChecked():
            ordered = self._normalized_vf_dict(self.editor.vf_config())
            cap = int(self.cap_spin.value())
            if cap > 0:
                ordered["cap_mhz"] = cap
            else:
                ordered.pop("cap_mhz", None)
            ordered = self._normalized_vf_dict(ordered)
            norm_existing = (
                self._normalized_vf_dict(existing_vf) if existing_vf is not None else None
            )
            if ordered != norm_existing:
                updates["dgpu_vf"] = ordered
        elif existing_vf is not None:
            updates["dgpu_vf"] = REMOVE
        return updates

    def _on_save_clicked(self) -> None:
        if self._saving:
            return
        if self._is_locked():
            self._set_inline_status("独显处于休眠 / 状态未知，写入已锁定。", "warn")
            self.message.emit("独显处于休眠状态，写入已锁定")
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
        self._saving = True
        self._update_action_state()
        self._set_inline_status(
            f"正在保存档位 {self._active_profile} 到 profiles.toml…", "muted"
        )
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

    def _set_inline_status(self, text: str, tone: str = "muted") -> None:
        self.status_label.setText(text)
        self.status_label.setProperty("tone", tone)
        style = self.status_label.style()
        style.unpolish(self.status_label)
        style.polish(self.status_label)
        self.status_label.update()
