"""Observe the original receiving wires while only one isolated mux client debugs."""

import asyncio
import json
import time
from itertools import count
from pathlib import Path, PurePosixPath, PureWindowsPath
from uuid import uuid4

import psutil

from . import native_protocol_active as active
from .installed_reference_consumer import PROTOCOL, require
from .native_lifecycle_launch import BIRTH_TOLERANCE_MS, FACTS_PREFIX, GENERATION_VARIABLE, same_program
from .native_protocol_subscriptions import UPDATED

JOURNEY = "mux-active"
STOP_JOURNEY = "mux-other-client-stop"
STOP_REQUEST = {"name": "stop_debug", "arguments": {}}
CLIENTS = ("a", "b")
IDLE_THREADS_ERROR = {"code": 0, "message": "Error reading resource debug://threads: DAP client not running"}


def resource(exchange, uri):
    contents = exchange["response"].get("result", {}).get("contents")
    require(isinstance(contents, list) and len(contents) == 1 and isinstance(contents[0], dict),
            f"{uri} did not return one resource item")
    item = contents[0]
    require(item.get("uri") == uri and isinstance(item.get("text"), str), f"wrong resource item for {uri}")
    return item["text"]


def receiver_updates(frames, client):
    updates = []
    for index, frame in enumerate(frames):
        if frame["direction"] != "received":
            continue
        message = json.loads(frame["text"])
        if message.get("method") != UPDATED:
            continue
        require(client != "b", f"b received a resource update at frame {index}: {message}")
        params = message.get("params")
        require("id" not in message and isinstance(params, dict) and params.get("uri") in active.STAGE_URIS,
                f"a received an unexpected resource update at frame {index}: {message}")
        updates.append({"frame": index, "uri": params["uri"]})
    return updates


def tagged_output(text, tag, identity, program):
    lines = text.splitlines()
    facts = [json.loads(line.removeprefix(FACTS_PREFIX)) for line in lines if line.startswith(FACTS_PREFIX)]
    require(active.READY in lines and len(facts) == 1 and isinstance(facts[0], dict),
            "output does not contain the owned console's ready line and one identity")
    row = facts[0]
    started = row.get("startedUnixMs")
    argv = row.get("argv")
    path = PurePosixPath if str(program).startswith("/") else PureWindowsPath
    expected = path(program)
    actual = path(argv[0]) if isinstance(argv, list) and argv and isinstance(argv[0], str) else path()
    same_assembly = actual == expected or ({actual.suffix.lower(), expected.suffix.lower()} == {".dll", ".exe"}
                                           and actual.with_suffix("") == expected.with_suffix(""))
    require(row.get("generation") == tag and type(row.get("pid")) is int and row["pid"] == identity["pid"]
            and type(started) is int and started > 0
            and abs(started - identity["createTime"] * 1000) <= BIRTH_TOLERANCE_MS
            and actual.is_absolute() and same_assembly,
            "output identity does not match the owned console's tag, PID, birth and staged assembly")
    return row


def descendants(daemon):
    retained = set()
    for child in daemon.children(recursive=True):
        try:
            retained.add((child.pid, child.create_time()))
        except psutil.NoSuchProcess:
            continue
    return retained


def verify_receivers(frames, calls):
    start, _ = active.window(frames["a"], calls["a"]["start"])
    stop, _ = active.window(frames["a"], calls["a"]["stop"])
    updates = {client: receiver_updates(frames[client], client) for client in CLIENTS}
    require({row["uri"] for row in updates["a"] if start < row["frame"] < stop} == set(active.STAGE_URIS),
            "a did not receive every subscribed live resource update after launch")
    return updates


def idle_state(state):
    return (state.get("state") == "idle" and state.get("debuggeePid") is None
            and state.get("processId") is None and not state.get("threads")
            and state.get("currentThreadId") is None)


def selected_stop(state, pid, *, after=None):
    require(state.get("state") == "stopped" and state.get("stopReason") == "breakpoint"
            and active.candidate_pid(state) == pid and type(pid) is int and pid > 0
            and type(state.get("currentThreadId")) is int
            and type(state.get("lastStopAt")) in (int, float) and state["lastStopAt"] > 0,
            "a did not report its selected stop on the fixture")
    if after is not None:
        require(state["lastStopAt"] > after, "a did not report a newer breakpoint stop after resume")
    return {key: state.get(key) for key in ("currentThreadId", "currentFrameId", "stopReason", "lastStopAt")}


