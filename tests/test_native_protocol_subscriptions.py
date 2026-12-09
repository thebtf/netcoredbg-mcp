import json
from pathlib import PurePosixPath, PureWindowsPath

import pytest

from .native_protocol_subscriptions import URI, UPDATED, summarize


def observed(file, *, notices=("subscribed",), selected=1, retained=False):
    frames, calls = [], {}
    def frame(direction, message):
        frames.append({"direction": direction, "text": json.dumps({"jsonrpc": "2.0", **message}) + "\n"})
    def exchange(label, method, result):
        key = len(calls) + 1
        request = {"jsonrpc": "2.0", "id": key, "method": method, "params": {}}
        response = {"jsonrpc": "2.0", "id": key, **result}
        calls[label] = {"request": request, "response": response}
        frame("sent", request)
        frame("received", response)
    def read(label, value):
        exchange(label, "resources/read", {"result": {"contents": [{"uri": URI, "text": json.dumps(value)}]}})
    exchange("unknownSubscribe", "resources/subscribe", {"error": {"code": -32602}})
    exchange("unknownUnsubscribe", "resources/unsubscribe", {"result": {}})
    read("initial", {})
    exchange("subscribe", "resources/subscribe", {"result": {}})
    exchange("repeat", "resources/subscribe", {"result": {}})
    exchange("add", "tools/call", {"result": {}})
    for timing in notices:
        if timing == "subscribed":
            frame("received", {"method": UPDATED, "params": {"uri": URI}})
    read("added", {str(file).lower() if isinstance(file, PureWindowsPath) else str(file): [{"line": selected}]})
    exchange("unsubscribe", "resources/unsubscribe", {"result": {}})
    if "late" in notices:
        frame("received", {"method": UPDATED, "params": {"uri": URI}})
    read("cleared", {str(file): [{"line": selected}]} if retained else {})
    return {"calls": calls, "file": str(file)}, frames


@pytest.mark.parametrize(("notices", "selected", "retained", "confirmed"), [
    (("subscribed",), 1, False, True), ((), 1, False, False), (("late",), 1, False, False),
    (("subscribed", "late"), 1, False, False), (("subscribed",), 2, False, False),
    (("subscribed",), 1, True, False),
])
@pytest.mark.parametrize("file", [PurePosixPath("/fixture/Marker.cs"), PureWindowsPath(r"C:\fixture\Marker.cs")])
def test_real_state_change_and_delivery_must_match_the_subscription_window(file, notices, selected, retained, confirmed):
    capture, frames = observed(file, notices=notices, selected=selected, retained=retained)
    assert summarize(capture, frames, file)["observedTransition"] is confirmed


def test_acknowledgment_not_present_in_wire_cannot_end_the_interval():
    file = PurePosixPath("/fixture/Marker.cs")
    capture, frames = observed(file)
    capture["calls"]["unsubscribe"]["response"]["id"] = 101
    with pytest.raises(ValueError, match="one wire message"):
        summarize(capture, frames, file)
