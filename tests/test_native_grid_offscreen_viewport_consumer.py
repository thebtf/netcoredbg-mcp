import asyncio

import pytest

from .native_grid_offscreen_viewport_consumer import (
    CONFIGURED_KEY_UNAVAILABLE, KEY, MIXED_KEY, SCOPE, TOOL, compare_observations, require_detached_row,
    require_identity_refusal, require_range_effect, verify_candidate,
)
from .native_window_discovery_consumer import Call, Recorder

SELECTED = {"index": 2, "identity": "Virtual row 2", "derived": False}
VISIBLE = {"index": 120, "identity": "Virtual row 120", "derived": False}


def observation(side, selection, *, visible=None, receiver_error=None):
    arguments = {"action": "viewport", "expect": {"selected_payload_preserved": True}}
    request = {"id": 4, "method": "tools/call", "params": {"name": TOOL, "arguments": arguments}}
    response = {"id": 4, "result": {"structuredContent": {"data": {
        "status": "PASS", "requested_action": "viewport", "canonical_action": "viewport",
        "phase": "before", "probe_name": SCOPE, "snapshot": {
            "row_count": 160, "visible_rows": [VISIBLE] if visible is None else visible, "selected_rows": selection,
        },
    }}}}
    recorder = Recorder("wpf", side)
    recorder.record(KEY, "Observed viewport", {"expected_selection": SELECTED, "receiver_error": receiver_error},
                    [Call(TOOL, arguments, request, response)])
    return recorder


@pytest.mark.parametrize("omits_selection", ["reference", "candidate", "both"])
def test_an_empty_result_on_either_peer_fails_selection_preservation(omits_selection):
    sides = [observation(side, [] if omits_selection in (side, "both") else [SELECTED])
             for side in ("reference", "candidate")]
    with pytest.raises(ValueError, match="selection underreported") as exc:
        compare_observations(sides[0], sides[1], (TOOL,))
    for side in ("reference", "candidate"):
        verdict = "error" if omits_selection in (side, "both") else "selected_rows"
        assert f"'{side}': {{'{verdict}'" in str(exc.value)


@pytest.mark.parametrize(("selection", "visible", "receiver_error", "error"), [
    ([VISIBLE], [VISIBLE], None, "independently selected row"),
    ([{**SELECTED, "derived": 0}], [VISIBLE], None, "independently selected row"),
    ([SELECTED], [VISIBLE, SELECTED], None, "apart from offscreen row 2"),
    ([SELECTED], [VISIBLE], "viewport read changed the decoy grid", "changed the decoy grid"),
])
def test_pass_requires_exact_selection_separate_from_unchanged_viewport(selection, visible, receiver_error, error):
    reference = observation("reference", [SELECTED])
    candidate = observation("candidate", selection, visible=visible, receiver_error=receiver_error)
    with pytest.raises(ValueError, match=error):
        compare_observations(reference, candidate, (TOOL,))


def test_exact_selection_reports_both_original_replies():
    reference = observation("reference", [SELECTED])
    candidate = observation("candidate", [SELECTED])
    result = compare_observations(reference, candidate, (TOOL,))[KEY][0]
    for peer, key in ((reference, "reference"), (candidate, "actual")):
        assert result[key]["facts"]["selected_rows"] == [SELECTED]
        assert result[key]["calls"] == peer.rows[KEY]["raw"]


@pytest.mark.parametrize(("offscreen", "mixed", "invalid"), [
    ([{**SELECTED, "index": None}], [VISIBLE, {**SELECTED, "index": None}], None),
    ([], [VISIBLE, {**SELECTED, "index": None}], KEY),
    ([{**SELECTED, "index": None}], [VISIBLE], MIXED_KEY),
    ([{**SELECTED, "index": None}], [VISIBLE, SELECTED], MIXED_KEY),
    ([{**SELECTED, "index": None}], [VISIBLE, {**SELECTED, "index": None, "derived": True}], MIXED_KEY),
])
def test_candidate_requires_both_viewport_replies_to_prove_selection(offscreen, mixed, invalid):
    recorder = observation("candidate", offscreen)
    recorder.rows[MIXED_KEY] = observation("candidate", mixed).rows[KEY]
    recorder.rows[MIXED_KEY]["facts"]["expected_visible_selection"] = VISIBLE
    if invalid is None:
        asyncio.run(verify_candidate(None, recorder))
        assert recorder.rows[KEY]["facts"]["selected_rows"] == offscreen
        assert recorder.rows[MIXED_KEY]["facts"]["selected_rows"] == mixed
    else:
        with pytest.raises(ValueError, match=rf"'{invalid}':"):
            asyncio.run(verify_candidate(None, recorder))


