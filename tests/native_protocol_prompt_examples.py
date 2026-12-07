"""Drive a bounded subset of the installed Debug prompt on its owned console."""

from __future__ import annotations

import asyncio
import json
import ntpath
import posixpath
import re
import time
from pathlib import Path

import psutil

from . import native_protocol_active as active
from .installed_reference_consumer import PROTOCOL, require
from .native_protocol_content import NOTICE, encoded

JOURNEY = "prompt-examples-console"
SNAPSHOT_JOURNEY = "prompt-snapshot-console"
SNAPSHOT_KEY = "promptSnapshot"
FUNCTION_JOURNEY = "prompt-function-console"
FUNCTION_KEY = "promptFunction"
PROMPT = {"name": "debug"}
MISTAKES = {"name": "debug-mistakes"}
CLEANUP_HEADING = "## 7. Using taskkill instead of the process manager"
SECTIONS = (
    ("## CRITICAL: Check State Before Asking User to Act", (
        ("state", r"ALWAYS call `(?P<call>(?P<name>get_debug_state)\(\))` first\. If state is STOPPED:"),
        ("resume", r"2\. Call `(?P<call>(?P<name>continue_execution)\(\))` to resume the app FIRST"),
    )),
    ("## The Inspect-Resume Cycle", (
        ("context", r"\*\*Quick path: use `(?P<call>(?P<name>get_stop_context)\(\))` — one call replaces steps 1-3\.\*\*"),
    )),
    ("## Output Is Your Responsibility", (
        ("tail", r"- (?P<call>(?P<name>get_output_tail)\((?P<key>lines)=(?P<value>30)\)) — check for errors, warnings, log messages"),
    )),
)
SNAPSHOT_SECTIONS = (("Snapshots compare state between stops:", (
    ("snapshotBefore", r'1\. (?P<call>(?P<name>create_snapshot)\("(?P<name_arg>before)"\)) — capture all locals'),
    ("snapshotResume", r"2\. step_over\(\) or (?P<call>(?P<name>continue_execution)\(\))"),
    ("snapshotAfter", r'3\. (?P<call>(?P<name>create_snapshot)\("(?P<name_arg>after)"\)) — capture again'),
    ("snapshotDiff", r'4\. (?P<call>(?P<name>diff_snapshots)\("(?P<name1_arg>before)", "(?P<name2_arg>after)"\)) — see exactly what changed'),
)),)
FUNCTION_NAME = "NativePauseApp.Program.RunLoop"
FUNCTION_SECTIONS = (("## Execution Tools Block Automatically", (
    ("functionBreakpoint", r'- Try: (?P<call>(?P<name>add_function_breakpoint)\(function_name="MethodName"\)) — catches all entry paths'),
)),)
TARGET_SECTIONS = (("step_into with target selection:", (
    ("targets", r"1\. (?P<call>(?P<name>get_step_in_targets)\(\)) — see available functions on current line"),
    ("step", r"2\. (?P<call>(?P<name>step_into)\(target_id=N\)) — step into the specific function"),
)),)
HEARTBEAT = re.compile(re.escape(active.HEARTBEAT) + r"([1-9][0-9]*)")


def result(exchange):
    reply = exchange["response"]
    value = reply.get("result")
    require("error" not in reply and isinstance(value, dict),
            f"{exchange['request']['method']} failed: {reply}")
    return value


