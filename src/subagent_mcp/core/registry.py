"""Request registry: the single source of truth for query lifecycle (SP-04).

Spec 6.1: every MCP tool call executes as an independent ``asyncio`` task and
client-side MCP cancellations must immediately cancel the corresponding task
and abort the upstream HTTP request. The registry maps
``request_id -> {task, profile, transport, status, started_at, usage, ...}``
so transports (SP-04/SP-05) and the admin API (SP-06) share one view:

* the orchestrator registers a record when a query starts (status
  ``queued``), flips it to ``running`` when the per-profile semaphore is
  acquired, and settles it as ``completed`` / ``failed`` / ``cancelled``;
* ``RequestRegistry.cancel(request_id)`` looks up the tracked task and calls
  ``task.cancel()`` - the ``CancelledError`` then propagates through the
  orchestrator into the adapter and aborts the upstream call. Since SP-08 the
  tracked task is the orchestrator's *work* task, not the MCP request handler,
  so an operator cancel leaves the handler alive to answer with an is_error
  tool result;
* event hooks (``subscribe``) emit ``started`` / ``completed`` / ``failed`` /
  ``cancelled`` so SP-06's SSE telemetry can observe the stream without the
  orchestrator knowing anything about it.

Records are kept for process lifetime; once more than ``max_settled_records``
*settled* records exist, the oldest settled ones are evicted (FIFO) so a
long-running daemon does not grow unbounded. Active (queued/running) records
are never evicted.

Registry mutations are synchronous and cheap; they are called from the event
loop only (single-threaded asyncio daemons), so no locking is needed.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from ..schema import TransportKind, Usage

logger = logging.getLogger(__name__)

#: Per-field cap for text kept in a :class:`QueryDetail` (inspector payloads).
DETAIL_TEXT_LIMIT = 16 * 1024


class RequestStatus(StrEnum):
    """Lifecycle states of one orchestrated query."""

    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


#: Statuses that will never change again.
SETTLED_STATUSES = frozenset(
    {RequestStatus.COMPLETED, RequestStatus.FAILED, RequestStatus.CANCELLED}
)


class RequestEventKind(StrEnum):
    """Kinds of lifecycle events broadcast to subscribers (SP-06 SSE)."""

    STARTED = "started"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass
class QueryDetail:
    """Inspector payload for one query (SP-07 Tab 4), filled progressively.

    The orchestrator records the effective (merged) request as soon as it is
    known and the response text once the adapter returns, so the GUI can show
    parameters even for a failed or cancelled call. Text fields are capped at
    :data:`DETAIL_TEXT_LIMIT` characters and ``truncated`` records that a cap
    engaged - the daemon never grows an unbounded transcript per query.
    """

    parameters: dict[str, Any] = field(default_factory=dict)
    include_thinking: bool | None = None
    prompt: str | None = None
    system_prompt: str | None = None
    attachments: list[dict[str, Any]] = field(default_factory=list)
    thinking: str | None = None
    final_text: str | None = None
    warnings: list[str] = field(default_factory=list)
    saved_files: list[dict[str, Any]] = field(default_factory=list)
    truncated: bool = False

    def as_dict(self) -> dict[str, Any]:
        """JSON-safe view for the admin API's query-detail payload."""
        return {
            "parameters": dict(self.parameters),
            "include_thinking": self.include_thinking,
            "prompt": self.prompt,
            "system_prompt": self.system_prompt,
            "attachments": list(self.attachments),
            "thinking": self.thinking,
            "final_text": self.final_text,
            "warnings": list(self.warnings),
            "saved_files": list(self.saved_files),
            "truncated": self.truncated,
        }


#: ``QueryDetail`` fields that hold free text (capped on write).
_DETAIL_TEXT_FIELDS = frozenset({"prompt", "system_prompt", "thinking", "final_text"})
#: Every writable ``QueryDetail`` field (``truncated`` is derived, not written).
_DETAIL_FIELDS = frozenset(QueryDetail.__dataclass_fields__) - {"truncated"}


def _cap_text(value: Any) -> tuple[str | None, bool]:
    """Coerce *value* to ``str | None``, capped at :data:`DETAIL_TEXT_LIMIT`."""
    if value is None:
        return None, False
    text = value if isinstance(value, str) else str(value)
    if len(text) <= DETAIL_TEXT_LIMIT:
        return text, False
    return text[:DETAIL_TEXT_LIMIT] + "\n\u2026[truncated]", True


@dataclass
class RequestRecord:
    """One tracked query. Mutated in place by the registry."""

    request_id: str
    profile_id: str | None = None
    transport: TransportKind | None = None
    status: RequestStatus = RequestStatus.QUEUED
    started_at: float = field(default_factory=time.time)
    ended_at: float | None = None
    task: asyncio.Task | None = None
    usage: Usage | None = None
    latency_ms: float | None = None
    model_used: str | None = None
    error: str | None = None
    detail: QueryDetail | None = None


@dataclass(frozen=True)
class RequestEvent:
    """Immutable snapshot handed to subscribers when a record settles."""

    kind: RequestEventKind
    record: RequestRecord


#: Subscriber callback: ``on_event(RequestEvent) -> None``. May be sync or
#: async; async callbacks are scheduled as fire-and-forget tasks.
RequestEventCallback = Callable[[RequestEvent], None] | Callable[[RequestEvent], object]


