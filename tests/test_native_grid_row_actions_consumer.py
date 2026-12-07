import pytest

from .native_grid_row_actions_consumer import require_conflicting_row_refusal, require_primary_selection, witnessed


@pytest.mark.parametrize(("grid_update", "result_update", "error"), [
    ({}, {}, None),
    ({"selectedRowNames": ["Virtual row 0", "Virtual row 1", "Virtual row 2"]}, {}, "original grid"),
    ({"primarySelectedRowName": "Virtual row 2"}, {}, "original grid"),
    ({"gridInstance": 2}, {}, "original grid"),
    ({}, {"observed_selected_indices": [0, 1, 2]}, "public result"),
    ({}, {"confirmed_selection": False}, "public result"),
])
def test_replacement_requires_both_exact_receiver_selection_and_public_confirmation(grid_update, result_update, error):
    grid = {"gridInstance": 1, "selectedRowNames": ["Virtual row 0"], "primarySelectedRowName": "Virtual row 0"}
    result = {"confirmed_selection": True, "observed_selected_indices": [0], "selected_range": {"start": 0, "end": 0}}
    if error is None:
        require_primary_selection(grid, result, range(1))
    else:
        with pytest.raises(ValueError, match=error):
            require_primary_selection({**grid, **grid_update}, {**result, **result_update}, range(1))


@pytest.mark.parametrize("identity", ["Virtual row 2", "Virtual row 3", None])
def test_selection_witness_requires_public_identity_to_match_receiver(identity):
    grid = {"gridInstance": 1, "selectedRowNames": ["Virtual row 2"]}
    resolved = {"index": 2, "row_index": 2, "identity": identity}
    reply = {"resolved_row": resolved, "confirmed_selection": True}
    if identity == "Virtual row 2":
        assert witnessed(2, grid, reply, select=True) == resolved
    else:
        with pytest.raises(ValueError, match="different data row"):
            witnessed(2, grid, reply, select=True)


@pytest.mark.parametrize("after_rows", [
    [],
    [{"index": 4, "row_index": 120, "identity": "Replacement row 120"}],
    [{"index": 4, "row_index": 120, "identity": "Virtual row 120"}] * 2,
])
def test_visibility_witness_rejects_wrong_or_nonunique_confirmed_membership(after_rows):
    reply = {
        "resolved_row": {"index": 4, "row_index": 120, "identity": "Virtual row 120"},
        "viewport_delta": {"after": {"visible_rows": after_rows}},
    }
    with pytest.raises(ValueError, match="not unique in the confirmed viewport"):
        witnessed(120, {"gridInstance": 1, "selectedRowNames": ["Virtual row 2"]}, reply, select=False)


@pytest.mark.parametrize("overscan", [False, True])
def test_visibility_witness_rejects_realized_rows_outside_the_receiver_viewport(overscan):
    resolved = {"index": 1, "row_index": 120, "identity": "Virtual row 120"}
    rows = [resolved, {"index": 2, "row_index": 121, "identity": "Virtual row 121"}]
    if overscan:
        rows.insert(0, {"index": 0, "row_index": 119, "identity": "Virtual row 119"})
    reply = {"resolved_row": resolved, "viewport_delta": {"after": {
        "visible_rows": rows, "first_visible_index": rows[0]["row_index"], "last_visible_index": 121,
    }}}
    grid = {"gridInstance": 1, "selectedRowNames": [], "visibleIndices": [120, 121]}
    if overscan:
        with pytest.raises(ValueError, match="did not match the receiver viewport"):
            witnessed(120, grid, reply, select=False)
    else:
        assert witnessed(120, grid, reply, select=False) == resolved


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
