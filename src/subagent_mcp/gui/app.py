"""Application bootstrap for the control plane (SP-07).

``subagent-mcp --gui`` and the ``subagent-mcp-gui`` script both land here:
create the QApplication, enforce single-instance, make sure a daemon is
reachable (adopt or spawn), then hand control to :class:`MainWindow`.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from .client import DEFAULT_ADMIN_URL, AdminClient, normalize_base_url
from .daemon import DaemonStartError, DaemonSupervisor, DaemonUnavailableError
from .main_window import MainWindow
from .workers import ApiService, SSEWorker

#: Lock-file key for the single-instance guard.
SINGLE_INSTANCE_KEY = "subagent-mcp-control-plane"


class SingleInstance:
    """One control plane per desktop session (a PID-checked ``QLockFile``).

    A lock file is used instead of a local socket: socket names live under
    ``$TMPDIR``, which can exceed the ~108-byte Unix socket path limit in
    sandboxed environments, while a lock file has no such constraint and Qt
    can tell a live owner from a crashed one (``removeStaleLockFile``).
    """

    def __init__(self, key: str = SINGLE_INSTANCE_KEY) -> None:
        self.key = key
        self._lock = None
        self.path = _lock_path(key)

    def try_acquire(self) -> bool:
        """True when this process owns the lock."""
        from PySide6.QtCore import QLockFile

        lock = QLockFile(str(self.path))
        if lock.tryLock(100):
            self._lock = lock
            return True
        # The owner may have crashed: Qt verifies the PID before removing it.
        if lock.removeStaleLockFile() and lock.tryLock(100):
            self._lock = lock
            return True
        return False

    def release(self) -> None:
        if self._lock is not None:
            self._lock.unlock()
            self._lock = None


def _lock_path(key: str) -> Path:
    """Per-user lock file path for *key* (runtime dir, falling back to temp)."""
    from tempfile import gettempdir

    base = None
    try:
        from platformdirs import user_runtime_dir

        base = Path(user_runtime_dir("subagent-mcp"))
    except Exception:  # noqa: BLE001 - runtime dir is best effort
        base = None
    if base is None or not str(base):
        base = Path(gettempdir()) / "subagent-mcp"
    try:
        base.mkdir(parents=True, exist_ok=True)
    except OSError:
        base = Path(gettempdir())
    return base / f"{key}.lock"


def run_gui(
    *,
    admin_url: str = DEFAULT_ADMIN_URL,
    token: str | None = None,
    spawn: bool = True,
    tray: bool = True,
    single_instance: bool = True,
    argv: Sequence[str] | None = None,
) -> int:
    """Start the control plane; returns the Qt exit code."""
    from PySide6.QtWidgets import QApplication, QMessageBox

    app = QApplication.instance() or QApplication(list(argv or sys.argv[:1]))
    app.setApplicationName("subagent-mcp control plane")

    guard = SingleInstance() if single_instance else None
    if guard is not None and not guard.try_acquire():
        print("The control plane is already running.", file=sys.stderr)
        return 0

    base_url = normalize_base_url(admin_url)
    log_dir = None
    try:
        from pathlib import Path

        from platformdirs import user_log_dir

        log_dir = Path(user_log_dir("subagent-mcp"))
    except Exception:  # noqa: BLE001 - logging location is best effort
        log_dir = None

    supervisor = DaemonSupervisor(base_url, token=token, spawn=spawn, log_dir=log_dir)
    try:
        supervisor.ensure()
    except (DaemonUnavailableError, DaemonStartError) as exc:
        QMessageBox.critical(None, "subagent-mcp", str(exc))
        if guard is not None:
            guard.release()
        return 1

    client = AdminClient(base_url, token=token)
    api = ApiService(client)
    sse = SSEWorker(base_url, token=token)
    window = MainWindow(
        api, admin_url=client.base_url, sse=sse, daemon=supervisor, tray_enabled=tray
    )
    window.show()
    window.start()
    try:
        return int(app.exec())
    finally:
        window.shutdown()
        if guard is not None:
            guard.release()


def main(argv: Sequence[str] | None = None) -> int:
    """``subagent-mcp-gui`` entry point."""
    parser = argparse.ArgumentParser(
        prog="subagent-mcp-gui",
        description="PySide6 control plane for a subagent-mcp daemon.",
    )
    parser.add_argument("--admin-url", default=DEFAULT_ADMIN_URL, help="Admin API URL.")
    parser.add_argument(
        "--admin-token",
        default=None,
        help="Admin API bearer token (falls back to $SUBAGENT_MCP_ADMIN_TOKEN).",
    )
    parser.add_argument(
        "--no-spawn", action="store_true", help="Never start a daemon; require a running one."
    )
    parser.add_argument("--no-tray", action="store_true", help="Disable the system tray.")
    parser.add_argument(
        "--allow-multiple", action="store_true", help="Skip the single-instance guard."
    )
    args = parser.parse_args(argv)
    token = args.admin_token or os.environ.get("SUBAGENT_MCP_ADMIN_TOKEN")
    return run_gui(
        admin_url=args.admin_url,
        token=token,
        spawn=not args.no_spawn,
        tray=not args.no_tray,
        single_instance=not args.allow_multiple,
    )


if __name__ == "__main__":  # pragma: no cover - module entry point
    raise SystemExit(main())


__all__ = ["SINGLE_INSTANCE_KEY", "SingleInstance", "main", "run_gui"]
