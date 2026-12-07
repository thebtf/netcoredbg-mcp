"""Offline checks for the owned active stage of the content diagnostic.

Nothing here launches a peer, a debugger or a target: these are the pure parts of
the stage — the projections that drop volatile identifiers, the notification
windows bound to a change, the refusal/one-sided comparison, and the pinned
debuggee identity.
"""

from __future__ import annotations

import asyncio
import copy
import json
import time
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


@pytest.mark.parametrize("clear_delivery, silent_delivery, observed_path, add_seen, clear_seen, late", [
    (True, False, r"c:\owned\program.cs", True, 1, 0),
    (False, False, r"c:\owned\program.cs", True, 0, 0),
    (True, True, r"c:\owned\program.cs", True, 1, 1),
    (True, False, r"c:\other\program.cs", False, 1, 0),
])
def test_live_breakpoint_subscription_attributes_changes_on_the_receiving_wire(
    clear_delivery, silent_delivery, observed_path, add_seen, clear_seen, late,
):
    uri = active.BREAKPOINTS
    args = {"uri": uri}
    fixture = {"source": r"C:\Owned\Program.cs", "breakpointLine": 19}
    point = {"file": fixture["source"], "line": fixture["breakpointLine"]}

    def read(value):
        return ("resources/read", args, {"result": {"contents": [{"uri": uri, "text": json.dumps(value)}]}})

    rows = {observed_path: [{"line": point["line"]}]}
    calls = {
        "breakpoints-initial": read({}),
        "subscribe-breakpoints": ("resources/subscribe", args, {"result": {}}),
        "breakpoint-added": ("tools/call", {"name": "add_breakpoint", "arguments": point}, {"result": {}}),
        "breakpoints-added": read(rows),
        "breakpoint-cleared": ("tools/call", {"name": "clear_breakpoints"}, {"result": {}}),
        "breakpoints-cleared": read({}),
        "unsubscribe-breakpoints": ("resources/unsubscribe", args, {"result": {}}),
        "drain": ("ping", {}, {"result": {}}),
        "breakpoint-silent": ("tools/call", {"name": "add_breakpoint", "arguments": point}, {"result": {}}),
        "breakpoints-after-unsubscribe": read(rows),
    }
    deliveries = {
        "breakpoints-added": [uri],
        "breakpoint-cleared": [uri if clear_delivery else active.STATE],
        "breakpoints-after-unsubscribe": [uri] if silent_delivery else [],
    }
    frames, _, table = wire(calls, deliveries)
    assert active.live_breakpoint_evidence(frames, table, fixture) == {
        "initiallyEmpty": True, "observedAdded": add_seen, "observedCleared": True,
        "observedAfterUnsubscribe": add_seen, "addDeliveries": 1,
        "clearDeliveries": clear_seen, "deliveriesAfterDrain": late,
    }


CALLS = {
    "start": ("tools/call", {"name": "start_debug"}, {"result": {"structuredContent": {"kind": "start_debug_success"}}}),
    "breakpoint": ("tools/call", {"name": "add_breakpoint"}, {"result": {"structuredContent": {"verified": True}}}),
    "continue": ("tools/call", {"name": "continue_execution"}, {"result": {"structuredContent": {}}}),
    "drain": ("ping", {}, {"result": {}}),
    "unsubscribe-threads": ("resources/unsubscribe", {"uri": "debug://threads"}, {"result": {}}),
    "stop": ("tools/call", {"name": "stop_debug"}, {"result": {"structuredContent": {"kind": "stop_debug_success"}}}),
}


def test_launch_progress_only_credits_the_live_request_and_its_own_token():
    start = ('tools/call', {'name': 'start_debug', '_meta': {'progressToken': 'this-launch'}}, {'result': {}})
    frames, _, calls = wire({'start': start}, {})
    def update(value, token='this-launch'):
        return frame('received', {'method': 'notifications/progress',
                                  'params': {'progressToken': token, 'progress': value, 'total': 100}})
    frames[1:1] = [update(0), update(50, 'other'), update(60), update(50)]
    frames.append(update(100))  # completion already arrived
    feedback = active.launch_feedback(frames, calls['start'])
    assert [row['progress'] for row in feedback['received']] == [0, 60]
    assert feedback['violations'] == [2, 4, 6]


