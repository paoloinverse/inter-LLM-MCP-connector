# Packaging & Installation

Distribution name: **`subagent-mcp`** (import package `subagent_mcp`, src layout).
Python **3.11+**.

## Install

**Not on PyPI yet** - 0.1.0 ships from the repository (or a wheel built from it).
`subagent-mcp` is the name the project publishes under; the commands below use
the same extras against a checkout.

```bash
# Core daemon + CLI (no GUI)
pip install -e .

# With the PySide6 control plane
pip install -e ".[gui]"

# With PDF/DOCX text extraction for providers without native support
pip install -e ".[extract]"

# Everything, including test tools
pip install -e ".[gui,extract,dev]"
```

Once published, the equivalent commands are `pip install subagent-mcp`,
`pip install "subagent-mcp[gui]"`, and so on.
From a built wheel: `pip install "dist/subagent_mcp-0.1.0-py3-none-any.whl[gui]"`.

| Extra | Adds | When |
| :-- | :-- | :-- |
| `gui` | `PySide6>=6.8` | `subagent-mcp --gui` / `subagent-mcp-gui`. Imported lazily; the daemon and STDIO shim do not need it. |
| `extract` | `pypdf`, `python-docx` | PDFs/DOCX for providers without native PDF support (OpenAI, DeepSeek). |
| `dev` | `pytest`, `pytest-asyncio`, `pytest-qt`, `ruff` | Development. **Does not include PySide6** - add `gui` for the GUI tests. |

## Entry points

| Command | Purpose |
| :-- | :-- |
| `subagent-mcp` | Unified CLI: `--daemon`, `--stdio`, `--gui`, `config …`. |
| `subagent-mcp-gui` | GUI-only launcher (`gui-scripts` entry point; same options as `--gui`). |
| `python -m subagent_mcp` | Module form; useful when the scripts directory is not on `PATH`. |

## Build a wheel

```bash
python -m pip wheel --no-deps -w dist .
# or, with the build frontend installed:
python -m build --wheel
```

The wheel contains `subagent_mcp/` (core, providers, schema, transports, gui),
the `LICENSE` file and both entry points. The version comes from
`pyproject.toml` (`0.1.0` at the time of writing).

### Fresh-venv acceptance (what SP-08 ran)

```bash
python -m venv /tmp/subagent-venv
/tmp/subagent-venv/bin/pip install "dist/subagent_mcp-0.1.0-py3-none-any.whl[gui,extract]"
/tmp/subagent-venv/bin/subagent-mcp --version
/tmp/subagent-venv/bin/subagent-mcp config profiles create \
  "Packaging Check" --provider openai --model gpt-4o-mini
/tmp/subagent-venv/bin/subagent-mcp --daemon --port 0 --admin-port 0
/tmp/subagent-venv/bin/subagent-mcp --stdio --mode proxy --url http://127.0.0.1:8765/mcp
/tmp/subagent-venv/bin/subagent-mcp --gui
```

Result: version prints `subagent-mcp 0.1.0`; the daemon answers `/health` and
exits 0 on SIGTERM; the STDIO proxy lists the three tools; the GUI builds its
four tabs (offscreen in CI).

## Where things live

| OS | Config (profiles, `state.json`) | Logs | Runtime / GUI lock |
| :-- | :-- | :-- | :-- |
| Linux | `$XDG_CONFIG_HOME/subagent-mcp` (`~/.config/subagent-mcp`) | `$XDG_STATE_HOME/subagent-mcp/log` (`~/.local/state/subagent-mcp/log`) | `$XDG_RUNTIME_DIR/subagent-mcp` |
| macOS | `~/Library/Application Support/subagent-mcp` | `~/Library/Logs/subagent-mcp` | `~/Library/Caches/TemporaryItems/subagent-mcp` |
| Windows | `%LOCALAPPDATA%\subagent-mcp` | `%LOCALAPPDATA%\subagent-mcp\Logs` | `%LOCALAPPDATA%\Temp\subagent-mcp` |

`--config-dir` overrides the config directory (profiles + `state.json`) but not
the keyring.

## Secrets per OS

| OS | Keyring backend | Notes |
| :-- | :-- | :-- |
| Windows | Credential Manager (`WinVaultKeyring`) | Per-user; unlocks with the login session. |
| macOS | Keychain (`Keyring`) | The first access may prompt for the login keychain password. |
| Linux | Secret Service (`SecretService`) | Needs GNOME Keyring/KWallet and a session bus. |
| Any headless | **Explicit memory fallback** | `SUBAGENT_MCP_KEYRING_BACKEND=memory`; process-local, lost on exit. |

`SUBAGENT_MCP_KEYRING_BACKEND=keyring` forces the OS backend and fails loudly
when none is reachable. The default `auto` probes the OS backend and raises
`KeyringUnavailableError` with the fallback instructions. See
[Troubleshooting](troubleshooting.md#keyring-headless-linux).

## PyInstaller / frozen bundles

Not officially supported and not requested for this release. If you need one:

* PySide6 ships Qt plugins that must be collected (`--collect-all PySide6`);
* `keyring` backends are imported dynamically per OS, so hidden imports and the
  Secret Service DBus libraries must be included;
* provider SDKs are imported lazily inside the adapters - collect `openai`,
  `anthropic`, `google-genai`, `mcp` explicitly;
* test the frozen binary on each target OS (keyring, tray, Qt platform plugin).

The wheel + venv path above is the supported distribution.

## CI

The prepared workflow installs `.[dev,gui]` on Linux (the `[dev]` extra alone
does not pull PySide6) and runs `ruff check .` plus `pytest`. GUI tests run with
`QT_QPA_PLATFORM=offscreen`; the workflow installs the minimal Qt runtime
libraries (`libegl1`, `libgl1`, `libfontconfig1`, `libxkbcommon0`, `libdbus-1-3`).
A second job builds the wheel and installs it in a clean venv.

The workflow lives at `.github/workflows/ci.yml`. It runs on every pull request
and on pushes to `main`; a branch push alone does not start a run (the `push`
trigger is scoped to `main`), so open a PR to exercise it.

Note: pushing a workflow file requires a token with GitHub's `workflow` scope,
otherwise the push is rejected with `refusing to allow a Personal Access Token
to create or update workflow`.

Run the same checks locally with:

```bash
pip install -e ".[dev,gui]"
QT_QPA_PLATFORM=offscreen ruff check . && QT_QPA_PLATFORM=offscreen pytest
```
