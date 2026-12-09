"""Exercise a held evaluation and held disconnect on a private installed native mux side."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from dataclasses import dataclass
from pathlib import Path

import psutil

from .installed_reference_consumer import PROTOCOL, require
from .native_lifecycle_launch import (
    BIRTH_TOLERANCE_MS,
    adapter_transcript,
    identity,
    kernel_start_ticks,
    live,
    only_entry,
    payload,
    same_path,
    stop_overlap_reply,
)
from .native_protocol_active import STATE
from .native_protocol_mux_active import descendants, idle_state, resource
from .native_protocol_mux_transport import EOF_TIMEOUT

WAIT = 12
POLL = 0.01
EXPRESSION = "fixture:hold"
VALUE = "private controlled evaluation payload"
TICKS_AT_UNIX_EPOCH = 621355968000000000


@dataclass(frozen=True)
class Control:
    """A fresh directory and an admitted adapter apphost, for the native side only."""

    directory: Path
    adapter: Path

    def __post_init__(self):
        require(
            self.directory.is_absolute() and self.adapter.is_absolute(),
            "Use absolute control paths",
        )
        require(self.adapter.is_file(), "The admitted controlled adapter apphost is missing")
        self.directory.mkdir()

    @property
    def journal(self) -> Path:
        return self.directory / "controlled-dap.jsonl"

    @property
    def evaluate_release(self) -> Path:
        return self.directory / "evaluate-release"

    @property
    def graceful_release(self) -> Path:
        return self.directory / "graceful-release"

    @property
    def env(self) -> dict[str, str]:
        """Overlay on the mux side's upstream launch environment before capture."""
        return {
            "NETCOREDBG_PATH": str(self.adapter),
            "CONTROLLED_DAP_OPTIONS": (
                "--spawn-descendant;--block-graceful-shutdown;--lifecycle-mode=all-stop"
            ),
            "CONTROLLED_DAP_TRANSCRIPT": str(self.journal),
            "CONTROLLED_DAP_STACK_TRACE_RESPONSE_RELEASE": str(self.evaluate_release),
            "CONTROLLED_DAP_GRACEFUL_RELEASE": str(self.graceful_release),
        }


def _records(rows, kind, command=None):
    return [
        row
        for row in rows
        if row["kind"] == kind and (command is None or row.get("command") == command)
    ]


def generations(rows):
    starts = [index for index, row in enumerate(rows) if row["kind"] == "startup"]
    require(
        not rows or (bool(starts) and starts[0] == 0), "Journal record before its startup birth"
    )
    require(len(starts) <= 2, "Expected exactly two generations, not another startup")
    return [rows[start:end] for start, end in zip(starts, [*starts[1:], len(rows)])]


def _birth(row) -> tuple[int, int]:
    pid, ticks = row.get("processId"), row.get("processStartTimeUtcTicks")
    if type(pid) is not int or pid <= 0 or type(ticks) is not int or ticks <= 0:
        raise ValueError("Controlled process record has no PID and birth")
    return pid, ticks


def _arguments(request):
    arguments = json.loads(request["arguments"])
    require(isinstance(arguments, dict), f"Missing DAP arguments for {request['command']}")
    return arguments


def _matched(rows, kind, request):
    sequence = request.get("sequence")
    record = only_entry(rows, kind)
    require(
        type(sequence) is int
        and type(record.get("sequence")) is int
        and record["sequence"] == sequence
        and rows.index(request) < rows.index(record),
        f"{kind} did not follow and match the original DAP request sequence",
    )
    return record


def _disconnect(rows):
    request = only_entry(rows, "request", "disconnect")
    arguments = _arguments(request)
    require(
        arguments.get("restart", False) is False and arguments.get("terminateDebuggee") is True,
        "The one disconnect must terminate its launched target",
    )
    return request


