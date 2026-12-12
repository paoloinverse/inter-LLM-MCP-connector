"""SP-06 Admin API: CRUD + hot reload, listener control, queries, SSE, auth.

Every test runs the real admin app on a real loopback socket (``serve_app``);
the MCP listener is a real :class:`ListenerManager`, and queries run through
the SP-04 orchestrator with a mock adapter (no network).
"""

from __future__ import annotations

import asyncio
import base64 as b64
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from admin_fixtures import admin_environment, sse_stream
from provider_fixtures import make_profile
from subagent_mcp.core.errors import QueryCancelledError
from subagent_mcp.core.orchestrator import QueryOrchestrator
from subagent_mcp.core.store import ProfileStore
from subagent_mcp.providers.errors import MissingAPIKeyError, ProviderRequestError
from subagent_mcp.providers.registry import AdapterPool
from subagent_mcp.schema import (
    MediaBlock,
    ModelInfo,
    NormalizedResponse,
    Provider,
    QuerySubagentRequest,
    TransportKind,
    Usage,
)
from subagent_mcp.transports.admin import (
    DEFAULT_ADMIN_PORT,
    AdminSettings,
    record_payload,
)
from test_orchestrator import PNG_BYTES, add_profile
from transport_fixtures import mcp_http_client


def profile_body(profile_id: str = "fast", *, model: str = "gpt-5-mini") -> dict:
    profile = make_profile("openai", profile_id=profile_id, model=model)
    return profile.model_dump(mode="json")


# ---------------------------------------------------------------------------
# status & discovery
# ---------------------------------------------------------------------------


async def test_status_reports_listener_profiles_and_queries(tmp_path):
    async with admin_environment(tmp_path) as env:
        response = await env.client.get("/status")
        assert response.status_code == 200
        payload = response.json()
        assert payload["version"]
        assert payload["server"] == "subagent-mcp"
        assert payload["listener"]["running"] is False
        assert payload["listener"]["auth_token"] is None
        assert payload["profiles"] == {"count": 1, "active_profile_id": "work"}
        assert payload["queries"] == {
            "active": 0,
            "total": 0,
            "by_status": {
                "queued": 0,
                "running": 0,
                "completed": 0,
                "failed": 0,
                "cancelled": 0,
            },
        }
        assert payload["admin"] == {"endpoint": env.base_url, "auth_required": False}
        assert payload["events"] == {"subscribers": 0}
        assert payload["uptime_sec"] >= 0.0

        health = await env.client.get("/health")
        assert health.status_code == 200
        assert health.json()["server"] == "subagent-mcp-admin"


async def test_interfaces_endpoint_lists_bind_candidates(tmp_path):
    async with admin_environment(tmp_path) as env:
        response = await env.client.get("/interfaces")
        assert response.status_code == 200
        interfaces = response.json()["interfaces"]
        assert interfaces[0]["address"] == "127.0.0.1"
        assert interfaces[0]["is_loopback"] is True
        assert "loopback" in interfaces[0]["label"]


def test_admin_settings_reject_non_loopback_binds():
    with pytest.raises(ValidationError):
        AdminSettings(host="0.0.0.0")
    with pytest.raises(ValidationError):
        AdminSettings(host="192.168.1.20")
    assert AdminSettings(host="::1").port == DEFAULT_ADMIN_PORT
    assert AdminSettings(auth_token="  ").auth_token is None


# ---------------------------------------------------------------------------
# profile CRUD + hot reload
# ---------------------------------------------------------------------------


