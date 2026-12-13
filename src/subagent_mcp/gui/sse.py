"""Server-Sent Events transport for the control plane (SP-07).

Qt-free on purpose: the SSE worker thread and the headless tests both use
:class:`SSEClient` directly. Two pieces:

* :class:`SSEParser` - an incremental, spec-shaped frame parser (comments and
  ``retry:`` hints included) used on top of ``httpx`` line iteration.
* :class:`SSEClient` - the reconnecting subscriber. Reconnection with
  exponential backoff and ``Last-Event-ID`` resume are built in from the start
  (plans/SP-07 risk note), not bolted on: a daemon restart or a dropped socket
  resumes the SP-06 history ring instead of losing events.
"""

from __future__ import annotations

import contextlib
import json
import logging
import random
import threading
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import Any, Literal

import httpx

from .client import AdminError, error_from_response, normalize_base_url

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SSEFrame:
    """One dispatched SSE frame (``data`` is parsed JSON when possible)."""

    id: str | None
    event: str
    data: Any

    @property
    def event_id(self) -> int | None:
        """Numeric event id when the daemon sent one (SP-06 numbering)."""
        try:
            return int(self.id) if self.id is not None else None
        except ValueError:
            return None

    def is_dropped(self) -> bool:
        return self.event == "dropped"


class SSEParser:
    """Incremental SSE frame parser: ``feed(line) -> frame | None``."""

    def __init__(self) -> None:
        self._data: list[str] = []
        self._event: str | None = None
        self._id: str | None = None
        self.retry_ms: int | None = None

    def _reset(self) -> None:
        self._data = []
        self._event = None
        self._id = None

    def feed(self, line: str) -> SSEFrame | None:
        """Consume one line; returns a frame when a blank line dispatches one."""
        if line == "":
            if not self._data:
                self._reset()
                return None
            payload = "\n".join(self._data)
            frame = SSEFrame(
                id=self._id,
                event=self._event or "message",
                data=_parse_payload(payload),
            )
            self._reset()
            return frame
        if line.startswith(":"):  # comment / keep-alive
            return None
        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field == "data":
            self._data.append(value)
        elif field == "event":
            self._event = value or None
        elif field == "id":
            self._id = value or None
        elif field == "retry":
            with contextlib.suppress(ValueError):
                self.retry_ms = max(0, int(value))
        return None


def _parse_payload(payload: str) -> Any:
    try:
        return json.loads(payload)
    except ValueError:
        return payload


def iter_sse_frames(lines: Iterable[str]) -> Iterator[SSEFrame]:
    """Parse a whole line iterable (tests, captured transcripts)."""
    parser = SSEParser()
    for line in lines:
        frame = parser.feed(line)
        if frame is not None:
            yield frame


@dataclass(frozen=True)
class SSEStatus:
    """Connection state of the SSE worker (rendered by the status pill)."""

    state: Literal["connecting", "open", "retrying", "closed"]
    detail: str | None = None
    attempt: int = 0


