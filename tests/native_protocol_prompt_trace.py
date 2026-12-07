"""Drive Debug's literal trace and clean-slate examples on one owned console."""

from __future__ import annotations

import asyncio

from . import native_protocol_prompt_examples as prompt
from .native_inspection_runner import data, top_fixture_frame
from .native_install_runner import require
from .native_instrumentation_oracle import check_entries, trace_values, witness
from .native_instrumentation_runner import marker, terminal_continue_reply
from .native_protocol_prompt_exception import console_text

TRACE = "## Tracepoints & Snapshots"
RESET = "## Clean Slate: Always Clear Before Starting Fresh"
SECTIONS = (
    (TRACE, (
        ("addTrace", "add_tracepoint(file, line, expression)", " — logs expression value each time line is hit"),
        ("tracePass", "continue_execution()", " — let the app run through the tracepoints"),
        ("readTrace", "get_trace_log()", " — read all logged values in order"),
    )),
    (RESET, (
        ("clearBreakpoints", "clear_breakpoints()", " for ALL files that had breakpoints in previous runs"),
        ("clearFilters", "configure_exceptions(filters=[])", " — remove exception filters"),
        ("clearTrace", "clear_trace_log()", " — remove old tracepoint data"),
    )),
)


def rendered_examples(exchange, source, trace_line):
    request, reply = exchange["request"], exchange["response"]
    request_id = request["id"]
    lines, title_index = console_text(exchange, prompt.PROMPT, "# .NET Debugger Guide")

    arguments = {
        "addTrace": {"file": str(source), "line": trace_line, "expression": "counter"},
        "clearFilters": {"filters": []},
    }
    examples = {}
    for heading, calls in SECTIONS:
        require(lines.count(heading) == 1 and lines.index(heading) > title_index,
                f"Missing or repeated Debug section: {heading}")
        start = lines.index(heading) + 1
        end = next((i for i in range(start, len(lines)) if lines[i].startswith("## ")), len(lines))
        first = None
        for number, (label, literal, suffix) in enumerate(calls, 1):
            prefix = f"{number}. "
            rendered = prefix + literal + suffix
            matches = [i for i in range(start, end) if lines[i] == rendered]
            require(len(matches) == 1, f"Missing or altered Debug example: {label}")
            index = matches[0]
            if first is None:
                first = index
            require(index == first + number - 1, f"Reordered Debug example: {label}")
            examples[label] = {
                "promptRequestId": request_id,
                "promptReplyId": reply["id"],
                "messageIndex": 0,
                "heading": heading,
                "line": index + 1,
                "column": len(prefix) + 1,
                "renderedLine": rendered,
                "literal": literal,
                "params": {"name": literal.partition("(")[0], "arguments": arguments.get(label, {})},
            }
    return examples


def effect_tail(rows, phase, site):
    require(bool(rows) and (rows[-1]["phase"], rows[-1]["site"]) == (phase, site),
            f"Journal did not end at {phase}/{site}")


def movement_reached(reply, observed):
    state = observed["state"]
    frame = observed.get("frame")
    location = reply.get("location")
    return (
        reply.get("state") == "stopped" and "error" not in reply and "protocolError" not in reply
        and reply.get("timed_out") is False and reply.get("reason") == state.get("stopReason")
        and reply.get("thread_id") == state.get("currentThreadId")
        and (location is None or (isinstance(location, dict) and frame is not None
             and prompt.same_source(location.get("file"), frame["source"])
             and location.get("line") == frame.get("line")
             and location.get("function") == frame.get("name")))
    )


def check_clean_slate(*, removed, filters, first_entries, old_entries, erased, cleared_entries, new_entries):
    require(removed == 3 and filters == [], "Reset did not clear the three seeded locations and the exception filter")
    require(old_entries == first_entries and erased == len(first_entries) and cleared_entries == [],
            "Breakpoint clear changed history or the separate log clear did not erase it")
    require(new_entries == [], "A cleared tracepoint fired on the original process's second pass")


