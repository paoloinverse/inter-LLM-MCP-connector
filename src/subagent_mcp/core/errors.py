"""Exception hierarchy for the core layer (SP-01).

Every error derives from :class:`SubAgentMCPError` so the CLI (SP-05) and the
Admin API (SP-06) can catch one family and map it to exit codes / HTTP
statuses. Error messages must never contain secret values.
"""


class SubAgentMCPError(Exception):
    """Base class for all subagent-mcp core errors."""


class ConfigError(SubAgentMCPError):
    """Base for config-store problems."""


class InvalidProfileIdError(ConfigError):
    """A profile id is not safe to use as both filename and keyring username."""


class ProfileNotFoundError(ConfigError):
    """No profile with the given id exists in the store."""

    def __init__(self, profile_id: str) -> None:
        super().__init__(f"No profile with id {profile_id!r}.")
        self.profile_id = profile_id


class CorruptProfileError(ConfigError):
    """A stored profile JSON file could not be read, migrated or validated."""

    def __init__(self, path: str, reason: str) -> None:
        super().__init__(f"Corrupt profile file {path}: {reason}")
        self.path = path


class UnsupportedProfileSchemaError(CorruptProfileError):
    """Profile schema version is newer than this build supports (no downgrade path)."""


class CorruptStateError(ConfigError):
    """``state.json`` could not be read or validated."""

    def __init__(self, path: str, reason: str) -> None:
        super().__init__(f"Corrupt state file {path}: {reason}")
        self.path = path


class SecretStoreError(SubAgentMCPError):
    """Base for secret-store (keyring) problems."""


class KeyringUnavailableError(SecretStoreError):
    """No usable OS keyring backend; the message names the explicit fallback."""


class ExchangeError(SubAgentMCPError):
    """Base for export/import problems."""


class BundleFormatError(ExchangeError):
    """An export bundle is missing, unreadable or not a subagent-mcp bundle."""


class EncryptionRequiredError(ExchangeError):
    """An operation needs a password but none was given (or keys were requested
    without encryption)."""


class DecryptionError(ExchangeError):
    """An encrypted bundle could not be decrypted: wrong password or corruption."""