async def test_profile_crud_hot_reload_and_events(tmp_path):
    async with admin_environment(tmp_path) as env:
        async with sse_stream(env.client) as stream:
            created = await env.client.post(
                "/profiles", json={**profile_body("fast"), "api_key": "sk-fast-key"}
            )
            assert created.status_code == 201
            profile = created.json()["profile"]
            assert profile["id"] == "fast"
            assert profile["has_api_key"] is True
            assert profile["keyring_ref"] == "keyring://subagent-mcp/fast"
            assert env.secrets.get_key("fast") == "sk-fast-key"

            listing = (await env.client.get("/profiles")).json()
            assert [item["id"] for item in listing["profiles"]] == ["fast", "work"]
            assert listing["active"] == "work"

            updated_body = {
                **profile,
                "connection": {**profile["connection"], "model": "gpt-5-nano"},
            }
            updated_body.pop("has_api_key")
            updated = await env.client.put("/profiles/fast", json=updated_body)
            assert updated.status_code == 200
            assert updated.json()["profile"]["connection"]["model"] == "gpt-5-nano"
            # A full-replace PUT without keyring_ref must not orphan the key.
            assert updated.json()["profile"]["keyring_ref"] == "keyring://subagent-mcp/fast"

            activated = await env.client.post("/profiles/fast/activate")
            assert activated.json() == {"active": "fast"}
            await env.orchestrator.query(QuerySubagentRequest(prompt="hot reload?"))
            assert env.adapter.requests[-1].model == "gpt-5-nano"

            deleted = await env.client.delete("/profiles/fast")
            assert deleted.status_code == 204
            assert not env.store.has_profile("fast")
            assert env.secrets.get_key("fast") is None

            actions = []
            for _ in range(4):
                frame = await stream.next_of_type("profile_changed")
                actions.append(frame["data"]["action"])
            assert actions == ["created", "updated", "activated", "deleted"]

        missing = await env.client.get("/profiles/fast")
        assert missing.status_code == 404
        assert missing.json()["code"] == "profile_not_found"


async def test_profile_validation_errors_are_json(tmp_path):
    async with admin_environment(tmp_path) as env:
        duplicate = await env.client.post("/profiles", json=profile_body("work"))
        assert duplicate.status_code == 409

        invalid_id = await env.client.post(
            "/profiles", json={**profile_body(), "id": "bad id!"}
        )
        assert invalid_id.status_code == 400
        assert invalid_id.json()["code"] == "invalid_profile_id"

        mismatch = await env.client.put(
            "/profiles/work", json={**profile_body("other"), "id": "other"}
        )
        assert mismatch.status_code == 400

        bad_json = await env.client.post(
            "/profiles",
            content=b"{not json",
            headers={"content-type": "application/json"},
        )
        assert bad_json.status_code == 400
        assert "Invalid JSON" in bad_json.json()["error"]

        bad_schema = await env.client.post("/profiles", json={"id": "x"})
        assert bad_schema.status_code == 400
        assert bad_schema.json()["code"] == "validation"

        unknown_route = await env.client.get("/nope")
        assert unknown_route.status_code == 404
        assert unknown_route.json()["code"] == "http"


async def test_api_key_endpoints(tmp_path):
    async with admin_environment(tmp_path) as env:
        stored = await env.client.put(
            "/profiles/work/api-key", json={"api_key": " sk-123 "}
        )
        assert stored.status_code == 200
        assert stored.json()["has_api_key"] is True
        assert env.secrets.get_key("work") == "sk-123"
        assert env.store.get_profile("work").keyring_ref == "keyring://subagent-mcp/work"

        empty = await env.client.put("/profiles/work/api-key", json={"api_key": " "})
        assert empty.status_code == 400

        removed = await env.client.delete("/profiles/work/api-key")
        assert removed.json() == {"profile_id": "work", "removed": True}
        assert env.secrets.get_key("work") is None
        assert env.store.get_profile("work").keyring_ref is None


async def test_profile_models_endpoint(tmp_path):
    async with admin_environment(tmp_path) as env:
        env.adapter.models = [ModelInfo(id="mock-1", display_name="Mock One")]
        response = await env.client.get("/profiles/work/models")
        assert response.status_code == 200
        payload = response.json()
        assert payload["provider"] == "openai"
        assert payload["models"][0]["id"] == "mock-1"

        missing = await env.client.get("/profiles/missing/models")
        assert missing.status_code == 404


async def test_models_endpoint_maps_provider_errors(tmp_path):
    async with admin_environment(tmp_path) as env:
        async def missing_key():
            raise MissingAPIKeyError("No API key stored for profile 'work'.")

        env.adapter.list_models = missing_key
        response = await env.client.get("/profiles/work/models")
        assert response.status_code == 400
        assert response.json()["code"] == "missing_api_key"

        async def upstream_down():
            raise ProviderRequestError(Provider.OPENAI, "gpt-5", RuntimeError("boom"))

        env.adapter.list_models = upstream_down
        response = await env.client.get("/profiles/work/models")
        assert response.status_code == 502
        assert response.json()["code"] == "provider_request"
        assert "boom" in response.json()["error"]


