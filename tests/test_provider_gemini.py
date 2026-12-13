"""SP-02 acceptance: GeminiAdapter against fake SDK clients (no network).

Covers plan SP-02 item 6: google-genai mapping (max_output_tokens, thinking
config, response_mime_type), thought-part extraction, Files API hook stub,
discovery with ``models/`` stripping, attachments (inline base64 only), error
wrapping and cancellation propagation.
"""

import asyncio
import base64 as b64

import pytest
from google.genai import types as gt

from provider_fixtures import (
    FakeAsyncPager,
    FakeGeminiClient,
    gemini_model_fixture,
    gemini_response_fixture,
)
from subagent_mcp.providers import GeminiAdapter
from subagent_mcp.providers.errors import (
    ProviderRequestError,
    UnsupportedAttachmentError,
)
from subagent_mcp.schema import (
    Attachment,
    NormalizedRequest,
    TextBlock,
    ThinkingBlock,
)


def make_request(**overrides) -> NormalizedRequest:
    base = {"request_id": "req-g1", "model": "gemini-2.5-pro", "prompt": "hello"}
    base.update(overrides)
    return NormalizedRequest.model_validate(base)


def make_gemini(client=None, **kw) -> GeminiAdapter:
    return GeminiAdapter(
        base_url="https://generativelanguage.googleapis.com",
        api_key="gemin-test-key",
        client=client if client is not None else FakeGeminiClient(),
        **kw,
    )


class TestConfig:
    async def test_scalar_mapping(self):
        client = FakeGeminiClient(generate_result=gemini_response_fixture())
        adapter = make_gemini(client)
        await adapter.complete(
            make_request(
                system_prompt="be brief",
                parameters={
                    "temperature": 0.7,
                    "top_p": 0.9,
                    "top_k": 40,
                    "seed": 5,
                    "frequency_penalty": 0.1,
                    "presence_penalty": 0.2,
                    "max_tokens": 512,
                    "stop": ["END"],
                },
            )
        )
        call = client.generate_calls[0]
        cfg = call["config"]
        assert cfg.system_instruction == "be brief"
        assert cfg.temperature == 0.7
        assert cfg.top_p == 0.9
        assert cfg.top_k == 40
        assert cfg.seed == 5
        assert cfg.frequency_penalty == 0.1
        assert cfg.presence_penalty == 0.2
        assert cfg.max_output_tokens == 512  # mapped from max_tokens
        assert cfg.stop_sequences == ["END"]
        assert call["model"] == "gemini-2.5-pro"
        assert call["contents"][0].role == "user"
        assert call["contents"][0].parts[0].text == "hello"

    async def test_response_format_becomes_mime_type(self):
        client = FakeGeminiClient(generate_result=gemini_response_fixture())
        adapter = make_gemini(client)
        await adapter.complete(make_request(parameters={"response_format": "json_object"}))
        assert client.generate_calls[0]["config"].response_mime_type == "application/json"

    async def test_thinking_config(self):
        client = FakeGeminiClient(generate_result=gemini_response_fixture())
        adapter = make_gemini(client)
        await adapter.complete(
            make_request(
                include_thinking=True,
                parameters={"thinking_budget": 1024, "reasoning_effort": "high"},
            )
        )
        tc = client.generate_calls[0]["config"].thinking_config
        assert tc.include_thoughts is True
        assert tc.thinking_budget == 1024
        assert tc.thinking_level == gt.ThinkingLevel.HIGH