class SSEClient:
    """Reconnecting ``GET /events`` subscriber (one per worker thread).

    ``on_frame`` runs on the calling thread; the Qt worker re-emits it as a
    signal so the GUI thread owns every widget update.
    """

    def __init__(
        self,
        base_url: str,
        *,
        token: str | None = None,
        types: Iterable[str] | None = None,
        last_event_id: int | str | None = None,
        on_frame: Callable[[SSEFrame], None] | None = None,
        on_status: Callable[[SSEStatus], None] | None = None,
        backoff_base: float = 0.25,
        backoff_max: float = 5.0,
        connect_timeout: float = 10.0,
        read_timeout: float = 45.0,
        transport: httpx.BaseTransport | None = None,
        random_source: Callable[[], float] = random.random,
    ) -> None:
        self.base_url = normalize_base_url(base_url)
        self.token = (token or "").strip() or None
        self.types = tuple(types or ())
        self.last_event_id = str(last_event_id) if last_event_id is not None else None
        self.on_frame = on_frame
        self.on_status = on_status
        self.backoff_base = max(0.01, float(backoff_base))
        self.backoff_max = max(self.backoff_base, float(backoff_max))
        self.connect_timeout = float(connect_timeout)
        self.read_timeout = float(read_timeout)
        self._transport = transport
        self._random = random_source
        self._stop = threading.Event()
        self._response: httpx.Response | None = None
        self._response_lock = threading.Lock()
        self.reconnects = 0

    # -- lifecycle --------------------------------------------------------------

    def stop(self) -> None:
        """Ask :meth:`run` to return and unblock a pending read (thread-safe)."""
        self._stop.set()
        with self._response_lock:
            response = self._response
        if response is not None:
            with contextlib.suppress(Exception):
                response.close()

    def _set_response(self, response: httpx.Response | None) -> None:
        with self._response_lock:
            self._response = response

    def backoff_delay(self, attempt: int) -> float:
        """Exponential backoff with jitter, capped at ``backoff_max``."""
        raw = self.backoff_base * (2 ** max(0, attempt - 1))
        jitter = 0.8 + 0.4 * float(self._random())
        return min(self.backoff_max, raw * jitter)

    # -- streaming ---------------------------------------------------------------

    def _status(self, state: str, *, detail: str | None = None, attempt: int = 0) -> None:
        if self.on_status is None:
            return
        try:
            self.on_status(SSEStatus(state=state, detail=detail, attempt=attempt))  # type: ignore[arg-type]
        except Exception:  # noqa: BLE001 - status reporting must never break streaming
            logger.exception("SSE status callback failed")

    def _emit(self, frame: SSEFrame) -> None:
        if frame.id is not None:
            self.last_event_id = frame.id
        if self.on_frame is None:
            return
        try:
            self.on_frame(frame)
        except Exception:  # noqa: BLE001 - a bad consumer must not kill the stream
            logger.exception("SSE frame callback failed")

    def _stream_once(self) -> bool:
        """One connection attempt; returns True once the stream had opened."""
        headers: dict[str, str] = {}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if self.last_event_id:
            headers["Last-Event-ID"] = self.last_event_id
        params: dict[str, str] = {}
        if self.types:
            params["types"] = ",".join(self.types)
        timeout = httpx.Timeout(
            connect=self.connect_timeout,
            read=self.read_timeout,
            write=self.connect_timeout,
            pool=self.connect_timeout,
        )
        with (
            httpx.Client(timeout=timeout, transport=self._transport) as client,
            client.stream(
                "GET", f"{self.base_url}/events", params=params, headers=headers
            ) as response,
        ):
            if response.status_code >= 400:
                raise error_from_response(response)
            self._set_response(response)
            opened = False
            try:
                self._status("open")
                opened = True
                parser = SSEParser()
                for line in response.iter_lines():
                    if self._stop.is_set():
                        break
                    frame = parser.feed(line)
                    if frame is not None:
                        self._emit(frame)
            finally:
                self._set_response(None)
        return opened

    def run(self) -> None:
        """Subscribe forever (until :meth:`stop`), reconnecting with backoff."""
        attempt = 0
        while not self._stop.is_set():
            self._status("connecting", attempt=attempt)
            reason = "stream closed by the daemon"
            try:
                if self._stream_once():
                    attempt = 0
            except AdminError as exc:
                reason = str(exc)
            except Exception as exc:  # noqa: BLE001 - any socket error means reconnect
                reason = f"{type(exc).__name__}: {exc}"
            if self._stop.is_set():
                break
            attempt += 1
            self.reconnects += 1
            self._status("retrying", detail=reason, attempt=attempt)
            logger.info("SSE reconnecting in %.2fs (%s)", self.backoff_delay(attempt), reason)
            if self._stop.wait(self.backoff_delay(attempt)):
                break
        self._status("closed")


__all__ = [
    "SSEClient",
    "SSEFrame",
    "SSEParser",
    "SSEStatus",
    "iter_sse_frames",
]
