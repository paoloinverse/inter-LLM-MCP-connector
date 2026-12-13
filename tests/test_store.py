"""SP-01 acceptance: ProfileStore CRUD, atomic writes, migrations, state.json.

All tests run against a temp config dir (no ``platformdirs`` default touched).
"""

import json

import pytest

from subagent_mcp.core.errors import (
    ConfigError,
    CorruptProfileError,
    CorruptStateError,
    InvalidProfileIdError,
    ProfileNotFoundError,
    UnsupportedProfileSchemaError,
)
from subagent_mcp.core.store import (
    CURRENT_PROFILE_SCHEMA_VERSION,
    ProfileStore,
    migrate_profile_data,
    register_profile_migration,
    validate_profile_id,
)
from subagent_mcp.schema import AppState, FileIOPolicy, ProfileConfig
from test_profile_spec_example import SPEC_7_1_EXAMPLE


@pytest.fixture()
def store(tmp_path):
    return ProfileStore(tmp_path)


def spec_profile() -> ProfileConfig:
    return ProfileConfig.model_validate_json(SPEC_7_1_EXAMPLE)


def openai_profile(name: str = "OpenAI Main", model: str = "gpt-5") -> ProfileConfig:
    return ProfileConfig.model_validate(
        {
            "id": "openai-main",
            "name": name,
            "provider": "openai",
            "connection": {"base_url": "https://api.openai.com/v1", "model": model},
        }
    )


def test_spec_7_1_example_round_trips_through_store(store):
    profile = spec_profile()
    path = store.save_profile(profile)
    assert path == store.profiles_dir / "deepseek-r1-prod.json"
    assert store.get_profile(profile.id) == profile
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk["schema_version"] == CURRENT_PROFILE_SCHEMA_VERSION
    assert on_disk["id"] == "deepseek-r1-prod"


def test_crud_round_trip(store):
    profile = spec_profile()
    assert store.list_profiles() == []
    store.save_profile(profile)
    store.save_profile(openai_profile())
    assert [p.id for p in store.list_profiles()] == ["deepseek-r1-prod", "openai-main"]
    assert store.has_profile("openai-main")
    store.delete_profile("openai-main")
    assert not store.has_profile("openai-main")
    assert [p.id for p in store.list_profiles()] == ["deepseek-r1-prod"]
    with pytest.raises(ProfileNotFoundError):
        store.delete_profile("openai-main")
    with pytest.raises(ProfileNotFoundError):
        store.get_profile("openai-main")


def test_save_overwrites_same_id(store):
    profile = spec_profile()
    store.save_profile(profile)
    profile.name = "DeepSeek Reasoner v2"
    store.save_profile(profile)
    assert store.get_profile(profile.id).name == "DeepSeek Reasoner v2"
    assert len(store.list_profiles()) == 1


def test_atomic_write_leaves_no_temp_files(store):
    profile = spec_profile()
    store.save_profile(profile)
    store.set_active_profile(profile.id)
    leftovers = [
        entry.name for entry in store.root_dir.rglob("*") if entry.name.endswith(".tmp")
    ]
    assert leftovers == []


@pytest.mark.parametrize(
    "bad_id",
    [
        "",
        ".",
        "..",
        "../evil",
        "a/b",
        "a\\b",
        "-lead",
        "_lead",
        ".hidden",
        "with space",
        "semi;colon",
        "x" * 129,
    ],
)
def test_invalid_profile_ids_rejected(store, bad_id):
    with pytest.raises(InvalidProfileIdError):
        validate_profile_id(bad_id)
    with pytest.raises(InvalidProfileIdError):
        store.get_profile(bad_id)
    with pytest.raises(InvalidProfileIdError):
        store.has_profile(bad_id)
    with pytest.raises(InvalidProfileIdError):
        store.delete_profile(bad_id)


def test_valid_profile_ids_accepted():
    for good in ["a", "deepseek-r1-prod", "Profile_1.test", "A" * 128]:
        assert validate_profile_id(good) == good


def test_save_rejects_wrong_schema_version(store):
    stale = spec_profile().model_copy(
        update={"schema_version": CURRENT_PROFILE_SCHEMA_VERSION + 1}
    )
    with pytest.raises(ConfigError):
        store.save_profile(stale)


