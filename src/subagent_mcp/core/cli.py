"""Thin ``subagent-mcp config …`` helpers (SP-01).

Plain functions that take explicit ``ProfileStore``/``SecretStore`` dependencies
and return printable strings; the argparse wiring itself lands in SP-05. Secret
values are never echoed in the returned text.
"""

from collections.abc import Sequence

from .errors import SecretStoreError
from .exchange import CollisionPolicy, KeyPrompt, export_profiles, import_bundle
from .secrets import KEYRING_SERVICE, SecretStore, make_keyring_ref
from .store import ProfileStore


def cmd_profiles_list(store: ProfileStore) -> str:
    """One line per profile, the active one marked with ``*``."""
    profiles = store.list_profiles()
    if not profiles:
        return "No profiles stored yet."
    state = store.get_state()
    lines = ["ID | NAME | PROVIDER | MODEL | ACTIVE"]
    for profile in profiles:  # list_profiles() is already sorted by id
        marker = "*" if state.active_profile_id == profile.id else " "
        lines.append(
            f"{profile.id} | {profile.name} | {profile.provider.value} | "
            f"{profile.connection.model} | {marker}"
        )
    return "\n".join(lines)


def cmd_profiles_show(store: ProfileStore, profile_id: str) -> str:
    """Pretty-printed profile JSON (contains no secrets by construction)."""
    return store.get_profile(profile_id).model_dump_json(indent=2)


def cmd_profiles_delete(store: ProfileStore, secrets: SecretStore, profile_id: str) -> str:
    """Delete a profile and its keyring key when one exists."""
    store.get_profile(profile_id)  # raises ProfileNotFoundError when unknown
    had_key = secrets.has_key(profile_id)
    store.delete_profile(profile_id)
    if had_key:
        secrets.delete_key(profile_id)
    return f"Deleted profile {profile_id!r}." + (
        " API key removed from keyring." if had_key else ""
    )


def cmd_active_set(store: ProfileStore, profile_id: str) -> str:
    """Point ``state.json`` at *profile_id* (must exist)."""
    store.set_active_profile(profile_id)
    return f"Active profile set to {profile_id!r}."


def cmd_key_set(
    store: ProfileStore, secrets: SecretStore, profile_id: str, api_key: str
) -> str:
    """Store the API key in the keyring and record ``keyring_ref`` on the profile."""
    if not api_key:
        raise SecretStoreError("API key must not be empty.")
    profile = store.get_profile(profile_id)
    secrets.set_key(profile_id, api_key)
    profile.keyring_ref = make_keyring_ref(profile_id)
    store.save_profile(profile)
    return (
        f"API key for {profile_id!r} stored in keyring service {KEYRING_SERVICE!r} "
        "(value not echoed)."
    )


def cmd_export(
    store: ProfileStore,
    secrets: SecretStore | None,
    path: str,
    *,
    profile_ids: Sequence[str] | None = None,
    password: str | None = None,
    embed_api_keys: bool = False,
) -> str:
    """Export one/all profiles; returns a confirmation line (never key material)."""
    result = export_profiles(
        store,
        secrets,
        profile_ids=profile_ids,
        path=path,
        password=password,
        embed_api_keys=embed_api_keys,
    )
    kind = "encrypted" if result.encrypted else "plaintext, API keys stripped"
    return (
        f"Exported {len(result.profile_ids)} profile(s) to {result.path} "
        f"[{kind}; {result.size_bytes} bytes]."
    )


def cmd_import(
    store: ProfileStore,
    secrets: SecretStore | None,
    path: str,
    *,
    password: str | None = None,
    collision: CollisionPolicy | str = CollisionPolicy.RENAME,
    key_prompt: KeyPrompt | None = None,
) -> str:
    """Import a bundle; returns the :meth:`ImportReport.summary` text."""
    report = import_bundle(
        store, secrets, path, password=password, collision=collision, key_prompt=key_prompt
    )
    return report.summary()
