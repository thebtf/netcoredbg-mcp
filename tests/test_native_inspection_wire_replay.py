"""An inspection summary cannot substitute requests, replies or a cancellation."""

import json

import pytest

from .installed_reference_consumer import PROTOCOL
from .native_inspection_wire_replay import bind_calls


def frame(direction, **message):
    return {"direction": direction, "text": json.dumps({"jsonrpc": "2.0", **message}) + "\n"}


def request(ident, tool, **arguments):
    return frame("sent", id=ident, method="tools/call", params={"name": tool, "arguments": arguments})


def result(ident, **body):
    return frame("received", id=ident, result={"content": [{"type": "text", "text": json.dumps(body)}]})


def opening():
    return [frame("sent", id=1, method="initialize", params={"protocolVersion": PROTOCOL}),
            frame("received", id=1, result={"protocolVersion": PROTOCOL}),
            frame("sent", method="notifications/initialized", params={})]


def test_witness_binds_out_of_order_pause_and_cancelled_continue():
    stream = [*opening(), request(2, "continue_execution"), request(3, "pause_execution", thread_id=21),
              frame("received", method="notifications/resources/updated", params={"uri": "fixture://state"}),
              result(3, data={"threadId": 21}), frame("sent", method="notifications/cancelled", params={"requestId": 2}),
              frame("received", id=2, error={"code": 0, "message": "Request cancelled"})]
    calls = bind_calls(stream, {"resume": 2, "pause": 3})
    resume, pause = calls.values()
    assert (resume.sent, pause.sent, pause.received, resume.cancelled, resume.received,
            resume.body, pause.request["params"]["arguments"], pause.body) == (
        3, 4, 6, 7, 8, {"protocolError": {"code": 0, "message": "Request cancelled"}},
        {"thread_id": 21}, {"data": {"threadId": 21}})


@pytest.mark.parametrize(("suffix", "index", "message"), [
    ([request(2, "get_locations"), result(2, data={}), result(2, data={})], {"location": 2}, "duplicate or malformed"),
    ([result(2, data={}), request(2, "get_locations")], {"location": 2}, "Unbound"),
    ([request(2, "get_locations")], {"location": 2}, "Incomplete"),
    ([request(2, "get_locations"), result(2, data={})], {"location": 3}, "Unindexed"),
    ([request(2, "get_locations"), result(2, data={})], {"location": 2, "fake": 2}, "repeated"),
    ([request(2, "get_locations"), result(2, data={})], {"location": 2, "unobserved": 3}, "Incomplete"),
    ([request(2, "get_locations"), frame("sent", method="notifications/cancelled", params={"requestId": 3})],
     {"location": 2}, "Unbound or duplicate MCP cancellation"),
    ([request(2, "get_locations"), result(2, data={}), frame("sent", method="notifications/cancelled", params={"requestId": 2})],
     {"location": 2}, "Unbound or duplicate MCP cancellation"),
    ([request(2, "get_locations"), frame("received", id=2, error={"code": False, "message": "cancelled"})],
     {"location": 2}, "Malformed MCP protocol error"),
    ([request(2, "get_locations"), frame("received", id=2, result={"content": [{"type": "text", "text": "unrelated"}]})],
     {"location": 2}, "Non-JSON success"),
])
def test_replay_rejects_an_unbound_or_substituted_exchange(suffix, index, message):
    with pytest.raises(ValueError, match=message):
        bind_calls([*opening(), *suffix], index)


def test_replay_refuses_duplicate_members_of_the_labeled_raw_request():
    raw = request(2, "get_locations", location_reference=42)
    raw["text"] = raw["text"].replace('"location_reference": 42', '"location_reference": 42, "location_reference": 43')
    with pytest.raises(ValueError, match="Duplicate MCP field 'location_reference'"):
        bind_calls([*opening(), raw, result(2, data={})], {"location": 2})