def detached_reply(action, **payload):
    arguments = {"action": action}
    request = {"id": 9, "method": "tools/call", "params": {"name": TOOL, "arguments": arguments}}
    response = {"id": 9, "result": {"structuredContent": {"data": {
        "requested_action": action, "canonical_action": action, **payload,
    }}}}
    return Call(TOOL, arguments, request, response)


@pytest.mark.parametrize("status,body,error", [
    ("BLOCKED", {"check": CONFIGURED_KEY_UNAVAILABLE}, None),
    ("PASS", {"snapshot": {"selected_rows": [{"index": None, "identity": "Virtual row 2", "derived": False}]}},
     "unexpected Grid result"),
    ("BLOCKED", {"check": CONFIGURED_KEY_UNAVAILABLE, "snapshot": {"selected_rows": []}}, "explicitly refuse"),
])
def test_detached_configured_identity_cannot_relabel_or_hide_selection(status, body, error):
    reply = detached_reply("viewport", status=status, **body)
    if error:
        with pytest.raises(ValueError, match=error):
            require_identity_refusal(reply, CONFIGURED_KEY_UNAVAILABLE)
    else:
        require_identity_refusal(reply, CONFIGURED_KEY_UNAVAILABLE)


@pytest.mark.parametrize("change", [{}, {"containerId": 71}, {"visibleInViewport": True}, {"containerMatchesItem": True}])
def test_detached_witness_requires_no_receiver_container_even_when_row_is_selected(change):
    row = {"rowIndex": 120, "orderId": "ORDER-0120", "containerId": None,
           "containerMatchesItem": False, "visibleInViewport": False, **change}
    sample = {"visibleIndices": [0, 1, 2, 3], "selectedOrderIds": ["ORDER-0002", "ORDER-0120"]}
    if change:
        with pytest.raises(ValueError, match="did not hold detached selected row"):
            require_detached_row(sample, row, 120)
    else:
        require_detached_row(sample, row, 120)


@pytest.mark.parametrize("case", ["replacement", "retained-extra", "wrong-reported-row", "refusal", "refusal-changed-receiver"])
def test_range_result_requires_independent_exact_effect_or_separate_unchanged_refusal(case):
    primary = {"name": "Virtual row 2", "orderId": "ORDER-0002", "automationId": "VirtualRow2"}
    before = {"rangeRows": [{}, primary], "selectedRowNames": ["Virtual row 2", "Virtual row 120"],
              "selectedOrderIds": ["ORDER-0002", "ORDER-0120"], "selectionChanges": 2}
    replaced = {**before, "selectedRowNames": ["Virtual row 2"], "selectedOrderIds": ["ORDER-0002"], "selectionChanges": 3}
    mutates = not case.startswith("refusal")
    if mutates:
        row = {"automation_id": "VirtualRow2", "row_index": 2, "selected": True,
               "cells": {"Name": primary["name"], "OrderId": primary["orderId"], "Note": "Note 2"}}
        if case == "wrong-reported-row":
            row["cells"]["OrderId"] = "ORDER-0120"
        reply = detached_reply("select_range", status="PASS", confirmed_selection=True, observed_selected_indices=[2],
                               selected_range={"start": 2, "end": 2}, selected_rows=[row])
    else:
        reply = detached_reply("select_range", status="BLOCKED", selection_mutated=False)
    after = before if case in ("retained-extra", "refusal") else replaced
    errors = {"retained-extra": "did not remove only the detached extra", "wrong-reported-row": "did not confirm the exact",
              "refusal-changed-receiver": "did not produce an unchanged pre-action refusal"}
    if case in errors:
        with pytest.raises(ValueError, match=errors[case]):
            require_range_effect(reply, {"before": before, "after": after}, mutates=mutates)
    else:
        require_range_effect(reply, {"before": before, "after": after}, mutates=mutates)
