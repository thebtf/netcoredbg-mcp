"""Exercise the evidence checker with deliberate corruptions, without desktop input."""

import asyncio
import json
from copy import deepcopy

import pytest

from .native_grid_gesture_consumer import (
    CLIPPED_CASES, GRID, SIGNATURE, GestureOracle, cancel_arguments, check_clipped_call, observed_case, original_gesture, pipe_messages,
    replay_cancel_reveal, replay_paired_refusals, require_clipped_start, require_menu_closed, require_no_effect,
    require_no_extra_input, require_reply, require_reveal_start, verified_delivery,
)
from .native_window_discovery_consumer import MARKER_ID, MARKER_TYPE, MARKERS, ROOT_ID, TITLES, Call

NONCE = "gesture-replay"
DPI = 144
POINT = (155, 190)
ORIGIN = {"x": 110, "y": 120}
BOUNDS = {"left": 130, "top": 175, "right": 180, "bottom": 205}


def row(index, ready):
    return {"rowIndex": index, "itemId": index + 1, "name": f"Virtual row {index}", "containerId": index + 10 if ready else None,
            "containerMatchesItem": ready, "visibleInViewport": ready, "bounds": BOUNDS}


def sample(seq, *, realized=False):
    marker = {"automationId": MARKER_ID, "name": MARKERS["main"], "controlType": MARKER_TYPE}
    common = {"pid": 301, "processStartTicks": "12345", "seq": seq}
    return {**common, "schemaVersion": 1, "exitRequested": False, "rootAutomationId": ROOT_ID,
        "markerAutomationId": MARKER_ID, "markerNames": MARKERS, "phase": "main",
        "windows": [{"role": "main", "title": TITLES["main"], "visible": True, "identityKind": "hwnd", "handle": "36",
                     "automationId": "OriginalMain", "root": {"automationId": ROOT_ID}, "marker": marker}],
        "markers": [{"windowRole": "main", **marker}],
        "pointer": {**common, "hwnd": "36", "dpi": DPI, "clientOrigin": ORIGIN, "lastSequence": 0, "dropped": 0,
                    "packets": [], "foregroundHwnd": "36", "cursor": {"x": POINT[0], "y": POINT[1]}},
        "virtualGrid": {"automationId": GRID, "gridInstance": 1, "rowCount": 160, "selectedRowNames": ["Virtual row 2"],
                        "selectionChanges": 1, "anchor": row(0, not realized), "target": row(120, realized),
                        "gestures": {"nonce": NONCE, "offset": 0, "eventsDropped": 0, "events": [], "menuOpen": False,
                                     "rows": [row(1, not realized), row(2, not realized), row(120, realized)]}}}


@pytest.mark.parametrize(("field", "value"), [("cursor", {"x": 156, "y": 190}), ("cursor", None),
                                              ("foregroundHwnd", "48"), ("foregroundHwnd", None)])
def test_refusal_requires_unchanged_observed_pointer_state(field, value):
    before, after = sample(1), sample(2)
    require_no_effect(before, after, NONCE)
    after["pointer"][field] = value
    with pytest.raises(ValueError, match="cursor or foreground"):
        require_no_effect(before, after, NONCE)


def packets(*kinds):
    x, y = POINT
    return [{"seq": i, "kind": kind, "screenX": x, "screenY": y, "clientX": x - ORIGIN["x"], "clientY": y - ORIGIN["y"],
             "mapped": True, "dpi": DPI, "signature": SIGNATURE, "left": kind in ("left-down", "left-double"),
             "right": kind == "right-down", "control": False} for i, kind in enumerate(kinds, 1)]


def event(kind, detail, *, selection=1, selected=None):
    return {"kind": kind, "detail": detail, "selectionChanges": selection,
            "selected": ["Virtual row 2"] if selected is None else selected}


def at_cell(observation, index, name):
    item = next(row for row in observation["virtualGrid"]["gestures"]["rows"] if row["rowIndex"] == index)
    item["cells"] = [value := {"rowIndex": index, "itemId": item["itemId"], "containerId": item["containerId"],
                              "columnId": 3, "cellId": 8, "column": name, "bounds": BOUNDS}]
    return item, value


