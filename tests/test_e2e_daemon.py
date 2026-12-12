"""SP-08 end-to-end: a real daemon, a real MCP HTTP client, no network.

The daemon is a **separate process** started through the console entry point's
module form (``python -m subagent_mcp --daemon``). Its profile points at a
local OpenAI-compatible upstream implemented in this test, so the whole stack
is exercised for real: CLI -> runtime -> orchestrator -> OpenAI adapter ->
httpx -> upstream, and MCP client -> Streamable HTTP -> daemon.

Covered here (plans/SP-08 scope 1):
* 12 concurrent multimodal ``query_subagent`` calls (one image each) through a
  single MCP session;
* the operator-cancel path from the Admin API: the MCP client receives a
  normal ``is_error`` tool result (SP-08 regression for the SDK writer
  ``IndexError``) and the session survives;
* clean SIGTERM shutdown.

The desktop clients (Claude Desktop, Cursor) speak the same STDIO wire; their
exact configuration is in ``docs/e2e-checklist.md`` and the manual checklist.
"""

from __future__ import annotations

import asyncio
import base64 as b64
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from provider_fixtures import make_profile
from subagent_mcp.core.secrets import make_keyring_ref
from subagent_mcp.core.store import ProfileStore
from transport_fixtures import mcp_http_client, serve_app

REPO_ROOT = Path(__file__).resolve().parents[1]

#: 1x1 transparent PNG (same bytes as the SP-04 tests).
PNG_BYTES = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
    "890000000a49444154789c6300010000050001"
    "0d0a2db40000000049454e44ae426082"
)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _image_attachment() -> dict[str, Any]:
    return {
        "source_type": "base64",
        "data": b64.b64encode(PNG_BYTES).decode("ascii"),
        "mime_type": "image/png",
        "filename": "pixel.png",
    }


