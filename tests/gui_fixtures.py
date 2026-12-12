"""Helpers for the SP-07 GUI tests: a real Admin API on a background thread.

The control plane is a client of a separate daemon, so its tests talk to a
real loopback admin server (never to mocks of the client). The server runs in
its own thread with its own event loop; tests submit coroutines to that loop
with :meth:`ThreadedAdmin.call`.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import uvicorn

from subagent_mcp.core.events import EventBus, EventType, attach_registry
from subagent_mcp.core.orchestrator import QueryOrchestrator
from subagent_mcp.core.registry import RequestRegistry
from subagent_mcp.core.secrets import MemorySecretStore
from subagent_mcp.core.store import ProfileStore
from subagent_mcp.providers.registry import AdapterPool
from subagent_mcp.schema import ModelInfo, QuerySubagentRequest, TransportKind
from subagent_mcp.transports.admin import AdminAPI
from subagent_mcp.transports.http import ListenerManager
from subagent_mcp.transports.mcp_server import build_mcp_server
from subagent_mcp.transports.runtime import ServerRuntime
from test_orchestrator import MockAdapter, add_profile


class _QuietServer(uvicorn.Server):
    def install_signal_handlers(self) -> None:  # pragma: no cover - trivial
        pass


class ThreadedAdmin:
    """A running admin API plus the objects behind it (loop-affine)."""

    def __init__(self, state: dict[str, Any]) -> None:
        self.state = state
        self.base_url: str = state["base_url"]
        self.loop: asyncio.AbstractEventLoop = state["loop"]
        self.runtime: ServerRuntime = state["runtime"]
        self.adapter: MockAdapter = state["adapter"]
        self.listener: ListenerManager = state["listener"]
        self.bus: EventBus = state["bus"]
        self._published = 0

    def call(self, factory: Callable[[], Any], timeout: float = 15.0) -> Any:
        """Run ``factory()`` (returning a coroutine) on the server loop."""
        future = asyncio.run_coroutine_threadsafe(factory(), self.loop)
        return future.result(timeout)

    def run_query(self, prompt: str = "hello", *, transport: Any = None, **kwargs: Any) -> Any:
        return self.call(
            lambda: self.runtime.orchestrator.query(
                QuerySubagentRequest(prompt=prompt, **kwargs), transport=transport
            )
        )

    def start_query(self, prompt: str = "slow", *, transport: Any = None, **kwargs: Any) -> Any:
        """Schedule a query without waiting; returns the concurrent future."""
        return asyncio.run_coroutine_threadsafe(
            self.runtime.orchestrator.query(
                QuerySubagentRequest(prompt=prompt, **kwargs), transport=transport
            ),
            self.loop,
        )

    def set_gate(self, gate: asyncio.Event | None) -> None:
        def _set() -> None:
            self.adapter.gate = gate

        self.loop.call_soon_threadsafe(_set)

    def publish(self, count: int, event_type: EventType = EventType.QUERY_STARTED) -> None:
        """Publish *count* synthetic events from the server loop (burst tests)."""
        start = self._published
        self._published += count

        def _publish() -> None:
            for index in range(start, start + count):
                self.bus.publish(
                    event_type,
                    {
                        "request_id": f"burst-{index:04d}",
                        "profile_id": "work",
                        "transport": "http",
                        "status": "queued",
                        "started_at": time.time(),
                    },
                )

        self.loop.call_soon_threadsafe(_publish)

    def stop(self) -> None:
        self.loop.call_soon_threadsafe(setattr, self.state["server"], "should_exit", True)


async def _serve(state: dict[str, Any], ready: threading.Event, options: dict[str, Any]) -> None:
    store = ProfileStore(config_dir=options["tmp_path"] / "config")
    add_profile(store, "work", active=True)
    add_profile(store, "backup", active=False)
    adapter = MockAdapter(models=[ModelInfo(id="mock-large"), ModelInfo(id="mock-small")])
    registry = RequestRegistry()
    bus = EventBus()
    detach = attach_registry(bus, registry)
    orchestrator = QueryOrchestrator(
        store,
        adapter_factory=lambda profile: adapter,
        registry=registry,
        secret_store=MemorySecretStore(),
    )
    runtime = ServerRuntime(
        store=store,
        secrets=MemorySecretStore(),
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
        admin_token=options["admin_token"],
        heartbeat_sec=0.1,
        event_buffer=options["event_buffer"],
    )
    config = uvicorn.Config(
        api.build_app(),
        host="127.0.0.1",
        port=0,
        log_level="critical",
        lifespan="on",
        access_log=False,
        timeout_graceful_shutdown=2,
    )
    server = _QuietServer(config)
    task = asyncio.create_task(server.serve())
    try:
        for _ in range(500):
            if server.started:
                break
            await asyncio.sleep(0.01)
        else:
            raise RuntimeError("admin server did not start")
        port = server.servers[0].sockets[0].getsockname()[1]
        api.admin_url = f"http://127.0.0.1:{port}"
        state.update(
            base_url=api.admin_url,
            loop=asyncio.get_running_loop(),
            runtime=runtime,
            adapter=adapter,
            listener=listener,
            bus=bus,
            server=server,
        )
        ready.set()
        await task
    finally:
        with contextlib.suppress(Exception):
            await listener.stop()
        with contextlib.suppress(Exception):
            await runtime.aclose()


@contextlib.contextmanager
def admin_server(
    tmp_path: Any, *, admin_token: str | None = None, event_buffer: int = 256
) -> Iterator[ThreadedAdmin]:
    """Run the SP-06 admin app on 127.0.0.1:0 in a dedicated thread."""
    state: dict[str, Any] = {}
    ready = threading.Event()
    options = {
        "tmp_path": tmp_path,
        "admin_token": admin_token,
        "event_buffer": event_buffer,
    }
    failure: list[BaseException] = []

    def run() -> None:
        try:
            asyncio.run(_serve(state, ready, options))
        except BaseException as exc:  # noqa: BLE001 - re-raised in the test thread
            failure.append(exc)
            ready.set()

    thread = threading.Thread(target=run, name="admin-server", daemon=True)
    thread.start()
    try:
        if not ready.wait(20):
            raise RuntimeError("admin server thread did not become ready")
        if failure:
            raise failure[0]
        admin = ThreadedAdmin(state)
        yield admin
    finally:
        if "server" in state:
            admin = ThreadedAdmin(state)
            admin.stop()
        thread.join(15)
        if failure and not ready.is_set():
            raise failure[0]


__all__ = ["ThreadedAdmin", "admin_server"]
