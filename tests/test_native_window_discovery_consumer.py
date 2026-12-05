import copy
import json
from pathlib import Path

import pytest

from .native_window_discovery_consumer import (
    MARKER_ID,
    MARKERS,
    NESTED_REASON,
    ROLES,
    TITLES,
    Call,
    ObservationError,
    Oracle,
    Recorder,
    compare_facts,
    find_facts,
    nested_selector,
    query_facts,
    wait_facts,
)

DIALOGS = {"modal": "DiscoveryModalWindow", "popup": "DiscoveryPopupWindow"}


def test_oracle_publishes_one_sequence_after_previous_snapshot_unlocks(tmp_path, monkeypatch):
    destination = tmp_path / "command.json"
    destination.write_bytes(b'{"seq":1,"action":"open-popup"}')
    original_replace = Path.replace
    blocked = True

    def replace_once(source, target):
        nonlocal blocked
        if blocked:
            blocked = False
            collision = PermissionError("command snapshot still open")
            collision.winerror = 5
            raise collision
        return original_replace(source, target)

    monkeypatch.setattr(Path, "replace", replace_once)
    oracle = Oracle(tmp_path)
    oracle.sequence = 1
    sequence = oracle.send("close-child")
    assert json.loads(destination.read_bytes()) == {"seq": sequence, "action": "close-child"}
    assert sequence == 2


def result(name, envelope, *, text_only=False):
    content = (
        {"content": [{"type": "text", "text": json.dumps(envelope)}]}
        if text_only
        else {"structuredContent": envelope}
    )
    request = {
        "jsonrpc": "2.0",
        "id": 8,
        "method": "tools/call",
        "params": {"name": name, "arguments": {}},
    }
    return Call(name, {}, request, {"jsonrpc": "2.0", "id": 8, "result": content})


def stub(name="ui_get_window_tree", identity=1):
    request = {"jsonrpc": "2.0", "id": identity, "method": "tools/call", "params": {"name": name}}
    response = {"jsonrpc": "2.0", "id": identity, "result": {"structuredContent": {"count": 1}}}
    return Call(name, {}, request, response)


def refusal_frames():
    calls = []
    for identity, selector in enumerate(
        [
            {"name": TITLES["modal"]},
            {"automation_id": DIALOGS["modal"]},
            {"name": TITLES["popup"]},
            {"automation_id": DIALOGS["popup"]},
        ],
        1,
    ):
        error = nested_selector(selector)
        calls.append(
            {
                "selector": selector,
                "request": {
                    "jsonrpc": "2.0",
                    "id": identity,
                    "method": "tools/call",
                    "params": {"name": "ui_switch_window", "arguments": selector},
                },
                "response": {
                    "jsonrpc": "2.0",
                    "id": identity,
                    "result": {"content": [{"type": "text", "text": json.dumps({"error": error})}]},
                },
                "error": error,
            }
        )
    return calls


def refusal():
    return {
        "calls": refusal_frames(),
        "roots": [TITLES["main"]],
        "nestedMarkers": {
            role: {"automationId": MARKER_ID, "name": MARKERS[role]}
            for role in ("modal", "popup")
        },
        "dialogs": dict(DIALOGS),
        "fixture": {
            "count": len(ROLES),
            "distinctWindows": True,
            "windows": {
                role: {"hwnd": str(900 + index), "title": TITLES[role], "marker": MARKERS[role]}
                for index, role in enumerate(ROLES)
            },
        },
    }


def live_windows():
    return {
        "count": len(ROLES),
        "distinctWindows": True,
        "titles": sorted(TITLES.values()),
        "markers": sorted(MARKERS.values()),
    }


def addressing():
    """The reference's real refused nesting and a working candidate's answer."""
    reference = {
        "liveWindows": live_windows(),
        "roots": [TITLES["main"]],
        "markers": {},
        "reads": [],
        "selectedReads": {},
        "switches": {"main": TITLES["main"]},
        "escalation": [1, 1, 1],
        "nestedDialogs": dict(DIALOGS),
        "refusal": refusal(),
    }
    actual = {
        "liveWindows": live_windows(),
        "roots": sorted(TITLES.values()),
        "markers": dict(MARKERS),
        "reads": [
            {"window": TITLES["modal"], "name": MARKERS["modal"]},
            {"window": TITLES["popup"], "name": MARKERS["popup"]},
            {"window": TITLES["main"], "name": MARKERS["main"]},
        ],
        "selectedReads": {role: {"query": MARKERS[role], "wait": MARKERS[role]} for role in ("modal", "popup")},
        "switches": dict(TITLES),
        "escalation": [1, 2, 3],
        "nestedDialogs": {},
        "refusal": None,
    }
    return reference, actual


def closure():
    shared = {
        "absent_element": {"found": False},
        "absent_wait": {"wrapped": True, "elementFound": False, "bounded": True},
        "empty_find_rejected": True,
        "empty_switch_rejected": True,
        "bad_field": {"status": "FAIL", "invalid": ["bogusDiscoveryField"]},
        "invalid_xpath_rejected": True,
        "lower_timeout_clamped": {"requested": 0.1, "clamped": 0.5},
        "key": "Enter",
        "key_recipient_was_modal": True,
        "capture": "wpf-hwndsource-hook",
        "decoy_marker": "Decoy marker",
        "decoy_event_deltas": {"activated": 0, "focus": 0},
    }
    reference = {
        **shared,
        "popup": {"selected": None, "marker": None, "nested": True},
        "stale": {"observed": False, "reason": NESTED_REASON},
        "reopened": {"observed": False, "reason": NESTED_REASON},
        "refusal": refusal(),
    }
    actual = {
        **shared,
        "popup": {"selected": TITLES["popup"], "marker": MARKERS["popup"], "nested": False},
        "stale": {"observed": True, "refused": True, "found": None, "readName": None},
        "reopened": {"observed": True, "switch": TITLES["popup"], "marker": MARKERS["popup"]},
        "refusal": None,
    }
    return reference, actual


