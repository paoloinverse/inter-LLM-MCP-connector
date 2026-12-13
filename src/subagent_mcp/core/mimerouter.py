"""MIME-type routing (SP-03, spec section 5.2).

Resolved attachments are classified and routed by provider capability:

* **native multimodal** (image/audio/video/PDF) -> a kernel ``Attachment``
  ready for ``NormalizedRequest.attachments``: base64 inline bytes, or the
  original URL when the resolver passed it through (provider ``url_inputs``);
* **text / code / JSON** -> UTF-8 ``TextBlock`` with a deterministic filename
  header; the orchestrator (SP-04) splices these into the prompt or content;
* **unsupported binaries** -> :class:`UnsupportedMIMEError` unless a
  text-extraction plugin (``pypdf``, ``python-docx``; ``subagent-mcp[extract]``
  extra) is registered and yields text.

Dependency note: ``core.files`` imports :func:`classify_mime` at runtime (URL
pass-through decision), while ``ResolvedAttachment`` is referenced here only
under ``TYPE_CHECKING`` - the two modules never form an import cycle.
"""

from __future__ import annotations

import base64 as b64
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Literal

from ..schema import Attachment, CapabilityFlags, SourceType, TextBlock
from .errors import AttachmentDecodeError, UnsupportedMIMEError

if TYPE_CHECKING:  # pragma: no cover - typing only, keeps the cycle away
    from .files import ResolvedAttachment


class MIMEClass(StrEnum):
    """Routing class of a resolved attachment (spec section 5.2)."""

    IMAGE = "image"
    AUDIO = "audio"
    VIDEO = "video"
    PDF = "pdf"
    TEXT = "text"
    BINARY = "binary"


#: MIME classes that map to a ``CapabilityFlags`` attribute (media gate).
_CAPABILITY_BY_CLASS: dict[MIMEClass, str] = {
    MIMEClass.IMAGE: "vision",
    MIMEClass.AUDIO: "audio",
    MIMEClass.VIDEO: "video",
    MIMEClass.PDF: "pdf",
    MIMEClass.TEXT: "text_files",
}

#: Exact MIME types treated as plain text/code beyond the ``text/`` prefix.
_TEXT_EXACT_MIMES = frozenset(
    {
        "application/json",
        "application/xml",
        "application/javascript",
        "application/typescript",
        "application/yaml",
        "application/x-yaml",
        "application/toml",
        "application/sql",
        "application/x-sh",
        "application/x-python",
        "application/vnd.mozilla.xul+xml",
    }
)

#: File extensions whose MIME may be missing/ambiguous but are clearly code/text.
_CODE_EXTENSIONS = frozenset(
    {
        ".py", ".rs", ".go", ".java", ".kt", ".c", ".h", ".cpp", ".hpp", ".cs",
        ".rb", ".php", ".swift", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".sh",
        ".bash", ".zsh", ".ps1", ".sql", ".toml", ".ini", ".cfg", ".yaml",
        ".yml", ".xml", ".csv", ".tsv", ".log", ".ipynb", ".vue", ".svelte",
        ".scss", ".sass", ".less", ".pl", ".lua", ".r", ".asm", ".s", ".tf",
        ".gradle", ".groovy", ".dart", ".ex", ".exs", ".erl", ".hs", ".ml",
        ".clj", ".cljs", ".el", ".awk", ".sed", ".bat", ".cmd", ".mk",
    }
)

#: DOCX mime handled by the optional ``python-docx`` extraction plugin.
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def classify_mime(mime_type: str | None, filename: str | None = None) -> MIMEClass:
    """Classify a resolved attachment into a routing class.

    Media prefixes win; ``application/pdf`` is its own class; ``text/*`` plus
    a pragmatic set of structured/code MIME types and file extensions become
    ``TEXT``; everything else is ``BINARY`` (extraction-plugin territory).
    """
    mime = (mime_type or "").lower().split(";", 1)[0].strip()
    if mime.startswith("image/"):
        return MIMEClass.IMAGE
    if mime.startswith("audio/"):
        return MIMEClass.AUDIO
    if mime.startswith("video/"):
        return MIMEClass.VIDEO
    if mime == "application/pdf":
        return MIMEClass.PDF
    if mime.startswith("text/") or mime in _TEXT_EXACT_MIMES:
        return MIMEClass.TEXT
    if filename:
        suffix = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        if suffix and f".{suffix}" in _CODE_EXTENSIONS:
            return MIMEClass.TEXT
    return MIMEClass.BINARY