def test_progress_silence_is_not_absence_of_a_launch_request():
    start = ('tools/call', {'name': 'start_debug', '_meta': {'progressToken': 'this-launch'}}, {'result': {}})
    frames, _, calls = wire({'start': start}, {})
    assert active.launch_feedback(frames, calls['start']) == {'received': [], 'violations': []}
    assert active.launch_feedback(frames, None) is None


def test_only_the_requested_builds_real_assembly_line_counts():
    start = ("tools/call", {"name": "start_debug", "arguments": {
        "pre_build": True, "program": "/owned/a/bin/NativePauseApp.dll"}}, {"result": {}})
    frames, _, calls = wire({"start": start}, {})
    def message(path, level="info"):
        return frame("received", {"method": "notifications/message", "params": {
            "level": level, "data": f"  NativePauseApp -> {path}"}})
    expected = start[1]["arguments"]["program"]
    frames.insert(1, message("/owned/b/bin/NativePauseApp.dll"))
    assert not active.build_feedback(frames, calls["start"])["observed"]
    frames.insert(2, message(expected))
    assert active.build_feedback(frames, calls["start"])["observed"]
    frames.insert(3, message(expected, "warning"))
    frames.append(message(expected))
    assert active.build_feedback(frames, calls["start"]) == {
        "assemblyLines": [2], "wrongLevel": [3], "outsideRequest": [5], "observed": False}


def test_owned_build_starts_from_sources_not_a_workstation_assembly(tmp_path):
    sources = Path(__file__).resolve().parents[1]
    left, right = (active.prepare(sources, tmp_path / side) for side in ("wheel", "candidate"))
    assert left["sources"] == right["sources"]
    assert Path(left["buildProject"]).is_file() and Path(right["buildProject"]).is_file()
    assert left["program"] != right["program"]
    assert not Path(left["program"]).exists() and not Path(right["program"]).exists()


def test_prebuild_phase_is_required_for_a_building_launch():
    def sample(values):
        return {"calls": {"start": {"request": {"params": {"arguments": {"pre_build": True}}}}},
                "launchProgress": {"received": [
                    {"progress": n, "total": 100, "message": str(n)} for n in values
                ], "violations": []}}
    build = sample([0, 50, 60, 70, 80, 100])
    assert active.compare_launch_feedback(build, build)["matchesReference"]
    assert not active.compare_launch_feedback(build, sample([0, 60, 70, 80, 100]))["matchesReference"]


def test_launch_feedback_requires_a_complete_delivered_sequence_on_both_peers():
    def record(values):
        return {"launchProgress": {"received": [
            {"progressToken": "owned-console-start", "progress": value, "total": 100,
             "message": message} for value, message in values
        ], "violations": []}}

    phases = [(0, "Starting"), (60, "Initializing"), (70, "Setting breakpoints"),
              (80, "Launching"), (100, "Started")]
    full = record(phases)
    assert active.compare_launch_feedback(full, record(phases))["matchesReference"]
    assert not active.compare_launch_feedback(record([]), record([]))["matchesReference"]
    assert not active.compare_launch_feedback(full, record(phases[:-1]))["candidateComplete"]
    assert not active.compare_launch_feedback(full, record([*phases[:-1], (100, "Stopping")]))["matchesReference"]
    late = record(phases)
    late["launchProgress"]["violations"].append(20)
    assert not active.compare_launch_feedback(full, late)["matchesReference"]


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


def test_a_top_level_error_with_isError_false_is_a_refusal_not_a_success():
    """The Linux native answered start_debug with DEBUG_SESSION_NOT_FOUND and isError false."""
    refused = {
        "error": "DEBUG_SESSION_NOT_FOUND",
        "message": "Error: DEBUG_SESSION_NOT_FOUND",
        "next_actions": ["start_debug", "get_progress"],
        "state": "idle",
    }
    reply = {
        "jsonrpc": "2.0",
        "id": 58,
        "result": {
            "content": [{"type": "text", "text": json.dumps(refused)}],
            "isError": False,
            "resultType": "complete",
            "structuredContent": refused,
        },
    }
    with pytest.raises(ValueError, match="DEBUG_SESSION_NOT_FOUND"):
        active.refusal(active.payload(reply), "start", reply)
    assert active.named_errors(reply, refused) == ["DEBUG_SESSION_NOT_FOUND"]


