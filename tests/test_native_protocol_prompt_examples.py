"""Data-only controls for the installed Debug prompt console evidence."""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import SimpleNamespace

import pytest

from . import native_protocol_content_runner as runner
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


MISTAKES = """# Debugging Anti-Patterns

## 7. Using taskkill instead of the process manager

WRONG:
```
taskkill /F /IM dotnet.exe   # kills ALL dotnet processes
```

CORRECT:
```
cleanup_processes(force=True)  # kills only our processes
```
"""
CLEANUP_ID = 14
IDLE_ID = 15


def prompt_result(text):
    return {"messages": [{"role": "user", "content": {"type": "text", "text": text}}]}


def frame(direction, message):
    return {"direction": direction, "text": json.dumps({"jsonrpc": "2.0", **message}) + "\n"}


def build_evidence(tmp_path):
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
    add("prompts/get", {"name": "debug-mistakes"}, prompt_result(MISTAKES))
    tool("start_debug", "running", program=prepared["program"], cwd=str(tmp_path),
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
    tool("cleanup_processes", "idle", {
        "action": "cleanup", "terminated": 0, "processes": [
            {"pid": 12344, "role": "adapter_guardian", "alive": True},
            {"pid": 12345, "role": "debuggee", "alive": True},
        ], "observations_complete": True, "complete": True, "remaining_owners": 0, "errors": [],
        "tree_terminated": None, "tree_drained": None,
    }, force=True)
    tool("get_debug_state", "idle", {"state": "idle", "execState": "idle", "processId": None,
                                     "debuggeePid": None, "debuggeeAlive": False})

    expected = {}
    for label, line, heading, literal, request_id, arguments in (
        ("state", 4, 3, "get_debug_state()", 8, {}),
        ("context", 12, 11, "get_stop_context()", 9, {}),
        ("resume", 6, 3, "continue_execution()", 11, {}),
        ("tail", 15, 14, "get_output_tail(lines=30)", 12, {"lines": 30}),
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
            "cleanupDescendants": [12344, 12345],
            "cleanup": {"pid": 12345, "createTime": 101, "requestId": CLEANUP_ID, "terminated": True, "error": None},
            "observed": {"examples": expected, "frame": top, "threadId": 7,
                         "baselineHeartbeat": 0, "newHeartbeats": [20], "stopTimes": [112.5, 113.5],
                         "debugMistakes": {"7": {"cleanup_processes": {
                             "promptRequestId": 3, "messageIndex": 0, "heading": MISTAKES.splitlines()[2],
                             "line": 12, "column": 1, "block": "CORRECT", "renderedLine": MISTAKES.splitlines()[11],
                             "literal": "cleanup_processes(force=True)", "toolRequestId": CLEANUP_ID,
                             "params": {"name": "cleanup_processes", "arguments": {"force": True}},
                         }}}, "idleRequestId": IDLE_ID},
        },
        "eof": {"forced": False, "natural": True, "exit_code": 0, "remaining_observed_processes": 0,
                "stdout_residue": ""},
    }


@pytest.fixture
def evidence(tmp_path):
    return build_evidence(tmp_path)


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


@pytest.mark.parametrize("root", [PurePosixPath("/home/runner/owned"), PureWindowsPath("D:/a/owned")])
def test_archive_replay_uses_runner_path_flavor(root):
    assert verify(build_evidence(root))["cleanEof"]


def test_replay_binds_rendered_locations_to_the_consuming_requests(evidence):
    verified = verify(evidence)
    assert [(example["line"], example["toolRequestId"], example["literal"])
            for example in verified["examples"].values()] == [
                (4, 8, "get_debug_state()"), (6, 11, "continue_execution()"),
                (12, 9, "get_stop_context()"), (15, 12, "get_output_tail(lines=30)"),
            ]


