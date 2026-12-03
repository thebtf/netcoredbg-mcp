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
SCENES = frozenset({"main", "snapshot-sample", "snapshot-change", "snapshot-restore"})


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


def _header(stamp):
    require(stamp.get("card") == CARD and stamp.get("platform") == PLATFORM, "wrong monitor cell")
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

    def __init__(self, output: Path, stamp: dict):
        self.output = output
        self.stamp = stamp
        self.header = _header(stamp)
        self.budget = [64 * 1024**2]
        self._wires: dict[tuple[str, str], tuple[dict, list]] = {}
        self._witnesses: dict[tuple[str, str, str], list] = {}
        self._comparisons: dict[str, dict] | None = None
        self._scenes: dict[tuple[str, str], list] = {}

    def bounded(self, path: Path):
        require(
            path.is_file() and 0 < path.stat().st_size <= 4 * 1024**2,
            f"missing or oversized {path.name}",
        )
        self.budget[0] -= path.stat().st_size
        require(self.budget[0] >= 0, "the retained monitor evidence exceeds its total budget")
        return path

    def identity(self):
        check_equal(load(self.output / "identity.json"), self.stamp, "installed monitor identity")
        summary = load(self.output / "summary.json")
        check_equal({key: summary[key] for key in self.stamp}, self.stamp, "monitor capture summary")
        require(summary.get("errors") == {}, f"the capture recorded failures: {summary.get('errors')}")
        require(
            sorted(summary.get("comparedProfiles") or []) == sorted(CELLS),
            f"the capture did not compare both installed cells: {summary.get('comparedProfiles')}",
        )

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
        return {"pid": first["observation"]["pid"], "handle": first["observation"].get("handle")}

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
                [call.envelope for call in calls[side]],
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
    shapes, deltas, seen, sequence = [], {}, set(), 0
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
            deltas[identity] = changes
        else:
            element = event.get("element")
            require(isinstance(element, dict), "a membership event has no element")
            identity = element.get("element_id")
            require(isinstance(identity, str) and identity, "a membership event has no reported id")
        require((kind, identity) not in seen, f"a duplicated {kind} event for {identity}")
        seen.add((kind, identity))
        if "sequence" in event:
            require(
                type(event["sequence"]) is int and event["sequence"] > sequence,
                "the retained events are not in ingested order",
            )
            sequence = event["sequence"]
        shapes.append(f"{kind}:{identity}")
    return shapes, deltas


def _cursors(body, identity):
    for name in ("cursor", "next_cursor", "oldest_cursor", "retained_event_count", "dropped_count"):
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
        body.get("fields") == call.arguments.get("fields")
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
        _cursors(body, identity)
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
    require(body.get("next_step"), "the blocked wait offered no next step")
    require(body.get("event_count") == 0, "a timed-out wait borrowed retained events")
    _cursors(body, call.arguments.get("monitor_id"))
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


def shape(call, cell):
    """Classify one reply by the cell that asked for it, refusing a claim the cell cannot make."""
    if call.name == "ui_snapshot":
        if cell == "fallback":
            return {"kind": "backend-refusal", "body": _backend_refusal(call)}
        if call.body.get("status") == "FAIL" and call.body.get("reason") == DUPLICATE_SNAPSHOT:
            return {
                "kind": "duplicate",
                "body": _duplicate(call, DUPLICATE_SNAPSHOT, "available_snapshots"),
            }
        return {"kind": "capture", "rows": _snapshot(call)}
    if call.name == "ui_diff":
        if cell == "fallback":
            body = _missing(call, MISSING_SNAPSHOT, "available_snapshots")
            require(body.get("available_snapshots") == [], "a refused capture was still listed as saved")
            require(
                body.get("before") == call.arguments.get("before")
                and body.get("after") == call.arguments.get("after"),
                "the diff refusal names another pair of captures",
            )
            return {"kind": "missing-capture", "body": body}
        return {"kind": "diff", **_diff(call)}
    action = call.arguments.get("action")
    if call.name == "ui_monitor_start" or (call.name == "ui_events" and action == "start"):
        if cell == "fallback":
            return {"kind": "backend-refusal", "body": _backend_refusal(call)}
        return {"kind": "start", "body": _start(call)}
    if call.name == "ui_events" and action == "stop":
        return {"kind": "stop", **_stop(call)}
    if call.name == "ui_monitor_wait" and call.body.get("status") == "BLOCKED":
        return {"kind": "timeout", "body": _timeout(call)}
    if call.body.get("status") == "FAIL" and call.body.get("reason") == DUPLICATE_BUFFER:
        return {"kind": "duplicate", "body": _duplicate(call, DUPLICATE_BUFFER, "available_buffers")}
    if call.body.get("status") == "FAIL" and call.body.get("reason") == DUPLICATE_SNAPSHOT:
        return {"kind": "duplicate", "body": _duplicate(call, DUPLICATE_SNAPSHOT, "available_snapshots")}
    if call.body.get("status") == "FAIL":
        body = _missing(call, MISSING_BUFFER, "available_buffers")
        if cell == "fallback":
            require(body.get("available_buffers") == [], "a refused start still listed a stored name")
        return {"kind": "missing-name", "body": body}
    return {"kind": "page", **_page(call)}


