"""Acceptance: the profile JSON example of spec section 7.1 validates cleanly."""

from subagent_mcp.schema import ProfileConfig, Provider, ReasoningEffort, ResponseFormat

SPEC_7_1_EXAMPLE = """{
  "id": "deepseek-r1-prod",
  "name": "DeepSeek Reasoner",
  "provider": "deepseek",
  "connection": {
    "base_url": "https://api.deepseek.com",
    "model": "deepseek-reasoner",
    "timeout_sec": 300,
    "max_concurrency": 5
  },
  "response_policy": {
    "include_thinking_default": false,
    "allow_client_override": true
  },
  "defaults": {
    "system_prompt": "",
    "temperature": 0.6,
    "top_p": 0.95,
    "max_tokens": 8192,
    "reasoning_effort": "medium",
    "thinking_budget": 4096,
    "frequency_penalty": 0.0,
    "presence_penalty": 0.0
  }
}"""


def test_spec_example_validates():
    profile = ProfileConfig.model_validate_json(SPEC_7_1_EXAMPLE)
    assert profile.id == "deepseek-r1-prod"
    assert profile.name == "DeepSeek Reasoner"
    assert profile.provider is Provider.DEEPSEEK
    assert profile.connection.base_url == "https://api.deepseek.com"
    assert profile.connection.model == "deepseek-reasoner"
    assert profile.connection.timeout_sec == 300
    assert profile.connection.max_concurrency == 5
    assert profile.response_policy.include_thinking_default is False
    assert profile.response_policy.allow_client_override is True
    assert profile.defaults.system_prompt == ""
    assert profile.defaults.temperature == 0.6
    assert profile.defaults.top_p == 0.95
    assert profile.defaults.max_tokens == 8192
    assert profile.defaults.reasoning_effort is ReasoningEffort.MEDIUM
    assert profile.defaults.thinking_budget == 4096
    assert profile.defaults.frequency_penalty == 0.0
    assert profile.defaults.presence_penalty == 0.0


def test_spec_example_schema_version_defaults_to_one():
    profile = ProfileConfig.model_validate_json(SPEC_7_1_EXAMPLE)
    assert profile.schema_version == 1
    assert profile.keyring_ref is None


def test_spec_example_round_trip():
    profile = ProfileConfig.model_validate_json(SPEC_7_1_EXAMPLE)
    again = ProfileConfig.model_validate_json(profile.model_dump_json())
    assert again == profile
    assert again.model_dump_json() == profile.model_dump_json()


def test_minimal_profile_gets_safe_defaults():
    profile = ProfileConfig.model_validate(
        {
            "id": "openai-main",
            "name": "OpenAI Main",
            "provider": "openai",
            "connection": {
                "base_url": "https://api.openai.com/v1",
                "model": "gpt-5",
            },
        }
    )
    assert profile.provider is Provider.OPENAI
    assert profile.schema_version == 1
    assert profile.response_policy.include_thinking_default is False
    assert profile.response_policy.allow_client_override is True
    assert profile.defaults.temperature is None
    assert profile.defaults.response_format is None
    assert profile.connection.timeout_sec == 300.0
    assert profile.connection.max_concurrency == 5


def test_query_parameters_accept_spec_fields():
    profile = ProfileConfig.model_validate(
        {
            "id": "p",
            "name": "P",
            "provider": "gemini",
            "connection": {"base_url": "https://generativelanguage.googleapis.com", "model": "m"},
            "defaults": {
                "top_k": 40,
                "seed": 42,
                "stop": ["END"],
                "response_format": "json_schema",
            },
        }
    )
    d = profile.defaults
    assert d.top_k == 40
    assert d.seed == 42
    assert d.stop == ["END"]
    assert d.response_format is ResponseFormat.JSON_SCHEMA
