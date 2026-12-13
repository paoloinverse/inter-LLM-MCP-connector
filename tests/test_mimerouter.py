"""SP-03 MIMERouter tests (plans/SP-03 acceptance criterion 2: routing table).

Each MIME class x provider capability set must land on the expected block
type; text headers are golden-tested; extraction-plugin paths run against
injected fakes (and the real pypdf absence is asserted deterministically).
"""

from __future__ import annotations

import base64 as b64
import importlib.util

import pytest

from file_fixtures import BIN_BYTES, TEXT_FILES, TINY_PDF, TINY_PNG
from subagent_mcp.core.errors import AttachmentDecodeError, UnsupportedMIMEError
from subagent_mcp.core.files import ResolvedAttachment
from subagent_mcp.core.mimerouter import (
    DOCX_MIME,
    MIMEClass,
    MIMERouter,
    classify_mime,
    render_text_block,
)
from subagent_mcp.schema import CapabilityFlags, SourceType

PYPDF_INSTALLED = importlib.util.find_spec("pypdf") is not None

FULL_CAPS = CapabilityFlags(
    vision=True, audio=True, video=True, pdf=True, text_files=True
)
NO_MEDIA_CAPS = CapabilityFlags(
    vision=False, audio=False, video=False, pdf=False, text_files=True
)


def resolved(mime: str, data: bytes | None, *, filename: str = "f.bin",
             url: str | None = None, size: int | None = None) -> ResolvedAttachment:
    return ResolvedAttachment(
        source_type=SourceType.BASE64 if data is not None else SourceType.URL,
        filename=filename,
        mime_type=mime,
        data=data,
        url=url,
        size_bytes=size if size is not None else (len(data) if data is not None else None),
    )


# ---------------------------------------------------------------------------
# classify_mime unit table
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mime", "filename", "expected"),
    [
        ("image/png", "a.png", MIMEClass.IMAGE),
        ("image/jpeg", None, MIMEClass.IMAGE),
        ("audio/wav", "s.wav", MIMEClass.AUDIO),
        ("video/mp4", "v.mp4", MIMEClass.VIDEO),
        ("application/pdf", "d.pdf", MIMEClass.PDF),
        ("text/plain", "a.txt", MIMEClass.TEXT),
        ("text/markdown; charset=utf-8", "a.md", MIMEClass.TEXT),  # params stripped
        ("application/json", "d.json", MIMEClass.TEXT),
        ("application/xml", None, MIMEClass.TEXT),
        (None, "script.py", MIMEClass.TEXT),  # extension fallback
        (None, "Makefile碎片.py", MIMEClass.TEXT),
        ("application/octet-stream", "thing.weird", MIMEClass.BINARY),
        ("application/zip", "a.zip", MIMEClass.BINARY),
        (DOCX_MIME, "doc.docx", MIMEClass.BINARY),  # extraction territory
        (None, None, MIMEClass.BINARY),
    ],
)
def test_classify_mime_table(mime, filename, expected):
    assert classify_mime(mime, filename) is expected


# ---------------------------------------------------------------------------
# media routing per capability
# ---------------------------------------------------------------------------


def test_image_routes_to_base64_attachment_when_vision():
    router = MIMERouter()
    routed = router.route(resolved("image/png", TINY_PDF, filename="img.png"), FULL_CAPS)
    assert routed.kind == "media"
    att = routed.attachment
    assert att is not None
    assert att.source_type is SourceType.BASE64
    assert b64.b64decode(att.data) == TINY_PDF
    assert att.mime_type == "image/png"
    assert att.filename == "img.png"


@pytest.mark.parametrize(
    ("mime", "flag"),
    [
        ("image/png", "vision"),
        ("audio/wav", "audio"),
        ("video/mp4", "video"),
        ("application/pdf", "pdf"),
    ],
)
def test_media_without_capability_raises(mime, flag):
    router = MIMERouter()
    with pytest.raises(UnsupportedMIMEError, match=flag):
        router.route(resolved(mime, BIN_BYTES), NO_MEDIA_CAPS)


def test_media_with_full_caps_routes_all_classes():
    router = MIMERouter()
    for mime in ("image/png", "audio/wav", "video/mp4", "application/pdf"):
        routed = router.route(resolved(mime, BIN_BYTES), FULL_CAPS)
        assert routed.kind == "media", mime