@pytest.mark.parametrize("text_only", [True, False])
def test_wait_distinguishes_wrapped_missing_element_from_timeout(text_only):
    miss = result(
        "ui_wait_for",
        {"state": "running", "data": {"found": True, "elapsed": 0, "element": {"found": False}}},
        text_only=text_only,
    )
    timeout = result(
        "ui_wait_for",
        {"state": "running", "error": "Element not found within 0.5s. Last error: bad XPath"},
        text_only=text_only,
    )
    assert wait_facts(miss) == {
        "wrapped": True,
        "elementFound": False,
        "elementName": None,
        "bounded": True,
    }
    assert wait_facts(timeout) == {"wrapped": False, "reason": timeout.error}


def test_invalid_query_fields_are_data_and_not_a_transport_or_tool_error():
    invalid = result(
        "ui_query",
        {"data": {"status": "FAIL", "reason": "unknown UI fields", "invalid_fields": ["bad"]}},
    )
    assert invalid.error is None
    assert query_facts(invalid) == {
        "status": "FAIL",
        "reason": "unknown UI fields",
        "invalid": ["bad"],
    }


def test_comparison_rejects_same_id_read_from_the_wrong_window():
    recorders = []
    for side, name in (("reference", "Modal marker"), ("candidate", "Main marker")):
        call = result(
            "ui_find_element",
            {
                "data": {
                    "found": True,
                    "automationId": "ScopedMarker",
                    "name": name,
                    "controlType": "Text",
                }
            },
        )
        record = Recorder("wpf", side)
        record.record("tool:ui_find_element", "Scoped lookup", find_facts(call), [call])
        recorders.append(record)
    with pytest.raises(ObservationError, match="Modal marker.*Main marker"):
        recorders[0].merge(recorders[1], ["tool:ui_find_element"])


def test_retained_nesting_is_accepted_once_against_a_working_candidate():
    reference, actual = addressing()
    compare_facts("AC-028-1", reference, actual)
    reference, actual = closure()
    compare_facts("AC-028-2", reference, actual)


@pytest.mark.parametrize("refused,found,name,valid", [
    (True, None, None, True), (False, False, None, True), (False, None, None, False),
    (True, True, None, False), (False, True, "Main marker", False),
])
def test_stale_lookup_needs_a_real_miss_or_refusal(refused, found, name, valid):
    reference, actual = closure()
    actual["stale"] = {"observed": True, "refused": refused, "found": found, "readName": name}
    if valid:
        compare_facts("AC-028-2", reference, actual)
    else:
        with pytest.raises(ObservationError, match="stale lookup"):
            compare_facts("AC-028-2", reference, actual)


def test_candidate_reproducing_the_nesting_is_rejected():
    reference, _ = addressing()
    with pytest.raises(ObservationError, match="refusal"):
        compare_facts("AC-028-1", reference, copy.deepcopy(reference))
    reference, _ = closure()
    with pytest.raises(ObservationError, match="refusal"):
        compare_facts("AC-028-2", reference, copy.deepcopy(reference))


def test_candidate_reading_another_windows_marker_is_rejected():
    reference, actual = addressing()
    actual["reads"][1] = {"window": TITLES["popup"], "name": MARKERS["main"]}
    with pytest.raises(ObservationError, match="own marker"):
        compare_facts("AC-028-1", reference, actual)


@pytest.mark.parametrize("method", ["query", "wait"])
def test_post_switch_read_from_main_does_not_qualify_the_popup(method):
    reference, actual = addressing()
    actual["selectedReads"]["popup"][method] = MARKERS["main"]
    with pytest.raises(ObservationError, match="own marker"):
        compare_facts("AC-028-1", reference, actual)


def test_candidate_claiming_a_dialog_selection_it_did_not_read_is_rejected():
    reference, actual = addressing()
    actual["markers"] = {"main": MARKERS["main"]}
    with pytest.raises(ObservationError, match="own marker"):
        compare_facts("AC-028-1", reference, actual)


def test_altered_reference_refusal_text_is_rejected():
    reference, actual = addressing()
    reference["refusal"]["calls"][0]["error"] = "Element not found"
    with pytest.raises(ObservationError, match="unexpected retained refusal"):
        compare_facts("AC-028-1", reference, actual)


def test_reference_claiming_a_successful_dialog_selection_is_rejected():
    reference, actual = addressing()
    reference["switches"]["modal"] = TITLES["modal"]
    with pytest.raises(ObservationError, match="selection it could not make"):
        compare_facts("AC-028-1", reference, actual)


def test_retained_nesting_is_not_comparable_in_the_fallback_cell():
    reference, actual = addressing()
    restored = Recorder("wpf", "candidate", "restored")
    restored.record("AC-028-1", "working", actual, [stub()])
    frozen = Recorder("wpf", "reference", "primary")
    frozen.record("AC-028-1", "nested dialog refused", reference, [stub()])
    frozen.merge(restored, ["AC-028-1"])
    fallback = Recorder("wpf", "candidate", "fallback")
    fallback.record("AC-028-1", "working", actual, [stub()])
    with pytest.raises(ObservationError, match="only comparable between"):
        frozen.merge(fallback, ["AC-028-1"])


def test_fallback_facts_without_the_retained_record_stay_strict():
    reference, _ = addressing()
    strict = {key: value for key, value in reference.items() if key != "refusal"}
    with pytest.raises(ObservationError, match="observed facts differ"):
        compare_facts("AC-028-1", strict, {**strict, "roots": sorted(TITLES.values())})
