"""SP-07 widget smoke tests (pytest-qt, offscreen) against a real admin server."""

from __future__ import annotations

import asyncio
import time

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from gui_fixtures import admin_server  # noqa: E402
from subagent_mcp.core.errors import QueryCancelledError  # noqa: E402
from subagent_mcp.gui.client import AdminClient  # noqa: E402
from subagent_mcp.gui.format import format_elapsed, record_elapsed  # noqa: E402
from subagent_mcp.gui.main_window import MainWindow  # noqa: E402
from subagent_mcp.gui.workers import ApiService  # noqa: E402


@pytest.fixture
def window(qtbot, tmp_path):
    with admin_server(tmp_path) as admin:
        api = ApiService(AdminClient(admin.base_url))
        main = MainWindow(api, admin_url=admin.base_url, tray_enabled=False)
        qtbot.addWidget(main)
        main.show()
        try:
            yield main, admin
        finally:
            main.shutdown()


def _client(admin) -> AdminClient:
    return AdminClient(admin.base_url)


def test_main_window_has_the_four_tabs(window):
    main, _ = window
    titles = [main.tabs.tabText(index) for index in range(main.tabs.count())]
    assert titles == [
        "Server & Transports",
        "Profiles & Providers",
        "Parameters & Policy",
        "Live Activity",
    ]


def test_start_loads_profiles_interfaces_and_status(qtbot, window):
    main, _ = window
    main.start()
    qtbot.waitUntil(lambda: main.profiles_tab.list_widget.count() == 2, timeout=5000)
    qtbot.waitUntil(lambda: main.server_tab.interface_combo.count() >= 2, timeout=5000)
    assert "127.0.0.1" in [
        main.server_tab.interface_combo.itemData(i)
        for i in range(main.server_tab.interface_combo.count())
    ]
    assert main.server_tab.status_pill.text().endswith("stopped")
    assert main.profiles_tab.current_profile_id == "work"


def test_stdio_snippet_tracks_profile_mode_and_client(qtbot, window):
    main, _ = window
    main.start()
    qtbot.waitUntil(lambda: main.server_tab.stdio_profile_combo.count() == 3, timeout=5000)
    tab = main.server_tab
    tab.stdio_profile_combo.setCurrentIndex(tab.stdio_profile_combo.findData("work"))
    text = tab.snippet_edit.toPlainText()
    assert '"--profile",' in text and '"work"' in text
    assert '"--url",' in text  # proxy mode

    tab.mode_combo.setCurrentIndex(tab.mode_combo.findData("standalone"))
    assert "--url" not in tab.snippet_edit.toPlainText()

    tab.client_combo.setCurrentIndex(tab.client_combo.findData("cursor"))
    assert '"type": "stdio"' in tab.snippet_edit.toPlainText()


def test_profiles_tab_saves_edits(qtbot, window):
    main, admin = window
    main.start()
    qtbot.waitUntil(lambda: main.profiles_tab.list_widget.count() == 2, timeout=5000)
    tab = main.profiles_tab
    tab._select_in_list("backup")
    qtbot.waitUntil(lambda: tab.current_profile_id == "backup", timeout=2000)
    tab.name_edit.setText("Backup Renamed")
    tab.save_button.click()
    qtbot.waitUntil(
        lambda: "saved" in main.statusBar().currentMessage(), timeout=5000
    )
    with _client(admin) as client:
        assert client.get_profile("backup")["name"] == "Backup Renamed"


def test_fetch_models_and_api_key(qtbot, window):
    main, admin = window
    main.start()
    qtbot.waitUntil(lambda: main.profiles_tab.list_widget.count() == 2, timeout=5000)
    tab = main.profiles_tab
    tab._select_in_list("work")
    qtbot.waitUntil(lambda: tab.current_profile_id == "work", timeout=2000)

    tab.api_key_edit.setText("sk-test-123")
    tab.save_key_button.click()
    qtbot.waitUntil(lambda: "stored" in tab.key_state_label.text(), timeout=5000)

    tab.fetch_models_button.click()
    qtbot.waitUntil(lambda: tab.model_combo.count() == 2, timeout=5000)
    assert {tab.model_combo.itemText(i) for i in range(2)} == {"mock-large", "mock-small"}

    tab.clear_key_button.click()
    qtbot.waitUntil(lambda: "No API key" in tab.key_state_label.text(), timeout=5000)
    with _client(admin) as client:
        assert client.get_profile("work")["has_api_key"] is False


def test_parameters_tab_saves_defaults_and_file_io(qtbot, window, tmp_path):
    main, admin = window
    main.start()
    qtbot.waitUntil(lambda: main.profiles_tab.list_widget.count() == 2, timeout=5000)
    tab = main.parameters_tab
    qtbot.waitUntil(lambda: tab._profile is not None, timeout=5000)

    tab.system_prompt_edit.setPlainText("be brief")
    tab.thinking_combo.setCurrentIndex(1)
    tab.temperature_spin.setValue(0.7)
    tab.max_tokens_spin.setValue(1024)
    tab.save_button.click()
    qtbot.waitUntil(lambda: "Defaults saved" in main.statusBar().currentMessage(), timeout=5000)
    with _client(admin) as client:
        profile = client.get_profile("work")
    assert profile["defaults"]["system_prompt"] == "be brief"
    assert profile["defaults"]["temperature"] == 0.7
    assert profile["defaults"]["max_tokens"] == 1024
    assert profile["response_policy"]["include_thinking_default"] is True

    tab.output_dir_edit.setText(str(tmp_path / "out"))
    tab.max_inline_spin.setValue(8)
    tab.save_file_io_button.click()
    qtbot.waitUntil(lambda: "File I/O" in main.statusBar().currentMessage(), timeout=5000)
    with _client(admin) as client:
        policy = client.get_file_io()
    assert policy["output_dir"] == str(tmp_path / "out")
    assert policy["max_inline_base64_bytes"] == 8 * 1024 * 1024


