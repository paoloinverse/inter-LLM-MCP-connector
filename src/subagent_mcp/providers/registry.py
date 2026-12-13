"""Adapter factory + persistent connection pool (SP-02, plan item 2).

``get_adapter(profile)`` resolves the adapter class for every ``Provider`` enum
value and binds it to the profile connection (``base_url``, ``timeout_sec``).
API keys are resolved explicitly, from an injected secret store, or - last -
from the SP-01 keyring store; the key is never logged, never part of a pool
key (only its SHA-256 fingerprint prefix is) and never part of an error message.

``AdapterPool`` caches one adapter per provider connection so the SDK-owned
persistent HTTP client pool is reused across queries (spec section 6.1);
``aclose_all()`` shuts every cached adapter down.
"""

from __future__ import annotations

import contextlib
import hashlib
from collections.abc import Mapping

from ..schema import ProfileConfig, Provider
from .anthropic import AnthropicAdapter
from .base import BaseProviderAdapter
from .errors import MissingAPIKeyError, UnknownProviderError
from .gemini import GeminiAdapter
from .openai import DeepSeekAdapter, OpenAIAdapter

#: Sensible starting points for new profiles (spec section 7.1 examples).
#: The GUI's "provider change" default and ``config profiles create`` share
#: this table so a profile created headlessly matches one created in the GUI.
DEFAULT_BASE_URLS: Mapping[str, str] = {
    "openai": "https://api.openai.com/v1",
    "openai_compat": "https://api.example.com/v1",
    "deepseek": "https://api.deepseek.com",
    "anthropic": "https://api.anthropic.com",
    "gemini": "https://generativelanguage.googleapis.com",
}

#: Every provider enum value resolves (acceptance criterion, plans/SP-02).
_ADAPTER_TYPES: Mapping[Provider, type[BaseProviderAdapter]] = {
    Provider.OPENAI: OpenAIAdapter,
    Provider.OPENAI_COMPAT: OpenAIAdapter,
    Provider.DEEPSEEK: DeepSeekAdapter,
    Provider.ANTHROPIC: AnthropicAdapter,
    Provider.GEMINI: GeminiAdapter,
}


def adapter_class_for(provider: Provider) -> type[BaseProviderAdapter]:
    """Return the adapter class registered for ``provider``."""
    try:
        return _ADAPTER_TYPES[Provider(provider)]
    except (KeyError, ValueError) as exc:
        raise UnknownProviderError(str(provider)) from exc


def resolve_api_key(
    profile: ProfileConfig,
    *,
    api_key: str | None = None,
    secret_store: object | None = None,
) -> str:
    """Resolve the API key: explicit arg -> injected store -> SP-01 keyring store.

    Raises :class:`MissingAPIKeyError` (never leaks key material) when no key
    can be resolved, including the loud headless-keyring case from SP-01.
    """
    if api_key:
        return api_key
    store = secret_store
    if store is None:
        try:
            from ..core.secrets import create_secret_store

            store = create_secret_store()
        except Exception as exc:  # KeyringUnavailableError and friends
            raise MissingAPIKeyError(
                f"No API key for profile {profile.id!r} and the secret store is "
                f"unavailable: {type(exc).__name__}. Pass api_key explicitly or set "
                "SUBAGENT_MCP_KEYRING_BACKEND=memory for the explicit fallback."
            ) from exc
    try:
        key = store.get_key(profile.id)  # type: ignore[attr-defined]
    except Exception as exc:
        raise MissingAPIKeyError(
            f"Secret store lookup failed for profile {profile.id!r}: {type(exc).__name__}"
        ) from exc
    if not key:
        raise MissingAPIKeyError(
            f"No API key stored for profile {profile.id!r} "
            f"(keyring_ref={profile.keyring_ref!r}); store one via the config CLI "
            "or pass api_key explicitly."
        )
    return str(key)


class AdapterPool:
    """Caches adapters per provider connection (persistent client pooling).

    The cache key is ``(provider, base_url, timeout_sec, sha256(api_key)[:16])``
    - the raw key never appears in the key, reprs or logs.
    """

    def __init__(self) -> None:
        self._adapters: dict[tuple[str, str, float, str], BaseProviderAdapter] = {}

    @staticmethod
    def fingerprint(profile: ProfileConfig, api_key: str | None) -> tuple[str, str, float, str]:
        digest = hashlib.sha256((api_key or "").encode("utf-8")).hexdigest()[:16]
        return (
            str(profile.provider),
            profile.connection.base_url,
            float(profile.connection.timeout_sec),
            digest,
        )

    def get_or_create(
        self,
        profile: ProfileConfig,
        *,
        api_key: str | None = None,
        secret_store: object | None = None,
    ) -> BaseProviderAdapter:
        """Return the cached adapter for this connection, or build a new one."""
        key = resolve_api_key(profile, api_key=api_key, secret_store=secret_store)
        fp = self.fingerprint(profile, key)
        adapter = self._adapters.get(fp)
        if adapter is None:
            adapter = adapter_class_for(profile.provider)(
                base_url=profile.connection.base_url,
                api_key=key,
                timeout_sec=profile.connection.timeout_sec,
                provider=profile.provider,
            )
            self._adapters[fp] = adapter
        return adapter

    def __len__(self) -> int:
        return len(self._adapters)

    def keys(self):
        """Cache keys (fingerprints - safe to log; never contain the API key)."""
        return tuple(self._adapters.keys())

    async def evict(self, profile: ProfileConfig) -> int:
        """Close and drop adapters built for *profile*'s connection.

        Matching ignores the API-key digest so a rotated key also evicts the
        old client; the admin API (SP-06) passes the *previous* profile
        snapshot after an edit, which covers base_url/timeout/provider changes
        too. Returns the number of adapters evicted.
        """
        provider = str(profile.provider)
        base_url = profile.connection.base_url
        timeout = float(profile.connection.timeout_sec)
        matched = [
            fp
            for fp in self._adapters
            if fp[0] == provider and fp[1] == base_url and fp[2] == timeout
        ]
        adapters = [self._adapters.pop(fp) for fp in matched]
        for adapter in adapters:
            with contextlib.suppress(Exception):  # shutdown must never raise
                await adapter.aclose()
        return len(adapters)

    async def aclose_all(self) -> None:
        """Close and drop every cached adapter."""
        adapters = list(self._adapters.values())
        self._adapters.clear()
        for adapter in adapters:
            await adapter.aclose()


def get_adapter(
    profile: ProfileConfig,
    *,
    api_key: str | None = None,
    secret_store: object | None = None,
    pool: AdapterPool | None = None,
) -> BaseProviderAdapter:
    """Build (or pool-reuse) the adapter for ``profile``.

    Without a ``pool`` a fresh adapter is returned every call; the orchestrator
    (SP-04) passes one shared :class:`AdapterPool` for connection reuse.
    """
    if pool is not None:
        return pool.get_or_create(profile, api_key=api_key, secret_store=secret_store)
    key = resolve_api_key(profile, api_key=api_key, secret_store=secret_store)
    return adapter_class_for(profile.provider)(
        base_url=profile.connection.base_url,
        api_key=key,
        timeout_sec=profile.connection.timeout_sec,
        provider=profile.provider,
    )
