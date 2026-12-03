"""Exercise the five released polling event tools on one owned WPF fixture.

:func:`journey` runs beside :mod:`tests.native_snapshot_consumer` on the same peer, window,
launch and raw wire: it only adds the event calls. Every buffer repeats one selector through
the owned ``ui_query`` route, so a positive event is a property the receiver really changed,
not a fabricated one.

Two shapes are proved in a single process:

* ``primary`` — two buffers started from the same fixture window. ``flow`` uses
  ``ui_events`` start/read/stop; ``monitor`` uses ``ui_monitor_start``/``poll``/``wait``/
  ``events``. ``snapshot-change`` then ``snapshot-restore`` gives a forward and a reverse
  transition of the same control; a one-event page on the ``SnapshotChanged`` selector keeps
  one related control in the page so the cursor can go stale honestly.
* ``fallback`` — the released BLOCKED start and the missing-buffer answers, with no bridge.

No peer is accepted as an external target: the fixture must publish its own pid and the peer
must name it as the debuggee, exactly as the snapshot journey requires.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from .native_window_discovery_consumer import (
    Call,
    Recorder,
    call,
    read_observation,
    require,
    state,
    witness_log,
)

TOOLS = (
    "ui_events",
    "ui_monitor_events",
    "ui_monitor_poll",
    "ui_monitor_start",
    "ui_monitor_wait",
)
ROOT = "SnapshotGroup"
CHANGED = "SnapshotChanged"
KEPT = "SnapshotKept"
ADDED = "SnapshotAdded"
FIELDS = ["enabled"]
#: The frozen <c>inputSchema.properties</c> of every tool this journey covers, in the
#: pinned catalog's own order. A pure test reads the same catalog file and requires this
#: table to match it exactly, so a missing or invented profile cannot pass silently.
KEYS = {
    "ui_diff": ("after", "before", "fields"),
    "ui_events": ("action", "automation_id", "buffer_id", "control_type", "fields",
                  "max_events", "name", "root_id", "xpath"),
    "ui_monitor_events": ("after_cursor", "monitor_id"),
    "ui_monitor_poll": ("after_cursor", "monitor_id"),
    "ui_monitor_start": ("automation_id", "control_type", "fields", "max_events",
                         "monitor_id", "name", "root_id", "xpath"),
    "ui_monitor_wait": ("after_cursor", "monitor_id", "poll_interval_ms", "timeout_ms"),
    "ui_snapshot": ("automation_id", "control_type", "fields", "max_results", "name",
                    "root_id", "snapshot", "xpath"),
}
#: One named page on the changed selector: the diff then needs only that one control.
PAGE = 1
#: Long enough that only a cancel can end this wait before the journey does.
CANCELLED_WAIT_MS = 30_000
#: The control type and XPath the fixture scene really exposes for the named control.
CONTROL_TYPE = "Button"
XPATH = f"//*[@AutomationId='{CHANGED}']"
#: Every selector start, so each frozen selector property of both start tools has a call.
SELECTOR_STARTS = (
    ("ui_monitor_start", {"monitor_id": "mon-id", "fields": FIELDS, "automation_id": CHANGED}),
    ("ui_monitor_start", {"monitor_id": "mon-name", "fields": FIELDS, "name": CHANGED,
                          "max_events": PAGE}),
    ("ui_monitor_start", {"monitor_id": "mon-type", "fields": FIELDS, "control_type": CONTROL_TYPE,
                           "name": CHANGED, "root_id": ROOT}),
    ("ui_monitor_start", {"monitor_id": "mon-xpath", "fields": FIELDS, "xpath": XPATH}),
    ("ui_events", {"action": "start", "buffer_id": "ev-id", "fields": FIELDS,
                   "automation_id": CHANGED, "max_events": PAGE}),
    ("ui_events", {"action": "start", "buffer_id": "ev-name", "fields": FIELDS, "name": CHANGED}),
    ("ui_events", {"action": "start", "buffer_id": "ev-type", "fields": FIELDS,
                   "control_type": CONTROL_TYPE, "name": CHANGED, "root_id": ROOT}),
    ("ui_events", {"action": "start", "buffer_id": "ev-xpath", "fields": FIELDS, "xpath": XPATH}),
)


class EventOracle:
    """The snapshot scene's own channel, restricted to the actions this journey sends."""

    commands = ("snapshot-sample", "snapshot-change", "snapshot-restore")

    def __init__(self, directory: Path):
        self.directory = directory

    def send(self, action: str) -> int:
        require(action in self.commands, f"refusing to send unknown action {action!r}")
        sequence = self._next_sequence()
        payload = ('{"seq": %d, "action": "%s"}' % (sequence, action)).encode("utf-8")
        staging = self.directory / "command.tmp"
        staging.write_bytes(payload)
        staging.replace(self.directory / "command.json")
        return sequence

    def _next_sequence(self) -> int:
        raw = read_observation(self.directory)
        current = raw.get("seq") if isinstance(raw, dict) else None
        require(type(current) is int and current >= 0, "the fixture published no valid sequence")
        return current + 1

    async def observe(self, action: str, next_request: int):
        sequence = self.send(action)
        async with asyncio.timeout(25):
            while True:
                raw = read_observation(self.directory)
                if isinstance(raw, dict) and raw.get("seq") == sequence:
                    require(
                        not any(item.get("seq") == sequence for item in raw.get("rejections", [])),
                        f"the fixture refused {action}",
                    )
                    fixture = state(raw, required=("main",))
                    values = raw.get("snapshotControls")
                    require(
                        isinstance(values, dict)
                        and bool(values)
                        and all(type(value) is bool for value in values.values()),
                        "the owned fixture did not report its control states",
                    )
                    witness_log(self.directory, action, raw, next_request=next_request)
                    return fixture, values
                await asyncio.sleep(0.08)


