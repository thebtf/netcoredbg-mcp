"""Replay the refreshed WPF viewport and a range interrupted inside its first Select."""

import argparse
import json
import os
from pathlib import Path

from .native_grid_offscreen_viewport_consumer import DETACHED_ENVIRONMENT, ORDER_ID, SELECT, ViewportOracle
from .native_grid_reads_consumer import action_body
from .native_provider_evidence import exact_json, original_tool_pairs, require_single_lifetime
from .native_replacement_verify import load, require, save
from .native_virtualized_item_consumer import GRID, grid_sample
from .native_window_discovery_consumer import Call, DecoyOracle, Recorder, call, require_fresh_pair, state, wait_for_phase, witness_log
from .native_window_read_pair import drained, run

CARD = "NCD-034"
SCOPE = "grid-offscreen-viewport"
SLICE = "grid-write-fences"
ENVIRONMENT = {**DETACHED_ENVIRONMENT, "NATIVE_DISCOVERY_GRID_WRITE_FENCE": "1"}
VIEWPORT = {"action": "viewport", "automation_id": GRID, "identity": {"column": ORDER_ID},
            "expect": {"selected_payload_preserved": True}, "phase": "before", "probe_name": SLICE}
RANGE = {"action": "select_range", "automation_id": GRID, "columns": ["Name"], "start_index": 1, "end_index": 3}


def row_ref(index, key):
    return {"index": index, "identity": key, "derived": False}


def require_viewport(reply, before, after):
    require(exact_json(before, after), "viewport changed the original WPF grid or selection")
    body = action_body(reply, "viewport", "viewport")
    snapshot = body.get("snapshot")
    indices, keys = before["visibleIndices"], before["visibleOrderIds"]
    require(indices and len(indices) == len(keys) and before["selectedOrderIds"] == [before["rangeRows"][1]["orderId"]],
            "fixture did not independently observe the prepared visible selection")
    visible = [row_ref(index, key) for index, key in zip(indices, keys, strict=True)]
    selected = [row_ref(2, before["selectedOrderIds"][0])]
    require(isinstance(snapshot, dict) and body.get("phase") == "before" and body.get("probe_name") == SLICE
            and exact_json(snapshot.get("row_count"), before["rowCount"])
            and exact_json(snapshot.get("first_visible_index"), min(indices))
            and exact_json(snapshot.get("last_visible_index"), max(indices))
            and exact_json(snapshot.get("identity_strategy"), {"kind": "configured_column", "column": ORDER_ID})
            and exact_json(snapshot.get("visible_rows"), visible)
            and exact_json(snapshot.get("selected_rows"), selected),
            f"viewport did not return precisely the current WPF rows and selection: {body}")


def require_range_ready(grid):
    prepared = [*grid["rangeRows"], grid["writeFenceRow"]]
    require(grid["gridInstance"] == 1 and all(
        row["rowIndex"] == index and row["name"] == f"Virtual row {index}"
        and row["containerMatchesItem"] is True and row["visibleInViewport"] is True
        for index, row in enumerate(prepared, 1)), "fixture did not realize all three original range members")
    require(grid["writeFenceReplacementApplied"] is False and grid["selectedRowNames"] == [prepared[1]["name"]]
            and exact_json(grid["writeFenceEvents"], [
        {"kind": "SelectionChanged", "added": [prepared[1]["name"]], "removed": [], "selected": [prepared[1]["name"]]},
    ]), "fixture did not seed only row 2 before the range")


def require_interrupted_range(reply, before, after):
    require_range_ready(before)
    first, next_target = before["rangeRows"]
    old, replacement = before["writeFenceRow"], after["writeFenceRow"]
    selected = [first["name"]]
    require(exact_json(after["writeFenceEvents"], [*before["writeFenceEvents"],
        {"kind": "SelectionChanged", "added": selected, "removed": [next_target["name"]], "selected": selected},
        {"kind": "Replace", "index": old["rowIndex"], "old": old["name"], "new": replacement["name"]},
    ]), "expected first Select, then replacement of the third prepared row, with no later selection event")
    require(exact_json(after, {**before, "writeFenceEvents": after["writeFenceEvents"], "writeFenceRow": replacement,
            "writeFenceReplacementApplied": True,
            "selectionChanges": before["selectionChanges"] + 1, "selectedRowNames": selected,
            "primarySelectedRowName": first["name"], "selectedOrderIds": [first["orderId"]],
            "primarySelectedOrderId": first["orderId"]})
            and replacement["rowIndex"] == old["rowIndex"] and replacement["orderId"] == old["orderId"]
            and replacement["name"] == "Virtual row 3 replacement"
            and replacement["automationId"] != old["automationId"]
            and replacement["containerMatchesItem"] is True and replacement["visibleInViewport"] is True,
            "range changed something beyond the first selection and the real same-slot item replacement")
    error = reply.error or ""
    require(reply.envelope.get("state") == "running" and "data" not in reply.envelope
            and error.startswith("The grid selection may have changed. Its exact result was not confirmed;")
            and "do not automatically retry" in error,
            f"range did not disclose an unconfirmed partial action: {reply.envelope}")


