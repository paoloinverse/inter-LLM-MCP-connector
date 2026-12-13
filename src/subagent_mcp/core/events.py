"""In-process event bus for live telemetry (SP-06, spec section 8 intro).

The Admin API's SSE stream (``GET /events``) and the PySide6 GUI (SP-07) need
one ordered view of everything that happens in the daemon without the query
pipeline knowing anything about telemetry:

* :class:`EventBus` is a plain in-process pub/sub hub. Producers call
  :meth:`EventBus.publish`; every :class:`Subscription` owns a **bounded**
  ``asyncio.Queue`` so one slow consumer can never stall the publisher.
* When a subscriber's queue is full, an explicit :class:`DropPolicy` decides
  what happens (``drop_oldest`` or ``drop_newest``); drops are counted per
  subscription and surfaced as a synthetic ``dropped`` SSE event, so clients
  can tell the difference between "nothing happened" and "you fell behind".
* A bounded history ring lets a client resume with ``Last-Event-ID`` and
  receive the events it missed (within the ring's capacity).
* :func:`attach_registry` bridges SP-04's :class:`RequestRegistry` lifecycle
  callbacks into ``query_started`` / ``query_completed`` / ``query_failed`` /
  ``query_cancelled`` events.

Ordering guarantees
-------------------
Events are numbered with a monotonically increasing ``event_id`` in publish
order. A subscriber receives events in that order, except that
``drop_oldest`` discards the oldest *unread* events when it falls behind
(remaining events keep their relative order). Replay from history is queued
synchronously inside :meth:`EventBus.subscribe`, and publishing is
synchronous too, so a subscriber never sees a live event before a replayed
one with a smaller id.

All methods are loop-affine: publish and subscribe must be called from the
event loop that runs the subscribers (the registry callbacks and the admin
API both do). Publishing after :meth:`EventBus.aclose` is ignored.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from .registry import RequestEvent, RequestEventKind, RequestRecord, RequestRegistry

logger = logging.getLogger(__name__)


class EventType(StrEnum):
    """Event classes carried by the bus (spec section 8 intro).

    The first six are the classes named by the plan; ``file_io_changed`` is an
    additive sibling for the File-I/O policy edits the GUI performs (Tab 3),
    which are config changes of exactly the same shape as ``profile_changed``.
    """

    QUERY_STARTED = "query_started"
    QUERY_COMPLETED = "query_completed"
    QUERY_FAILED = "query_failed"
    QUERY_CANCELLED = "query_cancelled"
    PROFILE_CHANGED = "profile_changed"
    LISTENER_CHANGED = "listener_changed"
    FILE_IO_CHANGED = "file_io_changed"


class DropPolicy(StrEnum):
    """What a full subscriber queue does with a new event (slow consumers)."""

    DROP_OLDEST = "drop_oldest"
    DROP_NEWEST = "drop_newest"


@dataclass(frozen=True, slots=True)
class Event:
    """One immutable bus event. ``data`` is JSON-serializable by construction."""

    event_id: int
    type: str
    timestamp: float
    data: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        """Wire envelope for JSON clients (the SSE frame carries id/type itself)."""
        return {
            "event_id": self.event_id,
            "type": self.type,
            "timestamp": self.timestamp,
            "data": self.data,
        }

    def to_sse(self) -> str:
        """Serialize as one Server-Sent Events frame (``id``/``event``/``data``)."""
        return format_sse(event_id=self.event_id, event_type=self.type, data=self.data)


def format_sse(
    *, event_id: int | None, event_type: str, data: dict[str, Any]
) -> str:
    """Format one SSE frame; ``event_id=None`` omits the ``id:`` line."""
    lines: list[str] = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event_type}")
    # json.dumps escapes newlines, so a payload can never break the frame.
    lines.append("data: " + json.dumps(data, separators=(",", ":"), default=str))
    return "\n".join(lines) + "\n\n"


class Subscription:
    """One subscriber's bounded queue (created by :meth:`EventBus.subscribe`).

    ``get()`` returns the next :class:`Event`, or ``None`` once the bus or the
    subscription is closed (the sentinel unblocks pending readers).
    """

    def __init__(
        self,
        bus: EventBus,
        *,
        maxsize: int,
        policy: DropPolicy,
        types: frozenset[str] | None,
    ) -> None:
        self._bus = bus
        self._queue: asyncio.Queue[Event | None] = asyncio.Queue(maxsize=max(0, maxsize))
        self._policy = policy
        self._types = types
        self._dropped = 0
        self._closed = False

    # -- filtering ---------------------------------------------------------------

    def accepts(self, event: Event) -> bool:
        return self._types is None or event.type in self._types

    # -- queue -------------------------------------------------------------------

    def _offer(self, event: Event) -> None:
        """Enqueue without blocking; apply the drop policy when full."""
        if self._closed:
            return
        try:
            self._queue.put_nowait(event)
            return
        except asyncio.QueueFull:
            self._dropped += 1
        if self._policy is DropPolicy.DROP_NEWEST:
            return
        with contextlib.suppress(asyncio.QueueEmpty):
            self._queue.get_nowait()  # make room: forget the oldest unread event
        self._queue.put_nowait(event)

    async def get(self) -> Event | None:
        """Next event, or ``None`` when the stream is finished."""
        return await self._queue.get()

    def get_nowait(self) -> Event | None:
        """Non-blocking variant for tests and pollers; raises ``QueueEmpty``."""
        return self._queue.get_nowait()

    @property
    def dropped(self) -> int:
        """Events discarded since the last :meth:`take_dropped`."""
        return self._dropped

    def take_dropped(self) -> int:
        """Read and reset the drop counter (the SSE loop reports it)."""
        count, self._dropped = self._dropped, 0
        return count

    @property
    def qsize(self) -> int:
        return self._queue.qsize()

    @property
    def closed(self) -> bool:
        return self._closed

    # -- lifecycle ----------------------------------------------------------------

    def close(self) -> None:
        """Detach from the bus and wake a pending reader with the sentinel."""
        if self._closed:
            return
        self._closed = True
        self._bus._unsubscribe(self)
        if self._queue.full():
            with contextlib.suppress(asyncio.QueueEmpty):
                self._queue.get_nowait()
        with contextlib.suppress(asyncio.QueueFull):
            self._queue.put_nowait(None)

    async def __aiter__(self) -> AsyncIterator[Event]:
        while True:
            event = await self.get()
            if event is None:
                return
            yield event

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"Subscription(types={sorted(self._types) if self._types else None}, "
            f"qsize={self.qsize}, dropped={self._dropped}, closed={self._closed})"
        )


class EventBus:
    """Fan-out hub with bounded subscriber queues and a replay history ring."""

    def __init__(self, *, history_size: int = 256) -> None:
        self._history: deque[Event] = deque(maxlen=max(0, history_size))
        self._subscribers: list[Subscription] = []
        self._next_id = 1
        self._closed = False

    # -- publishing -----------------------------------------------------------------

    def publish(
        self, event_type: EventType | str, data: dict[str, Any] | None = None
    ) -> Event | None:
        """Number, record and fan out one event; ``None`` once the bus is closed."""
        if self._closed:
            logger.debug("event bus closed; dropping %s", event_type)
            return None
        event = Event(
            event_id=self._next_id,
            type=event_type.value if isinstance(event_type, EventType) else str(event_type),
            timestamp=time.time(),
            data=dict(data or {}),
        )
        self._next_id += 1
        if self._history.maxlen:
            self._history.append(event)
        for subscription in list(self._subscribers):
            if subscription.accepts(event):
                subscription._offer(event)
        return event

    # -- subscribing ----------------------------------------------------------------

    def subscribe(
        self,
        *,
        maxsize: int = 256,
        policy: DropPolicy | str = DropPolicy.DROP_OLDEST,
        types: Iterable[EventType | str] | None = None,
        replay_after: int | None = None,
    ) -> Subscription:
        """Create a subscription, optionally replaying history after an id.

        ``maxsize=0`` means unbounded (use only when the consumer is trusted to
        keep up). ``replay_after`` is the SSE ``Last-Event-ID``: every retained
        event with a larger id is queued before live events.
        """
        type_filter = (
            frozenset(t.value if isinstance(t, EventType) else str(t) for t in types)
            if types is not None
            else None
        )
        subscription = Subscription(
            self,
            maxsize=maxsize,
            policy=DropPolicy(policy),
            types=type_filter,
        )
        self._subscribers.append(subscription)
        if replay_after is not None:
            for event in self._history:
                if event.event_id > replay_after and subscription.accepts(event):
                    subscription._offer(event)
        return subscription

    def _unsubscribe(self, subscription: Subscription) -> None:
        with contextlib.suppress(ValueError):
            self._subscribers.remove(subscription)

    # -- introspection ----------------------------------------------------------------

    def history(
        self,
        *,
        after_id: int | None = None,
        types: Iterable[EventType | str] | None = None,
    ) -> list[Event]:
        """Retained events (oldest first), optionally filtered."""
        wanted = (
            frozenset(t.value if isinstance(t, EventType) else str(t) for t in types)
            if types is not None
            else None
        )
        return [
            event
            for event in self._history
            if (after_id is None or event.event_id > after_id)
            and (wanted is None or event.type in wanted)
        ]

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    @property
    def closed(self) -> bool:
        return self._closed

    # -- lifecycle -------------------------------------------------------------------

    async def aclose(self) -> None:
        """Close every subscription and refuse further publishes (idempotent)."""
        if self._closed:
            return
        self._closed = True
        for subscription in list(self._subscribers):
            subscription.close()
        self._subscribers.clear()


# ---------------------------------------------------------------------------
# RequestRegistry bridge
# ---------------------------------------------------------------------------


#: Registry transition -> bus event class.
_REGISTRY_EVENT_TYPES: dict[RequestEventKind, EventType] = {
    RequestEventKind.STARTED: EventType.QUERY_STARTED,
    RequestEventKind.COMPLETED: EventType.QUERY_COMPLETED,
    RequestEventKind.FAILED: EventType.QUERY_FAILED,
    RequestEventKind.CANCELLED: EventType.QUERY_CANCELLED,
}


def query_event_data(record: RequestRecord) -> dict[str, Any]:
    """Snapshot a mutable registry record into a JSON-safe event payload.

    Kept in sync with ``transports.admin.record_payload``: the GUI renders the
    activity table straight from these events, so ``elapsed_ms`` has to be here
    - without it a settled row showed ``0.0s`` until the next ``/queries``
    refetch.
    """
    ended = record.ended_at if record.ended_at is not None else time.time()
    return {
        "request_id": record.request_id,
        "profile_id": record.profile_id,
        "transport": str(record.transport) if record.transport is not None else None,
        "status": str(record.status),
        "started_at": record.started_at,
        "ended_at": record.ended_at,
        "elapsed_ms": max(0.0, (ended - record.started_at) * 1000.0),
        "latency_ms": record.latency_ms,
        "model_used": record.model_used,
        "usage": record.usage.model_dump() if record.usage is not None else None,
        "error": record.error,
        "has_detail": record.detail is not None,
    }


def attach_registry(bus: EventBus, registry: RequestRegistry) -> Callable[[], None]:
    """Publish registry lifecycle transitions onto *bus*; returns the detach hook."""

    def _on_request_event(event: RequestEvent) -> None:
        event_type = _REGISTRY_EVENT_TYPES.get(event.kind)
        if event_type is None:  # pragma: no cover - registry has exactly four kinds
            return
        bus.publish(event_type, query_event_data(event.record))

    return registry.subscribe(_on_request_event)


__all__ = [
    "DropPolicy",
    "Event",
    "EventBus",
    "EventType",
    "Subscription",
    "attach_registry",
    "format_sse",
    "query_event_data",
]