def _tool_calls(calls, key):
    tool, _, parameter = key.removeprefix("tool:").partition("/")
    return [call for call in calls if call.name == tool and (not parameter or parameter in call.arguments)]


def _pair(cell, key, sides):
    """Both peers, asked the same question in one cell, must answer with the same shapes."""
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
        [call.envelope for call in sides["reference"]],
        [call.envelope for call in sides["candidate"]],
        f"{cell}/{key}: the installed peers recorded different answers",
    )
    return facts


def _names(calls):
    return "/".join(sorted({call.name for call in calls}))


# ── the two acceptance cases ────────────────────────────────────────────────────


def _region(calls, boundary):
    """Split one peer's own calls at a witness boundary.

    ``nextRequest`` is the id of the first request the peer issued *after* the fixture took the
    action, so the call carrying that id is already inside the new state: equality belongs to the
    after region.
    """
    before = [call for call in calls if call.request["id"] < boundary]
    after = [call for call in calls if call.request["id"] >= boundary]
    return before, after


SCENE_FIELD = "enabled"


def _controls(rows):
    """The owned scene's control states as a capture reported them, for the one field the case needs."""
    state = {}
    for identity, fields in rows.items():
        require(
            SCENE_FIELD in fields,
            f"the capture did not report {SCENE_FIELD} for {identity}, so it cannot witness the scene",
        )
        state[identity] = fields[SCENE_FIELD]
    return state


def _matches(rows, controls):
    return _controls(rows) == controls


