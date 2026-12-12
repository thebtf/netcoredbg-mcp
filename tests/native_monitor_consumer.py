"""Exercise the five released polling event tools over the one owned WPF fixture session.

An :class:`EventFlow` only ever adds event calls to a session that
:mod:`tests.native_snapshot_consumer` already launched, and every buffer repeats one
selector through the owned ``ui_query`` route. Two facts shape the design:

* The receipt admits exactly one ``snapshot-change`` and one ``snapshot-restore`` witness
  per peer, so all buffers are started before the single change and every read happens on
  the far side of it. Nothing here asks the fixture to move the scene again.
* The two AC rows are composed at the end of the session from the calls this peer really
  made, including the pre-start refusals, the cancelled wait and its recovery, and the
  post-stop retirement answers.

No peer is accepted as an external target: the fixture must publish its own pid and the
peer must name it as the debuggee, exactly as the snapshot journey requires.
"""

from __future__ import annotations

import asyncio
import json

from .native_window_discovery_consumer import Call, ObservationError, Recorder, call, require

TOOLS = (
    "ui_events",
    "ui_monitor_events",
    "ui_monitor_poll",
    "ui_monitor_start",
    "ui_monitor_wait",
)
MONITORS = frozenset({"ui_monitor_events", "ui_monitor_poll", "ui_monitor_start", "ui_monitor_wait"})
CARD_TOOLS = ("ui_snapshot", "ui_diff", *TOOLS)
ROOT = "SnapshotGroup"
CHANGED = "SnapshotChanged"
KEPT = "SnapshotKept"
ADDED = "SnapshotAdded"
FIELDS = ["enabled"]
#: One named page on the scene root: the change then fills the page and drops the older event.
PAGE = 1
CONTROL_TYPE = "Button"
XPATH = f"//*[@AutomationId='{CHANGED}']"
#: Long enough that only a cancel can end this wait before the journey does.
CANCELLED_WAIT_MS = 30_000
#: The frozen <c>inputSchema.properties</c> of every tool this card covers, in the pinned
#: catalog's own order. A pure test reads the same catalog file and requires this table to
#: match it exactly, so a missing or invented profile cannot pass silently.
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
#: Buffers started before the single scene change, so each one observes it through its own selector.
MONITOR_STARTS = (
    ("monitor", {"monitor_id": "monitor", "fields": FIELDS, "root_id": ROOT}),
    ("mon-id", {"monitor_id": "mon-id", "fields": FIELDS, "automation_id": CHANGED}),
    ("mon-name", {"monitor_id": "mon-name", "fields": FIELDS, "name": CHANGED}),
    ("mon-type", {"monitor_id": "mon-type", "fields": FIELDS, "control_type": CONTROL_TYPE,
                  "name": CHANGED, "root_id": ROOT}),
    ("mon-xpath", {"monitor_id": "mon-xpath", "fields": FIELDS, "xpath": XPATH}),
    ("mon-page", {"monitor_id": "mon-page", "fields": FIELDS, "automation_id": CHANGED,
                  "max_events": PAGE}),
)
BUFFER_STARTS = (
    ("ev", {"buffer_id": "ev", "action": "start", "fields": FIELDS, "root_id": ROOT}),
    ("ev-id", {"buffer_id": "ev-id", "action": "start", "fields": FIELDS,
               "automation_id": CHANGED}),
    ("ev-name", {"buffer_id": "ev-name", "action": "start", "fields": FIELDS, "name": CHANGED}),
    ("ev-type", {"buffer_id": "ev-type", "action": "start", "fields": FIELDS,
                 "control_type": CONTROL_TYPE, "name": CHANGED, "root_id": ROOT}),
    ("ev-xpath", {"buffer_id": "ev-xpath", "action": "start", "fields": FIELDS, "xpath": XPATH}),
    ("ev-page", {"buffer_id": "ev-page", "action": "start", "fields": FIELDS, "automation_id": CHANGED,
                 "max_events": PAGE}),
)
MONITOR_NAMES = tuple(name for name, _ in MONITOR_STARTS)
BUFFER_NAMES = tuple(arguments["buffer_id"] for _, arguments in BUFFER_STARTS)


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


