"""Reject incorrect target and value witnesses without starting products locally."""

import asyncio
import json

import pytest

from .native_inspection_runner import InspectionWire
from .native_value_runner import (
    NUMBERS, SMOKE_EVALUATION_PATH, fixture_rows, observe, require_collection, require_named_v1_smoke, require_object_depth,
    require_running_smoke_evaluation, require_smoke_evaluation, require_snapshot_effect, running_evaluation_outcome,
)


def test_observe_rejects_combined_console_and_smoke_before_creating_output(tmp_path):
    async def exercise(*_):
        raise AssertionError("an ambiguous request must not run the console callback")

    out = tmp_path / "observation"
    with pytest.raises(ValueError, match="Select a console exercise or smoke evaluation"):
        asyncio.run(observe("candidate", None, None, {}, tmp_path, out, None, None, None,
                            exercise=exercise, smoke_evaluation="running"))
    assert not out.exists()


@pytest.mark.parametrize("owner", [None, "owner-A"])
def test_legacy_wire_separates_tool_selection_arguments_and_mux_owner(owner):
    class SnapshotWire(InspectionWire):
        def __init__(self):
            super().__init__(None)
            self.params = None

        async def begin(self, method, params):
            assert method == "tools/call"
            self.params = params
            return 1

        async def receive(self):
            return {"id": 1, "result": {"content": [{"type": "text", "text": '{"data":{"name":"before"}}'}]}}

    wire = SnapshotWire()
    result = asyncio.run(wire.tool("before-snapshot", "create_snapshot", name="before", mux_owner=owner))
    expected = {"name": "create_snapshot", "arguments": {"name": "before"}}
    if owner is not None:
        expected["_meta"] = {"muxSessionId": owner}
    assert (wire.params, result) == (expected, {"data": {"name": "before"}})


@pytest.mark.parametrize(("field", "other"), [("nonce", "other-trial"), ("birthUnixTicks", 17_000_000_000_000_000), ("pid", 7002)])
def test_copied_value_witness_from_a_different_target_is_refused(field, other):
    original = {"sequence": 1, "nonce": "original", "pid": 7001, "birthUnixTicks": 18_000_000_000_000_000,
                "phase": "after", "value": 73}
    target = (7001, 1_800_000_000.0)
    assert fixture_rows(json.dumps(original).encode() + b"\n", "original", target) == [original]
    with pytest.raises(ValueError, match="original owned birth"):
        fixture_rows(json.dumps({**original, field: other}).encode() + b"\n", "original", target)


@pytest.mark.parametrize("ignored_limit", ["depth", "properties"])
def test_object_summary_cannot_report_limits_without_enforcing_them(ignored_limit):
    root = {"path": "Child", "value": "{Model}"}
    label = {"path": "Child.Label", "value": '"NCD040-child"'}
    leaf = {"path": "Child.Branch.Number", "value": "17"}
    default = {"depth_reached": 2, "properties": [root, label, leaf]}
    shallow = {"depth_reached": 1, "properties": [root, label]}
    limited = {"truncated": True, "properties": [root]}
    require_object_depth(default, shallow, limited)
    target = shallow if ignored_limit == "depth" else limited
    target["properties"] = default["properties"]
    with pytest.raises(ValueError, match="Object depth or property limits"):
        require_object_depth(default, shallow, limited)


def test_historical_timeout_cannot_count_as_native_running_evaluation_success():
    timeout = {"error": "Program did not pause within 5 seconds", "state": "running"}
    assert running_evaluation_outcome(timeout, "reference") == "released-pause-timeout"
    with pytest.raises(ValueError, match="Expected a successful inspection reply"):
        running_evaluation_outcome(timeout, "candidate")
    with pytest.raises(ValueError, match="Expected a successful inspection reply"):
        running_evaluation_outcome({**timeout, "state": "stopped"}, "reference")


def test_mutated_value_cannot_retroactively_change_the_before_snapshot():
    snapshots = [{"name": name, "frame": "NativeValueApp.Program.Inspect"} for name in ("before", "after")]
    row = {"name": "selectedValue", "old_value": "41", "new_value": "73"}
    diff = {"snapshot1": "before", "snapshot2": "after", "changed": [row], "added": [], "removed": []}
    require_snapshot_effect(diff, snapshots)
    with pytest.raises(ValueError, match="old and new selected values"):
        require_snapshot_effect({**diff, "changed": [{**row, "old_value": "73"}]}, snapshots)


