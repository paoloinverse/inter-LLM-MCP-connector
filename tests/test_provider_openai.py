"""SP-02 acceptance: OpenAI-family adapters against fake SDK clients (no network).

Covers plan SP-02 items 3-4: chat kwargs mapping, max_completion_tokens for
newer models, Responses-API thinking extraction, DeepSeek reasoning_content and
< think> fallback, R1 sampling rules, attachment conversion, discovery, health,
error wrapping and cancellation propagation.
"""

import asyncio

import pytest

from provider_fixtures import (
    FakeOpenAIClient,
    chat_completion_fixture,
    openai_models_page,
    responses_fixture,
)
from subagent_mcp.providers import DeepSeekAdapter, OpenAIAdapter
from subagent_mcp.providers.errors import (
    ProviderRequestError,
    UnsupportedAttachmentError,
)
from subagent_mcp.schema import (
    Attachment,
    NormalizedRequest,
    Provider,
    TextBlock,
    ThinkingBlock,
)


def make_request(**overrides) -> NormalizedRequest:
    base = {"request_id": "req-1", "model": "gpt-4o", "prompt": "hello"}
    base.update(overrides)
    return NormalizedRequest.model_validate(base)


def make_openai(client=None, *, base_url="https://api.openai.com/v1", **kw) -> OpenAIAdapter:
    return OpenAIAdapter(
        base_url=base_url,
        api_key="sk-test-key",
        client=client if client is not None else FakeOpenAIClient(),
        **kw,
    )


def make_deepseek(client=None) -> DeepSeekAdapter:
    return DeepSeekAdapter(
        base_url="https://api.deepseek.com",
        api_key="sk-ds-key",
        client=client if client is not None else FakeOpenAIClient(),
    )


class TestChatPath:
    async def test_kwargs_mapping(self):
        client = FakeOpenAIClient(
            chat_result=chat_completion_fixture(content="hi", finish_reason="stop")
        )
        adapter = make_openai(client)
        await adapter.complete(
            make_request(
                parameters={
                    "temperature": 0.7,
                    "top_p": 0.9,
                    "max_tokens": 512,
                    "stop": ["END"],
                    "seed": 42,
                    "frequency_penalty": 0.1,
                    "presence_penalty": 0.2,
                }
            )
        )
        kwargs = client.chat.completions.create.calls[0]
        assert kwargs["model"] == "gpt-4o"
        assert kwargs["messages"] == [{"role": "user", "content": "hello"}]
        assert kwargs["temperature"] == 0.7
        assert kwargs["top_p"] == 0.9
        assert kwargs["max_tokens"] == 512  # legacy model keeps max_tokens
        assert "max_completion_tokens" not in kwargs
        assert kwargs["stop"] == ["END"]
        assert kwargs["seed"] == 42
        assert kwargs["frequency_penalty"] == 0.1
        assert kwargs["presence_penalty"] == 0.2

    async def test_system_prompt_becomes_system_message(self):
        client = FakeOpenAIClient(chat_result=chat_completion_fixture())
        adapter = make_openai(client)
        await adapter.complete(make_request(system_prompt="be brief"))
        messages = client.chat.completions.create.calls[0]["messages"]
        assert messages[0] == {"role": "system", "content": "be brief"}
        assert messages[1]["role"] == "user"

    async def test_newer_models_use_max_completion_tokens(self):
        client = FakeOpenAIClient(
            chat_result=chat_completion_fixture(content="hi", model="gpt-5")
        )
        adapter = make_openai(client)
        await adapter.complete(
            make_request(model="gpt-5", parameters={"max_tokens": 99})
        )
        kwargs = client.chat.completions.create.calls[0]
        assert kwargs["max_completion_tokens"] == 99
        assert "max_tokens" not in kwargs

    async def test_reasoning_model_drops_sampling_with_warnings(self):
        client = FakeOpenAIClient(chat_result=chat_completion_fixture())
        adapter = make_openai(client)
        response = await adapter.complete(
            make_request(
                model="gpt-5",
                parameters={"temperature": 0.3, "top_p": 0.8, "top_k": 5},
            )
        )
        kwargs = client.chat.completions.create.calls[0]
        assert "temperature" not in kwargs
        assert "top_p" not in kwargs
        assert response.warnings == [
            "temperature dropped for openai reasoning models",
            "top_p dropped for openai reasoning models",
            "top_k dropped for openai",
        ]

    async def test_openai_compat_uses_compat_label_in_warnings(self):
        client = FakeOpenAIClient(chat_result=chat_completion_fixture())
        adapter = make_openai(
            client,
            base_url="http://localhost:8000/v1",
            provider=Provider.OPENAI_COMPAT,
        )
        response = await adapter.complete(
            make_request(model="local-model", parameters={"top_k": 5})
        )
        assert adapter.provider is Provider.OPENAI_COMPAT
        assert response.warnings == ["top_k dropped for openai_compat"]

    async def test_response_format_json_object(self):
        client = FakeOpenAIClient(chat_result=chat_completion_fixture())
        adapter = make_openai(client)
        await adapter.complete(
            make_request(parameters={"response_format": "json_object"})
        )
        kwargs = client.chat.completions.create.calls[0]
        assert kwargs["response_format"] == {"type": "json_object"}

    async def test_response_fields_echoed(self):
        client = FakeOpenAIClient(
            chat_result=chat_completion_fixture(
                content="answer",
                finish_reason="length",
                model="gpt-4o-2406",
                prompt_tokens=11,
                completion_tokens=22,
                reasoning_tokens=4,
            )
        )
        adapter = make_openai(client)
        response = await adapter.complete(make_request())
        assert response.request_id == "req-1"
        assert response.content == [TextBlock(text="answer")]
        assert response.usage.input_tokens == 11
        assert response.usage.output_tokens == 22
        assert response.usage.thinking_tokens == 4
        assert response.finish_reason == "length"
        assert response.model_used == "gpt-4o-2406"
        assert response.latency_ms >= 0

    async def test_no_choices_warns(self):
        client = FakeOpenAIClient(chat_result=chat_completion_fixture(content=""))
        client.chat.completions.create.result = None
        empty = chat_completion_fixture()
        object.__setattr__(empty, "choices", [])
        client.chat.completions.create.result = empty
        adapter = make_openai(client)
        response = await adapter.complete(make_request())
        assert response.warnings == ["provider returned no choices"]
        assert response.content == []


