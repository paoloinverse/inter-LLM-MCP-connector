"""Query orchestrator (SP-04, spec sections 3.1, 5 and 6.1).

The heart of the server: one ``query()`` call takes a kernel
``QuerySubagentRequest``, resolves the target profile, merges profile defaults
with per-call parameters, runs the SP-03 attachment pipeline (resolver + MIME
router), enforces the per-profile concurrency semaphore, calls the SP-02
adapter's ``complete()`` and persists any returned media through the SP-03
artifact sink. The result is a kernel ``QuerySubagentResponse`` whose metadata
always carries ``usage``, ``warnings`` and ``saved_files`` (spec 3.1).

Lifecycle and cancellation (spec 6.1)
------------------------------------
Every query registers itself in the :class:`~subagent_mcp.core.registry.RequestRegistry`
as ``queued`` (holding the tracked *work* ``asyncio.Task``), flips to
``running`` when the per-profile semaphore is acquired, and settles as
``completed`` / ``failed`` / ``cancelled``.

Two cancellation paths exist, and they differ on purpose (SP-08):

* **Client-side MCP cancellation** (``notifications/cancelled``) cancels the
  request handler task; ``query()`` sees its own task being cancelled, cancels
  the work task, waits for the adapter to unwind and re-raises
  ``CancelledError`` so the SDK drops the request as the MCP spec requires.
* **Operator cancellation** (Admin API ``POST /queries/{id}/cancel``, i.e. the
  GUI Cancel button) cancels only the work task. The handler keeps running and
  ``query()`` raises :class:`~subagent_mcp.core.errors.QueryCancelledError`, a
  normal orchestration error, so the MCP layer can return an ``is_error=True``
  tool result. Cancelling the handler task itself would make the SDK's modern
  streamable-HTTP writer index an empty result list (``IndexError``) and answer
  the client with a 500.

Non-blocking audit (spec 6.1)
-----------------------------
Synchronous disk I/O (profile store reads, keyring-backed adapter creation),
CPU-heavy base64/MIME work (router) and artifact decoding all run via
``asyncio.to_thread``; the event loop is never blocked. ``ArtifactSink`` and
the resolver perform their own thread offloading internally.

Sanitization note
-----------------
Parameter sanitization is the adapters' job (each ``complete()`` runs the SP-02
engine and reports adjustments in ``NormalizedResponse.warnings``), so the
orchestrator merges parameters but does not re-sanitize - warnings stay
single-sourced and never duplicated.
"""

from __future__ import annotations

import asyncio
import base64 as b64
import contextlib
import logging
import mimetypes
import time
import uuid
from collections.abc import Callable
from typing import Any

from ..providers.base import BaseProviderAdapter
from ..providers.registry import adapter_class_for, get_adapter
from ..schema import (
    Attachment,
    CapabilityFlags,
    ContentBlock,
    ListModelsResponse,
    ListProfilesResponse,
    MediaBlock,
    NormalizedRequest,
    ProfileConfig,
    ProfileSummary,
    QueryMetadata,
    QueryParameters,
    QuerySubagentRequest,
    QuerySubagentResponse,
    SavedFile,
    TextBlock,
    TransportKind,
)
from .artifacts import ArtifactSink
from .errors import NoActiveProfileError, QueryCancelledError
from .files import AttachmentResolver, FilePipelinePolicy
from .mimerouter import MIMERouter, RoutedBatch
from .registry import RequestRegistry
from .store import ProfileStore

logger = logging.getLogger(__name__)

#: Adapter factory seam: ``(profile) -> adapter``. Tests inject mocks here;
#: the default path builds (and caches) real adapters through the pool.
AdapterFactory = Callable[[ProfileConfig], BaseProviderAdapter]


def _dedupe(items: list[str]) -> list[str]:
    """Order-preserving de-duplication (warning lists stay deterministic)."""
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _extension_for(mime_type: str | None) -> str:
    ext = mimetypes.guess_extension((mime_type or "").lower()) or ""
    return ext if ext.startswith(".") else ".bin"


