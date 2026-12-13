"""Enumeration constants of the subagent-mcp kernel contract (v1).

All enums are string-based so JSON round-trips keep the lowercase wire values
used in profiles and MCP tool payloads (spec section 7.1, 3.1).
"""

from enum import StrEnum


class Provider(StrEnum):
    """LLM provider families supported by the adapter layer (spec section 4)."""

    OPENAI = "openai"
    OPENAI_COMPAT = "openai_compat"
    DEEPSEEK = "deepseek"
    ANTHROPIC = "anthropic"
    GEMINI = "gemini"


class SourceType(StrEnum):
    """How an attachment's bytes are referenced (spec section 5.1)."""

    PATH = "path"
    BASE64 = "base64"
    URL = "url"


class ReasoningEffort(StrEnum):
    """Reasoning/thinking effort levels for models that support them."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class ResponseFormat(StrEnum):
    """Requested response shape (spec section 3.1)."""

    TEXT = "text"
    JSON_OBJECT = "json_object"
    JSON_SCHEMA = "json_schema"


class TransportKind(StrEnum):
    """MCP transport a request arrived over (spec sections 6.2, 6.3)."""

    HTTP = "http"
    STDIO = "stdio"