class TestResponsesApiPath:
    async def test_used_for_reasoning_model_with_thinking(self):
        client = FakeOpenAIClient(
            responses_result=responses_fixture(
                summary_texts=("step one", "step two"),
                output_text="the answer",
                incomplete_reason="max_output_tokens",
            )
        )
        adapter = make_openai(client)
        response = await adapter.complete(
            make_request(
                model="o4-mini",
                system_prompt="be brief",
                include_thinking=True,
                parameters={"reasoning_effort": "high", "max_tokens": 100},
            )
        )
        assert not client.chat.completions.create.calls
        kwargs = client.responses.create.calls[0]
        assert kwargs["model"] == "o4-mini"
        assert kwargs["input"] == "hello"
        assert kwargs["instructions"] == "be brief"
        assert kwargs["reasoning"] == {"summary": "auto", "effort": "high"}
        assert kwargs["max_output_tokens"] == 100
        assert response.content == [
            ThinkingBlock(text="step one\n\nstep two"),
            TextBlock(text="the answer"),
        ]
        assert response.finish_reason == "max_output_tokens"
        assert response.usage.input_tokens == 5
        assert response.usage.output_tokens == 9
        assert response.usage.thinking_tokens == 3

    async def test_chat_path_without_thinking(self):
        client = FakeOpenAIClient(chat_result=chat_completion_fixture())
        adapter = make_openai(client)
        await adapter.complete(make_request(model="o4-mini", include_thinking=False))
        assert client.responses.create.calls == []
        assert client.chat.completions.create.calls

    async def test_chat_path_with_attachments(self):
        client = FakeOpenAIClient(chat_result=chat_completion_fixture())
        adapter = make_openai(client)
        await adapter.complete(
            make_request(
                model="o4-mini",
                include_thinking=True,
                attachments=[
                    Attachment(
                        source_type="base64",
                        data="iVBORw0KGgo=",
                        mime_type="image/png",
                    )
                ],
            )
        )
        assert client.responses.create.calls == []
        messages = client.chat.completions.create.calls[0]["messages"]
        assert messages[0]["content"][1]["type"] == "image_url"

    async def test_unsupported_params_warn_and_drop(self):
        client = FakeOpenAIClient(responses_result=responses_fixture())
        adapter = make_openai(client)
        response = await adapter.complete(
            make_request(
                model="o4-mini",
                include_thinking=True,
                parameters={"stop": ["END"], "seed": 7},
            )
        )
        kwargs = client.responses.create.calls[0]
        assert "stop" not in kwargs and "seed" not in kwargs
        assert "stop dropped (not supported by the openai responses API)" in response.warnings
        assert "seed dropped (not supported by the openai responses API)" in response.warnings


