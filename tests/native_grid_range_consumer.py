"""Observe actual range selection on owned WPF data in installed MCP clients."""

from .native_grid_reads_consumer import action_body
from .native_replacement_verify import require
from .native_virtualized_item_consumer import GRID, PROFILE, GridOracle, grid_sample
from .native_window_discovery_consumer import DecoyOracle, Recorder, call, require_fresh_pair, wait_for_phase, witness_log
from .native_window_read_pair import run

TOOL = "ui_grid"
ACTION = "select_range"


async def journey(wire, fixture, oracle_dir, decoy_dir, framework, side):
    owned, foreign = GridOracle(oracle_dir), DecoyOracle(decoy_dir)
    recorder = Recorder(framework, side)
    launched = await call(wire, "start_debug", {"program": str(fixture), "cwd": str(fixture.parent),
        "env": {**PROFILE, "NATIVE_DISCOVERY_ORACLE_DIR": str(oracle_dir)}, "pre_build": False, "stop_at_entry": False})
    require(not launched.error and launched.body.get("success") is True, "the installed client did not start the fixture")
    bound = await wait_for_phase(owned, "main", required=("main",))
    state = await call(wire, "get_debug_state")
    require(not state.error and state.body.get("debuggeePid") == bound["pid"], "wrong bound debuggee")
    foreign_before = await foreign.bracket()
    witness_log(decoy_dir, "range:foreign-before", foreign_before[1], next_request=wire.next_id)
    before = await owned.sample(bound, wire, "range:before")
    require(before["selectedRowNames"] == [] and before["anchor"]["containerMatchesItem"], "fixture did not expose the unselected grid")
    args = {"action": ACTION, "automation_id": GRID, "columns": ["Name"], "start_index": 1, "end_index": 2}
    reply = await call(wire, TOOL, args)
    after = await owned.sample(bound, wire, "range:after")
    foreign_after = await foreign.bracket()
    witness_log(decoy_dir, "range:foreign-after", foreign_after[1], next_request=wire.next_id)
    require_fresh_pair(foreign_before, foreign_after, bound)
    require(grid_sample(foreign_before[1]) == grid_sample(foreign_after[1]), "another process's grid changed during selection")
    selected = action_body(reply, ACTION, ACTION)
    names = ["Virtual row 1", "Virtual row 2"]
    require(after["gridInstance"] == before["gridInstance"] and after["selectedRowNames"] == names,
            "the exact range was not selected on the original receiver")
    require(selected.get("confirmed_selection") is True and selected.get("observed_selected_indices") == [1, 2] and
            [r["cells"].get("Name") for r in selected["selected_rows"]] == names,
            "the public result does not match the actual received selection")
    denied = await call(wire, TOOL, {**args, "start_index": 120, "end_index": 121})
    terminal = await owned.sample(bound, wire, "range:out-of-viewport")
    denial = action_body(denied, ACTION, ACTION, "AMBIGUOUS")
    require(denial.get("selection_mutated") is False and terminal == after, "out-of-viewport range caused an effect")
    foreign_terminal = await foreign.bracket()
    witness_log(decoy_dir, "range:foreign-terminal", foreign_terminal[1], next_request=wire.next_id)
    require_fresh_pair(foreign_after, foreign_terminal, bound)
    require(grid_sample(foreign_after[1]) == grid_sample(foreign_terminal[1]), "another process's selection changed")
    recorder.record(f"tool:{TOOL}", "The receiver selected exactly two owned rows", {
        "indices": selected["observed_selected_indices"], "selection": names, "outOfViewport": denial,
    }, [reply, denied])
    return recorder


if __name__ == "__main__":
    run("NCD-034", (TOOL,), journey, profiles=("primary",), scope="grid-selection", decoy_environment=PROFILE)
