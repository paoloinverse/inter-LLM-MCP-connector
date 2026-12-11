"""SP-01 acceptance: export/import bundles, encryption, collisions, missing keys."""

import json

import pytest

from subagent_mcp.core.errors import (
    BundleFormatError,
    DecryptionError,
    EncryptionRequiredError,
    ExchangeError,
)
from subagent_mcp.core.exchange import BUNDLE_KIND, CollisionPolicy, export_profiles, import_bundle
from subagent_mcp.core.secrets import MemorySecretStore, make_keyring_ref
from subagent_mcp.core.store import ProfileStore
from subagent_mcp.schema import ProfileConfig
from test_profile_spec_example import SPEC_7_1_EXAMPLE

KEY_A = "sk-aaaa-1111"
KEY_B = "sk-bbbb-2222"


@pytest.fixture()
def source(tmp_path):
    """Store with the spec 7.1 profile + an OpenAI one, each with a keyring key."""
    store = ProfileStore(tmp_path / "source")
    store.save_profile(ProfileConfig.model_validate_json(SPEC_7_1_EXAMPLE))
    store.save_profile(
        ProfileConfig.model_validate(
            {
                "id": "openai-main",
                "name": "OpenAI Main",
                "provider": "openai",
                "connection": {"base_url": "https://api.openai.com/v1", "model": "gpt-5"},
            }
        )
    )
    secrets = MemorySecretStore()
    secrets.set_key("deepseek-r1-prod", KEY_A)
    secrets.set_key("openai-main", KEY_B)
    for profile_id in ("deepseek-r1-prod", "openai-main"):
        profile = store.get_profile(profile_id)
        profile.keyring_ref = make_keyring_ref(profile_id)
        store.save_profile(profile)
    return store, secrets


@pytest.fixture()
def target(tmp_path):
    return ProfileStore(tmp_path / "target")


def test_plaintext_export_strips_keys(source, tmp_path):
    store, secrets = source
    out = tmp_path / "bundle.json"
    result = export_profiles(store, secrets, path=out)
    assert result.encrypted is False
    assert result.api_keys_embedded is False
    assert sorted(result.profile_ids) == ["deepseek-r1-prod", "openai-main"]
    text = out.read_text(encoding="utf-8")
    assert KEY_A not in text
    assert KEY_B not in text
    bundle = json.loads(text)
    assert bundle["manifest"]["bundle"] == BUNDLE_KIND
    assert all(entry["api_key"] is None for entry in bundle["profiles"])


def test_export_selected_and_unknown_ids(source, tmp_path):
    store, secrets = source
    result = export_profiles(
        store, secrets, profile_ids=["openai-main"], path=tmp_path / "one.json"
    )
    assert result.profile_ids == ["openai-main"]
    with pytest.raises(ExchangeError):
        export_profiles(store, secrets, profile_ids=["ghost"], path=tmp_path / "x.json")
    with pytest.raises(ExchangeError):
        export_profiles(store, secrets, profile_ids=[], path=tmp_path / "x.json")


def test_no_plaintext_key_in_any_written_json(source, target, tmp_path):
    """Acceptance: no plaintext key ever appears in any written JSON file."""
    store, secrets = source
    store.set_active_profile("deepseek-r1-prod")  # writes state.json
    store.set_file_io(store.get_file_io())
    out = tmp_path / "bundle.json"
    export_profiles(store, secrets, path=out)
    json_files = [
        *store.root_dir.rglob("*.json"),
        *target.root_dir.rglob("*.json"),
        out,
    ]
    assert len(json_files) >= 3  # two profiles + state.json + bundle
    for path in json_files:
        text = path.read_text(encoding="utf-8")
        assert KEY_A not in text
        assert KEY_B not in text


def test_plaintext_import_reports_missing_keys(source, target, tmp_path):
    store, secrets = source
    out = tmp_path / "bundle.json"
    export_profiles(store, secrets, path=out)
    report = import_bundle(target, MemorySecretStore(), out)
    assert sorted(report.imported) == ["deepseek-r1-prod", "openai-main"]
    assert report.overwritten == []
    assert report.skipped == []
    assert report.renamed == []
    assert report.invalid == []
    assert sorted(report.missing_keys) == ["deepseek-r1-prod", "openai-main"]
    assert target.get_profile("openai-main").name == "OpenAI Main"


