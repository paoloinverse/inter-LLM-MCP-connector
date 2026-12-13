# SP-07 — Control Plane Manual Test Checklist

Automated coverage lives in `tests/test_gui_*.py` (headless, `QT_QPA_PLATFORM=offscreen`).
This checklist covers what only a real desktop session can verify: tray behaviour,
clipboard, real keyring dialogs and a real MCP client.

Prerequisites: a desktop session with a system tray, `pip install -e ".[gui]"`, and
the repo's venv active. Use a throwaway config dir (`--config-dir /tmp/sp07-check`)
so the test profiles do not touch your real ones.

## 1. Launch, adopt, spawn

- [ ] `subagent-mcp --daemon --admin-port 8766` in a terminal, then
      `subagent-mcp --gui`. The window opens on **Server & Transports**; the status
      bar shows *Connected to http://127.0.0.1:8766* and the telemetry pill turns
      *live telemetry*.
- [ ] Quit the GUI. The terminal daemon is still running (adopted, never killed).
- [ ] With no daemon running, `subagent-mcp --gui` starts one (a
      `gui-daemon.log` appears under the user log dir) and the same status appears.
- [ ] Start a second GUI (`subagent-mcp --gui` again): it exits immediately with
      *The control plane is already running.*
- [ ] With `--no-spawn` and no daemon: a modal error explains that no daemon answers
      at the admin URL.

## 2. Tab 1 — Server & Transports

- [ ] The interface dropdown lists *localhost — 127.0.0.1 (loopback)* and
      *all interfaces — 0.0.0.0 (wildcard)* first, then every active NIC.
- [ ] Port `0` shows *auto (ephemeral)*; Start binds an OS-chosen port and the URL
      label shows the real one.
- [ ] Bind `0.0.0.0` without a token: Start fails with the SP-05 message about a
      bearer token and the pill stays *stopped*.
- [ ] Regenerate with the listener running: the token field changes, the URL/port
      stay identical and an MCP client using the old token gets 401.
- [ ] Stop / Restart update the pill and URL without closing the GUI.
- [ ] STDIO helper: pick a profile, switch Proxy/Standalone, switch
      Claude Desktop/Cursor; **Copy snippet** pastes valid JSON into the clipboard.
      Cursor's snippet carries `"type": "stdio"`; Standalone has no `--url`.

## 3. Tab 2 — Profiles & Providers

- [ ] The sidebar shows every profile; the active one has a ★ and the daemon's
      active id is preselected.
- [ ] **Add**: id is derived from the name when left blank; Save creates it and the
      sidebar refreshes. A duplicate id is rejected with a readable error.
- [ ] **Duplicate** opens a `…-copy` draft; Save creates it.
- [ ] **Delete** asks for confirmation and removes the profile and its key.
- [ ] Provider change swaps the base URL to that provider's default and the
      capability line under **Model** updates.
- [ ] API key: the field is masked; **Save key** stores it in the OS keyring
      (the OS may prompt) and the label changes to *API key stored…*;
      **Clear key** removes it.
- [ ] **Test & Fetch Models** with a real key fills the searchable model dropdown;
      typing filters it. Without a key the error is shown in the status bar.
- [ ] **Export…** writes a bundle with `"api_key": null`; **Import…** on a second
      config dir reports *imported/overwritten/skipped* and the sidebar refreshes.
- [ ] Edit a profile in a terminal (`subagent-mcp config profiles …`) while the GUI
      is open: the sidebar refreshes through `profile_changed` without losing an
      unsaved form.

## 4. Tab 3 — Parameters & Policy

- [ ] Selecting a profile loads its system prompt, thinking default, override
      checkbox and every sampling control (unset controls read *default*).
- [ ] Hover tooltips name the provider and say when a parameter is dropped
      (e.g. Top-k on OpenAI); Gemini/Anthropic say *Supported by …*.
- [ ] Set temperature/max tokens/thinking, **Save defaults**, reopen the tab (or
      Reload) and confirm the values; `GET /profiles/{id}` shows the same JSON.
- [ ] **Reset to defaults** clears every sampling control to *default*.
- [ ] File I/O: choose an output dir, add two allowed read dirs, set 8 MB inline,
      save. Start a query with an attachment outside the allowlist: it is rejected
      immediately (hot reload, no daemon restart).

## 5. Tab 4 — Live Activity & Inspector

- [ ] Run `query_subagent` from an MCP client (HTTP or STDIO). A row appears with
      Request id, transport, profile · model, status, elapsed, tokens and a Cancel
      button. Elapsed keeps ticking while the query runs.
- [ ] Select the row: **Parameters** shows the effective merged parameters, prompt,
      system prompt and attachments; **Thinking** shows the trace only when the
      profile includes it; **Final response** shows the answer; **Saved files**
      lists path + `subagent://` URI; **Warnings** lists sanitization notes.
- [ ] Cancel a long-running query: the row turns *cancelled* and the upstream
      request is aborted (provider dashboard/daemon log).
- [ ] Run 10+ concurrent queries: rows appear in start order (newest first), the
      UI stays responsive, and the **Active** filter shows only in-flight ones.
- [ ] Stop the daemon with the GUI open: the pill switches to *reconnecting*; start
      the daemon again and it returns to *live telemetry* without a GUI restart.

## 6. Tray and shutdown

- [ ] Closing the window hides it to the tray and shows a notification; the daemon
      keeps serving MCP clients.
- [ ] Clicking the tray icon restores the window; the tray menu can Start/Stop the
      listener without opening the window.
- [ ] Tray → **Quit** stops a daemon the GUI spawned (terminal shows a clean exit)
      and leaves an adopted daemon running.
- [ ] Kill the daemon while the GUI is open, then quit the GUI: it exits without
      hanging or a traceback.

## Known behaviour (SP-08 final)

* Listener settings are not persisted by the daemon (deliberate: CLI flags own the
  startup bind and the token must not land in plaintext `state.json`). After a
  daemon restart, press **Start** again; the GUI keeps the token field populated.
  See `docs/troubleshooting.md#listener-settings-after-a-daemon-restart`.
* Cancelling a query is cooperative: the row turns *cancelled* and the MCP client
  receives a normal `is_error=True` tool result ("Query … was cancelled from the
  control plane"). The old SDK `IndexError`/500 on this path is fixed (SP-08); a
  client that abandons a request on its own still follows the MCP cancellation
  contract and receives no response.
* The GUI needs PySide6 (`pip install 'subagent-mcp[gui]'`); without it `--gui`
  prints the install hint and exits 1. `pip install -e ".[dev]"` does not include
  PySide6 - use `.[dev,gui]` for the GUI tests.
