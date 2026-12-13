"""SP-03 AttachmentResolver tests (plans/SP-03 acceptance criteria 1).

All offline: path/base64 sources use tmp files, URL sources use
``httpx.MockTransport`` (no network, no real DNS - IP-literal hosts only,
plus one monkeypatched ``getaddrinfo`` case).
"""

from __future__ import annotations

import base64
import socket
from pathlib import Path

import httpx
import pytest

from file_fixtures import BIN_BYTES, TEXT_FILES, TINY_PNG, write_corpus
from subagent_mcp.core.errors import (
    AttachmentDecodeError,
    AttachmentNotAllowedError,
    AttachmentReadError,
    AttachmentTooLargeError,
    URLFetchError,
)
from subagent_mcp.core.files import (
    AttachmentResolver,
    FilePipelinePolicy,
    URLDownloader,
    detect_mime,
)
from subagent_mcp.schema import Attachment, CapabilityFlags, FileIOPolicy, SourceType

URL_CAPS = CapabilityFlags(url_inputs=True, vision=True, audio=True, video=True, pdf=True)
NO_URL_CAPS = CapabilityFlags(vision=True)


def policy_for(tmp_path: Path, **overrides) -> FilePipelinePolicy:
    defaults = {"allowed_read_dirs": (tmp_path,)}
    defaults.update(overrides)
    return FilePipelinePolicy(**defaults)


def attachment_for(source: SourceType, data: str, **kw) -> Attachment:
    return Attachment(source_type=source, data=data, **kw)


# ---------------------------------------------------------------------------
# path source
# ---------------------------------------------------------------------------


async def test_path_read_inside_allowlist(tmp_path):
    paths = write_corpus(tmp_path)
    resolver = AttachmentResolver(policy_for(tmp_path))
    resolved = await resolver.resolve(attachment_for(SourceType.PATH, str(paths["notes.txt"])))
    assert resolved.data == TEXT_FILES["notes.txt"]
    assert resolved.mime_type == "text/plain"
    assert resolved.filename == "notes.txt"
    assert resolved.size_bytes == len(TEXT_FILES["notes.txt"])
    assert resolved.source_type is SourceType.PATH


async def test_path_explicit_filename_wins(tmp_path):
    paths = write_corpus(tmp_path, ["notes.txt"])
    resolver = AttachmentResolver(policy_for(tmp_path))
    resolved = await resolver.resolve(
        attachment_for(SourceType.PATH, str(paths["notes.txt"]), filename="report.txt")
    )
    assert resolved.filename == "report.txt"


async def test_path_outside_allowlist_rejected(tmp_path):
    outside = tmp_path.parent / "outside.txt"
    outside.write_bytes(b"secret")
    resolver = AttachmentResolver(policy_for(tmp_path))
    with pytest.raises(AttachmentNotAllowedError) as excinfo:
        await resolver.resolve(attachment_for(SourceType.PATH, str(outside)))
    assert str(tmp_path) in str(excinfo.value)
    outside.unlink()


async def test_path_traversal_rejected(tmp_path):
    inner = tmp_path / "inner"
    inner.mkdir()
    outside = tmp_path.parent / "outside-trav.txt"
    outside.write_bytes(b"secret")
    resolver = AttachmentResolver(policy_for(tmp_path))
    with pytest.raises(AttachmentNotAllowedError):
        await resolver.resolve(
            attachment_for(SourceType.PATH, str(inner / ".." / ".." / outside.name))
        )
    outside.unlink()


async def test_path_symlink_escape_rejected(tmp_path):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    target = tmp_path.parent / "linked-target.txt"
    target.write_bytes(b"escaped")
    link = allowed / "link.txt"
    link.symlink_to(target)
    resolver = AttachmentResolver(policy_for(tmp_path, allowed_read_dirs=(allowed,)))
    with pytest.raises(AttachmentNotAllowedError):
        await resolver.resolve(attachment_for(SourceType.PATH, str(link)))
    target.unlink()


async def test_path_empty_allowlist_defaults_to_cwd_sandbox(tmp_path, monkeypatch):
    sandbox = tmp_path / "cwd"
    sandbox.mkdir()
    (sandbox / "inside.txt").write_bytes(b"ok")
    outside_file = tmp_path / "outside.txt"
    outside_file.write_bytes(b"no")
    monkeypatch.chdir(sandbox)
    resolver = AttachmentResolver(FilePipelinePolicy())  # empty allowlist
    resolved = await resolver.resolve(attachment_for(SourceType.PATH, "inside.txt"))
    assert resolved.data == b"ok"
    with pytest.raises(AttachmentNotAllowedError):
        await resolver.resolve(attachment_for(SourceType.PATH, str(outside_file)))


