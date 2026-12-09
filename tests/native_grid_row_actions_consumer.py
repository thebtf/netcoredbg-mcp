"""Observe owned single-row selection and scrolling through installed MCP."""

import argparse
import asyncio
import json
from time import monotonic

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
    require(resolved.get("identity") == expected, "the public result resolved a different data row")
    if select:
        require(reply.get("confirmed_selection") is True and names == [expected],
                "the original grid did not select the requested data row")
    else:
        delta = reply.get("viewport_delta")
        after = delta.get("after") if isinstance(delta, dict) else None
        rows = after.get("visible_rows") if isinstance(after, dict) else None
        require(isinstance(rows, list) and
                [entry for entry in rows if isinstance(entry, dict) and entry.get("row_index") == row] == [resolved],
                "the requested data row is not unique in the confirmed viewport")
        if "visibleIndices" in grid:
            indices = grid["visibleIndices"]
            require([entry["row_index"] for entry in rows] == indices and
                    (after.get("first_visible_index"), after.get("last_visible_index")) == (indices[0], indices[-1]),
                    "the public viewport did not match the receiver viewport")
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


async def review_regressions(wire, fixture, oracle_dir, decoy_dir, framework, side):
    wire.response_timeout = 120
    own, foreign = GridOracle(oracle_dir), DecoyOracle(decoy_dir)
    recorder = Recorder(framework, side)
    started = await call(wire, "start_debug", {"program": str(fixture), "cwd": str(fixture.parent),
        "env": {**PROFILE, "NATIVE_DISCOVERY_ORACLE_DIR": str(oracle_dir),
                "NATIVE_DISCOVERY_GRID_LARGE_EVIDENCE": "1", "NATIVE_DISCOVERY_GRID_VIEWPORT_WITNESS": "1"},
        "pre_build": False, "stop_at_entry": False})
    require(not started.error and started.body.get("success") is True, "installed client did not launch owned Grid")
    bound = await wait_for_phase(own, "main", required=("main",))
    decoy = await foreign.bracket()
    witness_log(decoy_dir, "review:foreign-before", decoy[1], next_request=wire.next_id)
    before = await own.sample(bound, wire, "review:before")
    require(before["selectedRowNames"] == [] and before["target"]["containerId"] is None,
            "the owned grid was already selected or scrolled")

    args = {"automation_id": GRID, "columns": ["Name", "Note"]}
    selection = await call(wire, TOOL, {**args, "action": "select_range", "start_index": 0, "end_index": 2})
    after_range = await own.sample(bound, wire, "review:range-confirmed")
    actual = action_body(selection, "select_range", "select_range")
    names = [f"Virtual row {index}" for index in range(3)]
    require(after_range["selectedRowNames"] == names and actual.get("confirmed_selection") is True and
            actual.get("observed_selected_indices") == [0, 1, 2], "the receiver or result did not confirm the full selection")
    require(len(json.dumps(actual).encode("utf-8")) > 65_536, "confirmed evidence did not cross the old frame bound")
    rows = actual["selected_rows"]
    require(actual.get("selected_range") == {"start": 0, "end": 2} and len(rows) == len(names),
            "the public result did not return the full selected range")
    for index, row in enumerate(rows):
        note = (f"Item: {names[index]}, Column Display Index: 1" if index == 0 else
                f"Row {index}: " + chr(ord("a") + index) * 18_000)
        values = [cell["text"] for cell in row["cell_values"] if cell["column"] == "Note"]
        require(row["cells"].get("Name") == names[index] and (row["cells"].get("Note"), values) == (note, [note]),
                "cell data or its released alias was altered")
    recorder.record(f"tool:{TOOL}", "A response above 64 KiB confirmed the receiver's exact selection", {"indices": [0, 1, 2]}, [selection])

    scroller = {"automation_id": GRID, "columns": ["Name"], "identity": {"column": "Name"},
                "max_scrolls": 40, "scroll_settle_ms": 2000}
    started_at = monotonic()
    shown = await call(wire, TOOL, {**scroller, "action": "ensure_visible", "row_index": 120})
    elapsed = monotonic() - started_at
    after_show = await own.sample(bound, wire, "review:long-visible")
    require(elapsed > 15, "the viewport operation did not exercise the former tool deadline")
    visibility = action_body(shown, "ensure_visible", "ensure_visible")
    witnessed(120, after_show, visibility, select=False)
    require(any(attempt.get("scroll_step", 0) >= 8 for attempt in visibility["attempts"]),
            "the request did not exercise eight viewport moves")
    require(after_show["target"]["visibleInViewport"] and after_show["selectedRowNames"] == names,
            "long scroll did not reach the owned row or changed selection")
    recorder.record("ui_grid/long-visibility", "A bounded viewport request completed beyond the former deadline", {"row": 120}, [shown])

    # With no scan steps, the direct rewind is the only move before selection of the visible anchor.
    pending = await wire.begin("tools/call", {"name": TOOL, "arguments": {**scroller, "action": "select_row",
        "row_index": 0, "ensure_visible": True, "max_scrolls": 0}})
    async with asyncio.timeout(10):
        while True:
            held = await own.sample(bound, wire, "review:waiting-for-held-scroll")
            if held["anchor"]["visibleInViewport"]:
                break
        require(held["selectionChanges"] == after_show["selectionChanges"] and held["selectedRowNames"] == names,
                "the rewind was not observed while selection was still pending")
        await wire.abandon(pending, "owned viewport rewind observed before selection")
        await asyncio.sleep(2 * scroller["scroll_settle_ms"] / 1000)
        follow_up = await call(wire, TOOL, {"automation_id": GRID, "action": "selected_rows", "columns": ["Name"]})
    after_cancel = await own.sample(bound, wire, "review:after-cancel")
    action_body(follow_up, "selected_rows", "selected_rows")
    require(after_cancel["selectedRowNames"] == names and after_cancel["visibleIndices"] == held["visibleIndices"] and
            after_cancel["selectionChanges"] == after_show["selectionChanges"],
            "held cancellation dispatched selection or left the helper slot occupied")
    selected = await call(wire, TOOL, {**args, "action": "select_row", "row_key": names[0]})
    after_select = await own.sample(bound, wire, "review:confirmed-single")
    witnessed(0, after_select, action_body(selected, "select_row", "select_row"), select=True)
    recorder.record("ui_grid/confirmed-single", "The owned Grid selected the rebound row by key", {"row": 0}, [selected])
    end_decoy = await foreign.bracket()
    witness_log(decoy_dir, "review:foreign-after", end_decoy[1], next_request=wire.next_id)
    require_fresh_pair(decoy, end_decoy, bound)
    require(grid_sample(decoy[1]) == grid_sample(end_decoy[1]), "the foreign grid changed")
    recorder.record("ui_grid/held-cancellation", "A canceled held viewport request did not change selection", {"requestId": pending}, [follow_up])
    return recorder


