import pytest

from .native_virtualized_item_consumer import NAME, require_realization


def witness(row, *, grid=1, anchor=1, automation_id="VirtualRow120"):
    return {"gridInstance": grid, "anchor": {"containerId": anchor},
            "target": {"containerId": row, "automationId": automation_id}, "selectedRowNames": []}


@pytest.mark.parametrize(("before", "after", "lookup", "reason"), [
    (witness(2), witness(2), "VirtualRow120", "precondition"),
    (witness(None, anchor=None), witness(2), "VirtualRow120", "precondition"),
    (witness(None), witness(None), "VirtualRow120", "same owned grid"),
    (witness(None), witness(2, grid=2), "VirtualRow120", "same owned grid"),
    (witness(None), witness(2, automation_id="VirtualRow119"), "VirtualRow120", "real item"),
    (witness(None), witness(2), "VirtualRow119", "ordinary MCP lookup"),
])
def test_tool_success_cannot_substitute_for_same_row_receiver(before, after, lookup, reason):
    with pytest.raises(ValueError, match=reason):
        require_realization(before, after,
                            {"realized": True, "element_id": "VirtualRow120", "bounding_rect": None},
                            {"found": True, "name": NAME, "automationId": lookup})
