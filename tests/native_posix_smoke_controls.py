"""Exercise durable smoke controls through a disposable installed POSIX stdio peer."""

from __future__ import annotations

import asyncio
import json
from os.path import lexists
from pathlib import PurePosixPath
from time import monotonic_ns
from uuid import uuid4

from . import native_smoke_plan_files as plans
from . import native_smoke_probe_profiles as probes
from . import native_smoke_state_matrix as state
from .native_expression_consumer import tool_envelope
from .native_expression_receipt import transactions
from .native_install_runner import require
from .native_smoke_app_diagnostics import SCHEMA as DIAGNOSTIC_SCHEMA
from .native_smoke_qualification_receipt import Connection

DURABLE = "smoke-durable-control"
MISSING = "smoke-missing-run"
PREFLIGHT = "smoke-wrapper-preflight"
GUARD = "smoke-wrapper-guard"
START = "runtime_smoke_start"
STOP = state.STOP
MARK = "runtime_smoke_mark_event_cursor"
DELTA = probes.EVENT_DELTA
TAIL = "runtime_smoke_tail_events"
WAIT = probes.WAIT
RESULT = plans.RESULT
BUNDLE = probes.EVIDENCE_BUNDLE
CLEAN = "runtime_smoke_cleanup_contract"
STOP_SEQUENCE = (("started", "RUNNING"), ("stop_requested", "STOPPING"), ("stopped", "STOPPED"))
TOOLS = {
    DURABLE: {START, STOP, MARK, DELTA, TAIL, WAIT, RESULT, BUNDLE, CLEAN, plans.RUN},
    MISSING: {RESULT, STOP, MARK, DELTA, TAIL, WAIT, BUNDLE},
    PREFLIGHT: {probes.VALIDATE_PROBE, probes.RUN_PROBE, WAIT, RESULT},
    GUARD: {probes.VALIDATE_PROBE, probes.RUN_PROBE},
}
PROFILES = {
    DURABLE: {
        START: ("start", "plan"), STOP: ("stop", "run_id"),
        MARK: ("mark", "run_id", "agent_mode", "include_app_diagnostics"),
        DELTA: ("page-1", "cursor", "event_limit", "agent_mode"),
        TAIL: ("bounded-tail", "after_cursor", "limit", "run_id"),
        WAIT: ("zero-wait", "after_cursor", "event_limit", "agent_mode", "run_id", "timeout_ms", "poll_interval_ms"),
        RESULT: ("stopped-result", "run_id"),
        BUNDLE: ("bounded-bundle", "after_cursor", "event_limit", "agent_mode", "run_id"),
        CLEAN: ("clean",),
    },
    PREFLIGHT: {probes.VALIDATE_PROBE: ("validate", "debug_preflight"),
                probes.RUN_PROBE: ("run", "debug_preflight")},
    GUARD: {probes.VALIDATE_PROBE: ("validate", "tracepoint_guard")},
}
WAIT_MS = 80
WAIT_BUDGET_NS = 900_000_000
RECOVERY_WAIT_MS = 8000
PENDING = "control-unwritten.json"
MARKER = "control-recovery.json"
GUARD_SOURCE = "ControlGuard.cs"
GUARD_BYTES = b"internal class ControlGuard { internal const int Value = 1; }\n"


def same(left, right):
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


class Live:
    def __init__(self, peer, record):
        self.peer = peer
        self.calls = record["controlCalls"] = {}
        self.timings = record["controlTimingsNs"] = {}
        self.absences = record["controlAbsent"] = {}

    async def call(self, label, name, /, **arguments):
        sent = monotonic_ns()
        ident = await self.peer.begin("tools/call", {"name": name, "arguments": arguments})
        self.calls[label] = ident
        reply = await self.peer.response(ident)
        self.timings[label] = [sent, monotonic_ns()]
        result = reply.get("result")
        require(isinstance(result, dict) and "error" not in reply and result.get("isError", False) is False,
                f"{label}: MCP call did not return an application envelope: {reply}")
        data, envelope = tool_envelope(result)
        require(data and not envelope.get("error"), f"{label}: missing application data: {reply}")
        return data

    def absent(self, label, path):
        self.absences[label] = not lexists(path)
        require(self.absences[label], f"{label}: the held file was present")

    async def poll(self):
        await asyncio.sleep(.04)


