"""Exercise the public probe wrapper and its guard against an installed MCP peer."""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
import shutil
import sys
import time
from ctypes import wintypes
from pathlib import Path
from uuid import uuid4

from . import native_instrumentation_runner as instrumentation
from . import native_smoke_plan_files as smoke
from .native_install_journey import Family

VALIDATE_PROBE = "runtime_smoke_validate_probe"
RUN_PROBE = "runtime_smoke_run_probe"
EVIDENCE_BUNDLE = "runtime_smoke_evidence_bundle"
EVENT_DELTA = "runtime_smoke_get_event_delta"
WAIT = "runtime_smoke_wait_for_result"
STOP = "runtime_smoke_stop"
REMOVE = "debug.tracepoint.remove"
SCHEMA = "netcoredbg.runtime_smoke.v2"
BUDGETS = {"max_actions": 1, "max_elapsed_seconds": 8}
INVALID_BUDGET = "budgets.max_actions must be an integer"
DARWIN_WAIT_MS = 1500
DARWIN_STOP_WAIT_MS = 6000
WAIT_CLOCK_TOLERANCE_MS = 30
NS_PER_MS = 1_000_000


_ADMISSION_ACTIONS = (EVIDENCE_BUNDLE, WAIT, "runtime_smoke_tail_events", smoke.RESULT, "runtime_smoke_stop")


def application_data(envelope: dict) -> dict:
    body = envelope.get("data")
    return body if isinstance(body, dict) and not {"error", "protocolError"}.intersection(envelope) else {}


def admission_hints_error(envelope: dict, *, running: bool) -> str | None:
    actions = envelope.get("next_actions")
    if not isinstance(actions, list) or not all(isinstance(action, str) for action in actions):
        return "missing public action hints"
    if running:
        observed = tuple(action for action in actions if action.startswith("runtime_smoke_"))
        return None if observed == _ADMISSION_ACTIONS else "admitted run lacked the released evidence and event actions"
    return "refused or validate-only request recommended an active-run action" if set(actions).intersection(_ADMISSION_ACTIONS) else None


class ProfileWire:
    def __init__(self, peer: smoke.Peer, calls: dict[str, int], *, timings=None):
        self.peer, self.calls, self.timings = peer, calls, timings

    async def payload(self, label: str, name: str, /, **arguments) -> dict:
        return application_data(await self.tool(label, name, **arguments))

    async def tool(self, label: str, name: str, /, **arguments) -> dict:
        label = label.split(":", 1)[-1]
        if label in self.calls:
            # Journey's independent checkpoint poll can ask for the same state twice.
            occurrence = 2
            while f"{label}-{occurrence}" in self.calls:
                occurrence += 1
            label = f"{label}-{occurrence}"
        sent = time.monotonic_ns() if self.timings is not None else None
        key = await self.peer.begin("tools/call", {"name": name, "arguments": arguments})
        self.calls[label] = key
        response = await self.peer.response(key)
        if self.timings is not None:
            self.timings[label] = [sent, time.monotonic_ns()]
        if "error" in response:
            return {"protocolError": response["error"]}
        result = response["result"]
        _, envelope = smoke.tool_envelope(result)
        if result.get("isError") is True and "error" not in envelope:
            return {"error": envelope.get("text", result)}
        return envelope


def generated_plan(arguments: dict) -> dict:
    probe = arguments["probe"]
    expected = {
        "schema": SCHEMA, "plan_name": arguments.get("name", f"run-probe-{probe['name']}"), "case_count": 1,
        "transition_count": 1, "action_kind": "ui.noop", "probe_kind": probe["kind"],
        "probe_name": probe["name"], "probe_phase": arguments.get("phase", "after"),
    }
    if "tracepoint_guard" in arguments:
        expected["tracepoint_guard"] = {"cleanup_operations": [REMOVE]}
    return expected


def wrapper_error(reply: dict, arguments: dict) -> str | None:
    probe = arguments["probe"]
    generated = reply.get("generated_plan")
    if (not isinstance(generated, dict) or generated != generated_plan(arguments)
            or type(generated["case_count"]) is not int or type(generated["transition_count"]) is not int
            or reply.get("probe") != {key: probe[key] for key in ("kind", "name")}):
        return "wrapper summary did not describe the requested probe and generated plan"
    return None