def backend_refusal(result: Call) -> dict:
    """The released optional-backend answer a bridge-less peer really gives."""
    body = result.body
    require(
        body.get("status") == "BLOCKED"
        and body.get("unsupported") is True
        and body.get("backend") == "pywinauto"
        and body.get("elements") == []
        and isinstance(body.get("reason"), str)
        and body["reason"].strip(),
        f"{result.name} did not report the released optional-backend refusal: {body}",
    )
    return body


def event_shapes(body: dict, *, kind: str) -> list[str]:
    """Every retained event and the changed fields it claims, in reported order."""
    events = body.get("events")
    if not isinstance(events, list):
        raise ObservationError(f"{kind}: no event list: {body}")
    shapes = []
    for event in events:
        monitor = "monitor_id" in body
        require(isinstance(event, dict) and ((type(event.get("sequence")) is int) if monitor
                else "sequence" not in event), f"{kind}: leaky or missing sequence: {event!r}")
        assert isinstance(event, dict)
        if event.get("kind") == "changed":
            element_id = event.get("element_id")
            changes = event.get("changes")
            require(
                set(event) == ({"kind", "element_id", "changes", "sequence"} if monitor else {"kind", "element_id", "changes"})
                and type(element_id) is str
                and isinstance(changes, dict)
                and bool(changes),
                f"{kind}: malformed changed event {event!r}",
            )
            assert isinstance(changes, dict)
            shapes.append(f"{element_id}:" + ",".join(sorted(changes)))
        else:
            element = event.get("element")
            require(
                event.get("kind") in {"added", "removed"}
                and isinstance(element, dict)
                and "element_id" in element,
                f"{kind}: malformed {event.get('kind')!r} event {event!r}",
            )
            assert isinstance(element, dict)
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


def start_body(body: dict, *, identifier: str, baseline_count: int | None = None, fields=FIELDS) -> None:
    if baseline_count is None:
        correct_start = "monitor_id" not in body and "baseline_count" not in body
    else:
        correct_start = (body.get("monitor_id") == identifier
                         and type(body.get("baseline_count")) is int
                         and body["baseline_count"] == baseline_count)
    require(
        body.get("status") == "PASS"
        and body.get("buffer_id") == identifier and correct_start
        and body.get("source") == "polling"
        and body.get("fields") == fields
        and body.get("event_count") == 0
        and body.get("dropped_count") == 0
        and body.get("cursor") == 0
        and body.get("next_cursor") == 0
        and body.get("oldest_cursor") == 1
        and body.get("stale_cursor") is False,
        f"{identifier}: wrong start envelope: {body}",
    )


async def missing(wire, at: str, *, sender=None) -> list[Call]:
    """Every reader answers the released missing-buffer refusal from data alone.

    A ``stop`` of a name that was never stored is deliberately absent: the receipt classifies
    ``ui_events`` stop as a passing stop only, so asking for one here would record a call it
    cannot re-derive. The four remaining readers still prove the same retirement.
    """
    invoke = sender or call
    monitor = "absent-monitor"
    calls = [
        await invoke(wire, "ui_monitor_poll", {"monitor_id": monitor, "after_cursor": 0}),
        await invoke(wire, "ui_monitor_events", {"monitor_id": monitor, "after_cursor": 0}),
        await invoke(wire, "ui_monitor_wait",
                     {"monitor_id": monitor, "after_cursor": 0, "timeout_ms": 0,
                      "poll_interval_ms": 5}),
        await invoke(wire, "ui_events", {"action": "read", "buffer_id": "absent-buffer"}),
    ]
    for result, identity in zip(calls, [monitor, monitor, monitor, "absent-buffer"]):
        body = refusal(result, "event buffer not found")
        require(
            body.get("buffer_id") == identity
            and isinstance(body.get("available_buffers"), list)
            and (at != "after-stop" or body["available_buffers"] == []),
            f"{at}: {result.name} listed names it must not have: {body}",
        )
    return calls


