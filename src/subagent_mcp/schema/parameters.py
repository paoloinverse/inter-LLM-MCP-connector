"""Unified generation parameters shared across all providers (spec 3.1, 4.2)."""

from pydantic import BaseModel, ConfigDict, Field

from .enums import ReasoningEffort, ResponseFormat


class QueryParameters(BaseModel):
    """Provider-agnostic generation parameters.

    Every field is optional: unset means "use the profile default" (SP-01) or
    "provider default" (SP-02). Adapters sanitize these against
    ``CapabilityFlags`` and record non-fatal adjustments as warnings in
    ``NormalizedResponse.warnings`` (spec section 4.2).
    """

    model_config = ConfigDict(extra="forbid")

    temperature: float | None = Field(
        default=None, ge=0.0, le=2.0, description="Sampling temperature."
    )
    top_p: float | None = Field(
        default=None, gt=0.0, le=1.0, description="Nucleus sampling cumulative mass."
    )
    top_k: int | None = Field(
        default=None, ge=0, description="Top-k sampling limit (0 disables, provider-dependent)."
    )
    max_tokens: int | None = Field(
        default=None, gt=0, description="Upper bound on generated tokens."
    )
    frequency_penalty: float | None = Field(
        default=None, ge=-2.0, le=2.0, description="Frequency penalty, range [-2, 2]."
    )
    presence_penalty: float | None = Field(
        default=None, ge=-2.0, le=2.0, description="Presence penalty, range [-2, 2]."
    )
    stop: str | list[str] | None = Field(
        default=None, description="Stop sequence(s) that end generation."
    )
    reasoning_effort: ReasoningEffort | None = Field(
        default=None, description="Reasoning effort level (low/medium/high)."
    )
    thinking_budget: int | None = Field(
        default=None, gt=0, description="Token budget for thinking/reasoning traces."
    )
    seed: int | None = Field(default=None, description="Deterministic sampling seed.")
    response_format: ResponseFormat | None = Field(
        default=None, description="Requested response shape."
    )