def checked(result: Call, status: str) -> dict:
    require(
        result.response.get("result", {}).get("isError") is not True
        and result.error is None
        and result.body.get("status") == status,
        f"{result.name} returned {result.envelope}, expected {status}",
    )
    return result.body


def refusal(result: Call, reason: str) -> dict:
    body = checked(result, "FAIL")
    require(body.get("reason") == reason, f"{result.name} refused with {body.get('reason')!r}")
    return body


def event_shapes(body: dict, *, kind: str) -> list[str]:
    """Every retained event and the changed fields it claims, in reported order."""
    events = body.get("events")
    require(isinstance(events, list), f"{kind}: no event list: {body}")
    shapes = []
    for event in events:
        require(isinstance(event, dict) and "sequence" not in event, f"{kind}: leaky event {event!r}")
        if event.get("kind") == "changed":
            element_id = event.get("element_id")
            changes = event.get("changes")
            require(
                set(event) == {"kind", "element_id", "changes"}
                and type(element_id) is str
                and isinstance(changes, dict)
                and bool(changes),
                f"{kind}: malformed changed event {event!r}",
            )
            shapes.append(f"{element_id}:" + ",".join(sorted(changes)))
        else:
            element = event.get("element")
            require(
                event.get("kind") in {"added", "removed"}
                and isinstance(element, dict)
                and "element_id" in element,
                f"{kind}: malformed {event.get('kind')!r} event {event!r}",
            )
            shapes.append(f"{event['kind']}:{element['element_id']}")
    return shapes


def monitor_body(body: dict, *, monitor: str, cursor: int, event_count: int, oldest: int,
                 next_cursor: int, stale: bool, dropped: int, retained: int) -> None:
    require(
        body.get("status") == "PASS"
        and body.get("monitor_id") == monitor
        and body.get("source") == "polling"
        and body.get("cursor") == cursor
        and body.get("event_count") == event_count
        and body.get("retained_event_count") == retained
        and body.get("oldest_cursor") == oldest
        and body.get("next_cursor") == next_cursor
        and body.get("stale_cursor") is stale
        and body.get("dropped_count") == dropped,
        f"{monitor}: wrong monitor envelope: {body}",
    )
    refs = body.get("evidence_refs")
    require(
        isinstance(refs, list)
        and len(refs) == 1
        and refs[0].get("kind") == "ui_monitor"
        and refs[0].get("ref") == "ui_monitor:" + monitor
        and refs[0].get("summary") == f"events={event_count} dropped={dropped}",
        f"{monitor}: wrong monitor evidence: {refs}",
    )


