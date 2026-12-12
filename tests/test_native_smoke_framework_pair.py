from copy import deepcopy

import pytest

from .native_smoke_framework_pair import check_samples, invoke_result


@pytest.fixture
def result():
    readback = {
        "name": "original-button-id",
        "kind": "ui.property",
        "path": "ui.property.original-button-id",
        "status": "PASS",
        "value": "PatternInvoke",
    }
    action = {
        "kind": "ui.invoke",
        "status": "PASS",
        "route": "invoke",
        "selector": {"automation_id": "PatternInvoke"},
        "input_policy": {"no_global_input": True},
        "input_classification": "APP_DISPATCH_SAFE",
        "operator_isolated": True,
        "physical_fallback_attempted": False,
        "result": {"method": "InvokePattern", "invoked": True, "automationId": "PatternInvoke"},
    }
    transition = {
        "id": "avalonia-invoke",
        "status": "PASS",
        "actions": [action],
        "probes": {"before": [readback], "after": [deepcopy(readback)]},
    }
    return {
        "status": "PASS",
        "cases": [{"id": "avalonia-invoke", "status": "PASS", "transitions": [transition]}],
        "cleanup": {"status": "PASS", "attempted": ["ui.disconnect"], "failures": []},
    }


@pytest.mark.parametrize("reference", [False, True])
def test_original_invoke_requires_the_independent_effect_and_provider_readback(result, reference):
    transition = result["cases"][0]["transitions"][0]
    if reference:
        transition["actions"][0].pop("kind")
    assert invoke_result("avalonia-invoke", result, 1, reference=reference) == {"status": "PASS"}
    with pytest.raises(ValueError, match="did not pass once"):
        invoke_result("avalonia-invoke", result, 0, reference=reference)
    transition["probes"]["after"][0]["value"] = "DecoyAction"
    with pytest.raises(ValueError, match="read the selected receiver"):
        invoke_result("avalonia-invoke", result, 1, reference=reference)


def test_released_refusal_is_distinct_from_a_completed_effect(result):
    case = result["cases"][0]
    transition = case["transitions"][0]
    action = transition["actions"][0]
    result["status"] = case["status"] = transition["status"] = action["status"] = "BLOCKED"
    action["reason"] = "selector not found"
    action["result"] = {"found": False}
    assert invoke_result("avalonia-invoke", result, 0, reference=True) == {
        "status": "BLOCKED",
        "reason": "selector not found",
    }
    with pytest.raises(ValueError, match="refusal crossed dispatch"):
        invoke_result("avalonia-invoke", result, 1, reference=True)


@pytest.fixture
def window_samples():
    marker = {"automationId": "ScopedMarker", "name": "Main marker", "controlType": "Text"}
    raw = {
        "schemaVersion": 1,
        "exitRequested": False,
        "pid": 71,
        "processStartTicks": "638690400000000000",
        "rootAutomationId": "ScopedRoot",
        "markerAutomationId": "ScopedMarker",
        "markerNames": {"main": "Main marker", "modal": "Modal marker", "popup": "Popup marker"},
        "phase": "main",
        "seq": 1,
        "windows": [
            {
                "role": "main",
                "title": "Discovery Main",
                "visible": True,
                "identityKind": "hwnd",
                "handle": "329001",
                "root": {"automationId": "ScopedRoot"},
                "marker": marker,
                "automationId": "MainWindow",
            }
        ],
        "markers": [{**marker, "windowRole": "main"}],
        "patternControls": {
            "invokeCount": 0,
            "replacementInvokeCount": 0,
            "buttonPointerCount": 0,
            "checked": False,
            "expanded": False,
            "value": 0,
            "selected": [],
            "checkedCount": 0,
            "uncheckedCount": 0,
            "expandedCount": 0,
            "collapsedCount": 0,
            "valueChangedCount": 0,
            "selectionChangedCount": 0,
            "edges": {"pointerDown": 0, "keyDown": 0},
        },
    }
    foreign = {
        "pid": 79,
        "processStartTicks": "638690300000000000",
        "handle": "329002",
        "seq": 1,
        "sampledSeq": 1,
        "role": "decoy",
        "title": "Discovery Decoy",
        "visible": True,
        "exitRequested": False,
        "events": {"activated": 0, "focus": 0, "key": 0, "mouse": 0, "invoke": 0},
        "childEvents": {"focus": 0, "mouse": 0},
    }
    changed = deepcopy(raw)
    changed["seq"] = 2
    changed["patternControls"]["invokeCount"] = 1
    return (
        {"nextRequest": 5, "monotonicNs": 100, "observation": raw},
        {"nextRequest": 9, "monotonicNs": 300, "observation": changed},
        {"nextRequest": 5, "monotonicNs": 200, "observation": foreign},
        {
            "nextRequest": 9,
            "monotonicNs": 400,
            "observation": {**deepcopy(foreign), "seq": 2, "sampledSeq": 2},
        },
        {"pid": 71, "birthTicks": "638690400000000000", "hwnd": "329001"},
        5,
        9,
    )


def test_receiver_bracket_rejects_duplicate_effects_or_input(window_samples):
    assert check_samples(*window_samples)[1] == 1
    state = window_samples[1]["observation"]["patternControls"]
    state["invokeCount"] = 2
    with pytest.raises(ValueError, match="unexpected handler count"):
        check_samples(*window_samples)
    state["invokeCount"] = 1
    state["edges"]["pointerDown"] = 1
    with pytest.raises(ValueError, match="pointer/key input"):
        check_samples(*window_samples)


def test_receiver_bracket_rejects_a_foreign_effect_or_replaced_lifetime(window_samples):
    foreign = window_samples[3]["observation"]
    foreign["events"]["invoke"] = 1
    with pytest.raises(ValueError, match="foreign window changed events"):
        check_samples(*window_samples)
    foreign["events"]["invoke"] = 0
    window_samples[1]["observation"]["processStartTicks"] = "638690500000000000"
    with pytest.raises(ValueError, match="changed the original window/lifetime"):
        check_samples(*window_samples)