async def test_path_directory_rejected(tmp_path):
    resolver = AttachmentResolver(policy_for(tmp_path))
    with pytest.raises(AttachmentReadError, match="directory"):
        await resolver.resolve(attachment_for(SourceType.PATH, str(tmp_path)))


async def test_path_missing_file_rejected(tmp_path):
    resolver = AttachmentResolver(policy_for(tmp_path))
    with pytest.raises(AttachmentReadError, match="does not exist"):
        await resolver.resolve(attachment_for(SourceType.PATH, str(tmp_path / "nope.txt")))


async def test_path_per_file_cap(tmp_path):
    big = tmp_path / "big.bin"
    big.write_bytes(b"x" * 1000)
    resolver = AttachmentResolver(policy_for(tmp_path, max_file_bytes=8))
    with pytest.raises(AttachmentTooLargeError) as excinfo:
        await resolver.resolve(attachment_for(SourceType.PATH, str(big)))
    assert excinfo.value.kind == "per-file"
    assert excinfo.value.limit == 8


async def test_path_magic_wins_over_extension(tmp_path):
    fake = tmp_path / "notes.txt"
    fake.write_bytes(TINY_PNG)  # PNG bytes with a .txt name
    resolver = AttachmentResolver(policy_for(tmp_path))
    resolved = await resolver.resolve(attachment_for(SourceType.PATH, str(fake)))
    assert resolved.mime_type == "image/png"


async def test_path_explicit_hint_when_magic_unknown(tmp_path):
    weird = tmp_path / "thing.weird"
    weird.write_bytes(b"hello")
    resolver = AttachmentResolver(policy_for(tmp_path))
    resolved = await resolver.resolve(
        attachment_for(SourceType.PATH, str(weird), mime_type="text/custom")
    )
    assert resolved.mime_type == "text/custom"


async def test_path_octet_stream_fallback(tmp_path):
    weird = tmp_path / "thing.weird"
    weird.write_bytes(BIN_BYTES)
    resolver = AttachmentResolver(policy_for(tmp_path))
    resolved = await resolver.resolve(attachment_for(SourceType.PATH, str(weird)))
    assert resolved.mime_type == "application/octet-stream"


# ---------------------------------------------------------------------------
# base64 source
# ---------------------------------------------------------------------------


async def test_base64_decode_and_mime():
    resolver = AttachmentResolver(FilePipelinePolicy())
    resolved = await resolver.resolve(
        attachment_for(SourceType.BASE64, base64.b64encode(TINY_PNG).decode(), filename="a.png")
    )
    assert resolved.data == TINY_PNG
    assert resolved.mime_type == "image/png"
    assert resolved.size_bytes == len(TINY_PNG)


async def test_base64_strict_rejects_invalid():
    resolver = AttachmentResolver(FilePipelinePolicy())
    with pytest.raises(AttachmentDecodeError):
        await resolver.resolve(attachment_for(SourceType.BASE64, "not base64!!!"))


async def test_base64_strict_rejects_whitespace():
    resolver = AttachmentResolver(FilePipelinePolicy())
    encoded = base64.b64encode(b"hi").decode() + "\n"  # MIME-style newline
    with pytest.raises(AttachmentDecodeError):
        await resolver.resolve(attachment_for(SourceType.BASE64, encoded))


async def test_base64_inline_cap():
    resolver = AttachmentResolver(FilePipelinePolicy(max_inline_base64_bytes=4))
    encoded = base64.b64encode(b"12345").decode()  # 5 decoded bytes > cap
    with pytest.raises(AttachmentTooLargeError) as excinfo:
        await resolver.resolve(attachment_for(SourceType.BASE64, encoded))
    assert excinfo.value.kind == "inline base64"
    assert excinfo.value.limit == 4


async def test_base64_default_filename_from_mime():
    resolver = AttachmentResolver(FilePipelinePolicy())
    resolved = await resolver.resolve(
        attachment_for(SourceType.BASE64, base64.b64encode(TINY_PNG).decode())
    )
    assert resolved.filename == "attachment.png"


# ---------------------------------------------------------------------------
# url source
# ---------------------------------------------------------------------------


