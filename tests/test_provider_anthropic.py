"""SP-02 acceptance: AnthropicAdapter against fake SDK clients (no network).

Covers plan SP-02 item 5: AsyncAnthropic mapping, ThinkingBlock extraction,
effort -> output_config, required max_tokens defaulting, sampling-parameter
stripping warnings, discovery via the paginator, attachments (base64 image/pdf,
URL images), error wrapping and cancellation propagation.
"""

import asyncio

import pytest

from provider_fixtures import (
    FakeAnthropicClient,
    FakePaginator,
    anthropic_message_fixture,
    anthropic_model_fixture,
)
from subagent_mcp.providers import AnthropicAdapter
from subagent_mcp.providers.anthropic import DEFAULT_MAX_TOKENS, DEFAULT_THINKING_BUDGET
from subagent_mcp.providers.errors import (
    ProviderError,
    ProviderRequestError,
    UnsupportedAttachmentError,
)
from subagent_mcp.schema import (
    Attachment,
    CapabilityFlags,
    NormalizedRequest,
    Provider,
    TextBlock,
    ThinkingBlock,
)


def make_request(**overrides) -> NormalizedRequest:
    base = {"request_id": "req-a1", "model": "claude-sonnet-5-5", "prompt": "hello"}
    base.update(overrides)
    return NormalizedRequest.model_validate(base)


def make_anthropic(client=None, **kw) -> AnthropicAdapter:
    return AnthropicAdapter(
        base_url="https://api.anthropic.com",
        api_key="sk-ant-test",
        client=client if client is not None else FakeAnthropicClient(),
        **kw,
    )


class TestCreateKwargs:
    async def test_minimal_request_defaults_max_tokens_with_warning(self):
        client = FakeAnthropicClient(
            message_result=anthropic_message_fixture(blocks=[("text", "hi")])
        )
        adapter = make_anthropic(client)
        response = await adapter.complete(make_request())
        kwargs = client.messages.create.calls[0]
        assert kwargs["model"] == "claude-sonnet-5-5"
        assert kwargs["messages"] == [{"role": "user", "content": "hello"}]
        assert kwargs["max_tokens"] == DEFAULT_MAX_TOKENS == 4096
        assert response.warnings == [
            f"max_tokens defaulted to {DEFAULT_MAX_TOKENS} for anthropic "
            "(required by the messages API)"
        ]

    async def test_system_stop_and_explicit_max_tokens(self):
        client = FakeAnthropicClient(message_result=anthropic_message_fixture())
        adapter = make_anthropic(client)
        await adapter.complete(
            make_request(
                system_prompt="be brief",
                parameters={"max_tokens": 2048, "stop": ["END"]},
            )
        )
        kwargs = client.messages.create.calls[0]
        assert kwargs["system"] == "be brief"
        assert kwargs["max_tokens"] == 2048
        assert kwargs["stop_sequences"] == ["END"]
        assert "stop" not in kwargs

    async def test_thinking_enabled_with_budget(self):
        client = FakeAnthropicClient(message_result=anthropic_message_fixture())
        adapter = make_anthropic(client)
        await adapter.complete(
            make_request(
                include_thinking=True,
                parameters={"thinking_budget": 8192, "max_tokens": 16000},
            )
        )
        kwargs = client.messages.create.calls[0]
        assert kwargs["thinking"] == {"type": "enabled", "budget_tokens": 8192}

    async def test_thinking_without_budget_defaults_with_warning(self):
        client = FakeAnthropicClient(message_result=anthropic_message_fixture())
        adapter = make_anthropic(client)
        response = await adapter.complete(
            make_request(include_thinking=True, parameters={"max_tokens": 16000})
        )
        kwargs = client.messages.create.calls[0]
        assert kwargs["thinking"] == {
            "type": "enabled",
            "budget_tokens": DEFAULT_THINKING_BUDGET,
        }
        assert f"thinking_budget defaulted to {DEFAULT_THINKING_BUDGET}" in response.warnings[0]

    async def test_thinking_without_any_limits_uses_budget_safe_max_tokens(self):
        """SP-08: the default max_tokens must stay above the default budget."""
        client = FakeAnthropicClient(message_result=anthropic_message_fixture())
        adapter = make_anthropic(client)
        response = await adapter.complete(make_request(include_thinking=True))
        kwargs = client.messages.create.calls[0]
        expected_max = DEFAULT_MAX_TOKENS + DEFAULT_THINKING_BUDGET
        assert kwargs["max_tokens"] == expected_max
        assert kwargs["thinking"] == {
            "type": "enabled",
            "budget_tokens": DEFAULT_THINKING_BUDGET,
        }
        assert expected_max > DEFAULT_THINKING_BUDGET
        assert f"max_tokens defaulted to {expected_max}" in response.warnings[0]

    async def test_explicit_budget_at_or_above_max_tokens_is_reduced(self):
        client = FakeAnthropicClient(message_result=anthropic_message_fixture())
        adapter = make_anthropic(client)
        response = await adapter.complete(
            make_request(
                include_thinking=True,
                parameters={"thinking_budget": 4096, "max_tokens": 2048},
            )
        )
        kwargs = client.messages.create.calls[0]
        assert kwargs["thinking"] == {"type": "enabled", "budget_tokens": 1024}
        assert any(
            "thinking_budget 4096 reduced to 1024" in warning
            for warning in response.warnings
        )

    async def test_thinking_with_too_small_max_tokens_is_a_clean_error(self):
        client = FakeAnthropicClient(message_result=anthropic_message_fixture())
        adapter = make_anthropic(client)
        with pytest.raises(ProviderError, match="requires max_tokens above 1024"):
            await adapter.complete(
                make_request(include_thinking=True, parameters={"max_tokens": 1024})
            )
        assert client.messages.create.calls == []

    async def test_effort_maps_to_output_config(self):
        client = FakeAnthropicClient(message_result=anthropic_message_fixture())
        adapter = make_anthropic(client)
        await adapter.complete(
            make_request(parameters={"reasoning_effort": "high", "max_tokens": 2048})
        )
        kwargs = client.messages.create.calls[0]
        assert kwargs["output_config"] == {"effort": "high"}

    async def test_sampling_params_stripped_with_anthropic_warnings(self):
        client = FakeAnthropicClient(message_result=anthropic_message_fixture())
        adapter = make_anthropic(client)
        response = await adapter.complete(
            make_request(
                parameters={
                    "temperature": 1.0,
                    "top_p": 0.9,
                    "top_k": 20,
                    "seed": 3,
                    "frequency_penalty": 0.4,
                    "presence_penalty": 0.4,
                    "response_format": "json_object",
                    "max_tokens": 2048,
                }
            )
        )
        kwargs = client.messages.create.calls[0]
        for banned in ("temperature", "top_p", "top_k", "seed",
                       "frequency_penalty", "presence_penalty", "response_format"):
            assert banned not in kwargs
        assert "temperature dropped for anthropic" in response.warnings
        assert "response_format dropped for anthropic" in response.warnings


