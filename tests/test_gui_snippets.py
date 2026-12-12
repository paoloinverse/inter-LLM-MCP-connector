"""SP-07 snippet generation for Claude Desktop and Cursor (pure functions)."""

from __future__ import annotations

import json

import pytest

from subagent_mcp.gui.snippets import (
    CLIENT_CLAUDE,
    CLIENT_CURSOR,
    MODE_PROXY,
    MODE_STANDALONE,
    build_snippet,
    default_daemon_url,
    render_snippet,
    stdio_args,
)


def test_proxy_args_carry_url_and_profile():
    args = stdio_args(
        profile_id="work", mode=MODE_PROXY, daemon_url="http://127.0.0.1:8765/mcp"
    )
    assert args == [
        "--stdio",
        "--mode",
        "proxy",
        "--url",
        "http://127.0.0.1:8765/mcp",
        "--profile",
        "work",
    ]


def test_standalone_args_never_include_url():
    args = stdio_args(profile_id=None, mode=MODE_STANDALONE, daemon_url="http://ignored")
    assert args == ["--stdio", "--mode", "standalone"]


def test_claude_snippet_shape():
    snippet = build_snippet(profile_id="work", daemon_url="http://127.0.0.1:8765/mcp")
    entry = snippet["mcpServers"]["subagent-mcp"]
    assert entry["command"] == "subagent-mcp"
    assert entry["args"][0] == "--stdio"
    assert "type" not in entry


def test_cursor_snippet_declares_stdio_type():
    snippet = build_snippet(profile_id="work", client=CLIENT_CURSOR)
    entry = snippet["mcpServers"]["subagent-mcp"]
    assert entry["type"] == "stdio"
    assert entry["args"][-2:] == ["--profile", "work"]


def test_env_and_custom_command_are_kept():
    snippet = build_snippet(
        profile_id=None,
        client=CLIENT_CLAUDE,
        command="/opt/bin/subagent-mcp",
        env={"SUBAGENT_MCP_KEYRING_BACKEND": "memory"},
    )
    entry = snippet["mcpServers"]["subagent-mcp"]
    assert entry["command"] == "/opt/bin/subagent-mcp"
    assert entry["env"] == {"SUBAGENT_MCP_KEYRING_BACKEND": "memory"}
    assert "--profile" not in entry["args"]


def test_render_snippet_is_pretty_json():
    text = render_snippet(build_snippet(profile_id="work"))
    assert text.endswith("\n")
    assert json.loads(text)["mcpServers"]["subagent-mcp"]["args"]


def test_default_daemon_url_brackets_ipv6():
    assert default_daemon_url() == "http://127.0.0.1:8765/mcp"
    assert default_daemon_url(host="::1") == "http://[::1]:8765/mcp"


def test_invalid_mode_or_client_raises():
    with pytest.raises(ValueError):
        stdio_args(mode="telepathy")
    with pytest.raises(ValueError):
        build_snippet(client="notepad")
