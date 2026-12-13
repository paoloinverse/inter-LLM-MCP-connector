"""SP-06 event bus: ordering, bounded queues/drop policies, replay, registry bridge."""

from __future__ import annotations

import asyncio

import pytest

from subagent_mcp.core.errors import QueryCancelledError
from subagent_mcp.core.events import (
    DropPolicy,
    EventBus,
    EventType,
    attach_registry,
    query_event_data,
)
from subagent_mcp.core.orchestrator import QueryOrchestrator
from subagent_mcp.core.registry import RequestRegistry, RequestStatus
from subagent_mcp.core.secrets import MemorySecretStore
from subagent_mcp.core.store import ProfileStore
from subagent_mcp.schema import QuerySubagentRequest
from subagent_mcp.transports.runtime import build_runtime
from test_orchestrator import MockAdapter, _wait_status, add_profile


class FailingAdapter(MockAdapter):
    async def complete(self, request):
        self.requests.append(request)
        raise RuntimeError("upstream exploded")


def _drain(subscription) -> list:
    events = []
    while True:
        try:
            event = subscription.get_nowait()
        except asyncio.QueueEmpty:
            return events
        if event is None:
            return events
        events.append(event)


# ---------------------------------------------------------------------------
# bus basics
# ---------------------------------------------------------------------------


def test_publish_assigns_monotonic_ids_and_preserves_order():
    bus = EventBus()
    sub = bus.subscribe()
    first = bus.publish(EventType.QUERY_STARTED, {"request_id": "a"})
    second = bus.publish(EventType.QUERY_COMPLETED, {"request_id": "a"})
    assert first is not None and second is not None
    assert second.event_id == first.event_id + 1
    assert (first.type, second.type) == ("query_started", "query_completed")
    assert first.timestamp <= second.timestamp

    assert [event.event_id for event in _drain(sub)] == [first.event_id, second.event_id]


def test_type_filter_only_delivers_matching_events():
    bus = EventBus()
    sub = bus.subscribe(types=[EventType.QUERY_FAILED, "profile_changed"])
    bus.publish(EventType.QUERY_STARTED, {"request_id": "a"})
    bus.publish(EventType.QUERY_FAILED, {"request_id": "a"})
    bus.publish(EventType.PROFILE_CHANGED, {"profile_id": "work"})
    assert [event.type for event in _drain(sub)] == ["query_failed", "profile_changed"]


def test_drop_oldest_keeps_latest_and_counts_drops():
    bus = EventBus(history_size=0)
    sub = bus.subscribe(maxsize=2, policy=DropPolicy.DROP_OLDEST)
    for index in range(4):
        bus.publish(EventType.QUERY_STARTED, {"index": index})
    assert [event.data["index"] for event in _drain(sub)] == [2, 3]
    assert sub.take_dropped() == 2
    assert sub.take_dropped() == 0  # reset


def test_drop_newest_keeps_oldest_and_counts_drops():
    bus = EventBus(history_size=0)
    sub = bus.subscribe(maxsize=2, policy=DropPolicy.DROP_NEWEST)
    for index in range(4):
        bus.publish(EventType.QUERY_STARTED, {"index": index})
    assert [event.data["index"] for event in _drain(sub)] == [0, 1]
    assert sub.take_dropped() == 2


def test_history_replay_after_last_event_id():
    bus = EventBus(history_size=10)
    for index in range(5):
        bus.publish(EventType.QUERY_STARTED, {"index": index})
    sub = bus.subscribe(replay_after=2)
    assert [event.data["index"] for event in _drain(sub)] == [2, 3, 4]
    bus.publish(EventType.QUERY_COMPLETED, {"index": 5})
    assert [event.data["index"] for event in _drain(sub)] == [5]

    assert [event.event_id for event in bus.history(after_id=4)] == [5, 6]
    assert bus.history(types=[EventType.QUERY_COMPLETED])[0].data["index"] == 5


def test_history_ring_is_bounded():
    bus = EventBus(history_size=2)
    for index in range(4):
        bus.publish(EventType.QUERY_STARTED, {"index": index})
    assert [event.data["index"] for event in bus.history()] == [2, 3]


async def test_close_unblocks_readers_and_refuses_publishes():
    bus = EventBus()
    sub = bus.subscribe()
    assert bus.subscriber_count == 1
    await bus.aclose()
    assert await sub.get() is None
    assert bus.subscriber_count == 0
    assert bus.publish(EventType.QUERY_STARTED, {}) is None
    await bus.aclose()  # idempotent


def test_subscription_close_detaches_from_bus():
    bus = EventBus()
    sub = bus.subscribe()
    sub.close()
    assert bus.subscriber_count == 0
    assert sub.closed
    bus.publish(EventType.QUERY_STARTED, {})
    assert _drain(sub) == []


