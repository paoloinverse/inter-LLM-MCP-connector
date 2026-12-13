"""Kernel contract behavior: wire values, discriminated unions, docstrings."""

import inspect
import json

import subagent_mcp.schema as kernel
from subagent_mcp.schema import (
    Attachment,
    CapabilityFlags,
    ListModelsResponse,
    ListProfilesResponse,
    MediaBlock,
    ModelInfo,
    NormalizedRequest,
    NormalizedResponse,
    ProfileConfig,
    ProfileSummary,
    Provider,
    QueryMetadata,
    QueryParameters,
    QuerySubagentRequest,
    QuerySubagentResponse,
    ReasoningEffort,
    ResponseFormat,
    SavedFile,
    SourceType,
    TextBlock,
    ThinkingBlock,
    TransportKind,
    Usage,
)


def test_enum_wire_values_match_plan():
    assert [p.value for p in Provider] == [
        "openai", "openai_compat", "deepseek", "anthropic", "gemini",
    ]
    assert [s.value for s in SourceType] == ["path", "base64", "url"]
    assert [r.value for r in ReasoningEffort] == ["low", "medium", "high"]
    assert [f.value for f in ResponseFormat] == ["text", "json_object", "json_schema"]
    assert [t.value for t in TransportKind] == ["http", "stdio"]


def test_provider_serializes_as_lowercase_string():
    profile = ProfileConfig.model_validate(
        {
            "id": "g",
            "name": "G",
            "provider": "gemini",
            "connection": {"base_url": "https://x", "model": "m"},
        }
    )
    dumped = json.loads(profile.model_dump_json())
    assert dumped["provider"] == "gemini"


def test_mixed_content_blocks_round_trip():
    response = NormalizedResponse(
        request_id="req-1",
        content=[
            TextBlock(text="final answer"),
            ThinkingBlock(text="hmm, let me think"),
            MediaBlock(mime_type="image/png", data="iVBORw0", filename="plot.png"),
        ],
        usage=Usage(input_tokens=10, output_tokens=5, thinking_tokens=3),
        latency_ms=123.4,
        warnings=["temperature dropped for deepseek-reasoner"],
        model_used="deepseek-reasoner",
        finish_reason="stop",
        saved_files=[
            SavedFile(
                path="/tmp/outputs/req-1/plot.png",
                uri="subagent://outputs/req-1/plot.png",
                filename="plot.png",
                mime_type="image/png",
                size_bytes=1024,
            )
        ],
    )
    restored = NormalizedResponse.model_validate_json(response.model_dump_json())
    assert restored == response
    assert [block.type for block in restored.content] == ["text", "thinking", "media"]
    assert isinstance(restored.content[2], MediaBlock)


def test_normalized_request_defaults():
    request = NormalizedRequest(request_id="r1", model="m1", prompt="do the thing")
    assert request.include_thinking is False
    assert request.attachments == []
    assert request.parameters.temperature is None
    assert request.system_prompt is None and request.profile_id is None


def test_tool_io_round_trip():
    query = QuerySubagentRequest(
        prompt="analyze this",
        system_prompt="be brief",
        profile="deepseek-r1-prod",
        attachments=[Attachment(source_type="path", data="/tmp/spec.pdf")],
        include_thinking=True,
        parameters=QueryParameters(temperature=0.7, reasoning_effort="high", seed=42),
    )
    assert QuerySubagentRequest.model_validate_json(query.model_dump_json()) == query

    response = QuerySubagentResponse(
        content=[TextBlock(text="done")],
        metadata=QueryMetadata(
            request_id="r2",
            model_used="deepseek-reasoner",
            profile="deepseek-r1-prod",
            usage=Usage(input_tokens=1, output_tokens=2, thinking_tokens=7),
            latency_ms=5.0,
            warnings=[],
            saved_files=[],
        ),
    )
    assert QuerySubagentResponse.model_validate_json(response.model_dump_json()) == response


def test_listing_responses_round_trip():
    models = ListModelsResponse(
        provider=Provider.OPENAI,
        models=[ModelInfo(id="gpt-5", display_name="GPT-5", context_length=400000)],
    )
    profiles = ListProfilesResponse(
        active="p1",
        profiles=[
            ProfileSummary(
                id="p1",
                name="P1",
                provider=Provider.DEEPSEEK,
                model="deepseek-reasoner",
                active=True,
                capabilities=CapabilityFlags(penalties=False, thinking_control=True),
            )
        ],
    )
    assert ListModelsResponse.model_validate_json(models.model_dump_json()) == models
    assert ListProfilesResponse.model_validate_json(profiles.model_dump_json()) == profiles


def test_capability_flags_defaults_are_conservative():
    flags = CapabilityFlags()
    assert flags.vision is False and flags.audio is False and flags.video is False
    assert flags.pdf is False and flags.files_api is False
    assert flags.thinking_control is False and flags.reasoning_effort is False
    assert flags.penalties is False and flags.top_k is False
    assert flags.url_inputs is False and flags.structured_output is False
    assert flags.text_files is True and flags.stop_sequences is True


def test_all_kernel_models_have_docstrings():
    missing = [
        name
        for name in kernel.__all__
        if inspect.isclass(getattr(kernel, name))
        and not (getattr(kernel, name).__doc__ or "").strip()
    ]
    assert missing == []


def test_contract_version_recorded():
    assert kernel.KERNEL_CONTRACT_VERSION == 1