class RequestRegistry:
    """Tracks in-flight and recent queries; cancels tasks; emits events."""

    def __init__(self, *, max_settled_records: int = 512) -> None:
        self._records: dict[str, RequestRecord] = {}
        self._order: list[str] = []  # insertion order, for FIFO eviction
        self._subscribers: list[RequestEventCallback] = []
        self._max_settled = max(0, int(max_settled_records))

    # -- subscription ------------------------------------------------------------

    def subscribe(self, callback: RequestEventCallback) -> Callable[[], None]:
        """Register *callback*; returns an unsubscribe function.

        Callback exceptions are logged and swallowed - telemetry must never
        break the query pipeline.
        """
        self._subscribers.append(callback)

        def unsubscribe() -> None:
            with contextlib.suppress(ValueError):
                self._subscribers.remove(callback)

        return unsubscribe

    def _emit(self, kind: RequestEventKind, record: RequestRecord) -> None:
        event = RequestEvent(kind=kind, record=record)
        for callback in list(self._subscribers):
            try:
                result = callback(event)
                if asyncio.iscoroutine(result):
                    # Fire-and-forget: never let a slow subscriber block.
                    task = asyncio.ensure_future(result)
                    task.add_done_callback(_log_task_failure)
            except Exception:  # noqa: BLE001 - telemetry must not raise
                logger.exception("request registry subscriber failed")

    # -- lifecycle -----------------------------------------------------------------

    def register(
        self,
        request_id: str,
        *,
        profile_id: str | None = None,
        transport: TransportKind | None = None,
        task: asyncio.Task | None = None,
    ) -> RequestRecord:
        """Create a ``queued`` record and emit ``started``."""
        if task is None:
            try:
                task = asyncio.current_task()
            except RuntimeError:  # called outside a running loop (tests/CLI)
                task = None
        record = RequestRecord(
            request_id=request_id,
            profile_id=profile_id,
            transport=transport,
            task=task,
        )
        self._records[request_id] = record
        self._order.append(request_id)
        self._evict_settled()
        self._emit(RequestEventKind.STARTED, record)
        return record

    def get(self, request_id: str) -> RequestRecord | None:
        return self._records.get(request_id)

    def set_profile(self, request_id: str, profile_id: str) -> None:
        """Record the resolved profile once known (registration may precede it)."""
        record = self._records.get(request_id)
        if record is not None:
            record.profile_id = profile_id

    def update_detail(self, request_id: str, **fields: Any) -> QueryDetail | None:
        """Merge inspector fields into the record's :class:`QueryDetail`.

        Unknown field names are ignored (the detail schema is daemon-owned),
        text fields are capped and ``truncated`` is sticky once a cap engaged.
        """
        record = self._records.get(request_id)
        if record is None:
            return None
        detail = record.detail or QueryDetail()
        for name, value in fields.items():
            if name not in _DETAIL_FIELDS:
                continue
            if name in _DETAIL_TEXT_FIELDS:
                text, capped = _cap_text(value)
                setattr(detail, name, text)
                detail.truncated = detail.truncated or capped
            else:
                setattr(detail, name, value)
        record.detail = detail
        return detail

    def mark_running(self, request_id: str) -> None:
        record = self._records.get(request_id)
        if record is not None and record.status is RequestStatus.QUEUED:
            record.status = RequestStatus.RUNNING

    def mark_completed(
        self,
        request_id: str,
        *,
        usage: Usage | None = None,
        latency_ms: float | None = None,
        model_used: str | None = None,
    ) -> None:
        record = self._records.get(request_id)
        if record is None or record.status in SETTLED_STATUSES:
            return
        record.status = RequestStatus.COMPLETED
        record.ended_at = time.time()
        record.usage = usage
        record.latency_ms = latency_ms
        record.model_used = model_used
        self._evict_settled()
        self._emit(RequestEventKind.COMPLETED, record)

    def mark_failed(self, request_id: str, error: str) -> None:
        record = self._records.get(request_id)
        if record is None or record.status in SETTLED_STATUSES:
            return
        record.status = RequestStatus.FAILED
        record.ended_at = time.time()
        record.error = error
        self._evict_settled()
        self._emit(RequestEventKind.FAILED, record)

    def mark_cancelled(self, request_id: str) -> None:
        record = self._records.get(request_id)
        if record is None or record.status in SETTLED_STATUSES:
            return
        record.status = RequestStatus.CANCELLED
        record.ended_at = time.time()
        self._evict_settled()
        self._emit(RequestEventKind.CANCELLED, record)

    # -- cancellation ----------------------------------------------------------------

    def cancel(self, request_id: str) -> bool:
        """Cancel the tracked work task of an unsettled request; ``True`` if signalled.

        The ``CancelledError`` raised inside the work task propagates through
        the orchestrator into the adapter, aborting the upstream HTTP request
        (spec 6.1); the orchestrator then settles the record as ``cancelled``
        and answers the MCP caller with an is_error result (SP-08).
        Already-settled or untracked ids return ``False``.
        """
        record = self._records.get(request_id)
        if record is None or record.status in SETTLED_STATUSES:
            return False
        task = record.task
        if task is None or task.done():
            # Nothing to cancel (e.g. registry used outside a task): settle here.
            self.mark_cancelled(request_id)
            return True
        task.cancel()
        return True

    # -- introspection ----------------------------------------------------------------

    def records(self) -> list[RequestRecord]:
        """All live records, oldest first."""
        return [self._records[rid] for rid in self._order if rid in self._records]

    def active_records(self) -> list[RequestRecord]:
        return [r for r in self.records() if r.status not in SETTLED_STATUSES]

    def _evict_settled(self) -> None:
        settled = [rid for rid in self._order if rid in self._records
                   and self._records[rid].status in SETTLED_STATUSES]
        excess = len(settled) - self._max_settled
        for rid in settled[: max(0, excess)]:
            self._records.pop(rid, None)
            with contextlib.suppress(ValueError):
                self._order.remove(rid)


def _log_task_failure(task: asyncio.Task) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.warning("async registry subscriber failed: %s", exc)