async def cancelled_wait(wire) -> list[Call]:
    """Abandon the pending ID and recover on the same connection, not by waiting for an ACK."""
    cursor = {"monitor_id": "monitor", "after_cursor": 4}
    arguments = {**cursor, "timeout_ms": CANCELLED_WAIT_MS, "poll_interval_ms": 5}
    pending = await wire.begin("tools/call", {"name": "ui_monitor_wait", "arguments": arguments})
    # This reply proves the connection was live with the wait still outstanding.
    before = await call(wire, "ui_monitor_events", cursor)
    monitor_body(checked(before, "PASS"), monitor="monitor", cursor=4, event_count=0,
                 oldest=1, next_cursor=4, stale=False, dropped=0, retained=4)
    async with asyncio.timeout(8):
        query = await call(wire, "ui_query", {"automation_id": KEPT, "fields": FIELDS})
    require(checked(query, "PASS")["elements"] == [{"element_id": KEPT, "enabled": True}],
            "a quiet monitor wait blocked a live read of the owned window")
    await wire.abandon(pending, "ordinary owned monitor wait")
    responses = [before]
    # The history read alone does not require the UI slot. The subsequent poll actually does.
    async with asyncio.timeout(8):
        for name in ("ui_monitor_events", "ui_monitor_poll"):
            recovered = await call(wire, name, cursor)
            monitor_body(checked(recovered, "PASS"), monitor="monitor", cursor=4, event_count=0,
                         oldest=1, next_cursor=4, stale=False, dropped=0, retained=4)
            responses.append(recovered)
    return responses


async def read_retained_history(wire) -> list[Call]:
    history = [
        await call(wire, name, {"monitor_id": "monitor"})
        for name in ("ui_monitor_poll", "ui_monitor_events", "ui_monitor_wait")
    ]
    history.append(await call(wire, "ui_monitor_wait", {
        "monitor_id": "monitor", "after_cursor": 0, "timeout_ms": 600, "poll_interval_ms": 50,
    }))
    return history


