"""ProfileStore + AppState persistence (SP-01, spec section 7.1).

Layout under ``platformdirs.user_config_dir("subagent-mcp")``::

    profiles/<profile_id>.json   one ProfileConfig per file, atomic writes
    state.json                   active-profile pointer + file-I/O policy

All writes go through :func:`atomic_write_text` (temp file + ``os.replace``),
so a crash never leaves a half-written profile behind. Secrets never touch
this module: profiles carry ``keyring_ref`` only, and
:mod:`subagent_mcp.core.secrets` owns the OS keyring.
"""

import contextlib
import json
import os
import re
import tempfile
from collections.abc import Callable
from pathlib import Path

import platformdirs
from pydantic import ValidationError

from ..schema import AppState, FileIOPolicy, ProfileConfig
from .errors import (
    ConfigError,
    CorruptProfileError,
    CorruptStateError,
    InvalidProfileIdError,
    ProfileNotFoundError,
    UnsupportedProfileSchemaError,
)

#: Directory name below ``platformdirs.user_config_dir`` (spec section 7.1).
CONFIG_APP_NAME = "subagent-mcp"

#: Profile ids double as filenames and keyring usernames: keep them safe for both.
PROFILE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

#: On-disk profile schema version; :data:`PROFILE_MIGRATIONS` bridges older ones.
CURRENT_PROFILE_SCHEMA_VERSION = 1

#: Migration hook: ``from_version -> fn(raw dict) -> raw dict`` for the next
#: version. Append-only extension point (kernel policy); tests and future
#: schema bumps register into it via :func:`register_profile_migration`.
PROFILE_MIGRATIONS: dict[int, Callable[[dict], dict]] = {}


def register_profile_migration(from_version: int, migrate: Callable[[dict], dict]) -> None:
    """Register a migration ``from_version -> from_version + 1``.

    The callable receives the raw profile dict and must return a new dict whose
    ``schema_version`` is exactly ``from_version + 1``.
    """
    PROFILE_MIGRATIONS[from_version] = migrate


def validate_profile_id(profile_id: str) -> str:
    """Return *profile_id* when it is safe as both filename and keyring username."""
    if not PROFILE_ID_PATTERN.match(profile_id):
        raise InvalidProfileIdError(
            f"Invalid profile id {profile_id!r}: use letters, digits, '.', '_' and '-', "
            "starting with a letter or digit (max 128 characters)."
        )
    return profile_id


def migrate_profile_data(data: dict, *, source: str = "<profile>") -> dict:
    """Upgrade a raw profile dict to :data:`CURRENT_PROFILE_SCHEMA_VERSION`.

    Raises :class:`UnsupportedProfileSchemaError` for newer-than-supported files
    and :class:`CorruptProfileError` when no migration path exists.
    """
    version = data.get("schema_version", 1)
    if not isinstance(version, int) or isinstance(version, bool):
        raise CorruptProfileError(source, f"schema_version must be an int, got {version!r}")
    if version > CURRENT_PROFILE_SCHEMA_VERSION:
        raise UnsupportedProfileSchemaError(
            source,
            f"profile schema v{version} is newer than this build supports "
            f"(v{CURRENT_PROFILE_SCHEMA_VERSION}); upgrade subagent-mcp.",
        )
    while version < CURRENT_PROFILE_SCHEMA_VERSION:
        migrate = PROFILE_MIGRATIONS.get(version)
        if migrate is None:
            raise CorruptProfileError(source, f"no migration path from schema v{version}.")
        data = migrate(data)
        bumped = data.get("schema_version")
        if bumped != version + 1:
            raise CorruptProfileError(
                source,
                f"migration from v{version} must set schema_version={version + 1}, "
                f"got {bumped!r}.",
            )
        version = bumped
    return data