class Replay:
    def __init__(self, frames, calls, *, timings=None, absences=None):
        self.wire = Connection(frames)
        self.calls, self.used, self.timings, self.absences = calls, {}, timings, absences

    async def call(self, label, name, /, **arguments):
        require(label in self.calls, f"{label}: original exchange was not observed")
        ident = self.calls[label]
        sent, data, _, location = self.wire.take(ident, name, arguments)
        reply = self.wire.frames[location["received"]][1]
        require("error" not in reply and reply["result"].get("isError", False) is False,
                f"{label}: unusable original application reply")
        require(same(sent, arguments), f"{label}: wrong original argument types")
        require(not self.used or location["sent"] > next(reversed(self.used.values()))["received"],
                f"{label}: wrong original exchange order")
        self.used[label] = {**location, "tool": name, "arguments": sent}
        return data

    def absent(self, label, path):
        require(self.absences[label] is True, f"{label}: no independent held-file absence")

    async def poll(self):
        # Replay reads the recorded polls without waiting on the old clock.
        pass


def elapsed(wire, label):
    interval = wire.timings.get(label)
    require(isinstance(interval, list) and len(interval) == 2, f"{label}: missing original clock interval")
    start, end = interval
    require(type(start) is type(end) is int and 0 < start < end, f"{label}: missing original clock interval")
    return end - start


def lifecycle_token(run_id, position):
    return {"run_id": run_id, "after_cursor": position, "next_cursor": position,
            "oldest_cursor": 1, "dropped_count": 0, "stale_cursor": False}


def require_window(window, end, *, after=None, limit=None):
    expected = {"next_cursor": end, "oldest_cursor": 1, "dropped_count": 0, "stale_cursor": False}
    if after is not None:
        expected.update(after_cursor=after, limit=limit)
    require(same({key: window.get(key) for key in expected}, expected), "wrong lifecycle evidence window")


def require_delta(packet, run_id, events, after, *, compact):
    page = events[after:after + 1]
    require(packet["run_id"] == run_id and packet["status"] == "PASS" and packet["final"] is True
            and same(packet["events"], page) and not packet.get("source_deltas"), "wrong lifecycle delta page")
    require_window(packet["event_cursor"], len(events), after=after, limit=1)
    cursor = lifecycle_token(run_id, after + len(page))
    require(same(packet["cursor"], cursor), "lifecycle continuation skipped or duplicated an event")
    if compact:
        probes.verify_delta_guidance(packet, cursor)


def _terminal_summary(result, case_count):
    elapsed_ms = result.get("elapsed_ms")
    require(type(elapsed_ms) is int and elapsed_ms >= 0, "missing terminal duration")
    cleanup = {"status": "PASS", "attempted": [], "failures": [], "failed_case_cleanups": [],
               "tracepoints_removed": 0, "isolated_profiles_torn_down": 0,
               "debug_stop": None, "process_registry_after": None}
    require(same(result.get("cleanup"), cleanup), "terminal result changed the probe-only cleanup")
    require(isinstance(result.get("reason"), str) and result["reason"], "missing terminal reason")
    expected = {
        "status": result["status"], "reason": result["reason"], "elapsed_ms": elapsed_ms,
        "action_count": result["action_count"], "case_count": case_count, "generated_case_count": 0,
        "cleanup": cleanup, "evidence_refs": result["evidence_refs"],
    }
    require(same(result.get("compact"), expected), "terminal result did not retain the bounded summary")
    return expected


def _require_terminal_event(events, summary):
    require(all("result_compact" not in event for event in events[:-1])
            and events[-1].get("reason") == summary["reason"]
            and same(events[-1].get("result_compact"), summary),
            "terminal event omitted or changed result_compact")


def require_stop_events(events, run_id, summary):
    actual = [(row["cursor"], row["run_id"], row["kind"], row["status"]) for row in events]
    expected = [(i, run_id, *event) for i, event in enumerate(STOP_SEQUENCE, 1)]
    require(same(actual, expected), "wrong original stop event sequence")
    _require_terminal_event(events, summary)


def require_clean_terminal(data):
    cleanup = data.get("cleanup")
    require(isinstance(cleanup, dict) and cleanup.get("status") == "PASS"
            and cleanup.get("failures") == cleanup.get("failed_case_cleanups") == []
            and not cleanup.get("pending_file_worker") and data.get("contaminated", False) is False,
            "unconfirmed result cleanup")