def stop_ack(reply, *, owner):
    payload = active.payload(reply)
    active.refusal(payload, "stop_debug", reply)
    data = payload.get("data")
    require(isinstance(data, dict), "stop_debug did not carry a completion payload")
    fallback = (owner and data == {"state": "idle"}
                and payload.get("message") == "Adapter does not support terminate; used disconnect instead.")
    require(payload.get("state") == "idle" and (data.get("success") is True or fallback),
            "stop_debug did not acknowledge idle completion")


def verify_other_stop(frames, calls, identity, observation, *, retained_clock=False):
    order_field = "monotonicNs" if retained_clock else "observationOrder"
    timeline = []

    def exchange(client, label, method, params):
        row = calls[client][label]
        indices = active.window(frames[client], row)
        request, reply = row["request"], row["response"]
        require(request.get("method") == method and request.get("params") == params,
                f"{client}/{label} has the wrong raw request")
        require(type(request.get("id")) is int and type(reply.get("id")) is int
                and reply["id"] == request["id"] and "method" not in reply
                and request.get("jsonrpc") == reply.get("jsonrpc") == "2.0"
                and ("result" in reply) != ("error" in reply),
                f"{client}/{label} has the wrong raw response id or envelope")
        timeline.extend(frames[client][index].get(order_field) for index in indices)
        return row

    def state(client, label):
        row = exchange(client, label, "resources/read", {"uri": active.STATE})
        return json.loads(resource(row, active.STATE))

    before = state("a", "before-other-stop")
    require(idle_state(state("b", "a-live-state")), "b was not idle before its stop")
    stop_ack(exchange("b", "other-stop", "tools/call", STOP_REQUEST)["response"], owner=False)
    require(idle_state(state("b", "after-other-stop-state")), "b did not remain idle after its stop")
    after = state("a", "after-other-stop")
    stop_ack(exchange("a", "stop", "tools/call", STOP_REQUEST)["response"], owner=True)
    gone = max((label for label in calls["a"] if label.startswith("target-gone-")),
               key=lambda label: int(label.removeprefix("target-gone-")), default=None)
    require(gone is not None and idle_state(state("a", gone)), "a did not release its target after its own stop")
    require(all(type(stamp) is int and stamp >= 0 for stamp in timeline)
            and all(left < right or (retained_clock and left == right)
                    for left, right in zip(timeline, timeline[1:])),
            "the two original receivers do not bracket the stop in observation order")
    for client in CLIENTS:
        sent = [json.loads(row["text"]) for row in frames[client] if row["direction"] == "sent"]
        tool_calls = [row for row in sent if row.get("method") == "tools/call"]
        stops = [row for row in tool_calls if row.get("params", {}).get("name") == "stop_debug"]
        require(len(stops) == 1 and (client == "a" or len(tool_calls) == 1)
                and not any(row.get("method") == "resources/subscribe" for row in sent),
                f"{client} did not send exactly its one intended stop or used subscriptions")
    require(type(identity.get("createTime")) in (int, float) and identity["createTime"] > 0
            and identity.get("error") is None and observation.get("before") == observation.get("after") == identity,
            "a did not retain the same live PID and birth across b's stop")
    stop = selected_stop(before, identity["pid"])
    require(selected_stop(after, identity["pid"]) == stop, "a's selected stop changed after b's stop")
    cleanup = observation.get("managedCleanup", [])
    require(observation.get("remainingDescendants") == [] and all(row.get("terminated") is True for row in cleanup)
            and any((row.get("pid"), row.get("birth")) == (identity["pid"], identity["createTime"]) for row in cleanup),
            "a's original target and managed descendants did not all drain")
    return stop


