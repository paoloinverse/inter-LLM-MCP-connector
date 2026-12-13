"""Shared fakes and fixture builders for SP-02 provider tests (no network).

Adapters only touch SDK clients through attribute access, so ``SimpleNamespace``
fakes quack well enough. The fake call-log shapes mirror the installed SDKs:

* openai 3.66: ``models.list()`` awaitable (-> page with ``.data``),
  ``chat.completions.create``/``responses.create`` coroutines;
* anthropic 2.20: ``models.list()`` returns an awaitable, async-iterable
  paginator; ``messages.create`` coroutine;
* google-genai 3.9: ``aio.models.list()`` coroutine -> async-iterable pager,
  ``aio.models.generate_content`` coroutine.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from subagent_mcp.schema import ProfileConfig

DEFAULT_BASE_URLS = {
    "openai": "https://api.openai.com/v1",
    "openai_compat": "http://localhost:8000/v1",
    "deepseek": "https://api.deepseek.com",
    "anthropic": "https://api.anthropic.com",
    "gemini": "https://generativelanguage.googleapis.com",
}


def make_profile(
    provider: str = "openai",
    *,
    profile_id: str | None = None,
    model: str | None = None,
    base_url: str | None = None,
    timeout_sec: float = 300.0,
) -> ProfileConfig:
    """A valid ProfileConfig for tests (no keyring reference needed)."""
    default_models = {
        "openai": "gpt-5",
        "openai_compat": "local-model",
        "deepseek": "deepseek-reasoner",
        "anthropic": "claude-sonnet-5-5",
        "gemini": "gemini-2.5-pro",
    }
    pid = profile_id or f"{provider}-test"
    return ProfileConfig.model_validate(
        {
            "id": pid,
            "name": f"Test {provider} profile",
            "provider": provider,
            "connection": {
                "base_url": base_url or DEFAULT_BASE_URLS[provider],
                "model": model or default_models[provider],
                "timeout_sec": timeout_sec,
            },
        }
    )


# ---------------------------------------------------------------------------
# generic fakes
# ---------------------------------------------------------------------------


class RecordingCall:
    """Records one fake SDK call and returns (or raises) a canned outcome."""

    def __init__(self, result: Any = None, error: BaseException | None = None) -> None:
        self.result = result
        self.error = error
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return self.result


class FakePaginator:
    """Anthropic-style paginator: awaitable (first page) AND async-iterable."""

    def __init__(self, items: list[Any]) -> None:
        self.items = list(items)

    def __await__(self):
        async def _first_page() -> SimpleNamespace:
            return SimpleNamespace(data=self.items)

        return _first_page().__await__()

    def __aiter__(self):
        async def _gen():
            for item in self.items:
                yield item

        return _gen()


class FakeAsyncPager:
    """google-genai-style pager: plain async-iterable (no await needed)."""

    def __init__(self, items: list[Any]) -> None:
        self.items = list(items)

    def __aiter__(self):
        async def _gen():
            for item in self.items:
                yield item

        return _gen()


class FakeCloseTracker:
    """Stands in for SDK client ``close``/``aclose``; records calls."""

    def __init__(self) -> None:
        self.close_calls = 0

    async def aclose(self) -> None:
        self.close_calls += 1

    async def close(self) -> None:
        self.close_calls += 1


# ---------------------------------------------------------------------------
# openai-family fixtures
# ---------------------------------------------------------------------------


class FakeOpenAIClient:
    """Quacks like ``openai.AsyncOpenAI`` for the three surfaces we use."""

    def __init__(
        self,
        *,
        chat_result: Any = None,
        chat_error: BaseException | None = None,
        responses_result: Any = None,
        responses_error: BaseException | None = None,
        models_page: Any = None,
        models_error: BaseException | None = None,
    ) -> None:
        self.chat = SimpleNamespace(
            completions=SimpleNamespace(create=RecordingCall(chat_result, chat_error))
        )
        self.responses = SimpleNamespace(
            create=RecordingCall(responses_result, responses_error)
        )
        self._models_page = models_page
        self._models_error = models_error
        self.models_list_calls = 0
        self.closed = False

        models = self

        class _Models:
            async def list(self, **kwargs: Any) -> Any:
                models.models_list_calls += 1
                if models._models_error is not None:
                    raise models._models_error
                return models._models_page

        self.models = _Models()

    async def close(self) -> None:
        self.closed = True


def openai_models_page(*ids: str) -> SimpleNamespace:
    return SimpleNamespace(data=[SimpleNamespace(id=i) for i in ids])


def chat_completion_fixture(
    *,
    content: str = "hello",
    finish_reason: str = "stop",
    model: str = "gpt-4o",
    prompt_tokens: int = 11,
    completion_tokens: int = 22,
    reasoning_tokens: int | None = None,
    reasoning_content: str | None = None,
) -> SimpleNamespace:
    """A ``ChatCompletion``-shaped fixture (DeepSeek adds ``reasoning_content``)."""
    details = (
        SimpleNamespace(reasoning_tokens=reasoning_tokens)
        if reasoning_tokens is not None
        else None
    )
    usage = SimpleNamespace(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        completion_tokens_details=details,
    )
    message = SimpleNamespace(content=content, reasoning_content=reasoning_content)
    choice = SimpleNamespace(finish_reason=finish_reason, message=message)
    return SimpleNamespace(choices=[choice], usage=usage, model=model)


def responses_fixture(
    *,
    summary_texts: tuple[str, ...] = ("thinking hard",),
    output_text: str = "the answer",
    model: str = "o4-mini",
    input_tokens: int = 5,
    output_tokens: int = 9,
    reasoning_tokens: int | None = 3,
    incomplete_reason: str | None = None,
) -> SimpleNamespace:
    """A ``Response``-shaped fixture from the Responses API."""
    reasoning_item = SimpleNamespace(
        type="reasoning",
        summary=[SimpleNamespace(text=t, type="summary_text") for t in summary_texts],
    )
    message_item = SimpleNamespace(
        type="message",
        content=[SimpleNamespace(text=output_text, type="output_text")],
    )
    details = (
        SimpleNamespace(reasoning_tokens=reasoning_tokens)
        if reasoning_tokens is not None
        else None
    )
    usage = SimpleNamespace(
        input_tokens=input_tokens, output_tokens=output_tokens, output_tokens_details=details
    )
    incomplete = SimpleNamespace(reason=incomplete_reason) if incomplete_reason else None
    return SimpleNamespace(
        output=[reasoning_item, message_item], usage=usage, model=model,
        incomplete_details=incomplete,
    )


# ---------------------------------------------------------------------------
# anthropic fixtures
# ---------------------------------------------------------------------------


class FakeAnthropicClient:
    """Quacks like ``anthropic.AsyncAnthropic`` for messages + models."""

    def __init__(
        self,
        *,
        message_result: Any = None,
        message_error: BaseException | None = None,
        models_paginator: Any = None,
        models_error: BaseException | None = None,
    ) -> None:
        self.messages = SimpleNamespace(
            create=RecordingCall(message_result, message_error)
        )
        self._models_paginator = models_paginator
        self._models_error = models_error
        self.models_list_calls = 0

        models = self

        class _Models:
            def list(self, **kwargs: Any) -> Any:
                models.models_list_calls += 1
                if models._models_error is not None:
                    raise models._models_error
                return models._models_paginator

        self.models = _Models()
        self.closed = False

    async def close(self) -> None:
        self.closed = True


def anthropic_message_fixture(
    *,
    blocks: list[tuple[str, str]] | None = None,
    stop_reason: str = "end_turn",
    model: str = "claude-sonnet-5-5",
    input_tokens: int = 7,
    output_tokens: int = 13,
    thinking_tokens: int | None = None,
) -> SimpleNamespace:
    """A ``Message``-shaped fixture; blocks are ``(kind, text)`` pairs."""
    if blocks is None:
        blocks = [("text", "hello")]
    content: list[Any] = []
    for kind, text in blocks:
        if kind == "thinking":
            content.append(SimpleNamespace(type="thinking", thinking=text, signature="sig"))
        elif kind == "redacted":
            content.append(SimpleNamespace(type="redacted_thinking", data="cXJ5cHRlZA=="))
        else:
            content.append(SimpleNamespace(type="text", text=text))
    details = (
        SimpleNamespace(thinking_tokens=thinking_tokens)
        if thinking_tokens is not None
        else None
    )
    usage = SimpleNamespace(
        input_tokens=input_tokens, output_tokens=output_tokens, output_tokens_details=details
    )
    return SimpleNamespace(content=content, usage=usage, stop_reason=stop_reason, model=model)


def anthropic_model_fixture(
    model_id: str = "claude-x",
    *,
    display_name: str | None = None,
    max_input_tokens: int | None = None,
    thinking: bool = True,
    image: bool = True,
    pdf: bool = True,
    effort: bool = True,
    structured: bool = True,
) -> SimpleNamespace:
    def cap(on: bool) -> SimpleNamespace:
        return SimpleNamespace(supported=on)

    return SimpleNamespace(
        id=model_id,
        display_name=display_name,
        max_input_tokens=max_input_tokens,
        capabilities=SimpleNamespace(
            thinking=cap(thinking),
            image_input=cap(image),
            pdf_input=cap(pdf),
            effort=cap(effort),
            structured_outputs=cap(structured),
        ),
    )


# ---------------------------------------------------------------------------
# gemini fixtures
# ---------------------------------------------------------------------------


class FakeGeminiClient:
    """Quacks like ``google.genai.Client`` (only the ``.aio`` surface we use)."""

    def __init__(
        self,
        *,
        generate_result: Any = None,
        generate_error: BaseException | None = None,
        models_pager: Any = None,
        models_error: BaseException | None = None,
        files_states: list[str] | None = None,
        files_upload_error: BaseException | None = None,
        files_get_error: BaseException | None = None,
        files_delete_error: BaseException | None = None,
    ) -> None:
        self._generate_result = generate_result
        self._generate_error = generate_error
        self.generate_calls: list[dict[str, Any]] = []
        self._models_pager = models_pager
        self._models_error = models_error
        self.models_list_calls = 0
        self.aclose_calls = 0
        # Files API surface (SP-03 lifecycle); states drive successive get() calls.
        self._files_states = files_states or ["ACTIVE"]
        self._files_get_index = 0
        self._files_upload_error = files_upload_error
        self._files_get_error = files_get_error
        self._files_delete_error = files_delete_error
        self.files_upload_calls: list[dict[str, Any]] = []
        self.files_get_calls: list[str] = []
        self.files_delete_calls: list[str] = []

        client = self

        class _AsyncModels:
            async def generate_content(self, **kwargs: Any) -> Any:
                client.generate_calls.append(kwargs)
                if client._generate_error is not None:
                    raise client._generate_error
                return client._generate_result

            async def list(self, **kwargs: Any) -> Any:
                client.models_list_calls += 1
                if client._models_error is not None:
                    raise client._models_error
                return client._models_pager

        class _AsyncFiles:
            async def upload(self, *, file: Any, config: Any = None) -> Any:
                data = file.read() if hasattr(file, "read") else b""
                client.files_upload_calls.append(
                    {"data": data, "mime_type": getattr(config, "mime_type", None),
                     "display_name": getattr(config, "display_name", None)}
                )
                if client._files_upload_error is not None:
                    raise client._files_upload_error
                return SimpleNamespace(
                    name=f"files/{len(client.files_upload_calls)}",
                    uri=f"https://files.example/{len(client.files_upload_calls)}",
                    size_bytes=len(data),
                )

            async def get(self, *, name: str, config: Any = None) -> Any:
                client.files_get_calls.append(name)
                if client._files_get_error is not None:
                    raise client._files_get_error
                states = client._files_states
                idx = min(client._files_get_index, len(states) - 1)
                client._files_get_index += 1
                return SimpleNamespace(name=name, state=states[idx], error=None)

            async def delete(self, *, name: str, config: Any = None) -> Any:
                client.files_delete_calls.append(name)
                if client._files_delete_error is not None:
                    raise client._files_delete_error
                return SimpleNamespace()

        class _Aio:
            models = _AsyncModels()
            files = _AsyncFiles()

            async def aclose(self) -> None:
                client.aclose_calls += 1

        self.aio = _Aio()


def gemini_response_fixture(
    *,
    parts: list[tuple[str, bool]] | None = None,
    finish_reason: str = "STOP",
    model_version: str = "gemini-test",
    prompt_tokens: int = 3,
    response_tokens: int = 8,
    thoughts_tokens: int | None = None,
    candidates: list[Any] | None = None,
) -> SimpleNamespace:
    """A ``GenerateContentResponse``-shaped fixture; parts are ``(text, thought)``."""
    if candidates is not None:
        cand_list = candidates
    else:
        part_objs = [
            SimpleNamespace(text=t, thought=th) for t, th in (parts or [("answer", False)])
        ]
        cand_list = [
            SimpleNamespace(
                content=SimpleNamespace(role="model", parts=part_objs),
                finish_reason=SimpleNamespace(name=finish_reason),
            )
        ]
    usage = SimpleNamespace(
        prompt_token_count=prompt_tokens,
        # Real google-genai field name; mirrors the live API payload.
        candidates_token_count=response_tokens,
        thoughts_token_count=thoughts_tokens,
    )
    return SimpleNamespace(
        candidates=cand_list, usage_metadata=usage, model_version=model_version
    )


def gemini_model_fixture(
    name: str = "models/gemini-x",
    *,
    display_name: str | None = "Gemini X",
    input_token_limit: int | None = 1048576,
    thinking: bool | None = True,
    top_k: float | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        name=name,
        display_name=display_name,
        input_token_limit=input_token_limit,
        thinking=thinking,
        top_k=top_k,
    )
