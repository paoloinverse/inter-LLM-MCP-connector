"""Attachment resolution pipeline (SP-03, spec section 5.1).

Turns the three kernel ``Attachment.source_type`` values into bytes the SP-02
adapters (and the SP-03 MIME router) can consume:

* ``path``   - read from disk (aiofiles, capped streaming reads); directory
  allowlist enforced; MIME via mimetypes + ``filetype`` magic bytes;
* ``base64`` - strict decode validation; inline size cap (kernel default 4 MB);
* ``url``    - passed through when the provider declares ``url_inputs`` and
  the class is media, otherwise streamed into a buffer via httpx with an SSRF
  guard (default on) and a hard size cap.

Security/durability notes (plans/SP-03 risk note): resolution never buffers
beyond the configured caps - path reads stop at ``max_file_bytes + 1`` and
downloads abort mid-stream as soon as the cap is exceeded. The allowlist is
checked *after* ``Path.resolve()`` (so ``..`` and symlink escapes are caught)
and *before* any file I/O. An empty ``allowed_read_dirs`` policy means the
current working directory is the sandbox (the "SP-03 default policy" the
kernel ``FileIOPolicy`` docs promise).

MIME precedence: ``filetype`` magic bytes > explicit ``mime_type`` hint >
``mimetypes`` filename guess > ``application/octet-stream`` (magic wins on
mismatch, per spec 5.1).
"""

from __future__ import annotations

import base64 as b64
import ipaddress
import mimetypes
import posixpath
import socket
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urljoin, urlparse

import aiofiles
import filetype
import httpx
from pydantic import BaseModel, ConfigDict

from ..schema import (
    DEFAULT_MAX_INLINE_BASE64_BYTES,
    Attachment,
    CapabilityFlags,
    FileIOPolicy,
    SourceType,
)
from .errors import (
    AttachmentDecodeError,
    AttachmentNotAllowedError,
    AttachmentReadError,
    AttachmentTooLargeError,
    URLFetchError,
)
from .mimerouter import MIMEClass, classify_mime

#: Per-file cap for ``path`` reads and ``url`` downloads (bytes).
DEFAULT_MAX_FILE_BYTES = 32 * 1024 * 1024
#: Total cap across all attachments of one request (bytes).
DEFAULT_MAX_TOTAL_BYTES = 64 * 1024 * 1024
#: Default httpx timeout for URL downloads (seconds).
DEFAULT_URL_TIMEOUT_SEC = 30.0
#: Manual redirect budget before giving up (SSRF guard re-checks every hop).
DEFAULT_MAX_REDIRECTS = 3

#: MIME classes eligible for URL pass-through (text must download: the router
#: needs bytes to build a text block; binaries need bytes for detection).
_PASSTHROUGH_CLASSES = frozenset(
    {MIMEClass.IMAGE, MIMEClass.AUDIO, MIMEClass.VIDEO, MIMEClass.PDF}
)


@dataclass(frozen=True)
class FilePipelinePolicy:
    """Runtime I/O policy for the resolver (superset of ``FileIOPolicy``).

    ``output_dir`` rides along for convenience (the artifact sink reads it);
    the resolver itself only uses the read-side fields.
    """

    allowed_read_dirs: tuple[Path, ...] = ()
    max_inline_base64_bytes: int = DEFAULT_MAX_INLINE_BASE64_BYTES
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES
    output_dir: Path | None = None

    @classmethod
    def from_file_io_policy(cls, policy: FileIOPolicy) -> FilePipelinePolicy:
        """Build from the persisted ``state.json`` policy (SP-01 ``FileIOPolicy``)."""
        return cls(
            allowed_read_dirs=tuple(Path(d).expanduser() for d in policy.allowed_read_dirs),
            max_inline_base64_bytes=policy.max_inline_base64_bytes,
            output_dir=Path(policy.output_dir).expanduser() if policy.output_dir else None,
        )