def examples(exchange, *, snapshot_only=False, function_only=False, target_only=False):
    request, reply = exchange["request"], exchange["response"]
    require(request.get("method") == "prompts/get" and request.get("params") == PROMPT
            and type(request.get("id")) is int and type(reply.get("id")) is int
            and reply["id"] == request["id"], "wire does not contain the expected Debug prompt request and reply")
    messages = result(exchange).get("messages")
    require(isinstance(messages, list) and len(messages) == 1 and isinstance(messages[0], dict),
            "Debug prompt must render as one message; split examples are not supported")
    message = messages[0]
    content = message.get("content")
    require(message.get("role") == "user" and isinstance(content, dict)
            and content.get("type") == "text" and isinstance(content.get("text"), str),
            "Debug prompt did not return the expected user text")
    text = content["text"]
    lines = text.splitlines()
    title = "# .NET Debugger Guide"
    title_index = NOTICE.count("\n") if text.startswith(NOTICE) else 0
    require(title_index < len(lines) and lines[title_index] == title and lines.count(title) == 1,
            "not the rendered Debug guide")
    found = {}
    sections = (TARGET_SECTIONS if target_only else FUNCTION_SECTIONS if function_only
                else SNAPSHOT_SECTIONS if snapshot_only else SECTIONS)
    for heading, patterns in sections:
        locations = [index for index, line in enumerate(lines) if line == heading]
        require(len(locations) == 1, f"missing or repeated Debug guide section: {heading}")
        start = locations[0] + 1
        end = next((index for index in range(start, len(lines)) if lines[index].startswith("## ")), len(lines))
        previous_index = start - 1
        for label, pattern in patterns:
            matches = [(index, match) for index in range(start, end)
                       if (match := re.fullmatch(pattern, lines[index]))]
            require(len(matches) == 1, f"missing, altered or repeated Debug guide example: {label}")
            index, match = matches[0]
            if snapshot_only or target_only:
                require(index == previous_index + 1, f"missing or altered Debug example order: {label}")
                previous_index = index
            groups = match.groupdict()
            arguments = {groups["key"]: int(groups["value"])} if "key" in groups else {}
            if snapshot_only:
                arguments = {key.removesuffix("_arg"): value for key, value in groups.items() if key.endswith("_arg")}
            if function_only:
                arguments = {"function_name": FUNCTION_NAME}
            found[label] = {
                "promptRequestId": exchange["request"]["id"], "messageIndex": 0,
                "heading": heading, "line": index + 1, "column": match.start("call") + 1,
                "renderedLine": lines[index], "literal": groups["call"],
                "params": {"name": groups["name"], "arguments": arguments},
            }
    return found


def cleanup_example(exchange):
    request, reply = exchange["request"], exchange["response"]
    require(request.get("method") == "prompts/get" and request.get("params") == MISTAKES
            and type(request.get("id")) is int and type(reply.get("id")) is int and reply["id"] == request["id"],
            "wire does not contain the expected Debug Mistakes prompt request and reply")
    messages = result(exchange).get("messages")
    require(isinstance(messages, list) and len(messages) == 1 and isinstance(messages[0], dict),
            "Debug Mistakes must render one user message")
    message = messages[0]
    content = message.get("content")
    require(message.get("role") == "user" and isinstance(content, dict) and content.get("type") == "text"
            and isinstance(content.get("text"), str), "invalid Debug Mistakes message")
    text = content["text"]
    lines = text.splitlines()
    start = NOTICE.count("\n") if text.startswith(NOTICE) else 0
    require(lines[start:start + 1] == ["# Debugging Anti-Patterns"]
            and lines.count(CLEANUP_HEADING) == 1 and lines.index(CLEANUP_HEADING) > start,
            "missing, repeated or moved Debug Mistakes cleanup section")
    start = lines.index(CLEANUP_HEADING) + 1
    end = next((i for i in range(start, len(lines)) if lines[i].startswith("## ")), len(lines))
    labels = [i for i in range(start, end) if lines[i] in ("WRONG:", "CORRECT:")]
    fences = [i for i in range(start, end) if lines[i] == "```"]
    require(len(labels) == 2 and [lines[i] for i in labels] == ["WRONG:", "CORRECT:"]
            and len(fences) == 4 and labels[0] < fences[0] < fences[1] < labels[1]
            and fences[2:] == [labels[1] + 1, labels[1] + 3], "invalid Debug Mistakes cleanup blocks")
    index = labels[1] + 2
    literal = "cleanup_processes(force=True)"
    require(lines[index] == literal + "  # kills only our processes", "altered Debug Mistakes CORRECT cleanup example")
    return {"promptRequestId": request["id"], "messageIndex": 0, "heading": CLEANUP_HEADING, "block": "CORRECT",
            "line": index + 1, "column": 1, "literal": literal, "renderedLine": lines[index],
            "params": {"name": "cleanup_processes", "arguments": {"force": True}}}


