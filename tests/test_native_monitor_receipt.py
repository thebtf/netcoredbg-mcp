"""The archived diagnostic is what the monitor receipt is proved against.

Every test here starts from the real capture retained at
``.work/runs/NCD-035/47111076562-1`` — an owned-reads run of the snapshot half of this card —
and mutates one thing at a time. Nothing fabricates a passing qualification: the archive cannot
become one, and each guard is exercised with the strongest evidence that run actually produced.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import shutil

import pytest

from .native_replacement_verify import encoded, frozen, load, save
from .native_window_discovery_consumer import Call

from .native_monitor_receipt import (
    CARD,
    ADDED,
    CHANGED,
    KEPT,
    REFUSALS,
    ROOT,
    CASES,
    CELLS,
    MONITORS,
    SIDES,
    TOOLS,
    Capture,
    _cancellations,
    _captured,
    _case_boundaries,
    _case_effects,
    _coverage,
    _deduplicated,
    _expected_diff,
    _index_row,
    _locator,
    _page,
    _pair,
    _record,
    _state_at,
    _summary,
    profiles,
    receipt,
    recheck_record,
    shape,
    timeline,
    verify_evidence,
    write_evidence,
)

#: Opt-in pointer to a retained capture. The tests never embed a developer path: set
#: ``NCD_035_ARCHIVE`` to the directory that holds ``identity.json`` to run them against a real
#: diagnostic, or leave it unset and the fixture-derived cases below run on a clean clone.
ARCHIVE_ENV = "NCD_035_ARCHIVE"
QUALIFIED = {"scope": "qualification"}


def retained():
    """The retained diagnostic the operator pointed at, or nothing on a clean clone."""
    configured = os.environ.get(ARCHIVE_ENV)
    if not configured:
        return None
    source = pathlib.Path(configured)
    return source if (source / "identity.json").is_file() else None


def needs_archive():
    if retained() is None:
        pytest.skip(f"set {ARCHIVE_ENV} to a retained NCD-035 capture to run this comparison")


def archived(tmp_path):
    """The retained diagnostic, copied so a test can damage it, with a qualification stamp."""
    source = retained()
    if source is None:
        pytest.fail("the retained capture disappeared while the test ran")
    output = tmp_path / "diagnostic"
    output.mkdir()
    for item in source.iterdir():
        shutil.copy2(item, output / item.name)
    stamp = json.loads((output / "identity.json").read_text(encoding="utf-8"))
    stamp.update(QUALIFIED)
    for name in ("identity.json", "summary.json"):
        stored = json.loads((output / name).read_text(encoding="utf-8"))
        stored.update(QUALIFIED)
        (output / name).write_text(json.dumps(stored), encoding="utf-8")
    return output, stamp


def calls(cell, key, tmp_path):
    output, stamp = archived(tmp_path)
    sides, _ = Capture(output, stamp).sides(cell, key)
    return sides, output, stamp


# ── a journey built from the frozen contract, so a clean clone still runs ──────


STAMP = {
    "card": "NCD-035",
    "platform": "windows-x64",
    "sourceSha": "1" * 40,
    "packageSha256": "2" * 64,
    "runId": 47111076562,
    "attempt": 1,
    "jobId": 144269728309,
    "scope": "qualification",
}
BASE = {ROOT: True, CHANGED: True, KEPT: True}
AFTER = {ROOT: True, CHANGED: False, KEPT: True, ADDED: True}
FIELDS = ["enabled"]


class Wire:
    """One peer's frames and the ids it hands out, exactly as the runner records them."""

    def __init__(self):
        self.frames = []
        self.next_id = 1
        self.rows = []
        self.calls = []

    def begin(self, name, arguments):
        identity = self.next_id
        self.next_id += 1
        request = {
            "jsonrpc": "2.0",
            "id": identity,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
        self.frames.append({"direction": "sent", "text": json.dumps(request)})
        return identity, request

    def reply(self, identity, body, *, error=None):
        if error is not None:
            response = {"jsonrpc": "2.0", "id": identity, "error": error}
        else:
            response = {
                "jsonrpc": "2.0",
                "id": identity,
                "result": {"structuredContent": {"data": body}, "state": "running"},
            }
        self.frames.append({"direction": "received", "text": json.dumps(response)})
        return response

    def call(self, name, arguments, body, *, error=None):
        identity, request = self.begin(name, arguments)
        response = self.reply(identity, body, error=error)
        pair = {"request": request, "response": response}
        self.rows.append(pair)
        self.calls.append({"id": identity, "name": name, "arguments": arguments,
                           "envelope": (response.get("result") or {})})
        return identity, pair

    def cancel(self, identity):
        self.frames.append({"direction": "sent", "text": json.dumps({
            "jsonrpc": "2.0", "method": "notifications/cancelled",
            "params": {"requestId": identity}})})


def snapshot(name, controls, *, selector=None, fields=FIELDS):
    rows = {element: {"enabled": value} for element, value in controls.items()}
    return {
        "status": "PASS",
        "snapshot": name,
        "fields": list(fields),
        "selector": selector or {"root_id": ROOT},
        "elements": [{"element_id": element, **values} for element, values in rows.items()],
        "element_count": len(rows),
        "returned_count": len(rows),
        "omitted_count": 0,
        "evidence_refs": [{"kind": "ui_query", "ref": "ui_query:root",
                           "summary": f"returned={len(rows)} omitted=0 fields=enabled"}],
    }


def diff(before, after, left, right):
    added = sorted(set(right) - set(left))
    removed = sorted(set(left) - set(right))
    changed = [
        {"element_id": element,
         "changes": {"enabled": {"before": left[element], "after": right[element]}}}
        for element in sorted(set(left) & set(right))
        if left[element] != right[element]
    ]
    return {
        "status": "PASS",
        "before": before,
        "after": after,
        "fields": list(FIELDS),
        "added": [{"element_id": element, "enabled": right[element]} for element in added],
        "removed": [{"element_id": element, "enabled": left[element]} for element in removed],
        "changed": changed,
        "evidence_refs": [{"kind": "ui_diff", "ref": f"ui_diff:{before}->{after}",
                           "summary": f"added={len(added)} removed={len(removed)} changed={len(changed)}"}],
    }


def monitor(identifier, *, cursor=0, sequences=(), next_cursor=0, retained=0, oldest=1,
            dropped=0, shape=()):
    events = []
    for sequence, (kind, element) in zip(sequences, shape):
        event = (
            {"kind": "changed", "element_id": element,
             "changes": {"enabled": {"before": True, "after": False}}}
            if kind == "changed-forward"
            else {"kind": "changed", "element_id": element,
                  "changes": {"enabled": {"before": False, "after": True}}}
            if kind == "changed-back"
            else {"kind": kind, "element": {"element_id": element}}
        )
        events.append({**event, "sequence": sequence})
    return {
        "status": "PASS",
        "monitor_id": identifier,
        "source": "polling",
        "events": events,
        "event_count": len(events),
        "retained_event_count": retained,
        "cursor": cursor,
        "next_cursor": next_cursor,
        "oldest_cursor": oldest,
        "dropped_count": dropped,
        "stale_cursor": retained != 0 and cursor < oldest - 1,
        "evidence_refs": [{"kind": "ui_monitor", "ref": "ui_monitor:" + identifier,
                           "summary": f"events={len(events)} dropped={dropped}"}],
    }


def start(identifier, *, monitor_id=True):
    body = {
        "status": "PASS",
        "source": "polling",
        "fields": list(FIELDS),
        "event_count": 0,
        "dropped_count": 0,
        "cursor": 0,
        "next_cursor": 0,
        "oldest_cursor": 1,
        "stale_cursor": False,
    }
    body["monitor_id" if monitor_id else "buffer_id"] = identifier
    if monitor_id:
        body["baseline_count"] = 3
    return body


def missing_buffer(call, available):
    body = {
        "status": "FAIL",
        "reason": "event buffer not found",
        "buffer_id": call.arguments.get("buffer_id")
        or call.arguments.get("monitor_id"),
        "available_buffers": sorted(available),
    }
    if call.name != "ui_events":
        body["monitor_id"] = body["buffer_id"]
    return body


def witness(label, seq, controls, next_request, focused=None):
    return json.dumps({
        "label": label,
        "observation": {
            "schemaVersion": 1,
            "seq": seq,
            "phase": "main",
            "pid": 4242,
            "processStartTicks": "639318997335128735",
            "exitRequested": False,
            "snapshotControls": controls,
            "snapshotFocusedId": focused,
        },
        "nextRequest": next_request,
    })


def primary_journey(side="reference"):
    """One installed peer's own journey: a capture pair, a diff, and two polling buffers."""
    wire = Wire()
    wire.call("ui_snapshot", {"snapshot": "initial", "fields": FIELDS, "root_id": ROOT},
              snapshot("initial", BASE))
    wire.call("ui_snapshot", {"snapshot": "baseline", "fields": FIELDS, "root_id": ROOT},
              snapshot("baseline", BASE))
    wire.call("ui_diff", {"before": "initial", "after": "baseline", "fields": FIELDS},
              diff("initial", "baseline", BASE, BASE))
    wire.call("ui_monitor_start", {"monitor_id": "monitor", "fields": FIELDS, "root_id": ROOT},
              start("monitor"))
    wire.call("ui_monitor_start",
              {"monitor_id": "by-id", "fields": FIELDS, "automation_id": CHANGED},
              start("by-id"))
    wire.call("ui_events", {"action": "start", "buffer_id": "flow", "fields": FIELDS,
                            "root_id": ROOT}, start("flow", monitor_id=False))
    # The fixture changes one property and inserts one node; this is the first request after it.
    wire.call("ui_snapshot", {"snapshot": "later", "fields": FIELDS, "root_id": ROOT},
              snapshot("later", AFTER))
    wire.call("ui_diff", {"before": "initial", "after": "later", "fields": FIELDS},
              diff("initial", "later", BASE, AFTER))
    wire.call("ui_monitor_poll", {"monitor_id": "monitor", "after_cursor": 0},
              monitor("monitor", cursor=0, sequences=(1, 2), next_cursor=2, retained=2,
                      shape=(("changed-forward", CHANGED), ("added", ADDED))))
    wire.call("ui_monitor_poll", {"monitor_id": "by-id", "after_cursor": 0},
              monitor("by-id", cursor=0, sequences=(1,), next_cursor=1, retained=1,
                      shape=(("changed-forward", CHANGED),)))
    wire.call("ui_events", {"action": "read", "buffer_id": "flow"}, {
        "status": "PASS", "buffer_id": "flow", "source": "polling",
        "events": [{"kind": "changed", "element_id": CHANGED,
                    "changes": {"enabled": {"before": True, "after": False}}},
                   {"kind": "added", "element": {"element_id": ADDED}}],
        "event_count": 2, "dropped_count": 0,
        "evidence_refs": [{"kind": "ui_events", "ref": "ui_events:flow",
                           "summary": "events=2 dropped=0"}],
    })
    wire.call("ui_monitor_poll", {"monitor_id": "monitor", "after_cursor": 2},
              monitor("monitor", cursor=2, next_cursor=2, retained=2))
    wire.call("ui_monitor_wait", {"monitor_id": "monitor", "after_cursor": 2, "timeout_ms": 150},
              {**monitor("monitor", cursor=2, next_cursor=2, retained=2),
               "status": "BLOCKED", "reason": "ui monitor wait timed out",
               "next_step": "Poll again with ui_monitor_poll or increase timeout_ms."})
    # The fixture restores its control while discovery retries an absent element.
    discovery, _ = wire.begin("ui_wait_for", {"automation_id": CHANGED, "root_id": "NoMonitorFixtureRoot", "timeout": 8.0})
    wire.call("ui_monitor_wait",
              {"monitor_id": "monitor", "after_cursor": 2, "timeout_ms": 5000, "poll_interval_ms": 5},
              monitor("monitor", cursor=2, sequences=(3, 4), next_cursor=4, retained=4,
                      shape=(("changed-back", CHANGED), ("removed", ADDED))))
    wire.reply(discovery, {"error": "Element not found within 8.0s. Last error: "})
    wire.call("ui_snapshot", {"snapshot": "restored", "fields": FIELDS, "root_id": ROOT},
              snapshot("restored", BASE))
    wire.call("ui_diff", {"before": "later", "after": "restored", "fields": FIELDS},
              diff("later", "restored", AFTER, BASE))
    wire.call("ui_monitor_events", {"monitor_id": "monitor", "after_cursor": 4},
              monitor("monitor", cursor=4, next_cursor=4, retained=4))
    wire.call("ui_events", {"action": "stop", "buffer_id": "flow"}, {
        "status": "PASS", "buffer_id": "flow", "source": "polling",
        "event_count": 2, "dropped_count": 0, "next_cursor": 2, "oldest_cursor": 1,
    })
    wire.call("ui_monitor_poll", {"monitor_id": "flow", "after_cursor": 0}, {
        "status": "FAIL", "reason": "event buffer not found", "buffer_id": "flow",
        "monitor_id": "flow", "available_buffers": ["by-id", "monitor"],
    })
    # The client cancels an in-flight bounded wait and the retained history survives.
    identity, _ = wire.begin("ui_monitor_wait", {"monitor_id": "monitor", "after_cursor": 4,
                             "timeout_ms": 30_000, "poll_interval_ms": 5})
    wire.call("ui_monitor_events", {"monitor_id": "monitor", "after_cursor": 4},
              monitor("monitor", cursor=4, next_cursor=4, retained=4))
    sample, _ = wire.begin("ui_query", {"automation_id": KEPT, "fields": FIELDS})
    wire.reply(sample, {"status": "PASS", "elements": [{"element_id": KEPT, "enabled": True}]})
    wire.cancel(identity)
    wire.frames[-1]["monotonicNs"] = 1_000_000_000
    wire.reply(identity, None, error={"code": 0, "message": "Request cancelled"})
    for number, name in enumerate(("ui_monitor_events", "ui_monitor_poll"), 1):
        wire.call(name, {"monitor_id": "monitor", "after_cursor": 4},
                  monitor("monitor", cursor=4, next_cursor=4, retained=4))
        wire.frames[-1]["monotonicNs"] = (1 + number) * 1_000_000_000
    wire.call("ui_snapshot", {"snapshot": "again", "fields": FIELDS, "root_id": ROOT}, snapshot("again", BASE))
    wire.frames[-1]["monotonicNs"] = 4_000_000_000
    # Enabled stays constant while keyboard focus moves between the two buttons.
    focus_fields = ["enabled", "focus"]
    for name, focused in (("focus-a", CHANGED), ("focus-b", KEPT)):
        body = snapshot(name, BASE, fields=focus_fields)
        for row in body["elements"]:
            row["focus"] = row["element_id"] == focused
        body["evidence_refs"][0]["summary"] = f"returned={len(BASE)} omitted=0 fields=enabled,focus"
        wire.call("ui_snapshot", {"snapshot": name, "fields": focus_fields, "root_id": ROOT}, body)
    wire.call("ui_diff", {"before": "focus-a", "after": "focus-b", "fields": ["focus"]}, {
        "status": "PASS", "before": "focus-a", "after": "focus-b", "fields": ["focus"],
        "added": [], "removed": [], "changed": [
            {"element_id": CHANGED, "changes": {"focus": {"before": True, "after": False}}},
            {"element_id": KEPT, "changes": {"focus": {"before": False, "after": True}}},
        ],
        "evidence_refs": [{"kind": "ui_diff", "ref": "ui_diff:focus-a->focus-b",
                           "summary": "added=0 removed=0 changed=2"}],
    })
    for tool in TOOLS:
        satisfy_properties(wire, tool)
    # The session retires, so every store it held is gone and nothing is listed.
    stop, _ = wire.begin("stop_debug", {})
    wire.reply(stop, {"success": True})
    wire.call("ui_events", {"action": "read", "buffer_id": "absent-buffer"}, {
        "status": "FAIL", "reason": "event buffer not found", "buffer_id": "absent-buffer",
        "available_buffers": [],
    })
    wire.call("ui_monitor_poll", {"monitor_id": "absent-monitor", "after_cursor": 0}, {
        "status": "FAIL", "reason": "event buffer not found", "buffer_id": "absent-monitor",
        "monitor_id": "absent-monitor", "available_buffers": [],
    })
    wire.call("ui_diff", {"before": "initial", "after": "later", "fields": FIELDS}, {
        "status": "FAIL", "reason": "snapshot not found", "before": "initial", "after": "later",
        "available_snapshots": [],
    })
    return wire


def fallback_journey():
    """A bridge-less peer: every answer is the released refusal, never an effect."""
    wire = Wire()
    blocked = {"status": "BLOCKED", "unsupported": True, "backend": "pywinauto",
               "reason": "the owned WPF bridge is unavailable", "elements": []}
    wire.call("ui_snapshot", {"snapshot": "initial", "fields": FIELDS, "root_id": ROOT}, blocked)
    wire.call("ui_monitor_start", {"monitor_id": "monitor", "fields": FIELDS, "root_id": ROOT}, blocked)
    wire.call("ui_monitor_start",
              {"monitor_id": "by-id", "fields": FIELDS, "automation_id": CHANGED}, blocked)
    wire.call("ui_events", {"action": "start", "buffer_id": "flow", "fields": FIELDS,
                            "root_id": ROOT}, blocked)
    for tool in TOOLS:
        satisfy_properties(wire, tool, refused=True)
    stop, _ = wire.begin("stop_debug", {})
    wire.reply(stop, {"success": True})
    for name, arguments in (
        ("ui_monitor_poll", {"monitor_id": "monitor", "after_cursor": 0}),
        ("ui_monitor_wait", {"monitor_id": "monitor", "timeout_ms": 0, "poll_interval_ms": 5}),
        ("ui_events", {"action": "read", "buffer_id": "absent-buffer"}),
        ("ui_events", {"action": "stop", "buffer_id": "absent-buffer"}),
    ):
        wire.call(name, arguments, {
            "status": "FAIL", "reason": "event buffer not found",
            "buffer_id": arguments.get("buffer_id") or arguments["monitor_id"],
            **({"monitor_id": arguments["monitor_id"]} if "monitor_id" in arguments else {}),
            "available_buffers": [],
        })
    wire.call("ui_diff", {"before": "initial", "after": "later", "fields": FIELDS}, {
        "status": "FAIL", "reason": "snapshot not found", "before": "initial", "after": "later",
        "available_snapshots": [],
    })
    return wire


_PROPERTIES = {}


def properties(tool):
    """The frozen top-level arguments of one tool, read from the pinned catalog once."""
    if not _PROPERTIES:
        definitions = frozen("catalog")["catalog"]["tools"]
        _PROPERTIES.update(
            {name: list(entry["inputSchema"]["properties"]) for name, entry in definitions.items()}
        )
    return _PROPERTIES[tool]


REFUSED = {"status": "BLOCKED", "unsupported": True, "backend": "pywinauto",
           "reason": "the owned WPF bridge is unavailable", "elements": []}


def satisfy_properties(wire, tool, *, refused=False):
    """Add one real call that carries each frozen property a journey left out.

    The calls are harmless and named uniquely, and a bridge-less peer answers every one of them
    with its own released refusal, so the property is bound to a real answer on both peers.
    """
    for prop in properties(tool):
        if any(prop in call["arguments"] for call in wire.calls if call["name"] == tool):
            continue
        unique = f"probe-{tool}-{prop}"
        arguments = _probe_arguments(tool, prop, unique)
        if refused and tool in {"ui_monitor_poll", "ui_monitor_wait", "ui_monitor_events"}:
            body = missing_buffer(Call(tool, arguments, {}, {}), [])
        else:
            body = _REFUSAL_FOR.get(tool, REFUSED) if refused else _probe_body(tool, prop, unique)
        wire.call(tool, arguments, body)


_REFUSAL_FOR = {
    "ui_diff": {"status": "FAIL", "reason": "snapshot not found",
                "before": "initial", "after": "baseline", "available_snapshots": []},
}


def _probe_arguments(tool, prop, unique):
    options = {"control_type": "Button", "automation_id": CHANGED, "name": CHANGED, "root_id": ROOT,
               "xpath": f"//*[@AutomationId='{CHANGED}']", "max_results": 1, "max_events": 1, "poll_interval_ms": 5}
    selector = {prop: options[prop]} if prop in options else {}
    if tool == "ui_snapshot":
        return {"snapshot": unique, "fields": list(FIELDS), **selector}
    if tool == "ui_monitor_start":
        return {"monitor_id": unique, "fields": list(FIELDS), **selector}
    if tool == "ui_events":
        if prop in {"automation_id", "control_type", "name", "xpath", "root_id", "max_events"}:
            return {"action": "start", "buffer_id": unique, "fields": list(FIELDS), **selector}
        return {"action": "read", "buffer_id": "flow", **selector}
    if tool == "ui_monitor_wait":
        return {"monitor_id": "monitor", "after_cursor": 4, "timeout_ms": 0, **selector}
    if tool == "ui_diff":
        return {"before": "initial", "after": "baseline", "fields": list(FIELDS), **selector}
    return {"monitor_id": "monitor", "after_cursor": 4, **selector}


def _probe_body(tool, prop, unique):
    if tool == "ui_snapshot":
        body = snapshot(unique, BASE)
        if prop == "max_results":
            body.update(elements=body["elements"][:1], returned_count=1, omitted_count=2)
        return body
    if tool == "ui_monitor_start":
        return start(unique)
    if tool == "ui_events" and prop in {"automation_id", "control_type", "name", "xpath", "root_id", "max_events"}:
        return start(unique, monitor_id=False)
    if tool == "ui_diff":
        return diff("initial", "baseline", BASE, BASE)
    if tool == "ui_monitor_wait":
        return {**monitor("monitor", cursor=4, next_cursor=4, retained=4),
                "status": "BLOCKED", "reason": "ui monitor wait timed out",
                "next_step": "Poll again with ui_monitor_poll or increase timeout_ms."}
    if tool == "ui_events":
        return {
            "status": "PASS", "buffer_id": "flow", "source": "polling",
            "events": [], "event_count": 0, "dropped_count": 0,
            "evidence_refs": [{"kind": "ui_events", "ref": "ui_events:flow",
                               "summary": "events=0 dropped=0"}],
        }
    return monitor("monitor", cursor=4, next_cursor=4, retained=4)


def _peer_journey(cell, side="reference"):
    """One peer's whole wire for one cell, built once so every profile row can share it."""
    return primary_journey(side) if cell == "primary" else fallback_journey()


def _rows(cell, wire, keys):
    """Split one peer's wire into the rows a recorder would keep, one per requested key."""
    rows = {}
    for key in keys:
        tool, _, parameter = key.removeprefix("tool:").partition("/")
        case = not key.startswith("tool:")
        chosen = [
            (pair, call)
            for pair, call in zip(wire.rows, wire.calls)
            if case or (call["name"] == tool and (not parameter or parameter in call["arguments"]))
        ]
        rows[key] = {
            "calls": [pair for pair, _ in chosen],
            "answers": [
                pair["response"]["result"]["structuredContent"]
                if "result" in pair["response"]
                else {"error": pair["response"]["error"]}
                for pair, _ in chosen
            ],
        }
    return rows


def journey_capture(tmp_path, *, keys):
    """A capture whose wire, witnesses, decoy and processes agree, for positive shape tests.

    It is built from the frozen contract, never from a developer machine, and it deliberately
    carries only the profiles a test asks for: it never claims to qualify the card.
    """
    write = tmp_path / "capture"
    write.mkdir()
    witnesses = "\n".join(
        (
            witness("main", 0, BASE, None),
            witness("snapshot-sample", 1, BASE, 6),
            witness("snapshot-change", 2, AFTER, 7),
            witness("snapshot-restore", 3, BASE, 14),
            witness("snapshot-sample", 4, BASE, None),
        )
    ) + "\n"
    decoys = "\n".join(
        json.dumps({
            "label": tag,
            "observation": {"schemaVersion": 1, "role": "decoy", "visible": True, "seq": number,
                            "sampledSeq": number, "pid": 5555, "handle": "1234",
                            "processStartTicks": "639318997328174949"},
            "nextRequest": request,
        })
        for tag, number, request in (("before-snapshots", 1, 1), ("after-snapshots", 2, 16))
    ) + "\n"
    comparisons = {}
    for cell in CELLS:
        entries = {}
        for side in SIDES:
            wire = _peer_journey(cell, side)
            label = ("fallback-" if cell == "fallback" else "") + "wpf-" + side
            (write / f"{label}-wire.json").write_text(json.dumps(wire.frames), encoding="utf-8")
            scene = witnesses
            if cell == "primary":
                for seq, name, action, focused in ((5, "focus-a", "snapshot-focus-changed", CHANGED),
                                                   (6, "focus-b", "snapshot-focus-kept", KEPT)):
                    request = next(call["id"] for call in wire.calls if call["arguments"].get("snapshot") == name)
                    scene += witness(action, seq, BASE, request, focused) + "\n"
            (write / f"{label}-fixture-witnesses.jsonl").write_text(scene, encoding="utf-8")
            (write / f"{label}-decoy-witnesses.jsonl").write_text(decoys, encoding="utf-8")
            (write / f"{label}-processes.json").write_text(json.dumps({
                "peer": {"exit_code": 0, "forced": False, "remaining_observed_processes": 0,
                         "pid": 4242},
                "decoy": {"exit_code": 0, "forced": False, "remaining_observed_processes": 0,
                          "pid": 5555},
            }), encoding="utf-8")
            entries[side] = _rows(cell, wire, keys)
        comparisons[cell] = {
            key: [{
                "framework": "wpf",
                "observed": f"{key} answered on the owned scene",
                "request": {"calls": [pair["request"] for pair in entries["candidate"][key]["calls"]]},
                "reference": {"calls": entries["reference"][key]["calls"],
                              "facts": {"answers": entries["reference"][key]["answers"]}},
                "actual": {"calls": entries["candidate"][key]["calls"],
                           "facts": {"answers": entries["candidate"][key]["answers"]}},
            }]
            for key in keys
        }
        (write / f"{cell}-comparison.json").write_text(
            json.dumps(comparisons[cell]), encoding="utf-8"
        )
    (write / "identity.json").write_text(json.dumps(STAMP), encoding="utf-8")
    (write / "summary.json").write_text(json.dumps({
        **STAMP, "comparedProfiles": ["primary", "fallback"], "errors": {},
    }), encoding="utf-8")
    return write, dict(STAMP)


# ── the profile set the judge will compare# ── the profile set the judge will compare ─────────────────────────────────────


def test_every_frozen_argument_of_every_card_tool_is_its_own_profile():
    keys = profiles()
    assert [key for key in keys if key.count("/") == 0] == [f"tool:{tool}" for tool in TOOLS]
    assert len(keys) == len(set(keys))
    for key in keys:
        assert re.fullmatch(r"tool:ui_[a-z_]+(/[a-z_]+)?", key), key
    assert len(keys) + len(CASES) == 45
    # The monitor half alone is 5 tools; the two captures add the remaining two.
    assert {key.split("/")[0] for key in keys if key.split("/")[0][5:] in TOOLS} == {
        f"tool:{tool}" for tool in TOOLS
    }
    assert set(MONITORS) <= set(TOOLS)


def test_the_index_locator_and_row_are_the_ones_the_judge_reads(tmp_path):
    needs_archive()
    output, stamp = archived(tmp_path)
    key = "tool:ui_snapshot/automation_id"
    record = {"id": key, "observed": "the candidate reported the capture", "fixture": {}}
    row = _index_row(record)
    assert row["id"] == key and row["status"] == "PRODUCT_WORKS"
    assert _locator(key) == "traces/tool-ui_snapshot-automation_id.json"
    assert re.fullmatch(r"traces/[A-Za-z0-9_/-]+\.json", row["source"])
    assert "//" not in row["source"]
    summary = _summary(stamp, {key: {**row, "id": key} for key in [*CASES, *profiles()]})
    assert summary["artifact"] == (
        f"{CARD}-windows-x64-{stamp['runId']}-{stamp['attempt']}"
    )
    assert summary["ownedCleanup"] is True
    assert summary["coverage"] == {"tools": list(TOOLS), "prompts": [], "resources": []}
    assert [item["id"] for item in summary["cases"]] == list(CASES)


# ── the retained diagnostic cannot be turned into an acceptance ────────────────


def test_an_owned_reads_capture_can_never_qualify_the_card(tmp_path):
    needs_archive()
    output, _ = archived(tmp_path)
    stored = json.loads((output / "identity.json").read_text(encoding="utf-8"))
    stored["scope"] = "owned-reads"
    (output / "identity.json").write_text(json.dumps(stored), encoding="utf-8")
    with pytest.raises(ValueError, match="outside the qualification cell"):
        Capture(output, stored)
    with pytest.raises(ValueError, match="outside the qualification cell"):
        write_evidence(output, stored)
    assert not (output / "profiles.json").exists()


def test_the_snapshot_only_archive_is_refused_with_the_profiles_it_never_exercised(tmp_path):
    needs_archive()
    output, stamp = archived(tmp_path)
    with pytest.raises(ValueError) as refused:
        write_evidence(output, stamp)
    message = str(refused.value)
    assert "not qualified" in message
    # The monitor tools and the arguments that only the selector, paged and cancelled flows use.
    for absent in (
        "tool:ui_monitor_start",
        "tool:ui_monitor_wait",
        "tool:ui_events",
        "tool:ui_snapshot/automation_id",
        "tool:ui_snapshot/max_results",
    ):
        assert absent in message or "required profiles" in message
    assert not (output / "profiles.json").exists()
    assert not (output / "traces").exists()


def test_a_comparison_merged_across_arguments_is_not_a_covered_profile(tmp_path):
    keys = [*CASES, *profiles()]
    output, stamp = journey_capture(tmp_path, keys=keys)
    assert _coverage(Capture(output, stamp)) == keys
    for cell in CELLS:
        path = output / f"{cell}-comparison.json"
        comparison = load(path)
        comparison["tool:ui_snapshot/automation_id,name"] = comparison.pop("tool:ui_snapshot/automation_id")
        path.write_bytes(encoded(comparison))
    with pytest.raises(ValueError, match="not qualified.*tool:ui_snapshot/automation_id"):
        _coverage(Capture(output, stamp))


# ── replies are re-derived from the frames, not from the capture's own story ───


def test_both_peers_replies_come_from_the_frames_they_exchanged(tmp_path):
    needs_archive()
    sides, output, stamp = calls("primary", "tool:ui_snapshot", tmp_path)
    for side in SIDES:
        assert [call.name for call in sides[side]] == ["ui_snapshot"] * len(sides[side])
    rewritten = json.loads((output / "primary-comparison.json").read_text(encoding="utf-8"))
    sample = rewritten["tool:ui_snapshot"][0]
    sample["actual"]["facts"]["answers"][0]["data"]["returned_count"] = 99
    (output / "primary-comparison.json").write_text(json.dumps(rewritten), encoding="utf-8")
    with pytest.raises(ValueError, match="recorded replies are not the ones exchanged"):
        Capture(output, stamp).sides("primary", "tool:ui_snapshot")


def test_same_body_does_not_substitute_for_same_input():
    body = snapshot("s", BASE)
    def request(root):
        return Call("ui_snapshot", {"snapshot": "s", "fields": FIELDS, "root_id": root}, {},
                    {"result": {"structuredContent": {"data": body}}})
    with pytest.raises(ValueError, match="ordered requested operations and arguments"):
        _pair("primary", "tool:ui_snapshot/root_id", {"reference": [request(ROOT)], "candidate": [request(KEPT)]})


def test_the_primary_case_requires_the_original_focus_only_diff(tmp_path):
    write, stamp = journey_capture(tmp_path, keys=list(CASES))
    intact = _case_effects(Capture(write, stamp), "primary", "candidate")
    assert intact["kind"] == "observed" and intact["diffs"] >= 3
    path = write / "wpf-candidate-wire.json"
    frames = load(path)

    def focus_exchange(message):
        params = message.get("params") or {}
        arguments = params.get("arguments") or {}
        return (params.get("name") == "ui_diff" and arguments.get("fields") == ["focus"]
                or params.get("name") == "ui_snapshot"
                and arguments.get("snapshot") in {"focus-a", "focus-b"})

    dropped = {json.loads(frame["text"]).get("id") for frame in frames
               if frame["direction"] == "sent" and focus_exchange(json.loads(frame["text"]))}
    assert len(dropped) == 3
    # Both directions of the three focus requests go, and nothing else does.
    kept = [frame for frame in frames if json.loads(frame["text"]).get("id") not in dropped]
    assert len(kept) == len(frames) - 2 * len(dropped)
    path.write_bytes(encoded(kept))
    # The unchanged and the changed comparisons still hold, so only this requirement notices.
    damaged = Capture(write, stamp)
    assert not [call for call in damaged.peer_calls("primary", "candidate")
                if call.arguments.get("fields") == ["focus"]]
    with pytest.raises(ValueError, match="never compared the focus its captures hold"):
        _case_effects(damaged, "primary", "candidate")


@pytest.mark.parametrize("damage", ["enabled-only", "unchanged", "foreign", "late", "numeric"])
def test_focus_requires_both_real_controls_at_the_capture_boundaries(tmp_path, damage):
    write, stamp = journey_capture(tmp_path, keys=list(CASES))
    if damage in {"foreign", "late"}:
        path = write / "wpf-candidate-fixture-witnesses.jsonl"
        marks = [json.loads(line) for line in path.read_text().splitlines()]
        if damage == "foreign":
            marks[-1]["observation"]["snapshotFocusedId"] = CHANGED
        else:
            marks[-1]["nextRequest"] += 1
        path.write_text("".join(json.dumps(mark) + "\n" for mark in marks), encoding="utf-8")
    else:
        path = write / "wpf-candidate-wire.json"
        frames = load(path)
        for frame in frames:
            message = json.loads(frame["text"])
            body = message.get("result", {}).get("structuredContent", {}).get("data", {})
            if body.get("snapshot") == "focus-b" and damage == "unchanged":
                for row in body["elements"]:
                    row["focus"] = row["element_id"] == CHANGED
            if body.get("before") == "focus-a":
                if damage in {"enabled-only", "unchanged"}:
                    body["changed"] = []
                else:
                    body["changed"][0]["changes"]["focus"]["before"] = 1
            frame["text"] = json.dumps(message)
        path.write_bytes(encoded(frames))
    with pytest.raises(ValueError, match="focus|transition|fixture's own states"):
        _case_effects(Capture(write, stamp), "primary", "candidate")


def test_the_bridge_less_peer_is_not_asked_for_a_focus_diff(tmp_path):
    write, stamp = journey_capture(tmp_path, keys=list(CASES))
    capture = Capture(write, stamp)
    assert not [call for call in capture.peer_calls("fallback", "candidate")
                if call.arguments.get("fields") == ["focus"]]
    assert _case_effects(capture, "fallback", "candidate")["kind"] == "refused"


def test_a_fallback_refusal_cannot_stand_in_for_a_focus_comparison(tmp_path):
    write, stamp = journey_capture(tmp_path, keys=list(CASES))
    path = write / "fallback-wpf-candidate-wire.json"
    frames = load(path)
    for frame in frames:
        message = json.loads(frame["text"])
        if message.get("params", {}).get("name") == "ui_diff":
            message["params"]["arguments"]["fields"] = ["focus"]
            frame["text"] = json.dumps(message)
    path.write_bytes(encoded(frames))
    with pytest.raises(ValueError, match="unsupported fallback diff fields"):
        _case_effects(Capture(write, stamp), "fallback", "candidate")


def test_diff_must_follow_both_source_responses(tmp_path):
    output, stamp = journey_capture(tmp_path, keys=list(CASES))
    path = output / "wpf-candidate-wire.json"
    frames = load(path)
    delayed = next(f for f in frames if f["direction"] == "received" and json.loads(f["text"]).get("id") == 2)
    frames.remove(delayed)
    frames.append(delayed)
    path.write_bytes(encoded(frames))
    with pytest.raises(ValueError, match="before its source capture returned"):
        _case_effects(Capture(output, stamp), "primary", "candidate")


@pytest.mark.parametrize("cursor", (-1, 0, 2.0, 2147483648, 9223372036854775808123))
def test_history_uses_the_requested_cursor_even_when_empty(cursor):
    body = monitor("m", cursor=int(cursor))
    def page(body):
        return Call("ui_monitor_events", {"monitor_id": "m", "after_cursor": cursor}, {},
                    {"result": {"structuredContent": {"data": body}}})
    assert _page(page(body))["body"]["cursor"] == cursor
    assert _page(page({**body, "cursor": cursor}))["body"]["cursor"] == cursor
    for wrong in (False, "2", 2.5, int(cursor) + 1):
        with pytest.raises(ValueError, match="cursor differs from request"):
            _page(page({**body, "cursor": wrong}))


@pytest.mark.parametrize("max_events", [1.0, 20.0, 4294967296])
def test_control_type_start_resolves_one_button_at_any_page_limit(max_events):
    from .native_monitor_receipt import _default_start
    args = {"monitor_id": "s", "root_id": ROOT, "control_type": "Button", "max_events": max_events, "fields": None}
    body = {**start("s"), "buffer_id": "s", "fields": ["focus", "selection", "text"], "baseline_count": 1}
    def check(body):
        _default_start(Call("ui_monitor_start", args, {}, {"result": {"structuredContent": {"data": body}}}), "primary")
    check(body)
    with pytest.raises(ValueError, match="first matching button"):
        check({**body, "baseline_count": 2})


def test_idle_comparison_rejects_an_answer_for_a_different_public_name():
    from .native_monitor_idle_consumer import idle_cases, check
    def row(name, args, data):
        return {"name": name, "arguments": args, "error": False, "structured": None,
                "blocks": [{"type": "text", "text": json.dumps({"state": "idle", "data": data})}]}
    answers = [row(*case) for case in idle_cases()]
    decoded = check(answers)
    assert len({r["name"] for r in answers}) == 7 and decoded[0]["data"]["buffer_id"] == ""
    answers[0]["blocks"] = answers[5]["blocks"]
    with pytest.raises(ValueError, match="differs"):
        check(answers)


def test_provider_frame_acceptance_distinguishes_refusal_from_publishing_a_complete_name():
    from .native_snapshot_provider_frame import compare
    rows = []
    for count in (262143, 262144, 262145):
        size = count - 501
        outcome = {"returnedBytes": size, "saved": True, "error": None}
        rows.append({"inputFrameBytes": count, "fieldBytes": size, "reference": outcome, "candidate": dict(outcome)})
    assert compare(rows)
    rows[-1]["candidate"] = {"returnedBytes": None, "saved": False, "error": "over limit"}
    assert not compare(rows)
    rows[-1]["reference"] = dict(rows[-1]["candidate"])
    assert compare(rows)
    rows[-1]["candidate"]["error"] = "different failure"
    assert not compare(rows)
    rows[0]["candidate"]["returnedBytes"] = rows[0]["reference"]["returnedBytes"] = 1
    rows[-1]["candidate"] = dict(rows[-1]["reference"])
    assert not compare(rows)
    with pytest.raises(ValueError, match="missing native boundary measurements"):
        compare(rows[:2])


def test_snapshot_cannot_exceed_the_requested_page():
    base = snapshot("s", BASE)
    call = Call("ui_snapshot", {"snapshot": "s", "fields": FIELDS, "max_results": 1}, {},
                {"result": {"structuredContent": {"data": base}}})
    with pytest.raises(ValueError, match="exceeded the requested max_results"):
        shape(call, "primary")


def test_a_reply_that_never_crossed_the_wire_is_refused(tmp_path):
    needs_archive()
    sides, output, stamp = calls("primary", "tool:ui_diff", tmp_path)
    frames = json.loads((output / "wpf-candidate-wire.json").read_text(encoding="utf-8"))
    target = sides["candidate"][0].request["id"]
    for frame in frames:
        message = json.loads(frame["text"])
        if frame["direction"] == "received" and message.get("id") == target:
            message["result"]["structuredContent"]["added"] = ["Invented"]
            frame["text"] = json.dumps(message)
    (output / "wpf-candidate-wire.json").write_text(json.dumps(frames), encoding="utf-8")
    with pytest.raises(ValueError, match="reply"):
        Capture(output, stamp).sides("primary", "tool:ui_diff")


def test_two_frames_with_one_identity_are_refused(tmp_path):
    needs_archive()
    output, stamp = archived(tmp_path)
    frames = json.loads((output / "wpf-candidate-wire.json").read_text(encoding="utf-8"))
    frames.append(dict(frames[0]))
    (output / "wpf-candidate-wire.json").write_text(json.dumps(frames), encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate wire identity"):
        Capture(output, stamp).wire("primary", "candidate")


def test_an_oversized_raw_log_is_refused(tmp_path):
    needs_archive()
    output, stamp = archived(tmp_path)
    with (output / "wpf-candidate-wire.json").open("ab") as stream:
        stream.write(b" " * (4 * 1024**2 + 1))
    with pytest.raises(ValueError, match="missing or oversized"):
        Capture(output, stamp).wire("primary", "candidate")


# ── refusals, positive effects and the two peers ───────────────────────────────


def test_a_bridge_less_peer_can_never_claim_a_positive_effect(tmp_path):
    needs_archive()
    primary, output, stamp = calls("primary", "tool:ui_snapshot", tmp_path)
    capture = Capture(output, stamp)
    for side in SIDES:
        assert [call.body["status"] for call in primary[side]] == ["PASS", "PASS", "PASS", "FAIL"]
    with pytest.raises(ValueError, match="optional-backend refusal|claimed a positive effect"):
        _pair("fallback", "tool:ui_snapshot", primary)
    fallback, _ = capture.sides("fallback", "tool:ui_snapshot")
    facts = _pair("fallback", "tool:ui_snapshot", fallback)
    assert [item["kind"] for item in facts["reference"]] == ["backend-refusal"]


def test_the_primary_cell_cannot_be_proved_by_a_refusal_alone(tmp_path):
    needs_archive()
    fallback, output, stamp = calls("fallback", "tool:ui_diff", tmp_path)
    with pytest.raises(ValueError, match="snapshot not found|never produced its released answer"):
        _pair("primary", "tool:ui_diff", fallback)


def test_the_two_installed_peers_must_answer_the_same_kind(tmp_path):
    needs_archive()
    sides, output, stamp = calls("primary", "tool:ui_diff", tmp_path)
    capture = Capture(output, stamp)
    comparison = capture.comparisons()["primary"]
    capture._comparisons["primary"] = {
        **comparison,
        "tool:ui_diff": [
            {
                **comparison["tool:ui_diff"][0],
                "actual": {
                    **comparison["tool:ui_diff"][0]["actual"],
                    "facts": {"answer": {"data": {"status": "FAIL", "reason": "snapshot not found",
                                                  "available_snapshots": []}}},
                },
            }
        ],
    }
    with pytest.raises(ValueError):
        capture.sides("primary", "tool:ui_diff")


# ── the case claims need witnesses the archive does not have ───────────────────


def test_the_forward_change_is_bound_to_the_fixture_witness_that_reported_it(tmp_path):
    needs_archive()
    output, stamp = archived(tmp_path)
    capture = Capture(output, stamp)
    change = capture.bracketed("primary", "candidate", "snapshot-change")
    # The change was taken before request 9, so request 9 is the first one that can see it.
    assert change["request"] == 9
    assert change["controls"] == {
        "SnapshotGroup": True,
        "SnapshotChanged": False,
        "SnapshotKept": True,
        "SnapshotAdded": True,
    }
    base = capture.base("primary", "candidate", "main")
    assert base["request"] is None
    assert base["controls"]["SnapshotChanged"] is True
    assert base["seq"] < change["seq"]
    assert [mark["label"] for mark in capture.scene("primary", "candidate")][:3] == [
        "main",
        "snapshot-sample",
        "snapshot-change",
    ]


def test_removal_cannot_be_credited_before_the_fixture_removed_the_item():
    from .native_monitor_receipt import _explained

    changed = {"enabled": {"before": True, "after": False}}
    forward = {"request": 25, "label": "snapshot-change", "added": [ADDED], "removed": [],
               "changed": {CHANGED: changed}}
    restore = {"request": 46, "label": "snapshot-restore", "added": [], "removed": [ADDED],
               "changed": {CHANGED: {"enabled": {"before": False, "after": True}}}}
    body = monitor("monitor", sequences=(1, 2), next_cursor=2, retained=2,
                   shape=(("changed-forward", CHANGED), ("added", ADDED)))
    pages = [{"request": 26, "shapes": [f"changed:{CHANGED}", f"added:{ADDED}"],
              "deltas": {CHANGED: [changed]}, "body": body},
             {"request": 45, "shapes": [f"removed:{ADDED}"], "deltas": {}, "body": {}}]
    with pytest.raises(ValueError, match="earlier fixture transition"):
        _explained("primary", "candidate", [forward, restore], pages, [forward], forward=True)
    pages[1]["request"] = 47
    assert _explained("primary", "candidate", [forward, restore], pages, [forward], forward=True) == [26]
    repeated = {**forward, "request": 70}
    pages.append({**pages[0], "request": 71})
    with pytest.raises(ValueError, match="no monitor"):
        _explained("primary", "candidate", [forward, restore, repeated], pages, [forward, repeated], forward=True)


def test_each_peer_has_its_own_fixture_and_its_own_witnesses(tmp_path):
    needs_archive()
    output, stamp = archived(tmp_path)
    capture = Capture(output, stamp)
    reference = capture.scene("primary", "reference")
    candidate = capture.scene("primary", "candidate")
    assert [mark["pid"] for mark in reference] != [mark["pid"] for mark in candidate]
    assert {mark["started"] for mark in reference}.isdisjoint(
        {mark["started"] for mark in candidate}
    )
    with pytest.raises(ValueError, match="expected one bracketed main witness, found 0"):
        capture.bracketed("primary", "candidate", "main")


def test_a_whole_peer_reports_its_own_calls_in_issue_order(tmp_path):
    needs_archive()
    output, stamp = archived(tmp_path)
    peer = Capture(output, stamp).peer_calls("primary", "candidate")
    # The idle capture at 3 is part of this peer's own wire, before the fixture was launched.
    assert [(call.request["id"], call.name) for call in peer] == [
        (3, "ui_diff"),
        (6, "ui_snapshot"),
        (7, "ui_snapshot"),
        (8, "ui_diff"),
        (9, "ui_snapshot"),
        (10, "ui_diff"),
        (11, "ui_snapshot"),
        (12, "ui_diff"),
        (14, "ui_diff"),
    ]


def test_the_change_case_reads_the_peers_whole_wire_not_one_profile_row(tmp_path):
    needs_archive()
    output, stamp = archived(tmp_path)
    capture = Capture(output, stamp)
    # This run never restored the control, so no scope of the case can be claimed from its wire.
    with pytest.raises(ValueError, match="never restored the control it changed"):
        _case_effects(capture, "primary", "candidate")


def test_the_archives_snapshot_half_matches_its_own_fixture_states(tmp_path):
    needs_archive()
    output, stamp = archived(tmp_path)
    capture = Capture(output, stamp)
    base, states = timeline(capture, "primary", "candidate")
    assert base["controls"] == {ROOT: True, CHANGED: True, KEPT: True}
    # One forward change, and no restore in this run.
    assert [item["label"] for item in states] == ["snapshot-change"]
    assert states[0]["changed"] == {CHANGED: {"enabled": {"before": True, "after": False}}}
    assert states[0]["added"] == [ADDED] and states[0]["removed"] == []


def test_a_capture_is_read_against_the_latest_witness_at_its_boundary(tmp_path):
    needs_archive()
    output, stamp = archived(tmp_path)
    capture = Capture(output, stamp)
    base, states = timeline(capture, "primary", "candidate")
    peer = capture.peer_calls("primary", "candidate")
    captures = _captured("primary", "candidate", peer)
    # "initial" was stored at 6, before the change at boundary 9.
    assert captures["initial"]["request"] == 6
    assert _state_at(base, states, 6) == {ROOT: True, CHANGED: True, KEPT: True}
    # "later" was stored at 9, the first request that can see the change.
    assert captures["later"]["request"] == 9
    assert _state_at(base, states, 9) == {ROOT: True, CHANGED: False, KEPT: True, ADDED: True}
    for name, item in captures.items():
        truth = _state_at(base, states, item["request"])
        assert {element: fields["enabled"] for element, fields in item["rows"].items()} == truth


def test_each_diff_matches_the_states_of_the_two_captures_it_compares(tmp_path):
    needs_archive()
    output, stamp = archived(tmp_path)
    capture = Capture(output, stamp)
    base, states = timeline(capture, "primary", "candidate")
    peer = capture.peer_calls("primary", "candidate")
    captures = _captured("primary", "candidate", peer)
    seen = []
    for call in peer:
        item = shape(call, "primary")
        if item["kind"] != "diff":
            continue
        left = _state_at(base, states, captures[call.arguments["before"]]["request"])
        right = _state_at(base, states, captures[call.arguments["after"]]["request"])
        assert item["added"] == _expected_diff(left, right)["added"]
        assert item["changed"] == _expected_diff(left, right)["changed"]
        seen.append((call.arguments["before"], call.arguments["after"]))
    assert ("initial", "same") in seen
    assert ("initial", "later") in seen


def test_the_change_case_needs_the_monitor_half_it_lacks(tmp_path):
    needs_archive()
    output, stamp = archived(tmp_path)
    capture = Capture(output, stamp)
    peer = capture.peer_calls("primary", "candidate")
    assert [call for call in peer if call.name in MONITORS] == []
    # With the restore it never performed, the case stops at the reverse transition; the
    # monitor requirement behind it is proved on the contract-derived capture instead.
    with pytest.raises(ValueError, match="never restored the control it changed"):
        _case_effects(capture, "primary", "candidate")


def test_the_bridge_less_peer_is_never_asked_for_the_change_it_cannot_make(tmp_path):
    needs_archive()
    output, stamp = archived(tmp_path)
    capture = Capture(output, stamp)
    refused = _case_effects(capture, "fallback", "candidate")
    # Each refused capture the bridge-less peer sent is its own reply; none of them is an effect.
    assert refused["kind"] == "refused"
    assert refused["primaryEffects"] == 0
    assert refused["replies"] == 4


def test_the_boundary_case_cannot_be_claimed_from_the_snapshot_slice(tmp_path):
    needs_archive()
    output, stamp = archived(tmp_path)
    capture = Capture(output, stamp)
    sides, _ = capture.sides("primary", "tool:ui_diff")
    with pytest.raises(ValueError, match="no post-stop empty available_buffers"):
        _case_boundaries(capture, "primary", "candidate")


def test_a_read_taken_before_a_stop_may_still_list_the_buffer():
    from .native_monitor_receipt import _retired_listing
    request = Call("ui_events", {"action": "read", "buffer_id": "absent"}, {"id": 4}, {})
    body = missing_buffer(request, ["live"])
    _retired_listing(request, body, {5: "live"})
    with pytest.raises(ValueError, match="still listed a buffer"):
        _retired_listing(request, body, {3: "live"})


def test_the_foreign_window_is_its_own_process_and_its_acknowledgements_are_ordered(tmp_path):
    needs_archive()
    output, stamp = archived(tmp_path)
    capture = Capture(output, stamp)
    decoy = capture.decoy("primary", "candidate")
    assert decoy["pid"] != capture.base("primary", "candidate", "main")["pid"]
    events = capture.witnesses("primary", "candidate", "decoy")
    assert [item["label"] for item in events] == ["before-snapshots", "after-snapshots"]
    assert events[1]["observation"]["sampledSeq"] == events[0]["observation"]["sampledSeq"] + 1


def test_a_cancel_for_another_request_is_refused(tmp_path):
    needs_archive()
    output, stamp = archived(tmp_path)
    capture = Capture(output, stamp)
    # The diagnostic never cancelled anything, so a cancel naming any request is a fabrication.
    with pytest.raises(ValueError, match="not this peer's own cancelled wait"):
        _fake_cancel(capture)


def _fake_cancel(capture):
    index, frames = capture.wire("primary", "candidate")
    capture._wires[("primary", "candidate")] = (
        index,
        frames
        + [{"direction": "sent", "text": json.dumps({
            "jsonrpc": "2.0", "method": "notifications/cancelled",
            "params": {"requestId": 8}})}],
    )
    return _cancellations(capture, "primary", "candidate")


def test_an_uncorrelated_transport_error_is_not_a_cancellation():
    call = Call(
        "ui_monitor_wait",
        {"monitor_id": "monitor", "after_cursor": 4, "timeout_ms": 9000},
        {"jsonrpc": "2.0", "id": 20, "method": "tools/call",
         "params": {"name": "ui_monitor_wait", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 20,
         "error": {"code": -32800, "message": "Request cancelled"}},
    )
    with pytest.raises(ValueError, match="unexpected transport failure"):
        shape(call, "primary")


def test_an_idle_diff_is_a_missing_capture_not_a_comparison():
    call = Call(
        "ui_diff",
        {"before": "initial", "after": "later", "fields": ["enabled"]},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
         "params": {"name": "ui_diff", "arguments": {}}},
        {"result": {"structuredContent": {"data": {
            "status": "FAIL", "reason": "snapshot not found",
            "before": "initial", "after": "later", "available_snapshots": []}}}},
    )
    item = shape(call, "primary")
    assert item["kind"] == "missing-capture"


def test_a_missing_buffer_stop_is_not_a_successful_stop():
    call = Call(
        "ui_events",
        {"action": "stop", "buffer_id": "absent-buffer"},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
         "params": {"name": "ui_events", "arguments": {}}},
        {"result": {"structuredContent": {"data": {
            "status": "FAIL", "reason": "event buffer not found",
            "buffer_id": "absent-buffer", "available_buffers": []}}}},
    )
    assert shape(call, "primary")["kind"] == "missing-name"


def test_a_bridge_less_stop_is_classified_by_its_refusal():
    pair, = [p for p in fallback_journey().rows if p["request"]["params"]["arguments"].get("action") == "stop"]
    call = Call("ui_events", pair["request"]["params"]["arguments"], pair["request"], pair["response"])
    assert shape(call, "fallback")["kind"] == "missing-name"


# ── what a trace for a profile the archive really recorded looks like ──────────


# ── the positive path: one grounded record written and re-read ────────────────


def test_a_grounded_single_profile_roundtrips_through_write_and_verify(tmp_path):
    """A real existing capture row is written, re-read, and refused when its bytes are changed."""
    write, stamp = journey_capture(tmp_path, keys=["tool:ui_snapshot"])
    capture = Capture(write, stamp)
    (write / "traces").mkdir()
    record = _record(capture, "tool:ui_snapshot")
    trace = {**capture.header, "records": [record]}
    save(write / _locator("tool:ui_snapshot"), trace)
    # Rechecking recomputes the record from the wire and compares it to the saved bytes.
    assert recheck_record(capture, write, "tool:ui_snapshot") == record
    damaged = {**trace, "records": [{**record, "observed": "a nicer story"}]}
    (write / _locator("tool:ui_snapshot")).unlink()
    save(write / _locator("tool:ui_snapshot"), damaged)
    with pytest.raises(ValueError, match="is not what this capture says"):
        recheck_record(capture, write, "tool:ui_snapshot")


def test_the_written_trace_carries_the_shape_the_judge_reads(tmp_path):
    write, stamp = journey_capture(tmp_path, keys=["tool:ui_snapshot"])
    capture = Capture(write, stamp)
    record = _record(capture, "tool:ui_snapshot")
    trace = {**capture.header, "records": [record]}
    assert {name: trace[name] for name in capture.header} == capture.header
    assert record["observed"].strip() and record["request"]["calls"]
    # The judge requires each of these to be a non-empty dictionary.
    for name in ("request", "reference", "actual"):
        assert isinstance(record[name], dict) and record[name]
    for cell in CELLS:
        for name in ("reference", "actual"):
            assert record[name]["cells"][cell]["calls"]
            assert record[name]["cells"][cell]["answers"]
    assert not record["fixture"], "a tool profile must not carry a case witness"
    assert len(encoded(trace)) <= 4 * 1024**2


def test_discovery_cannot_finish_before_the_overlapping_monitor_sample(tmp_path):
    from .native_monitor_receipt import _overlapping_discovery

    write, stamp = journey_capture(tmp_path, keys=list(CASES))
    capture = Capture(write, stamp)
    _overlapping_discovery(capture, "primary", "candidate")
    index, frames = capture.wire("primary", "candidate")
    discovery = next(key for (direction, key), msg in index.items() if direction == "sent"
                     and msg.get("params", {}).get("name") == "ui_wait_for")
    reply = next(i for i, f in enumerate(frames) if f["direction"] == "received"
                 and json.loads(f["text"]).get("id") == discovery)
    earlier = frames.copy()
    earlier.insert(reply - 1, earlier.pop(reply))
    capture._wires[("primary", "candidate")] = (index, earlier)
    with pytest.raises(ValueError, match="never sampled while discovery was pending"):
        _overlapping_discovery(capture, "primary", "candidate")


def test_a_case_record_names_both_sides_and_both_cells(tmp_path):
    write, stamp = journey_capture(tmp_path, keys=list(CASES))
    capture = Capture(write, stamp)
    for key in CASES:
        record = _record(capture, key)
        assert set(record["fixture"]) == set(CELLS)
        for cell in CELLS:
            assert set(record["fixture"][cell]["sides"]) == set(SIDES)
            assert set(record["fixture"][cell]["claims"]) == set(SIDES)
            for side in SIDES:
                assert record["fixture"][cell]["claims"][side]["kind"] in ("observed", "refused")
        assert not record.get("request", {}).get("calls") or record["request"]["calls"]


def test_the_whole_contract_capture_qualifies_both_cells_and_all_45_keys(tmp_path):
    write, stamp = journey_capture(tmp_path, keys=[*CASES, *profiles()])
    summary = write_evidence(write, stamp)
    index = load(write / "profiles.json")
    assert [row["id"] for row in index["rows"]] == profiles()
    assert [item["id"] for item in summary["cases"]] == list(CASES)
    assert summary["artifact"] == f"NCD-035-windows-x64-{stamp['runId']}-{stamp['attempt']}"
    assert summary["ownedCleanup"] is True
    saved = {path.name for path in (write / "traces").iterdir()}
    assert saved == {_locator(key).split("/")[1] for key in [*CASES, *profiles()]}
    # verify re-derives every trace from the wire rather than trusting the saved structure.
    again = verify_evidence(write, stamp)
    assert again == summary
    for key in [*CASES, *profiles()]:
        assert recheck_record(Capture(write, stamp), write, key)["id"] == key


@pytest.fixture
def integrated_capture(tmp_path):
    output, stamp = journey_capture(tmp_path, keys=[*CASES, *profiles()])
    stamp['card'] = 'NCD-006'
    for name in ('identity.json', 'summary.json'):
        path = output / name
        path.write_text(json.dumps({**load(path), 'card': stamp['card']}), encoding='utf-8')
    return output, stamp


def test_integrated_monitor_groups_locate_each_peers_original_reply(integrated_capture):
    from .native_monitor_receipt import replay_groups

    output, stamp = integrated_capture
    groups = replay_groups(Capture(output, stamp, expected_card='NCD-006'))
    assert {record['id'] for group in groups.values() for record in group} == set(profiles())
    row = next(row for row in groups['ui_diff'] if row['id'] == 'tool:ui_diff/fields')
    for stored in ('reference', 'actual'):
        for peer in row[stored]['cells'].values():
            index = {
                (frame['direction'], parsed['id']): parsed
                for frame in load(output / peer['receiver']['wire'])
                if type((parsed := json.loads(frame['text'])).get('id')) is int
            }
            for request_id, answer_ in zip(peer['calls'], peer['answers'], strict=True):
                request = index['sent', request_id]['params']
                assert request['name'] == 'ui_diff' and 'fields' in request['arguments']
                assert index['received', request_id]['result']['structuredContent'] == answer_
    assert not (output / 'profiles.json').exists()


def test_integrated_monitor_groups_refuse_forced_fallback_cleanup(integrated_capture):
    from .native_monitor_receipt import replay_groups

    output, stamp = integrated_capture
    path = output / 'fallback-wpf-reference-processes.json'
    rows = load(path)
    rows['peer']['forced'] = True
    path.write_text(json.dumps(rows), encoding='utf-8')
    with pytest.raises(ValueError, match='fallback/reference: owned processes did not exit cleanly'):
        replay_groups(Capture(output, stamp, expected_card='NCD-006'))


def test_integrated_monitor_groups_require_the_witness_before_the_capture(integrated_capture):
    from .native_monitor_receipt import replay_groups

    output, stamp = integrated_capture
    path = output / 'wpf-candidate-fixture-witnesses.jsonl'
    rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]
    change = next(row for row in rows if row['label'] == 'snapshot-change')
    change['nextRequest'] += 1
    path.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
    with pytest.raises(ValueError, match='capture later reports SnapshotChanged'):
        replay_groups(Capture(output, stamp, expected_card='NCD-006'))