def atomic_write_text(path: Path, text: str) -> None:
    """Write *text* to *path* atomically: temp file in the same dir + ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
    try:  # best-effort durability of the directory entry itself
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write *data* to *path* atomically: temp file in the same dir + ``os.replace``.

    Binary sibling of :func:`atomic_write_text` (added in SP-03 for the output
    artifact sink): same mkstemp + fsync + replace durability guarantees.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
    try:  # best-effort durability of the directory entry itself
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


class ProfileStore:
    """CRUD for ``profiles/*.json`` plus the ``state.json`` pointer (SP-01).

    The filesystem is the source of truth: instances keep no cache, so separate
    processes see each other's writes. ``state.json`` updates are
    last-write-wins across processes, which is fine for a single-user control
    plane (the GUI in SP-07 and the CLI in SP-05 are the intended writers).
    """

    def __init__(self, config_dir: str | os.PathLike[str] | None = None) -> None:
        if config_dir is None:
            config_dir = platformdirs.user_config_dir(CONFIG_APP_NAME)
        self.root_dir = Path(config_dir)

    # -- paths ------------------------------------------------------------

    @property
    def profiles_dir(self) -> Path:
        """Directory holding one ``<profile_id>.json`` per profile."""
        return self.root_dir / "profiles"

    @property
    def state_path(self) -> Path:
        """Path of ``state.json`` (active profile + file-I/O policy)."""
        return self.root_dir / "state.json"

    def profile_path(self, profile_id: str) -> Path:
        """JSON file path for *profile_id* (validates the id first)."""
        return self.profiles_dir / f"{validate_profile_id(profile_id)}.json"

    # -- profile CRUD -------------------------------------------------------

    def list_profiles(self) -> list[ProfileConfig]:
        """All stored profiles sorted by id. Corrupt files fail loudly."""
        if not self.profiles_dir.is_dir():
            return []
        paths = sorted(self.profiles_dir.glob("*.json"))
        return [self._read_profile_file(path) for path in paths]

    def get_profile(self, profile_id: str) -> ProfileConfig:
        """Fetch one profile; raises :class:`ProfileNotFoundError` when absent."""
        path = self.profile_path(profile_id)
        if not path.is_file():
            raise ProfileNotFoundError(profile_id)
        return self._read_profile_file(path)

    def has_profile(self, profile_id: str) -> bool:
        """True when a file exists for *profile_id* (id validity checked)."""
        return self.profile_path(profile_id).is_file()

    def save_profile(self, profile: ProfileConfig) -> Path:
        """Atomically write *profile* to ``profiles/<id>.json``; returns the path."""
        if profile.schema_version != CURRENT_PROFILE_SCHEMA_VERSION:
            raise ConfigError(
                f"Refusing to save profile {profile.id!r} with schema_version "
                f"{profile.schema_version}; current is {CURRENT_PROFILE_SCHEMA_VERSION}."
            )
        path = self.profile_path(profile.id)
        atomic_write_text(path, profile.model_dump_json(indent=2) + "\n")
        return path

    def delete_profile(self, profile_id: str) -> None:
        """Delete one profile and clear the active pointer when it pointed here."""
        path = self.profile_path(profile_id)
        if not path.is_file():
            raise ProfileNotFoundError(profile_id)
        path.unlink()
        state = self.get_state()
        if state.active_profile_id == profile_id:
            state.active_profile_id = None
            self.save_state(state)

    # -- state.json ---------------------------------------------------------

    def get_state(self) -> AppState:
        """Read ``state.json``; returns defaults when the file does not exist yet."""
        if not self.state_path.is_file():
            return AppState()
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            return AppState.model_validate(raw)
        except (OSError, ValueError, ValidationError) as exc:
            raise CorruptStateError(str(self.state_path), str(exc)) from exc

    def save_state(self, state: AppState) -> Path:
        """Atomically write *state* to ``state.json``."""
        atomic_write_text(self.state_path, state.model_dump_json(indent=2) + "\n")
        return self.state_path

    def set_active_profile(self, profile_id: str | None) -> AppState:
        """Point ``state.json`` at *profile_id* (must exist), or ``None`` to clear."""
        if profile_id is not None and not self.has_profile(profile_id):
            raise ProfileNotFoundError(profile_id)
        state = self.get_state()
        state.active_profile_id = profile_id
        self.save_state(state)
        return state

    def get_file_io(self) -> FileIOPolicy:
        """Current file-I/O policy (spec sections 5.1, 8 Tab 3)."""
        return self.get_state().file_io

    def set_file_io(self, policy: FileIOPolicy) -> AppState:
        """Persist a new file-I/O policy (edited by the GUI in SP-07 / CLI in SP-05)."""
        state = self.get_state()
        state.file_io = policy
        self.save_state(state)
        return state

    # -- internals ----------------------------------------------------------

    def _read_profile_file(self, path: Path) -> ProfileConfig:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise CorruptProfileError(str(path), f"cannot read file: {exc}") from exc
        except ValueError as exc:
            raise CorruptProfileError(str(path), f"invalid JSON: {exc}") from exc
        if not isinstance(raw, dict):
            raise CorruptProfileError(str(path), "top-level JSON value must be an object")
        raw = migrate_profile_data(raw, source=str(path))
        try:
            profile = ProfileConfig.model_validate(raw)
        except ValidationError as exc:
            raise CorruptProfileError(str(path), f"schema validation failed: {exc}") from exc
        if profile.id != path.stem:
            raise CorruptProfileError(
                str(path), f"profile id {profile.id!r} does not match filename {path.stem!r}"
            )
        return profile
