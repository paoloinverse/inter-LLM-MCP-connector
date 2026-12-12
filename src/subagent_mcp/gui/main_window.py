"""The four-tab main window (SP-07, spec section 8).

Owns the tab widgets, the SSE worker and the tray. Tabs never talk to each
other directly: the window relays profile selections and SSE frames.
"""

from __future__ import annotations

import logging
from typing import Any

from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QApplication, QLabel, QMainWindow, QTabWidget, QWidget

from .sse import SSEFrame, SSEStatus
from .widgets.activity_tab import ActivityTab
from .widgets.common import StatusPill
from .widgets.parameters_tab import ParametersTab
from .widgets.profiles_tab import ProfilesTab
from .widgets.server_tab import ServerTab
from .workers import ApiService, SSEWorker

logger = logging.getLogger(__name__)


class MainWindow(QMainWindow):
    """Control plane shell: tabs, status bar, tray and shutdown wiring."""

    def __init__(
        self,
        api: ApiService,
        *,
        admin_url: str,
        sse: SSEWorker | None = None,
        daemon: Any = None,
        tray_enabled: bool = True,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.api = api
        self.admin_url = admin_url
        self.daemon = daemon
        self._quitting = False
        self._tray: Any = None
        self._tray_enabled = tray_enabled
        self.setWindowTitle(f"subagent-mcp control plane — {admin_url}")
        self.resize(1180, 820)

        self.tabs = QTabWidget()
        self.server_tab = ServerTab(api)
        self.profiles_tab = ProfilesTab(api)
        self.parameters_tab = ParametersTab(api)
        self.activity_tab = ActivityTab(api)
        self.tabs.addTab(self.server_tab, "Server & Transports")
        self.tabs.addTab(self.profiles_tab, "Profiles & Providers")
        self.tabs.addTab(self.parameters_tab, "Parameters & Policy")
        self.tabs.addTab(self.activity_tab, "Live Activity")
        self.setCentralWidget(self.tabs)

        self.sse_pill = StatusPill("offline")
        self.daemon_label = QLabel("")
        self.daemon_label.setStyleSheet("color: #6b7280;")
        self.statusBar().addPermanentWidget(self.daemon_label)
        self.statusBar().addPermanentWidget(self.sse_pill)

        self.sse = sse
        if self.sse is not None:
            self.sse.frame.connect(self._on_frame)
            self.sse.status.connect(self._on_sse_status)

        self.profiles_tab.profiles_changed.connect(self._profiles_changed)
        self.profiles_tab.selection_changed.connect(self._profile_selected)
        for tab in (self.server_tab, self.profiles_tab, self.parameters_tab, self.activity_tab):
            tab.status_message.connect(self._status)
            tab.error.connect(self._error)

        self._setup_tray()

    # -- lifecycle ----------------------------------------------------------------

    def start(self) -> None:
        """Initial data load plus the SSE subscription."""
        self.api.start()
        self.server_tab.refresh()
        self.profiles_tab.refresh()
        self.parameters_tab.load_file_io()
        self.activity_tab.refresh()
        if self.sse is not None and not self.sse.isRunning():
            self.sse.start()
        self._status("Connected to " + self.admin_url)

    def _setup_tray(self) -> None:
        if not self._tray_enabled:
            return
        from .tray import TrayController

        tray = TrayController(self)
        if tray.attach():
            self._tray = tray

    def shutdown(self) -> None:
        """Stop workers, the tray and an owned daemon (idempotent)."""
        if self.sse is not None and self.sse.isRunning():
            self.sse.stop()
        if self._tray is not None:
            self._tray.detach()
            self._tray = None
        self.api.shutdown()
        if self.daemon is not None:
            self.daemon.stop()

    def quit_app(self) -> None:
        """Tray "Quit": stop workers, stop an owned daemon, leave the event loop."""
        self._quitting = True
        self.shutdown()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - Qt override
        if self._tray is not None and not self._quitting:
            event.ignore()
            self.hide()
            self._tray.notify(
                "subagent-mcp",
                "The control plane is still running in the tray; the daemon stays up.",
            )
            return
        self.shutdown()
        event.accept()

    # -- relayed state -------------------------------------------------------------

    def _profiles_changed(self, profiles: list[dict[str, Any]], active: str | None) -> None:
        self.server_tab.set_profiles(profiles, active)
        current = self.profiles_tab.current_profile_id
        profile = self.profiles_tab.profile(current)
        if profile is not None:
            self.parameters_tab.set_profile(profile)

    def _profile_selected(self, profile_id: Any) -> None:
        self.parameters_tab.set_profile(self.profiles_tab.profile(profile_id))

    def _on_frame(self, frame: SSEFrame) -> None:
        data = frame.data if isinstance(frame.data, dict) else {}
        if frame.event == "dropped":
            self._status(f"Telemetry fell behind; {data.get('dropped')} event(s) dropped")
            return
        if self.activity_tab.apply_event(frame):
            return
        if frame.event == "listener_changed":
            status = data.get("status") or {}
            self.server_tab.apply_status(status)
            action = data.get("action") or "changed"
            self._status(f"Listener {action}")
        elif frame.event == "profile_changed":
            self.profiles_tab.apply_profile_event(data)
        elif frame.event == "file_io_changed":
            policy = data.get("file_io") or {}
            self.parameters_tab.apply_file_io(policy)

    def _on_sse_status(self, status: SSEStatus) -> None:
        if status.state == "open":
            self.sse_pill.set_state("ok", "live telemetry")
        elif status.state == "connecting":
            self.sse_pill.set_state("busy", "connecting…")
        elif status.state == "retrying":
            attempt = f" (attempt {status.attempt})" if status.attempt else ""
            self.sse_pill.set_state("busy", f"reconnecting{attempt}")
            self.sse_pill.setToolTip(status.detail or "")
        else:
            self.sse_pill.set_state("idle", "offline")

    # -- status bar ---------------------------------------------------------------

    def _status(self, message: str) -> None:
        self.statusBar().showMessage(message, 8000)

    def _error(self, message: str) -> None:
        logger.warning("GUI error: %s", message)
        self.statusBar().showMessage(f"Error: {message}", 12000)


__all__ = ["MainWindow"]