class ResolvedAttachment(BaseModel):
    """Outcome of resolving one kernel ``Attachment``.

    ``data`` is ``None`` only for URL pass-through (``url`` then carries the
    remote reference for adapters with ``url_inputs``); ``size_bytes`` is
    ``None`` in that case too (nothing was downloaded).
    """

    model_config = ConfigDict(extra="forbid")

    source_type: SourceType
    filename: str
    mime_type: str
    data: bytes | None = None
    url: str | None = None
    size_bytes: int | None = None


def detect_mime(
    data: bytes,
    *,
    filename: str | None = None,
    explicit: str | None = None,
) -> tuple[str, bool]:
    """Resolve the MIME type of *data*; returns ``(mime_type, magic_confident)``.

    Precedence: ``filetype`` magic bytes (authoritative - wins on mismatch),
    then the caller's explicit hint, then the ``mimetypes`` filename guess,
    then ``application/octet-stream``.
    """
    magic = filetype.guess(data)
    if magic is not None and magic.mime:
        return magic.mime.lower(), True
    if explicit:
        cleaned = explicit.split(";", 1)[0].strip().lower()
        if cleaned:
            return cleaned, False
    if filename:
        guessed, _encoding = mimetypes.guess_type(filename)
        if guessed:
            return guessed.lower(), False
    return "application/octet-stream", False


def _default_filename(mime_type: str) -> str:
    """Placeholder name for unnamed base64 attachments: ``attachment.png``..."""
    ext = mimetypes.guess_extension(mime_type) or ".bin"
    return f"attachment{ext}"


def _filename_from_url(parsed: Any) -> str:
    """Last path segment of a URL, percent-decoded; ``download`` when absent."""
    base = posixpath.basename(parsed.path or "")
    base = unquote(base).strip()
    if not base or base in {".", ".."}:
        return "download"
    return base


class URLDownloader:
    """Streaming httpx downloader with SSRF guard and hard size cap.

    ``transport`` is injectable for offline tests (``httpx.MockTransport``).
    Redirects are followed manually (``follow_redirects=False``) so the SSRF
    guard re-checks *every* hop - a public URL must not be able to bounce the
    download into a private address.
    """

    def __init__(
        self,
        *,
        transport: Any | None = None,
        timeout_sec: float = DEFAULT_URL_TIMEOUT_SEC,
        max_redirects: int = DEFAULT_MAX_REDIRECTS,
        ssrf_guard: bool = True,
    ) -> None:
        self.transport = transport
        self.timeout_sec = timeout_sec
        self.max_redirects = max_redirects
        self.ssrf_guard = ssrf_guard

    def _check_ssrf(self, url: str) -> None:
        """Reject private/loopback/link-local/reserved/multicast/unspecified targets."""
        parsed = urlparse(url)
        host = parsed.hostname
        if not host:
            raise URLFetchError(url, "URL has no hostname")
        try:
            infos = socket.getaddrinfo(host, None)
        except socket.gaierror as exc:
            raise URLFetchError(url, f"DNS resolution failed: {exc}") from exc
        for info in infos:
            address = info[4][0]
            try:
                ip = ipaddress.ip_address(address)
            except ValueError:  # pragma: no cover - getaddrinfo yields IP literals
                continue
            if (
                ip.is_private
                or ip.is_loopback
                or ip.is_link_local
                or ip.is_reserved
                or ip.is_multicast
                or ip.is_unspecified
            ):
                raise URLFetchError(
                    url,
                    f"target address {address} is private/link-local/reserved "
                    "(SSRF guard; disable with ssrf_guard=False for trusted networks)",
                )

    async def fetch(self, url: str, *, max_bytes: int) -> tuple[bytes, str | None]:
        """Download *url* streaming; returns ``(data, content_type_header)``.

        Raises :class:`URLFetchError` on bad scheme, SSRF-guard violations,
        HTTP errors, redirect loops and cap violations (checked mid-stream).
        """
        current = url
        client_kwargs: dict[str, Any] = {
            "timeout": self.timeout_sec,
            "follow_redirects": False,
        }
        if self.transport is not None:
            client_kwargs["transport"] = self.transport
        async with httpx.AsyncClient(**client_kwargs) as client:
            for _hop in range(self.max_redirects + 1):
                parsed = urlparse(current)
                if parsed.scheme not in ("http", "https"):
                    raise URLFetchError(
                        current, f"unsupported URL scheme {parsed.scheme!r} (http/https only)"
                    )
                if self.ssrf_guard:
                    self._check_ssrf(current)
                async with client.stream("GET", current) as response:
                    if response.status_code in (301, 302, 303, 307, 308):
                        location = response.headers.get("location")
                        if not location:
                            raise URLFetchError(
                                current, f"redirect {response.status_code} without Location"
                            )
                        current = urljoin(current, location)
                        continue
                    if response.status_code >= 400:
                        raise URLFetchError(
                            current, f"HTTP {response.status_code} from remote host"
                        )
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in response.aiter_bytes(65536):
                        total += len(chunk)
                        if total > max_bytes:
                            raise URLFetchError(
                                current,
                                f"body exceeds the download cap of {max_bytes:,} bytes",
                            )
                        chunks.append(chunk)
                    content_type = response.headers.get("content-type")
                    return b"".join(chunks), content_type
            raise URLFetchError(
                url, f"too many redirects (>{self.max_redirects}) - refusing to follow"
            )


