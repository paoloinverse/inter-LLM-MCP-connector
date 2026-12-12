"""SP-05 Streamable HTTP transport: real Uvicorn listener + MCP client.

Covers the acceptance criteria: loopback-open vs non-loopback-401, allowlist
enforcement, idempotent start/stop and rebinding without a process restart.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from subagent_mcp.core.errors import ListenerConfigError, ListenerStartError
from subagent_mcp.schema import TransportKind
from subagent_mcp.transports.http import ListenerManager, ListenerSettings
from subagent_mcp.transports.mcp_server import build_mcp_server
from transport_fixtures import build_mock_environment, mcp_http_client


def _listener(orchestrator) -> ListenerManager:
    server = build_mcp_server(orchestrator, transport=TransportKind.HTTP)
    return ListenerManager(server, log_level="critical")


async def test_loopback_bind_is_open_and_serves_queries(tmp_path):
    store, adapter, orchestrator = build_mock_environment(tmp_path)
    manager = _listener(orchestrator)
    status = await manager.start(ListenerSettings(port=0))
    try:
        assert status.running
        assert status.host == "127.0.0.1"
        assert status.auth_required is False
        assert status.url.endswith("/mcp")

        async with mcp_http_client(status.url) as client:
            tools = (await client.list_tools()).tools
            assert [tool.name for tool in tools] == [
                "query_subagent",
                "list_profiles",
                "list_models",
            ]
            result = await client.call_tool("query_subagent", {"prompt": "hello"})
            assert result.is_error is not True
            assert result.structured_content["metadata"]["profile"] == "work"

        records = orchestrator.registry.records()
        assert len(records) == 1
        assert records[0].transport is TransportKind.HTTP
        assert records[0].status == "completed"
        assert adapter.requests[0].prompt == "hello"
    finally:
        await manager.stop()
    assert manager.status().running is False


async def test_health_endpoint(tmp_path):
    _, _, orchestrator = build_mock_environment(tmp_path)
    manager = _listener(orchestrator)
    status = await manager.start(ListenerSettings(port=0))
    try:
        health = status.url.replace("/mcp", "/health")
        async with httpx.AsyncClient() as client:
            response = await client.get(health)
        assert response.status_code == 200
        payload = response.json()
        assert payload["status"] == "ok"
        assert payload["server"] == "subagent-mcp"
    finally:
        await manager.stop()


async def test_loopback_with_configured_token_requires_it(tmp_path):
    _, _, orchestrator = build_mock_environment(tmp_path)
    manager = _listener(orchestrator)
    status = await manager.start(ListenerSettings(port=0, auth_token="loop-token"))
    try:
        async with httpx.AsyncClient() as client:
            missing = await client.post(status.url, json={})
            assert missing.status_code == 401
            good = await client.post(
                status.url, json={}, headers={"Authorization": "Bearer loop-token"}
            )
            assert good.status_code != 401
    finally:
        await manager.stop()


async def test_non_loopback_bind_requires_a_token(tmp_path):
    _, _, orchestrator = build_mock_environment(tmp_path)
    manager = _listener(orchestrator)
    with pytest.raises(ListenerConfigError, match="bearer token"):
        await manager.start(ListenerSettings(host="0.0.0.0", port=0))
    assert manager.running is False


async def test_non_loopback_auth_enforced(tmp_path):
    _, _, orchestrator = build_mock_environment(tmp_path)
    manager = _listener(orchestrator)
    status = await manager.start(
        ListenerSettings(host="0.0.0.0", port=0, auth_token="top-secret")
    )
    try:
        assert status.auth_required
        assert status.warnings  # TLS warning for the non-loopback bind
        connect_url = status.url.replace("0.0.0.0", "127.0.0.1")
        async with httpx.AsyncClient() as client:
            missing = await client.post(connect_url, json={})
            assert missing.status_code == 401
            assert missing.headers["www-authenticate"].startswith("Bearer")

            wrong = await client.post(
                connect_url, json={}, headers={"Authorization": "Bearer nope"}
            )
            assert wrong.status_code == 401

            health = await client.get(connect_url.replace("/mcp", "/health"))
            assert health.status_code == 200

        async with mcp_http_client(connect_url, token="top-secret") as mcp_client:
            result = await mcp_client.call_tool("query_subagent", {"prompt": "hi"})
            assert result.is_error is not True
    finally:
        await manager.stop()


async def test_ip_allowlist_enforced(tmp_path):
    _, _, orchestrator = build_mock_environment(tmp_path)
    manager = _listener(orchestrator)
    status = await manager.start(
        ListenerSettings(
            host="0.0.0.0",
            port=0,
            auth_token="token",
            allowed_ips=["192.0.2.0/24"],
        )
    )
    try:
        connect_url = status.url.replace("0.0.0.0", "127.0.0.1")
        async with httpx.AsyncClient() as client:
            blocked = await client.get(
                connect_url.replace("/mcp", "/health"),
                headers={"Authorization": "Bearer token"},
            )
        assert blocked.status_code == 403
        assert "allowlist" in blocked.json()["error"]
    finally:
        await manager.stop()

    allowed = await manager.start(
        ListenerSettings(
            host="0.0.0.0",
            port=0,
            auth_token="token",
            allowed_ips=["127.0.0.0/8"],
        )
    )
    try:
        connect_url = allowed.url.replace("0.0.0.0", "127.0.0.1")
        async with mcp_http_client(connect_url, token="token") as client:
            assert len((await client.list_tools()).tools) == 3
    finally:
        await manager.stop()


async def test_invalid_allowlist_rejected_before_bind(tmp_path):
    _, _, orchestrator = build_mock_environment(tmp_path)
    manager = _listener(orchestrator)
    with pytest.raises(ListenerConfigError, match="Invalid IP allowlist"):
        await manager.start(
            ListenerSettings(host="0.0.0.0", port=0, auth_token="t", allowed_ips=["nope"])
        )


async def test_rebind_without_process_restart(tmp_path):
    _, _, orchestrator = build_mock_environment(tmp_path)
    manager = _listener(orchestrator)
    first = await manager.start(ListenerSettings(port=0))
    try:
        async with mcp_http_client(first.url) as client:
            assert len((await client.list_tools()).tools) == 3

        second = await manager.rebind(ListenerSettings(port=0))
        assert second.running
        assert second.port != first.port

        async with httpx.AsyncClient(timeout=2) as client:
            with pytest.raises(httpx.TransportError):
                await client.get(first.url.replace("/mcp", "/health"))

        async with mcp_http_client(second.url) as client:
            result = await client.call_tool("query_subagent", {"prompt": "after rebind"})
            assert result.is_error is not True
        assert len(orchestrator.registry.records()) == 1
    finally:
        await manager.stop()


async def test_bind_conflict_raises_listener_start_error(tmp_path):
    _, _, orchestrator = build_mock_environment(tmp_path)
    first = _listener(orchestrator)
    status = await first.start(ListenerSettings(port=0))
    second = _listener(orchestrator)
    try:
        with pytest.raises(ListenerStartError, match="Cannot bind"):
            await second.start(ListenerSettings(port=status.port))
        assert second.running is False
        async with mcp_http_client(status.url) as client:
            assert len((await client.list_tools()).tools) == 3
    finally:
        await second.stop()
        await first.stop()


async def test_start_and_stop_are_idempotent(tmp_path):
    _, _, orchestrator = build_mock_environment(tmp_path)
    manager = _listener(orchestrator)
    first = await manager.start(ListenerSettings(port=0))
    second = await manager.start(ListenerSettings(port=0))
    assert second.port == first.port
    await manager.stop()
    await manager.stop()
    assert manager.status().running is False


async def test_restart_without_settings_fails_cleanly(tmp_path):
    _, _, orchestrator = build_mock_environment(tmp_path)
    manager = _listener(orchestrator)
    with pytest.raises(ListenerConfigError, match="never started"):
        await manager.restart()


async def test_tls_warning_is_silenced_when_proxy_terminates_tls(tmp_path):
    _, _, orchestrator = build_mock_environment(tmp_path)
    manager = _listener(orchestrator)
    status = await manager.start(
        ListenerSettings(
            host="0.0.0.0", port=0, auth_token="t", tls_terminated=True
        )
    )
    try:
        assert not any("TLS" in warning for warning in status.warnings)
        assert any("0.0.0.0" in warning for warning in status.warnings)
    finally:
        await manager.stop()


async def test_large_request_body_is_accepted(tmp_path):
    """8 MiB cap covers a 4 MB decoded base64 attachment (spec 5.1)."""
    _, _, orchestrator = build_mock_environment(tmp_path)
    manager = _listener(orchestrator)
    status = await manager.start(ListenerSettings(port=0))
    try:
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "x" * 5_000_000, "version": "1"},
            },
        }
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(
                status.url,
                json=body,
                headers={"Accept": "application/json, text/event-stream"},
            )
        assert response.status_code != 413
    finally:
        await manager.stop()


async def test_cancellation_over_http_settles_registry(tmp_path):
    _, adapter, orchestrator = build_mock_environment(tmp_path)
    adapter.gate = asyncio.Event()
    manager = _listener(orchestrator)
    status = await manager.start(ListenerSettings(port=0))
    try:
        async with mcp_http_client(status.url) as client:
            task = asyncio.create_task(
                client.call_tool("query_subagent", {"prompt": "slow"})
            )
            await asyncio.wait_for(adapter.started.wait(), 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            for _ in range(500):
                records = orchestrator.registry.records()
                if records and records[0].status == "cancelled":
                    break
                await asyncio.sleep(0.01)
            assert orchestrator.registry.records()[0].status == "cancelled"
            assert adapter.aborted
    finally:
        await manager.stop()


async def test_listener_leaves_process_signal_handlers_alone(tmp_path):
    """SP-06 regression: stop/rebind must not clobber the daemon's SIGTERM handler.

    Uvicorn's ``capture_signals`` restores the handlers that existed before
    ``serve()``; without the override, every listener stop would reinstall the
    default SIGTERM action and kill the daemon without a graceful shutdown.
    """
    import signal

    _, _, orchestrator = build_mock_environment(tmp_path)
    manager = _listener(orchestrator)

    def sentinel(signum, frame):  # pragma: no cover - never invoked
        pass

    original = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, sentinel)
    try:
        await manager.start(ListenerSettings(port=0))
        assert signal.getsignal(signal.SIGTERM) is sentinel
        await manager.stop()
        assert signal.getsignal(signal.SIGTERM) is sentinel
        await manager.start(ListenerSettings(port=0))
        await manager.rebind(ListenerSettings(port=0))
        assert signal.getsignal(signal.SIGTERM) is sentinel
        await manager.stop()
        assert signal.getsignal(signal.SIGTERM) is sentinel
    finally:
        signal.signal(signal.SIGTERM, original)
