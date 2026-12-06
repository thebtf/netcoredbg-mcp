import pytest

from .native_output_parity import (
    BEFORE,
    require_bound_status,
    require_full_clear,
    require_limited_search,
    require_mixed_oracle,
    require_owned_cleanup,
    require_retired_checkpoint,
)
from .native_smoke_app_diagnostics import CONDITION, require_acquired


def test_full_clear_rejects_lost_repeated_rows_even_when_it_empties_the_buffer():
    require_full_clear(
        "before\nwarning\nrepeat\nrepeat", "", ["before", "repeat", "repeat"], ["warning"]
    )
    with pytest.raises(ValueError, match="complete buffer"):
        require_full_clear(
            "before\nwarning\nrepeat", "", ["before", "repeat", "repeat"], ["warning"]
        )


def test_retired_checkpoint_is_not_an_assertion_against_an_empty_range():
    valid_empty = {"data": {"status": "PASS", "searched_range": {"line_count": 0}}}
    require_retired_checkpoint(valid_empty, "reference")
    with pytest.raises(ValueError, match="not explicitly retired"):
        require_retired_checkpoint(valid_empty, "candidate")


def test_limited_search_rejects_matches_shifted_across_the_retained_boundary():
    expected = [BEFORE, *(f"NCD042 sample-{i:02} Σ" for i in range(1, 53))]
    valid = [
        {"line_number": i + 2, "match": row, "context": [row]}
        for i, row in enumerate(expected[1:51])
    ]
    require_limited_search({"match_count": 52, "matches": valid}, expected)
    valid[0]["line_number"] = 1
    with pytest.raises(ValueError, match="line coordinates"):
        require_limited_search({"match_count": 52, "matches": valid}, expected)


def test_checkpoint_failure_needs_the_actual_forbidden_marker():
    with pytest.raises(ValueError, match="not the actual marker"):
        require_bound_status(
            {
                "data": {
                    "status": "FAIL",
                    "forbidden_matches": [
                        {"pattern": BEFORE, "text": "irrelevant from earlier output"},
                    ],
                }
            },
            "FAIL",
            BEFORE,
        )


def test_mixed_oracle_disagreement_rejects_relabelled_file_value_as_output():
    files = {"file": "different", "output": "live-output"}
    sources = [
        {"id": "file", "kind": "file.json", "status": "PASS", "value": files["file"]},
        {"id": "output", "kind": "output.field", "status": "PASS", "value": files["output"]},
    ]
    manifest = [{"id": row["id"], "kind": row["kind"], "classification": "DISAGREEING_SOURCES"} for row in sources]
    probe = {
        "status": "BLOCKED", "classification": "DISAGREEING_SOURCES", "reason": "DISAGREEING_SOURCES",
        "evidence_ref": "diagnostic:oracle_pack:mixed-output",
        "requested": {"source_values": files},
        "value": {"sources": sources, "manifest": {"sources": manifest}, "source_values": files},
    }
    result = {"status": "BLOCKED", "cleanup": {"status": "PASS"}, "cases": [
        {"id": "mixed-output", "transitions": [{"probes": {"after": [probe]}}]}
    ]}
    require_mixed_oracle(result, files["file"], files["output"], "output.field")
    sources[1]["value"] = files["file"]
    with pytest.raises(ValueError, match="written file and owned output"):
        require_mixed_oracle(result, files["file"], files["output"], "output.field")


def test_app_diagnostics_needs_the_pid_observed_outside_the_file():
    file = {"app": {"process_id": 44}, "observations": [{"value": {"ready": True, "marker": "reported"}}]}
    value = {
        "wait_json": {"observed": True, "polls": 2, "condition": {
            "jsonpath": CONDITION, "expected": True, "matched": True, "value": True,
        }},
        "observations": file["observations"],
        "freshness": {"status": "PASS", "process": {"process_id": 44, "expected_process_id": 44}},
        "manifest": {"sources": [{"classification": "APP_DIAGNOSTICS_OBSERVED", "artifact_path": "app.json"}]},
    }
    result = {"status": "PASS", "cleanup": {"status": "PASS"}, "cases": [
        {"transitions": [{"probes": {"after": [{"status": "PASS", "value": value}]}}]},
    ]}
    require_acquired(result, file, 44, "app.json", delayed=True)
    value["freshness"]["process"]["process_id"] = 45
    with pytest.raises(ValueError, match="live owned PID"):
        require_acquired(result, file, 44, "app.json", delayed=True)


@pytest.mark.parametrize("defect", ["order", "stop", "count", "run"])
def test_owned_cleanup_rejects_false_durable_receipts(defect):
    stop = {"status": "PASS", "mode": "graceful", "result": {"success": True}}
    cleanup = {
        "status": "PASS",
        "attempted": ["debug.stop:graceful", "process.registry.assert_empty"],
        "failures": [],
        "debug_stop": {"status": "PASS", "mode": "graceful", "result": stop},
        "process_registry_after": 0,
    }
    result = {
        "run_id": "owned", "status": "IMPASSE", "lifecycle_status": "STOPPED",
        "stopped": True, "final": True, "cleanup": cleanup,
    }
    require_owned_cleanup(result, "owned")
    if defect == "order":
        cleanup["attempted"].reverse()
    elif defect == "stop":
        stop["result"]["success"] = False
    elif defect == "count":
        cleanup["process_registry_after"] = False
    else:
        result["run_id"] = "other"
    with pytest.raises(ValueError, match="cleanup"):
        require_owned_cleanup(result, "owned")
