"""SecretStore: API keys in the OS keyring (SP-01, spec section 7.1).

The keyring service is ``subagent-mcp`` and the username is the profile id, so
profile JSON only ever carries a non-secret ``keyring_ref`` such as
``keyring://subagent-mcp/<profile_id>``. Secret values are never logged, never
embedded in error messages about stored keys, and never included in ``repr``.

Headless/CI fallback is *explicit* (SP-01 risk note): set
``SUBAGENT_MCP_KEYRING_BACKEND=memory`` to keep keys in process memory — with
a loud warning — or ``auto``/``keyring`` for the real OS keyring. The default
``auto`` fails loudly with :class:`KeyringUnavailableError` when no Secret
Service / Keychain / Credential Manager is reachable instead of downgrading
silently.
"""

import os
import sys
from abc import ABC, abstractmethod

import keyring
from keyring.errors import PasswordDeleteError

from .errors import KeyringUnavailableError, SecretStoreError

#: OS-keyring service name shared by every profile (spec section 7.1).
KEYRING_SERVICE = "subagent-mcp"

#: Environment variable selecting the backend: ``auto`` (default), ``keyring``
#: (force OS keyring) or ``memory`` (explicit in-process fallback).
ENV_KEYRING_BACKEND = "SUBAGENT_MCP_KEYRING_BACKEND"

BACKEND_AUTO = "auto"
BACKEND_KEYRING = "keyring"
BACKEND_MEMORY = "memory"

_PROBE_SERVICE = "subagent-mcp-probe"
_PROBE_USER = "__probe__"


def make_keyring_ref(profile_id: str) -> str:
    """The non-secret ``keyring_ref`` value stored in profile JSON."""
    return f"keyring://{KEYRING_SERVICE}/{profile_id}"


class SecretStore(ABC):
    """API-key storage interface. Implementations never expose values in reprs."""

    @abstractmethod
    def set_key(self, profile_id: str, api_key: str) -> None:
        """Store *api_key* for *profile_id*, replacing any previous value."""

    @abstractmethod
    def get_key(self, profile_id: str) -> str | None:
        """Return the stored key, or ``None`` when the profile has no key."""

    @abstractmethod
    def delete_key(self, profile_id: str) -> None:
        """Remove the key for *profile_id*; idempotent when nothing is stored."""

    @abstractmethod
    def has_key(self, profile_id: str) -> bool:
        """True when a key is stored for *profile_id*."""


class MemorySecretStore(SecretStore):
    """In-process dict store: tests, CI and the explicit headless fallback."""

    def __init__(self) -> None:
        self._keys: dict[str, str] = {}

    def set_key(self, profile_id: str, api_key: str) -> None:
        self._keys[profile_id] = api_key

    def get_key(self, profile_id: str) -> str | None:
        return self._keys.get(profile_id)

    def delete_key(self, profile_id: str) -> None:
        self._keys.pop(profile_id, None)

    def has_key(self, profile_id: str) -> bool:
        return profile_id in self._keys

    def __repr__(self) -> str:
        return f"MemorySecretStore(entries={len(self._keys)})"


class KeyringSecretStore(SecretStore):
    """Real OS keyring via the ``keyring`` package (service ``subagent-mcp``)."""

    def __init__(self) -> None:
        self._keyring = keyring

    def set_key(self, profile_id: str, api_key: str) -> None:
        try:
            self._keyring.set_password(KEYRING_SERVICE, profile_id, api_key)
        except Exception as exc:
            raise SecretStoreError(
                f"keyring: cannot store API key for {profile_id!r}: {type(exc).__name__}"
            ) from exc

    def get_key(self, profile_id: str) -> str | None:
        try:
            return self._keyring.get_password(KEYRING_SERVICE, profile_id)
        except Exception as exc:
            raise SecretStoreError(
                f"keyring: cannot read API key for {profile_id!r}: {type(exc).__name__}"
            ) from exc

    def delete_key(self, profile_id: str) -> None:
        try:
            self._keyring.delete_password(KEYRING_SERVICE, profile_id)
        except PasswordDeleteError:
            return  # idempotent: nothing stored for this profile
        except Exception as exc:
            raise SecretStoreError(
                f"keyring: cannot delete API key for {profile_id!r}: {type(exc).__name__}"
            ) from exc

    def has_key(self, profile_id: str) -> bool:
        return self.get_key(profile_id) is not None

    def __repr__(self) -> str:
        return f"KeyringSecretStore(service={KEYRING_SERVICE!r})"


def create_secret_store(backend: str | None = None) -> SecretStore:
    """Build a store from *backend*, else ``SUBAGENT_MCP_KEYRING_BACKEND`` (``auto``).

    ``auto``/``keyring`` probe the OS keyring and raise
    :class:`KeyringUnavailableError` loudly when none is usable; ``memory`` is
    the explicit headless/CI fallback and warns on stderr when selected.
    """
    choice = (backend or os.environ.get(ENV_KEYRING_BACKEND, BACKEND_AUTO)).strip().lower()
    if choice == BACKEND_MEMORY:
        print(
            f"WARNING: {ENV_KEYRING_BACKEND}=memory — API keys live in process memory only "
            "and are lost when it exits. Explicit headless/CI fallback; use a real OS keyring "
            "otherwise.",
            file=sys.stderr,
        )
        return MemorySecretStore()
    if choice in (BACKEND_AUTO, BACKEND_KEYRING):
        _require_usable_keyring()
        return KeyringSecretStore()
    raise SecretStoreError(
        f"Unknown keyring backend {choice!r}. Use 'auto' (default), 'keyring' (force OS keyring) "
        f"or 'memory' (explicit headless fallback)."
    )


def _require_usable_keyring() -> None:
    """Probe the OS keyring read-only; fail loudly when none is usable."""
    try:
        keyring.get_password(_PROBE_SERVICE, _PROBE_USER)
    except Exception as exc:
        backend_name = type(keyring.get_keyring()).__name__
        raise KeyringUnavailableError(
            f"No usable OS keyring backend ({backend_name}: {type(exc).__name__}). The headless "
            f"fallback is explicit, not silent: set {ENV_KEYRING_BACKEND}=memory to keep keys in "
            "process memory, or install/configure a real backend (Secret Service on Linux, "
            "Keychain on macOS, Credential Manager on Windows)."
        ) from exc
