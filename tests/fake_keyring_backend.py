"""Test-only keyring backend (loaded by the STDIO subprocess via
``PYTHON_KEYRING_BACKEND=fake_keyring_backend.FakeKeyring``).

Returns one password from ``FAKE_KEYRING_PASSWORD`` for every lookup, so a
spawned ``subagent-mcp --stdio --mode standalone`` can resolve an API key
without touching the developer's real OS keyring.
"""

from __future__ import annotations

import os

from keyring.backend import KeyringBackend


class FakeKeyring(KeyringBackend):
    priority = 1  # type: ignore[assignment]

    def get_password(self, service: str, username: str) -> str | None:
        return os.environ.get("FAKE_KEYRING_PASSWORD")

    def set_password(self, service: str, username: str, password: str) -> None:
        pass

    def delete_password(self, service: str, username: str) -> None:
        pass
