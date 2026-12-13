"""Assemble the daemon/standalone object graph (SP-05, extended by SP-06).

Both ``subagent-mcp --daemon`` (HTTP listener + admin API) and
``subagent-mcp --stdio --mode standalone`` need the same SP-01 store, SP-02
adapter pool and SP-04 orchestrator. Building them here keeps the CLI thin and
gives SP-06's admin API one construction path to reuse.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from ..core.events import EventBus, attach_registry
from ..core.orchestrator import AdapterFactory, QueryOrchestrator
from ..core.registry import RequestRegistry
from ..core.secrets import SecretStore, create_secret_store
from ..core.store import ProfileStore
from ..providers.registry import AdapterPool


@dataclass
class ServerRuntime:
    """Everything a serving process needs, plus a clean shutdown hook.

    ``bus`` is the SP-06 telemetry hub; it is wired to ``registry`` at build
    time, so every query transition is already visible to SSE subscribers
    before the admin API is started.
    """

    store: ProfileStore
    secrets: SecretStore | None
    pool: AdapterPool
    registry: RequestRegistry
    orchestrator: QueryOrchestrator
    bus: EventBus = field(default_factory=EventBus)
    _detach_bus: Callable[[], None] | None = None

    async def aclose(self) -> None:
        """Detach telemetry, close subscribers and pooled clients (idempotent)."""
        if self._detach_bus is not None:
            self._detach_bus()
            self._detach_bus = None
        await self.bus.aclose()
        await self.pool.aclose_all()


def build_runtime(
    config_dir: str | None = None,
    *,
    secret_store: SecretStore | None = None,
    default_profile_id: str | None = None,
    registry: RequestRegistry | None = None,
    adapter_factory: AdapterFactory | None = None,
    pool: AdapterPool | None = None,
    bus: EventBus | None = None,
) -> ServerRuntime:
    """Build a serving runtime rooted at *config_dir*.

    ``secret_store=None`` probes the OS keyring (SP-01's loud behavior); pass
    an explicit store in tests. ``adapter_factory`` is the SP-04 test seam.
    """
    store = ProfileStore(config_dir)
    secrets = secret_store if secret_store is not None else create_secret_store()
    adapter_pool = pool or AdapterPool()
    request_registry = registry or RequestRegistry()
    event_bus = bus or EventBus()
    orchestrator = QueryOrchestrator(
        store,
        pool=adapter_pool,
        secret_store=secrets,
        adapter_factory=adapter_factory,
        registry=request_registry,
        default_profile_id=default_profile_id,
    )
    detach_bus = attach_registry(event_bus, request_registry)
    return ServerRuntime(
        store=store,
        secrets=secrets,
        pool=adapter_pool,
        registry=request_registry,
        orchestrator=orchestrator,
        bus=event_bus,
        _detach_bus=detach_bus,
    )
