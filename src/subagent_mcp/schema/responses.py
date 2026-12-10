"""Normalized request/response contract between orchestrator and provider adapters.

``NormalizedRequest``/``NormalizedResponse`` are what SP-02's
``BaseProviderAdapter.complete()`` consumes and returns; ``ContentBlock`` is a
discriminated union (``type``) so mixed text/thinking/media payloads survive
JSON round-trips.
"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from .attachments import Attachment
from .parameters import QueryParameters


class TextBlock(BaseModel):
    """Final-answer text content."""

    type: Literal["text"] = "text"
    text: str


class ThinkingBlock(BaseModel):
    """Reasoning/thinking trace content (extraction rules: spec 4.1)."""

    type: Literal["thinking"] = "thinking"
    text: str


class MediaBlock(BaseModel):
    """Binary media (image/audio/video/PDF) carried inline (base64) or by URL."""

    type: Literal["media"] = "media"
    mime_type: str = Field(min_length=1, description="MIME type, e.g. image/png.")
    data: str | None = Field(default=None, description="Inline base64 payload.")
    url: str | None = Field(
        default=None, description="Remote URL; requires the provider url_inputs capability."
    )
    filename: str | None = Field(default=None, description="Display/upload filename.")


ContentBlock = Annotated[
    TextBlock | ThinkingBlock | MediaBlock,
    Field(discriminator="type"),
]
"""Discriminated union of response content blocks (selected by ``type``)."""


class Usage(BaseModel):
    """Token accounting (spec 3.1 metadata object)."""

    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    thinking_tokens: int = Field(default=0, ge=0)


class SavedFile(BaseModel):
    """An output artifact saved by the pipeline (spec 3.2, 5.3)."""

    path: str = Field(min_length=1, description="Local filesystem path of the saved artifact.")
    uri: str = Field(
        min_length=1,
        description="MCP resource URI: subagent://outputs/{request_id}/{filename}.",
    )
    filename: str = Field(min_length=1, description="File name as saved.")
    mime_type: str | None = Field(default=None, description="Detected MIME type.")
    size_bytes: int | None = Field(default=None, ge=0, description="File size in bytes.")


class NormalizedRequest(BaseModel):
    """Adapter input built by the orchestrator (SP-02, SP-04).

    Holds the resolved profile id, the target model, the prompt, any
    attachments and the merged/sanitized generation parameters.
    """

    model_config = ConfigDict(protected_namespaces=())

    request_id: str = Field(min_length=1, description="Unique per-query identifier.")
    model: str = Field(min_length=1, description="Model identifier to call upstream.")
    prompt: str = Field(description="User/task prompt text.")
    system_prompt: str | None = Field(default=None, description="Effective system prompt.")
    attachments: list[Attachment] = Field(default_factory=list)
    parameters: QueryParameters = Field(default_factory=QueryParameters)
    include_thinking: bool = Field(
        default=False, description="Whether thinking traces are requested."
    )
    profile_id: str | None = Field(default=None, description="Serving profile id, when known.")


class NormalizedResponse(BaseModel):
    """Adapter output; feeds the tool response content and metadata."""

    model_config = ConfigDict(protected_namespaces=())

    request_id: str | None = Field(default=None)
    content: list[ContentBlock] = Field(default_factory=list)
    usage: Usage = Field(default_factory=Usage)
    latency_ms: float | None = Field(default=None, ge=0, description="End-to-end adapter latency.")
    warnings: list[str] = Field(
        default_factory=list, description="Non-fatal parameter adjustments (spec 4.2)."
    )
    model_used: str | None = Field(
        default=None, description="Model that actually served the request."
    )
    finish_reason: str | None = Field(default=None, description="Provider finish reason, raw.")
    saved_files: list[SavedFile] = Field(default_factory=list)
