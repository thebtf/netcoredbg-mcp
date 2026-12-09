from copy import deepcopy

import pytest

from .native_grid_write_fences_consumer import RANGE, VIEWPORT, require_interrupted_range, require_viewport
from .native_window_discovery_consumer import Call


def row(index):
    return {"rowIndex": index, "name": f"Virtual row {index}", "orderId": f"ORDER-{index:04}",
            "automationId": f"VirtualRow{index}", "containerMatchesItem": True, "visibleInViewport": True}


@pytest.fixture
def selected_grid():
    return {"gridInstance": 1, "rowCount": 160, "rangeRows": [row(1), row(2)], "writeFenceRow": row(3),
            "visibleIndices": [0, 1, 2, 3, 4], "visibleOrderIds": [f"ORDER-{index:04}" for index in range(5)],
            "selectedRowNames": ["Virtual row 2"], "primarySelectedRowName": "Virtual row 2", "selectionChanges": 1,
            "primarySelectedOrderId": "ORDER-0002", "selectedOrderIds": ["ORDER-0002"],
            "writeFenceReplacementApplied": False, "writeFenceEvents": [
                {"kind": "SelectionChanged", "added": ["Virtual row 2"], "removed": [], "selected": ["Virtual row 2"]},
            ]}


def call(args, content):
    return Call("ui_grid", args, {}, {"result": {"structuredContent": content}})


@pytest.mark.parametrize("fault", [None, "wrong-row", "omitted-visible-row", "wrong-selection", "different-receiver-epoch"])
def test_viewport_checks_current_rows_and_selection_not_a_pass_token(selected_grid, fault):
    after = deepcopy(selected_grid)
    snapshot = {"row_count": 160, "first_visible_index": 0, "last_visible_index": 4,
                "identity_strategy": {"kind": "configured_column", "column": "OrderId"},
                "visible_rows": [{"index": index, "identity": f"ORDER-{index:04}", "derived": False} for index in range(5)],
                "selected_rows": [{"index": 2, "identity": "ORDER-0002", "derived": False}]}
    if fault == "wrong-row":
        snapshot["visible_rows"][4]["identity"] = "ORDER-0005"
    if fault == "omitted-visible-row":
        snapshot["visible_rows"].pop(0)
    if fault == "wrong-selection":
        snapshot["selected_rows"] = []
    if fault == "different-receiver-epoch":
        after["visibleIndices"] = [1, 2, 3, 4, 5]
    reply = call(VIEWPORT, {"data": {"status": "PASS", "requested_action": "viewport", "canonical_action": "viewport",
                 "phase": "before", "probe_name": "grid-write-fences", "snapshot": snapshot}})
    if fault is None:
        require_viewport(reply, selected_grid, after)
    else:
        with pytest.raises(ValueError, match="viewport"):
            require_viewport(reply, selected_grid, after)


@pytest.mark.parametrize(("fault", "reason"), [
    (None, None), ("success", "unconfirmed partial action"), ("pre-action-block", "unconfirmed partial action"),
    ("nothing-happened", "first Select"), ("wrong-order", "first Select"), ("added-then-restored", "no later selection event"),
    ("changed-next-receiver", "beyond the first selection"), ("unfinished-replacement", "beyond the first selection"),
])
def test_range_needs_real_partial_effect_and_no_next_add(selected_grid, fault, reason):
    after = deepcopy(selected_grid)
    after.update(selectionChanges=2, selectedRowNames=["Virtual row 1"], primarySelectedRowName="Virtual row 1",
                 primarySelectedOrderId="ORDER-0001", selectedOrderIds=["ORDER-0001"], writeFenceReplacementApplied=True)
    after["writeFenceRow"].update(name="Virtual row 3 replacement", automationId="VirtualRow3Replacement")
    events = after["writeFenceEvents"]
    events.extend([
        {"kind": "SelectionChanged", "added": ["Virtual row 1"], "removed": ["Virtual row 2"], "selected": ["Virtual row 1"]},
        {"kind": "Replace", "index": 3, "old": "Virtual row 3", "new": "Virtual row 3 replacement"},
    ])
    result = {"state": "running", "error": "The grid selection may have changed. Its exact result was not confirmed; "
                                         "do not automatically retry. Inspect the original grid."}
    if fault in ("success", "pre-action-block"):
        result = {"state": "running", "data": {"status": "PASS" if fault == "success" else "BLOCKED"}}
    if fault == "nothing-happened":
        after = selected_grid
    if fault == "wrong-order":
        events[1], events[2] = events[2], events[1]
    if fault == "added-then-restored":
        events.extend([
            {"kind": "SelectionChanged", "added": ["Virtual row 2"], "removed": [], "selected": ["Virtual row 1", "Virtual row 2"]},
            {"kind": "SelectionChanged", "added": [], "removed": ["Virtual row 2"], "selected": ["Virtual row 1"]},
        ])
    if fault == "changed-next-receiver":
        after["rangeRows"][1]["automationId"] = "DifferentRow2"
    if fault == "unfinished-replacement":
        after["writeFenceReplacementApplied"] = False
    reply = call(RANGE, result)
    if reason is None:
        require_interrupted_range(reply, selected_grid, after)
    else:
        with pytest.raises(ValueError, match=reason):
            require_interrupted_range(reply, selected_grid, after)
