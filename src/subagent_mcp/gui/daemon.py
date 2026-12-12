"""Daemon discovery and supervision for the GUI (SP-07).

The control plane is a client of a separate daemon process (spec section 2).
When the user launches the GUI there may or may not be one running:

* an existing daemon is adopted (never stopped by the GUI);
* otherwise the GUI spawns ``subagent-mcp --daemon`` as a child, waits for
  ``GET /health`` and stops *that* child on quit - a daemon the user started
  by hand stays up.

Qt-free so the supervisor is testable without a display.
"""

from __future__ import annotations

import logging
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .client import DEFAULT_ADMIN_URL, normalize_base_url

logger = logging.getLogger(__name__)

#: How long a spawned daemon may take to answer ``/health``.
DEFAULT_STARTUP_TIMEOUT_SEC = 25.0


class DaemonUnavailableError(RuntimeError):
    """No daemon answers and the GUI is not allowed to start one."""


class DaemonStartError(RuntimeError):
    """A spawned daemon exited or never became healthy."""


def probe_admin(base_url: str, token: str | None = None, *, timeout: float = 1.5) -> bool:
    """True when an admin API answers ``/health`` at *base_url*."""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        response = httpx.get(
            f"{normalize_base_url(base_url)}/health", headers=headers, timeout=timeout
        )
    except httpx.HTTPError:
        return False
    return response.status_code == 200


def admin_port(base_url: str) -> int:
    """Port of an admin URL (defaults to SP-06's 8766)."""
    parts = urlsplit(normalize_base_url(base_url))
    return parts.port or 8766


@dataclass
class DaemonHandle:
    """A reachable admin endpoint and, if this GUI spawned it, its process."""

    base_url: str
    process: subprocess.Popen | None = None
    log_path: Path | None = None

    @property
    def owned(self) -> bool:
        return self.process is not None

    def stop(self, *, timeout: float = 10.0) -> None:
        """Terminate the spawned daemon (no-op for an adopted one)."""
        process = self.process
        if process is None:
            return
        self.process = None
        if process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            logger.warning("daemon did not stop within %.1fs; killing it", timeout)
            process.kill()
            process.wait(timeout=5)


def _tail(path: Path | None, limit: int = 2000) -> str:
    if path is None or not path.exists():
        return ""
    try:
        text = path.read_text("utf-8", errors="replace")
    except OSError:
        return ""
    return text[-limit:].strip()


class DaemonSupervisor:
    """Adopt a running daemon or spawn one for the GUI session."""

    def __init__(
        self,
        base_url: str = DEFAULT_ADMIN_URL,
        *,
        token: str | None = None,
        spawn: bool = True,
        log_dir: Path | None = None,
        startup_timeout: float = DEFAULT_STARTUP_TIMEOUT_SEC,
        python: str | None = None,
        extra_args: list[str] | None = None,
    ) -> None:
        self.base_url = normalize_base_url(base_url)
        self.token = (token or "").strip() or None
        self.spawn_allowed = spawn
        self.log_dir = log_dir
        self.startup_timeout = float(startup_timeout)
        self.python = python or sys.executable
        self.extra_args = list(extra_args or [])
        self.handle: DaemonHandle | None = None

    @property
    def owned(self) -> bool:
        return bool(self.handle and self.handle.owned)

    def command(self) -> list[str]:
        """Argv used to spawn the daemon (``python -m subagent_mcp ...``)."""
        argv = [
            self.python,
            "-m",
            "subagent_mcp",
            "--daemon",
            "--admin-port",
            str(admin_port(self.base_url)),
        ]
        if self.token:
            argv += ["--admin-token", self.token]
        return argv + self.extra_args

    def ensure(self) -> DaemonHandle:
        """Return a healthy daemon, spawning one when needed and allowed."""
        handle = self.handle
        if (
            handle is not None
            and handle.owned
            and handle.process is not None
            and handle.process.poll() is None
            and probe_admin(self.base_url, self.token)
        ):
            return handle
        if probe_admin(self.base_url, self.token):
            self.handle = DaemonHandle(base_url=self.base_url)
            return self.handle
        if not self.spawn_allowed:
            raise DaemonUnavailableError(
                f"No subagent-mcp daemon answers at {self.base_url}. Start one with "
                "`subagent-mcp --daemon` or allow the GUI to spawn it."
            )
        return self._spawn()

    def _spawn(self) -> DaemonHandle:
        log_path: Path | None = None
        stdout: object = subprocess.DEVNULL
        if self.log_dir is not None:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            log_path = self.log_dir / "gui-daemon.log"
            stdout = open(log_path, "ab")  # noqa: SIM115 - handed to the child
        argv = self.command()
        logger.info("spawning daemon: %s", " ".join(argv))
        try:
            process = subprocess.Popen(
                argv,
                stdout=stdout,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            raise DaemonStartError(f"Could not start the daemon: {exc}") from exc
        finally:
            if hasattr(stdout, "close"):
                stdout.close()  # type: ignore[union-attr]

        deadline = time.monotonic() + self.startup_timeout
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise DaemonStartError(
                    f"The daemon exited with code {process.returncode}.\n"
                    f"{_tail(log_path)}"
                )
            if probe_admin(self.base_url, self.token, timeout=0.5):
                self.handle = DaemonHandle(
                    base_url=self.base_url, process=process, log_path=log_path
                )
                return self.handle
            time.sleep(0.1)
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
        raise DaemonStartError(
            f"The daemon did not answer {self.base_url}/health within "
            f"{self.startup_timeout:.0f}s.\n{_tail(log_path)}"
        )

    def stop(self) -> None:
        """Stop only a daemon this supervisor spawned (idempotent)."""
        if self.handle is not None:
            self.handle.stop()
            self.handle = None


__all__ = [
    "DaemonHandle",
    "DaemonStartError",
    "DaemonSupervisor",
    "DaemonUnavailableError",
    "admin_port",
    "probe_admin",
]