class AttachmentResolver:
    """Resolves kernel ``Attachment`` references into :class:`ResolvedAttachment`.

    ``capabilities`` is optional and only used for the URL pass-through
    decision (``url_inputs``); without it, every URL source is downloaded
    (conservative). ``downloader`` is injectable for offline tests.
    """

    def __init__(
        self,
        policy: FilePipelinePolicy | None = None,
        *,
        capabilities: CapabilityFlags | None = None,
        downloader: URLDownloader | None = None,
        ssrf_guard: bool = True,
    ) -> None:
        self.policy = policy or FilePipelinePolicy()
        self.capabilities = capabilities
        self._downloader = downloader
        self.ssrf_guard = ssrf_guard

    # -- public API -----------------------------------------------------------

    async def resolve_all(self, attachments: list[Attachment]) -> list[ResolvedAttachment]:
        """Resolve every attachment; enforces the *total* size cap (order kept)."""
        resolved: list[ResolvedAttachment] = []
        total = 0
        for attachment in attachments:
            item = await self.resolve(attachment)
            total += item.size_bytes or 0
            if total > self.policy.max_total_bytes:
                raise AttachmentTooLargeError(
                    "Total attachment size", self.policy.max_total_bytes, "total"
                )
            resolved.append(item)
        return resolved

    async def resolve(self, attachment: Attachment) -> ResolvedAttachment:
        """Resolve a single attachment according to its ``source_type``."""
        if attachment.source_type is SourceType.PATH:
            return await self._resolve_path(attachment)
        if attachment.source_type is SourceType.BASE64:
            return self._resolve_base64(attachment)
        return await self._resolve_url(attachment)

    # -- path ------------------------------------------------------------------

    def _allowed_dirs(self) -> list[Path]:
        """Effective allowlist; empty policy => CWD sandbox (documented default)."""
        if self.policy.allowed_read_dirs:
            return [d.expanduser().resolve() for d in self.policy.allowed_read_dirs]
        return [Path.cwd().resolve()]

    async def _resolve_path(self, attachment: Attachment) -> ResolvedAttachment:
        raw = attachment.data
        path = Path(raw).expanduser()
        resolved = path.resolve()  # strict=False: missing paths still resolve lexically
        allowed = self._allowed_dirs()
        if not any(resolved == d or resolved.is_relative_to(d) for d in allowed):
            raise AttachmentNotAllowedError(raw, [str(d) for d in allowed])
        filename = attachment.filename or resolved.name or "attachment"
        if resolved.is_dir():
            raise AttachmentReadError(raw, "path is a directory")
        cap = self.policy.max_file_bytes
        try:
            async with aiofiles.open(resolved, "rb") as handle:
                data = await handle.read(cap + 1)  # one byte over the cap detects overflow
        except FileNotFoundError as exc:
            raise AttachmentReadError(raw, "file does not exist") from exc
        except IsADirectoryError as exc:
            raise AttachmentReadError(raw, "path is a directory") from exc
        except PermissionError as exc:
            raise AttachmentReadError(raw, "permission denied") from exc
        except OSError as exc:
            raise AttachmentReadError(raw, str(exc)) from exc
        if len(data) > cap:
            raise AttachmentTooLargeError(f"Attachment {filename!r}", cap, "per-file")
        mime_type, _magic = detect_mime(
            data, filename=filename, explicit=attachment.mime_type
        )
        return ResolvedAttachment(
            source_type=SourceType.PATH,
            filename=filename,
            mime_type=mime_type,
            data=data,
            size_bytes=len(data),
        )

    # -- base64 ------------------------------------------------------------------

    def _resolve_base64(self, attachment: Attachment) -> ResolvedAttachment:
        try:
            data = b64.b64decode(attachment.data, validate=True)
        except Exception as exc:
            raise AttachmentDecodeError(
                f"Attachment is not valid base64 (strict alphabet, no whitespace): {exc}"
            ) from exc
        cap = self.policy.max_inline_base64_bytes
        if len(data) > cap:
            raise AttachmentTooLargeError(
                "Inline base64 attachment", cap, "inline base64"
            )
        mime_type, _magic = detect_mime(
            data, filename=attachment.filename, explicit=attachment.mime_type
        )
        filename = attachment.filename or _default_filename(mime_type)
        return ResolvedAttachment(
            source_type=SourceType.BASE64,
            filename=filename,
            mime_type=mime_type,
            data=data,
            size_bytes=len(data),
        )

    # -- url -----------------------------------------------------------------------

    async def _resolve_url(self, attachment: Attachment) -> ResolvedAttachment:
        url = attachment.data.strip()
        if not url:
            raise URLFetchError(attachment.data, "URL is empty")
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            raise URLFetchError(url, f"unsupported URL scheme {parsed.scheme!r} (http/https only)")
        filename = attachment.filename or _filename_from_url(parsed)
        hint = attachment.mime_type
        if hint is None:
            guessed, _ = mimetypes.guess_type(filename)
            hint = guessed
        caps = self.capabilities
        if caps is not None and caps.url_inputs:
            klass = classify_mime(hint, filename)
            if klass in _PASSTHROUGH_CLASSES:
                # Pass-through: adapters with url_inputs fetch the URL themselves.
                mime_type, _magic = detect_mime(b"", filename=filename, explicit=hint)
                return ResolvedAttachment(
                    source_type=SourceType.URL,
                    filename=filename,
                    mime_type=mime_type,
                    data=None,
                    url=url,
                    size_bytes=None,
                )
            # Text classes fall through to download (the router needs bytes to
            # build a text block); binaries too (MIME detection needs bytes).
        downloader = self._downloader or URLDownloader(ssrf_guard=self.ssrf_guard)
        data, content_type = await downloader.fetch(url, max_bytes=self.policy.max_file_bytes)
        explicit = attachment.mime_type
        if explicit is None and content_type:
            explicit = content_type
        mime_type, _magic = detect_mime(data, filename=filename, explicit=explicit)
        return ResolvedAttachment(
            source_type=SourceType.URL,
            filename=filename,
            mime_type=mime_type,
            data=data,
            url=url,
            size_bytes=len(data),
        )
