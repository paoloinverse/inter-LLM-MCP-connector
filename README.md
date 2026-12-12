# inter-LLM-MCP-connector

MCP server that exposes external multimodal LLMs (OpenAI, OpenAI-compatible, DeepSeek,
Anthropic, Google Gemini) as configurable **sub-agents**, plus a decoupled PySide6
control-plane GUI for network config, profile management and live query monitoring.

Distribution/package name: `subagent-mcp` (src layout, `src/subagent_mcp`).

## Status

Phases 1–2 complete (SP-00…SP-04); **SP-05** (Streamable HTTP + STDIO transports,
binding security and the unified CLI) complete. SP-06 (admin API/telemetry), SP-07 (GUI)
and SP-08 (integration/docs) remain. See `plans/` for the sub-plan breakdown and
`tracking.md` for the append-only status log.

## Layout

```text
src/subagent_mcp/
  schema/      # kernel: pure Pydantic v2 contracts, no I/O (frozen v1 after SP-00)
  core/        # orchestrator, profile store, secrets, events, file pipeline
  providers/   # adapter implementations + parameter sanitization
  transports/  # MCP server, streamable HTTP, STDIO shim, admin API, CLI
  gui/         # PySide6 control plane (SP-07)
```

## Development quickstart

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
ruff check .
pytest
```

Requires Python 3.11+.

## Running

```bash
# Profiles, keys and tokens
subagent-mcp config profiles list
subagent-mcp config key set my-profile          # prompts, never echoes
subagent-mcp config token generate

# HTTP daemon: loopback binds are open; non-loopback binds require a bearer token
subagent-mcp --daemon --host 127.0.0.1 --port 8765

# STDIO shim for Claude Desktop / Cursor / Cline (proxy to a daemon when one is
# running, otherwise standalone from the on-disk profiles)
subagent-mcp --stdio --profile my-profile
```

Claude Desktop-style client configuration:

```json
{
  "mcpServers": {
    "subagent-mcp": {
      "command": "subagent-mcp",
      "args": ["--stdio", "--profile", "my-profile"]
    }
  }
}
```

HTTP clients connect to `http://127.0.0.1:8765/mcp` (add
`Authorization: Bearer <token>` when the daemon binds a non-loopback interface).
TLS is never terminated in-app: put a TLS-terminating reverse proxy in front of any
non-loopback bind.

### Admin API (localhost control plane)

`--daemon` also serves a **localhost-only** Admin API on `127.0.0.1:8766`
(`--admin-port`, `0` = ephemeral; `--no-admin` disables it). It is what the GUI
(SP-07) and headless tooling drive: status, profile CRUD + hot reload, listener
start/stop/rebind/token regeneration, File-I/O policy, query listing/cancel and
an SSE telemetry stream. Optional `--admin-token` (or
`$SUBAGENT_MCP_ADMIN_TOKEN`) adds bearer auth; `/health` stays open.

```bash
curl -s http://127.0.0.1:8766/status
curl -s http://127.0.0.1:8766/profiles
curl -s -X POST http://127.0.0.1:8766/profiles/my-profile/activate
curl -s -X POST http://127.0.0.1:8766/listener/rebind \
     -H 'content-type: application/json' -d '{"host":"127.0.0.1","port":8765}'
curl -sN http://127.0.0.1:8766/events            # query_*, profile_changed, ...
```

SSE events carry an `id:` (usable as `Last-Event-ID` to replay from the bus
history), an `event:` name and a JSON `data:` payload; slow consumers get a
bounded queue and are told how many events were dropped.

## License

Apache-2.0 — see `LICENSE`.
