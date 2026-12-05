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
start_debug(program="bin/Debug/<framework>/App.dll", build_project="App.csproj", pre_build=True)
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
NONCE = "a" * 32
PID = 2345
BIRTH = 101.0
THREAD = 82
B_PHASES = PHASES["inspection-b"][:PHASES["inspection-b"].index("throw-caught-1") + 1]


def rendered(text):
    return {"messages": [{"role": role, "content": {"type": "text", "text": body}}
                         for role, body in (("user", "The debugger stopped on an exception."),
                                            ("assistant", "I'll investigate. Let me gather details."), ("user", text))]}


def journal_text(phases):
    return "".join(json.dumps({"nonce": NONCE, "pid": PID, "birthUnixTicks": int(BIRTH * 10_000_000),
                              "sequence": i, "thread": "inspection-b", "managedThreadId": 5,
                              "phase": phase, "value": None}) + "\n" for i, phase in enumerate(phases, 1))


@pytest.fixture
def evidence(tmp_path):
    root = tmp_path / "fixture"
    source = str(root / "Program.cs")
    workspace = str(tmp_path / "run")
    prepared = {"program": str(root / "bin" / "NativeInspectApp.dll"), "source": source,
                "buildProject": str(root / "NativeInspectApp.csproj"), "setupLine": 77, "throwLine": 104}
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
    ):
        ids[name] = add("prompts/get", {"name": name, "arguments": arguments},
                        {"messages": [{"role": "user", "content": {"type": "text", "text": text}}]})
    tool("start_debug", body={"success": True}, arguments={
        "program": prepared["program"], "cwd": str(root), "pre_build": True, "stop_at_entry": True,
        "build_project": prepared["buildProject"], "build_configuration": "Debug",
        "env": {"NCD038_ORACLE_DIR": workspace, "NCD038_ORACLE_NONCE": NONCE},
    })
    entry = {"state": "stopped", "stopReason": "entry", "currentThreadId": 81, "debuggeePid": PID, "lastStopAt": 110.0}
    thrown = {**entry, "stopReason": "exception", "currentThreadId": THREAD, "lastStopAt": 112.0}
    tool("entry-state", "get_debug_state", body=entry)
    tool("add_breakpoint", arguments={"file": source, "line": 77})
    tool("checkpoint", "continue_execution", reason="breakpoint", location={"file": source, "line": 77})
    tool("enable", "configure_exceptions", body={"configured": True, "filters": ["all"]}, arguments={"filters": ["all"]})
    top = {"id": 171, "name": "NativeInspectApp.Program.Throw()", "source": source, "line": 104}
    tool("throw", "continue_execution", reason="exception", thread_id=THREAD,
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
    tool("stop_debug", state="idle")
    journal = {"entry": "", "exception": journal_text(B_PHASES), "cleanup": journal_text(B_PHASES)}
    identity = {"pid": PID, "createTime": BIRTH, "error": None}
    serial = iter(exchanges[1:])

    async def call(_method, _params):
        return next(serial)

    async def witness(phase):
        return journal[phase]

    observation = asyncio.run(probe.exercise(call, lambda _state: identity, witness, prepared, workspace, NONCE))
    return {"frames": frames, "ids": ids,
            "promptException": {"prepared": prepared, "launchTime": 100, "error": None, "builtProgramSha256": "f" * 64,
                                "workspace": workspace, "nonce": NONCE, "journal": journal, "identity": identity,
                                "cleanup": {"pid": PID, "terminated": True, "error": None}, "observed": observation},
            "eof": {"forced": False, "natural": True, "exit_code": 0, "remaining_observed_processes": 0,
                    "stdout_residue": ""}}


def verify(evidence, *, released=False):
    record = evidence["promptException"]
    return asyncio.run(probe.verify(evidence, record["prepared"], Path(record["workspace"]), released=released))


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


def test_released_ref_is_retained_but_the_issued_operand_is_canonical(evidence):
    old, corrected = "get_variables(ref=...)", "get_variables(variables_reference=...)"
    for name in ("investigate", "debug-scenario"):
        replace_frame(evidence, "received", evidence["ids"][name], lambda row:
            row["result"]["messages"][0]["content"].update(text=row["result"]["messages"][0]["content"]["text"].replace(corrected, old)))
        original = evidence["promptException"]["observed"]["consolePlans"][name]["get_variables"]
        original.update(literal=old, renderedLine=original["renderedLine"].replace(corrected, old),
                        argumentCorrection={"released": "ref", "issued": "variables_reference"})
    with pytest.raises(ValueError, match="missing, altered or repeated investigate example"):
        verify(evidence)
    result = verify(evidence, released=True)
    for plan in result["consolePlans"].values():
        assert plan["get_variables"]["literal"] == old
        assert plan["get_variables"]["params"]["arguments"] == {"variables_reference": 907}


@pytest.mark.parametrize("prompt, original, altered", [
    ("investigate", "## InvalidOperationException Investigation", "## NullReferenceException Investigation"),
    ("investigate", "get_variables(variables_reference=...)", "get_variables(variables_reference=908)"),
    ("debug-scenario", "{source}", "Unrelated.cs"),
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


def test_cleanup_cannot_let_the_fixture_advance_past_the_throw(evidence):
    evidence["promptException"]["journal"]["cleanup"] = journal_text((*B_PHASES, "catch-caught-1"))
    with pytest.raises(ValueError, match="advanced past the observed throw"):
        verify(evidence)


def test_stored_prompt_anchor_cannot_cite_a_different_request(evidence):
    evidence["promptException"]["observed"]["examples"]["tail"]["toolRequestId"] = evidence["ids"]["stop_debug"]
    with pytest.raises(ValueError, match="stored exception prompt evidence does not match"):
        verify(evidence)
