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
