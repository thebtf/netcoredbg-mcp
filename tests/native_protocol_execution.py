"""Observe one successful and one cancelled continue on each installed legacy wire."""

from __future__ import annotations

import asyncio
import json
from functools import partial
from pathlib import Path

from . import native_inspection_runner as inspection
from . import native_protocol_prompt_console as console
from .native_inspection_oracle import marker_lines, read_journal
from .native_install_runner import require
from .native_protocol_prompt_examples import same_source

JOURNEY = "installed-execution-progress"
PROGRESS = "notifications/progress"
CANCEL = "notifications/cancelled"
READY = {"a-ready", "b-ready"}
RUNNING = ("inner", "outer", "a-running-1")


def motion_params(token):
    return {"name": "continue_execution", "arguments": {}, "_meta": {"progressToken": token}}


def heartbeat(params):
    return params.get("progress") == 30 and str(params.get("message", "")).startswith("Still waiting... (")


def require_stop(actual, state_reply, pid, source, line):
    state = inspection.data(state_reply, state="stopped")
    location = actual.get("location", {})
    require(actual.get("state") == "stopped" and actual.get("reason") == state.get("stopReason") == "breakpoint"
            and actual.get("timed_out") is False and state.get("debuggeePid") == pid
            and actual.get("thread_id") == state.get("currentThreadId")
            and type(actual.get("thread_id")) is int and actual["thread_id"] > 0
            and location.get("line") == line and same_source(location.get("file"), str(source)),
            "Successful motion did not stop at the original owned fixture breakpoint")


def require_cancellation(reply):
    error = reply.get("protocolError")
    require(isinstance(error, dict) and type(error.get("code")) is int and error["code"] == 0
            and error.get("message") == "Request cancelled", "Missing released-dialect terminal cancellation")


def require_running(reply, pid):
    state = inspection.data(reply, state="running")
    require(state.get("state") == "running" and state.get("debuggeePid") == pid,
            "MCP did not observe the original fixture still running after cancellation")


async def exercise(wire, journal, source, program, lines):
    await inspection.start_and_observe_entry(wire, journal, source, program)
    inspection.data(await wire.tool("initial-breakpoint", "add_breakpoint", file=str(source), line=lines["A_CALL"]))

    async def begin(label, *phases):
        token = f"{journal.nonce}:{label}"
        request = await wire.begin("tools/call", motion_params(token))
        rows = await journal.wait(*phases)
        async with asyncio.timeout(12):
            while True:
                frame = await wire.receive()
                require("id" not in frame, f"Request {request} replied before its fixture gate was released: {frame}")
                params = frame.get("params", {})
                if frame.get("method") == PROGRESS and params.get("progressToken") == token and heartbeat(params):
                    break
        require(journal.alive() and journal.rows() == rows, "Original fixture did not stay held through the heartbeat")
        return {"requestId": request, "heldThrough": len(wire.frames), "heldJournal": list(rows.values())}

    async def finish(motion):
        async with asyncio.timeout(12):
            while True:
                reply = await wire.receive()
                if "id" in reply:
                    require(reply["id"] == motion["requestId"] and "method" not in reply
                            and (("result" in reply) != ("error" in reply)), f"Wrong motion reply: {reply}")
                    return inspection.tool_body(reply)

    success = await begin("stop", *sorted(READY))
    require(set(journal.rows()) == READY, "Fixture passed the first gate before release")
    journal.release("a-call")
    stopped = await finish(success)
    state = await wire.tool("post-stop", "get_debug_state")
    require_stop(stopped, state, journal.target[0], source, lines["A_CALL"])

    cancelled = await begin("cancel", *RUNNING)
    require(set(journal.rows()) == READY.union(RUNNING), "Fixture passed the cancellation gate before cancellation")
    await wire.send(method=CANCEL, params={"requestId": cancelled["requestId"], "reason": "owned held execution"})
    require_cancellation(await finish(cancelled))
    require_running(await wire.tool("post-cancel", "get_debug_state"), journal.target[0])
    before_release = len(wire.frames)
    require(journal.alive() and list(journal.rows().values()) == cancelled["heldJournal"],
            "Cancellation changed the held fixture before release")
    journal.release("a-resume-1")
    advanced = await journal.wait("a-running-2")
    async with journal.family.monitor_shutdown():
        retired = await wire.tool("stop-owner", "stop_debug")
        require(inspection.data(retired, state="idle")["success"] is True, "Owned fixture cleanup was refused")
    return {"source": str(source), "success": success, "cancelled": cancelled, "beforeSecondRelease": before_release,
            "postCancelJournal": list(advanced.values())}