class QueryOrchestrator:
    """Runs ``query_subagent`` / ``list_profiles`` / ``list_models`` end to end."""

    def __init__(
        self,
        store: ProfileStore,
        *,
        pool: Any = None,
        secret_store: Any = None,
        adapter_factory: AdapterFactory | None = None,
        sink: ArtifactSink | None = None,
        registry: RequestRegistry | None = None,
        router: MIMERouter | None = None,
        downloader: Any = None,
        default_profile_id: str | None = None,
    ) -> None:
        self._store = store
        self._pool = pool
        self._secret_store = secret_store
        self._adapter_factory = adapter_factory
        self._sink = sink
        self._registry = registry or RequestRegistry()
        self._router = router or MIMERouter()
        self._downloader = downloader
        self._default_profile_id = default_profile_id
        self._semaphores: dict[str, asyncio.Semaphore] = {}
        # An explicitly injected sink (tests, embedding) is never rebuilt by
        # reload_file_io(); a lazily built one follows state.json.
        self._sink_overridden = sink is not None

    # -- public surface ---------------------------------------------------------

    @property
    def registry(self) -> RequestRegistry:
        """The lifecycle registry (SP-06 subscribes to it for SSE telemetry)."""
        return self._registry

    @property
    def default_profile_id(self) -> str | None:
        """Profile pinned by ``--stdio --profile`` / ``build_runtime`` (or ``None``)."""
        return self._default_profile_id

    # -- hot reload (SP-06 admin API) ----------------------------------------------

    async def reload_profile(
        self, profile_id: str, *, previous: ProfileConfig | None = None
    ) -> int:
        """Drop cached state for *profile_id* after its config changed.

        Profiles are re-read from the store for every query, so the only
        caches are the per-profile semaphore (``max_concurrency`` may have
        changed) and the adapter pool (the upstream client is keyed by
        connection + API key). Pass the *previous* profile snapshot so the
        pool can close clients built for the old connection; returns how many
        pooled adapters were evicted.

        In-flight queries keep their reference to an evicted adapter and are
        unaffected; new queries build a fresh adapter.
        """
        self._semaphores.pop(profile_id, None)
        if previous is None or self._pool is None:
            return 0
        evicted = await self._pool.evict(previous)
        if evicted:
            logger.info("hot reload: evicted %d pooled adapter(s) for %r", evicted, profile_id)
        return evicted

    async def reload_file_io(self) -> None:
        """Rebuild the artifact sink from ``state.json`` (File-I/O policy edit)."""
        if not self._sink_overridden:
            self._sink = None

    async def get_sink(self) -> ArtifactSink:
        """The artifact sink, lazily built from the store's file-I/O policy."""
        if self._sink is None:
            file_io = await asyncio.to_thread(self._store.get_file_io)
            policy = FilePipelinePolicy.from_file_io_policy(file_io)
            self._sink = ArtifactSink(output_dir=policy.output_dir)
        return self._sink

    async def query(
        self,
        request: QuerySubagentRequest,
        *,
        transport: TransportKind | None = None,
    ) -> QuerySubagentResponse:
        """Run one full query; registry tracks it from ``queued`` to settled.

        The pipeline runs in its own work task so the registry can cancel the
        upstream call without cancelling the MCP request handler (SP-08, see
        the module docstring).
        """
        request_id = uuid.uuid4().hex
        started = time.perf_counter()
        work_task = asyncio.create_task(self._execute(request, request_id, started))
        self._registry.register(
            request_id, profile_id=request.profile, transport=transport, task=work_task
        )
        # The prompt is known before anything can fail: record it immediately so
        # the GUI inspector has context even for a query that never reached an
        # adapter (missing profile, missing key, unsupported provider...).
        self._registry.update_detail(
            request_id, prompt=request.prompt, include_thinking=request.include_thinking
        )
        try:
            response = await asyncio.shield(work_task)
        except asyncio.CancelledError:
            handler_cancelled = _task_is_cancelling()
            await self._cancel_work(request_id, work_task)
            if handler_cancelled:
                raise
            raise QueryCancelledError(request_id) from None
        except Exception as exc:
            # Message is safe to surface: the error family never embeds secrets.
            self._registry.mark_failed(request_id, f"{type(exc).__name__}: {exc}")
            raise
        self._registry.mark_completed(
            request_id,
            usage=response.metadata.usage,
            latency_ms=response.metadata.latency_ms,
            model_used=response.metadata.model_used,
        )
        return response

    async def _cancel_work(self, request_id: str, work_task: asyncio.Task) -> None:
        """Cancel the tracked work task, wait for adapter cleanup, settle.

        ``asyncio.wait`` (rather than awaiting the task) keeps the work task's
        own ``CancelledError`` from replacing the one this handler is already
        handling; the registry then emits ``query_cancelled`` once the upstream
        call has actually unwound.
        """
        if not work_task.done():
            work_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait({work_task})
        if work_task.done() and not work_task.cancelled():
            # A race with a normal failure: retrieve it so asyncio does not log
            # "Task exception was never retrieved" for a cancelled handler.
            work_task.exception()
        self._registry.mark_cancelled(request_id)

    async def list_profiles(self) -> ListProfilesResponse:
        """All configured profiles + the active pointer (spec 3.1).

        Capabilities come from the provider's adapter preset (no client
        construction, so no API key is required to list).
        """
        state, profiles = await asyncio.gather(
            asyncio.to_thread(self._store.get_state),
            asyncio.to_thread(self._store.list_profiles),
        )
        # A CLI pin (`--stdio --profile <id>`) wins over the persisted pointer,
        # so list_profiles advertises the profile queries actually use.
        active = self._default_profile_id or state.active_profile_id
        summaries = [
            ProfileSummary(
                id=profile.id,
                name=profile.name,
                provider=profile.provider,
                model=profile.connection.model,
                active=profile.id == active,
                capabilities=adapter_class_for(profile.provider).default_capabilities,
            )
            for profile in profiles
        ]
        return ListProfilesResponse(active=active, profiles=summaries)

    async def list_models(self, profile_id: str | None = None) -> ListModelsResponse:
        """Live model listing from the target profile's provider endpoint."""
        profile = await self._resolve_profile(profile_id)
        adapter = await self._get_adapter(profile)
        models = await adapter.list_models()
        return ListModelsResponse(provider=adapter.provider, models=models)

    # -- pipeline internals ---------------------------------------------------------

    async def _execute(
        self, request: QuerySubagentRequest, request_id: str, started: float
    ) -> QuerySubagentResponse:
        warnings: list[str] = []
        profile = await self._resolve_profile(request.profile)
        self._registry.set_profile(request_id, profile.id)

        params, include_thinking, system_prompt = self._merge_policy(
            profile, request, warnings
        )
        # Inspector snapshot, part 1 (SP-07 Tab 4): the effective request is
        # recorded before the adapter is built, so a missing key or an
        # unreachable provider still shows parameters in the GUI.
        self._registry.update_detail(
            request_id,
            parameters=params.model_dump(mode="json", exclude_none=True),
            include_thinking=include_thinking,
            system_prompt=system_prompt,
        )

        adapter = await self._get_adapter(profile)
        caps = adapter.capabilities

        attachments: list[Attachment] = []
        prompt = request.prompt
        if request.attachments:
            batch = await self._route_attachments(request.attachments, caps)
            attachments = batch.attachments
            prompt = _splice_text(prompt, batch.text_blocks)

        # Inspector snapshot, part 2: the routed prompt and attachment summary
        # (routing can rewrite both, e.g. URL -> base64 or text spliced in).
        self._registry.update_detail(
            request_id,
            prompt=prompt,
            attachments=[
                {
                    "filename": item.filename,
                    "mime_type": item.mime_type,
                    "source_type": str(item.source_type),
                }
                for item in attachments
            ],
        )

        normalized = NormalizedRequest(
            request_id=request_id,
            model=profile.connection.model,
            prompt=prompt,
            system_prompt=system_prompt,
            attachments=attachments,
            parameters=params,
            include_thinking=include_thinking,
            profile_id=profile.id,
        )

        semaphore = self._semaphore_for(profile)
        async with semaphore:
            self._registry.mark_running(request_id)
            provider_response = await adapter.complete(normalized)

        content, saved_files = await self._collect_artifacts(request_id, provider_response.content)
        latency_ms = (time.perf_counter() - started) * 1000.0

        metadata = QueryMetadata(
            request_id=request_id,
            model_used=provider_response.model_used or profile.connection.model,
            profile=profile.id,
            usage=provider_response.usage,
            latency_ms=latency_ms,
            warnings=_dedupe([*provider_response.warnings, *warnings]),
            saved_files=saved_files,
        )
        # Response half of the inspector snapshot (thinking/final text/warnings).
        self._registry.update_detail(
            request_id,
            thinking=_join_blocks(content, "thinking"),
            final_text=_join_blocks(content, "text"),
            warnings=list(metadata.warnings),
            saved_files=[item.model_dump(mode="json") for item in metadata.saved_files],
        )
        return QuerySubagentResponse(content=content, metadata=metadata)

    async def _resolve_profile(self, profile_id: str | None) -> ProfileConfig:
        if profile_id:
            return await asyncio.to_thread(self._store.get_profile, profile_id)
        if self._default_profile_id:
            # `--stdio --profile <id>` pins every unpinned request (SP-05).
            return await asyncio.to_thread(self._store.get_profile, self._default_profile_id)
        state = await asyncio.to_thread(self._store.get_state)
        active = state.active_profile_id
        if not active:
            raise NoActiveProfileError()
        return await asyncio.to_thread(self._store.get_profile, active)

    async def _get_adapter(self, profile: ProfileConfig) -> BaseProviderAdapter:
        if self._adapter_factory is not None:
            return self._adapter_factory(profile)
        return await asyncio.to_thread(
            get_adapter, profile, secret_store=self._secret_store, pool=self._pool
        )

    def _merge_policy(
        self,
        profile: ProfileConfig,
        request: QuerySubagentRequest,
        warnings: list[str],
    ) -> tuple[QueryParameters, bool, str | None]:
        """Per-call parameters override profile defaults field by field."""
        call = request.parameters
        defaults = profile.defaults
        merged: dict[str, Any] = {}
        for name in QueryParameters.model_fields:
            value = getattr(call, name, None) if call is not None else None
            if value is None:
                value = getattr(defaults, name, None)
            merged[name] = value
        params = QueryParameters.model_validate(merged)

        default_thinking = profile.response_policy.include_thinking_default
        include_thinking = default_thinking
        if request.include_thinking is not None and request.include_thinking != default_thinking:
            if profile.response_policy.allow_client_override:
                include_thinking = request.include_thinking
            else:
                warnings.append(
                    "include_thinking override ignored: profile "
                    "response_policy.allow_client_override is false."
                )

        system_prompt = (
            request.system_prompt
            if request.system_prompt is not None
            else defaults.system_prompt
        )
        return params, include_thinking, system_prompt

    async def _route_attachments(
        self, attachments: list[Attachment], caps: CapabilityFlags
    ) -> RoutedBatch:
        """SP-03 pipeline: resolve (IO) then route (CPU) - both off the loop."""
        file_io = await asyncio.to_thread(self._store.get_file_io)
        policy = FilePipelinePolicy.from_file_io_policy(file_io)
        resolver = AttachmentResolver(
            policy, capabilities=caps, downloader=self._downloader
        )
        resolved = await resolver.resolve_all(attachments)
        return await asyncio.to_thread(self._router.route_all, resolved, caps)

    async def _collect_artifacts(
        self, request_id: str, blocks: list[ContentBlock]
    ) -> tuple[list[ContentBlock], list[SavedFile]]:
        """Persist returned media via the sink (spec 5.3).

        Under the inline threshold the block keeps its base64 payload (and the
        MCP layer renders ``ImageContent`` / base64 ``EmbeddedResource``);
        above it the payload is dropped (``data=None``), so tool responses
        never bloat with huge payloads (spec 3.2). Either way ``url`` and
        ``filename`` carry the saved ``subagent://outputs/...`` resource URI
        and on-disk name for the MCP layer and metadata consumers.
        """
        if not blocks:
            return [], []
        sink = await self.get_sink()
        content: list[ContentBlock] = []
        saved: list[SavedFile] = []
        index = 0
        for block in blocks:
            if block.type != "media" or not block.data:
                content.append(block)
                continue
            index += 1
            raw = await asyncio.to_thread(b64.b64decode, block.data)
            filename = block.filename or f"artifact-{index}{_extension_for(block.mime_type)}"
            record = await sink.save(request_id, filename, raw, block.mime_type)
            saved.append(record.saved)
            content.append(
                MediaBlock(
                    mime_type=block.mime_type,
                    data=record.inline.data if record.inline is not None else None,
                    url=record.saved.uri,
                    filename=record.saved.filename,
                )
            )
        return content, saved

    def _semaphore_for(self, profile: ProfileConfig) -> asyncio.Semaphore:
        semaphore = self._semaphores.get(profile.id)
        if semaphore is None:
            semaphore = asyncio.Semaphore(max(1, profile.connection.max_concurrency))
            self._semaphores[profile.id] = semaphore
        return semaphore


