# End-to-End Checklist (SP-08)

Two layers of evidence:

1. **Automated, offline** - runs in CI, no keys, no network. This is the
   regression gate and the fallback when real providers are flaky.
2. **Manual, real clients/providers** - the checklist a human runs on a desktop
   with Claude Desktop / Cursor and real API keys.

## 1. Automated evidence (offline)

| Check | Command | What it proves |
| :-- | :-- | :-- |
| Daemon E2E | `pytest -q tests/test_e2e_daemon.py` | Real `subagent-mcp --daemon` subprocess, real MCP Streamable HTTP client, **12 concurrent multimodal queries**, admin cancel answered as `is_error`, clean SIGTERM (exit 0). |
| STDIO proxy + standalone | `pytest -q tests/test_stdio_transport.py` | Real `subagent-mcp --stdio` subprocess in both modes; proxy forwards to a daemon, standalone resolves a keyring key and calls an OpenAI-compatible upstream. |
| GUI control plane | `pytest -q tests/test_gui_*.py` | Four tabs, SSE telemetry, cancel button, 300-event burst without freezing, real daemon spawn/stop. |
| Full suite + lint | `pytest && ruff check .` | Regression sweep. |

### Recorded run

| Field | Value |
| :-- | :-- |
| Date | 2026-12-12, re-run 2026-12-13 |
| OS | **Linux** (headless sandbox, `QT_QPA_PLATFORM=offscreen`) |
| Python | 3.13.12 |
| mcp SDK | 2.3.0 |
| PySide6 | 6.12.1 |
| Suite | 575 passed, 9 skipped (4x2 opt-in smoke + 1 environment-dependent), 1 warning; ruff clean. Same suite green in CI on 3.11, 3.12 and 3.13. |
| Result | Automated E2E + packaging smoke pass. Claude Desktop and Cursor desktop apps are **not installable in this headless environment** (no display, no app packages), and the project owner has no Claude/ChatGPT subscription, so sections 2 and 3 stay unticked by design: they are optional manual checks for anyone who has the apps. The identical STDIO wire path is validated with the official MCP SDK client (`mcp.Client` over `StdioServerParameters`) in proxy and standalone modes. Real-provider smoke tests pass against DeepSeek and Gemini (section 5). |

## 2. Claude Desktop (STDIO)

Config file:

* macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`
* Windows: `%APPDATA%\Claude\claude_desktop_config.json`

Proxy mode (recommended: one daemon, unified GUI monitoring, pooled clients):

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

Standalone mode (Claude spawns its own process; no daemon needed):

```json
{
  "mcpServers": {
    "subagent-mcp": {
      "command": "subagent-mcp",
      "args": ["--stdio", "--mode", "standalone", "--profile", "openai-fast"]
    }
  }
}
```

Steps:

- [ ] Start the daemon for proxy mode (`subagent-mcp --daemon --host 127.0.0.1 --port 8765`).
- [ ] Paste the snippet, quit Claude Desktop completely (menu bar/tray, not just the window) and reopen it.
- [ ] The tools list shows `query_subagent`, `list_profiles`, `list_models`.
- [ ] Ask: *Use query_subagent with profile `openai-fast` to reply with the single word pong.*
- [ ] The GUI (Tab 4) shows the query row, then `completed` with usage and the answer.
- [ ] Ask for a query with an image/PDF attachment; the inspector shows the attachment summary and saved files.
- [ ] Cancel a long-running query from the GUI: the row turns `cancelled`, Claude receives a tool error, and the next tool call in the same chat still works.
- [ ] Repeat with the standalone snippet (stop the daemon first or keep it; standalone ignores it).

## 3. Cursor (STDIO)

Config file: `~/.cursor/mcp.json` (global) or `.cursor/mcp.json` in a project.
Cursor requires the explicit `"type": "stdio"` for local servers:

```json
{
  "mcpServers": {
    "subagent-mcp": {
      "type": "stdio",
      "command": "subagent-mcp",
      "args": ["--stdio", "--mode", "proxy", "--url", "http://127.0.0.1:8765/mcp"]
    }
  }
}
```

Steps:

- [ ] Cursor Settings -> MCP: the server is listed and the tools are discovered.
- [ ] In Agent mode, ask for a query; the tool call succeeds and the GUI shows it.
- [ ] Switch the snippet to standalone (`--mode standalone --profile ...`), reload the MCP servers, and repeat.
- [ ] Confirm the Cursor process can see `subagent-mcp` on `PATH` (install it in the same environment Cursor uses, or use an absolute command path).

## 4. MCP HTTP client (10+ concurrent)

The automated daemon test covers this. To reproduce manually with a Python client:

```python
import asyncio
from mcp import Client
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