def test_a_written_trace_is_never_silently_replaced(tmp_path):
    write, stamp = journey_capture(tmp_path, keys=["tool:ui_snapshot"])
    capture = Capture(write, stamp)
    (write / "traces").mkdir()
    trace = {**capture.header, "records": [_record(capture, "tool:ui_snapshot")]}
    target = write / _locator("tool:ui_snapshot")
    save(target, trace)
    with pytest.raises(FileExistsError):
        save(target, trace)


def test_a_trace_whose_provenance_differs_is_refused(tmp_path):
    write, stamp = journey_capture(tmp_path, keys=["tool:ui_snapshot"])
    capture = Capture(write, stamp)
    (write / "traces").mkdir()
    trace = {**capture.header, "records": [_record(capture, "tool:ui_snapshot")]}
    trace["sourceSha"] = "0" * 40
    save(write / _locator("tool:ui_snapshot"), trace)
    with pytest.raises(ValueError, match="trace provenance"):
        recheck_record(capture, write, "tool:ui_snapshot")


@pytest.mark.parametrize("damage", ["missing-reference-ack", "missing-candidate-ack", "late-recovery", "wrong-monitor", "unexpected-success"])
def test_cancel_needs_a_live_recovery_and_never_credits_an_unrelated_response(tmp_path, damage):
    write, stamp = journey_capture(tmp_path, keys=list(CASES))
    capture = Capture(write, stamp)
    side = "reference" if damage == "missing-reference-ack" else "candidate"
    path = write / f"wpf-{side}-wire.json"
    frames = load(path)
    messages = [json.loads(f["text"]) for f in frames]
    cancel = next(m for m in messages if m.get("method") == "notifications/cancelled")
    request = cancel["params"]["requestId"]
    if damage in ("missing-reference-ack", "missing-candidate-ack"):
        frames = [f for f, m in zip(frames, messages) if not (f["direction"] == "received" and m.get("id") == request)]
    elif damage == "unexpected-success":
        frames.append({"direction": "received", "text": json.dumps({"jsonrpc": "2.0", "id": request, "result": {}})})
    elif damage == "wrong-monitor":
        got = next(i for i, m in enumerate(messages) if m.get("id") == request + 4 and m.get("method") == "tools/call")
        messages[got]["params"]["arguments"]["monitor_id"] = "other"
        frames[got]["text"] = json.dumps(messages[got])
    else:
        got = next(i for i, m in enumerate(messages) if m.get("id") == request + 4 and "result" in m)
        frames[got]["monotonicNs"] += 30_000_000_000
    path.write_text(json.dumps(frames), encoding="utf-8")
    with pytest.raises(ValueError):
        _cancellations(capture, "primary", side)