def guidance_error(reply: dict, tool: str, arguments: dict) -> str | None:
    guide = reply.get("agent_mode")
    if not isinstance(guide, dict) or guide.get("profile") != "compact":
        return "missing compact agent guidance"
    defaults = guide.get("defaults")
    if (not isinstance(defaults, dict) or defaults.get("profile") != "agent"
            or type(defaults.get("event_limit")) is not int or defaults["event_limit"] != 20
            or defaults.get("raw_evidence") != {"include_raw_dumps": False, "tree_dump_policy": "omit",
                                                "screenshot_policy": "artifact-reference"}):
        return "compact agent guidance did not preserve its bounded evidence defaults"
    request = guide.get("next_request")
    if (guide.get("primary_next_action") != tool
            or not isinstance(request, dict) or request.get("tool") != tool):
        return "agent guidance pointed to the wrong tool"
    observed = request.get("arguments")
    if json.dumps(observed, sort_keys=True) != json.dumps(arguments, sort_keys=True):
        return "agent guidance omitted or changed the next request arguments"
    return None


def validation_error(reply: dict, arguments: dict, *, malformed: bool = False) -> str | None:
    error = wrapper_error(reply, arguments) or smoke.validation_error(
        reply, None, INVALID_BUDGET if malformed else None
    )
    if error:
        return error
    if reply.get("run_created") is not False or reply.get("cases"):
        return "validate-only or refused probe did not report a no-run outcome"
    if arguments.get("agent_mode"):
        return guidance_error(reply, VALIDATE_PROBE if malformed else RUN_PROBE, arguments)
    if "agent_mode" in reply:
        return "omitted agent_mode unexpectedly added validation guidance"
    return None


def admission_error(reply: dict, run_id: str, *, agent_mode: bool) -> str | None:
    validation = reply.get("validation")
    if (reply.get("status") != "RUNNING" or reply.get("final") is not False
            or not isinstance(validation, dict) or smoke.validation_error(validation, None)):
        return "durable start did not return active admission with valid setup"
    if agent_mode:
        return guidance_error(reply, EVIDENCE_BUNDLE, {"run_id": run_id, "agent_mode": True, "event_limit": 20})
    if "agent_mode" in reply:
        return "omitted agent_mode unexpectedly added agent guidance"
    return None


def lifecycle_events(packet: dict, run_id: str, after: int, *, event_limit: int = 20) -> list[dict]:
    smoke.require(packet.get("run_id") == run_id, "evidence returned another run or refused it")
    cursor = packet.get("event_cursor")
    events = packet.get("events")
    if not isinstance(cursor, dict) or not isinstance(events, list):
        raise ValueError("evidence omitted its bounded lifecycle window")
    smoke.require(len(events) <= event_limit and type(cursor.get("limit")) is int and cursor["limit"] == event_limit
                  and type(cursor.get("after_cursor")) is int and cursor["after_cursor"] == after
                  and type(cursor.get("next_cursor")) is int and cursor["next_cursor"] == after + len(events)
                  and type(cursor.get("oldest_cursor")) is int and cursor["oldest_cursor"] == 1
                  and type(cursor.get("dropped_count")) is int and cursor["dropped_count"] == 0
                  and cursor.get("stale_cursor") is False, "evidence omitted its bounded lifecycle window")
    for position, event in enumerate(events, after + 1):
        smoke.require(isinstance(event, dict) and event.get("run_id") == run_id
                      and type(event.get("cursor")) is int and event["cursor"] == position,
                      "evidence substituted or skipped lifecycle events")
    return events


_EMPTY_APP_DIAGNOSTICS_CURSOR = {"app_diagnostics": {"after_index": 0, "entry_count": 0}}


def bundle_followup(packet: dict, run_id: str, *, expected_action_count: int = 1) -> dict:
    """Follow bounded evidence for the issued plan and its expected action count."""
    events = lifecycle_events(packet, run_id, 0)
    final = packet.get("final")
    result = packet.get("result")
    smoke.require(type(final) is bool and bool(events) and events[0].get("kind") == "started"
                  and events[0].get("status") == "RUNNING"
                  and packet.get("status") == packet.get("lifecycle_status") == ("PASS" if final else "RUNNING"),
                  "evidence did not describe the admitted lifecycle")
    if final:
        smoke.require(isinstance(result, dict) and result.get("status") == "PASS"
                      and type(result.get("action_count")) is int and result["action_count"] == expected_action_count
                      and "cases" not in result and result.get("cleanup", {}).get("status") == "PASS",
                      f"evidence did not report {expected_action_count} expected actions in a bounded result")
    else:
        smoke.require("result" in packet and result is None, "active evidence fabricated a terminal result")
    smoke.require("cursor" not in packet and "source_deltas" not in packet,
                  "bundle injected a delta cursor or source payload")
    window = packet["event_cursor"]
    continuation = {"run_id": run_id, "after_cursor": events[-1]["cursor"], "next_cursor": events[-1]["cursor"],
                    "oldest_cursor": window.get("oldest_cursor"), "dropped_count": 0, "stale_cursor": False}
    if "sources" in window:
        sources = window["sources"]
        smoke.require(not final
                      and json.dumps(sources, sort_keys=True) == json.dumps(_EMPTY_APP_DIAGNOSTICS_CURSOR, sort_keys=True),
                      "bundle returned an unsupported app-diagnostics source cursor")
        continuation["sources"] = sources
    verify_delta_guidance(packet, continuation)
    return packet["agent_mode"]["next_request"]


