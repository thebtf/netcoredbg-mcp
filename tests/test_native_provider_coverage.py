import json

import pytest

from .native_provider_coverage import definitions, indexed_calls, request_coverage
from .native_replacement_verify import save


STAMP = {"card": "NCD-030", "platform": "windows-x64", "sourceSha": "a" * 40, "packageSha256": "b" * 64}


def exchange(i, args, reply=True):
    sent = {"id": i, "method": "tools/call", "params": {"name": "ui_property", "arguments": args}}
    received = {"id": i, "result": {"isError": True, "content": []}}
    return [{"direction": direction, "text": json.dumps(msg)} for direction, msg in
            (("sent", sent), ("received", received)) if reply or direction == "sent"]


def test_coverage_requires_identical_arguments_and_replies_from_both_installed_peers(tmp_path):
    tools = {"ui_property": {"property", "name", "xpath", "root_id"}}
    save(tmp_path / 'wpf-reference-wire.json', exchange(4, {"property": "Name"}) + exchange(5, {"name": "one"}) +
         exchange(6, {"xpath": "missing"}) + exchange(7, {"root_id": None}))
    save(tmp_path / 'wpf-candidate-wire.json', exchange(14, {"property": "Name"}) + exchange(15, {"name": "two"}) +
         exchange(16, {"xpath": "missing"}, reply=False) + exchange(17, {}))
    result = request_coverage(tmp_path, STAMP, tools)
    primary = result['cells']['wpf/primary']
    assert primary['pairedRequests'] == [{"tool": "ui_property", "arguments": {"property": "Name"}, "requestIds": [[4, 14]]}]
    assert primary['missingAnchors'] == ['tool:ui_property/name', 'tool:ui_property/root_id', 'tool:ui_property/xpath']
    assert primary['unanswered']['candidate'] == [16]
    assert result['cells']['wpf/fallback']['peers'] == []
    assert len(result['cells']['wpf/fallback']['missingAnchors']) == 5
    assert result['productStatus'] == 'NOT_QUALIFIED'  # A replied-to request can still be an error.


def test_a_different_card_or_duplicated_frame_cannot_supply_an_observation(tmp_path):
    with pytest.raises(ValueError, match='identified NCD-030'):
        request_coverage(tmp_path, {**STAMP, "card": "NCD-028"})
    frames = exchange(5, {})
    for duplicate in (frames[0], frames[1]):
        with pytest.raises(ValueError, match='duplicate'):
            indexed_calls([*frames, duplicate], {"ui_property"})


def test_missing_required_wire_distinguishes_validation_from_an_application_refusal():
    from .native_provider_argument_probe import cases, observations

    expected = cases()
    assert len(expected) == 8
    frames = []
    for number, (label, (field, params)) in enumerate(expected.items(), 1):
        assert field not in params["arguments"]
        structured = {"error": "Unsupported or invalid argument."}
        tool_error = label == "ui_set_value.value"
        error_text = "value: Field required" if tool_error else json.dumps(structured)
        sent = {"jsonrpc": "2.0", "id": number, "method": "tools/call", "params": params}
        result = {"jsonrpc": "2.0", "id": number, "result": {"isError": tool_error, "content": [{"type": "text", "text": error_text}]}}
        if not tool_error:
            result["result"]["structuredContent"] = structured
        frames += [{"direction": direction, "text": json.dumps(message)}
                   for direction, message in (("sent", sent), ("received", result))]
    rows = observations(frames, expected)
    assert rows["ui_set_value.value"]["channel"] == "tool-error" and rows["ui_set_value.value"]["namedField"]
    assert rows["ui_property.action"]["channel"] == "tool-body-error" and not rows["ui_property.action"]["namedField"]
    with pytest.raises(ValueError, match="correlated reply"):
        observations(frames[:-1], expected)
    with pytest.raises(ValueError, match="duplicated or invalid tool reply"):
        observations([*frames, frames[-1]], expected)


def test_released_validation_keeps_the_error_channel_without_copying_input_values():
    from .native_provider_argument_probe import require_released_validation

    label = "ui_select_items.indices"
    expected = {"channel": "tool-error", "wireKeys": ["content", "isError"], "namedField": True, "echoedInput": True}
    native = {**expected, "echoedInput": False}
    require_released_validation({"reference": {label: expected}, "candidate": {label: native}}, [label])
    for wrong in ({"echoedInput": True}, {"namedField": False}, {"wireKeys": ["content", "isError", "resultType"]}):
        with pytest.raises(ValueError, match="released argument-error channel and field"):
            require_released_validation({"reference": {label: expected}, "candidate": {label: {**native, **wrong}}}, [label])


def test_successful_action_cannot_count_as_a_missing_argument_refusal():
    from .native_provider_argument_probe import refusal

    reply = {"result": {"isError": False, "content": [{"type": "text", "text": json.dumps({"invoked": True})}]}}
    with pytest.raises(ValueError, match="incomplete request was not refused"):
        refusal(reply, "automation_id")


def test_inventory_uses_the_frozen_per_tool_denominator():
    tools = definitions()
    assert len(tools) == 9 and sum(1 + len(fields) for fields in tools.values()) == 41