def flow_body(body: dict, *, buffer: str, event_count: int, dropped: int) -> None:
    require(
        body.get("status") == "PASS"
        and body.get("buffer_id") == buffer
        and body.get("source") == "polling"
        and body.get("event_count") == event_count
        and body.get("dropped_count") == dropped,
        f"{buffer}: wrong buffer envelope: {body}",
    )
    refs = body.get("evidence_refs")
    require(
        isinstance(refs, list)
        and len(refs) == 1
        and refs[0].get("kind") == "ui_events"
        and refs[0].get("ref") == "ui_events:" + buffer
        and refs[0].get("summary") == f"events={event_count} dropped={dropped}",
        f"{buffer}: wrong buffer evidence: {refs}",
    )


def start_body(body: dict, *, identifier: str, key: str) -> None:
    require(
        body.get("status") == "PASS"
        and body.get(key) == identifier
        and body.get("source") == "polling"
        and body.get("fields") == FIELDS
        and body.get("event_count") == 0
        and body.get("dropped_count") == 0
        and body.get("cursor") == 0
        and body.get("next_cursor") == 0
        and body.get("oldest_cursor") == 1
        and body.get("stale_cursor") is False,
        f"{identifier}: wrong start envelope: {body}",
    )


async def missing(wire, at: str, *, sender=None) -> list[Call]:
    """Every reader answers the released missing-buffer refusal from data alone."""
    invoke = sender or call
    monitor = "absent-monitor"
    calls = [
        await invoke(wire, "ui_monitor_poll", {"monitor_id": monitor, "after_cursor": 0}),
        await invoke(wire, "ui_monitor_events", {"monitor_id": monitor, "after_cursor": 0}),
        await invoke(wire, "ui_monitor_wait",
                     {"monitor_id": monitor, "after_cursor": 0, "timeout_ms": 0}),
        await invoke(wire, "ui_events", {"action": "read", "buffer_id": "absent-buffer"}),
        await invoke(wire, "ui_events", {"action": "stop", "buffer_id": "absent-buffer"}),
    ]
    for result, identity in zip(calls, [monitor, monitor, monitor, "absent-buffer", "absent-buffer"]):
        body = refusal(result, "event buffer not found")
        require(
            body.get("buffer_id") == identity
            and isinstance(body.get("available_buffers"), list)
            and (at != "after-stop" or body["available_buffers"] == []),
            f"{at}: {result.name} listed names it must not have: {body}",
        )
    return calls


async def await_response(wire, request_id: int) -> tuple[dict, list[dict]]:
    """Read the answer to one request, keeping every unrelated notification that arrives.

    A frame carrying another request id is a real ordering defect, so it is reported rather
    than skipped; only id-less notifications are set aside and returned for the record.
    """
    extras: list[dict] = []
    while True:
        message = await wire.receive()
        require(message.get("jsonrpc") == "2.0", "non-protocol stdout")
        if "method" in message and "id" not in message:
            extras.append(message)
            continue
        require(
            type(message.get("id")) is int and message["id"] == request_id,
            f"unexpected frame while waiting for {request_id}: {sorted(message)}",
        )
        require("result" in message or "error" in message, "response carries no outcome")
        return message, extras


async def cancelled_wait(wire, recorder: Recorder) -> dict:
    """Cancel an ordinary owned monitor wait on the live wire and prove recovery.

    The wait targets a quiet cursor with a deadline far beyond this journey, so the only
    thing that can end it early is the cancel. Whatever the server answers is recorded
    verbatim: an acknowledgement is preserved, never fabricated, and a cancelled wait must
    never be reported as the released timeout.
    """
    arguments = {"monitor_id": "monitor", "after_cursor": 4, "timeout_ms": CANCELLED_WAIT_MS}
    payload = {"name": "ui_monitor_wait", "arguments": arguments}
    pending = await wire.begin("tools/call", payload)
    await wire.send(
        method="notifications/cancelled",
        params={"requestId": pending, "reason": "ordinary owned monitor wait"},
    )
    response, extras = await await_response(wire, pending)
    request = {"jsonrpc": "2.0", "id": pending, "method": "tools/call", "params": payload}
    cancelled = Call("ui_monitor_wait", arguments, request, response)
    require(
        not any("id" in message for message in extras),
        f"a request-shaped frame interrupted the cancelled wait: {extras}",
    )

    error = response.get("error")
    if isinstance(error, dict):
        require(
            "cancel" in (error.get("message") or "").lower(),
            f"the server refused the wait for another reason: {error}",
        )
        acknowledgement = "error"
    else:
        result = response.get("result")
        require(isinstance(result, dict), "the cancelled wait answered without a result")
        require(
            result.get("isError") is True,
            "a cancelled wait returned a normal result instead of refusing",
        )
        body = cancelled.body
        require(
            body.get("reason") != "ui monitor wait timed out",
            "a cancelled wait was reported as the released timeout",
        )
        acknowledgement = "tool-error"

    recovery = await call(wire, "ui_monitor_events", {"monitor_id": "monitor", "after_cursor": 4})
    body = checked(recovery, "PASS")
    monitor_body(body, monitor="monitor", cursor=4, event_count=0, oldest=1, next_cursor=4,
                 stale=False, dropped=0, retained=4)
    recorder.record(
        "AC-035-2",
        "an in-flight owned wait was cancelled and the retained history survived",
        {
            "acknowledgement": acknowledgement,
            "unrelatedNotifications": len(extras),
            "recoveredCursor": body.get("next_cursor"),
            "recoveredRetained": body.get("retained_event_count"),
        },
        [cancelled, recovery],
    )
    return {
        "acknowledgement": acknowledgement,
        "unrelated_notifications": len(extras),
        "recovered_next_cursor": body.get("next_cursor"),
    }