def down(item, cell, click_count, button):
    return event("down", {"row": deepcopy(item), "cell": deepcopy(cell), "button": button, "clickCount": click_count})


@pytest.mark.parametrize("second_kind", ["left-down", "left-double"])
@pytest.mark.parametrize(("corruption", "failure"), [
    (None, None), ("extra-pair", "button stream"), ("signature", "input signature"), ("dpi", "DPI"),
    ("client-map", "coordinates"), ("other-process", "wrong origin"), ("already-visible", "already present"),
    ("no-scroll", "without a selection write"), ("early-selection", "without a selection write"),
    ("wrong-cell", "different cell"), ("replacement-item", "wrong original WPF"), ("wpf-no-double", "requested gesture"),
    ("wrong-final-selection", "final selection"), ("no-selection-transition", "final selection"),
    ("scroll-after-first-down", "viewport moved after the first down"),
])
def test_replayed_double_requires_actual_signed_packets_original_cell_and_scroll(second_kind, corruption, failure):
    before, after = sample(1), sample(2, realized=True)
    item, cell = at_cell(after, 120, "Name")
    chosen = ["Virtual row 120"]
    after["virtualGrid"].update(selectedRowNames=chosen, selectionChanges=2)
    trace = [event("scroll", {"offset": 120}), event("row-120-visible", deepcopy(item)),
             down(item, cell, 1, "Left"), down(item, cell, 2, "Left")]
    trace[3].update(selectionChanges=2, selected=chosen)
    packets_received = packets("left-down", "left-up", second_kind, "left-up")
    if corruption == "extra-pair":
        packets_received = packets("left-down", "left-up", second_kind, "left-up", "left-down", "left-up")
    elif corruption == "signature":
        packets_received[1]["signature"] = 0
    elif corruption == "dpi":
        packets_received[0]["dpi"] = 96
    elif corruption == "client-map":
        packets_received[2]["clientX"] += 1
    elif corruption == "other-process":
        after["pointer"]["pid"] += 1
    elif corruption == "already-visible":
        before["virtualGrid"]["gestures"]["rows"][2] = deepcopy(item)
    elif corruption == "no-scroll":
        trace.pop(0)
    elif corruption == "early-selection":
        trace.insert(1, event("selection", None, selection=2))
    elif corruption == "wrong-cell":
        trace[2]["detail"]["cell"]["cellId"] += 1
    elif corruption == "replacement-item":
        item["itemId"] += 1
    elif corruption == "wpf-no-double":
        trace[3]["detail"]["clickCount"] = 1
    elif corruption == "wrong-final-selection":
        after["virtualGrid"]["selectedRowNames"] = ["Virtual row 121"]
    elif corruption == "scroll-after-first-down":
        trace.insert(3, event("scroll", {"offset": 121}, selection=2, selected=chosen))
    if corruption != "no-selection-transition":
        trace.insert(next(i for i, entry in enumerate(trace) if entry["kind"] == "down") + 1,
                     event("selection", None, selection=2, selected=chosen))
    after["virtualGrid"]["gestures"]["events"] = trace
    after["pointer"].update(lastSequence=len(packets_received), packets=packets_received)
    args = "double_click_row", 120, "Name", before, after, NONCE
    if failure:
        with pytest.raises(ValueError, match=failure):
            verified_delivery(*args, signed=True)
    else:
        assert verified_delivery(*args, signed=True) == {"row": 120, "column": "Name", "point": list(POINT), "signed": True}