def _case_effects(capture, cell, side, calls):
    """AC-035-1, proved once per peer: this peer saw the fixture's own property change."""
    require(calls, f"{cell}/{side}: the case recorded no reply")
    base = capture.base(cell, side, "main")
    changes = [mark for mark in capture.scene(cell, side) if mark["label"] == "snapshot-change"]
    restores = [mark for mark in capture.scene(cell, side) if mark["label"] == "snapshot-restore"]

    if cell == "fallback":
        # A bridge-less peer cannot observe the owned window, so it must refuse, never claim a change.
        require(
            all(shape(call, cell)["kind"] in REFUSALS for call in calls),
            f"{cell}/{side}: the bridge-less peer claimed an observation it cannot make",
        )
        return {"kind": "refused", "replies": len(calls), "primaryEffects": 0}

    require(changes, f"{cell}/{side}: the fixture never applied the change this case is about")
    require(len(changes) == 1, f"{cell}/{side}: the fixture applied the change {len(changes)} times")
    changed = changes[0]
    require(
        changed["request"] is not None,
        f"{cell}/{side}: the change witness names no request boundary",
    )
    require(
        base["controls"] == {ROOT: True, CHANGED: True, KEPT: True},
        f"{cell}/{side}: the fixture did not start from its documented controls: {base['controls']}",
    )
    require(
        changed["controls"].get(CHANGED) is False
        and changed["controls"].get(ADDED) is True
        and changed["controls"].get(KEPT) is True
        and changed["controls"].get(ROOT) is True,
        f"{cell}/{side}: the fixture did not change one property and insert one node: "
        f"{changed['controls']}",
    )
    require(
        base["seq"] < changed["seq"],
        f"{cell}/{side}: the change witness is not after the starting witness",
    )

    before, after = _region(calls, changed["request"])
    require(before, f"{cell}/{side}: no request was issued before the fixture changed")
    require(after, f"{cell}/{side}: no request was issued after the fixture changed")

    captures = [
        (call.request["id"], item["rows"])
        for call in calls
        if call.name == "ui_snapshot"
        for item in [shape(call, cell)]
        if item["kind"] == "capture"
    ]
    require(captures, f"{cell}/{side}: this peer took no named capture")
    early = [rows for identity, rows in captures if identity < changed["request"]]
    require(early, f"{cell}/{side}: this peer captured nothing before the change")
    require(
        any(_matches(rows, base["controls"]) for rows in early),
        f"{cell}/{side}: its baseline capture disagrees with the fixture's starting controls",
    )
    late = [rows for identity, rows in captures if identity >= changed["request"]]
    require(late, f"{cell}/{side}: this peer captured nothing after the change")
    require(
        any(
            _controls(rows).get(CHANGED) is changed["controls"][CHANGED] and ADDED in rows
            for rows in late
        ),
        f"{cell}/{side}: its capture after the change does not report the changed property and the "
        f"inserted node: {[sorted(rows) for rows in late]}",
    )

    diffs = [
        (call.request["id"], item)
        for call in calls
        if call.name == "ui_diff"
        for item in [shape(call, cell)]
        if item["kind"] == "diff"
    ]
    forward = [
        (identity, item)
        for identity, item in diffs
        if item["added"] == [ADDED] and item["changed"]
    ]
    require(forward, f"{cell}/{side}: its diff never reported the inserted node and the changed control")
    expected: dict = {
        "before": base["controls"][CHANGED],
        "after": changed["controls"][CHANGED],
    }
    for identity, item in forward:
        require(
            identity >= changed["request"],
            f"{cell}/{side}: a diff that reports the change was taken before the fixture changed",
        )
        require(
            item["changed"][CHANGED]["enabled"] == expected,
            f"{cell}/{side}: its diff does not report the property the fixture changed: "
            f"{item['changed'][CHANGED]}",
        )

    started = [call for call in calls if call.name in MONITORS]
    require(
        started,
        f"{cell}/{side}: this peer never read a monitor, so the event half of the change is unproved",
    )
    monitors = [
        shape(call, cell) for call in started if call.request["id"] >= changed["request"]
    ]
    require(
        monitors,
        f"{cell}/{side}: this peer read no monitor after the change, so the change itself is unproved",
    )
    shapes = {item for page in monitors for item in page.get("shapes") or ()}
    require(
        {f"changed:{CHANGED}", f"added:{ADDED}"} <= shapes,
        f"{cell}/{side}: its monitors never reported the change it was asked about: {sorted(shapes)}",
    )
    require(
        any(
            page.get("deltas", {}).get(CHANGED, {}).get("enabled")
            == {"before": base["controls"][CHANGED], "after": changed["controls"][CHANGED]}
            for page in monitors
        ),
        f"{cell}/{side}: no monitor of this peer reported the fixture's own control transition",
    )

    if restores:
        restored = restores[0]
        require(
            len(restores) == 1 and restored["request"] is not None,
            f"{cell}/{side}: the restore witness is ambiguous",
        )
        require(
            changed["seq"] < restored["seq"]
            and changed["request"] <= restored["request"],
            f"{cell}/{side}: the restore witness precedes the change",
        )
        require(
            restored["controls"].get(CHANGED) is True
            and ADDED not in restored["controls"]
            and restored["controls"].get(KEPT) is True,
            f"{cell}/{side}: the fixture did not restore its control: {restored['controls']}",
        )
        back = [
            rows
            for identity, rows in captures
            if identity >= restored["request"] and _matches(rows, restored["controls"])
        ]
        require(back, f"{cell}/{side}: its capture after the restore does not report the restored scene")
        require(
            any(
                page.get("deltas", {}).get(CHANGED, {}).get("enabled")
                == {"before": changed["controls"][CHANGED], "after": restored["controls"][CHANGED]}
                for page in monitors
            ),
            f"{cell}/{side}: no monitor of this peer reported the fixture's reverse transition",
        )
    else:
        require(
            not any(f"removed:{ADDED}" in (page.get("shapes") or ()) for page in monitors),
            f"{cell}/{side}: a removal was reported that the fixture never performed",
        )

    return {
        "kind": "observed",
        "boundary": changed["request"],
        "requests": len(calls),
        "captures": len(captures),
        "diffs": len(diffs),
        "monitors": len(monitors),
        "restored": bool(restores),
    }


def _cancellations(capture, cell, side, calls):
    """This peer's own cancel: a sent wait, a sent cancel for it, and the acknowledgement it got."""
    index, frames = capture.wire(cell, side)
    waits = {
        call.request["id"]
        for call in calls
        if call.name == "ui_monitor_wait" and call.body.get("status") != "PASS"
    }
    found = []
    for frame in frames:
        if frame["direction"] != "sent":
            continue
        message = json.loads(frame["text"])
        if message.get("method") != "notifications/cancelled":
            continue
        target = (message.get("params") or {}).get("requestId")
        require(type(target) is int, f"{cell}/{side}: a cancel named no request")
        require(
            target in waits,
            f"{cell}/{side}: the capture cancelled request {target}, which is not this peer's own wait",
        )
        reply = index.get(("received", target))
        require(reply is not None, f"{cell}/{side}: the cancelled wait {target} was never acknowledged")
        require(
            "error" in reply or (reply.get("result") or {}).get("isError") is True,
            f"{cell}/{side}: the cancelled wait {target} was answered as an ordinary result: {reply}",
        )
        found.append({"request": target, "error": "error" in reply})
    return found


