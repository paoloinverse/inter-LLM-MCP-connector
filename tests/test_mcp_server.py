"""SP-04 MCP server tests: an in-memory ``mcp.Client`` drives the low-level
server against mock adapters — tool shapes, structured content, resource
reads, cancellation mid-flight and concurrency (no sockets, no network).
"""

from __future__ import annotations

import asyncio
import base64 as b64
import json

import pytest
from mcp import Client
from mcp.shared.exceptions import MCPError
from mcp.types import (
    BlobResourceContents,
    CallToolResult,
    ImageContent,
    ResourceLink,
    TextContent,
    TextResourceContents,
)

from subagent_mcp.core.artifacts import ArtifactSink
from subagent_mcp.core.orchestrator import QueryOrchestrator
from subagent_mcp.core.registry import RequestStatus
from subagent_mcp.core.store import ProfileStore
from subagent_mcp.schema import (
    MediaBlock,
    ModelInfo,
    NormalizedResponse,
    QuerySubagentRequest,
    QuerySubagentResponse,
    TextBlock,
    Usage,
)
from subagent_mcp.transports.mcp_server import build_mcp_server
from test_orchestrator import MockAdapter, PNG_BYTES, add_profile


@pytest.fixture
def mcp_env(tmp_path):
    store = ProfileStore(config_dir=tmp_path / "config")
    add_profile(store, "work", active=True)
    adapter = MockAdapter()
    sink = ArtifactSink(output_dir=tmp_path / "outputs", inline_threshold_bytes=1024)
    orch = QueryOrchestrator(store, adapter_factory=lambda p: adapter, sink=sink)
    server = build_mcp_server(orch, sink=sink)
    return store, sink, adapter, orch, server


async def test_list_tools_exposes_kernel_schemas(mcp_env):
    _, _, _, _, server = mcp_env
    async with Client(server, raise_exceptions=True) as client:
        tools = (await client.list_tools()).tools
    assert [t.name for t in tools] == ["query_subagent", "list_profiles", "list_models"]
    query = next(t for t in tools if t.name == "query_subagent")
    assert query.input_schema == QuerySubagentRequest.model_json_schema()
    assert query.output_schema == QuerySubagentResponse.model_json_schema()
    profiles = next(t for t in tools if t.name == "list_profiles")
    assert profiles.input_schema["properties"] == {}


async def test_list_profiles_tool(mcp_env):
    _, _, _, _, server = mcp_env
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("list_profiles", {})
    assert result.is_error is not True
    dump = result.structured_content
    assert dump["active"] == "work"
    assert [p["id"] for p in dump["profiles"]] == ["work"]
    assert dump["profiles"][0]["provider"] == "openai"
    assert "capabilities" in dump["profiles"][0]
    assert isinstance(result.content[0], TextContent)


async def test_list_models_tool(mcp_env):
    _, _, adapter, _, server = mcp_env
    adapter.models = [ModelInfo(id="gpt-5")]
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("list_models", {})
    assert result.structured_content["provider"] == "openai"
    assert result.structured_content["models"][0]["id"] == "gpt-5"


async def test_query_subagent_happy_path(mcp_env):
    _, _, adapter, orch, server = mcp_env
    adapter.response = NormalizedResponse(
        content=[TextBlock(text="hello")], usage=Usage(input_tokens=1, output_tokens=2)
    )
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("query_subagent", {"prompt": "hi"})
    assert result.is_error is not True
    assert isinstance(result.content[0], TextContent)
    assert result.content[0].text == "hello"
    dump = result.structured_content
    assert dump["content"] == [{"type": "text", "text": "hello"}]
    md = dump["metadata"]
    assert md["profile"] == "work" and md["model_used"]
    assert md["usage"]["input_tokens"] == 1
    assert any(r.request_id == md["request_id"] for r in orch.registry.records())


async def test_query_bad_arguments_is_error_result(mcp_env):
    _, _, _, _, server = mcp_env
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("query_subagent", {"nopromt": "x"})
    assert result.is_error is True
    assert "prompt" in result.content[0].text


async def test_query_unknown_profile_is_error_result(mcp_env):
    _, _, _, _, server = mcp_env
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "query_subagent", {"prompt": "hi", "profile": "ghost"}
        )
    assert result.is_error is True
    assert "ghost" in result.content[0].text


async def test_unknown_tool_is_error_result(mcp_env):
    _, _, _, _, server = mcp_env
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("no_such_tool", {})
    assert result.is_error is True
    assert "no_such_tool" in result.content[0].text


async def test_image_media_renders_as_image_content(mcp_env):
    _, _, adapter, _, server = mcp_env
    adapter.response = NormalizedResponse(
        content=[MediaBlock(mime_type="image/png",
                            data=b64.b64encode(PNG_BYTES).decode(), filename="pic.png")],
    )
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("query_subagent", {"prompt": "draw"})
    assert isinstance(result.content[0], ImageContent)
    assert result.content[0].mime_type == "image/png"
    assert result.structured_content["metadata"]["saved_files"][0]["uri"].startswith(
        "subagent://outputs/"
    )


