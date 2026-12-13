"""Export / import of profile bundles (SP-01, spec section 7.2).

Bundle (``.json``) shapes
-------------------------
Plaintext — API keys always stripped (``"api_key": null``)::

    {"manifest": {...}, "profiles": [{"profile": {...}, "api_key": null}, ...]}

Password-encrypted (Fernet + PBKDF2-HMAC-SHA256)::

    {"manifest": {..., "encryption": {...}}, "encrypted_payload_b64": "<token>"}

The encrypted payload decrypts to the same inner structure; API keys are
embedded only on explicit opt-in (``embed_api_keys=True``), which requires a
password. Import validates every entry against the kernel schema, applies a
collision policy (rename / overwrite / skip) and reports missing API keys
through a prompt callback.
"""

import base64
import hashlib
import json
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from pydantic import ValidationError

from ..schema import ProfileConfig
from .errors import (
    BundleFormatError,
    DecryptionError,
    EncryptionRequiredError,
    ExchangeError,
)
from .secrets import SecretStore, make_keyring_ref
from .store import ProfileStore, atomic_write_text

#: Identifies a subagent-mcp bundle in ``manifest.bundle``.
BUNDLE_KIND = "subagent-mcp-profile-bundle"

#: Bundle format version; bumped only with a CHANGELOG entry.
BUNDLE_FORMAT_VERSION = 1

#: PBKDF2-HMAC-SHA256 iterations for password -> Fernet key derivation.
PBKDF2_ITERATIONS = 480_000

_SALT_BYTES = 16


class CollisionPolicy(StrEnum):
    """What import does when a profile id already exists in the target store."""

    RENAME = "rename"
    OVERWRITE = "overwrite"
    SKIP = "skip"


#: Prompt callback for missing keys: ``(profile_id, display_name) -> key | None``.
KeyPrompt = Callable[[str, str], str | None]


@dataclass(slots=True)
class ExportResult:
    """Outcome of :func:`export_profiles`."""

    path: Path
    profile_ids: list[str]
    encrypted: bool
    api_keys_embedded: bool
    size_bytes: int


@dataclass(slots=True)
class ImportReport:
    """Per-entry outcome of :func:`import_bundle` (best-effort, never silent)."""

    imported: list[str] = field(default_factory=list)
    overwritten: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    renamed: list[tuple[str, str]] = field(default_factory=list)
    missing_keys: list[str] = field(default_factory=list)
    invalid: list[tuple[int, str]] = field(default_factory=list)

    def summary(self) -> str:
        """Multi-line human-readable summary (the CLI prints this; never keys)."""
        lines = [
            f"imported={len(self.imported)} overwritten={len(self.overwritten)} "
            f"skipped={len(self.skipped)} renamed={len(self.renamed)} "
            f"missing_keys={len(self.missing_keys)} invalid={len(self.invalid)}"
        ]
        for old_id, new_id in self.renamed:
            lines.append(f"  renamed: {old_id} -> {new_id}")
        for profile_id in self.missing_keys:
            lines.append(f"  missing API key: {profile_id}")
        for index, error in self.invalid:
            lines.append(f"  invalid entry #{index}: {error}")
        return "\n".join(lines)