# ---------------------------------------------------------------------------
# text-extraction plugins (optional ``extract`` extra)
# ---------------------------------------------------------------------------

#: Callable turning raw bytes into extracted text. Returning ``None`` signals
#: "plugin not installed / extraction unavailable" so the router raises a
#: clean, actionable error instead of an ImportError traceback.
ExtractFn = Callable[[bytes], "str | None"]


def _extract_pdf(data: bytes) -> str | None:
    try:
        from io import BytesIO

        from pypdf import PdfReader
    except ImportError:
        return None
    try:
        reader = PdfReader(BytesIO(data))
        return "\n".join((page.extract_text() or "") for page in reader.pages)
    except Exception:
        return None


def _extract_docx(data: bytes) -> str | None:
    try:
        from io import BytesIO

        import docx
    except ImportError:
        return None
    try:
        document = docx.Document(BytesIO(data))
        return "\n".join(paragraph.text for paragraph in document.paragraphs)
    except Exception:
        return None


#: Default registry: mime type -> (plugin label, extractor). Swap entries
#: (``monkeypatch.setitem``) to test extraction paths without the real deps.
DEFAULT_EXTRACTORS: dict[str, tuple[str, ExtractFn]] = {
    "application/pdf": ("pypdf", _extract_pdf),
    DOCX_MIME: ("python-docx", _extract_docx),
}


def render_text_block(
    filename: str,
    mime_type: str,
    size_bytes: int | None,
    text: str,
    *,
    note: str | None = None,
) -> str:
    """Deterministic text-block body: filename header line + payload (golden).

    Plain text::

        --- attachment: notes.md (text/markdown, 512 bytes) ---
        <content>

    Extraction-plugin output adds the plugin label::

        --- attachment: report.pdf (application/pdf, 20480 bytes, extracted via pypdf) ---
    """
    size = size_bytes if size_bytes is not None else len(text.encode("utf-8"))
    header = f"--- attachment: {filename} ({mime_type}, {size} bytes"
    if note:
        header += f", {note}"
    header += ") ---"
    return f"{header}\n{text}"


# ---------------------------------------------------------------------------
# routing results
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Routed:
    """One resolved attachment after routing.

    ``kind == "media"`` -> ``attachment`` is a kernel ``Attachment`` (base64
    inline or URL pass-through) for ``NormalizedRequest.attachments``;
    ``kind == "text"`` -> ``block`` is a ``TextBlock`` for the orchestrator.
    """

    kind: Literal["media", "text"]
    attachment: Attachment | None = None
    block: TextBlock | None = None


@dataclass(frozen=True)
class RoutedBatch:
    """Result of routing a whole attachment list (order preserved)."""

    attachments: list[Attachment] = field(default_factory=list)
    text_blocks: list[TextBlock] = field(default_factory=list)


