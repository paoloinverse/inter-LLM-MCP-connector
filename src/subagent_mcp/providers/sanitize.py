"""Capability-driven parameter sanitization engine (SP-02, spec section 4.2).

Pipeline: **map -> strip -> warn**. Unified ``QueryParameters`` are filtered
against a provider's ``CapabilityFlags`` and model-specific rules before the
adapter maps them to provider-specific keys. Every non-fatal adjustment is
recorded as a deterministic warning string, e.g. the plan example
``"temperature dropped for deepseek-reasoner"``; the general shape is
``"<param> dropped for <provider|model-family>"``.

Key renames (``max_tokens`` -> ``max_completion_tokens`` / ``max_output_tokens``)
are *not* warnings: they are lossless key mapping done by each adapter. Only
semantic adjustments (drops, downgrades, defaults) produce warnings, which the
adapters surface in ``NormalizedResponse.warnings`` for the GUI inspector.

Provider rules encoded here (spec section 4.1 "Sampling Rules" row):

* Anthropic (SDK 2.x messages API): no ``temperature``/``top_p``/``top_k``/
  ``seed``/penalties exist at all -> always stripped. The plan's "set
  temperature=1 when thinking is enabled" is N/A on this SDK surface.
* DeepSeek reasoner models (``deepseek-reasoner``): ``temperature``/``top_p``
  dropped (R1 ignores them); penalties dropped via ``flags.penalties=False``.
* OpenAI reasoning-family models (o-series, gpt-5+): ``temperature``/``top_p``
  dropped ("Drop temperature/top_p on reasoning models", spec 4.1).
* ``top_k``/``seed``/``reasoning_effort``/``thinking_budget``/``response_format``
  follow ``CapabilityFlags`` only.
* ``response_format=json_schema`` cannot be honored without a schema payload
  (kernel v1 carries none): downgraded to ``json_object`` where the provider
  supports it, with a warning.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from ..schema import CapabilityFlags, Provider, QueryParameters, ResponseFormat

#: Models whose family ignores sampling temperature (DeepSeek R1 rules).
_DEEPSEEK_REASONER_RE = re.compile(r"reasoner", re.IGNORECASE)

#: OpenAI reasoning families: o-series (o1, o3, o4, ...) and gpt-5 and newer.
#: ``gpt-4o``/``gpt-4.1`` are NOT reasoning models; ``o4-mini`` is.
_OPENAI_REASONING_RE = re.compile(r"^(?:o\d|gpt-(\d+))")


def is_deepseek_reasoner(model: str) -> bool:
    """True for DeepSeek reasoner models (R1 family)."""
    return bool(_DEEPSEEK_REASONER_RE.search(model))


def is_openai_reasoning_model(model: str) -> bool:
    """True for OpenAI reasoning-family models (o-series, gpt-5+)."""
    match = _OPENAI_REASONING_RE.match(model)
    if not match:
        return False
    if match.group(1) is not None:  # gpt-<major>...
        return int(match.group(1)) >= 5
    return True  # o-series


def _temperature_drop_target(provider: Provider, model: str) -> str | None:
    """Why ``temperature``/``top_p`` must be dropped, or None to keep them.

    Returns the deterministic suffix used in warning strings.
    """
    if provider is Provider.ANTHROPIC:
        # SDK 2.x messages API has no sampling parameters at all.
        return "anthropic"
    if provider is Provider.DEEPSEEK and is_deepseek_reasoner(model):
        return "deepseek-reasoner"
    if provider in (Provider.OPENAI, Provider.OPENAI_COMPAT) and is_openai_reasoning_model(
        model
    ):
        return "openai reasoning models"
    return None


@dataclass(frozen=True)
class SanitizedParameters:
    """Result of sanitization: kept kernel-named params + deterministic warnings."""

    params: dict[str, Any] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()


def sanitize_parameters(
    *,
    provider: Provider,
    flags: CapabilityFlags,
    model: str,
    params: QueryParameters,
) -> SanitizedParameters:
    """Strip unsupported/conflicting parameters and record deterministic warnings.

    Kept values stay under their *kernel* names (``max_tokens``, ``stop``, ...);
    adapters own the provider-specific key mapping. ``include_thinking`` is not
    an argument here: it is a request-level flag adapters use when building
    provider thinking configs, not a sampling parameter.
    """
    kept: dict[str, Any] = {}
    warnings: list[str] = []

    drop_target = _temperature_drop_target(provider, model)

    if params.temperature is not None:
        if drop_target is not None:
            warnings.append(f"temperature dropped for {drop_target}")
        else:
            kept["temperature"] = params.temperature

    if params.top_p is not None:
        if drop_target is not None:
            warnings.append(f"top_p dropped for {drop_target}")
        else:
            kept["top_p"] = params.top_p

    if params.top_k is not None:
        if flags.top_k:
            kept["top_k"] = params.top_k
        else:
            warnings.append(f"top_k dropped for {provider}")

    if params.frequency_penalty is not None and not flags.penalties:
        warnings.append(f"frequency_penalty dropped for {provider}")
    elif params.frequency_penalty is not None:
        kept["frequency_penalty"] = params.frequency_penalty

    if params.presence_penalty is not None and not flags.penalties:
        warnings.append(f"presence_penalty dropped for {provider}")
    elif params.presence_penalty is not None:
        kept["presence_penalty"] = params.presence_penalty

    if params.seed is not None and not flags.seed:
        warnings.append(f"seed dropped for {provider}")
    elif params.seed is not None:
        kept["seed"] = params.seed

    # max_tokens and stop are universally representable; adapters map keys
    # (max_completion_tokens / max_output_tokens / stop_sequences) themselves.
    if params.max_tokens is not None:
        kept["max_tokens"] = params.max_tokens
    if params.stop is not None:
        kept["stop"] = params.stop

    if params.reasoning_effort is not None:
        if flags.reasoning_effort:
            kept["reasoning_effort"] = params.reasoning_effort
        else:
            warnings.append(f"reasoning_effort dropped for {provider}")

    if params.thinking_budget is not None:
        if flags.thinking_budget:
            kept["thinking_budget"] = params.thinking_budget
        else:
            warnings.append(f"thinking_budget dropped for {provider}")

    if params.response_format is not None and params.response_format is not ResponseFormat.TEXT:
        if flags.structured_output:
            if params.response_format is ResponseFormat.JSON_SCHEMA:
                # Kernel v1 carries no JSON schema payload: honest downgrade.
                warnings.append(
                    "json_schema response_format downgraded to json_object "
                    "(no schema payload in kernel v1)"
                )
                kept["response_format"] = ResponseFormat.JSON_OBJECT
            else:
                kept["response_format"] = params.response_format
        else:
            warnings.append(f"response_format dropped for {provider}")

    return SanitizedParameters(params=kept, warnings=tuple(warnings))