def test_a_forged_cancellation_is_refused_on_the_derived_wire(tmp_path):
    write, stamp = journey_capture(tmp_path, keys=list(CASES))
    capture = Capture(write, stamp)
    assert _cancellations(capture, "primary", "candidate")
    index, frames = capture.wire("primary", "candidate")
    capture._wires[("primary", "candidate")] = (
        index,
        frames + [{"direction": "sent", "text": json.dumps({
            "jsonrpc": "2.0", "method": "notifications/cancelled",
            "params": {"requestId": 6}})}],
    )
    with pytest.raises(ValueError, match="not this peer's own cancelled wait"):
        _cancellations(capture, "primary", "candidate")


def test_legacy_wire_result_checks_the_transport_members_not_only_the_decoded_data():
    from .native_monitor_receipt import legacy_wire_result
    body = {"state": "running", "data": {"status": "PASS"}}
    base = {"content": [{"type": "text", "text": json.dumps(body)}], "isError": False}
    legacy_wire_result(Call("ui_monitor_events", {}, {}, {"result": base}))
    for change in ({"structuredContent": body}, {"resultType": "complete"}, {"isError": 0}, {"content": []}):
        with pytest.raises(ValueError):
            legacy_wire_result(Call("ui_monitor_events", {}, {}, {"result": {**base, **change}}))


