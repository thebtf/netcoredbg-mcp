"""Compare the draft Grid read capability on two installed WPF clients."""

import argparse
from functools import partial

from .native_replacement_verify import require
from .native_virtualized_item_consumer import GRID, PROFILE, GridOracle, grid_sample
from .native_window_discovery_consumer import (
    EMPTY_GRID_ID,
    MARKER_ID,
    ROOT_ID,
    SELECTED_GRID_ID,
    DecoyOracle,
    ObservationError,
    Recorder,
    call,
    require_fresh_pair,
    wait_for_phase,
    witness_log,
)
from .native_window_read_pair import run

TOOL = "ui_grid"
SELECTOR = {"automation_id": SELECTED_GRID_ID, "name": SELECTED_GRID_ID, "root_id": ROOT_ID}
ALPHA = f"{SELECTED_GRID_ID} Alpha"


def action_body(reply, action, canonical, status="PASS"):
    data = reply.body
    require(reply.error is None and data.get("status") == status and
            data.get("requested_action") == action and data.get("canonical_action") == canonical,
            f"{action}: unexpected Grid result {reply.envelope}")
    return data


def rect(bounds):
    return isinstance(bounds, dict) and all(type(bounds.get(key)) is int for key in ("x", "y", "width", "height"))


def rows(data, key):
    received = data.get(key)
    require(isinstance(received, list), f"{key} missing from {data}")
    result = []
    for row in received:
        require(isinstance(row, dict) and rect(row.get("bounds")) and type(row.get("selected")) is bool and
                type(row.get("row_index")) is int and isinstance(row.get("cells"), dict) and
                isinstance(row.get("cell_values"), list), f"invalid Grid row: {row}")
        result.append({key: value for key, value in row.items() if key != "bounds"})
    return result


def selected_row(data):
    selected = rows(data, "selected_rows")
    require(len(selected) == 1 and selected[0]["row_index"] == 0 and selected[0]["selected"] and
            ALPHA in selected[0]["cells"].values(), f"fixture did not report its preselected row: {selected}")
    return selected


def visible_rows(data, label=ALPHA):
    visible = rows(data, "visible_rows")
    require(data.get("row_count") == 3 and rect(data.get("grid_bounds")) and visible and
            visible[0]["row_index"] == 0 and label in visible[0]["cells"].values(),
            f"unexpected Grid snapshot: {data}")
    return visible


async def viewport_proof(wire, recorder):
    reply = await call(wire, TOOL, {"action": "viewport", **SELECTOR,
                       "identity": {"column": "Label"}, "expect": {"selected_payload_preserved": True},
                       "phase": "before", "probe_name": "owned_grid"})
    data = action_body(reply, "viewport", "viewport")
    snapshot = data.get("snapshot")
    if not isinstance(snapshot, dict):
        raise ObservationError(f"missing compact viewport: {data}")
    require(snapshot.get("first_visible_index") == 0 and
            type(snapshot.get("last_visible_index")) is int and snapshot["last_visible_index"] >= 0 and
            snapshot.get("row_count") == 3 and data.get("phase") == "before" and data.get("probe_name") == "owned_grid",
            f"unexpected compact viewport: {data}")
    first = {"index": 0, "identity": ALPHA, "derived": False}
    visible = snapshot.get("visible_rows")
    require(isinstance(visible, list) and visible and visible[0] == first and snapshot.get("selected_rows") == [first] and
            snapshot.get("identity_strategy") == {"kind": "configured_column", "column": "Label"},
            f"viewport did not preserve configured row identity and selection: {snapshot}")
    recorder.record("ui_grid/viewport", "Compact viewport retained its selected fixture row", data, [reply])


