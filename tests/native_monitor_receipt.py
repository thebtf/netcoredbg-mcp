"""Turn the NCD-035 read diagnostic into per-profile evidence a fresh judge can replay.

Nothing here trusts the capture's own summary. Every claimed reply is re-read from the frames
that peer really exchanged, every claimed transition is bound to the owned fixture's witness
log at the request boundary that observed it, and a capture that never exercised one frozen
tool argument is refused rather than reported as a qualification.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from .native_replacement_verify import check_equal, encoded, frozen, load, require, save
from .native_window_discovery_consumer import Call
from .native_window_read_pair import drained

CARD = "NCD-035"
PLATFORM = "windows-x64"
TOOLS = (
    "ui_events",
    "ui_monitor_events",
    "ui_monitor_poll",
    "ui_monitor_start",
    "ui_monitor_wait",
    "ui_snapshot",
    "ui_diff",
)
MONITORS = frozenset(
    {"ui_events", "ui_monitor_events", "ui_monitor_poll", "ui_monitor_start", "ui_monitor_wait"}
)
CASES = ("AC-035-1", "AC-035-2")
CELLS = ("primary", "fallback")
SIDES = ("reference", "candidate")
STORED = {"reference": "reference", "candidate": "actual"}
ROOT = "SnapshotGroup"
CHANGED = "SnapshotChanged"
KEPT = "SnapshotKept"
ADDED = "SnapshotAdded"
CONTROLS = frozenset({ROOT, CHANGED, KEPT, ADDED})
REFUSALS = frozenset({"backend-refusal", "missing-capture", "missing-name", "duplicate"})
DUPLICATE_BUFFER = "event buffer already exists"
DUPLICATE_SNAPSHOT = "snapshot name already exists"
WAIT_TIMEOUT = "ui monitor wait timed out"
MISSING_BUFFER = "event buffer not found"
MISSING_SNAPSHOT = "snapshot not found"
BLOCKED_BACKEND = "pywinauto"
FOCUS_TARGETS = {"snapshot-focus-changed": CHANGED, "snapshot-focus-kept": KEPT}
SCENES = frozenset({"main", "snapshot-sample", "snapshot-change", "snapshot-restore", *FOCUS_TARGETS})


def profiles():
    """Every frozen tool of this card, then every top-level argument each one publishes."""
    definitions = frozen("catalog")["catalog"]["tools"]
    absent = [tool for tool in TOOLS if tool not in definitions]
    require(not absent, f"the frozen catalog does not publish {absent}, so the card cannot be covered")
    return [
        key
        for tool in TOOLS
        for key in (
            "tool:" + tool,
            *(f"tool:{tool}/{arg}" for arg in definitions[tool]["inputSchema"]["properties"]),
        )
    ]


def _header(stamp, expected_card):
    require(
        stamp.get("card") == expected_card and stamp.get("platform") == PLATFORM,
        "wrong monitor cell",
    )
    require(
        stamp.get("scope") == "qualification",
        "the diagnostic was captured outside the qualification cell, so it cannot qualify the card",
    )
    return {key: stamp[key] for key in ("card", "platform", "sourceSha", "packageSha256")}


def _locator(key):
    return "traces/" + key.replace(":", "-").replace("/", "-") + ".json"


def _label(cell, side):
    return ("fallback-" if cell == "fallback" else "") + "wpf-" + side


def _dict(value, label):
    require(isinstance(value, dict) and value, label)
    if not isinstance(value, dict) or not value:
        raise ValueError(label)
    return value


def _list(value, label):
    require(isinstance(value, list) and value, label)
    if not isinstance(value, list) or not value:
        raise ValueError(label)
    return value


class Capture:
    """One captured diagnostic directory, read once and re-checked on every claim."""

    require_focus_diff = True

    def __init__(self, output: Path, stamp: dict, *, expected_card=CARD):
        self.output = output
        self.stamp = stamp
        self.header = _header(stamp, expected_card)
        self.budget = [64 * 1024**2]
        self._wires: dict[tuple[str, str], tuple[dict, list]] = {}
        self._witnesses: dict[tuple[str, str, str], list] = {}
        self._comparisons: dict[str, dict] | None = None
        self._scenes: dict[tuple[str, str], list] = {}
        self._lifetimes = {}

    def bounded(self, path: Path):
        require(
            path.is_file() and 0 < path.stat().st_size <= 4 * 1024**2,
            f"missing or oversized {path.name}",
        )
        self.budget[0] -= path.stat().st_size
        require(self.budget[0] >= 0, "the retained monitor evidence exceeds its total budget")
        return path

    def identity(self):
        check_equal(load(self.bounded(self.output / "identity.json")), self.stamp, "installed monitor identity")
        summary = load(self.bounded(self.output / "summary.json"))
        check_equal({key: summary[key] for key in self.stamp}, self.stamp, "monitor capture summary")
        require(summary.get("errors") == {}, f"the capture recorded failures: {summary.get('errors')}")
        require(
            sorted(summary.get("comparedProfiles") or []) == sorted(CELLS),
            f"the capture did not compare both installed cells: {summary.get('comparedProfiles')}",
        )

    def lifetime(self, side):
        if side not in self._lifetimes:
            self._lifetimes[side] = load(self.bounded(self.output / f"lifetime-{side}.json"))
        return self._lifetimes[side]

    def comparisons(self):
        if self._comparisons is None:
            self._comparisons = {
                cell: load(self.bounded(self.output / f"{cell}-comparison.json")) for cell in CELLS
            }
        return self._comparisons

    def wire(self, cell, side):
        key = (cell, side)
        if key not in self._wires:
            index = {}
            frames = load(self.bounded(self.output / f"{_label(cell, side)}-wire.json"))
            for frame in frames:
                message = json.loads(frame["text"])
                identity = message.get("id")
                if not isinstance(identity, int):
                    continue
                slot = (frame["direction"], identity)
                require(slot not in index, f"{cell}/{side}: duplicate wire identity {identity}")
                index[slot] = message
            self._wires[key] = (index, frames)
        return self._wires[key]

    def witnesses(self, cell, side, kind):
        key = (cell, side, kind)
        if key not in self._witnesses:
            path = self.bounded(self.output / f"{_label(cell, side)}-{kind}-witnesses.jsonl")
            with path.open(encoding="utf-8") as stream:
                self._witnesses[key] = [json.loads(line) for line in stream]
        return self._witnesses[key]

    def scene(self, cell, side):
        """The fixture's own control states for one peer, in the order that peer's receiver applied them.

        Each peer runs its own fixture process, so a witness log only speaks for the peer whose
        sessions asked for it.
        """
        key = (cell, side)
        if key in self._scenes:
            return self._scenes[key]
        marks = []
        for line in self.witnesses(cell, side, "fixture"):
            label = line.get("label")
            if label not in SCENES:
                continue
            raw = line.get("observation")
            require(
                isinstance(raw, dict)
                and raw.get("schemaVersion") == 1
                and raw.get("exitRequested") is False
                and type(raw.get("pid")) is int
                and raw["pid"] > 0
                and type(raw.get("seq")) is int,
                f"{cell}/{side}: malformed {label} fixture witness",
            )
            require(
                raw.get("processStartTicks"),
                f"{cell}/{side}: the {label} witness has no birth identity",
            )
            controls = raw.get("snapshotControls")
            require(
                isinstance(controls, dict)
                and ROOT in controls
                and all(type(value) is bool for value in controls.values()),
                f"{cell}/{side}: the {label} witness did not publish the owned scene's controls",
            )
            request = line.get("nextRequest")
            marks.append(
                {
                    "label": label,
                    "request": request if type(request) is int else None,
                    "seq": raw["seq"],
                    "pid": raw["pid"],
                    "started": raw["processStartTicks"],
                    "controls": controls,
                    "focused": raw.get("snapshotFocusedId"),
                }
            )
        require(marks, f"{cell}/{side}: the capture retained no fixture witness")
        require(
            len({(mark["pid"], mark["started"]) for mark in marks}) == 1,
            f"{cell}/{side}: the scene witnesses came from different fixture windows",
        )
        self._scenes[key] = marks
        return marks

    def base(self, cell, side, label):
        """The state the fixture published before it took any request: no boundary, by design."""
        matches = [
            mark for mark in self.scene(cell, side) if mark["label"] == label and mark["request"] is None
        ]
        require(
            len(matches) == 1,
            f"{cell}/{side}: expected one unbracketed {label} witness, found {len(matches)}",
        )
        return matches[0]

    def bracketed(self, cell, side, label):
        """One scene witness that names the request boundary it was observed at.

        ``nextRequest`` is the id of the request the peer issued *after* the witness was taken, so
        the call carrying that id is the first one that can see the new state.
        """
        matches = [mark for mark in self.scene(cell, side) if mark["label"] == label]
        require(len(matches) >= 1, f"{cell}/{side}: the fixture published no {label} witness")
        boundaries = [mark for mark in matches if mark["request"] is not None]
        require(
            len(boundaries) == 1,
            f"{cell}/{side}: expected one bracketed {label} witness, found {len(boundaries)}",
        )
        return boundaries[0]

    def peer_calls(self, cell, side):
        """One peer's own tool calls, in the order that peer issued them."""
        return peer_calls(self, cell, side)

    def processes(self, cell, side):
        record = load(self.bounded(self.output / f"{_label(cell, side)}-processes.json"))
        require(drained(record), f"{cell}/{side}: owned processes did not exit cleanly")
        return record

    def decoy(self, cell, side):
        """The foreign window's own two acknowledgements, before and after the peer's work."""
        events = self.witnesses(cell, side, "decoy")
        before = [item for item in events if item.get("label") == "before-snapshots"]
        after = [item for item in events if item.get("label") == "after-snapshots"]
        require(len(before) == 1 and len(after) == 1, f"{cell}/{side}: the decoy was not bracketed twice")
        first, second = before[0], after[0]
        for item in (first, second):
            raw = _dict(item.get("observation"), f"{cell}/{side}: the decoy published no observation")
            require(
                raw.get("role") == "decoy" and raw.get("visible") is True,
                f"{cell}/{side}: the foreign window was not a visible decoy",
            )
            require(
                type(raw.get("pid")) is int and raw["pid"] > 0 and raw.get("processStartTicks"),
                f"{cell}/{side}: the foreign window published no identity",
            )
            require(
                type(raw.get("sampledSeq")) is int and raw.get("seq") == raw["sampledSeq"],
                f"{cell}/{side}: the decoy did not acknowledge the sample it was asked for",
            )
            require(type(item.get("nextRequest")) is int, f"{cell}/{side}: the decoy sample is not bracketed")
        require(
            second["observation"]["sampledSeq"] == first["observation"]["sampledSeq"] + 1,
            f"{cell}/{side}: the decoy samples were not consecutive acknowledgements",
        )
        require(
            second["nextRequest"] >= first["nextRequest"],
            f"{cell}/{side}: the decoy samples are not in the order they were taken",
        )
        identity = lambda raw: (raw["pid"], raw["processStartTicks"], raw.get("handle"))
        a, b = identity(first["observation"]), identity(second["observation"])
        require(a == b and str(a[2]).isdecimal() and int(a[2]) > 0,
                f"{cell}/{side}: decoy process incarnation or window handle changed")
        return {"pid": a[0], "handle": a[2]}

    # ── the one comparison file both peers are stored in ───────────────────────

    def samples(self, cell, key):
        sample = self.comparisons()[cell].get(key)
        if not isinstance(sample, list) or not sample:
            raise ValueError(f"{cell}/{key}: the capture recorded no comparison for this profile")
        return sample

    def sides(self, cell, key):
        """Both peers' calls for one key, proven against the frames each peer exchanged."""
        calls: dict[str, list[Call]] = {side: [] for side in SIDES}
        recorded: dict[str, list] = {side: [] for side in SIDES}
        observed = []
        wires = {side: self.wire(cell, side)[0] for side in SIDES}
        samples = self.samples(cell, key)
        for sample in samples:
            require(
                sample.get("framework") == "wpf",
                f"{cell}/{key}: this card runs on the owned WPF scene only",
            )
            text = sample.get("observed")
            require(isinstance(text, str) and text.strip(), f"{cell}/{key}: the sample observed nothing")
            observed.append(text)
            for side in SIDES:
                capture = _dict(
                    sample.get(STORED[side]), f"{cell}/{key}/{side}: the sample has no {side} side"
                )
                facts = _dict(capture.get("facts"), f"{cell}/{key}/{side}: the sample recorded no reply")
                if "answers" in facts:
                    recorded[side].extend(facts["answers"])
                else:
                    recorded[side].append(facts.get("answer"))
                for pair in _list(capture.get("calls"), f"{cell}/{key}/{side}: no recorded call"):
                    calls[side].append(_call(pair, wires[side], f"{cell}/{key}/{side}"))
        for side in SIDES:
            require(calls[side], f"{cell}/{key}/{side}: the peer recorded no call")
            check_equal(
                recorded[side],
                [answer(call) for call in calls[side]],
                f"{cell}/{key}/{side}: the recorded replies are not the ones exchanged",
            )
        requests = [
            frame
            for sample in samples
            for frame in (sample.get("request") or {}).get("calls") or ()
        ]
        check_equal(
            [call.request for call in calls["candidate"]],
            requests,
            f"{cell}/{key}: the candidate's requests are not the recorded request list",
        )
        return calls, observed