class TestParsing:
    async def test_thinking_and_text_blocks(self):
        client = FakeAnthropicClient(
            message_result=anthropic_message_fixture(
                blocks=[("thinking", "ponder"), ("text", "answer")],
                stop_reason="end_turn",
                input_tokens=7,
                output_tokens=13,
                thinking_tokens=5,
            )
        )
        adapter = make_anthropic(client)
        response = await adapter.complete(
            make_request(include_thinking=True, parameters={"max_tokens": 2048})
        )
        assert response.content == [
            ThinkingBlock(text="ponder"),
            TextBlock(text="answer"),
        ]
        assert response.usage.input_tokens == 7
        assert response.usage.output_tokens == 13
        assert response.usage.thinking_tokens == 5
        assert response.finish_reason == "end_turn"
        assert response.model_used == "claude-sonnet-5-5"
        assert response.request_id == "req-a1"
        assert response.latency_ms >= 0

    async def test_thinking_blocks_dropped_without_include_thinking(self):
        client = FakeAnthropicClient(
            message_result=anthropic_message_fixture(
                blocks=[("thinking", "ponder"), ("text", "answer")]
            )
        )
        adapter = make_anthropic(client)
        response = await adapter.complete(make_request(parameters={"max_tokens": 2048}))
        assert response.content == [TextBlock(text="answer")]

    async def test_redacted_thinking_warns(self):
        client = FakeAnthropicClient(
            message_result=anthropic_message_fixture(
                blocks=[("redacted", ""), ("text", "answer")]
            )
        )
        adapter = make_anthropic(client)
        response = await adapter.complete(
            make_request(include_thinking=True, parameters={"max_tokens": 2048})
        )
        assert "redacted thinking block omitted (provider-side redaction)" in response.warnings
        assert response.content == [TextBlock(text="answer")]


