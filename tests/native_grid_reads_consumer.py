"""Compare the draft Grid read capability on two installed WPF clients."""

import argparse
from functools import partial

from .native_provider_evidence import exact_json, original_tool_pairs
from .native_replacement_verify import require
from .native_virtualized_item_consumer import GRID, PROFILE, GridOracle, grid_sample
from .native_window_discovery_consumer import (
    EMPTY_GRID_ID,
    MARKER_ID,
    ROOT_ID,
    SELECTED_GRID_ID,
    Call,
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
MISSING_COLUMN = "NoSuchGridColumn"
INVALID_ACTION = "ROWS"
ALIASES = {
    "rows": "visible_rows",
    "cells": "snapshot",
    "cell_values": "snapshot",
    "selected": "selected_rows",
    "selection": "selected_rows",
    "state": "get_state",
}
ACCEPTED_ACTIONS = [
    "visible_rows", "rows", "snapshot", "cells", "cell_values", "selected_rows", "selected", "selection",
    "ensure_visible", "viewport", "select_range", "select_row", "click_row", "right_click_row", "double_click_row",
    "assert_range", "get_state", "state",
]


def alias_groups():
    return (
        ((INVALID_ACTION,), SELECTOR),
        (("visible_rows", "rows"), SELECTOR),
        (("snapshot", "cells", "cell_values"), {"automation_id": GRID, "columns": ["Name", "Note", MISSING_COLUMN]}),
        (("selected_rows", "selected", "selection"), {**SELECTOR, "columns": ["Label"]}),
        (("get_state", "state"), {**SELECTOR, "identity": {"column": "Label"}}),
    )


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


def named_cell_facts(data):
    visible = rows(data, "visible_rows")
    require(data.get("row_count") == 160 and rect(data.get("grid_bounds")) and
            all(row["row_index"] != 120 for row in visible), "snapshot included a non-visible fixture row")
    require(all(MISSING_COLUMN not in row["cells"] and
                all(isinstance(cell, dict) and cell.get("column") != MISSING_COLUMN for cell in row["cell_values"])
                for row in visible), "snapshot fabricated a value for the absent named column")
    for index, note in ((0, "Item: Virtual row 0, Column Display Index: 1"), (1, "Note 1")):
        # Row 0's model Note is empty, but stock WPF exposes this cell's UIA Name.
        # The released bridge falls back to that name; no column named MISSING_COLUMN exists.
        matches = [row for row in visible if row["row_index"] == index]
        require(len(matches) == 1 and matches[0].get("automation_id") == f"VirtualRow{index}",
                f"snapshot did not read the exact visible fixture row {index}")
        row = matches[0]
        expected = {"Name": f"Virtual row {index}", "Note": note}
        require(row["cells"] == expected and
                [(cell.get("column"), cell.get("text")) for cell in row["cell_values"]] == list(expected.items()),
                f"row {index}: the real Note cell did not preserve its released text: {row}")
    return {"row_count": data["row_count"], "visible_rows": visible}


def replay_aliases(frames, first_request):
    """Rebuild the paired evidence only from the original MCP exchanges."""
    originals = original_tool_pairs(frames)
    ident = first_request
    evidence = {}
    for actions, arguments in alias_groups():
        canonical = actions[0]
        calls, payloads = [], []
        for action in actions:
            request = {"name": TOOL, "arguments": {"action": action, **arguments}}
            pair = originals.get(ident)
            if pair is None or not exact_json(pair["request"].get("params"), request):
                raise ValueError(f"request {ident}: missing exact Grid {action} exchange")
            reply = Call(TOOL, request["arguments"], pair["request"], pair["response"])
            calls.append(reply)
            if action == INVALID_ACTION:
                data = reply.body
                require(reply.error is None and exact_json(data, {
                    "status": "FAIL", "reason": "unknown grid action", "action": INVALID_ACTION,
                    "accepted_actions": ACCEPTED_ACTIONS, "aliases": ALIASES,
                    "next_step": "Use one of the accepted ui_grid actions.",
                }), f"unknown action did not return the frozen Grid catalog: {data}")
            else:
                data = action_body(reply, action, canonical)
            payloads.append({key: value for key, value in data.items() if key != "requested_action"})
            ident += 1
        data = payloads[0]
        require(all(exact_json(data, payload) for payload in payloads[1:]),
                f"Grid aliases {actions[1:]} changed the {canonical} payload")
        if canonical == "visible_rows":
            facts = {"rows": visible_rows(data), "row_count": data["row_count"]}
        elif canonical == "snapshot":
            facts = named_cell_facts(data)
        elif canonical == "selected_rows":
            facts = {"selected_rows": selected_row(data)}
        elif canonical == "get_state":
            strategy = {"kind": "configured_column", "column": "Label", "derived": True}
            require(data.get("identity_strategy") == strategy and
                    visible_rows(data) == evidence["visible_rows"][0]["rows"] and
                    selected_row(data) == evidence["selected_rows"][0]["selected_rows"],
                    f"grid state did not retain the visible rows, selection and identity: {data}")
            facts = {"identity_strategy": strategy, "visible_rows": visible_rows(data),
                     "selected_rows": selected_row(data)}
        else:
            facts = data
        evidence[canonical] = facts, calls
    return evidence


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


def read_witness(raw):
    selected = raw.get("selectedGrid")
    require(isinstance(selected, dict) and selected.get("automationId") == SELECTED_GRID_ID
            and type(selected.get("rowCount")) is int and selected["rowCount"] == 3
            and type(selected.get("selectedIndex")) is int and selected["selectedIndex"] == 0
            and type(selected.get("selectedCount")) is int and selected["selectedCount"] == 1
            and selected.get("selectedLabel") == ALPHA and selected.get("selectedOriginalItem") is True,
            "the preselected Grid receiver changed or was not observed")
    return grid_sample(raw), selected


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
    before, selected_before = await oracle.sample(bound, wire, "before-grid-reads", project=read_witness)
    require(before["anchor"]["containerMatchesItem"] and before["target"]["containerId"] is None and
            grid_sample(foreign_before[1])["target"]["containerId"] is None,
            "the read precondition requires a visible anchor and an unrealized offscreen row")

    first_request = wire.next_id
    for actions, arguments in alias_groups():
        for action in actions:
            await call(wire, TOOL, {"action": action, **arguments})
    evidence = replay_aliases(wire.frames, first_request)
    catalog, catalog_calls = evidence[INVALID_ACTION]
    recorder.record("ui_grid/action-catalog", "Unknown action returned the frozen ordered action list and aliases",
                    catalog, catalog_calls)
    visible, visible_calls = evidence["visible_rows"]
    default = await call(wire, TOOL, {"action": "rows", "xpath": f"//*[@AutomationId='{MARKER_ID}']"})
    require(visible_rows(action_body(default, "rows", "visible_rows")) == visible["rows"],
            "XPath incorrectly changed the default DataGrid resolution")
    recorder.record(f"tool:{TOOL}", "Visible rows matched under the literal alias and default selector",
                    visible, [*visible_calls, default])

    snapshot, snapshot_calls = evidence["snapshot"]
    recorder.record("ui_grid/snapshot", "Both snapshot aliases distinguished a real empty Note from a missing column",
                    snapshot, snapshot_calls)
    selection, selection_calls = evidence["selected_rows"]
    chosen = selection["selected_rows"]
    empty = await call(wire, TOOL, {"action": "selected_rows", "automation_id": EMPTY_GRID_ID})
    require(rows(action_body(empty, "selected_rows", "selected_rows"), "selected_rows") == [],
            "the adjacent unselected grid was reported as selected")
    recorder.record("ui_grid/selected", "Both selection aliases matched the selected grid, distinct from the empty grid",
                    {**selection, "empty": []}, [*selection_calls, empty])

    state, state_calls = evidence["get_state"]
    recorder.record("ui_grid/state", "State alias retained the same visible rows, selection and identity", state, state_calls)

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
        for action in ("click_row", "right_click_row", "double_click_row"):
            refusal = await call(wire, TOOL, {"action": action, "automation_id": GRID, "row_index": 120,
                                "ensure_visible": False})
            blocked = action_body(refusal, action, action, "BLOCKED")
            require(blocked.get("reason") == "grid row is not visible" and blocked.get("action_skipped") is True,
                    f"{action}: expected an offscreen refusal without reveal: {blocked}")

    after, selected_after = await oracle.sample(bound, wire, "after-grid-reads", project=read_witness)
    require((before, selected_before) == (after, selected_after), "the owned Grid container or selection changed")
    last = await call(wire, TOOL, {"action": "selected_rows", **SELECTOR, "columns": ["Label"]})
    terminal = await oracle.sample(bound, wire, "after-final-selection", project=read_witness)
    foreign_after = await decoy.bracket()
    witness_log(decoy_dir, "after-grid-reads", foreign_after[1], next_request=wire.next_id)
    require_fresh_pair(foreign_before, foreign_after, bound)
    require(grid_sample(foreign_after[1]) == grid_sample(foreign_before[1]), "the foreign Grid changed")
    require(terminal == (after, selected_after), "the final selected_rows changed the owned Grid")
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