async def journey(wire, fixture, oracle_dir, decoy_dir, framework, side, *, include_viewport=False):
    oracle, decoy = GridOracle(oracle_dir), DecoyOracle(decoy_dir)
    recorder = Recorder(framework, side)
    launched = await call(wire, "start_debug", {
        "program": str(fixture), "cwd": str(fixture.parent),
        "env": {**PROFILE, "NATIVE_DISCOVERY_ORACLE_DIR": str(oracle_dir)},
        "pre_build": False, "stop_at_entry": False,
    })
    require(launched.error is None and launched.body.get("success") is True, f"{side} refused the owned fixture")
    bound = await wait_for_phase(oracle, "main", required=("main",))
    debuggee = await call(wire, "get_debug_state")
    require(debuggee.error is None and debuggee.body.get("debuggeePid") == bound["pid"], f"{side} reported another target")

    foreign_before = await decoy.bracket()
    witness_log(decoy_dir, "before-grid-reads", foreign_before[1], next_request=wire.next_id)
    before = await oracle.sample(bound, wire, "before-grid-reads")
    require(before["anchor"]["containerMatchesItem"] and before["target"]["containerId"] is None and
            grid_sample(foreign_before[1])["target"]["containerId"] is None,
            "the read precondition requires a visible anchor and an unrealized offscreen row")

    first = await call(wire, TOOL, {"action": "visible_rows", **SELECTOR})
    first_data = action_body(first, "visible_rows", "visible_rows")
    visible = visible_rows(first_data)
    default = await call(wire, TOOL, {"action": "rows", "xpath": f"//*[@AutomationId='{MARKER_ID}']"})
    require(visible_rows(action_body(default, "rows", "visible_rows")) == visible,
            "XPath incorrectly changed the default DataGrid resolution")
    recorder.record(f"tool:{TOOL}", "Visible cells came from the owned selected grid", {"rows": visible}, [first, default])

    snapshot = await call(wire, TOOL, {"action": "cell_values", **SELECTOR, "columns": ["Label"]})
    snap_rows = visible_rows(action_body(snapshot, "cell_values", "snapshot"))
    require(snap_rows[0]["cells"].get("Label") == ALPHA, "the snapshot did not return its explicitly requested Label cell")
    recorder.record("ui_grid/snapshot", "Named column exposed the fixture cell", {"rows": snap_rows}, [snapshot])

    selection = await call(wire, TOOL, {"action": "selection", **SELECTOR, "columns": ["Label"]})
    chosen = selected_row(action_body(selection, "selection", "selected_rows"))
    empty = await call(wire, TOOL, {"action": "selected_rows", "automation_id": EMPTY_GRID_ID})
    require(rows(action_body(empty, "selected_rows", "selected_rows"), "selected_rows") == [],
            "the adjacent unselected grid was reported as selected")
    recorder.record("ui_grid/selected", "Selected and unselected grids remained distinct", {"selected": chosen, "empty": []}, [selection, empty])

    state = await call(wire, TOOL, {"action": "state", **SELECTOR, "identity": {"column": "Label"}})
    read_state = action_body(state, "state", "get_state")
    strategy = read_state.get("identity_strategy")
    require(strategy == {"kind": "configured_column", "column": "Label", "derived": True} and
            selected_row(read_state) == chosen and visible_rows(read_state) == snap_rows,
            f"grid state did not retain the selected rows and column evidence: {read_state}")
    recorder.record("ui_grid/state", "Grid state combined the same snapshot and selection", {"identity_strategy": strategy}, [state])

    hit = await call(wire, TOOL, {"action": "assert_range", **SELECTOR, "start_index": 0, "end_index": 0})
    good = action_body(hit, "assert_range", "assert_range")
    require(good.get("asserted") is True and good.get("expected_range") == {"start": 0, "end": 0} and
            good.get("selected_indices") == [0] and selected_row(good), f"the chosen range did not match: {good}")
    miss = await call(wire, TOOL, {"action": "assert_range", **SELECTOR, "start_index": 1, "end_index": 1})
    wrong = action_body(miss, "assert_range", "assert_range", "FAIL")
    require(wrong.get("asserted") is False and wrong.get("selected_indices") == [0] and selected_row(wrong),
            f"a failed assertion changed the selected row: {wrong}")
    invalid = await call(wire, TOOL, {"action": "assert_range", **SELECTOR, "start_index": 2, "end_index": 1})
    require(invalid.body == {"status": "FAIL", "reason": "invalid grid request",
            "error": "end_index must be greater than or equal to start_index"}, f"range validation changed: {invalid.body}")
    recorder.record("ui_grid/assert-range", "Range assertions compared without selecting", {
        "confirmed": good["expected_range"], "mismatch": wrong["expected_range"], "validation": invalid.body,
    }, [hit, miss, invalid])

    mismatch = await call(wire, TOOL, {"action": "snapshot", **SELECTOR, "name": EMPTY_GRID_ID})
    require(mismatch.error == "FlaUI bridge error: Internal error: DataGrid target not found.",
            f"Grid ID and Name were not used together: {mismatch.envelope}")
    recorder.record("ui_grid/combined-selector", "Conflicting ID and Name did not fall through", {"error": mismatch.error}, [mismatch])

    virtual = await call(wire, TOOL, {"action": "visible_rows", "automation_id": GRID})
    data = action_body(virtual, "visible_rows", "visible_rows")
    realised = rows(data, "visible_rows")
    require(data.get("row_count") == before["rowCount"] and realised and realised[0]["automation_id"] == before["anchor"]["automationId"]
            and all(row["row_index"] != 120 for row in realised), f"offscreen row escaped the bounded read: {data}")
    recorder.record("ui_grid/virtualized", "The unrealized item was not returned as visible", {"anchor": realised[0], "row_count": data["row_count"]}, [virtual])

    if include_viewport:
        await viewport_proof(wire, recorder)
    if side == "candidate":
        for action in ("ensure_visible", "select_range", "select_row", "click_row", "right_click_row", "double_click_row"):
            refusal = await call(wire, TOOL, {"action": action, "automation_id": GRID, "row_index": 120,
                                "start_index": 0, "end_index": 0, "ensure_visible": True})
            action_body(refusal, action, action, "BLOCKED")

    foreign_after = await decoy.bracket()
    witness_log(decoy_dir, "after-grid-reads", foreign_after[1], next_request=wire.next_id)
    require_fresh_pair(foreign_before, foreign_after, bound)
    require(grid_sample(foreign_after[1]) == grid_sample(foreign_before[1]), "the foreign Grid changed")
    after = await oracle.sample(bound, wire, "after-grid-reads")
    require(before == after, "the owned virtual Grid container or selection changed")
    last = await call(wire, TOOL, {"action": "selected_rows", **SELECTOR, "columns": ["Label"]})
    require(selected_row(action_body(last, "selected_rows", "selected_rows")) == chosen, "the preselected fixture row changed")
    recorder.record("ui_grid/no-effect", "Owned and foreign Grid selection and realization stayed unchanged",
                    {"selected": chosen, "virtual_target_realized": False}, [last])
    return recorder


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--viewport", action="store_true", help="include the separately implemented compact viewport proof")
    args = parser.parse_args()
    run("NCD-034", (TOOL,), partial(journey, include_viewport=args.viewport),
        profiles=("primary",), scope="grid-reads", decoy_environment=PROFILE)
