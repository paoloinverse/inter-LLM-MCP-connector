"""Provider metadata for the control plane's forms (SP-07 Tabs 2 and 3).

The GUI must explain provider-specific parameter constraints without calling a
provider (plans/SP-07 out of scope). The source of truth is the adapter
layer's :class:`CapabilityFlags` preset (SP-02), read from the adapter class -
no client is constructed, no key is needed, no network is touched.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..schema import CapabilityFlags

PROVIDER_LABELS = {
    "openai": "OpenAI",
    "openai_compat": "OpenAI-compatible",
    "deepseek": "DeepSeek",
    "anthropic": "Anthropic",
    "gemini": "Google Gemini",
}

#: Sensible starting points for new profiles (spec section 7.1 examples).
DEFAULT_BASE_URLS = {
    "openai": "https://api.openai.com/v1",
    "openai_compat": "https://api.example.com/v1",
    "deepseek": "https://api.deepseek.com",
    "anthropic": "https://api.anthropic.com",
    "gemini": "https://generativelanguage.googleapis.com",
}

#: Fallback when the adapter layer cannot be imported (e.g. trimmed install).
_ALL_CAPABILITIES = CapabilityFlags(
    vision=True,
    audio=True,
    video=True,
    pdf=True,
    text_files=True,
    url_inputs=True,
    files_api=True,
    thinking_control=True,
    thinking_budget=True,
    reasoning_effort=True,
    penalties=True,
    top_k=True,
    seed=True,
    stop_sequences=True,
    structured_output=True,
)

#: Short per-parameter descriptions; the tooltip appends the capability note.
PARAMETER_LABELS = {
    "temperature": "Temperature",
    "top_p": "Top-p",
    "top_k": "Top-k",
    "max_tokens": "Max output tokens",
    "frequency_penalty": "Frequency penalty",
    "presence_penalty": "Presence penalty",
    "stop": "Stop sequences",
    "reasoning_effort": "Reasoning effort",
    "thinking_budget": "Thinking budget",
    "seed": "Seed",
    "response_format": "Response format",
}

_PARAMETER_FLAGS = {
    "top_k": "top_k",
    "frequency_penalty": "penalties",
    "presence_penalty": "penalties",
    "stop": "stop_sequences",
    "reasoning_effort": "reasoning_effort",
    "thinking_budget": "thinking_budget",
    "seed": "seed",
    "response_format": "structured_output",
}

_PARAMETER_TEXT = {
    "temperature": "Sampling temperature (0 = deterministic, higher = more varied).",
    "top_p": "Nucleus sampling: keep the smallest token set with cumulative probability p.",
    "top_k": "Sample only from the k most likely tokens.",
    "max_tokens": "Upper bound on tokens the model may generate for one answer.",
    "frequency_penalty": "Penalizes tokens by how often they already appeared.",
    "presence_penalty": "Penalizes tokens that already appeared at least once.",
    "stop": "Stop generating when one of these sequences appears.",
    "reasoning_effort": "How much reasoning effort the model should spend (low/medium/high).",
    "thinking_budget": "Token budget for extended thinking (reasoning models).",
    "seed": "Best-effort deterministic sampling seed.",
    "response_format": "text, json_object or a JSON schema the answer must follow.",
}


@dataclass(frozen=True)
class ParameterHint:
    """One control's label/tooltip, provider-aware."""

    name: str
    label: str
    tooltip: str
    supported: bool


def capabilities_for(provider: str) -> CapabilityFlags:
    """Adapter-declared capabilities for *provider* (never raises)."""
    try:
        from ..providers.registry import adapter_class_for

        return adapter_class_for(provider).default_capabilities
    except Exception:  # noqa: BLE001 - GUI metadata must not fail hard
        return _ALL_CAPABILITIES


def parameter_hints(provider: str) -> dict[str, ParameterHint]:
    """Tooltips for the Tab 3 sampling/reasoning controls."""
    caps = capabilities_for(provider)
    label = PROVIDER_LABELS.get(provider, provider)
    hints: dict[str, ParameterHint] = {}
    for name, text in _PARAMETER_TEXT.items():
        flag = _PARAMETER_FLAGS.get(name)
        supported = True if flag is None else bool(getattr(caps, flag, True))
        tooltip = text
        if flag is not None and not supported:
            tooltip += f"\n\n{label} does not support this parameter; it is dropped with a warning."
        elif flag is not None:
            tooltip += f"\n\nSupported by {label}."
        hints[name] = ParameterHint(
            name=name,
            label=PARAMETER_LABELS.get(name, name),
            tooltip=tooltip,
            supported=supported,
        )
    return hints


def capability_summary(provider: str) -> str:
    """One-line capability summary for the profile form."""
    caps = capabilities_for(provider)
    parts = [
        name
        for name, flag in (
            ("images", caps.vision),
            ("audio", caps.audio),
            ("video", caps.video),
            ("PDF", caps.pdf),
            ("text files", caps.text_files),
            ("URLs", caps.url_inputs),
            ("thinking", caps.thinking_control),
        )
        if flag
    ]
    return "Accepts: " + (", ".join(parts) if parts else "text only")


__all__ = [
    "DEFAULT_BASE_URLS",
    "PARAMETER_LABELS",
    "PROVIDER_LABELS",
    "ParameterHint",
    "capabilities_for",
    "capability_summary",
    "parameter_hints",
]