def verify_delta_guidance(packet: dict, continuation: dict) -> None:
    error = guidance_error(packet, EVENT_DELTA, {"cursor": continuation, "agent_mode": True, "event_limit": 20})
    if error:
        raise ValueError(error)
    guide = packet["agent_mode"]
    smoke.require(guide["next_request"].keys() == {"tool", "arguments"}
                  and json.dumps(guide.get("cursor"), sort_keys=True) == json.dumps(continuation, sort_keys=True),
                  "evidence guidance did not advertise the same bounded cursor")


def verify_evidence_delta(packet: dict, bundle: dict, run_id: str) -> None:
    events = lifecycle_events(packet, run_id, bundle["event_cursor"]["next_cursor"])
    smoke.require(packet.get("status") == "PASS" and packet.get("final") is True,
                  "advertised delta refused or did not observe the settled run")
    combined = bundle["events"] + events
    completed = [event for event in combined if event.get("kind") == "completed"]
    smoke.require(len(completed) == 1 and completed[0] == combined[-1] and completed[0].get("status") == "PASS"
                  and bundle["final"] is (not events),
                  "bundle and delta did not observe exactly one successful lifecycle completion")
    window = packet["event_cursor"]
    last = combined[-1]["cursor"]
    continuation = {"run_id": run_id, "after_cursor": last, "next_cursor": last,
                    "oldest_cursor": window.get("oldest_cursor"), "dropped_count": 0, "stale_cursor": False}
    smoke.require("sources" not in window, "terminal delta injected a source into its lifecycle window")
    sources = bundle["event_cursor"].get("sources")
    if sources is None:
        smoke.require("source_deltas" not in packet, "terminal delta returned an unrequested source")
    else:
        empty_delta = {"app_diagnostics": {"entries": [], "available": 0, "limit": 20,
                                          "limited": False, "stale_cursor": False, "dropped_count": 0}}
        smoke.require(json.dumps(packet.get("source_deltas"), sort_keys=True) == json.dumps(empty_delta, sort_keys=True),
                      "terminal delta did not retain the frozen guard's empty app-diagnostics buffer")
        continuation["sources"] = sources
    smoke.require(json.dumps(packet.get("cursor"), sort_keys=True) == json.dumps(continuation, sort_keys=True),
                  "terminal delta did not retain its compact continuation")
    verify_delta_guidance(packet, continuation)


def terminal_probe(result: dict, run_id: str, case_id: str, transition_id: str, phase: str, *,
                   wait_ms: int | None = None, elapsed_ns: int | None = None) -> dict:
    smoke.require(result.get("run_id") == run_id and result.get("status") == "PASS"
                  and result.get("final") is True and type(result.get("action_count")) is int
                  and result["action_count"] == 1, "the admitted run did not finish one action successfully")
    (case,) = result["cases"]
    (transition,) = case["transitions"]
    probes = transition["probes"]
    (action,) = transition["actions"]
    smoke.require(action.get("status") == "PASS" and case["actions"] == [action],
                  "the result did not retain the only completed action")
    if wait_ms is None:
        smoke.require(action.get("route") == "noop", "the generated no-op did not complete")
    else:
        normalized, duration = action.get("idle_ms"), action.get("duration_ms")
        floor = wait_ms - WAIT_CLOCK_TOLERANCE_MS
        smoke.require(action.get("route") == "wait"
                      and type(normalized) is int and normalized == wait_ms
                      and type(duration) is int and duration >= floor and type(elapsed_ns) is int
                      and elapsed_ns >= (duration - WAIT_CLOCK_TOLERANCE_MS) * NS_PER_MS
                      and elapsed_ns >= floor * NS_PER_MS,
                      "the result did not prove the awaited wait action")
    (probe,) = probes[phase]
    smoke.require(case["id"] == case_id and case["status"] == "PASS"
                  and transition["id"] == transition_id and transition["status"] == "PASS"
                  and probes["after" if phase == "before" else "before"] == [],
                  "terminal case, transition or phase differed from the request")
    return probe


