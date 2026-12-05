"""Data-only controls for the installed Debug prompt console evidence."""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path

import pytest

from . import native_protocol_prompt_examples as prompt_console
from .installed_reference_consumer import PROTOCOL

GUIDE = """# .NET Debugger Guide

## CRITICAL: Check State Before Asking User to Act
ALWAYS call `get_debug_state()` first. If state is STOPPED:
1. The app is FROZEN — the user CANNOT interact with it
2. Call `continue_execution()` to resume the app FIRST

## Execution Tools Block Automatically
- Check: get_output_tail() — did the app crash or exit before the breakpoint?

## The Inspect-Resume Cycle
**Quick path: use `get_stop_context()` — one call replaces steps 1-3.**

## Output Is Your Responsibility
- get_output_tail(lines=30) — check for errors, warnings, log messages
"""


def prompt_result(text):
    return {"messages": [{"role": "user", "content": {"type": "text", "text": text}}]}


def frame(direction, message):
    return {"direction": direction, "text": json.dumps({"jsonrpc": "2.0", **message}) + "\n"}


@pytest.fixture
def evidence(tmp_path):
    prepared = {"program": str(tmp_path / "bin" / "NativePauseApp.dll"), "source": str(tmp_path / "Program.cs"),
                "buildProject": str(tmp_path / "NativePauseApp.csproj"), "breakpointLine": 45}
    stopped = {"state": "stopped", "stopReason": "breakpoint", "currentThreadId": 7,
               "debuggeePid": 12345, "lastStopAt": 112.5}
    top = {"name": "NativePauseApp.Program.RunLoop()", "line": 45, "id": 0, "source": prepared["source"]}
    output = "NATIVE_PAUSE_READY\nNATIVE_PAUSE_HEARTBEAT iteration=20"
    frames = []

    def add(method, params, result):
        number = len([row for row in frames if row["direction"] == "received"]) + 1
        frames.extend((frame("sent", {"method": method, "params": params, "id": number}),
                       frame("received", {"result": result, "id": number})))

    def resource(uri, text):
        add("resources/read", {"uri": uri}, {"contents": [{"uri": uri, "text": text}]})

    def tool(name, state, data=None, **arguments):
        params = {"name": name, "arguments": arguments}
        if name == "start_debug":
            params["_meta"] = {"progressToken": "owned-console-start"}
        add("tools/call", params, {"content": [{"type": "text", "text": json.dumps({"state": state, "data": data})}]})

    add("initialize", {"protocolVersion": PROTOCOL}, {"protocolVersion": PROTOCOL})
    frames.append(frame("sent", {"method": "notifications/initialized", "params": {}}))
    add("prompts/get", {"name": "debug"}, prompt_result(GUIDE))
    tool("start_debug", "running", program=prepared["program"], cwd=str(Path(prepared["buildProject"]).parent),
         pre_build=True, build_project=prepared["buildProject"], build_configuration="Debug")
    resource("debug://output", "NATIVE_PAUSE_READY\n")
    tool("add_breakpoint", "running", file=prepared["source"], line=45)
    resource("debug://state", json.dumps(stopped))
    tool("get_debug_state", "stopped", stopped)
    tool("get_stop_context", "stopped", {"state": "stopped", "reason": "breakpoint", "threadId": 7, "frames": [top]})
    resource("debug://output", "NATIVE_PAUSE_READY\n")
    tool("continue_execution", "stopped")
    tool("get_output_tail", "stopped", {"output": output, "total_lines": 2, "returned_lines": 2}, lines=30)
    resource("debug://state", json.dumps({**stopped, "lastStopAt": 113.5}))
    tool("stop_debug", "idle")

    expected = {}
    for label, line, heading, literal, request_id, arguments in (
        ("state", 4, 3, "get_debug_state()", 7, {}),
        ("context", 12, 11, "get_stop_context()", 8, {}),
        ("resume", 6, 3, "continue_execution()", 10, {}),
        ("tail", 15, 14, "get_output_tail(lines=30)", 11, {"lines": 30}),
    ):
        rendered = GUIDE.splitlines()[line - 1]
        expected[label] = {"promptRequestId": 2, "messageIndex": 0, "line": line,
                           "heading": GUIDE.splitlines()[heading - 1], "column": rendered.index(literal) + 1,
                           "renderedLine": rendered, "literal": literal, "toolRequestId": request_id,
                           "params": {"name": literal.partition("(")[0], "arguments": arguments}}
    return {
        "frames": frames,
        "promptExamples": {
            "prepared": prepared, "launchTime": 100, "error": None, "builtProgramSha256": "f" * 64,
            "identity": {"pid": 12345, "createTime": 101, "error": None},
            "cleanup": {"pid": 12345, "terminated": True, "error": None},
            "observed": {"examples": expected, "frame": top, "threadId": 7,
                         "baselineHeartbeat": 0, "newHeartbeats": [20], "stopTimes": [112.5, 113.5],
                         "stopRequestId": 13},
        },
        "eof": {"forced": False, "natural": True, "exit_code": 0, "remaining_observed_processes": 0,
                "stdout_residue": ""},
    }


def replace_frame(evidence, direction, request_id, change):
    for entry in evidence["frames"]:
        message = json.loads(entry["text"])
        if entry["direction"] == direction and message.get("id") == request_id:
            change(message)
            entry["text"] = json.dumps(message) + "\n"
            return
    raise ValueError(f"no {direction} frame for {request_id}")


