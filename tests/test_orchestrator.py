"""SP-04 orchestrator tests: pipeline wiring, policy merge, concurrency,
cancellation and registry lifecycle against mock adapters (no network).
"""

from __future__ import annotations

import asyncio
import base64 as b64
import time
from pathlib import Path

import pytest

from provider_fixtures import make_profile
from subagent_mcp.core.artifacts import ArtifactSink
from subagent_mcp.core.errors import (
    NoActiveProfileError,
    ProfileNotFoundError,
    QueryCancelledError,
)
from subagent_mcp.core.orchestrator import QueryOrchestrator
from subagent_mcp.core.registry import RequestRegistry, RequestStatus
from subagent_mcp.core.store import ProfileStore
from subagent_mcp.providers.base import BaseProviderAdapter
from subagent_mcp.providers.errors import MissingAPIKeyError
from subagent_mcp.schema import (
    Attachment,
    CapabilityFlags,
    MediaBlock,
    ModelInfo,
    NormalizedResponse,
    Provider,
    QuerySubagentRequest,
    SourceType,
    TextBlock,
    ThinkingBlock,
    Usage,
)

PNG_BYTES = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
    "890000000a49444154789c6300010000050001"
    "0d0a2db40000000049454e44ae426082"
)


class MockAdapter(BaseProviderAdapter):
    """Records requests; canned response; optional gate/delay for cancel+concurrency."""

    _default_provider = Provider.OPENAI
    default_capabilities = CapabilityFlags(vision=True, text_files=True)

    def __init__(self, *, response=None, models=None, capabilities=None,
                 delay=0.0, provider=None):
        super().__init__(
            base_url="https://mock.example/v1", api_key="mock-key", client=object(),
            provider=provider,
        )
        if capabilities is not None:
            self._capabilities = capabilities
        self.response = response
        self.models = models or []
        self.requests: list = []
        self.gate: asyncio.Event | None = None
        self.delay = delay
        self.in_flight = 0
        self.peak_in_flight = 0
        self.aborted = False
        self.started = asyncio.Event()

    def _build_client(self):
        return object()

    async def _probe(self):
        return None

    async def list_models(self):
        return list(self.models)

    async def complete(self, request):
        self.requests.append(request)
        self.in_flight += 1
        self.peak_in_flight = max(self.peak_in_flight, self.in_flight)
        self.started.set()
        try:
            if self.gate is not None:
                await self.gate.wait()
            if self.delay:
                await asyncio.sleep(self.delay)
            if self.response is not None:
                return self.response
            return NormalizedResponse(content=[TextBlock(text="mock answer")], usage=Usage())
        except asyncio.CancelledError:
            self.aborted = True
            raise
        finally:
            self.in_flight -= 1


# ---------------------------------------------------------------------------
# fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def store(tmp_path: Path) -> ProfileStore:
    return ProfileStore(config_dir=tmp_path / "config")


@pytest.fixture
def sink(tmp_path: Path) -> ArtifactSink:
    return ArtifactSink(output_dir=tmp_path / "outputs", inline_threshold_bytes=64)


def build_orchestrator(
    store: ProfileStore,
    adapters: dict[str, MockAdapter],
    *,
    sink: ArtifactSink | None = None,
    registry: RequestRegistry | None = None,
) -> QueryOrchestrator:
    return QueryOrchestrator(
        store,
        adapter_factory=lambda profile: adapters[profile.id],
        sink=sink,
        registry=registry,
    )


def add_profile(store: ProfileStore, profile_id="work", *, provider="openai",
                active=False, **defaults):
    """Save a profile into *store*; ``defaults`` override ProfileDefaults fields."""
    profile = make_profile(provider, profile_id=profile_id)
    for key, value in defaults.items():
        setattr(profile.defaults, key, value)
    store.save_profile(profile)
    if active:
        store.set_active_profile(profile_id)
    return profile


@pytest.fixture
def env(tmp_path):
    """(store, sink, adapter, orchestrator) with one active profile 'work'."""
    store = ProfileStore(config_dir=tmp_path / "config")
    add_profile(store, "work", active=True)
    adapter = MockAdapter()
    sink = ArtifactSink(output_dir=tmp_path / "outputs", inline_threshold_bytes=1024)
    orch = QueryOrchestrator(store, adapter_factory=lambda profile: adapter, sink=sink)
    return store, sink, adapter, orch


def att(b64data, mime="image/png", filename="pic.png", **kw):
    payload = {"source_type": "base64", "data": b64data, "mime_type": mime,
               "filename": filename}
    payload.update(kw)
    return Attachment.model_validate(payload)