def verify_file_effect(result: dict, run_id: str, original: Path, archived: Path, value: str,
                       probe_name: str, phase: str, *, case_id: str, transition_id: str,
                       wait_ms: int | None = None, elapsed_ns: int | None = None) -> None:
    observed = terminal_probe(result, run_id, case_id, transition_id, phase,
                              wait_ms=wait_ms, elapsed_ns=elapsed_ns)
    actual = archived.read_bytes()
    smoke.require(original.read_bytes() == actual and json.loads(actual) == {"run_id": value},
                  "the original marker changed or was replaced in the archived witness")
    smoke.require(result["cleanup"]["status"] == "PASS" and observed["status"] == "PASS"
                  and observed["kind"] == "file.json" and observed["name"] == probe_name
                  and observed["jsonpath"] == smoke.EXPRESSION
                  and smoke.same_path(observed["resolved_path"], original)
                  and type(observed["value"]) is str and observed["value"] == value,
                  "the durable probe did not observe the independently archived original file")


async def collect_result(wire: ProfileWire, label: str, run_id: str, errors: list,
                         *, admission: dict | None = None) -> dict:
    bundle = followup = None
    if admission is not None:
        request = admission["agent_mode"]["next_request"]
        bundle = await wire.payload(f"{label}-evidence", request["tool"], **request["arguments"])
        try:
            followup = bundle_followup(bundle, run_id)
        except (ValueError, TypeError, AttributeError) as exc:
            errors.append(f"{label}: {exc}")
    waited = await wire.payload(f"{label}-wait", WAIT, run_id=run_id, timeout_ms=8000)
    if waited.get("run_id") != run_id or waited.get("final") is not True:
        errors.append(f"{label}: wait did not settle the original run")
    if bundle is not None and followup is not None:
        delta = await wire.payload(f"{label}-delta", followup["tool"], **followup["arguments"])
        try:
            verify_evidence_delta(delta, bundle, run_id)
        except (ValueError, TypeError, AttributeError) as exc:
            errors.append(f"{label}: {exc}")
    return await wire.payload(f"{label}-result", smoke.RESULT, run_id=run_id)


def stage_marker(marker: Path, evidence: Path) -> tuple[Path, str]:
    value = uuid4().hex
    with marker.open("x", encoding="utf-8") as stream:
        json.dump({"run_id": value}, stream)
    archived = evidence / marker.name
    shutil.copyfile(marker, archived)
    return archived, value


def wrapper_plan(project, label: str, *, wait_ms: int | None = None) -> tuple[dict, Path]:
    filename = f"wrapper-plan-{label.removeprefix('plan-').removeprefix('run-')}-marker.json"
    path = project / filename
    action = {"kind": "ui.noop"} if wait_ms is None else {"kind": "wait", "idle_ms": wait_ms}
    plan = {"schema": SCHEMA, "name": "wrapper-direct-plan", "budgets": BUDGETS,
            "cases": [{"id": "observe-file", "transitions": [{"id": "observe", "action": action,
                "settle": {"idle_ms": 0}, "probes": [{"kind": "file.json", "name": "plan-file",
                    "path": str(path), "jsonpath": smoke.EXPRESSION, "phase": "after"}]}]}]}
    return plan, path


def marker_absent_at(path: Path) -> int:
    smoke.require(not os.path.lexists(path), f"marker already exists: {path.name}")
    return time.monotonic_ns()


def publish_marker(path: Path, evidence: Path, publications: dict, label: str) -> tuple[Path, str]:
    before = marker_absent_at(path)
    archived, value = stage_marker(path, evidence)
    publications[label] = [before, time.monotonic_ns()]
    return archived, value


