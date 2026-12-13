"""Programmatic Streamable HTTP listener (SP-05, spec sections 6.2 and 9).

One :class:`ListenerManager` owns a Uvicorn server and an MCP
``StreamableHTTPSessionManager`` for a single bind configuration, and supports
idempotent ``start`` / ``stop`` / ``rebind`` at runtime. SP-06's admin API and
the ``subagent-mcp --daemon`` CLI share this implementation; the PySide6 GUI
(SP-07) drives it through the admin API.

Design notes
------------
* The MCP SDK's session manager cannot be reused after its ``run()`` context
  exits, so every (re)bind builds a fresh manager and Starlette app around the
  same low-level ``Server`` (whose handlers are stateless).
* Uvicorn installs process-wide signal handlers in ``serve()``; the daemon
  owns signal handling, so :class:`QuietUvicornServer` disables them.
* Port ``0`` is supported (the OS picks a port); ``status().port`` reports the
  actual bound port, which keeps tests and ephemeral daemons simple.
* Security (spec 6.2) is enforced by :class:`BearerAuthMiddleware`: a
  non-loopback bind without a token is refused outright, never served open.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Iterator
from typing import Any

import uvicorn
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .. import __version__
from ..core.errors import ListenerConfigError, ListenerStartError
from .interfaces import is_loopback_host, is_wildcard_host, validate_bind_host
from .security import BearerAuthMiddleware, parse_allowed_networks

logger = logging.getLogger(__name__)

DEFAULT_HTTP_HOST = "127.0.0.1"
DEFAULT_HTTP_PORT = 8765
DEFAULT_MCP_PATH = "/mcp"
HEALTH_PATH = "/health"


class ListenerSettings(BaseModel):
    """One bind configuration (spec 6.2).

    ``auth_token=None`` is only legal for loopback binds; ``port=0`` asks the
    OS for an ephemeral port. ``tls_terminated`` records that a reverse proxy
    terminates TLS in front of the listener, which silences the status warning
    (TLS is never done in-app).
    """

    model_config = ConfigDict(extra="forbid")

    host: str = Field(default=DEFAULT_HTTP_HOST, description="Bind address (IP literal).")
    port: int = Field(default=DEFAULT_HTTP_PORT, ge=0, le=65535)
    auth_token: str | None = Field(
        default=None, description="Bearer token; mandatory for non-loopback binds."
    )
    allowed_ips: list[str] = Field(
        default_factory=list, description="Optional IP/CIDR allowlist (empty = allow all)."
    )
    tls_terminated: bool = Field(
        default=False, description="True when a reverse proxy terminates TLS in front."
    )
    max_request_body_size: int = Field(
        default=8 * 1024 * 1024,
        gt=0,
        description=(
            "Maximum MCP request body in bytes. 8 MiB covers a 4 MB decoded inline "
            "base64 attachment (spec 5.1) plus JSON overhead."
        ),
    )
    path: str = Field(default=DEFAULT_MCP_PATH, description="MCP endpoint path.")

    @field_validator("host")
    @classmethod
    def _validate_host(cls, value: str) -> str:
        return validate_bind_host(value)

    @field_validator("auth_token")
    @classmethod
    def _blank_token_is_none(cls, value: str | None) -> str | None:
        token = (value or "").strip()
        return token or None

    @field_validator("path")
    @classmethod
    def _validate_path(cls, value: str) -> str:
        path = value.strip()
        if not path.startswith("/") or "?" in path or "#" in path:
            raise ValueError("MCP path must start with '/' and contain no query or fragment")
        return path.rstrip("/") or "/"


class ListenerStatus(BaseModel):
    """Snapshot for ``--daemon`` output, SP-06 ``GET /status`` and the GUI."""

    running: bool
    host: str | None = None
    port: int | None = None
    path: str = DEFAULT_MCP_PATH
    url: str | None = None
    auth_required: bool = False
    auth_token: str | None = Field(
        default=None, description="Local control-plane view of the token; never log it."
    )
    allowed_ips: list[str] = Field(default_factory=list)
    tls_terminated: bool = False
    warnings: list[str] = Field(default_factory=list)


def format_url(host: str, port: int, path: str) -> str:
    """``http://host:port/path`` with IPv6 brackets (no TLS in-app)."""
    display = f"[{host}]" if ":" in host and not host.startswith("[") else host
    return f"http://{display}:{port}{path}"


class _MCPEndpoint:
    """Raw-ASGI endpoint handing the scope to the SDK session manager."""

    def __init__(self, session_manager: StreamableHTTPSessionManager) -> None:
        self._session_manager = session_manager

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        await self._session_manager.handle_request(scope, receive, send)