def cleanup_pids(value, pid):
    require(value.get("state") == "idle", "cleanup_processes did not return idle")
    report = value.get("data")
    # Both installed peers report the same completion facts. Only native supplies observations_complete.
    require("protocolError" not in value and isinstance(report, dict) and report.get("action") == "cleanup"
            and report.get("complete") is True and type(report.get("terminated")) is int and report["terminated"] >= 0
            and type(report.get("remaining_owners")) is int and report["remaining_owners"] == 0
            and report.get("errors") == [] and report.get("observations_complete", True) is True,
            "cleanup_processes did not report complete cleanup")
    processes = report.get("processes")
    require(isinstance(processes, list) and all(isinstance(row, dict) and type(row.get("pid")) is int
            and row["pid"] > 0 and row.get("role") in ("debuggee", "netcoredbg", "adapter_guardian") for row in processes),
            "cleanup_processes returned malformed process observations")
    pids = {row["pid"] for row in processes}
    require(len(pids) == len(processes) and [row["pid"] for row in processes if row["role"] == "debuggee"] == [pid]
            and next(row for row in processes if row["pid"] == pid).get("alive") is True,
            "cleanup_processes did not name the bound debuggee in its pre-cleanup observations")
    return pids


def require_cleanup_witness(record, request_id, pids):
    descendants, cleanup, identity = record.get("cleanupDescendants"), record.get("cleanup"), record["identity"]
    require(isinstance(descendants, list) and all(type(pid) is int and pid > 0 for pid in descendants)
            and pids.issubset(descendants), "cleanup_processes reported an unobserved PID")
    require(isinstance(cleanup, dict) and type(cleanup.get("pid")) is int and cleanup["pid"] == identity["pid"]
            and type(cleanup.get("requestId")) is int and cleanup["requestId"] == request_id
            and cleanup.get("createTime") == identity["createTime"] and cleanup.get("terminated") is True
            and "error" in cleanup and cleanup["error"] is None,
            "the bound console was not observed gone after cleanup_processes")


def heartbeats(output):
    return [int(match[1]) for line in output.splitlines() if (match := HEARTBEAT.fullmatch(line))]


def _recorded_path(path):
    drive, _ = ntpath.splitdrive(path)
    return ntpath if drive and ntpath.isabs(path) else posixpath


def same_source(actual, expected):
    path = _recorded_path(expected)
    return isinstance(actual, str) and path.normcase(path.normpath(actual)) == path.normcase(expected)


