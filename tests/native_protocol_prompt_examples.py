"""Drive a bounded subset of the installed Debug prompt on its owned console."""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from pathlib import Path

from . import native_protocol_active as active
from .installed_reference_consumer import PROTOCOL, require
from .native_protocol_content import NOTICE, encoded

JOURNEY = "prompt-examples-console"
PROMPT = {"name": "debug"}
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
HEARTBEAT = re.compile(re.escape(active.HEARTBEAT) + r"([1-9][0-9]*)")


def result(exchange):
    reply = exchange["response"]
    value = reply.get("result")
    require("error" not in reply and isinstance(value, dict),
            f"{exchange['request']['method']} failed: {reply}")
    return value


def examples(exchange):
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
    for heading, patterns in SECTIONS:
        locations = [index for index, line in enumerate(lines) if line == heading]
        require(len(locations) == 1, f"missing or repeated Debug guide section: {heading}")
        start = locations[0] + 1
        end = next((index for index in range(start, len(lines)) if lines[index].startswith("## ")), len(lines))
        for label, pattern in patterns:
            matches = [(index, match) for index in range(start, end)
                       if (match := re.fullmatch(pattern, lines[index]))]
            require(len(matches) == 1, f"missing, altered or repeated Debug guide example: {label}")
            index, match = matches[0]
            groups = match.groupdict()
            arguments = {groups["key"]: int(groups["value"])} if "key" in groups else {}
            found[label] = {
                "promptRequestId": exchange["request"]["id"], "messageIndex": 0,
                "heading": heading, "line": index + 1, "column": match.start("call") + 1,
                "renderedLine": lines[index], "literal": groups["call"],
                "params": {"name": groups["name"], "arguments": arguments},
            }
    return found


def heartbeats(output):
    return [int(match[1]) for line in output.splitlines() if (match := HEARTBEAT.fullmatch(line))]


def same_source(actual, expected):
    return isinstance(actual, str) and os.path.normcase(os.path.normpath(actual)) == os.path.normcase(expected)


async def exercise(call, bind_owner, prepared, *, live=False):
    rendered = examples(await call("prompts/get", PROMPT))

    async def tool(params):
        exchange = await call("tools/call", params)
        reply = exchange["response"]
        value = active.payload(reply)
        active.refusal(value, params["name"], reply)
        return exchange["request"]["id"], value

    async def rendered_tool(label):
        request_id, value = await tool(rendered[label]["params"])
        rendered[label]["toolRequestId"] = request_id
        return value

    async def setup(name, **arguments):
        params = {"name": name, "arguments": arguments}
        if name == "start_debug":
            params["_meta"] = {"progressToken": "owned-console-start"}
        return await tool(params)

    async def resource(uri):
        contents = result(await call("resources/read", {"uri": uri})).get("contents")
        require(isinstance(contents, list) and len(contents) == 1 and isinstance(contents[0], dict)
                and contents[0].get("uri") == uri and isinstance(contents[0].get("text"), str),
                f"missing text from {uri}")
        return contents[0]["text"]

    async def until(uri, predicate):
        for _ in range(active.SETTLE_ATTEMPTS):
            text = await resource(uri)
            if predicate(text):
                return text
            if live:
                await asyncio.sleep(active.SETTLE_INTERVAL)
        raise ValueError(f"owned fixture did not settle at {uri}")

    await setup("start_debug", program=prepared["program"], cwd=str(Path(prepared["buildProject"]).parent),
                pre_build=True, build_project=prepared["buildProject"], build_configuration="Debug")
    await until(active.OUTPUT, lambda text: active.READY in text.splitlines())
    await setup("add_breakpoint", file=prepared["source"], line=prepared["breakpointLine"])
    stopped = json.loads(await until(active.STATE, lambda text: json.loads(text).get("state") == "stopped"))
    identity = bind_owner(stopped)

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

    stop_id, final = await setup("stop_debug")
    require(final.get("state") == "idle", "stop_debug did not return the console to idle")
    return {"examples": rendered, "frame": frame, "threadId": thread,
            "baselineHeartbeat": baseline, "newHeartbeats": fresh,
            "stopTimes": [first_stop, next_stop], "stopRequestId": stop_id}


async def observe(wire, prepared, peer, sample_children):
    record = {"prepared": prepared, "launchTime": None, "identity": None, "cleanup": None, "error": None}
    needs_stop = False

    async def call(method, params):
        nonlocal needs_stop
        name = params.get("name") if method == "tools/call" else None
        if name == "start_debug":
            record["launchTime"] = time.time()
            needs_stop = True
        elif name == "stop_debug":
            sample_children()
            needs_stop = False
        exchange = await wire.call(method, params)
        if name == "start_debug":
            program = Path(prepared["program"])
            if program.is_file():
                record["builtProgramSha256"] = active.sha256(program)
        return exchange

    def bind(stopped):
        sample_children()
        identity = active.bind_identity(stopped, peer, prepared, record["launchTime"])
        record["identity"] = identity
        require(identity["error"] is None, f"cannot bind the owned console: {identity['error']}")
        return identity

    try:
        record["observed"] = await exercise(call, bind, prepared, live=True)
    except Exception as error:
        record["error"] = f"{type(error).__name__}: {error}"
    finally:
        if needs_stop:
            try:
                reply = (await wire.call("tools/call", {"name": "stop_debug", "arguments": {}}))["response"]
                active.refusal(active.payload(reply), "cleanup stop_debug", reply)
            except Exception as error:
                record["cleanupStopError"] = f"{type(error).__name__}: {error}"
        if record["identity"] is not None:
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


async def verify(side, prepared):
    """Rebuild the complete serial journey from raw frames, not stored tool evidence."""
    record = side["promptExamples"]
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

    def bind(stopped):
        identity, launched = record["identity"], record["launchTime"]
        require(isinstance(identity, dict) and identity.get("error") is None
                and type(identity.get("pid")) is int and identity["pid"] == active.candidate_pid(stopped)
                and type(launched) in (int, float) and type(identity.get("createTime")) in (int, float)
                and active.born_after(identity["createTime"], launched), "missing bound owned console identity")
        return identity

    observed = await exercise(call, bind, prepared)
    require(next(exchanges, None) is None, "extra request in the prompt console wire")
    require(encoded(observed) == encoded(record["observed"]), "stored prompt evidence does not match the raw wire")
    digest = record.get("builtProgramSha256")
    require(isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest),
            "no assembly hash recorded for the peer-built fixture")
    cleanup = record["cleanup"]
    require(isinstance(cleanup, dict) and cleanup.get("pid") == record["identity"]["pid"]
            and cleanup.get("terminated") is True and cleanup.get("error") is None,
            "the bound console was not observed gone at cleanup")
    return {**observed, "identity": record["identity"], "cleanup": cleanup,
            "builtProgramSha256": digest, "cleanEof": True}


def require_pair(observations):
    require(observations.keys() == {"reference", "candidate"}
            and all(row.get("cleanEof") is True for row in observations.values()),
            "both installed peers must complete the rendered prompt console journey")
    require(len({(row["identity"]["pid"], row["identity"]["createTime"]) for row in observations.values()}) == 2,
            "the two installed peers reused an owned-console lifetime")