async def journey(wire, fixture, oracle_dir, decoy_dir, framework, side):
    oracle, decoy = ViewportOracle(oracle_dir), DecoyOracle(decoy_dir)
    launch = await call(wire, "start_debug", {"program": str(fixture), "cwd": str(fixture.parent),
        "env": {**ENVIRONMENT, "NATIVE_DISCOVERY_ORACLE_DIR": str(oracle_dir)},
        "pre_build": False, "stop_at_entry": False})
    require(launch.error is None and launch.body.get("success") is True, "installed peer refused the fixture")
    bound = await wait_for_phase(oracle, "main", required=("main",))
    debuggee = await call(wire, "get_debug_state")
    require(debuggee.error is None and debuggee.body.get("debuggeePid") == bound["pid"], "wrong debugger target")

    ready = await oracle.sample(bound, wire, "viewport-before", command=SELECT)
    require_range_ready(ready)
    foreign = await decoy.bracket()
    witness_log(decoy_dir, "before", foreign[1], next_request=wire.next_id)
    viewport = await call(wire, "ui_grid", VIEWPORT)
    refreshed = await oracle.sample(bound, wire, "viewport-after-range-before")
    require_range_ready(refreshed)
    selected = await call(wire, "ui_grid", RANGE)
    await oracle.sample(bound, wire, "range-after")
    foreign = await decoy.bracket()
    witness_log(decoy_dir, "after", foreign[1], next_request=wire.next_id)
    recorder = Recorder(framework, side)
    recorder.record("tool:ui_grid", "Captured the viewport and interrupted range", {}, [viewport, selected])
    return recorder


def journal(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def replay(frames, fixture, decoy):
    originals = original_tool_pairs(frames)
    calls = []
    for pair in originals.values():
        params = pair["request"]["params"]
        calls.append(Call(params["name"], params["arguments"], pair["request"], pair["response"]))
    require([entry.name for entry in calls] == ["start_debug", "get_debug_state", "ui_grid", "ui_grid", "stop_debug"],
            "expected only one launch, state check, viewport, range and stop")
    start, debuggee, viewport, selected, stop = calls
    start_id, viewport_id, range_id, stop_id = (entry.request["id"] for entry in (start, viewport, selected, stop))
    require(exact_json(viewport.arguments, VIEWPORT) and exact_json(selected.arguments, RANGE), "wrong public Grid requests")
    require([(mark["label"], mark["nextRequest"]) for mark in fixture] == [
        ("main", None), ("viewport-before", viewport_id), ("viewport-after-range-before", range_id), ("range-after", stop_id),
    ] and [(mark["label"], mark["nextRequest"]) for mark in decoy] == [("before", viewport_id), ("after", stop_id)],
        "original witnesses do not bracket the exact viewport and range request IDs")
    samples = [mark["observation"] for mark in fixture]
    bounds = [state(sample, required=("main",)) for sample in samples]
    bound = bounds[0]
    require(debuggee.error is None and debuggee.body.get("debuggeePid") == bound["pid"] and all(
        (item["pid"], item["started"], item["windows"]) == (bound["pid"], bound["started"], bound["windows"])
        for item in bounds), "fixture samples changed the original debugger receiver")
    require([sample["seq"] for sample in samples] == list(range(samples[0]["seq"], samples[0]["seq"] + len(samples))),
            "fixture observations are stale or reordered")
    foreign_before, foreign_after = (mark["observation"] for mark in decoy)
    require_fresh_pair((foreign_before["seq"], foreign_before), (foreign_after["seq"], foreign_after), bound)
    require(exact_json(grid_sample(foreign_before), grid_sample(foreign_after))
            and foreign_before["virtualGrid"]["writeFenceEvents"] == [], "unrelated decoy Grid changed")
    require_single_lifetime(originals, {SLICE: {"firstRequest": viewport_id, "nextStageRequest": stop_id}})
    before, refreshed, after = map(grid_sample, samples[1:])
    require_viewport(viewport, before, refreshed)
    require_interrupted_range(selected, refreshed, after)
    return {"launchRequest": start_id, "viewportRequest": viewport_id, "rangeRequest": range_id, "stopRequest": stop_id,
            "pid": bound["pid"], "birth": bound["started"], "events": after["writeFenceEvents"], "decoyUnchanged": True}


def verify_archive(output):
    require(drained(load(output / "wpf-candidate-processes.json")), "installed peer or decoy did not drain")
    return replay(load(output / "wpf-candidate-wire.json"), journal(output / "wpf-candidate-fixture-witnesses.jsonl"),
                  journal(output / "wpf-candidate-decoy-witnesses.jsonl"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replay", type=Path, help="verify original files from the scoped installed capture")
    args = parser.parse_args()
    if args.replay is None:
        require(os.environ.get("PROVIDER_SLICE") == SLICE, "wrong hosted Grid fence selector")
        run(CARD, ("ui_grid",), journey, profiles=("primary",), scope=SCOPE, decoy_environment=ENVIRONMENT,
            reference_frameworks=())
        output = Path(os.environ["PARITY_SCRATCH"]) / "read-diagnostic"
        try:
            save(output / f"{SLICE}-receipt.json", verify_archive(output))
        except Exception as error:
            save(output / f"{SLICE}-error.json", {"error": f"{type(error).__name__}: {error}"})
            raise
    else:
        print(json.dumps(verify_archive(args.replay), indent=2))
