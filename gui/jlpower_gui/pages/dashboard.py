"""页面 1：总览与实时监控。

上半区读取 ``/etc/jlpower/profiles.toml``（优先）或仓库 ``etc/profiles.toml``，
生成 8 个档位卡片，点击通过 :class:`~jlpower_gui.dbus_bridge.DbusBridge` 调
``SetProfile``；下半区是 3 组 60s 实时图表（功耗 / 温度 / 频率与风扇）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QVBoxLayout,
    QWidget,
)

from ..dbus_bridge import DbusBridge
from ..profile_store import (
    DEFAULT_PROFILE_DEFS,
    PROFILE_ORDER,
    load_profile_defs,
    profile_tags,
)
from ..telemetry import TelemetryService
from ..theme import ThemeManager
from ..widgets.cards import MetricCard, ProfileCard, StatusBadge
from ..widgets.charts import RollingChart, SeriesSpec

POWER_SERIES: list[SeriesSpec] = [
    SeriesSpec("cpu_pkg", "CPU 封装", "W", 1),
    SeriesSpec("cpu_core", "CPU 核心", "W", 1),
    SeriesSpec("soc", "SoC", "W", 1),
    SeriesSpec("dgpu", "独显", "W", 1),
    SeriesSpec("igpu", "核显", "W", 1),
]

TEMP_SERIES: list[SeriesSpec] = [
    SeriesSpec("tctl", "Tctl", "°C", 1),
    SeriesSpec("tccd1", "Tccd1", "°C", 1),
    SeriesSpec("tccd2", "Tccd2", "°C", 1),
    SeriesSpec("dgpu", "dGPU", "°C", 1),
    SeriesSpec("nvme0", "NVMe0", "°C", 1),
    SeriesSpec("nvme1", "NVMe1", "°C", 1),
]

FREQ_SERIES: list[SeriesSpec] = [
    SeriesSpec("cpu_freq", "CPU 主频", "MHz", 0),
    SeriesSpec("dgpu_core", "dGPU 核心", "MHz", 0),
    SeriesSpec("dgpu_mem", "dGPU 显存", "MHz", 0),
    SeriesSpec("fan_cpu", "风扇 CPU", "RPM", 0),
    SeriesSpec("fan_gpu", "风扇 GPU", "RPM", 0),
]

METRIC_SPECS: tuple[tuple[str, str, str], ...] = (
    ("wall", "整机功耗", "W"),
    ("chips", "CPU+GPU", "W"),
    ("pkg", "CPU 封装", "W"),
    ("core", "CPU 核心", "W"),
    ("dgpu", "dGPU", "W"),
    ("tctl", "Tctl", "°C"),
    ("fans", "风扇 CPU / GPU", "RPM"),
)


# ------------------------------------------------------------ 工具 ----
def _num(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if number == number else None
    if isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
        return number if number == number else None
    return None


def _fmt(value: float | None, digits: int = 1) -> str:
    return "—" if value is None else f"{value:.{digits}f}"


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


# ------------------------------------------------------------ 页面 ----
class DashboardPage(QWidget):
    """总览与实时监控页。"""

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
        self._active_profile: str | None = None
        self._cards: dict[str, ProfileCard] = {}
        self._card_labels: dict[str, str] = {}
        self._metrics: dict[str, MetricCard] = {}
        self._profile_source: Path | None = None
        self._profile_error: str | None = None

        self._build_ui()
        self._connect_signals()
        self._load_profile_cards()

    # ---------------------------------------------------------- 构建 ----
    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 12, 18, 14)
        layout.setSpacing(10)

        # 标题行
        header = QHBoxLayout()
        header.setSpacing(8)
        title = QLabel("总览与实时监控", self)
        title.setObjectName("PageTitle")
        self.conn_badge = StatusBadge("连接中…", "muted", self)
        self.hint_label = QLabel("1s 只读遥测 · 60s 窗口", self)
        self.hint_label.setObjectName("SectionHint")
        header.addWidget(title)
        header.addWidget(self.conn_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        header.addStretch(1)
        header.addWidget(self.hint_label)
        layout.addLayout(header)

        # 离线横幅
        self.offline_banner = QFrame(self)
        self.offline_banner.setObjectName("OfflineBanner")
        banner_layout = QHBoxLayout(self.offline_banner)
        banner_layout.setContentsMargins(12, 6, 12, 6)
        self.offline_text = QLabel(
            "守护进程未连接：档位切换暂不可用，实时曲线仍由本地传感器采集。",
            self.offline_banner,
        )
        self.offline_text.setObjectName("OfflineBannerText")
        self.offline_text.setWordWrap(True)
        banner_layout.addWidget(self.offline_text)
        self.offline_banner.hide()
        layout.addWidget(self.offline_banner)

        # 8 档卡片网格
        self._cards_grid = QGridLayout()
        self._cards_grid.setContentsMargins(0, 0, 0, 0)
        self._cards_grid.setHorizontalSpacing(10)
        self._cards_grid.setVerticalSpacing(8)
        for column in range(4):
            self._cards_grid.setColumnStretch(column, 1)
        layout.addLayout(self._cards_grid)

        # 指标读数条
        metrics_row = QHBoxLayout()
        metrics_row.setSpacing(8)
        for key, title_text, unit in METRIC_SPECS:
            card = MetricCard(title_text, unit, self)
            self._metrics[key] = card
            metrics_row.addWidget(card, 1)
        layout.addLayout(metrics_row)

        # 3 组实时图表
        charts_row = QHBoxLayout()
        charts_row.setSpacing(10)
        self.power_chart = RollingChart(
            "功耗", POWER_SERIES, self.theme, y_label="W", parent=self
        )
        self.temp_chart = RollingChart(
            "温度", TEMP_SERIES, self.theme, y_label="°C", parent=self
        )
        self.freq_chart = RollingChart(
            "频率与风扇", FREQ_SERIES, self.theme, y_label="MHz / RPM", parent=self
        )
        for chart in (self.power_chart, self.temp_chart, self.freq_chart):
            charts_row.addWidget(chart, 1)
        layout.addLayout(charts_row, 1)

    def _connect_signals(self) -> None:
        self.bridge.status_updated.connect(self._on_status)
        self.bridge.profile_changed.connect(self._on_profile_changed)
        self.bridge.connection_changed.connect(self._on_connection_changed)
        if self.telemetry is not None:
            self.telemetry.sample.connect(self._on_sample)

    def _load_profile_cards(self) -> None:
        profiles, source, error = load_profile_defs()
        self._profile_source = source
        self._profile_error = error
        for index, (name, profile) in enumerate(profiles):
            label = str(profile.get("label") or DEFAULT_PROFILE_DEFS.get(name, {}).get("label") or name)
            desc = str(profile.get("desc") or "")
            tags = profile_tags(profile)
            card = ProfileCard(name, label, desc, tags, self)
            card.clicked.connect(self._on_profile_clicked)
            self._cards[name] = card
            self._card_labels[name] = label
            self._cards_grid.addWidget(card, index // 4, index % 4)
        if source is not None:
            self.hint_label.setToolTip(f"档位定义：{source}")
        if error:
            self.hint_label.setText("1s 只读遥测 · 60s 窗口 · 内置档位")
            self.hint_label.setToolTip(error)

    # ---------------------------------------------------------- 连接状态 ----
    def _on_connection_changed(self, online: bool, message: str) -> None:
        self._online = bool(online)
        if online:
            self.conn_badge.set_state("已连接 jlpowerd", "ok")
            self.offline_banner.hide()
            for card in self._cards.values():
                card.set_interactive(True)
        else:
            self.conn_badge.set_state("守护进程未连接", "danger")
            detail = (message or "").strip()
            if detail and detail != "守护进程未连接":
                self.offline_text.setText(
                    f"守护进程未连接：档位切换暂不可用（{detail}）；实时曲线仍由本地传感器采集。"
                )
            else:
                self.offline_text.setText(
                    "守护进程未连接：档位切换暂不可用，实时曲线仍由本地传感器采集。"
                )
            self.offline_banner.show()
            for card in self._cards.values():
                card.set_interactive(False)

    # ---------------------------------------------------------- 档位 ----
    def _on_status(self, status: dict) -> None:
        if not isinstance(status, dict):
            return
        profile = status.get("profile")
        if isinstance(profile, str) and profile:
            self._set_active(profile)

    def _on_profile_changed(self, data: dict) -> None:
        if not isinstance(data, dict) or data.get("ok") is False:
            return
        profile = data.get("profile")
        if isinstance(profile, str) and profile:
            self._set_active(profile)

    def _set_active(self, profile_name: str) -> None:
        self._active_profile = profile_name
        for name, card in self._cards.items():
            card.set_active(name == profile_name)

    def _on_profile_clicked(self, name: str) -> None:
        if self._online is False:
            self.message.emit("守护进程未连接，无法切换档位")
            return
        label = self._card_labels.get(name, name)
        self.message.emit(f"正在切换到「{label}」…")

        def done(result: Any) -> None:
            if isinstance(result, dict) and result.get("ok") is False:
                self.message.emit(f"切换档位失败：{_result_detail(result)}")
                return
            profile = result.get("profile") if isinstance(result, dict) else None
            self._set_active(profile if isinstance(profile, str) and profile else name)
            self.message.emit(f"已切换到「{label}」")

        def failed(error: str) -> None:
            self.message.emit(f"切换档位失败：{error}")

        self.bridge.set_profile(name, callback=done, err_callback=failed)

    # ---------------------------------------------------------- 遥测 ----
    def _on_sample(self, data: dict) -> None:
        if not isinstance(data, dict):
            return
        cpu = data.get("cpu") if isinstance(data.get("cpu"), dict) else {}
        temps = data.get("temps") if isinstance(data.get("temps"), dict) else {}
        dgpu = data.get("dgpu") if isinstance(data.get("dgpu"), dict) else {}
        igpu = data.get("igpu") if isinstance(data.get("igpu"), dict) else {}
        fans = data.get("fans") if isinstance(data.get("fans"), dict) else {}
        nvme = data.get("nvme") if isinstance(data.get("nvme"), list) else []
        nvme0 = nvme[0].get("temp_c") if len(nvme) > 0 and isinstance(nvme[0], dict) else None
        nvme1 = nvme[1].get("temp_c") if len(nvme) > 1 and isinstance(nvme[1], dict) else None
        dgpu_sleeping = dgpu.get("sleeping") is True

        self.power_chart.append(
            {
                "cpu_pkg": cpu.get("pkg_w"),
                "cpu_core": cpu.get("core_w"),
                "soc": cpu.get("soc_w"),
                "dgpu": None if dgpu_sleeping else dgpu.get("power_w"),
                "igpu": igpu.get("power_w"),
            }
        )
        self.temp_chart.append(
            {
                "tctl": temps.get("tctl"),
                "tccd1": temps.get("tccd1"),
                "tccd2": temps.get("tccd2"),
                "dgpu": None if dgpu_sleeping else dgpu.get("temp_c"),
                "nvme0": nvme0,
                "nvme1": nvme1,
            }
        )
        self.freq_chart.append(
            {
                "cpu_freq": cpu.get("freq_mhz"),
                "dgpu_core": None if dgpu_sleeping else dgpu.get("clock_mhz"),
                "dgpu_mem": None if dgpu_sleeping else dgpu.get("mem_mhz"),
                "fan_cpu": fans.get("cpu_rpm"),
                "fan_gpu": fans.get("gpu_rpm"),
            }
        )

        # 指标卡
        wall_w = _num(data.get("wall_w"))
        ecp = data.get("ec_power") if isinstance(data.get("ec_power"), dict) else {}
        dc_in = _num(ecp.get("dc_in_w"))
        sys_w = _num(ecp.get("sys_w"))
        if dc_in is not None:
            rated_w = _num(ecp.get("adapter_w")) or 280.0
            pct = round(dc_in / rated_w * 100)
            self._metrics["wall"].set_value(_fmt(dc_in, 1))
            tier_s = f" ({int(round(rated_w))}W档)" if abs(rated_w - 280.0) >= 1.0 else ""
            sys_s = f" · 系统 {int(round(sys_w))}W" if sys_w is not None else ""
            self._metrics["wall"].set_subtitle(f"EC DC-IN {pct}%{tier_s}{sys_s}")
        else:
            self._metrics["wall"].set_value(_fmt(wall_w, 1))
            self._metrics["wall"].set_subtitle("墙插估算" if wall_w is not None else "")

        pkg_w = _num(cpu.get("pkg_w"))
        dgpu_w = 0.0 if dgpu_sleeping else _num(dgpu.get("power_w"))
        if pkg_w is not None and dgpu_w is not None:
            chips_w: float | None = pkg_w + dgpu_w
        elif pkg_w is not None:
            chips_w = pkg_w
        elif dgpu_w is not None:
            chips_w = dgpu_w
        else:
            chips_w = None
        self._metrics["chips"].set_value(_fmt(chips_w, 1))
        if chips_w is not None:
            gpu_sub = "休眠" if dgpu_sleeping else f"{_fmt(dgpu_w, 1)}W"
            self._metrics["chips"].set_subtitle(f"CPU {_fmt(pkg_w, 1)}W + GPU {gpu_sub}")
        else:
            self._metrics["chips"].set_subtitle("")

        self._metrics["pkg"].set_value(_fmt(pkg_w, 1))
        self._metrics["core"].set_value(_fmt(_num(cpu.get("core_w")), 1))
        pmt = data.get("pmtable") if isinstance(data.get("pmtable"), dict) else {}
        pkg_parts: list[str] = []
        soc_w = _num(pmt.get("vddcr_soc_w"))
        misc_w = _num(pmt.get("vdd_misc_w"))
        if soc_w is not None:
            pkg_parts.append(f"SoC {soc_w:.1f}W")
        if misc_w is not None:
            pkg_parts.append(f"Misc {misc_w:.1f}W")
        self._metrics["pkg"].set_subtitle(" · ".join(pkg_parts))

        vc_avg = _num(pmt.get("vcore_avg_v"))
        vc_pk = _num(pmt.get("vcore_peak_v"))
        if vc_avg is not None:
            vc_sub = f"Vcore {vc_avg:.3f}V"
            if vc_pk is not None:
                vc_sub += f" (峰 {vc_pk:.3f}V)"
            self._metrics["core"].set_subtitle(vc_sub)
        else:
            self._metrics["core"].set_subtitle("")

        dgpu_card = self._metrics["dgpu"]
        if dgpu_sleeping:
            state = dgpu.get("state")
            dgpu_card.set_unit("")
            dgpu_card.set_value("休眠")
            dgpu_card.set_subtitle(
                f"{state} · 0 W" if isinstance(state, str) and state else "休眠"
            )
        else:
            dgpu_card.set_unit("W")
            dgpu_card.set_value(_fmt(_num(dgpu.get("power_w")), 1))
            parts: list[str] = []
            temp = _num(dgpu.get("temp_c"))
            clock = _num(dgpu.get("clock_mhz"))
            if temp is not None:
                parts.append(f"{temp:.0f}℃")
            if clock is not None:
                parts.append(f"{clock:.0f}MHz")
            if dgpu.get("cooldown") is True:
                parts.append("冷却退避")
            dgpu_card.set_subtitle(" · ".join(parts))

        tctl = _num(temps.get("tctl"))
        tone = "normal"
        if tctl is not None:
            if tctl >= 95.0:
                tone = "danger"
            elif tctl >= 85.0:
                tone = "warn"
        self._metrics["tctl"].set_value(_fmt(tctl, 1), tone)

        fan_cpu = _num(fans.get("cpu_rpm"))
        fan_gpu = _num(fans.get("gpu_rpm"))
        fan_cpu_text = f"{fan_cpu:.0f}" if fan_cpu is not None else "—"
        fan_gpu_text = f"{fan_gpu:.0f}" if fan_gpu is not None else "—"
        self._metrics["fans"].set_value(f"{fan_cpu_text} / {fan_gpu_text}")
