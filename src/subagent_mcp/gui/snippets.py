"""MCP client configuration snippets for the STDIO shim (SP-07 Tab 1).

Pure functions (no Qt): the tab renders ``json.dumps(build_snippet(...))``
and the tests assert the exact argv the shim will see. Two client formats:

* ``claude`` - Claude Desktop's ``claude_desktop_config.json`` ``mcpServers``.
* ``cursor`` - Cursor's ``mcp.json``; same shape plus the explicit
  ``"type": "stdio"`` Cursor documents for local servers.
"""

from __future__ import annotations

import json
from typing import Any

#: STDIO shim modes (``subagent-mcp --stdio --mode ...``, SP-05).
MODE_PROXY = "proxy"
MODE_STANDALONE = "standalone"
MODES = (MODE_PROXY, MODE_STANDALONE)

#: Snippet dialects.
CLIENT_CLAUDE = "claude"
CLIENT_CURSOR = "cursor"
CLIENTS = (CLIENT_CLAUDE, CLIENT_CURSOR)

CLIENT_LABELS = {
    CLIENT_CLAUDE: "Claude Desktop",
    CLIENT_CURSOR: "Cursor",
}
MODE_LABELS = {
    MODE_PROXY: "Proxy to daemon",
    MODE_STANDALONE: "Standalone (own process)",
}

#: Server key inside ``mcpServers``.
SERVER_NAME = "subagent-mcp"


def stdio_args(
    *,
    profile_id: str | None = None,
    mode: str = MODE_PROXY,
    daemon_url: str | None = None,
) -> list[str]:
    """The argv the MCP client should spawn (after the command itself)."""
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}, got {mode!r}")
    args = ["--stdio", "--mode", mode]
    if mode == MODE_PROXY and daemon_url:
        args += ["--url", daemon_url]
    if profile_id:
        args += ["--profile", profile_id]
    return args


def build_snippet(
    *,
    profile_id: str | None = None,
    mode: str = MODE_PROXY,
    daemon_url: str | None = None,
    client: str = CLIENT_CLAUDE,
    command: str = "subagent-mcp",
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Full config object for *client* (ready to paste into the client file)."""
    if client not in CLIENTS:
        raise ValueError(f"client must be one of {CLIENTS}, got {client!r}")
    entry: dict[str, Any] = {
        "command": command,
        "args": stdio_args(profile_id=profile_id, mode=mode, daemon_url=daemon_url),
    }
    if env:
        entry["env"] = dict(env)
    if client == CLIENT_CURSOR:
        entry = {"type": "stdio", **entry}
    return {"mcpServers": {SERVER_NAME: entry}}


def render_snippet(snippet: dict[str, Any]) -> str:
    """Pretty JSON text for the copy box."""
    return json.dumps(snippet, indent=2) + "\n"


def default_daemon_url(host: str = "127.0.0.1", port: int = 8765, path: str = "/mcp") -> str:
    """MCP endpoint URL for proxy mode (SP-05 defaults)."""
    display = f"[{host}]" if ":" in host and not host.startswith("[") else host
    return f"http://{display}:{port}{path}"


__all__ = [
    "CLIENTS",
    "CLIENT_CLAUDE",
    "CLIENT_CURSOR",
    "CLIENT_LABELS",
    "MODES",
    "MODE_LABELS",
    "MODE_PROXY",
    "MODE_STANDALONE",
    "SERVER_NAME",
    "build_snippet",
    "default_daemon_url",
    "render_snippet",
    "stdio_args",
]
