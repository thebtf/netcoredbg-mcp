"""Exercise the installed smoke comparator without a desktop or installed product."""

import json
from pathlib import PureWindowsPath

import pytest

from tests import native_smoke_frozen_windows as frozen


@pytest.mark.parametrize("fault", [None, "short", "foreign", "drift", "missing-motion"])
def test_original_edge_pulses_must_prove_a_sustained_hold(fault):
    old = {"pid": 7, "hwnd": 9, "processStartTicks": 11, "drag": {"drops": 0}}
    waypoint = {"x": 20, "y": 30}
    movement = [{"screenX": x, "screenY": 30, "kind": "move", "left": True} for x in [20, 21, 19]]
    samples = [{"monotonicNs": i * 200_000_000, "observation": {"pointer": {
        **old, "cursor": {"x": x, "y": 30}, "drag": {"captured": True, "drops": 0}}}}
        for i, x in enumerate((20, 21, 19))]
    if fault == "short":
        samples.pop()
    if fault == "foreign":
        samples[-1]["observation"]["pointer"]["hwnd"] = 8
    if fault == "drift":
        samples[-1]["observation"]["pointer"]["cursor"]["y"] += 1
    if fault == "missing-motion":
        movement.pop()
    if fault:
        with pytest.raises(ValueError):
            frozen.require_original_hold(samples, old, waypoint, movement, reference=True)
    else:
        frozen.require_original_hold(samples, old, waypoint, movement, reference=True)
        with pytest.raises(ValueError):
            frozen.require_original_hold(samples, old, waypoint, movement, reference=False)


@pytest.mark.parametrize("fault", [None, "range", "row", "count", "identity"])
def test_released_range_proves_its_size_with_selected_rows(fault):
    names = ["Virtual row 1", "Virtual row 2"]
    result = {"confirmed_selection": True, "selected_range": {"start": 1, "end": 2},
              "observed_selected_identities": names.copy(), "selected_identities": names.copy(),
              "selected_rows": [{"row_index": i, "name": name, "selected": True} for i, name in enumerate(names, 1)]}
    if fault == "range":
        result["selected_range"]["end"] = 3
    if fault == "row":
        result["selected_rows"].pop()
    if fault == "count":
        result["selected_count"] = 3
    if fault == "identity":
        result["observed_selected_identities"][0] = "substitute"
    if fault:
        with pytest.raises(ValueError):
            frozen.check_original_range(result, [1, 2], names)
    else:
        frozen.check_original_range(result, [1, 2], names)


@pytest.mark.parametrize("fault", [None, "gap", "extra", "selected", "order", "edge", "movement", "receipt"])
def test_viewport_checks_realized_rows_against_the_receiver(fault):
    order = list(frozen.actions.CUE_NAMES)
    source, target = frozen.actions.CUE_SOURCE, frozen.actions.CUE_TARGET
    order.remove(source)
    order.insert(order.index(target) + 1, source)
    receipt = "edgeFirstVisible=15 edgeLastVisible=22 dropOriginTarget=" + target

    def view(first):
        rows = [{"index": i, "identity": order[i], "derived": False} for i in range(first, 23)]
        selected = {"index": order.index(source), "identity": source, "derived": False}
        return {"value": {"first_visible_index": first, "last_visible_index": 22, "row_count": len(order),
                          "visible_rows": rows, "selected_rows": [selected]},
                "comparison": {"after_order": order[first:23], "selected_payload_preserved": True,
                               "direction": "down", "viewport_moved": True, "row_count_preserved": True}}

    current, previous = view(16), view(15)
    if fault == "gap":
        previous["value"]["visible_rows"].pop(2)
    if fault == "extra":
        previous = view(14)
    if fault == "selected":
        current["value"]["selected_rows"][0]["index"] = 17
    if fault == "order":
        previous["comparison"]["after_order"].reverse()
    if fault == "edge":
        current["value"]["last_visible_index"] = 21
    if fault == "movement":
        previous["comparison"]["direction"] = "up"
    if fault == "receipt":
        receipt = "edgeFirstVisible=16 edgeLastVisible=22 dropOriginTarget=" + target
    if fault is None:
        frozen.compare_drop_views(current, previous, receipt)
    else:
        with pytest.raises(ValueError):
            frozen.compare_drop_views(current, previous, receipt)


