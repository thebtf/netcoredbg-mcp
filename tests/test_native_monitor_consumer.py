import asyncio
import io
import json
from types import SimpleNamespace
from pathlib import Path

import pytest

from . import native_monitor_consumer as observer
from .native_window_discovery_consumer import Call, ObservationError

CATALOG = Path(observer.__file__).resolve().parent / "fixtures/installed_python_0.23.17/catalog.json"
COVERED = ("ui_diff", "ui_events", "ui_monitor_events", "ui_monitor_poll", "ui_monitor_start",
           "ui_monitor_wait", "ui_snapshot")


def answer(name, data, *, outer_error=False, arguments=None):
    return Call(
        name, arguments or {}, {}, {"result": {"structuredContent": {"data": data}, "isError": outer_error}}
    )


def changed(identifier, before, after, field="enabled"):
    return {
        "kind": "changed",
        "element_id": identifier,
        "changes": {field: {"before": before, "after": after}},
    }


def monitor(**overrides):
    body = {
        "status": "PASS",
        "monitor_id": "monitor",
        "source": "polling",
        "events": [],
        "event_count": 0,
        "retained_event_count": 4,
        "cursor": 4,
        "next_cursor": 4,
        "oldest_cursor": 1,
        "dropped_count": 0,
        "stale_cursor": False,
        "evidence_refs": [
            {
                "kind": "ui_monitor",
                "ref": "ui_monitor:monitor",
                "summary": "events=0 dropped=0",
            }
        ],
    }
    body.update(overrides)
    return body


def frozen_properties(name):
    catalog = json.loads(CATALOG.read_text(encoding="utf-8"))
    return tuple(catalog["catalog"]["tools"][name]["inputSchema"]["properties"])


@pytest.mark.parametrize("name", COVERED)
def test_every_frozen_property_of_a_covered_tool_has_a_profile(name):
    assert observer.KEYS[name] == frozen_properties(name)


def test_the_profile_table_covers_exactly_the_released_evidence_tools():
    assert set(observer.KEYS) == set(COVERED)
    assert set(observer.KEYS) == set(observer.TOOLS) | {"ui_snapshot", "ui_diff"}
    total = sum(len(properties) for properties in observer.KEYS.values())
    assert total == 36


def test_a_profile_is_bound_to_a_call_that_really_carried_the_property():
    calls = [
        answer("ui_monitor_poll", monitor(), arguments={"monitor_id": "a", "after_cursor": 0}),
        answer("ui_monitor_poll", monitor(), arguments={"monitor_id": "b"}),
    ]
    rows = observer.rows_for("ui_monitor_poll", calls, "polled")
    assert set(rows) == {
        "tool:ui_monitor_poll",
        "tool:ui_monitor_poll/after_cursor",
        "tool:ui_monitor_poll/monitor_id",
    }
    assert len(rows["tool:ui_monitor_poll"]["calls"]) == 2
    assert rows["tool:ui_monitor_poll/after_cursor"]["facts"]["argument"] == {"after_cursor": 0}
    assert rows["tool:ui_monitor_poll/after_cursor"]["calls"] == [calls[0]]


def test_a_frozen_property_no_call_exercised_refuses_the_record():
    partial = [answer("ui_monitor_poll", monitor(), arguments={"monitor_id": "a"})]
    with pytest.raises(ObservationError, match="after_cursor"):
        observer.rows_for("ui_monitor_poll", partial, "polled")
    with pytest.raises(ObservationError, match="never called"):
        observer.rows_for("ui_monitor_poll", [], "polled")


@pytest.mark.asyncio
@pytest.mark.parametrize("ack_position", (None, 0, 1, 2))
async def test_recovery_never_depends_on_when_or_whether_a_cancel_reply_arrives(ack_position):
    from .native_replacement_probe import RecordingWire

    class Writer(io.BytesIO):
        async def drain(self):
            await asyncio.sleep(0)

    reader = asyncio.StreamReader()
    writer = Writer()
    wire = RecordingWire(SimpleNamespace(stdin=writer, stdout=reader))
    ack = {"jsonrpc": "2.0", "id": 1, "error": {"code": 0, "message": "Request cancelled"}}
    replies = [{"jsonrpc": "2.0", "id": key, "result": {"structuredContent": {"data": monitor()}}}
               for key in (2, 4, 5)]
    replies.insert(1, {"jsonrpc": "2.0", "id": 3, "result": {"structuredContent": {"data":
        {"status": "PASS", "elements": [{"element_id": observer.KEPT, "enabled": True}]}}}})
    if ack_position is not None:
        replies.insert(ack_position + 2, ack)
    replies.append({"jsonrpc": "2.0", "id": 6, "result": {}})
    reader.feed_data(b"".join(json.dumps(msg).encode() + b"\n" for msg in replies))
    reader.feed_eof()
    before, history, poll = await observer.cancelled_wait(wire)
    assert (before.request["id"], history.request["id"], poll.request["id"]) == (2, 4, 5)
    assert await wire.request("tools/list", {}) == {}
    received = [json.loads(frame["text"]) for frame in wire.frames if frame["direction"] == "received"]
    assert received == replies
    assert json.loads(writer.getvalue().splitlines()[3])["params"]["requestId"] == 1


