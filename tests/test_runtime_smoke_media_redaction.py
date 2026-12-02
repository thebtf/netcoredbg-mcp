"""Digest-only redaction and single-decode rules for media correlation.

The composite identity path must not decode its components a second time, and no
raw identity may survive in a mapping key, a list value or a caller-written
correlation label.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from netcoredbg_mcp.session.runtime_smoke_correlation import (
    attach_sample_correlation,
    parse_receipt_correlation,
    raw_correlation_from_values,
    redacted_correlation_label,
    split_composite_identity,
)

_CORRELATION_SCHEMA = "netcoredbg.runtime_smoke.correlation.v1"
_REDACTED = "<redacted correlation identity>"


def _provenance() -> dict[str, Any]:
    return {
        "session_id": "debug-session-01",
        "debuggee": {"pid": 404, "sequence": 21, "generation": "generation-01"},
        "run": {
            "id": "run-01",
            "case_id": "media-playback",
            "transition_id": "play",
            "transition_index": 0,
            "action": {"id": "play-action", "kind": "ui.invoke"},
        },
        "thread_id": None,
        "frame_id": None,
    }


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _dap_scalar(text: str) -> str:
    """Return the DAP scalar form of a debuggee string."""
    return json.dumps(text)


def test_composite_split_decodes_its_components_exactly_once() -> None:
    # The product identity itself contains literal quotes; the composite renders
    # them, and DAP quotes the whole scalar one more time.
    composite = _dap_scalar('"engine-01"|"media-01"')

    split = split_composite_identity(composite, separator="|")
    receipt, _ = parse_receipt_correlation(
        json.dumps(
            {
                "schema": _CORRELATION_SCHEMA,
                "sequence": 1,
                "media_engine_id": '"engine-01"',
                "media_instance_id": '"media-01"',
            }
        )
    )

    assert split is not None and receipt is not None
    assert split["media_engine_id"] == '"engine-01"'
    assert split["media_instance_id"] == '"media-01"'
    # The same product identity must hash identically from both read paths.
    assert _sha256(split["media_engine_id"]) == _sha256(receipt["media_engine_id"])
    assert _sha256(split["media_instance_id"]) == _sha256(receipt["media_instance_id"])


def test_separate_evaluate_values_are_still_decoded_once() -> None:
    # Two independent evaluates each return a DAP-quoted scalar; that path keeps
    # decoding, unlike the already-decoded composite components.
    raw = raw_correlation_from_values(
        _dap_scalar("engine-01"),
        _dap_scalar("media-01"),
    )

    assert raw == {
        "schema": _CORRELATION_SCHEMA,
        "media_engine_id": "engine-01",
        "media_instance_id": "media-01",
    }


def test_observed_identity_does_not_rename_probe_protocol_fields() -> None:
    raw = {
        "schema": _CORRELATION_SCHEMA,
        "media_engine_id": "status",
        "media_instance_id": "name",
    }
    output = attach_sample_correlation(
        {"name": "name", "status": "PASS", "value": {"name": "status"}},
        raw,
        provenance=_provenance(),
    )
    assert output["status"] == "PASS"
    assert output["name"] == _REDACTED
    assert output["value"] == {_REDACTED: _REDACTED}


def test_observed_identity_does_not_replace_a_probe_status_discriminator() -> None:
    output = attach_sample_correlation(
        {"status": "PASS", "value": "PASS"},
        {"schema": _CORRELATION_SCHEMA, "media_engine_id": "engine", "media_instance_id": "PASS"},
        provenance=_provenance(),
    )
    assert output["status"] == "PASS"
    assert output["value"] == _REDACTED


def test_observed_identity_is_redacted_from_mapping_keys() -> None:
    raw = {
        "schema": _CORRELATION_SCHEMA,
        "media_engine_id": "engine-secret",
        "media_instance_id": "media-secret",
    }
    observation = {
        "instances": {"media-secret": {"state": "playing"}},
        "media-secret": {"state": "playing"},
    }

    output = attach_sample_correlation(observation, raw, provenance=_provenance())

    assert "media-secret" not in json.dumps(output)
    assert "engine-secret" not in json.dumps(output)
    assert output["correlation"]["status"] == "OBSERVED"
    assert output["instances"] == {_REDACTED: {"state": "playing"}}


def test_redacted_keys_do_not_silently_overwrite_each_other() -> None:
    raw = {
        "schema": _CORRELATION_SCHEMA,
        "media_engine_id": "engine-secret",
        "media_instance_id": "media-secret",
    }
    observation = {
        "media-secret": {"state": "playing"},
        "engine-secret": {"state": "paused"},
    }

    output = attach_sample_correlation(observation, raw, provenance=_provenance())

    assert "media-secret" not in json.dumps(output)
    assert "engine-secret" not in json.dumps(output)
    # Both entries survive the redaction instead of one silently replacing the other.
    kept = {key: value for key, value in output.items() if key != "correlation"}
    assert len(kept) == 2
    states = sorted(next(iter(value.values())) for value in kept.values())
    assert states == ["paused", "playing"]


def test_caller_written_correlation_label_is_redacted() -> None:
    raw = {
        "schema": _CORRELATION_SCHEMA,
        "media_engine_id": "engine-secret",
        "media_instance_id": "media-secret",
    }

    label = redacted_correlation_label("media-secret", raw)

    assert label == _REDACTED
    assert redacted_correlation_label("engine-state", raw) == "engine-state"