async def test_state_and_active_profile_endpoints(tmp_path):
    async with admin_environment(tmp_path) as env:
        await env.client.post("/profiles", json=profile_body("fast"))

        activated = await env.client.put(
            "/state/active-profile", json={"profile_id": "fast"}
        )
        assert activated.status_code == 200
        payload = activated.json()
        assert payload["active_profile_id"] == "fast"
        assert payload["effective_active_profile_id"] == "fast"

        state = (await env.client.get("/state")).json()
        assert state["active_profile_id"] == "fast"

        cleared = await env.client.put(
            "/state/active-profile", json={"profile_id": None}
        )
        assert cleared.json()["active_profile_id"] is None

        unknown = await env.client.put(
            "/state/active-profile", json={"profile_id": "ghost"}
        )
        assert unknown.status_code == 404

        invalid = await env.client.put("/state/active-profile", json={"profile_id": 7})
        assert invalid.status_code == 400


async def test_file_io_policy_hot_reload(tmp_path):
    custom = tmp_path / "custom-outputs"
    async with admin_environment(tmp_path) as env:
        defaults = (await env.client.get("/file-io")).json()
        assert defaults["output_dir"] is None
        assert defaults["max_inline_base64_bytes"] == 4 * 1024 * 1024

        sink_before = await env.orchestrator.get_sink()
        updated = await env.client.put(
            "/file-io",
            json={"output_dir": str(custom), "allowed_read_dirs": [str(tmp_path)]},
        )
        assert updated.status_code == 200
        assert updated.json()["file_io"]["output_dir"] == str(custom)
        assert env.store.get_file_io().output_dir == str(custom)

        sink_after = await env.orchestrator.get_sink()
        assert sink_after is not sink_before
        assert sink_after.output_dir == custom

        # A partial PUT merges instead of resetting the other fields.
        partial = await env.client.put(
            "/file-io", json={"max_inline_base64_bytes": 1024}
        )
        policy = partial.json()["file_io"]
        assert policy["max_inline_base64_bytes"] == 1024
        assert policy["output_dir"] == str(custom)
        assert policy["allowed_read_dirs"] == [str(tmp_path)]

        # The rebuilt sink is what a real query saves artifacts through.
        env.adapter.response = NormalizedResponse(
            content=[
                MediaBlock(mime_type="image/png", data=b64.b64encode(PNG_BYTES).decode())
            ],
            usage=Usage(),
        )
        response = await env.orchestrator.query(QuerySubagentRequest(prompt="draw"))
        saved = response.metadata.saved_files[0]
        assert Path(saved.path).is_file()
        assert Path(saved.path).parent.parent == custom


async def test_import_export_roundtrip(tmp_path):
    async with admin_environment(tmp_path) as env:
        exported = await env.client.get("/profiles/export")
        assert exported.status_code == 200
        assert "attachment" in exported.headers["content-disposition"]
        bundle = exported.json()
        assert [entry["profile"]["id"] for entry in bundle["profiles"]] == ["work"]
        assert bundle["profiles"][0]["api_key"] is None

        assert (await env.client.delete("/profiles/work")).status_code == 204
        imported = await env.client.post(
            "/profiles/import", json={"bundle": bundle, "collision": "rename"}
        )
        assert imported.status_code == 200
        report = imported.json()
        assert report["imported"] == ["work"]
        assert env.store.has_profile("work")
        assert any(
            event.type == "profile_changed" and event.data["action"] == "imported"
            for event in env.runtime.bus.history()
        )

        bad_bundle = await env.client.post(
            "/profiles/import", json={"bundle": {"nope": True}}
        )
        assert bad_bundle.status_code == 400
        assert bad_bundle.json()["code"] == "bundle"

        bad_collision = await env.client.post(
            "/profiles/import", json={"bundle": bundle, "collision": "explode"}
        )
        assert bad_collision.status_code == 400


# ---------------------------------------------------------------------------
# listener control (real ListenerManager + real MCP client)
# ---------------------------------------------------------------------------