@pytest.mark.parametrize(("field", "value"), [
    ("selectedRowNames", []), ("selectionChanges", 0), ("offset", 1), ("menuOpen", True),
    ("seedContainer", None), ("seedVisible", False), ("targetContainer", 130), ("targetVisible", True),
])
def test_seeded_reveal_requires_the_original_ready_viewport(field, value):
    ready = sample(1)
    observation = ready["virtualGrid"]
    gestures = observation["gestures"]
    selected, target = gestures["rows"][1:]
    selected.update(containerId=12, containerMatchesItem=True, visibleInViewport=True)
    require_reveal_start(ready)
    owner, key = {
        "selectedRowNames": (observation, "selectedRowNames"),
        "selectionChanges": (observation, "selectionChanges"),
        "offset": (gestures, "offset"),
        "menuOpen": (gestures, "menuOpen"),
        "seedContainer": (selected, "containerId"),
        "seedVisible": (selected, "visibleInViewport"),
        "targetContainer": (target, "containerId"),
        "targetVisible": (target, "visibleInViewport"),
    }[field]
    owner[key] = value
    with pytest.raises(ValueError, match="original reveal precondition"):
        require_reveal_start(ready)


def stock_clipped_cell(observation, index):
    item, original = at_cell(observation, index, "Name")
    item["bounds"] = {**BOUNDS, "top": 217, "bottom": 254}
    original["bounds"] = {**BOUNDS, "top": 217, "bottom": 247}
    observation["virtualGrid"]["gestures"].update(
        clipViewport={**BOUNDS, "top": 90, "bottom": 236},
        clipHorizontalScrollBar={**BOUNDS, "top": 236, "bottom": 256},
        clipGrid={**BOUNDS, "top": 82, "bottom": 257},
    )
    return original


@pytest.mark.parametrize("defect", [None, "inclusive-edge", "row-crosses-grid", "missing-second-lane",
                                    "rebound-cell", "second-reveal", "covered-button"])
def test_initially_clipped_double_needs_one_alignment_and_the_original_receiver(defect):
    before, after = sample(1, realized=True), sample(2, realized=True)
    original = stock_clipped_cell(before, 120)
    item, landed = at_cell(after, 120, "Name")
    geometry = before["virtualGrid"]["gestures"]
    chosen = [item["name"]]
    after["virtualGrid"].update(selectionChanges=2, selectedRowNames=chosen)
    changes = [event("scroll", {"offset": 1}), down(item, landed, 1, "Left"),
               event("selection", None, selection=2, selected=chosen), down(item, landed, 2, "Left")]
    if defect == "inclusive-edge":
        geometry["clipViewport"]["bottom"] = 245
    elif defect == "row-crosses-grid":
        geometry["clipGrid"]["bottom"] = 253
    elif defect == "missing-second-lane":
        geometry["clipHorizontalScrollBar"]["left"] = 145
    elif defect == "rebound-cell":
        original["cellId"] += 1
    elif defect == "second-reveal":
        changes.insert(0, event("scroll", {"offset": 2}))
    mouse = packets("left-down", "left-up", "left-double", "left-up")
    if defect == "covered-button":
        mouse.pop()
    after["virtualGrid"]["gestures"]["events"] = changes
    after["pointer"].update(lastSequence=len(mouse), packets=mouse)
    args = ("double_click_row", 120, "Name", before, after, NONCE)
    if defect:
        with pytest.raises(ValueError):
            verified_delivery(*args, signed=True, initially_clipped=True)
    else:
        assert require_clipped_start(before, 120, "Name") == {"x": 155, "y": 232}
        assert verified_delivery(*args, signed=True, initially_clipped=True)["point"] == list(POINT)


@pytest.mark.parametrize("label", ["clip-no-opt-in", "clip-covered"])
def test_clipped_refusals_require_no_viewport_or_pointer_effect(label):
    before = sample(1, realized=True)
    gestures = before["virtualGrid"]["gestures"]
    gestures["rows"].append(row(4, True))
    stock_clipped_cell(before, 4)
    after = deepcopy(before)
    after["seq"] = after["pointer"]["seq"] = 2
    request = CLIPPED_CASES[label]
    action = request["action"]
    blocked = Call("ui_grid", request, {"id": 8}, {"result": {"structuredContent": {
        "status": "BLOCKED", "requested_action": action, "canonical_action": action,
        "action_skipped": True, "viewport_effect_unconfirmed": False,
    }}})
    check_clipped_call(label, blocked, before, after, NONCE)
    after["virtualGrid"]["gestures"]["offset"] = 1
    with pytest.raises(ValueError, match="changed the viewport"):
        check_clipped_call(label, blocked, before, after, NONCE)