async def monitor_flow(wire, oracle: EventOracle, base: dict) -> tuple[dict, list[Call]]:
    """The two-buffer primary path, from one live fixture window."""
    monitor_start = await call(
        wire, "ui_monitor_start", {"monitor_id": "monitor", "fields": FIELDS, "root_id": ROOT}
    )
    started = checked(monitor_start, "PASS")
    start_body(started, identifier="monitor", key="monitor_id")
    require(started.get("baseline_count") == 3, f"wrong initial baseline: {started}")

    flow_start = await call(
        wire, "ui_events", {"action": "start", "buffer_id": "flow", "fields": FIELDS, "root_id": ROOT}
    )
    start_body(checked(flow_start, "PASS"), identifier="flow", key="buffer_id")

    # A poll while nothing changed proves the buffer starts quiet and does not invent events.
    quiet = await call(wire, "ui_monitor_poll", {"monitor_id": "monitor", "after_cursor": 0})
    monitor_body(checked(quiet, "PASS"), monitor="monitor", cursor=0, event_count=0, oldest=1,
                 next_cursor=0, stale=False, dropped=0, retained=0)
    none_yet = await call(wire, "ui_events", {"action": "read", "buffer_id": "flow"})
    flow_body(checked(none_yet, "PASS"), buffer="flow", event_count=0, dropped=0)

    changed, values = await oracle.observe("snapshot-change", wire.next_id)
    require(
        changed["pid"] == base["pid"] and changed["started"] == base["started"],
        "the fixture scene was replaced between observations",
    )
    require(
        values.get(CHANGED) is False and values.get(ADDED) is True and values.get(KEPT) is True,
        f"the receiver did not change the control and add the node: {values}",
    )

    poll = await call(wire, "ui_monitor_poll", {"monitor_id": "monitor", "after_cursor": 0})
    first = checked(poll, "PASS")
    monitor_body(first, monitor="monitor", cursor=0, event_count=2, oldest=1, next_cursor=2,
                 stale=False, dropped=0, retained=2)
    require(
        event_shapes(first, kind="forward") == [f"{CHANGED}:enabled", f"added:{ADDED}"],
        f"forward monitor events are wrong: {first.get('events')}",
    )
    require(
        first["events"][0]["changes"]["enabled"] == {"before": True, "after": False},
        "the changed control did not report enabled true->false",
    )

    flow_read = await call(wire, "ui_events", {"action": "read", "buffer_id": "flow"})
    flow = checked(flow_read, "PASS")
    flow_body(flow, buffer="flow", event_count=2, dropped=0)
    require(
        event_shapes(flow, kind="flow") == [f"{CHANGED}:enabled", f"added:{ADDED}"],
        f"flow events are wrong: {flow.get('events')}",
    )

    # A wait on a quiet cursor must time out, and must not borrow the retained events.
    quiet_wait = await call(
        wire, "ui_monitor_wait",
        {"monitor_id": "monitor", "after_cursor": 2, "timeout_ms": 150, "poll_interval_ms": 5},
    )
    blocked = checked(quiet_wait, "BLOCKED")
    require(
        blocked.get("reason") == "ui monitor wait timed out"
        and blocked.get("next_step")
        and blocked.get("monitor_id") == "monitor"
        and blocked.get("event_count") == 0
        and blocked.get("next_cursor") == 2
        and blocked.get("retained_event_count") == 2,
        f"a quiet control did not report a bounded timeout: {blocked}",
    )

    restored, after = await oracle.observe("snapshot-restore", wire.next_id)
    require(
        restored["pid"] == base["pid"]
        and after.get(CHANGED) is True
        and after.get(KEPT) is True
        and ADDED not in after,
        f"the receiver did not restore the control: {after}",
    )
    fresh_wait = await call(
        wire, "ui_monitor_wait", {"monitor_id": "monitor", "after_cursor": 2, "timeout_ms": 5000}
    )
    fresh = checked(fresh_wait, "PASS")
    monitor_body(fresh, monitor="monitor", cursor=2, event_count=2, oldest=1, next_cursor=4,
                 stale=False, dropped=0, retained=4)
    require(
        event_shapes(fresh, kind="reverse") == [f"{CHANGED}:enabled", f"removed:{ADDED}"],
        f"reverse monitor events are wrong: {fresh.get('events')}",
    )
    require(
        fresh["events"][0]["changes"]["enabled"] == {"before": False, "after": True},
        "the restored control did not report enabled false->true",
    )

    # A current cursor yields nothing new and is not stale; the whole history is still there.
    current = await call(wire, "ui_monitor_events", {"monitor_id": "monitor", "after_cursor": 4})
    monitor_body(checked(current, "PASS"), monitor="monitor", cursor=4, event_count=0, oldest=1,
                 next_cursor=4, stale=False, dropped=0, retained=4)
    whole = await call(wire, "ui_monitor_events", {"monitor_id": "monitor"})
    monitor_body(checked(whole, "PASS"), monitor="monitor", cursor=0, event_count=4, oldest=1,
                 next_cursor=4, stale=False, dropped=0, retained=4)

    stopped = await call(wire, "ui_events", {"action": "stop", "buffer_id": "flow"})
    stop_body = checked(stopped, "PASS")
    require(
        stop_body.get("buffer_id") == "flow"
        and stop_body.get("event_count") == 2
        and stop_body.get("dropped_count") == 0
        and stop_body.get("next_cursor") == 2
        and stop_body.get("oldest_cursor") == 1,
        f"wrong stop envelope: {stop_body}",
    )

    # The monitor still answers after the other buffer is gone: the two names are separate.
    survivor = await call(wire, "ui_monitor_poll", {"monitor_id": "monitor", "after_cursor": 4})
    monitor_body(checked(survivor, "PASS"), monitor="monitor", cursor=4, event_count=0, oldest=1,
                 next_cursor=4, stale=False, dropped=0, retained=4)

    gone = await call(wire, "ui_monitor_poll", {"monitor_id": "flow", "after_cursor": 0})
    refusal(gone, "event buffer not found")

    return {
        "baselineCount": started.get("baseline_count"),
        "forward": event_shapes(first, kind="forward"),
        "reverse": event_shapes(fresh, kind="reverse"),
        "quietTimeoutNextCursor": blocked.get("next_cursor"),
        "retainedAfterReverse": 4,
        "stopNextCursor": stop_body.get("next_cursor"),
        "monitorSurvivedOtherStop": True,
    }, [monitor_start, flow_start, quiet, none_yet, poll, flow_read, quiet_wait,
        fresh_wait, current, whole, stopped, survivor, gone]