async def test_listener_start_rebind_regenerate_stop(tmp_path):
    async with admin_environment(tmp_path) as env:
        started = await env.client.post("/listener/start", json={"port": 0})
        assert started.status_code == 200
        status = started.json()
        assert status["running"] is True
        assert status["host"] == "127.0.0.1"
        assert status["url"].endswith("/mcp")
        assert status["auth_required"] is False
        first_port = status["port"]

        # Idempotent start with the same configuration.
        again = (await env.client.post("/listener/start", json={"port": 0})).json()
        assert again["port"] == first_port

        async with mcp_http_client(status["url"]) as client:
            result = await client.call_tool("query_subagent", {"prompt": "hello"})
            assert result.is_error is not True
        assert env.runtime.registry.records()[-1].transport is TransportKind.HTTP

        # Regenerate: same port, the old token-less URL now requires the token.
        regenerated = await env.client.post("/listener/regenerate-token", json={})
        assert regenerated.status_code == 200
        payload = regenerated.json()
        assert payload["applied"] is True
        token = payload["auth_token"]
        assert payload["status"]["port"] == first_port
        assert payload["status"]["auth_token"] == token

        async with httpx.AsyncClient() as raw:
            unauthorized = await raw.post(status["url"], json={})
        assert unauthorized.status_code == 401

        async with mcp_http_client(status["url"], token=token) as client:
            result = await client.call_tool("query_subagent", {"prompt": "with token"})
            assert result.is_error is not True

        # Rebind to a fresh ephemeral port.
        rebound = await env.client.post("/listener/rebind", json={"port": 0})
        assert rebound.status_code == 200
        assert rebound.json()["port"] != first_port
        assert rebound.json()["auth_required"] is True

        stopped = await env.client.post("/listener/stop")
        assert stopped.json()["running"] is False
        assert env.listener.status().running is False

        restart = await env.client.post("/listener/restart")
        assert restart.status_code == 400  # settings are cleared on stop

        actions = [
            event.data["action"]
            for event in env.runtime.bus.history(types=["listener_changed"])
        ]
        assert actions == ["started", "token_regenerated", "rebound", "stopped"]
        # The token is never carried by telemetry events.
        for event in env.runtime.bus.history(types=["listener_changed"]):
            assert event.data["status"]["auth_token"] is None


async def test_listener_refuses_public_bind_without_token(tmp_path):
    async with admin_environment(tmp_path) as env:
        refused = await env.client.post(
            "/listener/start", json={"host": "0.0.0.0", "port": 0}
        )
        assert refused.status_code == 400
        assert refused.json()["code"] == "listener_config"

        accepted = await env.client.post(
            "/listener/start",
            json={"host": "0.0.0.0", "port": 0, "auth_token": "public-token"},
        )
        assert accepted.status_code == 200
        status = accepted.json()
        assert status["auth_required"] is True
        assert status["warnings"]
        await env.client.post("/listener/stop")


async def test_listener_requires_manager(tmp_path):
    async with admin_environment(tmp_path) as env:
        env.api.listener = None
        response = await env.client.post("/listener/start", json={"port": 0})
        assert response.status_code == 503
        status = (await env.client.get("/listener")).json()
        assert status["running"] is False


# ---------------------------------------------------------------------------
# queries
# ---------------------------------------------------------------------------


async def test_queries_listing_and_cancel(tmp_path):
    async with admin_environment(tmp_path) as env:
        env.adapter.gate = asyncio.Event()
        task = asyncio.create_task(
            env.orchestrator.query(
                QuerySubagentRequest(prompt="slow"), transport=TransportKind.HTTP
            )
        )
        await env.adapter.started.wait()

        active = (await env.client.get("/queries?status=active")).json()
        assert len(active["queries"]) == 1
        row = active["queries"][0]
        assert row["status"] in {"queued", "running"}
        assert row["transport"] == "http"
        assert row["profile_id"] == "work"
        assert row["elapsed_ms"] >= 0.0

        cancelled = await env.client.post(f"/queries/{row['request_id']}/cancel")
        assert cancelled.json() == {
            "request_id": row["request_id"],
            "cancelled": True,
            "status": row["status"],
        }
        # Operator cancel leaves the handler alive (SP-08): the caller sees a
        # domain error, which the MCP layer renders as an is_error result.
        with pytest.raises(QueryCancelledError):
            await task
        assert env.adapter.aborted is True

        detail = await env.client.get(f"/queries/{row['request_id']}")
        assert detail.json()["query"]["status"] == "cancelled"

        settled = (await env.client.get("/queries?status=settled")).json()
        assert settled["counts"]["cancelled"] == 1
        assert (await env.client.get("/queries?status=active")).json()["queries"] == []

        assert (await env.client.get("/queries?status=bogus")).status_code == 400
        assert (await env.client.get("/queries?limit=abc")).status_code == 400
        assert (await env.client.post("/queries/nope/cancel")).status_code == 404
        assert (await env.client.get("/queries/nope")).status_code == 404


