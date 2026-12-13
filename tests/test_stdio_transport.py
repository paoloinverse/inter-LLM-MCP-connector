"""SP-05 STDIO shim (spec 6.3): proxy mode, standalone mode, subprocess smoke."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from mcp import Client, StdioServerParameters

from provider_fixtures import make_profile
from subagent_mcp.core.errors import StdioTransportError
from subagent_mcp.core.store import ProfileStore
from subagent_mcp.schema import TransportKind
from subagent_mcp.transports.http import ListenerManager, ListenerSettings
from subagent_mcp.transports.mcp_server import build_mcp_server
from subagent_mcp.transports.stdio import (
    build_proxy_server,
    health_url,
    normalize_mcp_url,
    probe_daemon,
    run_proxy,
)
from test_orchestrator import add_profile
from transport_fixtures import (
    build_mock_environment,
    mcp_http_client,
    openai_chat_app,
    serve_app,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, "http://127.0.0.1:8765/mcp"),
        ("127.0.0.1:9000", "http://127.0.0.1:9000/mcp"),
        ("http://host:1", "http://host:1/mcp"),
        ("https://host:2/custom/", "https://host:2/custom"),
    ],
)
def test_normalize_mcp_url(raw, expected):
    assert normalize_mcp_url(raw) == expected


def test_health_url_derives_origin():
    assert health_url("http://127.0.0.1:8765/mcp") == "http://127.0.0.1:8765/health"


async def test_proxy_forwards_tools_and_daemon_registry_sees_query(tmp_path):
    store, adapter, orchestrator = build_mock_environment(tmp_path)
    server = build_mcp_server(orchestrator, transport=TransportKind.HTTP)
    manager = ListenerManager(server, log_level="critical")
    status = await manager.start(ListenerSettings(port=0))
    try:
        assert await probe_daemon(status.url)

        async with mcp_http_client(status.url) as upstream:
            proxy = build_proxy_server(upstream)
            async with Client(proxy, raise_exceptions=True) as client:
                tools = (await client.list_tools()).tools
                assert [tool.name for tool in tools] == [
                    "query_subagent",
                    "list_profiles",
                    "list_models",
                ]
                templates = (await client.list_resource_templates()).resource_templates
                assert templates[0].uri_template == "subagent://outputs/{request_id}/{filename}"

                result = await client.call_tool(
                    "query_subagent", {"prompt": "through the proxy"}
                )
                assert result.is_error is not True
                assert result.structured_content["metadata"]["profile"] == "work"

        records = orchestrator.registry.records()
        assert len(records) == 1
        assert records[0].transport is TransportKind.HTTP
        assert records[0].status == "completed"
        assert adapter.requests[0].prompt == "through the proxy"
    finally:
        await manager.stop()


async def test_proxy_pins_default_profile(tmp_path):
    store, adapter, orchestrator = build_mock_environment(tmp_path)
    add_profile(store, "other", provider="openai")
    server = build_mcp_server(orchestrator, transport=TransportKind.HTTP)
    manager = ListenerManager(server, log_level="critical")
    status = await manager.start(ListenerSettings(port=0))
    try:
        async with mcp_http_client(status.url) as upstream:
            proxy = build_proxy_server(upstream, default_profile="other")
            async with Client(proxy, raise_exceptions=True) as client:
                await client.call_tool("query_subagent", {"prompt": "pinned"})
                explicit = await client.call_tool(
                    "query_subagent", {"prompt": "explicit", "profile": "work"}
                )
        assert adapter.requests[0].profile_id == "other"
        assert adapter.requests[1].profile_id == "work"
        assert explicit.is_error is not True
    finally:
        await manager.stop()


async def test_run_proxy_reports_unreachable_daemon():
    with pytest.raises(StdioTransportError, match="No subagent-mcp daemon"):
        await run_proxy("http://127.0.0.1:1/mcp", probe=True)


async def test_stdio_proxy_subprocess_smoke(tmp_path):
    store, adapter, orchestrator = build_mock_environment(tmp_path)
    server = build_mcp_server(orchestrator, transport=TransportKind.HTTP)
    manager = ListenerManager(server, log_level="critical")
    status = await manager.start(
        ListenerSettings(port=0, auth_token="proxy-token")
    )
    try:
        params = StdioServerParameters(
            command=sys.executable,
            args=[
                "-m",
                "subagent_mcp",
                "--stdio",
                "--mode",
                "proxy",
                "--url",
                status.url,
                "--token",
                "proxy-token",
                "--config-dir",
                str(tmp_path / "config"),
            ],
            cwd=str(REPO_ROOT),
        )
        async with Client(params, raise_exceptions=True) as client:
            tools = (await client.list_tools()).tools
            assert [tool.name for tool in tools] == [
                "query_subagent",
                "list_profiles",
                "list_models",
            ]
            result = await client.call_tool(
                "query_subagent", {"prompt": "subprocess proxy"}
            )
            assert result.is_error is not True

        records = orchestrator.registry.records()
        assert len(records) == 1
        assert records[0].status == "completed"
        assert adapter.requests[0].prompt == "subprocess proxy"
    finally:
        await manager.stop()


async def test_stdio_standalone_subprocess_smoke(tmp_path):
    async with serve_app(openai_chat_app()) as base_url:
        config_dir = tmp_path / "config"
        store = ProfileStore(config_dir)
        store.save_profile(
            make_profile(
                "openai_compat",
                profile_id="local",
                base_url=f"{base_url}/v1",
                model="local-model",
            )
        )
        store.save_profile(
            make_profile(
                "openai_compat",
                profile_id="other",
                base_url=f"{base_url}/v1",
                model="local-model",
            )
        )
        store.set_active_profile("other")  # the --profile pin must win

        keyring_dir = tmp_path / "keyring"
        keyring_dir.mkdir()
        (keyring_dir / "fake_keyring_backend.py").write_text(
            (Path(__file__).parent / "fake_keyring_backend.py").read_text()
        )

        params = StdioServerParameters(
            command=sys.executable,
            args=[
                "-m",
                "subagent_mcp",
                "--stdio",
                "--mode",
                "standalone",
                "--profile",
                "local",
                "--config-dir",
                str(config_dir),
            ],
            cwd=str(REPO_ROOT),
            env={
                "PYTHONPATH": str(keyring_dir),
                "PYTHON_KEYRING_BACKEND": "fake_keyring_backend.FakeKeyring",
                "FAKE_KEYRING_PASSWORD": "sk-test-key",
            },
        )
        async with Client(params, raise_exceptions=True) as client:
            tools = (await client.list_tools()).tools
            assert [tool.name for tool in tools] == [
                "query_subagent",
                "list_profiles",
                "list_models",
            ]
            profiles = await client.call_tool("list_profiles", {})
            assert profiles.structured_content["profiles"][0]["id"] == "local"
            assert profiles.structured_content["active"] == "local"

            result = await client.call_tool(
                "query_subagent", {"prompt": "standalone query"}
            )
            assert result.is_error is not True
            assert result.structured_content["metadata"]["profile"] == "local"
            assert result.structured_content["metadata"]["usage"]["input_tokens"] == 3
            assert result.content[0].text == "hello from mock upstream"