def test_url_passthrough_becomes_url_attachment():
    router = MIMERouter()
    routed = router.route(
        resolved("image/png", None, filename="img.png", url="http://93.184.216.34/img.png"),
        FULL_CAPS,
    )
    assert routed.kind == "media"
    assert routed.attachment is not None
    assert routed.attachment.source_type is SourceType.URL
    assert routed.attachment.data == "http://93.184.216.34/img.png"


# ---------------------------------------------------------------------------
# text routing (golden headers)
# ---------------------------------------------------------------------------


def test_text_block_golden_header():
    router = MIMERouter()
    routed = router.route(
        resolved("text/plain", b"hello world\n", filename="notes.txt"), FULL_CAPS
    )
    assert routed.kind == "text"
    assert routed.block is not None
    assert routed.block.text == (
        "--- attachment: notes.txt (text/plain, 12 bytes) ---\nhello world\n"
    )


def test_json_and_code_route_as_text():
    router = MIMERouter()
    for mime, filename in (
        ("application/json", "data.json"),
        ("text/x-python", "script.py"),
        ("application/octet-stream", "script.py"),  # extension fallback
    ):
        routed = router.route(resolved(mime, b"x = 1\n", filename=filename), FULL_CAPS)
        assert routed.kind == "text", (mime, filename)
        assert filename in routed.block.text.splitlines()[0]


def test_text_without_text_files_capability_raises():
    router = MIMERouter()
    caps = CapabilityFlags(text_files=False)
    with pytest.raises(UnsupportedMIMEError, match="text_files"):
        router.route(resolved("text/plain", b"hi", filename="a.txt"), caps)


def test_invalid_utf8_text_raises_decode_error():
    router = MIMERouter()
    with pytest.raises(AttachmentDecodeError, match="UTF-8"):
        router.route(
            resolved("text/plain", b"\xff\xfe\x00bad", filename="a.txt"), FULL_CAPS
        )


def test_bom_is_stripped():
    router = MIMERouter()
    routed = router.route(
        resolved("text/plain", "\ufeffhello".encode("utf-8"), filename="a.txt"), FULL_CAPS
    )
    assert routed.block.text.endswith("\nhello")


# ---------------------------------------------------------------------------
# binary + extraction plugins
# ---------------------------------------------------------------------------


def test_binary_without_extractor_raises():
    router = MIMERouter(extractors={})
    with pytest.raises(UnsupportedMIMEError, match="no text-extraction plugin"):
        router.route(resolved("application/zip", BIN_BYTES, filename="a.zip"), FULL_CAPS)


def test_pdf_extraction_plugin_path():
    router = MIMERouter(
        extractors={"application/pdf": ("pypdf", lambda data: "extracted page text")}
    )
    routed = router.route(resolved("application/pdf", TINY_PDF, filename="r.pdf"), NO_MEDIA_CAPS)
    assert routed.kind == "text"
    assert routed.block.text == (
        "--- attachment: r.pdf (application/pdf, "
        f"{len(TINY_PDF)} bytes, extracted via pypdf) ---\nextracted page text"
    )


def test_docx_extraction_plugin_path():
    router = MIMERouter(
        extractors={DOCX_MIME: ("python-docx", lambda data: "docx body")}
    )
    routed = router.route(
        resolved(DOCX_MIME, BIN_BYTES, filename="doc.docx"), FULL_CAPS
    )
    assert routed.kind == "text"
    assert "extracted via python-docx" in routed.block.text.splitlines()[0]


def test_extractor_returning_none_means_plugin_missing():
    router = MIMERouter(extractors={"application/pdf": ("pypdf", lambda data: None)})
    with pytest.raises(UnsupportedMIMEError, match=r"subagent-mcp\[extract\]"):
        router.route(resolved("application/pdf", TINY_PDF, filename="r.pdf"), NO_MEDIA_CAPS)


@pytest.mark.skipif(PYPDF_INSTALLED, reason="pypdf installed: None-path not reachable")
def test_real_default_extractor_reports_clean_error_without_pypdf():
    router = MIMERouter()  # default registry; pypdf not installed in this venv
    with pytest.raises(UnsupportedMIMEError, match="not installed"):
        router.route(resolved("application/pdf", TINY_PDF, filename="r.pdf"), NO_MEDIA_CAPS)