async def page_flow(wire, oracle: EventOracle, base: dict) -> tuple[dict, list[Call]]:
    """A one-event page on the changed selector: the cursor can go stale honestly."""
    calls: list[Call] = []
    start = await call(
        wire,
        "ui_events",
        {"action": "start", "buffer_id": "page", "fields": FIELDS,
         "automation_id": CHANGED, "max_events": PAGE},
    )
    calls.append(start)
    start_body(checked(start, "PASS"), identifier="page", key="buffer_id")

    changed, values = await oracle.observe("snapshot-change", wire.next_id)
    require(changed["pid"] == base["pid"] and values.get(CHANGED) is False,
        "the page fixture did not change its control")
    first_read = await call(wire, "ui_events", {"action": "read", "buffer_id": "page"})
    calls.append(first_read)
    first = checked(first_read, "PASS")
    flow_body(first, buffer="page", event_count=1, dropped=0)
    require(event_shapes(first, kind="page") == [f"{CHANGED}:enabled"],
        f"page events are wrong: {first.get('events')}")

    restored, values = await oracle.observe("snapshot-restore", wire.next_id)
    require(restored["pid"] == base["pid"] and values.get(CHANGED) is True,
        "the page fixture did not restore its control")
    second_read = await call(wire, "ui_events", {"action": "read", "buffer_id": "page"})
    calls.append(second_read)
    second = checked(second_read, "PASS")
    # The page holds one event, so the earlier one is dropped and counted rather than retained.
    flow_body(second, buffer="page", event_count=1, dropped=1)
    require(event_shapes(second, kind="page") == [f"{CHANGED}:enabled"],
        f"the paged buffer kept the wrong event: {second.get('events')}")
    require(second["events"][0]["changes"]["enabled"] == {"before": False, "after": True},
        "the paged buffer did not report the reverse transition")

    monitor_start = await call(
        wire, "ui_monitor_start",
        {"monitor_id": "paged", "fields": FIELDS, "automation_id": CHANGED, "max_events": PAGE},
    )
    calls.append(monitor_start)
    checked(monitor_start, "PASS")
    changed, values = await oracle.observe("snapshot-change", wire.next_id)
    require(changed["pid"] == base["pid"] and values.get(CHANGED) is False,
        "the paged monitor fixture did not change its control")
    poll_one = await call(wire, "ui_monitor_poll", {"monitor_id": "paged", "after_cursor": 0})
    calls.append(poll_one)
    one = checked(poll_one, "PASS")
    monitor_body(one, monitor="paged", cursor=0, event_count=1, oldest=1, next_cursor=1,
                 stale=False, dropped=0, retained=1)

    restored, values = await oracle.observe("snapshot-restore", wire.next_id)
    require(restored["pid"] == base["pid"] and values.get(CHANGED) is True,
        "the paged monitor fixture did not restore its control")
    poll_two = await call(wire, "ui_monitor_poll", {"monitor_id": "paged", "after_cursor": 1})
    calls.append(poll_two)
    two = checked(poll_two, "PASS")
    # The second transition fills the page again, so the first is dropped and counted.
    monitor_body(two, monitor="paged", cursor=1, event_count=1, oldest=2, next_cursor=2,
                 stale=False, dropped=1, retained=1)

    stale = await call(wire, "ui_monitor_events", {"monitor_id": "paged", "after_cursor": 0})
    calls.append(stale)
    body = checked(stale, "PASS")
    monitor_body(body, monitor="paged", cursor=0, event_count=1, oldest=2, next_cursor=2,
                 stale=True, dropped=1, retained=1)
    require(body["events"][0]["changes"]["enabled"] == {"before": False, "after": True},
        "the paged history did not retain the newest transition")

    current = await call(wire, "ui_monitor_events", {"monitor_id": "paged", "after_cursor": 2})
    calls.append(current)
    monitor_body(checked(current, "PASS"), monitor="paged", cursor=2, event_count=0, oldest=2,
                 next_cursor=2, stale=False, dropped=1, retained=1)

    page_stop = await call(wire, "ui_events", {"action": "stop", "buffer_id": "page"})
    calls.append(page_stop)
    checked(page_stop, "PASS")
    paged_poll = await call(wire, "ui_monitor_poll", {"monitor_id": "paged", "after_cursor": 2})
    calls.append(paged_poll)
    refusal(paged_poll, "event buffer not found")
    # A stopped name is gone, so it cannot be resurrected by a later start of another name.
    # The other live names are still listed, so the answer is the real sorted set, not one name.
    revived = await call(wire, "ui_monitor_events", {"monitor_id": "page"})
    calls.append(revived)
    require(
        refusal(revived, "event buffer not found").get("available_buffers") == ["monitor", "paged"],
        "the stopped page name was still listed",
    )

    return {
        "pagedOldest": 2,
        "pagedNext": 2,
        "staleCursor": True,
        "pagedDropped": 1,
        "stoppedNameNotListed": True,
    }, calls