@pytest.mark.parametrize("rendered, expected", [
    (GUIDE.replace("get_debug_state()", "get_debug_state(thread_id=7)"), "altered.*state"),
    (GUIDE.replace("lines=30", "lines=31"), "altered.*tail"),
    (GUIDE.replace("get_stop_context()", "get_stop_\ncontext()"), "altered.*context"),
    (GUIDE.replace("## The Inspect-Resume Cycle", "## Different section"),
     "missing or repeated Debug guide section"),
    (GUIDE + GUIDE.splitlines()[-1], "repeated.*tail"),
    ("# Another guide\n\n" + GUIDE, "not the rendered Debug guide"),
    (GUIDE + "\n# .NET Debugger Guide\n", "not the rendered Debug guide"),
])
def test_invalid_prompt_is_refused_before_even_launching_the_fixture(rendered, expected):
    requests = []

    async def call(method, params):
        requests.append(method)
        return {"request": {"id": 2, "method": method, "params": params},
                "response": {"id": 2, "result": prompt_result(rendered)}}

    with pytest.raises(ValueError, match=expected):
        asyncio.run(prompt_console.exercise(call, None, {}, None))
    assert requests == ["prompts/get"]


@pytest.mark.parametrize("native", [False, True])
def test_archived_guide_envelope_keeps_original_line_and_argument_anchors(native):
    # Selected lines of request 2 from both peers of run 47565616901/1.
    lines = [""] * 94
    preamble_lines = 2 if native else 0
    if native:
        lines[0] = ("Native legacy mode: some UI tools and other commands or arguments may not yet be available. "
                    "Check tools/list schemas; Python and native sessions do not share debug state.")
    lines[preamble_lines] = "# .NET Debugger Guide"
    for number, text in (
        (37, "## CRITICAL: Check State Before Asking User to Act"),
        (40, "ALWAYS call `get_debug_state()` first. If state is STOPPED:"),
        (42, "2. Call `continue_execution()` to resume the app FIRST"),
        (65, "## The Inspect-Resume Cycle"),
        (67, "**Quick path: use `get_stop_context()` — one call replaces steps 1-3.**"),
        (91, "## Output Is Your Responsibility"),
        (94, "- get_output_tail(lines=30) — check for errors, warnings, log messages"),
    ):
        lines[number - 3 + preamble_lines] = text
    request = {"jsonrpc": "2.0", "id": 2, "method": "prompts/get", "params": {"name": "debug"}}
    response = {"jsonrpc": "2.0", "id": 2, "result": {
        "description": "Complete guide to debugging .NET apps. Start here before your first debug session. "
                       "Covers state machine, tool usage, anti-patterns, workflows.",
        **prompt_result("\n".join(lines)),
    }}
    assert {key: (row["line"], row["params"]) for key, row in
            prompt_console.examples({"request": request, "response": response}).items()} == {
        "state": (38 + preamble_lines, {"name": "get_debug_state", "arguments": {}}),
        "resume": (40 + preamble_lines, {"name": "continue_execution", "arguments": {}}),
        "context": (65 + preamble_lines, {"name": "get_stop_context", "arguments": {}}),
        "tail": (92 + preamble_lines, {"name": "get_output_tail", "arguments": {"lines": 30}}),
    }


@pytest.mark.parametrize("select", [{"name": "other"}, {"name": "debug", "arguments": {"topic": "other"}}])
def test_valid_guide_text_only_credits_the_selected_debug_request(evidence, select):
    prompt = list(prompt_console.ordered_exchanges(evidence["frames"]))[1]
    prompt["request"]["params"] = select
    with pytest.raises(ValueError, match="expected Debug prompt request"):
        prompt_console.examples(prompt)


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
    replace_frame(evidence, "sent", 12, lambda message: message["params"]["arguments"].update(lines=argument))
    with pytest.raises(ValueError, match="wire does not contain the expected tools/call"):
        verify(evidence)


def test_reusing_a_preceding_request_id_cannot_anchor_a_second_example(evidence):
    for direction in ("sent", "received"):
        replace_frame(evidence, direction, 9, lambda message: message.update(id=8))
    with pytest.raises(ValueError, match="reused request ID"):
        verify(evidence)