class TestDeepSeek:
    async def test_reasoning_content_extraction(self):
        client = FakeOpenAIClient(
            chat_result=chat_completion_fixture(
                content="final answer", reasoning_content="pondering", model="deepseek-reasoner"
            )
        )
        adapter = make_deepseek(client)
        response = await adapter.complete(
            make_request(model="deepseek-reasoner", include_thinking=True)
        )
        assert response.content == [
            ThinkingBlock(text="pondering"),
            TextBlock(text="final answer"),
        ]
        assert adapter.provider is Provider.DEEPSEEK
        assert not client.responses.create.calls  # never the responses path

    async def test_reasoning_content_dropped_without_thinking(self):
        client = FakeOpenAIClient(
            chat_result=chat_completion_fixture(
                content="final answer", reasoning_content="pondering"
            )
        )
        adapter = make_deepseek(client)
        response = await adapter.complete(make_request(model="deepseek-reasoner"))
        assert response.content == [TextBlock(text="final answer")]

    async def test_think_tag_fallback(self):
        client = FakeOpenAIClient(
            chat_result=chat_completion_fixture(
                content="< think>hidden reasoning< /think>visible answer"
            )
        )
        adapter = make_deepseek(client)
        response = await adapter.complete(
            make_request(model="deepseek-reasoner", include_thinking=True)
        )
        assert response.content == [
            ThinkingBlock(text="hidden reasoning"),
            TextBlock(text="visible answer"),
        ]

    async def test_unclosed_think_tag_not_parsed(self):
        client = FakeOpenAIClient(
            chat_result=chat_completion_fixture(content="< think>no closing tag")
        )
        adapter = make_deepseek(client)
        response = await adapter.complete(
            make_request(model="deepseek-reasoner", include_thinking=True)
        )
        assert response.content == [TextBlock(text="< think>no closing tag")]

    async def test_r1_sampling_rules(self):
        client = FakeOpenAIClient(chat_result=chat_completion_fixture())
        adapter = make_deepseek(client)
        response = await adapter.complete(
            make_request(
                model="deepseek-reasoner",
                parameters={
                    "temperature": 0.6,
                    "top_p": 0.95,
                    "frequency_penalty": 0.1,
                    "presence_penalty": 0.2,
                    "max_tokens": 8192,
                    "stop": ["END"],
                    "seed": 42,
                },
            )
        )
        kwargs = client.chat.completions.create.calls[0]
        assert "temperature" not in kwargs and "top_p" not in kwargs
        assert "frequency_penalty" not in kwargs and "presence_penalty" not in kwargs
        assert kwargs["max_tokens"] == 8192  # deepseek keeps max_tokens
        assert "max_completion_tokens" not in kwargs
        assert kwargs["stop"] == ["END"] and kwargs["seed"] == 42
        assert response.warnings == [
            "temperature dropped for deepseek-reasoner",
            "top_p dropped for deepseek-reasoner",
            "frequency_penalty dropped for deepseek",
            "presence_penalty dropped for deepseek",
        ]

    async def test_chat_model_keeps_temperature(self):
        client = FakeOpenAIClient(chat_result=chat_completion_fixture())
        adapter = make_deepseek(client)
        await adapter.complete(
            make_request(model="deepseek-chat", parameters={"temperature": 0.3})
        )
        assert client.chat.completions.create.calls[0]["temperature"] == 0.3

    async def test_attachments_rejected(self):
        client = FakeOpenAIClient()
        adapter = make_deepseek(client)
        with pytest.raises(UnsupportedAttachmentError):
            await adapter.complete(
                make_request(
                    attachments=[
                        Attachment(source_type="base64", data="x", mime_type="image/png")
                    ]
                )
            )


