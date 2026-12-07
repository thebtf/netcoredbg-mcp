from __future__ import annotations

import json

import pytest

from .native_protocol_prompt_console import exchanges, requested, tool_body
from .native_protocol_prompt_movement import ARITHMETIC, PROMPTS, bound_params, prompt_bindings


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