async def exercise_data_profiles(peer: smoke.Peer, owned: smoke.Owned, project: Path,
                                 evidence: Path, record: dict) -> None:
    evidence.mkdir(exist_ok=True)
    record.update(calls={}, markers={}, checkpoints={}, runIds={}, errors=[], differences=[])
    darwin = timings = None
    if sys.platform == "darwin":
        timings = {}
        darwin = record["darwinFileWitness"] = {
            "timings": timings, "absences": {}, "publications": {},
        }
    wire = ProfileWire(peer, record["calls"], timings=timings)
    errors = record["errors"]

    async def checkpoint(label: str) -> None:
        state = (await wire.tool(label, smoke.STATE)).get("state")
        state = state.get("event") if isinstance(state, dict) else state
        processes = owned.observe()
        record["checkpoints"][label] = {"state": state, "processes": processes}
        if state != "idle" or not any(row["role"] == "server" for row in processes) or any(
            row["role"] in ("debugger", "debuggee") for row in processes
        ):
            errors.append(f"{label}: data-only journey did not leave the peer idle without an adapter or target")

    await checkpoint("data-before")
    marker = project / "wrapper-probe-marker.json"
    malformed_marker = project / "wrapper-malformed-budget-marker.json"
    probe = {"kind": "file.json", "name": "wrapper-probe-file", "path": str(marker), "jsonpath": smoke.EXPRESSION}
    arguments = {"probe": probe, "name": "wrapper-generated-plan", "phase": "before",
                 "budgets": BUDGETS, "agent_mode": True}
    invalid = {**arguments, "probe": {**probe, "path": str(malformed_marker)},
               "budgets": {**BUDGETS, "max_actions": "not-an-integer"}}
    from . import native_smoke_state_matrix as state

    default_marker = project / "wrapper-default-marker.json"
    defaults = {"probe": {**probe, "path": str(default_marker)}}
    paths = {"valid": marker, "invalid": malformed_marker, "default": default_marker}
    validations = (
        ("probe-validate", VALIDATE_PROBE, arguments, "valid", False),
        ("default-validate", VALIDATE_PROBE, defaults, "default", False),
        ("malformed-validate", VALIDATE_PROBE, invalid, "invalid", True),
        ("malformed-run", RUN_PROBE, invalid, "invalid", True),
    )

    async def validate(label, tool, supplied, malformed) -> None:
        envelope = await wire.tool(label, tool, **supplied)
        reply = application_data(envelope)
        error = (validation_error(reply, supplied, malformed=malformed)
                 or admission_hints_error(envelope, running=False))
        if error:
            errors.append(f"{label}: {error}")
        unexpected_id = smoke.run_id_of(reply)
        if unexpected_id:
            record["runIds"][label] = unexpected_id
            await collect_result(wire, label, unexpected_id, errors)

    if darwin is not None:
        for label, tool, supplied, key, malformed in validations:
            path = paths[key]
            before = marker_absent_at(path)
            await validate(label, tool, supplied, malformed)
            darwin["absences"][label] = [before, marker_absent_at(path)]
            record["markers"][label] = {"path": str(path)}
        originals = {}
    else:
        originals = {name: stage_marker(path, evidence) for name, path in paths.items()}
        observations = record["validationFileObservations"] = {}
        with state.watch_relative_payloads(paths, observations) as poll:
            async def monitor() -> None:
                while True:
                    poll()
                    await asyncio.sleep(0.02)

            watcher = asyncio.create_task(monitor())
            try:
                for label, tool, supplied, key, malformed in validations:
                    await validate(label, tool, supplied, malformed)
                    archived, value = originals[key]
                    record["markers"][label] = {"path": str(paths[key]), "artifact": archived.name,
                                                "value": value, "opened": poll()}
                if poll():
                    errors.append("validation or refusal opened a seeded probe payload")
            finally:
                watcher.cancel()
                (outcome,) = await asyncio.gather(watcher, return_exceptions=True)
                if isinstance(outcome, Exception):
                    raise outcome
    if any(paths[key].read_bytes() != archived.read_bytes() for key, (archived, _) in originals.items()):
        errors.append("validation or refusal changed an independently seeded probe payload")
    await checkpoint("data-after-validation")

    for label, path, agent_mode in (
        ("probe-run", marker, True),
        ("default-run", default_marker, False),
        ("plan-run-agent", project / "wrapper-plan-agent-marker.json", True),
        ("plan-run-omitted", project / "wrapper-plan-omitted-marker.json", False),
    ):
        wait_ms = None
        if label in ("probe-run", "default-run"):
            explicit = label == "probe-run"
            supplied = arguments if explicit else defaults
            if darwin is None:
                archived, value = originals["valid" if explicit else "default"]
            else:
                archived, value = publish_marker(path, evidence, darwin["publications"], label)
                marker_label = "probe-validate" if explicit else "default-validate"
                record["markers"][marker_label].update(artifact=archived.name, value=value)
            case_id, transition_id = "run_probe", "probe"
            phase, name = supplied.get("phase", "after"), supplied["probe"]["name"]
            envelope = await wire.tool(label, RUN_PROBE, **supplied)
            started = application_data(envelope)
            error = wrapper_error(started, supplied)
            if error or started.get("run_created") is not True:
                errors.append(f"{label}: {error or 'probe did not report run creation'}")
        else:
            wait_ms = DARWIN_WAIT_MS if darwin is not None else None
            plan, path = wrapper_plan(project, label, wait_ms=wait_ms)
            if darwin is None:
                archived, value = stage_marker(path, evidence)
            else:
                absent_before = marker_absent_at(path)
            case_id, transition_id, phase, name = "observe-file", "observe", "after", "plan-file"
            args = {"plan": plan, "agent_mode": True} if agent_mode else {"plan": plan}
            envelope = await wire.tool(label, smoke.RUN, **args)
            started = application_data(envelope)
        run_id = smoke.run_id_of(started)
        if not run_id:
            errors.append(f"{label}: no durable run identity")
            continue
        if run_id in record["runIds"].values():
            errors.append(f"{label}: durable run identity was reused")
        record["runIds"][label] = run_id
        error = admission_error(started, run_id, agent_mode=agent_mode) or admission_hints_error(envelope, running=True)
        if error:
            errors.append(f"{label}: {error}")
        if wait_ms is not None:
            active = await wire.payload(f"{label}-active", smoke.RESULT, run_id=run_id)
            smoke.require(state.active_result(active, run_id), "direct marker plan was not active")
            darwin["absences"][label] = [absent_before, marker_absent_at(path)]
            archived, value = publish_marker(path, evidence, darwin["publications"], label)
        result = await collect_result(wire, label, run_id, errors, admission=started if agent_mode and not error else None)
        try:
            elapsed = (darwin["timings"][f"{label}-result"][1] - darwin["timings"][label][0]
                       if wait_ms is not None else None)
            verify_file_effect(result, run_id, path, archived, value, name, phase,
                               case_id=case_id, transition_id=transition_id,
                               wait_ms=wait_ms, elapsed_ns=elapsed)
            if label == "default-run":
                smoke.require(not result.get("baseline") and not result["cleanup"].get("attempted"),
                              "omitted preflight or guard performed work")
        except (ValueError, KeyError, TypeError) as exc:
            errors.append(f"{label}: {exc}")
    if darwin is not None:
        label = "plan-stop"
        plan, path = wrapper_plan(project, label, wait_ms=DARWIN_STOP_WAIT_MS)
        absent_before = marker_absent_at(path)
        started = await wire.payload(label, smoke.RUN, plan=plan)
        run_id = smoke.run_id_of(started)
        smoke.require(run_id and run_id not in record["runIds"].values()
                      and not admission_error(started, run_id, agent_mode=False),
                      "invalid stopped control admission")
        record["runIds"][label] = run_id
        active = await wire.payload(f"{label}-active", smoke.RESULT, run_id=run_id)
        smoke.require(state.active_result(active, run_id), "stopped control did not stay active")
        stopped = await wire.payload(f"{label}-stop", STOP, run_id=run_id)
        smoke.require(state.stopped_result(stopped, run_id), "stop lost the original run")
        darwin["absences"][label] = [absent_before, marker_absent_at(path)]
        archived, _ = publish_marker(path, evidence, darwin["publications"], label)
        retained = await wire.payload(f"{label}-result", smoke.RESULT, run_id=run_id)
        smoke.require(state.stopped_result(retained, run_id)
                      and stopped["cleanup"] == retained["cleanup"],
                      "publication after stop changed the stopped result or cleanup")
        smoke.require(path.read_bytes() == archived.read_bytes(), "stopped marker contents changed")
    await checkpoint("data-after-runs")


