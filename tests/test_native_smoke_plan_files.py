from pathlib import Path

import pytest

from tests import native_smoke_plan_files as smoke


def test_exact_plan_source_is_required_for_admitted_file(tmp_path: Path):
    source = smoke.plan_source(tmp_path / "plan.yaml", "yaml")
    reply = {"status": "PASS", "can_run": True, "case_count": 1, "validation_errors": []}
    assert smoke.validation_error({**reply, "plan_source": source}, source) is None
    assert smoke.validation_error(reply, source)
    assert smoke.validation_error({**reply, "plan_source": {**source, "format": "json"}}, source)
    assert smoke.validation_error({**reply, "plan_source": source, "run_id": "early"}, source)
    assert smoke.validation_error({**reply, "plan_source": source}, None)


def test_outside_refusal_cannot_be_replaced_by_unrelated_failure(tmp_path: Path):
    source = smoke.plan_source(tmp_path / "outside.json", "json")
    reason = "plan_path validation failed"
    reply = {"status": "INVALID_SETUP", "can_run": False, "plan_source": source}
    denied = {**reply, "validation_errors": [f"{reason}: outside project root"]}
    assert smoke.validation_error(denied, source, reason) is None
    assert smoke.validation_error({**denied, "active_run_id": "unexpected"}, source, reason)
    assert smoke.validation_error({**reply, "validation_errors": ["JSON parse failed"]}, source, reason)
    assert smoke.validation_error({**denied, "plan_source": None}, source, reason)


@pytest.mark.parametrize("field, wrong", [("status", "FAIL"), ("value", "copied-from-plan"),
                                           ("jsonpath", "$.other"), ("resolved_path", "other.json")])
def test_durable_result_requires_the_actual_file_observation(tmp_path: Path, field, wrong):
    marker = tmp_path / "sentinel.json"
    value = "observed-only-on-disk"
    probe = {"kind": "file.json", "status": "PASS", "value": value,
             "resolved_path": str(marker), "jsonpath": "$.run_id"}
    reply = {"status": "PASS", "final": True, "run_id": "saved-id", "cleanup": {"status": "PASS"},
             "cases": [{"transitions": [{"probes": {"before": [], "after": [probe]}}]}]}
    assert smoke.result_error(reply, "saved-id", marker, value) is None
    assert smoke.result_error({**reply, "final": False}, "saved-id", marker, value)
    assert smoke.result_error(reply, "other-id", marker, value)
    assert smoke.result_error({**reply, "cleanup": {"status": "FAIL"}}, "saved-id", marker, value)
    probe[field] = wrong
    assert smoke.result_error(reply, "saved-id", marker, value)


def test_negative_row_with_only_one_refusal_is_a_compatibility_gap():
    native = {"error": None}
    reference = {"error": "expected INVALID_SETUP; got a durable run"}
    assert smoke.compare_row(native, reference) == "COMPATIBILITY_GAP"
    assert smoke.compare_row(native, native) == "MATCH"
    assert smoke.compare_row(reference, reference) == "UNPROVEN"
    assert smoke.compare_row(native, None) == "UNPROVEN"
