"""Offline consumer logic; these tests cannot issue an installed product receipt."""

import asyncio
import json
from pathlib import Path

from . import native_protocol_mux_journey as journey
from .native_protocol_subscriptions import UPDATED, URI


class Wire:
    def __init__(self):
        self.frames = []
        self.rows = {}
        self.subscribed = False
        self.peer: Wire | None = None

    async def request(self, method, params):
        assert method == "initialize"
        return {"protocolVersion": params["protocolVersion"]}

    async def send(self, **message):
        assert message["method"] == "notifications/initialized"

    def record(self, direction, message):
        self.frames.append({"direction": direction, "text": json.dumps(message)})

    def notify(self):
        self.record("received", {"jsonrpc": "2.0", "method": UPDATED, "params": {"uri": URI}})

    async def call(self, method, params):
        req = {"id": len(self.frames) + 1, "method": method, "params": params}
        self.record("sent", req)
        result = {}
        if method == "resources/subscribe":
            self.subscribed = True
        elif method == "resources/unsubscribe":
            self.subscribed = False
        elif method == "resources/read":
            result = {"contents": [{"uri": URI, "text": json.dumps(self.rows)}]}
        elif method == "tools/call":
            file = params["arguments"]["file"]
            if params["name"] == "add_breakpoint":
                self.rows[file] = [{"line": params["arguments"]["line"]}]
            else:
                del self.rows[file]
            if self.subscribed:
                self.notify()
                if self.peer:
                    self.peer.notify()
        else:
            raise AssertionError(method)
        reply = {"id": req["id"], "result": result}
        self.record("received", reply)
        return {"request": req, "response": reply}


def observe(shared=False, misdeliver=False):
    a, b = Wire(), Wire()
    if shared:
        a.rows = b.rows
    if misdeliver:
        a.peer = b
    return asyncio.run(journey.journey({"a": a, "b": b}, {"a": Path("A.cs"), "b": Path("B.cs")}))


def test_two_clients_receive_only_their_own_change_and_unsubscribe_is_local():
    report = observe()
    assert report["observedIsolation"]
    assert list(report["phases"]) == [
        "initial",
        "add-a",
        "add-b",
        "clear-a-unsubscribed",
        "clear-b",
    ]
    assert report["phases"]["clear-a-unsubscribed"]["observations"]["a"]["updates"] == []
    assert report["phases"]["clear-b"]["observations"]["b"]["updates"] == [{"uri": URI}]


def test_shared_state_blocks_the_second_mutation_even_if_updates_were_isolated():
    report = observe(shared=True)
    assert not report["observedIsolation"]
    assert report["phases"]["add-a"]["facts"]["b"] == {
        "markerMatches": False,
        "deliveryMatches": True,
    }
    assert not any(c["request"]["method"] == "tools/call" for c in report["calls"]["b"].values())


def test_misdelivered_update_is_not_hidden_by_correct_resource_reads():
    report = observe(misdeliver=True)
    assert not report["observedIsolation"]
    assert report["phases"]["add-a"]["facts"]["b"] == {
        "markerMatches": True,
        "deliveryMatches": False,
    }
    assert list(report["phases"]) == ["initial", "add-a"]
