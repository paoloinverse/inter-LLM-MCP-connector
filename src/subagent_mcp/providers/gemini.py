"""Google Gemini adapter (SP-02, spec section 4.1).

SDK surface facts this adapter is written against (google-genai 3.9, verified
by introspection before coding):

* async surface is ``client.aio``: ``models.list()`` (async-iterable pager),
  ``models.generate_content(model=..., contents=..., config=...)``,
  ``files.upload()``; ``client.aio.aclose()`` closes pooled transports,
* thinking: ``types.ThinkingConfig(include_thoughts, thinking_budget,
  thinking_level)`` with ``ThinkingLevel`` MINIMAL/LOW/MEDIUM/HIGH/XHIGH;
  reasoning traces arrive as ``Part.thought == True``,
* token accounting: ``usage_metadata.candidates_token_count`` feeds
  ``Usage.output_tokens`` (``prompt_token_count`` input, ``thoughts_token_count``
  thinking),
* ``max_tokens`` maps to ``GenerateContentConfig.max_output_tokens``
  (``HttpOptions.timeout`` is ``Optional[int]`` in **milliseconds**, so the
  profile timeout in seconds is multiplied by 1000 - the API rejects any
  deadline below 10 s),
* Files API: ``upload_file()`` / ``get_file()`` / ``delete_file()`` are thin
  SDK wrappers; SP-03's ``providers.gemini_files.GeminiFileLifecycle``
  orchestrates upload -> poll-ACTIVE -> infer -> cleanup on top of them
  (spec 5.2).

The SDK import is isolated inside :meth:`GeminiAdapter._build_client`.
"""

from __future__ import annotations

import asyncio
import base64 as b64
import math
import mimetypes
import time
from typing import Any

from ..schema import (
    Attachment,
    CapabilityFlags,
    ModelInfo,
    NormalizedRequest,
    NormalizedResponse,
    Provider,
    ReasoningEffort,
    SourceType,
    TextBlock,
    ThinkingBlock,
    Usage,
)
from .base import GEMINI_CAPABILITIES, BaseProviderAdapter
from .errors import (
    MissingAPIKeyError,
    ProviderError,
    ProviderRequestError,
    UnsupportedAttachmentError,
)
from .gemini_files import GeminiFileLifecycle, GeminiFileSpec, build_file_part
from .sanitize import sanitize_parameters

#: Per-file raw-byte threshold above which media attachments go through the
#: Gemini Files API (upload -> poll ACTIVE -> ``file_data`` reference ->
#: cleanup, spec 5.2) instead of inline base64. Gemini's inline request limit
#: is ~20 MB total; 4 MiB per file keeps headroom for several attachments.
#: Tests and unusual deployments may override the instance attribute
#: ``files_api_min_bytes``.
FILES_API_MIN_BYTES = 4 * 1024 * 1024

#: Kernel reasoning effort -> Gemini ``ThinkingLevel`` (MINIMAL/XHIGH have no
#: kernel counterpart in v1 and are never produced here).
_EFFORT_TO_THINKING_LEVEL = {
    ReasoningEffort.LOW: "LOW",
    ReasoningEffort.MEDIUM: "MEDIUM",
    ReasoningEffort.HIGH: "HIGH",
}


