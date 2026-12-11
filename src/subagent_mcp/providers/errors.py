"""Exception family for the provider adapter layer (SP-02).

Every error derives from :class:`subagent_mcp.core.errors.SubAgentMCPError` so the
CLI (SP-05) and Admin API (SP-06) can catch one family. Error messages never
contain secret values (API keys stay out of every message and repr).
"""

from __future__ import annotations

from typing import Any

from ..core.errors import SubAgentMCPError
from ..schema.enums import Provider


class ProviderError(SubAgentMCPError):
    """Base class for provider adapter problems."""


class MissingAPIKeyError(ProviderError):
    """No API key could be resolved for a profile (keyring unreachable or empty)."""


class UnknownProviderError(ProviderError):
    """A provider value has no registered adapter class."""

    def __init__(self, provider: str) -> None:
        super().__init__(f"No adapter registered for provider {provider!r}.")
        self.provider = provider


class ProviderRequestError(ProviderError):
    """An upstream request failed (SDK/network/HTTP error), wrapped with context.

    The original exception stays available as ``__cause__``; ``detail`` carries a
    truncated SDK message for logs and the GUI inspector. Never includes the key.
    """

    def __init__(self, provider: Provider, model: str, exc: BaseException) -> None:
        detail = str(exc)
        if len(detail) > 300:
            detail = detail[:300] + "\u2026"
        super().__init__(
            f"{provider} request to model {model!r} failed: "
            f"{type(exc).__name__}: {detail}"
        )
        self.provider = provider
        self.model = model
        self.original: Any = exc


class UnsupportedAttachmentError(ProviderError):
    """An attachment cannot be handed to this provider in its current form.

    Covers two cases: the provider genuinely lacks the capability (e.g. PDF for
    DeepSeek), or the bytes are not resolved yet (``path``/``url`` sources are
    resolved by the SP-03 file pipeline before adapters see them).
    """

    def __init__(self, provider: Provider, reason: str) -> None:
        super().__init__(f"{provider}: unsupported attachment - {reason}")
        self.provider = provider
        self.reason = reason