def test_import_missing_key_prompt_callback(source, target, tmp_path):
    store, _ = source
    out = tmp_path / "bundle.json"
    export_profiles(store, path=out)  # plaintext: keys stripped
    asked: list[tuple[str, str]] = []

    def prompt(profile_id: str, name: str) -> str | None:
        asked.append((profile_id, name))
        return {"deepseek-r1-prod": KEY_A}.get(profile_id)

    secrets = MemorySecretStore()
    report = import_bundle(target, secrets, out, key_prompt=prompt)
    assert sorted(asked) == [
        ("deepseek-r1-prod", "DeepSeek Reasoner"),
        ("openai-main", "OpenAI Main"),
    ]
    assert secrets.get_key("deepseek-r1-prod") == KEY_A
    assert report.missing_keys == ["openai-main"]
    assert (
        target.get_profile("deepseek-r1-prod").keyring_ref
        == make_keyring_ref("deepseek-r1-prod")
    )
    assert target.get_profile("openai-main").keyring_ref is None


def test_collision_rename(source, target, tmp_path):
    store, secrets = source
    out = tmp_path / "bundle.json"
    export_profiles(store, secrets, path=out)
    target.save_profile(
        ProfileConfig.model_validate(
            {
                "id": "openai-main",
                "name": "Pre-existing",
                "provider": "openai",
                "connection": {"base_url": "https://api.openai.com/v1", "model": "gpt-4o"},
            }
        )
    )
    report = import_bundle(target, MemorySecretStore(), out, collision=CollisionPolicy.RENAME)
    assert ("openai-main", "openai-main-2") in report.renamed
    assert target.get_profile("openai-main").name == "Pre-existing"
    assert target.get_profile("openai-main-2").name == "OpenAI Main"


def test_collision_overwrite(source, target, tmp_path):
    store, secrets = source
    out = tmp_path / "bundle.json"
    export_profiles(store, secrets, path=out)
    target.save_profile(
        ProfileConfig.model_validate(
            {
                "id": "openai-main",
                "name": "Pre-existing",
                "provider": "openai",
                "connection": {"base_url": "https://api.openai.com/v1", "model": "gpt-4o"},
            }
        )
    )
    report = import_bundle(target, MemorySecretStore(), out, collision=CollisionPolicy.OVERWRITE)
    assert report.overwritten == ["openai-main"]
    assert report.imported == ["deepseek-r1-prod"]
    assert target.get_profile("openai-main").name == "OpenAI Main"
    assert target.get_profile("openai-main").connection.model == "gpt-5"


def test_collision_skip(source, target, tmp_path):
    store, secrets = source
    out = tmp_path / "bundle.json"
    export_profiles(store, secrets, path=out)
    target.save_profile(
        ProfileConfig.model_validate(
            {
                "id": "openai-main",
                "name": "Pre-existing",
                "provider": "openai",
                "connection": {"base_url": "https://api.openai.com/v1", "model": "gpt-4o"},
            }
        )
    )
    report = import_bundle(target, MemorySecretStore(), out, collision=CollisionPolicy.SKIP)
    assert report.skipped == ["openai-main"]
    assert report.imported == ["deepseek-r1-prod"]
    assert target.get_profile("openai-main").name == "Pre-existing"


def test_encrypted_export_requires_password_for_embed(source, tmp_path):
    store, secrets = source
    with pytest.raises(EncryptionRequiredError):
        export_profiles(store, secrets, path=tmp_path / "x.json", embed_api_keys=True)