def verify_guard_result(result: dict, run_id: str, case_line: int, source: Path, caller_id: str) -> str:
    probe = terminal_probe(result, run_id, "run_probe", "probe", "before")
    cleanup = result["cleanup"]
    count = cleanup.get("tracepoints_removed")
    smoke.require(cleanup.get("status") == "PASS" and type(count) is int and count == 1
                  and cleanup.get("attempted") == [f"case:run_probe:{REMOVE}:{source.name}:{case_line}"]
                  and cleanup.get("failures") == [], "wrapper did not confirm exactly one case-owned removal")
    reference = probe.get("evidence_ref", "")
    prefix = "tracepoint:"
    ident = reference[len(prefix):] if isinstance(reference, str) and reference.startswith(prefix) else ""
    value = probe.get("value")
    smoke.require(probe.get("name") == "wrapper-guarded-sum" and probe.get("kind") == "debug.tracepoint"
                  and probe.get("status") == "PASS" and bool(ident) and ident != caller_id
                  and isinstance(value, dict) and type(value.get("hit_count")) is int
                  and value["hit_count"] == 0 and value.get("logs") == [],
                  "guard did not arm its own zero-hit case tracepoint inside the noop")
    return ident


def verify_guard_history(prior: list[dict], retained: list[dict], later: list[dict], first: list[dict],
                         second: list[dict], source: Path, caller_line: int, caller_id: str) -> None:
    smoke.require(retained == prior and later[:len(prior)] == prior,
                  "guard altered or cleared the caller's prior trace history")
    new_hits = later[len(prior):]
    for phase, rows, hits in (("first", first, prior), ("second", second, new_hits)):
        instrumentation.check_entries(hits, caller_id, source, caller_line, "counter",
                                      instrumentation.trace_values(rows, phase, group_trace=False))
    smoke.require(new_hits[0]["timestamp"] > prior[-1]["timestamp"],
                  "second-pass trace entries did not follow the original retained history")
    smoke.require(any((entry["phase"], entry["site"]) == ("second", "before-group-point") for entry in second)
                  and (second[-1]["phase"], second[-1]["site"]) == ("second", "before-checkpoint"),
                  "second pass did not traverse the case site and stop at the original checkpoint")


