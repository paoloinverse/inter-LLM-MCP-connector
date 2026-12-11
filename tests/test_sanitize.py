"""SP-02 acceptance: golden sanitization matrix (every plan 4.1 rule row).

Each case pins the EXACT kept-parameter dict and the EXACT deterministic
warning list (order included), so any drift in the engine fails loudly.
"""

import pytest

# Presets imported from the adapter layer to test the engine against reality.
from subagent_mcp.providers.base import (
    ANTHROPIC_CAPABILITIES,
    DEEPSEEK_CAPABILITIES,
    GEMINI_CAPABILITIES,
    OPENAI_CAPABILITIES,
)
from subagent_mcp.providers.sanitize import (
    is_deepseek_reasoner,
    is_openai_reasoning_model,
    sanitize_parameters,
)
from subagent_mcp.schema import (
    CapabilityFlags,
    Provider,
    QueryParameters,
    ResponseFormat,
)

FLAGS = {
    Provider.OPENAI: OPENAI_CAPABILITIES,
    Provider.OPENAI_COMPAT: OPENAI_CAPABILITIES,
    Provider.DEEPSEEK: DEEPSEEK_CAPABILITIES,
    Provider.ANTHROPIC: ANTHROPIC_CAPABILITIES,
    Provider.GEMINI: GEMINI_CAPABILITIES,
}

JSON_SCHEMA = "json_schema response_format downgraded to json_object " \
                "(no schema payload in kernel v1)"


@pytest.mark.parametrize(
    ("provider", "model", "params", "kept", "warnings"),
    [
        # -- OpenAI: non-reasoning model keeps sampling, maps nothing away ----
        (
            Provider.OPENAI,
            "gpt-4o",
            {"temperature": 0.7, "top_p": 0.9, "max_tokens": 512, "stop": "END",
             "frequency_penalty": 0.5, "presence_penalty": -0.5, "seed": 42,
             "top_k": 10},
            {"temperature": 0.7, "top_p": 0.9, "max_tokens": 512, "stop": "END",
             "frequency_penalty": 0.5, "presence_penalty": -0.5, "seed": 42},
            ["top_k dropped for openai"],
        ),
        # -- OpenAI reasoning family: temperature/top_p dropped (spec 4.1) ----
        (
            Provider.OPENAI,
            "gpt-5",
            {"temperature": 0.7, "top_p": 0.9, "max_tokens": 512,
             "reasoning_effort": "high"},
            {"max_tokens": 512, "reasoning_effort": "high"},
            ["temperature dropped for openai reasoning models",
             "top_p dropped for openai reasoning models"],
        ),
        (
            Provider.OPENAI,
            "o4-mini",
            {"temperature": 0.2},
            {},
            ["temperature dropped for openai reasoning models"],
        ),
        # -- openai_compat behaves like openai (provider label in warnings) ---
        # (a plain local model name is not reasoning-family, so temperature
        # stays; thinking_budget is dropped with the compat provider label)
        (
            Provider.OPENAI_COMPAT,
            "local-reasoner-model",
            {"temperature": 0.5, "thinking_budget": 1024},
            {"temperature": 0.5},
            ["thinking_budget dropped for openai_compat"],
        ),
        # -- DeepSeek R1 rules (plan item 4 + the plan's example warning) -----
        (
            Provider.DEEPSEEK,
            "deepseek-reasoner",
            {"temperature": 0.6, "top_p": 0.95, "frequency_penalty": 0.1,
             "presence_penalty": 0.2, "max_tokens": 8192, "stop": ["END"],
             "seed": 7, "reasoning_effort": "medium", "thinking_budget": 4096},
            {"max_tokens": 8192, "stop": ["END"], "seed": 7},
            ["temperature dropped for deepseek-reasoner",
             "top_p dropped for deepseek-reasoner",
             "frequency_penalty dropped for deepseek",
             "presence_penalty dropped for deepseek",
             "reasoning_effort dropped for deepseek",
             "thinking_budget dropped for deepseek"],
        ),
        (
            Provider.DEEPSEEK,
            "deepseek-chat",
            {"temperature": 0.6, "response_format": "json_object"},
            {"temperature": 0.6},
            ["response_format dropped for deepseek"],
        ),
        # -- Anthropic: SDK 2.x messages API has no sampling params at all ----
        (
            Provider.ANTHROPIC,
            "claude-sonnet-5-5",
            {"temperature": 1.0, "top_p": 0.9, "top_k": 20, "seed": 3,
             "frequency_penalty": 0.4, "presence_penalty": 0.4,
             "max_tokens": 2048, "stop": ["END"],
             "reasoning_effort": "medium", "thinking_budget": 4096,
             "response_format": "json_object"},
            {"max_tokens": 2048, "stop": ["END"],
             "reasoning_effort": "medium", "thinking_budget": 4096},
            ["temperature dropped for anthropic",
             "top_p dropped for anthropic",
             "top_k dropped for anthropic",
             "frequency_penalty dropped for anthropic",
             "presence_penalty dropped for anthropic",
             "seed dropped for anthropic",
             "response_format dropped for anthropic"],
        ),
        # -- Gemini keeps everything; json_schema downgrades honestly ---------
        (
            Provider.GEMINI,
            "gemini-2.5-pro",
            {"temperature": 0.8, "top_p": 0.95, "top_k": 40, "seed": 11,
             "frequency_penalty": 0.1, "presence_penalty": 0.1,
             "max_tokens": 1024, "stop": ["A", "B"],
             "reasoning_effort": "low", "thinking_budget": 512,
             "response_format": "json_object"},
            {"temperature": 0.8, "top_p": 0.95, "top_k": 40, "seed": 11,
             "frequency_penalty": 0.1, "presence_penalty": 0.1,
             "max_tokens": 1024, "stop": ["A", "B"],
             "reasoning_effort": "low", "thinking_budget": 512,
             "response_format": "json_object"},
            [],
        ),
        (
            Provider.GEMINI,
            "gemini-2.5-flash",
            {"response_format": "json_schema"},
            {"response_format": "json_object"},
            [JSON_SCHEMA],
        ),
        # -- OpenAI json_schema downgrade ------------------------------------
        (
            Provider.OPENAI,
            "gpt-4o",
            {"response_format": "json_schema"},
            {"response_format": "json_object"},
            [JSON_SCHEMA],
        ),
        # -- ResponseFormat.TEXT is a no-op, never warned ---------------------
        (
            Provider.DEEPSEEK,
            "deepseek-chat",
            {"response_format": "text"},
            {},
            [],
        ),
        # -- Empty parameters sanitize to nothing, no warnings ----------------
        (Provider.ANTHROPIC, "claude-haiku-5-5", {}, {}, []),
    ],
)
def test_golden_matrix(provider, model, params, kept, warnings):
    sanitized = sanitize_parameters(
        provider=provider,
        flags=FLAGS[provider],
        model=model,
        params=QueryParameters.model_validate(params),
    )
    # Compare only keys that survived; enum values compare as their wire values.
    got = {k: _wire(v) for k, v in sanitized.params.items()}
    assert got == kept
    assert list(sanitized.warnings) == warnings