def require_stopped(stopped, retained, run_id):
    for packet in (stopped, retained):
        require(state.stopped_result(packet, run_id), "wrong stopped cleanup or retained stopped result")
        require_clean_terminal(packet)
    require(same(stopped["cleanup"], retained["cleanup"]), "stopped cleanup changed between replies")


def require_timeout(data, run_id, duration, *, zero=False):
    require(data["run_id"] == run_id and data["status"] == "BLOCKED" and data["final"] is False
            and data["lifecycle_status"] == "RUNNING" and data["reason"] == "runtime smoke wait timed out"
            and data.get("cleanup") is None and (0 if zero else 60_000_000) <= duration < WAIT_BUDGET_NS,
            "wait timeout did not return the held run within its observed deadline")


def require_missing(packet, run_id):
    require(packet.get("run_id") == run_id and packet.get("status") == "FAIL"
            and packet.get("reason") == "runtime smoke run not found" and packet.get("result") is None
            and not any(packet.get(key) for key in ("cursor", "events", "source_deltas", "evidence_refs", "cleanup")),
            "missing-run refusal was absent or disclosed evidence")


def held_plan(path):
    return {"schema": probes.SCHEMA, "name": "held-posix-control", "cases": [{
        "id": "pending", "transitions": [{"id": "hold", "settle": {"idle_ms": 0}, "probes": [{
            "kind": "app_diagnostics", "name": "pending", "phase": "after", "schema": DIAGNOSTIC_SCHEMA,
            "app": {"name": "NativeOutputApp"}, "status": "PASS", "observations": [],
            "redaction": {"omit_fields": []},
            "limits": {"max_text_length": 240, "max_list_items": 8, "max_json_bytes": 32768},
            "wait_json": {"path": str(path), "timeout_ms": 14000, "poll_interval_ms": 40},
        }]}],
    }]}


def require_recovery_summary(result, action_count, references):
    require(isinstance(result, dict), "missing terminal recovery result")
    require_clean_terminal(result)
    require(result.get("status") == "PASS" and same(result.get("action_count"), action_count)
            and same(result.get("evidence_refs"), references) and result.get("failed_assertions") == []
            and result["cleanup"].get("attempted") == [],
            "terminal recovery result did not match the issued plan's actions and evidence")
    return _terminal_summary(result, case_count=1)


def require_recovery_packet(packet, action_count, references):
    require_clean_terminal(packet)
    result = packet.get("result")
    summary = require_recovery_summary(result, action_count, references)
    require("cases" not in result and same(packet.get("evidence_refs"), references)
            and same(packet["cleanup"], result["cleanup"]), "recovery packet lost its bounded result or cleanup")
    return summary


