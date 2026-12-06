import pytest

from .native_output_parity import (
    BEFORE,
    require_bound_status,
    require_full_clear,
    require_limited_search,
    require_mixed_oracle,
    require_owned_cleanup,
    require_retired_checkpoint,
    require_v1_launch,
    require_v1_launch_lifetimes,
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


@pytest.mark.parametrize(("phase", "run_id"), [("launch", None), ("step", "durable-launch")])
@pytest.mark.parametrize("defect", [None, "phase", "program", "checkpoint", "stop", "run"])
def test_v1_launch_requires_original_plan_and_confirmed_stop(tmp_path, phase, run_id, defect):
    program = tmp_path / "fixture.dll"
    launch = {"phase": phase, "name": "launch", "status": "PASS",
              "result": {"status": "PASS", "result": {"success": True, "program": str(program)}}}
    assertion = {"phase": "assertion", "name": "output_assert_since", "status": "PASS",
                 "result": {"checkpoint": "before", "status": "PASS", "forbidden_matches": [],
                            "missing_required": []}}
    stop = {"status": "PASS", "mode": "graceful", "result": {"success": True}}
    cleanup = {"status": "PASS", "attempted": ["stop_debug:graceful", "runtime_smoke_reset"],
               "failures": [], "reset_failures": [], "debug_stop": stop,
               "remaining_runtime_smoke_state": {"output_checkpoints": []}}
    result = {"status": "PASS", "action_count": 2, "completed_steps": [launch, assertion],
              "failed_assertions": [], "cleanup": cleanup}
    if run_id:
        result.update(run_id=run_id, final=True, lifecycle_status="PASS")
    if defect is None:
        require_v1_launch(result, program, phase=phase, run_id=run_id)
        return
    if defect == "phase":
        launch["phase"] = "action"
    elif defect == "program":
        launch["result"]["result"]["program"] = str(tmp_path / "impostor.dll")
    elif defect == "checkpoint":
        assertion["result"]["checkpoint"] = "default"
    elif defect == "stop":
        stop["result"]["success"] = False
    else:
        result["run_id"] = "other-run"
    with pytest.raises(ValueError, match="v1 launch"):
        require_v1_launch(result, program, phase=phase, run_id=run_id)


@pytest.mark.parametrize("defect", [None, "wrong-parent", "replacement", "old-adapter-live", "released", "neighbor-died"])
def test_v1_launch_rejects_unbound_lifetimes(defect):
    target = {"pid": 41, "birth": 100.0, "live": True}
    adapter = {"pid": 42, "birth": 99.0, "live": True}
    neighbor = {"pid": 43, "birth": 98.0, "parent": 10, "live": True}
    proof = {"driverPid": 10, "owned": {"target": (41, 100.0), "adapter": (42, 99.0)},
             "live": {"target": target, "adapter": adapter}, "livePeerDescendants": [41, 42],
             "afterCleanup": {"target": {"pid": 41, "birth": 101.0, "live": True},
                              "adapter": {"pid": 42, "birth": None, "live": False}},
             "afterCleanupPeerDescendants": [], "exitBarrierReleased": False,
             "neighbor": {"before": neighbor, "after": dict(neighbor), "exitBarrierReleased": False}}
    if defect is None:
        require_v1_launch_lifetimes(proof)
        return
    if defect == "wrong-parent":
        proof["livePeerDescendants"] = [42]
    elif defect == "replacement":
        target["birth"] = 101.0
    elif defect == "old-adapter-live":
        proof["afterCleanup"]["adapter"] = adapter
    elif defect == "released":
        proof["exitBarrierReleased"] = True
    else:
        proof["neighbor"]["after"]["live"] = False
    with pytest.raises(ValueError, match="v1 launch"):
        require_v1_launch_lifetimes(proof)
