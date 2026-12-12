"""SP-03 Gemini Files API lifecycle tests (plans/SP-03 acceptance criterion 4).

Order verified with a fake adapter + injected clock/sleep (no SDK, no network):
upload -> poll-ACTIVE -> run -> cleanup, including cleanup on failure.
"""

from __future__ import annotations

import base64
import io
from types import SimpleNamespace

import pytest

from provider_fixtures import RecordingCall
from subagent_mcp.providers.errors import ProviderError
from subagent_mcp.providers.gemini import GeminiAdapter
from subagent_mcp.providers.gemini_files import (
    GeminiFileLifecycle,
    RemoteGeminiFile,
    build_file_part,
)


class FakeGeminiAdapter:
    """Records every Files API call in order; canned states per get() call."""

    def __init__(self, states=None, *, upload_error=None, delete_error=None,
                 nameless_upload=False):
        self.events: list[tuple] = []
        self.states = list(states or ["ACTIVE"])
        self._state_idx = 0
        self.upload_error = upload_error
        self.delete_error = delete_error
        self.nameless_upload = nameless_upload

    async def upload_file(self, *, filename, data, mime_type):
        self.events.append(("upload", filename, mime_type, len(data)))
        if self.upload_error is not None:
            raise self.upload_error
        if self.nameless_upload:
            return SimpleNamespace(name="", uri=None)
        return SimpleNamespace(
            name=f"files/{filename}",
            uri=f"https://files.example/{filename}",
            size_bytes=len(data),
        )

    async def get_file(self, name):
        self.events.append(("get", name))
        state = self.states[min(self._state_idx, len(self.states) - 1)]
        self._state_idx += 1
        return SimpleNamespace(state=state, error=None)

    async def delete_file(self, name):
        self.events.append(("delete", name))
        if self.delete_error is not None:
            raise self.delete_error
        return SimpleNamespace()


class FakeSleep:
    def __init__(self):
        self.intervals: list[float] = []

    async def __call__(self, seconds):
        self.intervals.append(seconds)


class FakeClock:
    """Advances by ``step`` seconds on every read (drives the timeout path)."""

    def __init__(self, step: float = 10.0):
        self.t = 0.0
        self.step = step

    def __call__(self):
        self.t += self.step
        return self.t


def spec(filename="a.png", data=b"\x89PNG", mime="image/png"):
    from subagent_mcp.providers.gemini_files import GeminiFileSpec

    return GeminiFileSpec(filename=filename, data=data, mime_type=mime)


async def test_happy_path_order_upload_poll_run_cleanup():
    adapter = FakeGeminiAdapter(states=["ACTIVE"])
    lifecycle = GeminiFileLifecycle(adapter, sleep=FakeSleep(), monotonic=lambda: 0.0)
    result = await lifecycle.run([spec()], lambda remote: _record(adapter, remote, "result"))
    assert result == "result"
    assert [e[0] for e in adapter.events] == ["upload", "get", "run", "delete"]
    assert adapter.events[0] == ("upload", "a.png", "image/png", 4)
    assert adapter.events[1] == ("get", "files/a.png")
    assert adapter.events[3] == ("delete", "files/a.png")


async def _record(adapter: FakeGeminiAdapter, remote: list[RemoteGeminiFile], value):
    adapter.events.append(("run", len(remote)))
    assert remote[0].name == "files/a.png"
    assert remote[0].uri == "https://files.example/a.png"
    assert remote[0].mime_type == "image/png"
    assert remote[0].size_bytes == 4
    return value


async def test_poll_backoff_doubles_until_active():
    adapter = FakeGeminiAdapter(states=["PROCESSING", "PROCESSING", "ACTIVE"])
    sleep = FakeSleep()
    lifecycle = GeminiFileLifecycle(adapter, sleep=sleep, monotonic=lambda: 0.0)
    await lifecycle.run([spec()], lambda remote: _record(adapter, remote, "ok"))
    assert sleep.intervals == [0.5, 1.0]  # exponential backoff from 0.5s
    assert [e[0] for e in adapter.events] == ["upload", "get", "get", "get", "run", "delete"]


async def test_poll_backoff_is_capped():
    adapter = FakeGeminiAdapter(states=["PROCESSING"] * 6 + ["ACTIVE"])
    sleep = FakeSleep()
    lifecycle = GeminiFileLifecycle(adapter, sleep=sleep, monotonic=lambda: 0.0)
    await lifecycle.run([spec()], lambda remote: _record(adapter, remote, "ok"))
    assert sleep.intervals == [0.5, 1.0, 2.0, 4.0, 8.0, 8.0]  # ceiling at 8s


