from copy import deepcopy
from pathlib import PurePosixPath

import pytest

from tests import native_smoke_probe_profiles as probe
from tests import native_smoke_qualification_receipt as receipt
from tests.test_native_smoke_qualification_receipt import wire_pair


@pytest.mark.parametrize("defect", [None, "noop", "instant", "slow-claim", "wrong-wait"])
def test_darwin_late_file_result_requires_the_issued_wait_action(defect):
    wait_ms = probe.DARWIN_WAIT_MS
    action = {"status": "PASS", "route": "wait", "idle_ms": wait_ms, "duration_ms": wait_ms}
    elapsed = (wait_ms + 100) * probe.NS_PER_MS
    if defect == "noop":
        action["route"] = "noop"
    elif defect == "instant":
        elapsed = 2 * probe.NS_PER_MS
    elif defect == "slow-claim":
        action["duration_ms"] += 500
    elif defect == "wrong-wait":
        action["idle_ms"] += 1
    observed = {"kind": "file.json", "value": "after-admission-nonce"}
    case = {"id": "observe-file", "status": "PASS", "actions": [action], "transitions": [{
        "id": "observe", "status": "PASS", "actions": [action],
        "probes": {"before": [], "after": [observed]},
    }]}
    terminal = {"run_id": "issued", "status": "PASS", "final": True,
                "action_count": 1, "cases": [case]}
    if defect is None:
        assert probe.terminal_probe(terminal, "issued", "observe-file", "observe", "after",
                                    wait_ms=wait_ms, elapsed_ns=elapsed) == observed
    else:
        with pytest.raises(ValueError, match="awaited wait action"):
            probe.terminal_probe(terminal, "issued", "observe-file", "observe", "after",
                                 wait_ms=wait_ms, elapsed_ns=elapsed)


@pytest.mark.parametrize("defect", [
    None, "publication-before-active", "different-stop-id", "different-cleanup",
    "stopped-probe-observed", "non-wire-observation", "wrong-tool",
])
def test_darwin_stopped_file_witness_replays_original_order_and_cleanup(tmp_path, defect):
    folder = tmp_path / "probe-profiles"
    folder.mkdir()
    project = "/owned/project"
    plan, marker = probe.wrapper_plan(
        PurePosixPath(project), "plan-stop", wait_ms=probe.DARWIN_STOP_WAIT_MS
    )
    payload = '{"run_id": "5eec11af81854106afdef7311627219f"}'
    (folder / marker.name).write_text(payload, encoding="utf-8")
    active = {"run_id": "stopped-run", "status": "RUNNING", "final": False}
    cleanup = {"status": "PASS", "attempted": [], "failures": [], "failed_case_cleanups": [],
               "tracepoints_removed": 0, "isolated_profiles_torn_down": 0}
    stopped = {"run_id": "stopped-run", "status": "IMPASSE", "final": True,
               "lifecycle_status": "STOPPED", "stopped": True, "action_count": 0,
               "cases": [], "completed_steps": [], "cleanup": cleanup, "evidence_refs": []}
    retained = deepcopy(stopped)
    if defect == "different-stop-id":
        retained["run_id"] = "not-stopped"
    elif defect == "different-cleanup":
        retained["cleanup"]["tracepoints_removed"] = 1
    elif defect == "stopped-probe-observed":
        retained["evidence_refs"].append("file:wrapper-plan-stop-marker.json:$.run_id")
    start = {**active, "validation": {"status": "PASS", "can_run": True, "case_count": 1,
                                    "validation_errors": []}}
    calls = {"plan-stop": 4, "plan-stop-active": 5, "plan-stop-stop": 6, "plan-stop-result": 7}
    proof = {"timings": dict(zip(calls, ([20, 30], [40, 50], [60, 70], [110, 120]), strict=True)),
             "absences": {"plan-stop": [10, 80]}, "publications": {"plan-stop": [90, 100]}}
    if defect == "publication-before-active":
        proof["publications"]["plan-stop"] = [31, 32]
    if defect == "non-wire-observation":
        calls["plan-stop-stop"] = 99
    args = {"run_id": "stopped-run"}
    frames = [*wire_pair(4, receipt.capture.plans.RUN, {"plan": plan}, start),
              *wire_pair(5, receipt.capture.plans.RESULT, args, active),
              *wire_pair(6, probe.WAIT if defect == "wrong-tool" else probe.STOP, args, stopped),
              *wire_pair(7, receipt.capture.plans.RESULT, args, retained)]
    row = {"calls": calls, "runIds": {"probe-run": "other-run", "plan-stop": "stopped-run"},
           "darwinFileWitness": proof}
    if defect is None:
        receipt.replay_darwin_stopped_marker(tmp_path, project, row, receipt.Connection(frames))
    else:
        with pytest.raises(ValueError):
            receipt.replay_darwin_stopped_marker(tmp_path, project, row, receipt.Connection(frames))


@pytest.mark.parametrize("defect", [None, "early-marker", "late-marker", "immediate-completion"])
def test_darwin_before_and_after_clocks_require_a_late_publication(defect):
    ms = probe.NS_PER_MS
    label = "plan-run-agent"
    proof = {"timings": {label: [20 * ms, 30 * ms], f"{label}-active": [40 * ms, 50 * ms],
                        f"{label}-wait": [110 * ms, 1600 * ms],
                        f"{label}-result": [1610 * ms, 1620 * ms]},
             "absences": {label: [10 * ms, 80 * ms]}, "publications": {label: [90 * ms, 100 * ms]}}
    if defect == "early-marker":
        proof["publications"][label] = [35 * ms, 36 * ms]
    elif defect == "late-marker":
        proof["timings"][f"{label}-wait"][0] = 1550 * ms
        proof["publications"][label] = [1500 * ms, 1550 * ms]
    elif defect == "immediate-completion":
        proof["timings"][f"{label}-wait"][1] = 115 * ms
    row = {"darwinFileWitness": proof}
    if defect is None:
        assert receipt.darwin_wait_elapsed(row, label) == 1580 * ms
    else:
        with pytest.raises(ValueError, match="original wait was held"):
            receipt.darwin_wait_elapsed(row, label)
