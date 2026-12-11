"""Exercise the installed smoke comparator without a desktop or installed product."""

import json
from pathlib import PureWindowsPath

import pytest

from tests import native_smoke_frozen_windows as frozen


def frame(direction, **message):
    return {"direction": direction, "text": json.dumps({"jsonrpc": "2.0", **message})}


def call(request, tool, args, data):
    return [frame("sent", id=request, method="tools/call", params={"name": tool, "arguments": args}),
            frame("received", id=request, result={"structuredContent": {"data": data}})]


def original(tmp_path, frames):
    path = tmp_path / "reference-frames.json"
    path.write_text(json.dumps([
        frame("sent", id=1, method="initialize", params={}),
        frame("received", id=1, result={"protocolVersion": "2025-11-25"}), *frames,
    ]), encoding="utf-8")
    return frozen.Wire(path)


def test_original_durable_wait_and_result_match_the_same_wire_run(tmp_path):
    project = PureWindowsPath(r"C:\reservation\reference\project")
    plan = frozen.actions.Cell("noop-literal", {"kind": "noop"}).plan()
    plan_args = {"plan_path": str(project / "noop-literal.json")}
    source = {"kind": "file", "path": plan_args["plan_path"], "format": "json"}
    validation = {"case_count": 1, "can_run": True, "status": "PASS", "validation_errors": [], "plan_source": source}
    run = {"status": "RUNNING", "run_id": "own-run", "final": False, "validation": validation}
    terminal = {"status": "PASS", "run_id": "own-run", "final": True}
    wire = original(tmp_path, [*call(4, frozen.smoke.VALIDATE, plan_args, validation),
                               *call(5, frozen.smoke.RUN, plan_args, run),
                               *call(6, frozen.actions.WAIT, {"run_id": "own-run", "timeout_ms": 30_000}, {**terminal, "result": {"status": "PASS"}}),
                               *call(7, frozen.smoke.RESULT, {"run_id": "own-run"}, terminal),
                               *call(8, frozen.smoke.RESULT, {"run_id": "foreign-run"}, {**terminal, "run_id": "foreign-run"})])
    index = {"validationRequest": 4, "runRequest": 5, "waitRequest": 6, "resultRequest": 7, "runId": "own-run", "status": "PASS"}
    assert frozen.replay(wire, index, plan, project, "file")[1] == terminal
    with pytest.raises(ValueError, match="foreign request"):
        frozen.replay(wire, {**index, "resultRequest": 8}, plan, project, "file")


def test_result_only_pass_does_not_establish_a_peer_exchange(tmp_path):
    with pytest.raises(ValueError, match="missing or foreign MCP connection"):
        original(tmp_path, [frame("received", id=5, result={"structuredContent": {"data": {"status": "PASS"}}})])


@pytest.mark.parametrize("substituted", [True, 1.0, "1"])
def test_wire_does_not_coerce_numeric_request_operand(tmp_path, substituted):
    wire = original(tmp_path, call(3, "run_runtime_smoke", {"plan": {"idle_ms": substituted}}, {"status": "PASS"}))
    with pytest.raises(ValueError, match="foreign request"):
        wire.take(3, "run_runtime_smoke", {"plan": {"idle_ms": 1}})


def test_only_post_retirement_witness_allows_one_passive_activation():
    old = {"seq": 1, "sampledSeq": 1, "pid": 29, "processStartTicks": "300", "handle": "8",
           "events": {"activated": 3, "focus": 3, "invoke": 0, "key": 0, "mouse": 0},
           "childEvents": {"focus": 3, "mouse": 0}}
    active = {**old, "seq": 2, "sampledSeq": 2, "events": {**old["events"], "activated": 4, "focus": 4},
              "childEvents": {**old["childEvents"], "focus": 4}}
    bound = {"pid": 20, "windows": {"main": {"hwnd": "2"}}}
    with pytest.raises(ValueError, match="foreign window changed events"):
        frozen.actions.unchanged_decoy((1, old), (2, active), bound)
    frozen.actions.unchanged_decoy((1, old), (2, active), bound, after_retirement=True)
    clicked = {**active, "events": {**active["events"], "mouse": 1}}
    with pytest.raises(ValueError, match="more than passive focus"):
        frozen.actions.unchanged_decoy((1, old), (2, clicked), bound, after_retirement=True)


def test_unsigned_wheel_click_needs_both_packets_and_the_original_receiver_counter():
    earlier = {"pid": 2, "processStartTicks": "100", "hwnd": "40", "seq": 1, "lastSequence": 0,
               "dropped": 0, "packets": [], "nonInvokePoint": {"x": 3, "y": 5},
               "nonInvokeClicks": 4, "buttonClicks": 2, "independentChildClicks": 0}
    packets = [{"seq": number, "kind": kind, "left": pressed, "right": False,
                "screenX": 3, "screenY": 5, "signature": 0, "mapped": True}
               for number, (kind, pressed) in enumerate((("left-down", True), ("left-up", False)), 1)]
    later = {**earlier, "seq": 2, "lastSequence": 2, "nonInvokeClicks": 5, "packets": packets}
    action = {"status": "PASS", "result": {"clicked": True, "method": "Click"}}
    name = "click-noninvoke-ordinary"
    frozen.reference_click(name, action, {"pointer": earlier}, {"pointer": later})
    with pytest.raises(ValueError, match="did not click the exact original"):
        frozen.reference_click(name, action, {"pointer": earlier}, {"pointer": {**later, "nonInvokeClicks": 4}})
    with pytest.raises(ValueError, match="wrong receiver"):
        frozen.reference_click(name, action, {"pointer": earlier}, {"pointer": {**later, "processStartTicks": "101"}})


def test_following_noop_must_be_refused_for_the_same_kind_of_cleanup_barrier(tmp_path):
    name = frozen.actions.CLEANUP_CONTROL
    actual = {"group": "cleanup", "cell": frozen.actions.Cell(name, frozen.actions.NOOP),
              "result": {"status": "BLOCKED", "contaminated": True, "reason": "runtime smoke cleanup is unconfirmed"}}
    released = {"result": {"status": "BLOCKED", "contaminated": True, "reason": "runtime smoke cleanup contract required",
                           "cleanup_contract": {"required": True, "status": "REQUIRED"}}}
    assert frozen.compare_row(name, actual, released, tmp_path, tmp_path)[0] == "MATCH"
    released["result"]["reason"] = "runtime smoke run is still active"
    with pytest.raises(ValueError, match="was not refused for retained unconfirmed cleanup"):
        frozen.compare_row(name, actual, released, tmp_path, tmp_path)
