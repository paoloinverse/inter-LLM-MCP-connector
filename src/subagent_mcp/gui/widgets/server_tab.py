"""Tab 1 - server & transports (SP-07, spec section 8 Tab 1)."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ..client import AdminError
from ..snippets import (
    CLIENT_LABELS,
    CLIENTS,
    MODE_LABELS,
    MODE_PROXY,
    MODES,
    build_snippet,
    default_daemon_url,
    render_snippet,
)
from ..workers import ApiService
from .common import HintLabel, StatusPill, add_form_row


class ServerTab(QWidget):
    """Listener control (NIC/port/token) plus the STDIO helper snippet."""

    status_message = Signal(str)
    error = Signal(str)

    def __init__(self, api: ApiService, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.api = api
        self._listener: dict[str, Any] = {"running": False}
        self._profiles: list[dict[str, Any]] = []
        self._active_profile: str | None = None
        self._build_ui()

    # -- construction ----------------------------------------------------------

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)

        listener_box = QGroupBox("Streamable HTTP listener")
        form = QFormLayout(listener_box)

        interface_row = QHBoxLayout()
        self.interface_combo = QComboBox()
        self.interface_combo.setMinimumWidth(320)
        self.refresh_interfaces_button = QPushButton("Refresh")
        self.refresh_interfaces_button.setToolTip("Re-enumerate the host's network interfaces.")
        self.refresh_interfaces_button.clicked.connect(self.refresh_interfaces)
        interface_row.addWidget(self.interface_combo, 1)
        interface_row.addWidget(self.refresh_interfaces_button)
        form.addRow("Network interface", interface_row)

        self.port_spin = QSpinBox()
        self.port_spin.setRange(0, 65535)
        self.port_spin.setValue(8765)
        self.port_spin.setSpecialValueText("auto (ephemeral)")
        add_form_row(
            form,
            "Port",
            self.port_spin,
            "0 asks the OS for a free port; otherwise the listener binds this port.",
        )

        token_row = QHBoxLayout()
        self.token_edit = QLineEdit()
        self.token_edit.setPlaceholderText("bearer token (required for non-loopback binds)")
        self.regenerate_button = QPushButton("Regenerate")
        self.regenerate_button.setToolTip(
            "Ask the daemon for a fresh 32-byte token; applies immediately when running."
        )
        self.regenerate_button.clicked.connect(self.regenerate_token)
        token_row.addWidget(self.token_edit, 1)
        token_row.addWidget(self.regenerate_button)
        form.addRow("Auth token", token_row)

        buttons = QHBoxLayout()
        self.start_button = QPushButton("Start")
        self.stop_button = QPushButton("Stop")
        self.restart_button = QPushButton("Restart")
        self.start_button.clicked.connect(self.start_listener)
        self.stop_button.clicked.connect(self.stop_listener)
        self.restart_button.clicked.connect(self.restart_listener)
        buttons.addWidget(self.start_button)
        buttons.addWidget(self.stop_button)
        buttons.addWidget(self.restart_button)
        buttons.addStretch(1)
        form.addRow("", buttons)

        status_row = QHBoxLayout()
        self.status_pill = StatusPill("stopped")
        self.url_label = QLabel("—")
        self.url_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        status_row.addWidget(self.status_pill)
        status_row.addWidget(self.url_label, 1)
        form.addRow("Status", status_row)
        self.listener_hint = HintLabel(
            "Listener settings live in the daemon's memory: after a daemon restart, "
            "press Start again to re-apply these fields."
        )
        form.addRow("", self.listener_hint)
        layout.addWidget(listener_box)

        stdio_box = QGroupBox("STDIO helper (MCP client configuration)")
        stdio_form = QFormLayout(stdio_box)
        self.stdio_profile_combo = QComboBox()
        stdio_form.addRow("Profile", self.stdio_profile_combo)
        self.mode_combo = QComboBox()
        for mode in MODES:
            self.mode_combo.addItem(MODE_LABELS[mode], mode)
        self.mode_combo.setCurrentIndex(list(MODES).index(MODE_PROXY))
        stdio_form.addRow("Mode", self.mode_combo)
        self.client_combo = QComboBox()
        for client in CLIENTS:
            self.client_combo.addItem(CLIENT_LABELS[client], client)
        stdio_form.addRow("Client format", self.client_combo)

        self.snippet_edit = QPlainTextEdit()
        self.snippet_edit.setReadOnly(True)
        self.snippet_edit.setMinimumHeight(150)
        self.snippet_edit.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        stdio_form.addRow("Snippet", self.snippet_edit)

        snippet_buttons = QHBoxLayout()
        self.copy_button = QPushButton("Copy snippet")
        self.copy_button.clicked.connect(self.copy_snippet)
        self.copy_hint = QLabel("")
        snippet_buttons.addWidget(self.copy_button)
        snippet_buttons.addWidget(self.copy_hint, 1)
        stdio_form.addRow("", snippet_buttons)
        layout.addWidget(stdio_box)
        layout.addStretch(1)

        self.stdio_profile_combo.currentIndexChanged.connect(self._update_snippet)
        self.mode_combo.currentIndexChanged.connect(self._update_snippet)
        self.client_combo.currentIndexChanged.connect(self._update_snippet)

    # -- data loading -----------------------------------------------------------

    def refresh(self) -> None:
        """Load interfaces and listener status (call on startup and on demand)."""
        self.refresh_interfaces()
        self.refresh_listener()

    def refresh_interfaces(self) -> None:
        self.api.call(
            lambda client: client.interfaces(),
            on_ok=self._interfaces_loaded,
            on_err=self._failed,
        )

    def _interfaces_loaded(self, interfaces: list[dict[str, Any]]) -> None:
        selected = self.interface_combo.currentData()
        host = self._listener.get("host")
        self.interface_combo.clear()
        for item in interfaces:
            self.interface_combo.addItem(item.get("label") or item["address"], item["address"])
        wanted = selected or host or "127.0.0.1"
        index = self.interface_combo.findData(wanted)
        if index < 0:
            index = self.interface_combo.findData("127.0.0.1")
        if index >= 0:
            self.interface_combo.setCurrentIndex(index)

    def refresh_listener(self) -> None:
        self.api.call(
            lambda client: client.get_listener(), on_ok=self.apply_status, on_err=self._failed
        )

    def apply_status(self, status: dict[str, Any]) -> None:
        """Render a listener status payload (GET /listener or an SSE event)."""
        self._listener = dict(status or {})
        running = bool(status.get("running"))
        if running:
            self.status_pill.set_state("ok", "running")
        else:
            self.status_pill.set_state("idle", "stopped")
        self.url_label.setText(status.get("url") or "—")
        if status.get("host"):
            index = self.interface_combo.findData(status["host"])
            if index >= 0:
                self.interface_combo.setCurrentIndex(index)
        if status.get("port") is not None:
            self.port_spin.setValue(int(status["port"]))
        token = status.get("auth_token")
        if token:
            self.token_edit.setText(token)
        warnings = status.get("warnings") or []
        if warnings:
            self.listener_hint.setText(" ⚠ ".join(str(item) for item in warnings))
        self._update_snippet()

    def set_profiles(self, profiles: list[dict[str, Any]], active: str | None) -> None:
        """Fill the STDIO profile selector (active profile preselected)."""
        self._profiles = list(profiles)
        self._active_profile = active
        current = self.stdio_profile_combo.currentData()
        self.stdio_profile_combo.blockSignals(True)
        self.stdio_profile_combo.clear()
        self.stdio_profile_combo.addItem("— active profile —", None)
        for profile in profiles:
            label = f"{profile.get('name') or profile['id']} ({profile['id']})"
            self.stdio_profile_combo.addItem(label, profile["id"])
        wanted = current if current in {p["id"] for p in profiles} else active
        index = self.stdio_profile_combo.findData(wanted)
        self.stdio_profile_combo.setCurrentIndex(max(0, index))
        self.stdio_profile_combo.blockSignals(False)
        self._update_snippet()

    # -- listener actions ---------------------------------------------------------

    def _settings(self) -> dict[str, Any]:
        token = self.token_edit.text().strip() or None
        return {
            "host": self.interface_combo.currentData() or "127.0.0.1",
            "port": int(self.port_spin.value()),
            "auth_token": token,
        }

    def start_listener(self) -> None:
        settings = self._settings()
        self.api.call(
            lambda client: client.start_listener(settings),
            on_ok=self._started,
            on_err=self._failed,
        )

    def _started(self, status: dict[str, Any]) -> None:
        self.apply_status(status)
        self.status_message.emit(f"Listener started at {status.get('url') or '?'}")

    def stop_listener(self) -> None:
        self.api.call(
            lambda client: client.stop_listener(), on_ok=self._stopped, on_err=self._failed
        )

    def _stopped(self, status: dict[str, Any]) -> None:
        self.apply_status(status)
        self.status_message.emit("Listener stopped")

    def restart_listener(self) -> None:
        self.api.call(
            lambda client: client.restart_listener(),
            on_ok=self._restarted,
            on_err=self._failed,
        )

    def _restarted(self, status: dict[str, Any]) -> None:
        self.apply_status(status)
        self.status_message.emit("Listener restarted")

    def regenerate_token(self) -> None:
        self.api.call(
            lambda client: client.regenerate_token(),
            on_ok=self._token_regenerated,
            on_err=self._failed,
        )

    def _token_regenerated(self, payload: dict[str, Any]) -> None:
        self.token_edit.setText(payload.get("auth_token") or "")
        if payload.get("applied"):
            self.apply_status(payload.get("status") or {})
            self.status_message.emit("New token generated and applied to the live listener")
        else:
            self.status_message.emit("New token generated; it applies on the next Start")

    # -- snippet -------------------------------------------------------------------

    def current_snippet(self) -> dict[str, Any]:
        """The snippet for the current selector state (also used by tests)."""
        mode = self.mode_combo.currentData() or MODE_PROXY
        daemon_url = None
        if mode == MODE_PROXY:
            daemon_url = self._listener.get("url") or default_daemon_url()
        return build_snippet(
            profile_id=self.stdio_profile_combo.currentData(),
            mode=mode,
            daemon_url=daemon_url,
            client=self.client_combo.currentData() or CLIENTS[0],
        )

    def _update_snippet(self, *_: Any) -> None:
        if not hasattr(self, "snippet_edit"):
            return
        self.snippet_edit.setPlainText(render_snippet(self.current_snippet()))
        self.copy_hint.setText("")

    def copy_snippet(self) -> None:
        QApplication.clipboard().setText(self.snippet_edit.toPlainText())
        self.copy_hint.setText("Copied to clipboard")

    # -- errors --------------------------------------------------------------------

    def _failed(self, error: AdminError) -> None:
        self.error.emit(str(error))


__all__ = ["ServerTab"]