class TestAttachments:
    async def test_base64_image_data_uri(self):
        client = FakeOpenAIClient(chat_result=chat_completion_fixture())
        adapter = make_openai(client)
        await adapter.complete(
            make_request(
                attachments=[
                    Attachment(source_type="base64", data="iVBORw0KGgo=", mime_type="image/png")
                ]
            )
        )
        parts = client.chat.completions.create.calls[0]["messages"][0]["content"]
        assert parts[0] == {"type": "text", "text": "hello"}
        assert parts[1] == {
            "type": "image_url",
            "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="},
        }

    async def test_url_image_passthrough(self):
        client = FakeOpenAIClient(chat_result=chat_completion_fixture())
        adapter = make_openai(client)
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
        parts = client.chat.completions.create.calls[0]["messages"][0]["content"]
        assert parts[1] == {"type": "image_url", "image_url": {"url": "https://x.example/y.png"}}

    async def test_url_non_image_rejected(self):
        client = FakeOpenAIClient()
        adapter = make_openai(client)
        with pytest.raises(UnsupportedAttachmentError):
            await adapter.complete(
                make_request(
                    attachments=[
                        Attachment(
                            source_type="url",
                            data="https://x.example/doc.pdf",
                            mime_type="application/pdf",
                        )
                    ]
                )
            )

    async def test_path_rejected_mentions_sp03(self):
        client = FakeOpenAIClient()
        adapter = make_openai(client)
        with pytest.raises(UnsupportedAttachmentError, match="SP-03"):
            await adapter.complete(
                make_request(attachments=[Attachment(source_type="path", data="/tmp/x.png")])
            )

    async def test_audio_mp3_becomes_input_audio(self):
        client = FakeOpenAIClient(chat_result=chat_completion_fixture())
        adapter = make_openai(client)
        await adapter.complete(
            make_request(
                attachments=[Attachment(source_type="base64", data="AAA=", mime_type="audio/mpeg")]
            )
        )
        parts = client.chat.completions.create.calls[0]["messages"][0]["content"]
        assert parts[1] == {"type": "input_audio", "input_audio": {"format": "mp3", "data": "AAA="}}

    async def test_pdf_rejected(self):
        client = FakeOpenAIClient()
        adapter = make_openai(client)
        with pytest.raises(UnsupportedAttachmentError):
            await adapter.complete(
                make_request(
                    attachments=[
                        Attachment(source_type="base64", data="x", mime_type="application/pdf")
                    ]
                )
            )


class TestDiscoveryHealthAndErrors:
    async def test_list_models(self):
        client = FakeOpenAIClient(models_page=openai_models_page("gpt-5", "gpt-4o"))
        adapter = make_openai(client)
        models = await adapter.list_models()
        assert [m.id for m in models] == ["gpt-5", "gpt-4o"]
        assert client.models_list_calls == 1

    async def test_health_check(self):
        ok = make_openai(FakeOpenAIClient(models_page=openai_models_page("gpt-5")))
        assert await ok.health_check() is True
        bad = make_openai(FakeOpenAIClient(models_error=RuntimeError("down")))
        assert await bad.health_check() is False

    async def test_sdk_error_wrapped_as_provider_request_error(self):
        client = FakeOpenAIClient(chat_error=RuntimeError("boom 500"))
        adapter = make_openai(client)
        with pytest.raises(ProviderRequestError) as excinfo:
            await adapter.complete(make_request())
        text = str(excinfo.value)
        assert "openai" in text and "RuntimeError" in text
        assert "sk-test-key" not in text  # never leak the key
        assert isinstance(excinfo.value.__cause__, RuntimeError)

    async def test_cancellation_propagates(self):
        client = FakeOpenAIClient(chat_error=asyncio.CancelledError())
        adapter = make_openai(client)
        with pytest.raises(asyncio.CancelledError):
            await adapter.complete(make_request())

    async def test_injected_client_not_closed(self):
        client = FakeOpenAIClient()
        adapter = make_openai(client)
        await adapter.aclose()
        assert client.closed is False

    async def test_real_client_builds_offline(self):
        adapter = OpenAIAdapter(base_url="https://api.openai.com/v1", api_key="sk-test")
        from openai import AsyncOpenAI

        assert isinstance(adapter.client, AsyncOpenAI)
        assert adapter.timeout_sec == 300.0
        await adapter.aclose()
