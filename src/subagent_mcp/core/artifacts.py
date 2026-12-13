"""Output artifact sink (SP-03, spec sections 3.2 and 5.3).

Saves binaries returned by sub-agents to ``<output_dir>/<request_id>/<filename>``
and emits the three-part payload the orchestrator (SP-04) surfaces to MCP
clients:

* the local ``path`` - kernel ``SavedFile`` rows go to
  ``NormalizedResponse.saved_files``;
* the MCP resource URI ``subagent://outputs/{request_id}/{filename}`` - the
  exact template of spec 3.2 (SP-04 registers the resource template; this
  module owns the storage side);
* an inline ``MediaBlock`` when the payload is at or under the inline
  threshold - SP-04 renders ``image/*`` as MCP ``ImageContent`` and other
  types as base64 blocks, keeping tool responses from bloating with huge
  payloads above the threshold.

Writes are atomic (``store.atomic_write_bytes``: mkstemp + fsync +
``os.replace``) and run in a worker thread (``asyncio.to_thread``) so the
event loop never blocks on disk I/O (spec 6.1). Name collisions inside one
request get a deterministic ``{stem}--{n}{ext}`` suffix instead of clobbering
earlier artifacts.
"""

from __future__ import annotations

import asyncio
import base64 as b64
import re
from dataclasses import dataclass
from pathlib import Path

import platformdirs

from ..schema import DEFAULT_MAX_INLINE_BASE64_BYTES, MediaBlock, SavedFile
from .errors import ArtifactError
from .store import CONFIG_APP_NAME, atomic_write_bytes

#: Inline threshold default: the kernel inline-attachment cap (4 MB).
DEFAULT_INLINE_ARTIFACT_BYTES = DEFAULT_MAX_INLINE_BASE64_BYTES

#: Request ids double as directory names: same safety rules as profile ids.
_REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

#: Characters rejected in artifact filenames: path separators, Windows-unsafe
#: characters and control bytes (URIs stay printable and cross-platform safe).
_UNSAFE_FILENAME_PATTERN = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def is_safe_request_id(request_id: str) -> bool:
    """True when *request_id* is usable as an artifact directory name (SP-04).

    The MCP resource layer (SP-04) parses ``subagent://outputs/{request_id}/
    {filename}`` URIs and validates the segments with the same rules the sink
    enforces on write, so a crafted URI can never escape ``output_dir``.
    """
    return bool(_REQUEST_ID_PATTERN.match(request_id or ""))


def is_safe_filename(filename: str) -> bool:
    """True when *filename* is usable as an artifact file name (SP-04)."""
    name = (filename or "").strip()
    return (
        bool(name)
        and name not in {".", ".."}
        and not _UNSAFE_FILENAME_PATTERN.search(name)
    )


def default_output_dir() -> Path:
    """SP-03 default when ``FileIOPolicy.output_dir`` is unset.

    Artifacts are data, not configuration, so they live under
    ``platformdirs.user_data_dir("subagent-mcp")/outputs`` (the config dir
    stays reserved for profiles/state per spec 7.1).
    """
    return Path(platformdirs.user_data_dir(CONFIG_APP_NAME)) / "outputs"


@dataclass(frozen=True)
class ArtifactRecord:
    """One saved artifact: the kernel ``SavedFile`` row + optional inline block."""

    saved: SavedFile
    inline: MediaBlock | None = None


class ArtifactSink:
    """Saves returned binaries under ``<output_dir>/<request_id>/<filename>``."""

    def __init__(
        self,
        output_dir: str | Path | None = None,
        *,
        inline_threshold_bytes: int | None = None,
    ) -> None:
        if inline_threshold_bytes is not None and inline_threshold_bytes < 0:
            raise ArtifactError("inline_threshold_bytes must be >= 0")
        self.output_dir = (
            Path(output_dir).expanduser() if output_dir else default_output_dir()
        )
        self.inline_threshold_bytes = (
            DEFAULT_INLINE_ARTIFACT_BYTES
            if inline_threshold_bytes is None
            else inline_threshold_bytes
        )

    # -- validation -----------------------------------------------------------------

    @staticmethod
    def _validate_request_id(request_id: str) -> str:
        if not _REQUEST_ID_PATTERN.match(request_id or ""):
            raise ArtifactError(
                f"Invalid request_id {request_id!r}: use letters, digits, '.', '_', '-' "
                "(starting with a letter or digit, max 128 characters) - it becomes a "
                "directory name."
            )
        return request_id

    @staticmethod
    def _validate_filename(filename: str) -> str:
        name = (filename or "").strip()
        if not name or name in {".", ".."}:
            raise ArtifactError("Artifact filename must be a non-empty file name.")
        if _UNSAFE_FILENAME_PATTERN.search(name):
            raise ArtifactError(
                f"Invalid artifact filename {filename!r}: path separators, control "
                'characters and <>:"|?* are not allowed (it becomes a file name '
                "and part of a subagent:// URI)."
            )
        return name

    def _unique_target(self, directory: Path, filename: str) -> Path:
        """Collision-safe target: ``report.png`` -> ``report--1.png`` -> ..."""
        candidate = directory / filename
        if not candidate.exists():
            return candidate
        stem = Path(filename).stem
        suffix = Path(filename).suffix
        counter = 1
        while True:
            candidate = directory / f"{stem}--{counter}{suffix}"
            if not candidate.exists():
                return candidate
            counter += 1

    # -- public API --------------------------------------------------------------------

    async def save(
        self,
        request_id: str,
        filename: str,
        data: bytes,
        mime_type: str | None = None,
    ) -> ArtifactRecord:
        """Atomically save *data*; returns the ``SavedFile`` row + inline block.

        ``inline`` is a ``MediaBlock`` (base64 payload) when ``len(data)`` is
        at or under ``inline_threshold_bytes``, else ``None``.
        """
        safe_request_id = self._validate_request_id(request_id)
        safe_filename = self._validate_filename(filename)
        directory = self.output_dir / safe_request_id
        target = self._unique_target(directory, safe_filename)
        await asyncio.to_thread(atomic_write_bytes, target, data)
        uri = f"subagent://outputs/{safe_request_id}/{target.name}"
        saved = SavedFile(
            path=str(target),
            uri=uri,
            filename=target.name,
            mime_type=mime_type,
            size_bytes=len(data),
        )
        inline: MediaBlock | None = None
        if len(data) <= self.inline_threshold_bytes:
            inline = MediaBlock(
                mime_type=mime_type or "application/octet-stream",
                data=b64.b64encode(data).decode("ascii"),
                filename=target.name,
            )
        return ArtifactRecord(saved=saved, inline=inline)
