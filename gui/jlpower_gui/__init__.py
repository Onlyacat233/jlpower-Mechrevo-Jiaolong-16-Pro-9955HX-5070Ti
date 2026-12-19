"""jlpower-gui —— 蛟龙 16 Pro 图形化控制面板（PySide6 + PyQtGraph）。

前端以普通用户运行，所有权限操作都通过 D-Bus ``org.jlpower.Control``
交给 ``jlpowerd``；本包不直接调用 ``/proc/acpi/call`` 或写硬件节点。
"""

from __future__ import annotations

__all__ = ["__version__"]

__version__ = "0.1.0"
