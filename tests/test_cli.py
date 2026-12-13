"""SP-05 unified CLI: modes, config subcommands, secret-safe prompts."""

from __future__ import annotations

import io
import json

import pytest

from provider_fixtures import make_profile
from subagent_mcp.core.secrets import MemorySecretStore
from subagent_mcp.core.store import ProfileStore
from subagent_mcp.transports import cli


def _setup_config(tmp_path):
    store = ProfileStore(tmp_path)
    store.save_profile(make_profile("deepseek", profile_id="deepseek-r1-prod"))
    store.set_active_profile("deepseek-r1-prod")
    return store


def test_no_mode_prints_help(capsys):
    assert cli.main([]) == 2
    assert "usage: subagent-mcp" in capsys.readouterr().out


def test_gui_launches_the_control_plane(monkeypatch):
    """--gui hands off to gui.app.run_gui with the parsed connection settings."""
    captured = {}

    def fake_run_gui(**kwargs):
        captured.update(kwargs)
        return 0

    import subagent_mcp.gui.app as gui_app

    monkeypatch.setattr(gui_app, "run_gui", fake_run_gui)
    assert cli.main(["--gui", "--admin-url", "http://127.0.0.1:9999", "--no-spawn"]) == 0
    assert captured["admin_url"] == "http://127.0.0.1:9999"
    assert captured["spawn"] is False


def test_gui_without_pyside6_reports_install_hint(monkeypatch, capsys):
    """A missing Qt install is a clean error, not a traceback."""
    import sys

    # ``None`` in sys.modules makes the import raise ImportError (what a missing
    # PySide6 looks like to ``_run_gui``) without importing Qt in this test.
    monkeypatch.setitem(sys.modules, "subagent_mcp.gui.app", None)
    assert cli.main(["--gui"]) == 1
    assert "subagent-mcp[gui]" in capsys.readouterr().err


def test_modes_are_mutually_exclusive():
    with pytest.raises(SystemExit) as exc:
        cli.main(["--daemon", "--stdio"])
    assert exc.value.code == 2


def test_config_cannot_combine_with_a_mode():
    with pytest.raises(SystemExit) as exc:
        cli.main(["--daemon", "config", "profiles", "list"])
    assert exc.value.code == 2


def test_config_profiles_list_marks_active(tmp_path, capsys):
    _setup_config(tmp_path)
    assert cli.main(["--config-dir", str(tmp_path), "config", "profiles", "list"]) == 0
    output = capsys.readouterr().out
    assert "deepseek-r1-prod" in output
    assert "*" in output


def test_config_profiles_create_derives_id_and_activates(tmp_path, capsys):
    assert cli.main(
        [
            "--config-dir",
            str(tmp_path),
            "config",
            "profiles",
            "create",
            "My Local GPT",
            "--provider",
            "openai_compat",
            "--model",
            "local-model",
            "--base-url",
            "http://127.0.0.1:9/v1",
        ]
    ) == 0
    assert "my-local-gpt" in capsys.readouterr().out

    store = ProfileStore(tmp_path)
    profile = store.get_profile("my-local-gpt")
    assert profile.name == "My Local GPT"
    assert profile.connection.base_url == "http://127.0.0.1:9/v1"
    assert profile.connection.model == "local-model"
    # First profile in an empty store becomes active automatically.
    assert store.get_state().active_profile_id == "my-local-gpt"


def test_config_profiles_create_explicit_id_and_duplicate(tmp_path, capsys):
    args = [
        "--config-dir",
        str(tmp_path),
        "config",
        "profiles",
        "create",
        "Work",
        "--id",
        "work",
        "--provider",
        "anthropic",
        "--model",
        "claude-haiku-4-5",
    ]
    assert cli.main(args) == 0
    assert cli.main(args) == 1
    assert "already exists" in capsys.readouterr().err
    # The default base URL for the provider was filled in.
    assert ProfileStore(tmp_path).get_profile("work").connection.base_url == (
        "https://api.anthropic.com"
    )


def test_config_profiles_create_rejects_unknown_provider(tmp_path):
    with pytest.raises(SystemExit) as exc:
        cli.main(
            [
                "--config-dir",
                str(tmp_path),
                "config",
                "profiles",
                "create",
                "X",
                "--provider",
                "nope",
                "--model",
                "m",
            ]
        )
    assert exc.value.code == 2


def test_config_profiles_show_is_json(tmp_path, capsys):
    _setup_config(tmp_path)
    assert cli.main(
        ["--config-dir", str(tmp_path), "config", "profiles", "show", "deepseek-r1-prod"]
    ) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["id"] == "deepseek-r1-prod"
    assert "api_key" not in payload


def test_config_profiles_show_unknown_returns_1(tmp_path, capsys):
    assert cli.main(
        ["--config-dir", str(tmp_path), "config", "profiles", "show", "missing"]
    ) == 1
    assert "No profile with id" in capsys.readouterr().err


def test_config_key_set_reads_stdin_and_never_echoes(tmp_path, monkeypatch, capsys):
    _setup_config(tmp_path)
    secret_store = MemorySecretStore()
    monkeypatch.setattr(cli, "create_secret_store", lambda: secret_store)
    monkeypatch.setattr("sys.stdin", io.StringIO("sk-super-secret\n"))

    assert cli.main(
        [
            "--config-dir",
            str(tmp_path),
            "config",
            "key",
            "set",
            "deepseek-r1-prod",
            "--stdin",
        ]
    ) == 0
    output = capsys.readouterr()
    assert "sk-super-secret" not in output.out + output.err
    assert secret_store.get_key("deepseek-r1-prod") == "sk-super-secret"
    assert ProfileStore(tmp_path).get_profile("deepseek-r1-prod").keyring_ref