async def selector_flow(wire, oracle: EventOracle) -> tuple[dict, list[Call]]:
    """Bind every frozen selector and page-limit property of both start tools to a real call.

    Every buffer folds the same real transition of the same control through its own selector,
    so a selector that resolved a neighbour would report that neighbour instead. The scene is
    left changed; :func:`journey` completes the mirror transition before it ends.
    A by-type selector is paired with the control's name, because a bare type in this window
    would resolve whichever button comes first in document order.
    """
    calls: list[Call] = []
    for name, arguments in SELECTOR_STARTS:
        result = await call(wire, name, arguments)
        calls.append(result)
        start_body(checked(result, "PASS"),
                   identifier=arguments.get("monitor_id") or arguments["buffer_id"],
                   key="monitor_id" if name == "ui_monitor_start" else "buffer_id")

    _, changed = await oracle.observe("snapshot-change", wire.next_id)
    require(changed.get(CHANGED) is False, "the selector fixture did not change its control")

    readers = (
        [("ui_monitor_poll", {"monitor_id": arguments["monitor_id"], "after_cursor": 0})
         for name, arguments in SELECTOR_STARTS if name == "ui_monitor_start"]
        + [("ui_events", {"action": "read", "buffer_id": arguments["buffer_id"]})
           for name, arguments in SELECTOR_STARTS if name == "ui_events"]
    )
    for name, arguments in readers:
        result = await call(wire, name, arguments)
        calls.append(result)
        body = checked(result, "PASS")
        identifier = arguments.get("monitor_id") or arguments["buffer_id"]
        require(
            event_shapes(body, kind=identifier) == [f"{CHANGED}:enabled"],
            f"{identifier} did not observe the named control through its own selector: "
            f"{body.get('events')}",
        )
        if name == "ui_monitor_poll":
            monitor_body(body, monitor=identifier, cursor=0, event_count=1, oldest=1,
                         next_cursor=1, stale=False, dropped=0, retained=1)
        else:
            flow_body(body, buffer=identifier, event_count=1, dropped=0)

    # A page of one on the by-name monitor keeps the newest transition only.
    _, restored = await oracle.observe("snapshot-restore", wire.next_id)
    require(restored.get(CHANGED) is True, "the selector fixture did not restore its control")
    paged = await call(wire, "ui_monitor_poll", {"monitor_id": "mon-name", "after_cursor": 1})
    calls.append(paged)
    monitor_body(checked(paged, "PASS"), monitor="mon-name", cursor=1, event_count=1, oldest=2,
                 next_cursor=2, stale=False, dropped=1, retained=1)

    for name, arguments in SELECTOR_STARTS:
        if name != "ui_events":
            # A monitor has no stop call; it is retired with the session, so it stays.
            continue
        result = await call(wire, "ui_events",
                            {"action": "stop", "buffer_id": arguments["buffer_id"]})
        calls.append(result)
        require(
            checked(result, "PASS").get("buffer_id") == arguments["buffer_id"],
            "a selector buffer stopped under the wrong name",
        )

    return {
        "selectors": sorted({prop for _, arguments in SELECTOR_STARTS for prop in arguments
                             if prop not in {"monitor_id", "buffer_id", "action", "fields"}}),
        "byNameDropped": 1,
    }, calls


