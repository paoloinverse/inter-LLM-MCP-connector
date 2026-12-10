# inter-LLM-MCP-connector

MCP server that exposes external multimodal LLMs (OpenAI, OpenAI-compatible, DeepSeek,
Anthropic, Google Gemini) as configurable **sub-agents**, plus a decoupled PySide6
control-plane GUI for network config, profile management and live query monitoring.

Distribution/package name: `subagent-mcp` (src layout, `src/subagent_mcp`).

## Status

Phase 1 — SP-00 (bootstrap & kernel contracts) complete. See `plans/` in the project
workspace for the sub-plan breakdown (SP-00..SP-08) and `tracking.md` for the
append-only status log.

## Layout

```text
src/subagent_mcp/
  schema/      # kernel: pure Pydantic v2 contracts, no I/O (frozen v1 after SP-00)
  core/        # orchestrator, profile store, secrets, events, file pipeline
  providers/   # adapter implementations + parameter sanitization
  transports/  # MCP server, streamable HTTP, STDIO shim, admin API, CLI
  gui/         # PySide6 control plane (SP-07)
```

## Development quickstart

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
ruff check .
pytest
```

Requires Python 3.11+.

## License

Apache-2.0 — see `LICENSE`.
