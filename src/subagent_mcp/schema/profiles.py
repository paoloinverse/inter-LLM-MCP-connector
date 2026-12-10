"""Profile configuration models - the exact shape of spec section 7.1.

Profiles are persisted as JSON under
``platformdirs.user_config_dir("subagent-mcp")/profiles/<id>.json`` (SP-01).
They never contain secrets: API keys live in the OS keyring and are
referenced by ``keyring_ref`` only.
"""

from pydantic import BaseModel, ConfigDict, Field

from .enums import Provider
from .parameters import QueryParameters


class ConnectionConfig(BaseModel):
    """How to reach the upstream provider."""

    model_config = ConfigDict(extra="forbid")

    base_url: str = Field(
        min_length=1, description="Provider API base URL, e.g. https://api.deepseek.com."
    )
    model: str = Field(min_length=1, description="Model identifier sent upstream.")
    timeout_sec: float = Field(
        default=300.0, gt=0, description="Request timeout in seconds (300 s+ for reasoning models)."
    )
    max_concurrency: int = Field(
        default=5, ge=1, description="Per-profile concurrency cap (asyncio.Semaphore, spec 6.1)."
    )


class ResponsePolicy(BaseModel):
    """Thinking-output policy (spec 3.1 ``include_thinking``, 8 Tab 3)."""

    model_config = ConfigDict(extra="forbid")

    include_thinking_default: bool = Field(
        default=False, description="Default: return thinking traces with the answer."
    )
    allow_client_override: bool = Field(
        default=True, description="Whether per-call include_thinking may override the default."
    )


class ProfileDefaults(QueryParameters):
    """Per-profile parameter defaults.

    Inherits every unified ``QueryParameters`` field and adds the default
    system prompt (spec section 7.1 ``defaults`` block).
    """

    system_prompt: str | None = Field(
        default=None, description="Default system prompt (empty string means none)."
    )


class ProfileConfig(BaseModel):
    """A saved sub-agent profile (spec section 7.1).

    ``schema_version`` supports SP-01 migrations; the JSON example in spec
    section 7.1 validates with the default version 1.
    """

    model_config = ConfigDict(extra="forbid")

    id: str = Field(
        min_length=1,
        description="Unique profile id; doubles as filename and keyring username.",
    )
    name: str = Field(min_length=1, description="Human-readable display name.")
    provider: Provider = Field(description="Provider family driving adapter selection.")
    connection: ConnectionConfig = Field(
        description="Endpoint, model, timeout and concurrency settings."
    )
    response_policy: ResponsePolicy = Field(default_factory=ResponsePolicy)
    defaults: ProfileDefaults = Field(default_factory=ProfileDefaults)
    schema_version: int = Field(
        default=1, ge=1, description="Profile schema version for migrations (SP-01)."
    )
    keyring_ref: str | None = Field(
        default=None, description="Keyring reference for the API key; never the key itself."
    )