@pytest.mark.parametrize("fields", [{"line": 46}, {"source": "elsewhere/Program.cs"}, {"name": "Other.Main()"}])
def test_an_unrelated_frame_cannot_prove_reading_the_owned_stop(evidence, fields):
    replace_payload(evidence, 9, lambda payload: payload["data"]["frames"][0].update(fields))
    with pytest.raises(ValueError, match="owned fixture's stopped frame"):
        verify(evidence)


def test_the_old_output_cannot_prove_that_the_rendered_continue_ran_the_fixture(evidence):
    replace_frame(evidence, "received", 10, lambda message: message["result"]["contents"][0].update(
        text="NATIVE_PAUSE_READY\nNATIVE_PAUSE_HEARTBEAT iteration=20\n"))
    with pytest.raises(ValueError, match="new owned console heartbeat"):
        verify(evidence)


def test_an_output_prefix_cannot_impersonate_a_full_fixture_marker(evidence):
    replace_payload(evidence, 12, lambda payload: payload["data"].update(
        output="NATIVE_PAUSE_READY\nNATIVE_PAUSE_HEARTBEAT iteration=20 (not the marker)"))
    with pytest.raises(ValueError, match="new owned console heartbeat"):
        verify(evidence)


def test_the_first_stop_cannot_also_prove_the_post_resume_stop(evidence):
    def old_stop(message):
        contents = message["result"]["contents"][0]
        stopped = json.loads(contents["text"])
        contents["text"] = json.dumps({**stopped, "lastStopAt": 112.5})

    replace_frame(evidence, "received", 13, old_stop)
    with pytest.raises(ValueError, match="not a fresh stop"):
        verify(evidence)


@pytest.mark.parametrize("released", [False, True])
def test_replay_binds_section_seven_to_the_owned_cleanup_and_idle_read(evidence, released):
    if released:
        def release_shape(payload):
            report = payload["data"]
            report.pop("observations_complete")
            report.pop("tree_drained")
            report["processes"][0]["role"] = "netcoredbg"

        replace_payload(evidence, CLEANUP_ID, release_shape)
    verified = verify(evidence)
    anchor = verified["debugMistakes"]["7"]["cleanup_processes"]
    assert (anchor["promptRequestId"], anchor["block"], anchor["toolRequestId"], anchor["params"],
            verified["idleRequestId"], verified["cleanup"]["requestId"]) == (
        3, "CORRECT", CLEANUP_ID, {"name": "cleanup_processes", "arguments": {"force": True}}, IDLE_ID, CLEANUP_ID,
    )


@pytest.mark.parametrize("old, new", [("force=True", "force=False"), ("CORRECT:", "WRONG:")])
def test_altered_rendered_cleanup_does_not_earn_credit(evidence, old, new):
    replace_frame(evidence, "received", 3, lambda row: row.update(result=prompt_result(MISTAKES.replace(old, new))))
    with pytest.raises(ValueError, match="cleanup (example|blocks)"):
        verify(evidence)


@pytest.mark.parametrize("params", [{"name": "cleanup_processes", "arguments": {"force": False}},
                                    {"name": "cleanup_processes", "arguments": {"force": 1}},
                                    {"name": "stop_debug", "arguments": {}}])
def test_unissued_forced_cleanup_is_not_credited(evidence, params):
    replace_frame(evidence, "sent", CLEANUP_ID, lambda row: row.update(params=params))
    with pytest.raises(ValueError, match="expected tools/call.*cleanup_processes"):
        verify(evidence)


def test_omitted_cleanup_request_cannot_be_replaced_by_idle_evidence(evidence):
    evidence["frames"] = [entry for entry in evidence["frames"] if json.loads(entry["text"]).get("id") != CLEANUP_ID]
    for direction in ("sent", "received"):
        replace_frame(evidence, direction, IDLE_ID, lambda row: row.update(id=CLEANUP_ID))
    with pytest.raises(ValueError, match="expected tools/call.*cleanup_processes"):
        verify(evidence)