@pytest.mark.asyncio
async def test_retained_history_distinguishes_defaults_from_explicit_wait():
    from .native_replacement_probe import RecordingWire

    class Writer(io.BytesIO):
        async def drain(self):
            pass

    reader = asyncio.StreamReader()
    writer = Writer()
    wire = RecordingWire(SimpleNamespace(stdin=writer, stdout=reader))
    monitor_id = {"monitor_id": "monitor"}
    requests = [
        ("ui_monitor_poll", monitor_id), ("ui_monitor_events", monitor_id), ("ui_monitor_wait", monitor_id),
        ("ui_monitor_wait", {**monitor_id, "after_cursor": 0, "timeout_ms": 600, "poll_interval_ms": 50}),
    ]
    replies = [
        {"jsonrpc": "2.0", "id": request_id, "result": {"structuredContent": {"data": monitor()}}}
        for request_id in range(1, len(requests) + 1)
    ]
    reader.feed_data(b"".join(json.dumps(reply).encode() + b"\n" for reply in replies))
    reader.feed_eof()

    calls = await observer.read_retained_history(wire)

    assert [
        {"request": json.loads(line), "response": call.response}
        for line, call in zip(writer.getvalue().splitlines(), calls, strict=True)
    ] == [
        {
            "request": {
                "jsonrpc": "2.0", "id": reply["id"], "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            },
            "response": reply,
        }
        for (tool, arguments), reply in zip(requests, replies, strict=True)
    ]


def test_shutdown_retains_only_one_late_response_to_the_abandoned_request():
    from .native_replacement_probe import RecordingWire
    wire = RecordingWire(None)
    wire._abandoned[8] = False
    def line(key):
        return json.dumps({"jsonrpc": "2.0", "id": key, "error": {"code": 0, "message": "Request cancelled"}}).encode() + b"\n"
    for malformed in (line(9), b"not JSON\n", b'{}\n', line(8).rstrip()):
        with pytest.raises(ValueError):
            wire.accept_tail(malformed)
    assert not wire.frames
    wire.accept_tail(line(8))
    assert wire.frames[-1]["text"].encode() == line(8) and wire.frames[-1]["monotonicNs"] > 0
    with pytest.raises(ValueError, match="duplicate"):
        wire.accept_tail(line(8))


@pytest.mark.parametrize("options", ({}, {"fields": None}, {"fields": []}))
@pytest.mark.parametrize("tool", ("ui_events", "ui_monitor_start"))
def test_released_start_defaults_require_the_actual_three_fields(options, tool):
    from .native_monitor_receipt import _start
    args = {"action": "start", "buffer_id": "s"} if tool == "ui_events" else {"monitor_id": "s"}
    body = dict(status="PASS", source="polling", buffer_id="s", fields=["focus", "selection", "text"],
                event_count=0, dropped_count=0, cursor=0, next_cursor=0, oldest_cursor=1, stale_cursor=False)
    if tool == "ui_monitor_start":
        body.update(monitor_id="s", baseline_count=1)
    assert _start(answer(tool, body, arguments={**args, **options}))["fields"] == body["fields"]
    with pytest.raises(ValueError, match="baseline"):
        _start(answer(tool, {**body, "fields": []}, arguments={**args, **options}))


def test_every_selector_start_names_a_frozen_property_and_the_mutable_control():
    released = observer.KEYS
    starts = [("ui_events", item) for _, item in observer.BUFFER_STARTS] + [
        ("ui_monitor_start", item) for _, item in observer.MONITOR_STARTS]
    for name, arguments in starts:
        assert set(arguments) <= set(released[name])
        assert arguments["fields"] == observer.FIELDS
    selectors = {k for _, args in starts for k in args} - {"buffer_id", "monitor_id", "fields", "action"}
    assert selectors == {"automation_id", "name", "control_type", "xpath", "root_id", "max_events"}
    names = [args.get("monitor_id") or args["buffer_id"] for _, args in starts]
    assert len(set(names)) == len(names) == 12


def test_the_selector_xpath_is_a_real_automation_id_predicate():
    assert observer.XPATH == f"//*[@AutomationId='{observer.CHANGED}']"
    assert observer.CONTROL_TYPE == "Button"


def test_a_changed_event_must_carry_the_reported_field_pair():
    body = {"events": [changed(observer.CHANGED, True, False)]}
    assert observer.event_shapes(body, kind="page") == [f"{observer.CHANGED}:enabled"]
    with pytest.raises(ObservationError, match="leaky"):
        observer.event_shapes({"events": [{**changed("x", 1, 2), "sequence": 1}]}, kind="page")
    with pytest.raises(ObservationError, match="malformed changed"):
        observer.event_shapes({"events": [{"kind": "changed", "element_id": "x", "changes": {}}]}, kind="page")
    with pytest.raises(ObservationError, match="malformed"):
        observer.event_shapes({"events": [{"kind": "added"}]}, kind="page")


def test_added_and_removed_events_name_their_element():
    body = {
        "events": [
            {"kind": "added", "element": {"element_id": observer.ADDED, "enabled": True}},
            {"kind": "removed", "element": {"element_id": observer.ADDED, "enabled": True}},
        ]
    }
    assert observer.event_shapes(body, kind="forward") == [
        f"added:{observer.ADDED}",
        f"removed:{observer.ADDED}",
    ]


def test_a_monitor_envelope_must_match_every_cursor_and_counter():
    observer.monitor_body(
        monitor(), monitor="monitor", cursor=4, event_count=0, oldest=1, next_cursor=4,
        stale=False, dropped=0, retained=4,
    )
    with pytest.raises(ObservationError, match="wrong monitor envelope"):
        observer.monitor_body(
            monitor(stale_cursor=True), monitor="monitor", cursor=4, event_count=0, oldest=1,
            next_cursor=4, stale=False, dropped=0, retained=4,
        )
    with pytest.raises(ObservationError, match="wrong monitor envelope"):
        observer.monitor_body(
            monitor(retained_event_count=2), monitor="monitor", cursor=4, event_count=0,
            oldest=1, next_cursor=4, stale=False, dropped=0, retained=4,
        )
    with pytest.raises(ObservationError, match="wrong monitor evidence"):
        observer.monitor_body(
            monitor(evidence_refs=[]), monitor="monitor", cursor=4, event_count=0, oldest=1,
            next_cursor=4, stale=False, dropped=0, retained=4,
        )


def test_a_start_envelope_is_quiet_and_the_flow_envelope_names_its_evidence():
    plain = {"status": "PASS", "buffer_id": "flow", "source": "polling", "fields": observer.FIELDS,
             "event_count": 0, "dropped_count": 0, "cursor": 0, "next_cursor": 0,
             "oldest_cursor": 1, "stale_cursor": False}
    observer.start_body(plain, identifier="flow")
    monitor_start = dict(plain, monitor_id="flow", baseline_count=3)
    observer.start_body(monitor_start, identifier="flow", baseline_count=3)
    for wrong, expected in ((plain, 3), (monitor_start, None), (dict(plain, baseline_count=0), None),
                            (dict(monitor_start, baseline_count=1), 3),
                            (dict(monitor_start, buffer_id="other"), 3), (dict(plain, event_count=1), None)):
        with pytest.raises(ObservationError, match="wrong start envelope"):
            observer.start_body(wrong, identifier="flow", baseline_count=expected)

    flow = {
        "status": "PASS",
        "buffer_id": "flow",
        "source": "polling",
        "event_count": 2,
        "dropped_count": 0,
        "evidence_refs": [
            {"kind": "ui_events", "ref": "ui_events:flow", "summary": "events=2 dropped=0"}
        ],
    }
    observer.flow_body(flow, buffer="flow", event_count=2, dropped=0)
    with pytest.raises(ObservationError, match="wrong buffer evidence"):
        observer.flow_body(
            {**flow, "evidence_refs": [{"kind": "ui_monitor", "ref": "ui_monitor:flow", "summary": "events=2 dropped=0"}]},
            buffer="flow",
            event_count=2,
            dropped=0,
        )


def test_an_outer_transport_error_is_never_a_pass_or_a_refusal():
    body = {"status": "PASS"}
    with pytest.raises(ObservationError):
        observer.checked(answer("ui_monitor_poll", body, outer_error=True), "PASS")
    with pytest.raises(ObservationError):
        observer.refusal(answer("ui_monitor_poll", {"status": "FAIL", "reason": "event buffer not found"}, outer_error=True), "event buffer not found")
    with pytest.raises(ObservationError, match="refused with"):
        observer.refusal(answer("ui_monitor_poll", {"status": "FAIL", "reason": "event buffer not found"}), "snapshot not found")
