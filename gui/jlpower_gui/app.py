"""jlpower-gui 应用入口：路径引导、单实例锁、主题初始化与主窗口启动。"""

from __future__ import annotations

import os
import signal
import sys
import tempfile
from pathlib import Path


def _bootstrap_paths() -> None:
    """把仓库的 ``lib/`` 与 ``gui/``（或系统安装路径）加入 ``sys.path``。"""
    here = Path(__file__).resolve()
    gui_dir = here.parent.parent
    root = gui_dir.parent
    for cand in (os.environ.get("JLPOWER_LIB"), str(root / "lib"), "/usr/lib/jlpower"):
        if cand and os.path.isdir(os.path.join(cand, "jlpower")):
            if cand not in sys.path:
                sys.path.insert(0, cand)
            break
    if __package__ in (None, ""):
        cand = os.environ.get("JLPOWER_GUI") or str(gui_dir)
        if os.path.isdir(os.path.join(cand, "jlpower_gui")) and cand not in sys.path:
            sys.path.insert(0, cand)


_bootstrap_paths()

if __package__ in (None, ""):
    # 允许 `python3 gui/jlpower_gui/app.py` 直接运行（相对导入需要包上下文）
    __package__ = "jlpower_gui"

from PySide6.QtCore import (  # noqa: E402
    QLockFile,
    QStandardPaths,
    QTimer,
)
from PySide6.QtGui import QIcon  # noqa: E402
from PySide6.QtNetwork import QLocalServer, QLocalSocket  # noqa: E402
from PySide6.QtWidgets import QApplication, QStyle  # noqa: E402

from .dbus_bridge import DbusBridge  # noqa: E402
from .main_window import MainWindow  # noqa: E402
from .telemetry import TelemetryService  # noqa: E402
from .theme import ThemeManager  # noqa: E402

APP_NAME = "jlpower-gui"
APP_ID = "jlpower-gui"
APP_DISPLAY_NAME = "jlpower 控制面板"
SINGLE_SERVER = "jlpower-gui-single"
LOCK_FILE_NAME = "jlpower-gui.lock"


def _runtime_dir() -> str:
    """返回可写的运行时目录（XDG_RUNTIME_DIR 不可写时回退到临时目录）。"""
    candidates: list[str] = []
    try:
        base = QStandardPaths.writableLocation(
            QStandardPaths.StandardLocation.RuntimeLocation
        )
        if base:
            candidates.append(base)
    except Exception:  # noqa: BLE001
        pass
    candidates.append(tempfile.gettempdir())
    for base in candidates:
        try:
            os.makedirs(base, exist_ok=True)
            probe = tempfile.NamedTemporaryFile(
                dir=base, prefix=".jlpower-gui-probe-", delete=True
            )
            probe.close()
            return base
        except OSError:
            continue
    return tempfile.gettempdir()


def _notify_running_instance(socket_path: str) -> bool:
    sock = QLocalSocket()
    sock.connectToServer(socket_path)
    if not sock.waitForConnected(300):
        return False
    sock.write(b"show\n")
    sock.flush()
    sock.waitForBytesWritten(300)
    sock.disconnectFromServer()
    return True


def _install_signal_handlers(app: QApplication) -> QTimer:
    """让 Ctrl-C / SIGTERM 能优雅退出 Qt 事件循环。"""

    def _quit(*_args: object) -> None:
        app.quit()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _quit)
        except (ValueError, OSError):
            pass
    # Qt 事件循环里需要周期性回到 Python 字节码，Python 信号处理器才会执行
    timer = QTimer()
    timer.setInterval(250)
    timer.timeout.connect(lambda: None)
    timer.start()
    return timer


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv if argv is None else argv)

    app = QApplication.instance()
    if app is None:
        app = QApplication(argv)
    app.setApplicationName(APP_NAME)
    app.setOrganizationName("jlpower")
    app.setApplicationDisplayName(APP_DISPLAY_NAME)
    try:
        app.setDesktopFileName(APP_ID)
    except Exception:  # noqa: BLE001
        pass
    # Fusion 保证 QSS 在 KDE 与其它桌面下渲染一致
    try:
        app.setStyle("Fusion")
    except Exception:  # noqa: BLE001
        pass

    # ---------------------------------------------------- 单实例锁 ----
    runtime = _runtime_dir()
    socket_path = os.path.join(runtime, SINGLE_SERVER + ".sock")
    lock_path = os.path.join(runtime, LOCK_FILE_NAME)
    lock: QLockFile | None = QLockFile(lock_path)
    lock.setStaleLockTime(30_000)
    if not lock.tryLock(100):
        if lock.error() == QLockFile.LockError.LockFailedError:
            if _notify_running_instance(socket_path):
                print("jlpower-gui 已在运行，已唤醒现有窗口。", file=sys.stderr)
            else:
                print("jlpower-gui 已在运行。", file=sys.stderr)
            return 0
        # 锁文件无法创建（只读目录等）时不阻止启动
        print(
            f"jlpower-gui: 无法创建单实例锁 {lock_path}（{lock.error()}），跳过单实例保护。",
            file=sys.stderr,
        )
        lock = None

    # ---------------------------------------------------- 初始化 ----
    theme = ThemeManager()
    bridge = DbusBridge()
    telemetry = TelemetryService()
    window = MainWindow(theme, bridge, telemetry)

    icon = QIcon.fromTheme("preferences-system-power-management")
    if icon.isNull():
        icon = window.style().standardIcon(QStyle.StandardPixmap.SP_ComputerIcon)
    app.setWindowIcon(icon)
    window.setWindowIcon(icon)

    # 单实例唤醒服务（第二个实例连接时把已有窗口提到前台）
    server = QLocalServer()
    try:
        server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
    except Exception:  # noqa: BLE001
        pass

    def _raise_window() -> None:
        while server.hasPendingConnections():
            connection = server.nextPendingConnection()
            if connection is not None:
                connection.disconnectFromServer()
        window.showNormal()
        window.raise_()
        window.activateWindow()

    server.newConnection.connect(_raise_window)
    QLocalServer.removeServer(socket_path)  # 清理上次异常退出残留的 socket
    if not server.listen(socket_path):
        print(
            f"jlpower-gui: 单实例监听失败：{server.errorString()}",
            file=sys.stderr,
        )

    app.aboutToQuit.connect(bridge.stop)
    app.aboutToQuit.connect(telemetry.stop)
    signal_timer = _install_signal_handlers(app)  # noqa: F841 - 需保持引用

    window.show()
    bridge.start()
    telemetry.start()
    print(
        f"jlpower-gui 已启动（主题={theme.resolved}，模式={theme.mode}）",
        file=sys.stderr,
    )

    try:
        return int(app.exec())
    finally:
        try:
            server.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            signal_timer.stop()
        except Exception:  # noqa: BLE001
            pass
        if lock is not None:
            try:
                lock.unlock()
            except Exception:  # noqa: BLE001
                pass


if __name__ == "__main__":
    sys.exit(main())