@pytest.mark.parametrize("request_id, change, message", [
    (CLEANUP_ID, lambda row: row.update(state="stopped"), "cleanup.*idle"),
    (CLEANUP_ID, lambda row: row["data"].update(complete=False), "cleanup.*complete"),
    (CLEANUP_ID, lambda row: row["data"].update(remaining_owners=1), "cleanup.*complete"),
    (CLEANUP_ID, lambda row: row["data"].update(errors=["incomplete"]), "cleanup.*complete"),
    (CLEANUP_ID, lambda row: row["data"].update(observations_complete=False), "cleanup.*complete"),
    (CLEANUP_ID, lambda row: row["data"]["processes"][1].update(pid=54321), "cleanup.*bound debuggee"),
    (CLEANUP_ID, lambda row: row["data"]["processes"][0].update(pid=54321), "cleanup.*unobserved PID"),
    (IDLE_ID, lambda row: row["data"].update(debuggeePid=12345, debuggeeAlive=True), "cleanup.*idle"),
])
def test_failed_cleanup_reply_cannot_prove_the_owned_effect(evidence, request_id, change, message):
    replace_payload(evidence, request_id, change)
    with pytest.raises(ValueError, match=message):
        verify(evidence)


@pytest.mark.parametrize("field, value", [("pid", 54321), ("createTime", 102), ("requestId", IDLE_ID),
                                           ("terminated", False)])
def test_other_or_unconfirmed_termination_cannot_prove_cleanup(evidence, field, value):
    evidence["promptExamples"]["cleanup"][field] = value
    with pytest.raises(ValueError, match="bound console was not observed gone"):
        verify(evidence)


@pytest.mark.parametrize("malformed, message", [(False, "cleanup_processes was refused"),
                                                (True, "malformed cleanup_processes payload")])
def test_observer_uses_emergency_stop_without_crediting_cleanup(evidence, monkeypatch, malformed, message):
    initial = evidence["promptExamples"]
    exchanges = iter(prompt_console.ordered_exchanges(evidence["frames"]))
    next(exchanges)
    requested = []

    class Wire:
        async def call(self, method, params):
            if method == "tools/call":
                name = params["name"]
                requested.append(name)
                if name == "stop_debug":
                    return {"response": {"result": {"content": [{"type": "text", "text": '{"state":"idle"}'}]}}}
            exchange = next(exchanges)
            if exchange["request"]["id"] == CLEANUP_ID:
                result = exchange["response"]["result"]
                if malformed:
                    result["content"][0]["text"] = "[]"
                else:
                    result["isError"] = True
            return exchange

    child = SimpleNamespace(pid=12345, create_time=lambda: 101, is_running=lambda: True, status=lambda: "stopped")

    async def termination(identity):
        assert (requested[-1], identity) == ("stop_debug", initial["identity"])
        return {"pid": identity["pid"], "terminated": True, "error": None}

    monkeypatch.setattr(prompt_console.active, "bind_identity", lambda *_args: initial["identity"])
    monkeypatch.setattr(prompt_console.active, "termination", termination)
    record = asyncio.run(prompt_console.observe(Wire(), initial["prepared"], None, lambda: [child]))
    assert requested[-2:] == ["cleanup_processes", "stop_debug"]
    assert message in record["error"]
    assert "observed" not in record and "requestId" not in record["cleanup"]


@pytest.mark.parametrize("eof", [{"forced": True}, {"remaining_observed_processes": 1}, {"stdout_residue": "\n"}])
def test_valid_examples_do_not_mask_unclean_eof(evidence, eof):
    evidence["eof"].update(eof)
    with pytest.raises(ValueError, match="clean EOF"):
        verify(evidence)


