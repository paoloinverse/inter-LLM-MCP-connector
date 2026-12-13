# Kernel Schema Change Policy

The **kernel** is `subagent_mcp.schema`: pure Pydantic v2 models, no I/O. It is
the wire contract for the MCP tools, the profile/state files and every layer
between the GUI and the providers. `KERNEL_CONTRACT_VERSION` is currently **1**
(`subagent_mcp.schema.KERNEL_CONTRACT_VERSION`).

This policy is the release-hygiene half of SP-08; it makes the freeze declared
after SP-00 explicit and reviewable.

## Why it is frozen

Everything codes against it:

* providers map `NormalizedRequest` to SDK calls and `NormalizedResponse` back;
* the orchestrator merges `QueryParameters` and builds `QuerySubagentRequest`;
* the MCP server advertises `QuerySubagentRequest`/`QuerySubagentResponse` as
tool schemas, so **the kernel is what MCP clients see**;
* the profile store validates `ProfileConfig` from disk, and export/import
  bundles carry it;
* the GUI reads the same models through the Admin API.

A rename or type change here is a breaking change for persisted profiles,
third-party clients and the GUI at once.

## Allowed without a version bump (additive)

* **New optional fields with defaults** on existing models, where old payloads
  still validate and the new field does not change existing meaning.
  (`AppState`/`FileIOPolicy` in SP-01 are the precedent: a new module, contract
  still v1.)
* **New models, modules or exports** that existing models do not reference.
* **New enum members** only after checking every `match`/exhaustive mapping; the
  provider registry and capability tables must cover them in the same change.
* Docstrings, descriptions and validation messages (no wire change).

Additive fields must be optional with a safe default. If an old daemon reads a
profile written by a new build, the old daemon must still validate it (Pydantic
models use `extra="forbid"` in several places, so a new required field is a
breaking change).

## Not allowed without a version bump (breaking)

* Renaming or removing a field, model or enum member.
* Changing a field's type, wire name/alias, or default in a way that changes
  behaviour for an existing payload.
* Making an optional field required, or tightening a validator that previously
  accepted stored data.
* Changing the meaning of an existing field (e.g. redefining `max_tokens`).

## Persisted schemas

`ProfileConfig.schema_version` and `AppState.schema_version` are independent of
`KERNEL_CONTRACT_VERSION` and exist for migrations:

* `ProfileStore` refuses to save a profile whose `schema_version` is not the
  current one and can migrate older files on read (`CURRENT_PROFILE_SCHEMA_VERSION`).
* `AppState` starts at 1; a new field that needs a different interpretation of
  old data must bump it and add a migration.
* Never silently rewrite a user's profile in a way that loses data.

## Process for a change

1. **Propose** the change in the relevant sub-plan and state whether it is
   additive or breaking.
2. **Update** `subagent_mcp/schema/`, then every dependent layer in the same
   change: providers, orchestrator, MCP server, Admin API, GUI, store.
3. **Touch the contract test**: `tests/test_kernel_contract.py` pins enum wire
   values, discriminated unions and serialization. A deliberate change updates
   that test; an accidental one fails it.
4. **CHANGELOG**: every schema change gets an entry. A breaking change also
   bumps `KERNEL_CONTRACT_VERSION`, notes the migration path, and lists the
   dependent sub-plans that were touched (plans/README.md, working convention 2).
5. **Persisted data**: add a migration and a test that reads an old file.
6. **Docs**: update `docs/providers/*.md` when a field changes what a provider
   receives, and `docs/security.md` when a new field can carry sensitive data.

## Release notes for v1

Contract v1 shipped in `0.1.0` with the full tool I/O surface, profiles, state,
capabilities and normalized request/response models. The SP-07 inspector detail
(`QueryDetail`) deliberately lives in `core.registry`, **not** in the kernel: it
is daemon-owned telemetry, exposed only by `GET /queries/{id}`, so it can evolve
without touching the client-facing contract.
