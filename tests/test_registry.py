"""SP-04 RequestRegistry tests: lifecycle, cancellation, events, eviction."""

from __future__ import annotations

import asyncio

import pytest

from subagent_mcp.core.registry import (
    DETAIL_TEXT_LIMIT,
    RequestEvent,
    RequestEventKind,
    RequestRegistry,
    RequestStatus,
)
from subagent_mcp.schema import TransportKind, Usage


def test_register_starts_queued_and_emits_started():
    registry = RequestRegistry()
    events: list[RequestEvent] = []
    registry.subscribe(events.append)

    record = registry.register("r1", profile_id="p", transport=TransportKind.STDIO)

    assert record.status is RequestStatus.QUEUED
    assert record.profile_id == "p"
    assert record.transport is TransportKind.STDIO
    assert record.started_at > 0
    assert [e.kind for e in events] == [RequestEventKind.STARTED]


def test_full_lifecycle_emits_events_in_order():
    registry = RequestRegistry()
    events: list[RequestEvent] = []
    registry.subscribe(events.append)

    registry.register("r1")
    registry.set_profile("r1", "work")
    registry.mark_running("r1")
    registry.mark_completed("r1", usage=Usage(input_tokens=3, output_tokens=5),
                            latency_ms=12.5, model_used="m")

    record = registry.get("r1")
    assert record.status is RequestStatus.COMPLETED
    assert record.profile_id == "work"
    assert record.usage == Usage(input_tokens=3, output_tokens=5)
    assert record.latency_ms == 12.5
    assert record.model_used == "m"
    assert record.ended_at is not None
    assert [e.kind for e in events] == [
        RequestEventKind.STARTED,
        RequestEventKind.COMPLETED,
    ]


def test_failed_and_cancelled_settle_once():
    registry = RequestRegistry()
    events: list[RequestEvent] = []
    registry.subscribe(events.append)

    registry.register("r1")
    registry.mark_failed("r1", "ProviderError: upstream 500")
    registry.mark_completed("r1")  # settled -> no-op
    assert registry.get("r1").status is RequestStatus.FAILED
    assert registry.get("r1").error == "ProviderError: upstream 500"

    registry.register("r2")
    registry.mark_cancelled("r2")
    registry.mark_failed("r2", "late")  # no-op
    assert registry.get("r2").status is RequestStatus.CANCELLED

    assert [e.kind for e in events] == [
        RequestEventKind.STARTED,
        RequestEventKind.FAILED,
        RequestEventKind.STARTED,
        RequestEventKind.CANCELLED,
    ]


async def test_cancel_signals_tracked_task():
    registry = RequestRegistry()
    started = asyncio.Event()

    async def worker() -> None:
        started.set()
        await asyncio.sleep(3600)

    task = asyncio.create_task(worker())
    record = registry.register("r1", task=task)
    registry.mark_running("r1")
    await started.wait()

    assert registry.cancel("r1") is True
    with pytest.raises(asyncio.CancelledError):
        await task
    assert record.status is RequestStatus.RUNNING  # orchestrator settles it

    # settled or gone ids cannot be cancelled
    registry.mark_cancelled("r1")
    assert registry.cancel("r1") is False
    assert registry.cancel("nope") is False


async def test_cancel_without_task_settles_directly():
    registry = RequestRegistry()
    registry.register("r1", task=None)
    # task=None is replaced by current_task() at registration inside a task;
    # force the untracked case explicitly:
    registry.get("r1").task = None

    assert registry.cancel("r1") is True
    assert registry.get("r1").status is RequestStatus.CANCELLED


def test_unknown_ids_are_noops():
    registry = RequestRegistry()
    registry.set_profile("nope", "x")
    registry.mark_running("nope")
    registry.mark_completed("nope")
    registry.mark_failed("nope", "e")
    registry.mark_cancelled("nope")
    assert registry.get("nope") is None
    assert registry.records() == []


def test_settled_records_evicted_fifo():
    registry = RequestRegistry(max_settled_records=2)
    for rid in ("r1", "r2", "r3", "r4"):
        registry.register(rid)
        registry.mark_running(rid)
        registry.mark_completed(rid)
    live = [r.request_id for r in registry.records()]
    assert live == ["r3", "r4"]


def test_active_records_never_evicted():
    registry = RequestRegistry(max_settled_records=0)
    registry.register("r1")  # queued, never settled
    registry.register("r2")
    registry.mark_running("r2")
    registry.mark_completed("r2")
    assert [r.request_id for r in registry.records()] == ["r1"]


def test_subscriber_exceptions_are_swallowed():
    registry = RequestRegistry()

    def bad(_event):
        raise RuntimeError("telemetry down")

    registry.subscribe(bad)
    good: list[str] = []
    registry.subscribe(lambda e: good.append(e.kind))

    registry.register("r1")
    registry.mark_completed("r1")
    assert good == [RequestEventKind.STARTED, RequestEventKind.COMPLETED]


async def test_async_subscriber_is_scheduled():
    registry = RequestRegistry()
    seen = asyncio.Event()

    async def sub(event: RequestEvent) -> None:
        await asyncio.sleep(0)
        seen.set()

    registry.subscribe(sub)
    registry.register("r1")
    await asyncio.wait_for(seen.wait(), timeout=1.0)


def test_unsubscribe():
    registry = RequestRegistry()
    seen: list[str] = []
    unsubscribe = registry.subscribe(lambda e: seen.append(e.record.request_id))
    registry.register("r1")
    unsubscribe()
    registry.register("r2")
    assert seen == ["r1"]


def test_active_records_lists_unsettled():
    registry = RequestRegistry()
    registry.register("r1")
    registry.register("r2")
    registry.mark_running("r2")
    registry.mark_completed("r1")
    assert [r.request_id for r in registry.active_records()] == ["r2"]


# ---------------------------------------------------------------------------
# inspector detail (SP-07)
# ---------------------------------------------------------------------------


def test_update_detail_merges_fields_and_ignores_unknown():
    registry = RequestRegistry()
    registry.register("r1")

    registry.update_detail("r1", prompt="hello", temperature=99, bogus="x")
    registry.update_detail("r1", thinking="hmm", warnings=["w"])

    detail = registry.get("r1").detail
    assert detail is not None
    assert detail.prompt == "hello"
    assert detail.thinking == "hmm"
    assert detail.warnings == ["w"]
    assert not hasattr(detail, "bogus")
    assert detail.truncated is False


def test_update_detail_caps_text_and_sets_truncated():
    registry = RequestRegistry()
    registry.register("r1")
    registry.update_detail("r1", prompt="x" * (DETAIL_TEXT_LIMIT + 50))

    detail = registry.get("r1").detail
    assert detail.truncated is True
    assert detail.prompt.startswith("x" * 100)
    assert detail.prompt.endswith("[truncated]")
    assert len(detail.prompt) <= DETAIL_TEXT_LIMIT + 32
    assert detail.as_dict()["truncated"] is True


def test_update_detail_unknown_request_is_a_noop():
    registry = RequestRegistry()
    assert registry.update_detail("missing", prompt="x") is None
