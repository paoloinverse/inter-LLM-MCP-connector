# Changelog

All notable changes to this project are documented here.
Kernel schema changes follow the append-only policy (see `plans/README.md`, working
convention 2): breaking changes to `subagent_mcp.schema` require a CHANGELOG entry and
a touch of every dependent sub-plan.

## [Unreleased]

### Added
- SP-02: provider adapters + parameter sanitization (spec §4.1/§4.2, plans/SP-02) —
  `subagent_mcp.providers`:
  * `BaseProviderAdapter`: `list_models` / `complete(NormalizedRequest) -> NormalizedResponse`
    / `health_check` / `capabilities`; SDK clients built lazily (tests inject fakes;
    injected clients are never closed by `aclose`); `CancelledError` always propagates.
  * `sanitize.sanitize_parameters`: capability-driven map → strip → warn engine with
    deterministic warning strings ("temperature dropped for deepseek-reasoner", ...),
    json_schema → json_object downgrade (kernel v1 carries no schema payload),
    reasoning-family model heuristics (`o\d`, `gpt-<N>+`; DeepSeek `reasoner`).
  * `OpenAIAdapter` / `DeepSeekAdapter`: Chat Completions + Responses API paths
    (reasoning-summary extraction for thinking on reasoning models), `max_tokens` →
    `max_completion_tokens` mapping for the reasoning family, DeepSeek
    `reasoning_content` + `< think>…< /think>` parser fallback and R1 sampling rules.
  * `AnthropicAdapter`: messages API with `thinking={"type":"enabled","budget_tokens":N}`
    (default 4096 + warning), `output_config.effort`, `stop_sequences`, native PDF/image
    document blocks; SDK 2.20 dropped sampling params from `MessageCreateParams`, so
    temperature/top_p/top_k/seed/penalties are always stripped with warnings (the plan's
    "temperature=1 when thinking" rule is N/A on this SDK — documented in the module).
  * `GeminiAdapter`: `client.aio` `generate_content`, `ThinkingConfig`
    (include_thoughts/thinking_budget/thinking_level), `max_output_tokens` mapping, inline
    `Blob` attachments (image/audio/video/pdf), Files-API `upload_file` hook
    (interface-only until SP-03 lands the lifecycle).
  * `registry.get_adapter` + `AdapterPool`: one cached adapter per provider-connection
    fingerprint (persistent SDK-owned HTTP client pools reused across queries, spec §6.1);
    raw API keys never appear in pool keys, fingerprints, or error messages; key resolution
    order explicit → injected store → SP-01 keyring store (loud headless failure).
  * Typed errors: `ProviderError`, `ProviderRequestError`, `MissingAPIKeyError`,
    `UnknownProviderError`, `UnsupportedAttachmentError` (PATH/URL resolution is SP-03).
  * Tests: golden sanitization matrix per provider × parameter, thinking-extraction
    fixtures for all four providers, discovery/health fixtures, factory covers every
    `Provider` enum value — all offline (mocked SDK clients, no network in CI).
- SP-00: repository bootstrap — src layout, `pyproject.toml` (distribution `subagent-mcp`,
  Python >= 3.11), ruff + pytest configuration, CI workflow.
- SP-00: **kernel contract v1** (`subagent_mcp.schema`, frozen after SP-00):
  enums (`Provider`, `SourceType`, `ReasoningEffort`, `ResponseFormat`, `TransportKind`),
  `QueryParameters`, `Attachment`, `ProfileConfig` (+ `ConnectionConfig`, `ResponsePolicy`,
  `ProfileDefaults`), `CapabilityFlags`, `ModelInfo`, content blocks (`TextBlock`,
  `ThinkingBlock`, `MediaBlock`, `ContentBlock`), `Usage`, `SavedFile`,
  `NormalizedRequest`/`NormalizedResponse`, and MCP tool I/O models
  (`QuerySubagentRequest`/`Response`, `QueryMetadata`, `ListModelsResponse`,
  `ListProfilesResponse`, `ProfileSummary`).
- SP-01 (additive kernel, contract stays v1): `subagent_mcp.schema.state` —
  `FileIOPolicy` and `AppState`, the persisted `state.json` contents
  (active-profile pointer, output dir, allowed read dirs, inline base64 cap
  with the spec 5.1 default of 4 MB).
- SP-01: config layer — `core.store.ProfileStore` (atomic CRUD for
  `profiles/*.json`, `state.json` active-profile pointer + file-I/O policy,
  profile schema-version migration hook, filename-safe profile ids),
  `core.secrets` (OS-keyring `SecretStore` with explicit headless `memory`
  fallback via `SUBAGENT_MCP_KEYRING_BACKEND`, loud `KeyringUnavailableError`
  when no keyring is reachable), `core.exchange` (export/import bundles with
  optional Fernet + PBKDF2 password encryption, rename/overwrite/skip collision
  policies, missing-key prompt callback), thin `core.cli` helpers for the
  future `subagent-mcp config` command, and the `core.errors` exception family.
