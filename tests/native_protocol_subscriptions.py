"""Observe real MCP resource updates on the existing installed idle connection."""

from __future__ import annotations

import asyncio
import json
import ntpath
from pathlib import Path

from .native_replacement_probe import RecordingWire, require

URI = "debug://breakpoints"
UNKNOWN = "debug://not-published"
UPDATED = "notifications/resources/updated"


class NotificationWire(RecordingWire):
    async def response(self, request_id):
        while True:
            message = await self.receive()
            if "id" not in message and "method" in message:
                continue  # receive() already recorded the original notification.
            require(message.get("id") == request_id and "method" not in message,
                    f"unexpected message while waiting for {request_id}")
            require(("result" in message) != ("error" in message), "reply has no single outcome")
            return message


def updates(frames, start, end):
    return [m.get("params") for row in frames[start:end] if row["direction"] == "received"
            and (m := json.loads(row["text"])).get("method") == UPDATED and "id" not in m]


def resource(reply):
    if "error" in reply:
        return None
    content = reply["result"].get("contents")
    if not isinstance(content, list) or len(content) != 1 or content[0].get("uri") != URI:
        return None
    return json.loads(content[0]["text"])


def summarize(record, frames, file):
    calls = record["calls"]
    def reply(label):
        return calls[label]["response"]
    initial, added, cleared = (resource(reply(label)) for label in ("initial", "added", "cleared"))
    key = str(file).lower() if ntpath.splitdrive(str(file))[0] else str(file)
    rows = added.get(key, []) if isinstance(added, dict) else []
    def position(direction, message):
        hits = [i for i, row in enumerate(frames) if row["direction"] == direction and json.loads(row["text"]) == message]
        require(len(hits) == 1, "subscription boundary does not identify one wire message")
        return hits[0]
    start = position("sent", calls["add"]["request"])
    end = position("received", reply("unsubscribe")) + 1
    require(start < end and record["file"] == str(file), "wrong subscription interval or file")
    subscribed = updates(frames, start, end)
    after_unsubscribe = updates(frames, end, len(frames))
    evidence = {
        "initiallyEmpty": initial == {},
        "knownSubscribe": "result" in reply("subscribe"),
        "duplicateSubscribe": "result" in reply("repeat"),
        "resourceFileKeys": list(added) if isinstance(added, dict) else None,
        "observedAdded": len(rows) == 1 and rows[0].get("line") == 1,
        "receivedUpdates": subscribed,
        "knownUnsubscribe": "result" in reply("unsubscribe"),
        "observedCleared": cleared == {},
        "updatesAfterUnsubscribe": after_unsubscribe,
        "unknownSubscribe": reply("unknownSubscribe").get("error"),
        "unknownUnsubscribe": {k: v for k, v in reply("unknownUnsubscribe").items() if k in ("result", "error")},
    }
    evidence["observedTransition"] = (all(evidence[k] for k in (
        "initiallyEmpty", "knownSubscribe", "duplicateSubscribe", "observedAdded", "knownUnsubscribe", "observedCleared"))
        and subscribed == [{"uri": URI}] and not after_unsubscribe)
    return evidence


async def capture(wire: NotificationWire, file: Path):
    """One mutation while subscribed, another after unsubscribe; no target or debugger launch."""
    calls = {}
    frames = wire.frames
    if frames is None:
        raise ValueError("a recording connection is required")

    async def ask(label, method, params):
        calls[label] = await wire.call(method, params)

    await ask("unknownSubscribe", "resources/subscribe", {"uri": UNKNOWN})
    await ask("unknownUnsubscribe", "resources/unsubscribe", {"uri": UNKNOWN})
    await ask("initial", "resources/read", {"uri": URI})
    await ask("subscribe", "resources/subscribe", {"uri": URI})
    await ask("repeat", "resources/subscribe", {"uri": URI})
    start = len(frames)
    await ask("add", "tools/call", {"name": "add_breakpoint", "arguments": {"file": str(file), "line": 1}})
    await ask("added", "resources/read", {"uri": URI})
    try:
        async with asyncio.timeout(3):
            while not updates(frames, start, len(frames)):
                msg = await wire.receive()
                require("id" not in msg and "method" in msg, "unexpected reply after breakpoint read")
    except TimeoutError:
        pass  # The missing notification is a measured diagnostic outcome.
    await ask("unsubscribe", "resources/unsubscribe", {"uri": URI})
    await ask("clear", "tools/call", {"name": "clear_breakpoints", "arguments": {"file": str(file)}})
    await ask("cleared", "resources/read", {"uri": URI})
    await ask("barrier", "ping", {})
    return {"file": str(file), "calls": calls}
