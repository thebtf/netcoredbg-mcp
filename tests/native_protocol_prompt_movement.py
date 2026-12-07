"""Observe the installed console prompts through ordinary steps and a live pause."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import psutil

from .native_inspection_oracle import frame_coordinates, marker_lines, matches_execution_location
from .native_inspection_runner import data, start_and_observe_entry, top_fixture_frame
from .native_install_runner import require, sha256
from .native_protocol_prompt_examples import same_source
from .native_protocol_prompt_exception import console_text, stop

ARITHMETIC = "Unexpected arithmetic result"
PROMPTS = {
    "arithmetic": {"name": "investigate", "arguments": {"symptom": ARITHMETIC, "app_type": "console"}},
    "deadlock": {"name": "investigate", "arguments": {"symptom": "deadlock", "app_type": "console"}},
    "debug": {"name": "debug"},
    "scenario": {"name": "debug-scenario", "arguments": {"problem": ARITHMETIC, "app_type": "console"}},
}
READY = {"a-ready", "b-ready"}
RUNNING = ("inner", "outer", "a-running-1")


def _section(lines, start, heading):
    require(lines.count(heading) == 1 and lines.index(heading) >= start,
            f"Missing, repeated or misplaced prompt heading: {heading}")
    begin = lines.index(heading) + 1
    level = len(heading.split(" ", 1)[0])
    boundary = re.compile(rf"^#{{1,{level}}} ")
    fenced = False
    for index in range(begin, len(lines)):
        line = lines[index]
        if line.startswith("```"):
            fenced = not fenced
        elif not fenced and boundary.match(line):
            return begin, index
    return begin, len(lines)


def _anchor(lines, index, column, literal, heading, request_id):
    match = re.fullmatch(r"(?P<name>[a-z_]+)\((?:(?P<argument>thread_id)=(?P<value><each>|N|current))?\)", literal)
    require(match is not None, f"Unrecognized movement literal: {literal}")
    return {"promptRequestId": request_id, "messageIndex": 0, "heading": heading,
            "line": index + 1, "column": column + 1, "renderedLine": lines[index], "literal": literal,
            "params": {"name": match["name"], "arguments": {match["argument"]: match["value"]} if match["argument"] else {}}}


def _fenced(lines, start, heading, rows, request_id):
    begin, end = _section(lines, start, heading)
    fences = [i for i in range(begin, end) if lines[i] == "```"]
    require(len(fences) == 2 and tuple(lines[fences[0] + 1:fences[1]]) == rows,
            f"Missing or altered prompt example block: {heading}")
    found = {}
    for index, row in enumerate(rows, start=fences[0] + 1):
        if not row.startswith("#"):
            literal = row.partition(" #")[0].rstrip()
            anchor = _anchor(lines, index, 0, literal, heading, request_id)
            found[anchor["params"]["name"]] = anchor
    return found


def prompt_bindings(exchanges):
    """Derive positions and argument templates from original prompts/get exchanges."""
    found = {}
    for key, params in PROMPTS.items():
        exchange = exchanges[key]
        require(all(frame.get("jsonrpc") == "2.0" for frame in exchange.values())
                and "method" not in exchange["response"], "Malformed movement prompt exchange")
        request_id = exchange["request"]["id"]
        if key == "arithmetic":
            lines, start = console_text(exchange, params, f"# Investigation Plan: {ARITHMETIC}\n\nApp type: console")
            found[key] = _fenced(lines, start, "## Step 5: Step through", (
                "step_over()   # follow the flow", "step_into()   # enter suspicious functions",
                "step_out()    # exit when you've seen enough",
            ), request_id)
        elif key == "deadlock":
            lines, start = console_text(exchange, params, "# Investigation Plan: deadlock\n\nApp type: console")
            begin, end = _section(lines, start, "## Deadlock Investigation")
            heading = "### Step 1: Pause and inspect all threads"
            require(heading in lines[begin:end], "Thread examples are outside the deadlock playbook")
            found[key] = _fenced(lines, begin, heading, (
                "pause_execution()", "get_threads()", "# For each thread:", "get_call_stack(thread_id=<each>)",
            ), request_id)
        elif key == "scenario":
            lines, start = console_text(exchange, params, f"# Debug Plan: {ARITHMETIC}")
            require("**App type: Console** — breakpoints before or after launch." in lines[start:],
                    "The scenario did not render its console route")
            found["scenario-start"] = _fenced(lines, start, "## Step 3: Run to breakpoint", (
                "continue_execution()",
            ), request_id)
            found[key] = _fenced(lines, start, "## Step 5: Iterate", (
                "step_over()          # follow the flow", "step_into()          # enter suspicious function",
                "continue_execution() # jump to next breakpoint",
            ), request_id)
        else:
            lines, start = console_text(exchange, params, "# .NET Debugger Guide")
            heading = "## Multi-Threaded Debugging"
            begin, end = _section(lines, start, heading)
            patterns = (
                r"1\. (?P<call>get_threads\(\)) — see all threads with names",
                r"2\. (?P<call>get_call_stack\(thread_id=N\)) — inspect a specific thread's stack",
                r"- Wrong thread stopped → (?P<call>continue_execution\(thread_id=current\))"
                r"(?: to resume only that thread| requests that the adapter resumes all threads; thread_id selects the active thread\.)",
            )
            common = [i for i in range(begin, end) if lines[i] == "Common patterns:"]
            require(len(common) == 1, "Missing Debug guide Common patterns block")
            found[key] = {}
            previous = begin - 1
            for pattern, in_patterns in zip(patterns, (False, False, True)):
                matches = [(i, match) for i in range(begin, end) if (match := re.fullmatch(pattern, lines[i]))]
                require(len(matches) == 1, f"Missing or repeated Debug guide example: {pattern}")
                index, match = matches[0]
                require(index > previous and (index > common[0]) == in_patterns, "Misplaced Debug guide example")
                previous = index
                anchor = _anchor(lines, index, match.start("call"), match["call"], heading, request_id)
                found[key][anchor["params"]["name"]] = anchor
    return found


def bound_params(anchor, thread=None):
    """Bind an actual stopped DAP thread ID to the rendered template."""
    params = anchor["params"]
    if not params["arguments"]:
        require(thread is None, "A default prompt call cannot bind a thread argument")
        return params
    require(type(thread) is int and thread > 0, "Prompt thread placeholder needs a live DAP ID")
    return {"name": params["name"], "arguments": {argument: thread for argument in params["arguments"]}}


def lifetime_alive(family, identity):
    pid, birth = identity
    try:
        process = family.process(pid)
        return process.create_time() == birth and process.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


async def exercise(wire, journal, source, program, lines) -> dict:
    """Drive one initialized InspectionWire through two owned stops on B. The caller owns stop and EOF."""
    require(not wire.outstanding and not wire.inbox and not wire.calls and journal.target is None
            and journal.program == program and not journal.path.exists(), "Movement requires a fresh owned fixture session")
    require(marker_lines(source) == lines, "Movement markers do not belong to the staged source")
    gates = ("a-call", "a-resume-1", "a-resume-2", "finish", "b-begin")

    def require_gates(*opened):
        actual = {phase for phase in gates if (journal.directory / f"{journal.nonce}.{phase}.release").exists()}
        require(actual == set(opened), f"Unexpected movement gates: {actual}")

    require_gates()
    staging = {"source": str(source), "program": str(program), "pdb": str(program.with_suffix(".pdb")),
               "sha256": {"source": sha256(source), "program": sha256(program), "pdb": sha256(program.with_suffix(".pdb"))}}
    exchanges = {}
    for label, params in PROMPTS.items():
        key = await wire.begin("prompts/get", params)
        request = {"jsonrpc": "2.0", "id": key, "method": "prompts/get", "params": params}
        exchanges[label] = {"request": request, "response": await wire.response(key)}
    anchors = prompt_bindings(exchanges)
    bindings, checkpoints, releases, gaps = [], {}, {}, []

    async def begin_example(label, tool, *prompts, thread=None):
        rendered = [anchors[prompt][tool] for prompt in prompts]
        params = bound_params(rendered[0], thread)
        require(all(bound_params(anchor, thread) == params for anchor in rendered), "Prompt bindings disagree")
        key = await wire.request_tool(label, params["name"], **params["arguments"])
        bindings.extend({"prompt": prompt, **anchor, "toolRequestId": key, "boundParams": params}
                        for prompt, anchor in zip(prompts, rendered))
        return key

    def release(phase, key, rows):
        journal.release(phase)
        releases[phase] = {"afterRequestId": key, "framesBeforeRelease": len(wire.frames), "journal": list(rows.values())}

    await start_and_observe_entry(wire, journal, source, program)
    pid, birth = journal.target
    peer_pid = wire.process.pid
    family = journal.family

    journal.sample()
    descendants = set(family.lineage(peer_pid))
    adapter_rows = [row for key, row in family.seen.items() if row["pid"] in descendants
                    and Path(row["image"] or "").stem.lower() == "netcoredbg" and lifetime_alive(family, key)]
    require(len(adapter_rows) == 1 and pid in descendants, "Entry does not own one live stock adapter and fixture")
    adapter, = adapter_rows
    adapter_birth = adapter["pid"], adapter["birth"]

    async def state(label, reason):
        body = await wire.tool(label, "get_debug_state")
        _, thread, stamp = stop(body, reason, pid)
        journal.sample()
        require(journal.alive() and lifetime_alive(family, adapter_birth), "Original fixture or adapter lifetime vanished before stop")
        return thread, stamp

    entry_thread, last_stop = await state("movement-entry", "entry")
    checkpoints["entry"] = {"movementRequestId": wire.calls["entry"], "stateRequestId": wire.calls["movement-entry"],
                            "threadId": entry_thread, "lastStopAt": last_stop, "reason": "entry"}
    require(not journal.rows(), "Fixture journal advanced at entry")
    for marker in ("A_CALL", "B_BEGIN", "B_AFTER_OMITTED"):
        data(await wire.tool(f"breakpoint-{marker}", "add_breakpoint", file=str(source), line=lines[marker]))

    def require_movement(reply, thread, reason):
        require(type(thread) is int and thread > 0 and type(reply.get("thread_id")) is int
                and reply.get("thread_id") == thread and reply.get("reason") == reason
                and reply.get("state") == "stopped" and reply.get("timed_out") is False
                and "error" not in reply and "protocolError" not in reply, f"Movement did not reach {reason}: {reply}")

    async def fresh_stop(label, reply, thread, reason):
        nonlocal last_stop
        require_movement(reply, thread, reason)
        actual, stamp = await state(f"{label}-state", reason)
        require(actual == thread and stamp > last_stop, f"The stop for {label} was stale or on the wrong thread")
        last_stop = stamp
        checkpoints[label] = {"movementRequestId": wire.calls[label], "stateRequestId": wire.calls[f"{label}-state"],
                              "threadId": thread, "lastStopAt": stamp, "reason": reason}

    async def fixture_stop(label, reply, thread, reason, method, marker, lower, upper, **arguments):
        await fresh_stop(label, reply, thread, reason)
        stack_label = f"{label}-stack"
        stack = await wire.tool(stack_label, "get_call_stack", **arguments)
        frame = top_fixture_frame(stack, lambda line: type(line) is int and lower <= line <= upper, source,
                                  lambda name: isinstance(name, str) and re.match(rf"^NativeInspectApp\.Program\.{method}(?:\(|$)", name))
        require(matches_execution_location(reply, frame), f"Movement and stack disagree at {marker}")
        checkpoints[label].update({"stackRequestId": wire.calls[stack_label], "marker": marker, "frame": frame})
        return frame

    a = await begin_example("continue-to-a", "continue_execution", "scenario-start")
    ready = await journal.wait(*sorted(READY))
    require(set(ready) == READY, "A worker advanced before the first gate")
    require_gates()
    release("a-call", a, ready)
    first = await wire.take(a)
    thread_a = first.get("thread_id")
    await fixture_stop("continue-to-a", first, thread_a, "breakpoint", "WorkerA", "A_CALL", lines["A_CALL"], lines["A_CALL"])

    into = await begin_example("step-into", "step_into", "arithmetic", "scenario")
    inner = await fixture_stop("step-into", await wire.take(into), thread_a, "step", "Inner", "INNER_VALUE",
                               lines["INNER_VALUE"] - 1, lines["INNER_EFFECT"])
    over = await begin_example("step-over", "step_over", "arithmetic", "scenario")
    await fixture_stop("step-over", await wire.take(over), thread_a, "step", "Inner", "INNER_EFFECT",
                       inner["line"] + 1, lines["INNER_EFFECT"] + 2)
    out = await begin_example("step-out", "step_out", "arithmetic")
    await fixture_stop("step-out", await wire.take(out), thread_a, "step", "WorkerA", "A_CALL",
                       lines["A_CALL"], lines["A_CALL"] + 2)

    running_id = await wire.request_tool("continue-to-pause", "continue_execution")
    running = await journal.wait(*RUNNING)
    require(set(running) == READY.union(RUNNING) and tuple(running)[-len(RUNNING):] == RUNNING,
            "Original fixture did not hold at the running-1 gate")
    require_gates("a-call")
    before_pause = len(wire.frames)
    pause_id = await begin_example("pause", "pause_execution", "deadlock")
    require(running_id in wire.outstanding and not wire.inbox, "Continue was drained before the pause was sent")
    paused = data(await wire.take(pause_id))
    thread = paused.get("threadId")
    require(paused.get("success") is True and type(thread) is int and thread > 0, "Pause did not acknowledge a selected live thread")
    movement = await wire.take(running_id)
    await fresh_stop("continue-to-pause", movement, thread, "pause")
    pause_stop = thread, last_stop

    listing = await begin_example("live-threads", "get_threads", "deadlock", "debug")
    threads = data(await wire.take(listing), state="stopped")
    require(isinstance(threads, list) and all(isinstance(row, dict) and type(row.get("id")) is int and row["id"] > 0
            and isinstance(row.get("name"), str) and row["name"].strip() for row in threads), "Invalid stopped thread inventory")
    ids = [row["id"] for row in threads]
    require(len(ids) == len(set(ids)) and {thread, thread_a} <= set(ids), "Live inventory lost the selected thread or A")
    stacks = []
    worker_ids = {"WorkerA": [], "WorkerB": []}
    for row in threads:
        thread_id = row["id"]
        stack_id = await begin_example(f"stack-{thread_id}", "get_call_stack", "deadlock", "debug", thread=thread_id)
        reply = await wire.take(stack_id)
        stacks.append({"thread": row, "requestId": stack_id, "reply": reply})
        if "error" in reply or "protocolError" in reply:
            gaps.append({"kind": "listed-stack-refused", "threadId": thread_id, "requestId": stack_id})
            continue
        frames = data(reply, state="stopped")["frames"]
        require(isinstance(frames, list), f"Invalid stopped stack for thread {thread_id}")
        for method, start, end in (("WorkerA", lines["A_CALL"] + 1, lines["A_CALL"] + 3),
                                   ("WorkerB", lines["B_BEGIN"] - 2, lines["B_BEGIN"])):
            pattern = rf"^NativeInspectApp\.Program\.{method}(?:\(|$)"
            for frame in frames:
                file, line, name = frame_coordinates(frame)
                if isinstance(file, dict):
                    file = file.get("path")
                if (isinstance(name, str) and re.match(pattern, name) and type(line) is int and start <= line <= end
                        and same_source(file, str(source))):
                    worker_ids[method].append(thread_id)
                    break

    require(worker_ids["WorkerA"] == [thread_a] and len(worker_ids["WorkerB"]) == 1,
            f"Stopped stacks did not identify the two parked fixture workers: {worker_ids}")
    thread_b, = worker_ids["WorkerB"]
    require(thread_a != thread_b, "Both worker stacks used one DAP thread")
    default = data(await wire.tool("pause-default-stack", "get_call_stack"), state="stopped")["frames"]
    selected_reply = next(stack["reply"] for stack in stacks if stack["thread"]["id"] == thread)
    require(default and matches_execution_location(movement, default[0]), "Pause movement and default stack disagree")
    if "error" not in selected_reply and "protocolError" not in selected_reply:
        selected = data(selected_reply, state="stopped")["frames"]
        require(selected and frame_coordinates(default[0]) == frame_coordinates(selected[0]),
                "Default pause stack and selected explicit stack disagree")
    checkpoints["continue-to-pause"].update({"stackRequestId": wire.calls["pause-default-stack"], "frame": default[0]})

    require(await state("resume-current-state", "pause") == pause_stop, "Current thread changed before the prompt resume")
    require_gates("a-call")
    require(journal.rows() == running, "A worker advanced during stopped stack collection")
    resume = await begin_example("continue-to-b", "continue_execution", "debug", thread=thread)
    release("b-begin", resume, running)
    await fixture_stop("continue-to-b", await wire.take(resume), thread_b, "breakpoint", "WorkerB", "B_BEGIN",
                       lines["B_BEGIN"], lines["B_BEGIN"], thread_id=thread_b)
    require_gates("a-call", "b-begin")
    require(journal.rows() == running, "A worker ran past its gate or B ran past its breakpoint")
    if thread == thread_b:
        gaps.append({"kind": "resume-selected-b", "threadId": thread_b, "requestId": resume})

    next_stop = await begin_example("continue-to-next-breakpoint", "continue_execution", "scenario")
    await fixture_stop("continue-to-next-breakpoint", await wire.take(next_stop), thread_b, "breakpoint", "WorkerB",
                       "B_AFTER_OMITTED", lines["B_AFTER_OMITTED"], lines["B_AFTER_OMITTED"], thread_id=thread_b)
    later = journal.rows()
    observed = ("b-begin", "throw-omitted-filter", "catch-omitted-filter")
    require(tuple(later) == (*running, *observed), "The next breakpoint did not preserve the independently witnessed route")
    require_gates("a-call", "b-begin")

    return {"scope": "ordinary movement and live stopped-thread inspection", "staging": staging, "markers": lines,
            "target": {"pid": pid, "createTime": birth}, "adapter": adapter, "peerPid": peer_pid, "nonce": journal.nonce,
            "promptBindings": bindings, "calls": dict(wire.calls), "checkpoints": checkpoints, "gateReleases": releases,
            "runningWitness": {"continueRequestId": running_id, "beforePauseRequestId": pause_id,
                               "framesBeforePause": before_pause, "journal": list(running.values())},
            "threadInventoryRequestId": listing, "threadStacks": stacks, "workerThreadIds": {"a": thread_a, "b": thread_b},
            "crossThreadResume": thread != thread_b, "gaps": gaps}


async def exercise_and_retire(wire, journal, source, program, lines):
    evidence = await exercise(wire, journal, source, program, lines)
    adapter = evidence["adapter"]
    adapter_birth = adapter["pid"], adapter["birth"]
    target_birth = journal.target
    require(lifetime_alive(journal.family, target_birth) and lifetime_alive(journal.family, adapter_birth),
            "The owned fixture or adapter disappeared before the explicit stop")
    async with journal.family.monitor_shutdown():
        stopped = await wire.tool("stop-owner", "stop_debug")
        require(data(stopped, state="idle")["success"] is True, "The explicit console stop did not succeed")
        async with asyncio.timeout(8):
            while (lifetime_alive(journal.family, target_birth) or lifetime_alive(journal.family, adapter_birth)):
                await asyncio.sleep(.035)
    evidence["stopRequestId"] = wire.calls["stop-owner"]
    evidence["exitedBeforeEof"] = {"target": True, "adapter": True}
    return evidence