def test_wheel_success_on_the_wrong_menu_remains_a_distinct_observation():
    before, after = sample(1), sample(2)
    at_cell(before, 1, "Note")
    item, target = at_cell(after, 1, "Note")
    wrong_target = {**target, "itemId": 321}
    after["virtualGrid"]["gestures"].update(menuOpen=True, menuTarget=wrong_target,
        events=[down(item, target, 1, "Right"), event("menu-open", wrong_target)])
    after["pointer"].update(lastSequence=2, packets=packets("right-down", "right-up"))
    reply = Call("ui_grid", {"action": "right_click_row"}, {"id": 8},
                 {"result": {"structuredContent": {"status": "PASS", "clicked": True}}})
    result = observed_case(reply, 1, "Note", before, after, NONCE, native=False)
    assert result["reportedSuccess"] is True and result["delivery"] is None and "original named cell" in result["receiverIssue"]


@pytest.mark.parametrize("defect", [None, "still-open", "stale-target", "unrelated-event", "signed-wheel", "selection"])
def test_menu_close_uses_sampled_state_even_before_wpf_raises_closed(defect):
    before, after = sample(1), sample(2)
    _, target = at_cell(before, 1, "Note")
    at_cell(after, 1, "Note")
    before["virtualGrid"]["gestures"].update(menuOpen=True, menuTarget=target)
    closed = after["virtualGrid"]["gestures"]
    closed["menuTarget"] = None
    if defect == "still-open":
        closed["menuOpen"] = True
    elif defect == "stale-target":
        closed["menuTarget"] = target
    elif defect == "unrelated-event":
        closed["events"] = [event("scroll", {"offset": 1})]
    elif defect == "signed-wheel":
        after["pointer"].update(lastSequence=1, packets=packets("wheel"))
    elif defect == "selection":
        after["virtualGrid"]["selectionChanges"] += 1
    if defect:
        with pytest.raises(ValueError):
            require_menu_closed(before, after, NONCE)
    else:
        require_menu_closed(before, after, NONCE)
        closed["events"] = [event("menu-close", None)]
        require_menu_closed(before, after, NONCE)


def test_menu_close_samples_the_same_owned_receiver(tmp_path):
    opened, closed = sample(1), sample(2)
    _, target = at_cell(opened, 1, "Note")
    opened["virtualGrid"]["gestures"].update(menuOpen=True, menuTarget=target)
    at_cell(closed, 1, "Note")
    closed["virtualGrid"]["gestures"].update(menuTarget=None)
    closed["rejections"] = []
    (tmp_path / "observation.json").write_text(json.dumps(closed), encoding="utf-8")
    oracle = GestureOracle(tmp_path)
    oracle.sequence = opened["seq"]
    bound = {"pid": opened["pid"], "started": opened["processStartTicks"], "windows": {"main": {"hwnd": "36"}}}
    observed = asyncio.run(oracle.sample(bound, {}, "right_click_row/menu-closed", "close-virtual-grid-menu"))
    require_menu_closed(opened, observed, NONCE)


def test_receiver_replay_rejects_signed_input_outside_the_intended_brackets():
    before, after = sample(1), sample(2)
    intended = packets("left-down", "left-up")
    after["pointer"].update(lastSequence=2, packets=intended)
    receiver = [{"observation": raw} for raw in (before, after)]
    require_no_extra_input(receiver, NONCE, intended)
    after["pointer"].update(lastSequence=3, packets=packets("left-down", "left-up", "move"))
    with pytest.raises(ValueError, match="unrequested input"):
        require_no_extra_input(receiver, NONCE, intended)


