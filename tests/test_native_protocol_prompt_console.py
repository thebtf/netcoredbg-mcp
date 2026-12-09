from __future__ import annotations

import asyncio
import json

import pytest

from .native_protocol_prompt_build import CYCLE, prompt_bindings as build_bindings
from . import native_protocol_prompt_console as console
from .native_install_runner import sha256
from .native_protocol_content import INVESTIGATE_NULL_NEW, INVESTIGATE_NULL_OLD
from .native_protocol_prompt_console import COUNT_CASE, CONSOLE_CASES, exchanges, requested, require_remaining, tool_body, verify_count
from .native_protocol_prompt_faults import prompt_bindings as fault_bindings, prompt_params
from .native_protocol_prompt_movement import ARITHMETIC, PROMPTS, bound_params, prompt_bindings
from .native_protocol_prompt_trace import check_clean_slate, rendered_examples
from .native_protocol_prompt_values import bound_params as value_params
from .native_protocol_prompt_values import NUMBERS, PERFORMANCE, PERFORMANCE_HEADING, performance_binding, performance_gap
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


@pytest.mark.parametrize("released", [True, False])
def test_crash_prompt_binds_each_profile_to_its_own_setup_order(released):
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
    text = message["content"]["text"]
    launch = 'start_debug(program="...", build_project="...")'
    configure = 'configure_exceptions(filters=["all"])'
    stopped_launch = 'start_debug(program="...", build_project="...", stop_at_entry=True)'
    if not released:
        text = text.replace(
            f"### Step 1: Catch everything\n```\n{configure}\n{launch}\n```",
            "### Step 1: Start and configure the debug session\n"
            f"```\n{stopped_launch}\n{configure}\n```\n\n"
            "### Step 2: Reproduce the crash\n```\ncontinue_execution()\n```",
        )
    message["content"]["text"] = text
    captured = {"request": {"id": 4, "method": "prompts/get", "params": prompt_params("crash")},
                "response": {"id": 4, "result": {"messages": [message]}}}
    examples = fault_bindings(captured, "crash")
    if released:
        assert examples["idle-filter"]["line"] < examples["launch"]["line"]
    else:
        assert "idle-filter" not in examples
        assert examples["launch"]["literal"] == stopped_launch
        assert examples["launch"]["line"] < examples["active-filter-setup"]["line"] < examples["reach-throw"]["line"]
        message["content"]["text"] = text.replace(
            f"{stopped_launch}\n{configure}", f"{configure}\n{stopped_launch}",
        )
        with pytest.raises(ValueError, match="reordered example"):
            fault_bindings(captured, "crash")
    assert examples["variables"]["literal"] == "get_variables(ref=...)"
    assert examples["no-exception-output"]["literal"] == "get_output()"


def test_null_render_binds_rebuild_and_preserves_the_archived_mutation_literal():
    prefix = """# Investigation Plan: NullReferenceException

App type: console

## NullReferenceException Investigation

### Step 1: Quick context (one call)
```
get_exception_context()
```

### Step 2: Deeper investigation (if needed)
```
get_scopes(frame_id=...)
get_variables(variables_reference=...)
```

### Step 3: Trace the null backwards
```
add_breakpoint(file="...", line=<assignment_line>)
restart_debug(rebuild=False)
```

"""
    params = {"id": 8, "method": "prompts/get", "params": prompt_params("null")}

    def bind(step):
        message = {"role": "user", "content": {"type": "text", "text": prefix + step}}
        return fault_bindings({"request": params, "response": {"id": 8, "result": {"messages": [message]}}}, "null")

    archived = bind(INVESTIGATE_NULL_OLD.replace("variables_reference=", "ref="))
    assert archived["mutation"]["literal"] == 'set_variable(ref=..., name="suspect", value="new object()")'
    current = bind(INVESTIGATE_NULL_NEW)
    assert "mutation" not in current
    assert current["restart"]["literal"] == "restart_debug(rebuild=False)"
    assert current["rebuild"]["literal"] == "restart_debug(rebuild=True)"
    assert current["restart"]["line"] < current["rebuild"]["line"] < current["resume-fixed"]["line"]
    with pytest.raises(ValueError, match="same-input check"):
        bind(INVESTIGATE_NULL_NEW.replace("Use the same input.", "Use different input."))


