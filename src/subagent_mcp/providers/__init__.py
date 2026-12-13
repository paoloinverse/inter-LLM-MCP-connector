"""Provider adapters and the capability-driven parameter sanitization engine (SP-02).

Public surface:

* :class:`BaseProviderAdapter` + the four concrete adapters (OpenAI family,
  DeepSeek, Anthropic, Gemini),
* :func:`get_adapter` / :class:`AdapterPool` (factory + persistent pooling),
* :func:`sanitize_parameters` (map -> strip -> warn engine),
* the provider error family (all under ``core.errors.SubAgentMCPError``).

SDK imports stay inside each adapter module; nothing here touches the network
at import time.
"""

from .anthropic import DEFAULT_MAX_TOKENS, DEFAULT_THINKING_BUDGET, AnthropicAdapter
from .base import (
    ANTHROPIC_CAPABILITIES,
    DEEPSEEK_CAPABILITIES,
    DEFAULT_TIMEOUT_SEC,
    GEMINI_CAPABILITIES,
    OPENAI_CAPABILITIES,
    BaseProviderAdapter,
)
from .errors import (
    MissingAPIKeyError,
    ProviderError,
    ProviderRequestError,
    UnknownProviderError,
    UnsupportedAttachmentError,
)
from .gemini import GeminiAdapter
from .openai import DeepSeekAdapter, OpenAIAdapter
from .registry import AdapterPool, adapter_class_for, get_adapter, resolve_api_key
from .sanitize import (
    SanitizedParameters,
    is_deepseek_reasoner,
    is_openai_reasoning_model,
    sanitize_parameters,
)

__all__ = [
    # base + presets
    "BaseProviderAdapter",
    "DEFAULT_TIMEOUT_SEC",
    "OPENAI_CAPABILITIES",
    "DEEPSEEK_CAPABILITIES",
    "ANTHROPIC_CAPABILITIES",
    "GEMINI_CAPABILITIES",
    # adapters
    "OpenAIAdapter",
    "DeepSeekAdapter",
    "AnthropicAdapter",
    "GeminiAdapter",
    # factory / pool
    "get_adapter",
    "AdapterPool",
    "adapter_class_for",
    "resolve_api_key",
    # sanitize engine
    "sanitize_parameters",
    "SanitizedParameters",
    "is_deepseek_reasoner",
    "is_openai_reasoning_model",
    # errors
    "ProviderError",
    "MissingAPIKeyError",
    "UnknownProviderError",
    "ProviderRequestError",
    "UnsupportedAttachmentError",
    # anthropic constants
    "DEFAULT_MAX_TOKENS",
    "DEFAULT_THINKING_BUDGET",
]