def _wire(value):
    """Normalize enums to their wire values for comparison."""
    if isinstance(value, ResponseFormat):
        return value.value
    if isinstance(value, list):
        return [_wire(v) for v in value]
    return value


class TestModelFamilyDetection:
    @pytest.mark.parametrize(
        ("model", "expected"),
        [
            ("gpt-4o", False),
            ("gpt-4.1", False),
            ("gpt-4o-mini", False),
            ("gpt-5", True),
            ("gpt-5.1-mini", True),
            ("gpt-6", True),
            ("o1", True),
            ("o3", True),
            ("o4-mini", True),
            ("chatgpt-4o", False),  # anchored: not an o-series id
        ],
    )
    def test_openai_reasoning_family(self, model, expected):
        assert is_openai_reasoning_model(model) is expected

    @pytest.mark.parametrize(
        ("model", "expected"),
        [
            ("deepseek-reasoner", True),
            ("deepseek-chat", False),
            ("deepseek-v3", False),
        ],
    )
    def test_deepseek_reasoner(self, model, expected):
        assert is_deepseek_reasoner(model) is expected


def test_custom_capability_flags_override_preset():
    """The engine is flags-driven: a permissive openai preset keeps top_k."""
    permissive = CapabilityFlags(top_k=True, penalties=False)
    sanitized = sanitize_parameters(
        provider=Provider.OPENAI,
        flags=permissive,
        model="some-model",
        params=QueryParameters.model_validate({"top_k": 5, "frequency_penalty": 0.2}),
    )
    assert sanitized.params == {"top_k": 5}
    assert list(sanitized.warnings) == ["frequency_penalty dropped for openai"]