def test_an_error_named_only_in_the_text_item_is_still_a_refusal():
    refused = {"error": "DEBUG_SESSION_NOT_FOUND", "state": "idle"}
    reply = {
        "jsonrpc": "2.0",
        "id": 9,
        "result": {"content": [{"type": "text", "text": json.dumps(refused)}], "isError": False},
    }
    with pytest.raises(ValueError, match="DEBUG_SESSION_NOT_FOUND"):
        active.refusal({"state": "idle"}, "start", reply)


def test_an_outer_mcp_error_flag_is_a_refusal_even_with_a_clean_payload():
    reply = {"jsonrpc": "2.0", "id": 3, "result": {"content": [{"type": "text", "text": "{}"}], "isError": True}}
    with pytest.raises(ValueError, match="was refused"):
        active.refusal({"state": "idle"}, "start", reply)


def test_a_successful_native_start_is_not_a_refusal():
    reply = {
        "jsonrpc": "2.0",
        "id": 4,
        "result": {
            "content": [{"type": "text", "text": '{"state":"running"}'}],
            "isError": False,
            "structuredContent": {
                "state": "running",
                "message": "Program is RUNNING.",
                "data": {"success": True, "program": "/tmp/NativePauseApp.dll"},
            },
        },
    }
    active.refusal(active.payload(reply), "start", reply)
    assert active.named_errors(reply, active.payload(reply)) == []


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
    assert report["state"]["candidate"]["requirements"]["launched"] is False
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


def complete_side(**over):
    """One peer's record that observed every live fact this stage claims."""
    reads = {
        "state-idle-after": {
            "uri": active.STATE,
            "error": None,
            "facts": active.project_state(
                json.dumps({"state": "idle", "execState": "idle", "currentThreadId": None,
                            "stopReason": None, "threads": [], "debuggeePid": None,
                            "exitCode": None})),
        },
        "threads-live": {
            "uri": active.THREADS,
            "error": None,
            "facts": active.project_threads(threads((11, "Main Thread"))),
        },
        "output-live": {
            "uri": active.OUTPUT,
            "error": None,
            "facts": active.project_output("NATIVE_PAUSE_READY\nNATIVE_PAUSE_HEARTBEAT iteration=20\n"),
        },
    }
    record = {
        "reads": reads,
        "settled": {
            "state-running": "state-running-1",
            "state-breakpoint": "state-breakpoint-1",
            "output-heartbeat": "output-heartbeat-1",
        },
        "calls": {
            "unsubscribe-state": {}, "unsubscribe-output": {}, "unsubscribe-threads": {},
            "drain": {}, "barrier": {},
        },
        "cleanup": {"pid": 3000, "terminated": True, "observed": "the pinned identity is gone",
                    "error": None},
        "deliveries": {"start": [], "breakpoint": ["debug://state"],
                       "continue": ["debug://output", "debug://threads"], "stop": []},
        "error": None,
    }
    record.update(over)
    return record


def test_every_live_fact_is_named_as_a_requirement_not_left_implicit():
    held = active.requirements(complete_side())
    assert set(held) == {
        "launched", "stopped", "liveThreadsNonEmpty", "laterOutput", "unsubscribeBarrier",
        "cleanupTerminated", "postStopStateObserved", "postStopDataValid", "finalBarrier",
    }
    assert all(held.values()), f"an unqualified requirement: {held}"


def test_extra_readiness_polls_are_not_missing_resource_reads():
    early = {"uri": active.OUTPUT, "error": None, "facts": active.project_output("")}
    ready = {"uri": active.OUTPUT, "error": None, "facts": active.project_output(active.READY)}
    left = {"reads": {"output-ready-1": early, "output-ready-2": ready},
            "settled": {"output-ready": "output-ready-2"}}
    right = {"reads": {"output-ready-1": ready}, "settled": {"output-ready": "output-ready-1"}}
    assert active.compare(left, right)["readDifferences"] == []
    left["reads"]["output-ready-1"] = {**early, "error": {"message": "read refused"}}
    assert "output-ready-1" in active.compare(left, right)["readDifferences"]
    left["settled"].clear()
    assert "output-ready-2" in active.compare(left, right)["readsMissing"]


