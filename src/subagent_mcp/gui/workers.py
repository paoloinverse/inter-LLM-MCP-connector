"""Qt worker threads: Admin API calls and the SSE subscription (SP-07).

The Qt event loop never performs socket I/O (plans/SP-07): every admin call
runs on one dedicated :class:`QThread` with a FIFO queue, and the SSE stream
lives on another. Results come back as signals, so tabs only ever touch
widgets from the GUI thread.
"""

from __future__ import annotations

import logging
import queue
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QObject, QThread, Signal

from .client import AdminClient, AdminError
from .sse import SSEClient, SSEFrame, SSEStatus

logger = logging.getLogger(__name__)

#: Callable taking the client and returning a JSON payload.
ApiCall = Callable[[AdminClient], Any]


class ApiWorker(QThread):
    """Runs :class:`AdminClient` calls one at a time, in submission order."""

    job_ok = Signal(int, object)
    job_err = Signal(int, object)

    def __init__(self, client: AdminClient, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._client = client
        self._queue: queue.Queue[tuple[int, ApiCall] | None] = queue.Queue()
        self._stopping = False

    def submit(self, job_id: int, call: ApiCall) -> None:
        if not self._stopping:
            self._queue.put((job_id, call))

    def stop(self) -> None:
        """Finish the current call, then return from :meth:`run`."""
        self._stopping = True
        self._queue.put(None)

    def run(self) -> None:  # pragma: no cover - exercised through ApiService
        while True:
            item = self._queue.get()
            if item is None:
                break
            job_id, call = item
            try:
                result = call(self._client)
            except AdminError as exc:
                self.job_err.emit(job_id, exc)
            except Exception as exc:  # noqa: BLE001 - surface, never crash the thread
                self.job_err.emit(job_id, AdminError(f"{type(exc).__name__}: {exc}"))
            else:
                self.job_ok.emit(job_id, result)


class ApiService(QObject):
    """GUI-thread facade over :class:`ApiWorker` with per-call callbacks."""

    def __init__(self, client: AdminClient, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.client = client
        self._worker = ApiWorker(client)
        self._worker.job_ok.connect(self._on_ok)
        self._worker.job_err.connect(self._on_err)
        self._pending: dict[
            int, tuple[Callable[[Any], None] | None, Callable[[AdminError], None] | None]
        ] = {}
        self._next_id = 0
        self._closed = False

    def start(self) -> None:
        if not self._worker.isRunning():
            self._worker.start()

    def call(
        self,
        call: ApiCall,
        *,
        on_ok: Callable[[Any], None] | None = None,
        on_err: Callable[[AdminError], None] | None = None,
    ) -> int:
        """Queue *call*; callbacks run on the GUI thread when it finishes."""
        self.start()
        job_id = self._next_id
        self._next_id += 1
        self._pending[job_id] = (on_ok, on_err)
        self._worker.submit(job_id, call)
        return job_id

    def _on_ok(self, job_id: int, result: Any) -> None:
        callbacks = self._pending.pop(job_id, (None, None))
        if callbacks[0] is not None:
            callbacks[0](result)

    def _on_err(self, job_id: int, error: AdminError) -> None:
        callbacks = self._pending.pop(job_id, (None, None))
        if callbacks[1] is not None:
            callbacks[1](error)
        else:
            logger.warning("admin call failed: %s", error)

    def shutdown(self) -> None:
        """Stop the worker thread and close the HTTP client (idempotent)."""
        if self._closed:
            return
        self._closed = True
        self._worker.stop()
        self._worker.wait(5000)
        self.client.close()


class SSEWorker(QThread):
    """Runs one reconnecting :class:`SSEClient` off the GUI thread."""

    frame = Signal(object)
    status = Signal(object)

    def __init__(
        self,
        base_url: str,
        *,
        token: str | None = None,
        types: list[str] | None = None,
        last_event_id: int | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.client = SSEClient(
            base_url,
            token=token,
            types=types,
            last_event_id=last_event_id,
            on_frame=self._on_frame,
            on_status=self._on_status,
        )

    def _on_frame(self, frame: SSEFrame) -> None:
        self.frame.emit(frame)

    def _on_status(self, status: SSEStatus) -> None:
        self.status.emit(status)

    def run(self) -> None:  # pragma: no cover - exercised through the widget tests
        self.client.run()

    def stop(self) -> None:
        self.client.stop()
        self.wait(5000)


__all__ = ["ApiCall", "ApiService", "ApiWorker", "SSEWorker"]
