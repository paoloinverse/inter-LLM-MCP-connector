"""SP-01 acceptance: keyring SecretStore + explicit headless fallback.

Everything runs against fake/registered keyring backends — no Secret Service,
Keychain or Credential Manager required (host-independent).
"""

import keyring
import pytest
from keyring.backend import KeyringBackend
from keyring.errors import PasswordDeleteError

from subagent_mcp.core.errors import KeyringUnavailableError, SecretStoreError
from subagent_mcp.core.secrets import (
    ENV_KEYRING_BACKEND,
    KEYRING_SERVICE,
    KeyringSecretStore,
    MemorySecretStore,
    create_secret_store,
    make_keyring_ref,
)

SECRET = "sk-LEAK-CHECK-0123456789"


class FakeKeyring(KeyringBackend):
    """Dict backend standing in for Credential Manager / Keychain / Secret Service."""

    def __init__(self) -> None:
        super().__init__()
        self.data: dict[tuple[str, str], str] = {}

    def set_password(self, service, username, password):
        self.data[(service, username)] = password

    def get_password(self, service, username):
        return self.data.get((service, username))

    def delete_password(self, service, username):
        if (service, username) not in self.data:
            raise PasswordDeleteError(service, username)
        del self.data[(service, username)]


class BrokenKeyring(KeyringBackend):
    """Simulates a headless container: every operation explodes."""

    def set_password(self, service, username, password):
        raise RuntimeError("no Secret Service")

    def get_password(self, service, username):
        raise RuntimeError("no Secret Service")

    def delete_password(self, service, username):
        raise RuntimeError("no Secret Service")


@pytest.fixture()
def use_keyring_backend():
    """Swap the global keyring backend for the test, restore afterwards."""
    original = keyring.get_keyring()

    def _use(backend: KeyringBackend) -> KeyringBackend:
        keyring.set_keyring(backend)
        return backend

    yield _use
    keyring.set_keyring(original)


def test_memory_store_round_trip():
    store = MemorySecretStore()
    assert store.get_key("p1") is None
    assert not store.has_key("p1")
    store.set_key("p1", SECRET)
    assert store.get_key("p1") == SECRET
    assert store.has_key("p1")
    store.delete_key("p1")
    store.delete_key("p1")  # idempotent
    assert not store.has_key("p1")


def test_secret_values_never_in_reprs():
    store = MemorySecretStore()
    store.set_key("p1", SECRET)
    assert SECRET not in repr(store)
    assert "p1" not in repr(store)


def test_keyring_ref_format():
    assert make_keyring_ref("p1") == "keyring://subagent-mcp/p1"


def test_keyring_store_round_trip(use_keyring_backend):
    backend = use_keyring_backend(FakeKeyring())
    store = create_secret_store("keyring")
    assert isinstance(store, KeyringSecretStore)
    store.set_key("deepseek-r1-prod", SECRET)
    assert backend.data[(KEYRING_SERVICE, "deepseek-r1-prod")] == SECRET
    assert store.get_key("deepseek-r1-prod") == SECRET
    assert store.has_key("deepseek-r1-prod")
    store.delete_key("deepseek-r1-prod")
    assert not store.has_key("deepseek-r1-prod")
    store.delete_key("deepseek-r1-prod")  # idempotent on PasswordDeleteError


def test_auto_backend_unavailable_raises_loudly(use_keyring_backend, monkeypatch):
    use_keyring_backend(BrokenKeyring())
    monkeypatch.delenv(ENV_KEYRING_BACKEND, raising=False)
    with pytest.raises(KeyringUnavailableError) as excinfo:
        create_secret_store("auto")
    message = str(excinfo.value)
    assert ENV_KEYRING_BACKEND in message
    assert "memory" in message  # the explicit fallback is named in the error


def test_env_var_memory_backend_warns_loudly(monkeypatch, capsys):
    monkeypatch.setenv(ENV_KEYRING_BACKEND, "memory")
    store = create_secret_store()
    assert isinstance(store, MemorySecretStore)
    assert ENV_KEYRING_BACKEND in capsys.readouterr().err


def test_unknown_backend_rejected():
    with pytest.raises(SecretStoreError):
        create_secret_store("bogus")


def test_explicit_backend_arg_overrides_env(monkeypatch, use_keyring_backend):
    # env says memory, explicit arg says keyring -> explicit wins and must probe
    monkeypatch.setenv(ENV_KEYRING_BACKEND, "memory")
    use_keyring_backend(FakeKeyring())
    assert isinstance(create_secret_store("keyring"), KeyringSecretStore)