@pytest.mark.parametrize(("change", "reason"), [
    ("extra-edit", "more than the diagnosed assignment"),
    ("stale-assembly", "does not prove a rebuild"),
    ("project-change", "does not prove a rebuild"),
    ("early-build", "does not prove a rebuild"),
])
def test_null_replay_rejects_wrong_rebuild_bytes(tmp_path, change, reason):
    before, after = (tmp_path / name for name in ("before", "after"))
    before.mkdir()
    after.mkdir()
    paths = {"source": "Program.cs", "assembly": "fixture.dll", "project": "fixture.csproj"}
    source = b"    object? suspect = FindSuspect(); // NULL_ASSIGNMENT\r\n    witness.Write(\"normal-exit\");\r\n"
    repaired = source.replace(b"FindSuspect()", b"new object()")
    seeded = {"source": source, "assembly": b"seeded DLL", "project": b"unchanged project"}
    for key, raw in seeded.items():
        (before / paths[key]).write_bytes(raw)
    for key, raw in (seeded | {"source": repaired, "assembly": b"rebuilt DLL"}).items():
        (after / paths[key]).write_bytes(raw)
    staged = {key: sha256(before / path) for key, path in paths.items()}
    rebuilt = {key: sha256(after / path) for key, path in paths.items()}
    report = {"staging": staged, "finalStaging": rebuilt, "repair": {
        "beforeRestart": {**staged, "source": rebuilt["source"]}, "rebuilt": rebuilt,
    }}
    console.verify_null_artifacts(before, after, paths, report)

    if change == "early-build":
        report["repair"]["beforeRestart"]["assembly"] = rebuilt["assembly"]
    else:
        key, raw = {"extra-edit": ("source", repaired + b"// unrelated"),
                    "stale-assembly": ("assembly", seeded["assembly"]),
                    "project-change": ("project", b"changed project")}[change]
        (after / paths[key]).write_bytes(raw)
        rebuilt[key] = sha256(after / paths[key])
    with pytest.raises(ValueError, match=reason):
        console.verify_null_artifacts(before, after, paths, report)