def _delivered(cell, side, calls):
    """Every event one peer was handed, keyed by the cursor identity the release documents.

    A monitor page reports the events above the cursor it was given; a plain buffer read reports
    its whole bounded history, so the same event legitimately appears in two reads of one buffer.
    """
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
                "cursor": body.get("cursor"),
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
    """One peer is never handed the same event twice: by cursor, and by an unexplained repeat."""
    seen: dict[tuple, int] = {}
    delivered = 0
    for page in pages:
        require(
            page["name"],
            f"{cell}/{side}: request {page['request']} read a page without naming its buffer",
        )
        if page["monitor"]:
            require(
                type(page["cursor"]) is int and type(page["next"]) is int,
                f"{cell}/{side}: request {page['request']} reported no cursor window",
            )
            require(
                all(sequence > page["cursor"] for sequence in page["sequences"]),
                f"{cell}/{side}: request {page['request']} delivered an event at or below its cursor",
            )
            require(
                len(page["sequences"]) == page["events"],
                f"{cell}/{side}: request {page['request']} carried a partial sequence list",
            )
            for sequence in page["sequences"]:
                slot = (page["name"], sequence)
                require(
                    slot not in seen,
                    f"{cell}/{side}: sequence {sequence} of {page['name']} was delivered twice "
                    f"(requests {seen.get(slot)} and {page['request']})",
                )
                seen[slot] = page["request"]
            delivered += len(page["sequences"])
        else:
            # A buffer read returns the whole retained history; the same event may appear again
            # only because it is still retained, never appended a second time.
            require(
                len(page["sequences"]) == page["events"],
                f"{cell}/{side}: request {page['request']} carried a partial event list",
            )
            delivered += page["events"]
    # A shape may legitimately recur: the fixture changes a control back, or a later page
    # re-reports a still-matching element. Only a repeated sequence identity is a duplicate.
    for page in pages:
        require(
            len(page["shapes"]) in (0, page["events"]),
            f"{cell}/{side}: request {page['request']} reported a partial shape list",
        )
    return delivered


def _case_boundaries(capture, cell, side, calls):
    """AC-035-2, proved once per peer: each refusal below is this peer's own."""
    require(calls, f"{cell}/{side}: the case recorded no reply")
    facts = [(call, shape(call, cell)) for call in calls]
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
        any(
            item["kind"] == "page" and item["body"].get("event_count") == 0
            for _, item in facts
        ),
        f"{cell}/{side}: this peer recorded no empty poll",
    )
    require(
        any(
            item["kind"] == "page" and item["body"].get("event_count", 0) > 0
            for _, item in facts
        ),
        f"{cell}/{side}: this peer was never delivered an event at all",
    )

    pages = _delivered(cell, side, calls)
    require(pages, f"{cell}/{side}: this peer reported no page")
    delivered = _deduplicated(cell, side, pages)

    stopped = [
        call
        for call in calls
        if call.name == "ui_events" and call.arguments.get("action") == "stop"
        and shape(call, cell)["kind"] == "stop"
    ]
    require(stopped, f"{cell}/{side}: this peer never stopped a buffer")
    stop_ids = {call.request["id"]: call.arguments.get("buffer_id") for call in stopped}

    missing = [(call, item) for call, item in facts if item["kind"] == "missing-name"]
    require(missing, f"{cell}/{side}: this peer recorded no stale or foreign handle")
    # A read taken before the stop may legitimately still list the buffer; anything asked after it
    # must not. The stop's own request id is the boundary, per this peer's wire.
    for call, item in missing:
        listed = set(item["body"].get("available_buffers") or ())
        retired = {
            name for identity, name in stop_ids.items() if identity < call.request["id"]
        }
        require(
            not listed & retired,
            f"{cell}/{side}: request {call.request['id']} still listed a buffer stopped earlier: "
            f"{sorted(listed & retired)}",
        )
    require(
        any(item["body"].get("available_buffers") == [] for _, item in missing),
        f"{cell}/{side}: after its session retired this peer still listed a monitor",
    )
    require(
        any(item["body"].get("available_buffers") for _, item in missing),
        f"{cell}/{side}: no live name was ever listed, so retirement cannot be told from an empty store",
    )

    cancelled = _cancellations(capture, cell, side, calls)
    require(cancelled, f"{cell}/{side}: this peer never cancelled its own bounded wait")

    foreign = capture.decoy(cell, side)
    fixture = capture.base(cell, side, "main")
    require(
        foreign["pid"] != fixture["pid"],
        f"{cell}/{side}: the refused foreign window is the owned fixture",
    )
    return {
        "kind": "observed",
        "timeouts": sum(1 for _, item in facts if item["kind"] == "timeout"),
        "emptyPolls": sum(
            1
            for _, item in facts
            if item["kind"] == "page" and item["body"].get("event_count") == 0
        ),
        "deliveredEvents": delivered,
        "missingNames": len(missing),
        "cancellations": len(cancelled),
        "stops": len(stopped),
        "foreignPid": foreign["pid"],
    }


