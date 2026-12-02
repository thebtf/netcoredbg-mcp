import json

import pytest

from .native_window_discovery_consumer import (
    Call,
    ObservationError,
    Recorder,
    find_facts,
    query_facts,
    wait_facts,
)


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