async def test_failed_state_raises_and_still_cleans_up():
    adapter = FakeGeminiAdapter(states=["FAILED"])
    lifecycle = GeminiFileLifecycle(adapter, sleep=FakeSleep(), monotonic=lambda: 0.0)
    with pytest.raises(ProviderError, match="processing failed"):
        await lifecycle.run([spec()], lambda remote: _record(adapter, remote, "never"))
    assert ("delete", "files/a.png") in adapter.events  # cleanup ran despite failure


async def test_run_failure_propagates_and_cleans_up():
    adapter = FakeGeminiAdapter(states=["ACTIVE"])
    lifecycle = GeminiFileLifecycle(adapter, sleep=FakeSleep(), monotonic=lambda: 0.0)

    async def boom(remote):
        adapter.events.append(("run", 0))
        raise RuntimeError("inference exploded")

    with pytest.raises(RuntimeError, match="inference exploded"):
        await lifecycle.run([spec()], boom)
    assert [e[0] for e in adapter.events] == ["upload", "get", "run", "delete"]


async def test_poll_timeout_raises_and_cleans_up():
    adapter = FakeGeminiAdapter(states=["PROCESSING"])
    lifecycle = GeminiFileLifecycle(
        adapter,
        poll_timeout_sec=25.0,
        sleep=FakeSleep(),
        monotonic=FakeClock(step=10.0),
    )
    with pytest.raises(ProviderError, match="timed out"):
        await lifecycle.run([spec()], lambda remote: _record(adapter, remote, "never"))
    assert ("delete", "files/a.png") in adapter.events


async def test_upload_without_name_raises_nothing_to_clean():
    adapter = FakeGeminiAdapter(nameless_upload=True)
    lifecycle = GeminiFileLifecycle(adapter, sleep=FakeSleep(), monotonic=lambda: 0.0)
    with pytest.raises(ProviderError, match="no resource name"):
        await lifecycle.run([spec()], lambda remote: _record(adapter, remote, "never"))
    assert [e[0] for e in adapter.events] == ["upload"]  # nothing uploaded successfully


async def test_second_upload_failure_cleans_first():
    adapter = FakeGeminiAdapter()
    original_upload = adapter.upload_file
    calls = {"n": 0}

    async def flaky_upload(**kw):
        calls["n"] += 1
        if calls["n"] == 2:
            adapter.events.append(("upload", kw["filename"], kw["mime_type"], len(kw["data"])))
            raise RuntimeError("quota")
        return await original_upload(**kw)

    adapter.upload_file = flaky_upload
    lifecycle = GeminiFileLifecycle(adapter, sleep=FakeSleep(), monotonic=lambda: 0.0)
    with pytest.raises(RuntimeError, match="quota"):
        await lifecycle.run(
            [spec("a.png"), spec("b.png", b"data2", "image/png")],
            lambda remote: _record(adapter, remote, "never"),
        )
    # first file uploaded, second failed -> finally removed the first
    assert ("delete", "files/a.png") in adapter.events
    assert ("delete", "files/b.png") not in adapter.events


async def test_cleanup_error_suppressed_by_default():
    adapter = FakeGeminiAdapter(states=["ACTIVE"], delete_error=RuntimeError("404 gone"))
    lifecycle = GeminiFileLifecycle(adapter, sleep=FakeSleep(), monotonic=lambda: 0.0)
    result = await lifecycle.run([spec()], lambda remote: _record(adapter, remote, "ok"))
    assert result == "ok"  # cleanup failure never masks a successful run


async def test_cleanup_error_reported_to_callback():
    adapter = FakeGeminiAdapter(states=["ACTIVE"], delete_error=RuntimeError("404 gone"))
    seen: list[tuple] = []
    lifecycle = GeminiFileLifecycle(
        adapter,
        sleep=FakeSleep(),
        monotonic=lambda: 0.0,
        on_cleanup_error=lambda name, exc: seen.append((name, str(exc))),
    )
    await lifecycle.run([spec()], lambda remote: _record(adapter, remote, "ok"))
    assert seen == [("files/a.png", "404 gone")]


async def test_cleanup_error_does_not_mask_original_exception():
    adapter = FakeGeminiAdapter(states=["ACTIVE"], delete_error=RuntimeError("cleanup died"))
    lifecycle = GeminiFileLifecycle(adapter, sleep=FakeSleep(), monotonic=lambda: 0.0)

    async def boom(remote):
        raise RuntimeError("original")

    with pytest.raises(RuntimeError, match="original"):
        await lifecycle.run([spec()], boom)