class GeminiAdapter(BaseProviderAdapter):
    """Adapter for Google Gemini via ``google.genai.Client.aio``."""

    _default_provider = Provider.GEMINI
    default_capabilities = GEMINI_CAPABILITIES

    #: Media attachments whose decoded size exceeds this go through the
    #: Files API lifecycle instead of inline base64 (spec 5.2).
    files_api_min_bytes: int = FILES_API_MIN_BYTES

    def _build_client(self) -> Any:
        from google import genai  # local import: SDK-drift isolation
        from google.genai import types as gt

        if not self.api_key:
            raise MissingAPIKeyError(
                f"{self.provider}: no API key resolved for base_url {self.base_url!r}"
            )
        return genai.Client(
            api_key=self.api_key,
            http_options=gt.HttpOptions(
                # HttpOptions.timeout is in MILLISECONDS (google-genai 3.x);
                # passing seconds made every call a 300 ms deadline, which the
                # API rejects ("deadline 1s is too short", minimum 10 s).
                timeout=max(10_000, math.ceil(self.timeout_sec * 1000)),
                base_url=self.base_url,
            ),
        )

    async def aclose(self) -> None:
        """Close the async client surface (owned clients only)."""
        if self._client is not None and self._owns_client:
            await self._client.aio.aclose()

    # -- discovery ---------------------------------------------------------

    async def _probe(self) -> Any:
        return await self.client.aio.models.list()

    async def list_models(self) -> list[ModelInfo]:
        pager = await self.client.aio.models.list()  # coroutine -> AsyncPager
        models: list[ModelInfo] = []
        async for model in pager:
            models.append(self._model_info(model))
        return models

    @staticmethod
    def _model_info(model: Any) -> ModelInfo:
        """Map an SDK ``Model`` row; ids keep the bare name (``models/`` stripped)."""
        name = str(getattr(model, "name", "") or "")
        model_id = name[len("models/"):] if name.startswith("models/") else name
        derived: CapabilityFlags | None = None
        if getattr(model, "thinking", None) is not None:
            derived = CapabilityFlags(
                thinking_control=bool(model.thinking),
                thinking_budget=bool(model.thinking),
            )
        return ModelInfo(
            id=model_id or name,
            display_name=getattr(model, "display_name", None),
            context_length=getattr(model, "input_token_limit", None),
            capabilities=derived,
        )

    # -- Files API primitives (SP-03 lifecycle consumes these) ------------------

    async def upload_file(self, *, filename: str, data: bytes, mime_type: str) -> Any:
        """Upload bytes via the Gemini Files API (spec section 5.2).

        Returns the SDK ``File`` record (``name``/``uri``/``state``/
        ``size_bytes``). Polling to ``ACTIVE``, inference and ``finally``
        cleanup are orchestrated by
        :class:`subagent_mcp.providers.gemini_files.GeminiFileLifecycle`.
        """
        import io

        from google.genai import types as gt  # local import: SDK-drift isolation

        stream = io.BytesIO(data)
        stream.name = filename  # SDK display-name fallback; harmless if ignored
        return await self.client.aio.files.upload(
            file=stream,
            config=gt.UploadFileConfig(mime_type=mime_type, display_name=filename),
        )

    async def get_file(self, name: str) -> Any:
        """Fetch a remote Files API record (status polling during upload)."""
        return await self.client.aio.files.get(name=name)

    async def delete_file(self, name: str) -> Any:
        """Delete a remote Files API record (cleanup after inference)."""
        return await self.client.aio.files.delete(name=name)

    # -- request building ----------------------------------------------------

    def _validated_attachment(self, attachment: Attachment) -> tuple[str, bytes]:
        """Validate one attachment; returns ``(mime_type, raw_bytes)``.

        Source-type, native-MIME and capability gates run in the historical
        order (path -> url -> native -> capability -> base64) so error messages
        stay stable across the SP-02/SP-04 refactor.
        """
        provider = self.provider
        caps = self.capabilities
        mime = (attachment.mime_type or "").lower()
        inline_allowed = (
            mime.startswith("image/")
            or mime.startswith("audio/")
            or mime.startswith("video/")
            or mime == "application/pdf"
        )
        if mime.startswith("image/"):
            capability_enabled = caps.vision
        elif mime.startswith("audio/"):
            capability_enabled = caps.audio
        elif mime.startswith("video/"):
            capability_enabled = caps.video
        elif mime == "application/pdf":
            capability_enabled = caps.pdf
        else:
            capability_enabled = False

        if attachment.source_type is SourceType.PATH:
            raise UnsupportedAttachmentError(
                provider,
                "path attachments must be read (and handed to the SP-03 Gemini "
                f"Files lifecycle) before reaching the adapter (got {attachment.data!r})",
            )
        if attachment.source_type is SourceType.URL:
            raise UnsupportedAttachmentError(
                provider,
                "URL inputs go through the Gemini Files API (SP-03 lifecycle); "
                "the router already delivers bytes for url_inputs=False profiles",
            )
        if not inline_allowed:
            raise UnsupportedAttachmentError(
                provider, f"{mime or 'unknown mime type'} is not a native Gemini input"
            )
        if not capability_enabled:
            raise UnsupportedAttachmentError(
                provider, f"{mime} inputs are not enabled for this adapter (mime={mime})"
            )
        try:
            raw = b64.b64decode(attachment.data, validate=True)
        except Exception as exc:
            raise UnsupportedAttachmentError(
                provider, f"attachment {attachment.filename or '<unnamed>'} is not valid base64"
            ) from exc
        return mime, raw

    def _build_request_parts(
        self, request: NormalizedRequest
    ) -> tuple[list[Any], list[tuple[str, Any]]]:
        """Split attachments into content slots (spec 5.2).

        Returns ``(prefix_parts, slots)`` where each slot is ``("inline", Part)``
        or ``("file", GeminiFileSpec)``. Media larger than
        ``files_api_min_bytes`` becomes a Files API spec (uploaded, polled to
        ACTIVE and referenced via ``build_file_part`` inside
        :class:`GeminiFileLifecycle`); everything else stays inline base64.
        """
        from google.genai import types as gt  # local import: SDK-drift isolation

        prefix: list[Any] = [gt.Part(text=request.prompt)]
        slots: list[tuple[str, Any]] = []
        use_files_api = bool(self.capabilities.files_api)
        for index, attachment in enumerate(request.attachments):
            mime, raw = self._validated_attachment(attachment)
            if use_files_api and len(raw) > self.files_api_min_bytes:
                ext = mimetypes.guess_extension(mime) or ".bin"
                filename = attachment.filename or f"attachment-{index + 1}{ext}"
                slots.append(
                    ("file", GeminiFileSpec(filename=filename, data=raw, mime_type=mime))
                )
            else:
                slots.append(("inline", gt.Part(inline_data=gt.Blob(mime_type=mime, data=raw))))
        return prefix, slots

    def _build_config(
        self, request: NormalizedRequest, params: dict[str, Any]
    ) -> Any:
        from google.genai import types as gt

        config_kwargs: dict[str, Any] = {}
        if request.system_prompt:
            config_kwargs["system_instruction"] = request.system_prompt
        for key in (
            "temperature",
            "top_p",
            "top_k",
            "frequency_penalty",
            "presence_penalty",
            "seed",
        ):
            if key in params:
                config_kwargs[key] = params[key]
        if "max_tokens" in params:
            config_kwargs["max_output_tokens"] = params["max_tokens"]
        if "stop" in params:
            config_kwargs["stop_sequences"] = params["stop"]
        if params.get("response_format") is not None:
            # Engine already downgraded json_schema -> json_object (kernel v1
            # carries no schema payload).
            config_kwargs["response_mime_type"] = "application/json"

        thinking_budget = params.get("thinking_budget")
        effort = params.get("reasoning_effort")
        if request.include_thinking or thinking_budget is not None or effort is not None:
            thinking_kwargs: dict[str, Any] = {}
            if request.include_thinking:
                thinking_kwargs["include_thoughts"] = True
            if thinking_budget is not None:
                thinking_kwargs["thinking_budget"] = thinking_budget
            if effort is not None:
                thinking_kwargs["thinking_level"] = gt.ThinkingLevel[
                    _EFFORT_TO_THINKING_LEVEL[effort]
                ]
            config_kwargs["thinking_config"] = gt.ThinkingConfig(**thinking_kwargs)
        return gt.GenerateContentConfig(**config_kwargs)

    # -- response parsing ------------------------------------------------------

    def _parse_response(
        self, response: Any, include_thinking: bool
    ) -> tuple[list[Any], list[str], Usage, str | None, str | None]:
        blocks: list[Any] = []
        warnings: list[str] = []
        candidates = getattr(response, "candidates", None) or []
        finish_reason: str | None = None
        if not candidates:
            warnings.append("provider returned no candidates")
        else:
            candidate = candidates[0]
            reason = getattr(candidate, "finish_reason", None)
            if reason is not None:
                finish_reason = str(getattr(reason, "name", reason))
            for part in getattr(getattr(candidate, "content", None), "parts", None) or []:
                text = getattr(part, "text", None)
                if not text:
                    continue
                if getattr(part, "thought", False):
                    if include_thinking:
                        blocks.append(ThinkingBlock(text=str(text)))
                else:
                    blocks.append(TextBlock(text=str(text)))

        usage = Usage()
        metadata = getattr(response, "usage_metadata", None)
        if metadata is not None:
            # The real field is ``candidates_token_count`` (google-genai 3.x);
            # ``response_token_count`` never exists, so reading it reported
            # output_tokens=0 for every live Gemini call.
            output_tokens = getattr(metadata, "candidates_token_count", None)
            if output_tokens is None:  # tolerated older/renamed field
                output_tokens = getattr(metadata, "response_token_count", 0)
            usage = Usage(
                input_tokens=int(getattr(metadata, "prompt_token_count", 0) or 0),
                output_tokens=int(output_tokens or 0),
                thinking_tokens=int(getattr(metadata, "thoughts_token_count", 0) or 0),
            )
        model_used = getattr(response, "model_version", None)
        return blocks, warnings, usage, finish_reason, model_used

    # -- main entry point ---------------------------------------------------------

    async def complete(self, request: NormalizedRequest) -> NormalizedResponse:
        from google.genai import types as gt  # local import: SDK-drift isolation

        started = time.perf_counter()
        try:
            sanitized = sanitize_parameters(
                provider=self.provider,
                flags=self.capabilities,
                model=request.model,
                params=request.parameters,
            )
            warnings: list[str] = list(sanitized.warnings)
            prefix_parts, slots = self._build_request_parts(request)
            file_specs = [payload for kind, payload in slots if kind == "file"]
            config = self._build_config(request, sanitized.params)

            async def infer(remote_files: list[Any]) -> Any:
                """Build final parts (uploaded files referenced by URI) and call."""
                parts = list(prefix_parts)
                file_iter = iter(build_file_part(remote) for remote in remote_files)
                for kind, payload in slots:
                    parts.append(next(file_iter) if kind == "file" else payload)
                response = await self.client.aio.models.generate_content(
                    model=request.model,
                    contents=[gt.Content(role="user", parts=parts)],
                    config=config,
                )
                return self._parse_response(response, request.include_thinking)

            if file_specs:
                # Large media: upload -> poll ACTIVE -> infer -> cleanup (spec 5.2).
                lifecycle = GeminiFileLifecycle(self)
                blocks, parse_warnings, usage, finish_reason, model_used = (
                    await lifecycle.run(file_specs, infer)
                )
            else:
                blocks, parse_warnings, usage, finish_reason, model_used = await infer([])
            warnings += parse_warnings
            return NormalizedResponse(
                request_id=request.request_id,
                content=blocks,
                usage=usage,
                latency_ms=self.elapsed_ms(started),
                warnings=warnings + parse_warnings,
                model_used=model_used or request.model,
                finish_reason=finish_reason,
            )
        except asyncio.CancelledError:
            raise  # cancellation must propagate (spec 6.4)
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderRequestError(self.provider, request.model, exc) from exc
