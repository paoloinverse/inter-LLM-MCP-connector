# inter-LLM-MCP-connector

MCP server that exposes external multimodal LLMs (OpenAI, OpenAI-compatible, DeepSeek,
Anthropic, Google Gemini) as configurable **sub-agents**, plus a decoupled PySide6
control-plane GUI for network config, profile management and live query monitoring.

Distribution/package name: `subagent-mcp` (src layout, `src/subagent_mcp`).

## Status

**0.1.0** — all phases complete (SP-00…SP-08): kernel contracts, providers, multimodal
pipeline, orchestrator/MCP server, HTTP + STDIO transports, the unified CLI, the
localhost Admin API with SSE telemetry, the PySide6 control plane, end-to-end tests
and the documentation set. See `plans/` for the sub-plan breakdown and `tracking.md`
for the append-only status log.

## 10-minute quickstart

### A. GUI-first (recommended for a first run)

1. **Install** (Python 3.11+):

   ```bash
   git clone https://github.com/paoloinverse/inter-LLM-MCP-connector.git
   cd inter-LLM-MCP-connector
   pip install -e ".[gui]"
   ```

   > **Not on PyPI yet.** `pip install "subagent-mcp[gui]"` is the name this
   > project publishes under; until the first upload, install from the checkout
   > (above) or from a built wheel (`pip install "dist/subagent_mcp-0.1.0-py3-none-any.whl[gui]"`).

2. **Start the control plane**:

   ```bash
   subagent-mcp --gui
   ```

   The GUI adopts a running daemon or starts one (log: the user log directory).
   The status bar shows *Connected* and the telemetry pill turns *live*.

3. **Add a profile** in **Profiles & Providers**: pick a provider, a base URL
   (filled in for you), a model, and **Save**. The first profile becomes active.
   Store the API key with **Save key** (OS keyring; the value is never shown again).
   **Test & Fetch Models** lists the account's models.

4. **Start the listener** in **Server & Transports** (loopback + port `8765` is
   fine). Copy the Claude Desktop/Cursor snippet with **Copy snippet**.

5. **Connect a client** with the snippet (see [MCP clients](#mcp-clients)) and ask
   for a query. The row appears in **Live Activity**, with usage, thinking trace,
   saved files and warnings in the inspector.

### B. Headless (server, CI, no Qt)

From the checkout above, `pip install -e .` installs the daemon + CLI without Qt
(`pip install -e ".[extract]"` adds PDF/DOCX text extraction).

```bash
# 1. Create a profile (the id is a slug of the name; first profile becomes active)
subagent-mcp config profiles create "OpenAI fast" --provider openai --model gpt-4o-mini

# 2. Store the key in the OS keyring (prompts; never echoed)
subagent-mcp config key set openai-fast

# 3. Run the daemon in this terminal (MCP on 8765, Admin API on 8766)
subagent-mcp --daemon --host 127.0.0.1 --port 8765
```

On a headless Linux box without a Secret Service the OS keyring is unavailable.
The `memory` fallback is process-local: it works for `--stdio --mode standalone`
(the CLI process serves queries) and for keys saved through the GUI/Admin API
(they live in the daemon process), but `config key set` in a different process
cannot seed a daemon. Use a real keyring backend for a long-running daemon; see
[docs/troubleshooting.md](docs/troubleshooting.md#keyring-headless-linux).

In a second terminal, verify and query:

```bash
curl -s http://127.0.0.1:8766/status          # listener + counts
curl -s http://127.0.0.1:8765/health           # MCP listener health
```

From Python (official MCP SDK):

```python
import asyncio
from mcp import Client
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

async def main():
    async with create_mcp_http_client() as http:
        async with Client(streamable_http_client("http://127.0.0.1:8765/mcp", http_client=http)) as client:
            result = await client.call_tool(
                "query_subagent", {"prompt": "Reply with the single word: pong"}
            )
            print(result.content[0].text)

asyncio.run(main())
```

## MCP clients

Claude Desktop (`~/Library/Application Support/Claude/claude_desktop_config.json` on
macOS, `%APPDATA%\Claude\claude_desktop_config.json` on Windows):

```json
{
  "mcpServers": {
    "subagent-mcp": {
      "command": "subagent-mcp",
      "args": ["--stdio", "--mode", "proxy", "--url", "http://127.0.0.1:8765/mcp"]
    }
  }
}
```

Cursor (`~/.cursor/mcp.json`) adds `"type": "stdio"`. Use
`--mode standalone --profile <id>` instead of `--mode proxy --url …` to run
without a daemon. Full steps and the manual checklist: [docs/e2e-checklist.md](docs/e2e-checklist.md).

HTTP clients connect to `http://127.0.0.1:8765/mcp` (add
`Authorization: Bearer <token>` when the daemon binds a non-loopback interface).
TLS is never terminated in-app: put a TLS-terminating reverse proxy in front of any
non-loopback bind ([docs/security.md](docs/security.md)).

## What the server exposes

| Tool | Purpose |
| :-- | :-- |
| `query_subagent` | Dispatch a prompt + attachments + parameters to the active or named profile; returns text/thinking, media blocks, usage, warnings and saved files. |
| `list_profiles` | Profile ids, providers, models, the active pointer and capability flags. |
| `list_models` | Live model listing from the active or named profile's provider. |
| `subagent://outputs/{request_id}/{filename}` | Resource template for artifacts returned by a query. |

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
pip install -e ".[dev,gui]"      # [dev] alone does not include PySide6
ruff check .
pytest
```

Requires Python 3.11+.

## Running

```bash
# Profiles, keys and tokens
subagent-mcp config profiles list
subagent-mcp config profiles create "My profile" --provider deepseek --model deepseek-reasoner
subagent-mcp config key set my-profile          # prompts, never echoes
subagent-mcp config token generate

# HTTP daemon: loopback binds are open; non-loopback binds require a bearer token
subagent-mcp --daemon --host 127.0.0.1 --port 8765

# STDIO shim for Claude Desktop / Cursor / Cline (proxy to a daemon when one is
# running, otherwise standalone from the on-disk profiles)
subagent-mcp --stdio --profile my-profile
```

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
pip install -e ".[gui]"           # from the checkout; adds PySide6
subagent-mcp --gui                # adopts a running daemon, or starts one
subagent-mcp-gui                  # same, via the GUI script entry point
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

## Documentation

| Document | Contents |
| :-- | :-- |
| [Provider guides](docs/providers/README.md) | OpenAI / OpenAI-compatible, DeepSeek, Anthropic, Gemini: keys, models, thinking, parameter rules, multimodal limits. |
| [Security guide](docs/security.md) | Non-loopback binds, bearer tokens, IP allowlists, TLS reverse proxy, Admin API exposure, secrets and File-I/O. |
| [Troubleshooting](docs/troubleshooting.md) | Keyring headless, NIC/port binding, SSE reconnects, cancel behaviour, listener persistence, paths and diagnostics. |
| [Packaging](docs/packaging.md) | Extras, entry points, wheel build, fresh-venv acceptance, per-OS paths and keyring backends, PyInstaller note. |
| [E2E checklist](docs/e2e-checklist.md) | Automated evidence, Claude Desktop/Cursor steps, concurrency test, real-provider smoke tests. |
| [Kernel schema policy](docs/kernel-schema-policy.md) | The frozen contract v1, additive vs breaking changes, migrations and review process. |
| [GUI manual test](docs/gui-manual-test.md) | The desktop-only checklist for the control plane. |

## License

Apache-2.0 — see `LICENSE`. The license decision for the release is Apache-2.0
(permissive, patent grant, compatible with the bundled SDKs' licenses).