def _call(pair, index, label):
    request = _dict(pair.get("request"), f"{label}: the capture recorded a non-call frame")
    require(request.get("method") == "tools/call", f"{label}: not a tool call")
    identity = request.get("id")
    require(type(identity) is int, f"{label}: a recorded call has no request id")
    params = _dict(request.get("params"), f"{label}: a call carries no params")
    name = params.get("name")
    if not isinstance(name, str) or name not in TOOLS:
        raise ValueError(f"{label}: unrelated tool {name!r} was recorded")
    arguments = _dict(params.get("arguments"), f"{label}: a call has no arguments")
    check_equal(index.get(("sent", identity)), request, f"{label} request {identity}")
    check_equal(index.get(("received", identity)), pair.get("response"), f"{label} reply {identity}")
    return Call(name, arguments, request, pair["response"])


# ── one reply, re-derived ───────────────────────────────────────────────────────


def _elements(body, fields):
    rows = body.get("elements")
    require(isinstance(rows, list), "the reply carries no element rows")
    requested = set(fields)
    seen: dict[str, dict] = {}
    for row in rows:
        require(isinstance(row, dict), "malformed element row")
        identity = row.get("element_id")
        require(isinstance(identity, str) and identity, "an element row has no reported id")
        require(identity not in seen, f"the reply reported {identity} twice")
        require(identity in CONTROLS, f"the reply reported a control outside the owned scene: {identity}")
        require(
            set(row) - {"element_id"} == requested,
            f"an element row leaked or dropped a named field: {sorted(set(row) - {'element_id'})}",
        )
        for name, value in row.items():
            if name != "element_id":
                require(type(value) is bool, "a captured field is not the fixture's boolean state")
        seen[identity] = {name: value for name, value in row.items() if name != "element_id"}
    return seen


def _snapshot(call):
    body = call.body
    require(body.get("status") == "PASS", f"ui_snapshot answered {body.get('status')!r}: {body}")
    fields = list(call.arguments.get("fields") or ())
    require(body.get("snapshot") == call.arguments.get("snapshot"), "the capture name differs from the request")
    require(body.get("fields") == fields, "the capture fields differ from the request")
    rows = _elements(body, fields)
    limit = call.arguments.get("max_results")
    require(
        body.get("returned_count") == len(rows)
        and type(body.get("element_count")) is int
        and body["element_count"] >= len(rows)
        and body.get("omitted_count") == body["element_count"] - len(rows),
        "a capture dropped or invented rows",
    )
    if limit is None:
        require(body["element_count"] == len(rows), "an unbounded capture omitted rows")
    elif limit > 0:
        require(len(rows) <= limit, "a capture exceeded the requested max_results")
    return rows


def _diff(call):
    body = call.body
    require(body.get("status") == "PASS", f"ui_diff answered {body.get('status')!r}: {body}")
    fields = list(call.arguments.get("fields") or ())
    require(
        body.get("before") == call.arguments.get("before")
        and body.get("after") == call.arguments.get("after")
        and body.get("fields") == fields,
        "the diff belongs to another capture or field list",
    )
    added, removed, changed = body.get("added"), body.get("removed"), body.get("changed")
    require(
        all(isinstance(rows, list) for rows in (added, removed, changed)),
        "a diff body has no membership or change list",
    )
    deltas: dict[str, dict] = {}
    for row in changed:
        require(isinstance(row, dict), "malformed change row")
        identity, changes = row.get("element_id"), row.get("changes")
        require(isinstance(identity, str) and identity, "a change row has no reported id")
        require(isinstance(changes, dict) and changes, "a change row reports nothing")
        require(set(changes) <= set(fields), "a diff compared an unrequested field")
        for delta in changes.values():
            require(
                isinstance(delta, dict)
                and set(delta) == {"before", "after"}
                and all(type(value) is bool for value in delta.values())
                and delta["before"] != delta["after"],
                "a change row reports no transition",
            )
        require(identity not in deltas, f"a diff reported {identity} twice")
        deltas[identity] = changes
    membership = [row.get("element_id") for row in added]
    require(all(isinstance(item, str) and item for item in membership), "an added row has no id")
    require(not set(membership) & set(deltas), "one element was reported both as added and changed")
    return {
        "added": membership,
        "removed": [row.get("element_id") for row in removed],
        "changed": deltas,
    }


