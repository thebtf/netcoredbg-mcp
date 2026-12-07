from __future__ import annotations

import json

import pytest

from .native_protocol_prompt_build import CYCLE, prompt_bindings as build_bindings
from .native_protocol_prompt_console import CONSOLE_CASES, exchanges, requested, require_remaining, tool_body
from .native_protocol_prompt_faults import prompt_bindings as fault_bindings, prompt_params
from .native_protocol_prompt_movement import ARITHMETIC, PROMPTS, bound_params, prompt_bindings
from .native_protocol_prompt_trace import check_clean_slate, rendered_examples
from .native_protocol_prompt_values import bound_params as value_params
from .native_protocol_prompt_values import NUMBERS, performance_gap
from .native_protocol_prompt_values import prompt_bindings as value_bindings


def frame(direction, **fields):
    return {"direction": direction, "text": json.dumps({"jsonrpc": "2.0", **fields})}


def motion_frames():
    def call(request_id, tool):
        return frame("sent", id=request_id, method="tools/call", params={"name": tool, "arguments": {}})

    def reply(request_id, body):
        return frame("received", id=request_id, result={"content": [{"type": "text", "text": json.dumps(body)}]})

    return [call(8, "continue_execution"), call(9, "pause_execution"),
            frame("received", method="notifications/message", params={"data": "Pause requested"}),
            reply(9, {"data": {"success": True, "threadId": 17}}),
            reply(8, {"state": "stopped", "reason": "pause", "thread_id": 17})]


def test_recorded_pause_and_continue_keep_their_own_reversed_replies():
    captured = exchanges(motion_frames())
    move, pause = captured[8], captured[9]
    assert requested(move, "continue_execution", {}) == {}
    assert tool_body(move)["thread_id"] == tool_body(pause)["data"]["threadId"] == 17
    assert move["sent"] < pause["sent"] < pause["received"] < move["received"]


@pytest.mark.parametrize("mutate", [
    lambda rows: rows[:-1],
    lambda rows: [*rows, rows[-1]],
    lambda rows: [rows[-1], *rows[:-1]],
])
def test_recorded_pause_rejects_missing_duplicate_or_premature_reply(mutate):
    with pytest.raises(ValueError):
        exchanges(mutate(motion_frames()))


def rendered_prompts(released):
    debug_continue = ("to resume only that thread" if released else
                      "requests that the adapter resumes all threads; thread_id selects the active thread.")
    return {
        "arithmetic": f"""# Investigation Plan: {ARITHMETIC}

App type: console

## Step 5: Step through
```
step_over()   # follow the flow
step_into()   # enter suspicious functions
step_out()    # exit when you've seen enough
```
""",
        "deadlock": """# Investigation Plan: deadlock

App type: console

## Deadlock Investigation

### Step 1: Pause and inspect all threads
```
pause_execution()
get_threads()
# For each thread:
get_call_stack(thread_id=<each>)
```
""",
        "debug": f"""# .NET Debugger Guide

## Multi-Threaded Debugging
1. get_threads() — see all threads with names
2. get_call_stack(thread_id=N) — inspect a specific thread's stack

Common patterns:
- Wrong thread stopped → continue_execution(thread_id=current) {debug_continue}
""",
        "scenario": f"""# Debug Plan: {ARITHMETIC}

**App type: Console** — breakpoints before or after launch.

## Step 3: Run to breakpoint
```
continue_execution()
```

## Step 5: Iterate
```
step_over()          # follow the flow
step_into()          # enter suspicious function
continue_execution() # jump to next breakpoint
```
""",
    }


def prompt_receipts(rendered):
    def exchange(request_id, params, text):
        return {"request": {"jsonrpc": "2.0", "id": request_id, "method": "prompts/get", "params": params},
                "response": {"jsonrpc": "2.0", "id": request_id, "result": {"messages": [
                    {"role": "user", "content": {"type": "text", "text": text}}]}}}

    return {key: exchange(index, params, rendered[key]) for index, (key, params) in enumerate(PROMPTS.items(), 2)}


@pytest.mark.parametrize("released", [False, True])
def test_movement_bindings_use_actual_console_sections_and_live_thread_id(released):
    bound = prompt_bindings(prompt_receipts(rendered_prompts(released)))
    initial = bound["scenario-start"]["continue_execution"]
    next_breakpoint = bound["scenario"]["continue_execution"]
    assert initial["line"] < next_breakpoint["line"]
    assert next_breakpoint["renderedLine"] == "continue_execution() # jump to next breakpoint"
    assert bound_params(next_breakpoint) == {"name": "continue_execution", "arguments": {}}
    assert bound_params(bound["debug"]["continue_execution"], 17) == {
        "name": "continue_execution", "arguments": {"thread_id": 17},
    }


def test_movement_binding_does_not_accept_ordinary_step_replaced_with_target_selection():
    rendered = rendered_prompts(False)
    rendered["scenario"] = rendered["scenario"].replace("step_into()", "step_into(target_id=17)")
    with pytest.raises(ValueError, match="altered prompt example block"):
        prompt_bindings(prompt_receipts(rendered))


def debug_receipt(text):
    rendered = rendered_prompts(False)
    rendered["debug"] += text
    return prompt_receipts(rendered)["debug"]