def mock_transport(status_body: dict[str, tuple[int, bytes, dict[str, str]]]):
    """Build an httpx.MockTransport routing exact paths to canned responses."""

    def handler(request: httpx.Request) -> httpx.Response:
        entry = status_body.get(request.url.path)
        if entry is None:
            return httpx.Response(404)
        status, body, headers = entry
        return httpx.Response(status, content=body, headers=headers)

    return httpx.MockTransport(handler)


async def test_url_passthrough_when_provider_supports_it():
    resolver = AttachmentResolver(FilePipelinePolicy(), capabilities=URL_CAPS)
    resolved = await resolver.resolve(
        attachment_for(SourceType.URL, "http://93.184.216.34/img.png")
    )
    assert resolved.source_type is SourceType.URL
    assert resolved.data is None
    assert resolved.url == "http://93.184.216.34/img.png"
    assert resolved.mime_type == "image/png"  # guessed from the filename
    assert resolved.filename == "img.png"


async def test_url_passthrough_only_for_media_classes(tmp_path):
    # text must download even with url_inputs: the router needs bytes for a text block
    transport = mock_transport({"/notes.txt": (200, TEXT_FILES["notes.txt"], {})})
    resolver = AttachmentResolver(
        FilePipelinePolicy(),
        capabilities=URL_CAPS,
        downloader=URLDownloader(transport=transport),
    )
    resolved = await resolver.resolve(
        attachment_for(SourceType.URL, "http://93.184.216.34/notes.txt")
    )
    assert resolved.data == TEXT_FILES["notes.txt"]
    assert resolved.size_bytes == len(TEXT_FILES["notes.txt"])


async def test_url_download_without_url_capability():
    transport = mock_transport({"/a.png": (200, TINY_PNG, {})})
    resolver = AttachmentResolver(
        FilePipelinePolicy(),
        capabilities=NO_URL_CAPS,
        downloader=URLDownloader(transport=transport),
    )
    resolved = await resolver.resolve(attachment_for(SourceType.URL, "http://93.184.216.34/a.png"))
    assert resolved.data == TINY_PNG
    assert resolved.mime_type == "image/png"  # magic wins over the .png guess anyway


async def test_url_ssrf_blocks_private_and_link_local():
    resolver = AttachmentResolver(FilePipelinePolicy())  # guard on by default
    for url in (
        "http://127.0.0.1/x.png",
        "http://169.254.169.254/latest/meta-data",
        "http://10.1.2.3/x.png",
        "http://192.168.0.5/x.png",
        "http://[::1]/x.png",
    ):
        with pytest.raises(URLFetchError, match="SSRF"):
            await resolver.resolve(attachment_for(SourceType.URL, url))


async def test_url_ssrf_can_be_disabled_for_trusted_networks():
    transport = mock_transport({"/x.png": (200, TINY_PNG, {})})
    resolver = AttachmentResolver(
        FilePipelinePolicy(),
        downloader=URLDownloader(transport=transport, ssrf_guard=False),
    )
    resolved = await resolver.resolve(attachment_for(SourceType.URL, "http://127.0.0.1/x.png"))
    assert resolved.data == TINY_PNG


async def test_url_ssrf_checks_hostname_via_dns(monkeypatch):
    resolver = AttachmentResolver(FilePipelinePolicy())
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **kw: [(None, None, None, None, ("10.0.0.7", 0))],
    )
    with pytest.raises(URLFetchError, match="SSRF"):
        await resolver.resolve(attachment_for(SourceType.URL, "http://internal.example/x.png"))


async def test_url_http_error_status():
    transport = mock_transport({})
    resolver = AttachmentResolver(
        FilePipelinePolicy(), downloader=URLDownloader(transport=transport)
    )
    with pytest.raises(URLFetchError, match="HTTP 404"):
        await resolver.resolve(attachment_for(SourceType.URL, "http://93.184.216.34/gone.png"))


async def test_url_download_cap_mid_stream():
    transport = mock_transport({"/big.png": (200, b"y" * 100, {})})
    resolver = AttachmentResolver(
        FilePipelinePolicy(max_file_bytes=8),
        downloader=URLDownloader(transport=transport),
    )
    with pytest.raises(URLFetchError, match="cap"):
        await resolver.resolve(attachment_for(SourceType.URL, "http://93.184.216.34/big.png"))


