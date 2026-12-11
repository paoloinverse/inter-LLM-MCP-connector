"""SP-01: thin config CLI helpers return printable strings, never secrets."""

import json

import pytest

from subagent_mcp.core.cli import (
    cmd_active_set,
    cmd_export,
    cmd_import,
    cmd_key_set,
    cmd_profiles_delete,
    cmd_profiles_list,
    cmd_profiles_show,
)
from subagent_mcp.core.errors import ProfileNotFoundError, SecretStoreError
from subagent_mcp.core.secrets import MemorySecretStore, make_keyring_ref
from subagent_mcp.core.store import ProfileStore
from subagent_mcp.schema import ProfileConfig
from test_profile_spec_example import SPEC_7_1_EXAMPLE

KEY = "sk-cli-secret-xyz"


@pytest.fixture()
def setup(tmp_path):
    store = ProfileStore(tmp_path)
    store.save_profile(ProfileConfig.model_validate_json(SPEC_7_1_EXAMPLE))
    secrets = MemorySecretStore()
    return store, secrets


def test_list_empty(tmp_path):
    store = ProfileStore(tmp_path)
    assert cmd_profiles_list(store) == "No profiles stored yet."


def test_list_marks_active(setup):
    store, secrets = setup
    cmd_key_set(store, secrets, "deepseek-r1-prod", KEY)
    cmd_active_set(store, "deepseek-r1-prod")
    text = cmd_profiles_list(store)
    assert "deepseek-r1-prod" in text
    assert "*" in text
    assert KEY not in text


def test_show_returns_json(setup):
    store, _ = setup
    data = json.loads(cmd_profiles_show(store, "deepseek-r1-prod"))
    assert data["id"] == "deepseek-r1-prod"


def test_key_set_stores_and_never_echoes(setup):
    store, secrets = setup
    out = cmd_key_set(store, secrets, "deepseek-r1-prod", KEY)
    assert KEY not in out
    assert secrets.get_key("deepseek-r1-prod") == KEY
    assert (
        store.get_profile("deepseek-r1-prod").keyring_ref
        == make_keyring_ref("deepseek-r1-prod")
    )


def test_key_set_unknown_profile(setup):
    store, secrets = setup
    with pytest.raises(ProfileNotFoundError):
        cmd_key_set(store, secrets, "ghost", KEY)


def test_key_set_empty_rejected(setup):
    store, secrets = setup
    with pytest.raises(SecretStoreError):
        cmd_key_set(store, secrets, "deepseek-r1-prod", "")


def test_delete_removes_profile_and_key(setup):
    store, secrets = setup
    cmd_key_set(store, secrets, "deepseek-r1-prod", KEY)
    out = cmd_profiles_delete(store, secrets, "deepseek-r1-prod")
    assert "keyring" in out.lower()
    assert not store.has_profile("deepseek-r1-prod")
    assert not secrets.has_key("deepseek-r1-prod")


def test_export_import_round_trip_strings(setup, tmp_path):
    store, secrets = setup
    cmd_key_set(store, secrets, "deepseek-r1-prod", KEY)
    out = tmp_path / "bundle.json"
    text = cmd_export(store, secrets, str(out))
    assert "Exported 1 profile(s)" in text
    assert "plaintext" in text
    fresh = ProfileStore(tmp_path / "other")
    report_text = cmd_import(fresh, MemorySecretStore(), str(out))
    assert "imported=1" in report_text