def verify_wire(frames, observation, source, line, journal):
    console.require_clean_close(observation)
    records = console.exchanges(frames)
    report = observation["scenario"]
    target = observation["target"]
    require(target and any(row["target"] and [row["pid"], row["birth"]] == target
                           for row in observation["cleanup"]["observed"]), "Missing original fixture lifetime")
    success, cancelled = report["success"], report["cancelled"]
    motions = [row for row in records.values() if row["request"].get("method") == "tools/call"
               and row["request"].get("params", {}).get("name") == "continue_execution"]
    require([row["request"]["id"] for row in motions] == [success["requestId"], cancelled["requestId"]],
            "Expected two distinct continues separated by a real stop, with no replay")
    stopped, interrupted = motions
    stop_state, running_state, retired = (records[observation["calls"][label]]
                                        for label in ("post-stop", "post-cancel", "stop-owner"))
    for row in (stop_state, running_state):
        console.requested(row, "get_debug_state", {})
    console.requested(retired, "stop_debug", {})
    breakpoint = records[observation["calls"]["initial-breakpoint"]]
    console.requested(breakpoint, "add_breakpoint", {"file": source, "line": line})
    inspection.data(console.tool_body(breakpoint))

    notices = {"stop": [], "cancel": []}
    tokens = {f"{observation['nonce']}:{label}": label for label in notices}
    for label, row in zip(notices, motions):
        require(row["request"]["params"] == motion_params(f"{observation['nonce']}:{label}"),
                f"Request lost its original {label} progress token")
    cancellations = []
    for index, row in enumerate(frames):
        message = json.loads(row["text"])
        if message.get("method") == PROGRESS:
            params = message["params"]
            label = tokens.get(params.get("progressToken"))
            require(row["direction"] == "received" and "id" not in message and label is not None
                    and type(params.get("progress")) in (int, float) and params.get("total") == 100
                    and isinstance(params.get("message"), str), "Progress was not received for an original token")
            notices[label].append((index, params))
        elif message.get("method") == CANCEL:
            require(row["direction"] == "sent" and "id" not in message
                    and message["params"]["requestId"] == cancelled["requestId"], "Cancellation named the wrong request")
            cancellations.append(index)
    require(len(cancellations) == 1, "Expected exactly one cancellation")
    cancel_at, = cancellations
    require(breakpoint["sent"] < breakpoint["received"] < stopped["sent"] < success["heldThrough"] <= stopped["received"] < stop_state["sent"]
            < stop_state["received"] < interrupted["sent"] < cancelled["heldThrough"] <= cancel_at
            < interrupted["received"] < running_state["sent"] < running_state["received"]
            < report["beforeSecondRelease"] <= retired["sent"] < retired["received"], "Motion, gates and replies were out of order")
    for label, row, evidence in (("stop", stopped, success), ("cancel", interrupted, cancelled)):
        updates = notices[label]
        values = [params["progress"] for _, params in updates]
        waiting = updates[2:-1] if label == "stop" else updates[2:]
        require(values[:2] == [0, 30] and waiting
                and all(heartbeat(params) for _, params in waiting)
                and all(row["sent"] < pos < row["received"] for pos, _ in updates)
                and waiting[0][0] < evidence["heldThrough"], f"{label} lost held progress or continued after its outcome")
        if label == "stop":
            terminal, params = updates[-1]
            require(evidence["heldThrough"] <= terminal and params["progress"] == 100
                    and params["message"] == "Program stopped: breakpoint", "Terminal progress did not identify the actual stop")

    require_stop(console.tool_body(stopped), console.tool_body(stop_state), target[0], source, line)
    require_cancellation(console.tool_body(interrupted))
    require_running(console.tool_body(running_state), target[0])
    require(inspection.data(console.tool_body(retired), state="idle")["success"] is True,
            "Original fixture session did not retire")

    phases = list(journal)
    rows = list(journal.values())
    require(set(phases[:2]) == READY and tuple(phases[2:]) == (*RUNNING, "a-running-2")
            and success["heldJournal"] == rows[:2] and cancelled["heldJournal"] == rows[:-1]
            and report["postCancelJournal"] == rows, "Original journal did not show the held and resumed fixture")
    return {"target": target, "stopRequestId": success["requestId"], "cancelRequestId": cancelled["requestId"],
            "progress": {label: [{"frame": position, **params} for position, params in updates]
                         for label, updates in notices.items()},
            "stopResponse": stopped["response"], "cancelResponse": interrupted["response"],
            "postCancelState": running_state["response"], "naturalEof": True}


def verify(capture: Path, source: Path):
    observation = json.loads((capture / "observation.json").read_bytes())
    original = observation["scenario"]["source"]
    target = tuple(observation["target"])
    journal = read_journal((capture / "fixture.jsonl").read_bytes(), nonce=observation["nonce"], target=target, closed=True)
    return verify_wire(json.loads((capture / "frames.json").read_bytes()), observation, original,
                       marker_lines(source)["A_CALL"], journal)


def require_pair(outcomes):
    require(outcomes.keys() == console.SIDES, "Missing installed execution peer")
    failures = [f"{side}: {row['error']}" for side, row in outcomes.items() if "error" in row]
    require(not failures, "; ".join(failures))
    require(len({tuple(row["target"]) for row in outcomes.values()}) == 2,
            "Both installed peers reused an owned fixture lifetime")


capture = partial(console.capture_fixture, label=JOURNEY, fixture=inspection.FIXTURE,
                  measure=marker_lines, observe=inspection.observe, exercise=exercise, verify=verify)