async def compact_result(wire, admission, plan, value):
    declared_case, = plan["cases"]
    declared_transition, = declared_case["transitions"]
    spec, = declared_transition["probes"]
    action_count = int("action" in declared_transition)
    require(action_count == 0, "recovery plan was not probe-only")
    name = spec.get("name", spec["kind"])
    evidence_ref = f"file:{PurePosixPath(spec['path']).name}:{spec['jsonpath']}"
    references = [{"case_id": declared_case["id"], "phase": spec["phase"], "probe": name,
                   "evidence_ref": evidence_ref}]

    run_id = plans.run_id_of(admission)
    require(run_id and not probes.admission_error(admission, run_id, agent_mode=True), "wrong compact run admission")
    require(admission.get("app_diagnostics_history") == [], "recovery admission lost its empty diagnostics history")
    packet = await wire.call("recover-evidence", BUNDLE, run_id=run_id, agent_mode=True, event_limit=20)
    followup = probes.bundle_followup(packet, run_id, expected_action_count=action_count)
    sequence = [("started", "RUNNING"), ("completed", "PASS")]
    require([(event.get("kind"), event.get("status")) for event in packet["events"]]
            == (sequence if packet["final"] else sequence[:1]), "unexpected recovery bundle lifecycle")
    terminal_summary = None
    if packet["final"]:
        terminal_summary = require_recovery_packet(packet, action_count, references)
        _require_terminal_event(packet["events"], terminal_summary)
    else:
        require("cleanup" in packet and packet["cleanup"] is None and packet.get("evidence_refs") == [],
                "active recovery bundle published terminal evidence or cleanup")

    waited = await wire.call("recover-wait", WAIT, run_id=run_id, timeout_ms=RECOVERY_WAIT_MS)
    require(waited.get("status") == waited.get("lifecycle_status") == "PASS" and waited.get("final") is True
            and elapsed(wire, "recover-wait") < RECOVERY_WAIT_MS * 1_000_000 + WAIT_BUDGET_NS,
            "completed wait did not return the settled recovery within its observed deadline")
    wait_events = probes.lifecycle_events(waited, run_id, 0, event_limit=50)
    wait_summary = require_recovery_packet(waited, action_count, references)
    if terminal_summary is not None:
        require(same(terminal_summary, wait_summary), "recovery wait changed the terminal bundle summary")
    delta = await wire.call("recover-delta", DELTA, **followup["arguments"])
    probes.verify_evidence_delta(delta, packet, run_id)
    require([(event.get("kind"), event.get("status")) for event in wait_events]
            == sequence
            and same(wait_events, packet["events"] + delta["events"]),
            "recovery wait and delta did not observe the same start and completion")
    _require_terminal_event(wait_events, wait_summary)

    result = await wire.call("recover-result", RESULT, run_id=run_id)
    require(result.get("run_id") == run_id and result.get("lifecycle_status") == "PASS" and result.get("final") is True
            and same(require_recovery_summary(result, action_count, references), wait_summary),
            "retained recovery result did not match the completed wait")
    case, = result["cases"]
    transition, = case["transitions"]
    case_cleanup = case["cleanup"]
    require(case["id"] == declared_case["id"] and transition["id"] == declared_transition["id"]
            and case["status"] == transition["status"] == case_cleanup["status"] == "PASS"
            and case_cleanup.get("case_id") == declared_case["id"]
            and case_cleanup.get("failures") == case_cleanup.get("attempted") == []
            and not case_cleanup.get("pending_file_worker") and case.get("failed_assertions") == []
            and case["actions"] == transition["actions"] == [],
            "retained recovery case or transition did not complete as a clean probe-only operation")
    expected_probe = {"kind": spec["kind"], "name": name, "status": "PASS", "resolved_path": spec["path"],
                      "jsonpath": spec["jsonpath"], "value": value, "evidence_ref": evidence_ref}
    phase = spec["phase"]
    other_phase = "before" if phase == "after" else "after"
    require(transition["probes"][other_phase] == [], "unexpected probe outside the recovery plan's phase")
    observed, = transition["probes"][phase]
    require(same({key: observed.get(key) for key in expected_probe}, expected_probe)
            and same(transition["settle"], {"status": "PASS", **declared_transition["settle"]}),
            "retained recovery did not observe the original marker with the issued plan's probe and settle")


def require_held_diagnostics(plan, active, mark, plain, zero):
    case, = plan["cases"]
    transition, = case["transitions"]
    probe, = transition["probes"]
    wait = probe["wait_json"]
    expected = {
        "case_id": case["id"], "transition_index": 0, "phase": probe["phase"], "probe": probe["name"],
        "status": "RUNNING", "reason": "waiting for app_diagnostics.wait_json",
        "progress": {"field": "wait_json", "metadata": {
            "path": wait["path"], "observed": False, "polls": 1, "timeout_ms": wait["timeout_ms"],
        }},
        "evidence_ref": f"diagnostic:app_diagnostics:{probe['app']['name']}",
    }
    history = active.get("app_diagnostics_history")
    require(same(history, [expected]), "active diagnostics history did not describe the held probe")
    count = len(history)
    marked = {"app_diagnostics": {"after_index": count, "entry_count": count}}
    buffered = {"app_diagnostics": {"after_index": 0, "entry_count": count}}
    require(same(mark["cursor"].get("sources"), marked), "mark did not advance past the active diagnostics history")
    for packet in (plain, zero):
        require(same(packet["event_cursor"].get("sources"), buffered), "wait skipped buffered diagnostics history")
    probes.verify_delta_guidance(zero, {**lifecycle_token(active["run_id"], 1), "sources": buffered})