@pytest.mark.parametrize("changed", [None, "missing", "wrong-point"])
def test_released_row_only_hit_still_needs_matching_nested_coordinates(changed):
    from .native_grid_qualification import released_gestures

    action = "click_row"
    before, after = sample(1), sample(2)
    observed_row = before["virtualGrid"]["gestures"]["rows"][1]
    after["virtualGrid"]["gestures"]["events"].append(down(observed_row, None, 1, "Left"))
    after["pointer"].update(lastSequence=2, packets=packets("left-down", "left-up"))
    x, y = POINT
    body = {"status": "PASS", "requested_action": action, "canonical_action": action,
            "clicked": True, "x": x, "y": y, "click_result": {"clicked": True, "x": x, "y": y}}
    if changed == "missing":
        del body["click_result"]
    elif changed == "wrong-point":
        body["click_result"]["x"] += 1
    frames = [
        frame("sent", id=5, method="tools/call",
              params={"name": "ui_grid", "arguments": {"action": action, "row_index": 2}}),
        frame("received", id=5, result={"structuredContent": body}),
    ]
    receiver = [{"label": f"{action}/{label}", "nextRequest": ident, "observation": sample}
                for label, ident, sample in (("before", 5, before), ("after", 6, after))]
    trace = {"nonce": NONCE, "public": {action: {"requestId": 5, "delivery": None,
                                               "reportedSuccess": True, "resultIssue": None}}}
    if changed:
        with pytest.raises(ValueError, match="nested gesture flags"):
            released_gestures("leading", frames, receiver, trace)
    else:
        assert released_gestures("leading", frames, receiver, trace) == {action: "row-only-hit-without-selection"}


def test_left_click_requires_an_actual_selectable_cell_with_row_details():
    before, after = sample(1), sample(2)
    for raw in (before, after):
        raw["virtualGrid"]["gestures"]["rows"][1]["bounds"] = {**BOUNDS, "bottom": 215}
    at_cell(before, 2, "Name")
    item, cell = at_cell(after, 2, "Name")
    before["virtualGrid"].update(selectedRowNames=[], selectionChanges=0)
    after["pointer"].update(lastSequence=2, packets=packets("left-down", "left-up"))
    journal = after["virtualGrid"]["gestures"]["events"]
    journal.extend([down(item, cell, 1, "Left"), event("selection", None)])
    args = "click_row", 2, None, before, after, NONCE
    assert verified_delivery(*args, signed=True)["row"] == 2
    journal[0]["detail"]["cell"] = None
    with pytest.raises(ValueError, match="selectable cell"):
        verified_delivery(*args, signed=True)


@pytest.mark.parametrize("defect", [None, "pointer_submitted", "application_delivery_confirmed", "target_evidence"])
def test_current_grid_click_distinguishes_submission_and_target_from_delivery(defect):
    action = "click_row"
    result = {"status": "PASS", "requested_action": action, "canonical_action": action, "clicked": True,
              "x": POINT[0], "y": POINT[1], "click_result": {"clicked": True, "x": POINT[0], "y": POINT[1]},
              "resolved_row": {"row_index": 2, "identity": "Virtual row 2"}, "row_index": 2, "row": {"index": 2},
              "pointer_submitted": True, "application_delivery_confirmed": False, "target_evidence": "pre_dispatch"}
    reply = Call("ui_grid", {"action": action}, {}, {"result": {"structuredContent": result}})
    observed = {"point": list(POINT), "column": None, "row": 2}
    if defect:
        del result[defect]
        with pytest.raises(ValueError, match="pre-dispatch target evidence"):
            require_reply(reply, observed, native=True)
    else:
        require_reply(reply, observed, native=True)


def frame(direction, **message):
    return {"direction": direction, "text": json.dumps({"jsonrpc": "2.0", **message})}


@pytest.mark.parametrize("defect", [None, "reused-bad-column", "wrong-arguments", "wrong-owned-id", "wrong-decoy-id",
                                    "visible-without-opt-in"])