async def fallback_flow(wire, oracle: EventOracle) -> tuple[dict, list[Call]]:
    """The released fallback answers: an actual BLOCKED start and every missing-buffer refusal."""
    raw = read_observation(oracle.directory)
    values = raw.get("snapshotControls") if isinstance(raw, dict) else None
    require(isinstance(values, dict) and bool(values), "the fallback fixture published no controls")
    page = sum(1 for value in values.values() if type(value) is bool)

    monitor = await call(
        wire, "ui_monitor_start", {"monitor_id": "monitor", "fields": FIELDS, "root_id": ROOT}
    )
    body = monitor.body
    require(
        body.get("status") == "BLOCKED"
        and body.get("unsupported") is True
        and body.get("backend") == "pywinauto"
        and body.get("elements") == [],
        f"a bridge-less monitor claimed field evidence: {body}",
    )
    flow = await call(
        wire, "ui_events", {"action": "start", "buffer_id": "flow", "fields": FIELDS, "root_id": ROOT}
    )
    require(flow.body.get("status") == "BLOCKED", f"a bridge-less buffer started: {flow.body}")

    # Every frozen selector of both start tools is sent to this peer and refused by the
    # released optional-backend route. That proves the call reached the backend with that
    # argument and answers the same way on both peers; it does not prove XPath resolution,
    # which no bridge-less backend performs at all.
    selectors = [monitor, flow]
    for name, arguments in SELECTOR_STARTS:
        result = await call(wire, name, arguments)
        selectors.append(result)
        require(
            result.body.get("status") == "BLOCKED"
            and result.body.get("unsupported") is True
            and result.body.get("elements") == [],
            f"{name} did not refuse its selector on the bridge-less peer: {result.body}",
        )

    # A refused start stored nothing, so each reader sees no retained name at all.
    refused = await missing(wire, "fallback")
    for result in refused:
        require(
            result.body.get("available_buffers") == [],
            f"{result.name} listed a name after a refused start: {result.body}",
        )
    # The released wait also carries its interval on this peer, so the property is bound.
    interval = await call(
        wire, "ui_monitor_wait", {"monitor_id": "monitor", "timeout_ms": 0, "poll_interval_ms": 5}
    )
    require(
        interval.body.get("reason") == "event buffer not found"
        and interval.body.get("available_buffers") == [],
        f"a bridge-less wait answered unexpectedly: {interval.body}",
    )
    return {"pageControls": page, "blocked": True}, selectors + refused + [interval]