async def main():
    async with create_mcp_http_client() as http:
        async with Client(streamable_http_client("http://127.0.0.1:8765/mcp", http_client=http)) as client:
            await asyncio.gather(*[
                client.call_tool("query_subagent", {"prompt": f"query {i}"})
                for i in range(12)
            ])

asyncio.run(main())
```

- [ ] 12 calls complete; the GUI table shows 12 rows (newest first).
- [ ] With `connection.max_concurrency` set to 4, no more than 4 upstream calls run at once.
- [ ] Cancel one call from the GUI while the others run; only that call fails.

## 5. Real-provider smoke tests

These are opt-in and never run in CI:

```bash
SUBAGENT_MCP_SMOKE=1 \
OPENAI_API_KEY=... DEEPSEEK_API_KEY=... ANTHROPIC_API_KEY=... GOOGLE_API_KEY=... \
  pytest -q tests/test_smoke_providers.py -s
```

Options:

* `SUBAGENT_MCP_SMOKE_MODEL_OPENAI` (and `_DEEPSEEK`, `_ANTHROPIC`, `_GEMINI`) pins a model; otherwise a cheap model is chosen from the live listing.
* `SUBAGENT_MCP_SMOKE_MULTIMODAL=1` also sends a 1x1 PNG to providers whose adapter advertises vision.

Each provider test does one model listing and one short completion. The model is
picked from the live listing (`*-latest` alias first, then the provider hint,
skipping TTS/image/embedding models) and the test walks up to four candidates,
because providers keep retired ids in their listings - Gemini still lists
`gemini-2.5-flash`, which now answers 404 "no longer available to new users".
Record the models used and the date in this table when you run it:

| Provider | Model | Text | Image | Date | Notes |
| :-- | :-- | :-- | :-- | :-- | :-- |
| OpenAI | | | | | no key supplied yet |
| DeepSeek | `deepseek-flash` | pass | n/a (adapter is text-only) | 2026-12-13 | reply `pong`, 38 in / 19 out tokens incl. 16 thinking |
| Anthropic | | | | | no key supplied yet |
| Gemini | `gemini-3.1-flash-lite` | pass | pass | 2026-12-13 | reply `pong`; 1x1 PNG -> "The image is completely black."; `gemini-2.5-flash` is retired for new accounts |

### Live end-to-end run (daemon + MCP client + real API)

On 2026-12-13 the whole stack was driven against both live providers: daemon
started with `--daemon` and `SUBAGENT_MCP_KEYRING_BACKEND=memory` (no OS keyring
in the sandbox), profiles and keys created through the Admin API, then
`query_subagent` over a real MCP Streamable HTTP session.

| Profile | Model | Result | Usage | Latency |
| :-- | :-- | :-- | :-- | :-- |
| `deepseek-live` | `deepseek-flash` | `live ok` | 38 in / 20 out (17 thinking) | 0.82 s |
| `gemini-live` | `gemini-3.1-flash-lite` | `Live ok.` | 9 in / 3 out | 0.78 s |

`/queries` reported `completed: 2`, the MCP session survived for a second call,
and the daemon exited 0 on SIGTERM. This run found and fixed two Gemini adapter
bugs that the offline fakes could not see: the SDK timeout is in milliseconds
(every live call was rejected with "deadline 1s is too short") and the output
token count is `candidates_token_count` (it always reported 0).

## 6. Acceptance summary

| Criterion (plans/SP-08) | Status |
| :-- | :-- |
| E2E checklist passes on at least one OS | **Linux** - automated E2E, packaging smoke and live DeepSeek/Gemini queries; desktop-app sections 2-3 are optional and unticked (no subscription, headless host) |
| `pip install .` -> `--daemon`, `--stdio`, `--gui` work | Wheel installed in a fresh venv with `[gui,extract]`; all three entry points smoke-tested |
| Docs take a new user install -> first query -> GUI in <10 min | README quickstart (GUI-first and headless paths) |
