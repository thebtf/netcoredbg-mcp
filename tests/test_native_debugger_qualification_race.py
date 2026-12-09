import hashlib
import json

import pytest

from . import native_debugger_qualification_controlled as controlled
from . import native_debugger_qualification_race as race
from .test_native_debugger_qualification_controlled import fixture_transcript, reply


def recorded(direction, **message):
    text = json.dumps({"jsonrpc": "2.0", **message}) + "\n"
    raw = text.encode("utf-8")
    return {
        "direction": direction,
        "text": text,
        "bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }


def sent(ident, name, arguments):
    return recorded(
        "sent", id=ident, method="tools/call", params={"name": name, "arguments": arguments}
    )


def received(ident, **body):
    return recorded("received", **reply(ident, **body))


def sample(processes, alive=True):
    return controlled.process_sample(processes, live_now=lambda _pid, _birth: alive)


def seeded(value):
    """Recompute the digest so a forged timeline fails on its content, not its hash."""
    data = json.dumps(value["events"], sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return {"sha256": hashlib.sha256(data.encode()).hexdigest(), "events": value["events"]}


def evidence_fixture(stop="eof", *, early=False, early_value=False,
                     stop_early=False, stdin_notification=False):
    journal = fixture_transcript()
    old = [[101, 1000.5], [102, 1010.5]]
    fresh = [[201, 2000.5], [202, 2010.5]]
    for index, parties in enumerate((old, fresh)):
        segment = controlled.generations(journal)[index]
        births = [row for row in segment if row["kind"] in ("startup", "descendant")]
        for row, (pid, birth) in zip(births, parties, strict=True):
            row["processId"] = pid
            row["processStartTimeUtcTicks"] = controlled.TICKS_AT_UNIX_EPOCH + round(
                birth * 10_000_000
            )
    generations = controlled.generations(journal)
    anchor = controlled.journal_anchor
    host = "/scratch/install/NetCoreDbg.Mcp.Stateless"
    frame = 1
    release_frame = 11
    a = [
        recorded("sent", id=1, method="resources/subscribe", params={"uri": race.STATE}),
        recorded("received", id=1, result={}),
        recorded("received", method="notifications/resources/updated", params={"uri": race.STATE}),
        sent(2, "start_debug", {"program": "/staged/fixture", "stop_at_entry": True}),
        received(2, data={"success": True}),
        sent(3, "get_call_stack", {"levels": 1}),
        received(3, data={"frames": [{"id": frame}]}, state="stopped"),
        sent(4, "evaluate_expression", {"expression": "fixture:hold", "frame_id": frame}),
        sent(5, "restart_debug", {"rebuild": False}),
        sent(6, "get_debug_state", {}),
        received(6, data={}, state="unknown"),
        received(4, error="Evaluation outcome is unknown. Do not retry automatically."),
        received(5, data={"success": True}),
        sent(9, "get_scopes", {"frame_id": frame}),
        recorded(
            "received",
            **reply(9, error="Call get_call_stack for the current stopped context first."),
        ),
        sent(7, "get_call_stack", {"levels": 1}),
        received(7, data={"frames": [{"id": frame}]}, state="stopped"),
        sent(8, "stop_debug", {}),
        recorded("sent", method="notifications/cancelled", params={"requestId": 8}),
    ]
    if early:
        a[10], a[11] = a[11], a[10]
        release_frame += 1
        if early_value:
            a[10] = received(4, data={"result": controlled.VALUE})
    if stdin_notification:
        a.append(recorded("received", method="notifications/resources/updated", params={"uri": race.STATE}))
    close_frame = len(a)
    response = None
    if stop == "refusal":
        response = received(8, error="Stop failed", state="stopped")
    elif stop == "success":
        response = received(8, data={"success": True}, state="idle")
    elif stop == "cancelled":
        response = recorded("received", id=8, error={"code": -32800, "message": "Request cancelled"})
    stop_reply = response is not None
    reply_frame = len(a) if stop_reply else None
    if stop_reply and stop_early:
        a.append(response)
    release = len(a)
    if stop_reply and not stop_early:
        a.append(response)
    b, b_checks = [], {}
    for index, phase in enumerate(("before", "during", "after")):
        read_id, ping_id = 2 * index + 1, 2 * index + 2
        b.extend(
            [
                recorded("sent", id=read_id, method="resources/read", params={"uri": race.STATE}),
                recorded(
                    "received",
                    id=read_id,
                    result={
                        "contents": [{"uri": race.STATE, "text": '{"state":"idle","threads":[]}'}]
                    },
                ),
                recorded("sent", id=ping_id, method="ping", params={}),
                recorded("received", id=ping_id, result={}),
            ]
        )
        b_checks[phase] = {"state": read_id, "ping": ping_id}
    events = [
        controlled.event("b-before", wire={"client": "b", "frame": 3}),
        controlled.event(
            "launch",
            wire={"client": "a", "frame": 4},
            journal=anchor(
                0, generations[0], controlled.only_entry(generations[0], "request", "launch")
            ),
        ),
        controlled.event(
            "old-generation-born",
            journal=anchor(0, generations[0], generations[0][0]),
            processes=sample(old),
        ),
        controlled.event("old-stack-request", wire={"client": "a", "frame": 5}, frame=frame),
        controlled.event("evaluate-held", wire={"client": "a", "frame": 7},
                         journal=anchor(0, generations[0], generations[0][4])),
        controlled.event("b-during", wire={"client": "b", "frame": 7}),
        controlled.event("restart-transition", wire={"client": "a", "frame": 11 if early else 10},
                         requestId=5, state="unknown"),
        controlled.event("evaluate-release", wire={"client": "a", "frame": release_frame}),
        controlled.event("evaluate-written", wire={"client": "a", "frame": release_frame},
                         journal=anchor(0, generations[0], generations[0][6])),
        controlled.event("restart-disconnect-held", wire={"client": "a", "frame": release_frame},
                         journal=anchor(0, generations[0], generations[0][7])),
        controlled.event("restart-release", wire={"client": "a", "frame": release_frame}),
        controlled.event("evaluate-reply", wire={"client": "a", "frame": 10 if early else 11}),
        controlled.event("restart-reply", wire={"client": "a", "frame": 12}),
        controlled.event(
            "fresh-generation-born",
            journal=anchor(1, generations[1], generations[1][0]),
            processes=sample(fresh),
        ),
        controlled.event("old-retired", wire={"client": "a", "frame": 12},
                         processes=sample(old, alive=False)),
        controlled.event("fresh-stack-request", wire={"client": "a", "frame": 15}, frame=frame),
        controlled.event("stop-request", wire={"client": "a", "frame": 17}, requestId=8),
        controlled.event("stop-disconnect-held", wire={"client": "a", "frame": 17},
                         journal=anchor(1, generations[1], generations[1][5])),
        controlled.event("stop-cancelled", wire={"client": "a", "frame": 18}, requestId=8),
        controlled.event("stdin-close", wire={"client": "a", "frame": close_frame}),
        controlled.event(
            "held-through-eof",
            wire={"client": "a", "frame": close_frame},
            processes=sample(fresh),
        ),
        controlled.event("stop-release", wire={"client": "a", "frame": release}),
        controlled.event("receiver-eof", wire={"client": "a", "frame": len(a)},
                         replied=[8] if stop_reply else [], unknown=[] if stop_reply else [8]),
        controlled.event("receiver-exit", exit_code=0),
    ]
    if stop_reply:
        neighbor = "stop-release" if stop_early else "receiver-eof"
        index = next(i for i, row in enumerate(events) if row["event"] == neighbor)
        events.insert(
            index, controlled.event(
                "stop-reply",
                wire={"client": "a", "frame": reply_frame},
                requestId=8,
                processes=sample(fresh, alive=stop_early),
                kind=stop,
            )
        )
    events.extend(
        [
            controlled.event("owner-retired", wire={"client": "a", "frame": len(a)}, exitCode=0),
            controlled.event("b-after", wire={"client": "b", "frame": 11}),
        ]
    )
    if early:
        reply_at = next(index for index, row in enumerate(events) if row["event"] == "evaluate-reply")
        transition_at = next(index for index, row in enumerate(events) if row["event"] == "restart-transition")
        events.insert(transition_at, events.pop(reply_at))
    timeline = controlled.timeline_value(controlled.ordered(events))
    report = {
        "endpoint": "/mux/control.sock",
        "processes": [
            {"role": role, "pid": process[0], "birth": process[1]}
            for role, process in (
                ("upstream", old[0]),
                ("upstream", old[1]),
                ("upstream", fresh[0]),
                ("upstream", fresh[1]),
            )
        ],
        "owners": {client: {"endpoint": f"/mux/{client}.sock"} for client in "ab"},
        "originalLogs": {
            "control": "/mux/control.sock",
            "daemon": "daemon started, control socket: /mux/control.sock",
            "shims": {
                client: f"step=daemon_spawn status=ok ipc=/mux/{client}.sock" for client in "ab"
            },
        },
        "cleanup": {
            "confirmed": True,
            "forced": [],
            "alive": [],
            "unknown": [],
            "receiverEof": {"a": None, "b": None},
            "shims": dict.fromkeys("ab", {"exit_code": 0, "natural": True, "eof": True}),
        },
        "journey": {
            "upstreams": [
                {"pid": pid, "birth": 1000 + pid, "command": [host, "--legacy-compat"]}
                for pid in (1, 2)
            ],
            "old": {"processes": old, "frame": frame, "retired": True},
            "fresh": {"processes": fresh, "frame": frame, "retired": True},
            "evaluation": {"requestId": 4, "releaseFrameCount": release_frame, "kind": "uncertain"},
            "subscriptionId": 1,
            "restart": {"requestId": 5},
            "stale": reply(9, error="Call get_call_stack for the current stopped context first."),
            "stop": {
                "requestId": 8,
                "releaseFrameCount": release,
                "stdinClosedBeforeRelease": True,
                "receiverEof": True,
                "replySample": (
                    {
                        "frame": reply_frame,
                        "releaseSent": not stop_early,
                        "adapterGone": not stop_early,
                        "childGone": not stop_early,
                    }
                    if stop_reply
                    else None
                ),
                "kind": stop if stop_reply else "eof-without-reply",
                "shimExitCode": 0,
            },
            "b": b_checks,
            "sequences": {"evaluate": 6, "restartDisconnect": 7, "stopDisconnect": 7},
            "timeline": timeline,
            "witnessed": [
                {"role": role, "pid": process[0], "birth": process[1]}
                for role, process in (
                    ("old-adapter", old[0]),
                    ("old-child", old[1]),
                    ("fresh-adapter", fresh[0]),
                    ("fresh-child", fresh[1]),
                    ("shim-a", [301, 3000.5]),
                    ("shim-b", [302, 3010.5]),
                )
            ],
        },
    }
    origin = {"card": "NCD-007", "platform": "linux-x64", "candidateEntry": host}
    return (
        report,
        {"endpoint": report["endpoint"], "clients": {"a": a, "b": b}},
        journal,
        origin,
        timeline,
    )


def test_cached_early_uncertainty_is_accepted_but_an_early_value_is_not():
    result = race.replay_originals(*evidence_fixture(early=True))
    assert result["evaluation"]["kind"] == "uncertain"
    with pytest.raises(ValueError, match="value before release"):
        race.replay_originals(*evidence_fixture(early=True, early_value=True))


@pytest.mark.parametrize("envelope", ["mirrored", "text-only", "conflicting"])
def test_original_cancellation_and_eof_without_reply_remain_unknown(envelope):
    report, wires, journal, origin, timeline = evidence_fixture()
    frames = wires["clients"]["a"]
    for index, frame in enumerate(frames):
        message = json.loads(frame["text"])
        logical = message.get("result", {}).get("structuredContent")
        if logical is None or envelope == "mirrored":
            continue
        if envelope == "conflicting" and message.get("id") != 3:
            continue
        result = message["result"]
        if envelope == "text-only":
            del result["structuredContent"]
        else:
            logical = {**logical, "state": "idle"}
        result["content"] = [{"type": "text", "text": json.dumps(logical)}]
        frames[index] = recorded(frame["direction"], **message)
        if message.get("id") == report["journey"]["stale"]["id"]:
            report["journey"]["stale"] = message
    if envelope == "conflicting":
        with pytest.raises(ValueError, match="text mirror and the structured content disagree"):
            race.replay_originals(report, wires, journal, origin, timeline)
        return
    result = race.replay_originals(report, wires, journal, origin, timeline)
    assert result["evaluation"]["kind"] == "uncertain"
    assert result["stop"]["kind"] == "eof-without-reply"


@pytest.mark.parametrize(
    "defect",
    [
        "wrong-cancel",
        "foreign-host",
        "repeat-evaluate",
        "forged-stop",
        "altered-wire",
        "leaked-update",
    ],
)
def test_original_controlled_evidence_rejects_missing_or_changed_effects(defect):
    report, wires, journal, origin, timeline = evidence_fixture()
    a = wires["clients"]["a"]
    if defect == "wrong-cancel":
        a[18] = recorded("sent", method="notifications/cancelled", params={"requestId": 3})
    elif defect == "foreign-host":
        report["journey"]["upstreams"][0]["command"][0] = "/shadow/NetCoreDbg.Mcp.Stateless"
    elif defect == "repeat-evaluate":
        a.append(a[7])
    elif defect == "forged-stop":
        report["journey"]["stop"]["kind"] = "success"
    elif defect == "leaked-update":
        wires["clients"]["b"].append(a[2])
    else:
        a[8]["text"] += " "
    with pytest.raises(ValueError):
        race.replay_originals(report, wires, journal, origin, timeline)


def test_a_generic_stop_failure_is_rejected_rather_than_credited():
    report, wires, journal, origin, timeline = evidence_fixture(stop="refusal")
    with pytest.raises(ValueError, match="not a terminal success or cancellation"):
        race.replay_originals(report, wires, journal, origin, timeline)


def test_a_confirmed_terminal_stop_success_is_accepted():
    report, wires, journal, origin, timeline = evidence_fixture(stop="success")
    result = race.replay_originals(report, wires, journal, origin, timeline)
    assert result["stop"]["kind"] == "success"


def test_a_recognized_cancellation_is_accepted():
    report, wires, journal, origin, timeline = evidence_fixture(stop="cancelled")
    result = race.replay_originals(report, wires, journal, origin, timeline)
    assert result["stop"]["kind"] == "cancelled"


def test_stop_cancellation_before_release_keeps_its_original_timing():
    result = race.replay_originals(*evidence_fixture(stop="cancelled", stop_early=True))
    assert result["stop"]["kind"] == "cancelled"
    assert result["stop"]["replySample"]["releaseSent"] is False


def test_stop_success_before_release_is_rejected():
    with pytest.raises(ValueError, match="Stop claimed success before release"):
        race.replay_originals(*evidence_fixture(stop="success", stop_early=True))


def test_a_notification_during_stdin_close_does_not_invalidate_eof():
    result = race.replay_originals(*evidence_fixture(stdin_notification=True))
    assert result["stop"]["kind"] == "eof-without-reply"


@pytest.mark.parametrize("phase", ["during", "after"])
def test_b_cannot_reuse_an_earlier_ping_as_a_later_observation(phase):
    report, wires, journal, origin, timeline = evidence_fixture()
    event = next(row for row in timeline["events"] if row["event"] == f"b-{phase}")
    event["wire"]["frame"] = 3
    forged = seeded(timeline)
    report["journey"]["timeline"] = forged
    with pytest.raises(ValueError, match="B ping"):
        race.replay_originals(report, wires, journal, origin, forged)


def test_evaluate_reply_cannot_contain_both_result_and_error():
    report, wires, journal, origin, timeline = evidence_fixture()
    a = wires["clients"]["a"]
    message = json.loads(a[11]["text"])
    a[11] = recorded("received", **message, error={"code": -32603, "message": "conflict"})
    with pytest.raises(ValueError, match="exactly one outcome"):
        race.replay_originals(report, wires, journal, origin, timeline)


def test_stale_frame_must_be_refused_before_the_fresh_stack_request():
    report, wires, journal, origin, timeline = evidence_fixture()
    a = wires["clients"]["a"]
    a[13:17] = a[15:17] + a[13:15]
    event = next(row for row in timeline["events"] if row["event"] == "fresh-stack-request")
    event["wire"]["frame"] = 13
    forged = seeded(timeline)
    report["journey"]["timeline"] = forged
    with pytest.raises(ValueError, match="operations are out of order"):
        race.replay_originals(report, wires, journal, origin, forged)


def test_a_missing_timeline_is_rejected():
    report, wires, journal, origin, _ = evidence_fixture()
    with pytest.raises(ValueError, match="differs from the journey"):
        race.replay_originals(report, wires, journal, origin, None)
    report["journey"].pop("timeline")
    with pytest.raises(ValueError, match="timeline envelope"):
        race.replay_originals(report, wires, journal, origin, None)


@pytest.mark.parametrize(
    ("defect", "message"),
    [
        ("reorder", "causal order"),
        ("drop", "omits"),
        ("release-frame", "release mark"),
        ("other-wire", "wire locator"),
        ("same-journal", "journal record"),
    ],
)
def test_a_forged_or_misplaced_timeline_is_rejected(defect, message):
    report, wires, journal, origin, timeline = evidence_fixture()
    events = timeline["events"]
    if defect == "reorder":
        held = next(row for row in events if row["event"] == "held-through-eof")
        cancelled = next(row for row in events if row["event"] == "stop-cancelled")
        held_at, cancel_at = events.index(held), events.index(cancelled)
        events[held_at], events[cancel_at] = cancelled, held
        for index, row in enumerate(events, start=1):
            row["order"] = index
    elif defect == "drop":
        events[:] = [row for row in events if row["event"] != "held-through-eof"]
        for index, row in enumerate(events, start=1):
            row["order"] = index
    elif defect == "release-frame":
        next(row for row in events if row["event"] == "evaluate-release")["wire"] = {
            "client": "a",
            "frame": 12,
        }
    elif defect == "other-wire":
        next(row for row in events if row["event"] == "old-stack-request")["wire"] = {
            "client": "c",
            "frame": 5,
        }
    else:
        next(row for row in events if row["event"] == "stop-disconnect-held")["journal"] = {
            **next(row for row in events if row["event"] == "stop-disconnect-held")["journal"],
            "sequence": 6,
        }
    forged = seeded(timeline)
    report["journey"]["timeline"] = forged
    with pytest.raises(ValueError, match=message):
        race.replay_originals(report, wires, journal, origin, forged)


def test_a_timeline_that_disagrees_with_its_own_journey_is_rejected():
    report, wires, journal, origin, timeline = evidence_fixture()
    forged = seeded({"events": timeline["events"][:-1]})
    with pytest.raises(ValueError, match="differs from the journey"):
        race.replay_originals(report, wires, journal, origin, forged)