def verify_same_scene(values: dict, base: dict) -> None:
    require(values.get("pid") == base.get("pid"), "the event scene ran in a different process")
    require(values.get("started") == base.get("started"), "the event scene replaced its window")


def rows_for(name: str, calls: list[Call], observed: str, facts: dict) -> dict[str, dict]:
    """One `tool:<name>` row plus one `tool:<name>/<property>` row for every frozen property.

    Each property is bound to a call that really carried it and to the answer that call
    produced, so a profile cannot be claimed from a shared query path alone. A property no
    call exercised is a genuine gap and refuses the record instead of being skipped.
    """
    require(bool(calls), f"{name} was never called")
    rows = {f"tool:{name}": {"observed": observed, "facts": facts, "calls": calls}}
    for prop in KEYS[name]:
        bound = [item for item in calls if prop in item.arguments]
        require(bool(bound), f"{name} never exercised the frozen property {prop!r}")
        rows[f"tool:{name}/{prop}"] = {
            "observed": observed,
            "facts": {**facts, "argument": {prop: bound[0].arguments[prop]}},
            "calls": bound,
        }
    return rows


async def journey(wire, fixture_dll, oracle_dir, decoy_dir, framework, side, *, fallback=False,
                  base=None):
    require(framework == "wpf" and oracle_dir != decoy_dir, "expected the owned WPF scene")
    require(isinstance(base, dict), "the snapshot journey must supply its live fixture sample")
    oracle = EventOracle(oracle_dir)
    recorder = Recorder(framework, side, "fallback" if fallback else "primary")

    if fallback:
        facts, calls = await fallback_flow(wire, oracle)
        selector_facts: dict = {}
    else:
        facts, calls = await monitor_flow(wire, oracle, base)
        page_facts, page_calls = await page_flow(wire, oracle, base)
        selector_facts, selector_calls = await selector_flow(wire, oracle)
        recorder.record(
            "AC-035-1",
            "two independent buffers on one window reported the receiver's forward and reverse "
            "transitions, a one-event page dropped and flagged its older cursor, and each "
            "selector resolved the same control through its own call",
            {**facts, **page_facts, **selector_facts},
            calls + page_calls + selector_calls,
        )
        cancellation = await cancelled_wait(wire, recorder)
        facts = {**facts, **page_facts, **selector_facts, **cancellation}
        calls = calls + page_calls + selector_calls

    final, final_values = await oracle.observe("snapshot-sample", wire.next_id)
    verify_same_scene(final, base)
    require(
        final_values == {ROOT: True, CHANGED: True, KEPT: True},
        f"the fixture did not end at its starting controls: {final_values}",
    )

    for name in TOOLS:
        grouped = [item for item in calls if item.name == name]
        require(len(grouped) > 0, f"the {side} peer never exercised {name}")
        for key, row in rows_for(name, grouped, f"{name} answered on the owned scene", facts).items():
            recorder.record(key, row["observed"], row["facts"], row["calls"])
    return recorder


if __name__ == "__main__":
    raise SystemExit(
        "tests/native_monitor_consumer.py is driven by the hosted read runner "
        "through tests/native_snapshot_consumer.py; it never launches or listens on its own."
    )