def _events(body):
    events = body.get("events")
    require(isinstance(events, list), "the reply carries no event list")
    require(body.get("event_count") == len(events), "the reported event count differs from the list")
    shapes, deltas, membership, previous_values, sequence = [], {}, {}, {}, 0
    for event in events:
        require(isinstance(event, dict), "malformed event")
        kind = event.get("kind")
        require(kind in {"changed", "added", "removed"}, f"unknown event kind {kind!r}")
        if kind == "changed":
            identity, changes = event.get("element_id"), event.get("changes")
            require(isinstance(identity, str) and identity, "a changed event has no reported id")
            require(isinstance(changes, dict) and changes, "a changed event reports nothing")
            for delta in changes.values():
                require(
                    isinstance(delta, dict)
                    and set(delta) == {"before", "after"}
                    and delta["before"] != delta["after"],
                    "a changed event reports no transition",
                )
            for field, delta in changes.items():
                key = (identity, field)
                require(key not in previous_values or previous_values[key] == delta["before"],
                        f"a duplicated or discontinuous change for {identity}.{field}")
                previous_values[key] = delta["after"]
            deltas.setdefault(identity, []).append(changes)
        else:
            element = event.get("element")
            require(isinstance(element, dict), "a membership event has no element")
            identity = element.get("element_id")
            require(isinstance(identity, str) and identity, "a membership event has no reported id")
            require(membership.get(identity) != kind, f"a duplicated {kind} event for {identity}")
            membership[identity] = kind
            for key in [key for key in previous_values if key[0] == identity]:
                del previous_values[key]
        if "sequence" in event:
            require(
                type(event["sequence"]) is int and event["sequence"] > sequence,
                "the retained events are not in ingested order",
            )
            sequence = event["sequence"]
        shapes.append(f"{kind}:{identity}")
    return shapes, deltas


def _cursors(body, identity, requested):
    cursor = body.get("cursor")
    integral = type(cursor) is int or (type(cursor) is float and cursor.is_integer())
    require(integral and cursor == requested, f"{identity}: cursor differs from request")
    for name in ("next_cursor", "oldest_cursor", "retained_event_count", "dropped_count"):
        require(type(body.get(name)) is int and body[name] >= 0, f"{identity}: missing or negative {name}")
    require(
        body["retained_event_count"] >= body.get("event_count", 0),
        f"{identity}: the retained count is below the returned page",
    )
    require(
        body["oldest_cursor"] <= body["next_cursor"] + 1,
        f"{identity}: the retained cursor window is inverted",
    )
    stale = body["retained_event_count"] != 0 and body["cursor"] < body["oldest_cursor"] - 1
    require(bool(body.get("stale_cursor")) is stale, f"{identity}: the stale flag disagrees with its cursor")


def _evidence_ref(body, kind, identity):
    refs = body.get("evidence_refs")
    require(
        isinstance(refs, list)
        and len(refs) == 1
        and refs[0].get("kind") == kind
        and refs[0].get("ref") == f"{kind}:{identity}"
        and refs[0].get("summary")
        == f"events={body.get('event_count')} dropped={body.get('dropped_count')}",
        f"{identity}: wrong evidence reference: {refs}",
    )


def _start(call):
    body = call.body
    key = "monitor_id" if call.name == "ui_monitor_start" else "buffer_id"
    identity = call.arguments.get(key)
    require(body.get("status") == "PASS", f"{call.name} answered {body.get('status')!r}: {body}")
    require(body.get(key) == identity, f"{call.name} stored another name")
    require(body.get("source") == "polling", f"{call.name} did not report the released polling source")
    require(
        body.get("fields") == (call.arguments.get("fields") or ["focus", "selection", "text"])
        and body.get("event_count") == 0
        and body.get("dropped_count") == 0
        and body.get("cursor") == 0
        and body.get("next_cursor") == 0
        and body.get("oldest_cursor") == 1
        and body.get("stale_cursor") is False,
        f"{call.name} did not start from an empty baseline: {body}",
    )
    return body


def _page(call):
    """A reader's answer. Only a monitor reports cursors; a plain buffer reports its whole history."""
    body = call.body
    monitor = call.name != "ui_events"
    key = "monitor_id" if monitor else "buffer_id"
    identity = call.arguments.get(key)
    require(body.get("status") == "PASS", f"{call.name} answered {body.get('status')!r}: {body}")
    require(body.get("source") == "polling", f"{call.name} did not report the released polling source")
    require(body.get(key) == identity, f"{call.name} answered for another name")
    shapes, deltas = _events(body)
    if monitor:
        _cursors(body, identity, call.arguments.get("after_cursor", 0))
    else:
        require(
            body.get("event_count") == len(body["events"]) and type(body.get("dropped_count")) is int,
            "a buffer read reported counters that disagree with its events",
        )
    _evidence_ref(body, "ui_monitor" if monitor else "ui_events", identity)
    return {"shapes": shapes, "deltas": deltas, "body": body, "monitor": monitor}


def _stop(call):
    body = call.body
    identity = call.arguments.get("buffer_id")
    require(body.get("status") == "PASS", f"a buffer stop was refused: {body}")
    require(body.get("buffer_id") == identity and body.get("source") == "polling", "the stop named another buffer")
    for name in ("event_count", "dropped_count", "next_cursor", "oldest_cursor"):
        require(type(body.get(name)) is int and body[name] >= 0, f"{identity}: the stop dropped {name}")
    require("events" not in body, "a stopped buffer still returned events")
    return {'body': body, 'shapes': [], 'deltas': {}}


def _timeout(call):
    body = call.body
    require(body.get("status") == "BLOCKED", f"{call.name} did not report its bounded block: {body}")
    require(body.get("reason") == WAIT_TIMEOUT, f"{call.name} blocked for another reason: {body.get('reason')!r}")
    require(body.get("monitor_id") == call.arguments.get("monitor_id"), "bounded wait named another monitor")
    require(body.get("next_step"), "the blocked wait offered no next step")
    require(body.get("event_count") == 0, "a timed-out wait borrowed retained events")
    _cursors(body, call.arguments.get("monitor_id"), call.arguments.get("after_cursor", 0))
    require(body.get("stale_cursor") is False, "a timed-out wait reported a stale cursor")
    return body


def _duplicate(call, reason, key):
    """A documented refusal of a name that is already taken, with the names still available."""
    body = call.body
    require(
        body.get("status") == "FAIL" and body.get("reason") == reason,
        f"{call.name} refused a repeat with {body}",
    )
    names = body.get(key)
    require(
        isinstance(names, list) and names and all(isinstance(item, str) for item in names),
        f"{call.name} refused a repeat without the names it still holds",
    )
    require(names == sorted(names), f"{call.name} listed its available names out of order")
    require(
        body.get("snapshot") == call.arguments.get("snapshot")
        if key == "available_snapshots"
        else body.get("buffer_id") == call.arguments.get("buffer_id"),
        f"{call.name} refused a repeat for another name",
    )
    return body


def _backend_refusal(call):
    body = call.body
    require(
        body.get("status") == "BLOCKED"
        and body.get("unsupported") is True
        and body.get("backend") == BLOCKED_BACKEND
        and body.get("elements") == [],
        f"{call.name} did not report the released optional-backend refusal: {body}",
    )
    require(
        isinstance(body.get("reason"), str) and body["reason"].strip(),
        f"{call.name} refused without a reason",
    )
    return body


def _missing(call, reason, key):
    body = call.body
    require(body.get("status") == "FAIL" and body.get("reason") == reason, f"{call.name} refused with {body}")
    names = body.get(key)
    require(
        isinstance(names, list) and all(isinstance(item, str) for item in names),
        f"{call.name} refused without its available names",
    )
    require(names == sorted(names), f"{call.name} listed its available names out of order")
    return body


def outcome(call):
    """The reply exactly as the wire carried it: transport error, tool error, or a tool body."""
    response = call.response
    error = response.get("error")
    if isinstance(error, dict):
        return {"kind": "transport-error", "error": error, "body": None}
    result = response.get("result")
    require(isinstance(result, dict), f"{call.name} answered without a result: {response}")
    if result.get("isError") is True:
        return {"kind": "tool-error", "error": result, "body": None}
    return {"kind": "body", "error": None, "body": call.body}


def answer(call):
    """The reply as the capture records it: the tool envelope, or the refusal that replaced it."""
    reply = outcome(call)
    if reply["kind"] == "body":
        return call.envelope
    return {"error": reply["error"]}