async def test_multi_file_order_uploads_then_polls_then_runs_then_cleans():
    adapter = FakeGeminiAdapter(states=["ACTIVE", "ACTIVE"])
    lifecycle = GeminiFileLifecycle(adapter, sleep=FakeSleep(), monotonic=lambda: 0.0)
    await lifecycle.run(
        [spec("a.png"), spec("b.png", b"\x00", "image/png")],
        lambda remote: _record(adapter, remote, "ok"),
    )
    assert [e[0] for e in adapter.events] == [
        "upload", "upload", "get", "get", "run", "delete", "delete",
    ]


def test_build_file_part_uses_file_data_uri():
    from google.genai import types as gt

    remote = RemoteGeminiFile(
        name="files/a.png",
        uri="https://files.example/a.png",
        mime_type="image/png",
        filename="a.png",
    )
    part = build_file_part(remote)
    assert isinstance(part, gt.Part)
    assert part.file_data.file_uri == "https://files.example/a.png"
    assert part.file_data.mime_type == "image/png"
    assert part.file_data.display_name == "a.png"


def test_build_file_part_without_uri_raises():
    remote = RemoteGeminiFile(
        name="files/a.png", uri=None, mime_type="image/png", filename="a.png"
    )
    with pytest.raises(ProviderError, match="no URI"):
        build_file_part(remote)


# ---------------------------------------------------------------------------
# the adapter-side primitives the lifecycle consumes (SP-02 hook, now real)
# ---------------------------------------------------------------------------


async def test_adapter_upload_file_uses_bytesio_and_config():
    upload = RecordingCall(result=SimpleNamespace(name="files/ok"))
    fake_client = SimpleNamespace(aio=SimpleNamespace(files=SimpleNamespace(upload=upload)))
    adapter = GeminiAdapter(base_url="https://gemini.test", client=fake_client)
    result = await adapter.upload_file(filename="a.png", data=b"\x89PNG", mime_type="image/png")
    assert result.name == "files/ok"
    kwargs = upload.calls[0]
    assert isinstance(kwargs["file"], io.BytesIO)
    assert kwargs["file"].read() == b"\x89PNG"
    assert kwargs["config"].mime_type == "image/png"
    assert kwargs["config"].display_name == "a.png"


async def test_adapter_get_and_delete_file_wrappers():
    get = RecordingCall(result=SimpleNamespace(name="files/a.png", state="ACTIVE"))
    delete = RecordingCall(result=SimpleNamespace())
    fake_client = SimpleNamespace(
        aio=SimpleNamespace(files=SimpleNamespace(get=get, delete=delete))
    )
    adapter = GeminiAdapter(base_url="https://gemini.test", client=fake_client)
    assert (await adapter.get_file(name="files/a.png")).state == "ACTIVE"
    assert get.calls[0] == {"name": "files/a.png"}
    await adapter.delete_file(name="files/a.png")
    assert delete.calls[0] == {"name": "files/a.png"}


def test_base64_fixture_still_valid():
    # guard: the fixture corpus must stay decodable for resolver/router tests
    assert base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
    )[:4] == b"\x89PNG"


# ---------------------------------------------------------------------------
# SP-04: GeminiAdapter.complete() wires the lifecycle for large media (spec 5.2)
# ---------------------------------------------------------------------------

from provider_fixtures import FakeGeminiClient, gemini_response_fixture  # noqa: E402


def _b64(size: int) -> str:
    return base64.b64encode(b"x" * size).decode("ascii")


def _video_request(size_b64: str) -> "NormalizedRequest":
    from subagent_mcp.schema import NormalizedRequest

    return NormalizedRequest.model_validate(
        {
            "request_id": "req-files",
            "model": "gemini-2.5-pro",
            "prompt": "describe this clip",
            "attachments": [
                {
                    "source_type": "base64",
                    "data": size_b64,
                    "mime_type": "video/mp4",
                    "filename": "clip.mp4",
                }
            ],
        }
    )


