"""Capability flags and model metadata (spec 4.1, 4.2).

``CapabilityFlags`` drive the SP-02 sanitization engine (map -> strip -> warn)
and the SP-03 MIME routing decisions. Defaults are conservative.
"""

from pydantic import BaseModel, Field


class CapabilityFlags(BaseModel):
    """What a provider/model actually supports."""

    vision: bool = Field(default=False, description="Accepts image inputs.")
    audio: bool = Field(default=False, description="Accepts audio inputs.")
    video: bool = Field(default=False, description="Accepts video inputs.")
    pdf: bool = Field(default=False, description="Accepts PDF document inputs.")
    text_files: bool = Field(
        default=True, description="Accepts plain text/code/JSON files as text blocks."
    )
    url_inputs: bool = Field(
        default=False, description="Accepts remote URLs directly (else bytes are inlined/uploaded)."
    )
    files_api: bool = Field(
        default=False, description="Provider file-upload API (e.g. Gemini Files API)."
    )
    thinking_control: bool = Field(
        default=False, description="Thinking/reasoning can be enabled or disabled."
    )
    thinking_budget: bool = Field(
        default=False, description="Accepts an explicit thinking token budget."
    )
    reasoning_effort: bool = Field(
        default=False, description="Accepts a reasoning effort level (low/medium/high)."
    )
    penalties: bool = Field(
        default=False, description="Accepts frequency/presence penalties."
    )
    top_k: bool = Field(default=False, description="Accepts top_k sampling.")
    seed: bool = Field(default=False, description="Honors a deterministic seed.")
    stop_sequences: bool = Field(
        default=True, description="Accepts stop sequences."
    )
    structured_output: bool = Field(
        default=False, description="Supports json_object/json_schema response formats."
    )


class ModelInfo(BaseModel):
    """One model returned by a provider listing endpoint (spec 3.1 ``list_models``)."""

    id: str = Field(min_length=1, description="Provider model identifier.")
    display_name: str | None = Field(default=None, description="Human-friendly name.")
    context_length: int | None = Field(
        default=None, gt=0, description="Context window size in tokens, when known."
    )
    capabilities: CapabilityFlags | None = Field(
        default=None, description="Model-specific capability overrides, when known."
    )
