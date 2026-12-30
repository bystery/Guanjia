"""Frameless single-bar desktop window host for Helm (optional PySide6 WebEngine; falls back to Chrome/Edge --app)."""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import sys
import webbrowser
from pathlib import Path


def has_frameless_host() -> bool:
    """Return True when PySide6 QtWebEngineWidgets is available in the current Python runtime."""
    if os.name != "nt":
        return False
    import importlib.util

    return (
        importlib.util.find_spec("PySide6") is not None
        and importlib.util.find_spec("PySide6.QtWebEngineWidgets") is not None
    )


def _apply_win11_frame(hwnd: int) -> None:
    """Enable native Windows 11 rounded corners and subtle DWM drop shadow on a frameless window."""
    if os.name != "nt" or not hwnd:
        return
    try:
        dwmapi = ctypes.windll.dwmapi
        # DWMWA_WINDOW_CORNER_PREFERENCE = 33, DWMWCP_ROUND = 2
        pref = ctypes.c_int(2)
        dwmapi.DwmSetWindowAttribute(wt.HWND(hwnd), 33, ctypes.byref(pref), ctypes.sizeof(pref))

        class MARGINS(ctypes.Structure):
            _fields_ = [("left", ctypes.c_int), ("right", ctypes.c_int), ("top", ctypes.c_int), ("bottom", ctypes.c_int)]

        margins = MARGINS(1, 1, 1, 1)
        dwmapi.DwmExtendFrameIntoClientArea(wt.HWND(hwnd), ctypes.byref(margins))
    except Exception:
        pass


