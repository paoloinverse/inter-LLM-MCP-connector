"""Presentation helpers for the activity table (SP-07 Tab 4). Pure functions."""

from __future__ import annotations

from typing import Any

#: Table/inspector colors per request status.
STATUS_COLORS = {
    "queued": "#6b7280",
    "running": "#1d4ed8",
    "completed": "#15803d",
    "failed": "#b91c1c",
    "cancelled": "#b45309",
}

#: Statuses that never change again (mirrors SP-04's SETTLED_STATUSES).
SETTLED = frozenset({"completed", "failed", "cancelled"})


def short_request_id(request_id: str | None, width: int = 10) -> str:
    """Abbreviated request id for the table (full id stays in the tooltip)."""
    if not request_id:
        return "—"
    return request_id if len(request_id) <= width else request_id[:width] + "…"


def format_elapsed(ms: float | None) -> str:
    """``1.2s`` / ``3m 05s`` / ``2h 07m``; an em dash when unknown."""
    if ms is None:
        return "—"
    seconds = max(0.0, float(ms) / 1000.0)
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, sec = divmod(int(seconds), 60)
    if minutes < 60:
        return f"{minutes}m {sec:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def usage_cells(usage: dict[str, Any] | None) -> tuple[str, str, str]:
    """(input, output, thinking) token counts as table text."""
    if not usage:
        return ("—", "—", "—")
    return tuple(  # type: ignore[return-value]
        str(int(usage.get(key) or 0))
        for key in ("input_tokens", "output_tokens", "thinking_tokens")
    )


def profile_model_label(record: dict[str, Any]) -> str:
    """``work · gpt-5-mini`` for the Profile/Model column."""
    profile = record.get("profile_id") or "—"
    model = record.get("model_used")
    return f"{profile} · {model}" if model else str(profile)


def elapsed_now(record: dict[str, Any], now: float) -> float:
    """Live elapsed time for an active row (``started_at`` is daemon time)."""
    started = record.get("started_at")
    if not started:
        return float(record.get("elapsed_ms") or 0.0)
    return max(0.0, (now - float(started)) * 1000.0)


def record_elapsed(record: dict[str, Any], now: float) -> float:
    """Settled rows use the server's elapsed_ms; active rows tick locally.

    ``latency_ms`` is the provider round-trip; it is the fallback for payloads
    that predate ``elapsed_ms`` on the SSE event (older daemons, fixtures).
    """
    if record.get("status") in SETTLED:
        return float(record.get("elapsed_ms") or record.get("latency_ms") or 0.0)
    return elapsed_now(record, now)


def format_saved_file(item: dict[str, Any]) -> str:
    """One inspector line per saved artifact."""
    name = item.get("filename") or item.get("path") or "(unnamed)"
    mime = item.get("mime_type") or "unknown type"
    size = item.get("size_bytes")
    size_text = f", {size} bytes" if isinstance(size, int) else ""
    uri = item.get("uri") or item.get("path") or ""
    return f"{name} ({mime}{size_text})\n  {uri}"


__all__ = [
    "SETTLED",
    "STATUS_COLORS",
    "elapsed_now",
    "format_elapsed",
    "format_saved_file",
    "profile_model_label",
    "record_elapsed",
    "short_request_id",
    "usage_cells",
]
