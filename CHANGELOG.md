# Changelog

All notable changes to this project are documented here.
Kernel schema changes follow the append-only policy (see `plans/README.md`, working
convention 2): breaking changes to `subagent_mcp.schema` require a CHANGELOG entry and
a touch of every dependent sub-plan.

## [0.1.0] - 2026-12-12

First release. Kernel contract v1; Apache-2.0; Python 3.11+.

### Added
- SP-08: integration, E2E, packaging and documentation (spec §9 Phase 4 + release
  hygiene; plans/SP-08) — kernel schema untouched, contract stays v1:
  * **Cooperative operator cancellation.** `QueryOrchestrator.query` now runs the
    pipeline in a tracked *work* task; the Admin API / GUI Cancel button cancels
    that task and the orchestrator raises the new `QueryCancelledError`, which the
    MCP layer renders as an `is_error=True` tool result ("Query … was cancelled
    from the control plane"). This removes the SDK modern streamable-HTTP writer's
    `IndexError`/500 on a cancelled request handler and leaves the MCP session
    usable. Client-side MCP cancellation (`notifications/cancelled`) still cancels
    the handler and propagates `CancelledError`, per spec 6.1.
  * **`subagent-mcp config profiles create`** — the headless counterpart of GUI
    Tab 2: derives a filename-safe id from the name (or `--id`), fills the
    provider's default base URL (shared `providers.registry.DEFAULT_BASE_URLS`
    with the GUI), activates the first profile automatically and stores no
    secret. Supports `--base-url`, `--activate`.
  * **E2E tests.** `tests/test_e2e_daemon.py` starts a real `subagent-mcp
    --daemon` subprocess, drives it with a real MCP Streamable HTTP client through
    **12 concurrent multimodal queries** against a local OpenAI-compatible
    upstream, cancels a query through the Admin API (asserting the `is_error`
    result and a still-usable session) and verifies a clean SIGTERM (exit 0).
    `tests/test_smoke_providers.py` is the opt-in real-provider smoke suite
    (`SUBAGENT_MCP_SMOKE=1` + provider keys; `SUBAGENT_MCP_SMOKE_MULTIMODAL=1` for
    images).
  * **Packaging.** Wheel built with hatchling and installed into a fresh venv
    with `[gui,extract]`; `subagent-mcp --daemon`, `--stdio` (proxy and
    standalone) and `--gui` smoke-tested from the installed wheel. New
    `docs/packaging.md` records per-OS config/log/runtime paths, keyring backends
    and the PyInstaller caveat.
  * **Documentation.** README 10-minute quickstart (GUI-first and headless),
    per-provider guides (`docs/providers/`), security guide, troubleshooting,
    packaging guide, E2E checklist, kernel schema change policy, and an updated
    GUI manual checklist.
  * **CI.** `.github/workflows/ci.yml` installs `.[dev,gui]` (the `[dev]` extra
    does not include PySide6), the Qt offscreen runtime libraries, runs ruff +
    pytest on Python 3.11–3.13, and builds/installs the wheel in a clean venv in
    a second job. It triggers on pull requests and on pushes to `main`.
  * **License decision:** Apache-2.0 (permissive, patent grant; compatible with
    the bundled SDKs).
- SP-07: PySide6 control plane (spec §8, §9 Phase 4; plans/SP-07) — kernel schema
  untouched, contract stays v1:
  * `gui.client.AdminClient` — Qt-free, synchronous Admin API client used by the
    GUI worker thread and the tests (status/interfaces, profile CRUD + keys +
    activate + models + import/export, state/File-I/O, listener control, queries
    and cancel). Server errors surface as `AdminError` with status, stable code
    and validation details; unreachable daemons are distinguishable.
  * `gui.sse` — incremental SSE parser plus `SSEClient`, a reconnecting
    subscriber with exponential backoff, jitter, `Last-Event-ID` resume and
    explicit status transitions (`connecting/open/retrying/closed`).
  * `gui.workers` — one `ApiWorker` QThread with a FIFO job queue behind
    `ApiService.call(fn, on_ok, on_err)` (callbacks run on the GUI thread) and
    an `SSEWorker` QThread; the Qt loop never performs socket I/O.
  * `gui.daemon` — `probe_admin`, `DaemonSupervisor`: adopt a running daemon or
    spawn `subagent-mcp --daemon` as a child (log to the user log dir), wait for
    `/health`, and stop only a daemon the GUI started.
  * `gui.widgets` — four tabs: **Server & Transports** (NIC discovery, port,
    token + regenerate, start/stop/restart, live status, Claude Desktop/Cursor
    STDIO snippets for proxy/standalone), **Profiles & Providers** (sidebar with
    active badge and Add/Duplicate/Delete/Import/Export, provider/base URL,
    masked keyring key, Test & Fetch Models, searchable model box),
    **Parameters & Policy** (system prompt, thinking policy + override,
    sampling/reasoning controls with `CapabilityFlags`-derived tooltips,
    daemon-wide File-I/O policy) and **Live Activity** (query table with live
    elapsed time and per-row cancel, split inspector with effective parameters,
    thinking trace, final response, saved files and warnings).
  * `gui.app` — QApplication bootstrap, single-instance guard (`QLockFile`, PID
    checked), `subagent-mcp --gui [--admin-url --admin-token --no-spawn --no-tray
    --allow-multiple]` and the `subagent-mcp-gui` script entry point. PySide6 is
    imported lazily and declared as the `[gui]` extra.
  * System tray: close-to-tray with a notification, show/start/stop/quit menu;
    tray-quit shuts the workers down and stops an owned daemon.
  * Daemon-side inspector data (additive): `RequestRecord.detail` / `QueryDetail`
    records the effective parameters, prompt/system prompt, attachments summary,
    thinking + final text (16 KiB cap per field, `truncated` flag), warnings and
    saved files. Exposed only by `GET /queries/{id}` (`include_detail=True`);
    list/SSE payloads gain a cheap `has_detail` flag and stay small.
  * Tests: AdminClient against a real threaded admin server (CRUD, keys, listener
    control, queries + cancel, import/export, error mapping), SSE parser +
    reconnection/resume/stop, snippet generation, pytest-qt smoke tests for every
    tab and the inspector, a real daemon spawn/stop test and a 300-event SSE burst
    proving the UI event loop keeps ticking. Manual checklist:
    `docs/gui-manual-test.md`.