class WindowsGuardLifetime:
    def __init__(self, pid: int, birth_unix_ticks: int):
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)

        def bind(name, result, *arguments):
            method = getattr(kernel, name)
            method.argtypes, method.restype = arguments, result
            return method

        open_process = bind("OpenProcess", wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        times = bind("GetProcessTimes", wintypes.BOOL, wintypes.HANDLE, *([ctypes.POINTER(wintypes.FILETIME)] * 4))
        self._wait = bind("WaitForSingleObject", wintypes.DWORD, wintypes.HANDLE, wintypes.DWORD)
        self._close = bind("CloseHandle", wintypes.BOOL, wintypes.HANDLE)
        self._handle = open_process(0x00100000 | 0x1000, False, pid)
        if not self._handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            created, *remaining = [wintypes.FILETIME() for _ in range(4)]
            if not times(self._handle, ctypes.byref(created), *(ctypes.byref(t) for t in remaining)):
                raise ctypes.WinError(ctypes.get_last_error())
            native_birth = (created.dwHighDateTime << 32) + created.dwLowDateTime - 116444736000000000
            smoke.require(native_birth == birth_unix_ticks, "The exact guard fixture birth did not match Windows")
            smoke.require(self.live(), "The exact guard fixture exited before the initial release")
        except BaseException:
            self.close()
            raise

    def live(self) -> bool:
        result = self._wait(self._handle, 0)
        if result == 258:
            return True
        if result == 0:
            return False
        raise ctypes.WinError(ctypes.get_last_error())

    def close(self) -> None:
        if not self._close(self._handle):
            raise ctypes.WinError(ctypes.get_last_error())


class GuardJourney(instrumentation.Journey):
    lifetime = None

    async def generation(self):
        await super().generation()
        if os.name == "nt":
            identity, journal = self.generations[-1]
            rows = instrumentation.witness(journal.read_bytes(), self.nonce, identity)
            self.lifetime = WindowsGuardLifetime(identity[0], rows[0]["birthUnixTicks"])

    def live(self, identity) -> bool:
        if self.lifetime is None:
            return super().live(identity)
        return identity == self.generations[-1][0] and self.lifetime.live()


async def exercise_tracepoint_guard(peer: smoke.Peer, family: Family, directory: Path, evidence: Path,
                                    program: Path, source: Path, side: str, record: dict, *, stock=None) -> None:
    evidence.mkdir(exist_ok=True)
    record.update(calls={}, checkpoints={}, errors=[], differences=[], runIds={})
    wire = ProfileWire(peer, record["calls"])
    fixture = GuardJourney(wire, directory, program, source, family, side)
    checkpoint, case_line, caller_line = (instrumentation.marker(source, label)
                                          for label in ("CHECKPOINT", "GROUP_POINT", "TRACE"))
    record.update(source=str(source), nonce=fixture.nonce, stops=fixture.stops,
                  lines={"checkpoint": checkpoint, "case": case_line, "caller": caller_line})
    at_checkpoint = ("before-checkpoint", source, checkpoint, "RunPass")
    args = {"probe": {"kind": "debug.tracepoint", "name": "wrapper-guarded-sum", "file": str(source),
                      "line": case_line, "expression": "sum", "expected_hit_count": 0},
            "name": "wrapper-exact-removal", "phase": "before", "budgets": BUDGETS,
            "tracepoint_guard": {"cleanup": {"operations": [REMOVE]}}, "agent_mode": True}
    errors = record["errors"]

    async def trace_log(label: str) -> list[dict]:
        result = await fixture.call("get_trace_log", label)
        smoke.require(result.get("truncated") is not True, f"{label}: truncated trace history")
        return result["entries"]

    try:
        point = await fixture.call("add_breakpoint", "caller-checkpoint", file=str(source), line=checkpoint)
        smoke.require(point.get("line") == checkpoint and smoke.same_path(point["file"], source),
                      "caller checkpoint was not accepted at the original source")
        await fixture.start()
        record["target"], _ = fixture.generations[-1]
        caller = await fixture.call("add_tracepoint", "caller-tracepoint", file=str(source),
                                    line=caller_line, expression="counter")
        caller_id = record["callerId"] = caller["id"]
        smoke.require(isinstance(caller_id, str) and bool(caller_id) and caller.get("breakpoint_verified") is True
                      and caller.get("line") == caller_line and smoke.same_path(caller["file"], source),
                      "caller tracepoint was not verified on the original source")
        fixture.release("first")
        first = await fixture.stop_at("first", *at_checkpoint)
        prior = await trace_log("history-before-validation")
        instrumentation.check_entries(prior, caller_id, source, caller_line, "counter",
                                      instrumentation.trace_values(first, "first", group_trace=False))
        if stock is not None:
            await stock.mark("before-validation", peer.frames, record["target"])
        validation = await fixture.call(VALIDATE_PROBE, "guard-validate", **args)
        error = validation_error(validation, args)
        if error:
            errors.append(f"guard-validate: {error}")
        if await trace_log("history-after-validation") != prior or fixture.rows() != first:
            errors.append("guard validation changed the stopped fixture or caller history")
        record["checkpoints"]["afterValidation"] = fixture.rows()[-1]["ordinal"]
        if stock is not None:
            await stock.mark("before-run", peer.frames, record["target"])
        started = await fixture.call(RUN_PROBE, "guard-run", **args)
        run_id = smoke.run_id_of(started)
        if not run_id:
            errors.append("guard-run: no durable run identity")
            return
        record["runIds"]["guard-run"] = run_id
        error = wrapper_error(started, args) or admission_error(started, run_id, agent_mode=True)
        if error or started.get("run_created") is not True:
            errors.append(f"guard-run: {error or 'probe did not report run creation'}")
        result = await collect_result(wire, "guard-run", run_id, errors, admission=started if not error else None)
        try:
            record["caseTracepointId"] = verify_guard_result(result, run_id, case_line, source, caller_id)
        except (ValueError, KeyError, TypeError) as exc:
            difference = {"kind": "guard-result-differs", "detail": str(exc), "request": "guard-run-result"}
            record["differences"].append(difference)
            errors.append(f"guard-run: {exc}")
        retained = await trace_log("history-after-guard")
        after_guard = await fixture.stop_at("first", *at_checkpoint)
        record["checkpoints"]["afterGuard"] = after_guard[-1]["ordinal"]
        if after_guard != first:
            errors.append("guard run advanced the original fixture while it should have remained stopped")
        await asyncio.sleep(0.11)
        if stock is not None:
            await stock.mark("before-second-release", peer.frames, record["target"], updates=2)
        fixture.release("second")
        second = await fixture.continue_to("second", *at_checkpoint, known_wheel_stop=(
            ("second", "before-group-point", source, case_line, "RunPass") if side == "reference" else None
        ))
        if second is None:
            record["differences"].append({"kind": "wheel-stopped-at-guarded-case-site", "stop": fixture.stops[-1]})
            errors.append("wheel stopped at the guarded case source after cleanup")
            second = await fixture.continue_to("second", *at_checkpoint)
        assert second is not None
        if stock is not None:
            await stock.mark("second-checkpoint", peer.frames, record["target"])
        later = await trace_log("history-after-second-pass")
        try:
            verify_guard_history(prior, retained, later, first, second, source, caller_line, caller_id)
        except (ValueError, KeyError, TypeError) as exc:
            record["differences"].append({"kind": "caller-history-differs", "detail": str(exc),
                                          "request": "history-after-second-pass"})
            errors.append(str(exc))
        await fixture.finish()
        record["naturalExitObservedNs"] = time.monotonic_ns()
        state = (await wire.tool("guard-after-natural-exit", smoke.STATE)).get("state")
        if isinstance(state, dict):
            state = state.get("event")
        if state != "idle":
            await fixture.call("stop_debug", "guard-retire-completed-session")
    finally:
        if fixture.lifetime is not None:
            fixture.lifetime.close()
        if fixture.generations:
            _, journal = fixture.generations[-1]
            record["journal"] = journal.name
            shutil.copyfile(journal, evidence / journal.name)
            record["releaseFiles"] = []
            for release in sorted(journal.parent.glob(f"{journal.stem}.*.release")):
                shutil.copyfile(release, evidence / release.name)
                record["releaseFiles"].append(release.name)