class MockUpstream:
    """OpenAI-compatible upstream that records concurrency and multimodal input."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.in_flight = 0
        self.peak_in_flight = 0
        self.delay = 0.15
        self.slow_seconds = 60.0
        self._lock = asyncio.Lock()

    def app(self) -> Starlette:
        async def chat(request):  # type: ignore[no-untyped-def]
            body = await request.json()
            messages = body.get("messages") or []
            prompt = " ".join(
                str(part.get("text", ""))
                for message in messages
                if isinstance(message.get("content"), list)
                for part in message["content"]
                if part.get("type") == "text"
            )
            images = sum(
                1
                for message in messages
                if isinstance(message.get("content"), list)
                for part in message["content"]
                if part.get("type") == "image_url"
            )
            async with self._lock:
                self.requests.append({"body": body, "images": images})
                self.in_flight += 1
                self.peak_in_flight = max(self.peak_in_flight, self.in_flight)
            try:
                if "slow" in prompt:
                    await asyncio.sleep(self.slow_seconds)
                else:
                    await asyncio.sleep(self.delay)
                return JSONResponse(
                    {
                        "id": f"chatcmpl-{len(self.requests)}",
                        "object": "chat.completion",
                        "created": 1700000000,
                        "model": body.get("model", "local-model"),
                        "choices": [
                            {
                                "index": 0,
                                "message": {
                                    "role": "assistant",
                                    "content": f"mock answer; saw {images} image(s)",
                                },
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {
                            "prompt_tokens": 7,
                            "completion_tokens": 5,
                            "total_tokens": 12,
                        },
                    }
                )
            finally:
                async with self._lock:
                    self.in_flight -= 1

        async def models(request):  # type: ignore[no-untyped-def]
            return JSONResponse(
                {"object": "list", "data": [{"id": "local-model", "object": "model"}]}
            )

        return Starlette(
            routes=[
                Route("/v1/chat/completions", chat, methods=["POST"]),
                Route("/v1/models", models, methods=["GET"]),
            ]
        )


def _write_config(config_dir: Path, upstream_url: str) -> None:
    store = ProfileStore(config_dir)
    profile = make_profile(
        "openai_compat",
        profile_id="local",
        base_url=f"{upstream_url}/v1",
        model="local-model",
    )
    profile.keyring_ref = make_keyring_ref("local")
    profile.connection.max_concurrency = 16
    store.save_profile(profile)
    store.set_active_profile("local")


def _daemon_env(tmp_path: Path) -> dict[str, str]:
    keyring_dir = tmp_path / "keyring"
    keyring_dir.mkdir()
    (keyring_dir / "fake_keyring_backend.py").write_text(
        (Path(__file__).parent / "fake_keyring_backend.py").read_text()
    )
    env = dict(os.environ)
    env.update(
        {
            "PYTHONPATH": str(keyring_dir),
            "PYTHON_KEYRING_BACKEND": "fake_keyring_backend.FakeKeyring",
            "FAKE_KEYRING_PASSWORD": "sk-e2e-key",
        }
    )
    return env


async def _wait_http(url: str, timeout: float = 30.0) -> httpx.Response:
    deadline = time.monotonic() + timeout
    last: Exception | None = None
    async with httpx.AsyncClient(timeout=5.0) as client:
        while time.monotonic() < deadline:
            try:
                response = await client.get(url)
                if response.status_code == 200:
                    return response
                last = RuntimeError(f"{url} -> HTTP {response.status_code}")
            except Exception as exc:  # noqa: BLE001 - startup polling
                last = exc
            await asyncio.sleep(0.1)
    raise AssertionError(f"timed out waiting for {url}: {last}")


async def test_daemon_e2e_concurrency_multimodal_and_operator_cancel(tmp_path):
    mock = MockUpstream()
    async with serve_app(mock.app()) as upstream_url:
        config_dir = tmp_path / "config"
        _write_config(config_dir, upstream_url)
        port, admin_port = _free_port(), _free_port()
        log_path = tmp_path / "daemon.log"
        log_file = log_path.open("w")
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "subagent_mcp",
                "--daemon",
                "--config-dir",
                str(config_dir),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--admin-port",
                str(admin_port),
                "--log-level",
                "warning",
            ],
            cwd=str(REPO_ROOT),
            env=_daemon_env(tmp_path),
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
        try:
            await _wait_http(f"http://127.0.0.1:{admin_port}/health")
            status = json.loads(
                (await _wait_http(f"http://127.0.0.1:{admin_port}/status")).text
            )
            assert status["listener"]["running"] is True
            assert status["listener"]["port"] == port

            async with mcp_http_client(f"http://127.0.0.1:{port}/mcp") as client:
                tools = (await client.list_tools()).tools
                assert [tool.name for tool in tools] == [
                    "query_subagent",
                    "list_profiles",
                    "list_models",
                ]

                calls = [
                    client.call_tool(
                        "query_subagent",
                        {
                            "prompt": f"describe image {index}",
                            "attachments": [_image_attachment()],
                        },
                    )
                    for index in range(12)
                ]
                results = await asyncio.wait_for(asyncio.gather(*calls), timeout=60)
                assert all(result.is_error is not True for result in results)
                assert all(
                    result.structured_content["metadata"]["usage"]["input_tokens"] == 7
                    and result.structured_content["metadata"]["usage"]["output_tokens"] == 5
                    for result in results
                )

                # 12 concurrent multimodal requests reached the upstream, each
                # carrying exactly one image, and they really overlapped.
                assert len(mock.requests) == 12
                assert all(request["images"] == 1 for request in mock.requests)
                assert mock.peak_in_flight >= 2

                # -- operator cancel: clean tool error, session still usable --
                mock.slow_seconds = 60.0
                slow = asyncio.create_task(
                    client.call_tool("query_subagent", {"prompt": "slow query"})
                )
                # Wait until the upstream call is genuinely in flight, so the
                # cancel exercises the abort-the-upstream-request path.
                for _ in range(200):
                    if any(
                        "slow query" in json.dumps(request["body"])
                        for request in mock.requests
                    ):
                        break
                    await asyncio.sleep(0.05)
                else:
                    raise AssertionError("slow query never reached the upstream")
                assert mock.in_flight >= 1
                async with httpx.AsyncClient(
                    base_url=f"http://127.0.0.1:{admin_port}", timeout=10.0
                ) as admin:
                    active: list[dict[str, Any]] = []
                    for _ in range(100):
                        active = (await admin.get("/queries?status=active")).json()[
                            "queries"
                        ]
                        if active:
                            break
                        await asyncio.sleep(0.05)
                    assert active, "slow query never appeared in the registry"
                    request_id = active[0]["request_id"]
                    cancelled = await admin.post(f"/queries/{request_id}/cancel")
                    assert cancelled.status_code == 200
                    assert cancelled.json()["cancelled"] is True

                result = await asyncio.wait_for(slow, timeout=15)
                assert result.is_error is True
                assert "cancelled" in result.content[0].text.lower()

                after = await client.call_tool(
                    "query_subagent", {"prompt": "after cancel"}
                )
                assert after.is_error is not True

            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{admin_port}", timeout=10.0
            ) as admin:
                queries = (await admin.get("/queries?limit=100")).json()
                assert queries["counts"]["completed"] == 13
                assert queries["counts"]["cancelled"] == 1
                assert queries["counts"]["failed"] == 0
        finally:
            proc.terminate()
            try:
                code = proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                proc.kill()
                code = proc.wait(timeout=10)
            log_file.close()
            log_tail = log_path.read_text()[-4000:]
            assert code == 0, f"daemon exited {code}\n--- daemon log ---\n{log_tail}"