def test_a_completed_active_pair_is_complete():
    report = active.compare(complete_side(), complete_side())
    assert report["complete"] is True
    assert report["unmet"] == {"reference": [], "candidate": []}
    assert report["requirements"]["reference"] == active.requirements(complete_side())


def test_missing_post_stop_reads_cannot_make_a_pair_complete():
    """An empty post-stop read set used to satisfy ``all(...)`` and count as done."""
    thin = complete_side()
    del thin["reads"]["state-idle-after"]
    report = active.compare(complete_side(), thin)
    assert report["complete"] is False
    assert report["unmet"]["candidate"] == ["postStopDataValid", "postStopStateObserved"]
    assert report["state"]["candidate"]["postStop"]["observed"] is False
    assert report["state"]["candidate"]["postStop"]["gone"] is None


def test_a_stopped_session_with_no_live_thread_is_not_evidence_of_live_threads():
    threads_reads = {
        "threads-live": {
            "uri": active.THREADS, "error": None, "facts": active.project_threads(threads()),
        }
    }
    thin = complete_side(reads={**complete_side()["reads"], **threads_reads})
    held = active.requirements(thin)
    assert held["liveThreadsNonEmpty"] is False
    assert active.compare(complete_side(), thin)["complete"] is False


def test_an_uncleaned_pinned_identity_is_not_complete():
    leaked = complete_side(cleanup={"pid": 3000, "terminated": False,
                                    "observed": "the pinned identity was still alive",
                                    "error": None})
    report = active.compare(complete_side(), leaked)
    assert report["complete"] is False
    assert report["unmet"]["candidate"] == ["cleanupTerminated"]


def test_an_unserve_barrier_is_required_for_the_unsubscribe_to_be_trusted():
    no_drain = complete_side(calls={"unsubscribe-state": {}, "barrier": {}})
    assert active.requirements(no_drain)["unsubscribeBarrier"] is False
    assert active.compare(complete_side(), no_drain)["complete"] is False


def test_a_later_output_read_is_required_not_assumed():
    no_advance = complete_side(settled={"state-running": "state-running-1",
                                        "state-breakpoint": "state-breakpoint-1"})
    report = active.compare(complete_side(), no_advance)
    assert report["unmet"]["candidate"] == ["laterOutput"]
    assert report["complete"] is False


def test_the_same_delivered_set_with_different_counts_is_not_a_difference():
    """A peer that reports more intermediate stops delivers the same URI again."""
    many = complete_side(deliveries={
        "start": [], "breakpoint": ["debug://state"],
        "continue": ["debug://output", "debug://output", "debug://threads"], "stop": [],
    })
    report = active.compare(complete_side(), many)
    assert report["deliveryDifferences"] == [], "the delivered set is the claim"
    assert set(report["deliveryCountDifferences"]) == {"continue"}, (
        "a different repeat count is recorded beside the set, not counted as a difference"
    )
    assert report["deliveryCountDifferences"]["continue"]["reference"] == {
        "debug://output": 1, "debug://threads": 1
    }
    assert report["deliveryCountDifferences"]["continue"]["candidate"] == {
        "debug://output": 2, "debug://threads": 1
    }


def test_the_same_delivered_set_in_another_order_is_recorded_separately():
    reordered = complete_side(deliveries={
        "start": [], "breakpoint": ["debug://state"],
        "continue": ["debug://threads", "debug://output"], "stop": [],
    })
    report = active.compare(complete_side(), reordered)
    assert report["deliveryDifferences"] == []
    assert report["deliveryOrderDifferences"] == {
        "continue": {"reference": ["debug://output", "debug://threads"],
                     "candidate": ["debug://threads", "debug://output"]},
    }


def test_a_missing_uri_in_a_change_is_still_a_real_difference():
    short = complete_side(deliveries={
        "start": [], "breakpoint": ["debug://state"], "continue": ["debug://output"], "stop": [],
    })
    report = active.compare(complete_side(), short)
    assert report["deliveryDifferences"] == ["continue"]


def test_delivery_shapes_keep_set_order_and_counts_apart():
    shaped = active.shapes(["debug://output", "debug://state", "debug://output"])
    assert shaped["set"] == ["debug://output", "debug://state"]
    assert shaped["order"] == ["debug://output", "debug://state"]
    assert shaped["counts"] == {"debug://output": 2, "debug://state": 1}