class TestAttachments:
    async def test_base64_image_block(self):
        client = FakeAnthropicClient(message_result=anthropic_message_fixture())
        adapter = make_anthropic(client)
        await adapter.complete(
            make_request(
                attachments=[
                    Attachment(source_type="base64", data="iVBORw0KGgo=", mime_type="image/png")
                ]
            )
        )
        content = client.messages.create.calls[0]["messages"][0]["content"]
        assert content[0] == {"type": "text", "text": "hello"}
        assert content[1] == {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="},
        }

    async def test_base64_pdf_document_block(self):
        client = FakeAnthropicClient(message_result=anthropic_message_fixture())
        adapter = make_anthropic(client)
        await adapter.complete(
            make_request(
                attachments=[
                    Attachment(
                        source_type="base64", data="JVBERi0=", mime_type="application/pdf"
                    )
                ]
            )
        )
        content = client.messages.create.calls[0]["messages"][0]["content"]
        assert content[1] == {
            "type": "document",
            "source": {
                "type": "base64",
                "media_type": "application/pdf",
                "data": "JVBERi0=",
            },
        }

    async def test_url_image_block(self):
        client = FakeAnthropicClient(message_result=anthropic_message_fixture())
        adapter = make_anthropic(client)
        await adapter.complete(
            make_request(
                attachments=[
                    Attachment(
                        source_type="url",
                        data="https://x.example/y.png",
                        mime_type="image/png",
                    )
                ]
            )
        )
        content = client.messages.create.calls[0]["messages"][0]["content"]
        assert content[1] == {"type": "image", "source": {"type": "url", "url": "https://x.example/y.png"}}

    async def test_url_pdf_rejected(self):
        client = FakeAnthropicClient()
        adapter = make_anthropic(client)
        with pytest.raises(UnsupportedAttachmentError):
            await adapter.complete(
                make_request(
                    attachments=[
                        Attachment(
                            source_type="url",
                            data="https://x.example/d.pdf",
                            mime_type="application/pdf",
                        )
                    ]
                )
            )

    async def test_path_rejected_mentions_sp03(self):
        client = FakeAnthropicClient()
        adapter = make_anthropic(client)
        with pytest.raises(UnsupportedAttachmentError, match="SP-03"):
            await adapter.complete(
                make_request(attachments=[Attachment(source_type="path", data="/tmp/x.pdf")])
            )

    async def test_audio_rejected(self):
        client = FakeAnthropicClient()
        adapter = make_anthropic(client)
        with pytest.raises(UnsupportedAttachmentError):
            await adapter.complete(
                make_request(
                    attachments=[
                        Attachment(
                            source_type="base64", data="AAA=", mime_type="audio/mpeg"
                        )
                    ],
                )
            )


class TestDiscoveryHealthAndErrors:
    async def test_list_models_maps_capabilities(self):
        models = [
            anthropic_model_fixture(
                "claude-a", display_name="Claude A", max_input_tokens=200000
            ),
            anthropic_model_fixture(
                "claude-b", thinking=False, image=False, pdf=False, effort=False,
                structured=False, display_name=None, max_input_tokens=None,
            ),
        ]
        client = FakeAnthropicClient(models_paginator=FakePaginator(models))
        adapter = make_anthropic(client)
        infos = await adapter.list_models()
        assert [m.id for m in infos] == ["claude-a", "claude-b"]
        a = infos[0]
        assert a.display_name == "Claude A"
        assert a.context_length == 200000
        assert a.capabilities == CapabilityFlags(
            vision=True,
            pdf=True,
            thinking_control=True,
            thinking_budget=True,
            reasoning_effort=True,
            structured_output=True,
        )
        assert infos[1].capabilities == CapabilityFlags()

    async def test_health_check(self):
        ok = make_anthropic(
            FakeAnthropicClient(models_paginator=FakePaginator([anthropic_model_fixture()]))
        )
        assert await ok.health_check() is True
        bad = make_anthropic(FakeAnthropicClient(models_error=RuntimeError("down")))
        assert await bad.health_check() is False

    async def test_sdk_error_wrapped_without_key_leak(self):
        client = FakeAnthropicClient(message_error=RuntimeError("boom 529"))
        adapter = make_anthropic(client)
        with pytest.raises(ProviderRequestError) as excinfo:
            await adapter.complete(make_request())
        text = str(excinfo.value)
        assert "anthropic" in text and "RuntimeError" in text
        assert "sk-ant-test" not in text
        assert isinstance(excinfo.value.__cause__, RuntimeError)

    async def test_cancellation_propagates(self):
        client = FakeAnthropicClient(message_error=asyncio.CancelledError())
        adapter = make_anthropic(client)
        with pytest.raises(asyncio.CancelledError):
            await adapter.complete(make_request())

    async def test_injected_client_not_closed(self):
        client = FakeAnthropicClient()
        adapter = make_anthropic(client)
        await adapter.aclose()
        assert client.closed is False

    async def test_real_client_builds_offline(self):
        from anthropic import AsyncAnthropic

        adapter = AnthropicAdapter(
            base_url="https://api.anthropic.com", api_key="sk-ant-test"
        )
        assert isinstance(adapter.client, AsyncAnthropic)
        assert adapter.provider is Provider.ANTHROPIC
        await adapter.aclose()