def require_primary_selection(grid, result, indices):
    indices = list(indices)
    names = [f"Virtual row {index}" for index in indices]
    require(grid["gridInstance"] == 1 and grid["selectedRowNames"] == names and
            grid["primarySelectedRowName"] == names[0], "the original grid did not hold the exact primary selection")
    require(result.get("confirmed_selection") is True and result.get("observed_selected_indices") == indices and
            result.get("selected_range") == {"start": indices[0], "end": indices[-1]},
            "the public result did not confirm the exact selection")


async def primary_replacement(wire, fixture, oracle_dir, decoy_dir, framework, side):
    own, foreign = GridOracle(oracle_dir), DecoyOracle(decoy_dir)
    recorder = Recorder(framework, side)
    started = await call(wire, "start_debug", {"program": str(fixture), "cwd": str(fixture.parent),
        "env": {**PROFILE, "NATIVE_DISCOVERY_ORACLE_DIR": str(oracle_dir), "NATIVE_DISCOVERY_GRID_VIEWPORT_WITNESS": "1"},
        "pre_build": False, "stop_at_entry": False})
    require(not started.error and started.body.get("success") is True, "installed client did not launch owned Grid")
    bound = await wait_for_phase(own, "main", required=("main",))
    state = await call(wire, "get_debug_state")
    require(not state.error and state.body.get("debuggeePid") == bound["pid"], "wrong debuggee")
    decoy = await foreign.bracket()
    witness_log(decoy_dir, "primary:foreign-before", decoy[1], next_request=wire.next_id)
    initial = await own.sample(bound, wire, "primary:before")
    require(initial["selectedRowNames"] == [] and initial["primarySelectedRowName"] is None and
            all(index in initial["visibleIndices"] for index in range(3)),
            "the original grid did not begin unselected with all three rows visible")

    args = {"automation_id": GRID, "columns": ["Name", "Note"]}
    cases = (("select_row", {"row_key": "Virtual row 0"}, range(1)),
             ("select_range", {"start_index": 0, "end_index": 1}, range(2)))
    for action, request, indices in cases:
        seed = await call(wire, TOOL, {**args, "action": "select_range", "start_index": 0, "end_index": 2})
        before = await own.sample(bound, wire, f"primary:{action}:seed")
        require_primary_selection(before, action_body(seed, "select_range", "select_range"), range(3))
        reply = await call(wire, TOOL, {**args, "action": action, **request})
        after = await own.sample(bound, wire, f"primary:{action}:after")
        result = action_body(reply, action, action)
        require_primary_selection(after, result, indices)
        require(after["visibleIndices"] == before["visibleIndices"] and after["anchor"] == before["anchor"],
                "selection moved the viewport or replaced the original primary row")
        if action == "select_row":
            witnessed(0, after, result, select=True)
        recorder.record(f"ui_grid/{action}/already-primary", "Replacement retained the primary row and removed only extra rows",
                        {"before": before["selectedRowNames"], "after": after["selectedRowNames"]}, [seed, reply])

    end_decoy = await foreign.bracket()
    witness_log(decoy_dir, "primary:foreign-after", end_decoy[1], next_request=wire.next_id)
    require_fresh_pair(decoy, end_decoy, bound)
    require(grid_sample(decoy[1]) == grid_sample(end_decoy[1]), "the foreign grid changed")
    return recorder


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    checks = parser.add_mutually_exclusive_group()
    checks.add_argument("--review-regressions", action="store_const", dest="check", const=review_regressions)
    checks.add_argument("--primary-replacement", action="store_const", dest="check", const=primary_replacement)
    options = parser.parse_args()
    run("NCD-034", (TOOL,), options.check or journey, profiles=("primary",), scope="grid-row-actions",
        decoy_environment=PROFILE, reference_frameworks=() if options.check else None)