def test_a_cancel_sent_after_its_acknowledgement_is_refused(tmp_path):
    write, stamp = journey_capture(tmp_path, keys=list(CASES))
    capture = Capture(write, stamp)
    index, frames = capture.wire("primary", "reference")
    cancels = [frame for frame in frames if "notifications/cancelled" in frame["text"]]
    assert cancels
    rest = [frame for frame in frames if "notifications/cancelled" not in frame["text"]]
    capture._wires[("primary", "reference")] = (index, rest + cancels)
    with pytest.raises(ValueError, match="was not sent after the wait"):
        _cancellations(capture, "primary", "reference")


def test_the_primary_case_requires_both_directions_of_the_change(tmp_path):
    write, stamp = journey_capture(tmp_path, keys=list(CASES))
    capture = Capture(write, stamp)
    base, states = timeline(capture, "primary", "candidate")
    assert [item["label"] for item in states] == ["snapshot-change", "snapshot-restore"]
    assert states[0]["changed"] == {CHANGED: {"enabled": {"before": True, "after": False}}}
    assert states[1]["changed"] == {CHANGED: {"enabled": {"before": False, "after": True}}}
    claims = _case_effects(capture, "primary", "candidate")
    assert claims["forward"] == 1 and claims["reverse"] == 1
    assert claims["kind"] == "observed"


