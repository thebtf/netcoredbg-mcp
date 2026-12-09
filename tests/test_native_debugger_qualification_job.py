import hashlib

import pytest

from . import native_debugger_qualification_evidence as proof
from . import native_debugger_qualification_job as job
from . import native_inspection_qualification as inspection
from . import native_instrumentation_qualification as instrumentation
from . import native_lifecycle_qualification as lifecycle
from . import native_output_qualification as output
from . import native_source_qualification as source
from . import native_value_qualification as values


def test_planned_observers_cover_all_released_non_ui_non_smoke_tools_once():
    families = (
        lifecycle.TOOL_SCOPES,
        inspection.ANCHORS,
        instrumentation.TOOLS,
        values.ANCHORS,
        source.ALL_TOOLS,
        output.PROFILES,
    )
    owned = [tool for family in families for tool in family]
    required = {
        anchor.removeprefix("tool:").partition("/")[0]
        for anchor in proof.required_profiles()
        if anchor.startswith("tool:")
    }
    assert len(owned) == len(set(owned)) == 66
    assert set(owned) == required


def test_duplicate_tool_owners_are_refused_before_a_receipt_is_possible():
    rows = {"get_debug_state": [{"id": "tool:get_debug_state"}]}
    with pytest.raises(ValueError, match="same tool"):
        job.build_groups((rows, rows), {}, {}, {})


def test_retained_controlled_evidence_requires_each_original_member_byte(tmp_path):
    (tmp_path / "controlled-restart").mkdir()
    for name in job.CONTROLLED_ORIGINALS:
        (tmp_path / name).write_bytes(name.encode())
    assert job.controlled_originals(tmp_path) == {
        name: hashlib.sha256(name.encode()).hexdigest() for name in job.CONTROLLED_ORIGINALS
    }
    timeline = tmp_path / "controlled-restart/timeline.json"
    timeline.unlink()
    with pytest.raises(ValueError, match="Missing.*timeline"):
        job.controlled_originals(tmp_path)


def test_controlled_original_digests_survive_nonempty_tool_group_assembly():
    original = dict.fromkeys(job.CONTROLLED_ORIGINALS, "a" * 64)
    tool_rows = {"get_debug_state": [{"id": "tool:get_debug_state"}]}
    sides = {"request": {"id": 10}, "reference": {"r": 1}, "actual": {"r": 2}}
    protocol = {"renders": {}, "protocol": {"negotiation": sides},
                "stockOwnership": {**sides, "originals": {"raw/stock.json": "b" * 64}}}
    race = {"evaluation": {"requestId": 2, "kind": "uncertain"}, "restart": {"requestId": 3},
            "stop": {"requestId": 4, "kind": "cancelled"}, "subscriptionId": 1, "sequences": {}}
    records = job.build_groups((tool_rows,), protocol, race, original)
    assert records["acceptance"][1]["actual"]["controlledOriginals"] == original


def test_matching_resource_render_cannot_replace_active_receiver_replay():
    anchor = "resource:debug://state"
    render = {"7": {"request": {"id": 7}, "response": {"id": 7}}}
    protocol = {
        "renders": {anchor: {"candidate": render, "reference": render}},
        "protocol": {},
        "runtimePrompts": {},
    }
    with pytest.raises(ValueError, match="Missing active resource replay"):
        job.protocol_profiles(protocol)
