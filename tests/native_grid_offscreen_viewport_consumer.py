"""Check the public viewport preserves a selected row with no WPF container."""

from .native_grid_reads_consumer import action_body
from .native_provider_evidence import exact_json
from .native_replacement_verify import require
from .native_virtualized_item_consumer import GRID, PROFILE, GridOracle, grid_sample
from .native_window_discovery_consumer import DecoyOracle, Recorder, call, require_fresh_pair, wait_for_phase, witness_log
from .native_window_read_pair import run

TOOL = "ui_grid"
KEY = f"tool:{TOOL}"
SCOPE = "grid-offscreen-viewport"
ENVIRONMENT = {**PROFILE, "NATIVE_DISCOVERY_GRID_VIEWPORT_WITNESS": "1"}
SELECT = "select-virtual-grid-viewport-row"
SCROLL = "scroll-virtual-grid-viewport"


class ViewportOracle(GridOracle):
    commands = (*GridOracle.commands, SELECT, SCROLL)


def require_offscreen_selection(initial, selected, before):
    row = selected["rangeRows"][1]
    offscreen = before["rangeRows"][1]
    require(initial["gridInstance"] == selected["gridInstance"] == before["gridInstance"] == 1 and
            initial["selectedRowNames"] == [] and initial["target"]["containerId"] is None and
            2 in initial["visibleIndices"], "fixture did not start unselected with row 2 visible")
    require(row["rowIndex"] == 2 and row["name"] == "Virtual row 2" and row["containerMatchesItem"] is True and
            row["visibleInViewport"] is True and selected["selectedRowNames"] == [row["name"]] and
            selected["selectionChanges"] == initial["selectionChanges"] + 1,
            "fixture did not select the original visible row 2 exactly once")
    require(offscreen["rowIndex"] == row["rowIndex"] and offscreen["name"] == row["name"] and
            offscreen["containerId"] is None and offscreen["containerMatchesItem"] is False and
            offscreen["visibleInViewport"] is False and 2 not in before["visibleIndices"] and
            before["target"]["visibleInViewport"] is True and 120 in before["visibleIndices"] and
            before["selectedRowNames"] == selected["selectedRowNames"] and
            before["selectionChanges"] == selected["selectionChanges"],
            "fixture did not recycle row 2 while preserving selection and exposing row 120")
    return {"index": row["rowIndex"], "identity": row["name"], "derived": False}


def viewport_facts(reply, facts):
    require(facts["receiver_error"] is None, facts["receiver_error"])
    body = action_body(reply, "viewport", "viewport")
    snapshot = body.get("snapshot")
    require(isinstance(snapshot, dict) and body.get("phase") == "before" and body.get("probe_name") == SCOPE and
            snapshot.get("row_count") == 160, f"unexpected public viewport envelope: {body}")
    expected = facts["expected_selection"]
    received = snapshot.get("selected_rows")
    require(received != [], f"selection underreported: viewport returned PASS with selected_rows=[] while WPF held {expected}")
    require(exact_json(received, [expected]),
            f"viewport returned {received!r} instead of the independently selected row {expected}")
    visible = snapshot.get("visible_rows")
    require(isinstance(visible, list) and all(isinstance(row, dict) for row in visible) and
            not any(row.get("index") == expected["index"] for row in visible) and
            exact_json([row for row in visible if row.get("index") == 120], [
                {"index": 120, "identity": "Virtual row 120", "derived": False}]),
            f"public viewport did not report visible row 120 apart from offscreen row 2: {visible}")
    return {"selected_rows": received, "visible_target": 120}


def compare_observations(reference, candidate, _tools):
    results = {}
    for peer in (reference, candidate):
        row = peer.rows[KEY]
        try:
            results[peer.side] = viewport_facts(row["calls"][0], row["facts"])
        except ValueError as exc:
            results[peer.side] = {"error": str(exc)}
    require(not any("error" in result for result in results.values()), f"offscreen viewport observations: {results}")
    for peer in (reference, candidate):
        peer.rows[KEY]["facts"] = results[peer.side]
    return reference.merge(candidate, [KEY])


async def journey(wire, fixture, oracle_dir, decoy_dir, framework, side):
    oracle, decoy = ViewportOracle(oracle_dir), DecoyOracle(decoy_dir)
    launched = await call(wire, "start_debug", {
        "program": str(fixture), "cwd": str(fixture.parent),
        "env": {**ENVIRONMENT, "NATIVE_DISCOVERY_ORACLE_DIR": str(oracle_dir)},
        "pre_build": False, "stop_at_entry": False,
    })
    require(launched.error is None and launched.body.get("success") is True, f"{side} refused the owned fixture")
    bound = await wait_for_phase(oracle, "main", required=("main",))
    debuggee = await call(wire, "get_debug_state")
    require(debuggee.error is None and debuggee.body.get("debuggeePid") == bound["pid"], f"{side} reported a different target")

    decoy_before = await decoy.bracket()
    witness_log(decoy_dir, "viewport:decoy-before", decoy_before[1], next_request=wire.next_id)
    foreign = grid_sample(decoy_before[1])
    require(foreign["selectedRowNames"] == [] and foreign["target"]["containerId"] is None and
            2 in foreign["visibleIndices"], "decoy did not start at the unselected original viewport")
    initial = await oracle.sample(bound, wire, "viewport:unselected")
    selected = await oracle.sample(bound, wire, "viewport:selected-visible", command=SELECT)
    before = await oracle.sample(bound, wire, "viewport:selected-offscreen-before", command=SCROLL)
    expected = require_offscreen_selection(initial, selected, before)

    reply = await call(wire, TOOL, {"action": "viewport", "automation_id": GRID,
        "identity": {"column": "Name"}, "expect": {"selected_payload_preserved": True},
        "phase": "before", "probe_name": SCOPE})
    after = await oracle.sample(bound, wire, "viewport:selected-offscreen-after")
    decoy_after = await decoy.bracket()
    witness_log(decoy_dir, "viewport:decoy-after", decoy_after[1], next_request=wire.next_id)

    receiver_error = None
    try:
        require_fresh_pair(decoy_before, decoy_after, bound)
        require(foreign == grid_sample(decoy_after[1]), "viewport read changed the decoy grid")
        require(before == after, "viewport read changed the owned WPF viewport, row realization or selection")
    except ValueError as exc:
        receiver_error = str(exc)
    recorder = Recorder(framework, side)
    recorder.record(KEY, "Compared one viewport reply to the independently selected offscreen WPF row",
                    {"expected_selection": expected, "receiver_error": receiver_error}, [reply])
    return recorder


if __name__ == "__main__":
    run("NCD-034", (TOOL,), journey, profiles=("primary",), scope=SCOPE, decoy_environment=ENVIRONMENT,
        compare_observations=compare_observations)