def test_a_capture_from_a_process_the_fixture_replaced_is_refused(tmp_path):
    write, stamp = journey_capture(tmp_path, keys=list(CASES))
    lines = (write / "wpf-candidate-fixture-witnesses.jsonl").read_text(encoding="utf-8").splitlines()
    changed = json.loads(lines[-1])
    changed["observation"]["pid"] = 9999
    lines[-1] = json.dumps(changed)
    stream = "\n".join(lines) + "\n"
    for side in SIDES:
        (write / f"wpf-{side}-fixture-witnesses.jsonl").write_text(stream, encoding="utf-8")
    with pytest.raises(ValueError, match="came from different fixture windows"):
        Capture(write, stamp).scene("primary", "candidate")


def test_a_monitor_transition_with_no_witness_is_refused(tmp_path):
    write, stamp = journey_capture(tmp_path, keys=["tool:ui_monitor_poll"])
    # The diff flow reported a change, but no witness says the fixture ever applied it.
    lines = (write / "wpf-candidate-fixture-witnesses.jsonl").read_text(encoding="utf-8").splitlines()
    kept = [line for line in lines if '"snapshot-change"' not in line]
    for side in SIDES:
        (write / f"wpf-{side}-fixture-witnesses.jsonl").write_text(
            "\n".join(kept) + "\n", encoding="utf-8"
        )
    # With the change witness gone, the only transition left cannot be the one the monitors
    # reported, so the chain is refused before any reply is credited.
    with pytest.raises(ValueError, match="changed nothing|no monitor of this peer reported"):
        _case_effects(Capture(write, stamp), "primary", "candidate")


