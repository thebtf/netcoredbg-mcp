"""Observe the stock mux peer using identifiers issued by the real stopped owner."""

import json
from math import isfinite

from . import native_protocol_active as active
from . import native_protocol_mux_active as mux
from .installed_reference_consumer import require
from .native_protocol_prompt_examples import heartbeats, same_source

JOURNEY = "mux-foreign-owner"
CHECKPOINT = "ncd007-foreign-owner"
EXPRESSION = "iteration"


async def observe(ask, fixture, live_stop):
    """Compare foreign reads at the original stop, then resume for one trace evaluation."""
    async def resource(client, label, uri):
        return mux.resource(await ask(client, label, "resources/read", {"uri": uri}), uri)

    async def state(client, label):
        return json.loads(await resource(client, label, active.STATE))

    async def tool(client, label, name, arguments):
        reply = (await ask(client, label, "tools/call", {"name": name, "arguments": arguments}))["response"]
        payload = active.payload(reply)
        content = reply["result"].get("content")
        if content is not None:
            require(isinstance(content, list) and len(content) == 1 and isinstance(content[0], dict)
                    and isinstance(content[0].get("text"), str) and json.loads(content[0]["text"]) == payload,
                    f"{client}/{label} has conflicting tool reply content")
        require(isinstance(payload, dict) and payload.get("state") == ("stopped" if client == "a" else "idle"),
                f"{client}/{label} did not report its own state")
        if label != "foreign-scopes":
            active.refusal(payload, label, reply)
        return payload

    async def object_data(client, label, name, arguments):
        data = (await tool(client, label, name, arguments)).get("data")
        if not isinstance(data, dict):
            raise ValueError(f"{client}/{label} has no data object")
        return data

    stack = await object_data("a", "owner-stack", "get_call_stack", {"levels": 1})
    frames = stack.get("frames")
    if not (isinstance(frames, list) and len(frames) == 1 and isinstance(frames[0], dict)):
        raise ValueError("a did not return one stopped frame")
    frame = frames[0]
    frame_id = frame.get("id")
    require(
        type(frame_id) is int and frame_id >= 0
        and same_source(frame.get("source"), fixture["source"])
        and frame.get("line") == fixture["breakpointLine"],
        "a's frame did not name the fixture breakpoint",
    )
    before = live_stop(await state("a", "owner-read-before"))
    selected = before["currentFrameId"]
    require(
        type(selected) is int and selected == frame_id, "a's state did not select the issued frame",
    )

    created = await object_data("a", "owner-checkpoint", "output_checkpoint", {"name": CHECKPOINT})
    require(created.get("status") == "PASS" and created.get("checkpoint") == CHECKPOINT
            and all(type(created.get(key)) is int and created[key] > 0 for key in ("entry_count", "byte_offset")),
            "a did not create a checkpoint over the fixture output")
    scope_args = {"frame_id": frame_id}
    output_args = {"checkpoint": created["checkpoint"]}
    refused = await tool("b", "foreign-scopes", "get_scopes", scope_args)
    error = refused.get("error")
    require(isinstance(error, str) and bool(error.strip()) and refused.get("data") is None,
            "b did not refuse a's frame without disclosing scope data")
    output = (await tool("b", "foreign-output", "output_assert_since", output_args)).get("data")
    require(output == {"status": "FAIL", "reason": "output checkpoint not found", **output_args},
            "b did not reject a's output checkpoint without disclosing output data")
    require(mux.idle_state(await state("b", "foreign-read-after")), "b did not remain idle")
    require(live_stop(await state("a", "owner-read-after")) == before, "a's selected stop changed during b's reads")

    scopes = (await tool("a", "owner-scopes", "get_scopes", scope_args)).get("data")
    require(isinstance(scopes, list) and any(isinstance(row, dict) and row.get("name")
                and type(row.get("variablesReference")) is int and row["variablesReference"] > 0 for row in scopes),
            "a could no longer read scopes on the original frame")
    checked = await object_data("a", "owner-output", "output_assert_since", output_args)
    searched = checked.get("searched_range")
    require(isinstance(searched, dict) and checked.get("status") == "PASS"
            and checked.get("checkpoint") == created["checkpoint"] and searched.get("start_entry") == created["entry_count"]
            and searched.get("start_byte") == created["byte_offset"], "a could no longer use its original checkpoint")

    source = fixture["source"]
    trace_line, stop_line = fixture["traceLine"], fixture["resumedBreakpointLine"]
    require(type(trace_line) is int and type(stop_line) is int
            and 0 < trace_line == stop_line - 1 and stop_line < fixture["breakpointLine"],
            "the trace and resumed breakpoint must be distinct from the original breakpoint")
    tracepoint = await object_data("a", "owner-tracepoint", "add_tracepoint",
                                  {"file": source, "line": trace_line, "expression": EXPRESSION})
    trace_id = tracepoint.get("id")
    require(isinstance(trace_id, str) and bool(trace_id.strip()) and same_source(tracepoint.get("file"), source)
            and tracepoint.get("line") == trace_line and tracepoint.get("expression") == EXPRESSION,
            "a did not register the fixture tracepoint")
    stop = await object_data("a", "owner-resumed-breakpoint", "add_breakpoint", {"file": source, "line": stop_line})
    require(same_source(stop.get("file"), source) and stop.get("line") == stop_line and stop.get("verified") is True,
            "a did not register the next ordinary breakpoint")
    marked = await object_data("a", "owner-cursor", "mark_trace_cursor", {"tracepoint_id": trace_id})
    cursor = marked.get("cursor")
    require(isinstance(cursor, dict) and cursor.get("tracepoint_id") == trace_id
            and type(cursor.get("buffer_size")) is int and marked.get("buffer_size") == cursor["buffer_size"] == 0
            and cursor.get("after_timestamp") is None,
            "a did not mark an empty cursor for its new tracepoint")
    pre_resume = live_stop(await state("a", "owner-read-before-resume"))
    require(all(pre_resume[key] == before[key] for key in ("lastStopAt", "currentThreadId")),
            "a did not retain the original breakpoint before resume")
    previous = heartbeats(await resource("a", "owner-heartbeat-before", active.OUTPUT))

    continued = await tool("a", "owner-continue", "continue_execution", {})
    location = continued.get("location")
    require(continued.get("reason") == "breakpoint" and continued.get("timed_out") is False
            and isinstance(location, dict) and same_source(location.get("file"), source) and location.get("line") == stop_line,
            "a did not continue to the next ordinary breakpoint")
    resumed = live_stop(await state("a", "owner-read-resumed"), after=before["lastStopAt"])
    require(continued.get("thread_id") == resumed["currentThreadId"] == before["currentThreadId"],
            "a's resumed breakpoint was not on the original fixture thread")

    # Resuming the write prints iteration before the trace evaluates it on the next increment.
    written = heartbeats(await resource("a", "owner-heartbeat", active.OUTPUT))
    require(bool(written) and written[-1] == (previous[-1] if previous else 0) + 20,
            "a did not retain the next heartbeat printed before the trace")
    trace_args = {"cursor": cursor}
    owner_delta = await object_data("a", "owner-delta", "get_trace_delta", trace_args)
    entries = owner_delta.get("entries")
    if not (isinstance(entries, list) and len(entries) == owner_delta.get("available") == owner_delta.get("total") == 1
            and isinstance(entries[0], dict) and owner_delta.get("stale") is False and owner_delta.get("cursor") == cursor):
        raise ValueError("a did not read one trace row from its original cursor")
    row = entries[0]
    stamp = row.get("timestamp")
    require(row.get("tracepoint_id") == trace_id and same_source(row.get("file"), source)
            and row.get("line") == trace_line and row.get("expression") == EXPRESSION
            and row.get("value") == str(written[-1]) and type(row.get("thread_id")) is int
            and row["thread_id"] == resumed["currentThreadId"]
            and type(stamp) in (int, float) and isfinite(stamp) and stamp > 0,
            "a's trace row did not match the fixture heartbeat, location, or thread")

    delta = await object_data("b", "foreign-delta", "get_trace_delta", trace_args)
    # The released idle peer can echo the cursor with stale=false; row delivery is the isolation check.
    require(delta.get("entries") == [] and delta.get("available") == delta.get("total") == 0,
            "b did not return an empty delta for a's trace cursor")
    require(mux.idle_state(await state("b", "foreign-trace-state")), "b did not remain idle after reading a's cursor")
    return {"stop": before, "resumedStop": resumed, "scopeError": error, "ownerTraceRows": len(entries)}