@pytest.fixture
def capture_case(monkeypatch, tmp_path):
    class Pipe:
        closed = False

        def close(self):
            self.closed = True

        async def wait_closed(self):
            assert self.closed

        async def read(self, _size):
            assert self.closed
            return b""

        def at_eof(self):
            return self.closed

    class Process:
        pid = 100
        stdin = stdout = Pipe()
        returncode = None

        async def wait(self):
            if self.returncode is None:
                self.returncode = 0
            return self.returncode

        def kill(self):
            self.returncode = 1

    class Child:
        pid = 200
        gone = False

        def name(self):
            if self.gone:
                raise runner.psutil.NoSuchProcess(self.pid)
            return "netcoredbg"

        def is_running(self):
            return not self.gone

        def kill(self):
            self.gone = True

    class Owner(Child):
        pid = 100
        children_now = []
        inaccessible = False

        def children(self, *, recursive):
            assert recursive
            if self.inaccessible:
                raise runner.psutil.AccessDenied(self.pid)
            return self.children_now

        def is_running(self):
            return process.returncode is None

    process, owner, child = Process(), Owner(), Child()

    async def spawn(*_args, **_kwargs):
        return process

    monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(runner.psutil, "Process", lambda _pid: owner)
    monkeypatch.setattr(runner.psutil, "wait_procs", lambda processes, *, timeout: (
        [], [p for p in processes if p.is_running()]))
    failure = tmp_path / "reference-failure.json"

    def capture():
        return asyncio.run(runner.capture(Path("reference"), [], tmp_path, tmp_path / "home", {},
                                          tmp_path / "stderr", failure, {}, prompt_examples_only=True))

    return process, owner, child, failure, capture


@pytest.mark.parametrize("exited", [True, False])
def test_debugger_lifetime_controls_eof_after_the_name_is_sampled(monkeypatch, capture_case, exited):
    _, owner, child, _, capture = capture_case

    async def exercise(_call, bind, _prepared, _confirm_cleanup, *, live, snapshot_only, function_only):
        assert live and not snapshot_only and not function_only
        owner.children_now = [child]
        bind({})
        child.gone = exited
        owner.children_now = []
        return {}

    monkeypatch.setattr(prompt_console, "exercise", exercise)
    monkeypatch.setattr(prompt_console.active, "bind_identity", lambda *_args: {"error": None})

    async def terminated(_identity):
        return {"terminated": True}

    monkeypatch.setattr(prompt_console.active, "termination", terminated)
    monkeypatch.setattr(runner.subscriptions.NotificationWire, "request",
                        async_request({"protocolVersion": PROTOCOL}))
    monkeypatch.setattr(runner.subscriptions.NotificationWire, "send", async_request(None))
    if exited:
        side = capture()
        assert (side["eof"]["natural"], side["children"]["names"]) == (True, ["netcoredbg"])
    else:
        with pytest.raises(ValueError, match="unclean EOF:.*alive=1"):
            capture()


def async_request(result):
    async def reply(*_args, **_kwargs):
        return result
    return reply


def test_failure_preserves_original_wire_when_cleanup_cannot_poll_the_peer(monkeypatch, capture_case):
    _, owner, _, failure, capture = capture_case
    first_frame = frame("sent", {"method": "initialize", "id": 1})

    async def refuse(wire, *_args):
        wire.frames.append(first_frame)
        owner.inaccessible = True
        raise ValueError("first wire failure")

    monkeypatch.setattr(runner.subscriptions.NotificationWire, "request", refuse)
    with pytest.raises(ValueError, match="first wire failure"):
        capture()
    saved = json.loads(failure.read_text(encoding="utf-8"))
    assert (saved["error"], saved["frames"], saved["eof"]["natural"], saved["eof"]["remaining"]) == (
        "ValueError: first wire failure", [first_frame], False, None)


def test_copying_the_first_peers_lifetime_cannot_pass_for_both(evidence):
    reference = verify(evidence)
    with pytest.raises(ValueError, match="reused an owned-console lifetime"):
        prompt_console.require_pair({"reference": reference, "candidate": copy.deepcopy(reference)})

