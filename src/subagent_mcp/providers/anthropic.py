"""Anthropic (Claude) adapter (SP-02, spec section 4.1).

SDK surface facts this adapter is written against (anthropic 2.20, verified by
introspection before coding):

* the messages API carries **no** ``temperature``/``top_p``/``top_k``/``seed``/
  penalties - the sanitization engine strips them with deterministic warnings
  (the plan's "set temperature=1 when thinking is enabled" is N/A on this SDK),
* thinking: ``thinking={"type": "enabled", "budget_tokens": N}``; responses
  carry ``ThinkingBlock`` (``thinking`` + ``signature``) and possibly
  ``RedactedThinkingBlock``,
* reasoning effort: ``output_config={"effort": "low"|"medium"|"high"|...}``,
* structured output requires a JSON schema (``JSONOutputFormatParam``), which
  kernel v1 does not carry -> ``response_format`` is dropped with a warning,
* images accept ``source={"type": "base64"|"url"}``; PDFs are base64-only
  ``document`` blocks,
* model listing: ``client.models.list()`` (awaitable + async-iterable
  paginator) with rich ``ModelInfo.capabilities`` mapped to ``CapabilityFlags``.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from ..schema import (
    Attachment,
    CapabilityFlags,
    ModelInfo,
    NormalizedRequest,
    NormalizedResponse,
    Provider,
    SourceType,
    TextBlock,
    ThinkingBlock,
    Usage,
)
from .base import ANTHROPIC_CAPABILITIES, BaseProviderAdapter
from .errors import (
    MissingAPIKeyError,
    ProviderError,
    ProviderRequestError,
    UnsupportedAttachmentError,
)
from .sanitize import sanitize_parameters

#: The messages API requires ``max_tokens``; when the request omits it we apply
#: this default and record a warning (non-fatal adjustment, spec section 4.2).
DEFAULT_MAX_TOKENS = 4096

#: Budget used when thinking is requested without an explicit ``thinking_budget``.
DEFAULT_THINKING_BUDGET = 4096


def _supported(capabilities: Any, field_name: str) -> bool:
    """Read ``ModelCapabilities.<field>.supported`` defensively."""
    value = getattr(capabilities, field_name, None)
    return bool(getattr(value, "supported", False))


class AnthropicAdapter(BaseProviderAdapter):
    """Adapter for Anthropic Claude models via ``AsyncAnthropic``."""

    _default_provider = Provider.ANTHROPIC
    default_capabilities = ANTHROPIC_CAPABILITIES

    def _build_client(self) -> Any:
        from anthropic import AsyncAnthropic  # local import: SDK-drift isolation

        if not self.api_key:
            raise MissingAPIKeyError(
                f"{self.provider}: no API key resolved for base_url {self.base_url!r}"
            )
        return AsyncAnthropic(
            api_key=self.api_key,
            base_url=self.base_url,
            timeout=self.timeout_sec,
        )

    # -- discovery ---------------------------------------------------------

    async def _probe(self) -> Any:
        return await self.client.models.list()

    async def list_models(self) -> list[ModelInfo]:
        models: list[ModelInfo] = []
        async for model in self.client.models.list():
            models.append(self._model_info(model))
        return models

    @staticmethod
    def _model_info(model: Any) -> ModelInfo:
        """Map an SDK ``ModelInfo`` row, deriving kernel ``CapabilityFlags``."""
        caps = getattr(model, "capabilities", None)
        derived: CapabilityFlags | None = None
        if caps is not None:
            derived = CapabilityFlags(
                vision=_supported(caps, "image_input"),
                pdf=_supported(caps, "pdf_input"),
                thinking_control=_supported(caps, "thinking"),
                thinking_budget=_supported(caps, "thinking"),
                reasoning_effort=_supported(caps, "effort"),
                structured_output=_supported(caps, "structured_outputs"),
            )
        return ModelInfo(
            id=str(model.id),
            display_name=getattr(model, "display_name", None),
            context_length=getattr(model, "max_input_tokens", None),
            capabilities=derived,
        )

    # -- request building ----------------------------------------------------

    def _attachment_blocks(self, attachment: Attachment) -> dict[str, Any]:
        provider = self.provider
        caps = self.capabilities
        mime = (attachment.mime_type or "").lower()

        if attachment.source_type is SourceType.PATH:
            raise UnsupportedAttachmentError(
                provider,
                "path attachments must be read and resolved by the SP-03 file "
                f"pipeline before reaching the adapter (got {attachment.data!r})",
            )

        if attachment.source_type is SourceType.BASE64:
            if mime.startswith("image/"):
                if not caps.vision:
                    raise UnsupportedAttachmentError(
                        provider, f"vision is not enabled for this provider (mime={mime})"
                    )
                return {
                    "type": "image",
                    "source": {"type": "base64", "media_type": mime, "data": attachment.data},
                }
            if mime == "application/pdf":
                if not caps.pdf:
                    raise UnsupportedAttachmentError(
                        provider, "pdf inputs are not enabled for this provider"
                    )
                return {
                    "type": "document",
                    "source": {
                        "type": "base64",
                        "media_type": "application/pdf",
                        "data": attachment.data,
                    },
                }
            raise UnsupportedAttachmentError(
                provider,
                f"{mime or 'unknown mime type'} is not a natively supported Anthropic "
                "input (images and application/pdf only)",
            )

        # URL source: images only (URLImageSourceParam has no media_type).
        if mime.startswith("image/"):
            if not caps.url_inputs:
                raise UnsupportedAttachmentError(
                    provider, f"URL image inputs are not enabled (mime={mime})"
                )
            return {"type": "image", "source": {"type": "url", "url": attachment.data}}
        raise UnsupportedAttachmentError(
            provider,
            f"URL inputs are only supported for images by Anthropic (mime={mime or 'unknown'})",
        )

    def _build_messages(self, request: NormalizedRequest) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = [{"type": "text", "text": request.prompt}]
        if request.attachments:
            blocks.extend(self._attachment_blocks(a) for a in request.attachments)
        user_content: str | list[dict[str, Any]] = (
            request.prompt if not request.attachments else blocks
        )
        return [{"role": "user", "content": user_content}]

    def _build_create_kwargs(
        self, request: NormalizedRequest, sanitized_params: dict[str, Any], warnings: list[str]
    ) -> dict[str, Any]:
        params = sanitized_params
        kwargs: dict[str, Any] = {
            "model": request.model,
            "messages": self._build_messages(request),
        }
        if request.system_prompt:
            kwargs["system"] = request.system_prompt

        thinking_budget = params.get("thinking_budget")
        thinking_enabled = request.include_thinking or thinking_budget is not None

        max_tokens = params.get("max_tokens")
        if max_tokens is None:
            # The messages API requires max_tokens, and thinking requires
            # budget_tokens < max_tokens (SP-08: the plain 4096 default would
            # equal the default budget and be rejected upstream).
            max_tokens = (
                DEFAULT_MAX_TOKENS + DEFAULT_THINKING_BUDGET
                if thinking_enabled
                else DEFAULT_MAX_TOKENS
            )
            warnings.append(
                f"max_tokens defaulted to {max_tokens} for anthropic "
                "(required by the messages API)"
            )
        kwargs["max_tokens"] = max_tokens

        if "stop" in params:
            kwargs["stop_sequences"] = params["stop"]

        if thinking_enabled:
            if thinking_budget is None:
                thinking_budget = DEFAULT_THINKING_BUDGET
                warnings.append(
                    f"thinking_budget defaulted to {DEFAULT_THINKING_BUDGET} for anthropic "
                    "thinking (budget_tokens is required when thinking is enabled)"
                )
            if max_tokens <= 1024:
                raise ProviderError(
                    "anthropic: thinking requires max_tokens above 1024 "
                    f"(got max_tokens={max_tokens}); raise max_tokens or disable "
                    "include_thinking."
                )
            if thinking_budget >= max_tokens:
                adjusted = max(1024, max_tokens - 1024)
                warnings.append(
                    f"thinking_budget {thinking_budget} reduced to {adjusted} for anthropic "
                    f"(budget_tokens must stay below max_tokens={max_tokens})"
                )
                thinking_budget = adjusted
            kwargs["thinking"] = {"type": "enabled", "budget_tokens": thinking_budget}

        if "reasoning_effort" in params:
            kwargs["output_config"] = {"effort": params["reasoning_effort"]}
        return kwargs

    # -- response parsing ------------------------------------------------------

    def _parse_message(self, message: Any, include_thinking: bool) -> tuple[list[Any], list[str]]:
        blocks: list[Any] = []
        warnings: list[str] = []
        for block in getattr(message, "content", None) or []:
            block_type = getattr(block, "type", None)
            if block_type == "thinking":
                if include_thinking:
                    text = getattr(block, "thinking", None)
                    if text:
                        blocks.append(ThinkingBlock(text=str(text)))
            elif block_type == "text":
                text = getattr(block, "text", None)
                if text:
                    blocks.append(TextBlock(text=str(text)))
            elif block_type == "redacted_thinking":
                warnings.append("redacted thinking block omitted (provider-side redaction)")
        return blocks, warnings

    @staticmethod
    def _parse_usage(usage: Any) -> Usage:
        if usage is None:
            return Usage()
        details = getattr(usage, "output_tokens_details", None)
        return Usage(
            input_tokens=int(getattr(usage, "input_tokens", 0) or 0),
            output_tokens=int(getattr(usage, "output_tokens", 0) or 0),
            thinking_tokens=int(getattr(details, "thinking_tokens", 0) or 0),
        )

    # -- main entry point ---------------------------------------------------------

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
            kwargs = self._build_create_kwargs(request, sanitized.params, warnings)
            message = await self.client.messages.create(**kwargs)
            blocks, parse_warnings = self._parse_message(message, request.include_thinking)
            return NormalizedResponse(
                request_id=request.request_id,
                content=blocks,
                usage=self._parse_usage(getattr(message, "usage", None)),
                latency_ms=self.elapsed_ms(started),
                warnings=warnings + parse_warnings,
                model_used=getattr(message, "model", None) or request.model,
                finish_reason=getattr(message, "stop_reason", None),
            )
        except asyncio.CancelledError:
            raise  # cancellation must propagate (spec 6.4)
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderRequestError(self.provider, request.model, exc) from exc