def test_a_shape_is_classified_by_its_real_outcome_before_its_tool():
    body = {"status": "BLOCKED", "unsupported": True, "backend": "pywinauto",
            "reason": "no bridge", "elements": []}
    stop = Call(
        "ui_events",
        {"action": "stop", "buffer_id": "flow"},
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": "ui_events", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {"data": body}}},
    )
    assert shape(stop, "fallback")["kind"] == "backend-refusal"
    timeout = Call(
        "ui_monitor_wait",
        {"monitor_id": "monitor", "after_cursor": 4, "timeout_ms": 0},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
         "params": {"name": "ui_monitor_wait", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 2, "result": {"structuredContent": {"data": {
            "status": "BLOCKED", "reason": "ui monitor wait timed out",
            "next_step": "poll again", "monitor_id": "monitor", "event_count": 0,
            "cursor": 4, "next_cursor": 4, "oldest_cursor": 1, "retained_event_count": 0,
            "dropped_count": 0, "stale_cursor": False,
            "evidence_refs": [{"kind": "ui_monitor", "ref": "ui_monitor:monitor",
                               "summary": "events=0 dropped=0"}]}}}},
    )
    assert shape(timeout, "primary")["kind"] == "timeout"


# ── one delivery cannot repeat an event; a re-read of a cursor may ────────────


