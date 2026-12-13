"""Persisted application-state models (SP-01, additive to kernel contract v1).

``AppState`` is what ``state.json`` holds next to ``profiles/*.json``: the
active-profile pointer plus the file-I/O policy the GUI edits (spec section 8,
Tab 3) and the multimodal pipeline enforces (spec section 5.1).
"""

from pydantic import BaseModel, ConfigDict, Field

#: Spec section 5.1: inline base64 attachments are capped at 4 MB by default.
DEFAULT_MAX_INLINE_BASE64_BYTES = 4 * 1024 * 1024


class FileIOPolicy(BaseModel):
    """File-I/O policy persisted in ``state.json`` (spec sections 5.1, 8 Tab 3)."""

    model_config = ConfigDict(extra="forbid")

    output_dir: str | None = Field(
        default=None,
        description="Download directory for output artifacts; None defers to the SP-03 default.",
    )
    allowed_read_dirs: list[str] = Field(
        default_factory=list,
        description=(
            "Allowlist of local directories 'path' attachments may be read from. "
            "Empty list means no allowlist is configured (SP-03 applies its default policy)."
        ),
    )
    max_inline_base64_bytes: int = Field(
        default=DEFAULT_MAX_INLINE_BASE64_BYTES,
        ge=1,
        description="Inline base64 attachment size cap (spec 5.1 default: 4 MB).",
    )


class AppState(BaseModel):
    """Contents of ``state.json`` (SP-01): active profile + file-I/O policy."""

    model_config = ConfigDict(extra="forbid")

    schema_version: int = Field(
        default=1, ge=1, description="State schema version for future migrations."
    )
    active_profile_id: str | None = Field(
        default=None,
        description="Profile id used when a request does not name one explicitly.",
    )
    file_io: FileIOPolicy = Field(default_factory=FileIOPolicy)