async def exercise_snapshot(prepared, rendered, rendered_tool, setup, resource, until, bind_owner,
                            confirm_cleanup, first_state, identity):
    async def location(state):
        thread = state.get("currentThreadId")
        _, reply = await setup("get_stop_context")
        data = reply.get("data") or {}
        frames = data.get("frames")
        frame = frames[0] if isinstance(frames, list) and frames and isinstance(frames[0], dict) else {}
        require(reply.get("state") == data.get("state") == "stopped"
                and state.get("stopReason") == data.get("reason") == "breakpoint"
                and type(thread) is int and thread > 0 and data.get("threadId") == thread
                and isinstance(frame.get("name"), str) and "NativePauseApp.Program.RunLoop" in frame["name"]
                and same_source(frame.get("source"), prepared["source"])
                and type(frame.get("line")) is int and frame["line"] == prepared["breakpointLine"],
                "snapshot was not taken at the owned console heartbeat frame")
        return frame

    async def snapshot(label, frame):
        reply = await rendered_tool(label)
        data = reply.get("data")
        require(reply.get("state") == "stopped" and isinstance(data, dict)
                and data.get("name") == rendered[label]["params"]["arguments"]["name"]
                and data.get("frame") == frame["name"] and type(data.get("variable_count")) is int
                and data["variable_count"] > 0 and type(data.get("timestamp")) in (int, float),
                f"{label} snapshot did not capture the named heartbeat frame")
        return data

    async def next_heartbeat(previous):
        request_id, output = await until(active.OUTPUT, lambda text: len(heartbeats(text)) > len(previous),
                                         with_id=True, failure="missing fresh original snapshot heartbeat output")
        values = heartbeats(output)
        require(active.READY in output.splitlines() and values[:-1] == previous
                and values[-1] == (previous[-1] if previous else 0) + 20,
                "snapshot output did not show exactly the next heartbeat")
        line = next(line for line in reversed(output.splitlines()) if HEARTBEAT.fullmatch(line))
        return values, {"requestId": request_id, "line": line, "iteration": values[-1]}

    first_frame = await location(first_state)
    baseline_output = await resource(active.OUTPUT)
    require(active.READY in baseline_output.splitlines(), "snapshot output lost the console ready marker")
    baseline = heartbeats(baseline_output)
    before = await snapshot("snapshotBefore", first_frame)
    resumed = await rendered_tool("snapshotResume")
    require(resumed.get("state") == "stopped", "rendered snapshot continue did not reach the next stop")
    second_state = json.loads(await resource(active.STATE))
    first_at, second_at = first_state.get("lastStopAt"), second_state.get("lastStopAt")
    require(second_state.get("state") == "stopped" and type(first_at) in (int, float)
            and type(second_at) in (int, float) and second_at > first_at,
            "snapshot continue did not produce a fresh second stop")
    require(bind_owner(second_state) == identity, "snapshot stops did not share the same owned-console lifetime")
    thread = first_state["currentThreadId"]
    second_frame = await location(second_state)
    require(second_state.get("currentThreadId") == thread and second_frame["name"] == first_frame["name"],
            "snapshot stops did not share the same heartbeat frame and thread")
    values, first_heartbeat = await next_heartbeat(baseline)
    after = await snapshot("snapshotAfter", second_frame)
    require(after["timestamp"] > before["timestamp"], "after snapshot was not freshly captured")
    reply = await rendered_tool("snapshotDiff")
    diff = reply.get("data")
    require(reply.get("state") == "stopped" and isinstance(diff, dict)
            and (diff.get("snapshot1"), diff.get("snapshot2")) == (before["name"], after["name"])
            and isinstance(diff.get("changed"), list) and isinstance(diff.get("added"), list)
            and isinstance(diff.get("removed"), list), "snapshot diff did not compare the two named stopped snapshots")
    iteration = [row for row in diff["changed"] if isinstance(row, dict) and row.get("name") == "iteration"]
    require(len(iteration) == 1 and not any(isinstance(row, dict) and row.get("name") == "iteration"
                                           for row in diff["added"] + diff["removed"]),
            "snapshot diff did not report a single changed iteration")

    # The breakpoint is on WriteLine. Only the next resume lets the second stopped iteration print.
    output_resume, resumed = await setup("continue_execution")
    require(resumed.get("state") == "stopped", "snapshot output continue did not reach the next heartbeat stop")
    _, second_heartbeat = await next_heartbeat(values)
    require((iteration[0].get("old_value"), iteration[0].get("new_value"))
            == (str(first_heartbeat["iteration"]), str(second_heartbeat["iteration"])),
            "snapshot diff values disagree with the original heartbeat output")
    stop_id, stopped = await setup("stop_debug")
    require(stopped.get("state") == "idle", "snapshot stop_debug did not return idle")
    await confirm_cleanup(stop_id, None)
    return {"examples": rendered, "frames": [first_frame, second_frame], "threadId": thread,
            "stopTimes": [first_at, second_at], "snapshots": [before, after], "diff": diff,
            "heartbeats": [first_heartbeat, second_heartbeat], "outputResumeRequestId": output_resume,
            "stopRequestId": stop_id}


