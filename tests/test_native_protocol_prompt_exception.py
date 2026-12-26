"""Offline controls for the installed Exception prompt's raw evidence."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from . import native_protocol_prompt_exception as probe
from .installed_reference_consumer import PROTOCOL
from .native_inspection_oracle import PHASES
from .test_native_protocol_prompt_examples import frame, replace_frame, replace_payload

GUIDE = """## Exception Investigation Protocol

### Quick Path: One Call (preferred)
```
get_exception_context()
```

### Step 1: Get Exception Details
```
get_exception_info()
```

### Step 2: Get Stack Trace
```
get_call_stack()
```

### Step 3: Inspect Local State
```
get_scopes(frame_id=<from step 2>)
get_variables(variables_reference=<from scopes>)
```

### Step 4: Check Recent Output
```
get_output_tail(lines=30)
```

### Step 6: Decision
- set_variable(...) — modify a value and continue (test hypothesis)

### If No Exception Was Caught
If the app crashes without the debugger stopping:
```
configure_exceptions(filters=["all"])
restart_debug()
```
"""
INVESTIGATE = """# Investigation Plan: InvalidOperationException

App type: console

## InvalidOperationException Investigation

### Step 1: Quick context (one call)
```
get_exception_context()
```

### Step 2: Deeper investigation (if needed)
```
get_variables(variables_reference=...)
```
"""
SCENARIO = """# Debug Plan: InvalidOperationException

**App type: Console** — breakpoints before or after launch.

