"""Core layer: profile store, secrets, export/import and CLI helpers (SP-01).

The orchestrator, event bus and file pipeline (SP-03/SP-04/SP-06) land here too.
"""

from .errors import (
    BundleFormatError,
    ConfigError,
    CorruptProfileError,
    CorruptStateError,
    DecryptionError,
    EncryptionRequiredError,
    ExchangeError,
    InvalidProfileIdError,
    KeyringUnavailableError,
    ProfileNotFoundError,
    SecretStoreError,
    SubAgentMCPError,
    UnsupportedProfileSchemaError,
)
from .exchange import (
    BUNDLE_FORMAT_VERSION,
    BUNDLE_KIND,
    CollisionPolicy,
    ExportResult,
    ImportReport,
    KeyPrompt,
    export_profiles,
    import_bundle,
)
from .secrets import (
    ENV_KEYRING_BACKEND,
    KEYRING_SERVICE,
    KeyringSecretStore,
    MemorySecretStore,
    SecretStore,
    create_secret_store,
    make_keyring_ref,
)
from .store import (
    CURRENT_PROFILE_SCHEMA_VERSION,
    PROFILE_ID_PATTERN,
    ProfileStore,
    atomic_write_text,
    migrate_profile_data,
    register_profile_migration,
    validate_profile_id,
)

__all__ = [
    # errors
    "SubAgentMCPError",
    "ConfigError",
    "InvalidProfileIdError",
    "ProfileNotFoundError",
    "CorruptProfileError",
    "UnsupportedProfileSchemaError",
    "CorruptStateError",
    "SecretStoreError",
    "KeyringUnavailableError",
    "ExchangeError",
    "BundleFormatError",
    "EncryptionRequiredError",
    "DecryptionError",
    # store
    "ProfileStore",
    "atomic_write_text",
    "validate_profile_id",
    "migrate_profile_data",
    "register_profile_migration",
    "CURRENT_PROFILE_SCHEMA_VERSION",
    "PROFILE_ID_PATTERN",
    # secrets
    "SecretStore",
    "MemorySecretStore",
    "KeyringSecretStore",
    "create_secret_store",
    "make_keyring_ref",
    "KEYRING_SERVICE",
    "ENV_KEYRING_BACKEND",
    # exchange
    "export_profiles",
    "import_bundle",
    "CollisionPolicy",
    "ExportResult",
    "ImportReport",
    "KeyPrompt",
    "BUNDLE_KIND",
    "BUNDLE_FORMAT_VERSION",
]