def prepare_function_fixture(checkout, work):
    prepared = active.prepare(checkout, work)
    lines = Path(prepared["source"]).read_text(encoding="utf-8-sig").splitlines()
    declarations = [i for i, line in enumerate(lines, 1) if line.strip() == "private static void RunLoop()"]
    (definition,) = declarations
    require(lines[definition].strip() == "{" and lines[definition + 1].strip() == "WriteLifecycleFacts();",
            "fixture function entry did not match its source marker")
    return {**prepared, "functionEntryLines": [definition, definition + 1, definition + 2]}


async def exercise_function(prepared, rendered, rendered_tool, setup, resource, until, bind_owner, confirm_cleanup):
    pending = await rendered_tool("functionBreakpoint")
    require(pending.get("data", {}).get("function") == FUNCTION_NAME,
            "rendered function breakpoint did not select the requested function")
    project = prepared["buildProject"]
    await setup("start_debug", program=prepared["program"], cwd=_recorded_path(project).dirname(project),
                pre_build=True, build_project=project, build_configuration="Debug")
    stopped = json.loads(await until(active.STATE, lambda text: json.loads(text).get("state") == "stopped"))
    identity = bind_owner(stopped)
    context_id, context = await setup("get_stop_context")
    data = context.get("data") or {}
    frames = data.get("frames") or []
    require(bool(frames) and context.get("state") == "stopped" and data.get("threadId") == stopped.get("currentThreadId"),
            "missing current thread at the function breakpoint")
    frame = frames[0]
    name = frame.get("name", "")
    require(isinstance(name, str) and (name == FUNCTION_NAME or name.startswith(FUNCTION_NAME + "("))
            and same_source(frame.get("source"), prepared["source"])
            and frame.get("line") in prepared["functionEntryLines"], "the first stop was not the original RunLoop entry")
    output_id, output = await until(active.OUTPUT, lambda text: active.READY in text.splitlines(), with_id=True)
    require(not heartbeats(output), "the fixture had already run past entry before the function breakpoint")
    stop_id, reply = await setup("stop_debug")
    require(reply.get("state") == "idle", "stop_debug did not return idle after the function breakpoint")
    await confirm_cleanup(stop_id, None)
    return {"examples": rendered, "frame": frame, "contextRequestId": context_id, "outputRequestId": output_id,
            "threadId": data["threadId"], "stopRequestId": stop_id, "targetPid": identity["pid"]}