async def durable(wire, project, value):
    pending = project / PENDING
    plan = held_plan(pending)
    wire.absent("before-start", pending)
    started = await wire.call("start", START, plan=plan)
    run_id = plans.run_id_of(started)
    require(run_id and state.active_result(started, run_id), "start did not admit a durable run")
    require(started.get("app_diagnostics_history") == [], "start lost its empty diagnostics history")
    for index in range(75):
        current = await wire.call(f"progress-{index}", BUNDLE, run_id=run_id)
        require(state.active_result(current, run_id) and current["result"] is None, "diagnostic wait was not held")
        diagnostics = current["event_cursor"].get("sources", {}).get("app_diagnostics", {})
        if diagnostics.get("entry_count"):
            require(type(diagnostics["entry_count"]) is int and diagnostics["entry_count"] == 1,
                    "held diagnostic published more than one progress record")
            break
        await wire.poll()
    else:
        raise ValueError("no held diagnostic progress appeared")

    overlap = await wire.call("overlap", START, plan={**plan, "name": "second-posix-control"})
    require(overlap["status"] == "BLOCKED" and overlap["reason"] == "runtime smoke run already active"
            and overlap["run_created"] is False and overlap.get("run_id") is None
            and overlap["active_run_id"] == run_id and overlap["active_status"] == "RUNNING",
            "overlapping start did not refuse against the original active run")

    flags = {"include_debug_output": False, "include_trace_source": False}
    mark = await wire.call("mark", MARK, run_id=run_id, agent_mode=True, include_app_diagnostics=True, **flags)
    excluded = await wire.call("mark-excluded", MARK, run_id=run_id, agent_mode=True,
                               include_app_diagnostics=False, **flags)
    for packet in (mark, excluded):
        require(packet["status"] == "PASS" and packet["final"] is False and packet["run_id"] == run_id
                and packet["agent_mode"]["profile"] == "compact", "mark is not from the held original run")
        probes.verify_delta_guidance(packet, packet["cursor"])
    marked = mark["cursor"]
    bare = excluded["cursor"]
    require(same(bare, lifecycle_token(run_id, 1)) and same({k: v for k, v in marked.items() if k != "sources"}, bare),
            "mark did not include and exclude the original diagnostic source")

    plain = await wire.call("wait", WAIT, run_id=run_id, timeout_ms=WAIT_MS, poll_interval_ms=10)
    require_timeout(plain, run_id, elapsed(wire, "wait"))
    zero = await wire.call("zero-wait", WAIT, run_id=run_id, after_cursor=1, event_limit=1,
                           agent_mode=True, timeout_ms=0, poll_interval_ms=0)
    require_timeout(zero, run_id, elapsed(wire, "zero-wait"), zero=True)
    require(zero["events"] == [] and zero["agent_mode"]["profile"] == "compact", "zero wait replayed a consumed event")
    require_window(zero["event_cursor"], 1, after=1, limit=1)
    wire.absent("before-stop", pending)
    active = await wire.call("active-result", RESULT, run_id=run_id)
    require(state.active_result(active, run_id), "timeout canceled the run or returned a foreign result")
    require_held_diagnostics(plan, active, mark, plain, zero)
    stopped = await wire.call("stop", STOP, run_id=run_id)
    retained = await wire.call("stopped-result", RESULT, run_id=run_id)
    require_stopped(stopped, retained, run_id)
    tail = await wire.call("all-events", TAIL, run_id=run_id)
    require(tail["status"] == "STOPPED" and tail["final"] is True and tail["run_id"] == run_id,
            "tail did not return the retained stopped lifecycle")
    events = tail["events"]
    summary = _terminal_summary(retained, case_count=0)
    require(same(_terminal_summary(stopped, case_count=0), summary), "stop changed its retained summary")
    require_stop_events(events, run_id, summary)
    require_window(tail, len(events))
    bounded = await wire.call("bounded-tail", TAIL, run_id=run_id, after_cursor=1, limit=1)
    compact = await wire.call("bounded-bundle", BUNDLE, run_id=run_id, after_cursor=1, event_limit=1, agent_mode=True)
    require(all(packet["run_id"] == run_id and packet["final"] is True and same(packet["events"], events[1:2])
                for packet in (bounded, compact)), "bounded reads did not return only the original stop request")
    require(bounded["status"] == "STOPPED" and compact["status"] == "IMPASSE" and compact["lifecycle_status"] == "STOPPED"
            and compact["agent_mode"]["profile"] == "compact" and compact["result"]["status"] == "IMPASSE"
            and same(compact["cleanup"], retained["cleanup"])
            and same(_terminal_summary(compact["result"], case_count=0), summary),
            "stopped evidence bundle lost the result or cleanup")
    require_window(bounded, len(events))
    require_window(compact["event_cursor"], len(events), after=1, limit=1)
    for after in range(1, 4):
        packet = await wire.call(f"page-{after}", DELTA, cursor=bare, event_limit=1, agent_mode=True)
        require_delta(packet, run_id, events, after, compact=True)
        bare = packet["cursor"]
    clean = await wire.call("clean", CLEAN)
    require(clean["status"] == "PASS" and clean["contaminated"] is False, "stop left cleanup contamination")
    wire.absent("after-stop", pending)

    recovery_plan = state.make_recovery_plan(project / MARKER)
    admission = await wire.call("recover", plans.RUN, plan=recovery_plan, agent_mode=True)
    recovered = plans.run_id_of(admission)
    require(recovered and recovered != run_id, "cleanup did not admit a different recovery run")
    await compact_result(wire, admission, recovery_plan, value)


