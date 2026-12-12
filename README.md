# inter-LLM-MCP-connector

MCP server that exposes external multimodal LLMs (OpenAI, OpenAI-compatible, DeepSeek,
Anthropic, Google Gemini) as configurable **sub-agents**, plus a decoupled PySide6
control-plane GUI for network config, profile management and live query monitoring.

Distribution/package name: `subagent-mcp` (src layout, `src/subagent_mcp`).

## Status

Phases 1–3 complete (SP-00…SP-06): kernel contracts, providers, multimodal pipeline,
orchestrator/MCP server, HTTP + STDIO transports, the unified CLI and the localhost
Admin API with SSE telemetry. **SP-07** (the PySide6 control plane) is complete as well;
SP-08 (integration, packaging and docs) remains. See `plans/` for the sub-plan breakdown
and `tracking.md` for the append-only status log.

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

## Control plane (GUI)

```bash
pip install -e ".[gui]"        # adds PySide6
subagent-mcp --gui             # adopts a running daemon, or starts one
subagent-mcp-gui               # same, via the GUI script entry point
```

The GUI is a pure client of the Admin API and its SSE stream — it never imports
the daemon's objects, so the Qt event loop never performs LLM I/O and the daemon
survives GUI restarts. Four tabs: **Server & Transports** (interface, port,
token + regenerate, start/stop/restart, STDIO snippet for Claude Desktop/Cursor),
**Profiles & Providers** (sidebar, keyring-backed API keys, Test & Fetch Models),
**Parameters & Policy** (system prompt, thinking policy, provider-aware sampling
tooltips, File-I/O), and **Live Activity** (query table + split inspector with
effective parameters, thinking trace, final response, saved files and warnings).

`--admin-url`, `--admin-token` (or `$SUBAGENT_MCP_ADMIN_TOKEN`), `--no-spawn`
(require an already-running daemon) and `--no-tray` are available. Closing the
window minimizes to the system tray; quitting from the tray stops a daemon the GUI
started and leaves an adopted one running. Manual acceptance steps:
`docs/gui-manual-test.md`.

## License

Apache-2.0 — see `LICENSE`.
