"""Observe the original receiving wires while only one isolated mux client debugs."""

import asyncio
import json
import time
from pathlib import Path
from uuid import uuid4

import psutil

from . import native_protocol_active as active
from .installed_reference_consumer import PROTOCOL, require
from .native_lifecycle_launch import BIRTH_TOLERANCE_MS, FACTS_PREFIX, GENERATION_VARIABLE, same_program
from .native_protocol_subscriptions import UPDATED

JOURNEY = "mux-active"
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
    require(row.get("generation") == tag and type(row.get("pid")) is int and row["pid"] == identity["pid"]
            and type(started) is int and started > 0
            and abs(started - identity["createTime"] * 1000) <= BIRTH_TOLERANCE_MS
            and isinstance(argv, list) and bool(argv) and isinstance(argv[0], str)
            and Path(argv[0]).is_absolute() and same_program(argv[0], program),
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


async def journey(wires, _markers, daemon, prepared):
    require(set(wires) == set(CLIENTS) and wires["a"] is not wires["b"], "two independent receivers are required")
    calls = {client: {} for client in CLIENTS}

    async def ask(client, label, method, params):
        wire = wires[client]
        exchange = await wire.call(method, params)
        active.window(wire.frames, exchange)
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
        require(state.get("state") == "idle" and state.get("debuggeePid") is None
                and state.get("processId") is None and not state.get("threads")
                and state.get("currentThreadId") is None,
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
        await idle("b", "a-live")
        stopped = resource(await read("a", "still-stopped", active.STATE), active.STATE)
        state = json.loads(stopped)
        require(state.get("state") == "stopped" and state.get("stopReason") == "breakpoint"
                and active.candidate_pid(state) == identity["pid"]
                and state.get("currentThreadId") in {row["id"] for row in json.loads(threads)},
                "a's stopped state no longer names its own live target and selected thread")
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
            require(all(row["terminated"] is True for row in cleanup), f"new managed descendants survived stop: {cleanup}")
            require(not descendants(daemon) - before, "unexpected managed descendants after stop")
    await poll("target-gone", active.STATE, lambda text: active.project_state(text)["state"] in ("idle", "terminated")
               and active.candidate_pid(json.loads(text)) is None)
    await idle("b", "a-stopped")
    for client in CLIENTS:
        barrier = await ask(client, "final-ping", "ping", {})
        require(barrier["response"].get("result") == {}, f"{client} did not answer its final ping")
    return {"calls": calls, "identity": identity, "targetCommand": command, "fixtureFacts": facts,
            "baselineDescendants": [{"pid": pid, "birth": born} for pid, born in sorted(before)],
            "fixture": prepared, "launchNotBeforeUnixSeconds": launched_at,
            "programSha256": active.sha256(Path(prepared["program"])),
            "managedDescendants": [{"pid": pid, "birth": born} for pid, born in sorted(launched)],
            "managedCleanup": cleanup}