@pytest.mark.parametrize("method", ["MethodName", "DifferentFunction"])
def test_rendered_function_example_binds_the_documented_keyword(method):
    call = f'- Try: add_function_breakpoint(function_name="{method}") — catches all entry paths'
    text = GUIDE.replace("## The Inspect-Resume Cycle", call + "\n\n## The Inspect-Resume Cycle")
    request = {"method": "prompts/get", "params": {"name": "debug"}, "id": 2}
    reply = {"id": 2, "result": prompt_result(text)}
    exchange = {"request": request, "response": reply}
    if method != "MethodName":
        with pytest.raises(ValueError, match="functionBreakpoint"):
            prompt_console.examples(exchange, function_only=True)
        return
    example = prompt_console.examples(exchange, function_only=True)["functionBreakpoint"]
    assert example["literal"] == 'add_function_breakpoint(function_name="MethodName")'
    assert example["params"] == {"name": "add_function_breakpoint",
                                 "arguments": {"function_name": "NativePauseApp.Program.RunLoop"}}


@pytest.mark.parametrize("mutation", ["exact", "wrong-key", "reversed"])
def test_rendered_target_example_requires_selection_before_the_step(mutation):
    query = "1. get_step_in_targets() — see available functions on current line"
    step = "2. step_into(target_id=N) — step into the specific function"
    if mutation == "wrong-key":
        step = step.replace("target_id", "frame_id")
    lines = [step, query] if mutation == "reversed" else [query, step]
    guide = "\n".join([GUIDE, "step_into with target selection:", *lines])
    request = {"method": "prompts/get", "params": {"name": "debug"}, "id": 2}
    exchange = {"request": request, "response": {"id": 2, "result": prompt_result(guide)}}
    if mutation != "exact":
        with pytest.raises(ValueError, match="step|order"):
            prompt_console.examples(exchange, target_only=True)
        return
    rendered = prompt_console.examples(exchange, target_only=True)
    assert rendered["targets"]["params"] == {"name": "get_step_in_targets", "arguments": {}}
    assert rendered["step"]["literal"] == "step_into(target_id=N)"


SNAPSHOT_GUIDE = """# .NET Debugger Guide

## Advanced Inspection Tools
Snapshots compare state between stops:
1. create_snapshot("before") — capture all locals
2. step_over() or continue_execution()
3. create_snapshot("after") — capture again
4. diff_snapshots("before", "after") — see exactly what changed

step_into with target selection:
"""


