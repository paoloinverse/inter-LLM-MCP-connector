"""SP-02 acceptance: the factory resolves every Provider enum value, the pool
caches per connection without keying on raw API material, and resolve_api_key
fails loudly (SP-01 keyring semantics) without leaking keys."""

import pytest

from provider_fixtures import FakeOpenAIClient, make_profile
from subagent_mcp.providers import AdapterPool, get_adapter
from subagent_mcp.providers.anthropic import AnthropicAdapter
from subagent_mcp.providers.errors import MissingAPIKeyError, UnknownProviderError
from subagent_mcp.providers.gemini import GeminiAdapter
from subagent_mcp.providers.openai import DeepSeekAdapter, OpenAIAdapter
from subagent_mcp.providers.registry import adapter_class_for, resolve_api_key
from subagent_mcp.schema import Provider

ALL_PROVIDERS = list(Provider)


class TestAdapterClassFor:
    @pytest.mark.parametrize(
        ("provider", "expected"),
        [
            (Provider.OPENAI, OpenAIAdapter),
            (Provider.OPENAI_COMPAT, OpenAIAdapter),
            (Provider.DEEPSEEK, DeepSeekAdapter),
            (Provider.ANTHROPIC, AnthropicAdapter),
            (Provider.GEMINI, GeminiAdapter),
        ],
    )
    def test_resolves_every_provider(self, provider, expected):
        assert adapter_class_for(provider) is expected

    def test_exhaustive_over_enum(self):
        for provider in ALL_PROVIDERS:
            assert isinstance(adapter_class_for(provider), type)

    def test_unknown_provider_raises(self):
        with pytest.raises(UnknownProviderError):
            adapter_class_for("not-a-provider")


class TestGetAdapter:
    @pytest.mark.parametrize("provider", ALL_PROVIDERS)
    def test_resolves_every_provider_value(self, provider):
        profile = make_profile(provider)
        adapter = get_adapter(profile, api_key="sk-test")
        assert isinstance(adapter, adapter_class_for(provider))
        assert adapter.provider is Provider(provider)
        assert adapter.base_url == profile.connection.base_url
        assert adapter.timeout_sec == profile.connection.timeout_sec

    def test_openai_compat_uses_openai_adapter(self):
        adapter = get_adapter(make_profile("openai_compat"), api_key="sk-x")
        assert isinstance(adapter, OpenAIAdapter)
        assert adapter.provider is Provider.OPENAI_COMPAT

    def test_timeout_bound_from_profile(self):
        profile = make_profile("openai", timeout_sec=42.0)
        assert get_adapter(profile, api_key="sk-x").timeout_sec == 42.0

    def test_without_pool_returns_fresh_adapter_each_call(self):
        profile = make_profile("openai")
        a = get_adapter(profile, api_key="sk-x")
        b = get_adapter(profile, api_key="sk-x")
        assert a is not b


class _FakeStore:
    def __init__(self, key=None, error=None):
        self._key = key
        self._error = error

    def get_key(self, profile_id):
        if self._error:
            raise self._error
        return self._key


class TestResolveApiKey:
    def test_explicit_key_wins(self):
        profile = make_profile("openai")
        assert resolve_api_key(profile, api_key="sk-explicit") == "sk-explicit"

    def test_injected_store_is_used(self):
        profile = make_profile("openai", profile_id="p1")
        store = _FakeStore(key="sk-stored")
        assert resolve_api_key(profile, secret_store=store) == "sk-stored"

    def test_store_lookup_failure_is_wrapped(self):
        profile = make_profile("openai")
        store = _FakeStore(error=RuntimeError("backend down"))
        with pytest.raises(MissingAPIKeyError) as exc_info:
            resolve_api_key(profile, secret_store=store)
        assert "RuntimeError" in str(exc_info.value)

    def test_empty_store_raises_without_leaking(self):
        profile = make_profile("openai", profile_id="p1")
        with pytest.raises(MissingAPIKeyError) as exc_info:
            resolve_api_key(profile, secret_store=_FakeStore(key=None))
        message = str(exc_info.value)
        assert "p1" in message
        assert "api_key=" not in message

    def test_headless_memory_backend_missing_key(self, monkeypatch):
        monkeypatch.setenv("SUBAGENT_MCP_KEYRING_BACKEND", "memory")
        profile = make_profile("openai", profile_id="ghost")
        with pytest.raises(MissingAPIKeyError):
            resolve_api_key(profile)  # no api_key, no store -> memory backend


class TestAdapterPool:
    def test_reuses_same_connection(self):
        pool = AdapterPool()
        profile = make_profile("openai")
        a = pool.get_or_create(profile, api_key="sk-x")
        b = pool.get_or_create(profile, api_key="sk-x")
        assert a is b
        assert len(pool) == 1

    def test_model_change_still_same_connection(self):
        pool = AdapterPool()
        p1 = make_profile("openai", profile_id="a", model="gpt-4o")
        p2 = make_profile("openai", profile_id="a", model="gpt-5")
        assert pool.get_or_create(p1, api_key="sk-x") is pool.get_or_create(p2, api_key="sk-x")

    def test_distinct_by_base_url_timeout_and_key(self):
        pool = AdapterPool()
        base = make_profile("openai")
        a = pool.get_or_create(base, api_key="sk-1")
        b = pool.get_or_create(make_profile("openai", base_url="http://other/v1"), api_key="sk-1")
        c = pool.get_or_create(make_profile("openai", timeout_sec=99.0), api_key="sk-1")
        d = pool.get_or_create(base, api_key="sk-2")
        assert len({id(a), id(b), id(c), id(d)}) == 4
        assert len(pool) == 4

    def test_fingerprint_and_keys_never_contain_raw_key(self):
        pool = AdapterPool()
        profile = make_profile("openai")
        pool.get_or_create(profile, api_key="sk-super-secret-key")
        fp = AdapterPool.fingerprint(profile, "sk-super-secret-key")
        assert "sk-super-secret-key" not in repr(fp)
        assert "sk-super-secret-key" not in repr(pool.keys())
        assert len(fp) == 4
        assert fp[3] != "sk-super-secret-key"

    async def test_aclose_all_clears_cache(self):
        pool = AdapterPool()
        pool.get_or_create(make_profile("openai"), api_key="sk-1")
        pool.get_or_create(make_profile("anthropic"), api_key="sk-2")
        assert len(pool) == 2
        await pool.aclose_all()
        assert len(pool) == 0

    async def test_aclose_closes_built_owned_client(self):
        adapter = OpenAIAdapter(base_url="https://api.openai.com/v1", api_key="sk-x")
        adapter._client = FakeOpenAIClient()  # simulate a lazily built client
        await adapter.aclose()
        assert adapter._client.closed is True

    async def test_injected_client_is_not_closed(self):
        client = FakeOpenAIClient()
        adapter = OpenAIAdapter(
            base_url="https://api.openai.com/v1", api_key="sk-x", client=client
        )
        await adapter.aclose()
        assert client.closed is False