def verify_transcript(rows, old_frame, fresh_frame):
    segments = generations(rows)
    require(len(segments) == 2, "Expected exactly two generations")
    old, fresh = segments
    births = [
        _birth(only_entry(segment, kind))
        for segment in segments
        for kind in ("startup", "descendant")
    ]
    require(len(set(births)) == 4, "The startup birth or descendant was reused across generations")
    for segment in segments:
        launch = only_entry(segment, "request", "launch")
        stopped = only_entry(segment, "stopped-event")
        disconnect = _disconnect(segment)
        require(
            segment.index(launch) < segment.index(stopped) < segment.index(disconnect),
            "The generation did not launch and stop before disconnect",
        )
        _matched(segment, "disconnect-response", disconnect)
    evaluated = only_entry(old, "request", "evaluate")
    args = _arguments(evaluated)
    require(
        args.get("expression") == EXPRESSION and args.get("frameId") == old_frame,
        "The old evaluate did not address the issued stopped frame",
    )
    gated = _matched(old, "evaluate-response-gated", evaluated)
    written = _matched(old, "evaluate-response-written", evaluated)
    require(
        old.index(only_entry(old, "stopped-event"))
        < old.index(evaluated)
        < old.index(gated)
        < old.index(written)
        < old.index(only_entry(old, "disconnect-response")),
        "Evaluation was not gated at the old stop and written before its retirement",
    )
    require(not _records(old, "request", "continue"), "The old generation resumed during restart")
    require(not _records(fresh, "request", "evaluate"), "The held evaluation was dispatched again")
    scopes = only_entry(fresh, "request", "scopes")
    require(
        _arguments(scopes).get("frameId") == fresh_frame
        and fresh.index(scopes) < fresh.index(_disconnect(fresh)),
        "The only fresh scopes dispatch must come from the newly issued frame",
    )
    return {
        "evaluate": evaluated["sequence"],
        "restartDisconnect": _disconnect(old)["sequence"],
        "stopDisconnect": _disconnect(fresh)["sequence"],
    }


def tool_reply(reply):
    result = reply.get("result")
    require(isinstance(result, dict), f"Expected a correlated tool result, got {reply}")
    return payload(result)


def require_tool_reply(reply):
    is_error, body = tool_reply(reply)
    require(not is_error and "error" not in body, f"Tool refused: {body}")
    return body


def evaluation_outcome(reply, *, before_release):
    is_error, body = tool_reply(reply)
    error, data = body.get("error"), body.get("data")
    if is_error or error is not None:
        require(
            isinstance(error, str)
            and (
                "outcome is unknown" in error.casefold() or "may have executed" in error.casefold()
            )
            and "do not retry automatically" in error.casefold()
            and data is None,
            "The in-flight evaluate refusal did not report explicit uncertainty",
        )
        return "uncertain"
    require(not before_release, "Evaluation claimed a value before release")
    require(
        isinstance(data, dict) and data.get("result") == VALUE,
        "Evaluation did not return the controlled terminal value",
    )
    return "confirmed-value"


def reply_frame(wire, reply) -> int:
    located = [index for index, frame in enumerate(wire.frames)
               if frame["direction"] == "received" and json.loads(frame["text"]) == reply]
    require(len(located) == 1, "Expected one original received frame for the correlated reply")
    return located[0]


def wire_mark(wire) -> int:
    """The frame count a later event is anchored at on the receiver's own wire."""
    return len(wire.frames)


def event(name, *, wire=None, journal=None, **fields):
    """One timeline event, anchored to the wire frame or journal row that witnesses it."""
    return {"event": name, "wire": wire, "journal": journal, **fields}


def ordered(events):
    """Assign the contiguous observation order once every event is appended causally."""
    return [{"order": index, **row} for index, row in enumerate(events, start=1)]


def journal_anchor(generation, rows, row):
    """One journal record as a generation and an index inside that generation."""
    matches = [index for index, candidate in enumerate(rows) if candidate == row]
    require(len(matches) == 1, "The anchored journal record is not unique in its generation")
    return {
        "generation": generation,
        "row": matches[0],
        "kind": row.get("kind"),
        "command": row.get("command"),
        "sequence": row.get("sequence"),
    }