@pytest.mark.parametrize("mutation", ["asserted-before", "echoed-expected", "unbound-value", "missing-before"])
def test_smoke_evaluation_requires_both_actual_phase_results(mutation):
    path = SMOKE_EVALUATION_PATH
    sample = {"kind": "debug.evaluate", "path": path, "name": "answer", "value": "42", "expected": "43"}
    probes = {"before": [{**sample, "status": "PASS"}],
              "after": [{**sample, "status": "FAIL", "reason": "expected value did not match"}]}
    transition = {"id": "sample", "status": "FAIL", "probes": probes, "before": {path: "42"},
                  "after": {path: "42"}, "diff": {}}
    result = {"status": "FAIL", "action_count": 0, "cleanup": {"status": "PASS"},
              "cases": [{"id": "stopped", "status": "FAIL", "transitions": [transition]}]}
    require_smoke_evaluation(result, 41)
    if mutation == "asserted-before":
        probes["before"][0]["status"] = "FAIL"
    elif mutation == "echoed-expected":
        probes["after"][0]["value"] = "43"
    elif mutation == "unbound-value":
        transition["before"][path] = "43"
    else:
        probes["before"].clear()
    with pytest.raises(ValueError):
        require_smoke_evaluation(result, 41)


@pytest.mark.parametrize("mutation", ["wrong-answer", "missing-after", "timed-out"])
def test_running_smoke_requires_the_actual_calculation_and_a_successful_run(mutation):
    path = SMOKE_EVALUATION_PATH
    sample = {"kind": "debug.evaluate", "path": path, "name": "answer", "value": "137", "status": "PASS"}
    transition = {"id": "sample", "status": "PASS", "probes": {"before": [], "after": [sample]},
                  "before": {}, "after": {path: "137"}}
    result = {"status": "PASS", "action_count": 0, "cleanup": {"status": "PASS"},
              "cases": [{"id": "running", "status": "PASS", "transitions": [transition]}]}
    require_running_smoke_evaluation(result, "137")
    if mutation == "wrong-answer":
        sample["value"] = transition["after"][path] = "42"
    elif mutation == "missing-after":
        transition["after"].clear()
    else:
        result["status"] = "BLOCKED"
    with pytest.raises(ValueError):
        require_running_smoke_evaluation(result, "137")


@pytest.mark.parametrize(("side", "adapter_role", "frame"), [
    ("reference", "netcoredbg", 8), ("candidate", "netcoredbg", 8), ("candidate", "adapter_guardian", 0),
])
def test_named_v1_smoke_rejects_false_positive_receipts(side, adapter_role, frame):
    nested_selectors = {"thread_id": 4, "frame_id": frame} if side == "candidate" else {}
    visible_selectors = {key: value for key, value in nested_selectors.items() if value > 0}
    evaluation = {"status": "PASS", "value": "42", "type": "int", **visible_selectors,
                  "result": {"result": "42", "type": "int", "variablesReference": 0, **nested_selectors}}
    rows = [{"pid": pid, "role": role, "alive": True, "program": None, "session_id": "owned", "registered_at": 1.0}
            for role, pid in ((adapter_role, 7001), ("debuggee", 7002))]
    before = {"status": "PASS", "count": 2, "alive": rows, "remaining_owners": 1}
    stop = {"status": "PASS", "mode": "graceful", "result": {"success": True}}
    after = {"status": "PASS", "count": 0, "alive": [], "remaining_owners": 0}
    cleanup = {"status": "PASS", "attempted": ["runtime_smoke_reset"], "failures": [],
               "restored_files": [], "debug_stop": None, "reset_failures": [],
               "remaining_runtime_smoke_state": {"instrumentation_groups": [], "output_checkpoints": []}}
    steps = [{"phase": "assertion", "name": name, "status": "PASS", "result": value}
             for name, value in (("debug.evaluate", evaluation), ("process.registry.count", before),
                                 ("debug.stop", stop), ("process.registry.count", after))]
    result = {"status": "PASS", "action_count": 4, "failed_assertions": [], "completed_steps": steps, "cleanup": cleanup}
    args = {"side": side, "target_value": 41, "thread": 4, "frame": frame,
            "registry_pids": {adapter_role: 7001, "debuggee": 7002}}
    require_named_v1_smoke(result, **args)

    for obj, key, wrong, diagnostic in (
        (steps[1], "name", "process_registry_count", "ordered named assertions"),
        (evaluation["result"], "result", "41", "stopped local"),
        (evaluation["result"], "variablesReference", False, "stopped local"),
        (rows[0], "pid", 9999, "original registry identities"),
        (before, "remaining_owners", 0, "original registry identities"),
        (stop, "mode", "force", "graceful stop"),
        (after, "remaining_owners", 1, "empty registry"),
        (cleanup, "debug_stop", stop, "exact cleanup"),
    ):
        original = obj[key]
        obj[key] = wrong
        with pytest.raises(ValueError, match=diagnostic):
            require_named_v1_smoke(result, **args)
        obj[key] = original
    wrong_side = "candidate" if side == "reference" else "reference"
    with pytest.raises(ValueError, match="stopped local"):
        require_named_v1_smoke(result, **{**args, "side": wrong_side})


def test_ignoring_nondefault_collection_sample_cannot_pass_even_with_correct_statistics():
    rows = [{"value": str(item)} for item in NUMBERS]
    summary = {"count": len(NUMBERS), "sum": 32, "min": -4, "max": 13, "duplicate_count": 2,
               "first_items": rows[:5], "last_items": rows[-5:]}
    require_collection(summary, 5)
    with pytest.raises(ValueError, match="Collection sample"):
        require_collection(summary, 2)
