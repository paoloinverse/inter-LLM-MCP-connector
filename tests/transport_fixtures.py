"""Shared helpers for SP-05 transport tests (real sockets, no network)."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from typing import Any

import uvicorn
from mcp import Client
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from subagent_mcp.core.artifacts import ArtifactSink
from subagent_mcp.core.orchestrator import QueryOrchestrator
from subagent_mcp.core.store import ProfileStore


class _QuietServer(uvicorn.Server):
    def install_signal_handlers(self) -> None:  # pragma: no cover - trivial
        pass


@contextlib.asynccontextmanager
async def serve_app(app: Any) -> AsyncIterator[str]:
    """Run *app* on 127.0.0.1:0; yields the base URL."""
    config = uvicorn.Config(
        app,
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
            if task.done():
                task.result()
            await asyncio.sleep(0.01)
        else:
            raise RuntimeError("uvicorn did not start")
        port = server.servers[0].sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        try:
            await asyncio.wait_for(task, 10)
        except TimeoutError:
            server.force_exit = True
            await asyncio.gather(task, return_exceptions=True)


@contextlib.asynccontextmanager
async def mcp_http_client(url: str, token: str | None = None) -> AsyncIterator[Client]:
    """An MCP client on the Streamable HTTP transport, optionally authenticated."""
    from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

    headers = {"Authorization": f"Bearer {token}"} if token else None
    async with create_mcp_http_client(headers=headers) as http_client:
        transport = streamable_http_client(url, http_client=http_client)
        async with Client(transport, raise_exceptions=True) as client:
            yield client


def build_mock_environment(tmp_path):
    """(store, adapter, orchestrator) with one active profile 'work'."""
    from test_orchestrator import MockAdapter, add_profile

    store = ProfileStore(config_dir=tmp_path / "config")
    add_profile(store, "work", active=True)
    adapter = MockAdapter()
    sink = ArtifactSink(output_dir=tmp_path / "outputs", inline_threshold_bytes=1024)
    orchestrator = QueryOrchestrator(
        store, adapter_factory=lambda profile: adapter, sink=sink
    )
    return store, adapter, orchestrator


def openai_chat_app(answer: str = "hello from mock upstream") -> Starlette:
    """Minimal OpenAI-compatible endpoint for the standalone STDIO smoke test."""

    async def chat(request):
        body = await request.json()
        return JSONResponse(
            {
                "id": "chatcmpl-mock",
                "object": "chat.completion",
                "created": 1700000000,
                "model": body.get("model", "local-model"),
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": answer},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
            }
        )

    async def models(request):
        return JSONResponse(
            {"object": "list", "data": [{"id": "local-model", "object": "model"}]}
        )

    return Starlette(
        routes=[
            Route("/v1/chat/completions", chat, methods=["POST"]),
            Route("/v1/models", models, methods=["GET"]),
        ]
    )