- SP-06: Admin Control API and live telemetry (spec §8 intro, §9 Phase 3;
  plans/SP-06) — kernel schema untouched, contract stays v1:
  * `core.events` — in-process `EventBus` with monotonically numbered events
    (`query_started|completed|failed|cancelled`, `profile_changed`,
    `listener_changed`, additive `file_io_changed`), bounded per-subscriber
    queues with an explicit `DropPolicy` (`drop_oldest` / `drop_newest`) and
    per-subscription drop counters, a bounded history ring for
    `Last-Event-ID` replay, and `attach_registry()` to bridge SP-04's
    `RequestRegistry` lifecycle into the bus. Ordering guarantees documented.
  * `transports.admin.AdminAPI` — the localhost-only control surface the GUI
    (SP-07) drives: `GET /status` (version, listener, profile/query counts),
    `/interfaces`, profile CRUD + `PUT /profiles/{id}/api-key` + `activate` +
    `models` + bundle `import`/`export`, `/state` + `/file-io` policy, listener
    `start|stop|rebind|restart|regenerate-token`, `/queries` (list/detail/
    cancel) and `GET /events` (SSE with heartbeats, `types=` filter,
    `Last-Event-ID` replay and `dropped` notices). Errors map the core error
    family to stable JSON status/codes; optional bearer token
    (`--admin-token`) protects everything but `/health`.
  * `transports.admin.AdminServer` / `AdminSettings` — programmatic Uvicorn
    wrapper shared with the daemon; `AdminSettings` refuses any non-loopback
    bind, so the admin surface can never be reached from the network.
  * `QueryOrchestrator.reload_profile()` / `reload_file_io()` and
    `AdapterPool.evict()` — hot reload drops the pooled upstream client (old
    connection/API key) and the per-profile semaphore; profiles are re-read
    per query, so edits apply without a daemon restart. The artifact sink is
    rebuilt from `state.json` after a File-I/O edit.
  * `transports.security.BearerAuthMiddleware(open_paths=…)` — unauthenticated
    carve-outs (the admin `/health` probe); SP-05 behavior unchanged.
  * `ServerRuntime.bus` — `build_runtime()` wires the bus to the registry so
    telemetry exists before the admin API starts; `aclose()` closes
    subscriptions.
  * `subagent-mcp --daemon` gains `--admin-port` (default 8766, `0` =
    ephemeral), `--admin-token` / `$SUBAGENT_MCP_ADMIN_TOKEN` and
    `--no-admin`; the banner prints the Admin API URL and auth mode. A busy
    admin port is reported without taking the MCP listener down.
  * Tests: event-bus ordering/drop policies/replay/close, admin API CRUD +
    hot reload (profile/model/semaphore/sink), listener control against the
    real `ListenerManager` with an MCP client (token regeneration keeps the
    live port), query listing + cancel, SSE lifecycle under 8 concurrent
    queries, `Last-Event-ID` replay, type filter, keep-alive pings, admin
    token enforcement, loopback-only bind validation and import/export.
