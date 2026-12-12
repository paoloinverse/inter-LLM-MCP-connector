# Changelog

All notable changes to this project are documented here.
Kernel schema changes follow the append-only policy (see `plans/README.md`, working
convention 2): breaking changes to `subagent_mcp.schema` require a CHANGELOG entry and
a touch of every dependent sub-plan.

## [Unreleased]

### Added
- SP-04: orchestrator & MCP server core (spec §3, §6.1, plans/SP-04) — kernel
  schema untouched, contract stays v1:
  * `core.orchestrator.QueryOrchestrator` — the full per-query pipeline:
    profile resolution (explicit id or active profile, else
    `NoActiveProfileError`), parameter merge (per-call overrides win over
    profile defaults; sanitization stays in the SP-02 adapters so warnings
    arrive once), `include_thinking` policy gate with a metadata warning when
    `response_policy.allow_client_override` is false, system-prompt fallback,
    SP-03 attachment routing (resolver -> MIME router; text blocks spliced
    into the prompt, media forwarded as kernel attachments), per-profile
    `asyncio.Semaphore` (`connection.max_concurrency`) around the upstream
    call, SP-03 artifact sink for returned media (inline payload kept under
    the threshold, above it the block carries only its
    `subagent://outputs/...` URI) and complete `QueryMetadata`
    (request_id/model_used/profile/usage/latency_ms/warnings/saved_files).
    Non-blocking audit (spec 6.1): store reads, adapter construction
    (keyring), MIME routing, base64 decode and artifact writes all run via
    `asyncio.to_thread`.
  * `core.registry.RequestRegistry` — request_id -> record
    (task/profile/transport/status/started_at/usage/latency/error) with
    `queued -> running -> completed|failed|cancelled` transitions, FIFO
    eviction of settled records and `started`/`completed`/`failed`/
    `cancelled` event hooks (sync or async subscribers, exceptions
    swallowed) for SP-06 telemetry; `registry.cancel(request_id)` signals
    the tracked task so admin cancellation reuses the MCP cancel path.
  * `transports.mcp_server.build_mcp_server` — official `mcp` SDK (v2)
    low-level `Server` exposing the kernel pydantic schemas verbatim:
    tools `query_subagent` (QuerySubagentRequest -> QuerySubagentResponse),
    `list_profiles` (with adapter-class capability presets) and `list_models`
    (active or named profile); resource template
    `subagent://outputs/{request_id}/{filename}` backed by the artifact sink
    (text-ish artifacts as `TextResourceContents`, binaries as
    `BlobResourceContents`; traversal/unknown URIs rejected). Expected
    errors (validation, `SubAgentMCPError`, `ProviderError`, unknown tool)
    come back as `is_error=True` results; content rendering maps
    text/thinking -> `TextContent`, inline images -> `ImageContent`, other
    inline media -> `EmbeddedResource`, above-threshold/remote media ->
    `ResourceLink`. Client cancellation cancels the SDK handler scope, so
    `CancelledError` propagates through the orchestrator into the upstream
    SDK call and aborts it (spec 6.1).
  * `providers.gemini.GeminiAdapter` now wires the SP-03 `GeminiFileLifecycle`
    (spec 5.2): media attachments over `files_api_min_bytes` (default 4 MiB,
    overridable per instance) upload via the Files API while `complete()`
    runs, poll to ACTIVE, send `file_data` parts and always clean up
    (`finally`), including on inference failure or FAILED remote state.
  * `core.errors`: `OrchestrationError` / `NoActiveProfileError`.
  * `core.artifacts`: public `is_safe_request_id` / `is_safe_filename`
    helpers (same rules the sink enforces on write) for the resource layer.
- SP-03: multimodal & file pass-through pipeline (spec §5, plans/SP-03) —
  `subagent_mcp.core.files` / `core.mimerouter` / `core.artifacts` and
  `providers.gemini_files` (kernel schema untouched, contract stays v1):
  * `AttachmentResolver` resolves all three `Attachment.source_type` values:
    `path` (aiofiles capped streaming reads at cap+1, allowlist enforced after
    `Path.resolve()` so `..`/symlink escapes are caught; empty allowlist =>
    CWD-sandbox default policy), `base64` (strict `validate=True` decode,
    4 MB inline cap on decoded size), `url` (pass-through as a kernel URL
    attachment only when `CapabilityFlags.url_inputs` and the MIME class is
    media; otherwise streaming httpx download with SSRF guard — default on,
    blocks private/loopback/link-local/reserved/multicast/unspecified, re-checked
    per redirect hop — plus a hard size cap; `MockTransport`-injectable).
    MIME precedence: `filetype` magic > explicit hint > `mimetypes` guess >
    `application/octet-stream` (magic wins on mismatch, spec 5.1).
  * `MIMERouter` routes by capability: image/audio/video/PDF -> kernel
    `Attachment` (base64 inline or URL pass-through) gated by `vision`/`audio`/
    `video`/`pdf`; text/code/JSON -> UTF-8 `TextBlock` with deterministic header
    `--- attachment: {filename} ({mime}, {size} bytes) ---` (BOM stripped);
    binaries -> `UnsupportedMIMEError` unless an extraction plugin
    (`pypdf`, `python-docx`; header gains `, extracted via {plugin}`) yields
    text — plugins behind the new `extract` optional extra.
  * `ArtifactSink.save()` writes returned binaries atomically
    (`store.atomic_write_bytes`, new binary sibling of SP-01's
    `atomic_write_text`) to `<output_dir>/<request_id>/<filename>`, emits the
    exact spec 3.2 URI `subagent://outputs/{request_id}/{filename}` as a kernel
    `SavedFile` (-> `NormalizedResponse.saved_files`) plus an inline
    `MediaBlock` when at/under the 4 MB default threshold; collisions get a
    deterministic `{stem}--{n}{ext}` suffix; request ids and filenames are
    validated (path/URI-unsafe characters rejected); default output dir is
    `platformdirs.user_data_dir("subagent-mcp")/outputs`.
  * `GeminiFileLifecycle.run()`: upload all -> poll all to `ACTIVE` (timeout +
    exponential backoff 0.5s..8s; `FAILED` -> `ProviderError`) -> run inference
    callback -> cleanup in `finally` (best-effort deletes, errors routed to an
    optional callback, never mask the main exception). Consumes the SP-02
    `GeminiAdapter` hook, now implemented (`upload_file` via `BytesIO` +
    `UploadFileConfig`, plus thin `get_file`/`delete_file`); `build_file_part()`
    helper produces `gt.Part(file_data=FileData(file_uri=...))` for SP-04.
  * `core.errors` additions (all under `SubAgentMCPError`): `FilePipelineError`
    family (`AttachmentReadError`, `AttachmentNotAllowedError`,
    `AttachmentTooLargeError`, `AttachmentDecodeError`, `UnsupportedMIMEError`,
    `URLFetchError`) and `ArtifactError`.
  * `pyproject.toml`: enabled the `extract` optional extra (`pypdf`,
    `python-docx`) that was reserved for SP-03/SP-08.
  * Tests: resolver (caps/allowlist/SSRF/MIME precedence, `MockTransport`),
    routing-table goldens per capability set, Gemini lifecycle order incl.
    cleanup-on-failure with injected clock/sleep, artifact round-trip + URI
    template — all offline.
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
