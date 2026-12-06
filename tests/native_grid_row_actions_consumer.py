"""Observe owned single-row selection and scrolling through installed MCP."""

from .native_grid_reads_consumer import action_body
from .native_replacement_verify import require
from .native_virtualized_item_consumer import GRID, PROFILE, GridOracle, grid_sample
from .native_window_discovery_consumer import DecoyOracle, Recorder, call, require_fresh_pair, wait_for_phase, witness_log
from .native_window_read_pair import run

TOOL = "ui_grid"


def witnessed(row, grid, reply, *, select):
    require(grid["gridInstance"] == 1, "the operation moved to a replacement grid")
    names = grid["selectedRowNames"]
    expected = f"Virtual row {row}"
    resolved = reply.get("resolved_row")
    require(isinstance(resolved, dict) and resolved.get("row_index") == row,
            "the public result resolved a different logical row")
    if select:
        require(reply.get("confirmed_selection") is True and names == [expected],
                "the original grid did not select the requested data row")
    else:
        delta = reply.get("viewport_delta")
        after = delta.get("after") if isinstance(delta, dict) else None
        rows = after.get("visible_rows") if isinstance(after, dict) else None
        require(isinstance(rows, list) and resolved.get("identity") == expected and
                [entry for entry in rows if isinstance(entry, dict) and entry.get("row_index") == row] == [resolved],
                "the requested data row is not unique in the confirmed viewport")
    return resolved


def require_conflicting_row_refusal(before, after, reply, requested):
    visibility = reply.get("ensure_visible_result")
    require(reply.get("action_skipped") is True and reply.get("requested") == requested and
            isinstance(visibility, dict) and visibility.get("status") == "BLOCKED" and
            visibility.get("reason") == "grid row is not visible after ensure_visible",
            "the conflicting request did not return a structured ensure-visible refusal")
    require(before == after, "the conflicting request moved the grid or changed selection")


async def journey(wire, fixture, oracle_dir, decoy_dir, framework, side):
    own, foreign = GridOracle(oracle_dir), DecoyOracle(decoy_dir)
    recorder = Recorder(framework, side)
    started = await call(wire, "start_debug", {"program": str(fixture), "cwd": str(fixture.parent),
        "env": {**PROFILE, "NATIVE_DISCOVERY_ORACLE_DIR": str(oracle_dir)}, "pre_build": False, "stop_at_entry": False})
    require(not started.error and started.body.get("success") is True, "installed client did not launch owned Grid")
    bound = await wait_for_phase(own, "main", required=("main",))
    state = await call(wire, "get_debug_state")
    require(not state.error and state.body.get("debuggeePid") == bound["pid"], "wrong debuggee")
    decoy = await foreign.bracket()
    witness_log(decoy_dir, "rows:foreign-before", decoy[1], next_request=wire.next_id)
    before = await own.sample(bound, wire, "rows:before")
    require(before["target"]["containerId"] is None and before["anchor"]["containerMatchesItem"] and
            before["selectedRowNames"] == [], "fixture did not begin with true offscreen rows and no selection")
    args = {"automation_id": GRID, "columns": ["Name"], "identity": {"column": "Name"},
            "max_scrolls": 64, "scroll_settle_ms": 20}
    picked = await call(wire, TOOL, {**args, "action": "select_row", "row_key": "Virtual row 2"})
    after_pick = await own.sample(bound, wire, "select-key:after")
    witnessed(2, after_pick, action_body(picked, "select_row", "select_row"), select=True)
    recorder.record(f"tool:{TOOL}", "One visible row was selected by the exact key", {"selected": after_pick["selectedRowNames"]}, [picked])

    shown = await call(wire, TOOL, {**args, "action": "ensure_visible", "row_index": 120})
    after_show = await own.sample(bound, wire, "ensure-visible:after")
    witnessed(120, after_show, action_body(shown, "ensure_visible", "ensure_visible"), select=False)
    require(after_show["target"]["visibleInViewport"] and after_show["target"]["containerMatchesItem"] and
            after_show["selectedRowNames"] == after_pick["selectedRowNames"] and
            after_show["selectionChanges"] == after_pick["selectionChanges"],
            "scrolling did not show row 120 or changed the selected row")
    require(after_pick["rangeRows"][1]["containerMatchesItem"] and after_show["rangeRows"][1]["containerId"] is None,
            "row 2 did not stay selected while its container was recycled")
    require(after_show["anchor"]["containerId"] is None, "row zero stayed realized; next operation would not prove offscreen selection")
    recorder.record("ui_grid/ensure-visible", "The actual offscreen row entered view without changing selection",
                    {"logicalRow": 120, "selection": after_show["selectedRowNames"]}, [shown])

    conflict_request = {"row_index": 0, "row_key": "Virtual row 120"}
    conflict = await call(wire, TOOL, {**args, **conflict_request, "action": "select_row", "ensure_visible": True})
    after_conflict = await own.sample(bound, wire, "select-conflict:after")
    conflict_result = action_body(conflict, "select_row", "select_row", status="BLOCKED")
    require_conflicting_row_refusal(after_show, after_conflict, conflict_result, conflict_request)
    recorder.record("ui_grid/conflicting-row-selection", "The visible key did not substitute for the offscreen index",
                    {"requested": conflict_request, "selection": after_conflict["selectedRowNames"]}, [conflict])

    combined = await call(wire, TOOL, {**args, "action": "select_row", "row_index": 0, "ensure_visible": True})
    final = await own.sample(bound, wire, "select-offscreen:after")
    end_decoy = await foreign.bracket()
    witness_log(decoy_dir, "rows:foreign-after", end_decoy[1], next_request=wire.next_id)
    require_fresh_pair(decoy, end_decoy, bound)
    require(grid_sample(end_decoy[1]) == grid_sample(decoy[1]), "another Grid moved or changed selection")
    combined_result = action_body(combined, "select_row", "select_row")
    witnessed(0, final, combined_result, select=True)
    visibility = combined_result.get("ensure_visible_result", {})
    require(final["anchor"]["containerMatchesItem"] and final["anchor"]["visibleInViewport"] and
            final["selectionChanges"] == after_conflict["selectionChanges"] + 1 and visibility.get("status") == "PASS",
            "index-only selection did not show and select the exact offscreen row once")
    witnessed(0, final, visibility, select=False)
    recorder.record("ui_grid/offscreen-selection", "The index-only request scrolled to row zero and selected it once",
                    {"selected": final["selectedRowNames"], "logicalRow": 0}, [combined])
    return recorder


if __name__ == "__main__":
    run("NCD-034", (TOOL,), journey, profiles=("primary",), scope="grid-row-actions", decoy_environment=PROFILE)