- SP-05: transports, binding security and the unified CLI (spec §6.2, §6.3, §9
  Phase 3; plans/SP-05) — kernel schema untouched, contract stays v1:
  * `transports.http.ListenerManager` — programmatic, idempotent
    `start` / `stop` / `rebind` / `restart` of an MCP
    `StreamableHTTPSessionManager` on Starlette + Uvicorn. Each (re)bind
    builds a fresh session manager around the same low-level `Server`
    (the SDK forbids reusing one after `run()`), supports `port=0` and
    reports the actual bound port. Uvicorn's process-wide signal handlers
    are disabled so the daemon owns SIGINT/SIGTERM.
  * `transports.interfaces` — spec §6.2 discovery via `psutil.net_if_addrs()`:
    `127.0.0.1`, `0.0.0.0`, then every active IPv4/IPv6 NIC (down and
    duplicate/loopback entries skipped; IPv6 `%zone` suffixes preserved).
    `validate_bind_host` accepts only IP literals/`localhost`.
  * `transports.security` — pure-ASGI `BearerAuthMiddleware` (constant-time
    token compare, `WWW-Authenticate: Bearer`, 401), optional IP/CIDR
    allowlist (403, direct peer address), and `generate_auth_token()` for
    the GUI's one-click generator. `ListenerManager` refuses any
    non-loopback bind without a token, so a non-local listener is never
    served open; TLS stays at a reverse proxy and non-loopback status
    carries an explicit warning (silenced by `tls_terminated`).
  * `transports.stdio` — spec §6.3 shim: **proxy mode** forwards every MCP
    request to a running daemon through an SDK `Client` (queries execute in
    the daemon, so they appear in its `RequestRegistry` and reuse pooled
    provider connections; cancellation propagates as
    `notifications/cancelled`), and **standalone mode** serves the embedded
    orchestrator over stdin/stdout. `probe_daemon()` powers
    `--mode auto` (proxy when `GET /health` answers, standalone otherwise).
  * `transports.runtime.build_runtime` — one construction path for the
    daemon and the standalone shim (SP-01 store, keyring, SP-02 adapter
    pool, SP-04 registry + orchestrator).
  * `transports.cli` + `__main__.py` + `[project.scripts] subagent-mcp` —
    `--daemon` (host/port/token/allowlist/TLS-warning flags, auto-generates
    and prints a token for non-loopback binds), `--stdio [--profile]`
    (auto/proxy/standalone), `--gui` stub, and the `config profiles
    list|show|delete|export|import`, `config active set`, `config key set`
    and `config token generate` subcommands. Secrets are read from a
    prompt/`--stdin` and never echoed; stdout stays clean in STDIO mode.
  * `QueryOrchestrator(default_profile_id=…)` pins unpinned requests for
    `--stdio --profile <id>` (standalone and proxy).
  * `core.errors`: `TransportError` / `ListenerError` /
    `ListenerConfigError` / `ListenerStartError` / `StdioTransportError`.
  * Tests: interface discovery, security middleware, real-socket HTTP
    integration (loopback open, non-loopback 401, allowlist 403, rebind
    without restart, idempotent start/stop, HTTP cancellation), STDIO
    proxy/standalone in-process and subprocess smoke tests (including a
    fake OpenAI upstream + fake keyring backend), and CLI/config tests.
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

### Fixed
- SP-08: **Gemini adapter, found by the first live API run** - `HttpOptions.timeout`
  is in milliseconds, but the adapter passed `timeout_sec` unchanged, so every
  real call carried a ~300 ms deadline and was rejected with "Manually set
  deadline 1s is too short. Minimum allowed deadline is 10s." The timeout is now
  `timeout_sec * 1000` with a 10 s floor; two regression tests pin the value the
  SDK actually receives.
- SP-08: **Gemini adapter, found by the first live API run** - output tokens were
  read from a non-existent `usage_metadata.response_token_count`, so every real
  Gemini response reported `output_tokens=0` (and the GUI/`/queries` telemetry
  with it). It now reads `candidates_token_count`, keeping the old name as a
  fallback.
- SP-08: operator cancel (Admin API / GUI) no longer makes the MCP SDK's modern
  streamable-HTTP writer index an empty result list and answer 500; the client now
  receives a normal `is_error` tool result (see the SP-08 entry above).
- SP-08: Anthropic thinking no longer defaults `max_tokens` to 4096 while also
  defaulting `budget_tokens` to 4096 (the Messages API requires
  `budget_tokens < max_tokens`). With thinking enabled and no `max_tokens`, the
  default is now 8192; an explicit budget at/above `max_tokens` is reduced with a
  warning, and `max_tokens <= 1024` raises a clean `ProviderError` instead of a
  provider 400.

### Changed
- SP-08: `RequestRegistry.cancel` targets the orchestrator's work task (not the
  MCP request handler); the record lifecycle and `query_cancelled` SSE event are
  unchanged.
- SP-08: CI and the development quickstart use `pip install -e ".[dev,gui]"`;
  `[dev]` alone has never included PySide6.
