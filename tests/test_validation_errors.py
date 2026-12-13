"""Acceptance: malformed input is rejected with field-level errors."""

import pytest
from pydantic import ValidationError

from subagent_mcp.schema import Attachment, ProfileConfig

MINIMAL = {
    "id": "p1",
    "name": "P1",
    "provider": "openai",
    "connection": {"base_url": "https://api.openai.com/v1", "model": "gpt-5"},
}


def _error_locs(exc_info) -> set:
    return {tuple(e["loc"]) for e in exc_info.value.errors()}


def test_missing_required_field_is_rejected():
    data = dict(MINIMAL)
    del data["id"]
    with pytest.raises(ValidationError) as exc:
        ProfileConfig.model_validate(data)
    assert ("id",) in _error_locs(exc)


def test_unknown_provider_value_is_rejected():
    data = {**MINIMAL, "provider": "grok"}
    with pytest.raises(ValidationError) as exc:
        ProfileConfig.model_validate(data)
    assert ("provider",) in _error_locs(exc)


def test_out_of_range_temperature_is_rejected():
    data = {**MINIMAL, "defaults": {"temperature": 5.0}}
    with pytest.raises(ValidationError) as exc:
        ProfileConfig.model_validate(data)
    assert ("defaults", "temperature") in _error_locs(exc)


def test_unknown_reasoning_effort_is_rejected():
    data = {**MINIMAL, "defaults": {"reasoning_effort": "ultra"}}
    with pytest.raises(ValidationError) as exc:
        ProfileConfig.model_validate(data)
    assert ("defaults", "reasoning_effort") in _error_locs(exc)


def test_zero_max_concurrency_is_rejected():
    data = {**MINIMAL, "connection": {**MINIMAL["connection"], "max_concurrency": 0}}
    with pytest.raises(ValidationError) as exc:
        ProfileConfig.model_validate(data)
    assert ("connection", "max_concurrency") in _error_locs(exc)


def test_unknown_key_is_rejected():
    data = {**MINIMAL, "typo_field": 1}
    with pytest.raises(ValidationError) as exc:
        ProfileConfig.model_validate(data)
    errors = exc.value.errors()
    assert any(e["loc"] == ("typo_field",) and e["type"] == "extra_forbidden" for e in errors)


def test_empty_profile_id_is_rejected():
    data = {**MINIMAL, "id": ""}
    with pytest.raises(ValidationError) as exc:
        ProfileConfig.model_validate(data)
    assert ("id",) in _error_locs(exc)


def test_attachment_source_type_validated():
    with pytest.raises(ValidationError) as exc:
        Attachment.model_validate({"source_type": "ftp", "data": "x"})
    assert ("source_type",) in _error_locs(exc)
    att = Attachment.model_validate({"source_type": "path", "data": "/tmp/x.png"})
    assert att.source_type == "path"
    assert att.mime_type is None and att.filename is None


def test_empty_attachment_data_is_rejected():
    with pytest.raises(ValidationError) as exc:
        Attachment.model_validate({"source_type": "base64", "data": ""})
    assert ("data",) in _error_locs(exc)


def test_multiple_errors_all_carry_locations():
    data = {
        "id": "",
        "name": "P",
        "provider": "nope",
        "connection": {"base_url": "", "model": "m", "timeout_sec": -1},
        "defaults": {"top_p": 2.0, "max_tokens": -5},
    }
    with pytest.raises(ValidationError) as exc:
        ProfileConfig.model_validate(data)
    errors = exc.value.errors()
    assert len(errors) >= 5
    assert all(e["loc"] for e in errors)
    assert all(e["msg"] for e in errors)