@pytest.mark.parametrize("state", [None, False, "true", 1])
@pytest.mark.parametrize("field", ["visible", "enabled"])
def test_correction_needs_both_observed_conditions_on_the_original_target(field, state):
    cell = next(item for item in frozen.actions.pointer_cells() if item.name == "ensure-background")
    target = dict(found=True, verified=True, automationId="PointerTarget", visible=True, enabled=True)
    with pytest.raises(ValueError, match="original target"):
        frozen.actions.check_target_evidence(cell, {"target": {**target, field: state}})
    with pytest.raises(ValueError, match="original target"):
        frozen.actions.check_target_evidence(cell, {"target": dict(target, automationId="other")})


def test_verified_mismatch_requires_actual_readback_after_one_delivery():
    cell = next(item for item in frozen.actions.pointer_cells() if item.name == "left-verified-observed-mismatch")
    target = dict(found=True, verified=True, automationId="PointerTarget", visible=True, enabled=True)
    post = dict(op="ui.get_property", property="automationId", expected="wrong", actual="PointerTarget", verified=False)
    frozen.actions.check_target_evidence(cell, {"target": target, "postcondition": post})
    for drift in (dict(actual=None), dict(expected="PointerTarget"), dict(verified=True)):
        with pytest.raises(ValueError, match="postcondition"):
            frozen.actions.check_target_evidence(cell, {"target": target, "postcondition": {**post, **drift}})


@pytest.mark.parametrize("defect", [None, "column", "attached", "row", "caption", "note", "metadata", "missing"])
def test_original_grid_caption_requires_real_blank_evidence(defect):
    def observation(text):
        row = {"index": 0, "row_index": 0, "automation_id": "VirtualRow0",
               "cells": {"Name": "Virtual row 0", "Note": text},
               "cell_values": [{"column": "Note", "text": text}]}
        return {"probes": {"before": [], "after": [{"kind": "ui.grid", "name": "rows",
                "path": "ui.grid.rows", "status": "PASS", "value": [row]}]}}

    current = observation("")
    old = observation("Item: Virtual row 0, Column Display Index: 1")
    item = current["probes"]["after"][0]["value"][0]
    if defect == "column":
        item["cell_values"][0]["column"] = "column_2"
    if defect == "attached":
        item["row_index"] = -1
    if defect == "row":
        item["automation_id"] = "VirtualRow1"
    if defect == "caption":
        old = observation("Item: Virtual row 1, Column Display Index: 1")
    if defect == "note":
        current = observation("Note 1")
    if defect == "metadata":
        old["probes"]["after"][0]["status"] = "FAIL"
    if defect == "missing":
        item["cell_values"].clear()
    if defect:
        with pytest.raises(ValueError):
            frozen.compare_probes(None, current, old)
    else:
        result = frozen.compare_probes(None, current, old)
        assert result["probeObservations"] != result["referenceProbeObservations"]


def test_empty_note_requires_a_column_and_the_same_original_text():
    row = {"index": 0, "cells": {"Name": "Virtual row 0", "Note": "Item: Virtual row 0, Column Display Index: 1"}}
    def observe(item):
        return frozen.observed_probes({"probes": {"before": [], "after": [
            {"name": "rows", "kind": "ui.grid", "path": "ui.grid.rows", "status": "PASS", "value": [item]}]}})

    assert observe(row) != observe({**row, "cells": {**row["cells"], "Note": "substituted"}})
    with pytest.raises(ValueError, match="Grid data"):
        frozen.actions.grid_window([{"index": 0, "cells": {"Name": "Virtual row 0"}}], [0])


def test_row_window_requires_requested_rows_in_order_with_the_same_names():
    rows = [{"index": i, "cells": {"Name": f"Virtual row {i}", "Note": f"Note {i}"}} for i in (1, 2, 3)]
    assert frozen.actions.grid_window(rows[:2], [1, 2]) == [(1, "Virtual row 1", "Note 1"), (2, "Virtual row 2", "Note 2")]
    for drift in (rows, rows[:1], rows[1::-1], [rows[0], dict(rows[2], index=2)]):
        with pytest.raises(ValueError, match="row order or identity"):
            frozen.actions.grid_window(drift, [1, 2])
    for cells in ({"Name": "Virtual row 2"}, {"Name": "Virtual row 2", "Note": "Note 3"}):
        with pytest.raises(ValueError, match="Grid data"):
            frozen.actions.grid_window([rows[0], {"index": 2, "cells": cells}], [1, 2])


