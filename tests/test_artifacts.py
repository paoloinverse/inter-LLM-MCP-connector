"""SP-03 ArtifactSink tests (plans/SP-03 acceptance criterion 3).

Round-trip: saved file readable; URI matches the plan §3.2 template exactly
(``subagent://outputs/{request_id}/{filename}``); inline MediaBlock under the
threshold; validation + collision behavior.
"""

from __future__ import annotations

import base64
from pathlib import Path

import platformdirs
import pytest

from file_fixtures import TINY_PNG
from subagent_mcp.core.artifacts import (
    DEFAULT_INLINE_ARTIFACT_BYTES,
    ArtifactSink,
    default_output_dir,
)
from subagent_mcp.core.errors import ArtifactError


async def test_round_trip_path_and_uri_match_spec_template(tmp_path):
    sink = ArtifactSink(tmp_path)
    record = await sink.save("req-42", "report.png", TINY_PNG, "image/png")
    target = tmp_path / "req-42" / "report.png"
    assert target.exists()
    assert target.read_bytes() == TINY_PNG  # saved file readable
    assert record.saved.path == str(target)
    assert record.saved.uri == "subagent://outputs/req-42/report.png"  # spec 3.2 exact
    assert record.saved.filename == "report.png"
    assert record.saved.mime_type == "image/png"
    assert record.saved.size_bytes == len(TINY_PNG)


async def test_inline_block_under_threshold(tmp_path):
    sink = ArtifactSink(tmp_path)
    record = await sink.save("req-1", "img.png", TINY_PNG, "image/png")
    assert record.inline is not None
    assert record.inline.type == "media"
    assert record.inline.mime_type == "image/png"
    assert base64.b64decode(record.inline.data or "") == TINY_PNG
    assert record.inline.filename == "img.png"


async def test_no_inline_block_over_threshold(tmp_path):
    sink = ArtifactSink(tmp_path, inline_threshold_bytes=4)
    record = await sink.save("req-1", "big.bin", b"12345", "application/octet-stream")
    assert record.inline is None
    assert record.saved.size_bytes == 5
    assert (tmp_path / "req-1" / "big.bin").read_bytes() == b"12345"


async def test_inline_threshold_is_inclusive(tmp_path):
    sink = ArtifactSink(tmp_path, inline_threshold_bytes=5)
    record = await sink.save("req-1", "exact.bin", b"12345")
    assert record.inline is not None  # len == threshold -> inline (<=)


async def test_non_image_under_threshold_still_gets_media_block(tmp_path):
    # SP-04 decides rendering (ImageContent vs base64 block); the sink inlines
    # any payload under the threshold as a MediaBlock.
    sink = ArtifactSink(tmp_path)
    record = await sink.save("req-1", "data.json", b'{"a": 1}', "application/json")
    assert record.inline is not None
    assert record.inline.mime_type == "application/json"


async def test_missing_mime_defaults_to_octet_stream(tmp_path):
    sink = ArtifactSink(tmp_path)
    record = await sink.save("req-1", "x.bin", b"\x00\x01")
    assert record.saved.mime_type is None
    assert record.inline is not None
    assert record.inline.mime_type == "application/octet-stream"


@pytest.mark.parametrize("bad_id", ["../evil", "a b", "", "-lead", "x" * 129, "req/1", "r\\1"])
async def test_request_id_validation(tmp_path, bad_id):
    sink = ArtifactSink(tmp_path)
    with pytest.raises(ArtifactError, match="Invalid request_id"):
        await sink.save(bad_id, "f.png", TINY_PNG)


@pytest.mark.parametrize(
    "bad_name", ["a/b.png", "..", ".", "bad<name>.png", 'q"uote.png', "tab\tx.png", ""]
)
async def test_filename_validation(tmp_path, bad_name):
    sink = ArtifactSink(tmp_path)
    with pytest.raises(ArtifactError):
        await sink.save("req-1", bad_name, TINY_PNG)


async def test_filename_with_spaces_allowed(tmp_path):
    sink = ArtifactSink(tmp_path)
    record = await sink.save("req-1", "my report.png", TINY_PNG, "image/png")
    assert (tmp_path / "req-1" / "my report.png").exists()
    assert record.saved.uri == "subagent://outputs/req-1/my report.png"


async def test_collision_gets_deterministic_suffix(tmp_path):
    sink = ArtifactSink(tmp_path)
    first = await sink.save("req-1", "r.png", TINY_PNG, "image/png")
    second = await sink.save("req-1", "r.png", b"\x00\x01", "image/png")
    assert first.saved.filename == "r.png"
    assert second.saved.filename == "r--1.png"
    assert second.saved.uri == "subagent://outputs/req-1/r--1.png"
    assert (tmp_path / "req-1" / "r.png").read_bytes() == TINY_PNG  # first intact
    assert (tmp_path / "req-1" / "r--1.png").read_bytes() == b"\x00\x01"
    third = await sink.save("req-1", "r.png", b"\x02", "image/png")
    assert third.saved.filename == "r--2.png"


async def test_collision_suffix_preserves_dotted_stem(tmp_path):
    sink = ArtifactSink(tmp_path)
    await sink.save("req-1", "a.b.png", TINY_PNG)
    second = await sink.save("req-1", "a.b.png", b"\x00")
    assert second.saved.filename == "a.b--1.png"


async def test_request_dirs_are_isolated(tmp_path):
    sink = ArtifactSink(tmp_path)
    await sink.save("req-a", "f.png", TINY_PNG)
    await sink.save("req-b", "f.png", TINY_PNG)
    assert (tmp_path / "req-a" / "f.png").exists()
    assert (tmp_path / "req-b" / "f.png").exists()


async def test_no_temp_files_left_behind(tmp_path):
    sink = ArtifactSink(tmp_path)
    await sink.save("req-1", "f.png", TINY_PNG)
    leftovers = list((tmp_path / "req-1").glob("*.tmp"))
    assert leftovers == []


def test_default_output_dir_is_user_data_outputs():
    expected = Path(platformdirs.user_data_dir("subagent-mcp")) / "outputs"
    assert default_output_dir() == expected


def test_sink_without_output_dir_uses_default():
    sink = ArtifactSink()
    assert sink.output_dir == default_output_dir()
    assert sink.inline_threshold_bytes == DEFAULT_INLINE_ARTIFACT_BYTES


async def test_negative_inline_threshold_rejected(tmp_path):
    with pytest.raises(ArtifactError, match="inline_threshold_bytes"):
        ArtifactSink(tmp_path, inline_threshold_bytes=-1)