def shape(call, cell):
    """Classify one reply by what it actually was, then by the tool that produced it.

    The outcome is decided before the success branch: a `ui_diff` in an idle session is a
    missing capture, a stop of a name the session no longer holds is a missing buffer, and a
    cancelled wait is neither a page nor the released timeout.
    """
    reply = outcome(call)
    require(reply["kind"] == "body", f"{cell}: unexpected transport failure for {call.name}: {reply['error']}")

    body = reply["body"]
    status = body.get("status")
    if status == "BLOCKED" and body.get("unsupported") is True:
        return {"kind": "backend-refusal", "body": _backend_refusal(call)}
    if status == "BLOCKED":
        require(
            body.get("reason") == WAIT_TIMEOUT,
            f"{cell}: {call.name} blocked for an unknown reason: {body}",
        )
        return {"kind": "timeout", "body": _timeout(call)}
    if status == "FAIL":
        reason = body.get("reason")
        if reason == DUPLICATE_BUFFER:
            return {"kind": "duplicate", "body": _duplicate(call, DUPLICATE_BUFFER, "available_buffers")}
        if reason == DUPLICATE_SNAPSHOT:
            return {"kind": "duplicate", "body": _duplicate(call, DUPLICATE_SNAPSHOT, "available_snapshots")}
        if reason == MISSING_SNAPSHOT:
            missing = _missing(call, MISSING_SNAPSHOT, "available_snapshots")
            require(
                missing.get("before") == call.arguments.get("before")
                and missing.get("after") == call.arguments.get("after"),
                "the diff refusal names another pair of captures",
            )
            if cell == "fallback":
                require(missing["available_snapshots"] == [], "a refused capture was still listed as saved")
            return {"kind": "missing-capture", "body": missing}
        if reason == MISSING_BUFFER:
            missing = _missing(call, MISSING_BUFFER, "available_buffers")
            if cell == "fallback":
                require(missing["available_buffers"] == [], "a refused start still listed a stored name")
            return {"kind": "missing-name", "body": missing}
        raise ValueError(f"{cell}: {call.name} refused with an unknown reason: {body}")

    require(status == "PASS", f"{cell}: {call.name} answered {status!r}: {body}")
    if call.name == "ui_snapshot":
        return {"kind": "capture", "rows": _snapshot(call), "body": body}
    if call.name == "ui_diff":
        return {"kind": "diff", **_diff(call)}
    action = call.arguments.get("action")
    if call.name == "ui_monitor_start" or (call.name == "ui_events" and action == "start"):
        return {"kind": "start", "body": _start(call)}
    if call.name == "ui_events" and action == "stop":
        return {"kind": "stop", **_stop(call)}
    return {"kind": "page", **_page(call)}


def _tool_calls(calls, key):
    tool, _, parameter = key.removeprefix("tool:").partition("/")
    return [call for call in calls if call.name == tool and (not parameter or parameter in call.arguments)]


def _pair(cell, key, sides):
    """Both peers, asked the same question in one cell, must answer with the same shapes."""
    requests = {side: [(c.name, c.arguments) for c in sides[side]] for side in SIDES}
    check_equal(requests["candidate"], requests["reference"], f"{cell}/{key}: ordered requested operations and arguments")
    facts = {side: [shape(call, cell) for call in sides[side]] for side in SIDES}
    for side in SIDES:
        require(facts[side], f"{cell}/{key}/{side}: the peer's profile produced no reply")
        if cell == "fallback":
            require(
                all(item["kind"] in REFUSALS for item in facts[side]),
                f"{cell}/{key}/{side}: the bridge-less peer claimed a positive effect",
            )
        else:
            require(
                any(item["kind"] not in REFUSALS for item in facts[side]),
                f"{cell}/{key}/{side}: {_names(sides[side])} never produced its released answer",
            )
    check_equal(
        [item["kind"] for item in facts["reference"]],
        [item["kind"] for item in facts["candidate"]],
        f"{cell}/{key}: the installed peers answered different kinds",
    )
    check_equal(
        [answer(call) for call in sides["reference"]],
        [answer(call) for call in sides["candidate"]],
        f"{cell}/{key}: the installed peers recorded different answers",
    )
    return facts


def _names(calls):
    return "/".join(sorted({call.name for call in calls}))


# ── the fixture's own timeline ──────────────────────────────────────────────────

SCENE_FIELD = "enabled"


def _controls(rows):
    """The owned scene's controls as a capture reported them, for the one field the case needs."""
    state = {}
    for identity, fields in rows.items():
        require(
            SCENE_FIELD in fields,
            f"the capture did not report {SCENE_FIELD} for {identity}, so it cannot witness the scene",
        )
        state[identity] = fields[SCENE_FIELD]
    return state


def timeline(capture, cell, side):
    """The scene states this peer's own fixture published, with the request that can see each.

    ``nextRequest`` is the id of the first request issued after the fixture applied the action,
    so a state becomes visible at that id. The diagnostic may change and restore the control
    several times in one process; each cycle is its own transition, and a capture is read
    against the latest state at its own boundary.
    """
    base = capture.base(cell, side, "main")
    marks = capture.scene(cell, side)
    transitions = [
        mark
        for mark in marks
        if mark["label"] in ("snapshot-change", "snapshot-restore") and mark["request"] is not None
    ]
    require(transitions, f"{cell}/{side}: the fixture published no transition this peer could see")
    states = []
    current = dict(base["controls"])
    last_seq, last_request = base["seq"], 0
    for mark in transitions:
        require(
            mark["seq"] > last_seq and mark["request"] > last_request,
            f"{cell}/{side}: the fixture's transitions are not in the order it applied them",
        )
        following = dict(mark["controls"])
        added = sorted(set(following) - set(current))
        removed = sorted(set(current) - set(following))
        changed = {
            name: {SCENE_FIELD: {"before": current[name], "after": following[name]}}
            for name in set(current) & set(following)
            if current[name] != following[name]
        }
        require(
            bool(added or removed or changed),
            f"{cell}/{side}: the fixture published a {mark['label']} that changed nothing",
        )
        states.append(
            {
                "label": mark["label"],
                "request": mark["request"],
                "seq": mark["seq"],
                "before": current,
                "after": following,
                "added": added,
                "removed": removed,
                "changed": changed,
            }
        )
        current = following
        last_seq, last_request = mark["seq"], mark["request"]
    return base, states


def _state_at(base, states, identity):
    """The scene state in effect for a request, and whether any transition had happened yet."""
    state = base["controls"]
    for transition in states:
        if transition["request"] <= identity:
            state = transition["after"]
    return state


def _captured(cell, side, calls):
    """Every named capture this peer stored, with the request that saw it."""
    rows = {}
    for call in calls:
        item = shape(call, cell)
        if item["kind"] != "capture":
            continue
        name = call.arguments.get("snapshot")
        require(isinstance(name, str) and name, f"{cell}/{side}: a capture stored no name")
        require(name not in rows, f"{cell}/{side}: the capture {name} was stored twice")
        rows[name] = {"request": call.request["id"], "rows": item["rows"], "arguments": call.arguments}
    return rows


def _scene_wide(arguments):
    """A capture of the whole scene names only its root; a selector capture reports one control."""
    return not (set(arguments) - {"snapshot", "fields", "root_id"})