def delivery(name, sequences, shapes, *, cursor=0, next_cursor=1, monitor=True):
    return {
        "request": max(sequences) if sequences else 0,
        "name": name,
        "monitor": monitor,
        "cursor": cursor,
        "next": next_cursor,
        "events": len(sequences),
        "shapes": shapes,
        "sequences": list(sequences),
    }


def test_one_delivery_never_contains_the_same_event_twice():
    page = delivery("mon-a", [1, 2], ["added:SnapshotAdded", "removed:SnapshotAdded"])
    assert _deduplicated("primary", "candidate", [page]) == 2
    twice = delivery("mon-a", [1, 1], ["added:SnapshotAdded", "added:SnapshotAdded"])
    with pytest.raises(ValueError, match="delivered one event twice"):
        _deduplicated("primary", "candidate", [twice])


def test_rereading_the_same_cursor_is_not_a_duplicate():
    first = delivery("mon-a", [1], ["added:SnapshotAdded"], cursor=0, next_cursor=1)
    again = delivery("mon-a", [1], ["added:SnapshotAdded"], cursor=0, next_cursor=1)
    # A client may re-read a cursor it already consumed; only one delivery can repeat an event.
    assert _deduplicated("primary", "candidate", [first, again]) == 2


def test_a_monitor_cannot_deliver_at_or_below_its_cursor():
    page = delivery("mon-a", [5], ["added:SnapshotAdded"], cursor=5, next_cursor=5)
    with pytest.raises(ValueError, match="at or below its cursor"):
        _deduplicated("primary", "candidate", [page])


