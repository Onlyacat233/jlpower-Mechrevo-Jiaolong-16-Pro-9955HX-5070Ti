"""仪表盘卡片控件：档位卡片、指标读数卡、状态徽章。"""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

_BADGE_TONES = ("ok", "warn", "danger", "info", "muted")


def _repolish(widget: QWidget) -> None:
    style = widget.style()
    style.unpolish(widget)
    style.polish(widget)
    widget.update()


class ElidedLabel(QLabel):
    """单行省略标签：随宽度自动在末尾加省略号。"""

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._full_text = text or ""
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._update_elided()

    def setFullText(self, text: str) -> None:
        self._full_text = text or ""
        self._update_elided()

    def fullText(self) -> str:
        return self._full_text

    def resizeEvent(self, event: Any) -> None:  # noqa: N802 - Qt 命名
        super().resizeEvent(event)
        self._update_elided()

    def _update_elided(self) -> None:
        if not self._full_text:
            if self.text():
                self.setText("")
            return
        width = self.width() - 2 if self.width() > 4 else 10000
        elided = self.fontMetrics().elidedText(
            self._full_text, Qt.TextElideMode.ElideRight, width
        )
        if self.text() != elided:
            self.setText(elided)


class ProfileCard(QFrame):
    """档位卡片：点击发出 ``clicked(name)``。"""

    clicked = Signal(str)

    def __init__(
        self,
        name: str,
        label: str,
        desc: str = "",
        tags: list[str] | tuple[str, ...] = (),
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.profile_name = str(name)
        self._interactive = True
        self._tags = [str(tag) for tag in tags]

        self.setObjectName("ProfileCard")
        self.setProperty("active", False)
        self.setProperty("inactive", False)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMinimumHeight(98)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 9, 12, 9)
        layout.setSpacing(3)

        top = QHBoxLayout()
        top.setSpacing(6)
        self.name_label = QLabel(self.profile_name, self)
        self.name_label.setObjectName("CardName")
        self.active_tag = QLabel("当前", self)
        self.active_tag.setObjectName("ActiveTag")
        self.active_tag.hide()
        top.addWidget(self.name_label)
        top.addStretch(1)
        top.addWidget(self.active_tag)
        layout.addLayout(top)

        self.title_label = QLabel(str(label or name), self)
        self.title_label.setObjectName("CardTitle")
        layout.addWidget(self.title_label)

        self.desc_label = ElidedLabel(str(desc or ""), self)
        self.desc_label.setObjectName("CardDesc")
        layout.addWidget(self.desc_label)

        self._tag_row = QHBoxLayout()
        self._tag_row.setSpacing(4)
        shown = self._tags[:3]
        if len(self._tags) > 3:
            shown.append(f"+{len(self._tags) - 3}")
        for tag in shown:
            tag_label = QLabel(tag, self)
            tag_label.setObjectName("CardTag")
            tag_label.setAttribute(
                Qt.WidgetAttribute.WA_TransparentForMouseEvents, True
            )
            self._tag_row.addWidget(tag_label)
        self._tag_row.addStretch(1)
        layout.addLayout(self._tag_row)

        for child in (
            self.name_label,
            self.active_tag,
            self.title_label,
            self.desc_label,
        ):
            child.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        tooltip_parts = [str(label or name)]
        if desc:
            tooltip_parts.append(str(desc))
        if self._tags:
            tooltip_parts.append(" · ".join(self._tags))
        self.setToolTip("\n".join(tooltip_parts))

    # ---------------------------------------------------------- 状态 ----
    def set_active(self, active: bool) -> None:
        active = bool(active)
        if bool(self.property("active")) == active:
            self.active_tag.setVisible(active)
            return
        self.setProperty("active", active)
        self.active_tag.setVisible(active)
        _repolish(self)

    def set_interactive(self, enabled: bool) -> None:
        enabled = bool(enabled)
        self._interactive = enabled
        self.setProperty("inactive", not enabled)
        self.setCursor(
            Qt.CursorShape.PointingHandCursor
            if enabled
            else Qt.CursorShape.ArrowCursor
        )
        _repolish(self)

    # ---------------------------------------------------------- 事件 ----
    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if self._interactive and event.button() == Qt.MouseButton.LeftButton:
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if self._interactive and event.button() == Qt.MouseButton.LeftButton:
            event.accept()
            self.clicked.emit(self.profile_name)
            return
        super().mouseReleaseEvent(event)


class MetricCard(QFrame):
    """指标读数卡：标题 + 单位 + 主数值 + 可隐藏副标题。"""

    def __init__(self, title: str, unit: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("MetricCard")
        self.setMinimumHeight(70)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 6, 12, 6)
        layout.setSpacing(1)

        top = QHBoxLayout()
        top.setSpacing(4)
        self.title_label = QLabel(title, self)
        self.title_label.setObjectName("MetricTitle")
        self.unit_label = QLabel(unit, self)
        self.unit_label.setObjectName("MetricUnit")
        self.unit_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        top.addWidget(self.title_label)
        top.addStretch(1)
        top.addWidget(self.unit_label)
        layout.addLayout(top)

        self.value_label = QLabel("—", self)
        self.value_label.setObjectName("MetricValue")
        self.value_label.setProperty("tone", "normal")
        layout.addWidget(self.value_label)

        self.sub_label = QLabel("", self)
        self.sub_label.setObjectName("MetricSub")
        self.sub_label.hide()
        layout.addWidget(self.sub_label)

    def set_unit(self, unit: str) -> None:
        self.unit_label.setText(unit or "")

    def set_value(self, text: str, tone: str = "normal") -> None:
        self.value_label.setText(text)
        if tone not in ("normal", "ok", "warn", "danger"):
            tone = "normal"
        if self.value_label.property("tone") != tone:
            self.value_label.setProperty("tone", tone)
            _repolish(self.value_label)

    def set_subtitle(self, text: str) -> None:
        self.sub_label.setText(text or "")
        self.sub_label.setVisible(bool(text))


class StatusBadge(QLabel):
    """圆角状态徽章：tone ∈ {ok, warn, danger, info, muted}。"""

    def __init__(
        self,
        text: str = "",
        tone: str = "muted",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(text, parent)
        self.setObjectName("StatusBadge")
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._tone = "muted"
        self.set_state(text, tone)

    def set_state(self, text: str, tone: str = "muted") -> None:
        self.setText(text)
        if tone not in _BADGE_TONES:
            tone = "muted"
        if tone != self._tone or self.property("tone") is None:
            self._tone = tone
            self.setProperty("tone", tone)
            _repolish(self)

    def tone(self) -> str:
        return self._tone