def _case_effects(capture, cell, side):
    """AC-035-1, proved once per peer from that peer's own wire and timeline."""
    calls = capture.peer_calls(cell, side)
    require(calls, f"{cell}/{side}: the case recorded no reply")
    if cell == "fallback":
        require(all(call.arguments.get("fields") == [SCENE_FIELD] for call in calls if call.name == "ui_diff"),
                f"{cell}/{side}: unsupported fallback diff fields")
        require(
            all(shape(call, cell)["kind"] in REFUSALS for call in calls),
            f"{cell}/{side}: the bridge-less peer claimed an observation it cannot make",
        )
        return {"kind": "refused", "replies": len(calls), "primaryEffects": 0}

    base, states = timeline(capture, cell, side)
    require(
        base["controls"] == {ROOT: True, CHANGED: True, KEPT: True},
        f"{cell}/{side}: the fixture did not start from its documented controls: {base['controls']}",
    )
    forwards = [item for item in states if item["label"] == "snapshot-change"]
    reverses = [item for item in states if item["label"] == "snapshot-restore"]
    require(forwards, f"{cell}/{side}: the fixture never applied the change this case is about")
    require(reverses, f"{cell}/{side}: the fixture never restored the control it changed")
    for item in forwards:
        require(
            item["changed"].get(CHANGED)
            == {SCENE_FIELD: {"before": True, "after": False}}
            and item["added"] == [ADDED]
            and not item["removed"],
            f"{cell}/{side}: the fixture's forward transition is not the documented one: {item}",
        )
    for item in reverses:
        require(
            item["changed"].get(CHANGED)
            == {SCENE_FIELD: {"before": False, "after": True}}
            and item["removed"] == [ADDED]
            and not item["added"],
            f"{cell}/{side}: the fixture's reverse transition is not the documented one: {item}",
        )

    captures = _captured(cell, side, calls)
    require(captures, f"{cell}/{side}: this peer took no named capture")
    for name, item in captures.items():
        truth = _state_at(base, states, item["request"])
        for element, fields in item["rows"].items():
            require(
                element in truth,
                f"{cell}/{side}: the capture {name} reports {element}, which the fixture did not hold",
            )
            require(
                fields[SCENE_FIELD] is truth[element],
                f"{cell}/{side}: the capture {name} reports {element}.{SCENE_FIELD}="
                f"{fields[SCENE_FIELD]}, but the fixture held {truth[element]}",
            )
        if _scene_wide(item["arguments"]):
            require(
                set(item["rows"]) == set(truth),
                f"{cell}/{side}: the capture {name} did not report the whole scene: "
                f"{sorted(item['rows'])} vs {sorted(truth)}",
            )

    initial = next((name for name, item in captures.items() if item["request"] <= states[0]["request"]), None)
    if initial is not None:
        require(
            _controls(captures[initial]["rows"]) == base["controls"],
            f"{cell}/{side}: the baseline capture disagrees with the fixture's starting controls",
        )

    _, frames = capture.wire(cell, side)
    positions = {(f["direction"], json.loads(f["text"]).get("id")): i for i, f in enumerate(frames)}
    diffs, focus = [], 0
    for call in calls:
        item = shape(call, cell)
        if item["kind"] != "diff":
            continue
        before, after = call.arguments.get("before"), call.arguments.get("after")
        require(
            before in captures and after in captures,
            f"{cell}/{side}: the diff compares a capture this peer never stored: {before}/{after}",
        )
        require(all(positions["received", captures[name]["request"]] < positions["sent", call.request["id"]]
                    for name in (before, after)), f"{cell}/{side}: diff requested before its source capture returned")
        left = _state_at(base, states, captures[before]["request"])
        right = _state_at(base, states, captures[after]["request"])
        fields = call.arguments.get("fields")
        require(fields in ([SCENE_FIELD], ["focus"]), f"{cell}/{side}: unsupported diff fields")
        if fields == ["focus"]:
            left, right = _focus_states(capture, cell, side, captures[before], captures[after])
            focus += 1
        expected = _expected_diff(left, right, fields[0])
        require(
            item["added"] == expected["added"]
            and item["removed"] == expected["removed"]
            and item["changed"] == expected["changed"],
            f"{cell}/{side}: the diff {before}->{after} does not match the fixture's own states: "
            f"{item} vs {expected}",
        )
        diffs.append({"before": before, "after": after, **expected})
    require(diffs, f"{cell}/{side}: this peer recorded no diff")
    if cell == "primary" and capture.require_focus_diff:
        require(focus, f"{cell}/{side}: this peer never compared the focus its captures hold")
    require(
        any(not item["added"] and not item["removed"] and not item["changed"] for item in diffs),
        f"{cell}/{side}: this peer never compared two captures of one unchanged scene",
    )
    require(
        any(item["added"] == [ADDED] and item["changed"] for item in diffs),
        f"{cell}/{side}: this peer never compared the scene before and after the change",
    )

    pages = [shape(call, cell) for call in calls]
    delivered = [page for page in pages if page["kind"] == "page"]
    for page, call in zip(delivered, [call for call in calls if shape(call, cell)["kind"] == "page"]):
        page["request"] = call.request["id"]
    require(delivered, f"{cell}/{side}: this peer read no monitor, so its events are unproved")
    seen_forward = _explained(cell, side, states, delivered, forwards, forward=True)
    seen_reverse = _explained(cell, side, states, delivered, reverses, forward=False)
    require(seen_forward and seen_reverse, f"{cell}/{side}: the peer's monitors missed a transition")

    return {
        "kind": "observed",
        "transitions": len(states),
        "captures": len(captures),
        "diffs": len(diffs),
        "forward": len(seen_forward),
        "reverse": len(seen_reverse),
    }


def _focus_states(capture, cell, side, before, after):
    marks = [mark for mark in capture.scene(cell, side) if mark["label"] in FOCUS_TARGETS]
    require([mark["label"] for mark in marks] == list(FOCUS_TARGETS) and marks[0]["seq"] < marks[1]["seq"]
            and before["request"] < after["request"], f"{cell}/{side}: missing or reordered focus transfer")
    states = []
    for mark, sample in zip(marks, (before, after)):
        target = FOCUS_TARGETS[mark["label"]]
        require(mark["request"] == sample["request"] and mark["focused"] == target
                and mark["controls"] == _controls(sample["rows"]) == {ROOT: True, CHANGED: True, KEPT: True},
                f"{cell}/{side}: focus witness does not belong to the captured scene")
        state = {key: key == target for key in mark["controls"]}
        require(all(sample["rows"][key].get("focus") is value for key, value in state.items()),
                f"{cell}/{side}: capture disagrees with fixture focus")
        states.append(state)
    return states


def _expected_diff(left, right, field=SCENE_FIELD):
    """The difference the released projection must report between two scene states."""
    added = sorted(set(right) - set(left))
    removed = sorted(set(left) - set(right))
    changed = {
        name: {field: {"before": left[name], "after": right[name]}}
        for name in set(left) & set(right)
        if left[name] != right[name]
    }
    return {"added": added, "removed": removed, "changed": changed}


def _explained(cell, side, states, pages, transitions, *, forward):
    """Every delivered event is explained by a witnessed transition, and each transition once."""
    first = {}
    for page in pages:
        body = page["body"]
        if body.get("monitor_id") == "monitor":
            for event in body["events"]:
                sequence = event.get("sequence")
                require(type(sequence) is int, "root monitor event lacks its sequence")
                previous, _ = first.setdefault(sequence, (event, page["request"]))
                require(previous == event, "root monitor rewrote a delivered sequence")
    explained = []
    for transition in transitions:
        delta = transition["changed"][CHANGED]
        membership = "added" if forward else "removed"
        end = next((s["request"] for s in states if s["request"] > transition["request"]), None)
        new = [(e, request) for e, request in first.values() if request >= transition["request"]
               and (end is None or request < end)]
        changed_at = [r for e, r in new if e["kind"] == "changed" and e.get("element_id") == CHANGED
                      and e.get("changes") == delta]
        member_at = [r for e, r in new if e["kind"] == membership and e.get("element", {}).get("element_id") == ADDED]
        matched = max(changed_at[0], member_at[0]) if len(changed_at) == len(member_at) == 1 else None
        require(
            matched is not None,
            f"{cell}/{side}: no monitor of this peer reported the fixture's "
            f"{transition['label']} at request {transition['request']}",
        )
        explained.append(matched)
    for page in pages:
        for label in page.get("shapes") or ():
            kind, _, identity = label.partition(":")
            if kind == "changed":
                for delta in page["deltas"][identity]:
                    require(any(item["request"] <= page["request"] and item["changed"].get(identity) == delta
                                for item in states), f"{cell}/{side}: event has no earlier fixture transition: {delta}")
            else:
                require(
                    any(item["request"] <= page["request"] and identity in item[kind] for item in states),
                    f"{cell}/{side}: request {page['request']} reported a {kind} with no earlier fixture transition: "
                    f"{label}",
                )
    return explained