@pytest.mark.parametrize("foreign", ["focus", "packet", "selection", "cursor"])
def test_reveal_only_allows_collapsing_cell_focus_onto_its_original_grid(foreign):
    from copy import deepcopy
    from .test_native_grid_gesture_consumer import sample

    before = sample(1, realized=True)
    before["pointer"].update(focus="", buttonClicks=0, nonInvokeClicks=0, independentChildClicks=0,
                             drag={}, menuOpens=0, menuOpen=False, doubleClicks=0)
    before["virtualGrid"].update(visibleIndices=[119, 120], selectedRowNames=["Virtual row 120"])
    after = deepcopy(before)
    after["pointer"].update(seq=2, focus=before["virtualGrid"]["automationId"])
    after["virtualGrid"].update(visibleIndices=[0, 1])
    cell = next(c for c in frozen.actions.grid_cells() if c.name == "grid-ensure-visible-provider")
    frozen.actions.check_effect(cell, {}, before, after, None)
    if foreign == "focus":
        after["pointer"]["focus"] = "AdjacentControl"
    elif foreign == "packet":
        after["pointer"].update(lastSequence=1, packets=[dict(seq=1, kind="left-down", signature=0)])
    elif foreign == "cursor":
        after["pointer"]["cursor"]["x"] += 1
    else:
        after["virtualGrid"]["selectionChanges"] += 1
    with pytest.raises(ValueError):
        frozen.actions.check_effect(cell, {}, before, after, None)


def test_window_compares_only_requested_identities_but_keeps_original_viewport():
    cell = next(c for c in frozen.actions.grid_cells() if c.name == "grid-probe-row-window")
    from .test_native_grid_gesture_consumer import sample

    witness = sample(1)
    witness["virtualGrid"]["visibleIndices"] = [0, 1, 2, 3, 4]
    rows = [{"index": i, "cells": {"Name": f"Virtual row {i}",
                                  "Note": "" if i % 3 == 0 else f"Note {i}"}} for i in range(6)]

    def probe(values):
        return {"probes": {phase: [dict(name="window", kind="ui.grid", path="ui.grid.window", status="PASS",
                                        value=values)] for phase in ("before", "after")}}

    frozen.compare_window(cell, probe(rows[1:3]), {}, probe(rows), {}, witness, witness)
    for bad in (rows[:-2], rows[1:], rows + rows[-1:], rows[::-1]):
        with pytest.raises(ValueError, match="visible Grid rows"):
            frozen.compare_window(cell, probe(rows[1:3]), {}, probe(bad), {}, witness, witness)


def test_corrected_observation_never_licenses_another_case_or_a_native_refusal():
    row = dict(status="CORRECTED", correction="observed-target-state", candidateStatus="PASS",
               candidateActionStatus="PASS", referenceStatus="BLOCKED", referenceActionStatus="BLOCKED")
    assert frozen.paired_outcome("left-verified", row)
    for name in ("left-verified-observed-mismatch", "focus-protected", "grid-state-window", "foreign"):
        assert not frozen.paired_outcome(name, row)
    for drift in (dict(candidateStatus="BLOCKED"), dict(referenceStatus="PASS"), dict(status="MATCH")):
        assert not frozen.paired_outcome("left-verified", {**row, **drift})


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
    index = {"validationRequest": 4, "runRequest": 5, "waitRequests": [6], "resultRequest": 7, "runId": "own-run", "status": "PASS"}
    assert frozen.replay(wire, index, plan, project, "file")[1] == terminal
    with pytest.raises(ValueError, match="foreign request"):
        frozen.replay(wire, {**index, "resultRequest": 8}, plan, project, "file")


