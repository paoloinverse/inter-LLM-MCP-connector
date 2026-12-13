"""Tab 2 - profiles & provider setup (SP-07, spec section 8 Tab 2)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from ..capabilities import DEFAULT_BASE_URLS, PROVIDER_LABELS, capability_summary
from ..client import AdminError
from ..workers import ApiService
from .common import HintLabel

PROVIDER_ORDER = ("openai", "openai_compat", "deepseek", "anthropic", "gemini")


def slugify(value: str) -> str:
    """Profile id from a display name (``My Profile!`` -> ``my-profile``)."""
    slug = re.sub(r"[^a-z0-9]+", "-", (value or "").strip().lower()).strip("-")
    return slug or "profile"


def unique_id(candidate: str, taken: set[str]) -> str:
    """``work-copy``, ``work-copy-2``, ... - first free variant of *candidate*."""
    if candidate not in taken:
        return candidate
    index = 2
    while f"{candidate}-{index}" in taken:
        index += 1
    return f"{candidate}-{index}"


class ProfilesTab(QWidget):
    """Sidebar of saved profiles + the provider/key/model form."""

    profiles_changed = Signal(object, object)  # (list[dict], active id)
    selection_changed = Signal(object)  # profile id (str) or None
    status_message = Signal(str)
    error = Signal(str)

    def __init__(self, api: ApiService, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.api = api
        self._payloads: dict[str, dict[str, Any]] = {}
        self._active: str | None = None
        self._current: str | None = None
        self._creating = False
        self._dirty = False
        self._loading = False
        self._build_ui()

    # -- construction ---------------------------------------------------------------

    def _build_ui(self) -> None:
        outer = QHBoxLayout(self)
        splitter = QSplitter(Qt.Orientation.Horizontal)
        outer.addWidget(splitter)

        sidebar = QWidget()
        side_layout = QVBoxLayout(sidebar)
        side_layout.setContentsMargins(0, 0, 0, 0)
        self.list_widget = QListWidget()
        self.list_widget.currentItemChanged.connect(self._selection_changed)
        side_layout.addWidget(self.list_widget, 1)

        side_buttons = QHBoxLayout()
        self.add_button = QPushButton("Add")
        self.duplicate_button = QPushButton("Duplicate")
        self.delete_button = QPushButton("Delete")
        for button in (self.add_button, self.duplicate_button, self.delete_button):
            side_buttons.addWidget(button)
        self.add_button.clicked.connect(self.add_profile)
        self.duplicate_button.clicked.connect(self.duplicate_profile)
        self.delete_button.clicked.connect(self.delete_profile)
        side_layout.addLayout(side_buttons)

        transfer_buttons = QHBoxLayout()
        self.import_button = QPushButton("Import…")
        self.export_button = QPushButton("Export…")
        self.import_button.clicked.connect(self.import_dialog)
        self.export_button.clicked.connect(self.export_dialog)
        transfer_buttons.addWidget(self.import_button)
        transfer_buttons.addWidget(self.export_button)
        side_layout.addLayout(transfer_buttons)
        splitter.addWidget(sidebar)

        form_scroll = QScrollArea()
        form_scroll.setWidgetResizable(True)
        form_host = QWidget()
        form_scroll.setWidget(form_host)
        form_layout = QVBoxLayout(form_host)

        identity = QGroupBox("Profile")
        identity_form = QFormLayout(identity)
        self.id_edit = QLineEdit()
        self.id_edit.setPlaceholderText("profile-id (derived from the name when blank)")
        identity_form.addRow("Id", self.id_edit)
        self.name_edit = QLineEdit()
        identity_form.addRow("Name", self.name_edit)
        self.provider_combo = QComboBox()
        for provider in PROVIDER_ORDER:
            self.provider_combo.addItem(PROVIDER_LABELS[provider], provider)
        identity_form.addRow("Provider", self.provider_combo)
        self.base_url_edit = QLineEdit()
        identity_form.addRow("Base URL", self.base_url_edit)
        self.model_combo = QComboBox()
        self.model_combo.setEditable(True)
        self.model_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        completer = self.model_combo.completer()
        if completer is not None:
            completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
            completer.setFilterMode(Qt.MatchFlag.MatchContains)
        identity_form.addRow("Model", self.model_combo)
        self.capability_label = HintLabel("")
        identity_form.addRow("", self.capability_label)

        connection_row = QHBoxLayout()
        self.timeout_spin = QDoubleSpinBox()
        self.timeout_spin.setRange(1.0, 3600.0)
        self.timeout_spin.setValue(300.0)
        self.timeout_spin.setSuffix(" s")
        self.concurrency_spin = QSpinBox()
        self.concurrency_spin.setRange(1, 64)
        self.concurrency_spin.setValue(5)
        connection_row.addWidget(QLabel("Timeout"))
        connection_row.addWidget(self.timeout_spin)
        connection_row.addSpacing(12)
        connection_row.addWidget(QLabel("Max concurrency"))
        connection_row.addWidget(self.concurrency_spin)
        connection_row.addStretch(1)
        identity_form.addRow("Connection", connection_row)

        key_row = QHBoxLayout()
        self.api_key_edit = QLineEdit()
        self.api_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.api_key_edit.setPlaceholderText("stored in the OS keyring, never in JSON")
        self.save_key_button = QPushButton("Save key")
        self.clear_key_button = QPushButton("Clear key")
        self.save_key_button.clicked.connect(self.save_api_key)
        self.clear_key_button.clicked.connect(self.clear_api_key)
        key_row.addWidget(self.api_key_edit, 1)
        key_row.addWidget(self.save_key_button)
        key_row.addWidget(self.clear_key_button)
        identity_form.addRow("API key", key_row)
        self.key_state_label = HintLabel("")
        identity_form.addRow("", self.key_state_label)

        action_row = QHBoxLayout()
        self.save_button = QPushButton("Save profile")
        self.activate_button = QPushButton("Set active")
        self.fetch_models_button = QPushButton("Test & Fetch Models")
        self.fetch_models_button.setToolTip(
            "Calls the provider's model listing through the daemon (needs a stored key)."
        )
        self.save_button.clicked.connect(self.save_profile)
        self.activate_button.clicked.connect(self.activate_profile)
        self.fetch_models_button.clicked.connect(self.fetch_models)
        action_row.addWidget(self.save_button)
        action_row.addWidget(self.activate_button)
        action_row.addWidget(self.fetch_models_button)
        action_row.addStretch(1)
        identity_form.addRow("", action_row)
        form_layout.addWidget(identity)
        form_layout.addStretch(1)
        splitter.addWidget(form_scroll)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 2)
        splitter.setSizes([280, 620])

        self.provider_combo.currentIndexChanged.connect(self._provider_changed)
        self.name_edit.textEdited.connect(self._name_edited)
        self.name_edit.editingFinished.connect(self._maybe_fill_id)
        for widget in (self.id_edit, self.name_edit, self.base_url_edit):
            widget.textEdited.connect(self._mark_dirty)
        self.model_combo.editTextChanged.connect(self._mark_dirty)
        self.timeout_spin.valueChanged.connect(self._mark_dirty)
        self.concurrency_spin.valueChanged.connect(self._mark_dirty)

    # -- loading ---------------------------------------------------------------------

    @property
    def current_profile_id(self) -> str | None:
        return self._current

    def profile(self, profile_id: str | None) -> dict[str, Any] | None:
        """Cached payload for *profile_id* (``None`` for drafts/unknown ids)."""
        if not profile_id:
            return None
        return self._payloads.get(str(profile_id))

    def refresh(self) -> None:
        self.api.call(
            lambda client: client.list_profiles(),
            on_ok=self._profiles_loaded,
            on_err=self._failed,
        )

    def _profiles_loaded(self, payload: dict[str, Any]) -> None:
        profiles = list(payload.get("profiles") or [])
        self._payloads = {profile["id"]: profile for profile in profiles}
        self._active = payload.get("active")
        previous = self._current
        self.list_widget.blockSignals(True)
        self.list_widget.clear()
        for profile in profiles:
            item = QListWidgetItem(self._item_text(profile))
            item.setData(Qt.ItemDataRole.UserRole, profile["id"])
            item.setToolTip(profile["id"])
            self.list_widget.addItem(item)
        self.list_widget.blockSignals(False)
        self.profiles_changed.emit(profiles, self._active)

        wanted = previous if previous in self._payloads else (self._active or None)
        if wanted is None and profiles:
            wanted = profiles[0]["id"]
        if previous is None or previous not in self._payloads:
            self._select_in_list(wanted)
        elif not self._dirty:
            self._load_form(self._payloads[previous])
        self._update_buttons()

    def _item_text(self, profile: dict[str, Any]) -> str:
        name = profile.get("name") or profile["id"]
        model = (profile.get("connection") or {}).get("model") or "?"
        star = "★ " if profile["id"] == self._active else ""
        return f"{star}{name}\n{profile.get('provider')} · {model}"

    def _select_in_list(self, profile_id: str | None) -> None:
        for row in range(self.list_widget.count()):
            item = self.list_widget.item(row)
            if item.data(Qt.ItemDataRole.UserRole) == profile_id:
                self.list_widget.setCurrentItem(item)
                return
        if self.list_widget.count():
            self.list_widget.setCurrentRow(0)

    def _selection_changed(
        self, current: QListWidgetItem | None, previous: QListWidgetItem | None
    ) -> None:
        del previous
        profile_id = current.data(Qt.ItemDataRole.UserRole) if current is not None else None
        if profile_id is None:
            return
        self._current = str(profile_id)
        self._creating = False
        self._dirty = False
        self._load_form(self._payloads.get(self._current) or {})
        self._update_buttons()
        self.selection_changed.emit(self._current)

    def _load_form(self, profile: dict[str, Any]) -> None:
        self._loading = True
        try:
            connection = profile.get("connection") or {}
            provider = str(profile.get("provider") or "openai")
            self.id_edit.setText(str(profile.get("id") or ""))
            self.id_edit.setEnabled(False)
            self.name_edit.setText(str(profile.get("name") or ""))
            index = self.provider_combo.findData(provider)
            self.provider_combo.setCurrentIndex(max(0, index))
            self.base_url_edit.setText(
                str(connection.get("base_url") or DEFAULT_BASE_URLS.get(provider, ""))
            )
            self.model_combo.clear()
            model = str(connection.get("model") or "")
            if model:
                self.model_combo.addItem(model)
            self.model_combo.setCurrentText(model)
            self.timeout_spin.setValue(float(connection.get("timeout_sec") or 300.0))
            self.concurrency_spin.setValue(int(connection.get("max_concurrency") or 5))
            self._set_key_state(bool(profile.get("has_api_key")))
            self._update_capabilities()
        finally:
            self._loading = False
            self._dirty = False

    def _update_capabilities(self) -> None:
        provider = self.provider_combo.currentData() or "openai"
        self.capability_label.setText(capability_summary(provider))

    def _set_key_state(self, has_key: bool) -> None:
        self.key_state_label.setText(
            "API key stored in the OS keyring" if has_key else "No API key stored for this profile"
        )

    def _update_buttons(self) -> None:
        saved = bool(self._current) and not self._creating
        for button in (
            self.save_key_button,
            self.clear_key_button,
            self.fetch_models_button,
            self.activate_button,
            self.delete_button,
        ):
            button.setEnabled(saved)
        self.duplicate_button.setEnabled(bool(self._current))
        self.export_button.setEnabled(bool(self._payloads))
        self.id_edit.setEnabled(self._creating)

    # -- form edits --------------------------------------------------------------------

    def _provider_changed(self, *_: Any) -> None:
        provider = self.provider_combo.currentData() or "openai"
        current = self.base_url_edit.text().strip()
        known = set(DEFAULT_BASE_URLS.values())
        if not current or current in known:
            self.base_url_edit.setText(DEFAULT_BASE_URLS.get(provider, ""))
        self._update_capabilities()
        self._mark_dirty()

    def _name_edited(self, *_: Any) -> None:
        self._mark_dirty()

    def _maybe_fill_id(self) -> None:
        if self._creating and not self.id_edit.text().strip():
            self.id_edit.setText(unique_id(slugify(self.name_edit.text()), set(self._payloads)))

    def _mark_dirty(self, *_: Any) -> None:
        if not self._loading:
            self._dirty = True

    # -- actions -----------------------------------------------------------------------

    def add_profile(self) -> None:
        self._creating = True
        self._current = None
        self._dirty = False
        self.list_widget.clearSelection()
        self.list_widget.setCurrentRow(-1)
        self._load_form(
            {
                "id": "",
                "name": "",
                "provider": "openai",
                "connection": {
                    "base_url": DEFAULT_BASE_URLS["openai"],
                    "model": "",
                    "timeout_sec": 300.0,
                    "max_concurrency": 5,
                },
            }
        )
        self._creating = True
        self.id_edit.setEnabled(True)
        self._update_buttons()
        self.name_edit.setFocus()
        self.selection_changed.emit(None)

    def duplicate_profile(self) -> None:
        profile = self._payloads.get(self._current or "")
        if not profile:
            return
        taken = set(self._payloads)
        new_id = unique_id(f"{profile['id']}-copy", taken)
        clone = json.loads(json.dumps(profile))
        clone.update({"id": new_id, "name": f"{profile.get('name') or profile['id']} (copy)"})
        clone["has_api_key"] = False
        self._creating = True
        self._current = None
        self._dirty = False
        self.list_widget.clearSelection()
        self.list_widget.setCurrentRow(-1)
        self._load_form(clone)
        self._creating = True
        self.id_edit.setEnabled(True)
        self.id_edit.setText(new_id)
        self._update_buttons()
        self.status_message.emit(f"Draft copy {new_id!r}: review and Save to create it")
        self.selection_changed.emit(None)

    def _form_payload(self) -> dict[str, Any]:
        profile_id = self.id_edit.text().strip() or unique_id(
            slugify(self.name_edit.text()), set(self._payloads)
        )
        existing = self._payloads.get(self._current or "", {})
        return {
            "id": profile_id,
            "name": self.name_edit.text().strip() or profile_id,
            "provider": self.provider_combo.currentData() or "openai",
            "connection": {
                "base_url": self.base_url_edit.text().strip(),
                "model": self.model_combo.currentText().strip(),
                "timeout_sec": float(self.timeout_spin.value()),
                "max_concurrency": int(self.concurrency_spin.value()),
            },
            "response_policy": existing.get("response_policy")
            or {"include_thinking_default": False, "allow_client_override": True},
            "defaults": existing.get("defaults") or {},
        }

    def save_profile(self) -> None:
        payload = self._form_payload()
        if self._creating:
            call = lambda client: client.create_profile(payload)  # noqa: E731
            on_ok = self._saved_new
        else:
            profile_id = str(payload["id"])
            call = lambda client: client.update_profile(profile_id, payload)  # noqa: E731
            on_ok = self._saved
        self.api.call(call, on_ok=on_ok, on_err=self._failed)

    def _saved_new(self, profile: dict[str, Any]) -> None:
        self._creating = False
        self._current = str(profile["id"])
        self._dirty = False
        self.status_message.emit(f"Profile {profile['id']!r} created")
        if self._active is None:
            # First profile: make it active so queries work without a second
            # click (the acceptance workflow is "add profile -> run a query").
            profile_id = str(profile["id"])
            self.api.call(
                lambda client: client.activate_profile(profile_id),
                on_ok=lambda _: self._auto_activated(profile_id),
                on_err=self._failed,
            )
        self.refresh()

    def _auto_activated(self, profile_id: str) -> None:
        self.status_message.emit(f"{profile_id!r} created and set active (first profile)")
        self.refresh()

    def _saved(self, profile: dict[str, Any]) -> None:
        self._dirty = False
        self._payloads[str(profile["id"])] = profile
        self.status_message.emit(f"Profile {profile['id']!r} saved")
        self.refresh()

    def activate_profile(self) -> None:
        profile_id = self._current
        if not profile_id:
            return
        self.api.call(
            lambda client: client.activate_profile(profile_id),
            on_ok=lambda _: self._activated(profile_id),
            on_err=self._failed,
        )

    def _activated(self, profile_id: str) -> None:
        self.status_message.emit(f"{profile_id!r} is now the active profile")
        self.refresh()

    def delete_profile(self) -> None:
        profile_id = self._current
        if not profile_id:
            return
        answer = QMessageBox.question(
            self,
            "Delete profile",
            f"Delete profile {profile_id!r} and its stored API key?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.api.call(
            lambda client: client.delete_profile(profile_id),
            on_ok=lambda _: self._deleted(profile_id),
            on_err=self._failed,
        )

    def _deleted(self, profile_id: str) -> None:
        self._payloads.pop(profile_id, None)
        self._current = None
        self.status_message.emit(f"Profile {profile_id!r} deleted")
        self.refresh()

    def save_api_key(self) -> None:
        profile_id = self._current
        key = self.api_key_edit.text().strip()
        if not profile_id or not key:
            return
        self.api.call(
            lambda client: client.set_api_key(profile_id, key),
            on_ok=lambda payload: self._key_saved(profile_id, payload),
            on_err=self._failed,
        )

    def _key_saved(self, profile_id: str, payload: dict[str, Any]) -> None:
        self.api_key_edit.clear()
        self._set_key_state(bool(payload.get("has_api_key")))
        self.status_message.emit(f"API key stored for {profile_id!r}")

    def clear_api_key(self) -> None:
        profile_id = self._current
        if not profile_id:
            return
        self.api.call(
            lambda client: client.delete_api_key(profile_id),
            on_ok=lambda payload: self._key_cleared(profile_id, payload),
            on_err=self._failed,
        )

    def _key_cleared(self, profile_id: str, payload: dict[str, Any]) -> None:
        self._set_key_state(False)
        removed = "removed" if payload.get("removed") else "was not present"
        self.status_message.emit(f"API key for {profile_id!r} {removed}")

    def fetch_models(self) -> None:
        profile_id = self._current
        if not profile_id:
            return
        self.fetch_models_button.setEnabled(False)
        self.fetch_models_button.setText("Fetching…")
        self.api.call(
            lambda client: client.list_models(profile_id),
            on_ok=self._models_loaded,
            on_err=self._models_failed,
        )

    def _models_loaded(self, payload: dict[str, Any]) -> None:
        self._reset_fetch_button()
        models = payload.get("models") or []
        current = self.model_combo.currentText()
        self.model_combo.clear()
        for model in models:
            model_id = model.get("id") if isinstance(model, dict) else str(model)
            if model_id:
                self.model_combo.addItem(str(model_id))
        self.model_combo.setCurrentText(current)
        self.status_message.emit(
            f"{len(models)} model(s) available from {payload.get('provider') or 'the provider'}"
        )

    def _models_failed(self, error: AdminError) -> None:
        self._reset_fetch_button()
        self.error.emit(f"Model listing failed: {error}")

    def _reset_fetch_button(self) -> None:
        self.fetch_models_button.setEnabled(bool(self._current))
        self.fetch_models_button.setText("Test & Fetch Models")

    # -- import / export ---------------------------------------------------------------

    def import_dialog(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Import profiles", "", "JSON (*.json)")
        if path:
            self.import_from_path(path)

    def import_from_path(self, path: str | Path) -> None:
        try:
            bundle = json.loads(Path(path).read_text("utf-8"))
        except (OSError, ValueError) as exc:
            self.error.emit(f"Could not read {path}: {exc}")
            return
        self.api.call(
            lambda client: client.import_profiles(bundle),
            on_ok=self._imported,
            on_err=self._failed,
        )

    def _imported(self, report: dict[str, Any]) -> None:
        renamed = report.get("renamed") or []
        invalid = report.get("invalid") or []
        parts = [
            f"imported {len(report.get('imported') or [])}",
            f"overwritten {len(report.get('overwritten') or [])}",
            f"skipped {len(report.get('skipped') or [])}",
        ]
        if renamed:
            parts.append(f"renamed {len(renamed)}")
        if invalid:
            parts.append(f"invalid {len(invalid)}")
        self.status_message.emit("Import: " + ", ".join(parts))
        self.refresh()

    def export_dialog(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, "Export profiles", "subagent-mcp-profiles.json", "JSON (*.json)"
        )
        if path:
            self.export_to_path(path)

    def export_to_path(self, path: str | Path) -> None:
        ids = [self._current] if self._current else None
        self.api.call(
            lambda client: client.export_bundle(profile_ids=ids),
            on_ok=lambda data: self._exported(path, data),
            on_err=self._failed,
        )

    def _exported(self, path: str | Path, data: bytes) -> None:
        try:
            Path(path).write_bytes(data)
        except OSError as exc:
            self.error.emit(f"Could not write {path}: {exc}")
            return
        self.status_message.emit(f"Profiles exported to {path} (API keys stripped)")

    # -- events --------------------------------------------------------------------------

    def apply_profile_event(self, data: dict[str, Any]) -> None:
        """React to a ``profile_changed`` SSE frame (external edits included)."""
        action = data.get("action")
        if action == "activated":
            self._active = data.get("active_profile_id")
        self.refresh()

    def _failed(self, error: AdminError) -> None:
        self.error.emit(str(error))


__all__ = ["PROVIDER_ORDER", "ProfilesTab", "slugify", "unique_id"]
