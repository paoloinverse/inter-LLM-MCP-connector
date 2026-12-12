"""SP-07 daemon discovery/spawn and the single-instance guard."""

from __future__ import annotations

import socket
import sys

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from gui_fixtures import admin_server  # noqa: E402
from subagent_mcp.gui.app import SingleInstance  # noqa: E402
from subagent_mcp.gui.daemon import (  # noqa: E402
    DaemonStartError,
    DaemonSupervisor,
    DaemonUnavailableError,
    admin_port,
    probe_admin,
)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_probe_admin_against_a_real_server(tmp_path):
    with admin_server(tmp_path) as admin:
        # /health is the open liveness probe (SP-06), so any token answers it.
        assert probe_admin(admin.base_url) is True
        assert probe_admin(admin.base_url, "wrong-token") is True
    assert probe_admin("http://127.0.0.1:9", timeout=0.2) is False


def test_supervisor_command_and_port():
    supervisor = DaemonSupervisor(
        "http://127.0.0.1:9999", token="tok", spawn=False, python="/usr/bin/python3"
    )
    assert admin_port("http://127.0.0.1:9999") == 9999
    assert admin_port("http://127.0.0.1") == 8766
    command = supervisor.command()
    assert command[:5] == ["/usr/bin/python3", "-m", "subagent_mcp", "--daemon", "--admin-port"]
    assert command[5] == "9999"
    assert command[6:] == ["--admin-token", "tok"]


def test_ensure_refuses_to_spawn_when_disabled():
    supervisor = DaemonSupervisor(f"http://127.0.0.1:{_free_port()}", spawn=False)
    with pytest.raises(DaemonUnavailableError):
        supervisor.ensure()


def test_ensure_adopts_a_running_daemon(tmp_path):
    with admin_server(tmp_path) as admin:
        supervisor = DaemonSupervisor(admin.base_url, spawn=True)
        handle = supervisor.ensure()
        assert handle.base_url == admin.base_url
        assert handle.owned is False
        supervisor.stop()  # never touches an adopted daemon
        assert probe_admin(admin.base_url) is True


def test_spawn_and_stop_a_real_daemon(qtbot, tmp_path, monkeypatch):
    """The GUI can start its own daemon and shuts it down on quit."""
    monkeypatch.setenv("SUBAGENT_MCP_KEYRING_BACKEND", "memory")
    port = _free_port()
    supervisor = DaemonSupervisor(
        f"http://127.0.0.1:{port}",
        spawn=True,
        log_dir=tmp_path / "logs",
        startup_timeout=40,
        python=sys.executable,
        extra_args=["--config-dir", str(tmp_path / "config"), "--port", "0"],
    )
    handle = supervisor.ensure()
    assert handle.owned is True
    assert probe_admin(f"http://127.0.0.1:{port}") is True
    process = handle.process
    supervisor.stop()
    assert process is not None
    process.wait(10)
    assert process.poll() is not None
    assert probe_admin(f"http://127.0.0.1:{port}", timeout=0.2) is False


def test_spawn_failure_reports_the_daemon_log(qtbot, tmp_path):
    """A daemon that exits immediately surfaces its log tail, not a hang."""
    port = _free_port()
    supervisor = DaemonSupervisor(
        f"http://127.0.0.1:{port}",
        spawn=True,
        log_dir=tmp_path / "logs",
        startup_timeout=15,
        python=sys.executable,
        extra_args=["--config-dir", str(tmp_path / "config"), "--bogus-flag"],
    )
    with pytest.raises(DaemonStartError) as excinfo:
        supervisor.ensure()
    assert "exited with code" in str(excinfo.value)


def test_single_instance_guard(qapp):
    key = f"subagent-mcp-test-{id(object())}"
    first = SingleInstance(key)
    assert first.try_acquire() is True
    second = SingleInstance(key)
    try:
        assert second.try_acquire() is False
    finally:
        first.release()
        second.release()
    third = SingleInstance(key)
    try:
        assert third.try_acquire() is True
    finally:
        third.release()