def count_capture(tmp_path, *, side="candidate", changed=""):
    capture = tmp_path / side
    capture.mkdir()
    source = tmp_path / "Program.cs"
    source.write_text("oracle.Write(\"after\", collection.Count); // NCD043_LITERAL_COUNT_STOP\n", encoding="utf-8")
    (tmp_path / "fixture.json").write_text(json.dumps({"source": sha256(source), "marker": 1}), encoding="utf-8")
    nonce = "0000000a000000000000000000000000"
    count = 21
    rows = [{"sequence": i, "nonce": nonce, "pid": 72, "birthUnixTicks": 1230000000,
             "phase": phase, "value": count} for i, phase in enumerate(("before", "after"), 1)]
    (capture / "fixture.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    text = ("# Investigation Plan: slow collection processing\n\nApp type: console\n\n"
            f"## Performance Issue Investigation\n\n{PERFORMANCE_HEADING}\n"
            'evaluate_expression("collection.Count")  # large collection?\n')
    if changed == "absent-literal":
        text = text.replace("collection.Count", "numbers.Length")
    frames = [frame("sent", id=2, method="prompts/get", params=PERFORMANCE),
              frame("received", id=2, result={"messages": [{"role": "user", "content": {"type": "text", "text": text}}]})]
    calls = {}

    def tool(label, name, args, body, state="stopped"):
        key = len(calls) + 3
        calls[label] = key
        frames.extend((frame("sent", id=key, method="tools/call", params={"name": name, "arguments": args}),
                       frame("received", id=key, result={"content": [{"type": "text", "text": json.dumps(
                           {"state": state, "data": body})}]})))

    state = {"state": "stopped", "stopReason": "breakpoint", "debuggeePid": 72, "currentThreadId": 4, "lastStopAt": 7}
    tool("set-inspection-breakpoint", "add_breakpoint", {"file": str(source), "line": 1}, {"line": 1}, "idle")
    tool("launch", "start_debug", {"cwd": str(tmp_path), "program": str(tmp_path / "NativeValueApp.dll"),
         "pre_build": False, "env": {"NCD043_LITERAL_COUNT": "1", "NCD040_ORACLE_NONCE": nonce}}, {"success": True}, "running")
    tool("value-stop-1", "get_debug_state", {}, state)
    tool("count-frame", "get_call_stack", {"levels": 1}, {"frames": [{"id": 6, "source": str(source),
         "line": 2 if changed == "unrelated-or-stale-frame" else 1, "name": "NativeValueApp.Program.InspectCount()"}]})
    tool("count-scope", "get_scopes", {"frame_id": 6}, [{"name": "Locals", "variablesReference": 11}])
    tool("count-local", "get_variables", {"variables_reference": 99 if changed == "unrelated-or-stale-local" else 11},
         [{"name": "collection", "type": "System.Collections.Generic.List<int>", "variablesReference": 12}])
    body = {"error": f"{side} refused"} if changed == "refused" else {"result": "22" if changed == "bogus-value" else "21"}
    tool("literal-count", "evaluate_expression", {"expression": "numbers.Length" if changed == "wrong-request" else "collection.Count"}, body)
    tool("count-state-after", "get_debug_state", {}, state | ({"lastStopAt": 8} if changed == "later-stop" else {}))
    tool("count-natural-exit", "continue_execution", {}, {}, "terminated")
    tool("count-retire", "stop_debug", {}, {"success": True}, "idle")
    observation = {"side": side, "calls": calls, "target": [72, 123], "nonce": nonce, "eof": changed != "cleanup",
                   "forced": False, "peerExit": 0, "scenario": {"before": rows[0]}, "failure": None,
                   "cleanup": {"complete": True, "remaining": [], "observed": [{"target": True, "pid": 72, "birth": 123}]}}
    (capture / "frames.json").write_text(json.dumps(frames), encoding="utf-8")
    (capture / "observation.json").write_text(json.dumps(observation), encoding="utf-8")
    return capture, source


@pytest.mark.parametrize(("change", "outcome", "clean"), [
    ("", "observed", "clean"),
    ("absent-literal", "absent-literal", "clean"),
    ("wrong-request", "wrong-request", "clean"),
    ("unrelated-or-stale-frame", "unrelated-or-stale-frame", "clean"),
    ("unrelated-or-stale-local", "unrelated-or-stale-local", "clean"),
    ("later-stop", "unrelated-or-stale-frame", "clean"),
    ("bogus-value", "bogus-value", "clean"),
    ("cleanup", "observed", "unproven"),
])
def test_literal_count_replay_distinguishes_evaluation_and_cleanup(tmp_path, change, outcome, clean):
    result = verify_count(*count_capture(tmp_path, changed=change))
    assert (result["outcome"], result["cleanup"]) == (outcome, clean), result


def test_literal_count_preserves_both_refusals_without_passing(tmp_path):
    peers = {side: verify_count(*count_capture(tmp_path, side=side, changed="refused"))
             for side in ("candidate", "reference")}
    assert {side: (row["outcome"], tool_body(row["evaluation"])["data"]["error"]) for side, row in peers.items()} == {
        "candidate": ("refused", "candidate refused"), "reference": ("refused", "reference refused")}
    with pytest.raises(ValueError, match=r"candidate: refused.*reference: refused"):
        require_remaining({COUNT_CASE: peers}, (COUNT_CASE,))