def test_state_defaults_are_lazy(store):
    state = store.get_state()
    assert isinstance(state, AppState)
    assert state.active_profile_id is None
    assert state.file_io.max_inline_base64_bytes == 4 * 1024 * 1024
    assert state.file_io.allowed_read_dirs == []
    assert state.file_io.output_dir is None
    assert not store.state_path.exists()  # nothing written until the first change


def test_state_persists_across_instances(store):
    profile = spec_profile()
    store.save_profile(profile)
    store.set_active_profile(profile.id)
    fresh = ProfileStore(store.root_dir)
    assert fresh.get_state().active_profile_id == profile.id
    policy = FileIOPolicy(
        output_dir="/tmp/out", allowed_read_dirs=["/data"], max_inline_base64_bytes=1024
    )
    fresh.set_file_io(policy)
    assert ProfileStore(store.root_dir).get_file_io() == policy


def test_set_active_validates_existence(store):
    with pytest.raises(ProfileNotFoundError):
        store.set_active_profile("nope")
    profile = spec_profile()
    store.save_profile(profile)
    store.set_active_profile(profile.id)
    store.set_active_profile(None)
    assert store.get_state().active_profile_id is None


def test_delete_active_profile_clears_pointer(store):
    profile = spec_profile()
    store.save_profile(profile)
    store.set_active_profile(profile.id)
    store.delete_profile(profile.id)
    assert store.get_state().active_profile_id is None


def test_corrupt_state_json_raises(store):
    store.root_dir.mkdir(parents=True, exist_ok=True)
    store.state_path.write_text("{not json", encoding="utf-8")
    with pytest.raises(CorruptStateError):
        store.get_state()


def test_corrupt_profile_json_raises(store):
    store.profiles_dir.mkdir(parents=True, exist_ok=True)
    (store.profiles_dir / "broken.json").write_text("[1, 2, 3]", encoding="utf-8")
    with pytest.raises(CorruptProfileError):
        store.get_profile("broken")


def test_filename_id_mismatch_raises(store):
    profile = spec_profile()
    store.save_profile(profile)
    (store.profiles_dir / "renamed.json").write_text(
        (store.profiles_dir / f"{profile.id}.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    with pytest.raises(CorruptProfileError):
        store.get_profile("renamed")


@pytest.fixture()
def clean_migrations():
    """Isolate the global migration registry per test (restored afterwards)."""
    from subagent_mcp.core import store as store_module

    saved = dict(store_module.PROFILE_MIGRATIONS)
    store_module.PROFILE_MIGRATIONS.clear()
    yield store_module.PROFILE_MIGRATIONS
    store_module.PROFILE_MIGRATIONS.clear()
    store_module.PROFILE_MIGRATIONS.update(saved)


def _legacy_raw(**overrides):
    raw = {
        "id": "legacy",
        "name": "Legacy",
        "provider": "openai",
        "connection": {"base_url": "https://api.openai.com/v1", "model": "gpt-4"},
        "schema_version": 0,
    }
    raw.update(overrides)
    return raw


def test_migration_hook_upgrades_old_versions(store, clean_migrations):
    register_profile_migration(0, lambda data: {**data, "schema_version": 1})
    store.profiles_dir.mkdir(parents=True, exist_ok=True)
    (store.profiles_dir / "legacy.json").write_text(
        json.dumps(_legacy_raw()), encoding="utf-8"
    )
    profile = store.get_profile("legacy")
    assert profile.schema_version == 1


def test_missing_migration_path_is_loud(store, clean_migrations):
    store.profiles_dir.mkdir(parents=True, exist_ok=True)
    (store.profiles_dir / "legacy.json").write_text(
        json.dumps(_legacy_raw()), encoding="utf-8"
    )
    with pytest.raises(CorruptProfileError):
        store.get_profile("legacy")


def test_future_schema_version_rejected(store, clean_migrations):
    store.profiles_dir.mkdir(parents=True, exist_ok=True)
    raw = _legacy_raw(schema_version=CURRENT_PROFILE_SCHEMA_VERSION + 1)
    (store.profiles_dir / "future.json").write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(UnsupportedProfileSchemaError):
        store.get_profile("future")


def test_migration_must_advance_version(clean_migrations):
    register_profile_migration(0, lambda data: dict(data))  # forgets to bump
    with pytest.raises(CorruptProfileError):
        migrate_profile_data(_legacy_raw(), source="legacy")


def test_migrate_profile_data_passthrough(clean_migrations):
    raw = _legacy_raw(schema_version=1)
    assert migrate_profile_data(raw) == raw  # already current: untouched
