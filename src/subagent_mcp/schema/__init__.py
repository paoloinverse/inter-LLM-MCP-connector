"""Kernel contract v1 - pure Pydantic models, no I/O (SP-00 deliverable).

This package is the frozen contract every other sub-plan codes against
(``plans/README.md``, working convention 2): after SP-00 it is **append-only**.
Breaking changes require a CHANGELOG note and touching every dependent SP.

Contract v1 contents: enums, ``QueryParameters``, ``Attachment``,
``ProfileConfig`` family, ``CapabilityFlags``, ``ModelInfo``, content blocks
(``TextBlock``/``ThinkingBlock``/``MediaBlock``), ``Usage``, ``SavedFile``,
``NormalizedRequest``/``NormalizedResponse`` and MCP tool I/O models.

SP-01 added ``schema.state`` (``FileIOPolicy``, ``AppState`` — the persisted
``state.json`` contents) as an *additive* change; the contract version stays 1.
"""

from .attachments import Attachment
from .capabilities import CapabilityFlags, ModelInfo
from .enums import Provider, ReasoningEffort, ResponseFormat, SourceType, TransportKind
from .parameters import QueryParameters
from .profiles import ConnectionConfig, ProfileConfig, ProfileDefaults, ResponsePolicy
from .responses import (
    ContentBlock,
    MediaBlock,
    NormalizedRequest,
    NormalizedResponse,
    SavedFile,
    TextBlock,
    ThinkingBlock,
    Usage,
)
from .state import DEFAULT_MAX_INLINE_BASE64_BYTES, AppState, FileIOPolicy
from .tools import (
    ListModelsResponse,
    ListProfilesResponse,
    ProfileSummary,
    QueryMetadata,
    QuerySubagentRequest,
    QuerySubagentResponse,
)

#: Integer version of the kernel contract; bumped only with a CHANGELOG entry.
#: Additive modules (e.g. ``state`` in SP-01) do not bump it.
KERNEL_CONTRACT_VERSION = 1

__all__ = [
    "KERNEL_CONTRACT_VERSION",
    # enums
    "Provider",
    "SourceType",
    "ReasoningEffort",
    "ResponseFormat",
    "TransportKind",
    # parameters & attachments
    "QueryParameters",
    "Attachment",
    # profiles
    "ConnectionConfig",
    "ResponsePolicy",
    "ProfileDefaults",
    "ProfileConfig",
    # persisted state (SP-01, additive)
    "DEFAULT_MAX_INLINE_BASE64_BYTES",
    "AppState",
    "FileIOPolicy",
    # capabilities & models
    "CapabilityFlags",
    "ModelInfo",
    # normalized I/O
    "TextBlock",
    "ThinkingBlock",
    "MediaBlock",
    "ContentBlock",
    "Usage",
    "SavedFile",
    "NormalizedRequest",
    "NormalizedResponse",
    # MCP tool I/O
    "QueryMetadata",
    "QuerySubagentRequest",
    "QuerySubagentResponse",
    "ListModelsResponse",
    "ProfileSummary",
    "ListProfilesResponse",
]
