"""Check the public viewport preserves a selected row with no WPF container."""

from .native_grid_reads_consumer import action_body
from .native_provider_evidence import exact_json
from .native_replacement_verify import require
from .native_virtualized_item_consumer import GRID, PROFILE, GridOracle, grid_sample
from .native_window_discovery_consumer import DecoyOracle, Recorder, call, require_fresh_pair, wait_for_phase, witness_log
from .native_window_read_pair import run

TOOL = "ui_grid"
KEY = f"tool:{TOOL}"
MIXED_KEY = f"mixed/{KEY}"
SCOPE = "grid-offscreen-viewport"
ENVIRONMENT = {**PROFILE, "NATIVE_DISCOVERY_GRID_VIEWPORT_WITNESS": "1"}
SELECT = "select-virtual-grid-viewport-row"
SCROLL = "scroll-virtual-grid-viewport"
SELECT_TARGET = "select-virtual-grid-viewport-target"


class ViewportOracle(GridOracle):
    commands = (*GridOracle.commands, SELECT, SCROLL, SELECT_TARGET)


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


def viewport_facts(reply, facts, *, virtual_index_unavailable=False):
    require(facts["receiver_error"] is None, facts["receiver_error"])
    body = action_body(reply, "viewport", "viewport")
    snapshot = body.get("snapshot")
    require(isinstance(snapshot, dict) and body.get("phase") == "before" and body.get("probe_name") == SCOPE and
            snapshot.get("row_count") == 160, f"unexpected public viewport envelope: {body}")
    offscreen = facts["expected_selection"]
    expected = [{**offscreen, "index": None} if virtual_index_unavailable else offscreen]
    if "expected_visible_selection" in facts:
        expected.append(facts["expected_visible_selection"])
    received = snapshot.get("selected_rows")
    require(received != [], f"selection underreported: viewport returned PASS with selected_rows=[] while WPF held {expected}")
    require(isinstance(received, list) and len(received) == len(expected) and
            all(any(exact_json(row, wanted) for row in received) for wanted in expected),
            f"viewport returned {received!r} instead of the independently selected rows {expected}")
    visible = snapshot.get("visible_rows")
    require(isinstance(visible, list) and all(isinstance(row, dict) for row in visible) and
            not any(row.get("index") == offscreen["index"] or row.get("identity") == offscreen["identity"] for row in visible) and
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

    async def read_viewport(baseline, label, first_decoy, decoy_label):
        reply = await call(wire, TOOL, {"action": "viewport", "automation_id": GRID,
            "identity": {"column": "Name"}, "expect": {"selected_payload_preserved": True},
            "phase": "before", "probe_name": SCOPE})
        after = await oracle.sample(bound, wire, label + "-after")
        last_decoy = await decoy.bracket()
        witness_log(decoy_dir, decoy_label, last_decoy[1], next_request=wire.next_id)
        receiver_error = None
        try:
            require_fresh_pair(first_decoy, last_decoy, bound)
            require(foreign == grid_sample(last_decoy[1]), "viewport read changed the decoy grid")
            require(baseline == after, "viewport read changed the owned WPF viewport, row realization or selection")
        except ValueError as exc:
            receiver_error = str(exc)
        return reply, {"expected_selection": expected, "receiver_error": receiver_error}

    reply, facts = await read_viewport(before, "viewport:selected-offscreen", decoy_before, "viewport:decoy-after")
    mixed_decoy = await decoy.bracket()
    witness_log(decoy_dir, "viewport:mixed-decoy-before", mixed_decoy[1], next_request=wire.next_id)
    require(foreign == grid_sample(mixed_decoy[1]), "mixed-selection decoy already changed")
    mixed = await oracle.sample(bound, wire, "viewport:mixed-before", command=SELECT_TARGET)
    target = mixed["target"]
    names = mixed["selectedRowNames"]
    require(target["rowIndex"] == 120 and target["name"] == "Virtual row 120" and
            target["containerMatchesItem"] is True and target["visibleInViewport"] is True and
            sorted(names) == ["Virtual row 120", "Virtual row 2"] and
            mixed == {**before, "selectedRowNames": names, "selectionChanges": before["selectionChanges"] + 1},
            "fixture did not add visible row 120 while keeping the original row 2 selected and unrealized")
    mixed_reply, mixed_facts = await read_viewport(mixed, "viewport:mixed", mixed_decoy, "viewport:mixed-decoy-after")
    mixed_facts["expected_visible_selection"] = {"index": target["rowIndex"], "identity": target["name"], "derived": False}

    recorder = Recorder(framework, side)
    for key, observed, witness in ((KEY, reply, facts), (MIXED_KEY, mixed_reply, mixed_facts)):
        recorder.record(key, "Observed the public viewport and the independently selected WPF rows", witness, [observed])
    return recorder


async def verify_candidate(_wire, recorder):
    errors = {}
    for key in (KEY, MIXED_KEY):
        row = recorder.rows[key]
        try:
            row["facts"].update(viewport_facts(row["calls"][0], row["facts"], virtual_index_unavailable=True))
        except ValueError as exc:
            errors[key] = str(exc)
    require(not errors, f"installed viewport selection discrepancies: {errors}")


if __name__ == "__main__":
    run("NCD-034", (TOOL,), journey, profiles=("primary",), scope=SCOPE, decoy_environment=ENVIRONMENT,
        reference_frameworks=(), after_stop=verify_candidate)