async def missing(wire, run_id):
    failures = {}
    for tool in (RESULT, STOP, MARK, TAIL, WAIT, BUNDLE, DELTA):
        args = {"run_id": run_id} if tool != DELTA else {"cursor": {"run_id": run_id, "after_cursor": 0}}
        packet = await wire.call(tool, tool, **args)
        try:
            require_missing(packet, run_id)
        except ValueError as exc:
            failures[tool] = str(exc)
    require(not failures, f"missing-run control failures: {failures}")


async def wrapper(wire, project, scenario, value):
    if scenario == PREFLIGHT:
        arguments = {"probe": {"kind": "file.json", "name": "preflight-control", "path": str(project / MARKER),
                               "jsonpath": plans.EXPRESSION}, "debug_preflight": True}
        summary = {**probes.generated_plan(arguments), "debug_preflight": True}
    else:
        arguments = {"probe": {"kind": "debug.tracepoint", "name": "guard-control", "file": str(project / GUARD_SOURCE),
                               "line": 1, "expression": "1", "expected_hit_count": 0},
                     "tracepoint_guard": {"cleanup": {"operations": [probes.REMOVE]}}}
        summary = probes.generated_plan(arguments)
    checked = await wire.call("validate", probes.VALIDATE_PROBE, **arguments)
    require(not plans.validation_error(checked, None) and checked["run_created"] is False
            and same(checked["generated_plan"], summary), "wrapper validation lost its option or attempted execution")
    invalid = {**arguments, "budgets": {"max_actions": "not-an-integer"}}
    rejected = await wire.call("reject", probes.RUN_PROBE, **invalid)
    require(not plans.validation_error(rejected, None, probes.INVALID_BUDGET) and rejected["run_created"] is False
            and same(rejected["generated_plan"], summary), "malformed wrapper request did not refuse without starting")
    if scenario == PREFLIGHT:
        started = await wire.call("run", probes.RUN_PROBE, **arguments)
        run_id = plans.run_id_of(started)
        require(run_id and started["run_created"] is True and same(started["generated_plan"], summary)
                and not probes.admission_error(started, run_id, agent_mode=False), "preflight was not admitted")
        waited = await wire.call("wait", WAIT, run_id=run_id, timeout_ms=8000)
        result = await wire.call("result", RESULT, run_id=run_id)
        require_clean_terminal(waited)
        require_clean_terminal(result)
        probe = probes.terminal_probe(result, run_id, "run_probe", "probe", "after")
        require(plans.same_path(probe["resolved_path"], project / MARKER) and probe["name"] == "preflight-control"
                and probe["status"] == "PASS" and probe["kind"] == "file.json"
                and probe["jsonpath"] == plans.EXPRESSION and probe["value"] == value
                and waited["run_id"] == run_id and waited["status"] == "PASS" and waited["final"] is True,
                "preflight run did not observe the original file")
        baseline = result["baseline"]
        step, = baseline["steps"]
        cleanup = step["result"]
        require(baseline["status"] == "PASS" and baseline["cleanup"]["status"] == "PASS"
                and baseline["cleanup"]["failures"] == [] and step["id"] == "debug_preflight"
                and step["kind"] == "debug_hygiene_preflight" and step["status"] == cleanup["status"] == "PASS"
                and cleanup["remaining_breakpoints"] == cleanup["cleanup_errors"] == [],
                "terminal wrapper result did not prove the idle preflight step")