async def test_operator_cancel_answers_mcp_client_with_tool_error(tmp_path):
    """SP-08 regression: GUI cancel must not 500 the MCP request.

    Before SP-08 the admin cancel cancelled the SDK request handler; the
    modern streamable-HTTP writer then indexed an empty result list
    (``IndexError``) and answered 500, which the real MCP client surfaced as
    an ExceptionGroup. Operator cancel now cancels only the work task, so the
    client receives a normal ``is_error`` tool result and the session stays
    usable.
    """
    async with admin_environment(tmp_path) as env:
        env.adapter.gate = asyncio.Event()
        started = await env.client.post("/listener/start", json={"port": 0})
        assert started.status_code == 200
        url = started.json()["url"]

        async with mcp_http_client(url) as client:
            call = asyncio.create_task(
                client.call_tool("query_subagent", {"prompt": "slow query"})
            )
            await asyncio.wait_for(env.adapter.started.wait(), timeout=5)
            active = (await env.client.get("/queries?status=active")).json()["queries"]
            assert len(active) == 1
            rid = active[0]["request_id"]

            cancelled = await env.client.post(f"/queries/{rid}/cancel")
            assert cancelled.status_code == 200
            assert cancelled.json()["cancelled"] is True

            result = await asyncio.wait_for(call, timeout=10)
            assert result.is_error is True
            assert "cancelled" in result.content[0].text.lower()
            assert rid in result.content[0].text

            # The MCP session survived the cancelled request.
            env.adapter.gate = None
            follow_up = await client.call_tool(
                "query_subagent", {"prompt": "after cancel"}
            )
            assert follow_up.is_error is not True

        detail = (await env.client.get(f"/queries/{rid}")).json()["query"]
        assert detail["status"] == "cancelled"
        assert (await env.client.get("/queries?status=active")).json()["queries"] == []


async def test_completed_query_appears_in_listing(tmp_path):
    async with admin_environment(tmp_path) as env:
        response = await env.orchestrator.query(QuerySubagentRequest(prompt="done"))
        request_id = response.metadata.request_id
        row = (await env.client.get(f"/queries/{request_id}")).json()["query"]
        assert row["status"] == "completed"
        assert row["latency_ms"] is not None
        assert row["has_detail"] is True
        # SP-07 inspector snapshot: the detail endpoint carries the transcript,
        # the listing does not (payloads stay small).
        assert row["detail"]["final_text"] == "mock answer"
        assert row["detail"]["prompt"] == "done"
        listed = (await env.client.get("/queries")).json()["queries"][0]
        assert "detail" not in listed
        assert listed["has_detail"] is True
        assert row["usage"] == {
            "input_tokens": 0,
            "output_tokens": 0,
            "thinking_tokens": 0,
        }
        assert (
            record_payload(env.runtime.registry.get(request_id))["request_id"]
            == request_id
        )


# ---------------------------------------------------------------------------
# SSE
# ---------------------------------------------------------------------------


async def test_sse_streams_query_and_config_events(tmp_path):
    async with admin_environment(tmp_path) as env, sse_stream(env.client) as stream:
        await env.orchestrator.query(QuerySubagentRequest(prompt="hello"))
        started = await stream.next_of_type("query_started")
        completed = await stream.next_of_type("query_completed")
        assert started["data"]["request_id"] == completed["data"]["request_id"]
        assert int(completed["id"]) == int(started["id"]) + 1
        assert completed["data"]["status"] == "completed"

        await env.client.post("/profiles", json=profile_body("fast"))
        created = await stream.next_of_type("profile_changed")
        assert created["data"]["action"] == "created"
        assert created["data"]["profile"]["id"] == "fast"

        await env.client.post("/listener/start", json={"port": 0})
        listener_event = await stream.next_of_type("listener_changed")
        assert listener_event["data"]["action"] == "started"
        assert listener_event["data"]["status"]["running"] is True

        await env.client.put("/file-io", json={"max_inline_base64_bytes": 2048})
        file_io_event = await stream.next_of_type("file_io_changed")
        assert file_io_event["data"]["file_io"]["max_inline_base64_bytes"] == 2048

        await env.client.post("/listener/stop")


async def test_sse_last_event_id_replays_history(tmp_path):
    async with admin_environment(tmp_path) as env:
        first = env.runtime.bus.publish(
            "profile_changed", {"action": "created", "profile_id": "a", "profile": None}
        )
        env.runtime.bus.publish(
            "profile_changed", {"action": "updated", "profile_id": "a", "profile": None}
        )
        env.runtime.bus.publish(
            "profile_changed", {"action": "deleted", "profile_id": "a", "profile": None}
        )
        async with sse_stream(
            env.client, headers={"Last-Event-ID": str(first.event_id)}
        ) as stream:
            frames = await stream.collect(2)
        assert [frame["data"]["action"] for frame in frames] == ["updated", "deleted"]
        assert [int(frame["id"]) for frame in frames] == [
            first.event_id + 1,
            first.event_id + 2,
        ]


