"""Tab 3 - parameters & multimodal policy (SP-07, spec section 8 Tab 3).

Two independently saved scopes: the selected profile's generation defaults
(``PUT /profiles/{id}``) and the daemon-wide File-I/O policy
(``PUT /file-io``). Parameter tooltips come from the adapter's
``CapabilityFlags`` preset - the GUI never calls a provider.
"""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ..capabilities import PARAMETER_LABELS, parameter_hints
from ..client import AdminError, profile_body
from ..workers import ApiService
from .common import HintLabel, add_form_row

#: Sentinel value shown as "default" (means: do not send this parameter).
UNSET_INT = -1
UNSET_FLOAT = -1.0
UNSET_PENALTY = -3.0

REASONING_EFFORTS = ("low", "medium", "high")
RESPONSE_FORMATS = ("text", "json_object", "json_schema")


def _optional_int(value: int) -> int | None:
    return None if value < 0 else int(value)


def _optional_float(value: float, sentinel: float) -> float | None:
    return None if value <= sentinel else float(value)


class ParametersTab(QWidget):
    """System prompt, thinking policy, sampling/reasoning defaults, File-I/O."""

    status_message = Signal(str)
    error = Signal(str)

    def __init__(self, api: ApiService, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.api = api
        self._profile: dict[str, Any] | None = None
        self._build_ui()

    # -- construction ------------------------------------------------------------

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        host = QWidget()
        scroll.setWidget(host)
        layout = QVBoxLayout(host)
        outer.addWidget(scroll)

        header = QHBoxLayout()
        self.profile_label = QLabel("No profile selected")
        self.profile_label.setStyleSheet("font-weight: 600;")
        self.save_button = QPushButton("Save defaults")
        self.reload_button = QPushButton("Reload")
        self.save_button.clicked.connect(self.save_profile_defaults)
        self.reload_button.clicked.connect(self.reload)
        header.addWidget(self.profile_label, 1)
        header.addWidget(self.reload_button)
        header.addWidget(self.save_button)
        layout.addLayout(header)

        prompt_box = QGroupBox("Default system prompt")
        prompt_layout = QVBoxLayout(prompt_box)
        self.system_prompt_edit = QPlainTextEdit()
        self.system_prompt_edit.setPlaceholderText(
            "Prepended to every query for this profile unless the client overrides it."
        )
        self.system_prompt_edit.setMinimumHeight(110)
        prompt_layout.addWidget(self.system_prompt_edit)
        layout.addWidget(prompt_box)

        thinking_box = QGroupBox("Thinking output")
        thinking_form = QFormLayout(thinking_box)
        self.thinking_combo = QComboBox()
        self.thinking_combo.addItem("Final answer only", False)
        self.thinking_combo.addItem("Include thinking traces", True)
        thinking_form.addRow("Default", self.thinking_combo)
        self.allow_override_check = QCheckBox("Allow per-call include_thinking override")
        self.allow_override_check.setToolTip(
            "When off, a client's include_thinking argument is ignored with a warning."
        )
        thinking_form.addRow("", self.allow_override_check)
        layout.addWidget(thinking_box)

        sampling_box = QGroupBox("Sampling & reasoning defaults")
        grid = QGridLayout(sampling_box)
        self.temperature_spin = self._float_spin(-1.0, 2.0, 0.05, UNSET_FLOAT)
        self.top_p_spin = self._float_spin(-1.0, 1.0, 0.01, UNSET_FLOAT)
        self.top_k_spin = self._int_spin(-1, 10000, UNSET_INT)
        self.max_tokens_spin = self._int_spin(-1, 2_000_000, UNSET_INT)
        self.frequency_spin = self._float_spin(-3.0, 2.0, 0.1, UNSET_PENALTY)
        self.presence_spin = self._float_spin(-3.0, 2.0, 0.1, UNSET_PENALTY)
        self.thinking_budget_spin = self._int_spin(-1, 1_000_000, UNSET_INT)
        self.seed_spin = self._int_spin(-1, 2_147_483_647, UNSET_INT)

        self.reasoning_combo = QComboBox()
        self.reasoning_combo.addItem("default", None)
        for effort in REASONING_EFFORTS:
            self.reasoning_combo.addItem(effort, effort)
        self.response_format_combo = QComboBox()
        self.response_format_combo.addItem("default", None)
        for fmt in RESPONSE_FORMATS:
            self.response_format_combo.addItem(fmt, fmt)
        self.stop_edit = QLineEdit()
        self.stop_edit.setPlaceholderText("comma-separated; empty = default")

        widgets = {
            "temperature": self.temperature_spin,
            "top_p": self.top_p_spin,
            "top_k": self.top_k_spin,
            "max_tokens": self.max_tokens_spin,
            "frequency_penalty": self.frequency_spin,
            "presence_penalty": self.presence_spin,
            "thinking_budget": self.thinking_budget_spin,
            "seed": self.seed_spin,
            "reasoning_effort": self.reasoning_combo,
            "response_format": self.response_format_combo,
            "stop": self.stop_edit,
        }
        self._parameter_widgets: dict[str, QWidget] = widgets
        for index, (name, widget) in enumerate(widgets.items()):
            row, column = divmod(index, 2)
            cell = QVBoxLayout()
            label = QLabel(PARAMETER_LABELS.get(name, name))
            cell.addWidget(label)
            cell.addWidget(widget)
            holder = QWidget()
            holder.setLayout(cell)
            grid.addWidget(holder, row, column)
        self.reset_button = QPushButton("Reset to defaults")
        self.reset_button.clicked.connect(self.reset_parameters)
        grid.addWidget(self.reset_button, (len(widgets) + 1) // 2, 1)
        layout.addWidget(sampling_box)

        file_box = QGroupBox("File I/O policy (daemon-wide)")
        file_form = QFormLayout(file_box)
        output_row = QHBoxLayout()
        self.output_dir_edit = QLineEdit()
        self.output_dir_edit.setPlaceholderText("default artifact directory")
        self.output_browse_button = QPushButton("Browse…")
        self.output_browse_button.clicked.connect(self._browse_output_dir)
        output_row.addWidget(self.output_dir_edit, 1)
        output_row.addWidget(self.output_browse_button)
        file_form.addRow("Output directory", output_row)
        self.allowed_dirs_edit = QPlainTextEdit()
        self.allowed_dirs_edit.setPlaceholderText("one directory per line; empty = no allowlist")
        self.allowed_dirs_edit.setMinimumHeight(80)
        file_form.addRow("Allowed read dirs", self.allowed_dirs_edit)
        self.max_inline_spin = QSpinBox()
        self.max_inline_spin.setRange(1, 1024)
        self.max_inline_spin.setSuffix(" MB")
        add_form_row(
            file_form,
            "Max inline base64",
            self.max_inline_spin,
            "Attachments above this size are rejected instead of inlined (spec 5.1).",
        )
        self.save_file_io_button = QPushButton("Save File I/O policy")
        self.save_file_io_button.clicked.connect(self.save_file_io)
        file_form.addRow("", self.save_file_io_button)
        layout.addWidget(file_box)

        self.policy_hint = HintLabel(
            "File I/O changes apply to new queries immediately (hot reload)."
        )
        layout.addWidget(self.policy_hint)
        layout.addStretch(1)

    def _float_spin(
        self, minimum: float, maximum: float, step: float, sentinel: float
    ) -> QDoubleSpinBox:
        spin = QDoubleSpinBox()
        spin.setRange(minimum, maximum)
        spin.setSingleStep(step)
        spin.setDecimals(3 if step < 0.1 else 2)
        spin.setValue(sentinel)
        spin.setSpecialValueText("default")
        return spin

    def _int_spin(self, minimum: int, maximum: int, sentinel: int) -> QSpinBox:
        spin = QSpinBox()
        spin.setRange(minimum, maximum)
        spin.setValue(sentinel)
        spin.setSpecialValueText("default")
        return spin

    # -- data ------------------------------------------------------------------

    def set_profile(self, profile: dict[str, Any] | None) -> None:
        """Load one profile's defaults (called when Tab 2's selection changes)."""
        self._profile = profile
        if not profile:
            self.profile_label.setText("No profile selected")
            self.save_button.setEnabled(False)
            return
        self.save_button.setEnabled(True)
        self.profile_label.setText(
            f"Defaults for {profile.get('name') or profile['id']} ({profile['id']})"
        )
        defaults = profile.get("defaults") or {}
        policy = profile.get("response_policy") or {}
        self.system_prompt_edit.setPlainText(defaults.get("system_prompt") or "")
        include = bool(policy.get("include_thinking_default"))
        self.thinking_combo.setCurrentIndex(1 if include else 0)
        self.allow_override_check.setChecked(bool(policy.get("allow_client_override", True)))

        self._set_optional_float(self.temperature_spin, defaults.get("temperature"), UNSET_FLOAT)
        self._set_optional_float(self.top_p_spin, defaults.get("top_p"), UNSET_FLOAT)
        self._set_optional_int(self.top_k_spin, defaults.get("top_k"))
        self._set_optional_int(self.max_tokens_spin, defaults.get("max_tokens"))
        self._set_optional_float(
            self.frequency_spin, defaults.get("frequency_penalty"), UNSET_PENALTY
        )
        self._set_optional_float(
            self.presence_spin, defaults.get("presence_penalty"), UNSET_PENALTY
        )
        self._set_optional_int(self.thinking_budget_spin, defaults.get("thinking_budget"))
        self._set_optional_int(self.seed_spin, defaults.get("seed"))
        self._set_combo(self.reasoning_combo, defaults.get("reasoning_effort"))
        self._set_combo(self.response_format_combo, defaults.get("response_format"))
        stop = defaults.get("stop")
        if isinstance(stop, list):
            stop = ", ".join(str(item) for item in stop)
        self.stop_edit.setText(stop or "")
        self.apply_hints(str(profile.get("provider") or "openai"))

    @staticmethod
    def _set_optional_float(spin: QDoubleSpinBox, value: Any, sentinel: float) -> None:
        spin.setValue(float(value) if isinstance(value, (int, float)) else sentinel)

    @staticmethod
    def _set_optional_int(spin: QSpinBox, value: Any) -> None:
        spin.setValue(int(value) if isinstance(value, (int, float)) else UNSET_INT)

    @staticmethod
    def _set_combo(combo: QComboBox, value: Any) -> None:
        index = combo.findData(value) if value is not None else 0
        combo.setCurrentIndex(index if index >= 0 else 0)

    def apply_hints(self, provider: str) -> None:
        """Provider-aware tooltips sourced from ``CapabilityFlags``."""
        hints = parameter_hints(provider)
        for name, widget in self._parameter_widgets.items():
            hint = hints.get(name)
            if hint is None:
                continue
            widget.setToolTip(hint.tooltip)

    def reset_parameters(self) -> None:
        self.temperature_spin.setValue(UNSET_FLOAT)
        self.top_p_spin.setValue(UNSET_FLOAT)
        self.top_k_spin.setValue(UNSET_INT)
        self.max_tokens_spin.setValue(UNSET_INT)
        self.frequency_spin.setValue(UNSET_PENALTY)
        self.presence_spin.setValue(UNSET_PENALTY)
        self.thinking_budget_spin.setValue(UNSET_INT)
        self.seed_spin.setValue(UNSET_INT)
        self.reasoning_combo.setCurrentIndex(0)
        self.response_format_combo.setCurrentIndex(0)
        self.stop_edit.clear()

    # -- saving -----------------------------------------------------------------

    def collect_defaults(self) -> dict[str, Any]:
        """The ``defaults`` block from the current form (None fields omitted)."""
        stop_raw = self.stop_edit.text().strip()
        stop: str | list[str] | None = None
        if stop_raw:
            parts = [part.strip() for part in stop_raw.split(",") if part.strip()]
            stop = parts if len(parts) > 1 else (parts[0] if parts else None)
        return {
            "system_prompt": self.system_prompt_edit.toPlainText() or None,
            "temperature": _optional_float(self.temperature_spin.value(), UNSET_FLOAT),
            "top_p": _optional_float(self.top_p_spin.value(), UNSET_FLOAT),
            "top_k": _optional_int(self.top_k_spin.value()),
            "max_tokens": _optional_int(self.max_tokens_spin.value()),
            "frequency_penalty": _optional_float(self.frequency_spin.value(), UNSET_PENALTY),
            "presence_penalty": _optional_float(self.presence_spin.value(), UNSET_PENALTY),
            "thinking_budget": _optional_int(self.thinking_budget_spin.value()),
            "seed": _optional_int(self.seed_spin.value()),
            "reasoning_effort": self.reasoning_combo.currentData(),
            "response_format": self.response_format_combo.currentData(),
            "stop": stop,
        }

    def save_profile_defaults(self) -> None:
        profile = self._profile
        if not profile:
            return
        payload = profile_body(profile)
        payload["defaults"] = self.collect_defaults()
        payload["response_policy"] = {
            "include_thinking_default": bool(self.thinking_combo.currentData()),
            "allow_client_override": self.allow_override_check.isChecked(),
        }
        profile_id = str(payload["id"])
        self.api.call(
            lambda client: client.update_profile(profile_id, payload),
            on_ok=self._saved,
            on_err=self._failed,
        )

    def _saved(self, profile: dict[str, Any]) -> None:
        self._profile = profile
        self.status_message.emit(f"Defaults saved for {profile['id']!r}")

    def reload(self) -> None:
        profile_id = (self._profile or {}).get("id")
        if not profile_id:
            return
        self.api.call(
            lambda client: client.get_profile(str(profile_id)),
            on_ok=self.set_profile,
            on_err=self._failed,
        )

    # -- file I/O ------------------------------------------------------------------

    def load_file_io(self) -> None:
        self.api.call(
            lambda client: client.get_file_io(), on_ok=self.apply_file_io, on_err=self._failed
        )

    def apply_file_io(self, policy: dict[str, Any]) -> None:
        self.output_dir_edit.setText(str(policy.get("output_dir") or ""))
        dirs = policy.get("allowed_read_dirs") or []
        self.allowed_dirs_edit.setPlainText("\n".join(str(item) for item in dirs))
        size = int(policy.get("max_inline_base64_bytes") or 4 * 1024 * 1024)
        self.max_inline_spin.setValue(max(1, round(size / (1024 * 1024))))

    def save_file_io(self) -> None:
        policy = {
            "output_dir": self.output_dir_edit.text().strip() or None,
            "allowed_read_dirs": [
                line.strip()
                for line in self.allowed_dirs_edit.toPlainText().splitlines()
                if line.strip()
            ],
            "max_inline_base64_bytes": int(self.max_inline_spin.value()) * 1024 * 1024,
        }
        self.api.call(
            lambda client: client.set_file_io(policy),
            on_ok=self._file_io_saved,
            on_err=self._failed,
        )

    def _file_io_saved(self, payload: dict[str, Any]) -> None:
        policy = payload.get("file_io") or payload
        self.apply_file_io(policy)
        self.status_message.emit("File I/O policy saved and hot-reloaded")

    def _browse_output_dir(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "Output directory")
        if path:
            self.output_dir_edit.setText(path)

    def _failed(self, error: AdminError) -> None:
        self.error.emit(str(error))


__all__ = ["ParametersTab"]
