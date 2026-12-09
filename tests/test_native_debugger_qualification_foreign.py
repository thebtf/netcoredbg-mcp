import asyncio
import json
from itertools import count
from pathlib import Path

import pytest

from . import native_debugger_qualification_foreign as foreign
from . import native_protocol_active as active


def capture(*, stale=False, source="/owned/active/Program.cs", frame_id=83):
    frames = {"a": [], "b": []}
    calls = {"a": {}, "b": {}}
    order = count(1)
    trace_line, resumed_line, line = 43, 44, 47
    stopped = {"state": "stopped", "debuggeePid": 321, "currentThreadId": 5,
               "currentFrameId": frame_id, "stopReason": "breakpoint", "lastStopAt": 400}
    resumed = {**stopped, "lastStopAt": 401, "currentFrameId": 85}

    def exchange(client, label, method, params, result):
        key = len(calls[client]) + 1
        request = {"jsonrpc": "2.0", "id": key, "method": method, "params": params}
        reply = {"jsonrpc": "2.0", "id": key, "result": result}
        calls[client][label] = {"request": request, "response": reply}
        for direction, message in (("sent", request), ("received", reply)):
            frames[client].append({"direction": direction, "text": json.dumps(message), "observationOrder": next(order)})

    def resource(client, label, uri, text):
        exchange(client, label, "resources/read", {"uri": uri}, {"contents": [{"uri": uri, "text": text}]})

    def state(client, label, value):
        resource(client, label, "debug://state", json.dumps(value))

    def tool(client, label, name, arguments, **payload):
        result = {"content": [{"type": "text", "text": json.dumps(payload)}], "isError": False}
        if client == "b":
            result["structuredContent"] = payload
        exchange(client, label, "tools/call", {"name": name, "arguments": arguments}, result)

    checkpoint = "ncd007-foreign-owner"
    trace_id = "trace-7"
    cursor = {"after_timestamp": None, "tracepoint_id": trace_id, "buffer_start_timestamp": None, "buffer_size": 0}
    row = {"tracepoint_id": trace_id, "file": source, "line": trace_line, "expression": "iteration",
           "value": "40", "thread_id": 5, "timestamp": 400.9}
    scope_error = "DAP client not running"
    state("a", "still-stopped", {**stopped, "currentFrameId": None})
    tool("a", "owner-stack", "get_call_stack", {"levels": 1}, state="stopped",
         data={"frames": [{"source": source, "line": line, "id": frame_id}]})
    state("a", "owner-read-before", stopped)
    tool("a", "owner-checkpoint", "output_checkpoint", {"name": checkpoint}, state="stopped",
         data={"status": "PASS", "checkpoint": checkpoint, "entry_count": 6, "byte_offset": 211})
    tool("b", "foreign-scopes", "get_scopes", {"frame_id": frame_id}, state="idle", error=scope_error)
    tool("b", "foreign-output", "output_assert_since", {"checkpoint": checkpoint}, state="idle",
         data={"status": "FAIL", "reason": "output checkpoint not found", "checkpoint": checkpoint})
    state("b", "foreign-read-after", {"state": "idle", "threads": []})
    state("a", "owner-read-after", stopped)
    tool("a", "owner-scopes", "get_scopes", {"frame_id": frame_id}, state="stopped",
         data=[{"name": "Locals", "variablesReference": 1024}])
    tool("a", "owner-output", "output_assert_since", {"checkpoint": checkpoint}, state="stopped",
         data={"status": "PASS", "checkpoint": checkpoint, "searched_range": {"start_entry": 6, "start_byte": 211}})
    tracepoint = {"file": source, "line": trace_line, "expression": "iteration"}
    tool("a", "owner-tracepoint", "add_tracepoint", tracepoint, state="stopped", data={"id": trace_id, **tracepoint})
    breakpoint = {"file": source, "line": resumed_line}
    tool("a", "owner-resumed-breakpoint", "add_breakpoint", breakpoint, state="stopped",
         data={"verified": True, **breakpoint})
    tool("a", "owner-cursor", "mark_trace_cursor", {"tracepoint_id": trace_id}, state="stopped",
         data={"cursor": cursor, "buffer_size": 0})
    state("a", "owner-read-before-resume", stopped)
    output = "NATIVE_PAUSE_READY\nNATIVE_PAUSE_HEARTBEAT iteration=20\n"
    resource("a", "owner-heartbeat-before", "debug://output", output)
    tool("a", "owner-continue", "continue_execution", {}, state="stopped",
         reason="breakpoint", timed_out=False, thread_id=5, location=breakpoint)
    state("a", "owner-read-resumed", resumed)
    resource("a", "owner-heartbeat", "debug://output", output + "NATIVE_PAUSE_HEARTBEAT iteration=40\n")
    tool("a", "owner-delta", "get_trace_delta", {"cursor": cursor}, state="stopped",
         data={"entries": [row], "total": 1, "available": 1, "stale": False, "cursor": cursor})
    tool("b", "foreign-delta", "get_trace_delta", {"cursor": cursor}, state="idle",
         data={"entries": [], "total": 0, "available": 0, "stale": stale, "cursor": cursor})
    state("b", "foreign-trace-state", {"state": "idle", "threads": []})
    tool("a", "stop", "stop_debug", {}, state="idle", data={"success": True})
    journey = {
        "calls": calls,
        "fixture": {"source": source, "breakpointLine": line, "traceLine": trace_line, "resumedBreakpointLine": resumed_line},
        "identity": {"pid": 321, "createTime": 33.5, "error": None},
        "ownerObservation": {
            "scopeError": scope_error, "ownerTraceRows": 1,
            "stop": {key: stopped[key] for key in ("currentThreadId", "currentFrameId", "stopReason", "lastStopAt")},
            "resumedStop": {key: resumed[key] for key in ("currentThreadId", "currentFrameId", "stopReason", "lastStopAt")},
        },
    }
    return frames, journey