def test_config_key_set_refuses_non_interactive_without_stdin(tmp_path, monkeypatch, capsys):
    _setup_config(tmp_path)
    monkeypatch.setattr(cli, "create_secret_store", lambda: MemorySecretStore())
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert cli.main(
        ["--config-dir", str(tmp_path), "config", "key", "set", "deepseek-r1-prod"]
    ) == 1
    assert "--stdin" in capsys.readouterr().err


def test_config_export_import_roundtrip(tmp_path, monkeypatch, capsys):
    _setup_config(tmp_path)
    monkeypatch.setattr(cli, "create_secret_store", lambda: MemorySecretStore())
    bundle = tmp_path / "bundle.json"
    assert cli.main(
        [
            "--config-dir",
            str(tmp_path),
            "config",
            "profiles",
            "export",
            "--out",
            str(bundle),
        ]
    ) == 0
    assert "Exported 1 profile" in capsys.readouterr().out

    other = tmp_path / "other"
    assert cli.main(
        ["--config-dir", str(other), "config", "profiles", "import", str(bundle)]
    ) == 0
    assert "imported=1" in capsys.readouterr().out
    assert ProfileStore(other).has_profile("deepseek-r1-prod")


def test_config_export_encrypted_with_stdin_password(tmp_path, monkeypatch, capsys):
    _setup_config(tmp_path)
    monkeypatch.setattr(cli, "create_secret_store", lambda: MemorySecretStore())
    bundle = tmp_path / "bundle.enc"
    monkeypatch.setattr("sys.stdin", io.StringIO("correct horse\n"))
    assert cli.main(
        [
            "--config-dir",
            str(tmp_path),
            "config",
            "profiles",
            "export",
            "--out",
            str(bundle),
            "--password-stdin",
        ]
    ) == 0
    assert "encrypted" in capsys.readouterr().out

    other = tmp_path / "other"
    monkeypatch.setattr("sys.stdin", io.StringIO("correct horse\n"))
    assert cli.main(
        [
            "--config-dir",
            str(other),
            "config",
            "profiles",
            "import",
            str(bundle),
            "--password-stdin",
        ]
    ) == 0
    assert ProfileStore(other).has_profile("deepseek-r1-prod")


def test_config_active_set(tmp_path, capsys):
    _setup_config(tmp_path)
    store = ProfileStore(tmp_path)
    store.save_profile(make_profile("openai", profile_id="second"))
    assert cli.main(
        ["--config-dir", str(tmp_path), "config", "active", "set", "second"]
    ) == 0
    assert store.get_state().active_profile_id == "second"
    assert "second" in capsys.readouterr().out


def test_config_token_generate(capsys):
    assert cli.main(["config", "token", "generate"]) == 0
    token = capsys.readouterr().out.strip()
    assert len(token) >= 43


def test_config_profiles_delete_without_keyring(tmp_path, monkeypatch, capsys):
    _setup_config(tmp_path)

    def unavailable():
        from subagent_mcp.core.errors import KeyringUnavailableError

        raise KeyringUnavailableError("no keyring here")

    monkeypatch.setattr(cli, "create_secret_store", unavailable)
    assert cli.main(
        ["--config-dir", str(tmp_path), "config", "profiles", "delete", "deepseek-r1-prod"]
    ) == 0
    assert "no key cleanup" in capsys.readouterr().out
    assert not ProfileStore(tmp_path).has_profile("deepseek-r1-prod")


def test_stdio_standalone_missing_profile_returns_1(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SUBAGENT_MCP_KEYRING_BACKEND", "memory")
    assert cli.main(
        [
            "--config-dir",
            str(tmp_path),
            "--stdio",
            "--mode",
            "standalone",
            "--profile",
            "missing",
        ]
    ) == 1
    assert "was not found" in capsys.readouterr().err


def test_stdio_proxy_unreachable_returns_1(tmp_path, monkeypatch, capsys):
    async def no_daemon(*args, **kwargs):
        return False

    monkeypatch.setattr(cli, "probe_daemon", no_daemon)
    assert cli.main(
        [
            "--config-dir",
            str(tmp_path),
            "--stdio",
            "--mode",
            "proxy",
            "--url",
            "http://127.0.0.1:1/mcp",
        ]
    ) == 1
    assert "No subagent-mcp daemon" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# SP-06 admin API flags
# ---------------------------------------------------------------------------


def test_parser_accepts_admin_flags():
    args = cli.build_parser().parse_args(
        ["--daemon", "--admin-port", "0", "--admin-token", "adm", "--no-admin"]
    )
    assert args.admin_port == 0
    assert args.admin_token == "adm"
    assert args.no_admin is True
    defaults = cli.build_parser().parse_args(["--daemon"])
    assert defaults.admin_port == 8766
    assert defaults.admin_token is None
    assert defaults.no_admin is False


def test_daemon_banner_prints_admin_endpoint(capsys):
    from subagent_mcp.transports.admin import AdminStatus
    from subagent_mcp.transports.http import ListenerStatus

    status = ListenerStatus(
        running=True,
        host="127.0.0.1",
        port=8765,
        url="http://127.0.0.1:8765/mcp",
        auth_required=False,
    )
    admin = AdminStatus(
        running=True,
        host="127.0.0.1",
        port=8766,
        url="http://127.0.0.1:8766",
        auth_required=True,
    )
    cli._print_daemon_banner(status, None, admin)
    out = capsys.readouterr().out
    assert "Admin API: http://127.0.0.1:8766" in out
    assert "Admin auth: bearer token required" in out