def export_profiles(
    store: ProfileStore,
    secrets: SecretStore | None = None,
    *,
    profile_ids: Sequence[str] | None = None,
    path: str | os.PathLike[str],
    password: str | None = None,
    embed_api_keys: bool = False,
) -> ExportResult:
    """Bundle one or all profiles into a ``.json`` file at *path*.

    API keys are stripped by default (``"api_key": null``, spec section 7.2).
    Embedding keys is only allowed together with *password* (encrypted export).
    """
    if embed_api_keys and password is None:
        raise EncryptionRequiredError("embed_api_keys requires a password (encrypted export).")
    if embed_api_keys and secrets is None:
        raise ExchangeError("embed_api_keys requires a SecretStore to read the keys from.")
    ids = list(profile_ids) if profile_ids is not None else [p.id for p in store.list_profiles()]
    if not ids:
        raise ExchangeError("Nothing to export: no profiles selected.")
    missing = [profile_id for profile_id in ids if not store.has_profile(profile_id)]
    if missing:
        raise ExchangeError(f"Cannot export, unknown profile id(s): {', '.join(missing)}.")
    profiles = [store.get_profile(profile_id) for profile_id in ids]
    entries: list[dict] = []
    for profile in profiles:
        api_key = secrets.get_key(profile.id) if embed_api_keys and secrets else None
        entries.append({"profile": profile.model_dump(mode="json"), "api_key": api_key})
    manifest: dict = {
        "bundle": BUNDLE_KIND,
        "format_version": BUNDLE_FORMAT_VERSION,
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "profile_ids": [profile.id for profile in profiles],
        "encryption": None,
    }
    out_path = Path(path)
    if password is None:
        # Plaintext bundle: every entry carries "api_key": null (spec section 7.2).
        inner = {"manifest": manifest, "profiles": entries}
        atomic_write_text(out_path, json.dumps(inner, indent=2) + "\n")
        return ExportResult(
            path=out_path,
            profile_ids=list(manifest["profile_ids"]),
            encrypted=False,
            api_keys_embedded=False,
            size_bytes=out_path.stat().st_size,
        )
    salt = os.urandom(_SALT_BYTES)
    fernet_key = _derive_key(password, salt)
    payload = json.dumps({"manifest": manifest, "profiles": entries}).encode("utf-8")
    token = Fernet(fernet_key).encrypt(payload)
    manifest["encryption"] = {
        "scheme": "fernet",
        "kdf": "pbkdf2-hmac-sha256",
        "iterations": PBKDF2_ITERATIONS,
        "salt_b64": base64.urlsafe_b64encode(salt).decode("ascii"),
    }
    envelope = {"manifest": manifest, "encrypted_payload_b64": token.decode("ascii")}
    atomic_write_text(out_path, json.dumps(envelope, indent=2) + "\n")
    return ExportResult(
        path=out_path,
        profile_ids=list(manifest["profile_ids"]),
        encrypted=True,
        api_keys_embedded=embed_api_keys,
        size_bytes=out_path.stat().st_size,
    )


def import_bundle(
    store: ProfileStore,
    secrets: SecretStore | None,
    path: str | os.PathLike[str],
    *,
    password: str | None = None,
    collision: CollisionPolicy | str = CollisionPolicy.RENAME,
    key_prompt: KeyPrompt | None = None,
) -> ImportReport:
    """Import a bundle written by :func:`export_profiles`.

    Every entry is validated against the kernel schema; id collisions follow
    *collision*; missing API keys are offered to *key_prompt* (when given) and
    otherwise reported. Best-effort: invalid entries are collected in the
    report instead of aborting the whole import.
    """
    policy = CollisionPolicy(collision)
    source = Path(path)
    try:
        raw = json.loads(source.read_text(encoding="utf-8"))
    except OSError as exc:
        raise BundleFormatError(f"Cannot read bundle {source}: {exc}") from exc
    except ValueError as exc:
        raise BundleFormatError(f"Bundle {source.name} is not valid JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise BundleFormatError("Bundle top level must be a JSON object.")
    if "encrypted_payload_b64" in raw:
        if password is None:
            raise EncryptionRequiredError(
                f"Bundle {source.name} is encrypted; a password is required."
            )
        inner = _decrypt_bundle(raw, password, source)
    elif "profiles" in raw:
        inner = raw
    else:
        raise BundleFormatError("Bundle has neither 'profiles' nor 'encrypted_payload_b64'.")
    manifest = inner.get("manifest")
    if not isinstance(manifest, dict) or manifest.get("bundle") != BUNDLE_KIND:
        raise BundleFormatError("Not a subagent-mcp profile bundle (bad or missing manifest).")
    version = manifest.get("format_version")
    if version != BUNDLE_FORMAT_VERSION:
        raise BundleFormatError(
            f"Unsupported bundle format_version {version!r} (expected {BUNDLE_FORMAT_VERSION})."
        )
    entries = inner.get("profiles")
    if not isinstance(entries, list):
        raise BundleFormatError("Inner bundle must carry a 'profiles' list.")
    report = ImportReport()
    for index, entry in enumerate(entries):
        _import_entry(store, secrets, entry, index, policy, key_prompt, report)
    return report


def _derive_key(password: str, salt: bytes, iterations: int = PBKDF2_ITERATIONS) -> bytes:
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, iterations, dklen=32
    )
    return base64.urlsafe_b64encode(digest)