def snapshot_wire(tmp_path, *, native=False):
    prepared = build_evidence(tmp_path)["promptExamples"]["prepared"]
    frames = []
    top = {"name": "NativePauseApp.Program.RunLoop()", "line": 45, "id": 0, "source": prepared["source"]}
    ids = {}

    def exchange(label, method, params, result):
        number = len(ids) + 1
        ids[label] = number
        frames.extend((frame("sent", {"method": method, "params": params, "id": number}),
                       frame("received", {"result": result, "id": number})))

    def tool(label, tool_name, *, state="stopped", data=None, **arguments):
        params = {"name": tool_name, "arguments": arguments}
        if tool_name == "start_debug":
            params["_meta"] = {"progressToken": "owned-console-start"}
        body = {"state": state, "data": data}
        result = {"content": [{"type": "text", "text": json.dumps(body)}]}
        if native:
            result["structuredContent"] = body
        exchange(label, "tools/call", params, result)

    def resource(label, uri, text):
        exchange(label, "resources/read", {"uri": uri}, {"contents": [{"uri": uri, "text": text}]})

    def stop(label, timestamp):
        resource(label, "debug://state", json.dumps(
            {"state": "stopped", "stopReason": "breakpoint", "currentThreadId": 7,
             "debuggeePid": 12345, "lastStopAt": timestamp}))
        tool(label + "Context", "get_stop_context", data={"state": "stopped", "reason": "breakpoint",
                                                          "threadId": 7, "frames": [top]})

    def output(label, *iterations):
        resource(label, "debug://output", "\n".join(
            ["NATIVE_PAUSE_READY", *(f"NATIVE_PAUSE_HEARTBEAT iteration={x}" for x in iterations)]))

    exchange("initialize", "initialize", {"protocolVersion": PROTOCOL}, {"protocolVersion": PROTOCOL})
    frames.append(frame("sent", {"method": "notifications/initialized", "params": {}}))
    text = prompt_console.NOTICE + SNAPSHOT_GUIDE if native else SNAPSHOT_GUIDE
    exchange("prompt", "prompts/get", {"name": "debug"}, prompt_result(text))
    tool("start", "start_debug", state="running", program=prepared["program"], cwd=str(tmp_path),
         pre_build=True, build_project=prepared["buildProject"], build_configuration="Debug")
    output("ready")
    tool("breakpoint", "add_breakpoint", state="running", file=prepared["source"], line=45)
    stop("first", 110.0)
    output("baseline", 20)
    tool("before", "create_snapshot", name="before",
         data={"name": "before", "frame": top["name"], "timestamp": 111.0, "variable_count": 3})
    tool("resume", "continue_execution")
    stop("second", 112.0)
    output("firstHeartbeat", 20, 40)
    tool("after", "create_snapshot", name="after",
         data={"name": "after", "frame": top["name"], "timestamp": 113.0, "variable_count": 3})
    tool("diff", "diff_snapshots", name1="before", name2="after",
         data={"snapshot1": "before", "snapshot2": "after", "added": [], "removed": [],
               "changed": [{"name": "iteration", "type": "long", "old_value": "40", "new_value": "60"}],
               "unchanged_count": 2})
    tool("outputResume", "continue_execution")
    output("secondHeartbeat", 20, 40, 60)
    tool("stop", "stop_debug", state="idle")
    return prepared, frames, ids


def observe_snapshot(monkeypatch, prepared, frames):
    exchanges = iter(prompt_console.ordered_exchanges(frames))
    next(exchanges)
    identity = {"pid": 12345, "createTime": 101, "error": None}

    class Wire:
        async def call(self, method, params):
            exchange = next(exchanges)
            assert (method, params) == (exchange["request"]["method"], exchange["request"]["params"])
            return exchange

    async def termination(bound):
        return {"pid": bound["pid"], "terminated": True, "error": None}

    monkeypatch.setattr(prompt_console.time, "time", lambda: 100)
    monkeypatch.setattr(prompt_console.active, "bind_identity", lambda *_: dict(identity))
    monkeypatch.setattr(prompt_console.active, "termination", termination)
    monkeypatch.setattr(prompt_console.active, "sha256", lambda _: "f" * 64)
    program = Path(prepared["program"])
    program.parent.mkdir()
    program.touch()
    record = asyncio.run(prompt_console.observe(Wire(), prepared, None, lambda: [], snapshot_only=True))
    assert record["error"] is None
    return {"frames": frames, "promptSnapshot": record,
            "eof": {"forced": False, "natural": True, "exit_code": 0, "remaining_observed_processes": 0,
                    "stdout_residue": ""}}


@pytest.mark.parametrize("native", [False, True])
def test_snapshot_witness_credits_original_render_operands_and_stdout(tmp_path, monkeypatch, native):
    prepared, frames, ids = snapshot_wire(tmp_path, native=native)
    evidence = observe_snapshot(monkeypatch, prepared, frames)
    verified = asyncio.run(prompt_console.verify(evidence, prepared, snapshot_only=True))
    assert [(row["line"], row["toolRequestId"], row["literal"], row["params"]["arguments"])
            for row in verified["examples"].values()] == [
                (5 + 2 * native, ids["before"], 'create_snapshot("before")', {"name": "before"}),
                (6 + 2 * native, ids["resume"], "continue_execution()", {}),
                (7 + 2 * native, ids["after"], 'create_snapshot("after")', {"name": "after"}),
                (8 + 2 * native, ids["diff"], 'diff_snapshots("before", "after")',
                 {"name1": "before", "name2": "after"}),
            ]
    assert verified["heartbeats"] == [
        {"requestId": ids["firstHeartbeat"], "line": "NATIVE_PAUSE_HEARTBEAT iteration=40", "iteration": 40},
        {"requestId": ids["secondHeartbeat"], "line": "NATIVE_PAUSE_HEARTBEAT iteration=60", "iteration": 60},
    ]
    assert verified["cleanup"]["requestId"] == ids["stop"]
    assert verified["cleanEof"]