class EventFlow:
    """The event half of one owned session: every buffer is started before the single change."""

    def __init__(self, wire, *, fallback: bool):
        self.wire = wire
        self.fallback = fallback

    async def start(self) -> list[Call]:
        """Start every monitor and buffer before the scene changes."""
        calls: list[Call] = []
        for _, arguments in MONITOR_STARTS:
            result = await call(self.wire, "ui_monitor_start", dict(arguments))
            calls.append(result)
            if self.fallback:
                backend_refusal(result)
            else:
                start_body(checked(result, "PASS"), identifier=arguments["monitor_id"],
                           baseline_count=3 if arguments["monitor_id"] == "monitor" else 1)
        for _, arguments in BUFFER_STARTS:
            result = await call(self.wire, "ui_events", dict(arguments))
            calls.append(result)
            if self.fallback:
                backend_refusal(result)
            else:
                start_body(checked(result, "PASS"), identifier=arguments["buffer_id"])
        for name in ("ui_events", "ui_monitor_start"):
            for mode, option, cap in (("omit", {}, 1.0), ("null", {"fields": None}, 20.0), ("empty", {"fields": []}, 4294967296)):
                identifier = f"default-{name}-{mode}"
                selector = {"control_type": "Button", "root_id": ROOT, "max_events": cap, **option}
                args = ({"action": "start", "buffer_id": identifier} if name == "ui_events" else {"monitor_id": identifier})
                result = await call(self.wire, name, {**args, **selector})
                calls.append(result)
                if self.fallback:
                    continue
                if name == "ui_monitor_start" and mode == "empty":
                    for cursor in (-1, 2.0, 2147483648, 9223372036854775808123):
                        page = await call(self.wire, "ui_monitor_events", {"monitor_id": identifier, "after_cursor": cursor})
                        calls.append(page)
                    wait = await call(self.wire, "ui_monitor_wait", {"monitor_id": identifier, "timeout_ms": 0.0,
                                      "poll_interval_ms": 20.0, "after_cursor": 2.0})
                    calls.append(wait)
                stopped = await call(self.wire, "ui_events", {"action": "stop", "buffer_id": identifier})
                calls.append(stopped)
        calls.append(await call(self.wire, "ui_events", {"action": "start", "buffer_id": "type-only", "root_id": ROOT,
                                "control_type": "Button", "fields": FIELDS}))
        return calls

    async def after_change(self) -> tuple[list[Call], list[Call]]:
        """Every buffer folds the one real change this session performs."""
        if self.fallback:
            return await self._refused_reads(), []
        calls: list[Call] = []

        for action in ("read", "stop"):
            calls.append(await call(self.wire, "ui_events", {"action": action, "buffer_id": "type-only"}))

        history = await read_retained_history(self.wire)
        calls.extend(history)

        poll = await call(self.wire, "ui_monitor_poll",
                          {"monitor_id": "monitor", "after_cursor": 0})
        calls.append(poll)
        body = checked(poll, "PASS")
        monitor_body(body, monitor="monitor", cursor=0, event_count=2, oldest=1, next_cursor=2,
                     stale=False, dropped=0, retained=2)
        require(
            event_shapes(body, kind="forward") == [f"{CHANGED}:enabled", f"added:{ADDED}"],
            f"forward monitor events are wrong: {body.get('events')}",
        )
        require(
            body["events"][0]["changes"]["enabled"] == {"before": True, "after": False},
            "the changed control did not report enabled true->false",
        )

        for result in history:
            require(checked(result, "PASS") == body,
                    f"{result.name} with {result.arguments} did not deliver the forward history")

        for name in ("mon-id", "mon-name", "mon-type", "mon-xpath"):
            result = await call(self.wire, "ui_monitor_poll",
                                {"monitor_id": name, "after_cursor": 0})
            calls.append(result)
            selected = checked(result, "PASS")
            monitor_body(selected, monitor=name, cursor=0, event_count=1, oldest=1, next_cursor=1,
                         stale=False, dropped=0, retained=1)
            require(
                event_shapes(selected, kind=name) == [f"{CHANGED}:enabled"],
                f"{name} did not resolve the named control through its own selector: "
                f"{selected.get('events')}",
            )

        paged = await call(self.wire, "ui_monitor_poll",
                           {"monitor_id": "mon-page", "after_cursor": 0})
        calls.append(paged)
        page = checked(paged, "PASS")
        monitor_body(page, monitor="mon-page", cursor=0, event_count=1, oldest=1, next_cursor=1,
                     stale=False, dropped=0, retained=1)
        require(
            event_shapes(page, kind="mon-page") == [f"{CHANGED}:enabled"],
            f"the paged monitor kept the wrong event: {page.get('events')}",
        )

        for name, count in (("ev", 2), ("ev-id", 1), ("ev-name", 1), ("ev-type", 1),
                            ("ev-xpath", 1)):
            result = await call(self.wire, "ui_events", {"action": "read", "buffer_id": name})
            calls.append(result)
            read = checked(result, "PASS")
            flow_body(read, buffer=name, event_count=count, dropped=0)

        paged_read = await call(self.wire, "ui_events",
                               {"action": "read", "buffer_id": "ev-page"})
        calls.append(paged_read)
        paged_body = checked(paged_read, "PASS")
        flow_body(paged_body, buffer="ev-page", event_count=1, dropped=0)
        require(
            event_shapes(paged_body, kind="ev-page") == [f"{CHANGED}:enabled"],
            f"the paged buffer kept the wrong event: {paged_body.get('events')}",
        )

        # A wait on a quiet cursor must time out, and must not borrow the retained events.
        quiet_wait = await call(
            self.wire, "ui_monitor_wait",
            {"monitor_id": "monitor", "after_cursor": 2, "timeout_ms": 150,
             "poll_interval_ms": 5},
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

        # The bounded timeout is boundary evidence, not change evidence.
        return calls, [quiet_wait]

    async def after_restore(self) -> tuple[list[Call], list[Call]]:
        """The reverse transition, retention above the cursor, and retirement of the buffers."""
        if self.fallback:
            return await self._refused_reads(), []
        calls: list[Call] = []

        discovery = {"automation_id": CHANGED, "root_id": "NoMonitorFixtureRoot", "timeout": 8.0}
        discover_id = await self.wire.begin("tools/call", {"name": "ui_wait_for", "arguments": discovery})
        reverse = await call(self.wire, "ui_monitor_wait",
                             {"monitor_id": "monitor", "after_cursor": 2, "timeout_ms": 5000, "poll_interval_ms": 5})
        calls.append(reverse)
        discovery_response = await self.wire.response(discover_id)
        missing = Call("ui_wait_for", discovery, {"id": discover_id}, discovery_response)
        require((missing.error or "").startswith("Element not found within 8.0s."),
                f"independent discovery did not complete as a search miss: {discovery_response}")
        body = checked(reverse, "PASS")
        monitor_body(body, monitor="monitor", cursor=2, event_count=2, oldest=1, next_cursor=4,
                     stale=False, dropped=0, retained=4)
        require(
            event_shapes(body, kind="reverse") == [f"{CHANGED}:enabled", f"removed:{ADDED}"],
            f"reverse monitor events are wrong: {body.get('events')}",
        )
        require(
            body["events"][0]["changes"]["enabled"] == {"before": False, "after": True},
            "the restored control did not report enabled false->true",
        )

        # The one-event page now holds only the newest transition, so an older cursor is stale.
        stale = await call(self.wire, "ui_monitor_poll",
                           {"monitor_id": "mon-page", "after_cursor": 0})
        calls.append(stale)
        stale_body = checked(stale, "PASS")
        monitor_body(stale_body, monitor="mon-page", cursor=0, event_count=1, oldest=2,
                     next_cursor=2, stale=True, dropped=1, retained=1)
        require(
            event_shapes(stale_body, kind="mon-page") == [f"{CHANGED}:enabled"],
            f"the paged monitor kept the wrong reverse event: {stale_body.get('events')}",
        )

        whole = await call(self.wire, "ui_events", {"action": "read", "buffer_id": "ev"})
        calls.append(whole)
        full = checked(whole, "PASS")
        flow_body(full, buffer="ev", event_count=4, dropped=0)
        require(
            event_shapes(full, kind="ev")
            == [f"{CHANGED}:enabled", f"added:{ADDED}", f"{CHANGED}:enabled", f"removed:{ADDED}"],
            f"the buffer did not retain both transitions in order: {full.get('events')}",
        )

        ev_page = await call(self.wire, "ui_events", {"action": "read", "buffer_id": "ev-page"})
        calls.append(ev_page)
        flow_body(checked(ev_page, "PASS"), buffer="ev-page", event_count=1, dropped=1)

        boundaries: list[Call] = []
        for name in BUFFER_NAMES:
            result = await call(self.wire, "ui_events", {"action": "stop", "buffer_id": name})
            boundaries.append(result)
            stopped = checked(result, "PASS")
            require(
                stopped.get("buffer_id") == name
                and stopped.get("dropped_count") == (1 if name == "ev-page" else 0),
                f"{name}: wrong stop envelope: {stopped}",
            )

        # A current cursor is not stale and delivers nothing new; the monitors outlive the buffers.
        current = await call(self.wire, "ui_monitor_events",
                             {"monitor_id": "monitor", "after_cursor": 4})
        boundaries.append(current)
        monitor_body(checked(current, "PASS"), monitor="monitor", cursor=4, event_count=0,
                     oldest=1, next_cursor=4, stale=False, dropped=0, retained=4)
        survivor = await call(self.wire, "ui_monitor_events",
                              {"monitor_id": "mon-id", "after_cursor": 1})
        boundaries.append(survivor)
        monitor_body(checked(survivor, "PASS"), monitor="mon-id", cursor=1, event_count=0,
                     oldest=1, next_cursor=1, stale=False, dropped=0, retained=1)
        gone = await call(self.wire, "ui_monitor_poll", {"monitor_id": "ev", "after_cursor": 0})
        boundaries.append(gone)
        require(
            refusal(gone, "event buffer not found").get("available_buffers")
            == ["mon-id", "mon-name", "mon-page", "mon-type", "mon-xpath", "monitor"],
            "a stopped buffer was still listed",
        )

        # The cancel comes last: nothing after it depends on the monitor still being quiet.
        boundaries.extend(await cancelled_wait(self.wire))
        return calls, boundaries

    async def _refused_reads(self) -> list[Call]:
        """Every reader on a bridge-less peer answers the released missing-buffer refusal."""
        return await missing(self.wire, "fallback")


def ordered(calls: list[Call]) -> list[Call]:
    """One call per request id, in the order this peer issued them."""
    seen: dict[int, Call] = {}
    for item in calls:
        identity = item.request.get("id")
        require(type(identity) is int, f"{item.name} has no request id in the case record")
        seen.setdefault(identity, item)
    return [seen[identity] for identity in sorted(seen)]


def reply(call_: Call) -> dict:
    """One real reply, transport error included exactly as it arrived.

    A cancelled wait has no result at all, so it must never be read through ``.body`` or
    ``.envelope``; its error is preserved verbatim instead.
    """
    error = call_.response.get("error")
    if error is not None:
        return {"error": error}
    result = call_.response.get("result", {})
    if result.get("isError") is True:
        return {"error": result}
    return call_.envelope


def outcome(call_: Call) -> str:
    """One reply's outcome, coarse enough that two peers' transports stay comparable."""
    if call_.response.get("error") is not None:
        return "refused"
    if call_.response.get("result", {}).get("isError") is True:
        return "refused"
    return call_.body.get("status") or "empty"


def case_facts(calls: list[Call]) -> dict:
    """Stable facts for one case: the same on both peers, and the answers the receipt re-derives."""
    return {
        "requests": len(calls),
        "tools": sorted({item.name for item in calls}),
        "outcomes": [outcome(item) for item in calls],
        "answers": [reply(item) for item in calls],
    }


class SessionRecorder(Recorder):
    """The one collector of a peer's session: its tool rows and both of its case rows.

    One peer issues the full evidence sequence in one session: the pre-start refusals, every
    buffer start, the single change and its monitors, the single restore and its reverse
    monitors, the stops, the cancel and the post-stop retirement. Those calls are kept here
    and turned into the 43 frozen profiles and the two AC rows only after the session has
    retired, so a case never claims a call that happened after it.
    """

    def __init__(self, framework: str, side: str, cell: str = "primary"):
        super().__init__(framework, side, cell)
        self.tool_calls: list[Call] = []
        self.effects: list[Call] = []
        self.boundaries: list[Call] = []

    def collect(self, calls: list[Call], *, effects: bool) -> None:
        """Route one group of this peer's calls to the tool rows and to the case that needs it."""
        self.tool_calls.extend(calls)
        (self.effects if effects else self.boundaries).extend(calls)

    def finish(self) -> None:
        """Record the 43 frozen profiles, then both cases, from this peer's own calls."""
        for name in CARD_TOOLS:
            grouped = ordered([item for item in self.tool_calls if item.name == name])
            require(bool(grouped), f"{self.side} peer never exercised {name}")
            record_tool_rows(self, name, grouped,
                             f"{name} answered on the owned scene")
        for key, calls in (("AC-035-1", self.effects), ("AC-035-2", self.boundaries)):
            collected = ordered(calls)
            require(bool(collected), f"{self.side} peer collected no call for {key}")
            self.record(
                key,
                f"{key} composed from this peer's own {len(collected)} calls in issue order",
                case_facts(collected),
                collected,
            )


def rows_for(name: str, calls: list[Call], observed: str) -> dict[str, dict]:
    """One `tool:<name>` row plus one `tool:<name>/<property>` row for every frozen property.

    Each property is bound to a call that really carried it and to the answer that call
    produced, so a profile cannot be claimed from a shared query path alone. A property no
    call exercised is a genuine gap and refuses the record instead of being skipped.
    """
    require(bool(calls), f"{name} was never called")
    rows = {f"tool:{name}": {"observed": observed, "calls": calls,
                             "facts": {"answers": [reply(item) for item in calls]}}}
    for prop in KEYS[name]:
        bound = [item for item in calls if prop in item.arguments]
        require(bool(bound), f"{name} never exercised the frozen property {prop!r}")
        rows[f"tool:{name}/{prop}"] = {
            "observed": observed,
            "facts": {
                "answers": [reply(item) for item in bound],
                "argument": {prop: bound[0].arguments[prop]},
            },
            "calls": bound,
        }
    return rows


def record_tool_rows(recorder: Recorder, name: str, calls: list[Call], observed: str) -> None:
    for key, row in rows_for(name, calls, observed).items():
        recorder.record(key, row["observed"], row["facts"], row["calls"])


if __name__ == "__main__":
    raise SystemExit(
        "tests/native_monitor_consumer.py is driven by the hosted read runner through "
        "tests/native_snapshot_consumer.py; it never launches or listens on its own."
    )
