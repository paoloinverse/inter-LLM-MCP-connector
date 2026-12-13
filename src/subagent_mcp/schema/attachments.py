"""Attachment reference model (spec 3.1, 5.1)."""

from pydantic import BaseModel, ConfigDict, Field

from .enums import SourceType


class Attachment(BaseModel):
    """A single attachment passed to ``query_subagent``.

    The meaning of ``data`` depends on ``source_type``:

    * ``path`` - local filesystem path, read by the SP-03 resolver (allowlists,
      size caps, MIME via mimetypes + magic bytes);
    * ``base64`` - raw base64 string, subject to the configurable inline cap
      (default 4 MB);
    * ``url`` - remote URL, passed through where the provider supports URL
      inputs, otherwise downloaded to a buffer.
    """

    model_config = ConfigDict(extra="forbid")

    source_type: SourceType = Field(description="How the attachment bytes are referenced.")
    data: str = Field(
        min_length=1, description="File path, raw base64 string, or URL."
    )
    mime_type: str | None = Field(
        default=None, description="Explicit MIME type; auto-detected if omitted."
    )
    filename: str | None = Field(
        default=None, description="Display/upload filename."
    )