@pytest.mark.parametrize("label, direction, change, match", [
    ("prompt", "received", lambda msg: msg.update(result=prompt_result(
        SNAPSHOT_GUIDE.replace('diff_snapshots("before", "after")', 'diff_snapshots("after", "before")'))),
     "altered.*snapshot"),
    ("diff", "sent", lambda msg: msg["params"]["arguments"].update(name1="after"), "expected tools/call"),
    ("second", "received", lambda msg: msg["result"]["contents"][0].update(
        text=json.dumps({"state": "stopped", "stopReason": "breakpoint", "debuggeePid": 12345,
                         "currentThreadId": 7, "lastStopAt": 110.0})), "fresh.*stop"),
    ("secondContext", "received", lambda msg: msg["result"]["content"][0].update(
        text=json.dumps({"state": "stopped", "data": {"state": "stopped", "reason": "breakpoint", "threadId": 7,
                                                     "frames": [{"source": "Other.cs", "line": 45}]}})),
     "heartbeat frame"),
    ("diff", "received", lambda msg: msg["result"]["content"][0].update(
        text=json.dumps({"state": "stopped", "data": {"snapshot1": "before", "snapshot2": "after", "added": [],
             "removed": [], "changed": [{"name": "iteration", "old_value": "20", "new_value": "40"}],
             "unchanged_count": 2}})), "disagree.*heartbeat"),
    ("secondHeartbeat", "received", lambda msg: msg["result"]["contents"][0].update(
        text="NATIVE_PAUSE_READY\nNATIVE_PAUSE_HEARTBEAT iteration=20\nNATIVE_PAUSE_HEARTBEAT iteration=40"),
     "expected resources/read.*debug://output"),
    ("secondHeartbeat", "received", lambda msg: msg["result"]["contents"][0].update(
        text="NATIVE_PAUSE_READY\nNATIVE_PAUSE_HEARTBEAT iteration=20\nNATIVE_PAUSE_HEARTBEAT iteration=40"
             "\nNATIVE_PAUSE_HEARTBEAT iteration=80"), "exactly the next heartbeat"),
])
def test_snapshot_archive_rejects_altered_or_missing_original_evidence(tmp_path, monkeypatch, label, direction, change, match):
    prepared, frames, ids = snapshot_wire(tmp_path)
    evidence = observe_snapshot(monkeypatch, prepared, frames)
    replace_frame(evidence, direction, ids[label], change)
    with pytest.raises(ValueError, match=match):
        asyncio.run(prompt_console.verify(evidence, prepared, snapshot_only=True))


def test_snapshot_archive_rejects_different_native_text_and_structured_values(tmp_path, monkeypatch):
    prepared, frames, ids = snapshot_wire(tmp_path, native=True)
    evidence = observe_snapshot(monkeypatch, prepared, frames)
    replace_payload(evidence, ids["diff"], lambda row: row["data"]["changed"][0].update(new_value="40"))
    with pytest.raises(ValueError, match="text and structured payloads disagree"):
        asyncio.run(prompt_console.verify(evidence, prepared, snapshot_only=True))


def test_snapshot_archive_rejects_a_different_process_birth(tmp_path, monkeypatch):
    prepared, frames, _ = snapshot_wire(tmp_path)
    evidence = observe_snapshot(monkeypatch, prepared, frames)
    evidence["promptSnapshot"]["secondIdentity"]["createTime"] += 1
    with pytest.raises(ValueError, match="snapshot.*lifetime"):
        asyncio.run(prompt_console.verify(evidence, prepared, snapshot_only=True))
