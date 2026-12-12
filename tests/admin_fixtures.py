"""Shared helpers for SP-06 admin API + SSE tests (real sockets, no network)."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from types import SimpleNamespace

import httpx

from subagent_mcp.core.artifacts import ArtifactSink
from subagent_mcp.core.events import EventBus, attach_registry
from subagent_mcp.core.orchestrator import QueryOrchestrator
from subagent_mcp.core.registry import RequestRegistry
from subagent_mcp.core.secrets import MemorySecretStore
from subagent_mcp.core.store import ProfileStore
from subagent_mcp.providers.registry import AdapterPool
from subagent_mcp.schema import TransportKind
from subagent_mcp.transports.admin import AdminAPI
from subagent_mcp.transports.http import ListenerManager
from subagent_mcp.transports.mcp_server import build_mcp_server
from subagent_mcp.transports.runtime import ServerRuntime
from test_orchestrator import MockAdapter, add_profile
from transport_fixtures import serve_app


@contextlib.asynccontextmanager
async def admin_environment(
    tmp_path,
    *,
    admin_token: str | None = None,
    heartbeat_sec: float = 0.05,
    event_buffer: int = 256,
    profile_id: str = "work",
    active: bool = True,
    sink: ArtifactSink | None = None,
) -> AsyncIterator[SimpleNamespace]:
    """Run the Admin API on 127.0.0.1:0 against a mock-adapter runtime.

    Yields a namespace with ``client`` (httpx), ``api``, ``runtime``,
    ``store``, ``adapter``, ``secrets``, ``listener`` and ``base_url``.
    ``sink=None`` leaves the artifact sink lazily built from ``state.json``
    (so File-I/O policy edits take effect).
    """
    store = ProfileStore(config_dir=tmp_path / "config")
    add_profile(store, profile_id, active=active)
    adapter = MockAdapter()
    secrets = MemorySecretStore()
    registry = RequestRegistry()
    bus = EventBus()
    detach = attach_registry(bus, registry)
    orchestrator = QueryOrchestrator(
        store,
        adapter_factory=lambda profile: adapter,
        sink=sink,
        registry=registry,
        secret_store=secrets,
    )
    runtime = ServerRuntime(
        store=store,
        secrets=secrets,
        pool=AdapterPool(),
        registry=registry,
        orchestrator=orchestrator,
        bus=bus,
        _detach_bus=detach,
    )
    listener = ListenerManager(
        build_mcp_server(orchestrator, transport=TransportKind.HTTP), log_level="critical"
    )
    api = AdminAPI(
        runtime,
        listener=listener,
        admin_token=admin_token,
        heartbeat_sec=heartbeat_sec,
        event_buffer=event_buffer,
    )
    try:
        async with serve_app(api.build_app()) as base_url:
            api.admin_url = base_url
            async with httpx.AsyncClient(base_url=base_url, timeout=15.0) as client:
                yield SimpleNamespace(
                    client=client,
                    api=api,
                    runtime=runtime,
                    store=store,
                    adapter=adapter,
                    secrets=secrets,
                    listener=listener,
                    orchestrator=orchestrator,
                    base_url=base_url,
                )
    finally:
        await listener.stop()
        await runtime.aclose()


class SSEStream:
    """Tiny SSE parser over an ``httpx`` streaming response."""

    def __init__(self, response: httpx.Response) -> None:
        self.response = response
        self._lines = response.aiter_lines()

    async def _next_frame(self) -> dict:
        frame: dict = {}
        while True:
            try:
                line = await self._lines.__anext__()
            except StopAsyncIteration:
                raise AssertionError("SSE stream ended before a complete frame") from None
            if line.startswith(":"):  # comment / keep-alive
                continue
            if not line:
                if frame:
                    return frame
                continue
            field, _, value = line.partition(":")
            frame[field] = value.lstrip(" ")

    async def next_frame(self, timeout: float = 5.0) -> dict:
        """Next complete frame: ``{"id"?: str, "event": str, "data": dict}``."""
        frame = await asyncio.wait_for(self._next_frame(), timeout)
        frame["data"] = json.loads(frame["data"])
        return frame

    async def next_event(self, timeout: float = 5.0) -> dict:
        """Next frame that is not a comment; returns event + parsed data."""
        return await self.next_frame(timeout=timeout)

    async def collect(self, count: int, timeout: float = 5.0) -> list[dict]:
        return [await self.next_event(timeout=timeout) for _ in range(count)]

    async def next_line(self, timeout: float = 5.0) -> str:
        """Next raw line (comments included) - used to observe keep-alive pings."""
        return await asyncio.wait_for(self._lines.__anext__(), timeout)

    async def next_of_type(self, event_type: str, timeout: float = 5.0) -> dict:
        """Skip frames until one of *event_type* arrives (asserts on timeout)."""
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise AssertionError(f"no {event_type!r} event within {timeout}s")
            frame = await self.next_event(timeout=remaining)
            if frame.get("event") == event_type:
                return frame


@contextlib.asynccontextmanager
async def sse_stream(
    client: httpx.AsyncClient,
    *,
    path: str = "/events",
    headers: dict[str, str] | None = None,
) -> AsyncIterator[SSEStream]:
    """Open the SSE endpoint and yield a parser; asserts the 200 + content type."""
    async with client.stream("GET", path, headers=headers or {}) as response:
        assert response.status_code == 200, await response.aread()
        assert response.headers["content-type"].startswith("text/event-stream")
        yield SSEStream(response)