def test_parameter_tooltips_follow_provider_capabilities(window):
    main, admin = window
    main.start()
    qtbot = None  # tooltips are set synchronously from the profile payload
    del qtbot
    profile = {
        "id": "g",
        "name": "Gemini",
        "provider": "gemini",
        "connection": {"base_url": "x", "model": "gemini-2.5-pro"},
        "defaults": {},
        "response_policy": {},
    }
    main.parameters_tab.set_profile(profile)
    assert "Supported by Google Gemini" in main.parameters_tab.top_k_spin.toolTip()
    openai_profile = dict(profile, provider="openai")
    main.parameters_tab.set_profile(openai_profile)
    assert "does not support" in main.parameters_tab.top_k_spin.toolTip()


def test_activity_table_and_inspector(qtbot, window):
    main, admin = window
    main.start()
    response = admin.run_query("inspect me", transport="http")
    request_id = response.metadata.request_id
    main.activity_tab.refresh()
    qtbot.waitUntil(lambda: main.activity_tab.table.rowCount() == 1, timeout=5000)
    tab = main.activity_tab
    assert tab.table.item(0, 3).text() == "completed"
    assert tab.table.item(0, 1).text() == "http"

    assert tab.select_request(request_id)
    qtbot.waitUntil(lambda: "inspect me" in tab.parameters_view.toPlainText(), timeout=5000)
    assert "mock answer" in tab.response_view.toPlainText()
    assert "(none)" in tab.warnings_view.toPlainText()
    assert request_id in tab.inspector_label.text()


def test_activity_cancel_button(qtbot, window):
    main, admin = window
    main.start()
    admin.set_gate(asyncio.Event())
    future = admin.start_query("slow", transport="http")
    tab = main.activity_tab
    tab.refresh()
    qtbot.waitUntil(lambda: tab.table.rowCount() == 1, timeout=5000)
    request_id = tab._row_ids[0]
    button = tab._cancel_buttons[request_id]
    qtbot.waitUntil(lambda: button.isEnabled(), timeout=5000)
    button.click()
    qtbot.waitUntil(lambda: tab.table.item(0, 3).text() == "cancelled", timeout=8000)
    with pytest.raises(QueryCancelledError):
        future.result(10)
    admin.set_gate(None)


def test_inspector_renders_truncation_and_errors(window):
    main, _ = window
    tab = main.activity_tab
    record = {
        "request_id": "rid-1",
        "status": "failed",
        "transport": "stdio",
        "profile_id": "work",
        "model_used": "gpt-5-mini",
        "started_at": time.time() - 1,
        "elapsed_ms": 1000,
        "error": "ProviderRequestError: boom",
        "has_detail": True,
    }
    tab.upsert(record)
    tab._details["rid-1"] = {
        "parameters": {"temperature": 0.2},
        "prompt": "hello",
        "system_prompt": "be nice",
        "attachments": [{"filename": "a.png", "mime_type": "image/png", "source_type": "path"}],
        "include_thinking": True,
        "thinking": "thinking hard",
        "final_text": "answer",
        "warnings": ["top_k dropped"],
        "saved_files": [
            {
                "path": "/tmp/a.png",
                "uri": "subagent://outputs/a.png",
                "filename": "a.png",
                "mime_type": "image/png",
                "size_bytes": 12,
            }
        ],
        "truncated": True,
    }
    tab.select_request("rid-1")
    assert '"temperature": 0.2' in tab.parameters_view.toPlainText()
    assert "be nice" in tab.parameters_view.toPlainText()
    assert "a.png" in tab.parameters_view.toPlainText()
    assert tab.thinking_view.toPlainText() == "thinking hard"
    assert "Error: ProviderRequestError: boom" in tab.response_view.toPlainText()
    assert "a.png (image/png, 12 bytes)" in tab.files_view.toPlainText()
    assert "top_k dropped" in tab.warnings_view.toPlainText()
    assert "truncated" in tab.warnings_view.toPlainText()


def test_settled_row_latency_from_sse_payload():
    """SSE events carried no elapsed_ms, so settled rows read 0.0s."""
    settled = {"status": "completed", "latency_ms": 812.0}
    assert format_elapsed(record_elapsed(settled, now=time.time())) == "0.8s"
    assert record_elapsed({"status": "completed", "elapsed_ms": 1500.0}, 0.0) == 1500.0
    assert record_elapsed({"status": "completed"}, 0.0) == 0.0


def test_close_shuts_the_workers_down(qtbot, window):
    main, _ = window
    main.start()
    qtbot.waitUntil(lambda: main.profiles_tab.list_widget.count() == 2, timeout=5000)
    assert main.api._worker.isRunning()
    main.close()
    qtbot.waitUntil(lambda: not main.api._worker.isRunning(), timeout=5000)