## Step 1: Start debug session
```
start_debug(program="bin/Debug/<framework>/App.dll", build_project="App.csproj", pre_build=True, stop_at_entry=True)
```
## Step 2: Set breakpoints
```
add_breakpoint(file="{source}", line=<suspected_line>)
```
## Step 3: Run to breakpoint
```
continue_execution()
```
## Step 4: Inspect state
```
get_call_stack()           # where are we?
get_scopes(frame_id=...)   # scope references
get_variables(variables_reference=...)     # actual values
get_output_tail(lines=20)  # recent log output
```
## Step 5: Iterate
```
continue_execution() # jump to next breakpoint
```
## Step 6: Clean up
```
stop_debug()
```
"""
MISTAKES = '''# Debugging Anti-Patterns

## 2. Polling for state

WRONG:
```
continue_execution()   # before v0.2: returned immediately, needed polling
get_debug_state()      # running...
get_debug_state()      # running...
get_debug_state()      # stopped!
```

CORRECT:
```
continue_execution()   # BLOCKS until stopped. One call. Done.
```

## 3. Using stale variable references

WRONG:
```
scopes = get_scopes(frame_id=1)
vars = get_variables(variables_reference=42)
continue_execution()         # refs invalidated!
get_variables(variables_reference=42)        # GARBAGE or error
```

CORRECT:
```
continue_execution()
new_scopes = get_scopes(frame_id=...)   # fresh refs
get_variables(variables_reference=new_scopes["data"][0]["variablesReference"])    # valid
```

## 4. Telling user to "check the console"

WRONG:
```
"Check the debug output for errors"
```

CORRECT:
```
output = get_output_tail(lines=30)
"The app logged: 'Connection timeout after 30s to database server'"
```

## 5. Leaving the app frozen at breakpoint

WRONG:
```
get_call_stack()
get_variables(variables_reference=...)
# ... thinking for 30 seconds while app is frozen ...
```

CORRECT:
```
get_call_stack()
get_variables(variables_reference=...)
continue_execution()  # resume THEN think about findings
```

## 6. Guessing instead of inspecting

WRONG:
```
"The variable is probably null because the constructor didn't initialize it"
```

CORRECT:
```
get_variables(variables_reference=...)
"The variable `customer` IS null. The `LoadCustomer()` returned null
because the query found 0 results for ID=42."
```

## 8. Ignoring build warnings

WRONG:
```
# Build succeeded, moving on...
```

CORRECT:
```
get_build_diagnostics()
# CS8602: Possible null reference. Line 42 in Service.cs
# THAT'S why — nullable dereference the compiler warned about!
```

## 9. Not reading source context from execution response

WRONG:
```
continue_execution()
# Response has location + source_context but agent ignores it
# Reads the entire file separately
```

CORRECT:
```
continue_execution()
# Response: stopped at Service.cs:42, source_context shows 5 lines around it
# Already have the context — no need to read the file
```
'''
NONCE = "a" * 32
PID = 2345
BIRTH = 101.0
THREAD = 82
B_PHASES = PHASES["inspection-b"][:PHASES["inspection-b"].index("throw-caught-1") + 1]


def rendered(text):
    return {"messages": [{"role": role, "content": {"type": "text", "text": body}}
                         for role, body in (("user", "The debugger stopped on an exception."),
                                            ("assistant", "I'll investigate. Let me gather details."), ("user", text))]}


def journal_text(phases, *, pid=PID, birth=BIRTH):
    return "".join(json.dumps({"nonce": NONCE, "pid": pid, "birthUnixTicks": int(birth * 10_000_000),
                              "sequence": i, "thread": "inspection-b", "managedThreadId": 5,
                              "phase": phase, "value": None}) + "\n" for i, phase in enumerate(phases, 1))


@pytest.fixture
def evidence(tmp_path):
    root = tmp_path / "fixture"
    source = str(root / "Program.cs")
    workspace = str(tmp_path / "run")
    prepared = {"program": str(root / "bin" / "NativeInspectApp.dll"), "source": source,
                "buildProject": str(root / "NativeInspectApp.csproj"), "setupLine": 77, "throwLine": 104, "restartLine": 70}
    frames, exchanges, ids = [], [], {}

    def add(method, params, result):
        request_id = len(exchanges) + 1
        req = {"method": method, "params": params, "id": request_id}
        reply = {"result": result, "id": request_id}
        exchanges.append({"request": req, "response": reply})
        frames.extend((frame("sent", req), frame("received", reply)))
        return request_id

    def tool(label, name=None, state="stopped", body=None, *, arguments=None, **fields):
        params = {"name": name or label, "arguments": arguments or {}}
        if label == "start_debug":
            params["_meta"] = {"progressToken": "owned-exception-start"}
        result = {"state": state, "data": body, **fields}
        ids[label] = add("tools/call", params, {"content": [{"type": "text", "text": json.dumps(result)}]})

    add("initialize", {"protocolVersion": PROTOCOL}, {"protocolVersion": PROTOCOL})
    frames.append(frame("sent", {"method": "notifications/initialized", "params": {}}))
    ids["prompt"] = add("prompts/get", {"name": "debug-exception"}, rendered(GUIDE))
    for name, arguments, text in (
        ("investigate", {"symptom": "InvalidOperationException", "app_type": "console"}, INVESTIGATE),
        ("debug-scenario", {"problem": "InvalidOperationException", "app_type": "console", "file_hint": source},
         SCENARIO.format(source=source)),
        ("debug-mistakes", {}, MISTAKES),
    ):
        ids[name] = add("prompts/get", {"name": name, **({"arguments": arguments} if arguments else {})},
                        {"messages": [{"role": "user", "content": {"type": "text", "text": text}}]})
    tool("start_debug", state="running", body={"success": True}, arguments={
        "program": prepared["program"], "cwd": str(root), "pre_build": True, "stop_at_entry": True,
        "build_project": prepared["buildProject"], "build_configuration": "Debug",
        "env": {"NCD038_ORACLE_DIR": workspace, "NCD038_ORACLE_NONCE": NONCE},
    })
    entry = {"state": "stopped", "stopReason": "entry", "currentThreadId": 81, "debuggeePid": PID, "lastStopAt": 110.0}
    thrown = {**entry, "stopReason": "exception", "currentThreadId": THREAD, "lastStopAt": 112.0}
    tool("entry-running", "get_debug_state", state="running",
         body={**entry, "state": "running", "stopReason": None, "lastStopAt": None})
    tool("entry-state", "get_debug_state", body=entry)
    tool("get_build_diagnostics", body={"success": True, "command": "build", "projectPath": prepared["buildProject"],
                                        "configuration": "Debug", "errorCount": 0, "warningCount": 0})
    tool("post-diagnostics-entry-state", "get_debug_state", body=entry)
    tool("add_breakpoint", arguments={"file": source, "line": 77})
    worker = "NativeInspectApp.Program.WorkerB()"
    fixture = Path(__file__).parent / "fixtures" / "NativeInspectApp" / "Program.cs"
    source_lines = fixture.read_text(encoding="utf-8-sig").splitlines()
    source_context = [{"line": i, "text": source_lines[i - 1], "current": i == 77} for i in range(72, 83)]
    tool("checkpoint", "continue_execution", reason="breakpoint", thread_id=THREAD, timed_out=False,
         location={"file": source, "line": 77, "function": worker, "source_context": source_context})
    tool("enable", "configure_exceptions", body={"configured": True, "filters": ["all"]}, arguments={"filters": ["all"]})
    tool("checkpoint-stack", "get_call_stack", body={"frames": [{"id": 161, "name": worker, "source": source, "line": 77}]})
    tool("checkpoint-scopes", "get_scopes", arguments={"frame_id": 161}, body=[{"name": "Locals", "variablesReference": 706}])
    tool("checkpoint-variables", "get_variables", arguments={"variables_reference": 706},
         body=[{"name": "oracle", "value": "{NativeInspectApp.Program.Oracle}"}])
    top = {"id": 171, "name": "NativeInspectApp.Program.Throw()", "source": source, "line": 104}
    tool("throw", "continue_execution", reason="exception", thread_id=THREAD, timed_out=False,
         location={"file": source, "line": 104, "function": top["name"]})
    tool("exception-state", "get_debug_state", body=thrown)
    local = {"name": "episode", "value": '"caught-1"', "type": "string"}
    info = {"breakMode": "always", "details": {"message": "outer-caught-1", "fullTypeName": "System.InvalidOperationException",
                                              "innerException": [{"message": "inner-caught-1"}]}}
    more = [{"id": 172 + i, "name": "NativeInspectApp.Program.WorkerBAtDepth()", "source": source, "line": 62}
            for i in range(9)]
    tool("get_exception_context", body={"threadId": THREAD, "exception": info, "totalFrames": 10,
                                       "frames": [{**top, "variables": {"Locals": [local]}}, *more],
                                       "innerExceptions": [{"depth": 1, "type": '"System.ArgumentException"',
                                                            "message": '"inner-caught-1"'}]})
    tool("get_exception_info", body=info)
    tool("get_call_stack", body={"frames": [top, *more]})
    tool("get_scopes", arguments={"frame_id": 171}, body=[{"name": "Locals", "variablesReference": 907}])
    tool("get_variables", arguments={"variables_reference": 907}, body=[{**local, "variablesReference": 0}])
    output = "\n".join(f"NCD038:{phase}" for phase in B_PHASES)
    tool("get_output_tail", arguments={"lines": 30}, body={"output": output, "total_lines": len(B_PHASES),
                                                          "returned_lines": len(B_PHASES)})
    tool("final-state", "get_debug_state", body=thrown)
    tool("recovery-configure", "configure_exceptions", body={"configured": True, "filters": ["all"]},
         arguments={"filters": ["all"]})
    tool("restart_debug", body={"success": True, "program": prepared["program"]})
    restarted = {**entry, "debuggeePid": PID + 1, "lastStopAt": 122.0}
    tool("restart-entry", "get_debug_state", body=restarted)
    tool("restart-entry-tail", "get_output_tail", arguments={"lines": 30},
         body={"output": "", "total_lines": 0, "returned_lines": 0})
    tool("restart-breakpoint", "add_breakpoint", arguments={"file": source, "line": 70})
    tool("restart-continue", "continue_execution", reason="breakpoint", thread_id=THREAD, timed_out=False,
         location={"file": source, "line": 70, "function": worker})
    tool("restart-state", "get_debug_state", body={**restarted, "stopReason": "breakpoint",
                                                   "currentThreadId": THREAD, "lastStopAt": 124.0})
    tool("restart-tail", "get_output_tail", arguments={"lines": 30},
         body={"output": "NCD038:b-ready", "total_lines": 1, "returned_lines": 1})
    tool("stop_debug", state="idle")
    identity = {"pid": PID, "createTime": BIRTH, "error": None}
    restart_identity = {"pid": PID + 1, "createTime": 121.0, "error": None}
    original = journal_text(B_PHASES)
    fresh = journal_text(("b-ready",), pid=restart_identity["pid"], birth=restart_identity["createTime"])
    journal = {"entry": "", "exception": original, "retired": original, "restartEntry": "",
               "restartBreakpoint": fresh, "cleanup": fresh}
    serial = iter(exchanges[1:])

    async def call(_method, _params):
        return next(serial)

    async def witness(phase):
        return journal[phase]

    def bind(_state, *, restarted):
        return restart_identity if restarted else identity

    observation = asyncio.run(probe.exercise(call, bind, witness, prepared, workspace, NONCE))
    return {"frames": frames, "ids": ids,
            "promptException": {"prepared": prepared, "launchTime": 100, "error": None, "builtProgramSha256": "f" * 64,
                                "workspace": workspace, "nonce": NONCE, "journal": journal, "identity": identity,
                                "restartTime": 120.0, "restartIdentity": restart_identity,
                                "retirement": {**identity, "terminated": True},
                                "cleanup": {**restart_identity, "terminated": True}, "observed": observation},
            "eof": {"forced": False, "natural": True, "exit_code": 0, "remaining_observed_processes": 0,
                    "stdout_residue": ""}}


def verify(evidence, *, released=False):
    record = evidence["promptException"]
    return asyncio.run(probe.verify(evidence, record["prepared"], Path(record["workspace"]), released=released))


def test_diagnostics_wait_for_the_owned_entry_stop(evidence):
    result = verify(evidence)
    ids = evidence["ids"]
    diagnostics = result["debugMistakes"]["8"]["get_build_diagnostics"]
    assert ids["entry-running"] < ids["entry-state"] < diagnostics["toolRequestId"] < ids["post-diagnostics-entry-state"]


def test_diagnostics_refusal_is_retained_at_the_owned_entry_stop(evidence):
    replace_payload(evidence, evidence["ids"]["get_build_diagnostics"],
                    lambda row: row.update(error="Debug session changed before diagnostics completed."))
    with pytest.raises(ValueError, match=r"get_build_diagnostics was refused: Debug session changed before diagnostics completed"):
        verify(evidence)


def test_diagnostics_require_an_entry_stop(evidence):
    replace_payload(evidence, evidence["ids"]["entry-state"],
                    lambda row: row["data"].update(stopReason="breakpoint"))
    with pytest.raises(ValueError, match="missing owned entry stop"):
        verify(evidence)


def test_diagnostics_reject_a_different_entry_stop(evidence):
    replace_payload(evidence, evidence["ids"]["post-diagnostics-entry-state"],
                    lambda row: row["data"].update(lastStopAt=111.0))
    with pytest.raises(ValueError, match="build diagnostics did not stay on the owned entry stop"):
        verify(evidence)


def test_replay_binds_rendered_examples_and_observed_references(evidence):
    result = verify(evidence)
    assert [(label, row["messageIndex"], row["toolRequestId"], row["params"]["arguments"])
            for label, row in result["examples"].items()] == [
                ("context", 2, evidence["ids"]["get_exception_context"], {}),
                ("info", 2, evidence["ids"]["get_exception_info"], {}),
                ("stack", 2, evidence["ids"]["get_call_stack"], {}),
                ("scopes", 2, evidence["ids"]["get_scopes"], {"frame_id": 171}),
                ("variables", 2, evidence["ids"]["get_variables"], {"variables_reference": 907}),
                ("tail", 2, evidence["ids"]["get_output_tail"], {"lines": 30}),
            ]


def test_console_plans_reuse_the_observed_fixture_calls(evidence):
    plans = verify(evidence)["consolePlans"]
    prepared, ids = evidence["promptException"]["prepared"], evidence["ids"]
    investigate = plans["investigate"]
    assert [(name, row["promptRequestId"], row["toolRequestId"]) for name, row in investigate.items()] == [
        ("get_exception_context", ids["investigate"], ids["get_exception_context"]),
        ("get_variables", ids["investigate"], ids["get_variables"]),
    ]
    scenario = plans["debug-scenario"]
    assert {name: row["toolRequestId"] for name, row in scenario.items()} == {
        "start_debug": ids["start_debug"], "add_breakpoint": ids["add_breakpoint"],
        "continue_execution": ids["checkpoint"], "get_call_stack": ids["get_call_stack"],
        "get_scopes": ids["get_scopes"], "get_variables": ids["get_variables"], "stop_debug": ids["stop_debug"],
    }
    launch = scenario["start_debug"]["params"]["arguments"]
    assert (launch["program"], launch["build_project"], launch["pre_build"]) == (
        prepared["program"], prepared["buildProject"], True,
    )
    assert scenario["add_breakpoint"]["params"]["arguments"] == {
        "file": prepared["source"], "line": prepared["setupLine"],
    }
    assert scenario["get_scopes"]["params"]["arguments"] == {"frame_id": 171}
    assert investigate["get_variables"]["params"]["arguments"] == {"variables_reference": 907}
    assert scenario["get_variables"]["params"]["arguments"] == {"variables_reference": 907}


def test_mistakes_correct_blocks_bind_distinct_stops_and_actual_calls(evidence):
    result, ids = verify(evidence), evidence["ids"]
    plans = result["debugMistakes"]
    assert [[anchor["toolRequestId"] for anchor in plan.values()] for plan in plans.values()] == [
        [ids["checkpoint"]],
        [ids["throw"], ids["get_scopes"], ids["get_variables"]],
        [ids["get_output_tail"]],
        [ids["checkpoint-stack"], ids["checkpoint-variables"], ids["throw"]],
        [ids["get_variables"]],
        [ids["get_build_diagnostics"]],
        [ids["checkpoint"]],
    ]
    rendered_lines = MISTAKES.splitlines()
    for plan in plans.values():
        for row in plan.values():
            assert (row["promptRequestId"], row["block"]) == (ids["debug-mistakes"], "CORRECT")
            assert rendered_lines[row["line"] - 1][row["column"] - 1:].startswith(row["literal"])
    assert plans["3"]["get_scopes"]["frameRequestId"] == ids["get_call_stack"]
    assert plans["3"]["get_variables"]["params"]["arguments"] == {"variables_reference": 907}
    assert plans["4"]["get_output_tail"]["params"]["arguments"] == {"lines": 30}
    assert plans["5"]["get_variables"]["scopesRequestId"] == ids["checkpoint-scopes"]
    assert plans["5"]["get_variables"]["params"]["arguments"] == {"variables_reference": 706}


@pytest.mark.parametrize("original, altered", [
    ("CORRECT:\n```\ncontinue_execution()   # BLOCKS until stopped. One call. Done.",
     "CORRECT:\n```\ncontinue_execution()   # before v0.2: returned immediately, needed polling\nget_debug_state()"),
    ('variables_reference=new_scopes["data"][0]["variablesReference"]', "variables_reference=42"),
    ('variables_reference=new_scopes["data"][0]["variablesReference"]', "ref=new_scopes[0].ref"),
    ("output = get_output_tail(lines=30)", "output = get_output_tail(lines=31)"),
    ("CORRECT:\n```\nget_call_stack()", "WRONG:\n```\nget_call_stack()"),
])
def test_mistakes_rejects_substituted_wrong_block_or_altered_correct_operand(evidence, original, altered):
    replace_frame(evidence, "received", evidence["ids"]["debug-mistakes"], lambda row:
                  row["result"]["messages"][0]["content"].update(text=MISTAKES.replace(original, altered)))
    with pytest.raises(ValueError, match="WRONG/CORRECT|altered CORRECT"):
        verify(evidence)


def test_mistakes_rejects_variable_reference_from_the_previous_stop(evidence):
    replace_frame(evidence, "sent", evidence["ids"]["get_variables"],
                  lambda row: row["params"]["arguments"].update(variables_reference=706))
    with pytest.raises(ValueError, match="expected tools/call.*get_variables"):
        verify(evidence)


@pytest.mark.parametrize("call, change, message", [
    ("checkpoint", lambda row: row.update(timed_out=True), "fixture checkpoint"),
    ("checkpoint-variables", lambda row: row.update(data=[{"name": "oracle", "value": "null"}]), "fixture oracle"),
    ("get_build_diagnostics", lambda row: row["data"].update(warningCount=1), "warning details"),
    ("checkpoint", lambda row: row["location"].pop("source_context"), "exact fixture source context"),
    ("get_scopes", lambda row: row["data"].insert(0, {"name": "Stale", "variablesReference": 706}), "first scope"),
])
def test_wrong_tool_result_cannot_substitute_for_correct_example(evidence, call, change, message):
    replace_payload(evidence, evidence["ids"][call], change)
    with pytest.raises(ValueError, match=message):
        verify(evidence)


def test_released_ref_is_retained_but_the_issued_operand_is_canonical(evidence):
    old, corrected = "get_variables(ref=...)", "get_variables(variables_reference=...)"
    for name in ("investigate", "debug-scenario"):
        replace_frame(evidence, "received", evidence["ids"][name], lambda row:
            row["result"]["messages"][0]["content"].update(text=row["result"]["messages"][0]["content"]["text"]
                .replace(corrected, old).replace(", stop_at_entry=True", "")))
        original = evidence["promptException"]["observed"]["consolePlans"][name]["get_variables"]
        original.update(literal=old, renderedLine=original["renderedLine"].replace(corrected, old),
                        argumentCorrection={"released": "ref", "issued": "variables_reference"})
    start = evidence["promptException"]["observed"]["consolePlans"]["debug-scenario"]["start_debug"]
    for key in ("literal", "renderedLine"):
        start[key] = start[key].replace(", stop_at_entry=True", "")
    corrected_fresh = 'get_variables(variables_reference=new_scopes["data"][0]["variablesReference"])'
    old_fresh = "get_variables(ref=new_scopes[0].ref)"
    replace_frame(evidence, "received", evidence["ids"]["debug-mistakes"], lambda row:
                  row["result"]["messages"][0]["content"].update(text=MISTAKES.replace(corrected_fresh, old_fresh).replace(corrected, old)))
    mistakes = evidence["promptException"]["observed"]["debugMistakes"]
    for section, literal in (("3", old_fresh), ("5", old), ("6", old)):
        anchor = mistakes[section]["get_variables"]
        anchor.update(renderedLine=anchor["renderedLine"].replace(anchor["literal"], literal), literal=literal,
                      argumentCorrection={"released": "ref", "issued": "variables_reference"})
    mistakes["3"]["get_variables"]["argumentCorrection"].update(
        releasedSelector="new_scopes[0].ref", issuedSelector='new_scopes["data"][0]["variablesReference"]')
    with pytest.raises(ValueError, match="missing, altered or repeated investigate example"):
        verify(evidence)
    result = verify(evidence, released=True)
    anchor = result["debugMistakes"]["3"]["get_variables"]
    assert anchor["literal"] == old_fresh
    assert anchor["params"]["arguments"] == {"variables_reference": 907}
    for plan in result["consolePlans"].values():
        assert plan["get_variables"]["literal"] == old
        assert plan["get_variables"]["params"]["arguments"] == {"variables_reference": 907}


@pytest.mark.parametrize("prompt, original, altered", [
    ("investigate", "## InvalidOperationException Investigation", "## NullReferenceException Investigation"),
    ("investigate", "get_variables(variables_reference=...)", "get_variables(variables_reference=908)"),
    ("debug-scenario", "{source}", "Unrelated.cs"),
    ("debug-scenario", ", stop_at_entry=True", ""),
])
def test_console_plan_rejects_wrong_playbook_or_rendered_operand(evidence, prompt, original, altered):
    prepared = evidence["promptException"]["prepared"]
    replace_frame(evidence, "received", evidence["ids"][prompt], lambda row: row["result"]["messages"][0]["content"].update(
        text=row["result"]["messages"][0]["content"]["text"].replace(original.format(source=prepared["source"]), altered)))
    with pytest.raises(ValueError, match=prompt):
        verify(evidence)


@pytest.mark.parametrize("original, changed, message", [
    ("get_exception_info()", "get_exception_info(thread_id=82)", "example: info"),
    ("get_output_tail(lines=30)", "get_output_tail(lines=50)", "example: tail"),
    ("```\nget_exception_context()\n```", "get_exception_context()", "example block"),
    ("<from scopes>", "907", "example: variables"),
])
def test_forged_rendered_example_is_rejected(evidence, original, changed, message):
    replace_frame(evidence, "received", evidence["ids"]["prompt"],
                  lambda row: row.update(result=rendered(GUIDE.replace(original, changed))))
    with pytest.raises(ValueError, match=message):
        verify(evidence)


@pytest.mark.parametrize("call, argument, value", [("get_scopes", "frame_id", 172),
                                                 ("get_variables", "variables_reference", 908),
                                                 ("get_output_tail", "lines", 29)])
def test_forged_tool_operands_do_not_match_raw_evidence(evidence, call, argument, value):
    replace_frame(evidence, "sent", evidence["ids"][call],
                  lambda row: row["params"]["arguments"].update({argument: value}))
    with pytest.raises(ValueError, match=f"expected tools/call.*{call}"):
        verify(evidence)


@pytest.mark.parametrize("call, change, message", [
    ("get_exception_info", lambda row: row["data"]["details"].update(message="outer-caught-2"), "wrong exception payload"),
    ("get_exception_context", lambda row: row["data"].update(threadId=83), "wrong exception-context"),
    ("get_call_stack", lambda row: row["data"]["frames"][0].update(line=103), "unexpected source or frame"),
    ("get_variables", lambda row: row["data"][0].update(value='"caught-2"'), "manual variables"),
    ("get_output_tail", lambda row: row["data"].update(output=row["data"]["output"].replace("throw-caught-1", "throw-caught-2")), "journaled throw"),
    ("final-state", lambda row: row["data"].update(lastStopAt=113), "original throw"),
    ("stop_debug", lambda row: row.update(state="stopped"), "return the exception session to idle"),
])
def test_forged_reply_cannot_prove_the_owned_throw(evidence, call, change, message):
    replace_payload(evidence, evidence["ids"][call], change)
    with pytest.raises(ValueError, match=f"(?i){message}"):
        verify(evidence)


def test_journal_which_caught_the_exception_does_not_prove_an_outstanding_throw(evidence):
    evidence["promptException"]["journal"]["exception"] = journal_text((*B_PHASES, "catch-caught-1"))
    with pytest.raises(ValueError, match="outstanding caught throw"):
        verify(evidence)


def test_clean_eof_without_observed_fixture_termination_is_not_cleanup(evidence):
    evidence["promptException"]["cleanup"]["pid"] += 1
    with pytest.raises(ValueError, match="fixture was not observed gone"):
        verify(evidence)


def test_restart_cannot_let_the_original_fixture_advance_past_the_throw(evidence):
    evidence["promptException"]["journal"]["retired"] = journal_text((*B_PHASES, "catch-caught-1"))
    with pytest.raises(ValueError, match="advanced past the original throw"):
        verify(evidence)


def test_recovery_binds_the_rendered_pair_and_two_observed_lifetimes(evidence):
    result, ids = verify(evidence), evidence["ids"]
    configure, restart = result["recovery"]["examples"].values()
    assert configure["params"] == {"name": "configure_exceptions", "arguments": {"filters": ["all"]}}
    assert configure["toolRequestId"] == ids["recovery-configure"] != ids["enable"]
    assert restart["params"] == {"name": "restart_debug", "arguments": {}}
    assert restart["toolRequestId"] == ids["restart_debug"]
    assert result["recovery"]["tailRequestId"] == ids["restart-tail"]
    assert result["retirement"]["createTime"] == BIRTH
    assert result["restartIdentity"]["pid"] == result["cleanup"]["pid"] == PID + 1


@pytest.mark.parametrize("altered", ["restart_debug(rebuild=False)", "start_debug()", "# restart_debug()"])
def test_recovery_rejects_a_substituted_rendered_restart(evidence, altered):
    replace_frame(evidence, "received", evidence["ids"]["prompt"],
                  lambda row: row.update(result=rendered(GUIDE.replace("restart_debug()", altered))))
    with pytest.raises(ValueError, match="example.*restart|example block"):
        verify(evidence)


def test_recovery_rejects_an_explicit_restart_override(evidence):
    replace_frame(evidence, "sent", evidence["ids"]["restart_debug"],
                  lambda row: row["params"]["arguments"].update(rebuild=True))
    with pytest.raises(ValueError, match="expected tools/call.*restart_debug"):
        verify(evidence)


@pytest.mark.parametrize("change", [dict(terminated=False), dict(createTime=121.0)])
def test_recovery_requires_retirement_of_the_original_lifetime(evidence, change):
    evidence["promptException"]["retirement"].update(change)
    with pytest.raises(ValueError, match="original fixture survived restart"):
        verify(evidence)


def test_recovery_rejects_reuse_of_the_original_lifetime(evidence):
    record = evidence["promptException"]
    record["restartIdentity"] = record["identity"]
    record["restartTime"] = record["launchTime"]
    replace_payload(evidence, evidence["ids"]["restart-entry"], lambda row: row["data"].update(debuggeePid=PID))
    with pytest.raises(ValueError, match="independent fresh entry stop"):
        verify(evidence)


def test_recovery_rejects_a_startup_journal_from_the_original_lifetime(evidence):
    evidence["promptException"]["journal"]["restartBreakpoint"] = journal_text(("b-ready",))
    with pytest.raises(ValueError, match="same admitted process birth"):
        verify(evidence)


def test_recovery_rejects_output_already_present_at_fresh_entry(evidence):
    replace_payload(evidence, evidence["ids"]["restart-entry-tail"],
                    lambda row: row["data"].update(output="NCD038:b-ready"))
    with pytest.raises(ValueError, match="retired fixture output remained"):
        verify(evidence)


def test_recovery_rejects_old_output_on_the_new_lifetime(evidence):
    replace_payload(evidence, evidence["ids"]["restart-tail"],
                    lambda row: row["data"].update(output="NCD038:b-ready\nNCD038:throw-caught-1"))
    with pytest.raises(ValueError, match="output did not match the fresh startup journal"):
        verify(evidence)


@pytest.mark.parametrize("path, replacement", [
    (("examples", "tail"), "stop_debug"),
    (("debugMistakes", "5", "continue_execution"), "checkpoint"),
])
def test_stored_prompt_anchor_cannot_cite_a_different_request(evidence, path, replacement):
    anchor = evidence["promptException"]["observed"]
    for key in path:
        anchor = anchor[key]
    anchor["toolRequestId"] = evidence["ids"][replacement]
    with pytest.raises(ValueError, match="stored exception prompt evidence does not match"):
        verify(evidence)