def timeline_value(events) -> dict:
    """Store one ordered timeline with the digest of its canonical bytes."""
    data = json.dumps(events, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    return {"sha256": hashlib.sha256(data).hexdigest(), "events": events}


def process_sample(incarnations, *, live_now=None):
    return {
        "adapter": {"pid": incarnations[0][0], "birth": incarnations[0][1]},
        "child": {"pid": incarnations[1][0], "birth": incarnations[1][1]},
        "adapterAlive": bool(live_now(*incarnations[0])) if live_now else True,
        "childAlive": bool(live_now(*incarnations[1])) if live_now else True,
    }


def stop_outcome(tail, request_id, sample, *, cancelled=None):
    """Only a confirmed terminal success or a recognized cancellation counts as stop success.

    An EOF with the original stop still outstanding is retained as unknown; any other
    refusal or RPC failure is rejected rather than credited as a stop.
    """
    replied, unknown = tail["replied"], tail["unknown"]
    if not replied:
        require(
            unknown == [request_id] and sample is None,
            "EOF neither accounted for the original stop nor reported an outstanding request",
        )
        return stop_overlap_reply([], request_id)
    require(
        set(replied) == {request_id} and not unknown and sample is not None,
        "EOF did not account for exactly one original stop reply",
    )
    result = stop_overlap_reply([replied[request_id]], request_id)
    require(
        result["kind"] in ("success", "cancelled"),
        f"Stop ended as {result['kind']}, which does not qualify a terminal stop outcome",
    )
    require(
        isinstance(cancelled, int) and cancelled < sample["frame"],
        "The terminal stop reply does not follow the matching cancellation",
    )
    if result["kind"] == "success":
        require(
            sample["releaseSent"] and sample["adapterGone"] and sample["childGone"],
            "Stop claimed success before release or full incarnation retirement",
        )
    return result


async def _journal_record(control, generation, kind, command=None):
    try:
        async with asyncio.timeout(WAIT):
            while True:
                segments = generations(adapter_transcript(control.journal))
                if len(segments) > generation:
                    rows = segments[generation]
                    if _records(rows, kind, command):
                        return rows, only_entry(rows, kind, command)
                await asyncio.sleep(POLL)
    except TimeoutError as error:
        raise TimeoutError(
            f"Generation {generation + 1} did not record {kind}/{command}"
        ) from error


def _owned(daemon, control, rows):
    startup, child_row = (only_entry(rows, kind) for kind in ("startup", "descendant"))
    require(startup.get("simpleControlledTree") is True, "Unexpected controlled adapter profile")
    ancestry = descendants(daemon)
    samples = []
    for row in (startup, child_row):
        pid, ticks = _birth(row)
        process = psutil.Process(pid)
        incarnation = identity(process)
        birth_ms = (ticks - TICKS_AT_UNIX_EPOCH) / 10_000
        require(
            incarnation in ancestry
            and abs(birth_ms - incarnation[1] * 1000) <= BIRTH_TOLERANCE_MS
            and same_path(process.exe(), control.adapter),
            "Journal birth did not name an owned adapter process",
        )
        if sys.platform == "linux":
            require(
                kernel_start_ticks(incarnation) == row.get("linuxStartTicks"),
                "Journal birth did not match the live kernel start tick",
            )
        samples.append(incarnation)
    adapter, child = samples
    parent = psutil.Process(child[0]).parent()
    require(
        child != adapter
        and parent is not None
        and identity(parent) == adapter
        and all(live(*sample) for sample in samples),
        "The recorded child is not the live adapter's descendant",
    )
    return adapter, child


async def _gone(samples):
    async with asyncio.timeout(WAIT):
        while any(live(*sample) for sample in samples):
            await asyncio.sleep(POLL)


async def journey(wires, markers, daemon, *, control: Control, program: Path, native: Path):
    """Pass to mux capture with ``with_daemon=True``; capture retains both original wires."""
    require(
        set(wires) == set(markers) == {"a", "b"} and wires["a"] is not wires["b"],
        "Two independent mux clients are required",
    )
    require(
        program.is_absolute() and program.is_file(), "The controlled launch needs a staged program"
    )
    require(
        not any(
            path.exists()
            for path in (control.journal, control.evaluate_release, control.graceful_release)
        ),
        "Control journal and release paths must start unused",
    )
    a, b = wires["a"], wires["b"]
    require(a.process.pid != b.process.pid, "Mux clients share one shim process")
    a_identity = identity(psutil.Process(a.process.pid))
    b_identity = identity(psutil.Process(b.process.pid))

    async def exchange(wire, method, params):
        return await wire.response(await wire.begin(method, params))

    async def begin_tool(wire, name, arguments):
        return await wire.begin("tools/call", {"name": name, "arguments": arguments})

    async def tool(wire, name, arguments):
        return await wire.response(await begin_tool(wire, name, arguments))

    async def state_until(predicate, phase):
        try:
            async with asyncio.timeout(WAIT):
                while True:
                    body = require_tool_reply(await tool(a, "get_debug_state", {}))
                    if predicate(body):
                        return body
                    await asyncio.sleep(POLL)
        except TimeoutError as error:
            raise TimeoutError(f"A did not report {phase}") from error

    async def b_live():
        reply = await exchange(b, "resources/read", {"uri": STATE})
        state = json.loads(resource({"response": reply}, STATE))
        ping = await exchange(b, "ping", {})
        require(
            idle_state(state) and ping.get("result") == {} and live(*b_identity) is not None,
            "B did not remain independently live and idle",
        )
        return {"state": reply["id"], "ping": ping["id"]}

    async def stopped(generation):
        rows, _ = await _journal_record(control, generation, "stopped-event")
        owned = _owned(daemon, control, rows)
        observed = await state_until(
            lambda body: body.get("state") == "stopped"
            and body.get("data", {}).get("debuggeePid") == owned[1][0]
            and body.get("data", {}).get("debuggeeAlive") is True,
            f"stopped generation {generation + 1}",
        )
        return owned, observed["data"]

    async def stack():
        mark = len(a.frames)
        body = require_tool_reply(await tool(a, "get_call_stack", {"levels": 1}))
        frames = body.get("data", {}).get("frames")
        require(
            body.get("state") == "stopped"
            and isinstance(frames, list)
            and bool(frames)
            and isinstance(frames[0], dict),
            "A did not issue a genuine stopped frame",
        )
        frame_id = frames[0].get("id")
        require(type(frame_id) is int and frame_id > 0, "Stopped frame has no ID")
        return frame_id, mark

    for client, wire in wires.items():
        root = Path(markers[client]).parent
        wire.roots = ({"uri": root.as_uri(), "name": root.name},)
        init = await exchange(
            wire,
            "initialize",
            {
                "protocolVersion": PROTOCOL,
                "clientInfo": {"name": f"controlled-mux-{client}", "version": "1"},
                "capabilities": {"roots": {"listChanged": False}},
            },
        )
        require(
            init.get("result", {}).get("protocolVersion") == PROTOCOL,
            f"{client} did not negotiate the expected MCP protocol",
        )
        await wire.send(method="notifications/initialized", params={})

    subscription = await exchange(a, "resources/subscribe", {"uri": STATE})
    require(subscription.get("result") == {}, "A did not open its own state subscription")
    b_before = await b_live()
    timeline = [event("b-before", wire={"client": "b", "frame": len(b.frames) - 1})]
    upstreams = []
    for pid, born in sorted(descendants(daemon)):
        try:
            process = psutil.Process(pid)
            if identity(process) == (pid, born) and same_path(process.exe(), native):
                upstreams.append({"pid": pid, "birth": born, "command": process.cmdline()})
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            continue
    require(len(upstreams) == 2, "The two original native MCP upstreams were not observed")
    launched = require_tool_reply(
        await tool(
            a,
            "start_debug",
            {
                "program": str(program),
                "cwd": str(program.parent),
                "pre_build": False,
                "stop_at_entry": True,
            },
        )
    )
    require(
        launched.get("data", {}).get("success") is True, "A did not launch the controlled fixture"
    )
    launch_rows = generations(adapter_transcript(control.journal))[0]
    timeline.append(
        event(
            "launch",
            wire={"client": "a", "frame": len(a.frames) - 1},
            journal=journal_anchor(0, launch_rows, only_entry(launch_rows, "request", "launch")),
        )
    )
    old, old_state = await stopped(0)
    old_rows = generations(adapter_transcript(control.journal))[0]
    old_frame, old_stack_at = await stack()
    timeline += [
        event(
            "old-generation-born",
            journal=journal_anchor(0, old_rows, only_entry(old_rows, "startup")),
            processes=process_sample(old),
        ),
        event(
            "old-stack-request",
            wire={"client": "a", "frame": old_stack_at},
            frame=old_frame,
        ),
    ]
    evaluate_id = await begin_tool(
        a, "evaluate_expression", {"expression": EXPRESSION, "frame_id": old_frame}
    )
    evaluate_at = len(a.frames) - 1
    old_rows, gated = await _journal_record(control, 0, "evaluate-response-gated")
    evaluated = only_entry(old_rows, "request", "evaluate")
    require(
        _matched(old_rows, "evaluate-response-gated", evaluated) == gated
        and _arguments(evaluated).get("frameId") == old_frame,
        "Wrong evaluate was held",
    )
    timeline.append(
        event(
            "evaluate-held",
            wire={"client": "a", "frame": evaluate_at},
            journal=journal_anchor(0, old_rows, evaluated),
        )
    )
    b_during = await b_live()
    timeline.append(event("b-during", wire={"client": "b", "frame": len(wires["b"].frames) - 1}))
    restart_id = await begin_tool(a, "restart_debug", {"rebuild": False})
    transition = await state_until(
        lambda body: body.get("state") == "unknown", "restart transition"
    )
    timeline.append(
        event(
            "restart-transition",
            wire={"client": "a", "frame": len(a.frames) - 1},
            requestId=restart_id,
            state=transition.get("state"),
        )
    )
    old_rows = generations(adapter_transcript(control.journal))[0]
    before_release = {
        message.get("id")
        for frame in a.frames
        if frame["direction"] == "received"
        if "method" not in (message := json.loads(frame["text"]))
    }
    require(
        not _records(old_rows, "evaluate-response-written")
        and all(live(*sample) for sample in old)
        and restart_id not in before_release,
        "The original evaluate or restart did not remain held",
    )
    evaluate_release_at = len(a.frames)
    control.evaluate_release.touch(exist_ok=False)
    timeline.append(
        event("evaluate-release", wire={"client": "a", "frame": evaluate_release_at})
    )

    # Restart closes inspection admission before waiting for the in-flight lease.
    # Keep disconnect held until the original adapter has actually written the answer.
    written_rows, written = await _journal_record(control, 0, "evaluate-response-written")
    timeline.append(
        event(
            "evaluate-written",
            wire={"client": "a", "frame": evaluate_release_at},
            journal=journal_anchor(0, written_rows, written),
        )
    )
    old_rows, _ = await _journal_record(control, 0, "request", "disconnect")
    restart_disconnect = _disconnect(old_rows)
    require(not _records(old_rows, "disconnect-response"), "Restart disconnect was not held")
    timeline.append(
        event(
            "restart-disconnect-held",
            wire={"client": "a", "frame": evaluate_release_at},
            journal=journal_anchor(0, old_rows, restart_disconnect),
        )
    )
    control.graceful_release.touch(exist_ok=False)
    timeline.append(
        event("restart-release", wire={"client": "a", "frame": evaluate_release_at})
    )
    evaluated = await a.response(evaluate_id)
    evaluate_at = reply_frame(a, evaluated)
    early = evaluate_at < evaluate_release_at
    evaluate_kind = evaluation_outcome(evaluated, before_release=early)
    evaluated_event = event("evaluate-reply", wire={"client": "a", "frame": evaluate_at})
    if early:
        transition_at = next(i for i, row in enumerate(timeline) if row["event"] == "restart-transition")
        timeline.insert(transition_at + int(evaluate_at > timeline[transition_at]["wire"]["frame"]),
                        evaluated_event)
    else:
        timeline.append(evaluated_event)
    restart_reply = await a.response(restart_id)
    restarted = require_tool_reply(restart_reply)
    require(restarted.get("data", {}).get("success") is True, "A did not complete its restart")
    timeline.append(event("restart-reply", wire={"client": "a", "frame": reply_frame(a, restart_reply)}))
    await _gone(old)
    fresh, fresh_state = await stopped(1)
    require(
        not set(fresh) & set(old)
        and "currentFrameId" in fresh_state
        and fresh_state["currentFrameId"] is None,
        "Restart did not retire the old generation and its selected frame",
    )
    fresh_rows = generations(adapter_transcript(control.journal))[1]
    timeline.append(
        event(
            "fresh-generation-born",
            journal=journal_anchor(1, fresh_rows, only_entry(fresh_rows, "startup")),
            processes=process_sample(fresh),
        )
    )
    timeline.append(
        event(
            "old-retired",
            wire={"client": "a", "frame": len(a.frames) - 1},
            processes=process_sample(old, live_now=live),
        )
    )

    # The fixture reuses raw DAP frame numbers. Probe the old handle before acquiring a new one.
    stale_reply = await tool(a, "get_scopes", {"frame_id": old_frame})
    _, stale = tool_reply(stale_reply)
    require(
        stale.get("error") == "Call get_call_stack for the current stopped context first."
        and stale.get("data") is None,
        "A did not reject the old frame without scope data",
    )
    fresh_frame, fresh_stack_at = await stack()
    timeline.append(
        event(
            "fresh-stack-request",
            wire={"client": "a", "frame": fresh_stack_at},
            frame=fresh_frame,
        )
    )
    scopes = require_tool_reply(await tool(a, "get_scopes", {"frame_id": fresh_frame})).get("data")
    require(
        isinstance(scopes, list)
        and any(
            isinstance(row, dict)
            and row.get("name") == "Locals"
            and type(row.get("variablesReference")) is int
            and row["variablesReference"] > 0
            for row in scopes
        ),
        "A could not read scopes on the newly acquired frame",
    )

    fresh_rows = generations(adapter_transcript(control.journal))[1]
    require(
        not _records(fresh_rows, "request", "disconnect"),
        "The new generation was already disconnecting before stop",
    )
    control.graceful_release.unlink()
    stop_id = await begin_tool(a, "stop_debug", {})
    timeline.append(
        event("stop-request", wire={"client": "a", "frame": len(a.frames) - 1}, requestId=stop_id)
    )
    release_at = None
    reply_sample = None

    def sample_reply(message):
        nonlocal reply_sample
        if "method" not in message and message.get("id") == stop_id:
            adapter_gone, child_gone = [live(*sample) is None for sample in fresh]
            reply_sample = {
                "frame": len(a.frames) - 1,
                "releaseSent": release_at is not None,
                "adapterGone": adapter_gone,
                "childGone": child_gone,
            }

    reader = asyncio.create_task(a.through_eof(sample_reply))
    try:
        rows, _ = await _journal_record(control, 1, "request", "disconnect")
        stop_disconnect = _disconnect(rows)
        timeline.append(
            event(
                "stop-disconnect-held",
                wire={"client": "a", "frame": len(a.frames) - 1},
                journal=journal_anchor(1, rows, stop_disconnect),
            )
        )
        await a.send(method="notifications/cancelled", params={"requestId": stop_id})
        cancelled = len(a.frames) - 1
        timeline.append(
            event("stop-cancelled", wire={"client": "a", "frame": cancelled}, requestId=stop_id)
        )
        a.process.stdin.close()
        async with asyncio.timeout(WAIT):
            await a.process.stdin.wait_closed()
        timeline.append(
            event("stdin-close", wire={"client": "a", "frame": len(a.frames)})
        )
        held = generations(adapter_transcript(control.journal))[1]
        sampled = [live(*process) is not None for process in fresh]
        require(
            not control.graceful_release.exists()
            and not _records(held, "disconnect-response")
            and all(sampled),
            "Fresh processes or disconnect did not stay held through stdin EOF",
        )
        timeline.append(
            event(
                "held-through-eof",
                wire={"client": "a", "frame": len(a.frames)},
                processes=process_sample(fresh, live_now=live),
            )
        )
        release_at = len(a.frames)
        control.graceful_release.touch(exist_ok=False)
        timeline.append(
            event("stop-release", wire={"client": "a", "frame": release_at})
        )
        tail = await reader
        timeline.append(
            event(
                "receiver-eof",
                wire={"client": "a", "frame": len(a.frames)},
                replied=sorted(tail["replied"]),
                unknown=tail["unknown"],
            )
        )
        exit_code = await asyncio.wait_for(a.process.wait(), EOF_TIMEOUT)
        require(exit_code == 0, "A did not exit naturally after stdin EOF")
        timeline.append(event("receiver-exit", exit_code=exit_code))
    finally:
        if not reader.done():
            reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)

    stop = stop_outcome(tail, stop_id, reply_sample, cancelled=cancelled)
    if reply_sample is not None:
        at_reply = process_sample(fresh)
        at_reply["adapterAlive"] = not reply_sample["adapterGone"]
        at_reply["childAlive"] = not reply_sample["childGone"]
        timeline.append(
            event(
                "stop-reply",
                wire={"client": "a", "frame": reply_sample["frame"]},
                requestId=stop_id,
                processes=at_reply,
                kind=stop["kind"],
            )
        )
    await _gone(fresh)
    require(
        all(live(*process) is None for process in (*old, *fresh)),
        "A witnessed adapter or child incarnation survived both retirements",
    )
    require(live(*a_identity) is None, "A's shim receiver stayed live after its exit")
    timeline.append(
        event("owner-retired", wire={"client": "a", "frame": len(a.frames)}, exitCode=exit_code)
    )
    b_after = await b_live()
    timeline.append(event("b-after", wire={"client": "b", "frame": len(wires["b"].frames) - 1}))
    require(
        control.journal.read_bytes().endswith(b"\n"), "Partial controlled adapter record after EOF"
    )
    journal = adapter_transcript(control.journal)
    sequences = verify_transcript(journal, old_frame, fresh_frame)
    events = ordered(timeline)
    require(
        [row["order"] for row in events] == list(range(1, len(events) + 1)),
        "The controlled timeline is not contiguous",
    )
    return {
        "old": {"processes": old, "state": old_state, "frame": old_frame, "retired": True},
        "fresh": {"processes": fresh, "state": fresh_state, "frame": fresh_frame, "retired": True},
        "restart": {"requestId": restart_id, "transition": transition},
        "evaluation": {
            "requestId": evaluate_id,
            "kind": evaluate_kind,
            "releaseFrameCount": evaluate_release_at,
        },
        "stale": stale_reply,
        "stop": {
            **stop,
            "requestId": stop_id,
            "replySample": reply_sample,
            "releaseFrameCount": release_at,
            "stdinClosedBeforeRelease": True,
            "receiverEof": True,
            "shimExitCode": exit_code,
        },
        "b": {"process": b_identity, "before": b_before, "during": b_during, "after": b_after},
        "sequences": sequences,
        "timeline": timeline_value(events),
        "witnessed": [
            {"role": role, "pid": process[0], "birth": process[1]}
            for role, process in (
                ("old-adapter", old[0]),
                ("old-child", old[1]),
                ("fresh-adapter", fresh[0]),
                ("fresh-child", fresh[1]),
                ("shim-a", a_identity),
                ("shim-b", b_identity),
            )
        ],
        "upstreams": upstreams,
        "subscriptionId": subscription["id"],
    }
