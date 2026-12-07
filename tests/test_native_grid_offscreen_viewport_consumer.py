import asyncio

import pytest

from .native_grid_offscreen_viewport_consumer import KEY, MIXED_KEY, SCOPE, TOOL, compare_observations, verify_candidate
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
