# Changelog

All notable changes to this project are documented here.
Kernel schema changes follow the append-only policy (see `plans/README.md`, working
convention 2): breaking changes to `subagent_mcp.schema` require a CHANGELOG entry and
a touch of every dependent sub-plan.

## [Unreleased]

### Added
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