async def exercise(call, bind_owner, prepared, confirm_cleanup, *, live=False, snapshot_only=False, function_only=False):
    rendered = examples(await call("prompts/get", PROMPT), snapshot_only=snapshot_only, function_only=function_only)
    if not snapshot_only and not function_only:
        cleanup = cleanup_example(await call("prompts/get", MISTAKES))

    async def tool(params):
        exchange = await call("tools/call", params)
        request, reply = exchange["request"], exchange["response"]
        request_id = request.get("id")
        require(request.get("method") == "tools/call" and encoded(request.get("params")) == encoded(params)
                and type(request_id) is int and type(reply.get("id")) is int and reply["id"] == request_id,
                f"uncorrelated {params['name']} request and reply")
        value = active.payload(reply)
        require(isinstance(value, dict), f"malformed {params['name']} payload")
        active.refusal(value, params["name"], reply)
        if (snapshot_only and params["name"] in ("create_snapshot", "diff_snapshots")
                and "structuredContent" in reply["result"]):
            text = active.payload({"result": {"content": reply["result"].get("content")}})
            require(encoded(text) == encoded(value), "snapshot text and structured payloads disagree")
        return request_id, value

    async def rendered_tool(label):
        request_id, value = await tool(rendered[label]["params"])
        rendered[label]["toolRequestId"] = request_id
        return value

    async def setup(name, **arguments):
        params = {"name": name, "arguments": arguments}
        if name == "start_debug":
            params["_meta"] = {"progressToken": "owned-console-start"}
        return await tool(params)

    async def resource(uri, *, with_id=False):
        exchange = await call("resources/read", {"uri": uri})
        contents = result(exchange).get("contents")
        require(isinstance(contents, list) and len(contents) == 1 and isinstance(contents[0], dict)
                and contents[0].get("uri") == uri and isinstance(contents[0].get("text"), str),
                f"missing text from {uri}")
        text = contents[0]["text"]
        return (exchange["request"]["id"], text) if with_id else text

    async def until(uri, predicate, *, with_id=False, failure=None):
        for _ in range(active.SETTLE_ATTEMPTS):
            request_id, text = await resource(uri, with_id=True)
            if predicate(text):
                return (request_id, text) if with_id else text
            if live:
                await asyncio.sleep(active.SETTLE_INTERVAL)
        raise ValueError(failure or f"owned fixture did not settle at {uri}")

    if function_only:
        return await exercise_function(prepared, rendered, rendered_tool, setup, resource, until, bind_owner, confirm_cleanup)
    project = prepared["buildProject"]
    await setup("start_debug", program=prepared["program"], cwd=_recorded_path(project).dirname(project),
                pre_build=True, build_project=prepared["buildProject"], build_configuration="Debug")
    await until(active.OUTPUT, lambda text: active.READY in text.splitlines())
    await setup("add_breakpoint", file=prepared["source"], line=prepared["breakpointLine"])
    stopped = json.loads(await until(active.STATE, lambda text: json.loads(text).get("state") == "stopped"))
    identity = bind_owner(stopped)
    if snapshot_only:
        return await exercise_snapshot(prepared, rendered, rendered_tool, setup, resource, until, bind_owner,
                                       confirm_cleanup, stopped, identity)

    state = await rendered_tool("state")
    data = state.get("data") or {}
    thread = data.get("currentThreadId")
    require(state.get("state") == data.get("state") == "stopped"
            and data.get("stopReason") == stopped.get("stopReason") == "breakpoint"
            and active.candidate_pid(data) == identity["pid"]
            and type(thread) is int and thread > 0 and thread == stopped.get("currentThreadId"),
            "rendered state example did not report the bound breakpoint stop")

    context = await rendered_tool("context")
    data = context.get("data") or {}
    frames = data.get("frames")
    frame = frames[0] if isinstance(frames, list) and frames and isinstance(frames[0], dict) else {}
    require(context.get("state") == data.get("state") == "stopped" and data.get("reason") == "breakpoint"
            and type(data.get("threadId")) is int and data["threadId"] == thread
            and type(frame.get("id")) is int and frame["id"] >= 0
            and isinstance(frame.get("name"), str) and "NativePauseApp.Program.RunLoop" in frame["name"]
            and same_source(frame.get("source"), prepared["source"])
            and type(frame.get("line")) is int and frame["line"] == prepared["breakpointLine"],
            "rendered stop-context example did not return the owned fixture's stopped frame")

    before = await resource(active.OUTPUT)
    require(active.READY in before.splitlines(), "the stopped buffer lost the owned console ready marker")
    baseline = max(heartbeats(before), default=0)
    resumed = await rendered_tool("resume")
    # The fixture's next heartbeat breakpoint ends the guide's long-poll continue.
    require(resumed.get("state") == "stopped", "rendered continue did not reach the next stop")
    tail = await rendered_tool("tail")
    data = tail.get("data") or {}
    output = data.get("output")
    limit = rendered["tail"]["params"]["arguments"]["lines"]
    total, returned = data.get("total_lines"), data.get("returned_lines")
    require(isinstance(output, str) and type(total) is int and type(returned) is int
            and returned == min(total, limit) == len(output.splitlines()),
            "rendered tail returned inconsistent output or line counts")
    fresh = [value for value in heartbeats(output) if value > baseline and value % 20 == 0]
    require(bool(fresh) and tail.get("state") == "stopped",
            "rendered tail did not show a new owned console heartbeat after continue")
    after = json.loads(await resource(active.STATE))
    first_stop, next_stop = stopped.get("lastStopAt"), after.get("lastStopAt")
    require(after.get("state") == "stopped" and after.get("stopReason") == "breakpoint"
            and active.candidate_pid(after) == identity["pid"] and after.get("currentThreadId") == thread
            and type(first_stop) in (int, float) and type(next_stop) in (int, float)
            and next_stop > first_stop, "the post-resume stop was not a fresh stop on the owned console")

    cleanup_id, cleaned = await tool(cleanup["params"])
    await confirm_cleanup(cleanup_id, cleanup_pids(cleaned, identity["pid"]))
    cleanup["toolRequestId"] = cleanup_id
    idle_id, final = await setup("get_debug_state")
    idle = final.get("data")
    require("protocolError" not in final and isinstance(idle, dict)
            and final.get("state") == idle.get("state") == idle.get("execState") == "idle"
            and "processId" in idle and idle["processId"] is None
            and "debuggeePid" in idle and idle["debuggeePid"] is None and idle.get("debuggeeAlive") is False,
            "cleanup_processes did not leave an idle session without a debuggee")
    return {"examples": rendered, "frame": frame, "threadId": thread,
            "baselineHeartbeat": baseline, "newHeartbeats": fresh, "stopTimes": [first_stop, next_stop],
            "debugMistakes": {"7": {"cleanup_processes": cleanup}}, "idleRequestId": idle_id}


