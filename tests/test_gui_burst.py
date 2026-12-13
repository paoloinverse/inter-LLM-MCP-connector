"""SP-07 acceptance: the UI must not freeze under an SSE event burst.

A real admin server, a real SSE subscription on the worker thread, and 300
events published back-to-back from the server loop. The GUI thread keeps its
timer ticking while the rows are applied, which is the observable form of
"no freeze".
"""

from __future__ import annotations

import time

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from PySide6.QtCore import QTimer  # noqa: E402

from gui_fixtures import admin_server  # noqa: E402
from subagent_mcp.gui.client import AdminClient  # noqa: E402
from subagent_mcp.gui.main_window import MainWindow  # noqa: E402
from subagent_mcp.gui.workers import ApiService, SSEWorker  # noqa: E402

BURST = 300


def test_sse_burst_does_not_freeze_the_gui(qtbot, tmp_path):
    with admin_server(tmp_path, event_buffer=1024) as admin:
        api = ApiService(AdminClient(admin.base_url))
        sse = SSEWorker(admin.base_url)
        main = MainWindow(api, admin_url=admin.base_url, sse=sse, tray_enabled=False)
        qtbot.addWidget(main)
        main.show()
        main.start()
        try:
            qtbot.waitUntil(
                lambda: "live" in main.sse_pill.text(), timeout=10000
            )

            ticks = {"count": 0}
            heartbeat = QTimer()
            heartbeat.setInterval(10)
            heartbeat.timeout.connect(lambda: ticks.__setitem__("count", ticks["count"] + 1))
            heartbeat.start()

            started = time.monotonic()
            admin.publish(BURST)
            qtbot.waitUntil(
                lambda: main.activity_tab.table.rowCount() == BURST, timeout=20000
            )
            elapsed = time.monotonic() - started
            heartbeat.stop()

            assert elapsed < 15.0, f"burst took {elapsed:.1f}s"
            assert ticks["count"] > 0, "the GUI event loop never ran during the burst"
            assert sse.isRunning()
            assert sse.client.reconnects == 0
        finally:
            main.shutdown()


def test_resubscribe_with_last_event_id_keeps_rows_unique(qtbot, tmp_path):
    """A new subscription resumes from the last id: replayed frames never duplicate rows."""
    with admin_server(tmp_path, event_buffer=64) as admin:
        api = ApiService(AdminClient(admin.base_url))
        sse = SSEWorker(admin.base_url)
        main = MainWindow(api, admin_url=admin.base_url, sse=sse, tray_enabled=False)
        qtbot.addWidget(main)
        main.show()
        main.start()
        try:
            qtbot.waitUntil(lambda: "live" in main.sse_pill.text(), timeout=10000)
            admin.publish(5)
            qtbot.waitUntil(
                lambda: main.activity_tab.table.rowCount() == 5, timeout=10000
            )
            # Resubscribe from the last seen id: SP-06 replays only newer events
            # and the table keys on request_id, so rows stay unique.
            sse.client.stop()
            qtbot.waitUntil(lambda: not sse.isRunning(), timeout=10000)
            resumed = SSEWorker(admin.base_url, last_event_id=sse.client.last_event_id)
            main.sse = resumed
            resumed.frame.connect(main._on_frame)
            resumed.status.connect(main._on_sse_status)
            resumed.start()
            qtbot.waitUntil(lambda: "live" in main.sse_pill.text(), timeout=10000)
            admin.publish(3)
            qtbot.waitUntil(
                lambda: main.activity_tab.table.rowCount() == 8, timeout=10000
            )
        finally:
            main.shutdown()