def _task_is_cancelling() -> bool:
    """True when the *current* task received ``cancel()`` (not a child).

    ``Task.cancelling()`` counts explicit ``cancel()`` calls on this task;
    a ``CancelledError`` propagated from an awaited child does not increment
    it, which is exactly how operator cancellation is told apart from a
    client-side MCP cancellation of the request handler.
    """
    current = asyncio.current_task()
    return current is not None and current.cancelling() > 0


def _join_blocks(blocks: list[ContentBlock], kind: str) -> str | None:
    """Concatenate text of one block kind (``thinking`` / ``text``); ``None`` if none."""
    parts = [block.text for block in blocks if block.type == kind]
    joined = "\n\n".join(part for part in parts if part)
    return joined or None


def _splice_text(prompt: str, text_blocks: list[TextBlock]) -> str:
    """Append routed text attachments to the prompt (deterministic headers).

    The MIME router already formats plain-text/code/JSON attachments as
    ``TextBlock``s with filename headers; the orchestrator splices them after
    the user prompt so the provider sees one coherent user turn.
    """
    if not text_blocks:
        return prompt
    joined = "\n\n".join(block.text for block in text_blocks)
    return f"{prompt}\n\n{joined}" if prompt else joined


__all__ = ["QueryOrchestrator", "AdapterFactory"]
