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
    return resolved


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
    require(after_show["target"]["containerMatchesItem"] and after_show["selectedRowNames"] == after_pick["selectedRowNames"],
            "scrolling did not materialize row 120 or changed the selected row")
    require(after_show["anchor"]["containerId"] is None, "row zero stayed realized; next operation would not prove offscreen selection")
    recorder.record("ui_grid/ensure-visible", "The actual offscreen row entered view without changing selection",
                    {"logicalRow": 120, "selection": after_show["selectedRowNames"]}, [shown])

    combined = await call(wire, TOOL, {**args, "action": "select_row", "row_index": 0,
                                      "row_key": "Virtual row 120", "ensure_visible": True})
    final = await own.sample(bound, wire, "select-offscreen:after")
    end_decoy = await foreign.bracket()
    witness_log(decoy_dir, "rows:foreign-after", end_decoy[1], next_request=wire.next_id)
    require_fresh_pair(decoy, end_decoy, bound)
    require(grid_sample(end_decoy[1]) == grid_sample(decoy[1]), "another Grid moved or changed selection")
    combined_result = action_body(combined, "select_row", "select_row")
    witnessed(0, final, combined_result, select=True)
    require(final["anchor"]["containerMatchesItem"] and combined_result.get("ensure_visible_result", {}).get("status") == "PASS",
            "confirmed selection is missing the actual ensure-visible result")
    recorder.record("ui_grid/offscreen-selection", "The logical index won over the conflicting row key after scrolling",
                    {"selected": final["selectedRowNames"], "logicalRow": 0}, [combined])
    return recorder


if __name__ == "__main__":
    run("NCD-034", (TOOL,), journey, profiles=("primary",), scope="grid-row-actions", decoy_environment=PROFILE)
