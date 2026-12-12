"""SP-07 SSE transport: parser, reconnection, Last-Event-ID resume, stop."""

from __future__ import annotations

import threading
import time

import httpx

from subagent_mcp.gui.sse import SSEClient, SSEFrame, SSEParser, iter_sse_frames


def test_parser_handles_comments_multiline_data_and_retry():
    lines = [
        ": keep-alive",
        "id: 7",
        "event: query_completed",
        'data: {"request_id":',
        'data:  "abc"}',
        "retry: 1500",
        "",
        ": ping",
        "",
        'data: plain text',
        "",
    ]
    frames = list(iter_sse_frames(lines))
    assert len(frames) == 2
    assert frames[0] == SSEFrame(
        id="7", event="query_completed", data={"request_id": "abc"}
    )
    assert frames[0].event_id == 7
    assert frames[1].event == "message"
    assert frames[1].data == "plain text"

    parser = SSEParser()
    for line in lines:
        parser.feed(line)
    assert parser.retry_ms == 1500


def test_parser_ignores_frames_without_data():
    frames = list(iter_sse_frames(["event: ping", "id: 3", "", "data: x", ""]))
    assert [frame.data for frame in frames] == ["x"]
    assert frames[0].id is None  # the id-only block did not dispatch


def _sse_response(body: str) -> httpx.Response:
    return httpx.Response(
        200, headers={"content-type": "text/event-stream"}, content=body.encode()
    )


def test_client_streams_and_resumes_with_last_event_id():
    seen_headers: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        if len(seen_headers) == 1:
            return _sse_response(
                'id: 1\nevent: query_started\ndata: {"request_id": "a"}\n\n'
                'id: 2\nevent: query_completed\ndata: {"request_id": "a"}\n\n'
            )
        return _sse_response('id: 3\nevent: profile_changed\ndata: {"action": "updated"}\n\n')

    frames: list[SSEFrame] = []
    statuses: list[str] = []
    done = threading.Event()

    def on_frame(frame: SSEFrame) -> None:
        frames.append(frame)
        if len(frames) >= 3:
            done.set()

    client = SSEClient(
        "http://admin.test",
        on_frame=on_frame,
        on_status=lambda status: statuses.append(status.state),
        transport=httpx.MockTransport(handler),
        backoff_base=0.01,
        backoff_max=0.02,
    )
    thread = threading.Thread(target=client.run, daemon=True)
    thread.start()
    try:
        assert done.wait(5), "client did not deliver the replayed frames"
    finally:
        client.stop()
        thread.join(5)

    assert [frame.event for frame in frames] == [
        "query_started",
        "query_completed",
        "profile_changed",
    ]
    assert "open" in statuses
    assert "retrying" in statuses
    assert seen_headers[0].get("last-event-id") is None
    assert seen_headers[1]["last-event-id"] == "2"
    assert client.reconnects >= 1


def test_client_reports_http_errors_and_keeps_retrying():
    statuses: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "nope", "code": "http"})

    client = SSEClient(
        "http://admin.test",
        on_status=lambda status: statuses.append((status.state, status.detail)),
        transport=httpx.MockTransport(handler),
        backoff_base=0.01,
        backoff_max=0.02,
    )
    thread = threading.Thread(target=client.run, daemon=True)
    thread.start()
    try:
        for _ in range(300):
            if any(state == "retrying" for state, _ in statuses):
                break
            time.sleep(0.01)
    finally:
        client.stop()
        thread.join(5)
    assert any("401" in (detail or "") for state, detail in statuses if state == "retrying")
    assert "closed" in [state for state, _ in statuses]


def test_stop_unblocks_a_quiet_stream():
    def handler(request: httpx.Request) -> httpx.Response:
        def body():
            while True:
                yield b": ping\n\n"
                time.sleep(0.02)

        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=body()
        )

    client = SSEClient("http://admin.test", transport=httpx.MockTransport(handler))
    thread = threading.Thread(target=client.run, daemon=True)
    thread.start()
    time.sleep(0.1)
    started = time.monotonic()
    client.stop()
    thread.join(5)
    assert not thread.is_alive()
    assert time.monotonic() - started < 3.0


def test_backoff_is_capped():
    client = SSEClient("http://x", backoff_base=1.0, backoff_max=4.0, random_source=lambda: 0.5)
    assert client.backoff_delay(1) == 1.0
    assert client.backoff_delay(3) == 4.0
    assert client.backoff_delay(10) == 4.0