async def test_sse_type_filter_and_validation(tmp_path):
    async with admin_environment(tmp_path) as env:
        async with sse_stream(
            env.client, path="/events?types=profile_changed"
        ) as stream:
            await env.orchestrator.query(QuerySubagentRequest(prompt="filtered out"))
            env.runtime.bus.publish("profile_changed", {"action": "created"})
            frame = await stream.next_event()
            assert frame["event"] == "profile_changed"

        invalid = await env.client.get("/events?types=query_started,bogus")
        assert invalid.status_code == 400


async def test_sse_sends_keepalive_pings(tmp_path):
    async with admin_environment(tmp_path, heartbeat_sec=0.05) as env, sse_stream(
        env.client
    ) as stream:
        seen = [await stream.next_line()]
        for _ in range(10):
            seen.append(await stream.next_line())
            if any(line.startswith(": ping") for line in seen):
                break
        assert any(line.startswith(": ping") for line in seen)


async def test_sse_disconnect_releases_subscription(tmp_path):
    async with admin_environment(tmp_path) as env:
        async with sse_stream(env.client) as stream:
            await stream.next_line()  # ": connected"
            assert env.runtime.bus.subscriber_count == 1
        for _ in range(300):
            if env.runtime.bus.subscriber_count == 0:
                break
            await asyncio.sleep(0.01)
        assert env.runtime.bus.subscriber_count == 0


async def test_sse_under_concurrent_load(tmp_path):
    async with admin_environment(tmp_path) as env:
        async with sse_stream(env.client) as stream:
            requests = [QuerySubagentRequest(prompt=f"q{index}") for index in range(8)]
            await asyncio.gather(
                *(env.orchestrator.query(request) for request in requests)
            )
            frames = await stream.collect(16)

        assert not any(frame["event"] == "dropped" for frame in frames)
        ids = [int(frame["id"]) for frame in frames]
        assert ids == sorted(ids)
        order: dict[str, list[str]] = {}
        for frame in frames:
            order.setdefault(frame["data"]["request_id"], []).append(frame["event"])
        assert len(order) == 8
        assert all(
            sequence == ["query_started", "query_completed"]
            for sequence in order.values()
        )


# ---------------------------------------------------------------------------
# admin token
# ---------------------------------------------------------------------------


async def test_admin_token_protects_everything_but_health(tmp_path):
    async with admin_environment(tmp_path, admin_token="admin-secret") as env:
        assert (await env.client.get("/health")).status_code == 200

        unauthorized = await env.client.get("/status")
        assert unauthorized.status_code == 401
        assert unauthorized.headers["www-authenticate"].startswith("Bearer")

        authorized = await env.client.get(
            "/status", headers={"Authorization": "Bearer admin-secret"}
        )
        assert authorized.status_code == 200
        assert authorized.json()["admin"]["auth_required"] is True

        wrong = await env.client.get(
            "/status", headers={"Authorization": "Bearer nope"}
        )
        assert wrong.status_code == 401

        async with env.client.stream("GET", "/events") as response:
            assert response.status_code == 401


# ---------------------------------------------------------------------------
# hot-reload helpers (orchestrator + adapter pool)
# ---------------------------------------------------------------------------


async def test_reload_profile_resets_semaphore_and_evicts_pool(tmp_path):
    store = ProfileStore(config_dir=tmp_path / "config")
    profile = add_profile(store, "work", active=True)
    pool = AdapterPool()
    orchestrator = QueryOrchestrator(store, pool=pool)
    semaphore = orchestrator._semaphore_for(profile)
    assert orchestrator._semaphore_for(profile) is semaphore

    await orchestrator.reload_profile(profile.id, previous=profile)
    assert orchestrator._semaphore_for(profile) is not semaphore


async def test_adapter_pool_evicts_by_connection(tmp_path):
    profile = make_profile("openai", profile_id="work")
    pool = AdapterPool()
    first = pool.get_or_create(profile, api_key="key-1")
    rotated = pool.get_or_create(profile, api_key="key-2")
    assert first is not rotated
    assert len(pool) == 2
    assert await pool.evict(profile) == 2
    assert len(pool) == 0
    assert await pool.evict(profile) == 0