class MIMERouter:
    """Capability-gated router from resolved attachments to kernel blocks."""

    def __init__(
        self,
        *,
        extractors: dict[str, tuple[str, ExtractFn]] | None = None,
    ) -> None:
        self.extractors = DEFAULT_EXTRACTORS if extractors is None else extractors

    # -- single attachment ---------------------------------------------------

    def route(self, resolved: ResolvedAttachment, caps: CapabilityFlags) -> Routed:
        """Route one resolved attachment; raises on unsupported classes.

        A media class whose capability is disabled is *not* an immediate dead
        end: if an extraction plugin covers the MIME (pypdf for PDFs), the
        attachment degrades to an extracted text block instead.
        """
        klass = classify_mime(resolved.mime_type, resolved.filename)
        if klass is MIMEClass.TEXT:
            return self._route_text(resolved, caps)
        if klass is MIMEClass.BINARY:
            return self._route_binary(resolved, caps)
        flag = _CAPABILITY_BY_CLASS[klass]
        if getattr(caps, flag):
            return self._route_media(resolved, caps)
        if resolved.mime_type in self.extractors:
            return self._route_binary(resolved, caps)
        raise UnsupportedMIMEError(
            resolved.mime_type,
            resolved.filename,
            f"provider capability '{flag}' is not enabled for this provider/model",
        )

    def route_all(
        self, resolved_list: list[ResolvedAttachment], caps: CapabilityFlags
    ) -> RoutedBatch:
        """Route a list; media lands in ``attachments``, text in ``text_blocks``."""
        batch = RoutedBatch()
        for resolved in resolved_list:
            routed = self.route(resolved, caps)
            if routed.kind == "media" and routed.attachment is not None:
                batch.attachments.append(routed.attachment)
            elif routed.block is not None:
                batch.text_blocks.append(routed.block)
        return batch

    # -- per-class routing ----------------------------------------------------

    def _route_media(self, resolved: ResolvedAttachment, caps: CapabilityFlags) -> Routed:
        # Caller guarantees the class capability is enabled (see route()).
        if resolved.url is not None and resolved.data is None:
            # Resolver pass-through (caps.url_inputs): hand the URL to the
            # adapter as a kernel URL attachment; adapters narrow further.
            return Routed(
                kind="media",
                attachment=Attachment(
                    source_type=SourceType.URL,
                    data=resolved.url,
                    mime_type=resolved.mime_type,
                    filename=resolved.filename,
                ),
            )
        if resolved.data is None:
            raise UnsupportedMIMEError(
                resolved.mime_type,
                resolved.filename,
                "attachment bytes were not resolved (no data, no URL)",
            )
        return Routed(
            kind="media",
            attachment=Attachment(
                source_type=SourceType.BASE64,
                data=b64.b64encode(resolved.data).decode("ascii"),
                mime_type=resolved.mime_type,
                filename=resolved.filename,
            ),
        )

    def _route_text(self, resolved: ResolvedAttachment, caps: CapabilityFlags) -> Routed:
        if not caps.text_files:
            raise UnsupportedMIMEError(
                resolved.mime_type,
                resolved.filename,
                "provider capability 'text_files' is not enabled for this provider/model",
            )
        if resolved.data is None:
            raise UnsupportedMIMEError(
                resolved.mime_type,
                resolved.filename,
                "text attachments must be downloaded before routing (no bytes, no URL)",
            )
        try:
            text = resolved.data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise AttachmentDecodeError(
                f"Attachment {resolved.filename!r} is not valid UTF-8 text "
                f"({resolved.mime_type}): {exc}"
            ) from exc
        if text.startswith("\ufeff"):
            text = text[1:]  # strip UTF-8 BOM
        body = render_text_block(
            resolved.filename, resolved.mime_type, resolved.size_bytes, text
        )
        return Routed(kind="text", block=TextBlock(text=body))

    def _route_binary(self, resolved: ResolvedAttachment, caps: CapabilityFlags) -> Routed:
        entry = self.extractors.get(resolved.mime_type)
        if entry is not None:
            label, extract = entry
            if resolved.data is None:
                raise UnsupportedMIMEError(
                    resolved.mime_type,
                    resolved.filename,
                    "text attachments must be downloaded before extraction (no bytes)",
                )
            text = extract(resolved.data)
            if text is None:
                raise UnsupportedMIMEError(
                    resolved.mime_type,
                    resolved.filename,
                    f"text-extraction plugin '{label}' is not installed - "
                    "pip install 'subagent-mcp[extract]' (pypdf, python-docx)",
                )
            body = render_text_block(
                resolved.filename,
                resolved.mime_type,
                resolved.size_bytes,
                text,
                note=f"extracted via {label}",
            )
            return Routed(kind="text", block=TextBlock(text=body))
        raise UnsupportedMIMEError(
            resolved.mime_type,
            resolved.filename,
            "no provider capability and no text-extraction plugin covers this binary type",
        )