def test_encrypted_round_trip_and_wrong_password(source, target, tmp_path):
    store, secrets = source
    out = tmp_path / "secret.json"
    result = export_profiles(
        store, secrets, path=out, password="correct horse", embed_api_keys=True
    )
    assert result.encrypted is True
    assert result.api_keys_embedded is True
    text = out.read_text(encoding="utf-8")
    assert KEY_A not in text
    assert KEY_B not in text
    assert "encrypted_payload_b64" in text
    assert json.loads(text)["manifest"]["encryption"]["scheme"] == "fernet"

    fresh = MemorySecretStore()
    report = import_bundle(target, fresh, out, password="correct horse")
    assert sorted(report.imported) == ["deepseek-r1-prod", "openai-main"]
    assert report.missing_keys == []
    assert fresh.get_key("deepseek-r1-prod") == KEY_A
    assert fresh.get_key("openai-main") == KEY_B
    assert (
        target.get_profile("deepseek-r1-prod").keyring_ref
        == make_keyring_ref("deepseek-r1-prod")
    )
    with pytest.raises(DecryptionError):
        import_bundle(target, MemorySecretStore(), out, password="wrong password")


def test_import_encrypted_without_password(source, target, tmp_path):
    store, secrets = source
    out = tmp_path / "secret.json"
    export_profiles(store, secrets, path=out, password="pw", embed_api_keys=True)
    with pytest.raises(EncryptionRequiredError):
        import_bundle(target, MemorySecretStore(), out)


def test_corrupt_and_foreign_bundles_rejected(target, tmp_path):
    junk = tmp_path / "junk.json"
    junk.write_text("[1,2,3]", encoding="utf-8")
    with pytest.raises(BundleFormatError):
        import_bundle(target, MemorySecretStore(), junk)
    with pytest.raises(BundleFormatError):  # missing file
        import_bundle(target, MemorySecretStore(), tmp_path / "missing.json")
    no_manifest = tmp_path / "no-manifest.json"
    no_manifest.write_text(json.dumps({"profiles": []}), encoding="utf-8")
    with pytest.raises(BundleFormatError):
        import_bundle(target, MemorySecretStore(), no_manifest)
    wrong_version = tmp_path / "v999.json"
    wrong_version.write_text(
        json.dumps({"manifest": {"bundle": BUNDLE_KIND, "format_version": 999}, "profiles": []}),
        encoding="utf-8",
    )
    with pytest.raises(BundleFormatError):
        import_bundle(target, MemorySecretStore(), wrong_version)


def test_invalid_entries_reported_not_fatal(target, tmp_path):
    good = json.loads(ProfileConfig.model_validate_json(SPEC_7_1_EXAMPLE).model_dump_json())
    bundle = {
        "manifest": {"bundle": BUNDLE_KIND, "format_version": 1},
        "profiles": [
            {
                "profile": {
                    "id": "bad",
                    "name": "Bad",
                    "provider": "nope",
                    "connection": {"base_url": "https://x.example", "model": "m"},
                },
                "api_key": None,
            },
            "not-an-object",
            {"profile": good, "api_key": None},
        ],
    }
    path = tmp_path / "mixed.json"
    path.write_text(json.dumps(bundle), encoding="utf-8")
    report = import_bundle(target, MemorySecretStore(), path)
    assert [index for index, _ in report.invalid] == [0, 1]
    assert report.imported == ["deepseek-r1-prod"]


def test_overwrite_with_existing_key_needs_no_prompt(target, tmp_path):
    profile = ProfileConfig.model_validate_json(SPEC_7_1_EXAMPLE)
    profile.keyring_ref = make_keyring_ref(profile.id)
    target.save_profile(profile)
    secrets = MemorySecretStore()
    secrets.set_key(profile.id, KEY_A)
    bundle = {
        "manifest": {"bundle": BUNDLE_KIND, "format_version": 1},
        "profiles": [{"profile": profile.model_dump(mode="json"), "api_key": None}],
    }
    path = tmp_path / "b.json"
    path.write_text(json.dumps(bundle), encoding="utf-8")
    report = import_bundle(target, secrets, path, collision=CollisionPolicy.OVERWRITE)
    assert report.overwritten == [profile.id]
    assert report.missing_keys == []
    assert target.get_profile(profile.id).keyring_ref == make_keyring_ref(profile.id)
    assert secrets.get_key(profile.id) == KEY_A
