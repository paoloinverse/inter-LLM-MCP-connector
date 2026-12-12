"""SP-07 AdminClient: the GUI's only path to the daemon (headless tests)."""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from gui_fixtures import admin_server
from subagent_mcp.core.errors import QueryCancelledError
from subagent_mcp.gui.client import (
    DEFAULT_ADMIN_URL,
    AdminClient,
    AdminError,
    normalize_base_url,
    profile_body,
)


def test_normalize_base_url():
    assert normalize_base_url(None) == DEFAULT_ADMIN_URL
    assert normalize_base_url("127.0.0.1:8766") == "http://127.0.0.1:8766"
    assert normalize_base_url("http://127.0.0.1:8766/") == "http://127.0.0.1:8766"
    assert normalize_base_url(" http://localhost:9000 ") == "http://localhost:9000"


def test_profile_body_strips_server_only_fields():
    payload = {
        "id": "work",
        "name": "Work",
        "provider": "openai",
        "connection": {},
        "has_api_key": True,
        "keyring_ref": "subagent-mcp:work",
    }
    assert profile_body(payload) == {
        "id": "work",
        "name": "Work",
        "provider": "openai",
        "connection": {},
        "keyring_ref": "subagent-mcp:work",
    }


def test_health_and_unreachable():
    client = AdminClient("http://127.0.0.1:9", timeout=0.5)
    try:
        assert client.is_alive() is False
        with pytest.raises(AdminError) as excinfo:
            client.status()
        assert excinfo.value.unreachable
    finally:
        client.close()


def test_profiles_crud_and_keys(tmp_path):
    with admin_server(tmp_path) as admin, AdminClient(admin.base_url) as client:
        assert client.is_alive()
        listed = client.list_profiles()
        assert {profile["id"] for profile in listed["profiles"]} == {"work", "backup"}
        assert listed["active"] == "work"
        work = next(p for p in listed["profiles"] if p["id"] == "work")
        assert work["has_api_key"] is False

        body = profile_body(work)
        body["name"] = "Renamed"
        updated = client.update_profile("work", body)
        assert updated["name"] == "Renamed"
        assert client.get_profile("work")["name"] == "Renamed"

        created = client.create_profile(
            {
                "id": "extra",
                "name": "Extra",
                "provider": "anthropic",
                "connection": {"base_url": "https://api.anthropic.com", "model": "claude"},
            }
        )
        assert created["id"] == "extra"
        assert client.activate_profile("extra")["active"] == "extra"
        assert client.list_profiles()["active"] == "extra"

        key = client.set_api_key("extra", "sk-test")
        assert key["has_api_key"] is True
        assert client.get_profile("extra")["has_api_key"] is True
        assert client.delete_api_key("extra")["removed"] is True
        assert client.get_profile("extra")["has_api_key"] is False

        client.delete_profile("extra")
        assert "extra" not in {p["id"] for p in client.list_profiles()["profiles"]}


def test_errors_carry_status_and_code(tmp_path):
    with admin_server(tmp_path) as admin, AdminClient(admin.base_url) as client:
        with pytest.raises(AdminError) as excinfo:
            client.get_profile("nope")
        assert excinfo.value.status_code == 404
        assert excinfo.value.code == "profile_not_found"
        assert "[404 profile_not_found]" in str(excinfo.value)

        with pytest.raises(AdminError) as excinfo:
            client.create_profile({"id": "bad"})
        assert excinfo.value.status_code == 400
        assert excinfo.value.code == "validation"


def test_models_file_io_and_state(tmp_path):
    with admin_server(tmp_path) as admin, AdminClient(admin.base_url) as client:
        models = client.list_models("work")
        assert [model["id"] for model in models["models"]] == ["mock-large", "mock-small"]

        assert client.get_file_io()["max_inline_base64_bytes"] == 4 * 1024 * 1024
        state = client.set_file_io(
            {"output_dir": str(tmp_path / "out"), "allowed_read_dirs": [str(tmp_path)]}
        )
        assert state["file_io"]["output_dir"] == str(tmp_path / "out")
        assert client.get_state()["file_io"]["allowed_read_dirs"] == [str(tmp_path)]


def test_listener_control(tmp_path):
    with admin_server(tmp_path) as admin, AdminClient(admin.base_url) as client:
        status = client.get_listener()
        assert status["running"] is False
        assert client.interfaces()[0]["address"] == "127.0.0.1"

        started = client.start_listener({"host": "127.0.0.1", "port": 0, "auth_token": None})
        assert started["running"] is True
        assert started["port"] > 0
        assert started["url"].endswith("/mcp")

        regenerated = client.regenerate_token()
        assert regenerated["auth_token"]
        assert regenerated["applied"] is True
        assert regenerated["status"]["running"] is True
        assert regenerated["status"]["port"] == started["port"]

        stopped = client.stop_listener()
        assert stopped["running"] is False


def test_queries_and_cancel(tmp_path):
    with admin_server(tmp_path) as admin, AdminClient(admin.base_url) as client:
        response = admin.run_query("hello")
        request_id = response.metadata.request_id

        listing = client.list_queries()
        assert listing["counts"]["completed"] == 1
        row = listing["queries"][0]
        assert row["request_id"] == request_id
        assert row["has_detail"] is True
        assert "detail" not in row

        detail = client.get_query(request_id)
        assert detail["detail"]["prompt"] == "hello"
        assert detail["detail"]["final_text"] == "mock answer"
        assert detail["detail"]["parameters"] == {}

        # A slow query is cancellable through the admin API.
        admin.set_gate(asyncio.Event())
        before = len(admin.adapter.requests)
        future = admin.start_query("slow")
        slow_id = None
        for _ in range(200):
            active = client.list_queries(status="active")["queries"]
            if active:
                slow_id = active[0]["request_id"]
                break
        assert slow_id is not None
        # Wait until the adapter is actually inside complete() so the
        # cancellation exercises the upstream-abort path (spec 6.1).
        for _ in range(200):
            if len(admin.adapter.requests) > before:
                break
            time.sleep(0.01)
        assert len(admin.adapter.requests) > before
        assert client.cancel_query(slow_id)["cancelled"] is True
        with pytest.raises(QueryCancelledError):
            future.result(10)
        for _ in range(200):
            if admin.adapter.aborted:
                break
            time.sleep(0.01)
        assert admin.adapter.aborted is True
        admin.set_gate(None)
        assert client.list_queries(status="settled")["counts"]["cancelled"] == 1


def test_import_export_roundtrip(tmp_path):
    with admin_server(tmp_path) as admin, AdminClient(admin.base_url) as client:
        bundle = json.loads(client.export_bundle(profile_ids=["work"]))
        assert bundle["profiles"][0]["profile"]["id"] == "work"
        assert bundle["profiles"][0]["api_key"] is None

        client.delete_profile("backup")
        report = client.import_profiles(bundle)
        assert report["imported"] or report["skipped"]
        assert "work" in {p["id"] for p in client.list_profiles()["profiles"]}
