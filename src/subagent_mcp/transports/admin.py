"""Localhost-only Admin Control API + live telemetry (SP-06, spec sections 8-9).

The Core Daemon exposes two HTTP surfaces:

* the **MCP listener** (SP-05) that external MCP clients talk to, and
* this **Admin API**: a separate Starlette app bound to ``127.0.0.1`` only,
  consumed by the PySide6 control plane (SP-07) and by headless tooling.

Endpoints (all JSON unless noted)::

    GET    /health                        unauthenticated liveness probe
    GET    /status                        version, listener, profile + query counts
    GET    /interfaces                    bind candidates for the NIC dropdown
    GET    /profiles                      list profiles (+ has_api_key, active)
    POST   /profiles                      create (optional "api_key" in body)
    GET    /profiles/{id}                 one profile
    PUT    /profiles/{id}                 replace (hot reload)
    DELETE /profiles/{id}                 delete profile + its keyring key
    PUT    /profiles/{id}/api-key         store/replace the API key
    DELETE /profiles/{id}/api-key         remove the API key
    POST   /profiles/{id}/activate        set the active-profile pointer
    GET    /profiles/{id}/models          live model listing ("Test & Fetch")
    POST   /profiles/import               import an SP-01 bundle (JSON body)
    GET    /profiles/export               export profiles as a bundle download
    GET    /state                         AppState (active profile + file-I/O)
    PUT    /state/active-profile          {"profile_id": "..."|null}
    GET    /file-io                       File-I/O policy
    PUT    /file-io                       merge + persist File-I/O policy
    GET    /listener                      full ListenerStatus (includes token)
    POST   /listener/start                start (optional settings body)
    POST   /listener/stop                 stop
    POST   /listener/rebind               rebind to a new settings body
    POST   /listener/restart              restart with the current settings
    POST   /listener/regenerate-token     new bearer token (rebinds when running)
    GET    /queries?status=&limit=        in-flight + recent queries, newest first
    GET    /queries/{request_id}          one query record
    POST   /queries/{request_id}/cancel   cancel the tracked task
    GET    /events                        Server-Sent Events telemetry stream

Design notes
------------
* **Loopback only.** :class:`AdminSettings` rejects any non-loopback bind
  outright (spec section 8: ``127.0.0.1:<admin_port>``), so the admin surface
  can never be reached from the network. The optional admin bearer token is
  defense-in-depth against other local processes; ``/health`` stays open for
  discovery. A UDS alternative (spec diagram) is deliberately not implemented
  yet - the server wrapper takes a single app, so it can be added later.
* **Hot reload.** Profiles are re-read from the SP-01 store for every query,
  so a saved edit already applies to the next query. The admin API
  additionally calls :meth:`QueryOrchestrator.reload_profile` to drop the
  pooled upstream client and the per-profile semaphore (``max_concurrency``
  may have changed), and emits ``profile_changed`` so live GUI views refresh.
  There is no per-MCP-session profile cache to notify.
* **Secrets.** Profiles never contain keys (``keyring_ref`` only); API keys
  travel in request bodies over loopback and go straight to the SP-01 secret
  store. Responses expose ``has_api_key``, never the key. The listener token
  is returned by ``GET /listener`` (local display, spec 8 Tab 1) but is
  redacted from ``/status`` and from SSE ``listener_changed`` events, and is
  never logged.
* **Backpressure.** Every SSE subscriber gets a bounded queue
  (:class:`~subagent_mcp.core.events.Subscription`); a slow consumer drops
  events per the configured policy and is told how many via a synthetic
  ``dropped`` event. ``Last-Event-ID`` replays from the bus history ring.
* **Blocking work** (profile store, keyring, export/import) runs through
  ``asyncio.to_thread`` so the event loop keeps serving MCP traffic.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import time
from collections import Counter
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import uvicorn
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from .. import __version__
from ..core.errors import (
    BundleFormatError,
    ConfigError,
    CorruptProfileError,
    CorruptStateError,
    DecryptionError,
    EncryptionRequiredError,
    InvalidProfileIdError,
    ListenerConfigError,
    ListenerStartError,
    ProfileNotFoundError,
    SecretStoreError,
    SubAgentMCPError,
    UnsupportedProfileSchemaError,
)
from ..core.events import EventType, format_sse
from ..core.exchange import CollisionPolicy, export_profiles, import_bundle
from ..core.registry import SETTLED_STATUSES, RequestRecord, RequestStatus
from ..core.secrets import make_keyring_ref
from ..providers.errors import (
    MissingAPIKeyError,
    ProviderRequestError,
    UnknownProviderError,
    UnsupportedAttachmentError,
)
from ..schema import AppState, FileIOPolicy, ProfileConfig
from .http import ListenerManager, ListenerSettings, ListenerStatus, QuietUvicornServer
from .interfaces import discover_interfaces, is_loopback_host
from .runtime import ServerRuntime
from .security import BearerAuthMiddleware, generate_auth_token

logger = logging.getLogger(__name__)

#: Default admin port (the MCP listener defaults to 8765, spec section 6.2).
DEFAULT_ADMIN_PORT = 8766
#: SSE keep-alive comment interval; also bounds how long a disconnect lingers.
DEFAULT_HEARTBEAT_SEC = 15.0
#: Per-subscriber SSE queue depth before the drop policy engages.
DEFAULT_EVENT_BUFFER = 256
#: Hard cap on admin request bodies (profile bundles are small).
MAX_BODY_BYTES = 16 * 1024 * 1024


class AdminSettings(BaseModel):
    """Where the Admin API listens. Localhost only by construction."""

    model_config = ConfigDict(extra="forbid")

    host: str = Field(default="127.0.0.1", description="Loopback bind address.")
    port: int = Field(default=DEFAULT_ADMIN_PORT, ge=0, le=65535)
    auth_token: str | None = Field(
        default=None, description="Optional bearer token (defense in depth)."
    )

    @field_validator("host")
    @classmethod
    def _loopback_only(cls, value: str) -> str:
        host = (value or "").strip()
        if not is_loopback_host(host):
            raise ValueError(
                "The Admin API is localhost-only (spec section 8): bind 127.0.0.1, "
                "::1 or localhost."
            )
        return host

    @field_validator("auth_token")
    @classmethod
    def _blank_token_is_none(cls, value: str | None) -> str | None:
        token = (value or "").strip()
        return token or None


class AdminStatus(BaseModel):
    """Live Admin API listener state (returned by ``AdminServer.status()``)."""

    running: bool
    host: str | None = None
    port: int | None = None
    url: str | None = None
    auth_required: bool = False


class AdminServer:
    """Programmatic Uvicorn wrapper for the admin app (loopback, start/stop).

    Mirrors :class:`~subagent_mcp.transports.http.ListenerManager` closely
    enough that the daemon owns one lifecycle for both surfaces: no signal
    handlers, ``port=0`` supported, failures surfaced as
    :class:`ListenerStartError`.
    """

    def __init__(
        self,
        app: Any,
        *,
        settings: AdminSettings | None = None,
        log_level: str = "warning",
        startup_timeout: float = 10.0,
        shutdown_timeout: float = 5.0,
    ) -> None:
        self._app = app
        self._settings = settings or AdminSettings()
        self._log_level = log_level
        self._startup_timeout = startup_timeout
        self._shutdown_timeout = shutdown_timeout
        self._uvicorn: QuietUvicornServer | None = None
        self._task: asyncio.Task[None] | None = None
        self._bound_port: int | None = None
        self._lock = asyncio.Lock()

    @property
    def running(self) -> bool:
        return (
            self._uvicorn is not None
            and self._uvicorn.started
            and self._task is not None
            and not self._task.done()
        )

    @property
    def settings(self) -> AdminSettings:
        return self._settings

    def status(self) -> AdminStatus:
        if not self.running:
            return AdminStatus(running=False)
        port = self._bound_port if self._bound_port is not None else self._settings.port
        display = (
            f"[{self._settings.host}]"
            if ":" in self._settings.host and not self._settings.host.startswith("[")
            else self._settings.host
        )
        return AdminStatus(
            running=True,
            host=self._settings.host,
            port=port,
            url=f"http://{display}:{port}",
            auth_required=self._settings.auth_token is not None,
        )

    async def start(self, settings: AdminSettings | dict[str, Any] | None = None) -> AdminStatus:
        """Start the admin server (idempotent; a new settings object rebinds)."""
        async with self._lock:
            if settings is not None:
                self._settings = AdminSettings.model_validate(settings)
            if self.running:
                return self.status()
            config = uvicorn.Config(
                self._app,
                host=self._settings.host,
                port=self._settings.port,
                log_level=self._log_level,
                lifespan="on",
                access_log=False,
                timeout_graceful_shutdown=self._shutdown_timeout,
            )
            uv = QuietUvicornServer(config)
            task = asyncio.create_task(uv.serve(), name="subagent-mcp-admin")
            try:
                await self._wait_started(uv, task)
            except BaseException:
                uv.should_exit = True
                uv.force_exit = True
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise
            self._uvicorn = uv
            self._task = task
            self._bound_port = self._actual_port(uv) or self._settings.port
            logger.info("Admin API on %s", self.status().url)
            return self.status()

    async def stop(self) -> None:
        """Stop the admin server; safe to call when it is not running."""
        async with self._lock:
            uv, task = self._uvicorn, self._task
            self._uvicorn = None
            self._task = None
            self._bound_port = None
            if uv is None or task is None:
                return
            uv.should_exit = True
            try:
                await asyncio.wait_for(asyncio.shield(task), self._shutdown_timeout)
            except TimeoutError:
                uv.force_exit = True
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            except asyncio.CancelledError:
                uv.force_exit = True
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise
            except Exception:  # noqa: BLE001 - shutdown must never raise
                logger.exception("Admin API shutdown raised")
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    async def _wait_started(
        self, uv: QuietUvicornServer, task: asyncio.Task[None]
    ) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._startup_timeout
        while not uv.started:
            if task.done():
                detail = "server exited before startup completed"
                try:
                    exc = task.exception()
                except asyncio.CancelledError:
                    exc = None
                if exc is not None:
                    detail = (
                        str(exc)
                        if isinstance(exc, ListenerStartError)
                        else f"{type(exc).__name__}: {exc}"
                    )
                raise ListenerStartError(
                    f"Admin API could not bind {self._settings.host}:"
                    f"{self._settings.port}: {detail}"
                )
            if loop.time() >= deadline:
                raise ListenerStartError(
                    f"Admin API on {self._settings.host}:{self._settings.port} did not "
                    f"start within {self._startup_timeout:g}s."
                )
            await asyncio.sleep(0.01)

    @staticmethod
    def _actual_port(uv: QuietUvicornServer) -> int | None:
        try:
            return int(uv.servers[0].sockets[0].getsockname()[1])
        except (AttributeError, IndexError, OSError, TypeError):
            return None

    async def __aenter__(self) -> AdminServer:
        await self.start()
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        await self.stop()


# ---------------------------------------------------------------------------
# error mapping
# ---------------------------------------------------------------------------


def _error_response(status_code: int, message: str, *, code: str) -> JSONResponse:
    return JSONResponse({"error": message, "code": code}, status_code=status_code)


def _map_error(exc: SubAgentMCPError) -> tuple[int, str]:
    """Map the core error family to HTTP status + a stable machine code."""
    if isinstance(exc, ProfileNotFoundError):
        return 404, "profile_not_found"
    if isinstance(exc, InvalidProfileIdError):
        return 400, "invalid_profile_id"
    if isinstance(exc, (CorruptProfileError, CorruptStateError, UnsupportedProfileSchemaError)):
        return 500, "corrupt_config"
    if isinstance(exc, ListenerConfigError):
        return 400, "listener_config"
    if isinstance(exc, ListenerStartError):
        return 409, "listener_start"
    if isinstance(exc, (EncryptionRequiredError, DecryptionError, BundleFormatError)):
        return 400, "bundle"
    if isinstance(exc, SecretStoreError):
        return 503, "secret_store"
    if isinstance(exc, MissingAPIKeyError):
        return 400, "missing_api_key"
    if isinstance(exc, UnknownProviderError):
        return 400, "unknown_provider"
    if isinstance(exc, UnsupportedAttachmentError):
        return 422, "unsupported_attachment"
    if isinstance(exc, ProviderRequestError):
        return 502, "provider_request"
    if isinstance(exc, ConfigError):
        return 400, "config"
    return 400, "request"


async def _handle_http_exception(request: Request, exc: HTTPException) -> JSONResponse:
    return _error_response(exc.status_code, str(exc.detail), code="http")


async def _handle_subagent_error(request: Request, exc: SubAgentMCPError) -> JSONResponse:
    status_code, code = _map_error(exc)
    return _error_response(status_code, str(exc), code=code)


async def _handle_validation_error(request: Request, exc: ValidationError) -> JSONResponse:
    details = [
        {"loc": ".".join(str(part) for part in error.get("loc", ())), "msg": error.get("msg", "")}
        for error in exc.errors()
    ]
    return JSONResponse(
        {"error": "Request body failed validation.", "code": "validation", "details": details},
        status_code=400,
    )


async def _handle_unexpected(request: Request, exc: Exception) -> JSONResponse:
    logger.exception("unhandled admin API error on %s %s", request.method, request.url.path)
    return _error_response(500, "Internal server error.", code="internal")


_EXCEPTION_HANDLERS: dict[type[Exception], Any] = {
    HTTPException: _handle_http_exception,
    SubAgentMCPError: _handle_subagent_error,
    ValidationError: _handle_validation_error,
    Exception: _handle_unexpected,
}


# ---------------------------------------------------------------------------
# payload helpers
# ---------------------------------------------------------------------------


def _redacted_status(status: ListenerStatus) -> ListenerStatus:
    """Listener status without the bearer token (status/SSE views)."""
    return status.model_copy(update={"auth_token": None})


def record_payload(record: RequestRecord, *, include_detail: bool = False) -> dict[str, Any]:
    """JSON-safe view of a registry record (the GUI's activity-table row).

    ``detail`` (the SP-07 inspector snapshot) is only included when asked for:
    list/SSE payloads stay small, the GUI fetches ``GET /queries/{id}`` when it
    needs the transcript. ``has_detail`` tells it whether that is worthwhile.
    """
    ended = record.ended_at if record.ended_at is not None else time.time()
    payload = {
        "request_id": record.request_id,
        "profile_id": record.profile_id,
        "transport": str(record.transport) if record.transport is not None else None,
        "status": str(record.status),
        "started_at": record.started_at,
        "ended_at": record.ended_at,
        "elapsed_ms": max(0.0, (ended - record.started_at) * 1000.0),
        "latency_ms": record.latency_ms,
        "model_used": record.model_used,
        "usage": record.usage.model_dump() if record.usage is not None else None,
        "error": record.error,
        "has_detail": record.detail is not None,
    }
    if include_detail:
        payload["detail"] = record.detail.as_dict() if record.detail is not None else None
    return payload


def _as_bool(value: str | None, *, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


class AdminAPI:
    """The admin HTTP surface; build once and serve with :class:`AdminServer`."""

    def __init__(
        self,
        runtime: ServerRuntime,
        *,
        listener: ListenerManager | None = None,
        admin_token: str | None = None,
        heartbeat_sec: float = DEFAULT_HEARTBEAT_SEC,
        event_buffer: int = DEFAULT_EVENT_BUFFER,
        max_body_bytes: int = MAX_BODY_BYTES,
    ) -> None:
        self.runtime = runtime
        self.listener = listener
        self.admin_token = (admin_token or "").strip() or None
        self.heartbeat_sec = max(0.05, float(heartbeat_sec))
        self.event_buffer = max(1, int(event_buffer))
        self.max_body_bytes = max(1, int(max_body_bytes))
        self.started_at = time.time()
        #: Filled in by the daemon once :class:`AdminServer` knows the real port.
        self.admin_url: str | None = None

    # -- app ---------------------------------------------------------------------

    def build_app(self) -> Any:
        """Assemble the Starlette app (optionally token-guarded)."""
        routes = [
            Route("/health", self.health, methods=["GET"]),
            Route("/status", self.get_status, methods=["GET"]),
            Route("/interfaces", self.get_interfaces, methods=["GET"]),
            Route("/profiles", self.list_profiles, methods=["GET"]),
            Route("/profiles", self.create_profile, methods=["POST"]),
            Route("/profiles/import", self.import_profiles, methods=["POST"]),
            Route("/profiles/export", self.export_bundle, methods=["GET"]),
            Route("/profiles/{profile_id}", self.get_profile, methods=["GET"]),
            Route("/profiles/{profile_id}", self.update_profile, methods=["PUT"]),
            Route("/profiles/{profile_id}", self.delete_profile, methods=["DELETE"]),
            Route("/profiles/{profile_id}/api-key", self.set_api_key, methods=["PUT"]),
            Route("/profiles/{profile_id}/api-key", self.delete_api_key, methods=["DELETE"]),
            Route("/profiles/{profile_id}/activate", self.activate_profile, methods=["POST"]),
            Route("/profiles/{profile_id}/models", self.list_models, methods=["GET"]),
            Route("/state", self.get_state, methods=["GET"]),
            Route("/state/active-profile", self.set_active_profile, methods=["PUT"]),
            Route("/file-io", self.get_file_io, methods=["GET"]),
            Route("/file-io", self.set_file_io, methods=["PUT"]),
            Route("/listener", self.get_listener, methods=["GET"]),
            Route("/listener/start", self.start_listener, methods=["POST"]),
            Route("/listener/stop", self.stop_listener, methods=["POST"]),
            Route("/listener/rebind", self.rebind_listener, methods=["POST"]),
            Route("/listener/restart", self.restart_listener, methods=["POST"]),
            Route("/listener/regenerate-token", self.regenerate_token, methods=["POST"]),
            Route("/queries", self.list_queries, methods=["GET"]),
            Route("/queries/{request_id}", self.get_query, methods=["GET"]),
            Route("/queries/{request_id}/cancel", self.cancel_query, methods=["POST"]),
            Route("/events", self.stream_events, methods=["GET"]),
        ]
        app: Any = Starlette(routes=routes, exception_handlers=dict(_EXCEPTION_HANDLERS))
        if self.admin_token:
            app = BearerAuthMiddleware(
                app,
                token=self.admin_token,
                protected_paths=("/",),
                open_paths=("/health",),
            )
        return app

    # -- small helpers -------------------------------------------------------------

    async def _read_json(self, request: Request) -> dict[str, Any]:
        declared = request.headers.get("content-length")
        if declared is not None:
            try:
                length = int(declared)
            except ValueError:
                raise HTTPException(400, "Invalid Content-Length header.") from None
            if length > self.max_body_bytes:
                raise HTTPException(
                    413, f"Request body exceeds the {self.max_body_bytes} byte admin cap."
                )
        raw = await request.body()
        if not raw:
            return {}
        try:
            payload = json.loads(raw)
        except ValueError as exc:
            raise HTTPException(400, f"Invalid JSON body: {exc}") from exc
        if not isinstance(payload, dict):
            raise HTTPException(400, "JSON body must be an object.")
        return payload

    def _require_listener(self) -> ListenerManager:
        if self.listener is None:
            raise HTTPException(
                503, "This admin API has no listener manager attached (status-only mode)."
            )
        return self.listener

    def _profiles_by_id(self) -> dict[str, ProfileConfig]:
        return {profile.id: profile for profile in self.runtime.store.list_profiles()}

    def _profile_payload_sync(self, profile: ProfileConfig) -> dict[str, Any]:
        payload = profile.model_dump(mode="json")
        payload["has_api_key"] = self._has_key(profile.id)
        return payload

    async def _profile_payload(self, profile: ProfileConfig) -> dict[str, Any]:
        return await asyncio.to_thread(self._profile_payload_sync, profile)

    def _has_key(self, profile_id: str) -> bool:
        secrets = self.runtime.secrets
        if secrets is None:
            return False
        try:
            return bool(secrets.has_key(profile_id))
        except Exception:  # noqa: BLE001 - a keyring hiccup must not break listing
            logger.debug("secret store has_key failed for %r", profile_id, exc_info=True)
            return False

    async def _store_key(self, profile_id: str, api_key: str) -> None:
        secrets = self.runtime.secrets
        if secrets is None:
            raise HTTPException(503, "No secret store is configured for this daemon.")
        key = api_key.strip()
        if not key:
            raise HTTPException(400, "API key must not be empty (use DELETE to remove it).")
        await asyncio.to_thread(secrets.set_key, profile_id, key)

    async def _delete_key(self, profile_id: str) -> bool:
        secrets = self.runtime.secrets
        if secrets is None:
            return False
        try:
            had_key = await asyncio.to_thread(secrets.has_key, profile_id)
            if had_key:
                await asyncio.to_thread(secrets.delete_key, profile_id)
            return had_key
        except Exception:  # noqa: BLE001 - profile deletion must not fail on keyring
            logger.warning("could not remove the API key for %r", profile_id, exc_info=True)
            return False

    def _publish_profile(
        self,
        action: str,
        profile: ProfileConfig | None,
        *,
        profile_id: str | None = None,
    ) -> None:
        self.runtime.bus.publish(
            EventType.PROFILE_CHANGED,
            {
                "action": action,
                "profile_id": profile.id if profile is not None else profile_id,
                "profile": profile.model_dump(mode="json") if profile is not None else None,
            },
        )

    def _publish_active(self, state: AppState) -> None:
        self.runtime.bus.publish(
            EventType.PROFILE_CHANGED,
            {
                "action": "activated",
                "profile_id": state.active_profile_id,
                "active_profile_id": state.active_profile_id,
                "profile": None,
            },
        )

    def _publish_listener(self, action: str, status: ListenerStatus) -> None:
        self.runtime.bus.publish(
            EventType.LISTENER_CHANGED,
            {"action": action, "status": _redacted_status(status).model_dump(mode="json")},
        )

    def _state_payload(self, state: AppState) -> dict[str, Any]:
        payload = state.model_dump(mode="json")
        payload["effective_active_profile_id"] = (
            self.runtime.orchestrator.default_profile_id or state.active_profile_id
        )
        return payload

    def _listener_settings(self, payload: dict[str, Any]) -> ListenerSettings:
        base: dict[str, Any] = {}
        if self.listener is not None and self.listener.settings is not None:
            base = self.listener.settings.model_dump()
        return ListenerSettings.model_validate({**base, **payload})

    # -- status -------------------------------------------------------------------

    async def health(self, request: Request) -> JSONResponse:
        """Liveness probe (open even when the admin token is set)."""
        return JSONResponse(
            {"status": "ok", "server": "subagent-mcp-admin", "version": __version__}
        )

    async def get_status(self, request: Request) -> JSONResponse:
        state = await asyncio.to_thread(self.runtime.store.get_state)
        profiles = await asyncio.to_thread(self.runtime.store.list_profiles)
        listener = (
            self.listener.status() if self.listener is not None else ListenerStatus(running=False)
        )
        records = self.runtime.registry.records()
        counts = Counter(str(record.status) for record in records)
        return JSONResponse(
            {
                "version": __version__,
                "server": "subagent-mcp",
                "pid": os.getpid(),
                "uptime_sec": max(0.0, time.time() - self.started_at),
                "admin": {
                    "endpoint": self.admin_url,
                    "auth_required": self.admin_token is not None,
                },
                "listener": _redacted_status(listener).model_dump(mode="json"),
                "profiles": {
                    "count": len(profiles),
                    "active_profile_id": (
                        self.runtime.orchestrator.default_profile_id
                        or state.active_profile_id
                    ),
                },
                "queries": {
                    "active": sum(
                        1 for record in records if record.status not in SETTLED_STATUSES
                    ),
                    "total": len(records),
                    "by_status": {
                        status.value: counts.get(status.value, 0) for status in RequestStatus
                    },
                },
                "events": {"subscribers": self.runtime.bus.subscriber_count},
            }
        )

    async def get_interfaces(self, request: Request) -> JSONResponse:
        interfaces = await asyncio.to_thread(discover_interfaces)
        return JSONResponse(
            {
                "interfaces": [
                    {
                        "address": interface.address,
                        "name": interface.name,
                        "family": interface.family,
                        "is_loopback": interface.is_loopback,
                        "is_wildcard": interface.is_wildcard,
                        "label": interface.label,
                    }
                    for interface in interfaces
                ]
            }
        )

    # -- profiles -------------------------------------------------------------------

    async def list_profiles(self, request: Request) -> JSONResponse:
        payload = await asyncio.to_thread(self._profiles_payload_sync)
        return JSONResponse(payload)

    def _profiles_payload_sync(self) -> dict[str, Any]:
        store = self.runtime.store
        profiles = store.list_profiles()
        state = store.get_state()
        active = self.runtime.orchestrator.default_profile_id or state.active_profile_id
        return {
            "active": active,
            "profiles": [self._profile_payload_sync(profile) for profile in profiles],
        }

    async def get_profile(self, request: Request) -> JSONResponse:
        profile = await asyncio.to_thread(
            self.runtime.store.get_profile, request.path_params["profile_id"]
        )
        return JSONResponse({"profile": await self._profile_payload(profile)})

    async def create_profile(self, request: Request) -> JSONResponse:
        payload = await self._read_json(request)
        api_key = payload.pop("api_key", None)
        profile = ProfileConfig.model_validate(payload)
        store = self.runtime.store
        if await asyncio.to_thread(store.has_profile, profile.id):
            raise HTTPException(409, f"Profile {profile.id!r} already exists.")
        if api_key is not None:
            if not isinstance(api_key, str):
                raise HTTPException(400, "'api_key' must be a string.")
            await self._store_key(profile.id, api_key)
            profile = profile.model_copy(update={"keyring_ref": make_keyring_ref(profile.id)})
        await asyncio.to_thread(store.save_profile, profile)
        await self.runtime.orchestrator.reload_profile(profile.id)
        self._publish_profile("created", profile)
        return JSONResponse({"profile": await self._profile_payload(profile)}, status_code=201)

    async def update_profile(self, request: Request) -> JSONResponse:
        profile_id = request.path_params["profile_id"]
        payload = await self._read_json(request)
        api_key = payload.pop("api_key", None)
        if "id" in payload and payload["id"] != profile_id:
            raise HTTPException(400, "Body profile id does not match the URL.")
        payload["id"] = profile_id
        profile = ProfileConfig.model_validate(payload)
        store = self.runtime.store
        previous = await asyncio.to_thread(store.get_profile, profile_id)
        if api_key is not None:
            if not isinstance(api_key, str):
                raise HTTPException(400, "'api_key' must be a string.")
            await self._store_key(profile_id, api_key)
            profile = profile.model_copy(update={"keyring_ref": make_keyring_ref(profile_id)})
        elif profile.keyring_ref is None and previous.keyring_ref is not None:
            # A full-replace PUT that omits keyring_ref must not orphan the key.
            profile = profile.model_copy(update={"keyring_ref": previous.keyring_ref})
        await asyncio.to_thread(store.save_profile, profile)
        await self.runtime.orchestrator.reload_profile(profile_id, previous=previous)
        self._publish_profile("updated", profile)
        return JSONResponse({"profile": await self._profile_payload(profile)})

    async def delete_profile(self, request: Request) -> Response:
        profile_id = request.path_params["profile_id"]
        store = self.runtime.store
        previous = await asyncio.to_thread(store.get_profile, profile_id)
        await asyncio.to_thread(store.delete_profile, profile_id)
        await self._delete_key(profile_id)
        await self.runtime.orchestrator.reload_profile(profile_id, previous=previous)
        self._publish_profile("deleted", None, profile_id=profile_id)
        return Response(status_code=204)

    async def set_api_key(self, request: Request) -> JSONResponse:
        profile_id = request.path_params["profile_id"]
        store = self.runtime.store
        profile = await asyncio.to_thread(store.get_profile, profile_id)
        payload = await self._read_json(request)
        api_key = payload.get("api_key")
        if not isinstance(api_key, str):
            raise HTTPException(400, "Body must carry an 'api_key' string.")
        await self._store_key(profile_id, api_key)
        profile = profile.model_copy(update={"keyring_ref": make_keyring_ref(profile_id)})
        await asyncio.to_thread(store.save_profile, profile)
        await self.runtime.orchestrator.reload_profile(profile_id, previous=profile)
        self._publish_profile("updated", profile)
        return JSONResponse(
            {"profile_id": profile_id, "has_api_key": await asyncio.to_thread(
                self._has_key, profile_id
            )}
        )

    async def delete_api_key(self, request: Request) -> JSONResponse:
        profile_id = request.path_params["profile_id"]
        store = self.runtime.store
        profile = await asyncio.to_thread(store.get_profile, profile_id)
        removed = await self._delete_key(profile_id)
        profile = profile.model_copy(update={"keyring_ref": None})
        await asyncio.to_thread(store.save_profile, profile)
        await self.runtime.orchestrator.reload_profile(profile_id, previous=profile)
        self._publish_profile("updated", profile)
        return JSONResponse({"profile_id": profile_id, "removed": removed})

    async def activate_profile(self, request: Request) -> JSONResponse:
        profile_id = request.path_params["profile_id"]
        state = await asyncio.to_thread(self.runtime.store.set_active_profile, profile_id)
        self._publish_active(state)
        return JSONResponse({"active": state.active_profile_id})

    async def list_models(self, request: Request) -> JSONResponse:
        profile_id = request.path_params["profile_id"]
        response = await self.runtime.orchestrator.list_models(profile_id)
        return JSONResponse(response.model_dump(mode="json"))

    async def import_profiles(self, request: Request) -> JSONResponse:
        payload = await self._read_json(request)
        bundle = payload.get("bundle")
        password = payload.get("password")
        collision = payload.get("collision", CollisionPolicy.RENAME.value)
        if not isinstance(bundle, dict):
            raise HTTPException(400, "'bundle' must be the parsed export JSON object.")
        if password is not None and not isinstance(password, str):
            raise HTTPException(400, "'password' must be a string.")
        try:
            policy = CollisionPolicy(collision)
        except ValueError:
            raise HTTPException(
                400, "'collision' must be one of: rename, overwrite, skip."
            ) from None

        before = await asyncio.to_thread(self._profiles_by_id)
        with tempfile.TemporaryDirectory(prefix="subagent-mcp-import-") as tmp:
            path = Path(tmp) / "bundle.json"
            await asyncio.to_thread(
                path.write_text, json.dumps(bundle), "utf-8"
            )
            report = await asyncio.to_thread(
                import_bundle,
                self.runtime.store,
                self.runtime.secrets,
                path,
                password=password,
                collision=policy,
            )
        after = await asyncio.to_thread(self._profiles_by_id)
        for profile_id, profile in after.items():
            if before.get(profile_id) != profile:
                await self.runtime.orchestrator.reload_profile(
                    profile_id, previous=before.get(profile_id)
                )
                self._publish_profile("imported", profile)
        return JSONResponse(
            {
                "imported": report.imported,
                "overwritten": report.overwritten,
                "skipped": report.skipped,
                "renamed": [list(pair) for pair in report.renamed],
                "missing_keys": report.missing_keys,
                "invalid": [list(item) for item in report.invalid],
            }
        )

    async def export_bundle(self, request: Request) -> Response:
        ids_param = request.query_params.get("ids")
        profile_ids: list[str] | None = None
        if ids_param:
            profile_ids = [part.strip() for part in ids_param.split(",") if part.strip()]
        password = request.query_params.get("password") or None
        embed = _as_bool(request.query_params.get("embed_api_keys"))
        with tempfile.TemporaryDirectory(prefix="subagent-mcp-export-") as tmp:
            path = Path(tmp) / "bundle.json"
            await asyncio.to_thread(
                export_profiles,
                self.runtime.store,
                self.runtime.secrets,
                profile_ids=profile_ids,
                path=path,
                password=password,
                embed_api_keys=embed,
            )
            body = await asyncio.to_thread(path.read_bytes)
        return Response(
            body,
            media_type="application/json",
            headers={
                "content-disposition": 'attachment; filename="subagent-mcp-profiles.json"'
            },
        )

    # -- state & file-I/O -----------------------------------------------------------

    async def get_state(self, request: Request) -> JSONResponse:
        state = await asyncio.to_thread(self.runtime.store.get_state)
        return JSONResponse(self._state_payload(state))

    async def set_active_profile(self, request: Request) -> JSONResponse:
        payload = await self._read_json(request)
        profile_id = payload.get("profile_id")
        if profile_id is not None and not isinstance(profile_id, str):
            raise HTTPException(400, "'profile_id' must be a string or null.")
        state = await asyncio.to_thread(self.runtime.store.set_active_profile, profile_id)
        self._publish_active(state)
        return JSONResponse(self._state_payload(state))

    async def get_file_io(self, request: Request) -> JSONResponse:
        policy = await asyncio.to_thread(self.runtime.store.get_file_io)
        return JSONResponse(policy.model_dump(mode="json"))

    async def set_file_io(self, request: Request) -> JSONResponse:
        payload = await self._read_json(request)
        current = await asyncio.to_thread(self.runtime.store.get_file_io)
        policy = FileIOPolicy.model_validate({**current.model_dump(), **payload})
        state = await asyncio.to_thread(self.runtime.store.set_file_io, policy)
        await self.runtime.orchestrator.reload_file_io()
        self.runtime.bus.publish(
            EventType.FILE_IO_CHANGED, {"file_io": policy.model_dump(mode="json")}
        )
        return JSONResponse(self._state_payload(state))

    # -- listener -------------------------------------------------------------------

    async def get_listener(self, request: Request) -> JSONResponse:
        """Full listener status, token included (local control-plane view)."""
        status = (
            self.listener.status() if self.listener is not None else ListenerStatus(running=False)
        )
        return JSONResponse(status.model_dump(mode="json"))

    async def start_listener(self, request: Request) -> JSONResponse:
        manager = self._require_listener()
        payload = await self._read_json(request)
        settings = self._listener_settings(payload) if payload else manager.settings
        before = manager.status()
        status = await manager.start(settings)
        if status != before:  # an idempotent start is not a state change
            self._publish_listener("started", status)
        return JSONResponse(status.model_dump(mode="json"))

    async def stop_listener(self, request: Request) -> JSONResponse:
        manager = self._require_listener()
        before = manager.status()
        await manager.stop()
        status = manager.status()
        if status != before:
            self._publish_listener("stopped", status)
        return JSONResponse(status.model_dump(mode="json"))

    async def rebind_listener(self, request: Request) -> JSONResponse:
        manager = self._require_listener()
        payload = await self._read_json(request)
        if not payload:
            raise HTTPException(400, "A bind configuration body is required to rebind.")
        before = manager.status()
        status = await manager.rebind(self._listener_settings(payload))
        if status != before:
            self._publish_listener("rebound", status)
        return JSONResponse(status.model_dump(mode="json"))

    async def restart_listener(self, request: Request) -> JSONResponse:
        manager = self._require_listener()
        status = await manager.restart()
        self._publish_listener("restarted", status)
        return JSONResponse(status.model_dump(mode="json"))

    async def regenerate_token(self, request: Request) -> JSONResponse:
        payload = await self._read_json(request)
        apply = bool(payload.get("apply", True))
        manager = self.listener
        token = generate_auth_token()
        status = (
            manager.status() if manager is not None else ListenerStatus(running=False)
        )
        applied = False
        if apply and manager is not None and manager.running and manager.settings is not None:
            live = manager.status()
            # Keep the live endpoint stable: an ephemeral (port=0) listener is
            # rebound to the port it actually got, not to another random one.
            rebind = manager.settings.model_copy(
                update={"auth_token": token, "port": live.port or manager.settings.port}
            )
            status = await manager.rebind(rebind)
            applied = True
            self._publish_listener("token_regenerated", status)
        return JSONResponse(
            {"auth_token": token, "applied": applied, "status": status.model_dump(mode="json")}
        )

    # -- queries ---------------------------------------------------------------------

    async def list_queries(self, request: Request) -> JSONResponse:
        scope = request.query_params.get("status", "all")
        if scope not in {"all", "active", "settled"}:
            raise HTTPException(400, "status must be one of: all, active, settled.")
        try:
            limit = int(request.query_params.get("limit", "200"))
        except ValueError:
            raise HTTPException(400, "limit must be an integer.") from None
        limit = max(1, min(limit, 1000))
        records = self.runtime.registry.records()
        if scope == "active":
            records = [record for record in records if record.status not in SETTLED_STATUSES]
        elif scope == "settled":
            records = [record for record in records if record.status in SETTLED_STATUSES]
        selected = records[-limit:]
        counts = Counter(str(record.status) for record in self.runtime.registry.records())
        return JSONResponse(
            {
                "counts": {status.value: counts.get(status.value, 0) for status in RequestStatus},
                "queries": [record_payload(record) for record in reversed(selected)],
            }
        )

    async def get_query(self, request: Request) -> JSONResponse:
        record = self.runtime.registry.get(request.path_params["request_id"])
        if record is None:
            raise HTTPException(404, "No such request id in this daemon.")
        return JSONResponse({"query": record_payload(record, include_detail=True)})

    async def cancel_query(self, request: Request) -> JSONResponse:
        request_id = request.path_params["request_id"]
        record = self.runtime.registry.get(request_id)
        if record is None:
            raise HTTPException(404, "No such request id in this daemon.")
        cancelled = self.runtime.registry.cancel(request_id)
        return JSONResponse(
            {"request_id": request_id, "cancelled": cancelled, "status": str(record.status)}
        )

    # -- SSE ---------------------------------------------------------------------------

    def _event_type_filter(self, raw: str | None) -> frozenset[str] | None:
        if not raw:
            return None
        wanted: set[str] = set()
        valid = {event_type.value for event_type in EventType}
        for part in raw.split(","):
            name = part.strip()
            if not name:
                continue
            if name not in valid:
                raise HTTPException(
                    400, f"Unknown event type {name!r}; valid types: {', '.join(sorted(valid))}."
                )
            wanted.add(name)
        return frozenset(wanted) or None

    @staticmethod
    def _last_event_id(request: Request) -> int | None:
        raw = request.headers.get("last-event-id") or request.query_params.get("last_event_id")
        if raw is None:
            return None
        try:
            return max(0, int(raw.strip()))
        except ValueError:
            return None

    async def stream_events(self, request: Request) -> StreamingResponse:
        """SSE stream: replay from ``Last-Event-ID``, then live events + pings."""
        types = self._event_type_filter(request.query_params.get("types"))
        subscription = self.runtime.bus.subscribe(
            maxsize=self.event_buffer,
            types=types,
            replay_after=self._last_event_id(request),
        )

        async def event_stream() -> AsyncIterator[str]:
            try:
                yield ": connected\n\n"
                while True:
                    try:
                        event = await asyncio.wait_for(
                            subscription.get(), timeout=self.heartbeat_sec
                        )
                    except TimeoutError:
                        yield ": ping\n\n"
                        continue
                    if event is None:  # bus or subscription closed
                        break
                    dropped = subscription.take_dropped()
                    if dropped:
                        yield format_sse(
                            event_id=None,
                            event_type="dropped",
                            data={"dropped": dropped},
                        )
                    yield event.to_sse()
            finally:
                subscription.close()

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )


def build_admin_app(
    runtime: ServerRuntime,
    *,
    listener: ListenerManager | None = None,
    admin_token: str | None = None,
    heartbeat_sec: float = DEFAULT_HEARTBEAT_SEC,
    event_buffer: int = DEFAULT_EVENT_BUFFER,
) -> Any:
    """Convenience: build the admin app without keeping the :class:`AdminAPI`."""
    return AdminAPI(
        runtime,
        listener=listener,
        admin_token=admin_token,
        heartbeat_sec=heartbeat_sec,
        event_buffer=event_buffer,
    ).build_app()


__all__ = [
    "AdminAPI",
    "AdminServer",
    "AdminSettings",
    "AdminStatus",
    "DEFAULT_ADMIN_PORT",
    "build_admin_app",
    "record_payload",
]