async def replay(frames, journey):
    """Re-evaluate the exact receiver exchanges in their cross-client observation order."""
    calls = journey["calls"]
    timeline = []
    tails = dict.fromkeys(mux.CLIENTS, -1)

    async def ask(client, label, method, params):
        row = calls[client].get(label)
        require(isinstance(row, dict), f"{client}/{label} is missing its original exchange")
        left, right = active.window(frames[client], row)
        request, reply = row["request"], row["response"]
        require(request.get("method") == method and request.get("params") == params,
                f"{client}/{label} has the wrong raw request")
        require(type(request.get("id")) is int and type(reply.get("id")) is int and request["id"] == reply["id"]
                and request.get("jsonrpc") == reply.get("jsonrpc") == "2.0" and "method" not in reply
                and ("result" in reply) != ("error" in reply), f"{client}/{label} has the wrong raw reply envelope")
        require(left > tails[client], f"{client}/{label} has crossed raw frames")
        tails[client] = right
        timeline.extend(frames[client][index].get("observationOrder") for index in (left, right))
        return row

    identity = journey["identity"]
    require(identity.get("error") is None and type(identity.get("createTime")) in (int, float)
            and identity["createTime"] > 0, "a has no recorded live process birth")

    def recorded_stop(state, *, after=None):
        return mux.selected_stop(state, identity["pid"], after=after)

    start = await ask("a", "still-stopped", "resources/read", {"uri": active.STATE})
    initial = recorded_stop(json.loads(mux.resource(start, active.STATE)))
    observed = await observe(ask, journey["fixture"], recorded_stop)
    require(all(observed["stop"][key] == initial[key] for key in ("currentThreadId", "lastStopAt", "stopReason")),
            "a issued capabilities from a different stop than the mux breakpoint")
    await ask("a", "stop", "tools/call", mux.STOP_REQUEST)
    require(all(type(stamp) is int and stamp > 0 for stamp in timeline)
            and all(left < right for left, right in zip(timeline, timeline[1:])),
            "the original two receivers disagree with the observation order")
    require(observed == journey.get("ownerObservation"), "owner observation disagrees with its originals")
    return observed
