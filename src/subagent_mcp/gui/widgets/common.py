"""Small shared widgets for the control plane (SP-07)."""

from __future__ import annotations

from PySide6.QtWidgets import QFormLayout, QLabel, QWidget


class StatusPill(QLabel):
    """Colored dot + text for listener/SSE state."""

    COLORS = {
        "ok": "#15803d",
        "busy": "#b45309",
        "error": "#b91c1c",
        "idle": "#6b7280",
    }

    def __init__(self, text: str = "unknown", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.set_state("idle", text)

    def set_state(self, state: str, text: str | None = None) -> None:
        color = self.COLORS.get(state, self.COLORS["idle"])
        self.setText(f"● {text or state}")
        self.setStyleSheet(f"color: {color}; font-weight: 600;")
        self.setToolTip(self.text())


class HintLabel(QLabel):
    """Dimmed one-line hint under a control."""

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setWordWrap(True)
        self.setStyleSheet("color: #6b7280;")


def add_form_row(
    form: QFormLayout, label: str, widget: QWidget, tooltip: str | None = None
) -> None:
    """Append a row and apply *tooltip* to both label and widget."""
    if tooltip:
        widget.setToolTip(tooltip)
    form.addRow(label, widget)
    if tooltip:
        item = form.itemAt(form.rowCount() - 1, QFormLayout.ItemRole.LabelRole)
        if item is not None and item.widget() is not None:
            item.widget().setToolTip(tooltip)


__all__ = ["HintLabel", "StatusPill", "add_form_row"]