def test_literal_count_selection_runs_no_other_console_case(tmp_path, monkeypatch):
    async def recorded(*paths_and_peers):
        return {side: verify_count(*count_capture(tmp_path, side=side)) for side in ("candidate", "reference")}

    async def unexpected(*args, **kwargs):
        pytest.fail("A historical console case ran during literal Count capture")

    monkeypatch.setattr(console, "capture_count", recorded)
    for name in ("capture_movement", "capture_values", "capture_trace", "capture_mutable_fixture"):
        monkeypatch.setattr(console, name, unexpected)
    result = asyncio.run(console.capture_remaining(tmp_path, tmp_path, tmp_path, tmp_path,
                         {"candidate": None, "reference": None}, None, (COUNT_CASE,)))
    require_remaining(result, (COUNT_CASE,))


def test_null_replay_never_dispatches_the_frozen_reference_case(monkeypatch):
    async def capture(_checkout, _work, _output, _adapter, peers, *, label, **_options):
        assert label == console.NULL_CASE
        return {side: {"outcome": "source-repaired", "gaps": []} for side in peers}

    monkeypatch.setattr(console, "capture_mutable_fixture", capture)
    selection = (console.NULL_CASE,)
    result = asyncio.run(console.capture_remaining(None, None, None, None,
                         {"candidate": None, "reference": None}, None, selection))
    require_remaining(result, selection)
    result["null"]["candidate"] = {"gaps": [{"kind": "reference-mutation-refused"}]}
    with pytest.raises(ValueError, match="no verified source repair"):
        require_remaining(result, selection)


def test_historical_performance_replay_keeps_its_array_operand(tmp_path):
    capture, _ = count_capture(tmp_path)
    records = exchanges(json.loads((capture / "frames.json").read_bytes()))
    assert performance_binding(records[2])["params"]["arguments"] == {"expression": "numbers.Length"}


def test_literal_query_requires_the_same_sql_and_retains_a_stock_refusal():
    from .native_protocol_prompt_query import evaluation_outcome, query_local

    sql = 'SELECT "q"."Id"\nFROM "QueryRows" AS "q" WHERE "q"."Id" > 42'
    reply = {"state": "stopped", "data": {"type": "string", "result": json.dumps(sql)}}
    assert evaluation_outcome(reply, "candidate", sql) == "observed"
    assert evaluation_outcome({"state": "stopped", "error": "DAP_EVALUATE_FAILED"}, "candidate", sql) == (
        "stock-query-evaluation-refused"
    )
    with pytest.raises(ValueError, match="independently witnessed SQL"):
        evaluation_outcome(reply, "candidate", sql.replace("42", "43"))
    with pytest.raises(ValueError, match="owned stop"):
        evaluation_outcome({**reply, "state": "running"}, "candidate", sql)
    with pytest.raises(ValueError, match="mixed a refusal"):
        evaluation_outcome({**reply, "error": "DAP_EVALUATE_FAILED"}, "candidate", sql)
    exception_type = "System.Reflection.TargetParameterCountException"
    assert evaluation_outcome({**reply, "data": {"type": exception_type, "result": f"{{{exception_type}}}"}},
                              "reference", sql) == "stock-query-evaluation-exception"
    local_reply = {"state": "stopped", "data": [
        {"name": "query", "type": "EntityQueryable<int>", "variablesReference": 2},
        {"name": "sql", "type": "string", "value": json.dumps(sql)},
    ]}
    query_local(local_reply, sql)
    with pytest.raises(ValueError, match="SQL local differs"):
        query_local(local_reply, sql.replace("42", "43"))


@pytest.mark.parametrize("path", ("/hosted/fixture/Program.cs", r"D:\hosted\fixture\Program.cs"))
def test_archived_exception_stack_must_name_its_original_source(path):
    from .native_inspection_runner import top_fixture_frame
    from .native_replacement_verify import target_path

    frame = {"source": {"path": path}, "line": 76, "name": "NativeInspectApp.Program.Throw()"}
    reply = {"state": "stopped", "data": {"frames": [frame]}}
    source = target_path(path)
    assert top_fixture_frame(reply, lambda line: line == 76, source, lambda name: "Throw" in name) == frame
    frame["source"]["path"] = path.replace("fixture", "other")
    with pytest.raises(ValueError, match="Unexpected source or frame"):
        top_fixture_frame(reply, lambda line: line == 76, source, lambda name: "Throw" in name)