def run_frameless_window(url: str, *, title: str = "Helm", icon_path: Path | None = None) -> int:
    """Launch a single-bar frameless desktop window hosting `url` (blocks until closed)."""
    from PySide6.QtCore import QEvent, QObject, Qt, QUrl
    from PySide6.QtGui import QColor, QIcon
    from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile
    from PySide6.QtWebEngineWidgets import QWebEngineView
    from PySide6.QtWidgets import QApplication, QMainWindow

    if os.name == "nt":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("guanjia.helm.panel")
        except Exception:
            pass

    app = QApplication(sys.argv[:1])
    app.setApplicationName(title)
    icon = QIcon(str(icon_path)) if icon_path and icon_path.is_file() else QIcon()
    if not icon.isNull():
        app.setWindowIcon(icon)

    sep = "&" if "?" in url else "?"
    frameless_url = f"{url}{sep}frameless=1"

    class _ExternalPopupPage(QWebEnginePage):
        """Redirect target='_blank' links (e.g. OAuth login) to the user's system browser."""

        def acceptNavigationRequest(self, target_url, nav_type, is_main_frame):
            if target_url.scheme() in ("http", "https"):
                webbrowser.open(target_url.toString())
            return False

    class _HelmPage(QWebEnginePage):
        def __init__(self, profile, owner: QMainWindow):
            super().__init__(profile, owner)
            self._owner = owner
            self._popup = _ExternalPopupPage(profile, owner)

        def createWindow(self, _window_type):
            return self._popup

        def acceptNavigationRequest(self, target_url, nav_type, is_main_frame):
            scheme = target_url.scheme()
            if scheme == "helm-win":
                cmd = target_url.host()
                handle = self._owner.windowHandle()
                if cmd == "drag" and handle is not None:
                    handle.startSystemMove()
                elif cmd == "minimize":
                    self._owner.showMinimized()
                elif cmd == "maximize":
                    if self._owner.isMaximized():
                        self._owner.showNormal()
                    else:
                        self._owner.showMaximized()
                elif cmd == "close":
                    self._owner.close()
                return False
            if (
                is_main_frame
                and nav_type == QWebEnginePage.NavigationType.NavigationTypeLinkClicked
                and scheme in ("http", "https")
                and target_url.host() not in ("127.0.0.1", "localhost")
            ):
                webbrowser.open(target_url.toString())
                return False
            return super().acceptNavigationRequest(target_url, nav_type, is_main_frame)

    class _ResizeFilter(QObject):
        """Provide native edge resizing (6px grip) without interfering with page interactions."""

        MARGIN = 6

        def __init__(self, win: QMainWindow):
            super().__init__(win)
            self._win = win

        def _edges_at(self, global_pos) -> Qt.Edge:
            if self._win.isMaximized():
                return Qt.Edge(0)
            local = self._win.mapFromGlobal(global_pos)
            w, h = self._win.width(), self._win.height()
            m = self.MARGIN
            edges = Qt.Edge(0)
            if local.x() <= m:
                edges |= Qt.Edge.LeftEdge
            elif local.x() >= w - m:
                edges |= Qt.Edge.RightEdge
            if local.y() <= m:
                edges |= Qt.Edge.TopEdge
            elif local.y() >= h - m:
                edges |= Qt.Edge.BottomEdge
            return edges

        def eventFilter(self, watched, event):
            if event.type() == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                edges = self._edges_at(event.globalPosition().toPoint())
                if edges and self._win.windowHandle() is not None:
                    if self._win.windowHandle().startSystemResize(edges):
                        return True
            elif event.type() == QEvent.Type.MouseMove and not event.buttons():
                edges = self._edges_at(event.globalPosition().toPoint())
                if edges in (Qt.Edge.LeftEdge | Qt.Edge.TopEdge, Qt.Edge.RightEdge | Qt.Edge.BottomEdge):
                    self._win.setCursor(Qt.CursorShape.SizeFDiagCursor)
                elif edges in (Qt.Edge.RightEdge | Qt.Edge.TopEdge, Qt.Edge.LeftEdge | Qt.Edge.BottomEdge):
                    self._win.setCursor(Qt.CursorShape.SizeBDiagCursor)
                elif edges in (Qt.Edge.LeftEdge, Qt.Edge.RightEdge):
                    self._win.setCursor(Qt.CursorShape.SizeHorCursor)
                elif edges in (Qt.Edge.TopEdge, Qt.Edge.BottomEdge):
                    self._win.setCursor(Qt.CursorShape.SizeVerCursor)
                else:
                    self._win.unsetCursor()
            return False

    class _HelmWindow(QMainWindow):
        def __init__(self):
            super().__init__()
            self.setWindowTitle(title)
            if not icon.isNull():
                self.setWindowIcon(icon)
            self.setWindowFlags(
                Qt.WindowType.Window
                | Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowMinMaxButtonsHint
                | Qt.WindowType.WindowSystemMenuHint
            )
            self.resize(1180, 780)
            self.setMinimumSize(640, 520)

            from .runtime_config import data_dir

            storage_dir = data_dir() / "panel-webview-profile"
            storage_dir.mkdir(parents=True, exist_ok=True)
            profile = QWebEngineProfile("helm-panel", self)
            profile.setPersistentStoragePath(str(storage_dir))
            profile.setHttpCacheType(QWebEngineProfile.HttpCacheType.NoCache)

            self._view = QWebEngineView(self)
            self._page = _HelmPage(profile, self)
            self._page.setBackgroundColor(QColor("#09090b"))
            self._view.setPage(self._page)
            self._view.setUrl(QUrl(frameless_url))
            self.setCentralWidget(self._view)

        def changeEvent(self, event):
            super().changeEvent(event)
            if event.type() == QEvent.Type.WindowStateChange:
                maximized = "true" if self.isMaximized() else "false"
                self._page.runJavaScript(
                    f"document.documentElement.classList.toggle('is-maximized', {maximized});"
                )

    window = _HelmWindow()
    app.installEventFilter(_ResizeFilter(window))
    window.show()
    _apply_win11_frame(int(window.winId()))
    return app.exec()


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        return 2
    url = args[0]
    icon_path = Path(args[1]) if len(args) > 1 and args[1] else None
    return run_frameless_window(url, title="Helm", icon_path=icon_path)


if __name__ == "__main__":
    raise SystemExit(main())
