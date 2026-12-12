"""System tray integration (SP-07 acceptance: close-to-tray, tray quit)."""

from __future__ import annotations

from PySide6.QtCore import QObject
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QMenu, QStyle, QSystemTrayIcon, QWidget


class TrayController(QObject):
    """Owns the tray icon/menu; a no-op when the desktop has no tray."""

    def __init__(self, window: QWidget, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.window = window
        self.icon: QSystemTrayIcon | None = None
        self.menu: QMenu | None = None

    @property
    def available(self) -> bool:
        return QSystemTrayIcon.isSystemTrayAvailable()

    @property
    def active(self) -> bool:
        return self.icon is not None and self.icon.isVisible()

    def attach(self) -> bool:
        """Create the tray icon; returns False when no tray is available."""
        if not self.available:
            return False
        icon = self.window.style().standardIcon(QStyle.StandardPixmap.SP_ComputerIcon)
        self.icon = QSystemTrayIcon(icon, self.window)
        self.icon.setToolTip("subagent-mcp control plane")
        self.menu = QMenu(self.window)
        show_action = QAction("Show window", self.menu)
        show_action.triggered.connect(self.show_window)
        self.menu.addAction(show_action)
        self.menu.addSeparator()
        start_action = QAction("Start listener", self.menu)
        start_action.triggered.connect(self._start_listener)
        stop_action = QAction("Stop listener", self.menu)
        stop_action.triggered.connect(self._stop_listener)
        self.menu.addAction(start_action)
        self.menu.addAction(stop_action)
        self.menu.addSeparator()
        quit_action = QAction("Quit", self.menu)
        quit_action.triggered.connect(self._quit)
        self.menu.addAction(quit_action)
        self.icon.setContextMenu(self.menu)
        self.icon.activated.connect(self._activated)
        self.icon.show()
        return True

    def detach(self) -> None:
        if self.icon is not None:
            self.icon.hide()
            self.icon.deleteLater()
            self.icon = None

    def notify(self, title: str, message: str, *, msecs: int = 4000) -> None:
        if self.icon is not None:
            self.icon.showMessage(title, message, QSystemTrayIcon.MessageIcon.Information, msecs)

    # -- actions ----------------------------------------------------------------

    def show_window(self) -> None:
        self.window.showNormal()
        self.window.raise_()
        self.window.activateWindow()

    def _activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.show_window()

    def _start_listener(self) -> None:
        tab = getattr(self.window, "server_tab", None)
        if tab is not None:
            tab.start_listener()

    def _stop_listener(self) -> None:
        tab = getattr(self.window, "server_tab", None)
        if tab is not None:
            tab.stop_listener()

    def _quit(self) -> None:
        quit_app = getattr(self.window, "quit_app", None)
        if callable(quit_app):
            quit_app()


__all__ = ["TrayController"]