class TestAdapterFilesFlow:
    """complete() routes over-threshold media through the Files API."""

    async def test_large_media_uses_files_api_and_cleans_up(self):
        from provider_fixtures import gemini_response_fixture

        client = FakeGeminiClient(
            generate_result=gemini_response_fixture(), files_states=["ACTIVE"]
        )
        adapter = GeminiAdapter(
            base_url="https://generativelanguage.googleapis.com",
            api_key="gemin-test-key",
            client=client,
        )
        adapter.files_api_min_bytes = 16  # test threshold: 32 raw bytes > 16

        response = await adapter.complete(_video_request(_b64(32)))

        assert len(client.files_upload_calls) == 1
        upload = client.files_upload_calls[0]
        assert upload["data"] == b"x" * 32
        assert upload["mime_type"] == "video/mp4"
        assert upload["display_name"] == "clip.mp4"
        # cleanup ran in the finally block
        assert client.files_delete_calls == ["files/1"]
        # inference referenced the remote file, not inline bytes
        parts = client.generate_calls[0]["contents"][0].parts
        assert parts[0].text == "describe this clip"
        assert parts[1].inline_data is None
        assert parts[1].file_data.file_uri == "https://files.example/1"
        assert parts[1].file_data.mime_type == "video/mp4"
        assert [block.type for block in response.content] == ["text"]

    async def test_large_media_polls_until_active(self):
        from provider_fixtures import gemini_response_fixture

        client = FakeGeminiClient(
            generate_result=gemini_response_fixture(),
            files_states=["PROCESSING", "PROCESSING", "ACTIVE"],
        )
        adapter = GeminiAdapter(
            base_url="https://generativelanguage.googleapis.com",
            api_key="gemin-test-key",
            client=client,
            # keep the test fast: shrink the backoff ladder
        )
        adapter.files_api_min_bytes = 16
        lifecycle_kwargs = dict(poll_interval_sec=0.0, max_poll_interval_sec=0.0)

        # complete() builds its own lifecycle with defaults; patch the class
        # default interval via the adapter-level knob only if present, else
        # accept one real 0.5s backoff (still < 1s total).
        original_init = GeminiFileLifecycle.__init__

        def fast_init(self, adapter_arg, **kwargs):
            original_init(self, adapter_arg, **{**lifecycle_kwargs, **kwargs})

        GeminiFileLifecycle.__init__ = fast_init
        try:
            response = await adapter.complete(_video_request(_b64(32)))
        finally:
            GeminiFileLifecycle.__init__ = original_init

        assert client.files_get_calls.count("files/1") >= 3
        assert client.files_delete_calls == ["files/1"]
        assert response.content[0].type == "text"

    async def test_small_media_stays_inline(self):
        from provider_fixtures import gemini_response_fixture

        client = FakeGeminiClient(generate_result=gemini_response_fixture())
        adapter = GeminiAdapter(
            base_url="https://generativelanguage.googleapis.com",
            api_key="gemin-test-key",
            client=client,
        )  # default threshold: 4 MiB, attachment is tiny

        await adapter.complete(_video_request(_b64(32)))

        assert client.files_upload_calls == []
        assert client.files_delete_calls == []
        parts = client.generate_calls[0]["contents"][0].parts
        assert parts[1].inline_data.mime_type == "video/mp4"
        assert parts[1].inline_data.data == b"x" * 32

    async def test_files_api_disabled_keeps_large_media_inline(self):
        from provider_fixtures import gemini_response_fixture
        from subagent_mcp.schema import CapabilityFlags

        client = FakeGeminiClient(generate_result=gemini_response_fixture())
        adapter = GeminiAdapter(
            base_url="https://generativelanguage.googleapis.com",
            api_key="gemin-test-key",
            client=client,
            capabilities=CapabilityFlags(video=True, files_api=False),
        )
        adapter.files_api_min_bytes = 16

        await adapter.complete(_video_request(_b64(32)))

        assert client.files_upload_calls == []
        parts = client.generate_calls[0]["contents"][0].parts
        assert parts[1].inline_data.data == b"x" * 32

    async def test_cleanup_runs_when_inference_fails(self):
        client = FakeGeminiClient(generate_error=RuntimeError("boom"))
        adapter = GeminiAdapter(
            base_url="https://generativelanguage.googleapis.com",
            api_key="gemin-test-key",
            client=client,
        )
        adapter.files_api_min_bytes = 16

        from subagent_mcp.providers.errors import ProviderRequestError

        with pytest.raises(ProviderRequestError):
            await adapter.complete(_video_request(_b64(32)))

        assert len(client.files_upload_calls) == 1
        assert client.files_delete_calls == ["files/1"]

    async def test_failed_remote_state_raises_and_cleans_up(self):
        client = FakeGeminiClient(files_states=["FAILED"])
        adapter = GeminiAdapter(
            base_url="https://generativelanguage.googleapis.com",
            api_key="gemin-test-key",
            client=client,
        )
        adapter.files_api_min_bytes = 16

        with pytest.raises(ProviderError, match="processing failed"):
            await adapter.complete(_video_request(_b64(32)))

        assert client.files_delete_calls == ["files/1"]