def test_paired_refusals_bind_exact_requests_to_both_receivers(defect):
    action = "right_click_row"
    selector = {"automation_id": GRID, "columns": ["Name", "Note"], "identity": {"column": "Name"}, "action": action}
    cases = {
        "bad-column": {**selector, "row_index": 1, "column": "Missing named cell"},
        "wrong-root": {**selector, "row_index": 1, "column": "Note", "root_id": MARKER_ID},
        "no-opt-in": {**selector, "row_index": 120, "column": "Name", "ensure_visible": False},
    }
    if defect == "wrong-arguments":
        cases["no-opt-in"]["ensure_visible"] = True
    wire, receiver, decoy, controls = [], [], [], {}
    for ident, (label, args) in enumerate(cases.items(), 7):
        controls[label] = {"requestId": 7 if label == "no-opt-in" and defect == "reused-bad-column" else ident}
        payload = (dict(error="No Grid under this root") if label == "wrong-root" else
                   dict(status="BLOCKED", requested_action=action, canonical_action=action, action_skipped=True,
                        viewport_effect_unconfirmed=False))
        wire.extend((frame("sent", id=ident, method="tools/call", params={"name": "ui_grid", "arguments": args}),
                     frame("received", id=ident, result={"structuredContent": payload})))
        for offset, suffix in enumerate(("before", "after")):
            seq = 2 * ident + offset
            owned = sample(seq, realized=label == "no-opt-in" and defect == "visible-without-opt-in")
            foreign = {**sample(seq), "sampledSeq": seq, "pid": 302, "handle": "37"}
            foreign["pointer"].update(pid=302, hwnd="37")
            is_last = label == "no-opt-in" and suffix == "before"
            receiver.append({"label": f"{label}/{suffix}", "observation": owned,
                             "nextRequest": ident + offset - (is_last and defect == "wrong-owned-id")})
            decoy.append({"label": f"{label}/decoy-{suffix}", "observation": foreign,
                          "nextRequest": ident + offset - (is_last and defect == "wrong-decoy-id")})
    trace = {"nonce": NONCE, "controls": controls}
    if defect:
        with pytest.raises(ValueError):
            replay_paired_refusals(wire, receiver, decoy, trace)
    else:
        replay_paired_refusals(wire, receiver, decoy, trace)


@pytest.mark.parametrize("defect", [None, "retry", "extra-reply", "cancel-before-send", "already-answered"])
def test_cancelled_request_is_one_original_send_with_optional_late_reply(defect):
    sent = frame("sent", id=9, method="tools/call", params={"name": "ui_grid", "arguments": {"action": "double_click_row"}})
    cancel = frame("sent", method="notifications/cancelled", params={"requestId": 9})
    reply = frame("received", id=9, result={})
    wire = [sent, cancel, reply]
    if defect == "retry":
        wire.append(sent)
    if defect == "extra-reply":
        wire.append(reply)
    if defect == "cancel-before-send":
        wire[:2] = cancel, sent
    if defect == "already-answered":
        wire[1:] = reply, cancel
    if defect:
        with pytest.raises(ValueError, match="original"):
            original_gesture(wire, 9, cancelled=True)
    else:
        assert original_gesture(wire, 9, cancelled=True) == {"action": "double_click_row"}


@pytest.mark.parametrize("defect", [None, "send-same-tick", "waiting-before-send", "later-notification", "early-notification", "wrong-request", "replayed-request",
                                    "substituted-notification", "substituted-sample", "missing-sample", "misordered-samples",
                                    "no-motion", "input", "signed-move", "unsigned-move", "unsigned-button",
                                    "settled-unsigned-move", "selection"])