async def observe(wire, prepared, peer, sample_children, *, snapshot_only=False, function_only=False):
    record = {"prepared": prepared, "launchTime": None, "identity": None, "cleanup": None, "error": None}
    needs_stop = False

    async def call(method, params):
        nonlocal needs_stop
        name = params.get("name") if method == "tools/call" else None
        if name == "start_debug":
            record["launchTime"] = time.time()
            needs_stop = True
        elif (snapshot_only or function_only) and name == "stop_debug":
            sample_children()
            needs_stop = False
        elif name == "cleanup_processes":
            descendants = sample_children()
            identity = record["identity"]
            target = next((child for child in descendants if child.pid == identity["pid"]), None)
            require(target is not None and target.create_time() == identity["createTime"] and target.is_running()
                    and target.status() != psutil.STATUS_ZOMBIE,
                    "the bound console was not alive before cleanup_processes")
            record["cleanupDescendants"] = sorted(child.pid for child in descendants)
        exchange = await wire.call(method, params)
        if name == "start_debug":
            program = Path(prepared["program"])
            if program.is_file():
                record["builtProgramSha256"] = active.sha256(program)
        return exchange

    def bind(stopped):
        sample_children()
        identity = active.bind_identity(stopped, peer, prepared, record["launchTime"])
        key = "secondIdentity" if snapshot_only and record["identity"] is not None else "identity"
        record[key] = identity
        require(identity["error"] is None, f"cannot bind the owned console: {identity['error']}")
        return identity

    async def confirm_cleanup(request_id, pids):
        record["cleanup"] = {**await active.termination(record["identity"]),
                             "createTime": record["identity"]["createTime"], "requestId": request_id}
        if snapshot_only or function_only:
            require_snapshot_exit(record, request_id)
        else:
            require_cleanup_witness(record, request_id, pids)

    try:
        record["observed"] = await exercise(call, bind, prepared, confirm_cleanup, live=True,
                                            snapshot_only=snapshot_only, function_only=function_only)
        needs_stop = False
    except Exception as error:
        record["error"] = f"{type(error).__name__}: {error}"
    finally:
        if needs_stop:
            try:
                sample_children()
            except psutil.Error as error:
                record["cleanupSampleError"] = f"{type(error).__name__}: {error}"
            try:
                reply = (await wire.call("tools/call", {"name": "stop_debug", "arguments": {}}))["response"]
                active.refusal(active.payload(reply), "cleanup stop_debug", reply)
            except Exception as error:
                record["cleanupStopError"] = f"{type(error).__name__}: {error}"
        if record["identity"] is not None and record["cleanup"] is None:
            record["cleanup"] = await active.termination(record["identity"])
    return record