async def check_idle(wire, label):
    packet = await wire.call(label, plans.STATE)
    status = packet["state"]
    require((status.get("event") if isinstance(status, dict) else status) == "idle", "control changed debug state")


async def exercise(wire, scenario, project, value):
    await check_idle(wire, "before")
    if scenario == DURABLE:
        await durable(wire, project, value)
    elif scenario == MISSING:
        await missing(wire, value)
    else:
        await wrapper(wire, project, scenario, value)
    await check_idle(wire, "after")


async def capture(peer, project, folder, record, scenario):
    """Run within an already admitted, idle, isolated installed Peer. Caller owns EOF and retirement."""
    require(scenario in TOOLS and TOOLS[scenario] | {plans.STATE} <= set(peer.tools), "missing installed controls")
    value = uuid4().hex
    if scenario in (DURABLE, PREFLIGHT):
        data = json.dumps({"run_id": value}).encode("utf-8")
        for path in (project / MARKER, folder / MARKER):
            with path.open("xb") as output:
                output.write(data)
    elif scenario == GUARD:
        for path in (project / GUARD_SOURCE, folder / GUARD_SOURCE):
            with path.open("xb") as output:
                output.write(GUARD_BYTES)
    else:
        record["unallocatedRunId"] = value
    await exercise(Live(peer, record), scenario, project, value)
    if scenario in (DURABLE, PREFLIGHT):
        require((project / MARKER).read_bytes() == data, "original recovery marker changed")
    elif scenario == GUARD:
        require((project / GUARD_SOURCE).read_bytes() == GUARD_BYTES, "original guard source changed")


def require_process_cleanup(record, platform):
    from .native_posix_behavior import validate_cleanup

    validate_cleanup(record, platform.startswith("linux-"))
    cleanup = record["cleanup"]
    require(cleanup["remaining_identities"] == [] and "server" in cleanup["roles"],
            "missing server witness or retained process identity after natural EOF")


async def replay_cell(folder, record, platform):
    """Regrade the original cell; the caller checks reservation and installed entry identity first."""
    scenario = record["scenario"]
    require(scenario in TOOLS and record["issues"] == [], "failed or foreign smoke control cell")
    require_process_cleanup(record, platform)
    frames = json.loads((folder / "frames.json").read_bytes())
    calls = record["controlCalls"]
    exchanged = transactions(frames, single_session=True)
    require(sorted(calls.values()) == sorted(item["request"]["id"] for item in exchanged)
            and all(item["response"] is not None for item in exchanged), "unattributed original control call")
    wire = Replay(frames, calls, timings=record["controlTimingsNs"], absences=record["controlAbsent"])
    value = None
    if scenario in (DURABLE, PREFLIGHT):
        marker = json.loads((folder / MARKER).read_bytes())
        value = marker["run_id"]
        require(marker == {"run_id": value} and isinstance(value, str) and uuid4_format(value), "invalid original marker")
    elif scenario == GUARD:
        require((folder / GUARD_SOURCE).read_bytes() == GUARD_BYTES, "unexpected retained guard source")
    else:
        value = record["unallocatedRunId"]
        require(uuid4_format(value), "invalid missing-run control")
    await exercise(wire, scenario, PurePosixPath(record["project"]), value)
    require(wire.used.keys() == calls.keys(), "missing or unattributed control labels")
    return wire.used


def uuid4_format(value):
    return isinstance(value, str) and len(value) == 32 and all(ch in "0123456789abcdef" for ch in value)


def profile_rows(captures):
    """Map only independently replayed reference/candidate pairs into the POSIX workbook."""
    rows = {}
    for scenario, tools in PROFILES.items():
        cells = captures.get(scenario, {})
        if not {"reference", "candidate"} <= cells.keys():
            continue
        for tool, (label, *operands) in tools.items():
            for operand in (*operands, "") if scenario == DURABLE else operands:
                ident = f"tool:{tool}" + (f"/{operand}" if operand else "")
                rows[ident] = {}
                for side in ("reference", "candidate"):
                    cell = cells[side]
                    exchange = cell["calls"][label]
                    require(exchange["tool"] == tool and (not operand or operand in exchange["arguments"]),
                            f"{ident}: original request omitted its literal operand")
                    rows[ident][side] = {"wire": cell["wire"], "requestId": exchange["id"],
                                         "arguments": exchange["arguments"]}
    return rows