def test_sse_frames_are_well_formed():
    bus = EventBus()
    event = bus.publish(EventType.QUERY_COMPLETED, {"request_id": "abc", "note": "a\nb"})
    frame = event.to_sse()
    assert frame.startswith(f"id: {event.event_id}\n")
    assert "\nevent: query_completed\n" in frame
    assert frame.endswith("\n\n")
    data_line = next(line for line in frame.splitlines() if line.startswith("data: "))
    assert "\\n" in data_line  # newlines escaped, frame not broken


# ---------------------------------------------------------------------------
# registry bridge
# ---------------------------------------------------------------------------


async def _orchestrator(tmp_path, adapter) -> tuple[QueryOrchestrator, EventBus, RequestRegistry]:
    store = ProfileStore(config_dir=tmp_path / "config")
    add_profile(store, "work", active=True)
    registry = RequestRegistry()
    bus = EventBus()
    attach_registry(bus, registry)
    orchestrator = QueryOrchestrator(
        store, adapter_factory=lambda profile: adapter, registry=registry
    )
    return orchestrator, bus, registry


async def test_registry_bridge_publishes_started_and_completed(tmp_path):
    adapter = MockAdapter()
    orchestrator, bus, _ = await _orchestrator(tmp_path, adapter)
    sub = bus.subscribe()

    response = await orchestrator.query(QuerySubagentRequest(prompt="hello"))

    events = _drain(sub)
    assert [event.type for event in events] == ["query_started", "query_completed"]
    assert events[0].data["request_id"] == response.metadata.request_id
    assert events[0].data["status"] == "queued"
    assert events[1].data["status"] == "completed"
    assert events[1].data["profile_id"] == "work"
    assert events[1].data["model_used"] == response.metadata.model_used
    assert events[1].data["usage"] == {
        "input_tokens": 0,
        "output_tokens": 0,
        "thinking_tokens": 0,
    }
    assert events[1].data["latency_ms"] >= 0.0


async def test_registry_bridge_publishes_failure(tmp_path):
    adapter = FailingAdapter()
    orchestrator, bus, _ = await _orchestrator(tmp_path, adapter)
    sub = bus.subscribe()

    with pytest.raises(RuntimeError, match="upstream exploded"):
        await orchestrator.query(QuerySubagentRequest(prompt="boom"))

    events = _drain(sub)
    assert [event.type for event in events] == ["query_started", "query_failed"]
    assert "upstream exploded" in events[1].data["error"]


async def test_registry_bridge_publishes_cancellation(tmp_path):
    adapter = MockAdapter()
    adapter.gate = asyncio.Event()
    orchestrator, bus, registry = await _orchestrator(tmp_path, adapter)
    sub = bus.subscribe()

    task = asyncio.create_task(orchestrator.query(QuerySubagentRequest(prompt="wait")))
    await adapter.started.wait()
    [record] = registry.active_records()
    assert registry.cancel(record.request_id)
    with pytest.raises(QueryCancelledError):
        await task
    await _wait_status(registry, record.request_id, {RequestStatus.CANCELLED})

    events = _drain(sub)
    assert [event.type for event in events] == ["query_started", "query_cancelled"]
    assert adapter.aborted is True


def test_query_event_data_snapshots_usage():
    registry = RequestRegistry()
    record = registry.register("abc", profile_id="work")
    record.usage = None
    payload = query_event_data(record)
    assert payload["usage"] is None
    assert payload["status"] == "queued"
    assert payload["transport"] is None


def test_query_event_data_carries_elapsed_ms():
    """The GUI renders latency straight from the event; it needs elapsed_ms."""
    registry = RequestRegistry()
    record = registry.register("abc", profile_id="work")
    record.started_at = 100.0
    record.ended_at = 100.5
    record.status = RequestStatus.COMPLETED
    record.latency_ms = 480.0
    payload = query_event_data(record)
    assert payload["elapsed_ms"] == 500.0
    assert payload["latency_ms"] == 480.0
    assert payload["has_detail"] is False


# ---------------------------------------------------------------------------
# runtime wiring
# ---------------------------------------------------------------------------


async def test_build_runtime_wires_bus_to_registry(tmp_path):
    add_profile(ProfileStore(config_dir=tmp_path / "config"), "work", active=True)
    runtime = build_runtime(
        tmp_path / "config",
        secret_store=MemorySecretStore(),
        adapter_factory=lambda profile: MockAdapter(),
    )
    sub = runtime.bus.subscribe()
    try:
        await runtime.orchestrator.query(QuerySubagentRequest(prompt="hello"))
        assert [event.type for event in _drain(sub)] == ["query_started", "query_completed"]
    finally:
        await runtime.aclose()
    assert await sub.get() is None  # aclose closes subscriptions
    assert runtime.bus.closed
