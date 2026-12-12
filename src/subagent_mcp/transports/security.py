"""Binding security for the Streamable HTTP listener (SP-05, spec 6.2).

Spec section 6.2's guardrails, implemented as one pure-ASGI middleware so it
wraps the MCP session manager without buffering its streaming responses:

* **Bearer token** - enforced on the MCP endpoint whenever a token is
  configured. :class:`~subagent_mcp.transports.http.ListenerManager` refuses
to bind a non-loopback address without one, so a non-local bind is never
unauthenticated.
* **IP allowlist** - optional; applies to every request (health included).
  Entries are IPs or CIDR blocks, IPv4 or IPv6. The check uses the direct
  peer address (``scope['client']``); when TLS terminates at a reverse proxy,
  allowlist the proxy's address.
* **TLS** - never terminated in-app (spec 6.2): the listener surfaces a
  warning instead of pretending to offer TLS.

Rejections are small JSON responses (401 with ``WWW-Authenticate: Bearer``,
403 for the allowlist) - enough for an MCP client to fail cleanly.
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import secrets
from collections.abc import Awaitable, Callable, Iterable, Sequence

from starlette.types import Receive, Scope, Send

from ..core.errors import ListenerConfigError

#: Default entropy for generated tokens (32 bytes -> 43 URL-safe chars).
DEFAULT_TOKEN_BYTES = 32

#: Paths the token protects by default (the MCP endpoint and its subpaths).
DEFAULT_PROTECTED_PATHS = ("/mcp",)

ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


def generate_auth_token(nbytes: int = DEFAULT_TOKEN_BYTES) -> str:
    """Return a fresh URL-safe bearer token (the GUI's one-click generator)."""
    if nbytes < 16:
        raise ValueError("Bearer tokens must carry at least 16 bytes of entropy.")
    return secrets.token_urlsafe(nbytes)


def parse_allowed_networks(values: Iterable[str]) -> tuple[ipaddress._BaseNetwork, ...]:
    """Parse IP/CIDR allowlist entries; raises :class:`ListenerConfigError`."""
    networks: list[ipaddress._BaseNetwork] = []
    for value in values:
        text = (value or "").strip()
        if not text:
            continue
        if "%" in text:  # IPv6 zone on a literal: zones are not networks
            text = text.split("%", 1)[0]
        try:
            networks.append(ipaddress.ip_network(text, strict=False))
        except ValueError as exc:
            raise ListenerConfigError(
                f"Invalid IP allowlist entry {value!r}: expected an IP address or CIDR block."
            ) from exc
    return tuple(networks)


def client_address_allowed(
    client_host: str | None, networks: Sequence[ipaddress._BaseNetwork]
) -> bool:
    """True when *client_host* falls inside the allowlist (empty list allows all)."""
    if not networks:
        return True
    if not client_host:
        return False
    host = client_host.split("%", 1)[0]
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return any(address in network for network in networks if network.version == address.version)


def _header(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers", ()):
        if key.lower() == name:
            return value.decode("latin-1")
    return None


def _path_is_protected(path: str, protected_paths: Sequence[str]) -> bool:
    for prefix in protected_paths:
        if path == prefix or path.startswith(prefix.rstrip("/") + "/"):
            return True
    return False


async def _reject(
    send: Send,
    status: int,
    message: str,
    *,
    headers: Sequence[tuple[bytes, bytes]] = (),
) -> None:
    body = json.dumps({"error": message}).encode("utf-8")
    base_headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
        *headers,
    ]
    await send({"type": "http.response.start", "status": status, "headers": base_headers})
    await send({"type": "http.response.body", "body": body})


class BearerAuthMiddleware:
    """Pure-ASGI bearer-token + IP-allowlist guard (spec 6.2).

    * the allowlist applies to every HTTP request;
    * the token applies to *protected_paths* (default ``/mcp``) and only when
      a token is configured; *open_paths* carves unauthenticated exceptions
      out of that set (SP-06's admin API keeps ``/health`` open for discovery);
    * non-HTTP scopes (lifespan) pass straight through.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        token: str | None = None,
        allowed_networks: Sequence[ipaddress._BaseNetwork] = (),
        protected_paths: Sequence[str] = DEFAULT_PROTECTED_PATHS,
        open_paths: Sequence[str] = (),
    ) -> None:
        self.app = app
        self.token = token or None
        self.allowed_networks = tuple(allowed_networks)
        self.protected_paths = tuple(protected_paths)
        self.open_paths = tuple(open_paths)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        client = scope.get("client")
        client_host = client[0] if client else None
        if not client_address_allowed(client_host, self.allowed_networks):
            await _reject(send, 403, "Client address is not in the configured IP allowlist.")
            return

        path = scope.get("path", "")
        if (
            self.token
            and _path_is_protected(path, self.protected_paths)
            and not _path_is_protected(path, self.open_paths)
        ):
            header = _header(scope, b"authorization") or ""
            scheme, _, credentials = header.partition(" ")
            if scheme.lower() != "bearer" or not hmac.compare_digest(
                credentials.strip().encode("utf-8"), self.token.encode("utf-8")
            ):
                await _reject(
                    send,
                    401,
                    "Missing or invalid bearer token.",
                    headers=((b"www-authenticate", b'Bearer realm="subagent-mcp"'),),
                )
                return

        await self.app(scope, receive, send)