def _cancellations(capture, cell, side):
    """Match the terminal cancellation and require bounded same-session recovery."""
    index, frames = capture.wire(cell, side)
    positions, tools, cancels = {}, [], []
    for pos, frame in enumerate(frames):
        message = json.loads(frame["text"])
        direction, key = frame["direction"], message.get("id")
        if type(key) is int:
            positions[direction, key] = pos
        if direction == "sent" and message.get("method") == "tools/call":
            tools.append((pos, key))
        if direction == "sent" and message.get("method") == "notifications/cancelled":
            cancels.append((pos, message))
    observations = []
    for pos, cancel in cancels:
        key = cancel.get("params", {}).get("requestId")
        request = index.get(("sent", key), {}) if type(key) is int else {}
        params = request.get("params", {})
        args = params.get("arguments", {})
        require(params.get("name") == "ui_monitor_wait" and args.get("timeout_ms") == 30_000,
                f"{cell}/{side}: not this peer's own cancelled wait: {key}")
        require(positions["sent", key] < pos < positions.get(("received", key), len(frames)),
                f"{cell}/{side}: cancellation was not sent after the wait and before any response")
        ack = index.get(("received", key))
        if ack is None:
            # The same stdio registration may receive an abandoned A1 reply after reopening A2.
            suffix = capture.output / f"lifetime-{side}.json"
            if suffix.is_file():
                trace = capture.lifetime(side)
                require(trace["wires"]["A"] == frames, "late reply belongs to a different registration")
                late = [json.loads(f["text"]) for f in trace["wires"]["A2"] if f["direction"] == "received"]
                found = [msg for msg in late if msg.get("id") == key]
                require(len(found) <= 1, "duplicate late cancellation reply")
                ack = next(iter(found), None)
        require(ack == {"jsonrpc": "2.0", "id": key, "error": {"code": 0, "message": "Request cancelled"}},
                f"{cell}/{side}: expected the recorded legacy cancellation response, got {ack}")
        cursor = {"monitor_id": args.get("monitor_id"), "after_cursor": args.get("after_cursor")}
        require(cursor == {"monitor_id": "monitor", "after_cursor": 4}, "cancelled another monitor or cursor")
        barrier = [rid for issued, rid in tools if positions["sent", key] < issued < pos]
        require(len(barrier) == 2, f"{cell}/{side}: no live history and window read while wait was outstanding")
        bid = barrier[0]
        req = index["sent", bid]
        res = index.get(("received", bid))
        require(req["params"] == {"name": "ui_monitor_events", "arguments": cursor} and res is not None
                and positions["received", bid] < pos, f"{cell}/{side}: no reply to the pre-cancel history read")
        require(_page(Call("ui_monitor_events", cursor, req, res))["body"]["next_cursor"] == 4,
                "wait was not on the retained cursor")
        query_id = barrier[1]
        qr, qp = index["sent", query_id], index.get(("received", query_id))
        query_args = {"automation_id": KEPT, "fields": ["enabled"]}
        require(qr["params"] == {"name": "ui_query", "arguments": query_args} and qp is not None
                and positions["received", bid] < positions["sent", query_id] < positions["received", query_id] < pos,
                f"{cell}/{side}: owned window read did not return before cancellation")
        query = Call("ui_query", query_args, qr, qp)
        require(query.error is None and query.body.get("status") == "PASS"
                and query.body.get("elements") == [{"element_id": KEPT, "enabled": True}],
                f"{cell}/{side}: expected a live read of the retained control")
        next_two = [(p, i) for p, i in tools if p > pos][:2]
        require(len(next_two) == 2, f"{cell}/{side}: no same-session recovery after cancel")
        start = frames[pos].get("monotonicNs")
        require(type(start) is int, "cancel has no observed timestamp")
        last, last_time, recovery = pos, start, []
        for (sent, rid), name in zip(next_two, ("ui_monitor_events", "ui_monitor_poll"), strict=True):
            req = index["sent", rid]
            res = index.get(("received", rid))
            require(last < sent and req["params"] == {"name": name, "arguments": cursor} and res is not None,
                    f"{cell}/{side}: cancellation was not followed by a fresh {name} on the same monitor")
            current = Call(name, cursor, req, res)
            data = _page(current)["body"]
            require(data["next_cursor"] == data["cursor"] == 4 and data["retained_event_count"] == 4
                    and data["event_count"] == data["dropped_count"] == 0 and data["oldest_cursor"] == 1,
                    f"{cell}/{side}: cancellation lost or duplicated retained history")
            last = positions["received", rid]
            when = frames[last].get("monotonicNs")
            require(sent < last and type(when) is int and last_time <= when <= start + 8_000_000_000,
                    f"{cell}/{side}: recovery did not complete inside the cancellation observation window")
            last_time = when
            recovery.append({"request": req, "response": res})
        exclusive = next(((p, i) for p, i in tools if p > last), None)
        require(exclusive is not None, f"{cell}/{side}: no exclusive window operation following recovery")
        issued, eid = exclusive
        req, res = index["sent", eid], index.get(("received", eid))
        require(req["params"] == {"name": "ui_snapshot", "arguments": {"snapshot": "again", "fields": ["enabled"], "root_id": ROOT}}
                and res is not None, f"{cell}/{side}: no new exclusive snapshot after recovery")
        fresh = Call("ui_snapshot", req["params"]["arguments"], req, res)
        require(_snapshot(fresh) == {element: {"enabled": True} for element in (ROOT, CHANGED, KEPT)},
                f"{cell}/{side}: resumed snapshot did not read the restored fixture")
        end = positions["received", eid]
        when = frames[end].get("monotonicNs")
        require(issued < end and type(when) is int and last_time <= when <= start + 8_000_000_000,
                f"{cell}/{side}: cancelled wait retained the window slot")
        observations.append({"request": request, "notification": cancel, "response": ack,
                             "recovery": recovery, "exclusiveSnapshot": {"request": req, "response": res},
                             "elapsedNs": when - start})
    require(len(observations) <= 1, f"{cell}/{side}: repeated cancellation of the owned wait")
    return observations


def _delivered(cell, side, calls):
    """Every event one peer was handed, keyed by the cursor identity the release documents."""
    pages = []
    for call in calls:
        item = shape(call, cell)
        if item["kind"] != "page":
            continue
        body = item["body"]
        pages.append(
            {
                "request": call.request["id"],
                "name": call.arguments.get("monitor_id") or call.arguments.get("buffer_id"),
                "monitor": item["monitor"],
                "cursor": call.arguments.get("after_cursor", 0) if item["monitor"] else None,
                "next": body.get("next_cursor"),
                "events": body.get("event_count") or 0,
                "shapes": item["shapes"],
                "sequences": [
                    event["sequence"] for event in body.get("events") or () if "sequence" in event
                ],
            }
        )
    return pages


def _deduplicated(cell, side, pages):
    """Nothing is delivered twice inside one delivery, and no page reaches below its cursor.

    Re-reading a historical cursor legitimately returns the same events again, so a sequence is
    only a duplicate when it repeats inside one answer or when a page hands back an event at or
    below the cursor it was asked from.
    """
    delivered = 0
    for page in pages:
        require(
            page["name"],
            f"{cell}/{side}: request {page['request']} read a page without naming its buffer",
        )
        sequences = page["sequences"]
        if page["monitor"]:
            require(
                len(sequences) == page["events"],
                f"{cell}/{side}: request {page['request']} carried a partial event list",
            )
            require(
                len(sequences) == len(set(sequences)),
                f"{cell}/{side}: request {page['request']} delivered one event twice: {sequences}",
            )
            require(
                sequences == sorted(sequences),
                f"{cell}/{side}: request {page['request']} did not deliver its events in order",
            )
        if page["monitor"]:
            require(
                isinstance(page["cursor"], (int, float)) and not isinstance(page["cursor"], bool) and type(page["next"]) is int,
                f"{cell}/{side}: request {page['request']} reported no cursor window",
            )
            require(
                all(sequence > page["cursor"] for sequence in sequences),
                f"{cell}/{side}: request {page['request']} delivered an event at or below its cursor",
            )
        delivered += page["events"]
    return delivered


def _retired_listing(call, body, stopped_at):
    gone = {name for identity, name in stopped_at.items() if identity < call.request["id"]}
    leftover = gone.intersection(body["available_buffers"])
    require(not leftover, f"request {call.request['id']} still listed a buffer stopped earlier: {sorted(leftover)}")


