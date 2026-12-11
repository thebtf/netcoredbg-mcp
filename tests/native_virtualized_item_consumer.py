"""Observe one truly offscreen row through paired installed MCP clients."""

import asyncio

from .native_window_discovery_consumer import (
    MARKER_ID, DecoyOracle, Oracle, Recorder, call, find_facts, read_observation,
    require_fresh_pair, state, wait_for_phase, witness_log,
)
from .native_window_read_pair import run
from .native_replacement_verify import require

TOOL = "ui_realize_virtualized_item"
GRID = "DiscoveryVirtualGrid"
NAME = "Virtual row 120"
PROFILE = {"NATIVE_DISCOVERY_VIRTUAL_GRID": "1"}


def grid_sample(raw, *, row_count=160, target_index=120):
    grid = raw.get("virtualGrid")
    require(isinstance(grid, dict) and grid.get("automationId") == GRID and grid.get("rowCount") == row_count and
            type(grid.get("gridInstance")) is int and grid["gridInstance"] > 0,
            "missing owned grid identity")
    for key, index in (("anchor", 0), ("target", target_index)):
        row = grid.get(key)
        require(isinstance(row, dict) and row.get("rowIndex") == index and row.get("name") == f"Virtual row {index}",
                f"wrong fixture data row: {key}")
        container = row.get("containerId")
        require((container is None and row.get("containerMatchesItem") is False) or
                (type(container) is int and container > 0 and row.get("containerMatchesItem") is True),
                f"unproved row container: {key}")
    require(isinstance(grid.get("selectedRowNames"), list), "missing selection receiver sample")
    return grid


class GridOracle(Oracle):
    commands = ("virtual-grid-sample",)

    async def sample(self, bound, wire, label, *, command="virtual-grid-sample", project=grid_sample):
        seq = self.send(command)
        async with asyncio.timeout(15):
            while True:
                raw = read_observation(self.directory)
                if isinstance(raw, dict) and raw.get("seq") == seq:
                    own = state(raw, required=("main",))
                    require(not any(refusal["seq"] == seq for refusal in raw["rejections"]), "fixture refused the grid witness")
                    require(own["pid"] == bound["pid"] and own["started"] == bound["started"] and
                            own["windows"]["main"]["hwnd"] == bound["windows"]["main"]["hwnd"], "grid sample changed lifetime")
                    witness_log(self.directory, label, raw, next_request=wire.next_id)
                    return project(raw)
                await asyncio.sleep(0.08)


def require_realization(before, after, result, lookup):
    require(before["anchor"]["containerId"] is not None and before["target"]["containerId"] is None,
            "precondition did not prove an offscreen row")
    require(after["gridInstance"] == before["gridInstance"] and after["target"]["containerId"] is not None and
            after["selectedRowNames"] == before["selectedRowNames"], "exact row did not enter the same owned grid")
    require(result.get("realized") is True and "bounding_rect" in result and
            result.get("element_id") == after["target"]["automationId"] == "VirtualRow120",
            "the tool did not report a real item")
    require(lookup.get("found") is True and lookup.get("name") == NAME and lookup.get("automationId") == result["element_id"],
            "ordinary MCP lookup did not reach the realized item")


async def journey(wire, fixture, oracle_dir, decoy_dir, framework, side):
    oracle, decoy = GridOracle(oracle_dir), DecoyOracle(decoy_dir)
    recorder = Recorder(framework, side)
    launched = await call(wire, "start_debug", {
        "program": str(fixture), "cwd": str(fixture.parent),
        "env": {**PROFILE, "NATIVE_DISCOVERY_ORACLE_DIR": str(oracle_dir)},
        "pre_build": False, "stop_at_entry": False,
    })
    require(not launched.error and launched.body.get("success") is True, f"{side} refused the owned fixture")
    bound = await wait_for_phase(oracle, "main", required=("main",))
    debuggee = await call(wire, "get_debug_state")
    require(not debuggee.error and debuggee.body.get("debuggeePid") == bound["pid"], f"{side} reported a different target")

    foreign_before = await decoy.bracket()
    require(grid_sample(foreign_before[1])["target"]["containerId"] is None, "foreign row was already realized")
    witness_log(decoy_dir, "before-realization", foreign_before[1], next_request=wire.next_id)
    before = await oracle.sample(bound, wire, "before-realization")
    require(before["anchor"]["containerId"] is not None and before["target"]["containerId"] is None,
            "the fixture did not produce an offscreen row; no realization was dispatched")
    args = {"container_automation_id": GRID, "prop_name": "Name", "value": NAME}
    realized = await call(wire, TOOL, args)
    after = await oracle.sample(bound, wire, "after-realization")
    foreign_realized = await decoy.bracket()
    witness_log(decoy_dir, "after-realization", foreign_realized[1], next_request=wire.next_id)
    require_fresh_pair(foreign_before, foreign_realized, bound)
    require(grid_sample(foreign_realized[1]) == grid_sample(foreign_before[1]), "the realization changed the foreign grid")
    lookup = await call(wire, "ui_find_element", {"name": NAME})
    require(not realized.error, f"{side} realization error: {realized.error}")
    require_realization(before, after, realized.body, find_facts(lookup))

    repeated = await call(wire, TOOL, args)
    require(not repeated.error and repeated.body.get("realized") is True and
            repeated.body.get("element_id") == realized.body["element_id"], "repeated realization changed the reported item")
    require(await oracle.sample(bound, wire, "after-repeat") == after, "repeated realization changed the fixture row")
    for name, changed, reason in (
        ("missing", {"value": "No such virtual row"}, "item not found"),
        ("unsupported", {"container_automation_id": MARKER_ID}, "container does not support ItemContainerPattern"),
    ):
        reply = await call(wire, TOOL, {**args, **changed})
        observed = await oracle.sample(bound, wire, f"after-{name}")
        require(not reply.error and reply.body == {"realized": False, "reason": reason} and observed == after,
                f"{side} did not preserve {name} as a no-effect data result: {reply.body}")
        recorder.record(f"{TOOL}/{name}", "No realization on the owned receiver", reply.body, [reply])

    foreign_after = await decoy.bracket()
    witness_log(decoy_dir, "after-boundaries", foreign_after[1], next_request=wire.next_id)
    require_fresh_pair(foreign_realized, foreign_after, bound)
    require(grid_sample(foreign_after[1]) == grid_sample(foreign_before[1]), "the foreign grid changed")
    recorder.record(f"tool:{TOOL}", "Exact offscreen row was realized and became discoverable",
                    {"row": NAME, "elementId": realized.body["element_id"], "repeated": True}, [realized, lookup, repeated])
    return recorder


if __name__ == "__main__":
    run("NCD-034", (TOOL,), journey, profiles=("primary",), decoy_environment=PROFILE)
