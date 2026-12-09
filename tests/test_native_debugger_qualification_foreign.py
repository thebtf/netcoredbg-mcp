import asyncio
import json
from itertools import count

import pytest

from . import native_debugger_qualification_foreign as foreign


def capture(*, stale=False, owner_rows=()):
    frames = {"a": [], "b": []}
    calls = {"a": {}, "b": {}}
    order = count(1)
    source, line = "/owned/active/Program.cs", 47
    stopped = {"state": "stopped", "debuggeePid": 321, "currentThreadId": 5,
               "currentFrameId": 83, "stopReason": "breakpoint", "lastStopAt": 400}

    def exchange(client, label, method, params, result):
        key = len(calls[client]) + 1
        request = {"jsonrpc": "2.0", "id": key, "method": method, "params": params}
        reply = {"jsonrpc": "2.0", "id": key, "result": result}
        calls[client][label] = {"request": request, "response": reply}
        for direction, message in (("sent", request), ("received", reply)):
            frames[client].append({"direction": direction, "text": json.dumps(message), "observationOrder": next(order)})

    def state(client, label, value):
        uri = "debug://state"
        exchange(client, label, "resources/read", {"uri": uri}, {"contents": [{"uri": uri, "text": json.dumps(value)}]})

    def tool(client, label, name, arguments, **payload):
        result = {"content": [{"type": "text", "text": json.dumps(payload)}], "isError": False}
        if client == "b":
            result["structuredContent"] = payload
        exchange(client, label, "tools/call", {"name": name, "arguments": arguments}, result)

    checkpoint = "ncd007-foreign-owner"
    cursor = {"after_timestamp": 123.5, "tracepoint_id": None, "buffer_start_timestamp": 120.25, "buffer_size": 2}
    scope_error = "DAP client not running"
    state("a", "still-stopped", {**stopped, "currentFrameId": None})
    tool("a", "owner-stack", "get_call_stack", {"levels": 1}, state="stopped",
         data={"frames": [{"source": source, "line": line, "id": 83}]})
    state("a", "owner-read-before", stopped)
    tool("a", "owner-checkpoint", "output_checkpoint", {"name": checkpoint}, state="stopped",
         data={"status": "PASS", "checkpoint": checkpoint, "entry_count": 6, "byte_offset": 211})
    tool("a", "owner-cursor", "mark_trace_cursor", {}, state="stopped", data={"cursor": cursor, "buffer_size": 2})
    tool("b", "foreign-scopes", "get_scopes", {"frame_id": 83}, state="idle", error=scope_error)
    tool("b", "foreign-output", "output_assert_since", {"checkpoint": checkpoint}, state="idle",
         data={"status": "FAIL", "reason": "output checkpoint not found", "checkpoint": checkpoint})
    tool("b", "foreign-delta", "get_trace_delta", {"cursor": cursor}, state="idle",
         data={"entries": [], "total": 0, "available": 0, "stale": stale, "cursor": cursor})
    state("b", "foreign-read-after", {"state": "idle", "threads": []})
    state("a", "owner-read-after", stopped)
    tool("a", "owner-scopes", "get_scopes", {"frame_id": 83}, state="stopped",
         data=[{"name": "Locals", "variablesReference": 1024}])
    tool("a", "owner-output", "output_assert_since", {"checkpoint": checkpoint}, state="stopped",
         data={"status": "PASS", "checkpoint": checkpoint, "searched_range": {"start_entry": 6, "start_byte": 211}})
    tool("a", "owner-delta", "get_trace_delta", {"cursor": cursor}, state="stopped",
         data={"stale": False, "cursor": cursor, "entries": list(owner_rows)})
    tool("a", "stop", "stop_debug", {}, state="idle", data={"success": True})
    journey = {
        "calls": calls, "fixture": {"source": source, "breakpointLine": line},
        "identity": {"pid": 321, "createTime": 33.5, "error": None},
        "ownerObservation": {"scopeError": scope_error, "ownerTraceRows": len(owner_rows),
                             "stop": {key: stopped[key] for key in ("currentThreadId", "currentFrameId", "stopReason", "lastStopAt")}},
    }
    return frames, journey


def change_original(frames, journey, client, label, field, change):
    message = journey["calls"][client][label][field]
    direction = "sent" if field == "request" else "received"
    frame = next(row for row in frames[client] if row["direction"] == direction and json.loads(row["text"]) == message)
    change(message)
    frame["text"] = json.dumps(message)


@pytest.mark.parametrize(("stale", "owner_rows"), [(False, ()), (True, ({"value": "a-only"},))])
def test_replay_distinguishes_empty_idle_delta_from_owner_rows(stale, owner_rows):
    observed = asyncio.run(foreign.replay(*capture(stale=stale, owner_rows=owner_rows)))
    assert observed["ownerTraceRows"] == len(owner_rows)
    assert observed["scopeError"] == "DAP client not running"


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
