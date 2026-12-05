"""Observe two ordinary MCP clients' own breakpoint resources without launching a target."""

import asyncio
import os
from pathlib import Path

from .installed_reference_consumer import PROTOCOL, require
from .native_protocol_subscriptions import URI, resource, updates

CLIENTS = ("a", "b")
# At each read barrier: whose marker is present, and which client should have received an update.
STATES = {
    "initial": (set(), set()),
    "add-a": ({"a"}, {"a"}),
    "add-b": ({"a", "b"}, {"b"}),
    "clear-a-unsubscribed": ({"b"}, set()),
    "clear-b": (set(), {"b"}),
}


def marker_state(reply, marker, present):
    body = resource(reply)
    if body is None or not isinstance(body, dict):
        return False
    if not present:
        return body == {}
    if len(body) != 1:
        return False
    file, rows = next(iter(body.items()))
    return (
        os.path.normcase(file) == os.path.normcase(os.fspath(marker))
        and isinstance(rows, list)
        and len(rows) == 1
        and isinstance(rows[0], dict)
        and type(rows[0].get("line")) is int
        and rows[0]["line"] == 1
    )


def assess(label, observations, markers):
    present, notified = STATES[label]
    require(set(observations) == set(CLIENTS), f"{label}: missing receiver")
    return {
        client: {
            "markerMatches": marker_state(
                observations[client]["read"]["response"], markers[client], client in present
            ),
            "deliveryMatches": observations[client]["updates"]
            == ([{"uri": URI}] if client in notified else []),
        }
        for client in CLIENTS
    }


async def journey(wires, markers):
    require(set(wires) == set(markers) == set(CLIENTS), "two ordinary clients are required")
    require(
        wires["a"] is not wires["b"] and Path(markers["a"]) != Path(markers["b"]),
        "clients need distinct wires and markers",
    )
    calls = {key: {} for key in CLIENTS}
    for key in CLIENTS:
        wire = wires[key]
        init = await wire.request(
            "initialize",
            {
                "protocolVersion": PROTOCOL,
                "clientInfo": {"name": f"resource-reader-{key}", "version": "1"},
                "capabilities": {},
            },
        )
        require(
            init.get("protocolVersion") == PROTOCOL, f"{key}: initialize did not agree the protocol"
        )
        await wire.send(method="notifications/initialized", params={})

    async def request(client, label, method, params):
        exchange = await wires[client].call(method, params)
        calls[client][label] = exchange
        reply = exchange["response"]
        require(
            "result" in reply and not reply["result"].get("isError"),
            f"{client}/{label}: public call refused: {reply}",
        )
        return exchange

    phases = {}
    matched = False
    for label, (_, notified) in STATES.items():
        start = {client: len(wire.frames) for client, wire in wires.items()}
        if label == "initial":
            for key in CLIENTS:
                await request(key, "subscribe", "resources/subscribe", {"uri": URI})
        else:
            verb, key, *_ = label.split("-")
            if label == "clear-a-unsubscribed":
                await request(key, "unsubscribe", "resources/unsubscribe", {"uri": URI})
            args: dict[str, str | int] = {"file": str(markers[key])}
            if verb == "add":
                args["line"] = 1
            await request(
                key,
                label,
                "tools/call",
                {
                    "name": "add_breakpoint" if verb == "add" else "clear_breakpoints",
                    "arguments": args,
                },
            )
        observations = {}
        for key in CLIENTS:
            wire = wires[key]
            read = await request(key, label + "/read", "resources/read", {"uri": URI})
            if key in notified and not updates(wire.frames, start[key], len(wire.frames)):
                try:
                    async with asyncio.timeout(3):
                        while not updates(wire.frames, start[key], len(wire.frames)):
                            message = await wire.receive()
                            require(
                                "id" not in message and "method" in message,
                                "unexpected reply after resource read",
                            )
                except TimeoutError:
                    pass  # The missing delivery stays visible in the diagnostic.
            end = len(wire.frames)
            observations[key] = {
                "read": read,
                "frames": [start[key], end],
                "updates": updates(wire.frames, start[key], end),
            }
        facts = assess(label, observations, markers)
        phases[label] = {"observations": observations, "facts": facts}
        matched = all(
            result["markerMatches"] and result["deliveryMatches"] for result in facts.values()
        )
        if not matched:
            break  # No further changes after either receiver disagrees.
    return {
        "markers": {k: str(v) for k, v in markers.items()},
        "calls": calls,
        "phases": phases,
        "observedIsolation": matched and phases.keys() == STATES.keys(),
    }