def change_original(frames, journey, client, label, field, change):
    message = journey["calls"][client][label][field]
    direction = "sent" if field == "request" else "received"
    frame = next(row for row in frames[client] if row["direction"] == direction and json.loads(row["text"]) == message)
    change(message)
    frame["text"] = json.dumps(message)


def change_tool(frames, journey, client, label, change):
    def update(reply):
        content = reply["result"]["content"][0]
        payload = json.loads(content["text"])
        change(payload)
        content["text"] = json.dumps(payload)
        if "structuredContent" in reply["result"]:
            reply["result"]["structuredContent"] = payload

    change_original(frames, journey, client, label, "response", update)


@pytest.mark.parametrize(("stale", "source", "frame_id"), [
    (False, "/owned/active/Program.cs", 83),
    (True, r"D:\owned\active\Program.cs", 83),
    (False, "/owned/active/Program.cs", 0),
    (False, r"D:\owned\active\Program.cs", 0),
])
def test_replay_distinguishes_empty_idle_delta_from_owner_rows(stale, source, frame_id):
    observed = asyncio.run(foreign.replay(*capture(stale=stale, source=source, frame_id=frame_id)))
    assert observed["ownerTraceRows"] == 1
    assert observed["scopeError"] == "DAP client not running"
    assert observed["resumedStop"]["lastStopAt"] > observed["stop"]["lastStopAt"]


@pytest.mark.parametrize("frame_id", [-1, False])
def test_replay_rejects_an_invalid_owner_frame_id(frame_id):
    with pytest.raises(ValueError, match="frame did not name the fixture breakpoint"):
        asyncio.run(foreign.replay(*capture(frame_id=frame_id)))


def test_replay_rejects_an_empty_owner_delta():
    frames, journey = capture()
    change_tool(frames, journey, "a", "owner-delta",
                lambda row: row["data"].update(entries=[], available=0, total=0))
    journey["ownerObservation"]["ownerTraceRows"] = 0
    with pytest.raises(ValueError, match="one trace row"):
        asyncio.run(foreign.replay(frames, journey))


@pytest.mark.parametrize(("key", "unexpected"), [
    ("tracepoint_id", "another-trace"), ("file", "/foreign/Program.cs"), ("line", 44),
    ("expression", "other"), ("value", "20"), ("thread_id", 6),
])
def test_replay_rejects_trace_row_not_bound_to_the_fixture_stop(key, unexpected):
    frames, journey = capture()
    change_tool(frames, journey, "a", "owner-delta",
                lambda row: row["data"]["entries"][0].update({key: unexpected}))
    with pytest.raises(ValueError, match="trace row did not match"):
        asyncio.run(foreign.replay(frames, journey))


@pytest.mark.parametrize("line", [43, 47])
def test_replay_rejects_resume_to_tracepoint_or_original_breakpoint(line):
    frames, journey = capture()
    change_tool(frames, journey, "a", "owner-continue", lambda row: row["location"].update(line=line))
    with pytest.raises(ValueError, match="next ordinary breakpoint"):
        asyncio.run(foreign.replay(frames, journey))


@pytest.mark.parametrize(("changes", "message"), [
    ({"lastStopAt": 400}, "newer breakpoint"),
    ({"debuggeePid": 322}, "selected stop on the fixture"),
])
def test_replay_requires_a_new_stop_on_the_same_pid(changes, message):
    frames, journey = capture()

    def change_state(reply):
        item = reply["result"]["contents"][0]
        item["text"] = json.dumps({**json.loads(item["text"]), **changes})

    change_original(frames, journey, "a", "owner-read-resumed", "response", change_state)
    with pytest.raises(ValueError, match=message):
        asyncio.run(foreign.replay(frames, journey))