@pytest.mark.parametrize("first", ["pending", "foreign", "terminal", "uncertain"])
def test_only_a_timeout_on_the_admitted_run_can_precede_another_wait(tmp_path, first):
    project = PureWindowsPath(r"C:\reservation\reference\project")
    plan = frozen.actions.Cell("held", {"kind": "noop"}).plan()
    path = str(project / "held.json")
    source = {"kind": "file", "path": path, "format": "json"}
    valid = {"case_count": 1, "can_run": True, "status": "PASS", "validation_errors": [], "plan_source": source}
    admitted = {"status": "RUNNING", "run_id": "owned", "final": False, "validation": valid}
    terminal = {"status": "PASS", "run_id": "owned", "final": True}
    done = {**terminal, "result": {"status": "PASS"}}
    timeout = {"run_id": "owned", "final": False, "status": "BLOCKED", "reason": "runtime smoke wait timed out"}
    pending = {"pending": timeout, "foreign": {**timeout, "run_id": "foreign"},
               "terminal": done, "uncertain": {**timeout, "contaminated": True}}[first]
    wait = {"run_id": "owned", "timeout_ms": 30_000}
    wire = original(tmp_path, [*call(4, frozen.smoke.VALIDATE, {"plan_path": path}, valid),
                               *call(5, frozen.smoke.RUN, {"plan_path": path}, admitted),
                               *call(6, frozen.actions.WAIT, wait, pending), *call(7, frozen.actions.WAIT, wait, done),
                               *call(8, frozen.smoke.RESULT, {"run_id": "owned"}, terminal)])
    index = {"validationRequest": 4, "runRequest": 5, "waitRequests": [6, 7], "resultRequest": 8,
             "runId": "owned", "status": "PASS"}
    if first == "pending":
        _, result, observed = frozen.replay(wire, index, plan, project, "file")
        assert result == terminal and observed["resultRequestIds"] == [6, 7, 8]
    else:
        with pytest.raises(ValueError):
            frozen.replay(wire, index, plan, project, "file")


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


@pytest.mark.parametrize("before, state", [(False, "idle"), (True, "idle"), (False, "running")])
def test_relaunch_proves_idle_only_after_its_own_terminal(tmp_path, before, state):
    idle = call(3, frozen.smoke.STATE, {}, {"session": None})
    idle[1]["text"] = json.dumps({"jsonrpc": "2.0", "id": 3,
                                   "result": {"structuredContent": {"state": state, "data": {"session": None}}}})
    terminal = call(2, frozen.smoke.RESULT, {"run_id": "bound"}, {"status": "PASS"})
    wire = original(tmp_path, idle + terminal if before else terminal + idle)
    locators = {"resultRequestIds": [2]}
    if before or state != "idle":
        with pytest.raises(ValueError, match="idle debugger"):
            frozen.require_relaunch_idle(wire, {"idleRequest": 3}, locators)
    else:
        frozen.require_relaunch_idle(wire, {"idleRequest": 3}, locators)
        assert locators["idleRequest"] == 3


@pytest.mark.parametrize("substitute", [False, True])
def test_relaunch_uses_the_two_original_launches(tmp_path, substitute):
    project = PureWindowsPath(r"C:\case\project")
    provider, wpf = project.parent / "ProviderAttachFixture.dll", project.parent / "WpfSmokeApp.dll"
    report = {"fixtures": {"pointer": {"launchRequest": 2}, "held-drag": {"launchRequest": 3}},
              "rows": {frozen.actions.RELAUNCH: {"validationRequest": 4}}}
    common = {"cwd": str(project.parent), "pre_build": False, "stop_at_entry": False, "stealth_mode": False}
    pointer = {**common, "program": str(provider), "env": {
        **frozen.actions.POINTER, "NATIVE_DISCOVERY_ORACLE_DIR": str(project.parent / "pointer")}}
    held = {**common, "program": str(provider if substitute else wpf),
            "env": {"WPF_SMOKE_MUTABLE_FILE": str(project / "wpf-cue-order.txt")}}
    wire = original(tmp_path, [*call(2, "start_debug", pointer, {"success": True}),
                               *call(3, "start_debug", held, {"success": True})])
    name = frozen.actions.RELAUNCH
    if substitute:
        with pytest.raises(ValueError, match="fixture launch"):
            frozen.dynamic_plan(tmp_path, name, project, report, wire)
        return
    plan, _, _ = frozen.dynamic_plan(tmp_path, name, project, report, wire)
    assert plan["launch"]["program"] == str(provider)
    assert plan["steps"][2]["args"]["program"] == str(wpf)
    assert plan["launch"]["env"]["NATIVE_DISCOVERY_ORACLE_DIR"] == str(project.parent / name)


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
    report["rows"]["foreign-case"] = {"observed": True}
    (root / f"{prefix}-observations.json").write_text(json.dumps(report))
    partial = frozen.compare_ordinary(*paths)
    assert partial["status"] == "UNPROVEN" and partial["rows"][name][label]["runRequest"] == 3
    assert any("foreign scenario" in issue for issue in partial["issues"])
    del report["rows"]["foreign-case"]
    row.update(status="PASS", observed=True)
    (root / f"{prefix}-observations.json").write_text(json.dumps(report))
    case = frozen.compare_ordinary(*paths)["rows"][name]
    assert case["gaps"][label]["phase"] == "wire"
    assert f"{label}Status" not in case
