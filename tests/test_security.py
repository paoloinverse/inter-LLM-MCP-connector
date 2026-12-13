"""SP-05 binding security (spec 6.2): bearer auth + IP allowlist middleware."""

from __future__ import annotations

import httpx
import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from subagent_mcp.core.errors import ListenerConfigError
from subagent_mcp.transports.security import (
    BearerAuthMiddleware,
    client_address_allowed,
    generate_auth_token,
    parse_allowed_networks,
)


async def _ok(request):
    return JSONResponse({"ok": True})


def _app(**middleware_kwargs) -> Starlette:
    app = Starlette(
        routes=[
            Route("/mcp", _ok, methods=["GET", "POST"]),
            Route("/health", _ok, methods=["GET"]),
        ]
    )
    return BearerAuthMiddleware(app, **middleware_kwargs)


def _client(app, *, host: str = "127.0.0.1") -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=(host, 4321)),
        base_url="http://testserver",
    )


def test_generate_auth_token_is_urlsafe_and_unique():
    first, second = generate_auth_token(), generate_auth_token()
    assert first != second
    assert len(first) >= 43
    assert all(ch.isalnum() or ch in "-_" for ch in first)
    with pytest.raises(ValueError):
        generate_auth_token(8)


def test_parse_allowed_networks_accepts_ips_and_cidrs():
    networks = parse_allowed_networks(["127.0.0.1", "10.0.0.0/8", "2001:db8::/32", ""])
    assert len(networks) == 3
    with pytest.raises(ListenerConfigError, match="Invalid IP allowlist"):
        parse_allowed_networks(["not-an-ip"])


def test_client_address_allowed_matches_families():
    networks = parse_allowed_networks(["10.0.0.0/8", "2001:db8::/32"])
    assert client_address_allowed("10.1.2.3", networks)
    assert client_address_allowed("2001:db8::9", networks)
    assert client_address_allowed("2001:db8::9%eth0", networks)
    assert not client_address_allowed("192.168.1.5", networks)
    assert not client_address_allowed(None, networks)
    assert client_address_allowed(None, ())  # no allowlist = allow all


async def test_without_token_everything_is_open():
    async with _client(_app()) as client:
        assert (await client.get("/mcp")).status_code == 200
        assert (await client.get("/health")).status_code == 200


async def test_token_protects_mcp_only():
    app = _app(token="secret-token")
    async with _client(app) as client:
        missing = await client.post("/mcp")
        assert missing.status_code == 401
        assert missing.headers["www-authenticate"].startswith("Bearer")

        wrong = await client.post("/mcp", headers={"Authorization": "Bearer nope"})
        assert wrong.status_code == 401

        bad_scheme = await client.post("/mcp", headers={"Authorization": "Basic secret-token"})
        assert bad_scheme.status_code == 401

        good = await client.post("/mcp", headers={"Authorization": "Bearer secret-token"})
        assert good.status_code == 200

        assert (await client.get("/health")).status_code == 200


async def test_token_protects_subpaths():
    async with _client(_app(token="t")) as client:
        response = await client.post("/mcp/session/abc")
        assert response.status_code == 401


async def test_non_ascii_token_header_is_rejected_not_crashed():
    async with _client(_app(token="secret")) as client:
        response = await client.post(
            "/mcp", headers=[(b"authorization", "Bearer sécret".encode("latin-1"))]
        )
        assert response.status_code == 401


async def test_allowlist_blocks_and_allows():
    networks = parse_allowed_networks(["10.0.0.0/8"])
    async with _client(_app(token="t", allowed_networks=networks)) as client:
        blocked = await client.get("/health")
        assert blocked.status_code == 403
        assert "allowlist" in blocked.json()["error"]

    allowed = parse_allowed_networks(["127.0.0.0/8"])
    async with _client(_app(token="t", allowed_networks=allowed)) as client:
        response = await client.get("/health")
        assert response.status_code == 200


async def test_allowlist_applies_before_token():
    networks = parse_allowed_networks(["10.0.0.0/8"])
    async with _client(_app(token="t", allowed_networks=networks)) as client:
        response = await client.post(
            "/mcp", headers={"Authorization": "Bearer t"}
        )
        assert response.status_code == 403
