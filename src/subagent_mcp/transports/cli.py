"""Unified ``subagent-mcp`` command line (SP-05, spec section 9 Phase 3).

Modes
-----
* ``subagent-mcp --daemon``  - core + Streamable HTTP listener (spec 6.2).
* ``subagent-mcp --stdio``   - STDIO shim for Claude Desktop/Cursor/Cline
  (spec 6.3): ``--mode auto`` proxies to a running daemon when one answers,
  otherwise runs standalone from the on-disk profiles.
* ``subagent-mcp --gui``     - the PySide6 control plane (SP-07); connects to the
  Admin API (spawning a daemon when none answers).
* ``subagent-mcp config …``  - the SP-01 profile/key/export/import helpers
  plus bearer-token generation.

Stdout discipline: in STDIO mode stdout carries the MCP wire, so every
informational message goes to stderr.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import getpass
import os
import signal
import sys
from collections.abc import Sequence
from typing import Any

from pydantic import ValidationError

from .. import __version__
from ..core.cli import (
    cmd_active_set,
    cmd_export,
    cmd_import,
    cmd_key_set,
    cmd_profiles_create,
    cmd_profiles_delete,
    cmd_profiles_list,
    cmd_profiles_show,
)
from ..core.errors import SecretStoreError, StdioTransportError, SubAgentMCPError
from ..core.secrets import MemorySecretStore, SecretStore, create_secret_store
from ..core.store import ProfileStore
from ..schema import Provider, TransportKind
from .admin import DEFAULT_ADMIN_PORT, AdminAPI, AdminServer, AdminSettings, AdminStatus
from .http import (
    DEFAULT_HTTP_HOST,
    DEFAULT_HTTP_PORT,
    ListenerManager,
    ListenerSettings,
    ListenerStatus,
)
from .interfaces import is_loopback_host
from .mcp_server import build_mcp_server
from .runtime import ServerRuntime, build_runtime
from .security import generate_auth_token
from .stdio import (
    DEFAULT_DAEMON_URL,
    health_url,
    probe_daemon,
    run_proxy,
    run_standalone,
)

DEFAULT_EXPORT_PATH = "subagent-mcp-profiles.json"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="subagent-mcp",
        description=(
            "MCP server exposing external multimodal LLMs as configurable sub-agents."
        ),
        epilog=(
            "Examples:\n"
            "  subagent-mcp --daemon --host 127.0.0.1 --port 8765\n"
            "  subagent-mcp --daemon --host 0.0.0.0 --token <token>\n"
            "  subagent-mcp --stdio --profile deepseek-r1-prod\n"
            "  subagent-mcp --stdio --mode proxy --url http://127.0.0.1:8765/mcp\n"
            "  subagent-mcp config profiles create 'My profile' --provider openai "
            "--model gpt-4o-mini\n"
            "  subagent-mcp config profiles list\n"
            "  subagent-mcp config token generate\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"subagent-mcp {__version__}")
    parser.add_argument(
        "--config-dir",
        default=None,
        help="Override the profile/state directory (default: platformdirs user config dir).",
    )

    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--daemon", action="store_true", help="Run the core + HTTP listener.")
    modes.add_argument("--stdio", action="store_true", help="Run the STDIO MCP shim.")
    modes.add_argument("--gui", action="store_true", help="Launch the PySide6 control plane.")

    http = parser.add_argument_group("HTTP listener (--daemon)")
    http.add_argument("--host", default=None, help=f"Bind address (default {DEFAULT_HTTP_HOST}).")
    http.add_argument(
        "--port",
        type=int,
        default=None,
        help=f"Bind port (default {DEFAULT_HTTP_PORT}; 0 = ephemeral).",
    )
    http.add_argument(
        "--token",
        default=None,
        help=(
            "Bearer token (required for non-loopback binds; also authenticates "
            "--stdio proxy mode). Falls back to $SUBAGENT_MCP_TOKEN."
        ),
    )
    http.add_argument(
        "--allow-ip",
        action="append",
        default=[],
        metavar="IP|CIDR",
        help="Optional IP allowlist entry (repeatable).",
    )
    http.add_argument(
        "--tls-terminated",
        action="store_true",
        help="Record that a reverse proxy terminates TLS (silences the status warning).",
    )
    http.add_argument(
        "--log-level",
        default="warning",
        choices=["critical", "error", "warning", "info", "debug"],
        help="Uvicorn log level (default warning).",
    )

    admin = parser.add_argument_group("Admin API (--daemon)")
    admin.add_argument(
        "--admin-port",
        type=int,
        default=DEFAULT_ADMIN_PORT,
        help=(
            f"Loopback Admin API port (default {DEFAULT_ADMIN_PORT}; 0 = ephemeral; "
            "the GUI and CLI tooling use it)."
        ),
    )
    admin.add_argument(
        "--admin-token",
        default=None,
        help=(
            "Optional bearer token for the Admin API (defense in depth). "
            "Falls back to $SUBAGENT_MCP_ADMIN_TOKEN."
        ),
    )
    admin.add_argument(
        "--no-admin",
        action="store_true",
        help="Do not start the localhost Admin API (MCP listener only).",
    )

    gui = parser.add_argument_group("Control plane (--gui)")
    gui.add_argument(
        "--admin-url",
        default="http://127.0.0.1:8766",
        help="Admin API URL the GUI connects to (default http://127.0.0.1:8766).",
    )
    gui.add_argument(
        "--no-spawn",
        action="store_true",
        help="Never start a daemon for the GUI; require one that is already running.",
    )
    gui.add_argument("--no-tray", action="store_true", help="Disable the system tray icon.")
    gui.add_argument(
        "--allow-multiple",
        action="store_true",
        help="Skip the GUI's single-instance guard.",
    )

    stdio = parser.add_argument_group("STDIO shim (--stdio)")
    stdio.add_argument("--profile", default=None, help="Pin every query to this profile id.")
    stdio.add_argument(
        "--mode",
        choices=["auto", "proxy", "standalone"],
        default="auto",
        help="Proxy to a running daemon, run standalone, or auto-detect (default).",
    )
    stdio.add_argument(
        "--url",
        default=None,
        help=f"Daemon MCP endpoint for proxy mode (default {DEFAULT_DAEMON_URL}).",
    )

    _add_config_commands(parser)
    return parser

def _add_config_commands(parser: argparse.ArgumentParser) -> None:
    config = parser.add_subparsers(dest="command", metavar="COMMAND")
    config_parser = config.add_parser("config", help="Manage profiles, API keys and tokens.")
    config_sub = config_parser.add_subparsers(dest="config_command", required=True)

    profiles = config_sub.add_parser("profiles", help="Profile CRUD and export/import.")
    profiles_sub = profiles.add_subparsers(dest="profiles_command", required=True)

    profiles_sub.add_parser("list", help="List profiles and mark the active one.")

    create = profiles_sub.add_parser(
        "create", help="Create a profile from flags (headless counterpart of GUI Tab 2)."
    )
    create.add_argument("name", help="Human-readable profile name.")
    create.add_argument(
        "--id", dest="profile_id", default=None, help="Profile id (default: slug of the name)."
    )
    create.add_argument(
        "--provider",
        required=True,
        choices=[item.value for item in Provider],
        help="Provider family.",
    )
    create.add_argument("--model", required=True, help="Model id, e.g. gpt-4o-mini.")
    create.add_argument(
        "--base-url", default=None, help="Override the provider's default base URL."
    )
    create.add_argument(
        "--activate", action="store_true", help="Make it the active profile."
    )

    show = profiles_sub.add_parser("show", help="Print one profile as JSON (no secrets).")
    show.add_argument("profile_id")

    delete = profiles_sub.add_parser("delete", help="Delete a profile and its keyring key.")
    delete.add_argument("profile_id")

    export = profiles_sub.add_parser("export", help="Export one or all profiles.")
    export.add_argument("--id", action="append", dest="profile_ids", default=[], metavar="ID")
    export.add_argument("--out", default=DEFAULT_EXPORT_PATH, help="Output bundle path.")
    export.add_argument(
        "--password", action="store_true", help="Prompt for an encryption password."
    )
    export.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read the password from stdin (tests/scripts).",
    )
    export.add_argument(
        "--embed-api-keys",
        action="store_true",
        help="Include API keys in the bundle (only with a password).",
    )

    import_ = profiles_sub.add_parser("import", help="Import a profile bundle.")
    import_.add_argument("path")
    import_.add_argument(
        "--password", action="store_true", help="Prompt for the bundle password."
    )
    import_.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read the password from stdin (tests/scripts).",
    )
    import_.add_argument(
        "--collision",
        choices=["rename", "overwrite", "skip"],
        default="rename",
        help="How to handle an existing profile id (default rename).",
    )

    active = config_sub.add_parser("active", help="Manage the active-profile pointer.")
    active_sub = active.add_subparsers(dest="active_command", required=True)
    active_set = active_sub.add_parser("set", help="Set the active profile.")
    active_set.add_argument("profile_id")

    key = config_sub.add_parser("key", help="Manage API keys in the OS keyring.")
    key_sub = key.add_subparsers(dest="key_command", required=True)
    key_set = key_sub.add_parser("set", help="Store an API key for a profile.")
    key_set.add_argument("profile_id")
    key_set.add_argument(
        "--stdin", action="store_true", help="Read the key from stdin instead of a prompt."
    )

    token = config_sub.add_parser("token", help="Bearer-token utilities.")
    token_sub = token.add_subparsers(dest="token_command", required=True)
    token_generate = token_sub.add_parser("generate", help="Print a fresh bearer token.")
    token_generate.add_argument(
        "--bytes", type=int, default=32, help="Entropy in bytes (default 32)."
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Console-script entrypoint; returns a process exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "config":
            if args.daemon or args.stdio or args.gui:
                parser.error("--daemon/--stdio/--gui cannot be combined with the config command")
            return _run_config(args)
        if args.daemon:
            return asyncio.run(_run_daemon(args))
        if args.stdio:
            return asyncio.run(_run_stdio(args))
        if args.gui:
            return _run_gui(args)
        parser.print_help()
        return 2
    except SubAgentMCPError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except ValidationError as exc:
        print(f"error: invalid settings: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


# ---------------------------------------------------------------------------
# daemon
# ---------------------------------------------------------------------------


async def _run_daemon(args: argparse.Namespace) -> int:
    token = args.token or os.environ.get("SUBAGENT_MCP_TOKEN")
    settings = ListenerSettings(
        host=args.host or DEFAULT_HTTP_HOST,
        port=DEFAULT_HTTP_PORT if args.port is None else args.port,
        auth_token=token,
        allowed_ips=list(args.allow_ip or []),
        tls_terminated=args.tls_terminated,
    )
    generated: str | None = None
    if not is_loopback_host(settings.host) and not settings.auth_token:
        generated = generate_auth_token()
        settings = settings.model_copy(update={"auth_token": generated})

    runtime = build_runtime(args.config_dir)
    admin_server: AdminServer | None = None
    admin_status: AdminStatus | None = None
    stop = asyncio.Event()
    # Install before any listener starts: uvicorn never touches process signals
    # (QuietUvicornServer), so the daemon's handler is the only one in play.
    _install_signal_handlers(stop)
    try:
        server = build_mcp_server(runtime.orchestrator, transport=TransportKind.HTTP)
        manager = ListenerManager(server, log_level=args.log_level)
        status = await manager.start(settings)
        if not args.no_admin:
            admin_token = args.admin_token or os.environ.get("SUBAGENT_MCP_ADMIN_TOKEN")
            api = AdminAPI(runtime, listener=manager, admin_token=admin_token)
            admin_server = AdminServer(
                api.build_app(),
                settings=AdminSettings(port=args.admin_port),
                log_level=args.log_level,
            )
            try:
                admin_status = await admin_server.start()
            except SubAgentMCPError as exc:
                # The MCP listener is the daemon's primary job: a busy admin
                # port is reported, not fatal.
                print(f"WARNING: Admin API did not start: {exc}", file=sys.stderr)
                admin_server = None
            else:
                api.admin_url = admin_status.url
        _print_daemon_banner(status, generated, admin_status)

        try:
            await stop.wait()
        finally:
            if admin_server is not None:
                await admin_server.stop()
            await manager.stop()
    finally:
        await runtime.aclose()
    return 0


def _print_daemon_banner(
    status: ListenerStatus,
    generated_token: str | None,
    admin_status: AdminStatus | None = None,
) -> None:
    print(f"subagent-mcp {__version__} daemon")
    print(f"MCP endpoint: {status.url}")
    if status.url:
        print(f"Health check: {health_url(status.url)}")
    auth = "bearer token required" if status.auth_required else "none (loopback only)"
    print(f"Auth: {auth}")
    if admin_status is not None and admin_status.url:
        print(f"Admin API: {admin_status.url}")
        admin_auth = (
            "bearer token required" if admin_status.auth_required else "none (loopback only)"
        )
        print(f"Admin auth: {admin_auth}")
    if status.allowed_ips:
        print(f"IP allowlist: {', '.join(status.allowed_ips)}")
    if generated_token:
        print(f"Generated bearer token (shown once): {generated_token}")
    for warning in status.warnings:
        print(f"WARNING: {warning}", file=sys.stderr)


def _install_signal_handlers(stop: asyncio.Event) -> None:
    """SIGINT/SIGTERM -> stop event (best-effort on Windows event loops)."""
    loop = asyncio.get_running_loop()

    def _request_stop(*_: Any) -> None:
        loop.call_soon_threadsafe(stop.set)

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            with contextlib.suppress(ValueError, OSError):
                signal.signal(sig, _request_stop)


# ---------------------------------------------------------------------------
# stdio
# ---------------------------------------------------------------------------


async def _run_stdio(args: argparse.Namespace) -> int:
    url = args.url or DEFAULT_DAEMON_URL
    token = args.token or os.environ.get("SUBAGENT_MCP_TOKEN")
    mode = args.mode
    if mode == "auto":
        if await probe_daemon(url, token):
            mode = "proxy"
        else:
            mode = "standalone"
            print(
                f"note: no subagent-mcp daemon answered at {url}; running standalone",
                file=sys.stderr,
            )

    if mode == "proxy":
        await run_proxy(url, token, default_profile=args.profile)
        return 0

    runtime = _build_stdio_runtime(args)
    try:
        if args.profile and not runtime.store.has_profile(args.profile):
            raise StdioTransportError(
                f"Profile {args.profile!r} was not found in {runtime.store.root_dir}."
            )
        await run_standalone(runtime)
    finally:
        await runtime.aclose()
    return 0


def _build_stdio_runtime(args: argparse.Namespace) -> ServerRuntime:
    try:
        return build_runtime(args.config_dir, default_profile_id=args.profile)
    except SecretStoreError as exc:
        # A spawned STDIO server must still answer initialize/tools/list on
        # machines without a keyring; queries then fail with a clear tool error.
        print(
            f"warning: {exc} - continuing without a secret store; queries will fail "
            "until one is available (or SUBAGENT_MCP_KEYRING_BACKEND=memory).",
            file=sys.stderr,
        )
        return build_runtime(
            args.config_dir,
            default_profile_id=args.profile,
            secret_store=MemorySecretStore(),
        )


# ---------------------------------------------------------------------------
# gui stub
# ---------------------------------------------------------------------------


def _run_gui(args: argparse.Namespace) -> int:
    """Launch the PySide6 control plane (SP-07); imports Qt lazily."""
    try:
        from ..gui.app import run_gui
    except ImportError as exc:
        print(
            "error: the GUI needs PySide6 - install it with "
            "`pip install 'subagent-mcp[gui]'` "
            f"({exc})",
            file=sys.stderr,
        )
        return 1
    token = args.admin_token or os.environ.get("SUBAGENT_MCP_ADMIN_TOKEN")
    return run_gui(
        admin_url=args.admin_url,
        token=token,
        spawn=not args.no_spawn,
        tray=not args.no_tray,
        single_instance=not args.allow_multiple,
    )


# ---------------------------------------------------------------------------
# config subcommands
# ---------------------------------------------------------------------------


def _run_config(args: argparse.Namespace) -> int:
    store = ProfileStore(args.config_dir)
    command = args.config_command

    if command == "token":
        if args.bytes < 16:
            raise SubAgentMCPError("Bearer tokens need at least 16 bytes of entropy.")
        print(generate_auth_token(args.bytes))
        return 0

    if command == "profiles":
        return _run_profiles(args, store)

    if command == "active":
        print(cmd_active_set(store, args.profile_id))
        return 0

    if command == "key":
        secrets = _load_secrets(required=True)
        assert secrets is not None  # required=True raises instead of returning None
        api_key = _read_secret(args.stdin, f"API key for {args.profile_id!r}: ")
        print(cmd_key_set(store, secrets, args.profile_id, api_key))
        return 0

    raise SubAgentMCPError(f"Unknown config command {command!r}.")


def _run_profiles(args: argparse.Namespace, store: ProfileStore) -> int:
    command = args.profiles_command

    if command == "list":
        print(cmd_profiles_list(store))
        return 0
    if command == "create":
        print(
            cmd_profiles_create(
                store,
                name=args.name,
                provider=args.provider,
                model=args.model,
                profile_id=args.profile_id,
                base_url=args.base_url,
                activate=args.activate,
            )
        )
        return 0
    if command == "show":
        print(cmd_profiles_show(store, args.profile_id))
        return 0
    if command == "delete":
        return _delete_profile(store, args.profile_id)
    if command == "export":
        password = (
            _password_from_args(args, confirm=True)
            if (args.password or args.password_stdin)
            else None
        )
        secrets = _load_secrets(required=args.embed_api_keys)
        print(
            cmd_export(
                store,
                secrets,
                args.out,
                profile_ids=args.profile_ids or None,
                password=password,
                embed_api_keys=args.embed_api_keys,
            )
        )
        return 0
    if command == "import":
        password = (
            _password_from_args(args, confirm=False)
            if (args.password or args.password_stdin)
            else None
        )
        secrets = _load_secrets(required=False)
        key_prompt = _interactive_key_prompt if sys.stdin.isatty() else None
        print(
            cmd_import(
                store,
                secrets,
                args.path,
                password=password,
                collision=args.collision,
                key_prompt=key_prompt,
            )
        )
        return 0
    raise SubAgentMCPError(f"Unknown profiles command {command!r}.")


def _delete_profile(store: ProfileStore, profile_id: str) -> int:
    secrets = _load_secrets(required=False)
    if secrets is None:
        store.get_profile(profile_id)  # raises ProfileNotFoundError when unknown
        store.delete_profile(profile_id)
        print(
            f"Deleted profile {profile_id!r}. Keyring unavailable: no key cleanup performed."
        )
        return 0
    print(cmd_profiles_delete(store, secrets, profile_id))
    return 0


def _load_secrets(*, required: bool) -> SecretStore | None:
    try:
        return create_secret_store()
    except SecretStoreError as exc:
        if required:
            raise
        print(f"warning: {exc}", file=sys.stderr)
        return None


def _read_secret(from_stdin: bool, prompt: str) -> str:
    if from_stdin:
        line = sys.stdin.readline()
        if not line:
            raise SubAgentMCPError("No value was provided on stdin.")
        return line.rstrip("\r\n")
    if not sys.stdin.isatty():
        raise SubAgentMCPError(
            "Refusing to prompt on non-interactive stdin; pass --stdin or run interactively."
        )
    return getpass.getpass(prompt)


def _password_from_args(args: argparse.Namespace, *, confirm: bool) -> str:
    if args.password_stdin:
        password = _read_secret(True, "")
    else:
        if not sys.stdin.isatty():
            raise SubAgentMCPError(
                "Refusing to prompt for a password on non-interactive stdin; "
                "pass --password-stdin or run interactively."
            )
        password = getpass.getpass("Password: ")
        if confirm and getpass.getpass("Confirm password: ") != password:
            raise SubAgentMCPError("Passwords do not match.")
    if not password:
        raise SubAgentMCPError("Password must not be empty.")
    return password


def _interactive_key_prompt(profile_id: str, name: str) -> str | None:
    try:
        value = getpass.getpass(f"API key for {profile_id!r} ({name}), blank to skip: ")
    except (EOFError, KeyboardInterrupt):
        return None
    return value or None


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