class QuietUvicornServer(uvicorn.Server):
    """Uvicorn server that leaves process signals to the daemon.

    Shared by the MCP listener (SP-05) and the Admin API server (SP-06).
    """

    def install_signal_handlers(self) -> None:  # pragma: no cover - trivial
        pass

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        """Never install, restore or re-raise process signals.

        Uvicorn's default implementation swaps ``SIGINT``/``SIGTERM`` for
        ``handle_exit`` and restores whatever handlers existed before
        ``serve()`` - which clobbers the daemon's own asyncio handlers every
        time the listener is stopped or rebound at runtime (SP-06's admin
        API does that routinely), turning a graceful shutdown into SIGTERM's
        default kill.
        """
        yield

    async def startup(self, sockets: list[Any] | None = None) -> None:
        # Uvicorn calls sys.exit() on a bind/lifespan failure. Inside a task a
        # SystemExit escapes the event loop and kills the process, so turn it
        # into a normal exception the manager can report and recover from.
        try:
            await super().startup(sockets)
        except SystemExit as exc:
            raise ListenerStartError(
                f"Uvicorn startup failed (exit code {exc.code})"
            ) from None


class ListenerManager:
    """Start/stop/rebind the Streamable HTTP listener on demand.

    All mutating operations are serialized by an internal lock and are
    idempotent: starting an already-running listener with the same settings
    returns the current status, stopping a stopped listener is a no-op.
    """

    def __init__(
        self,
        server: Server,
        *,
        log_level: str = "warning",
        startup_timeout: float = 10.0,
        shutdown_timeout: float = 10.0,
    ) -> None:
        self._server = server
        self._log_level = log_level
        self._startup_timeout = startup_timeout
        self._shutdown_timeout = shutdown_timeout
        self._settings: ListenerSettings | None = None
        self._uvicorn: QuietUvicornServer | None = None
        self._task: asyncio.Task[None] | None = None
        self._session_manager: StreamableHTTPSessionManager | None = None
        self._bound_port: int | None = None
        self._lock = asyncio.Lock()

    # -- introspection ---------------------------------------------------------

    @property
    def running(self) -> bool:
        return (
            self._uvicorn is not None
            and self._uvicorn.started
            and self._task is not None
            and not self._task.done()
        )

    @property
    def settings(self) -> ListenerSettings | None:
        return self._settings

    def status(self) -> ListenerStatus:
        """Current listener state (safe to serialize; contains the token)."""
        if not self.running or self._settings is None:
            return ListenerStatus(running=False, path=DEFAULT_MCP_PATH)
        port = self._bound_port if self._bound_port is not None else self._settings.port
        return ListenerStatus(
            running=True,
            host=self._settings.host,
            port=port,
            path=self._settings.path,
            url=format_url(self._settings.host, port, self._settings.path),
            auth_required=bool(self._settings.auth_token),
            auth_token=self._settings.auth_token,
            allowed_ips=list(self._settings.allowed_ips),
            tls_terminated=self._settings.tls_terminated,
            warnings=self._warnings(self._settings),
        )

    # -- lifecycle ---------------------------------------------------------------

    async def start(self, settings: ListenerSettings | None = None) -> ListenerStatus:
        """Start the listener, or return the status if already running.

        Passing different settings while running rebinds (stop + start).
        """
        async with self._lock:
            candidate = self._normalize(settings)
            if self.running:
                if candidate is None or candidate == self._settings:
                    return self.status()
                await self._stop_locked()
            candidate = candidate or self._settings or ListenerSettings()
            self._validate_security(candidate)
            await self._start_locked(candidate)
            return self.status()

    async def stop(self) -> None:
        """Stop the listener; safe to call when it is not running."""
        async with self._lock:
            await self._stop_locked()

    async def rebind(self, settings: ListenerSettings) -> ListenerStatus:
        """Stop and start with new settings, without restarting the process."""
        async with self._lock:
            candidate = self._normalize(settings) or ListenerSettings()
            self._validate_security(candidate)
            await self._stop_locked()
            await self._start_locked(candidate)
            return self.status()

    async def restart(self) -> ListenerStatus:
        """Restart with the last settings (fresh session manager)."""
        async with self._lock:
            settings = self._settings
            if settings is None:
                raise ListenerConfigError("Cannot restart: the listener was never started.")
            await self._stop_locked()
            await self._start_locked(settings)
            return self.status()

    async def __aenter__(self) -> ListenerManager:
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        await self.stop()

    # -- internals ---------------------------------------------------------------

    def _normalize(
        self, settings: ListenerSettings | dict[str, Any] | None
    ) -> ListenerSettings | None:
        if settings is None:
            return None
        if isinstance(settings, ListenerSettings):
            return ListenerSettings.model_validate(settings.model_dump())
        return ListenerSettings.model_validate(settings)

    @staticmethod
    def _validate_security(settings: ListenerSettings) -> None:
        if not is_loopback_host(settings.host) and not settings.auth_token:
            raise ListenerConfigError(
                f"Refusing to bind {settings.host!r} without a bearer token: spec 6.2 "
                "requires authentication for every non-loopback bind. Generate one "
                "with `subagent-mcp config token generate` or pass --token."
            )
        parse_allowed_networks(settings.allowed_ips)  # validate eagerly, raises on bad CIDR

    @staticmethod
    def _warnings(settings: ListenerSettings) -> list[str]:
        warnings: list[str] = []
        if not is_loopback_host(settings.host):
            if not settings.tls_terminated:
                warnings.append(
                    "Non-loopback bind: TLS is not terminated in-app. Put a TLS-terminating "
                    "reverse proxy in front of the listener before exposing it (spec 6.2)."
                )
            if is_wildcard_host(settings.host):
                warnings.append(
                    "Binding 0.0.0.0 exposes the listener on every network interface."
                )
        if settings.allowed_ips:
            warnings.append(
                "IP allowlist is active; behind a reverse proxy the direct peer is the "
                "proxy, so allowlist the proxy's address."
            )
        return warnings

    def _build_app(
        self, settings: ListenerSettings, session_manager: StreamableHTTPSessionManager
    ) -> Any:
        @contextlib.asynccontextmanager
        async def lifespan(app: Starlette) -> AsyncIterator[None]:
            async with session_manager.run():
                yield

        async def health(request: Request) -> JSONResponse:
            return JSONResponse(
                {"status": "ok", "server": "subagent-mcp", "version": __version__}
            )

        app: Any = Starlette(
            routes=[
                Route(settings.path, endpoint=_MCPEndpoint(session_manager)),
                Route(HEALTH_PATH, endpoint=health, methods=["GET"]),
            ],
            lifespan=lifespan,
        )
        app = BearerAuthMiddleware(
            app,
            token=settings.auth_token,
            allowed_networks=parse_allowed_networks(settings.allowed_ips),
            protected_paths=(settings.path,),
        )
        return app

    async def _start_locked(self, settings: ListenerSettings) -> None:
        session_manager = StreamableHTTPSessionManager(
            self._server, max_request_body_size=settings.max_request_body_size
        )
        app = self._build_app(settings, session_manager)
        config = uvicorn.Config(
            app,
            host=settings.host,
            port=settings.port,
            log_level=self._log_level,
            lifespan="on",
            access_log=False,
            timeout_graceful_shutdown=self._shutdown_timeout,
        )
        uv = QuietUvicornServer(config)
        task = asyncio.create_task(uv.serve(), name="subagent-mcp-http-listener")
        try:
            await self._wait_started(uv, task, settings)
        except BaseException:
            await self._force_stop(uv, task)
            raise

        self._uvicorn = uv
        self._task = task
        self._session_manager = session_manager
        self._settings = settings
        self._bound_port = self._actual_port(uv) or settings.port
        logger.info("MCP HTTP listener on %s", self.status().url)

    async def _wait_started(
        self, uv: QuietUvicornServer, task: asyncio.Task[None], settings: ListenerSettings
    ) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._startup_timeout
        while not uv.started:
            if task.done():
                detail = _task_failure(task)
                raise ListenerStartError(
                    f"Cannot bind {settings.host}:{settings.port}: {detail}"
                ) from None
            if loop.time() >= deadline:
                raise ListenerStartError(
                    f"Listener on {settings.host}:{settings.port} did not start within "
                    f"{self._startup_timeout:g}s."
                )
            await asyncio.sleep(0.01)

    async def _stop_locked(self) -> None:
        uv, task = self._uvicorn, self._task
        self._uvicorn = None
        self._task = None
        self._session_manager = None
        self._bound_port = None
        self._settings = None
        if uv is None or task is None:
            return
        uv.should_exit = True
        try:
            await asyncio.wait_for(asyncio.shield(task), self._shutdown_timeout)
        except TimeoutError:
            uv.force_exit = True
            try:
                await asyncio.wait_for(task, 5.0)
            except (TimeoutError, asyncio.CancelledError):
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        except asyncio.CancelledError:
            # The caller abandoned stop(): still take the listener down.
            uv.force_exit = True
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise
        except Exception:  # noqa: BLE001 - shutdown must never raise
            logger.exception("MCP HTTP listener shutdown raised")
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def _force_stop(self, uv: QuietUvicornServer, task: asyncio.Task[None]) -> None:
        uv.should_exit = True
        uv.force_exit = True
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    @staticmethod
    def _actual_port(uv: QuietUvicornServer) -> int | None:
        try:
            return int(uv.servers[0].sockets[0].getsockname()[1])
        except (AttributeError, IndexError, OSError, TypeError):
            return None


def _task_failure(task: asyncio.Task[Any]) -> str:
    """Readable bind-failure detail from a finished Uvicorn task."""
    try:
        exc = task.exception()
    except asyncio.CancelledError:
        return "server task was cancelled"
    if exc is None:
        return "server task exited before startup completed"
    if isinstance(exc, SystemExit):
        return "address already in use or not bindable on this host"
    if isinstance(exc, ListenerStartError):
        return str(exc)
    return f"{type(exc).__name__}: {exc}"