def _case_boundaries(capture, cell, side):
    """AC-035-2, proved once per peer: each refusal below is this peer's own."""
    calls = capture.peer_calls(cell, side)
    require(calls, f"{cell}/{side}: the case recorded no reply")
    facts = [(call, shape(call, cell)) for call in calls]
    wire, frames = capture.wire(cell, side)
    stops = [key for (direction, key), msg in wire.items() if direction == "sent"
             and msg.get("method") == "tools/call" and msg.get("params", {}).get("name") == "stop_debug"]
    require(len(stops) == 1, f"{cell}/{side}: no unique stop boundary")
    stop = stops[0]
    response = wire.get(("received", stop), {})
    stopped_call = Call("stop_debug", {}, wire[("sent", stop)], response)
    require(outcome(stopped_call)["kind"] == "body" and stopped_call.body.get("success") is True,
            f"{cell}/{side}: session retirement was not confirmed")
    returned = next(i for i, frame in enumerate(frames) if frame["direction"] == "received"
                    and json.loads(frame["text"]).get("id") == stop)
    subsequent = {json.loads(frame["text"]).get("id") for frame in frames[returned + 1:]
                  if frame["direction"] == "sent"}
    following = [(c, i) for c, i in facts if c.request["id"] in subsequent]
    for field, kind in (("available_buffers", "missing-name"), ("available_snapshots", "missing-capture")):
        readers = [item for call, item in following if (call.name in MONITORS) == (kind == "missing-name")]
        require(readers and all(item["kind"] == kind and item["body"].get(field) == [] for item in readers),
                f"{cell}/{side}: no post-stop empty {field} for every reader")
    if cell == "fallback":
        require(
            all(item["kind"] in REFUSALS for _, item in facts),
            f"{cell}/{side}: the bridge-less peer claimed an effect it cannot produce",
        )
        return {"kind": "refused", "replies": len(calls), "refused": len(facts)}

    require(
        any(item["kind"] == "timeout" for _, item in facts),
        f"{cell}/{side}: this peer recorded no bounded wait timeout",
    )
    require(
        any(item["kind"] == "page" and item["body"].get("event_count") == 0 for _, item in facts),
        f"{cell}/{side}: this peer recorded no empty poll",
    )
    require(
        any(item["kind"] == "page" and item["body"].get("event_count", 0) > 0 for _, item in facts),
        f"{cell}/{side}: this peer was never delivered an event at all",
    )

    pages = _delivered(cell, side, calls)
    require(pages, f"{cell}/{side}: this peer reported no page")
    delivered = _deduplicated(cell, side, pages)

    stopped = [
        call
        for call in calls
        if call.name == "ui_events"
        and call.arguments.get("action") == "stop"
        and shape(call, cell)["kind"] == "stop"
    ]
    require(stopped, f"{cell}/{side}: this peer never stopped a buffer")
    stopped_at = {call.request["id"]: call.arguments.get("buffer_id") for call in stopped}

    missing = [(call, item) for call, item in facts if item["kind"] == "missing-name"]
    require(missing, f"{cell}/{side}: this peer recorded no stale or foreign handle")
    for call, item in missing:
        _retired_listing(call, item["body"], stopped_at)
    require(
        any(item["body"].get("available_buffers") == [] for _, item in missing),
        f"{cell}/{side}: after its session retired this peer still listed a buffer",
    )
    require(
        any(item["body"].get("available_buffers") for _, item in missing),
        f"{cell}/{side}: no live name was ever listed, so retirement cannot be told from an empty store",
    )

    cancelled = _cancellations(capture, cell, side)
    require(cancelled, f"{cell}/{side}: this peer never cancelled its own bounded wait")

    foreign = capture.decoy(cell, side)
    fixture = capture.base(cell, side, "main")
    require(
        foreign["pid"] != fixture["pid"],
        f"{cell}/{side}: the independently observed decoy is the owned fixture",
    )
    return {
        "kind": "observed",
        "timeouts": sum(1 for _, item in facts if item["kind"] == "timeout"),
        "emptyPolls": sum(
            1 for _, item in facts if item["kind"] == "page" and item["body"].get("event_count") == 0
        ),
        "deliveredEvents": delivered,
        "missingNames": len(missing),
        "cancellations": len(cancelled),
        "cancellationTrace": cancelled,
        "stops": len(stopped),
        "foreignPid": foreign["pid"],
    }


def _case(capture, key, cell, side):
    if key == "AC-035-1":
        return _case_effects(capture, cell, side)
    return _case_boundaries(capture, cell, side)


# ── records, index and summary ──────────────────────────────────────────────────


PEERS = {"reference": "reference", "actual": "candidate"}


def peer_calls(capture: "Capture", cell, side):
    """One peer's own tool calls, in the order that peer issued them.

    The capture records each tool under the profiles it exercised, and a profile row holds the
    calls of that row alone. The peer's wire is the complete record, so a case reads it instead
    of stitching one slice per profile.
    """
    index, frames = capture.wire(cell, side)
    cancelled = {row["request"]["id"] for row in _cancellations(capture, cell, side)}
    calls = []
    for frame in frames:
        if frame["direction"] != "sent":
            continue
        message = json.loads(frame["text"])
        if message.get("method") != "tools/call":
            continue
        identity = message.get("id")
        if identity in cancelled:
            continue  # Both transport variants are retained verbatim in the cancellation trace.
        reply = index.get(("received", identity))
        require(reply is not None, f"{cell}/{side}: call {identity} was never answered")
        params = message.get("params") or {}
        if params.get("name") not in TOOLS:
            # The peer also starts and stops its own debuggee; only this card's tools are evidence.
            continue
        calls.append(Call(params["name"], params.get("arguments") or {}, message, reply))
    require(calls, f"{cell}/{side}: the wire carried no call of this card's tools")
    require(
        [call.request["id"] for call in calls] == sorted(call.request["id"] for call in calls),
        f"{cell}/{side}: the wire's calls are not in the order it issued them",
    )
    return calls


def _overlapping_discovery(capture, cell, side):
    index, frames = capture.wire(cell, side)
    positions = {(f["direction"], m["id"]): i for i, f in enumerate(frames)
                 if type((m := json.loads(f["text"])).get("id")) is int}
    search = [(key, req) for (direction, key), req in index.items() if direction == "sent"
              and req.get("params") == {"name": "ui_wait_for", "arguments": {
                  "automation_id": CHANGED, "root_id": "NoMonitorFixtureRoot", "timeout": 8.0}}]
    require(len(search) == 1, f"{cell}/{side}: missing independent discovery")
    search_id, req = search[0]
    res = index.get(("received", search_id), {})
    require((Call("ui_wait_for", req["params"]["arguments"], req, res).error or "").startswith("Element not found within 8.0s."),
            f"{cell}/{side}: search response did not come from the requested miss")
    got = [(key, r) for (direction, key), r in index.items() if direction == "sent" and r.get("params") == {
        "name": "ui_monitor_wait", "arguments": {"monitor_id": "monitor", "after_cursor": 2,
                                                   "timeout_ms": 5000, "poll_interval_ms": 5}}]
    require(len(got) == 1, f"{cell}/{side}: missing overlapping monitor request")
    wait_id, wait = got[0]
    require(positions["sent", search_id] < positions["sent", wait_id]
            < positions.get(("received", wait_id), -1) < positions["received", search_id],
            f"{cell}/{side}: monitor never sampled while discovery was pending")
    page = _page(Call("ui_monitor_wait", wait["params"]["arguments"], wait, index["received", wait_id]))
    require(page["body"]["next_cursor"] == 4 and page["body"]["event_count"] == 2,
            f"{cell}/{side}: overlapping wait did not deliver the fixture transition")


def _record(capture, key):
    """One trace record: this profile's requests, both peers' answers, and the case it proves."""
    requests, cells, fixtures = [], {}, {}
    tool = key.startswith("tool:")
    for cell in CELLS:
        calls, _ = capture.sides(cell, key)
        exercised = {side: _tool_calls(calls[side], key) if tool else calls[side] for side in SIDES}
        for side, subset in exercised.items():
            require(
                subset,
                f"{cell}/{key}/{side}: the peer never exercised this profile, so it cannot be claimed",
            )
        _pair(cell, key, exercised if tool else calls)
        if key == "AC-035-1" and cell == "primary":
            for side in SIDES:
                _overlapping_discovery(capture, cell, side)
        side_answers = {
            side: {
                "calls": [call.request["id"] for call in exercised[side]],
                "answers": [answer(call) for call in exercised[side]],
            }
            for side in SIDES
        }
        if tool:
            cells[cell] = side_answers
        else:
            fixtures[cell] = {"sides": side_answers}
            fixtures[cell]["claims"] = {
                side: _case(capture, key, cell, side) for side in SIDES
            }
        requests.extend(call.request for side in SIDES for call in exercised[side])
    require(requests, f"{key}: the profile recorded no request")

    observed = []
    for cell in CELLS:
        for sample in capture.samples(cell, key):
            observed.append(f"{cell}: {sample['observed']}")
    record = {
        "id": key,
        "observed": " | ".join(observed),
        "request": {"calls": requests},
        "fixture": fixtures,
    }
    for stored, side in PEERS.items():
        answers = {
            cell: (cells[cell][side] if tool else fixtures[cell]["sides"][side])
            for cell in CELLS
        }
        record[stored] = {"cells": answers}
    if key == "AC-035-2":
        record["registrationTraces"] = {side: f"lifetime-{side}.json" for side in SIDES}
    return record


def _index_row(record):
    return {
        "id": record["id"],
        "source": _locator(record["id"]),
        "observed": record["observed"],
        "status": "PRODUCT_WORKS",
    }


def _summary(stamp, rows):
    return {
        **stamp,
        "coverage": {"tools": list(TOOLS), "prompts": [], "resources": []},
        "artifact": f"{CARD}-{PLATFORM}-{stamp['runId']}-{stamp['attempt']}",
        "ownedCleanup": True,
        "cases": [rows[key] for key in CASES],
    }


def _coverage(capture):
    comparisons = capture.comparisons()
    present = {key for cell in CELLS for key in comparisons[cell]}
    required = [*CASES, *profiles()]
    absent = sorted(set(required) - present)
    require(
        not absent,
        f"the capture exercised {len(present & set(required))} of {len(required)} required "
        f"profiles, so the card is not qualified: {absent[:10]}",
    )
    extra = sorted(present - set(required))
    require(not extra, f"the capture recorded profiles outside the frozen card: {extra[:10]}")
    for tool in TOOLS:
        for cell in CELLS:
            require(f"tool:{tool}" in comparisons[cell], f"the {cell} backend never exercised {tool}")
    return required