def test_a_pinned_identity_that_is_absent_is_terminated():
    import asyncio

    dead = asyncio.run(active.termination({"pid": 2**31 - 1, "createTime": 1.0, "error": None}))
    assert dead["terminated"] is True, "an absent PID is a terminated identity"


def test_an_unpinned_identity_is_a_gap_not_a_termination():
    import asyncio

    gap = asyncio.run(active.termination({"pid": None, "createTime": None, "error": "no pid"}))
    assert gap["terminated"] is None
    assert "no pid" in gap["error"]


def prepared(program="/scratch/active/bin/Debug/net8.0/NativePauseApp.dll"):
    return {"program": program}


def test_a_pid_outside_the_peers_own_tree_is_never_bound():
    """A PID a reply supplies is not opened or signalled unless the peer owns it."""

    class Peer:
        def children(self, recursive=True):
            return []

    bound = active.bind_identity(
        {"debuggeePid": 3000}, Peer(), prepared(), launched_at=time.time()
    )
    assert bound["error"] and "descendant" in bound["error"]
    assert bound["createTime"] is None, "an unbound pid carries no creation time to check"


def test_a_state_without_an_integer_pid_binds_nothing():
    bound = active.bind_identity({"debuggeePid": None}, object(), prepared(), time.time())
    assert bound["pid"] is None and "integer pid" in bound["error"]


def test_the_fixture_binding_requires_the_staged_program_in_the_command_line():
    staged = prepared()
    assert active.fixture_command(["dotnet", staged["program"]], staged) is True
    assert active.fixture_command(
        ["dotnet", "bin/Debug/net8.0/NativePauseApp.dll"], staged
    ) is True, "a relative reference to the fixture is still the fixture"
    assert active.fixture_command(["C:/Program Files/Other/OtherApp.dll"], staged) is False
    assert active.fixture_command(["dotnet", "exec"], staged) is False
    assert active.fixture_command([], staged) is False


def test_a_process_that_does_not_run_the_fixture_is_not_bound_even_if_it_is_owned():
    """A descendant PID that runs something else is reported, not handed to termination."""
    import psutil

    self_process = psutil.Process()

    class Peer:
        def children(self, recursive=True):
            return [self_process]

    bound = active.bind_identity(
        {"debuggeePid": self_process.pid},
        Peer(),
        prepared("/nonexistent/NativePauseApp.dll"),
        launched_at=self_process.create_time() - 60,
    )
    assert "does not run the staged fixture" in bound["error"]
    assert bound["createTime"] is None, "an unbound pid is never opened again by termination"
    assert bound["observedBirth"] == self_process.create_time()


def test_a_peer_whose_descendants_cannot_be_listed_binds_no_identity():
    import psutil

    class Peer:
        def children(self, recursive=True):
            raise psutil.AccessDenied(pid=1)

    bound = active.bind_identity({"debuggeePid": 4}, Peer(), prepared(), time.time())
    assert "AccessDenied" in bound["error"] and bound["createTime"] is None


def test_a_process_born_before_the_launch_request_is_not_the_launched_target():
    launched = time.time()
    assert active.born_after(launched + 5, launched) is True
    assert active.born_after(launched - 30, launched) is False
    assert active.born_after(None, launched) is False


def test_a_pid_reported_by_a_state_value_is_the_only_pid_considered():
    assert active.candidate_pid({"debuggeePid": 12, "processId": 13}) == 12
    assert active.candidate_pid({"processId": 13}) == 13
    assert active.candidate_pid({"debuggeePid": "12"}) is None
    assert active.candidate_pid({}) is None


def test_the_breakpoint_line_is_the_heartbeat_write_not_the_loop_condition():
    source = Path(__file__).parent / "fixtures/NativePauseApp/Program.cs"
    text = source.read_text(encoding="utf-8-sig")
    lines = text.splitlines()
    line = active.source_line(text)
    chosen = lines[line - 1]
    assert "NATIVE_PAUSE_HEARTBEAT" in chosen and "Console.WriteLine" in chosen
    assert "iteration % 20" not in chosen, "a stop on the condition re-hits before any write"
    above = [row for row in lines[line - 2 :: -1] if row.strip() not in ("", "{", "}")]
    assert "iteration % 20 == 0" in above[0], "the write is guarded by the loop condition"


