import pytest

from .native_grid_row_actions_consumer import require_conflicting_row_refusal


@pytest.mark.parametrize(("grid_change", "reply_change", "error"), [
    ({}, {}, None),
    ({"selectionChanges": 2}, {}, "moved the grid or changed selection"),
    ({"selectedRowNames": ["Virtual row 120"]}, {}, "moved the grid or changed selection"),
    ({"target": {"containerId": None}}, {}, "moved the grid or changed selection"),
    ({}, {"action_skipped": False}, "structured ensure-visible refusal"),
    ({}, {"ensure_visible_result": {"status": "PASS"}}, "structured ensure-visible refusal"),
])
def test_conflicting_row_request_requires_a_structured_skip_and_unchanged_receiver(grid_change, reply_change, error):
    before = {"gridInstance": 1, "selectionChanges": 1, "selectedRowNames": ["Virtual row 2"],
              "target": {"containerId": 3}}
    requested = {"row_index": 0, "row_key": "Virtual row 120"}
    reply = {
        "requested": requested,
        "action_skipped": True,
        "ensure_visible_result": {"status": "BLOCKED", "reason": "grid row is not visible after ensure_visible"},
    }
    after = {**before, **grid_change}
    result = {**reply, **reply_change}
    if error is None:
        require_conflicting_row_refusal(before, after, result, requested)
    else:
        with pytest.raises(ValueError, match=error):
            require_conflicting_row_refusal(before, after, result, requested)
