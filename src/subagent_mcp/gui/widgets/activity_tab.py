"""Tab 4 - live activity & inspector (SP-07, spec section 8 Tab 4).

The table is fed twice: a registry snapshot on connect (``GET /queries``) and
live ``query_*`` SSE frames afterwards. Rows key on ``request_id``, so an
event that arrives before the snapshot response (or twice) never duplicates a
row. Full transcripts are fetched per query on demand (``GET /queries/{id}``)
and cached - the list/SSE payloads stay small (SP-06 ``has_detail``).
"""

from __future__ import annotations

import json
import time
from typing import Any

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ..client import AdminError
from ..format import (
    SETTLED,
    STATUS_COLORS,
    format_elapsed,
    format_saved_file,
    profile_model_label,
    record_elapsed,
    short_request_id,
    usage_cells,
)
from ..sse import SSEFrame
from ..workers import ApiService

COLUMNS = (
    "Request",
    "Transport",
    "Profile · Model",
    "Status",
    "Elapsed",
    "In",
    "Out",
    "Think",
    "",
)

#: Refresh cadence for the elapsed column of running rows.
TICK_MS = 500


class ActivityTab(QWidget):
    """In-flight/completed queries plus the split detail inspector."""

    status_message = Signal(str)
    error = Signal(str)

    def __init__(self, api: ApiService, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.api = api
        self._records: dict[str, dict[str, Any]] = {}
        self._details: dict[str, dict[str, Any]] = {}
        self._detail_pending: set[str] = set()
        self._row_ids: list[str] = []
        self._cancel_buttons: dict[str, QPushButton] = {}
        self._selected: str | None = None
        self._build_ui()
        self._timer = QTimer(self)
        self._timer.setInterval(TICK_MS)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    # -- construction --------------------------------------------------------------

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)

        toolbar = QHBoxLayout()
        self.filter_combo = QComboBox()
        for label, value in (("All", "all"), ("Active", "active"), ("Settled", "settled")):
            self.filter_combo.addItem(label, value)
        self.filter_combo.currentIndexChanged.connect(lambda *_: self.refresh())
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.clicked.connect(self.refresh)
        self.counts_label = QLabel("no queries yet")
        self.counts_label.setStyleSheet("color: #6b7280;")
        toolbar.addWidget(QLabel("Show"))
        toolbar.addWidget(self.filter_combo)
        toolbar.addWidget(self.refresh_button)
        toolbar.addWidget(self.counts_label, 1)
        layout.addLayout(toolbar)

        splitter = QSplitter(Qt.Orientation.Vertical)

        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(list(COLUMNS))
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.itemSelectionChanged.connect(self._selection_changed)
        header = self.table.horizontalHeader()
        header.setStretchLastSection(False)
        for column in range(len(COLUMNS) - 1):
            self.table.setColumnWidth(column, 90 if column else 110)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        splitter.addWidget(self.table)

        inspector_host = QWidget()
        inspector_layout = QVBoxLayout(inspector_host)
        inspector_layout.setContentsMargins(0, 0, 0, 0)
        self.inspector_label = QLabel("Select a query to inspect it")
        self.inspector_label.setStyleSheet("font-weight: 600;")
        inspector_layout.addWidget(self.inspector_label)
        self.inspector_tabs = QTabWidget()
        self.parameters_view = self._viewer()
        self.thinking_view = self._viewer()
        self.response_view = self._viewer()
        self.files_view = self._viewer()
        self.warnings_view = self._viewer()
        self.inspector_tabs.addTab(self.parameters_view, "Parameters")
        self.inspector_tabs.addTab(self.thinking_view, "Thinking")
        self.inspector_tabs.addTab(self.response_view, "Final response")
        self.inspector_tabs.addTab(self.files_view, "Saved files")
        self.inspector_tabs.addTab(self.warnings_view, "Warnings")
        inspector_layout.addWidget(self.inspector_tabs, 1)
        splitter.addWidget(inspector_host)
        splitter.setSizes([320, 300])
        layout.addWidget(splitter, 1)

    @staticmethod
    def _viewer() -> QPlainTextEdit:
        view = QPlainTextEdit()
        view.setReadOnly(True)
        view.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        return view

    # -- snapshot ---------------------------------------------------------------------

    def refresh(self) -> None:
        scope = self.filter_combo.currentData() or "all"
        self.api.call(
            lambda client: client.list_queries(status=scope, limit=200),
            on_ok=self._snapshot_loaded,
            on_err=self._failed,
        )

    def _snapshot_loaded(self, payload: dict[str, Any]) -> None:
        counts = payload.get("counts") or {}
        total = sum(int(value or 0) for value in counts.values())
        active = sum(int(counts.get(key) or 0) for key in ("queued", "running"))
        self.counts_label.setText(f"{total} queries · {active} active")
        for record in reversed(payload.get("queries") or []):
            self.upsert(record)

    # -- live updates --------------------------------------------------------------------

    def apply_event(self, frame: SSEFrame) -> bool:
        """Apply one SSE frame; returns True when it was a query event."""
        if not frame.event.startswith("query_"):
            return False
        data = frame.data if isinstance(frame.data, dict) else {}
        request_id = data.get("request_id")
        if not request_id:
            return False
        record = dict(data)
        if record.get("status") in SETTLED:
            record.setdefault("has_detail", True)
        self.upsert(record)
        return True

    def upsert(self, record: dict[str, Any]) -> None:
        """Insert or update one row (newest first) and refresh the inspector."""
        request_id = str(record.get("request_id") or "")
        if not request_id:
            return
        self._records[request_id] = record
        row = self._row_ids.index(request_id) if request_id in self._row_ids else -1
        if row < 0:
            row = 0
            self.table.insertRow(0)
            self._row_ids.insert(0, request_id)
            for column in range(len(COLUMNS) - 1):
                item = QTableWidgetItem("")
                self.table.setItem(row, column, item)
            button = QPushButton("Cancel")
            button.setToolTip("Cancel this query (propagates to the upstream request).")
            button.clicked.connect(lambda _=False, rid=request_id: self.cancel(rid))
            self._cancel_buttons[request_id] = button
            self.table.setCellWidget(row, len(COLUMNS) - 1, button)
        self._update_row(row, record)
        if self._selected == request_id:
            self.render_inspector(request_id)
        self._maybe_fetch_detail(record)

    def _update_row(self, row: int, record: dict[str, Any]) -> None:
        request_id = str(record["request_id"])
        values = [
            short_request_id(request_id),
            record.get("transport") or "—",
            profile_model_label(record),
            record.get("status") or "—",
            format_elapsed(record_elapsed(record, time.time())),
            *usage_cells(record.get("usage")),
        ]
        for column, text in enumerate(values):
            item = self.table.item(row, column)
            if item is None:
                item = QTableWidgetItem()
                self.table.setItem(row, column, item)
            if item.text() != str(text):
                item.setText(str(text))
            if column == 0:
                item.setData(Qt.ItemDataRole.UserRole, request_id)
                item.setToolTip(request_id)
        status = str(record.get("status") or "")
        color = STATUS_COLORS.get(status)
        status_item = self.table.item(row, 3)
        if status_item is not None and color:
            status_item.setForeground(QColor(color))
        button = self._cancel_buttons.get(request_id)
        if button is not None:
            button.setEnabled(status not in SETTLED)

    def _tick(self) -> None:
        """Keep the elapsed column live for queued/running rows."""
        now = time.time()
        for row, request_id in enumerate(self._row_ids):
            record = self._records.get(request_id) or {}
            if record.get("status") in SETTLED:
                continue
            item = self.table.item(row, 4)
            if item is not None:
                item.setText(format_elapsed(record_elapsed(record, now)))

    def _maybe_fetch_detail(self, record: dict[str, Any]) -> None:
        request_id = str(record.get("request_id") or "")
        if not request_id or request_id in self._details or request_id in self._detail_pending:
            return
        if record.get("status") not in SETTLED or not record.get("has_detail", True):
            return
        self._detail_pending.add(request_id)
        self.api.call(
            lambda client, rid=request_id: client.get_query(rid),
            on_ok=self._detail_loaded,
            on_err=lambda error, rid=request_id: self._detail_failed(rid, error),
        )

    def _detail_loaded(self, record: dict[str, Any]) -> None:
        request_id = str(record.get("request_id") or "")
        self._detail_pending.discard(request_id)
        self._details[request_id] = record.get("detail") or {}
        self._records[request_id] = {**self._records.get(request_id, {}), **record}
        if self._selected == request_id:
            self.render_inspector(request_id)

    def _detail_failed(self, request_id: str, error: AdminError) -> None:
        self._detail_pending.discard(request_id)
        self.error.emit(f"Could not load query detail: {error}")

    # -- selection & inspector ---------------------------------------------------------------

    def _selection_changed(self) -> None:
        row = self.table.currentRow()
        if row < 0 or row >= len(self._row_ids):
            self._selected = None
            self.inspector_label.setText("Select a query to inspect it")
            return
        request_id = self._row_ids[row]
        self._selected = request_id
        self.render_inspector(request_id)

    def select_request(self, request_id: str) -> bool:
        """Programmatically select a row (tests, notifications)."""
        if request_id not in self._row_ids:
            return False
        self.table.selectRow(self._row_ids.index(request_id))
        return True

    def render_inspector(self, request_id: str) -> None:
        record = self._records.get(request_id) or {}
        detail = self._details.get(request_id)
        status = record.get("status") or "?"
        transport = record.get("transport") or "?"
        self.inspector_label.setText(
            f"{request_id} — {status} · {transport} · {profile_model_label(record)}"
        )
        if detail is None:
            note = (
                "Loading detail…"
                if request_id in self._detail_pending
                else "(no detail recorded)"
            )
            self.parameters_view.setPlainText(note)
            self.thinking_view.setPlainText(note)
            self.response_view.setPlainText(note)
            self.files_view.setPlainText(note)
            self.warnings_view.setPlainText(note)
            return

        self.parameters_view.setPlainText(self._parameters_text(detail))
        self.thinking_view.setPlainText(
            detail.get("thinking") or "(no thinking trace captured for this query)"
        )
        response = detail.get("final_text") or "(no text returned)"
        if record.get("error"):
            response = f"Error: {record['error']}\n\n{response}"
        self.response_view.setPlainText(response)
        files = detail.get("saved_files") or []
        self.files_view.setPlainText(
            "\n\n".join(format_saved_file(item) for item in files)
            if files
            else "(no files saved)"
        )
        warnings = list(detail.get("warnings") or [])
        text = "\n".join(f"• {item}" for item in warnings) if warnings else "(none)"
        if detail.get("truncated"):
            text += "\n\n(note: long text fields were truncated by the daemon)"
        self.warnings_view.setPlainText(text)

    @staticmethod
    def _parameters_text(detail: dict[str, Any]) -> str:
        lines = ["Effective parameters (provider adjustments are listed under Warnings):", ""]
        parameters = detail.get("parameters") or {}
        lines.append(json.dumps(parameters, indent=2, sort_keys=True) if parameters else "(none)")
        lines += ["", "Prompt:", detail.get("prompt") or "(empty)"]
        system_prompt = detail.get("system_prompt")
        if system_prompt:
            lines += ["", "System prompt:", system_prompt]
        attachments = detail.get("attachments") or []
        if attachments:
            lines += ["", "Attachments:"]
            for item in attachments:
                lines.append(
                    f"• {item.get('filename') or '(unnamed)'} "
                    f"({item.get('mime_type') or 'unknown'}, {item.get('source_type')})"
                )
        include = detail.get("include_thinking")
        if include is not None:
            lines += ["", f"include_thinking: {bool(include)}"]
        return "\n".join(lines)

    # -- actions ----------------------------------------------------------------------------

    def cancel(self, request_id: str) -> None:
        button = self._cancel_buttons.get(request_id)
        if button is not None:
            button.setEnabled(False)
        self.api.call(
            lambda client: client.cancel_query(request_id),
            on_ok=lambda payload: self._cancelled(request_id, payload),
            on_err=self._failed,
        )

    def _cancelled(self, request_id: str, payload: dict[str, Any]) -> None:
        if payload.get("cancelled"):
            self.status_message.emit(f"Cancel requested for {request_id}")
        else:
            self.status_message.emit(f"{request_id} already settled")
        # The SSE stream reports the transition when it is connected; refresh
        # once anyway so the row settles even with telemetry offline.
        QTimer.singleShot(250, self.refresh)

    def _failed(self, error: AdminError) -> None:
        self.error.emit(str(error))


__all__ = ["COLUMNS", "ActivityTab"]