async def journey(wires, _markers, daemon, prepared, *, other_stop=None, owner_observer=None):
    """Run an optional observer at the owned breakpoint. live_stop can also validate a later stop."""
    require(set(wires) == set(CLIENTS) and wires["a"] is not wires["b"], "two independent receivers are required")
    require(other_stop is None or owner_observer is None, "use a separate run for each owner observation")
    calls = {client: {} for client in CLIENTS}
    order = count(1) if other_stop is not None or owner_observer is not None else None
    observation = {}

    async def ask(client, label, method, params):
        wire = wires[client]
        sent_order = next(order) if order is not None else None
        try:
            exchange = await wire.call(method, params)
        except (TimeoutError, OSError, ValueError) as error:
            if other_stop is not None and method == "tools/call" and params == STOP_REQUEST:
                other_stop.setdefault("unconfirmedStops", {})[client] = f"{type(error).__name__}: {error}"
            raise
        left, right = active.window(wire.frames, exchange)
        if order is not None:
            wire.frames[left]["observationOrder"] = sent_order
            wire.frames[right]["observationOrder"] = next(order)
        calls[client][label] = exchange
        return exchange

    async def read(client, label, uri):
        return await ask(client, label, "resources/read", {"uri": uri})

    async def tool(label, name, arguments):
        exchange = await ask("a", label, "tools/call", {"name": name, "arguments": arguments})
        reply = exchange["response"]
        active.refusal(active.payload(reply), label, reply)

    async def idle(client, phase):
        state = json.loads(resource(await read(client, f"{phase}-state", active.STATE), active.STATE))
        require(idle_state(state),
                f"{client}/{phase} did not report idle state without a target or threads")
        threads = (await read(client, f"{phase}-threads", active.THREADS))["response"]
        error = threads.get("error")
        require(isinstance(error, dict) and all(error.get(key) == value for key, value in IDLE_THREADS_ERROR.items()),
                f"{client}/{phase} did not report the expected no-target threads error")
        require(resource(await read(client, f"{phase}-output", active.OUTPUT), active.OUTPUT) == "",
                f"{client}/{phase} retained unexpected console output")

    async def poll(prefix, uri, agrees):
        for attempt in range(1, active.SETTLE_ATTEMPTS + 1):
            text = resource(await read("a", f"{prefix}-{attempt}", uri), uri)
            if agrees(text):
                return text
            await asyncio.sleep(active.SETTLE_INTERVAL)
        raise ValueError(f"a never reported {prefix}")

    for client in CLIENTS:
        init = await ask(client, "initialize", "initialize", {
            "protocolVersion": PROTOCOL, "clientInfo": {"name": f"mux-active-{client}", "version": "1"},
            "capabilities": {},
        })
        require(init["response"].get("result", {}).get("protocolVersion") == PROTOCOL,
                f"{client}: initialize did not agree the protocol")
        await wires[client].send(method="notifications/initialized", params={})
        if other_stop is None:
            for uri in active.STAGE_URIS:
                exchange = await ask(client, f"subscribe-{uri}", "resources/subscribe", {"uri": uri})
                require("result" in exchange["response"], f"{client} did not subscribe to {uri}")
        await idle(client, "before")

    before = descendants(daemon)
    tag = uuid4().hex
    launched_at = time.time()
    await tool("start", "start_debug", {
        "program": prepared["program"], "cwd": str(Path(prepared["source"]).parent),
        "pre_build": True, "build_project": prepared["buildProject"], "build_configuration": "Debug",
        "env": {GENERATION_VARIABLE: tag},
    })
    stop_sent = False
    launched = set()
    try:
        launched |= descendants(daemon) - before
        running = await poll("running", active.STATE, lambda text: active.project_state(text)["state"] == "running")
        identity = active.bind_identity(json.loads(running), daemon, prepared, launched_at)
        require(identity["error"] is None, f"a did not bind its target: {identity['error']}")
        launched |= descendants(daemon) - before
        require((identity["pid"], identity["createTime"]) in launched, "a's target was not a new daemon descendant")
        target = psutil.Process(identity["pid"])
        command = [arg.strip('"') for arg in target.cmdline()]
        require(target.create_time() == identity["createTime"]
                and any(Path(arg).is_absolute() and same_program(arg, prepared["program"]) for arg in command),
                "a's retained target does not run the exact staged assembly")
        output = await poll("tagged-output", active.OUTPUT, lambda text: FACTS_PREFIX in text)
        facts = tagged_output(output, tag, identity, prepared["program"])
        await tool("breakpoint", "add_breakpoint", {"file": prepared["source"], "line": prepared["breakpointLine"]})
        await poll("breakpoint-stop", active.STATE, lambda text: active.project_state(text)["state"] == "stopped")
        threads = resource(await read("a", "live-threads", active.THREADS), active.THREADS)
        require(all(active.project_threads(threads).values()), "a did not report valid live threads")
        if other_stop is None:
            await idle("b", "a-live")
        label = "still-stopped" if other_stop is None else "before-other-stop"
        stopped = resource(await read("a", label, active.STATE), active.STATE)
        state = json.loads(stopped)
        require(state.get("state") == "stopped" and state.get("stopReason") == "breakpoint"
                and active.candidate_pid(state) == identity["pid"]
                and state.get("currentThreadId") in {row["id"] for row in json.loads(threads)},
                "a's stopped state no longer names its own live target and selected thread")
        if other_stop is None:
            frames_a = wires["a"].frames
            start, _ = active.window(frames_a, calls["a"]["start"])
            missing = set(active.STAGE_URIS)
            async with asyncio.timeout(3):
                while missing:
                    missing -= {row.get("uri") for row in active.updates(frames_a, start + 1, len(frames_a))}
                    if not missing:
                        break
                    message = await wires["a"].receive()
                    require("method" in message and "id" not in message, "a received an unexpected frame while stopped")
            if owner_observer is not None:
                initial = selected_stop(state, identity["pid"])

                def live_stop(observed, *, after=None):
                    require(active.bind_identity(observed, daemon, prepared, launched_at) == identity,
                            "a did not retain the same live PID and birth during owner observation")
                    selected = selected_stop(observed, identity["pid"], after=after)
                    if after is None:
                        require(selected["lastStopAt"] == initial["lastStopAt"]
                                and selected["currentThreadId"] == initial["currentThreadId"],
                                "a did not retain the original breakpoint during owner observation")
                    return selected

                observation["ownerObservation"] = await owner_observer(ask, prepared, live_stop)
        else:
            stop = selected_stop(state, identity["pid"])
            other_stop["before"] = active.bind_identity(state, daemon, prepared, launched_at)
            require(other_stop["before"] == identity, "a was no longer the same live target before b's stop")
            await idle("b", "a-live")
            reply = (await ask("b", "other-stop", "tools/call", STOP_REQUEST))["response"]
            stop_ack(reply, owner=False)
            await idle("b", "after-other-stop")
            after = json.loads(resource(await read("a", "after-other-stop", active.STATE), active.STATE))
            other_stop["after"] = active.bind_identity(after, daemon, prepared, launched_at)
            require(other_stop["after"] == identity, "a did not retain the same live PID and birth across b's stop")
            require(selected_stop(after, identity["pid"]) == stop, "a's selected stop changed after b's stop")
        launched |= descendants(daemon) - before
        stop_sent = True
        await tool("stop", "stop_debug", {})
    finally:
        try:
            if not stop_sent:
                launched |= descendants(daemon) - before
                await tool("failure-stop", "stop_debug", {})
        finally:
            cleanup = await asyncio.gather(*(active.termination({"pid": pid, "createTime": born})
                                             for pid, born in sorted(launched)))
            cleanup = [{**row, "birth": born} for (_, born), row in zip(sorted(launched), cleanup, strict=True)]
            if other_stop is not None:
                other_stop["managedCleanup"] = cleanup
            require(all(row["terminated"] is True for row in cleanup), f"new managed descendants survived stop: {cleanup}")
            remaining = descendants(daemon) - before
            if other_stop is not None:
                other_stop["remainingDescendants"] = sorted(remaining)
            require(not remaining, "unexpected managed descendants after stop")
    if other_stop is None:
        await poll("target-gone", active.STATE, lambda text: active.project_state(text)["state"] in ("idle", "terminated")
                   and active.candidate_pid(json.loads(text)) is None)
        await idle("b", "a-stopped")
    else:
        await poll("target-gone", active.STATE, lambda text: idle_state(json.loads(text)))
    for client in CLIENTS:
        barrier = await ask(client, "final-ping", "ping", {})
        require(barrier["response"].get("result") == {}, f"{client} did not answer its final ping")
    return {"calls": calls, "identity": identity, "targetCommand": command, "fixtureFacts": facts,
            "baselineDescendants": [{"pid": pid, "birth": born} for pid, born in sorted(before)],
            "fixture": prepared, "launchNotBeforeUnixSeconds": launched_at,
            "programSha256": active.sha256(Path(prepared["program"])),
            "managedDescendants": [{"pid": pid, "birth": born} for pid, born in sorted(launched)],
            "managedCleanup": cleanup, **observation}
