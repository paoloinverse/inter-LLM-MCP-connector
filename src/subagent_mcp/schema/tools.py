"""MCP tool input/output models (spec section 3.1).

These are the kernel schemas behind the ``query_subagent``, ``list_profiles``
and ``list_models`` tools registered by SP-04.
"""

from pydantic import BaseModel, ConfigDict, Field

from .attachments import Attachment
from .capabilities import CapabilityFlags, ModelInfo
from .enums import Provider
from .parameters import QueryParameters
from .responses import ContentBlock, SavedFile, Usage


class QueryMetadata(BaseModel):
    """The metadata object returned alongside query content (spec 3.1)."""

    model_config = ConfigDict(protected_namespaces=())

    request_id: str | None = Field(
        default=None, description="Id tying this response to registry/resource URIs."
    )
    model_used: str | None = Field(default=None, description="Model that served the query.")
    profile: str | None = Field(
        default=None, description="Profile id that served the query."
    )
    usage: Usage = Field(default_factory=Usage)
    latency_ms: float | None = Field(default=None, ge=0)
    warnings: list[str] = Field(default_factory=list)
    saved_files: list[SavedFile] = Field(default_factory=list)


class QuerySubagentRequest(BaseModel):
    """Input of the ``query_subagent`` tool (spec 3.1)."""

    model_config = ConfigDict(extra="forbid")

    prompt: str = Field(min_length=1, description="The task or user prompt.")
    system_prompt: str | None = Field(
        default=None, description="Overrides the profile default system prompt."
    )
    profile: str | None = Field(
        default=None, description="Target saved profile; defaults to the active profile."
    )
    attachments: list[Attachment] = Field(default_factory=list)
    include_thinking: bool | None = Field(
        default=None, description="Per-call override of the profile thinking default."
    )
    parameters: QueryParameters | None = Field(
        default=None, description="Per-call generation parameter overrides."
    )


class QuerySubagentResponse(BaseModel):
    """Output of ``query_subagent``: content blocks plus metadata."""

    content: list[ContentBlock] = Field(default_factory=list)
    metadata: QueryMetadata = Field(default_factory=QueryMetadata)


class ListModelsResponse(BaseModel):
    """Output of the ``list_models`` tool (spec 3.1)."""

    provider: Provider | None = Field(
        default=None, description="Provider that was queried, when known."
    )
    models: list[ModelInfo] = Field(default_factory=list)


class ProfileSummary(BaseModel):
    """Routing-relevant summary of a saved profile (spec 3.1 ``list_profiles``)."""

    model_config = ConfigDict(protected_namespaces=())

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    provider: Provider
    model: str = Field(description="Configured model id of the profile.")
    active: bool = Field(default=False, description="True for the currently active profile.")
    capabilities: CapabilityFlags | None = Field(
        default=None, description="Supported multimodal capabilities for task routing."
    )


class ListProfilesResponse(BaseModel):
    """Output of the ``list_profiles`` tool (spec 3.1)."""

    active: str | None = Field(
        default=None, description="Id of the active profile, if any."
    )
    profiles: list[ProfileSummary] = Field(default_factory=list)
