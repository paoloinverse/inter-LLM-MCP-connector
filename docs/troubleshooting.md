# Troubleshooting

Start with the daemon's own output: the CLI prints the MCP URL, admin URL and
auth mode at startup. The GUI writes a spawned daemon's log to
`<user log dir>/gui-daemon.log` (see [paths](#where-things-live)).

## Keyring headless (Linux)

**Symptom:** every command that needs a key fails with

```
No usable OS keyring backend (Keyring: NoKeyringError). The headless fallback is
set SUBAGENT_MCP_KEYRING_BACKEND=memory ...
```

Linux needs a Secret Service provider (GNOME Keyring, KWallet, `gnome-keyring`
+ `libsecret`) and a session bus. On servers, containers and CI there is none.

**Options, best first:**

1. **Install a real backend** in the desktop session:

   ```bash
   sudo apt install gnome-keyring libsecret-1-0
   # then log in to a graphical session so the Secret Service is on the bus
   ```

   Verify: `python -c "import keyring; print(keyring.get_keyring())"` should
   name `SecretService` (not `NoKeyring`).
2. **Use the explicit memory fallback** for tests or a single-process run:

   ```bash
   export SUBAGENT_MCP_KEYRING_BACKEND=memory
   subagent-mcp config key set my-profile
   subagent-mcp --daemon
   ```

   Keys live only in that process. The CLI and the daemon are separate
   processes, so a key stored by one is **not** visible to the other. For a
   daemon, set the key in the same process that serves queries, or use a real
   backend.
3. **Inject a test keyring** for automated tests:

   ```bash
   export PYTHONPATH=/path/to/tests
   export PYTHON_KEYRING_BACKEND=fake_keyring_backend.FakeKeyring
   export FAKE_KEYRING_PASSWORD=sk-test
   ```

   This is what the STDIO subprocess tests do; never use it for real keys.

## NIC binding and ports

| Symptom | Cause / fix |
| :-- | :-- |
| Interface dropdown is short | Only interfaces with an active address are listed. Loopback and `0.0.0.0` are always present; VPN interfaces appear when up. |
| `ListenerConfigError: non-loopback bind requires a bearer token` | Bind loopback, or pass `--token` / use the GUI's Regenerate button. |
| `ListenerStartError` / `address already in use` | Another process owns the port. Use `--port 0` (ephemeral) or pick another port. |
| The URL says `0.0.0.0` | That is the bind address; clients must use a concrete address of the host. |
| Admin port collision warning | A second daemon's admin port is busy; the MCP listener still serves. Start it with `--admin-port 0` or a free port. |
| Client can't reach a LAN bind | Firewall/security group; check `ss -ltnp | grep 8765` on the host. |

## SSE reconnects or stalls

**Symptom:** the GUI's telemetry pill flips between *live* and *reconnecting*,
rows stop updating, or events arrive in bursts.

* **Reverse proxy buffering.** Disable it (`proxy_buffering off` in nginx,
  `flush_interval -1` in Caddy) and raise the read timeout. SSE is a long-lived
  response; buffered proxies hold events until a buffer fills.
* **Idle timeouts.** The Admin API sends heartbeat comments; a proxy idle
  timeout shorter than the heartbeat interval will still close the stream. Set
  the proxy's read timeout to at least several minutes (the GUI reconnects with
  exponential backoff and `Last-Event-ID`).
* **Dropped events.** Each SSE subscriber has a bounded queue. A slow consumer
  is told how many events were dropped; the GUI reconnects and replays from the
  event history ring (256 events). If you need more, consume `/events` from a
  script and persist them yourself.
* **Daemon restart.** The listener settings live in the daemon's memory. After a
  restart the GUI re-applies its Start fields; press **Start** (or
  `POST /listener/start` with the full body) and the SSE stream resumes on its
  own. See [listener settings](#listener-settings-after-a-daemon-restart).

## Cancelling a query

**GUI Cancel** (Admin API `POST /queries/{id}/cancel`) now cancels the query's
work task and answers the MCP caller with a normal `is_error=True` tool result
("Query … was cancelled from the control plane"). The MCP session stays usable.

Before SP-08 the SDK's modern streamable-HTTP writer logged an `IndexError` and
answered 500 when the request handler was cancelled. If you still see that,
the daemon is an older build; upgrade both the daemon and the client-side
package.

**A client that abandons a request** (sends `notifications/cancelled`) is a
different path: the handler task is cancelled and the MCP spec says the server
must not answer. The registry still settles the query as `cancelled` and the
upstream HTTP request is aborted.

## Listener settings after a daemon restart

The daemon does **not** persist listener settings. This is deliberate:

* the CLI flags (`--host`, `--port`, `--token`, `--allow-ip`) define the
  startup bind and are the single source of truth;
* persisting the bearer token would put it in plaintext `state.json`.

After restarting the daemon, re-apply the GUI's Start fields (the token field
keeps its value) or restart the daemon with the flags you want. The MCP URL
may change if you used an ephemeral port.

## PySide6 missing

```
subagent-mcp --gui
subagent-mcp: the control plane needs PySide6. Install it with:
  pip install 'subagent-mcp[gui]'
```

`pip install -e ".[dev]"` does **not** include PySide6. Install the `gui` extra
(or `.[dev,gui]` for development). The GUI imports Qt lazily, so the daemon and
STDIO shim work without it.

## Provider errors

| Message | Meaning |
| :-- | :-- |
| `MissingAPIKeyError` | No key for the profile, or the keyring is unreachable (see [keyring](#keyring-headless-linux)). |
| `ProviderRequestError: ... 401` | Key rejected; check the provider and base URL. |
| `ProviderRequestError: ... 404` | Model id not available; use `list_models`. |
| `ProviderRequestError: ... timeout` | Raise `connection.timeout_sec` (default 300s) for long reasoning runs. |
| `UnsupportedAttachmentError` | The provider cannot take that MIME type; install `[extract]` for PDF/DOCX or use a provider with the capability. |
| Warnings in the inspector | Non-fatal parameter adjustments (temperature dropped, budget reduced, ...). |

## Attachments

| Symptom | Cause / fix |
| :-- | :-- |
| `AttachmentNotAllowedError` | The path is outside `file_io.allowed_read_dirs`. Add the directory in GUI Tab 3 or `state.json`, then retry (hot reload, no restart). |
| `AttachmentTooLargeError` | Per-file/total/inline cap. Raise `max_inline_base64_bytes` or send a path/URL instead of base64. |
| `UnsupportedMIMEError ... pypdf` | PDF/DOCX extraction is not installed: `pip install 'subagent-mcp[extract]'`. |
| `URLFetchError ... private` | The SSRF guard rejected a loopback/private URL. Use a `path`/`base64` attachment or a public URL. |

## Stale daemon and the single-instance guard

`subagent-mcp --gui` allows one control plane per user (a lock file in the
runtime dir). A crash can leave the lock behind; the next start checks the PID
and clears a stale lock automatically. To run a second GUI against another
daemon, pass `--allow-multiple`. If the GUI adopts a daemon you did not expect,
check `GET /status` for its admin URL, or start the GUI with `--no-spawn` and an
explicit `--admin-url`.

## Where things live

| OS | Profiles / `state.json` | Logs | Runtime (GUI lock) |
| :-- | :-- | :-- | :-- |
| Linux | `$XDG_CONFIG_HOME/subagent-mcp` (`~/.config/subagent-mcp`) | `$XDG_STATE_HOME/subagent-mcp/log` (`~/.local/state/subagent-mcp/log`) | `$XDG_RUNTIME_DIR/subagent-mcp` |
| macOS | `~/Library/Application Support/subagent-mcp` | `~/Library/Logs/subagent-mcp` | `~/Library/Caches/TemporaryItems/subagent-mcp` |
| Windows | `%LOCALAPPDATA%\subagent-mcp` | `%LOCALAPPDATA%\subagent-mcp\Logs` | `%LOCALAPPDATA%\Temp\subagent-mcp` |

Keys are in the OS keyring, never in these directories. Use `--config-dir` to
move the profiles/state for a test run.

## Diagnostics

```bash
subagent-mcp --version
subagent-mcp config profiles list
subagent-mcp --daemon --log-level debug --port 0        # verbose startup
curl -s http://127.0.0.1:8766/status | python -m json.tool
curl -s http://127.0.0.1:8766/queries?limit=5 | python -m json.tool
```

For an end-to-end check without real provider keys, run the offline E2E test:

```bash
pytest -q tests/test_e2e_daemon.py
```

For real providers, set `SUBAGENT_MCP_SMOKE=1` and the provider key(s); see
[the E2E checklist](e2e-checklist.md#real-provider-smoke-tests).

### Reporting a problem from real use

Grab these five things - they answer almost every question without a back-and-forth:

```bash
subagent-mcp --version                       # which build is running
python -c "import subagent_mcp; print(subagent_mcp.__file__)"   # checkout or installed wheel?
tail -n 80 ~/.local/state/subagent-mcp/log/gui-daemon.log        # daemon spawned by the GUI
curl -s http://127.0.0.1:8766/queries?limit=5 | python -m json.tool
curl -s http://127.0.0.1:8766/queries/<request_id> | python -m json.tool   # full transcript + warnings
```

A daemon started by hand with `--daemon` logs to its own stdout/stderr, so redirect
it (`subagent-mcp --daemon 2> daemon.log`) if you want the same file.

The same detail is in the GUI: **Live Activity** → click the row → the inspector
shows parameters, response, thinking, warnings and saved files. Request ids are
stable, so a row id from the table is enough to pull its transcript from the API.

Keys are never in logs or in `/queries` payloads; if you need to share a profile,
`subagent-mcp config profiles export` omits key material by design.