class TestParsing:
    async def test_thought_and_text_parts(self):
        client = FakeGeminiClient(
            generate_result=gemini_response_fixture(
                parts=[("pondering", True), ("the answer", False)],
                finish_reason="STOP",
                model_version="gemini-2.5-pro",
                prompt_tokens=3,
                response_tokens=8,
                thoughts_tokens=4,
            )
        )
        adapter = make_gemini(client)
        response = await adapter.complete(make_request(include_thinking=True))
        assert response.content == [ThinkingBlock(text="pondering"), TextBlock(text="the answer")]
        assert response.usage.input_tokens == 3
        assert response.usage.output_tokens == 8
        assert response.usage.thinking_tokens == 4
        assert response.finish_reason == "STOP"
        assert response.model_used == "gemini-2.5-pro"
        assert response.request_id == "req-g1"
        assert response.latency_ms >= 0

    async def test_thought_dropped_without_include_thinking(self):
        client = FakeGeminiClient(
            generate_result=gemini_response_fixture(parts=[("pondering", True), ("ans", False)])
        )
        adapter = make_gemini(client)
        response = await adapter.complete(make_request())
        assert response.content == [TextBlock(text="ans")]

    async def test_no_candidates_warns(self):
        client = FakeGeminiClient(generate_result=gemini_response_fixture(candidates=[]))
        adapter = make_gemini(client)
        response = await adapter.complete(make_request())
        assert "provider returned no candidates" in response.warnings
        assert response.content == []


class TestAttachments:
    async def test_base64_image_inline_blob(self):
        client = FakeGeminiClient(generate_result=gemini_response_fixture())
        adapter = make_gemini(client)
        raw = b64.b64decode("iVBORw0KGgo=")
        await adapter.complete(
            make_request(
                attachments=[
                    Attachment(source_type="base64", data="iVBORw0KGgo=", mime_type="image/png")
                ]
            )
        )
        parts = client.generate_calls[0]["contents"][0].parts
        assert parts[1].inline_data.mime_type == "image/png"
        assert parts[1].inline_data.data == raw

    async def test_base64_pdf_inline_blob(self):
        client = FakeGeminiClient(generate_result=gemini_response_fixture())
        adapter = make_gemini(client)
        await adapter.complete(
            make_request(
                attachments=[
                    Attachment(
                        source_type="base64",
                        data="JVBERi0xLjQ=",
                        mime_type="application/pdf",
                        filename="doc.pdf",
                    )
                ]
            )
        )
        parts = client.generate_calls[0]["contents"][0].parts
        assert parts[1].inline_data.mime_type == "application/pdf"

    async def test_path_rejected_mentions_sp03(self):
        client = FakeGeminiClient()
        adapter = make_gemini(client)
        with pytest.raises(UnsupportedAttachmentError, match="SP-03"):
            await adapter.complete(
                make_request(attachments=[Attachment(source_type="path", data="/tmp/x.png")])
            )

    async def test_url_rejected_points_to_files_api(self):
        client = FakeGeminiClient()
        adapter = make_gemini(client)
        with pytest.raises(UnsupportedAttachmentError, match="Files API"):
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

    async def test_invalid_base64_rejected(self):
        client = FakeGeminiClient()
        adapter = make_gemini(client)
        with pytest.raises(UnsupportedAttachmentError, match="not valid base64"):
            await adapter.complete(
                make_request(
                    attachments=[
                        Attachment(
                            source_type="base64",
                            data="!!!not-base64!!!",
                            mime_type="image/png",
                        )
                    ]
                )
            )

    async def test_unsupported_mime_rejected(self):
        client = FakeGeminiClient()
        adapter = make_gemini(client)
        with pytest.raises(UnsupportedAttachmentError):
            await adapter.complete(
                make_request(
                    attachments=[
                        Attachment(source_type="base64", data="eA==", mime_type="text/plain")
                    ]
                )
            )