def test_the_guard_may_span_several_lines_above_the_write():
    text = (
        "class Loop {\n"
        "  void Run() {\n"
        "    if (iteration % 20 == 0)\n"
        "    {\n"
        "\n"
        '      Console.WriteLine($"NATIVE_PAUSE_HEARTBEAT iteration={iteration}");\n'
        "    }\n"
        "  }\n"
        "}\n"
    )
    assert active.source_line(text) == 6


def test_a_heartbeat_write_without_its_guard_is_refused():
    with pytest.raises(ValueError, match="guarded by"):
        active.source_line(
            'class Loop {\n  Console.WriteLine($"NATIVE_PAUSE_HEARTBEAT iteration={iteration}");\n}\n'
        )


def test_a_resume_from_the_chosen_line_reaches_a_write_before_it_rehits():
    """The whole fault: a stop on the guard re-hits before any write, so nothing advances.

    The chosen line must be the heartbeat write itself and the last statement inside
    its guard, so resuming from it completes one write before the breakpoint can hit
    again. A stop on the loop condition satisfies neither.
    """
    source = Path(__file__).parent / "fixtures/NativePauseApp/Program.cs"
    lines = source.read_text(encoding="utf-8-sig").splitlines()
    chosen = active.source_line("\n".join(lines))
    guard = chosen - 2
    assert lines[guard].strip() == "{", "the guard opens a block above the write"
    closing = guard + 1
    while lines[closing].strip() != "}":
        closing += 1
    assert closing == chosen, "no statement follows the write inside its guard"
    assert sum("NATIVE_PAUSE_HEARTBEAT" in row for row in lines) == 1, (
        "the fixture writes a heartbeat from exactly one statement"
    )


def test_the_old_condition_marker_would_not_satisfy_the_resume_property():
    """Naming the guard instead of the write is what stopped every hosted capture."""
    source = Path(__file__).parent / "fixtures/NativePauseApp/Program.cs"
    lines = source.read_text(encoding="utf-8-sig").splitlines()
    guard = [index for index, row in enumerate(lines, 1) if "iteration % 20 == 0" in row][0]
    assert guard != active.source_line("\n".join(lines))
    following = lines[guard].strip()
    assert following == "{", "a stop on the guard lands before the block, not on its write"


def test_the_breakpoint_write_must_appear_exactly_once():
    with pytest.raises(ValueError, match="exactly one"):
        active.source_line("class Nothing {}\n")
    doubled = (
        "if (iteration % 20 == 0)\n"
        'Console.WriteLine($"NATIVE_PAUSE_HEARTBEAT iteration={iteration}");\n'
        'Console.WriteLine($"NATIVE_PAUSE_HEARTBEAT iteration={iteration}");\n'
    )
    with pytest.raises(ValueError, match="exactly one"):
        active.source_line(doubled)


def state_text(state="idle", pid=None, threads=()):
    return json.dumps(
        {
            "state": state,
            "execState": state,
            "currentThreadId": None,
            "stopReason": None,
            "threads": [{"id": value, "name": name} for value, name in threads],
            "debuggeePid": pid,
            "exitCode": None,
        }
    )


class ScriptedWire:
    """A wire that answers resource reads and tool replies from a script.

    It records frames and exchanges the way the real wire does, so ``observe`` can
    be driven without a peer. ``reads`` maps each URI to the answers it will give in
    order; ``replies`` maps a tool name to the payload the peer returns.
    """

    def __init__(self, reads, replies=None):
        self.reads = {uri: list(answers) for uri, answers in reads.items()}
        self.replies = replies or {}
        self.frames, self.exchanges = [], []
        self.process = None
        self._next = 0

    def _exchange(self, method, params, result, is_error=False):
        self._next += 1
        key = self._next
        request = {"jsonrpc": "2.0", "id": key, "method": method, "params": params}
        answer = {"isError": is_error, **result} if is_error else result
        response = {"jsonrpc": "2.0", "id": key, "result": answer}
        for direction, message in (("sent", request), ("received", response)):
            self.frames.append({"direction": direction, "text": json.dumps(message) + "\n"})
        record = {"request": request, "response": response}
        self.exchanges.append(record)
        return record

    async def call(self, method, params):
        if method == "resources/read":
            text = self.reads[params["uri"]].pop(0)
            return self._exchange(
                method, params, {"contents": [{"uri": params["uri"], "text": text}]}
            )
        return self._exchange(method, params, self.replies.get(method, {}))


