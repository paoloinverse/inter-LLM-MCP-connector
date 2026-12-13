"""``python -m subagent_mcp`` entrypoint (SP-05)."""

from .transports.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