async def exercise(journey) -> dict:
    source = journey.source
    other = source.with_name("ControlSites.cs")
    before_trace = marker(other, "OTHER_FILE")
    trace_line = marker(source, "TRACE")
    checkpoint = marker(source, "CHECKPOINT")
    throw_line = marker(source, "CAUGHT_THROW")
    exit_gate = marker(source, "EXIT_GATE")
    wire = journey.wire
    prompt_id = await wire.begin("prompts/get", prompt.PROMPT)
    await wire.response(prompt_id)
    exchange = next(item for item in prompt.ordered_exchanges(wire.frames)
                    if item["request"]["id"] == prompt_id)
    examples = rendered_examples(exchange, source, trace_line)
    report = {"examples": examples, "receipts": {}, "fixture": {"source": str(source),
              "program": str(journey.program), "nonce": journey.nonce}, "first": {},
              "reset": {}, "second": {"status": "not-attempted"}}

    async def call(label, name, **arguments):
        receipt = report["receipts"][label] = {"requestId": await wire.request_tool(
            f"{next(journey.ordinal)}:{label}", name, **arguments), "replyId": None}
        reply = await wire.take(receipt["requestId"])
        # InspectionWire.take accepts only the original matching response ID.
        receipt["replyId"] = receipt["requestId"]
        return reply

    async def example(label):
        example_params = examples[label]["params"]
        return await call(label, example_params["name"], **example_params["arguments"])

    async def add_point(label, file, line):
        result = data(await call(label, "add_breakpoint", file=str(file), line=line))
        require(result.get("line") == line and prompt.same_source(result.get("file"), str(file)),
                f"Could not set the owned source point: {label}")

    async def observe_stop(label):
        state_reply = await call(label + "State", "get_debug_state")
        state = state_reply.get("data")
        observed = {"stateReply": state_reply, "state": state}
        if isinstance(state, dict) and state.get("state") == "stopped":
            stack_reply = await call(label + "Stack", "get_call_stack", levels=1)
            observed["stackReply"] = stack_reply
            frames = (stack_reply.get("data") or {}).get("frames")
            if isinstance(frames, list) and frames:
                frame = frames[0]
                file = frame.get("source")
                observed["frame"] = {**frame, "source": file.get("path") if isinstance(file, dict) else file}
        return observed

    def require_stop(observed, reason, file, line, method):
        state = data(observed["stateReply"], state="stopped")
        require(journey.live(identity) and state.get("debuggeePid") == identity[0]
                and state.get("stopReason") == reason and type(state.get("currentThreadId")) is int
                and state["currentThreadId"] > 0,
                f"Expected {reason} stop on the original fixture")
        return top_fixture_frame(observed["stackReply"], lambda n: n == line, file,
                                 lambda name: method in name)

    async def exception_info(label):
        return await call(label, "get_exception_info")

    first, reset, second = report["first"], report["reset"], report["second"]
    await add_point("traceEntryPoint", other, before_trace)
    await add_point("oldCheckpointPoint", source, checkpoint)
    await journey.start()
    identity, journal = journey.generations[-1]
    report["fixture"].update({"identity": identity, "journal": journal.name})
    journey.release("caught-throws")
    throw_gate = journal.with_suffix(".caught-throws.release")
    report["fixture"]["throwGate"] = throw_gate.name
    journey.release("first")
    await journey.stop_at("first", "after-function", other, before_trace, "OtherFile")
    first["entryStop"] = journey.stops[-1]
    armed = data(await call("armFilter", "configure_exceptions", filters=["all"]), state="stopped")
    require(armed.get("configured") is True and armed.get("filters") == ["all"],
            "Could not arm the first caught-throw seed")
    trace = data(await example("addTrace"), state="stopped")
    trace_id = trace["id"]
    require(isinstance(trace_id, str) and bool(trace_id), "Could not identify the real tracepoint")
    first["tracepointId"] = trace_id
    first["movement"] = await example("tracePass")
    first["throwStop"] = await observe_stop("firstThrow")
    first["throwRows"] = journey.rows()
    require_stop(first["throwStop"], "exception", source, throw_line, "ProbeCaughtThrow")
    require(movement_reached(first["movement"], first["throwStop"]),
            "Literal continue did not reach the first caught throw")
    effect_tail(first["throwRows"], "first", "before-group-point")
    first["exception"] = await exception_info("firstException")
    info = data(first["exception"], state="stopped")
    details = info["details"]
    require(info.get("breakMode") == "always" and details.get("fullTypeName") == "System.InvalidOperationException"
            and details.get("message") == "NCD043_CAUGHT_first", "First stop was not the seeded first-chance exception")
    first["traceEntries"] = entries = data(await example("readTrace"), state="stopped")["entries"]
    check_entries(entries, trace_id, source, trace_line, "counter",
                  trace_values(first["throwRows"], "first", group_trace=False))
    first["catchMovement"] = await call("catchFirstThrow", "continue_execution")
    first["checkpoint"] = await observe_stop("oldCheckpoint")
    require_stop(first["checkpoint"], "breakpoint", source, checkpoint, "RunPass")
    first["checkpointRows"] = journey.rows()
    effect_tail(first["checkpointRows"], "first", "before-checkpoint")
    require(movement_reached(first["catchMovement"], first["checkpoint"]),
            "First throw did not cross its catch and reach the old checkpoint")

    try:
        reset["clearBreakpoints"] = await example("clearBreakpoints")
        reset["clearFilters"] = await example("clearFilters")
        reset["originalTrace"] = await call("readTraceBeforeHistoryClear", "get_trace_log")
        reset["clearTrace"] = await example("clearTrace")
        reset["stop"] = await observe_stop("afterReset")
        require_stop(reset["stop"], "breakpoint", source, checkpoint, "RunPass")
        require(reset["stop"]["frame"] == first["checkpoint"]["frame"]
                and reset["stop"]["state"]["currentThreadId"] == first["checkpoint"]["state"]["currentThreadId"]
                and reset["stop"]["state"].get("lastStopAt") == first["checkpoint"]["state"].get("lastStopAt")
                and journey.rows() == first["checkpointRows"], "Reset changed original caller state before resuming")
        reset["traceReadback"] = await call("readClearedTrace", "get_trace_log")

        await add_point("freshExitPoint", source, exit_gate)
        journey.release("second")
        second["status"] = "unresolved"
        second["movement"] = await call("secondPass", "continue_execution")
        second["stop"] = await observe_stop("secondPass")
        if (second["stop"]["state"] or {}).get("stopReason") == "exception":
            second["exception"] = await exception_info("secondException")
        second["rows"] = witness(journal.read_bytes(), journey.nonce, identity)
        effect_tail(second["rows"], "second", "completed")
        require_stop(second["stop"], "breakpoint", source, exit_gate, "Main")
        require(movement_reached(second["movement"], second["stop"]),
                "Second pass did not reach the new stop")
        require(throw_gate.is_file() and second["rows"][:len(first["checkpointRows"])] == first["checkpointRows"],
                "Second pass did not retain the armed throw or the original fixture prefix")
        second["traceEntries"] = second_entries = data(await call("readSecondTrace", "get_trace_log"),
                                                        state="stopped")["entries"]
        filters = data(reset["clearFilters"], state="stopped")
        require(filters.get("configured") is True, "Empty exception filters were not acknowledged")
        check_clean_slate(
            removed=data(reset["clearBreakpoints"], state="stopped")["removed"], filters=filters["filters"],
            first_entries=entries, old_entries=data(reset["originalTrace"], state="stopped")["entries"],
            erased=data(reset["clearTrace"], state="stopped")["cleared"],
            cleared_entries=data(reset["traceReadback"], state="stopped")["entries"], new_entries=second_entries,
        )
        retired = data(await call("removeClearedTrace", "remove_tracepoint", tracepoint_id=trace_id), state="stopped")
        require(retired.get("removed") == trace_id and retired.get("hit_count") == len(entries),
                "Breakpoint clear lost the original tracepoint ID or attributed new hits to it")
        journey.release("exit")
        async with journey.family.monitor_shutdown():
            second["exitMovement"] = terminal = await call("naturalExit", "continue_execution")
            require(terminal_continue_reply(terminal, released=journey.side == "reference"),
                    "Original fixture did not report its terminal event")
            async with asyncio.timeout(8):
                while journey.live(identity):
                    await asyncio.sleep(0.035)
        second["exitRows"] = witness(journal.read_bytes(), journey.nonce, identity, closed=True)
        effect_tail(second["exitRows"], "exit", "exit")
        second["status"] = "observed"
    except (ValueError, TimeoutError, KeyError, TypeError, OSError) as error:
        second["error"] = f"{type(error).__name__}: {error}"
        # A failed movement is not retried. The caller owns monitored shutdown.
        second["originalLiveAtHandoff"] = journey.live(identity)
        if "rows" not in second:
            try:
                second["rows"] = witness(journal.read_bytes(), journey.nonce, identity)
            except (ValueError, KeyError, TypeError, OSError) as witness_error:
                second["witnessError"] = f"{type(witness_error).__name__}: {witness_error}"
    return report
