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


# ---------------------------------------------------------------------------
# SP-03: multimodal & file pass-through pipeline
# ---------------------------------------------------------------------------


class FilePipelineError(SubAgentMCPError):
    """Base for attachment resolution, MIME routing and download problems (SP-03)."""


class AttachmentReadError(FilePipelineError):
    """A ``path`` attachment could not be read (missing, directory, permissions)."""

    def __init__(self, path: str, reason: str) -> None:
        super().__init__(f"Cannot read attachment {path!r}: {reason}")
        self.path = path
        self.reason = reason


class AttachmentNotAllowedError(FilePipelineError):
    """A ``path`` attachment resolves outside every allowed read directory.

    The empty-allowlist default policy is the current working directory
    (``FileIOPolicy.allowed_read_dirs`` documented in ``schema.state``).
    """

    def __init__(self, path: str, allowed_dirs: list[str]) -> None:
        listing = ", ".join(repr(d) for d in allowed_dirs) if allowed_dirs else "<none>"
        super().__init__(
            f"Attachment path {path!r} is outside the allowed read directories ({listing}). "
            "Configure file_io.allowed_read_dirs (GUI Tab 3 / state.json) to widen access."
        )
        self.path = path
        self.allowed_dirs = list(allowed_dirs)


class AttachmentTooLargeError(FilePipelineError):
    """An attachment exceeds a per-file, total or inline-base64 size cap.

    ``kind`` names the cap that fired (``per-file``, ``inline base64``,
    ``total``, ``download``); ``limit`` is the cap in bytes.
    """

    def __init__(self, subject: str, limit: int, kind: str) -> None:
        super().__init__(f"{subject} exceeds the {kind} size cap ({limit:,} bytes)")
        self.subject = subject
        self.limit = limit
        self.kind = kind


class AttachmentDecodeError(FilePipelineError):
    """Base64 decoding, UTF-8 text decoding or plugin text extraction failed."""


class UnsupportedMIMEError(FilePipelineError):
    """A resolved MIME class cannot be routed to this provider's capabilities.

    Covers unsupported media for the capability set (e.g. video without the
    ``video`` flag) and generic binaries with no enabled text-extraction
    plugin; ``reason`` carries the actionable detail.
    """

    def __init__(self, mime_type: str, filename: str, reason: str) -> None:
        super().__init__(f"Unsupported attachment {filename!r} ({mime_type}): {reason}")
        self.mime_type = mime_type
        self.filename = filename
        self.reason = reason


class URLFetchError(FilePipelineError):
    """A ``url`` attachment could not be downloaded (SSRF guard, caps, network)."""

    def __init__(self, url: str, reason: str) -> None:
        super().__init__(f"Cannot download attachment URL {url!r}: {reason}")
        self.url = url
        self.reason = reason


class OrchestrationError(SubAgentMCPError):
    """Base for query-orchestration failures (SP-04).

    Raised by :class:`subagent_mcp.core.orchestrator.QueryOrchestrator` for
    conditions a caller can act on (missing profile selection, routing
    dead-ends). The MCP layer turns these into ``is_error=True`` tool results
    so the calling model can read the message and retry.
    """


class NoActiveProfileError(OrchestrationError):
    """No profile was addressed and no active profile is configured."""

    def __init__(self) -> None:
        super().__init__(
            "No profile addressed and no active profile is set; pass `profile` "
            "or select one (list_profiles shows the candidates)."
        )


class QueryCancelledError(OrchestrationError):
    """An operator cancelled the query from the control plane (SP-08).

    Raised by the orchestrator when the Admin API (GUI Cancel button) cancels
    the tracked *work* task. Unlike a client-side MCP cancellation - which
    cancels the request handler itself and still propagates
    ``asyncio.CancelledError`` - the handler survives this path, so the MCP
    layer can answer with an ``is_error=True`` tool result instead of dropping
    the request (which the SDK's streamable-HTTP writer cannot represent).
    """

    def __init__(self, request_id: str) -> None:
        super().__init__(
            f"Query {request_id} was cancelled from the control plane "
            "(Admin API / GUI)."
        )
        self.request_id = request_id


class ArtifactError(SubAgentMCPError):
    """An output artifact could not be saved (unsafe request id/filename, I/O)."""


class TransportError(SubAgentMCPError):
    """Base for transport-layer failures (SP-05 HTTP listener, STDIO shim)."""


class ListenerError(TransportError):
    """Base for HTTP listener problems."""


class ListenerConfigError(ListenerError):
    """The requested bind configuration is invalid or unsafe (spec 6.2)."""


class ListenerStartError(ListenerError):
    """The HTTP listener could not be started (bind failure, startup timeout)."""


class StdioTransportError(TransportError):
    """The STDIO shim could not reach its daemon or load its profile."""