def replay_groups(capture: Capture) -> dict:
    """Replay both monitor cases and group frozen tool and argument rows without a receipt."""
    capture.identity()
    keys = _coverage(capture)
    for cell in CELLS:
        for side in SIDES:
            cleanup = capture.processes(cell, side)
            foreign = capture.decoy(cell, side)
            fixture = capture.base(cell, side, "main")
            require(
                foreign["pid"] == cleanup["decoy"]["pid"] and foreign["pid"] != fixture["pid"],
                f"{cell}/{side}: the decoy witness did not identify the retired decoy process",
            )
    groups = {name: [] for name in TOOLS}
    for key in keys:
        record = _record(capture, key)
        if key in CASES:
            continue
        for stored, side in PEERS.items():
            for cell, reply in record[stored]["cells"].items():
                label = _label(cell, side)
                reply["receiver"] = {
                    "wire": f"{label}-wire.json",
                    "fixture": f"{label}-fixture-witnesses.jsonl",
                    "decoy": f"{label}-decoy-witnesses.jsonl",
                    "processes": f"{label}-processes.json",
                }
        tool = key.removeprefix("tool:").partition("/")[0]
        groups[tool].append({**record, "status": "PRODUCT_WORKS"})
    return groups


def write_evidence(output: Path, stamp: dict):
    capture = Capture(output, stamp)
    capture.identity()
    required = _coverage(capture)
    (output / "traces").mkdir()
    rows = {}
    for key in required:
        record = _record(capture, key)
        trace = {**capture.header, "records": [record]}
        require(len(encoded(trace)) <= 4 * 1024**2, f"oversized trace for {key}")
        save(output / _locator(key), trace)
        rows[key] = _index_row(record)
    save(output / "profiles.json", {**capture.header, "rows": [rows[key] for key in profiles()]})
    for cell in CELLS:
        for side in SIDES:
            capture.processes(cell, side)
    return verify_evidence(output, stamp)


def recheck_record(capture: Capture, output: Path, key: str) -> dict:
    """Rebuild one saved trace from the capture and refuse it unless it is byte-for-byte that.

    This is the only reading of a trace: a second shape validator would let a trace and the
    capture drift apart while both still looked well-formed.
    """
    expected = _record(capture, key)
    trace = load(capture.bounded(output / _locator(key)))
    check_equal(
        {name: trace[name] for name in capture.header},
        capture.header,
        f"trace provenance {key}",
    )
    check_equal(trace["records"], [expected], f"trace {key} is not what this capture says")
    return expected


def verify_evidence(output: Path, stamp: dict):
    """Recompute every trace from the capture and compare it to the bytes that were written.

    Nothing here re-reads a saved structure into a second set of shape rules: the record is
    rebuilt from the wire and the witness log, so a trace can only pass if it is what this
    capture really says.
    """
    capture = Capture(output, stamp)
    capture.identity()
    required = _coverage(capture)
    index = load(capture.bounded(output / "profiles.json"))
    check_equal({key: index[key] for key in capture.header}, capture.header, "profile index provenance")
    check_equal([row["id"] for row in index["rows"]], profiles(), "monitor profile index")
    rebuilt = {key: _index_row(recheck_record(capture, output, key)) for key in required}
    check_equal(
        index,
        {**capture.header, "rows": [rebuilt[key] for key in profiles()]},
        "monitor profile index",
    )
    for cell in CELLS:
        for side in SIDES:
            capture.processes(cell, side)
    return _summary(stamp, rebuilt)


def _default_start(call, cell):
    if cell == "fallback":
        require(shape(call, cell)["kind"] == "backend-refusal", "unexpected bridge-less start")
        return
    data = _start(call)
    if call.name == "ui_monitor_start":
        require(data.get("buffer_id") == call.arguments["monitor_id"] and type(data.get("baseline_count")) is int
                and data["baseline_count"] == 1, "type selector must resolve only the first matching button")
    else:
        require("monitor_id" not in data and "baseline_count" not in data, "plain buffer reported a monitor baseline")


def verify_selector_options(calls, cell):
    """Judge these reads after cleanup, so one incorrect expectation cannot truncate both original wires."""
    indexed = {}
    for call in calls:
        indexed.setdefault((call.name, encoded(call.arguments)), []).append(call)

    def one(name, args):
        found = indexed.get((name, encoded(args)), [])
        require(len(found) == 1, f"{cell}: missing or repeated {name} {args}")
        return found[0]

    selector = {"root_id": ROOT, "control_type": "Button"}
    for name in ("ui_events", "ui_monitor_start"):
        for mode, option, cap in (("omit", {}, 1.0), ("null", {"fields": None}, 20.0), ("empty", {"fields": []}, 4294967296)):
            key = f"default-{name}-{mode}"
            ident = {"action": "start", "buffer_id": key} if name == "ui_events" else {"monitor_id": key}
            _default_start(one(name, {**ident, **selector, "max_events": cap, **option}), cell)
            if cell == "primary":
                _stop(one("ui_events", {"action": "stop", "buffer_id": key}))
    typed = one("ui_events", {"action": "start", "buffer_id": "type-only", **selector, "fields": ["enabled"]})
    snapshot = one("ui_snapshot", {"snapshot": "type-alone", **selector, "fields": ["enabled"]})
    if cell == "fallback":
        require(all(shape(c, cell)["kind"] == "backend-refusal" for c in (typed, snapshot)), "unsupported selector succeeded")
        return
    _start(typed)
    require(_snapshot(snapshot) == {CHANGED: {"enabled": True}}, "Button selector did not return the first restored button")
    observed = _page(one("ui_events", {"action": "read", "buffer_id": "type-only"}))
    require(observed["body"]["events"] == [{"kind": "changed", "element_id": CHANGED,
            "changes": {"enabled": {"before": True, "after": False}}}], "type-only buffer did not isolate the first button")
    _stop(one("ui_events", {"action": "stop", "buffer_id": "type-only"}))
    key = "default-ui_monitor_start-empty"
    for cursor in (-1, 2.0, 2147483648, 9223372036854775808123):
        body = _page(one("ui_monitor_events", {"monitor_id": key, "after_cursor": cursor}))["body"]
        require(body["next_cursor"] == body["retained_event_count"] == body["dropped_count"] == body["event_count"] == 0
                and body["oldest_cursor"] == 1 and body["stale_cursor"] is False, "new cursor page was not empty")
    _timeout(one("ui_monitor_wait", {"monitor_id": key, "timeout_ms": 0.0, "poll_interval_ms": 20.0, "after_cursor": 2.0}))


def legacy_wire_result(call):
    result = call.response.get("result")
    require(isinstance(result, dict) and set(result) == {"content", "isError"} and type(result["isError"]) is bool,
            f"{call.name}: extra or missing released MCP result member")
    blocks = result["content"]
    require(isinstance(blocks, list) and len(blocks) == 1 and set(blocks[0]) == {"text", "type"}
            and blocks[0]["type"] == "text" and isinstance(blocks[0]["text"], str)
            and isinstance(json.loads(blocks[0]["text"]), dict), f"{call.name}: expected a released JSON text block")


def verify_runtime(capture: Capture) -> None:
    """Check selector options, legacy MCP envelopes and original registration lifetimes."""
    from .native_monitor_lifetime import verify as verify_lifetime

    results = {}
    for side in SIDES:
        for cell in CELLS:
            calls = capture.peer_calls(cell, side)
            verify_selector_options(calls, cell)
            for call in calls:
                legacy_wire_result(call)
        lifetime = capture.lifetime(side)
        require(lifetime["side"] == side and lifetime["wires"]["A"] == capture.wire("primary", side)[1]
                and lifetime["peers"]["A"] == capture.processes("primary", side)["peer"], "unrelated lifetime registration")
        results[side] = verify_lifetime(lifetime)
    check_equal(results["reference"], results["candidate"], "paired monitor lifetimes")


def receipt(output: Path, stamp: dict, archive_sha256: str):
    require(
        isinstance(archive_sha256, str) and re.fullmatch(r"[a-f0-9]{64}", archive_sha256),
        "missing uploaded archive digest",
    )
    capture = Capture(output, stamp)
    retained = load(capture.bounded(output / "reference-retention.json"))
    require(retained.get("version") == "0.23.17" and retained.get("names") == 65
            and retained["logicalUtf8Bytes"] > 16 * 1024**2 and retained["before"] == "s00" and retained["after"] == "s64"
            and retained["changed"] == [{"element_id": "x", "changes": {"value": {"before": 0, "after": 64}}}],
            "released retention boundary not observed")
    verify_runtime(capture)
    result = {**verify_evidence(output, stamp), "archiveSha256": archive_sha256}
    print("NATIVE_REPLACEMENT_EVIDENCE " + json.dumps(result, separators=(",", ":")))
