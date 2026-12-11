"""Gemini Files API lifecycle helper (SP-03, spec section 5.2).

Orchestrates the full remote-file lifecycle around one inference call::

    upload all -> poll all until ACTIVE -> run inference -> cleanup (finally)

The helper consumes the SP-02 ``GeminiAdapter`` primitives
(``upload_file`` / ``get_file`` / ``delete_file``) and never imports the SDK
itself, so it is fully testable with fakes (``sleep``/``monotonic`` are
injectable too). Cleanup runs in a ``finally`` block even when polling or
inference fails; cleanup errors never mask the main exception - they go to
the optional ``on_cleanup_error`` callback (Gemini remote files also expire
server-side, so cleanup is hygiene, not correctness).

Usage (SP-04 wires this into the request flow)::

    lifecycle = GeminiFileLifecycle(adapter)
    async def infer(remote_files):
        parts = [build_file_part(rf) for rf in remote_files]
        return await adapter.client.aio.models.generate_content(...)
    await lifecycle.run([GeminiFileSpec(filename=..., data=..., mime_type=...)], infer)
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, TypeVar

from .errors import ProviderError

T = TypeVar("T")

#: Default seconds to wait for a remote file to become ACTIVE.
DEFAULT_POLL_TIMEOUT_SEC = 120.0
#: First backoff interval; doubles each poll up to ``max_poll_interval_sec``.
DEFAULT_POLL_INTERVAL_SEC = 0.5
#: Backoff ceiling (Gemini processing of large media can take a while).
DEFAULT_MAX_POLL_INTERVAL_SEC = 8.0


@dataclass(frozen=True)
class GeminiFileSpec:
    """One local file to upload through the Files API."""

    filename: str
    data: bytes
    mime_type: str


@dataclass(frozen=True)
class RemoteGeminiFile:
    """A remote Files API record after a successful upload.

    ``uri`` is what inference references (``FileData(file_uri=...)``);
    ``name`` is what polling/cleanup address (``files.get/delete``).
    """

    name: str
    uri: str | None
    mime_type: str
    filename: str
    size_bytes: int | None = None


def _state_name(value: Any) -> str:
    """Normalize SDK/enum/string states to ``ACTIVE`` / ``PROCESSING`` / ..."""
    text = str(getattr(value, "name", value) or "")
    return text.replace("STATE_", "").upper()


def build_file_part(remote: RemoteGeminiFile) -> Any:
    """``gt.Part(file_data=gt.FileData(file_uri=...))`` for inference contents.

    Keeps the SDK import inside the providers package (drift isolation) while
    giving SP-04 a ready-made way to reference uploaded files.
    """
    from google.genai import types as gt  # local import: SDK-drift isolation

    if not remote.uri:
        raise ProviderError(
            f"gemini: remote file {remote.filename!r} ({remote.name}) has no URI "
            "- cannot reference it in inference contents"
        )
    return gt.Part(
        file_data=gt.FileData(
            file_uri=remote.uri,
            mime_type=remote.mime_type,
            display_name=remote.filename,
        )
    )


class GeminiFileLifecycle:
    """upload -> poll-ACTIVE -> run -> cleanup, with cleanup guaranteed.

    Polling uses exponential backoff (``poll_interval_sec`` doubling up to
    ``max_poll_interval_sec``) against a wall-clock budget
    (``poll_timeout_sec``); a ``FAILED`` remote state or budget exhaustion
    raises :class:`ProviderError`. The ``run`` callback receives the list of
    ``RemoteGeminiFile`` handles and its result is returned unchanged.
    """

    def __init__(
        self,
        adapter: Any,
        *,
        poll_timeout_sec: float = DEFAULT_POLL_TIMEOUT_SEC,
        poll_interval_sec: float = DEFAULT_POLL_INTERVAL_SEC,
        max_poll_interval_sec: float = DEFAULT_MAX_POLL_INTERVAL_SEC,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        monotonic: Callable[[], float] | None = None,
        on_cleanup_error: Callable[[str, BaseException], None] | None = None,
    ) -> None:
        self._adapter = adapter
        self.poll_timeout_sec = float(poll_timeout_sec)
        self.poll_interval_sec = float(poll_interval_sec)
        self.max_poll_interval_sec = float(max_poll_interval_sec)
        self._sleep = sleep or asyncio.sleep
        self._monotonic = monotonic or time.monotonic
        self._on_cleanup_error = on_cleanup_error

    # -- public API ---------------------------------------------------------

    async def run(
        self,
        specs: list[GeminiFileSpec],
        run: Callable[[list[RemoteGeminiFile]], Awaitable[T]],
    ) -> T:
        """Upload, wait for ACTIVE, run *run*, then always clean up."""
        remote: list[RemoteGeminiFile] = []
        try:
            for spec in specs:
                remote.append(await self._upload(spec))
            for handle in remote:
                await self._poll_until_active(handle)
            return await run(remote)
        finally:
            await self._cleanup(remote)

    # -- internals ------------------------------------------------------------

    async def _upload(self, spec: GeminiFileSpec) -> RemoteGeminiFile:
        file_obj = await self._adapter.upload_file(
            filename=spec.filename, data=spec.data, mime_type=spec.mime_type
        )
        name = str(getattr(file_obj, "name", "") or "")
        if not name:
            raise ProviderError(
                f"gemini: Files API upload returned no resource name for "
                f"{spec.filename!r}"
            )
        uri = getattr(file_obj, "uri", None)
        size = getattr(file_obj, "size_bytes", None)
        return RemoteGeminiFile(
            name=name,
            uri=str(uri) if uri else None,
            mime_type=spec.mime_type,
            filename=spec.filename,
            size_bytes=int(size) if size is not None else None,
        )

    async def _poll_until_active(self, handle: RemoteGeminiFile) -> None:
        deadline = self._monotonic() + self.poll_timeout_sec
        interval = self.poll_interval_sec
        while True:
            file_obj = await self._adapter.get_file(name=handle.name)
            state = _state_name(getattr(file_obj, "state", None))
            if state == "ACTIVE":
                return
            if state == "FAILED":
                detail = getattr(file_obj, "error", None)
                raise ProviderError(
                    f"gemini: Files API processing failed for {handle.filename!r}: "
                    f"{detail or 'no error detail'}"
                )
            if self._monotonic() >= deadline:
                raise ProviderError(
                    f"gemini: timed out after {self.poll_timeout_sec:g}s waiting for "
                    f"{handle.filename!r} to become ACTIVE (last state "
                    f"{state or 'UNKNOWN'})"
                )
            await self._sleep(interval)
            interval = min(interval * 2.0, self.max_poll_interval_sec)

    async def _cleanup(self, remote: list[RemoteGeminiFile]) -> None:
        """Best-effort delete of every uploaded file; never raises."""
        for handle in remote:
            try:
                await self._adapter.delete_file(name=handle.name)
            except Exception as exc:  # noqa: BLE001 - cleanup must not mask results
                if self._on_cleanup_error is not None:
                    self._on_cleanup_error(handle.name, exc)