def test_query_guide_binds_the_sql_local_and_rejects_a_retained_method_call():
    from .native_protocol_content import INVESTIGATE_QUERY_NEW, INVESTIGATE_QUERY_OLD, explained_body_changes
    from .native_protocol_prompt_query import HEADING, PROMPT, prompt_binding

    header = "# Investigation Plan: slow database query\n\nApp type: console\n\n## Performance Issue Investigation"
    lead = f"{header}\n\n{HEADING}\n```\nget_variables(variables_reference=...)"
    fixed = lead + INVESTIGATE_QUERY_NEW
    old = lead + INVESTIGATE_QUERY_OLD
    request = {"id": 5, "method": "prompts/get", "params": PROMPT}
    block = {"type": "text", "text": fixed}
    exchange = {"request": request, "response": {"id": 5, "result": {"messages": [{"role": "user", "content": block}]}}}
    assert prompt_binding(exchange)["literal"] == "get_variables(variables_reference=...)"
    assert explained_body_changes(old, fixed, prompt_name="investigate", message_index=0) == [
        "investigate-read-compiled-query-sql"]
    assert explained_body_changes(old, fixed.replace("next line", "previous line"),
                                  prompt_name="investigate", message_index=0) is None
    block["text"] = fixed + '\nevaluate_expression("query.ToQueryString()")  # stale example'
    with pytest.raises(ValueError, match="still invokes the query"):
        prompt_binding(exchange)


def test_post_exit_output_requires_original_marker_without_an_exception_stop():
    from .native_protocol_prompt_faults import require_exit_output_motion, require_exit_output_text

    reply = {"state": "terminated", "timed_out": False, "exit_code": 23}
    require_exit_output_motion(reply, released=False)
    require_exit_output_motion({**reply, "state": "running"}, released=True)
    with pytest.raises(ValueError, match="without an exception stop"):
        require_exit_output_motion({**reply, "state": "stopped", "reason": "exception"})
    with pytest.raises(ValueError, match="without an exception stop"):
        require_exit_output_motion({**reply, "exit_code": 0})

    rows = [{"pid": 123, "birthUnixTicks": 12340000, "phase": phase}
            for phase in ("exit-output-ready", "exit-with-diagnostic")]
    output = "NCD043:this-run:123:12340000:exit-with-diagnostic\nNCD043:this-run:123:12340000:exit-output-ready"
    require_exit_output_text({"data": {"output": output}}, "this-run", rows)
    with pytest.raises(ValueError, match="original fixture journal"):
        require_exit_output_text({"data": {"output": output.replace(":123:", ":124:")}}, "this-run", rows)
    with pytest.raises(ValueError, match="original fixture journal"):
        require_exit_output_text({"data": {"output": output.splitlines()[1]}}, "this-run", rows)


def test_consolidated_console_diagnostic_does_not_conflate_recorded_gaps_with_missing_peers():
    record = {label: {side: {"recordedExamples": 2, "gaps": []} for side in ("candidate", "reference")}
              for label in CONSOLE_CASES}
    record["null"] = {"candidate": {"outcome": "source-repaired", "gaps": []}}
    record["exit-output"] = {side: {"outcome": "exit-output-observed"} for side in ("candidate", "reference")}
    record["literal-query"] = {"candidate": {"outcome": "observed"}}
    record["crash"]["candidate"]["gaps"] = [{"kind": "idle-crash-filter-refused"}]
    require_remaining(record)
    selected = {"crash": record["crash"]}
    require_remaining(selected, ("crash",))
    with pytest.raises(ValueError, match="unexpected console journey outcomes"):
        require_remaining(record, ("crash",))
    del record["movement"]["reference"]
    with pytest.raises(ValueError, match="movement: missing peer evidence"):
        require_remaining(record)