async def _wait_status(registry, request_id, statuses, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        record = registry.get(request_id)
        if record is not None and record.status in statuses:
            return record
        await asyncio.sleep(0.005)
    record = registry.get(request_id)
    raise AssertionError(
        f"record never reached {statuses} (status="
        f"{record.status if record else 'MISSING'})"
    )


# ---------------------------------------------------------------------------
# happy path & metadata completeness
# ---------------------------------------------------------------------------


async def test_happy_path_metadata_complete(env):
    store, sink, adapter, orch = env
    adapter.response = NormalizedResponse(
        content=[TextBlock(text="hello")],
        usage=Usage(input_tokens=3, output_tokens=5),
        model_used="gpt-5",
        warnings=["dropped top_k (unsupported)"],
        finish_reason="stop",
    )
    resp = await orch.query(QuerySubagentRequest(prompt="hi"))
    assert resp.content == [TextBlock(text="hello")]
    md = resp.metadata
    assert len(md.request_id or "") == 32 and md.profile == "work"
    assert md.model_used == "gpt-5"
    assert (md.usage.input_tokens, md.usage.output_tokens) == (3, 5)
    assert md.latency_ms is not None and md.latency_ms >= 0.0
    assert md.warnings == ["dropped top_k (unsupported)"]
    assert md.saved_files == []
    nreq = adapter.requests[0]
    assert nreq.model == store.get_profile("work").connection.model
    assert nreq.prompt == "hi"
    assert nreq.include_thinking is False
    assert nreq.profile_id == "work"
    record = orch.registry.get(md.request_id)
    assert record.status is RequestStatus.COMPLETED
    assert record.usage is not None and record.usage.input_tokens == 3
    assert record.model_used == "gpt-5" and record.latency_ms is not None
    assert record.transport is None  # not set outside a transport


async def test_parameter_merge_call_wins_over_defaults(env):
    store, sink, adapter, orch = env
    profile = store.get_profile("work")
    profile.defaults.temperature = 0.7
    profile.defaults.top_p = 0.9
    profile.defaults.max_tokens = 100
    profile.defaults.system_prompt = "be nice"
    store.save_profile(profile)
    await orch.query(
        QuerySubagentRequest.model_validate(
            {"prompt": "p", "parameters": {"temperature": 0.2, "max_tokens": 50}}
        )
    )
    params = adapter.requests[0].parameters
    assert params.temperature == 0.2
    assert params.top_p == 0.9
    assert params.max_tokens == 50
    assert adapter.requests[0].system_prompt == "be nice"


async def test_system_prompt_request_override(env):
    store, sink, adapter, orch = env
    profile = store.get_profile("work")
    profile.defaults.system_prompt = "profile default"
    store.save_profile(profile)
    await orch.query(QuerySubagentRequest(prompt="p", system_prompt="override"))
    assert adapter.requests[0].system_prompt == "override"


async def test_include_thinking_policy_blocks_override(env):
    store, sink, adapter, orch = env
    profile = store.get_profile("work")
    profile.response_policy.allow_client_override = False
    store.save_profile(profile)
    resp = await orch.query(QuerySubagentRequest(prompt="p", include_thinking=True))
    assert adapter.requests[0].include_thinking is False
    assert any("allow_client_override" in w for w in resp.metadata.warnings)


async def test_include_thinking_policy_allows_override(env):
    store, sink, adapter, orch = env
    profile = store.get_profile("work")
    profile.response_policy.allow_client_override = True
    store.save_profile(profile)
    resp = await orch.query(QuerySubagentRequest(prompt="p", include_thinking=True))
    assert adapter.requests[0].include_thinking is True
    assert not any("allow_client_override" in w for w in resp.metadata.warnings)


# ---------------------------------------------------------------------------
# attachments: routing, splicing, capability errors
# ---------------------------------------------------------------------------


async def test_text_attachment_spliced_into_prompt(env):
    store, sink, adapter, orch = env
    text = b"hello world"
    await orch.query(
        QuerySubagentRequest(
            prompt="summarize:",
            attachments=[att(b64.b64encode(text).decode(), mime="text/plain",
                             filename="notes.txt")],
        )
    )
    nreq = adapter.requests[0]
    assert nreq.attachments == []  # text became prompt content
    assert "notes.txt" in nreq.prompt and "hello world" in nreq.prompt
    assert nreq.prompt.startswith("summarize:")  # original prompt kept


async def test_media_attachment_routed_base64(env):
    store, sink, adapter, orch = env
    encoded = b64.b64encode(PNG_BYTES).decode()
    await orch.query(
        QuerySubagentRequest(prompt="look", attachments=[att(encoded)])
    )
    nreq = adapter.requests[0]
    assert len(nreq.attachments) == 1
    routed = nreq.attachments[0]
    assert routed.source_type is SourceType.BASE64
    assert routed.mime_type == "image/png"
    assert b64.b64decode(routed.data) == PNG_BYTES


async def test_unsupported_attachment_fails_record(tmp_path):
    from subagent_mcp.core.errors import UnsupportedMIMEError

    store = ProfileStore(config_dir=tmp_path / "c")
    add_profile(store, "work", active=True)
    adapter = MockAdapter(capabilities=CapabilityFlags())  # no text_files/vision
    orch = QueryOrchestrator(store, adapter_factory=lambda p: adapter)
    with pytest.raises(UnsupportedMIMEError):
        await orch.query(
            QuerySubagentRequest(
                prompt="p",
                attachments=[att(b64.b64encode(b"\x00\x01").decode(),
                                 mime="application/octet-stream", filename="x.bin")],
            )
        )
    record = orch.registry.records()[0]
    assert record.status is RequestStatus.FAILED
    assert "UnsupportedMIMEError" in (record.error or "")


# ---------------------------------------------------------------------------
# media artifacts (SP-03 sink integration)
# ---------------------------------------------------------------------------


async def test_media_artifact_saved_inline(env):
    store, sink, adapter, orch = env
    adapter.response = NormalizedResponse(
        content=[MediaBlock(mime_type="image/png", data=b64.b64encode(PNG_BYTES).decode(),
                            filename="pic.png")],
    )
    resp = await orch.query(QuerySubagentRequest(prompt="draw"))
    md = resp.metadata
    assert len(md.saved_files) == 1
    saved = md.saved_files[0]
    assert Path(saved.path).exists() and Path(saved.path).read_bytes() == PNG_BYTES
    assert saved.uri == f"subagent://outputs/{md.request_id}/pic.png"
    assert saved.filename == "pic.png" and saved.size_bytes == len(PNG_BYTES)
    block = resp.content[0]
    assert block.data == b64.b64encode(PNG_BYTES).decode()  # kept inline
    assert block.url == saved.uri and block.filename == "pic.png"


async def test_media_artifact_above_threshold_drops_payload(env, tmp_path):
    store, sink, adapter, orch = env
    tiny_sink = ArtifactSink(output_dir=tmp_path / "o2", inline_threshold_bytes=10)
    orch2 = QueryOrchestrator(store, adapter_factory=lambda p: adapter, sink=tiny_sink)
    adapter.response = NormalizedResponse(
        content=[MediaBlock(mime_type="image/png", data=b64.b64encode(PNG_BYTES).decode(),
                            filename="pic.png")],
    )
    resp = await orch2.query(QuerySubagentRequest(prompt="draw"))
    block = resp.content[0]
    assert block.data is None  # payload dropped from the response
    md = resp.metadata
    assert len(md.saved_files) == 1
    assert block.url == md.saved_files[0].uri
    assert Path(md.saved_files[0].path).read_bytes() == PNG_BYTES  # still on disk


async def test_remote_media_block_passthrough(env):
    store, sink, adapter, orch = env
    adapter.response = NormalizedResponse(
        content=[MediaBlock(mime_type="image/png", url="https://example.com/x.png")],
    )
    resp = await orch.query(QuerySubagentRequest(prompt="p"))
    assert resp.metadata.saved_files == []
    assert resp.content[0].url == "https://example.com/x.png"


# ---------------------------------------------------------------------------
# profile resolution errors
# ---------------------------------------------------------------------------


async def test_no_active_profile_raises(tmp_path):
    store = ProfileStore(config_dir=tmp_path / "c")
    add_profile(store, "work", active=False)
    orch = QueryOrchestrator(store, adapter_factory=lambda p: MockAdapter())
    with pytest.raises(NoActiveProfileError):
        await orch.query(QuerySubagentRequest(prompt="p"))
    assert orch.registry.records()[0].status is RequestStatus.FAILED


async def test_unknown_profile_raises(env):
    store, sink, adapter, orch = env
    with pytest.raises(ProfileNotFoundError):
        await orch.query(QuerySubagentRequest(prompt="p", profile="ghost"))


async def test_explicit_profile_wins_over_active(tmp_path):
    store = ProfileStore(config_dir=tmp_path / "c")
    add_profile(store, "a", active=True)
    add_profile(store, "b", active=False)
    adapter_a, adapter_b = MockAdapter(), MockAdapter()
    orch = QueryOrchestrator(
        store, adapter_factory=lambda p: {"a": adapter_a, "b": adapter_b}[p.id]
    )
    await orch.query(QuerySubagentRequest(prompt="p", profile="b"))
    assert len(adapter_b.requests) == 1 and adapter_a.requests == []


# ---------------------------------------------------------------------------
# concurrency: per-profile semaphore
# ---------------------------------------------------------------------------


async def test_concurrency_respects_semaphore(tmp_path):
    store = ProfileStore(config_dir=tmp_path / "c")
    profile = add_profile(store, "work", active=True)
    profile.connection.max_concurrency = 2
    store.save_profile(profile)
    adapter = MockAdapter(delay=0.02)
    orch = QueryOrchestrator(store, adapter_factory=lambda p: adapter)
    results = await asyncio.gather(*[
        orch.query(QuerySubagentRequest(prompt=f"p{i}")) for i in range(8)
    ])
    assert len(results) == 8
    assert adapter.peak_in_flight <= 2
    records = orch.registry.records()
    assert len(records) == 8
    assert all(r.status is RequestStatus.COMPLETED for r in records)
    # every request id is distinct and each adapter call maps 1:1
    assert len({r.request_id for r in records}) == 8


async def test_different_profiles_do_not_share_semaphore(tmp_path):
    store = ProfileStore(config_dir=tmp_path / "c")
    pa = add_profile(store, "a", active=True)
    pb = add_profile(store, "b", active=False)
    pa.connection.max_concurrency = 1
    pb.connection.max_concurrency = 1
    store.save_profile(pa)
    store.save_profile(pb)
    adapter_a, adapter_b = MockAdapter(delay=0.02), MockAdapter(delay=0.02)
    orch = QueryOrchestrator(
        store, adapter_factory=lambda p: {"a": adapter_a, "b": adapter_b}[p.id]
    )
    await asyncio.gather(
        orch.query(QuerySubagentRequest(prompt="p", profile="a")),
        orch.query(QuerySubagentRequest(prompt="p", profile="b")),
    )
    # each profile ran its single call without waiting on the other
    assert adapter_a.peak_in_flight == 1 and adapter_b.peak_in_flight == 1


# ---------------------------------------------------------------------------
# cancellation (spec 6.1)
# ---------------------------------------------------------------------------


async def test_task_cancellation_aborts_upstream_and_settles_registry(env):
    store, sink, adapter, orch = env
    adapter.gate = asyncio.Event()  # never set: complete() parks forever
    task = asyncio.create_task(orch.query(QuerySubagentRequest(prompt="p")))
    await asyncio.wait_for(adapter.started.wait(), timeout=5)
    rid = orch.registry.records()[0].request_id
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert adapter.aborted is True  # CancelledError propagated into complete()
    record = orch.registry.get(rid)
    assert record.status is RequestStatus.CANCELLED


async def test_registry_cancel_signals_the_task(env):
    """Operator cancel cancels the work task, not the handler (SP-08).

    The handler survives so the MCP layer can answer with an is_error result;
    the caller therefore sees ``QueryCancelledError`` instead of
    ``CancelledError``. The adapter still aborts and the registry settles.
    """
    store, sink, adapter, orch = env
    adapter.gate = asyncio.Event()
    task = asyncio.create_task(orch.query(QuerySubagentRequest(prompt="p")))
    await asyncio.wait_for(adapter.started.wait(), timeout=5)
    rid = orch.registry.records()[0].request_id
    assert orch.registry.cancel(rid) is True
    with pytest.raises(QueryCancelledError, match="cancelled from the control plane"):
        await task
    assert adapter.aborted is True
    record = orch.registry.get(rid)
    assert record.status is RequestStatus.CANCELLED
    assert record.task is not None and record.task.done()


async def test_event_hooks_started_completed(env):
    store, sink, adapter, orch = env
    events = []
    unsub = orch.registry.subscribe(events.append)
    await orch.query(QuerySubagentRequest(prompt="p"))
    kinds = [e.kind for e in events]
    assert kinds == ["started", "completed"]
    unsub()
    await orch.query(QuerySubagentRequest(prompt="p"))
    assert len(events) == 2  # unsubscribe works


# ---------------------------------------------------------------------------
# list_profiles / list_models tools
# ---------------------------------------------------------------------------


async def test_list_profiles(env):
    store, sink, adapter, orch = env
    add_profile(store, "second", provider="anthropic", active=False)
    resp = await orch.list_profiles()
    assert resp.active == "work"
    by_id = {p.id: p for p in resp.profiles}
    assert set(by_id) == {"work", "second"}
    assert by_id["work"].active is True and by_id["second"].active is False
    assert by_id["second"].provider is Provider.ANTHROPIC
    # capabilities are the adapter-class presets (no client construction)
    from subagent_mcp.providers.registry import adapter_class_for
    assert by_id["work"].capabilities == adapter_class_for(Provider.OPENAI).default_capabilities
    assert by_id["work"].model == store.get_profile("work").connection.model


async def test_list_models_targets_profile(env):
    store, sink, adapter, orch = env
    adapter.models = [ModelInfo(id="gpt-5"), ModelInfo(id="gpt-5-mini")]
    resp = await orch.list_models()
    assert resp.provider is Provider.OPENAI
    assert [m.id for m in resp.models] == ["gpt-5", "gpt-5-mini"]


async def test_list_models_explicit_profile(tmp_path):
    store = ProfileStore(config_dir=tmp_path / "c")
    add_profile(store, "a", active=True)
    add_profile(store, "b", provider="anthropic", active=False)
    adapter_a = MockAdapter()
    adapter_b = MockAdapter(provider=Provider.ANTHROPIC)
    adapter_b.models = [ModelInfo(id="claude-sonnet-5-5")]
    orch = QueryOrchestrator(
        store, adapter_factory=lambda p: {"a": adapter_a, "b": adapter_b}[p.id]
    )
    resp = await orch.list_models("b")
    assert resp.provider is Provider.ANTHROPIC
    assert adapter_a.requests == []


# ---------------------------------------------------------------------------
# default sink (lazy, from store file-io policy)
# ---------------------------------------------------------------------------


async def test_default_sink_comes_from_store_policy(tmp_path):
    store = ProfileStore(config_dir=tmp_path / "c")
    add_profile(store, "work", active=True)
    from subagent_mcp.schema import FileIOPolicy

    store.set_file_io(FileIOPolicy(output_dir=str(tmp_path / "outs")))
    adapter = MockAdapter()
    adapter.response = NormalizedResponse(
        content=[MediaBlock(mime_type="text/plain", data=b64.b64encode(b"hi").decode(),
                            filename="note.txt")],
    )
    orch = QueryOrchestrator(store, adapter_factory=lambda p: adapter)
    resp = await orch.query(QuerySubagentRequest(prompt="p"))
    saved = resp.metadata.saved_files[0]
    assert saved.path.startswith(str(tmp_path / "outs"))
    assert Path(saved.path).read_bytes() == b"hi"


# ---------------------------------------------------------------------------
# inspector detail (SP-07)
# ---------------------------------------------------------------------------


async def test_completed_query_records_inspector_detail(env):
    store, sink, adapter, orch = env
    add_profile(store, "detail", active=True, temperature=0.25, max_tokens=99)
    adapter.response = NormalizedResponse(
        content=[
            ThinkingBlock(text="because"),
            TextBlock(text="the answer"),
            MediaBlock(mime_type="image/png", data=b64.b64encode(PNG_BYTES).decode()),
        ],
        usage=Usage(input_tokens=3, output_tokens=4, thinking_tokens=5),
        warnings=["top_k dropped"],
    )
    response = await orch.query(
        QuerySubagentRequest(prompt="inspect", profile="detail", include_thinking=True)
    )
    record = orch.registry.get(response.metadata.request_id)
    detail = record.detail
    assert detail is not None
    assert detail.prompt == "inspect"
    assert detail.include_thinking is True
    assert detail.parameters["temperature"] == 0.25
    assert detail.parameters["max_tokens"] == 99
    assert detail.thinking == "because"
    assert detail.final_text == "the answer"
    assert detail.warnings == ["top_k dropped"]
    assert detail.saved_files and detail.saved_files[0]["filename"].endswith(".png")
    assert detail.truncated is False


async def test_failed_query_still_records_prompt_and_parameters(env):
    store, sink, adapter, orch = env
    add_profile(store, "detail", active=True, temperature=0.5)

    def exploding_factory(profile):
        raise MissingAPIKeyError("no key")

    orch._adapter_factory = exploding_factory
    with pytest.raises(MissingAPIKeyError):
        await orch.query(QuerySubagentRequest(prompt="still useful"))

    record = orch.registry.records()[-1]
    assert record.status is RequestStatus.FAILED
    assert record.detail.prompt == "still useful"
    assert record.detail.parameters["temperature"] == 0.5
    assert record.detail.final_text is None