async def test_oversize_media_renders_as_resource_link(mcp_env, tmp_path):
    _, _, adapter, orch, server = mcp_env
    # a second server with a tiny inline threshold
    tiny_sink = ArtifactSink(output_dir=tmp_path / "tiny", inline_threshold_bytes=4)
    tiny_orch = QueryOrchestrator(
        orch._store, adapter_factory=lambda p: adapter, sink=tiny_sink
    )
    tiny_server = build_mcp_server(tiny_orch, sink=tiny_sink)
    adapter.response = NormalizedResponse(
        content=[MediaBlock(mime_type="image/png",
                            data=b64.b64encode(PNG_BYTES).decode(), filename="pic.png")],
    )
    async with Client(tiny_server, raise_exceptions=True) as client:
        result = await client.call_tool("query_subagent", {"prompt": "draw"})
    link = result.content[0]
    assert isinstance(link, ResourceLink)
    assert link.uri.startswith("subagent://outputs/")


async def test_read_resource_blob_and_text(mcp_env):
    _, sink, adapter, orch, server = mcp_env
    adapter.response = NormalizedResponse(
        content=[
            MediaBlock(mime_type="image/png",
                       data=b64.b64encode(PNG_BYTES).decode(), filename="pic.png"),
            MediaBlock(mime_type="text/plain", data=b64.b64encode(b"hi").decode(),
                       filename="note.txt"),
        ],
    )
    async with Client(server, raise_exceptions=True) as client:
        first = await client.call_tool("query_subagent", {"prompt": "draw"})
        uri = first.structured_content["metadata"]["saved_files"][0]["uri"]
        note_uri = first.structured_content["metadata"]["saved_files"][1]["uri"]
        blob = await client.read_resource(uri)
        text = await client.read_resource(note_uri)
    assert isinstance(blob.contents[0], BlobResourceContents)
    assert b64.b64decode(blob.contents[0].blob) == PNG_BYTES
    assert blob.contents[0].mime_type == "image/png"
    assert isinstance(text.contents[0], TextResourceContents)
    assert text.contents[0].text == "hi"


async def test_read_resource_traversal_and_unknown_rejected(mcp_env):
    _, _, _, _, server = mcp_env
    async with Client(server, raise_exceptions=True) as client:
        with pytest.raises(MCPError):
            await client.read_resource("subagent://outputs/../secrets")
        with pytest.raises(MCPError):
            await client.read_resource("subagent://evil/x/y")
        with pytest.raises(MCPError):
            await client.read_resource("subagent://outputs/nope/nope.txt")


async def test_resource_templates_and_empty_resources(mcp_env):
    _, _, _, _, server = mcp_env
    async with Client(server, raise_exceptions=True) as client:
        templates = (await client.list_resource_templates()).resource_templates
        resources = await client.list_resources()
    assert len(templates) == 1
    assert templates[0].uri_template == "subagent://outputs/{request_id}/{filename}"
    assert resources.resources == []


# ---------------------------------------------------------------------------
# cancellation & concurrency over the wire (spec 6.1)
# ---------------------------------------------------------------------------


async def test_client_cancel_mid_flight_aborts_upstream(mcp_env):
    _, _, adapter, orch, server = mcp_env
    adapter.gate = asyncio.Event()  # complete() parks until cancelled
    async with Client(server, raise_exceptions=True) as client:
        task = asyncio.create_task(client.call_tool("query_subagent", {"prompt": "hi"}))
        await asyncio.wait_for(adapter.started.wait(), timeout=5)
        # exactly one request is live in the registry while it runs
        running = [r for r in orch.registry.records()
                   if r.status in (RequestStatus.QUEUED, RequestStatus.RUNNING)]
        assert len(running) == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert adapter.aborted is True  # CancelledError reached the adapter
    record = orch.registry.records()[0]
    assert record.status is RequestStatus.CANCELLED


async def test_concurrent_calls_respect_semaphore(mcp_env, tmp_path):
    store, _, adapter, orch, server = mcp_env
    profile = store.get_profile("work")
    profile.connection.max_concurrency = 2
    store.save_profile(profile)
    adapter.delay = 0.02
    adapter.peak_in_flight = 0
    async with Client(server, raise_exceptions=True) as client:
        results = await asyncio.gather(*[
            client.call_tool("query_subagent", {"prompt": f"p{i}"}) for i in range(8)
        ])
    assert all(not r.is_error for r in results)
    assert adapter.peak_in_flight <= 2
    assert adapter.peak_in_flight >= 1
    records = orch.registry.records()
    assert len(records) == 8
    assert all(r.status is RequestStatus.COMPLETED for r in records)