def _decrypt_bundle(raw: dict, password: str, source: Path) -> dict:
    manifest = raw.get("manifest")
    encryption = manifest.get("encryption") if isinstance(manifest, dict) else None
    if not isinstance(encryption, dict) or encryption.get("scheme") != "fernet":
        raise BundleFormatError(
            "Encrypted bundle is missing fernet 'manifest.encryption' metadata."
        )
    try:
        salt = base64.urlsafe_b64decode(encryption["salt_b64"])
        iterations = int(encryption["iterations"])
        token = raw["encrypted_payload_b64"].encode("ascii")
    except (KeyError, TypeError, ValueError) as exc:
        raise BundleFormatError(f"Bad encryption metadata in {source.name}: {exc}") from exc
    key = _derive_key(password, salt, iterations)
    try:
        payload = Fernet(key).decrypt(token)
        data = json.loads(payload)
    except (InvalidToken, ValueError) as exc:
        raise DecryptionError(
            f"Cannot decrypt {source.name}: wrong password or corrupted bundle."
        ) from exc
    if not isinstance(data, dict):
        raise DecryptionError(f"Decrypted payload of {source.name} is not a JSON object.")
    return data


def _unique_profile_id(store: ProfileStore, base_id: str) -> str:
    """First free ``<base>-<n>`` id (n from 2), truncated so it stays a valid id."""
    for number in range(2, 1000):
        candidate = f"{base_id[:124]}-{number}"
        if not store.has_profile(candidate):
            return candidate
    raise ExchangeError(f"Cannot find a free id for {base_id!r} (tried up to -999).")


def _import_entry(
    store: ProfileStore,
    secrets: SecretStore | None,
    entry: object,
    index: int,
    policy: CollisionPolicy,
    key_prompt: KeyPrompt | None,
    report: ImportReport,
) -> None:
    """Import one bundle entry; every outcome is recorded in *report*."""
    if not isinstance(entry, dict) or not isinstance(entry.get("profile"), dict):
        report.invalid.append((index, "entry must be an object with a 'profile' object"))
        return
    try:
        profile = ProfileConfig.model_validate(entry["profile"])
    except ValidationError as exc:
        report.invalid.append((index, f"schema validation failed: {exc}"))
        return
    api_key = entry.get("api_key")
    if api_key is not None and not isinstance(api_key, str):
        report.invalid.append((index, "'api_key' must be a string or null"))
        return
    original_id = profile.id
    existed = store.has_profile(original_id)
    if existed and policy is CollisionPolicy.SKIP:
        report.skipped.append(original_id)
        return
    final_id = original_id
    renamed = False
    if existed and policy is CollisionPolicy.RENAME:
        final_id = _unique_profile_id(store, original_id)
        renamed = True
        report.renamed.append((original_id, final_id))
    current = (
        profile.model_copy(update={"id": final_id, "keyring_ref": None})
        if renamed
        else profile
    )
    expects_key = api_key is not None or profile.keyring_ref is not None
    key_stored = False
    if expects_key and secrets is not None:
        if api_key is not None:
            secrets.set_key(final_id, api_key)
            key_stored = True
        elif secrets.has_key(final_id):
            key_stored = True  # a key for this id already lives on this machine
        elif key_prompt is not None:
            prompted = key_prompt(final_id, current.name)
            if prompted:
                secrets.set_key(final_id, prompted)
                key_stored = True
    if expects_key and not key_stored:
        # Honest JSON: no key is stored for this id, so drop any stale reference.
        report.missing_keys.append(final_id)
        current = current.model_copy(update={"keyring_ref": None})
    elif key_stored:
        current = current.model_copy(update={"keyring_ref": make_keyring_ref(final_id)})
    store.save_profile(current)
    if existed and not renamed:
        report.overwritten.append(final_id)
    else:
        report.imported.append(final_id)