def replace_payload(evidence, request_id, change):
    def mutate(message):
        content = message["result"]["content"][0]
        payload = json.loads(content["text"])
        change(payload)
        content["text"] = json.dumps(payload)
    replace_frame(evidence, "received", request_id, mutate)


def verify(evidence):
    return asyncio.run(prompt_console.verify(evidence, evidence["promptExamples"]["prepared"]))


def test_replay_binds_rendered_locations_to_the_consuming_requests(evidence):
    verified = verify(evidence)
    assert [(example["line"], example["toolRequestId"], example["literal"])
            for example in verified["examples"].values()] == [
                (4, 7, "get_debug_state()"), (6, 10, "continue_execution()"),
                (12, 8, "get_stop_context()"), (15, 11, "get_output_tail(lines=30)"),
            ]


@pytest.mark.parametrize("rendered, expected", [
    (GUIDE.replace("get_debug_state()", "get_debug_state(thread_id=7)"), "altered.*state"),
    (GUIDE.replace("lines=30", "lines=31"), "altered.*tail"),
    (GUIDE.replace("get_stop_context()", "get_stop_\ncontext()"), "altered.*context"),
    (GUIDE.replace("## The Inspect-Resume Cycle", "## Different section"),
     "missing or repeated Debug guide section"),
    (GUIDE + GUIDE.splitlines()[-1], "repeated.*tail"),
])
def test_invalid_prompt_is_refused_before_even_launching_the_fixture(rendered, expected):
    requests = []

    async def call(method, _params):
        requests.append(method)
        return {"request": {"id": 2, "method": method}, "response": {"result": prompt_result(rendered)}}

    with pytest.raises(ValueError, match=expected):
        asyncio.run(prompt_console.exercise(call, None, {}))
    assert requests == ["prompts/get"]


def test_split_messages_cannot_prove_a_single_rendered_guide(evidence):
    sliced = GUIDE.partition("## The Inspect-Resume Cycle")
    replace_frame(evidence, "received", 2, lambda message: message["result"].update(
        messages=prompt_result(sliced[0])["messages"] + prompt_result(sliced[1] + sliced[2])["messages"]))
    with pytest.raises(ValueError, match="split examples are not supported"):
        verify(evidence)


def test_invented_location_is_not_credited_even_with_a_valid_call(evidence):
    evidence["promptExamples"]["observed"]["examples"]["tail"]["column"] = 1
    with pytest.raises(ValueError, match="stored prompt evidence"):
        verify(evidence)


@pytest.mark.parametrize("argument", [31, 30.0, "30"])
def test_wrong_tail_operand_is_not_credited_even_with_a_meaningful_reply(evidence, argument):
    replace_frame(evidence, "sent", 11, lambda message: message["params"]["arguments"].update(lines=argument))
    with pytest.raises(ValueError, match="wire does not contain the expected tools/call"):
        verify(evidence)


def test_reusing_a_preceding_request_id_cannot_anchor_a_second_example(evidence):
    for direction in ("sent", "received"):
        replace_frame(evidence, direction, 8, lambda message: message.update(id=7))
    with pytest.raises(ValueError, match="reused request ID"):
        verify(evidence)


@pytest.mark.parametrize("fields", [{"line": 46}, {"source": "elsewhere/Program.cs"}, {"name": "Other.Main()"}])
def test_an_unrelated_frame_cannot_prove_reading_the_owned_stop(evidence, fields):
    replace_payload(evidence, 8, lambda payload: payload["data"]["frames"][0].update(fields))
    with pytest.raises(ValueError, match="owned fixture's stopped frame"):
        verify(evidence)


def test_the_old_output_cannot_prove_that_the_rendered_continue_ran_the_fixture(evidence):
    replace_frame(evidence, "received", 9, lambda message: message["result"]["contents"][0].update(
        text="NATIVE_PAUSE_READY\nNATIVE_PAUSE_HEARTBEAT iteration=20\n"))
    with pytest.raises(ValueError, match="new owned console heartbeat"):
        verify(evidence)


def test_an_output_prefix_cannot_impersonate_a_full_fixture_marker(evidence):
    replace_payload(evidence, 11, lambda payload: payload["data"].update(
        output="NATIVE_PAUSE_READY\nNATIVE_PAUSE_HEARTBEAT iteration=20 (not the marker)"))
    with pytest.raises(ValueError, match="new owned console heartbeat"):
        verify(evidence)


def test_the_first_stop_cannot_also_prove_the_post_resume_stop(evidence):
    def old_stop(message):
        contents = message["result"]["contents"][0]
        stopped = json.loads(contents["text"])
        contents["text"] = json.dumps({**stopped, "lastStopAt": 112.5})

    replace_frame(evidence, "received", 12, old_stop)
    with pytest.raises(ValueError, match="not a fresh stop"):
        verify(evidence)


@pytest.mark.parametrize("eof", [{"forced": True}, {"remaining_observed_processes": 1}, {"stdout_residue": "\n"}])
def test_valid_examples_do_not_mask_unclean_eof(evidence, eof):
    evidence["eof"].update(eof)
    with pytest.raises(ValueError, match="clean EOF"):
        verify(evidence)


def test_copying_the_first_peers_lifetime_cannot_pass_for_both(evidence):
    reference = verify(evidence)
    with pytest.raises(ValueError, match="reused an owned-console lifetime"):
        prompt_console.require_pair({"reference": reference, "candidate": copy.deepcopy(reference)})