async def test_url_redirect_into_private_is_blocked():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/start":
            return httpx.Response(302, headers={"location": "http://127.0.0.1/evil.png"})
        return httpx.Response(200, content=TINY_PNG)

    resolver = AttachmentResolver(
        FilePipelinePolicy(), downloader=URLDownloader(transport=httpx.MockTransport(handler))
    )
    with pytest.raises(URLFetchError, match="SSRF"):
        await resolver.resolve(attachment_for(SourceType.URL, "http://93.184.216.34/start"))


async def test_url_too_many_redirects():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "/loop"})

    resolver = AttachmentResolver(
        FilePipelinePolicy(max_file_bytes=1024),
        downloader=URLDownloader(transport=httpx.MockTransport(handler), max_redirects=2),
    )
    with pytest.raises(URLFetchError, match="redirects"):
        await resolver.resolve(attachment_for(SourceType.URL, "http://93.184.216.34/loop"))


async def test_url_rejects_non_http_scheme():
    resolver = AttachmentResolver(FilePipelinePolicy())
    with pytest.raises(URLFetchError, match="scheme"):
        await resolver.resolve(attachment_for(SourceType.URL, "ftp://93.184.216.34/x.png"))


async def test_url_content_type_hint_when_magic_unknown():
    transport = mock_transport(
        {"/data": (200, BIN_BYTES, {"content-type": "application/json; charset=utf-8"})}
    )
    resolver = AttachmentResolver(
        FilePipelinePolicy(), downloader=URLDownloader(transport=transport)
    )
    resolved = await resolver.resolve(
        attachment_for(SourceType.URL, "http://93.184.216.34/data", filename="data.bin")
    )
    assert resolved.mime_type == "application/json"  # header hint, charset stripped


async def test_url_filename_derivation():
    # httpx decodes request.url.path, so the mock keys the decoded form
    transport = mock_transport({"/a b.png": (200, TINY_PNG, {}), "/": (200, TINY_PNG, {})})
    resolver = AttachmentResolver(
        FilePipelinePolicy(), downloader=URLDownloader(transport=transport)
    )
    resolved = await resolver.resolve(
        attachment_for(SourceType.URL, "http://93.184.216.34/a%20b.png")
    )
    assert resolved.filename == "a b.png"
    resolved = await resolver.resolve(attachment_for(SourceType.URL, "http://93.184.216.34/"))
    assert resolved.filename == "download"


# ---------------------------------------------------------------------------
# resolve_all totals + policy conversion
# ---------------------------------------------------------------------------


async def test_resolve_all_total_cap(tmp_path):
    write_corpus(tmp_path, ["notes.txt", "notes.md"])
    resolver = AttachmentResolver(policy_for(tmp_path, max_total_bytes=12))
    attachments = [
        attachment_for(SourceType.PATH, str(tmp_path / "notes.txt")),
        attachment_for(SourceType.PATH, str(tmp_path / "notes.md")),
    ]
    with pytest.raises(AttachmentTooLargeError) as excinfo:
        await resolver.resolve_all(attachments)
    assert excinfo.value.kind == "total"


async def test_resolve_all_keeps_order(tmp_path):
    write_corpus(tmp_path)
    resolver = AttachmentResolver(policy_for(tmp_path))
    attachments = [
        attachment_for(SourceType.PATH, str(tmp_path / name))
        for name in ("notes.txt", "data.json", "notes.md")
    ]
    resolved = await resolver.resolve_all(attachments)
    assert [r.filename for r in resolved] == ["notes.txt", "data.json", "notes.md"]


def test_policy_from_file_io_policy():
    file_io = FileIOPolicy(
        output_dir="/tmp/out",
        allowed_read_dirs=["/data/one", "/data/two"],
        max_inline_base64_bytes=1234,
    )
    policy = FilePipelinePolicy.from_file_io_policy(file_io)
    assert policy.allowed_read_dirs == (Path("/data/one"), Path("/data/two"))
    assert policy.max_inline_base64_bytes == 1234
    assert policy.output_dir == Path("/tmp/out")
    # untouched caps keep their defaults
    assert policy.max_file_bytes > 0 and policy.max_total_bytes > 0


def test_detect_mime_precedence():
    assert detect_mime(TINY_PNG)[0] == "image/png"  # magic wins over everything
    mime, confident = detect_mime(BIN_BYTES, filename="x.weird", explicit="text/plain")
    assert (mime, confident) == ("text/plain", False)
    mime, _ = detect_mime(BIN_BYTES, filename="data.json")
    assert mime == "application/json"
    mime, _ = detect_mime(BIN_BYTES)
    assert mime == "application/octet-stream"
