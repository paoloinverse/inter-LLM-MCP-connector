"""Base adapter contract + capability presets (SP-02, spec section 4).

Every provider adapter is an async object with ``list_models()``, ``complete()``
and ``health_check()`` over a persistent SDK client. SDK imports are isolated
inside each adapter module (plans/SP-02 risk note) so an SDK version swap stays
local; this module only touches kernel schemas.

Connection pooling: the SDK clients (openai/anthropic/google-genai) each own a
persistent pooled HTTP client, and ``providers.registry.AdapterPool`` caches one
adapter per provider connection (provider + base_url + timeout + key
fingerprint). ``timeout_sec`` from the profile is honored via numeric SDK
timeouts - note the SDKs ride on httpx2, so custom ``httpx`` clients are not
passed through (they are rejected by the httpx2 timeout layer).
"""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from typing import Any, ClassVar

from ..schema import (
    CapabilityFlags,
    ModelInfo,
    NormalizedRequest,
    NormalizedResponse,
    Provider,
)
from .errors import MissingAPIKeyError

#: Default upstream timeout; reasoning models need 300 s+ (spec section 6.1).
DEFAULT_TIMEOUT_SEC: float = 300.0

#: Conservative capability presets per provider family (spec section 4.1 matrix).
#: These drive the sanitization engine; model-specific overrides can arrive via
#: ``ModelInfo.capabilities`` from ``list_models()`` (SP-04 may merge them).
OPENAI_CAPABILITIES = CapabilityFlags(
    vision=True,
    audio=True,
    video=False,
    pdf=False,
    text_files=True,
    url_inputs=True,
    files_api=False,
    thinking_control=True,
    thinking_budget=False,
    reasoning_effort=True,
    penalties=True,
    top_k=False,
    seed=True,
    stop_sequences=True,
    structured_output=True,
)

DEEPSEEK_CAPABILITIES = CapabilityFlags(
    # Text-only: vision exists "on compatible custom endpoints" (spec 4.1) but
    # the deepseek provider family is conservative by default; openai_compat
    # profiles cover vision-capable custom endpoints.
    vision=False,
    audio=False,
    video=False,
    pdf=False,
    text_files=True,
    url_inputs=False,
    files_api=False,
    thinking_control=False,
    thinking_budget=False,
    reasoning_effort=False,
    penalties=False,
    top_k=False,
    seed=True,
    stop_sequences=True,
    structured_output=False,
)

ANTHROPIC_CAPABILITIES = CapabilityFlags(
    vision=True,
    audio=False,
    video=False,
    pdf=True,
    text_files=True,
    url_inputs=True,  # images via source={"type": "url"}; PDFs are base64-only
    files_api=False,
    thinking_control=True,
    thinking_budget=True,
    reasoning_effort=True,  # output_config.effort
    penalties=False,  # not in the messages API (SDK 2.x)
    top_k=False,  # not in the messages API (SDK 2.x)
    seed=False,  # not in the messages API (SDK 2.x)
    stop_sequences=True,
    structured_output=False,  # format requires a JSON schema; kernel v1 has none
)

GEMINI_CAPABILITIES = CapabilityFlags(
    vision=True,
    audio=True,
    video=True,
    pdf=True,
    text_files=True,
    url_inputs=False,  # remote files go through the Files API (SP-03)
    files_api=True,
    thinking_control=True,
    thinking_budget=True,
    reasoning_effort=True,  # thinking_config.thinking_level
    penalties=True,
    top_k=True,
    seed=True,
    stop_sequences=True,
    structured_output=True,
)


class BaseProviderAdapter(ABC):
    """Unified async interface every provider implements (spec section 4).

    Subclasses build their SDK client lazily (``_build_client``) so adapters can
    be constructed offline; tests inject fakes via ``client=``. An injected
    client is *not* closed by :meth:`aclose` (the injector owns it).
    """

    #: Provider family this class serves (overridable per instance, e.g. one
    #: OpenAIAdapter class serves both ``openai`` and ``openai_compat``).
    _default_provider: ClassVar[Provider]
    #: Capability preset used when no instance override is given.
    default_capabilities: ClassVar[CapabilityFlags]

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str | None = None,
        timeout_sec: float = DEFAULT_TIMEOUT_SEC,
        capabilities: CapabilityFlags | None = None,
        client: Any | None = None,
        provider: Provider | None = None,
    ) -> None:
        if not base_url:
            raise ValueError("base_url must be a non-empty string")
        if api_key is not None and not api_key.strip():
            raise MissingAPIKeyError(f"{self._provider_label()}: API key is empty")
        self.base_url = base_url
        self.api_key = api_key
        self.timeout_sec = float(timeout_sec)
        self._capabilities = capabilities
        self._provider_override = provider
        self._client = client
        self._owns_client = client is None

    # -- identity ---------------------------------------------------------

    @property
    def provider(self) -> Provider:
        """Effective provider (instance override wins over the class default)."""
        return self._provider_override or type(self)._default_provider

    @provider.setter
    def provider(self, value: Provider) -> None:
        self._provider_override = value

    @property
    def capabilities(self) -> CapabilityFlags:
        """Capability flags driving sanitization (instance or class default)."""
        return self._capabilities or type(self).default_capabilities

    @capabilities.setter
    def capabilities(self, value: CapabilityFlags) -> None:
        self._capabilities = value

    def _provider_label(self) -> str:
        return str(type(self)._default_provider)

    # -- SDK client -------------------------------------------------------

    @property
    def client(self) -> Any:
        """The underlying SDK client, built lazily on first use."""
        if self._client is None:
            self._client = self._build_client()
        return self._client

    @abstractmethod
    def _build_client(self) -> Any:
        """Construct the provider SDK client (imported locally in each module)."""

    async def aclose(self) -> None:
        """Close an owned SDK client; injected clients are left alone."""
        if self._client is not None and self._owns_client:
            closer = getattr(self._client, "aclose", None) or getattr(
                self._client, "close", None
            )
            if closer is not None:
                result = closer()
                if hasattr(result, "__await__"):
                    await result

    # -- public interface (spec section 4) ---------------------------------

    @abstractmethod
    async def list_models(self) -> list[ModelInfo]:
        """Enumerate provider models as ``list[ModelInfo]`` (spec section 3.1)."""

    @abstractmethod
    async def complete(self, request: NormalizedRequest) -> NormalizedResponse:
        """Run one generation; sanitize parameters, extract thinking, measure."""

    async def health_check(self) -> bool:
        """True when a lightweight models probe succeeds; never raises."""
        try:
            await self._probe()
            return True
        except Exception:
            return False

    @abstractmethod
    async def _probe(self) -> Any:
        """Cheap reachability probe used by :meth:`health_check`."""

    # -- shared helpers ----------------------------------------------------

    @staticmethod
    def elapsed_ms(started: float) -> float:
        """Milliseconds since ``time.perf_counter()`` ``started``, 0.1 ms resolution."""
        return round((time.perf_counter() - started) * 1000.0, 1)