def test_cancel_replay_requires_original_ordered_motion_and_no_input_even_on_the_same_tick(defect):
    request = frame("sent", id=6, method="tools/call", params={"name": "ui_grid", "arguments": cancel_arguments()})
    reason = "fixture observed Grid motion; do not dispatch the pointer phase"
    notification = frame("sent", method="notifications/cancelled", params={
        "requestId": 7 if defect == "wrong-request" else 6,
        "reason": "substitute" if defect == "substituted-notification" else reason,
    })
    sent_ns = {"early-notification": 29, "later-notification": 31}.get(defect, 30)
    if defect in ("send-same-tick", "waiting-before-send"):
        request["monotonicNs"] = 20 if defect == "send-same-tick" else 21
    wire = [request, {**notification, "monotonicNs": sent_ns}]
    if defect == "replayed-request":
        wire.append(request)
    before, waiting, moved, settled = (sample(seq, realized=seq <= 2) for seq in range(1, 5))
    for raw in (before, waiting):
        raw["virtualGrid"]["gestures"]["offset"] = 117
    if defect == "no-motion":
        moved["virtualGrid"]["gestures"]["offset"] = 117
    if defect in ("input", "signed-move", "unsigned-move", "unsigned-button", "settled-unsigned-move"):
        packet = packets("left-down" if defect in ("input", "unsigned-button") else "move")
        if defect.startswith("unsigned-") or defect == "settled-unsigned-move":
            packet[0]["signature"] = 0
        if defect != "settled-unsigned-move":
            moved["pointer"].update(lastSequence=1, packets=packet)
        settled["pointer"].update(lastSequence=1, packets=packet)
    if defect == "selection":
        moved["virtualGrid"]["selectionChanges"] += 1
    labels = ["before", "waiting", "waiting", "settled"]
    receiver = [{"label": f"cancel-reveal/{label}", "nextRequest": 6 if label == "before" else 7, "observation": raw}
                for label, raw in zip(labels, (before, waiting, moved, settled))]
    stamps = [{"label": item["label"], "nextRequest": item["nextRequest"], "seq": item["observation"]["seq"],
               "monotonicNs": tick, "command": "virtual-grid-sample"} for item, tick in zip(receiver, (10, 20, 30, 40))]
    if defect == "substituted-sample":
        stamps[2]["seq"] = stamps[1]["seq"]
    if defect == "missing-sample":
        receiver.pop(2)
    if defect == "misordered-samples":
        receiver[1:3] = reversed(receiver[1:3])
    trace = {"nonce": NONCE, "cancelRequestId": 6, "cancelObservedNs": 30, "cancelSentNs": sent_ns,
             "receiverSamples": stamps}
    if defect in (None, "send-same-tick", "later-notification", "unsigned-move", "settled-unsigned-move"):
        replay_cancel_reveal(wire, receiver, trace)
    else:
        with pytest.raises(ValueError):
            replay_cancel_reveal(wire, receiver, trace)


@pytest.mark.parametrize("corruption", [None, "same-tick", "truncated", "different-envelope", "different-server",
                                        "reversed-frames", "late-frame", "exit-before-close"])
def test_raw_helper_replay_rejects_partial_or_substituted_original(corruption):
    request = {"nonce": "same", "correlationId": "one", "request": {"operation": "action"}}
    response = {"nonce": "same", "correlationId": "one", "response": {"status": "blocked"}}
    frames = []
    for direction, tick, envelope in (("sent", 35, request), ("received", 40, response)):
        data = json.dumps(envelope).encode("utf-8")
        frames.append({"stage": "commit", "direction": direction, "monotonicNs": tick, "envelope": envelope,
                       "rawHex": (len(data).to_bytes(4, "little") + data).hex()})
    helper = {"launchedPid": 123, "pipeServerPid": 123, "pipeCloseStartedNs": 45, "helperExitedNs": 90,
              "process": {"pid": 123, "exit_code": 0, "forced": False, "remaining_observed_processes": 0},
              "frames": frames}
    row = frames[-1]
    if corruption == "same-tick":
        row["monotonicNs"] = helper["helperExitedNs"] = helper["pipeCloseStartedNs"]
    elif corruption == "truncated":
        row["rawHex"] = row["rawHex"][:-4]
    elif corruption == "different-envelope":
        row["envelope"] = {**response, "response": {"status": "succeeded"}}
    elif corruption == "different-server":
        helper["pipeServerPid"] = 999
    elif corruption == "reversed-frames":
        frames.reverse()
    elif corruption == "late-frame":
        row["monotonicNs"] = helper["pipeCloseStartedNs"] + 1
    elif corruption == "exit-before-close":
        helper["helperExitedNs"] = helper["pipeCloseStartedNs"] - 1
    if corruption not in (None, "same-tick"):
        with pytest.raises(ValueError, match="helper"):
            pipe_messages(helper)
    else:
        assert pipe_messages(helper) == [("commit", "sent", request), ("commit", "received", response)]