def test_the_identity_is_bound_before_a_later_step_fails(monkeypatch):
    """A failure after the launch must still leave the stop checkable."""
    wire = ScriptedWire(
        reads={
            active.STATE: [state_text("idle"), state_text("running", pid=3000)],
            active.THREADS: [json.dumps([])],
            active.OUTPUT: ["", ""],
        },
        replies={
            "tools/call": {"structuredContent": {"state": "running"}, "isError": False},
            "resources/subscribe": {},
            "resources/unsubscribe": {},
            "ping": {},
        },
    )
    seen = {}

    def fake_bind(value, peer, staged, launched_at):
        seen.update(value=value, peer=peer, staged=staged, launched_at=launched_at)
        return {"pid": 3000, "createTime": 100.0, "error": None}

    async def fake_termination(identity):
        return {"observed": identity}

    monkeypatch.setattr(active, "bind_identity", fake_bind)
    monkeypatch.setattr(active, "termination", fake_termination)
    monkeypatch.setattr(active, "peer_process", lambda unused: "peer-handle")
    monkeypatch.setattr(active, "SETTLE_ATTEMPTS", 1)
    record = asyncio.run(active.observe(wire, prepared()))

    assert record["identity"]["pid"] == 3000, "the pid was bound while the target was alive"
    assert record["identity"]["from"] == "state-running-1", "bound on the first state read naming it"
    assert seen["launched_at"] is not None, "the binding knows when the launch was written"
    assert seen["peer"] == "peer-handle"
    assert seen["staged"] == prepared()
    assert record["error"], "the scripted wire never reported the fixture's ready line"
    assert record["cleanup"] == {"observed": record["identity"]}, (
        "a failed run still re-observes the bound identity"
    )


def test_an_unbound_pid_is_reported_as_a_gap_by_observe(monkeypatch):
    wire = ScriptedWire(
        reads={
            active.STATE: [state_text("idle"), state_text("running", pid=3000)],
            active.THREADS: [json.dumps([])],
            active.OUTPUT: ["", ""],
        },
        replies={"tools/call": {"structuredContent": {"state": "running"}, "isError": False}},
    )

    async def fake_termination(identity):
        return {"observed": identity}

    monkeypatch.setattr(active, "peer_process", lambda unused: None)
    monkeypatch.setattr(active, "termination", fake_termination)
    monkeypatch.setattr(active, "SETTLE_ATTEMPTS", 1)
    record = asyncio.run(active.observe(wire, prepared()))

    assert record["identity"]["pid"] == 3000
    assert "cannot be bound" in record["identity"]["error"]
    assert record["cleanup"]["observed"]["createTime"] is None


def test_a_launch_refused_with_isError_false_stops_instead_of_polling_idle():
    """Hosted run 47073501764: start_debug answered DEBUG_SESSION_NOT_FOUND with isError false.

    The driver then polled the idle state the peer had reported 60 times and lost
    the genuine error. The refusal is now the recorded error and no poll happens.
    """
    refused = {
        "error": "DEBUG_SESSION_NOT_FOUND",
        "message": "Error: DEBUG_SESSION_NOT_FOUND",
        "next_actions": ["start_debug", "get_progress"],
        "state": "idle",
    }
    wire = ScriptedWire(
        reads={
            active.STATE: [state_text("idle")],
            active.THREADS: [json.dumps([])],
            active.OUTPUT: [""],
        },
        replies={"tools/call": {"structuredContent": refused, "isError": False},
                 "resources/subscribe": {}},
    )
    record = asyncio.run(active.observe(wire, prepared()))

    assert "DEBUG_SESSION_NOT_FOUND" in (record["error"] or ""), (
        "the genuine error is saved instead of being reported as an unmet expectation"
    )
    assert "start was refused" in record["error"]
    assert not [label for label in record["reads"] if label.startswith("state-running")], (
        "a refused launch is never polled as if it were starting"
    )
    assert list(record["reads"]) == ["state-idle", "threads-idle", "output-idle"]