def _case(capture, key, cell, side, calls):
    if key == "AC-035-1":
        return _case_effects(capture, cell, side, calls)
    return _case_boundaries(capture, cell, side, calls)


# ── records, index and summary ──────────────────────────────────────────────────


def _record(capture, key):
    """One trace record: the requests, both peers' answers, and what the fixture witnessed."""
    request, cells, fixtures = [], {}, {}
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
        if not tool:
            fixtures[cell] = {
                side: _case(capture, key, cell, side, calls[side]) for side in SIDES
            }
        request.extend(call.request for side in SIDES for call in exercised[side])
        cells[cell] = {
            side: {
                "calls": [call.request["id"] for call in exercised[side]],
                "answers": [call.envelope for call in exercised[side]],
            }
            for side in SIDES
        }
    require(request, f"{key}: the profile recorded no request")

    observed = []
    for cell in CELLS:
        for sample in capture.samples(cell, key):
            observed.append(f"{cell}: {sample['observed']}")
    return {
        "id": key,
        "observed": " | ".join(observed),
        "request": {"calls": request},
        "reference": {"cells": {cell: cells[cell]["reference"] for cell in CELLS}},
        "actual": {"cells": {cell: cells[cell]["candidate"] for cell in CELLS}},
        "fixture": fixtures,
    }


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


def verify_evidence(output: Path, stamp: dict):
    capture = Capture(output, stamp)
    capture.identity()
    _coverage(capture)
    index = load(output / "profiles.json")
    check_equal({key: index[key] for key in capture.header}, capture.header, "profile index provenance")
    check_equal([row["id"] for row in index["rows"]], profiles(), "monitor profile index")
    rows = {}
    for key in [*CASES, *profiles()]:
        trace = load(capture.bounded(output / _locator(key)))
        check_equal({name: trace[name] for name in capture.header}, capture.header, f"trace provenance {key}")
        (record,) = trace["records"]
        require(record["id"] == key and record["observed"].strip(), f"wrong trace for {key}")
        for name in ("request", "reference", "actual"):
            require(_dict(record[name], f"{key}: the trace carries no {name}"), f"{key}: no {name}")
        require(record["request"].get("calls"), f"{key}: the trace recorded no request")
        for cell in CELLS:
            for side in SIDES:
                answers = (record[name]["cells"] for name in ("reference", "actual"))
                for cells in answers:
                    require(_dict(cells.get(cell), f"{key}: {cell}/{side} is missing"), f"{key}: no {cell} answer")
                    require(
                        cells[cell][side]["answers"],
                        f"{key}: {cell}/{side} recorded no answer",
                    )
        if key.startswith("tool:"):
            require(not record["fixture"], f"{key}: a tool profile carries a case witness")
        else:
            require(record["fixture"], f"{key}: the case carries no fixture witness")
        rows[key] = _index_row(record)
    check_equal(index, {**capture.header, "rows": [rows[key] for key in profiles()]}, "monitor profile index")
    for cell in CELLS:
        for side in SIDES:
            capture.processes(cell, side)
    return _summary(stamp, rows)


def receipt(output: Path, stamp: dict, archive_sha256: str):
    require(
        isinstance(archive_sha256, str) and re.fullmatch(r"[a-f0-9]{64}", archive_sha256),
        "missing uploaded archive digest",
    )
    result = {**verify_evidence(output, stamp), "archiveSha256": archive_sha256}
    print("NATIVE_REPLACEMENT_EVIDENCE " + json.dumps(result, separators=(",", ":")))