def test_replay_requires_b_to_read_after_the_positive_delta_on_a():
    frames, journey = capture()

    def span(client, label):
        request = journey["calls"][client][label]["request"]
        index = next(i for i, row in enumerate(frames[client]) if json.loads(row["text"]) == request)
        return frames[client][index:index + 2]

    for owner, peer in zip(span("a", "owner-delta"), span("b", "foreign-delta"), strict=True):
        owner["observationOrder"], peer["observationOrder"] = peer["observationOrder"], owner["observationOrder"]
    with pytest.raises(ValueError, match="observation order"):
        asyncio.run(foreign.replay(frames, journey))


def test_prepare_uses_the_staged_increment_condition_and_heartbeat_lines(tmp_path):
    fixture = active.prepare(Path(__file__).resolve().parents[1], tmp_path / "active")
    lines = Path(fixture["source"]).read_text(encoding="utf-8-sig").splitlines()
    assert lines[fixture["traceLine"] - 1].strip() == "iteration = unchecked(iteration + 1);"
    assert lines[fixture["resumedBreakpointLine"] - 1].strip() == "if (iteration % 20 == 0)"
    assert lines[fixture["breakpointLine"] - 1].strip() == 'Console.WriteLine($"NATIVE_PAUSE_HEARTBEAT iteration={iteration}");'


@pytest.mark.parametrize(("label", "arguments"), [
    ("foreign-scopes", {"frame_id": 82}),
    ("foreign-output", {"checkpoint": "never-created"}),
    ("foreign-delta", {"cursor": {"buffer_size": 0}}),
])
def test_replay_requires_exact_capability_from_a(label, arguments):
    frames, journey = capture()
    change_original(frames, journey, "b", label, "request", lambda row: row["params"].update(arguments=arguments))
    with pytest.raises(ValueError, match="wrong raw request"):
        asyncio.run(foreign.replay(frames, journey))


@pytest.mark.parametrize(("label", "data", "reason"), [
    ("foreign-scopes", [{"name": "Locals", "variablesReference": 1024}], "disclosing scope"),
    ("foreign-output", {"status": "PASS", "matches": [{"text": "a-only"}]}, "disclosing output"),
    ("foreign-delta", {"entries": [{"value": "a-only"}]}, "empty delta"),
])
def test_replay_rejects_leaked_data_despite_the_idle_state(label, data, reason):
    frames, journey = capture()

    def leak(row):
        payload = row["result"]["structuredContent"]
        payload["data"] = data
        row["result"]["content"][0]["text"] = json.dumps(payload)

    change_original(frames, journey, "b", label, "response", leak)
    with pytest.raises(ValueError, match=reason):
        asyncio.run(foreign.replay(frames, journey))


def test_replay_rejects_trace_rows_hidden_in_the_alternate_content():
    frames, journey = capture()

    def leak(row):
        content = row["result"]["content"][0]
        payload = json.loads(content["text"])
        payload["data"]["entries"] = [{"value": "a-only"}]
        content["text"] = json.dumps(payload)

    change_original(frames, journey, "b", "foreign-delta", "response", leak)
    with pytest.raises(ValueError, match="conflicting tool reply content"):
        asyncio.run(foreign.replay(frames, journey))


def test_replay_rejects_substituted_reply_and_crossed_receiver_order():
    frames, journey = capture()
    reply = journey["calls"]["b"]["foreign-scopes"]["response"]
    reply["id"] += 1
    with pytest.raises(ValueError, match="exactly one wire frame"):
        asyncio.run(foreign.replay(frames, journey))
    reply["id"] -= 1
    frames["b"][0]["observationOrder"] = frames["a"][-1]["observationOrder"] + 1
    with pytest.raises(ValueError, match="observation order"):
        asyncio.run(foreign.replay(frames, journey))


def test_replay_requires_the_original_stop_and_checkpoint_to_survive():
    frames, journey = capture()

    def replace_stop(row):
        item = row["result"]["contents"][0]
        item["text"] = json.dumps({**json.loads(item["text"]), "lastStopAt": 401})

    change_original(frames, journey, "a", "owner-read-after", "response", replace_stop)
    with pytest.raises(ValueError, match="selected stop changed"):
        asyncio.run(foreign.replay(frames, journey))

    frames, journey = capture()

    def replace_checkpoint(row):
        item = row["result"]["content"][0]
        payload = json.loads(item["text"])
        payload["data"]["searched_range"]["start_byte"] += 1
        item["text"] = json.dumps(payload)

    change_original(frames, journey, "a", "owner-output", "response", replace_checkpoint)
    with pytest.raises(ValueError, match="original checkpoint"):
        asyncio.run(foreign.replay(frames, journey))
