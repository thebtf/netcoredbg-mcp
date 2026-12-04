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


def test_inventory_uses_the_frozen_per_tool_denominator():
    tools = definitions()
    assert len(tools) == 9 and sum(1 + len(fields) for fields in tools.values()) == 41
