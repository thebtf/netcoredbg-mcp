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
        frame("received", id=1, result={"protocolVersion": "2025-11-25"}),
        frame("sent", method="notifications/initialized", params={}), *frames,
    ]), encoding="utf-8")
    return frozen.Wire(path)


def test_original_requires_initialization_and_terminal_response_before_stop(tmp_path):
    path = tmp_path / "reference-frames.json"
    run = call(2, "runtime_smoke_get_result", {"run_id": "active"}, {"status": "PASS"})
    stop = call(3, "stop_debug", {}, {"success": True})
    original(tmp_path, run + stop)
    frames = json.loads(path.read_bytes())
    path.write_text(json.dumps(frames[:2] + frames[3:]))
    with pytest.raises(ValueError, match="initialize handshake"):
        frozen.Wire(path)
    with pytest.raises(ValueError, match="overlapping"):
        original(tmp_path, [run[0], stop[0], run[1], stop[1]])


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


def test_wheel_hover_needs_the_original_move_and_must_not_replace_a_signed_native_move():
    point = {"x": 3, "y": 5}
    old = {"pid": 2, "processStartTicks": "100", "hwnd": "40", "seq": 1, "lastSequence": 0,
           "dropped": 0, "packets": [], "buttonPoint": point, "foregroundHwnd": "40", "focus": "Edit",
           "buttonClicks": 1, "nonInvokeClicks": 2, "independentChildClicks": 0, "cursor": {"x": 4, "y": 8}}
    packet = {"seq": 1, "kind": "move", "mapped": True, "screenX": 3, "screenY": 5,
              "signature": 0, "left": False, "right": False}
    new = {**old, "seq": 2, "lastSequence": 1, "packets": [packet], "cursor": point, "mouseOverTarget": True}
    result = {"targetRootHwnd": 40, "targetProcessId": 2, "requestedPoint": point, "actualPointer": point,
              "underPointer": True, "hovered": True, "foregroundVerified": True, "focusUnchanged": True,
              "click": False, "pointerMutationState": "moved"}
    cell = next(cell for cell in frozen.actions.pointer_cells() if cell.name == "hover-original")

    def replay(witness, report=result, reference=True):
        frozen.verify_effect(None, cell, {"probes": {}}, {"status": "PASS", "result": report},
                             {"observation": {"pointer": old}}, {"observation": {"pointer": witness}},
                             reference=reference, group="pointer")

    replay(new)
    for change in ({"focus": "Other"}, {"buttonClicks": 2}, {"packets": [{**packet, "left": True}]},
                   {"packets": [{**packet, "mapped": False}]}, {"packets": [{**packet, "screenX": 4}]}):
        with pytest.raises(ValueError):
            replay({**new, **change})
    with pytest.raises(ValueError):
        replay(new, {**result, "targetProcessId": 9})
    with pytest.raises(ValueError):
        replay(new, reference=False)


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


@pytest.mark.parametrize("missing", ["candidate", "reference"])
def test_partial_recording_keeps_the_other_peers_terminal_without_matching(tmp_path, missing):
    root = tmp_path / "kept"
    root.mkdir()
    reference = missing == "candidate"
    prefix = "reference" if reference else "actions"
    label = "reference" if reference else "candidate"
    project = PureWindowsPath(r"C:\recording\project")
    entry = r"C:\recording\peer.exe"
    host = {"role": "server", "pid": 2, "create_time": 123, "executable": entry}
    cleanup = {"observed": [host], "exitCode": 0, "stdoutTail": "", "lookalike_scan": {"performed": True},
               "remaining": 0, "forced_terminations": 0, "unowned_suspects": 0}
    command = [entry, "--project", str(project)]
    report = {"command": command, "cleanup": cleanup, "host": host, "issues": [], "rows": {}}
    if reference:
        report["referenceBridge"] = "released.exe"
        identity = {"referenceReleaseCommit": frozen.RELEASE, "referenceVersion": "0.23.17",
                    "wheel": {"sha256": frozen.DIGEST}, "installation": {"version": "0.23.17", "sha256": frozen.DIGEST},
                    "catalogSha256": frozen.install.sha256(frozen.REFERENCE / "catalog.json"),
                    "entry": {"path": entry}, "bridge": {"path": report["referenceBridge"]}}
        (root / "reference-identity.json").write_text(json.dumps(identity))
    else:
        command.insert(1, "--legacy-compat")
    name = "ui-noop-literal"
    _, plan, _, _ = frozen.plans_for(project)[name]
    (root / f"{name}.json").write_text(json.dumps(plan))
    admitted = {"case_count": 1, "can_run": True, "status": "PASS", "validation_errors": []}
    terminal = {"run_id": "bound", "status": "FAIL", "cleanup": {"status": "PASS"}}
    original(root, [*call(2, frozen.smoke.VALIDATE, {"plan": plan}, admitted),
                    *call(3, frozen.actions.DIRECT, {"plan": plan}, terminal)])
    if not reference:
        (root / "reference-frames.json").rename(root / "actions-frames.json")
    row = {"observed": True, "validationRequest": 2, "runRequest": 3, "runId": "bound", "status": "FAIL"}
    report["rows"][name] = row
    paths = (tmp_path / "absent", root) if reference else (root, tmp_path / "absent")
    for observed in (True, False):
        row["observed"] = observed
        (root / f"{prefix}-observations.json").write_text(json.dumps(report))
        result = frozen.compare_ordinary(*paths)
        case = result["rows"][name]
        assert result["status"] == case["status"] == "UNPROVEN"
        assert case[f"{label}Status"] == "FAIL"
        assert case[label]["runRequest"] == 3
        assert case["gaps"][missing]["phase"] == "peer"
        assert (label not in case["gaps"]) is observed
    row.update(status="PASS", observed=True)
    (root / f"{prefix}-observations.json").write_text(json.dumps(report))
    case = frozen.compare_ordinary(*paths)["rows"][name]
    assert case["gaps"][label]["phase"] == "wire"
    assert f"{label}Status" not in case
