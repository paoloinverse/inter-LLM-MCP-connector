"""OpenAI-family adapters: ``openai``, ``openai_compat`` and ``deepseek`` (SP-02).

Spec section 4.1 mapping for this module:

* transport: ``AsyncOpenAI`` with a custom ``base_url`` (persistent SDK-owned
  pooled client; numeric timeout from ``ConnectionConfig.timeout_sec``),
* enumeration: ``GET /v1/models`` via ``client.models.list()``,
* thinking extraction: reasoning summaries from the **Responses API** when
  ``include_thinking`` is set on a reasoning-family model; DeepSeek uses
  ``message.reasoning_content`` with a ``< think>...< /think>`` parser fallback,
* ``max_tokens`` maps to ``max_completion_tokens`` for newer (reasoning /
  gpt-5+) OpenAI models and stays ``max_tokens`` elsewhere (DeepSeek included),
* sampling: temperature/top_p dropped on reasoning models by the sanitization
  engine; DeepSeek reasoner rules apply through ``DeepSeekAdapter``.

The SDK import is isolated inside :meth:`OpenAIAdapter._build_client` so an SDK
version swap stays local (plans/SP-02 risk note).
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from typing import Any

from ..schema import (
    Attachment,
    ModelInfo,
    NormalizedRequest,
    NormalizedResponse,
    Provider,
    SourceType,
    TextBlock,
    ThinkingBlock,
    Usage,
)
from .base import DEEPSEEK_CAPABILITIES, OPENAI_CAPABILITIES, BaseProviderAdapter
from .errors import (
    MissingAPIKeyError,
    ProviderError,
    ProviderRequestError,
    UnsupportedAttachmentError,
)
from .sanitize import (
    SanitizedParameters,
    is_openai_reasoning_model,
    sanitize_parameters,
)

#: DeepSeek/legacy ``< think>...</think>`` reasoning blocks (plan SP-02 item 4).
_THINK_RE = re.compile(r"<\s*think\s*>(.*?)<\s*/\s*think\s*>", re.DOTALL | re.IGNORECASE)

#: MIME -> OpenAI ``input_audio`` format (SDK 3.x supports only wav/mp3).
_AUDIO_FORMATS = {
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/mpg": "mp3",
}

#: Parameters the Chat Completions API accepts verbatim after sanitization.
_CHAT_PASSTHROUGH = (
    "temperature",
    "top_p",
    "frequency_penalty",
    "presence_penalty",
    "seed",
    "stop",
)

#: Parameters the Responses API does not accept (warn + drop on that path).
_RESPONSES_UNSUPPORTED = ("stop", "seed", "frequency_penalty", "presence_penalty")


@dataclass
class _ParsedContent:
    """Internal parse result: blocks + usage + finish reason + extra warnings."""

    content: list[Any] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    finish_reason: str | None = None
    model_used: str | None = None
    warnings: list[str] = field(default_factory=list)


class OpenAIAdapter(BaseProviderAdapter):
    """Adapter for OpenAI and OpenAI-compatible endpoints (vLLM, Together, ...)."""

    _default_provider = Provider.OPENAI
    default_capabilities = OPENAI_CAPABILITIES

    def _build_client(self) -> Any:
        from openai import AsyncOpenAI  # local import: SDK-drift isolation

        if not self.api_key:
            raise MissingAPIKeyError(
                f"{self.provider}: no API key resolved for base_url {self.base_url!r}"
            )
        return AsyncOpenAI(
            api_key=self.api_key,
            base_url=self.base_url,
            timeout=self.timeout_sec,
        )

    # -- discovery ---------------------------------------------------------

    async def _probe(self) -> Any:
        return await self.client.models.list()

    async def list_models(self) -> list[ModelInfo]:
        page = await self.client.models.list()
        return [ModelInfo(id=str(model.id)) for model in page.data]

    # -- model-family helpers ----------------------------------------------

    @staticmethod
    def uses_max_completion_tokens(model: str) -> bool:
        """Newer OpenAI models require ``max_completion_tokens`` (plan SP-02 item 3)."""
        return is_openai_reasoning_model(model)

    def _max_tokens_key(self, model: str) -> str:
        return "max_completion_tokens" if self.uses_max_completion_tokens(model) else "max_tokens"

    def _uses_responses_api(self, request: NormalizedRequest) -> bool:
        """Responses API only for thinking extraction on reasoning-family models.

        Attachments keep the request on Chat Completions (inline image/audio
        parts); DeepSeek never uses this path (reasoning_content instead).
        """
        return bool(
            request.include_thinking
            and not request.attachments
            and is_openai_reasoning_model(request.model)
        )

    # -- request building ----------------------------------------------------

    def _build_chat_messages(self, request: NormalizedRequest) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        if request.system_prompt:
            messages.append({"role": "system", "content": request.system_prompt})
        if request.attachments:
            parts: list[dict[str, Any]] = [{"type": "text", "text": request.prompt}]
            parts.extend(self._attachment_part(a) for a in request.attachments)
            messages.append({"role": "user", "content": parts})
        else:
            messages.append({"role": "user", "content": request.prompt})
        return messages

    def _attachment_part(self, attachment: Attachment) -> dict[str, Any]:
        """Convert one resolved attachment into a Chat Completions content part."""
        provider = self.provider
        caps = self.capabilities
        mime = (attachment.mime_type or "").lower()

        if attachment.source_type is SourceType.PATH:
            raise UnsupportedAttachmentError(
                provider,
                "path attachments must be read and resolved by the SP-03 file "
                f"pipeline before reaching the adapter (got {attachment.data!r})",
            )

        if attachment.source_type is SourceType.URL:
            if not caps.url_inputs:
                raise UnsupportedAttachmentError(
                    provider, f"URL inputs are not supported (mime={mime or 'unknown'})"
                )
            if not mime.startswith("image/"):
                raise UnsupportedAttachmentError(
                    provider,
                    f"only image URLs pass through; {mime or 'this mime'} must be "
                    "inlined as base64 (resolved upstream)",
                )
            return {"type": "image_url", "image_url": {"url": attachment.data}}

        # BASE64 source
        if mime.startswith("image/"):
            if not caps.vision:
                raise UnsupportedAttachmentError(
                    provider, f"vision is not enabled for this provider (mime={mime})"
                )
            return {
                "type": "image_url",
                "image_url": {"url": f"data:{mime};base64,{attachment.data}"},
            }
        if mime.startswith("audio/"):
            if not caps.audio:
                raise UnsupportedAttachmentError(
                    provider, f"audio inputs are not enabled for this provider (mime={mime})"
                )
            audio_format = _AUDIO_FORMATS.get(mime)
            if audio_format is None:
                raise UnsupportedAttachmentError(
                    provider,
                    f"audio format {mime!r} is not accepted upstream (only wav/mp3)",
                )
            return {
                "type": "input_audio",
                "input_audio": {"format": audio_format, "data": attachment.data},
            }
        raise UnsupportedAttachmentError(
            provider,
            f"{mime or 'unknown mime type'} cannot be inlined for {provider} "
            "(only images and wav/mp3 audio are supported by this adapter)",
        )

    def _build_chat_kwargs(
        self, request: NormalizedRequest, sanitized_params: dict[str, Any]
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "model": request.model,
            "messages": self._build_chat_messages(request),
        }
        for key in _CHAT_PASSTHROUGH:
            if key in sanitized_params:
                kwargs[key] = sanitized_params[key]
        if "max_tokens" in sanitized_params:
            kwargs[self._max_tokens_key(request.model)] = sanitized_params["max_tokens"]
        if "reasoning_effort" in sanitized_params:
            kwargs["reasoning_effort"] = sanitized_params["reasoning_effort"]
        if "response_format" in sanitized_params:
            kwargs["response_format"] = {"type": "json_object"}
        return kwargs

    def _build_responses_kwargs(
        self, request: NormalizedRequest, sanitized: SanitizedParameters, warnings: list[str]
    ) -> dict[str, Any]:
        params = sanitized.params
        kwargs: dict[str, Any] = {"model": request.model, "input": request.prompt}
        if request.system_prompt:
            kwargs["instructions"] = request.system_prompt
        reasoning: dict[str, Any] = {"summary": "auto"}
        if "reasoning_effort" in params:
            reasoning["effort"] = params["reasoning_effort"]
        kwargs["reasoning"] = reasoning
        if "max_tokens" in params:
            kwargs["max_output_tokens"] = params["max_tokens"]
        for key in ("temperature", "top_p"):
            if key in params:
                kwargs[key] = params[key]
        if "response_format" in params:
            kwargs["text"] = {"format": {"type": "json_object"}}
        for key in _RESPONSES_UNSUPPORTED:
            if key in params:
                warnings.append(f"{key} dropped (not supported by the openai responses API)")
        return kwargs

    # -- response parsing ------------------------------------------------------

    def _usage_from_openai(self, usage: Any) -> Usage:
        if usage is None:
            return Usage()
        details = getattr(usage, "completion_tokens_details", None)
        return Usage(
            input_tokens=int(getattr(usage, "prompt_tokens", 0) or 0),
            output_tokens=int(getattr(usage, "completion_tokens", 0) or 0),
            thinking_tokens=int(getattr(details, "reasoning_tokens", 0) or 0),
        )

    def _extract_reasoning(
        self, message: Any, text: str, include_thinking: bool
    ) -> tuple[str, list[ThinkingBlock]]:
        """Hook for reasoning traces inside a chat completion message.

        The stock OpenAI chat surface carries no reasoning text in SDK 3.x
        (summaries arrive via the Responses API path); subclasses override.
        """
        return text, []

    def _parse_chat(self, response: Any, include_thinking: bool) -> _ParsedContent:
        parsed = _ParsedContent(
            usage=self._usage_from_openai(getattr(response, "usage", None)),
            model_used=getattr(response, "model", None),
        )
        choices = getattr(response, "choices", None) or []
        if not choices:
            parsed.warnings.append("provider returned no choices")
            return parsed
        choice = choices[0]
        parsed.finish_reason = getattr(choice, "finish_reason", None)
        message = getattr(choice, "message", None)
        text = getattr(message, "content", None) or ""
        clean_text, thinking_blocks = self._extract_reasoning(
            message, text, include_thinking
        )
        if include_thinking:
            parsed.content.extend(thinking_blocks)
        if clean_text:
            parsed.content.append(TextBlock(text=clean_text))
        return parsed

    def _parse_responses(self, response: Any, include_thinking: bool) -> _ParsedContent:
        parsed = _ParsedContent(
            model_used=getattr(response, "model", None),
        )
        thinking_texts: list[str] = []
        for item in getattr(response, "output", None) or []:
            item_type = getattr(item, "type", None)
            if item_type == "reasoning" and include_thinking:
                for summary in getattr(item, "summary", None) or []:
                    summary_text = getattr(summary, "text", None)
                    if summary_text:
                        thinking_texts.append(summary_text)
            elif item_type == "message":
                for part in getattr(item, "content", None) or []:
                    part_text = getattr(part, "text", None)
                    if part_text:
                        parsed.content.append(TextBlock(text=part_text))
        if thinking_texts:
            parsed.content.insert(0, ThinkingBlock(text="\n\n".join(thinking_texts)))
        usage = getattr(response, "usage", None)
        if usage is not None:
            details = getattr(usage, "output_tokens_details", None)
            parsed.usage = Usage(
                input_tokens=int(getattr(usage, "input_tokens", 0) or 0),
                output_tokens=int(getattr(usage, "output_tokens", 0) or 0),
                thinking_tokens=int(getattr(details, "reasoning_tokens", 0) or 0),
            )
        incomplete = getattr(response, "incomplete_details", None)
        parsed.finish_reason = getattr(incomplete, "reason", None)
        return parsed

    # -- main entry point -------------------------------------------------------

    async def complete(self, request: NormalizedRequest) -> NormalizedResponse:
        started = time.perf_counter()
        try:
            sanitized = sanitize_parameters(
                provider=self.provider,
                flags=self.capabilities,
                model=request.model,
                params=request.parameters,
            )
            warnings: list[str] = list(sanitized.warnings)
            if self._uses_responses_api(request):
                kwargs = self._build_responses_kwargs(request, sanitized, warnings)
                response = await self.client.responses.create(**kwargs)
                parsed = self._parse_responses(response, request.include_thinking)
            else:
                kwargs = self._build_chat_kwargs(request, sanitized.params)
                response = await self.client.chat.completions.create(**kwargs)
                parsed = self._parse_chat(response, request.include_thinking)
            return NormalizedResponse(
                request_id=request.request_id,
                content=parsed.content,
                usage=parsed.usage,
                latency_ms=self.elapsed_ms(started),
                warnings=warnings + parsed.warnings,
                model_used=parsed.model_used or request.model,
                finish_reason=parsed.finish_reason,
            )
        except asyncio.CancelledError:
            raise  # cancellation must propagate (spec 6.4)
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderRequestError(self.provider, request.model, exc) from exc


class DeepSeekAdapter(OpenAIAdapter):
    """DeepSeek adapter: same wire protocol, reasoner-specific rules (spec 4.1).

    * ``base_url`` points at ``https://api.deepseek.com`` (profile connection),
    * thinking extraction reads ``message.reasoning_content`` when present and
      falls back to a ``< think>...</think>`` text parser,
    * reasoner models (``deepseek-reasoner``) drop temperature/top_p/penalties
      via the sanitization engine (R1 rules),
    * ``max_tokens`` stays ``max_tokens`` (no ``max_completion_tokens`` mapping),
    * text-only provider: attachments are rejected (use ``openai_compat`` for
      vision-capable custom endpoints).
    """

    _default_provider = Provider.DEEPSEEK
    default_capabilities = DEEPSEEK_CAPABILITIES

    def _max_tokens_key(self, model: str) -> str:  # type: ignore[unused-argument]
        return "max_tokens"

    def _uses_responses_api(self, request: NormalizedRequest) -> bool:  # type: ignore[unused-argument]
        return False

    def _extract_reasoning(
        self, message: Any, text: str, include_thinking: bool
    ) -> tuple[str, list[ThinkingBlock]]:
        if not include_thinking:
            return text, []
        reasoning = getattr(message, "reasoning_content", None)
        if reasoning:
            return text, [ThinkingBlock(text=str(reasoning))]
        match = _THINK_RE.search(text)
        if match:
            thinking = match.group(1).strip()
            answer = (text[: match.start()] + text[match.end() :]).strip()
            return answer, [ThinkingBlock(text=thinking)]
        return text, []