def test_value_binding_maps_the_rendered_depth_to_the_live_object():
    render = debug_receipt("""
## The Inspect-Resume Cycle
3b. (Optional) Deep inspection:
   - analyze_collection(ref) — count, nulls, min/max for collections
   - summarize_object(ref, max_depth=2) — flatten nested objects
""")
    examples = value_bindings(render)
    assert value_params(examples["analyze_collection"], 44) == {
        "name": "analyze_collection", "arguments": {"variables_reference": 44},
    }
    assert value_params(examples["summarize_object"], 63) == {
        "name": "summarize_object", "arguments": {"variables_reference": 63, "max_depth": 2},
    }
    with pytest.raises(ValueError, match="live variablesReference"):
        value_params(examples["summarize_object"], True)


def test_reset_binding_rejects_a_render_that_rearms_exception_filters(tmp_path):
    rendered = """
## Tracepoints & Snapshots
1. add_tracepoint(file, line, expression) — logs expression value each time line is hit
2. continue_execution() — let the app run through the tracepoints
3. get_trace_log() — read all logged values in order

## Clean Slate: Always Clear Before Starting Fresh
1. clear_breakpoints() for ALL files that had breakpoints in previous runs
2. configure_exceptions(filters=[]) — remove exception filters
3. clear_trace_log() — remove old tracepoint data
"""
    fixture = tmp_path / "Program.cs"
    examples = rendered_examples(debug_receipt(rendered), fixture, 32)
    assert examples["addTrace"]["params"]["arguments"] == {"file": str(fixture), "line": 32, "expression": "counter"}
    assert examples["clearFilters"]["params"]["arguments"] == {"filters": []}
    with pytest.raises(ValueError, match="altered Debug example: clearFilters"):
        rendered_examples(debug_receipt(rendered.replace("filters=[]", 'filters=["all"]')), fixture, 32)


@pytest.mark.parametrize(("change", "message"), [
    ({"removed": 2}, "three seeded locations"),
    ({"old_entries": []}, "changed history"),
    ({"new_entries": [{"value": "26"}]}, "cleared tracepoint fired"),
])
def test_clean_slate_oracle_rejects_lost_history_and_rearmed_tracepoints(change, message):
    entries = [{"value": "24"}]
    evidence = dict(removed=3, filters=[], first_entries=entries, old_entries=entries, erased=1,
                    cleared_entries=[], new_entries=[])
    check_clean_slate(**evidence)
    with pytest.raises(ValueError, match=message):
        check_clean_slate(**(evidence | change))


def test_rebuild_binding_does_not_stand_in_for_the_no_rebuild_control():
    rendered = """
## Edit-Rebuild-Retest Cycle

After finding and fixing a bug:
1. continue_execution() or stop_debug() — unfreeze the app
2. Edit the source code (your normal editing tools)
3. restart_debug(rebuild=True) — rebuilds and relaunches
4. Breakpoints PERSIST — no need to re-set them

If you need a clean slate:
1. stop_debug()
"""
    bound = build_bindings(debug_receipt(rendered), CYCLE)
    assert bound["rebuild"]["literal"] == "restart_debug(rebuild=True)"
    with pytest.raises(ValueError, match="changed.*rebuild"):
        build_bindings(debug_receipt(rendered.replace("rebuild=True", "rebuild=False")), CYCLE)


@pytest.mark.parametrize("reply", [
    {"state": "stopped", "error": "DAP_EVALUATE_FAILED"},
    {"state": "stopped", "data": {"error": "Evaluation failed"}},
])
def test_performance_refusal_does_not_claim_a_successful_stopped_read(reply):
    detail = reply.get("error") or reply["data"]["error"]
    assert performance_gap(reply) == {"kind": "collection-expression-refused", "detail": detail}
    assert performance_gap({"state": "stopped", "data": {"result": str(len(NUMBERS))}}) is None
    with pytest.raises(ValueError, match="fixture collection"):
        performance_gap({**reply, "data": {**reply.get("data", {}), "result": str(len(NUMBERS))}})
    with pytest.raises(ValueError, match="original stopped session"):
        performance_gap({**reply, "state": "running"})


def test_crash_filter_example_precedes_launch_in_the_installed_prompt():
    message = {
        "role": "user", "content": {"type": "text", "text": """# Investigation Plan: crash

App type: console

## App Crash Investigation

### Step 1: Catch everything
```
configure_exceptions(filters=["all"])
start_debug(program="...", build_project="...")
```

### Step 3: When exception hits
```
get_exception_context()
```

### Step 4: Deeper investigation (if needed)
```
get_variables(ref=...)    # specific scope inspection
get_output_tail(lines=50) # last log messages before crash
```

### Step 5: If no exception caught
```
get_output()  # check for native crash messages
```
"""},
    }
    captured = {"request": {"id": 4, "method": "prompts/get", "params": prompt_params("crash")},
                "response": {"id": 4, "result": {"messages": [message]}}}
    examples = fault_bindings(captured, "crash")
    assert examples["idle-filter"]["line"] < examples["launch"]["line"]
    assert examples["variables"]["literal"] == "get_variables(ref=...)"
    assert examples["no-exception-output"]["literal"] == "get_output()"


def test_consolidated_console_diagnostic_does_not_conflate_recorded_gaps_with_missing_peers():
    record = {label: {side: {"recordedExamples": 2, "gaps": []} for side in ("candidate", "reference")}
              for label in CONSOLE_CASES}
    record["crash"]["candidate"]["gaps"] = [{"kind": "idle-crash-filter-refused"}]
    require_remaining(record)
    selected = {"crash": record["crash"]}
    require_remaining(selected, ("crash",))
    with pytest.raises(ValueError, match="unexpected console journey outcomes"):
        require_remaining(record, ("crash",))
    del record["movement"]["reference"]
    with pytest.raises(ValueError, match="movement: missing peer evidence"):
        require_remaining(record)
