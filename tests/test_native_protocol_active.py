"""Offline checks for the owned active stage of the content diagnostic.

Nothing here launches a peer, a debugger or a target: these are the pure parts of
the stage — the projections that drop volatile identifiers, the notification
windows bound to a change, the refusal/one-sided comparison, and the pinned
debuggee identity.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from . import native_protocol_active as active
from .native_protocol_subscriptions import UPDATED


def state(thread_id=7, threads=((7, "Main"),), **extra):
    payload = {
        "state": "stopped",
        "execState": "stopped-at-breakpoint",
        "currentThreadId": thread_id,
        "stopReason": "breakpoint",
        "threads": [{"id": value, "name": name} for value, name in threads],
        "debuggeePid": 1234,
        "exitCode": None,
    }
    payload.update(extra)
    return json.dumps(payload)


def threads(*rows):
    return json.dumps([{"id": value, "name": name} for value, name in rows])


def test_thread_and_process_numbers_are_not_compared_but_their_relationship_is():
    left = active.project_state(state(7))
    right = active.project_state(state(9001, threads=((9001, "Main"),)))
    assert left == right, "two peers selecting a different thread number must agree"
    assert left["selectedThreadListed"] is True and left["threadSelected"] is True
    assert left["debuggeePidIsInteger"] is True


def test_a_selected_thread_absent_from_the_list_is_a_difference():
    listed = active.project_state(state(7))
    unlisted = active.project_state(state(7, threads=((8, "Main"),)))
    assert listed["selectedThreadListed"] is True
    assert unlisted["selectedThreadListed"] is False


def test_an_idle_payload_that_lists_no_thread_is_not_live_thread_data():
    idle = active.project_state(
        json.dumps(
            {
                "state": "idle",
                "execState": "idle",
                "currentThreadId": None,
                "stopReason": None,
                "threads": [],
                "debuggeePid": None,
                "exitCode": None,
            }
        )
    )
    assert idle["threadCountNonZero"] is False
    assert idle["threadSelected"] is False


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (threads((11, "Main"), (12, "Worker")), True),
        (threads(), False),
        (threads((11, "")), False),
        (threads((11, "Main"), (11, "Other")), False),
    ],
)
def test_thread_values_must_be_nonempty_distinct_and_named(text, expected):
    facts = active.project_threads(text)
    assert (facts["countNonZero"] and facts["namesNonEmpty"] and facts["idsDistinct"]) is expected


def test_output_is_proven_by_the_fixtures_own_real_writes():
    first = active.project_output(
        "NATIVE_PAUSE_READY\nNATIVE_PAUSE_HEARTBEAT iteration=20\n"
    )
    assert first == {"ready": True, "heartbeats": 1, "latest": 20, "empty": False}
    second = active.project_output(
        "NATIVE_PAUSE_READY\nNATIVE_PAUSE_HEARTBEAT iteration=20\n"
        "NATIVE_PAUSE_HEARTBEAT iteration=40\n"
    )
    assert second["heartbeats"] == 2 and second["latest"] == 40
    assert second != first, "a later read must show the fixture advanced"
    assert active.project_output("")["empty"] is True


def test_a_read_of_an_unknown_uri_has_no_projection():
    with pytest.raises(ValueError, match="no projection"):
        active.project("debug://breakpoints", "{}")


def frame(direction, message):
    return {"direction": direction, "text": json.dumps({"jsonrpc": "2.0", **message}) + "\n"}


def wire(calls, deliveries, *, late=(), phantom=()):
    """A wire whose every call is one request/reply pair, with updates placed in it."""
    frames, exchanges, table = [], [], {}
    for label, (method, params, result) in calls.items():
        key = len(table) + 1
        request = {"jsonrpc": "2.0", "id": key, "method": method, "params": params}
        response = {"jsonrpc": "2.0", "id": key, **result}
        table[label] = {"request": request, "response": response}
        frames.append(frame("sent", request))
        for uri in deliveries.get(label, ()):
            frames.append(frame("received", {"method": UPDATED, "params": {"uri": uri}}))
        frames.append(frame("received", response))
        exchanges.append(table[label])
    for index in phantom:
        frames.insert(index, frame("received", {"method": UPDATED, "params": {"uri": "debug://state"}}))
    for uri in late:
        frames.append(frame("received", {"method": UPDATED, "params": {"uri": uri}}))
    return frames, exchanges, table


CALLS = {
    "start": ("tools/call", {"name": "start_debug"}, {"result": {"structuredContent": {"kind": "start_debug_success"}}}),
    "breakpoint": ("tools/call", {"name": "add_breakpoint"}, {"result": {"structuredContent": {"verified": True}}}),
    "continue": ("tools/call", {"name": "continue_execution"}, {"result": {"structuredContent": {}}}),
    "drain": ("ping", {}, {"result": {}}),
    "unsubscribe-threads": ("resources/unsubscribe", {"uri": "debug://threads"}, {"result": {}}),
    "stop": ("tools/call", {"name": "stop_debug"}, {"result": {"structuredContent": {"kind": "stop_debug_success"}}}),
}


def test_a_delivery_is_credited_only_inside_the_change_that_caused_it():
    frames, _, table = wire(
        CALLS,
        {"breakpoint": ["debug://state"], "continue": ["debug://threads", "debug://output"]},
    )
    assert active.delivered(frames, table) == {
        "start": [],
        "breakpoint": ["debug://state"],
        "continue": ["debug://threads", "debug://output"],
        "stop": [],
    }
    assert active.unbound(frames, table) == []


def test_an_update_before_any_recorded_change_is_reported_as_unbound():
    frames, _, table = wire(CALLS, {"breakpoint": ["debug://state"]}, phantom=(0,))
    assert active.unbound(frames, table) == [{"index": 0, "uri": "debug://state"}]
    assert active.delivered(frames, table)["breakpoint"] == ["debug://state"]


def test_an_asynchronously_dispatched_update_is_still_bound_to_its_change():
    frames, _, table = wire(CALLS, {})
    request = next(
        index for index, row in enumerate(frames)
        if row["direction"] == "sent" and '"add_breakpoint"' in row["text"]
    )
    reply = next(
        index for index, row in enumerate(frames)
        if row["direction"] == "received" and '"id": 2' in row["text"]
    )
    frames.insert(reply + 1, frame("received", {"method": UPDATED, "params": {"uri": "debug://state"}}))
    assert active.delivered(frames, table)["breakpoint"] == ["debug://state"]
    assert active.unbound(frames, table) == []
    del request


def test_updates_after_the_acknowledged_unsubscribe_are_reported_separately():
    frames, _, table = wire(CALLS, {"breakpoint": ["debug://state"]}, late=("debug://threads",))
    assert active.afterwards(frames, table, "unsubscribe-threads", "debug://threads") == [
        "debug://threads"
    ]
    bound = active.bind(frames, table)
    assert bound["silenced"] == {"debug://threads": [bound["silenced"]["debug://threads"][0]]}
    assert "debug://threads" not in sum(bound["credited"].values(), []), (
        "an update after its own acknowledged unsubscribe is never credited to a change"
    )


def test_no_update_after_unsubscribe_is_an_empty_report_not_a_missing_one():
    frames, _, table = wire(CALLS, {"breakpoint": ["debug://state"]})
    assert active.afterwards(frames, table, "unsubscribe-threads", "debug://threads") == []
    assert active.afterwards(frames, table, "absent", "debug://threads") == []
    assert active.bind(frames, table)["silenced"] == {}


def test_the_silence_of_one_uri_does_not_hide_another_uris_deliveries():
    frames, _, table = wire(CALLS, {}, late=("debug://output",))
    assert active.bind(frames, table)["silenced"] == {}
    assert active.afterwards(frames, table, "unsubscribe-threads", "debug://threads") == []


def test_a_delivery_whose_boundary_is_ambiguous_is_refused():
    frames, _, table = wire(CALLS, {"breakpoint": ["debug://state"]})
    frames.append(copy.deepcopy(frames[0]))
    with pytest.raises(ValueError, match="exactly one wire frame"):
        active.delivered(frames, table)


def test_a_stored_call_that_no_frame_carries_is_refused():
    _, exchanges, table = wire(CALLS, {})
    record = {"calls": table, "reads": {}}
    assert active.verify(record, exchanges) == {"calls": len(table), "reads": 0}
    edited = copy.deepcopy(record)
    edited["calls"]["start"]["response"]["result"]["structuredContent"]["kind"] = "invented"
    with pytest.raises(ValueError, match="not the raw wire reply"):
        active.verify(edited, exchanges)


def test_a_call_moved_to_another_request_id_is_refused():
    _, exchanges, table = wire(CALLS, {})
    moved = copy.deepcopy(table)
    moved["stop"]["request"]["id"] = 99
    with pytest.raises(ValueError, match="missing from the raw wire"):
        active.verify({"calls": moved, "reads": {}}, exchanges)


def test_a_refused_tool_payload_is_not_read_as_success():
    with pytest.raises(ValueError, match="refused"):
        active.payload({"jsonrpc": "2.0", "id": 4, "error": {"code": -32602, "message": "no"}})
    with pytest.raises(ValueError, match="no result object"):
        active.payload({"jsonrpc": "2.0", "id": 4})
    with pytest.raises(ValueError, match="content item"):
        active.payload({"jsonrpc": "2.0", "id": 4, "result": {"content": []}})
    assert active.payload(
        {"jsonrpc": "2.0", "id": 4, "result": {"content": [{"type": "text", "text": '{"kind":"ok"}'}]}}
    ) == {"kind": "ok"}


def test_a_public_tool_refusal_payload_is_refused():
    with pytest.raises(ValueError, match="was refused"):
        active.refusal({"success": False, "error": "no"}, "start")
    with pytest.raises(ValueError, match="was refused"):
        active.refusal({"isError": True}, "start")
    active.refusal({"kind": "start_debug_success"}, "start")


def test_a_read_refused_by_both_peers_is_shared_and_one_side_is_not():
    refused = {"error": {"code": 0, "message": "DAP client not running"}}
    value = {"error": None, "facts": {"countNonZero": True}}
    report = active.compare(
        {"reads": {"output-idle": {**refused, "uri": active.OUTPUT}}, "error": None},
        {"reads": {"output-idle": {**refused, "uri": active.OUTPUT}}, "error": None},
    )
    assert set(report["refusals"]) == {"output-idle"}
    assert report["readDifferences"] == []
    assert report["supported"] == {"reference": True, "candidate": True}

    one_sided = active.compare(
        {"reads": {"threads-idle": {**refused, "uri": active.THREADS}}, "error": None},
        {"reads": {"threads-idle": {**value, "uri": active.THREADS}}, "error": None},
    )
    assert one_sided["readDifferences"] == ["threads-idle"]
    assert one_sided["refusals"]["threads-idle"]["candidate"] is None


def test_a_side_that_stopped_early_is_unsupported_not_equal():
    ok = {"reads": {"state-idle": {"uri": active.STATE, "error": None, "facts": active.project_state(
        json.dumps({"state": "idle", "execState": "idle", "currentThreadId": None,
                    "stopReason": None, "threads": [], "debuggeePid": None, "exitCode": None}))}},
        "error": None}
    broken = {"reads": {}, "error": "ValueError: start_debug was refused"}
    report = active.compare(ok, broken)
    assert report["complete"] is False
    assert report["supported"] == {"reference": True, "candidate": False}
    assert report["errors"]["candidate"].startswith("ValueError:")
    assert report["state"]["candidate"]["launched"] is False
    assert report["readDifferences"] == ["state-idle"], "a missing read is never an agreement"


def test_a_different_delivery_set_is_named_even_when_the_reads_agree():
    reads = {"state-idle": {"uri": active.STATE, "error": None, "facts": active.project_state(
        json.dumps({"state": "idle", "execState": "idle", "currentThreadId": None,
                    "stopReason": None, "threads": [], "debuggeePid": None, "exitCode": None}))}}
    report = active.compare(
        {"reads": reads, "error": None, "deliveries": {"breakpoint": ["debug://state"]}},
        {"reads": reads, "error": None, "deliveries": {"breakpoint": []}},
    )
    assert report["deliveryDifferences"] == ["breakpoint"]
    assert report["readDifferences"] == []


def test_the_active_report_never_claims_a_product_receipt():
    report = active.compare({"reads": {}, "error": None}, {"reads": {}, "error": None})
    assert "PRODUCT_WORKS" not in json.dumps(report)
    assert report["limits"], "an unqualified component must name what it does not cover"


def test_a_pinned_identity_that_is_absent_is_terminated():
    import asyncio

    dead = asyncio.run(active.termination({"pid": 2**31 - 1, "createTime": 1.0, "error": None}))
    assert dead["terminated"] is True, "an absent PID is a terminated identity"


def test_an_unpinned_identity_is_a_gap_not_a_termination():
    import asyncio

    gap = asyncio.run(active.termination({"pid": None, "createTime": None, "error": "no pid"}))
    assert gap["terminated"] is None
    assert "no pid" in gap["error"]


def test_the_breakpoint_line_is_read_from_the_copied_source_and_must_be_unique():
    source = Path(__file__).parent / "fixtures/NativePauseApp/Program.cs"
    line = active.source_line(source.read_text(encoding="utf-8-sig"))
    assert source.read_text(encoding="utf-8-sig").splitlines()[line - 1].lstrip().startswith(
        "if (iteration % 20 == 0)"
    )
    with pytest.raises(ValueError, match="exactly one"):
        active.source_line("class Nothing {}\n")