# ---------------------------------------------------------------------------
# batching + rendering helpers
# ---------------------------------------------------------------------------


def test_route_all_batches_media_and_text_in_order():
    router = MIMERouter()
    items = [
        resolved("image/png", TINY_PDF, filename="a.png"),
        resolved("text/plain", b"hi", filename="b.txt"),
        resolved("video/mp4", BIN_BYTES, filename="c.mp4"),
        resolved("application/json", b"{}", filename="d.json"),
    ]
    batch = router.route_all(items, FULL_CAPS)
    assert [a.filename for a in batch.attachments] == ["a.png", "c.mp4"]
    assert len(batch.text_blocks) == 2
    assert "b.txt" in batch.text_blocks[0].text
    assert "d.json" in batch.text_blocks[1].text


def test_render_text_block_goldens():
    plain = render_text_block("a.txt", "text/plain", 5, "hello")
    assert plain == "--- attachment: a.txt (text/plain, 5 bytes) ---\nhello"
    noted = render_text_block(
        "r.pdf", "application/pdf", 99, "text", note="extracted via pypdf"
    )
    assert noted == (
        "--- attachment: r.pdf (application/pdf, 99 bytes, "
        "extracted via pypdf) ---\ntext"
    )
    sized = render_text_block("a.txt", "text/plain", None, "hello")
    assert "5 bytes" in sized.splitlines()[0]  # falls back to encoded length


# ---------------------------------------------------------------------------
# routing table against the REAL SP-02 capability presets (plans/SP-03
# acceptance criterion 2: each MIME class -> expected block per provider set)
# ---------------------------------------------------------------------------

from subagent_mcp.providers.base import (  # noqa: E402
    ANTHROPIC_CAPABILITIES,
    DEEPSEEK_CAPABILITIES,
    GEMINI_CAPABILITIES,
    OPENAI_CAPABILITIES,
)

PRESET_CORPUS = [
    # (mime, filename, expected) - expected: "media" | "text" | "error"
    ("image/png", "photo.png", "media"),
    ("audio/wav", "sound.wav", "media"),
    ("video/mp4", "movie.mp4", "media"),
    ("application/pdf", "doc.pdf", "media"),
    ("text/plain", "notes.txt", "text"),
    ("application/octet-stream", "blob.bin", "error"),
]

# Preset -> per-MIME expectation (derived from the flags in providers.base).
_PRESET_EXPECTATIONS = {
    "openai": {"image/png": "media", "audio/wav": "media", "video/mp4": "error",
               "application/pdf": "error", "text/plain": "text"},
    "deepseek": {"image/png": "error", "audio/wav": "error", "video/mp4": "error",
                 "application/pdf": "error", "text/plain": "text"},
    "anthropic": {"image/png": "media", "audio/wav": "error", "video/mp4": "error",
                  "application/pdf": "media", "text/plain": "text"},
    "gemini": {"image/png": "media", "audio/wav": "media", "video/mp4": "media",
               "application/pdf": "media", "text/plain": "text"},
}
_PRESETS = {
    "openai": OPENAI_CAPABILITIES,
    "deepseek": DEEPSEEK_CAPABILITIES,
    "anthropic": ANTHROPIC_CAPABILITIES,
    "gemini": GEMINI_CAPABILITIES,
}


@pytest.mark.parametrize("preset_name", sorted(_PRESETS))
@pytest.mark.parametrize(("mime", "filename", "expected_class"), PRESET_CORPUS)
def test_routing_table_per_provider_preset(preset_name, mime, filename, expected_class):
    """The full routing table, checked against every SP-02 provider preset."""
    caps = _PRESETS[preset_name]
    expectations = _PRESET_EXPECTATIONS[preset_name]
    expected = expectations.get(mime, expected_class)
    resolved = ResolvedAttachment(
        source_type=SourceType.PATH,
        filename=filename,
        mime_type=mime,
        data=TEXT_FILES["notes.txt"] if mime == "text/plain" else TINY_PNG,
        size_bytes=None,
    )
    router = MIMERouter()  # default extractors; pypdf absent here anyway
    if expected == "error":
        with pytest.raises(UnsupportedMIMEError):
            router.route(resolved, caps)
    else:
        routed = router.route(resolved, caps)
        assert routed.kind == expected
