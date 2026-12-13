"""Local STDIO transport: the Claude-Desktop-style shim (SP-05, spec 6.3).

Spec section 6.3 defines two modes for ``subagent-mcp --stdio``:

* **Proxy mode** - the shim speaks MCP over stdin/stdout and forwards every
  request to the running daemon's Streamable HTTP endpoint through an MCP
  ``Client``. Queries execute inside the daemon, so they appear in the shared
  ``RequestRegistry`` (GUI monitoring) and reuse its pooled provider
  connections. Cancellation propagates: abandoning a proxied call sends
  ``notifications/cancelled`` upstream (SDK dispatcher default).
* **Standalone mode** - no daemon: the shim builds the SP-01 store, SP-02
  adapter pool and SP-04 orchestrator in-process and serves MCP directly over
  stdin/stdout.

The CLI decides between them (``--mode auto`` probes ``GET /health``), and
:func:`serve_stdio` is the shared byte-level entrypoint.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
from mcp import Client
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.types import (
    CallToolResult,
    ListResourcesResult,
    ListResourceTemplatesResult,
    ListToolsResult,
    ReadResourceResult,
)

from .. import __version__
from ..core.errors import StdioTransportError
from ..schema import TransportKind
from .http import DEFAULT_HTTP_HOST, DEFAULT_HTTP_PORT, DEFAULT_MCP_PATH
from .mcp_server import SERVER_NAME, build_mcp_server

DEFAULT_DAEMON_URL = f"http://{DEFAULT_HTTP_HOST}:{DEFAULT_HTTP_PORT}{DEFAULT_MCP_PATH}"
HEALTH_PATH = "/health"


def normalize_mcp_url(url: str | None) -> str:
    """Accept ``host:port``, ``http://host:port`` or a full ``/mcp`` URL."""
    raw = (url or DEFAULT_DAEMON_URL).strip()
    if "://" not in raw:
        raw = f"http://{raw}"
    parts = urlsplit(raw)
    path = parts.path.rstrip("/")
    if not path:
        path = DEFAULT_MCP_PATH
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def health_url(mcp_url: str) -> str:
    """Derive ``/health`` from an MCP endpoint URL."""
    parts = urlsplit(normalize_mcp_url(mcp_url))
    return urlunsplit((parts.scheme, parts.netloc, HEALTH_PATH, "", ""))


def _auth_headers(token: str | None) -> dict[str, str] | None:
    return {"Authorization": f"Bearer {token}"} if token else None


async def probe_daemon(mcp_url: str, token: str | None = None, *, timeout: float = 1.5) -> bool:
    """True when a healthy subagent-mcp daemon answers at *mcp_url*."""
    try:
        async with httpx.AsyncClient(timeout=timeout, headers=_auth_headers(token)) as client:
            response = await client.get(health_url(mcp_url))
    except httpx.HTTPError:
        return False
    if response.status_code != 200:
        return False
    try:
        payload = response.json()
    except ValueError:
        return False
    return isinstance(payload, dict) and payload.get("status") == "ok"


def build_proxy_server(
    client: Client, *, name: str = SERVER_NAME, default_profile: str | None = None
) -> Server:
    """A low-level MCP server that forwards every request to *client*.

    ``default_profile`` implements ``--stdio --profile <id>`` in proxy mode:
    ``query_subagent`` calls without an explicit profile get the pinned one.
    """

    async def on_list_tools(ctx: Any, params: Any) -> ListToolsResult:
        return await client.list_tools()

    async def on_call_tool(ctx: Any, params: Any) -> CallToolResult:
        arguments = dict(params.arguments or {})
        if (
            default_profile
            and params.name in ("query_subagent", "list_models")
            and not arguments.get("profile")
        ):
            arguments["profile"] = default_profile
        return await client.call_tool(params.name, arguments)

    async def on_list_resources(ctx: Any, params: Any) -> ListResourcesResult:
        return await client.list_resources()

    async def on_list_resource_templates(
        ctx: Any, params: Any
    ) -> ListResourceTemplatesResult:
        return await client.list_resource_templates()

    async def on_read_resource(ctx: Any, params: Any) -> ReadResourceResult:
        return await client.read_resource(params.uri)

    return Server(
        name,
        version=__version__,
        instructions=(
            "Proxy to a running subagent-mcp daemon: queries execute in the daemon "
            "so they stay visible to the control plane."
        ),
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
        on_list_resources=on_list_resources,
        on_list_resource_templates=on_list_resource_templates,
        on_read_resource=on_read_resource,
    )


async def serve_stdio(server: Server) -> None:
    """Run *server* over the process stdin/stdout until the client closes it."""
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream, write_stream, server.create_initialization_options()
        )


async def run_proxy(
    mcp_url: str | None = None,
    token: str | None = None,
    *,
    probe: bool = True,
    default_profile: str | None = None,
) -> None:
    """Serve MCP over stdio, forwarding to the daemon at *mcp_url* (spec 6.3)."""
    url = normalize_mcp_url(mcp_url)
    if probe and not await probe_daemon(url, token):
        raise StdioTransportError(
            f"No subagent-mcp daemon answered at {url}. Start one with "
            "`subagent-mcp --daemon`, pass the right --url/--token, or use "
            "`--mode standalone` to run without a daemon."
        )

    # Imported lazily so the SDK's HTTP client stack stays optional at import time.
    from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

    try:
        async with create_mcp_http_client(headers=_auth_headers(token)) as http_client:
            transport = streamable_http_client(url, http_client=http_client)
            async with Client(transport, raise_exceptions=False) as client:
                proxy = build_proxy_server(client, default_profile=default_profile)
                await serve_stdio(proxy)
    except StdioTransportError:
        raise
    except Exception as exc:  # noqa: BLE001 - surface a clean shim error, keep the cause
        raise StdioTransportError(
            f"Proxy connection to {url} failed: {type(exc).__name__}: {exc}. "
            "Check that --url points at the daemon and --token matches its bearer token."
        ) from exc


async def run_standalone(runtime: Any) -> None:
    """Serve MCP over stdio with the embedded orchestrator (spec 6.3)."""
    server = build_mcp_server(runtime.orchestrator, transport=TransportKind.STDIO)
    try:
        await serve_stdio(server)
    finally:
        await runtime.aclose()
