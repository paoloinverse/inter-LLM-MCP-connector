"""Assemble the daemon/standalone object graph (SP-05).

Both ``subagent-mcp --daemon`` (HTTP listener) and ``subagent-mcp --stdio
--mode standalone`` need the same SP-01 store, SP-02 adapter pool and SP-04
orchestrator. Building them here keeps the CLI thin and gives SP-06's admin
API one construction path to reuse.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..core.orchestrator import AdapterFactory, QueryOrchestrator
from ..core.registry import RequestRegistry
from ..core.secrets import SecretStore, create_secret_store
from ..core.store import ProfileStore
from ..providers.registry import AdapterPool


@dataclass
class ServerRuntime:
    """Everything a serving process needs, plus a clean shutdown hook."""

    store: ProfileStore
    secrets: SecretStore | None
    pool: AdapterPool
    registry: RequestRegistry
    orchestrator: QueryOrchestrator

    async def aclose(self) -> None:
        """Close pooled provider clients (idempotent)."""
        await self.pool.aclose_all()


def build_runtime(
    config_dir: str | None = None,
    *,
    secret_store: SecretStore | None = None,
    default_profile_id: str | None = None,
    registry: RequestRegistry | None = None,
    adapter_factory: AdapterFactory | None = None,
    pool: AdapterPool | None = None,
) -> ServerRuntime:
    """Build a serving runtime rooted at *config_dir*.

    ``secret_store=None`` probes the OS keyring (SP-01's loud behavior); pass
    an explicit store in tests. ``adapter_factory`` is the SP-04 test seam.
    """
    store = ProfileStore(config_dir)
    secrets = secret_store if secret_store is not None else create_secret_store()
    adapter_pool = pool or AdapterPool()
    request_registry = registry or RequestRegistry()
    orchestrator = QueryOrchestrator(
        store,
        pool=adapter_pool,
        secret_store=secrets,
        adapter_factory=adapter_factory,
        registry=request_registry,
        default_profile_id=default_profile_id,
    )
    return ServerRuntime(
        store=store,
        secrets=secrets,
        pool=adapter_pool,
        registry=request_registry,
        orchestrator=orchestrator,
    )