def ordered_exchanges(frames):
    pending = None
    initialized = False
    next_id = 1
    for row in frames:
        message = json.loads(row["text"])
        if row["direction"] == "sent":
            require(pending is None, "found a request before the previous reply")
            if "id" not in message:
                require(message.get("method") == "notifications/initialized" and not initialized,
                        "unexpected client notification in prompt console wire")
                initialized = True
            else:
                require(initialized == (message.get("method") != "initialize"),
                        "prompt console initialization is out of order")
                require(type(message["id"]) is int and message["id"] == next_id,
                        "missing or reused request ID in prompt console wire")
                next_id += 1
                pending = message
        elif "method" not in message:
            require(pending is not None and type(message.get("id")) is int and pending["id"] == message["id"],
                    "unexpected or moved response in prompt console wire")
            yield {"request": pending, "response": message}
            pending = None
        else:
            require("id" not in message, "unexpected server request in prompt console wire")
    require(pending is None, "prompt console wire ended with an outstanding request")


def require_snapshot_exit(record, request_id):
    cleanup, identity = record.get("cleanup"), record["identity"]
    require(isinstance(cleanup, dict) and cleanup.get("pid") == identity["pid"]
            and cleanup.get("createTime") == identity["createTime"] and cleanup.get("requestId") == request_id
            and cleanup.get("terminated") is True and "error" in cleanup and cleanup["error"] is None,
            "snapshot console lifetime was not observed gone after stop_debug")


async def verify(side, prepared, *, snapshot_only=False, function_only=False):
    """Rebuild the complete serial journey from raw frames, not stored tool evidence."""
    record = side[FUNCTION_KEY if function_only else SNAPSHOT_KEY if snapshot_only else "promptExamples"]
    require(record["error"] is None, f"prompt console stopped: {record['error']}")
    require(record["prepared"] == prepared, "prompt console fixture identity changed")
    eof = side["eof"]
    require(eof["natural"] is True and eof["forced"] is False and eof["exit_code"] == 0
            and eof["remaining_observed_processes"] == 0 and eof["stdout_residue"] == "",
            "prompt console did not close at clean EOF")
    exchanges = iter(ordered_exchanges(side["frames"]))
    init = next(exchanges, None)
    require(init is not None and init["request"].get("method") == "initialize"
            and init["request"]["params"].get("protocolVersion") == result(init).get("protocolVersion") == PROTOCOL,
            "prompt console did not negotiate the installed protocol")

    async def call(method, params):
        exchange = next(exchanges, None)
        if exchange is None:
            raise ValueError(f"missing {method} request in the prompt console wire")
        request = exchange["request"]
        require(request.get("method") == method and encoded(request.get("params")) == encoded(params),
                f"wire does not contain the expected {method} {params}")
        return exchange

    lifetimes = iter(("identity", "secondIdentity") if snapshot_only else ("identity",))

    def bind(stopped):
        identity, launched = record.get(next(lifetimes)), record["launchTime"]
        require(isinstance(identity, dict) and identity.get("error") is None
                and type(identity.get("pid")) is int and identity["pid"] == active.candidate_pid(stopped)
                and type(launched) in (int, float) and type(identity.get("createTime")) in (int, float)
                and active.born_after(identity["createTime"], launched), "missing bound owned console identity")
        return identity

    async def confirm_cleanup(request_id, pids):
        if snapshot_only or function_only:
            require_snapshot_exit(record, request_id)
        else:
            require_cleanup_witness(record, request_id, pids)

    observed = await exercise(call, bind, prepared, confirm_cleanup, snapshot_only=snapshot_only, function_only=function_only)
    require(next(exchanges, None) is None, "extra request in the prompt console wire")
    require(encoded(observed) == encoded(record["observed"]), "stored prompt evidence does not match the raw wire")
    digest = record.get("builtProgramSha256")
    require(isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest),
            "no assembly hash recorded for the peer-built fixture")
    cleanup = record["cleanup"]
    return {**observed, "identity": record["identity"], "cleanup": cleanup,
            "builtProgramSha256": digest, "cleanEof": True}


def require_pair(observations):
    require(observations.keys() == {"reference", "candidate"}
            and all(row.get("cleanEof") is True for row in observations.values()),
            "both installed peers must complete the rendered prompt console journey")
    require(len({(row["identity"]["pid"], row["identity"]["createTime"]) for row in observations.values()}) == 2,
            "the two installed peers reused an owned-console lifetime")