@pytest.mark.parametrize("cell", ("primary", "fallback"))
def test_actual_collector_finishes_the_frozen_rows_from_each_peers_own_calls(cell):
    from .native_monitor_consumer import SessionRecorder, reply
    from .native_window_discovery_consumer import Call

    wire = _peer_journey(cell)
    recorder = SessionRecorder("wpf", "reference", cell)
    for packet, entry in zip(wire.rows, wire.calls, strict=True):
        item = Call(entry["name"], entry["arguments"], packet["request"], packet["response"])
        recorder.collect([item], effects=entry["name"] not in ("ui_diff", "ui_monitor_wait"))
    recorder.finish()
    assert len(recorder.rows) == 45
    for key in ("tool:ui_monitor_wait", "AC-035-2"):
        row = recorder.rows[key]
        assert row["facts"]["answers"] == [reply(call_) for call_ in row["calls"]]
        assert [c.request["id"] for c in row["calls"]] == sorted(c.request["id"] for c in row["calls"])


def test_plain_buffer_history_keeps_both_directions_of_a_property():
    from .native_monitor_receipt import _events

    def delta(before, after):
        return {"kind": "changed", "element_id": CHANGED,
                "changes": {"enabled": {"before": before, "after": after}}}

    page = {"events": [delta(True, False), delta(False, True)], "event_count": 2}
    _, changes = _events(page)
    assert [row["enabled"]["after"] for row in changes[CHANGED]] == [False, True]
    page["events"][1] = page["events"][0]
    with pytest.raises(ValueError, match="duplicated or discontinuous"):
        _events(page)


def test_a_control_that_changes_back_is_not_a_duplicate_event():
    forward = delivery("mon-a", [1], ["changed:SnapshotChanged"], cursor=0, next_cursor=1)
    back = delivery("mon-a", [2], ["changed:SnapshotChanged"], cursor=1, next_cursor=2)
    assert _deduplicated("primary", "candidate", [forward, back]) == 2


def test_a_buffer_read_reports_its_history_without_cursors():
    read = _page(
        Call(
            "ui_events",
            {"action": "read", "buffer_id": "ev-id"},
            {"id": 1, "method": "tools/call", "params": {"name": "ui_events", "arguments": {}}},
            {"result": {"structuredContent": {"data": {
                "status": "PASS",
                "buffer_id": "ev-id",
                "source": "polling",
                "events": [{"kind": "added", "element": {"element_id": "SnapshotAdded"}}],
                "event_count": 1,
                "dropped_count": 0,
                "evidence_refs": [{"kind": "ui_events", "ref": "ui_events:ev-id",
                                   "summary": "events=1 dropped=0"}],
            }}}},
        )
    )
    assert read["monitor"] is False
    assert read["shapes"] == ["added:SnapshotAdded"]


# ── owned cleanup and the receipt marker ──────────────────────────────────────


def test_every_owned_process_of_both_peers_must_be_reaped(tmp_path):
    needs_archive()
    output, stamp = archived(tmp_path)
    capture = Capture(output, stamp)
    for cell in CELLS:
        for side in SIDES:
            assert capture.processes(cell, side)["peer"]["remaining_observed_processes"] == 0
    record = json.loads((output / "fallback-wpf-reference-processes.json").read_text(encoding="utf-8"))
    record["peer"]["forced"] = True
    (output / "fallback-wpf-reference-processes.json").write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(ValueError, match="owned processes did not exit cleanly"):
        Capture(output, stamp).processes("fallback", "reference")


def test_the_capture_summary_must_not_hide_a_failure(tmp_path):
    needs_archive()
    output, stamp = archived(tmp_path)
    summary = json.loads((output / "summary.json").read_text(encoding="utf-8"))
    summary["errors"] = {"primary/wpf-candidate": "monitor start failed"}
    (output / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    with pytest.raises(ValueError, match="recorded failures"):
        Capture(output, stamp).identity()


def test_verify_refuses_before_it_reads_anything_unproven(tmp_path):
    needs_archive()
    output, stamp = archived(tmp_path)
    with pytest.raises(ValueError, match="not qualified"):
        verify_evidence(output, stamp)


def test_the_receipt_needs_the_digest_of_the_archive_it_was_uploaded_in(tmp_path):
    needs_archive()
    output, stamp = archived(tmp_path)
    with pytest.raises(ValueError, match="missing uploaded archive digest"):
        receipt(output, stamp, "not-a-digest")
    with pytest.raises(ValueError, match="missing uploaded archive digest"):
        receipt(output, stamp, "A" * 64)