class TestUploadHook:
    async def test_upload_file_delegates_to_files_api(self):
        """SP-02 exposed this hook as a stub; SP-03 implemented it (spec 5.2).

        The lifecycle (poll -> infer -> cleanup) is tested in
        tests/test_gemini_files.py; here we only assert the thin SDK wrapper.
        """
        client = FakeGeminiClient()
        adapter = make_gemini(client)
        result = await adapter.upload_file(
            filename="x.png", data=b"abc", mime_type="image/png"
        )
        assert result.name == "files/1"
        assert client.files_upload_calls[0]["data"] == b"abc"
        assert client.files_upload_calls[0]["mime_type"] == "image/png"
        assert client.files_upload_calls[0]["display_name"] == "x.png"

    async def test_get_and_delete_file_wrap_files_api(self):
        client = FakeGeminiClient(files_states=["PROCESSING", "ACTIVE"])
        adapter = make_gemini(client)
        first = await adapter.get_file(name="files/1")
        second = await adapter.get_file(name="files/1")
        await adapter.delete_file(name="files/1")
        assert (first.state, second.state) == ("PROCESSING", "ACTIVE")
        assert client.files_delete_calls == ["files/1"]


class TestDiscoveryHealthAndErrors:
    async def test_list_models_strips_prefix_and_maps_caps(self):
        pager = FakeAsyncPager(
            [
                gemini_model_fixture("models/gemini-x", thinking=True),
                gemini_model_fixture("models/gemini-y", thinking=False),
            ]
        )
        client = FakeGeminiClient(models_pager=pager)
        adapter = make_gemini(client)
        models = await adapter.list_models()
        assert [m.id for m in models] == ["gemini-x", "gemini-y"]
        assert models[0].capabilities.thinking_control is True
        assert models[0].capabilities.thinking_budget is True
        assert models[1].capabilities.thinking_control is False
        assert models[0].context_length == 1048576

    async def test_health_check(self):
        ok = make_gemini(FakeGeminiClient(models_pager=FakeAsyncPager([])))
        assert await ok.health_check() is True
        bad = make_gemini(FakeGeminiClient(models_error=RuntimeError("down")))
        assert await bad.health_check() is False

    async def test_sdk_error_wrapped_as_provider_request_error(self):
        client = FakeGeminiClient(generate_error=RuntimeError("boom 503"))
        adapter = make_gemini(client)
        with pytest.raises(ProviderRequestError) as excinfo:
            await adapter.complete(make_request())
        text = str(excinfo.value)
        assert "gemini" in text and "RuntimeError" in text
        assert "gsk-test-key" not in text
        assert isinstance(excinfo.value.__cause__, RuntimeError)

    async def test_cancellation_propagates(self):
        client = FakeGeminiClient(generate_error=asyncio.CancelledError())
        adapter = make_gemini(client)
        with pytest.raises(asyncio.CancelledError):
            await adapter.complete(make_request())

    async def test_injected_client_not_closed(self):
        client = FakeGeminiClient()
        adapter = make_gemini(client)
        await adapter.aclose()
        assert client.aclose_calls == 0

    async def test_real_client_builds_offline(self):
        from google import genai

        adapter = GeminiAdapter(
            base_url="https://generativelanguage.googleapis.com", api_key="gsk-test"
        )
        assert isinstance(adapter.client, genai.Client)
        await adapter.aclose()

    async def test_client_timeout_is_milliseconds(self):
        """HttpOptions.timeout is milliseconds: 300 s must reach the SDK as 300000.

        Regression: passing seconds produced a 300 ms deadline, which the API
        rejects ("Manually set deadline 1s is too short", minimum 10 s).
        """
        adapter = GeminiAdapter(
            base_url="https://generativelanguage.googleapis.com",
            api_key="gsk-test",
            timeout_sec=45,
        )
        try:
            assert adapter.client._api_client._http_options.timeout == 45_000
        finally:
            await adapter.aclose()

    async def test_client_timeout_floor_is_ten_seconds(self):
        adapter = GeminiAdapter(
            base_url="https://generativelanguage.googleapis.com",
            api_key="gsk-test",
            timeout_sec=2,
        )
        try:
            assert adapter.client._api_client._http_options.timeout == 10_000
        finally:
            await adapter.aclose()
