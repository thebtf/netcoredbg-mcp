"""Observe selected runtime smoke journeys on the installed MCP peers."""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import json
import math
import os
import shutil
import struct
import subprocess
import time
import uuid
from contextlib import AsyncExitStack, ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePath

import psutil

from . import native_file_open_clock as open_clock
from . import native_installed_pair as pair
from . import native_instrumentation_runner as instrumentation
from . import native_smoke_named_input_monitor as named_monitor
from . import native_smoke_plan_files as smoke
from .native_install_journey import Family, platform_lineage

LABEL = "044-smoke-state-matrix"
DIRECT = "run_runtime_smoke"
IDS = ("declared", "enter_commit.enter", "enter_commit.arrow_down")
WAIT_MS = 1200
HELD_MS = 8000
ELAPSED_LIMIT = 4


@dataclass(frozen=True)
class Scenario:
    name: str
    completed: int
    reason: str | None = None
    held: bool = False


SCENARIOS = (
    Scenario("inline", 3),
    Scenario("file", 3),
    Scenario("action-budget", 1, "action budget exhausted"),
    Scenario("elapsed-budget", 1, "elapsed time budget exhausted", held=True),
)


@dataclass(frozen=True)
class Case:
    id: str
    marker: Path
    count: int
    wait_ms: int
    witness: str


def make_cases(root: Path, scenario: Scenario) -> tuple[Case, ...]:
    return tuple(
        Case(case_id, root / f"{case_id}.json", 1000 + index * 11,
             HELD_MS if scenario.held and index == 1 else WAIT_MS, uuid.uuid4().hex)
        for index, case_id in enumerate(IDS)
    )


def make_plan(scenario: Scenario, cases: tuple[Case, ...]) -> dict:
    declared, *generated = cases
    oracles = [
        {"name": "row_count", "jsonpath": "$.row_count", "expected": "{row_count}"},
        {"name": "witness", "jsonpath": "$.witness"},
    ]
    plan = {
        "schema": "netcoredbg.runtime_smoke.v2",
        "name": f"Headless smoke matrix / {scenario.name}",
        "cases": [{"id": declared.id, "transitions": [{
            "action": {"kind": "wait", "idle_ms": declared.wait_ms},
            "settle": {"idle_ms": 0},
            "probes": [
                {**oracles[0], "expected": declared.count, "kind": "file.json", "phase": "after",
                 "path": str(declared.marker)},
                {**oracles[1], "kind": "file.json", "phase": "after", "path": str(declared.marker)},
            ],
        }]}],
        "generate": {
            "template": "state-only-file-json",
            "id_pattern": "{group}.{route}",
            "matrix": [
                {"group": "enter_commit", "route": case.id.split(".", 1)[1], "row_count": case.count,
                 "path": str(case.marker.with_name("{group}.{route}.json")),
                 "wait_ms": case.wait_ms, "settle": {"idle_ms": 0}, "oracles": oracles}
                for case in generated
            ],
        },
    }
    if scenario.held:
        plan["budgets"] = {"max_elapsed_seconds": ELAPSED_LIMIT}
    elif scenario.reason:
        plan["budgets"] = {"max_actions": scenario.completed}
    return plan


def payload(case: Case) -> dict:
    return {"row_count": case.count, "witness": case.witness}


async def publish(cases: tuple[Case, ...], started: float, publications: list[dict]) -> None:
    due = started + 0.45
    for case in cases:
        await asyncio.sleep(max(0, due - time.monotonic()))
        staged = case.marker.with_suffix(".staged")
        pair.save(staged, payload(case))
        staged.replace(case.marker)
        publications.append({"id": case.id, "at": time.monotonic(), "path": str(case.marker)})
        due += case.wait_ms / 1000


def readiness(data: dict, source: dict | None) -> bool:
    return (
        data.get("status") == "PASS" and data.get("can_run") is True
        and data.get("validation_errors") == [] and data.get("case_count") == 3
        and data.get("generated_case_count") == 2
        and data.get("plan_source") == source and no_run(data)
    )


def no_run(data: dict) -> bool:
    return (not any(data.get(key) is not None for key in ("run_id", "active_run_id"))
            and data.get("run_created") is not True)


def result_errors(data: dict, scenario: Scenario, cases: tuple[Case, ...], plan: dict,
                  run_id: str | None) -> list[str]:
    errors = []
    if run_id is not None and (data.get("run_id") != run_id or data.get("final") is not True):
        errors.append("durable result is not final for the admitted run ID")
    if data.get("status") != ("IMPASSE" if scenario.reason else "PASS"):
        errors.append("wrong terminal status")
    if scenario.reason and data.get("reason") != scenario.reason:
        errors.append("wrong budget outcome")
    if type(data.get("action_count")) is not int or data["action_count"] != scenario.completed:
        errors.append("wrong completed action count")
    if data.get("generated_case_count") != 2:
        errors.append("wrong generated case count")
    try:
        if data["cleanup"]["status"] != "PASS":
            errors.append("cleanup did not pass")
        rows = data["cases"]
        expected_ids = [case.id for case in cases[:scenario.completed + int(scenario.held)]]
        if [row["id"] for row in rows] != expected_ids:
            return errors + ["wrong case order or unexpected case after cutoff"]
        for index, (row, case) in enumerate(zip(rows, cases)):
            (transition,) = row["transitions"]
            if index:
                rendered = row["rendered_from"]
                if (rendered != plan["generate"]["matrix"][index - 1]
                        or type(rendered["row_count"]) is not int or type(rendered["wait_ms"]) is not int):
                    errors.append(f"{case.id}: generated variables or their types changed")
            elif "rendered_from" in row:
                errors.append(f"{case.id}: declared case was reported as generated")
            if index == scenario.completed:
                if (row["status"] != "IMPASSE" or transition["status"] != "IMPASSE"
                        or transition.get("reason") != scenario.reason or row["actions"]
                        or transition["actions"] or transition["probes"] != {"before": [], "after": []}):
                    errors.append(f"{case.id}: held wait did not end without a completed action or probe")
                continue
            (action,) = transition["actions"]
            if (row["status"] != "PASS" or transition["status"] != "PASS" or row["actions"] != [action]
                    or action["route"] != "wait" or action["status"] != "PASS"
                    or type(action["idle_ms"]) is not int or action["idle_ms"] != case.wait_ms
                    or action["duration_ms"] < case.wait_ms * 0.9):
                errors.append(f"{case.id}: wait was not reported as a completed action of the requested duration")
            probes = transition["probes"]
            if probes["before"] or [p["name"] for p in probes["after"]] != list(payload(case)):
                errors.append(f"{case.id}: wrong probe chronology or order")
            for probe, (key, expected) in zip(probes["after"], payload(case).items()):
                value = probe["value"]
                if (probe["kind"] != "file.json" or probe["status"] != "PASS"
                        or not smoke.same_path(probe["resolved_path"], case.marker)
                        or probe["jsonpath"] != f"$.{key}" or type(value) is not type(expected)
                        or value != expected or (key == "row_count" and
                            (type(probe.get("expected")) is not int or probe["expected"] != expected))):
                    errors.append(f"{case.id}: {key} did not match the typed value on disk")
    except (KeyError, TypeError, ValueError, AttributeError):
        errors.append("missing or malformed public case, action or probe evidence")
    return errors


def artifact_errors(row: dict, cases: tuple[Case, ...], count: int, *, held: bool = False) -> list[str]:
    publications = row["publications"]
    ids = [case.id for case in cases[:count]]
    if (row["presentBeforeValidation"] or row["presentAfterValidation"] or row["presentBeforeRun"]
            or [item["id"] for item in publications] != ids
            or set(row["terminalFiles"]) != set(ids)):
        return ["unexpected file presence or publication order"]
    last = row["dispatchAt"]
    for item, case in zip(publications, cases):
        observed = row["terminalFiles"][case.id]
        if (not last < item["at"] < row["terminalAt"] or item["path"] != str(case.marker)
                or observed != payload(case) or type(observed.get("row_count")) is not int):
            return [f"{case.id}: publication chronology or archived file content did not match"]
        last = item["at"]
    if held and not ELAPSED_LIMIT * 0.9 <= row["terminalAt"] - row["dispatchAt"] < cases[1].wait_ms / 1000:
        return ["consumer clock did not put termination between the budget and the held wait"]
    return []


def grade(candidate: dict, reference: dict) -> str:
    if reference.get("errors") != []:
        return "REFERENCE_UNPROVEN"
    if candidate.get("errors") == []:
        return "MATCH"
    if candidate.get("observedRefusal") is True:
        return "NATIVE_BLOCKED"
    return "NATIVE_UNPROVEN"


def blocked(data: dict, *, admission: bool) -> bool:
    if not (data.get("status") == "BLOCKED" and no_run(data) and not data.get("cases")
            and data.get("reason") == "unsupported plan field"):
        return False
    return not admission or data.get("can_run") is False


async def exercise(peer: smoke.Peer, project: Path, evidence: Path, row: dict,
                   scenario: Scenario, seen_run_ids: set[str]) -> None:
    evidence.mkdir()
    plan_dir = project / scenario.name
    plan_dir.mkdir()
    cases = make_cases(plan_dir, scenario)
    plan = make_plan(scenario, cases)
    plan_path = plan_dir / "plan.json"
    pair.save(plan_path, plan)
    shutil.copyfile(plan_path, evidence / "plan.json")
    source = None if scenario.name == "inline" else smoke.plan_source(plan_path, "json")
    args = {"plan": plan} if source is None else {"plan_path": str(plan_path)}
    row["presentBeforeValidation"] = [case.id for case in cases if case.marker.exists()]
    request, validation, _ = await smoke.call(peer, smoke.VALIDATE, args)
    row["validateRequestId"] = request
    row["validation"] = validation
    row["presentAfterValidation"] = [case.id for case in cases if case.marker.exists()]
    row["presentBeforeRun"] = [case.id for case in cases if case.marker.exists()]
    publications = row["publications"] = []
    row["dispatchAt"] = time.monotonic()
    writer = asyncio.create_task(publish(cases[:scenario.completed], row["dispatchAt"], publications))
    run_id = None
    try:
        request, started, _ = await smoke.call(peer, DIRECT if source is None else smoke.RUN, args)
        row.update(runRequestId=request, runReply=started, runReplyAt=time.monotonic())
        if source is not None:
            run_id = smoke.run_id_of(started)
        result = await smoke.durable(peer, run_id, row) if run_id else started
    finally:
        row["terminalAt"] = time.monotonic()
        writer.cancel()
        try:
            await writer
        except asyncio.CancelledError:
            pass
        files = row["terminalFiles"] = {}
        for case in cases:
            if case.marker.exists():
                original = evidence / case.marker.name
                shutil.copyfile(case.marker, original)
                files[case.id] = json.loads(original.read_bytes())
    errors = result_errors(result, scenario, cases, plan, run_id)
    if not readiness(validation, source):
        errors.append("validate-only readiness, counts or plan source differed")
    if source is not None:
        admission = started.get("validation")
        if not run_id or run_id in seen_run_ids or not isinstance(admission, dict) or not readiness(admission, source):
            errors.append("durable start did not return a fresh run identity and matching validation")
        if run_id:
            seen_run_ids.add(run_id)
    errors.extend(artifact_errors(row, cases, scenario.completed, held=scenario.held))
    row["errors"] = errors
    row["observedRefusal"] = (
        validation.get("plan_source") == source == started.get("plan_source")
        and blocked(validation, admission=True) and blocked(started, admission=source is not None)
        and not artifact_errors(row, cases, 0)
    )


PHASE_WAIT_MS = 4000
PHASE_FIELDS = ("generation", "tag")


def make_phase_plan(marker: Path, expected_generation: str) -> dict:
    return {
        "schema": "netcoredbg.runtime_smoke.v2",
        "name": "Headless smoke file phases",
        "cases": [{"id": "phases", "transitions": [{
            "id": "observe-wait",
            "action": {"kind": "wait", "idle_ms": PHASE_WAIT_MS},
            "settle": {"idle_ms": 0},
            "probes": [{"kind": "file.json", "name": key, "jsonpath": f"$.{key}",
                        "phase": "both", "path": str(marker),
                        **({"expected": expected_generation} if key == "generation" else {})} for key in PHASE_FIELDS],
        }]}],
    }


def phase_wire(frames: list[dict], plan_path: Path) -> tuple[dict, dict, dict]:
    calls = []
    replies = {}
    for index, frame in enumerate(frames):
        message = json.loads(frame["text"])
        smoke.require(message.get("jsonrpc") == "2.0", "invalid phase JSON-RPC frame")
        if frame["direction"] == "sent" and message.get("method") == "tools/call":
            params = message["params"]
            if params["name"] != smoke.STATE:
                calls.append((index, message["id"], params["name"], params["arguments"]))
        elif frame["direction"] == "received" and "method" not in message and "id" in message:
            replies.setdefault(message["id"], []).append((index, message))

    smoke.require([call[2] for call in calls] in ([smoke.VALIDATE, smoke.RUN],
                                                 [smoke.VALIDATE, smoke.RUN, smoke.RESULT]),
                  "expected one public validation, one start and at most one result request")
    prior_reply = -1
    data = []
    for sent, request_id, tool, arguments in calls:
        expected = {"run_id": smoke.run_id_of(data[1])} if tool == smoke.RESULT else {"plan_path": str(plan_path)}
        smoke.require(arguments == expected and all(expected.values()), f"wrong arguments for {tool}")
        smoke.require(len(replies.get(request_id, ())) == 1, f"expected one incoming reply for {tool}")
        [(received, reply)] = replies[request_id]
        smoke.require(prior_reply < sent < received, f"out-of-order public exchange for {tool}")
        raw = reply.get("result")
        smoke.require(isinstance(raw, dict) and raw.get("isError") is not True and "error" not in reply,
                      f"{tool} did not return a public tool result")
        decoded, _ = smoke.tool_envelope(raw)
        smoke.require(bool(decoded), f"{tool} did not return structured data")
        data.append(decoded)
        prior_reply = received
    validation, admission, *terminal = data
    return validation, admission, terminal[0] if terminal else {}


def phase_errors(frames: list[dict], row: dict, marker: Path, plan_path: Path) -> list[str]:
    errors = []
    try:
        validation, admission, result = phase_wire(frames, plan_path)
        source = smoke.plan_source(plan_path, "json")
        for name, readiness_data in (("validate-only", validation), ("start admission", admission.get("validation"))):
            if (not isinstance(readiness_data, dict) or smoke.validation_error(readiness_data, source)
                    or readiness_data.get("generated_case_count") != 0 or readiness_data.get("cases")
                    or readiness_data.get("actions") or readiness_data.get("action_count", 0) != 0):
                errors.append(f"{name} did not report one ready case without action or run creation")
        before, after = row["beforeValidation"], row["terminalFile"]
        if row["afterValidation"] != before:
            errors.append("the file changed before run start")
        if not 0 <= row["validationElapsed"] < PHASE_WAIT_MS / 1000 * 0.9:
            errors.append("validation timing ambiguous: validate-only took long enough to execute the wait")
        run_id = smoke.run_id_of(admission)
        if run_id and result.get("run_id") == run_id and result.get("final") is False:
            return errors + ["capture timing ambiguous: one result request arrived before completion"]
        if not (run_id and result.get("run_id") == run_id and result.get("final") is True):
            reason = admission.get("reason") if not run_id else result.get("reason")
            return errors + [f"missing final incoming result for the one admitted run ({reason!r})"]
        if (result.get("status") != "PASS" or result.get("generated_case_count") != 0
                or type(result.get("action_count")) is not int or result["action_count"] != 1
                or result["cleanup"]["status"] != "PASS"):
            errors.append("the phase run did not finish one action and clean up")
        if (set(before) != set(PHASE_FIELDS) or set(after) != set(PHASE_FIELDS)
                or not all(isinstance(value, str) and value for state in (before, after) for value in state.values())
                or len(set((*before.values(), *after.values()))) != 4):
            return errors + ["disk observations did not contain distinct generation and tag values"]
        expected_generation = row["expectedGeneration"]
        if expected_generation != after["generation"]:
            errors.append("the final on-disk generation did not match the declared expectation")
        if row["publishedFile"] != after:
            errors.append("the terminal file differed from the independently published replacement")
        (case,) = result["cases"]
        (transition,) = case["transitions"]
        (action,) = transition["actions"]
        if (case["id"] != "phases" or transition["id"] != "observe-wait"
                or case["status"] != "PASS" or transition["status"] != "PASS" or case["actions"] != [action]):
            errors.append("wrong case, transition or completed action")
        duration = action["duration_ms"]
        if (action["route"] != "wait" or action["status"] != "PASS"
                or type(action["idle_ms"]) is not int or action["idle_ms"] != PHASE_WAIT_MS
                or type(duration) not in (int, float) or not PHASE_WAIT_MS * 0.9 <= duration
                <= (row["terminalAt"] - row["dispatchAt"]) * 1000):
            errors.append("the public action did not measure the requested bounded wait")
        else:
            # Dispatch bounds the earliest start; terminal receipt bounds the latest end.
            # Use the intersection of all possible wait intervals, allowing for timer rounding.
            lower = min(duration, PHASE_WAIT_MS) / 1000 - 0.01
            start, end = row["replaceStartedAt"], row["replaceEndedAt"]
            # phase_wire proves send/receipt order even when the clock records the same tick.
            if not (row["dispatchAt"] <= row["admittedAt"] < start <= end
                    < row["resultDispatchAt"] <= row["terminalAt"]
                    and row["terminalAt"] - lower < start <= end < row["dispatchAt"] + lower):
                errors.append("capture timing ambiguous: atomic publication is not proven inside the wait")
        maps = {}
        for phase, state in (("before", before), ("after", after)):
            probes = transition["probes"][phase]
            maps[phase] = {f"file.json.{key}": state[key] for key in PHASE_FIELDS}
            if [probe["name"] for probe in probes] != list(PHASE_FIELDS):
                errors.append(f"{phase} did not record both file probes in plan order")
            for key, probe in zip(PHASE_FIELDS, probes):
                if (probe["kind"] != "file.json" or probe["status"] != "PASS" or probe.get("phase", phase) != phase
                        or probe["path"] != f"file.json.{key}" or probe["jsonpath"] != f"$.{key}"
                        or not smoke.same_path(probe["resolved_path"], marker) or probe["value"] != state[key]):
                    errors.append(f"{phase} {key} did not observe the independently recorded value of the same file")
                if key == "generation" and probe.get("expected") != expected_generation:
                    errors.append(f"{phase} generation did not retain the declared final expectation")
        maps["diff"] = {key: {"from": value, "to": maps["after"][key]} for key, value in maps["before"].items()}
        for name, projection in (("transition", transition), ("case", case)):
            if any(projection.get(key) != value for key, value in maps.items()):
                errors.append(f"{name} did not preserve the phase maps and actual diff")
    except (KeyError, TypeError, ValueError, AttributeError, OSError) as error:
        errors.append(f"missing or invalid phase evidence: {error}")
    return errors


async def exercise_phases(peer: smoke.Peer, project: Path, evidence: Path, row: dict) -> None:
    evidence.mkdir()
    marker = project / "phase-state.json"
    plan_path = project / "phase-plan.json"
    expected_generation = row["expectedGeneration"] = uuid.uuid4().hex
    pair.save(plan_path, make_phase_plan(marker, expected_generation))
    shutil.copyfile(plan_path, evidence / "plan.json")
    pair.save(marker, {key: uuid.uuid4().hex for key in PHASE_FIELDS})
    shutil.copyfile(marker, evidence / "before.json")
    row["beforeValidation"] = json.loads((evidence / "before.json").read_bytes())
    arguments = {"plan_path": str(plan_path)}
    validation_started = time.monotonic()
    await smoke.call(peer, smoke.VALIDATE, arguments)
    row["validationElapsed"] = time.monotonic() - validation_started
    row["afterValidation"] = json.loads(marker.read_bytes())
    row["dispatchAt"] = time.monotonic()
    _, started, _ = await smoke.call(peer, smoke.RUN, arguments)
    row["admittedAt"] = time.monotonic()
    run_id = smoke.run_id_of(started)
    if run_id:
        await asyncio.sleep(max(0, row["dispatchAt"] + 1.35 - time.monotonic()))
        staged = marker.with_suffix(".staged")
        pair.save(staged, {"generation": expected_generation, "tag": uuid.uuid4().hex})
        shutil.copyfile(staged, evidence / "published.json")
        row["publishedFile"] = json.loads((evidence / "published.json").read_bytes())
        row["replaceStartedAt"] = time.monotonic()
        staged.replace(marker)
        row["replaceEndedAt"] = time.monotonic()
        await asyncio.sleep(max(0, row["dispatchAt"] + PHASE_WAIT_MS / 1000 + 0.6 - time.monotonic()))
        row["resultDispatchAt"] = time.monotonic()
        await smoke.call(peer, smoke.RESULT, {"run_id": run_id})
        row["terminalAt"] = time.monotonic()
    shutil.copyfile(marker, evidence / "after.json")
    row["terminalFile"] = json.loads((evidence / "after.json").read_bytes())
    row["errors"] = phase_errors(peer.frames or [], row, marker, plan_path)


STOP = "runtime_smoke_stop"
CANCEL_WAIT_MS = 8000
NS_PER_MS = 1_000_000
WORKER_ARGUMENT = "--linux-file-observation-worker"
IN_ACCESS, IN_CLOSE_NOWRITE = 0x1, 0x10
IN_OPEN = 0x20
IN_MODIFY, IN_CLOSE_WRITE, IN_DELETE_SELF, IN_MOVE_SELF = 0x2, 0x8, 0x400, 0x800
INOTIFY_MASK = IN_ACCESS | IN_CLOSE_NOWRITE | IN_MODIFY | IN_CLOSE_WRITE | IN_DELETE_SELF | IN_MOVE_SELF
INOTIFY_EVENT = struct.Struct("=iIII")


class CancelPeer(smoke.Peer):
    async def send(self, **fields):
        started = time.monotonic_ns()
        await super().send(**fields)
        assert self.frames is not None
        self.frames[-1]["monotonicNs"] = started

    async def receive(self):
        message = await super().receive()
        assert self.frames is not None
        self.frames[-1]["monotonicNs"] = time.monotonic_ns()
        return message


def make_recovery_plan(marker: Path) -> dict:
    plan = smoke.file_json_plan({"id": "recover", "expression": smoke.EXPRESSION}, marker)
    plan["cases"][0]["transitions"][0]["settle"] = {"idle_ms": 0}
    return plan


def make_cancel_plan(marker: Path, after_marker: Path | None = None) -> dict:
    plan = make_recovery_plan(marker)
    case, = plan["cases"]
    case["id"] = "cancel"
    transition, = case["transitions"]
    transition["action"] = {"kind": "wait", "idle_ms": CANCEL_WAIT_MS}
    probe, = transition["probes"]
    probe["phase"] = "both" if after_marker is None else "before"
    if after_marker is not None:
        transition["probes"].append({**probe, "name": "after", "path": str(after_marker), "phase": "after"})
    return plan


def cancel_wire(frames: list[dict]) -> list[tuple[str, dict, dict, int, int]]:
    calls, replies = [], {}
    for index, frame in enumerate(frames):
        message = json.loads(frame["text"])
        smoke.require(message.get("jsonrpc") == "2.0", "invalid cancellation JSON-RPC frame")
        if frame["direction"] == "sent" and message.get("method") == "tools/call":
            params = message["params"]
            if params["name"] != smoke.STATE:
                calls.append((index, message["id"], params["name"], params["arguments"]))
        elif frame["direction"] == "received" and "method" not in message and "id" in message:
            replies.setdefault(message["id"], []).append((index, message))
    tools = [call[2] for call in calls]
    smoke.require(tools[:5] == [smoke.RUN, smoke.RESULT, STOP, smoke.RESULT, smoke.RUN]
                  and bool(tools[5:]) and set(tools[5:]) == {smoke.RESULT}, "wrong public cancellation sequence")
    result = []
    prior_reply = -1
    for sent, request_id, tool, arguments in calls:
        smoke.require(len(replies.get(request_id, ())) == 1, f"expected one incoming reply for {tool}")
        [(received, reply)] = replies[request_id]
        raw = reply.get("result")
        smoke.require(prior_reply < sent < received and isinstance(raw, dict) and "error" not in reply
                      and raw.get("isError") is not True, f"invalid public exchange for {tool}")
        data, _ = smoke.tool_envelope(raw)
        result.append((tool, arguments, data, frames[sent]["monotonicNs"], frames[received]["monotonicNs"]))
        prior_reply = received
    times = [stamp for exchange in result for stamp in exchange[-2:]]
    smoke.require(all(type(stamp) is int and stamp > 0 for stamp in times)
                  and times == sorted(times), "invalid cancellation wire timestamps")
    return result


def active_result(data: dict, run_id: str) -> bool:
    return data.get("run_id") == run_id and data.get("status") == "RUNNING" and data.get("final") is False


def stopped_result(data: dict, run_id: str) -> bool:
    cleanup = data.get("cleanup", {})
    return (data.get("run_id") == run_id and data.get("status") == "IMPASSE"
            and data.get("lifecycle_status") == "STOPPED" and data.get("stopped") is True
            and data.get("final") is True and type(data.get("action_count")) is int and data["action_count"] == 0
            and data.get("cases") == [] and data.get("completed_steps") == []
            and not data.get("evidence_refs") and isinstance(cleanup, dict) and cleanup.get("status") == "PASS"
            and not cleanup.get("failures") and not cleanup.get("failed_case_cleanups")
            and not cleanup.get("pending_file_worker"))


def receiver_events(receiver: dict, *, masks: frozenset[int] = frozenset({IN_ACCESS, IN_CLOSE_NOWRITE})) -> list[tuple[int, int]]:
    events = []
    for read in receiver["reads"]:
        raw = bytes.fromhex(read["bytes"])
        smoke.require(len(raw) % INOTIFY_EVENT.size == 0, "incomplete file receiver event")
        for watch, mask, cookie, length in INOTIFY_EVENT.iter_unpack(raw):
            smoke.require(watch == receiver["watch"] and length == cookie == 0
                          and mask in masks, "invalid file receiver event or lost watch")
            events.append((read["atNs"], mask))
    return events


def worker_errors(row: dict, before: int, active_request: int, stop_reply: int, recovery: int) -> list[str]:
    samples = row["workerSamples"]
    if not samples:
        return ["missing independently observed original native worker"]
    first, *after = samples
    worker, server = first["process"], row["server"]
    if not (before <= first["atNs"] <= active_request and type(first["pid"]) is int
            and first["pid"] > 0 and first["pid"] != server["pid"]
            and worker["ppid"] == server["pid"] and worker["parent_create_time"] == server["create_time"]
            and worker["create_time"] >= server["create_time"] and smoke.same_path(worker["executable"], server["executable"])
            and isinstance(worker["argv"], list) and worker["argv"].count(WORKER_ARGUMENT) == 1
            and isinstance(worker["status"], str) and worker["status"]
            and worker["status"] not in {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD}):
        return ["original native worker did not match the installed server's live direct child and birth"]
    last_at = stop_reply
    for index, sample in enumerate(after):
        process = sample["process"]
        if sample["pid"] != first["pid"] or not last_at <= sample["atNs"] < recovery:
            return ["worker exit sample did not match the original PID and stop-to-recovery interval"]
        if process is None or process["create_time"] > worker["create_time"]:
            if index == len(after) - 1:
                return []
            return ["worker exit was followed by another sample"]
        last_at = sample["atNs"]
    return ["worker exit was not independently observed for the original PID and birth"]


def cancel_errors(frames: list[dict], row: dict, marker: PurePath, recovery: PurePath, *, candidate: bool = False,
                  after_marker: PurePath | None = None) -> list[str]:
    errors = []
    try:
        start, active, stop, terminal, restart, *results = cancel_wire(frames)
        run_id = smoke.run_id_of(start[2])
        fresh_id = smoke.run_id_of(restart[2])
        smoke.require(start[1] == {"plan": make_cancel_plan(marker, after_marker)}
                      and restart[1] == {"plan": make_recovery_plan(recovery)}
                      and all(exchange[1] == {"run_id": run_id} for exchange in (active, stop, terminal))
                      and all(exchange[1] == {"run_id": fresh_id} for exchange in results), "wrong cancellation arguments")
        if run_id is None or fresh_id is None or run_id == fresh_id:
            return ["missing admitted active run or fresh recovery ID"]
        smoke.require(active_result(start[2], run_id) and active_result(active[2], run_id)
                      and active_result(restart[2], fresh_id)
                      and all(smoke.validation_error(exchange[2]["validation"], None) is None for exchange in (start, restart)),
                      "missing admitted active run or fresh recovery ID")
        if not stop[4] < start[3] + CANCEL_WAIT_MS * NS_PER_MS:
            errors.append("stop did not finish before the wait deadline")
        if not all(stopped_result(exchange[2], run_id) for exchange in (stop, terminal)):
            errors.append("stop or later stopped result did not confirm the same final clean run without a completed wait")
        receiver = row["fileReceiver"]
        if after_marker is None:
            reads = receiver["reads"]
            times = [read["atNs"] for read in reads]
            events = receiver_events(receiver)
            if not (receiver["path"] == str(marker) and type(receiver["watch"]) is int and receiver["watch"] > 0
                    and times == sorted(times) and reads[0]["atNs"] <= start[3] and reads[0]["bytes"] == ""
                    and len(events) >= 2 and all(mask == IN_ACCESS for _, mask in events[:-1])
                    and events[-1][1] == IN_CLOSE_NOWRITE and start[3] <= events[0][0] <= events[-1][0] <= active[3]
                    and any(events[-1][0] + CANCEL_WAIT_MS * NS_PER_MS <= at <= terminal[3] for at in times)
                    and reads[-1]["atNs"] >= results[-1][4]):
                errors.append("file receiver did not show one before read and no later samples through recovery")
            if candidate:
                errors.extend(worker_errors(row, events[-1][0] if events else start[3], active[3], stop[4], restart[3]))
            elif row["workerSamples"]:
                errors.append("the frozen peer must not claim native worker evidence")
        elif not (len({marker, after_marker, recovery}) == 3
                  and receiver["path"] == str(marker) and receiver["afterPath"] == str(after_marker)
                  and receiver["armedNs"] <= start[3] <= receiver["beforeBreakNs"] <= active[3]
                  and receiver["afterBreakNs"] is None
                  and receiver["beforeBreakNs"] + CANCEL_WAIT_MS * NS_PER_MS <= receiver["quietThroughWaitNs"] <= terminal[3]
                  and results[-1][4] <= receiver["quietThroughRecoveryNs"]):
            errors.append("Windows file receiver did not show a before-file open and an unbroken after-file watch through recovery")
        before, after = (row["files"][stage]["run_id"] for stage in ("before", "recovery"))
        if not (all(isinstance(value, str) and value for value in (before, after)) and before != after
                and terminal[4] <= row["recoveryPublishedNs"] <= restart[3]
                and all(active_result(exchange[2], fresh_id) for exchange in results[:-1])
                and smoke.result_error(results[-1][2], fresh_id, recovery, after) is None):
            errors.append("recovery did not observe the independently written distinct file value")
    except (KeyError, TypeError, ValueError, AttributeError, OSError, struct.error) as error:
        errors.append(f"missing or invalid cancellation evidence: {error}")
    return errors


@contextmanager
def watch_file(marker: Path, receiver: dict, *, mask: int = INOTIFY_MASK):
    libc = ctypes.CDLL(None, use_errno=True)
    fd = libc.inotify_init1(getattr(os, "O_NONBLOCK") | getattr(os, "O_CLOEXEC"))
    if fd < 0:
        raise OSError(ctypes.get_errno(), "cannot open inotify file receiver")
    try:
        watch = libc.inotify_add_watch(fd, os.fsencode(marker), mask)
        if watch < 0:
            raise OSError(ctypes.get_errno(), "cannot watch cancellation marker")
        receiver.update(path=str(marker), watch=watch, reads=[])
        yield fd
    finally:
        os.close(fd)


def read_receiver(fd: int, receiver: dict) -> None:
    try:
        raw = os.read(fd, 4096)
    except BlockingIOError:
        raw = b""
    receiver["reads"].append({"atNs": time.monotonic_ns(), "bytes": raw.hex()})


def observe_worker(owned: smoke.Owned, server: dict, samples: list[dict]) -> None:
    owned.capture()
    parent = (server["pid"], server["create_time"])
    smoke.require(owned.live(parent) is not None, "lost the original installed server")
    matches = []
    for identity, row in owned.rows.items():
        if tuple(row["parent"]) != parent or not smoke.same_path(row["executable"], server["executable"]):
            continue
        process = owned.live(identity)
        if process is None:
            continue
        argv = process.cmdline()
        if WORKER_ARGUMENT in argv:
            detail = {"create_time": process.create_time(), "ppid": process.ppid(), "argv": argv,
                      "parent_create_time": server["create_time"], "executable": process.exe(), "status": process.status()}
            smoke.require(detail["ppid"] == parent[0] and owned.live(identity) is not None,
                          "file worker lost its original identity or parent")
            matches.append({"atNs": time.monotonic_ns(), "pid": process.pid, "process": detail})
    smoke.require(len(matches) == 1, "expected one live direct native Linux file worker")
    samples.extend(matches)


async def observe_worker_exit(samples: list[dict]) -> None:
    pid = samples[0]["pid"]
    birth = samples[0]["process"]["create_time"]
    async with asyncio.timeout(2):
        while True:
            try:
                observed = {"create_time": psutil.Process(pid).create_time()}
            except psutil.ZombieProcess:
                observed = {"create_time": birth}
            except psutil.NoSuchProcess:
                observed = None
            samples.append({"atNs": time.monotonic_ns(), "pid": pid, "process": observed})
            if observed is None or observed["create_time"] > birth:
                return
            await asyncio.sleep(0.02)


async def exercise_cancel(peer: smoke.Peer, owned: smoke.Owned, project: Path, evidence: Path, row: dict,
                          *, candidate: bool) -> None:
    evidence.mkdir()
    marker, recovery = project / "cancel.json", project / "recovery.json"
    files = row["files"] = {}
    receiver = row["fileReceiver"] = {}
    workers = row["workerSamples"] = []
    if candidate:
        row["server"] = owned.rows[next(key for key in owned.rows if key[0] == peer.process.pid)]

    def publish_marker(path: Path, stage: str) -> None:
        pair.save(path, {"run_id": uuid.uuid4().hex})
        original = evidence / path.name
        shutil.copyfile(path, original)
        files[stage] = json.loads(original.read_bytes())

    publish_marker(marker, "before")
    with watch_file(marker, receiver) as fd:
        read_receiver(fd, receiver)
        deadline = time.monotonic_ns() + CANCEL_WAIT_MS * NS_PER_MS
        _, admitted, _ = await smoke.call(peer, smoke.RUN, {"plan": make_cancel_plan(marker)})
        run_id = smoke.run_id_of(admitted)
        if run_id is None or not active_result(admitted, run_id):
            raise ValueError("cancellation run was not admitted active")
        async with asyncio.timeout(4):
            while True:
                read_receiver(fd, receiver)
                events = receiver_events(receiver)
                if events and events[-1][1] == IN_CLOSE_NOWRITE:
                    break
                await asyncio.sleep(0.02)
        await asyncio.sleep(0.15)
        if candidate:
            observe_worker(owned, row["server"], workers)
        _, active, _ = await smoke.call(peer, smoke.RESULT, {"run_id": run_id})
        smoke.require(active_result(active, run_id), "file read was not followed by an active result for the same run")
        smoke.require(time.monotonic_ns() < deadline, "cannot send stop before the wait deadline")
        _, stopped, _ = await smoke.call(peer, STOP, {"run_id": run_id})
        smoke.require(stopped_result(stopped, run_id), "public stop did not finish with clean cancellation")
        smoke.require(time.monotonic_ns() < deadline, "stop did not finish before the wait deadline")
        if candidate:
            await observe_worker_exit(workers)
        # Keep the original inode under observation past the time an uncancelled wait would reach its after probe.
        quiet_until = events[-1][0] + (CANCEL_WAIT_MS + 200) * NS_PER_MS
        await asyncio.sleep(max(0, (quiet_until - time.monotonic_ns()) / 1_000_000_000))
        read_receiver(fd, receiver)
        smoke.require(receiver_events(receiver) == events, "file receiver observed a later read after stop")
        _, terminal, _ = await smoke.call(peer, smoke.RESULT, {"run_id": run_id})
        smoke.require(stopped_result(terminal, run_id), "later result did not retain clean cancellation")
        publish_marker(recovery, "recovery")
        row["recoveryPublishedNs"] = time.monotonic_ns()
        _, restarted, _ = await smoke.call(peer, smoke.RUN, {"plan": make_recovery_plan(recovery)})
        fresh_id = smoke.run_id_of(restarted)
        if fresh_id is None or fresh_id == run_id or not active_result(restarted, fresh_id):
            raise ValueError("recovery did not admit a fresh run")
        await smoke.durable(peer, fresh_id, {})
        read_receiver(fd, receiver)
    row["errors"] = cancel_errors(peer.frames or [], row, marker, recovery, candidate=candidate)


async def exercise_windows_cancel(peer: smoke.Peer, project: Path, evidence: Path, row: dict) -> None:
    from .native_windows_file_open_watch import FileOpenWatch

    evidence.mkdir()
    marker, after_marker, recovery = (project / name for name in ("cancel.json", "after.json", "recovery.json"))
    files = row["files"] = {}

    def publish(path: Path, stage: str) -> None:
        pair.save(path, {"run_id": uuid.uuid4().hex})
        original = evidence / path.name
        shutil.copyfile(path, original)
        files[stage] = json.loads(original.read_bytes())

    publish(marker, "before")
    publish(after_marker, "after")
    receiver = row["fileReceiver"] = {"path": str(marker), "afterPath": str(after_marker), "afterBreakNs": None}
    with FileOpenWatch(marker) as before, FileOpenWatch(after_marker) as after:
        smoke.require(not before.broken() and not after.broken(), "the Windows canaries were opened before dispatch")
        receiver["armedNs"] = time.monotonic_ns()

        def poll_break(watch: FileOpenWatch, field: str) -> bool:
            if receiver.get(field) is not None:
                return True
            if not watch.broken():
                return False
            receiver[field] = time.monotonic_ns()
            return True

        async def monitor_break(watch: FileOpenWatch, field: str) -> None:
            while not poll_break(watch, field):
                await asyncio.sleep(0.02)

        # A synchronous before-file open can block the peer from sending admission.
        before_monitor = asyncio.create_task(monitor_break(before, "beforeBreakNs"))
        after_monitor = asyncio.create_task(monitor_break(after, "afterBreakNs"))
        try:
            deadline = time.monotonic_ns() + CANCEL_WAIT_MS * NS_PER_MS
            _, admitted, _ = await smoke.call(peer, smoke.RUN, {"plan": make_cancel_plan(marker, after_marker)})
            run_id = smoke.run_id_of(admitted)
            smoke.require(run_id is not None and active_result(admitted, run_id), "cancellation run was not admitted active")
            async with asyncio.timeout(4):
                await before_monitor
            await asyncio.sleep(0.15)
            _, active, _ = await smoke.call(peer, smoke.RESULT, {"run_id": run_id})
            smoke.require(active_result(active, run_id), "the before-file open was not followed by an active result")
            smoke.require(time.monotonic_ns() < deadline, "cannot send stop before the wait deadline")
            _, stopped, _ = await smoke.call(peer, STOP, {"run_id": run_id})
            smoke.require(stopped_result(stopped, run_id), "public stop did not finish with clean cancellation")
            smoke.require(time.monotonic_ns() < deadline, "stop did not finish before the wait deadline")
            quiet_until = receiver["beforeBreakNs"] + (CANCEL_WAIT_MS + 200) * NS_PER_MS
            await asyncio.sleep(max(0, (quiet_until - time.monotonic_ns()) / 1_000_000_000))
            quiet_sample = time.monotonic_ns()
            smoke.require(not poll_break(after, "afterBreakNs"),
                          "the canceled plan opened its distinct after-file")
            receiver["quietThroughWaitNs"] = quiet_sample
            _, terminal, _ = await smoke.call(peer, smoke.RESULT, {"run_id": run_id})
            smoke.require(stopped_result(terminal, run_id), "later result did not retain clean cancellation")
            publish(recovery, "recovery")
            row["recoveryPublishedNs"] = time.monotonic_ns()
            _, restarted, _ = await smoke.call(peer, smoke.RUN, {"plan": make_recovery_plan(recovery)})
            fresh_id = smoke.run_id_of(restarted)
            smoke.require(fresh_id is not None and fresh_id != run_id and active_result(restarted, fresh_id),
                          "recovery did not admit a fresh run")
            await smoke.durable(peer, fresh_id, {})
            quiet_sample = time.monotonic_ns()
            smoke.require(not poll_break(after, "afterBreakNs"),
                          "the canceled after-file was opened before recovery completed")
            receiver["quietThroughRecoveryNs"] = quiet_sample
        finally:
            before_monitor.cancel()
            after_monitor.cancel()
            for result in await asyncio.gather(before_monitor, after_monitor, return_exceptions=True):
                if isinstance(result, Exception):
                    raise result
    row["errors"] = cancel_errors(peer.frames or [], row, marker, recovery, after_marker=after_marker)


ORDERED_STEPS = ("first", "second", "third")
ORDERED_SCENARIOS = {
    "complete": ("PASS", 3, 3, "third", None),
    "failed-probe": ("FAIL", 2, 2, "second", None),
    "action-limit": ("IMPASSE", 1, 1, "first", "action budget exhausted"),
    "elapsed-limit": ("IMPASSE", 2, 1, "first", "elapsed time budget exhausted"),
}


def ordered_errors(result: dict, run_id: str, mode: str, files: dict) -> list[str]:
    status, transition_count, action_count, last_complete, reason = ORDERED_SCENARIOS[mode]
    try:
        smoke.require(result["run_id"] == run_id and result["final"] is True and result["status"] == status
                      and type(result["action_count"]) is int and result["action_count"] == action_count
                      and result["cleanup"]["status"] == "PASS", "wrong retained run, status, action count or cleanup")
        case, = result["cases"]
        rows = case["transitions"]
        smoke.require(case["id"] == "ordered" and case["status"] == status
                      and [row["id"] for row in rows] == list(ORDERED_STEPS[:transition_count])
                      and len(case["actions"]) == action_count, "wrong case grouping, order or action count")
        if reason is not None:
            smoke.require(result["reason"] == case["reason"] == reason, "wrong budget cutoff")
        key = "file.json.run_id"
        for row in rows:
            name = row["id"]
            held = mode == "elapsed-limit" and name == "second"
            failed = mode == "failed-probe" and name == "second"
            expected = "IMPASSE" if held else "FAIL" if failed else "PASS"
            smoke.require(row["status"] == expected and len(row["actions"]) == int(not held), "wrong transition outcome")
            before, = row["probes"]["before"]
            before_witness = files[name]["before.json"]["run_id"]
            smoke.require(before["status"] == "PASS" and before["value"] == before_witness
                          and row["before"][key] == before_witness, "wrong before-file observation")
            if held:
                smoke.require(not row["probes"]["after"] and not row["after"] and not row["diff"],
                              "held wait ran an after probe")
                continue
            after, = row["probes"]["after"]
            after_witness = files[name]["after.json"]["run_id"]
            smoke.require(after["status"] == expected and after["value"] == after_witness
                          and row["after"][key] == after_witness
                          and row["diff"][key] == {"from": before_witness, "to": after_witness},
                          "wrong after-file observation or transition diff")
            if failed:
                smoke.require(after.get("expected") == "wrong", "failed observation lost its expected value")
        smoke.require(case["before"][key] == files[rows[-1]["id"]]["before.json"]["run_id"]
                      and case["after"][key] == files[last_complete]["after.json"]["run_id"]
                      and case["diff"][key] == {"from": files[last_complete]["before.json"]["run_id"],
                                               "to": files[last_complete]["after.json"]["run_id"]},
                      "case maps did not retain completed transitions")
    except (KeyError, TypeError, ValueError, IndexError, AttributeError) as error:
        return [f"{mode}: {error}"]
    return []


async def exercise_ordered(peer: smoke.Peer, project: Path, evidence: Path, row: dict, mode: str) -> None:
    evidence.mkdir()
    files = row["files"] = {}
    transitions = []
    for name in ORDERED_STEPS:
        stage = project / mode / name
        path = evidence / name
        stage.mkdir(parents=True)
        path.mkdir()
        recorded = files[name] = {}
        transition = {"id": name, "settle": {"idle_ms": 0}, "probes": []}
        if mode == "elapsed-limit" and name == "second":
            transition["action"] = {"kind": "wait", "idle_ms": HELD_MS}
        elif mode != "action-limit" or name != "second":
            transition["action"] = {"kind": "noop"}
        for phase in ("before", "after"):
            marker = stage / f"{phase}.json"
            pair.save(path / marker.name, {"run_id": uuid.uuid4().hex})
            shutil.copyfile(path / marker.name, marker)
            recorded[marker.name] = json.loads((path / marker.name).read_bytes())
            probe = {"kind": "file.json", "name": "run_id", "phase": phase,
                     "path": str(marker), "jsonpath": "$.run_id"}
            if mode == "failed-probe" and name == "second" and phase == "after":
                probe["expected"] = "wrong"
            transition["probes"].append(probe)
        transitions.append(transition)
    plan = {"schema": "netcoredbg.runtime_smoke.v2", "cases": [{"id": "ordered", "transitions": transitions}]}
    if mode == "action-limit":
        plan["budgets"] = {"max_actions": 1}
    if mode == "elapsed-limit":
        plan["budgets"] = {"max_elapsed_seconds": ELAPSED_LIMIT}
    plan_path = project / mode / "plan.json"
    pair.save(evidence / "plan.json", plan)
    shutil.copyfile(evidence / "plan.json", plan_path)
    arguments = {"plan_path": str(plan_path)} if mode == "complete" else {"plan": plan}
    source = smoke.plan_source(plan_path, "json") if mode == "complete" else None
    req, validation, _ = await smoke.call(peer, smoke.VALIDATE, arguments)
    row["validateRequestId"] = req
    error = smoke.validation_error(validation, source)
    if error:
        row["errors"] = [error]
        row["observedRefusal"] = validation.get("status") == "BLOCKED" and no_run(validation)
        return
    req, started, _ = await smoke.call(peer, smoke.RUN, arguments)
    row["runRequestId"] = req
    run_id = smoke.run_id_of(started)
    if run_id is None:
        row["errors"] = ["no durable run was admitted"]
        return
    final = await smoke.durable(peer, run_id, row)
    row["errors"] = ordered_errors(final, run_id, mode, files)


THRESHOLD_WAITS = (160, 230)
THRESHOLD_MARKERS = ("wait-before", "wait-after", "settle-before", "settle-after")


def action_threshold_plan(paths: dict) -> dict:
    def probes(prefix):
        return [{"kind": "file.json", "phase": phase, "path": str(paths[f"{prefix}-{phase}"]), "jsonpath": "$.witness"}
                for phase in ("before", "after")]

    return {
        "schema": "netcoredbg.runtime_smoke.v2",
        "metrics_thresholds": {"action_latency_ms": {"max": 0, "min": 1_000_000}},
        "cases": [{"id": "threshold", "transitions": [
            {"id": "wait", "action": {"kind": "wait", "idle_ms": THRESHOLD_WAITS[0]},
             "settle": {"idle_ms": 0}, "probes": probes("wait")},
            {"id": "settle", "action": {"kind": "noop"},
             "settle": {"idle_ms": THRESHOLD_WAITS[1]}, "probes": probes("settle")},
        ]}],
    }


def action_threshold_errors(result: dict, run_id: str, plan: dict, row: dict) -> list[str]:
    try:
        smoke.require(result["run_id"] == run_id and result["final"] is True
                      and result["status"] == "FAIL" and result["reason"] == "metric threshold exceeded"
                      and result["cleanup"]["status"] == "PASS", "wrong retained result, verdict or cleanup")
        smoke.require(result["metrics_thresholds"] == plan["metrics_thresholds"], "declared limits were lost")
        case, = result["cases"]
        first, second = case["transitions"]
        (wait,), (noop,) = first["actions"], second["actions"]
        smoke.require(case["id"] == "threshold" and case["status"] == "FAIL" and case["reason"] == result["reason"]
                      and result["action_count"] == 2 and case["actions"] == [wait, noop]
                      and first["id"] == "wait" and first["status"] == "PASS"
                      and second["id"] == "settle" and second["status"] == "PASS"
                      and wait["route"] == "wait" and wait["idle_ms"] == THRESHOLD_WAITS[0] and noop["route"] == "noop"
                      and second["settle"]["status"] == "PASS" and second["settle"]["idle_ms"] == THRESHOLD_WAITS[1],
                      "wrong actions or incomplete transitions")
        latencies = tuple(t["metrics"]["action_latency_ms"] for t in (first, second))
        latency = case["metrics"]["action_latency_ms"]
        smoke.require(type(latency) is int and latency == sum(latencies) and latency <= row["externalMs"] + 10,
                      "case latency does not match the transition sum and consumer clock")
        observed = row["firstReadsNs"]
        timestamps = [observed[name] for name in THRESHOLD_MARKERS]
        smoke.require(not row["validationReads"] and row["dispatchNs"] <= timestamps[0]
                      and timestamps == sorted(timestamps), "fixture reads were absent, premature or out of order")
        for current, duration, measured in zip((first, second), THRESHOLD_WAITS, latencies, strict=True):
            prefix = current["id"]
            before, after = (observed[f"{prefix}-{phase}"] for phase in ("before", "after"))
            smoke.require(type(measured) is int and measured >= duration - 25 and (after - before) / 1e6 >= duration - 25,
                          f"independent fixture reads did not bound the {prefix} interval")
            for phase in ("before", "after"):
                (probe,) = current["probes"][phase]
                smoke.require(probe["status"] == "PASS" and probe["value"] == row["witnesses"][f"{prefix}-{phase}"],
                              f"wrong fixture nonce at {prefix}-{phase}")
        bounds = plan["metrics_thresholds"]["action_latency_ms"]
        smoke.require(case["failed_assertions"] == [
            {"kind": "metric_threshold", "metric": "action_latency_ms", "value": latency, "threshold": {side: bounds[side]}}
            for side in ("max", "min")
        ], "wrong retained values or breached limits")
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        return [f"action threshold: {error}"]
    return []


async def exercise_headless_input_policy(peer: smoke.Peer, project: Path, evidence: Path, row: dict) -> None:
    evidence.mkdir()
    row["errors"] = []
    row["scopes"] = {}
    for plan_policy in (True, False):
        name = "plan" if plan_policy else "action"
        marker = project / f"{name}-input-policy.json"
        nonce = uuid.uuid4().hex
        plan = {
            "schema": "netcoredbg.runtime_smoke.v2", "input_policy": {"no_global_input": plan_policy},
            "baseline": {"steps": [{"id": "prepare", "kind": "control_set", "action": {"kind": "ui.noop"}}]},
            "cases": [{"id": "policy", "transitions": [{"id": "sample", "settle": {"idle_ms": 0},
                "action": {"kind": "wait", "idle_ms": 1, "input_policy": {"no_global_input": not plan_policy}},
                "probes": [{"kind": "file.json", "phase": "after", "path": str(marker), "jsonpath": "$.nonce"}],
            }]}],
        }
        pair.save(evidence / f"{name}-plan.json", plan)
        validation_id, validation, _ = await smoke.call(peer, smoke.VALIDATE, {"plan": plan})
        smoke.require(validation.get("can_run") is True and no_run(validation) and not marker.exists(),
                      f"Policy validation refused or acted: {name}")
        pair.save(marker, {"nonce": nonce})
        shutil.copyfile(marker, evidence / marker.name)
        run_id, result, envelope = await smoke.call(peer, DIRECT, {"plan": plan})
        row["scopes"][name] = {"validateRequestId": validation_id, "runRequestId": run_id, "value": nonce}
        try:
            require_headless_policy(validation, result, envelope, plan_policy, nonce)
        except (KeyError, TypeError, ValueError) as exc:
            row["errors"].append(f"{name}: {exc}")


def require_headless_policy(validation, result, envelope, plan_policy, nonce):
    smoke.require(validation.get("can_run") is True and no_run(validation), "headless validation did not remain read-only")
    smoke.require(envelope["state"] == "idle" and result["status"] == "PASS" and result["action_count"] == 1
                  and result["cleanup"]["status"] == "PASS" and "run_confidence" not in result,
                  "Headless result was not successful or claimed unobserved operator confidence")
    step, = result["baseline"]["steps"]
    case, = result["cases"]
    transition, = case["transitions"]
    action, = transition["actions"]
    probe, = transition["probes"]["after"]
    smoke.require(case["id"] == "policy" and transition["id"] == "sample" and not transition["probes"]["before"]
                  and probe["kind"] == "file.json" and probe["status"] == "PASS" and probe["value"] == nonce,
                  "Wrong after observation from the independently written marker")
    fields = {"input_policy": {"no_global_input": True}, "operator_isolated": True}
    applied = {**fields, "input_classification": "BACKGROUND_SAFE", "physical_fallback_attempted": False}
    smoke.require(all(result.get(k) == (v if plan_policy else None) for k, v in fields.items())
                  and step["result"]["route"] == "noop"
                  and all(step["result"].get(k) == (v if plan_policy else None) for k, v in applied.items())
                  and action["route"] == "wait" and action["idle_ms"] == 1
                  and all(action.get(k) == v for k, v in applied.items()),
                  "Input policy was lost or applied outside its declared scope")


CONFIDENCE_WAIT_MS = 1


def no_operator_confidence_errors(result: dict, run_id: str, marker: Path, nonce: str,
                                  reads: dict, *, windows: bool) -> list[str]:
    try:
        classification, status, count = ("CLEAN_PROVEN", "PASS", 1) if windows else ("UNPROVEN", "BLOCKED", 0)
        smoke.require(result["run_id"] == run_id and result["final"] is True and result.get("stopped") is not True,
                      "confidence evidence was not from the admitted terminal run")
        confidence = result["run_confidence"]
        smoke.require(result["status"] == status and confidence["classification"] == classification
                      and confidence["product_verdict_allowed"] is windows,
                      f"expected {classification}/{status}, got {confidence!r}/{result['status']}")
        smoke.require(type(result["action_count"]) is int and result["action_count"] == count,
                      "wrong number of actions in the confidence run")
        compact = result["compact"]
        smoke.require(compact["run_confidence"] == confidence and compact["status"] == status
                      and compact["action_count"] == count, "compact confidence evidence disagrees with the detailed result")
        cleanup = result["cleanup"]
        smoke.require(cleanup["status"] == compact["cleanup"]["status"] == "PASS"
                      and not any(cleanup.get(key) for key in ("failures", "failed_case_cleanups", "pending_file_worker")),
                      "confidence run did not clean up")
        if windows:
            case, = result["cases"]
            transition, = case["transitions"]
            wait, = transition["actions"]
            smoke.require(case["id"] == "confidence" and transition["id"] == "window"
                          and case["status"] == transition["status"] == "PASS" and case["actions"] == [wait]
                          and wait["route"] == "wait" and wait["status"] == "PASS"
                          and type(wait["idle_ms"]) is int and wait["idle_ms"] == CONFIDENCE_WAIT_MS,
                          "confidence run did not complete exactly the declared wait")
            probes = transition["probes"]
            smoke.require(probes["before"] == [] and len(probes["after"]) == 1,
                          "confidence run did not observe exactly one after marker")
            probe, = probes["after"]
            smoke.require(probe["kind"] == "file.json" and probe["name"] == "marker" and probe["status"] == "PASS"
                          and probe["jsonpath"] == "$.nonce" and probe["value"] == nonce
                          and smoke.same_path(probe["resolved_path"], marker),
                          "after marker did not contain the independently published nonce")
        else:
            smoke.require(confidence["reason"] in {"win32.raw_input requires a Windows desktop session",
                                                   "runtime input monitor requires a Windows desktop session"},
                          "Linux refusal did not identify the unsupported input monitor")
            smoke.require(reads == {"validate": [], "result": []},
                          "independent file receiver did not prove no Linux marker read")
            for case in result["cases"]:
                smoke.require(case["actions"] == [] and all(
                    transition["actions"] == [] and transition["probes"] == {"before": [], "after": []}
                    for transition in case["transitions"]), "Linux refusal reported action or probe execution")
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        return [f"no-operator confidence: {error}"]
    return []


async def exercise_no_operator_confidence(peer: smoke.Peer, project: Path, evidence: Path, row: dict) -> None:
    evidence.mkdir()
    marker = project / "no-operator-marker.json"
    nonce = uuid.uuid4().hex
    plan = {
        "schema": "netcoredbg.runtime_smoke.v2", "run_confidence": {"no_operator": True},
        "cases": [{"id": "confidence", "transitions": [{"id": "window", "settle": {"idle_ms": 0},
            "action": {"kind": "wait", "idle_ms": CONFIDENCE_WAIT_MS},
            "probes": [{"kind": "file.json", "phase": "after", "name": "marker",
                        "path": str(marker), "jsonpath": "$.nonce"}],
        }]}],
    }
    pair.save(evidence / "no-operator-plan.json", plan)
    pair.save(evidence / marker.name, {"nonce": nonce})
    shutil.copyfile(evidence / marker.name, marker)
    windows = os.name == "nt"
    reads = row["readsByStage"] = {}
    observations = row["fileObservations"] = {}
    args = {"plan": plan}
    with ExitStack() as stack:
        poll = None if windows else stack.enter_context(watch_relative_payloads({"marker": marker}, observations))
        row["validationRequestId"], validation, _ = await smoke.call(peer, smoke.VALIDATE, args)
        if poll is not None:
            reads["validate"] = poll()
        if validation.get("can_run") is not True or not no_run(validation):
            row["errors"] = ["confidence validation refused the plan or created a run"]
            return
        row["runRequestId"], admitted, _ = await smoke.call(peer, smoke.RUN, args)
        run_id = smoke.run_id_of(admitted)
        if run_id is None:
            row["errors"] = ["no durable confidence run was admitted"]
            return
        row["runId"] = run_id
        result = await smoke.durable(peer, run_id, row)
        if poll is not None:
            reads["result"] = poll()
    row["errors"] = no_operator_confidence_errors(result, run_id, marker, nonce, reads, windows=windows)


async def exercise_action_threshold(peer: smoke.Peer, project: Path, evidence: Path, row: dict) -> None:
    evidence.mkdir()
    paths, witnesses = {}, {}
    for name in THRESHOLD_MARKERS:
        marker = paths[name] = project / f"{name}.json"
        archive = evidence / marker.name
        pair.save(archive, {"witness": uuid.uuid4().hex})
        shutil.copyfile(archive, marker)
        witnesses[name] = json.loads(archive.read_bytes())["witness"]
    row["witnesses"] = witnesses
    plan = action_threshold_plan(paths)
    pair.save(evidence / "plan.json", plan)
    args = {"plan": plan}
    observations = row["fileObservations"] = {}
    first_reads = row["firstReadsNs"] = {}
    with watch_relative_payloads(paths, observations) as poll:
        def sample():
            ready = poll()
            sampled_at = time.monotonic_ns()
            for name in ready:
                first_reads.setdefault(name, sampled_at)

        async def monitor():
            while True:
                sample()
                await asyncio.sleep(0.005)

        watcher = asyncio.create_task(monitor())
        try:
            req, validation, _ = await smoke.call(peer, smoke.VALIDATE, args)
            row["validateRequestId"] = req
            if error := smoke.validation_error(validation, None):
                row["errors"] = [error]
                row["observedRefusal"] = validation.get("status") == "BLOCKED" and no_run(validation)
                return
            sample()
            row["validationReads"] = sorted(first_reads)
            started = row["dispatchNs"] = time.monotonic_ns()
            req, admission, _ = await smoke.call(peer, smoke.RUN, args)
            row["runRequestId"] = req
            if (run_id := smoke.run_id_of(admission)) is None:
                row["errors"] = ["no durable threshold run was admitted"]
                return
            result = await smoke.durable(peer, run_id, row)
            row["externalMs"] = (time.monotonic_ns() - started) / 1e6
            sample()
            row["errors"] = action_threshold_errors(result, run_id, plan, row)
        finally:
            watcher.cancel()
            for outcome in await asyncio.gather(watcher, return_exceptions=True):
                if isinstance(outcome, Exception):
                    raise outcome


FILE_ORACLE_SCENARIOS = {
    "agree": ("PASS", "ORACLE_SOURCE_PASS", None),
    "disagree": ("BLOCKED", "DISAGREEING_SOURCES", "DISAGREEING_SOURCES"),
    "numeric-type": ("BLOCKED", "DISAGREEING_SOURCES", "DISAGREEING_SOURCES"),
    "missing-source": ("FAIL", "ORACLE_SOURCE_FAILED", "oracle source failed"),
}


def file_oracle_errors(result: dict, run_id: str, mode: str, fixtures: dict) -> list[str]:
    status, classification, reason = FILE_ORACLE_SCENARIOS[mode]
    try:
        smoke.require(result["run_id"] == run_id and result["final"] is True and result["status"] == status
                      and result["cleanup"]["status"] == "PASS", "wrong terminal run, status, or cleanup")
        case, = result["cases"]
        transition, = case["transitions"]
        observed, = transition["probes"]["after"]
        smoke.require(case["id"] == "file-oracle" and observed["status"] == status and observed.get("reason") == reason
                      and observed["evidence_ref"] == "diagnostic:oracle_pack:file-oracle", "wrong oracle projection")
        value = observed["value"]
        sources = value["sources"]
        manifest = value["manifest"]["sources"]
        smoke.require(value["source_count"] == 2 and [item["id"] for item in sources] == ["left", "right"]
                      and [item["id"] for item in manifest] == ["left", "right"], "wrong source count or order")
        for record, proof in zip(sources, manifest, strict=True):
            identity = record["id"]
            expected = fixtures[identity]
            source_status = "FAIL" if expected is None else "PASS"
            ref = None if expected is None else f"file:{identity}.json:$.value"
            wanted_class = classification if identity == "right" or status == "BLOCKED" else "ORACLE_SOURCE_PASS"
            smoke.require(record["kind"] == proof["kind"] == "file.json" and record["status"] == proof["status"] == source_status
                          and record.get("evidence_ref") == proof.get("evidence_ref") == ref
                          and proof["classification"] == wanted_class, "wrong source evidence or classification")
            smoke.require(json.dumps(record.get("value"), sort_keys=True) == json.dumps(expected, sort_keys=True),
                          "source value did not match its independent file")
        if status == "BLOCKED":
            smoke.require(observed["classification"] == classification
                          and json.dumps(value["source_values"], sort_keys=True) == json.dumps(fixtures, sort_keys=True)
                          and json.dumps(observed["requested"]["source_values"], sort_keys=True) == json.dumps(fixtures, sort_keys=True),
                          "disagreement did not retain both typed observations")
        else:
            smoke.require("source_values" not in value, "agreeing or failed sources were reported as disagreement")
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        return [f"{mode}: {error}"]
    return []


async def exercise_file_oracle(peer: smoke.Peer, project: Path, evidence: Path, row: dict, mode: str) -> None:
    evidence.mkdir()
    inputs = project / mode
    inputs.mkdir()
    witness = uuid.uuid4().hex
    fixtures = row["files"] = {"left": {"witness": witness, "count": 3}, "right": None}
    if mode != "missing-source":
        number = 4 if mode == "disagree" else 3.0 if mode == "numeric-type" else 3
        fixtures["right"] = {"count": number, "witness": witness}
    sources = []
    for identity, value in fixtures.items():
        file = inputs / f"{identity}.json"
        if value is not None:
            pair.save(evidence / file.name, {"value": value})
            shutil.copyfile(evidence / file.name, file)
        sources.append({"id": identity, "probe": {"kind": "file.json", "path": str(file), "jsonpath": "$.value"}})
    probe = {"id": "file-oracle", "kind": "oracle_pack", "phase": "after",
             "schema": "netcoredbg.runtime_smoke.diagnostics.v1", "status": "PASS", "checks": [], "sources": sources,
             "limits": {"max_text_length": 240, "max_list_items": 8, "max_json_bytes": 32_768}}
    plan = {"schema": "netcoredbg.runtime_smoke.v2", "cases": [{"id": "file-oracle", "transitions": [
        {"id": "observe", "settle": {"idle_ms": 0}, "probes": [probe]},
    ]}]}
    pair.save(evidence / "plan.json", plan)
    args = {"plan": plan}
    req, validation, _ = await smoke.call(peer, smoke.VALIDATE, args)
    row["validateRequestId"] = req
    if error := smoke.validation_error(validation, None):
        row["errors"] = [error]
        row["observedRefusal"] = validation.get("status") == "BLOCKED" and no_run(validation)
        return
    req, started, _ = await smoke.call(peer, smoke.RUN, args)
    row["runRequestId"] = req
    run_id = smoke.run_id_of(started)
    if run_id is None:
        row["errors"] = ["no file oracle run was admitted"]
        return
    final = await smoke.durable(peer, run_id, row)
    row["errors"] = file_oracle_errors(final, run_id, mode, fixtures)


RELATIVE_MARKER = "Tmp/regression-protocols/evidence/{group}-{route}.json"
RELATIVE_NONFILE = "nonfile.json"


def relative_probe_plan(project: Path) -> dict:
    return {"schema": "netcoredbg.runtime_smoke.v2", "generate": {
        "template": "state-only-file-json", "id_pattern": "{group}.{route}", "matrix": [{
            "group": "enter_commit", "route": "enter", "row_count": 1000, "wait_ms": WAIT_MS,
            "path": f"{project.name}/{RELATIVE_MARKER}", "settle": {"idle_ms": 0}, "oracles": [
                {"name": "row_count", "jsonpath": "$.row_count", "expected": "{row_count}"},
                {"name": "witness", "jsonpath": "$.witness"},
            ],
        }],
    }}


def relative_nonfile_plan() -> dict:
    return {"schema": "netcoredbg.runtime_smoke.v2", "cases": [{"id": "nonfile", "transitions": [{
        "settle": {"idle_ms": 0}, "probes": [{"kind": "file.json", "phase": "after",
                                               "path": RELATIVE_NONFILE, "jsonpath": "$.witness"}],
    }]}]}


def relative_probe_errors(frames: list[dict], project: Path, markers: dict, reads: dict) -> list[str]:
    try:
        calls, replies = [], {}
        for index, frame in enumerate(frames):
            message = json.loads(frame["text"])
            if frame["direction"] == "sent" and message.get("method") == "tools/call":
                params = message["params"]
                if params["name"] != smoke.STATE:
                    calls.append((index, message["id"], params["name"], params["arguments"]))
            elif frame["direction"] == "received" and "id" in message and "method" not in message:
                replies.setdefault(message["id"], []).append((index, message))

        prior_reply = -1

        def exchange(tool: str, args: dict) -> dict:
            nonlocal prior_reply
            smoke.require(bool(calls), f"missing {tool} on wire")
            sent, request_id, actual_tool, actual_args = calls.pop(0)
            smoke.require(actual_tool == tool and actual_args == args, f"wrong wire request for {tool}")
            (received, reply), = replies.pop(request_id)
            raw = reply["result"]
            smoke.require(prior_reply < sent < received and raw.get("isError") is not True,
                          f"invalid ordered reply for {tool}")
            prior_reply = received
            data, _ = smoke.tool_envelope(raw)
            return data

        run_ids = set()
        for plan, generated in ((relative_nonfile_plan(), 0), (relative_probe_plan(project), 1)):
            validation = exchange(smoke.VALIDATE, {"plan": plan})
            admission = exchange(smoke.RUN, {"plan": plan})
            for checked in (validation, admission.get("validation", {})):
                smoke.require(not smoke.validation_error(checked, None) and checked.get("generated_case_count") == generated,
                              "relative plan validation did not confirm readiness without starting a run")
            run_id = smoke.run_id_of(admission)
            smoke.require(run_id is not None and run_id not in run_ids, "no fresh durable run for relative plan")
            run_ids.add(run_id)
            status = "PASS" if generated else "FAIL"
            while True:
                result = exchange(smoke.RESULT, {"run_id": run_id})
                smoke.require(result.get("run_id") == run_id, "incorrect detailed result run ID")
                if result.get("final") is not False:
                    break
            smoke.require(result["final"] is True and result["status"] == status
                          and type(result["action_count"]) is int and result["action_count"] == generated
                          and result["cleanup"]["status"] == "PASS", "wrong terminal status, action count or cleanup")
            case, = result["cases"]
            transition, = case["transitions"]
            probes = transition["probes"]
            smoke.require(case["status"] == transition["status"] == status and probes["before"] == [],
                          "wrong case status or an unexpected before probe")
            if generated:
                original, = plan["generate"]["matrix"]
                marker = project / RELATIVE_MARKER.format(group="enter_commit", route="enter")
                resolved_marker = os.path.realpath(marker) if isinstance(project, Path) else str(marker)
                action, = transition["actions"]
                smoke.require(case["id"] == "enter_commit.enter" and case["rendered_from"] == original
                              and result["generated_case_count"] == 1 and case["actions"] == [action]
                              and action["route"] == "wait" and action["status"] == "PASS" and action["idle_ms"] == WAIT_MS,
                              "generated case did not retain its original relative operand and action")
                expected = markers["target"]
                smoke.require([probe["name"] for probe in probes["after"]] == list(expected), "wrong after probes")
                for probe in probes["after"]:
                    key = probe["name"]
                    value = probe["value"]
                    smoke.require(probe["kind"] == "file.json" and probe["status"] == "PASS"
                                  and probe["jsonpath"] == f"$.{key}"
                                  and probe["evidence_ref"] == f"file:{marker.name}:$.{key}"
                                  and probe["resolved_path"] == resolved_marker
                                  and type(value) is type(expected[key]) and value == expected[key],
                                  f"{key} did not match the independently seeded CWD marker")
                smoke.require(expected["witness"] != markers["decoy"]["witness"], "project decoy is not distinct")
            else:
                probe, = probes["after"]
                smoke.require(case["id"] == "nonfile" and case["actions"] == transition["actions"] == []
                              and probe["kind"] == "file.json" and probe["status"] == "FAIL"
                              and smoke.same_path(probe["resolved_path"], project.parent / RELATIVE_NONFILE)
                              and probe["value"] is None and probe["missing_side"] == "file"
                              and probe["reason"] in {"path is not a file", "path is not a regular file or contains a reparse point"},
                              "CWD-relative nonfile was not refused without an action or payload")
        smoke.require(not calls, "unexpected public calls after the two relative results")
        smoke.require(reads == {"outside validate": [], "outside result": [], "validate": [], "result": ["target"]},
                      "validation or refusal touched a payload, or execution did not read only the CWD marker")
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        return [f"relative file.json: {error}"]
    return []


@contextmanager
def watch_relative_payloads(paths: dict[str, Path], observations: dict, *, clock_ns=None):
    with ExitStack() as stack:
        if os.name == "nt":
            from .native_windows_file_open_watch import FileOpenWatch

            now_ns = clock_ns or time.monotonic_ns

            watches = {name: stack.enter_context(FileOpenWatch(path)) for name, path in paths.items()}

            def poll() -> list[str]:
                for name, watch in watches.items():
                    if watch.broken():
                        observations.setdefault(name, now_ns())
                return sorted(observations)
        else:
            fds = {name: stack.enter_context(watch_file(path, observations.setdefault(name, {})))
                   for name, path in paths.items()}

            def poll() -> list[str]:
                for name, fd in fds.items():
                    read_receiver(fd, observations[name])
                return sorted(name for name, receiver in observations.items() if receiver_events(receiver))
        yield poll


@contextmanager
def watch_owned_settle_opens(paths: dict[str, Path], observations: dict):
    with ExitStack() as stack:
        fds = {phase: stack.enter_context(watch_file(path, observations.setdefault(phase, {}), mask=IN_OPEN))
               for phase, path in paths.items()}
        opened = set()

        def poll() -> list[str]:
            for phase, fd in fds.items():
                started = time.monotonic_ns()
                receiver = observations[phase]
                read_receiver(fd, receiver)
                read = receiver["reads"][-1]
                read["startedNs"] = started
                if receiver_events({"watch": receiver["watch"], "reads": [read]}, masks=frozenset({IN_OPEN})):
                    opened.add(phase)
            return sorted(opened)

        yield poll


async def exercise_relative_probe(peer: smoke.Peer, project: Path, evidence: Path, row: dict) -> None:
    evidence.mkdir()
    target = project / RELATIVE_MARKER.format(group="enter_commit", route="enter")
    paths = {"target": target, "decoy": project / target.relative_to(project.parent),
             "outside": project / RELATIVE_NONFILE}
    outside = project.parent / RELATIVE_NONFILE
    outside.mkdir()
    row["nonfile"] = {"path": str(outside), "isDirectory": outside.is_dir()}
    markers = {}
    for name, path in paths.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        archive = evidence / f"{name}.json"
        pair.save(archive, {"row_count": 1000, "witness": f"{name}-{uuid.uuid4().hex}"})
        shutil.copyfile(archive, path)
        markers[name] = json.loads(archive.read_bytes())
    row["paths"] = {name: str(path) for name, path in paths.items()}
    observations = row["fileObservations"] = {}
    reads = row["readsByStage"] = {}
    with watch_relative_payloads(paths, observations) as poll:
        async def monitor() -> None:
            while True:
                poll()
                await asyncio.sleep(0.02)

        watcher = asyncio.create_task(monitor())
        try:
            for prefix, plan in (("outside ", relative_nonfile_plan()), ("", relative_probe_plan(project))):
                pair.save(evidence / f"{prefix.replace(' ', '-')}plan.json", plan)
                args = {"plan": plan}
                await smoke.call(peer, smoke.VALIDATE, args)
                reads[f"{prefix}validate"] = poll()
                _, admitted, _ = await smoke.call(peer, smoke.RUN, args)
                if run_id := smoke.run_id_of(admitted):
                    await smoke.durable(peer, run_id, {})
                reads[f"{prefix}result"] = poll()
        finally:
            watcher.cancel()
            for outcome in await asyncio.gather(watcher, return_exceptions=True):
                if isinstance(outcome, Exception):
                    raise outcome
    row["errors"] = relative_probe_errors(peer.frames or [], project, markers, reads)


ROOT_TRACE_CLEANUP = "root-trace-cleanup"
ROOT_TRACE_REMOVE = "debug.tracepoint.remove"
ROOT_TRACE_REFUSAL = ("only plan cleanup with up to 16 debug.stop, process.registry.assert_empty, "
                      "fixture.restore or debug.trace_log.clear steps is supported")
SETTLE_JOURNEY = "settle-contract"
SETTLE_HIT_JOURNEY = "owned-settle-hit"
TRACEPOINT_SETTLE = "tracepoint-settle"
OWNED_TRACEPOINT_SETTLE = "owned-tracepoint-settle"
UNARMED_TRACEPOINT_ID = "unarmed-settle-witness"
TRACEPOINT_SETTLE_MS = 600
SETTLE_BUDGET_SECONDS = 5
OWNED_SETTLE_MS = 8000
OWNED_SETTLE_BUDGET_SECONDS = 10
SETTLE_EXPECTED = {
    TRACEPOINT_SETTLE: {"candidate": "NATIVE_RUNTIME_BLOCKED", "reference": "WHEEL_RUNTIME_BLOCKED"},
    OWNED_TRACEPOINT_SETTLE: {"candidate": "NATIVE_OWNED_TRACEPOINT_HIT"},
}


def settle_contract_plan(mode: str, paths: dict[str, Path], trace_id: str) -> dict:
    owned = mode == OWNED_TRACEPOINT_SETTLE
    transition = {
        "id": mode,
        "action": {"kind": "noop"},
        "settle": {"await_tracepoint_id": trace_id,
                   "tracepoint_timeout_ms": OWNED_SETTLE_MS if owned else TRACEPOINT_SETTLE_MS},
        "probes": [{"kind": "file.json", "phase": phase, "path": str(path), "jsonpath": "$.witness"}
                   for phase, path in paths.items()],
    }
    return {"schema": "netcoredbg.runtime_smoke.v2",
            "budgets": {"max_actions": 1,
                        "max_elapsed_seconds": OWNED_SETTLE_BUDGET_SECONDS if owned else SETTLE_BUDGET_SECONDS},
            "cases": [{"id": mode, "transitions": [transition]}]}


def verify_settle_contract(side: str, mode: str, plan: dict, row: dict, *, linux: bool = False) -> str:
    validation, admission = row["validation"], row["admission"]
    dispatch, finished = row["dispatchNs"], row["finishedNs"]
    first_open = row["firstOpenNs"]
    budget_ms = plan["budgets"]["max_elapsed_seconds"] * 1000
    smoke.require(row["validationReads"] == [], "validation opened a witness file")
    smoke.require(0 <= finished - dispatch < (budget_ms + 2000) * NS_PER_MS,
                  "no bounded MCP result")
    smoke.require(smoke.validation_error(validation, None) is None and
                  smoke.validation_error(admission.get("validation", {}), None) is None,
                  "valid plan was not accepted both at validation and admission")
    run_id, result = row["runId"], row["durableResult"]
    owned = mode == OWNED_TRACEPOINT_SETTLE
    status = "PASS" if owned else "BLOCKED"
    smoke.require(active_result(admission, run_id) and result.get("run_id") == run_id
                  and result.get("final") is True and result.get("stopped") is not True
                  and result.get("status") == status and type(result.get("action_count")) is int
                  and result["action_count"] == 1 and result["cleanup"]["status"] == "PASS",
                  "wrong original run, action count or cleanup")
    case, = result["cases"]
    transition, = case["transitions"]
    smoke.require(case["id"] == transition["id"] == mode and case["status"] == transition["status"] == status
                  and case["actions"] == transition["actions"], "wrong case, transition or action record")
    noop, = transition["actions"]
    declared = plan["cases"][0]["transitions"][0]
    expected = {"status": status, **declared["settle"]}
    if not owned:
        expected["reason"] = "settle condition not met"
        smoke.require(all(item["reason"] == expected["reason"] for item in (result, case, transition))
                      and all(item[phase] == {} for item in (case, transition) for phase in ("after", "diff"))
                      and transition["probes"]["after"] == [], "blocked settle exposed after evidence")
    smoke.require(noop["status"] == "PASS" and noop["route"] == "noop" and transition["settle"] == expected,
                  "the original noop and exact settle outcome were not retained")
    phases = {"before", "after"} if owned else {"before"}
    smoke.require(set(first_open) == phases, "wrong witness file opens")
    for marker in declared["probes"]:
        phase = marker["phase"]
        if phase not in phases:
            continue
        probe, = transition["probes"][phase]
        if owned and linux:
            receiver = row["fileObservations"][phase]
            opens = receiver_events(receiver, masks=frozenset({IN_OPEN}))
            smoke.require(opens and smoke.same_path(receiver["path"], marker["path"])
                          and dispatch <= opens[0][0] <= first_open[phase], "missing actual Linux file-open witness")
            if phase == "after":
                last_negative = row.get("lastNoOpenNs", {}).get(phase, -1)
                smoke.require(any(not read["bytes"] and last_negative <= read["startedNs"] <= read["atNs"] < opens[0][0]
                                  for read in receiver["reads"]), "missing original negative Linux file-open sample")
        smoke.require(dispatch <= first_open[phase] <= finished and probe["status"] == "PASS"
                      and probe["kind"] == "file.json" and probe["jsonpath"] == marker["jsonpath"]
                      and smoke.same_path(probe["resolved_path"], marker["path"])
                      and probe["value"] == row["witnesses"][phase]
                      and case[phase] == transition[phase] == {"file.json": probe["value"]},
                      "wrong witness path, value or file-open sequence")
    if owned:
        trace = row["trace"]
        hit, = trace["delta"]["entries"]
        hit_ns = int(hit["timestamp"] * 1_000_000_000)
        site_ns = trace["beforeHitSiteNs"]
        last_closed = row.get("lastNoOpenNs", {}).get("after", -1)
        # Round up the published timestamp before comparing it with the lower bound on the actual open.
        published_upper_ns = math.ceil(math.nextafter(hit["timestamp"], math.inf) * 1_000_000_000)
        smoke.require(trace["armed"]["id"] == hit["tracepoint_id"] == expected["await_tracepoint_id"]
                      and active_result(row["pending"], run_id)
                      and active_result(row["preHitPending"], run_id)
                      and first_open["before"] <= row["pendingNs"] <= row["releaseNs"]
                      <= row["continueNs"] <= site_ns <= hit_ns <= first_open["after"],
                      "after witness did not follow the exact owned hit")
        if not linux and (clock := row.get("kernelOpens")) is not None:
            declared_paths = [marker["path"] for marker in declared["probes"]]
            ready, result = clock["ready"], clock["result"]
            smoke.require(ready["kind"] == "ready" and ready["paths"] == declared_paths and
                          ready["frequency"] == result["frequency"] and
                          ready["qpc"] * 1_000_000_000 // ready["frequency"] <= dispatch,
                          "the Windows receiver was not armed for these exact files before the plan")
            intervals = {phase: (dispatch, first_open[phase]) for phase in ("before", "after")}
            observed = open_clock.calibrate_record(result, ready["pid"], ready["birth"], intervals)
            smoke.require(published_upper_ns < observed["after"],
                          "after witness event did not follow the exact owned hit")
        else:
            smoke.require(published_upper_ns < last_closed <= first_open["after"],
                          "after witness interval does not prove that it followed the exact owned hit")
        return "NATIVE_OWNED_TRACEPOINT_HIT"
    smoke.require(finished - first_open["before"] >= (TRACEPOINT_SETTLE_MS - 100) * NS_PER_MS,
                  "the receiver did not observe the bounded wait after the before-file open")
    return SETTLE_EXPECTED[TRACEPOINT_SETTLE][side]


async def exercise_settle_contract(peer: smoke.Peer, side: str, project: Path, evidence: Path, row: dict,
                                   mode: str, fixture: instrumentation.Journey | None = None,
                                   *, clock: tuple[Path, int, int] | None = None) -> None:
    evidence.mkdir()
    paths = {phase: project / f"{mode}-{phase}.json" for phase in ("before", "after")}
    witnesses = row["witnesses"] = {}
    for phase, path in paths.items():
        original = evidence / path.name
        witnesses[phase] = uuid.uuid4().hex
        pair.save(original, {"witness": witnesses[phase]})
        shutil.copyfile(original, path)
    trace_id = row["trace"]["armed"]["id"] if fixture is not None else UNARMED_TRACEPOINT_ID
    plan = settle_contract_plan(mode, paths, trace_id)
    pair.save(evidence / "plan.json", plan)
    args = {"plan": plan}
    first_open = row["firstOpenNs"] = {}
    last_closed = row["lastNoOpenNs"] = {}
    observations = row["fileObservations"] = {}
    linux = os.name != "nt"
    owned = mode == OWNED_TRACEPOINT_SETTLE
    # Stopwatch uses QPC; CPython 3.12 monotonic uses GetTickCount64 on Windows.
    now_ns = time.perf_counter_ns if owned and not linux else time.monotonic_ns
    witness = (watch_owned_settle_opens(paths, observations) if linux and owned
               else watch_relative_payloads(paths, observations, clock_ns=now_ns))
    async with AsyncExitStack() as setup:
        poll = setup.enter_context(witness)
        captured = await setup.enter_async_context(open_clock.watch_created_files(
            *clock, paths, evidence / "kernel-opens.stderr")) if clock is not None else None

        def sample() -> list[str]:
            checked = now_ns()
            opened = poll()
            observed = now_ns()
            for phase in paths:
                if phase in opened:
                    first_open.setdefault(phase, observed)
                else:
                    last_closed[phase] = checked
            return opened

        async def monitor() -> None:
            while True:
                sample()
                await asyncio.sleep(0.005)

        watcher = asyncio.create_task(monitor())
        try:
            row["validateRequestId"], row["validation"], _ = await smoke.call(peer, smoke.VALIDATE, args)
            row["validationReads"] = sample()
            row["dispatchNs"] = now_ns()
            async with asyncio.timeout(plan["budgets"]["max_elapsed_seconds"] + 2):
                row["runRequestId"], row["admission"], _ = await smoke.call(peer, smoke.RUN, args)
                run_id = smoke.run_id_of(row["admission"])
                smoke.require(run_id is not None, "settle plan was refused before run creation")
                row["runId"] = run_id
                if fixture is not None:
                    while "before" not in sample():
                        await asyncio.sleep(0.005)
                    row["pendingRequestId"], row["pending"], _ = await smoke.call(
                        peer, smoke.RESULT, {"run_id": run_id}
                    )
                    row["pendingNs"] = now_ns()
                    trace = row["trace"]
                    trace["beforeRelease"] = await fixture.call("get_trace_delta", cursor=trace["cursor"])
                    smoke.require(active_result(row["pending"], run_id) and sample() == ["before"]
                                  and trace["beforeRelease"]["entries"] == []
                                  and trace["beforeRelease"]["stale"] is False
                                  and fixture.rows() == trace["ready"],
                                  "run or fixture advanced before the owned hit was released")
                    row["releaseNs"] = now_ns()
                    fixture.release("first")
                    function_line = trace["functionLine"]
                    await fixture.stop_at("first", "before-function", fixture.source,
                                          (function_line - 1, function_line), "FunctionSite")
                    trace["preHitStop"] = fixture.stops[-1]
                    row["preHitRequestId"], row["preHitPending"], _ = await smoke.call(
                        peer, smoke.RESULT, {"run_id": run_id}
                    )
                    trace["preHitDelta"] = await fixture.call("get_trace_delta", cursor=trace["cursor"])
                    smoke.require(active_result(row["preHitPending"], run_id) and sample() == ["before"]
                                  and trace["preHitDelta"]["entries"] == []
                                  and trace["preHitDelta"]["stale"] is False,
                                  "releasing the fixture satisfied settle before it reached the tracepoint")
                    trace["preHitRemoval"] = await fixture.call("remove_function_breakpoint",
                                                               function_name=trace["preHitBreakpoint"]["function"])
                    smoke.require(trace["preHitRemoval"]["removed"] is True,
                                  "the pre-hit function breakpoint was not retired before trace classification")
                    row["continueNs"] = now_ns()
                    rows = await fixture.continue_to("first", "before-checkpoint", fixture.source,
                                                     trace["checkpoint"], "RunPass")
                    trace["delta"] = await fixture.call("get_trace_delta", cursor=trace["cursor"])
                    smoke.require(trace["delta"]["stale"] is False and trace["delta"]["truncated"] is False,
                                  "the original trace cursor lost its evidence")
                    (site,) = [entry for entry in rows if entry["site"] == "before-group-point"]
                    trace["beforeHitSiteNs"] = site["monotonicNs"]
                    instrumentation.check_entries(trace["delta"]["entries"], trace_id, fixture.source,
                                                  trace["line"], "sum", [site["value"]])
                    trace["stop"] = fixture.stops[-1]
                await smoke.durable(peer, run_id, row)
            sample()
            row["finishedNs"] = now_ns()
            row["externalMs"] = (row["finishedNs"] - row["dispatchNs"]) / NS_PER_MS
            if captured is not None:
                ready, finish = captured
                row["kernelOpens"] = {"ready": ready, "result": await finish()}
        finally:
            watcher.cancel()
            for outcome in await asyncio.gather(watcher, return_exceptions=True):
                if isinstance(outcome, Exception):
                    raise outcome
    row["verdict"] = verify_settle_contract(side, mode, plan, row, linux=linux)


class SettleTraceWire:
    def __init__(self, peer: smoke.Peer) -> None:
        self.peer = peer

    async def tool(self, _label, name, /, **arguments):
        _, _, envelope = await smoke.call(self.peer, name, arguments)
        return envelope


def settle_process_family(owned: smoke.Owned, server_pid: int, *, wheel_launcher: bool = False) -> Family:
    if os.name != "nt":
        return Family(owner=server_pid)
    owned.capture()
    conhost = Path(os.environ["SystemRoot"]) / "System32" / "conhost.exe"
    helpers = {pid: birth for (pid, birth), row in owned.rows.items()
               if (row["parent"][0] == server_pid and smoke.same_path(row["executable"], conhost))
               or (wheel_launcher and row["role"] == "descendant"
                   and (Path(row["executable"]).name.casefold() == "python.exe"
                        or smoke.same_path(row["executable"], conhost)))}
    lineage = platform_lineage()

    def fixture_children(pid):
        for child in lineage(pid):
            if child in helpers and owned.live((child, helpers[child])) is not None:
                continue
            yield child

    return Family(owner=server_pid, lineage=fixture_children)


async def exercise_owned_tracepoint_settle(peer: smoke.Peer, project: Path, evidence: Path,
                                          row: dict, program: Path, owned: smoke.Owned, server_pid: int,
                                          *, windows_clock: Path | None = None) -> None:
    source = project / instrumentation.FIXTURE / "Program.cs"
    fixture = instrumentation.Journey(SettleTraceWire(peer), project, program, source,
                                      settle_process_family(owned, server_pid), "candidate")
    checkpoint = instrumentation.marker(source, "CHECKPOINT")
    line = instrumentation.marker(source, "GROUP_POINT")
    function = f"{instrumentation.FIXTURE}.Program.FunctionSite"
    trace = row["trace"] = {"checkpoint": checkpoint, "line": line,
                            "functionLine": instrumentation.marker(source, "FUNCTION")}
    try:
        trace["preHitBreakpoint"] = await fixture.call("add_function_breakpoint", function_name=function,
                                                       condition=None)
        smoke.require(trace["preHitBreakpoint"]["function"] == function,
                      "could not arm the existing pre-hit function stop")
        point = trace["breakpoint"] = await fixture.call("add_breakpoint", file=str(source), line=checkpoint)
        smoke.require(point["line"] == checkpoint and smoke.same_path(point["file"], source),
                      "the fixture checkpoint was not accepted at the requested source")
        await fixture.start()
        trace["ready"] = fixture.rows()
        trace["target"] = fixture.generations[-1][0]
        trace["readyNs"] = time.monotonic_ns()
        armed = trace["armed"] = await fixture.call("add_tracepoint", file=str(source), line=line,
                                                    expression="sum")
        trace_id = armed["id"]
        smoke.require(isinstance(trace_id, str) and bool(trace_id) and armed["breakpoint_verified"] is True
                      and armed["line"] == line and smoke.same_path(armed["file"], source),
                      "the explicit tracepoint did not bind to the original source")
        cursor = trace["cursor"] = (await fixture.call("mark_trace_cursor", tracepoint_id=trace_id))["cursor"]
        smoke.require(cursor["tracepoint_id"] == trace_id and cursor["buffer_size"] == 0,
                      "the cursor was not empty and bound to the armed ID")
        clock = None
        if windows_clock is not None:
            birth = open_clock.creation_filetime(server_pid)
            (server,) = (item for item in owned.observe() if item["role"] == "server" and item["pid"] == server_pid)
            smoke.require(abs((birth - 116444736000000000) / 10_000_000 - server["create_time"]) < .001,
                          "the clock observer did not resolve the owned server lifetime")
            clock = windows_clock, server_pid, birth
        await exercise_settle_contract(peer, "candidate", project, evidence, row, OWNED_TRACEPOINT_SETTLE,
                                       fixture, clock=clock)
        removed = trace["removal"] = await fixture.call("remove_tracepoint", tracepoint_id=trace_id)
        smoke.require(removed["removed"] == trace_id and type(removed["hit_count"]) is int
                      and removed["hit_count"] == 1,
                      "settle did not preserve the caller's tracepoint with exactly one hit")
        smoke.require((await fixture.call("remove_breakpoint", file=str(source), line=checkpoint))["removed"] is True,
                      "could not remove the caller's checkpoint before natural exit")
        trace["secondReleaseNs"] = time.monotonic_ns()
        fixture.release("second")
        await fixture.finish()
        trace["naturalExitObservedNs"] = time.monotonic_ns()
        trace["postExitState"] = await smoke.idle(peer)
        if trace["postExitState"]["state"] != "idle":
            trace["retirement"] = await fixture.call("stop_debug")
    finally:
        if fixture.generations:
            evidence.mkdir(exist_ok=True)
            _, journal = fixture.generations[-1]
            shutil.copyfile(journal, evidence / journal.name)
            for release in journal.parent.glob(f"{journal.stem}.*.release"):
                shutil.copyfile(release, evidence / release.name)


def root_trace_cleanup_refused(row: dict, side: str) -> bool:
    return side == "candidate" and all(
        reply.get("status") == "BLOCKED" and reply.get("can_run") is False
        and reply.get("reason") == ROOT_TRACE_REFUSAL and no_run(reply) and not reply.get("cases")
        for reply in (row["validation"], row["admission"])
    )


def root_trace_cleanup_error(row: dict, trace_id: str) -> str | None:
    validation, admission = row["validation"], row["admission"]
    if row["afterValidation"] != row["beforeValidation"]:
        return "validation changed live trace evidence"
    validation_error = smoke.validation_error(validation, None)
    if validation_error:
        return validation_error
    if (not row.get("runId") or row["runId"] != smoke.run_id_of(admission)
            or smoke.validation_error(admission.get("validation", {}), None)):
        return "run_plan did not admit the original plan"
    result = row["durableResult"]
    if (result.get("run_id") != row["runId"] or result.get("final") is not True
            or result.get("stopped") is True or result.get("status") != "PASS"
            or type(result.get("action_count")) is not int or result["action_count"] != 1):
        return "the original durable run did not complete one action"
    try:
        (case,) = result["cases"]
        (transition,) = case["transitions"]
        (action,) = transition["actions"]
        if (case["id"] != ROOT_TRACE_CLEANUP or transition["id"] != ROOT_TRACE_CLEANUP
                or case["status"] != "PASS" or transition["status"] != "PASS"
                or case["actions"] != [action]
                or action["route"] != "noop" or action["status"] != "PASS"):
            return "the result did not retain the single noop"
        cleanup = result["cleanup"]
        if (cleanup["status"] != "PASS"
                or cleanup["attempted"] != [f"{ROOT_TRACE_REMOVE}:{trace_id}"]
                or cleanup["failures"] != [] or type(cleanup["tracepoints_removed"]) is not int
                or cleanup["tracepoints_removed"] != 1):
            return "cleanup did not confirm exactly one removal of the submitted ID"
    except (KeyError, TypeError, ValueError):
        return "the result did not retain a complete case and cleanup receipt"
    return None


async def exercise_root_trace_cleanup(
    peer: smoke.Peer, side: str, project: Path, evidence: Path, row: dict,
    program: Path, owned: smoke.Owned, server_pid: int,
) -> None:
    evidence.mkdir()
    source = project / instrumentation.FIXTURE / "Program.cs"
    family = settle_process_family(owned, server_pid, wheel_launcher=side == "reference")
    row["serverProcesses"] = owned.observe()
    fixture = instrumentation.Journey(SettleTraceWire(peer), project, program, source, family, side)
    checkpoint = instrumentation.marker(source, "CHECKPOINT")
    sites = {"remove": (instrumentation.marker(source, "GROUP_POINT"), "sum"),
             "caller": (instrumentation.marker(source, "TRACE"), "counter")}
    trace = row["trace"] = {"checkpoint": checkpoint, "armed": {}, "stops": fixture.stops}

    async def delta(label):
        observed = await fixture.call("get_trace_delta", label, cursor=trace["cursor"])
        smoke.require(observed.get("stale") is False and observed.get("truncated") is False,
                      f"{label}: trace evidence was lost")
        return observed

    def verify_hits(observed, journal, phases):
        entries = observed["entries"]
        smoke.require(all(item["tracepoint_id"] in ids.values() for item in entries),
                      "an unexpected owner produced a trace evaluation")
        for role, (line, expression) in sites.items():
            ident = ids[role]
            expected = []
            for phase in phases[role]:
                if role == "remove":
                    (hit,) = [item for item in journal if item["phase"] == phase
                              and item["site"] == "before-group-point"]
                    expected.append(hit["value"])
                else:
                    expected.extend(instrumentation.trace_values(journal, phase, group_trace=False))
            hits = [item for item in entries if item["tracepoint_id"] == ident]
            instrumentation.check_entries(hits, ident, source, line, expression, expected)

    try:
        point = trace["breakpoint"] = await fixture.call(
            "add_breakpoint", file=str(source), line=checkpoint
        )
        smoke.require(point["line"] == checkpoint and smoke.same_path(point["file"], source),
                      "could not set the caller's source checkpoint")
        await fixture.start()
        trace["target"], _ = fixture.generations[-1]
        trace["initialProcesses"] = owned.observe()
        trace["ready"] = fixture.rows()
        ids = {}
        for role, (line, expression) in sites.items():
            armed = trace["armed"][role] = await fixture.call(
                "add_tracepoint", role, file=str(source), line=line, expression=expression
            )
            ident = armed.get("id")
            smoke.require(isinstance(ident, str) and bool(ident) and ident not in ids.values()
                          and armed.get("breakpoint_verified") is True and armed.get("line") == line
                          and smoke.same_path(armed["file"], source), f"could not arm {role}")
            ids[role] = ident
        trace["cursor"] = (await fixture.call("mark_trace_cursor"))["cursor"]
        smoke.require(trace["cursor"].get("buffer_size") == 0, "initial trace cursor was not empty")
        row["beforeValidation"] = (await delta("before-validation"))["entries"]
        smoke.require(row["beforeValidation"] == [], "held fixture recorded a premature trace hit")
        plan = {"schema": "netcoredbg.runtime_smoke.v2",
                "cases": [{"id": ROOT_TRACE_CLEANUP, "transitions": [
                    {"id": ROOT_TRACE_CLEANUP, "action": {"kind": "noop"}}]}],
                "cleanup": {"steps": [{"kind": ROOT_TRACE_REMOVE, "id": ids["remove"]}]}}
        pair.save(evidence / "plan.json", plan)
        args = {"plan": plan}
        row["validateRequestId"], row["validation"], _ = await smoke.call(
            peer, smoke.VALIDATE, args
        )
        row["afterValidation"] = (await delta("after-validation"))["entries"]
        smoke.require(
            no_run(row["validation"]) and row["afterValidation"] == row["beforeValidation"]
            and fixture.rows() == trace["ready"], "validation affected the live fixture or trace"
        )
        fixture.release("first")
        first = await fixture.stop_at(
            "first", "before-checkpoint", source, checkpoint, "RunPass"
        )
        trace["firstPass"] = await delta("first-pass-after-validation")
        verify_hits(trace["firstPass"], first, dict.fromkeys(sites, ("first",)))

        row["runRequestId"], row["admission"], _ = await smoke.call(peer, smoke.RUN, args)
        row["runId"] = smoke.run_id_of(row["admission"])
        if row["runId"]:
            await smoke.durable(peer, row["runId"], row)
        refused = root_trace_cleanup_refused(row, side)
        receipt_error = (ROOT_TRACE_REFUSAL if refused else
                         root_trace_cleanup_error(row, ids["remove"]))
        row["afterRun"] = await delta("after-run")
        smoke.require(row["afterRun"] == trace["firstPass"] and fixture.rows() == first,
                      "the plan rewrote prior trace evidence or advanced the fixture")
        await asyncio.sleep(0.11)
        fixture.release("second")
        second = await fixture.continue_to(
            "second", "before-checkpoint", source, checkpoint, "RunPass"
        )
        assert second is not None
        trace["secondPass"] = await delta("second-pass")
        previous = trace["firstPass"]["entries"]
        smoke.require(trace["secondPass"]["entries"][:len(previous)] == previous,
                      "running the second pass changed previously observed trace history")
        phases = {"remove": ("first", "second") if refused else ("first",),
                  "caller": ("first", "second")}
        verify_hits(trace["secondPass"], second, phases)
        await fixture.finish()
        trace["postExitState"] = await smoke.idle(peer)
        if trace["postExitState"]["state"] != "idle":
            trace["retirement"] = await fixture.call("stop_debug")
        row["observedRefusal"] = refused
        if receipt_error:
            row["errors"].append(receipt_error)
    finally:
        if fixture.generations:
            _, journal = fixture.generations[-1]
            shutil.copyfile(journal, evidence / journal.name)
            for release in journal.parent.glob(f"{journal.stem}.*.release"):
                shutil.copyfile(release, evidence / release.name)


CASE_TRACE_CLEANUP = "case-trace-cleanup"
CASE_TRACE_WAIT_MS = 30_000
CASE_TRACE_VERDICT = "NATIVE_CASE_GUARD_RETIRED_OWN_POINT"
NATIVE_ONLY = (SETTLE_HIT_JOURNEY, CASE_TRACE_CLEANUP)


def case_trace_plan(source: Path, line: int, marker: Path) -> dict:
    return {
        "schema": "netcoredbg.runtime_smoke.v2",
        "cases": [{
            "id": CASE_TRACE_CLEANUP,
            "transitions": [{
                "action": {"kind": "wait", "idle_ms": CASE_TRACE_WAIT_MS},
                "probes": [{
                    "kind": "oracle_pack", "phase": "before", "id": "owned-trace",
                    "schema": "netcoredbg.runtime_smoke.diagnostics.v1", "status": "PASS",
                    "checks": [], "limits": {"max_text_length": 240, "max_list_items": 8,
                                               "max_json_bytes": 32_768},
                    "sources": [{"id": "trace", "probe": {"kind": "debug.tracepoint",
                                                          "file": str(source), "line": line,
                                                          "expression": "sum"}}],
                }, {"kind": "file.json", "phase": "before", "path": str(marker),
                    "jsonpath": "$.witness"}],
            }],
            "cleanup": [{"kind": "debug.tracepoint.remove", "file": str(source), "line": line}],
        }],
    }


def verify_case_trace_stop(row: dict, run_id: str) -> None:
    smoke.require(active_result(row["pending"], run_id) and row["dispatchNs"] <= row["armNs"]
                  <= row["releaseNs"] <= row["hitObservedNs"] <= row["stopNs"]
                  < row["dispatchNs"] + CASE_TRACE_WAIT_MS * NS_PER_MS,
                  "the original run was not stopped while pending after the witnessed hit")
    result = row["durableResult"]
    cleanup = result.get("cleanup", {})
    removed = cleanup.get("tracepoints_removed")
    attempt = f"case:{CASE_TRACE_CLEANUP}:debug.tracepoint.remove:"
    smoke.require(stopped_result(row["stop"], run_id) and stopped_result(result, run_id)
                  and cleanup == row["stop"]["cleanup"] and type(removed) is int and removed == 1
                  and cleanup.get("attempted") == [attempt],
                  "the original stop and durable result did not retain one confirmed case cleanup")


def verify_case_trace_pass(entries: list[dict], journal: list[dict], phase: str, source: Path,
                           caller_id: str, caller_line: int, guard_line: int) -> str | None:
    caller, guarded = entries[:3], entries[3:]
    instrumentation.check_entries(caller, caller_id, source, caller_line, "counter",
                                  instrumentation.trace_values(journal, phase, group_trace=False))
    if phase == "second":
        smoke.require(not guarded, "the retired case tracepoint still evaluated on the second pass")
        return None
    (hit,) = guarded
    guard_id = hit.get("tracepoint_id")
    if not isinstance(guard_id, str) or not guard_id or guard_id == caller_id:
        raise ValueError("the case did not produce its own tracepoint hit")
    (site,) = [item for item in journal
               if (item["phase"], item["site"]) == (phase, "before-group-point")]
    instrumentation.check_entries(guarded, guard_id, source, guard_line, "sum", [site["value"]])
    return guard_id


async def exercise_case_trace_cleanup(peer: smoke.Peer, project: Path, evidence: Path, row: dict,
                                      program: Path, owned: smoke.Owned, server_pid: int) -> None:
    evidence.mkdir()
    source = project / instrumentation.FIXTURE / "Program.cs"
    fixture = instrumentation.Journey(SettleTraceWire(peer), project, program, source,
                                      settle_process_family(owned, server_pid), "candidate")
    checkpoint = instrumentation.marker(source, "CHECKPOINT")
    guard_line = instrumentation.marker(source, "GROUP_POINT")
    caller_line = instrumentation.marker(source, "TRACE")
    trace = row["trace"] = {"stops": fixture.stops, "checkpoint": checkpoint,
                            "guardLine": guard_line, "callerLine": caller_line}
    marker = project / "case-trace-arm.json"
    pair.save(marker, {"witness": fixture.nonce})
    shutil.copyfile(marker, evidence / marker.name)
    plan = case_trace_plan(source, guard_line, marker)
    pair.save(evidence / "plan.json", plan)

    async def delta(label):
        observed = await fixture.call("get_trace_delta", label, cursor=trace["cursor"])
        smoke.require(observed.get("stale") is False and observed.get("truncated") is False,
                      f"{label}: the original cursor lost trace entries")
        return observed["entries"]

    try:
        point = trace["breakpoint"] = await fixture.call(
            "add_breakpoint", file=str(source), line=checkpoint
        )
        smoke.require(point["line"] == checkpoint and smoke.same_path(point["file"], source),
                      "could not set the caller's source checkpoint")
        await fixture.start()
        trace["target"], _ = fixture.generations[-1]
        trace["ready"] = fixture.rows()
        caller = trace["caller"] = await fixture.call("add_tracepoint", file=str(source),
                                                     line=caller_line, expression="counter")
        caller_id = caller["id"]
        smoke.require(isinstance(caller_id, str) and bool(caller_id)
                      and caller["breakpoint_verified"] is True and caller["line"] == caller_line
                      and smoke.same_path(caller["file"], source),
                      "the caller's tracepoint was not verified at the original source site")
        trace["cursor"] = (await fixture.call("mark_trace_cursor"))["cursor"]
        smoke.require(trace["cursor"].get("buffer_size") == 0, "the initial cursor was not empty")
        args = {"plan": plan}
        observations = row["fileObservations"] = {}
        with watch_relative_payloads({"before": marker}, observations) as poll:
            row["validateRequestId"], validation, _ = await smoke.call(peer, smoke.VALIDATE, args)
            smoke.require(smoke.validation_error(validation, None) is None and no_run(validation)
                          and not poll(), "validation opened the arm witness or failed admission")

            async def await_arm():
                async with asyncio.timeout(8):
                    while not poll():
                        await asyncio.sleep(0.005)
                return time.monotonic_ns()

            arm = asyncio.create_task(await_arm())
            try:
                row["dispatchNs"] = time.monotonic_ns()
                row["runRequestId"], admission, _ = await smoke.call(peer, smoke.RUN, args)
                run_id = row["runId"] = smoke.run_id_of(admission)
                if run_id is None or not active_result(admission, run_id):
                    raise ValueError("the original case plan was not admitted active")
                row["armNs"] = await arm
            finally:
                arm.cancel()
                await asyncio.gather(arm, return_exceptions=True)
        smoke.require(not await delta("before-first-release") and fixture.rows() == trace["ready"],
                      "the fixture advanced before its first release")
        row["releaseNs"] = time.monotonic_ns()
        fixture.release("first")
        first = await fixture.stop_at("first", "before-checkpoint", source, checkpoint, "RunPass")
        first_hits = trace["firstPass"] = await delta("first-pass-before-stop")
        trace["guardId"] = verify_case_trace_pass(first_hits, first, "first", source,
                                                  caller_id, caller_line, guard_line)
        row["hitObservedNs"] = time.monotonic_ns()
        _, row["pending"], _ = await smoke.call(peer, smoke.RESULT, {"run_id": run_id})
        row["stopNs"] = time.monotonic_ns()
        smoke.require(active_result(row["pending"], run_id)
                      and row["stopNs"] < row["dispatchNs"] + CASE_TRACE_WAIT_MS * NS_PER_MS,
                      "the wait ended before the single public stop")
        row["stopRequestId"], row["stop"], _ = await smoke.call(peer, STOP, {"run_id": run_id})
        await smoke.durable(peer, run_id, row)
        verify_case_trace_stop(row, run_id)
        smoke.require(await delta("after-stop") == first_hits and fixture.rows() == first,
                      "case cleanup rewrote the trace history or advanced the stopped fixture")
        await asyncio.sleep(0.11)
        fixture.release("second")
        second = await fixture.continue_to(
            "second", "before-checkpoint", source, checkpoint, "RunPass"
        )
        assert second is not None
        second_hits = trace["secondPass"] = await delta("second-pass-after-stop")
        smoke.require(second_hits[:len(first_hits)] == first_hits, "first-pass entries changed")
        verify_case_trace_pass(second_hits[len(first_hits):], second, "second", source,
                               caller_id, caller_line, guard_line)
        await fixture.finish()
        trace["naturalExitObservedNs"] = time.monotonic_ns()
        trace["postExitState"] = await smoke.idle(peer)
        if trace["postExitState"]["state"] != "idle":
            trace["retirement"] = await fixture.call("stop_debug")
        row["verdict"] = CASE_TRACE_VERDICT
    finally:
        if fixture.generations:
            _, journal = fixture.generations[-1]
            shutil.copyfile(journal, evidence / journal.name)
            for release in journal.parent.glob(f"{journal.stem}.*.release"):
                shutil.copyfile(release, evidence / release.name)


PLAN_SOURCE_RETENTION = "plan-source-retention"
PROBE_PROFILES = "probe-profiles"
PROBE_GUARD = "probe-guard"


def require_retained_plan_file(result: dict, run_id: str, marker: Path, value: str) -> None:
    smoke.require(result["final"] is True and result["run_id"] == run_id
                  and result["status"] == result["cleanup"]["status"] == "PASS",
                  "the admitted plan did not retain a clean original result")
    (case,) = result["cases"]
    (transition,) = case["transitions"]
    (probe,) = transition["probes"]["after"]
    smoke.require(probe["kind"] == "file.json" and probe["status"] == "PASS"
                  and probe["jsonpath"] == smoke.EXPRESSION and probe["value"] == value
                  and smoke.same_path(probe["resolved_path"], marker),
                  "the admitted plan did not read its independently seeded payload")


async def exercise_plan_source_retention(peer: smoke.Peer, project: Path, evidence: Path, row: dict) -> None:
    evidence.mkdir()
    paths = {name: project / f"{name}.json" for name in ("before", "original", "replacement")}
    values = {name: uuid.uuid4().hex for name in paths}
    for name, path in paths.items():
        pair.save(evidence / path.name, {"run_id": values[name]})
        shutil.copyfile(evidence / path.name, path)
    declared = make_cancel_plan(paths["before"], paths["original"])
    replacement = make_recovery_plan(paths["replacement"])
    decl, alternate = evidence / "admitted-plan.json", evidence / "replacement-plan.json"
    pair.save(decl, declared)
    pair.save(alternate, replacement)
    submitted, staged = project / "import.json", project / "replacement-plan.json"
    shutil.copyfile(decl, submitted)
    shutil.copyfile(alternate, staged)
    row["planPath"] = str(submitted)
    arguments = {"plan_path": str(submitted)}
    source = smoke.plan_source(submitted, "json")
    observations = row["fileObservations"] = {}
    with watch_relative_payloads(paths, observations) as poll:
        async def monitor():
            while True:
                poll()
                await asyncio.sleep(0.01)

        observer = asyncio.create_task(monitor())
        try:
            row["validateRequestId"], validation, _ = await smoke.call(peer, smoke.VALIDATE, arguments)
            smoke.require(not smoke.validation_error(validation, source) and not poll(),
                          "validation opened a plan payload or did not return file provenance")
            row["dispatchNs"] = time.monotonic_ns()
            row["runRequestId"], admission, _ = await smoke.call(peer, smoke.RUN, arguments)
            run_id = row["runId"] = smoke.run_id_of(admission)
            if run_id is None or not active_result(admission, run_id) or smoke.validation_error(admission["validation"], source):
                raise ValueError("the original file plan was not admitted")
            async with asyncio.timeout(4):
                while "before" not in poll():
                    await asyncio.sleep(0.01)
            row["pendingRequestId"], pending, _ = await smoke.call(peer, smoke.RESULT, {"run_id": run_id})
            smoke.require(active_result(pending, run_id) and poll() == ["before"],
                          "the original run was not held before its after probe")
            os.replace(staged, submitted)
            row["replacedNs"] = time.monotonic_ns()
            smoke.require(row["replacedNs"] < row["dispatchNs"] + CANCEL_WAIT_MS * NS_PER_MS
                          and submitted.read_bytes() == alternate.read_bytes(),
                          "the replacement was not published while the original plan was running")
            result = await smoke.durable(peer, run_id, row)
            require_retained_plan_file(result, run_id, paths["original"], values["original"])
            smoke.require(poll() == ["before", "original"], "the in-flight run opened the replacement payload")
            row["originalOpens"] = poll()
            row["replacementRequestId"], alternate_admission, _ = await smoke.call(peer, smoke.RUN, arguments)
            alternate_id = smoke.run_id_of(alternate_admission)
            if alternate_id is None or alternate_id == run_id or smoke.validation_error(alternate_admission["validation"], source):
                raise ValueError("a distinct call did not admit the replacement plan at the original path")
            replacement_row = row["replacement"] = {}
            result = await smoke.durable(peer, alternate_id, replacement_row)
            require_retained_plan_file(result, alternate_id, paths["replacement"], values["replacement"])
            row["replacementOpens"] = poll()
            smoke.require(row["replacementOpens"] == ["before", "original", "replacement"],
                          "the subsequent run did not observe the replacement payload")
        finally:
            observer.cancel()
            (outcome,) = await asyncio.gather(observer, return_exceptions=True)
            if isinstance(outcome, Exception):
                raise outcome
    row["errors"] = []


async def observe(side: str, executable: Path, adapter: Path, project_root: Path, evidence: Path,
                  journey: str = "matrix", program: Path | None = None,
                  *, guard_stock: tuple[str, Path | None] | None = None, windows_clock: Path | None = None) -> dict:
    project = project_root / "project"
    project.mkdir(parents=True, exist_ok=program is not None)
    evidence.mkdir()
    record = {"rows": {}, "cleanup": {}, "issues": []}
    frames = []
    stock_observer = None
    try:
        env = pair.environment(project_root, executable, adapter)
        if guard_stock is not None:
            from .native_smoke_guard_stock import Observer

            stock_observer = Observer(project_root, adapter, *guard_stock, side=side)
            env.update(stock_observer.environment())
        command = [str(executable)]
        if side == "candidate":
            directories = pair.require_no_python(env)
            lookups = {name: shutil.which(name, path=env["PATH"]) for name in sorted(pair.PYTHON_NAMES)}
            smoke.require(not any(lookups.values()), "a Python entry is discoverable on candidate PATH")
            record["pythonPathProbe"] = {"directories": directories, "lookups": lookups}
            command.append("--legacy-compat")
        command += ["--project", str(project)]
        record.update(command=command, cwd=str(project_root), project=str(project))
        owned = smoke.Owned(executable, adapter, program or project / "unused-debuggee.dll")
        if stock_observer is not None:
            stock_observer.owned = owned
        with (evidence / "stderr.txt").open("xb") as stderr:
            process = await asyncio.create_subprocess_exec(
                *command, cwd=project_root, env=env, stdin=-1, stdout=-1, stderr=stderr,
                limit=4 * 1024 * 1024, **smoke.spawn_options(),
            )
            sampler = None
            try:
                owned.bind(process.pid)
                if side == "candidate":
                    (server,) = owned.rows.values()
                    smoke.require(smoke.same_path(server["executable"], executable), "wrong candidate PID")
                sampler = asyncio.create_task(smoke.sample(owned))
                peer = (CancelPeer if journey == "cancel" else smoke.Peer)(process, project)
                frames = peer.frames
                async with asyncio.timeout(60):
                    init = await peer.initialize()
                    smoke.require(init.get("protocolVersion") == smoke.PROTOCOL, "protocol negotiation failed")
                    tools = await peer.load_tools()
                    required = {smoke.VALIDATE, smoke.RUN, smoke.RESULT, smoke.STATE}
                    if journey in ("matrix", "headless-input-policy"):
                        required.add(DIRECT)
                    elif journey == "cancel":
                        required = {smoke.RUN, smoke.RESULT, STOP, smoke.STATE}
                    smoke.require(required <= set(tools), "peer did not advertise the requested public tools")
                    record["before"] = await smoke.idle(peer)
                    if journey == "phases":
                        row = record["rows"][journey] = {}
                        await exercise_phases(peer, project, evidence / journey, row)
                    elif journey == "cancel":
                        row = record["rows"][journey] = {}
                        if os.name == "nt":
                            await exercise_windows_cancel(peer, project, evidence / journey, row)
                        else:
                            await exercise_cancel(peer, owned, project, evidence / journey, row, candidate=side == "candidate")
                    elif journey == "transitions":
                        for mode in ORDERED_SCENARIOS:
                            row = record["rows"][mode] = {}
                            await exercise_ordered(peer, project, evidence / mode, row, mode)
                    elif journey in ("headless-input-policy", "no-operator-confidence"):
                        row = record["rows"][journey] = {}
                        if journey == "headless-input-policy":
                            await exercise_headless_input_policy(peer, project, evidence / journey, row)
                        else:
                            await exercise_no_operator_confidence(peer, project, evidence / journey, row)
                    elif journey == "action-threshold":
                        row = record["rows"][journey] = {}
                        await exercise_action_threshold(peer, project, evidence / journey, row)
                    elif journey == "relative-probe":
                        row = record["rows"][journey] = {}
                        await exercise_relative_probe(peer, project, evidence / journey, row)
                    elif journey == PLAN_SOURCE_RETENTION:
                        row = record["rows"][journey] = {}
                        await exercise_plan_source_retention(peer, project, evidence / journey, row)
                    elif journey in (PROBE_PROFILES, PROBE_GUARD):
                        from . import native_smoke_probe_profiles as profiles

                        row = record["rows"][journey] = {}
                        if journey == PROBE_PROFILES:
                            await profiles.exercise_data_profiles(peer, owned, project, evidence / journey, row)
                        else:
                            if program is None:
                                raise ValueError("missing stock trace fixture for the probe wrapper")
                            source = project / instrumentation.FIXTURE / "Program.cs"
                            await profiles.exercise_tracepoint_guard(
                                peer, settle_process_family(owned, process.pid, wheel_launcher=side == "reference"),
                                project, evidence / journey, program, source, side, row, stock=stock_observer,
                            )
                    elif journey in (SETTLE_JOURNEY, SETTLE_HIT_JOURNEY):
                        for mode, expected in settle_expectations(journey).items():
                            if side not in expected:
                                continue
                            row = record["rows"][mode] = {"errors": []}
                            try:
                                if mode == TRACEPOINT_SETTLE:
                                    await exercise_settle_contract(peer, side, project, evidence / mode, row, mode)
                                    row["processes"] = owned.observe()
                                    smoke.require(not {"debugger", "debuggee"}.intersection(
                                        item["role"] for item in row["processes"]
                                    ), "the unarmed plan started a debugger or debuggee")
                                else:
                                    smoke.require(program is not None, "missing gated fixture build")
                                    await exercise_owned_tracepoint_settle(peer, project, evidence / mode, row,
                                                                          program, owned, process.pid,
                                                                          windows_clock=windows_clock)
                                    smoke.require(row["runId"] != record["rows"].get(TRACEPOINT_SETTLE, {}).get("runId"),
                                                  "the owned condition reused the unarmed run identity")
                            except (KeyError, TypeError, ValueError, AttributeError, OSError, RuntimeError,
                                    psutil.Error) as error:
                                row["errors"].append(f"{type(error).__name__}: {error}")
                    elif journey in (ROOT_TRACE_CLEANUP, CASE_TRACE_CLEANUP):
                        row = record["rows"][journey] = {"errors": []}
                        try:
                            if program is None:
                                raise RuntimeError("missing owned trace fixture build")
                            if journey == CASE_TRACE_CLEANUP:
                                await exercise_case_trace_cleanup(
                                    peer, project, evidence / journey, row,
                                    program, owned, process.pid
                                )
                            else:
                                await exercise_root_trace_cleanup(peer, side, project, evidence / journey, row,
                                                                  program, owned, process.pid)
                        except (KeyError, TypeError, ValueError, AttributeError, OSError, RuntimeError,
                                psutil.Error) as error:
                            row["errors"].append(f"{type(error).__name__}: {error}")
                    elif journey == "file-oracle":
                        for mode in FILE_ORACLE_SCENARIOS:
                            row = record["rows"][mode] = {}
                            await exercise_file_oracle(peer, project, evidence / mode, row, mode)
                    else:
                        seen_run_ids: set[str] = set()
                        for scenario in SCENARIOS:
                            row = record["rows"][scenario.name] = {}
                            await exercise(peer, project, evidence / scenario.name, row, scenario, seen_run_ids)
                    record["after"] = await smoke.idle(peer)
                    smoke.require(not peer.late_replies, "uncorrelated late public replies")
            finally:
                try:
                    await smoke.close_peer(process, owned, record["cleanup"])
                finally:
                    if sampler is not None:
                        sampler.cancel()
                        await asyncio.gather(sampler, return_exceptions=True)
    except (OSError, ValueError, RuntimeError, psutil.Error) as error:
        record["issues"].append(f"{type(error).__name__}: {error}")
    finally:
        pair.save(evidence / "frames.json", frames)
        if stock_observer is not None:
            try:
                stock_observer.retain(evidence)
            except (OSError, ValueError) as error:
                record["issues"].append(f"{type(error).__name__}: {error}")
        cleanup = record["cleanup"]
        if (cleanup.get("exitCode") != 0 or cleanup.get("stdoutTail") != ""
                or cleanup.get("remaining") != 0 or cleanup.get("forced_terminations") != 0
                or cleanup.get("unowned_suspects") != 0 or not cleanup.get("lookalike_scan", {}).get("performed")):
            record["issues"].append("natural MCP EOF and owned process cleanup not confirmed")
        if program is None:
            if {"debugger", "debuggee"}.intersection(cleanup.get("roles", [])):
                record["issues"].append("adapter or debuggee activity was observed")
        else:
            debuggees = [[item["pid"], item["create_time"]] for item in cleanup.get("observed", [])
                         if item["role"] == "debuggee"]
            owned_row = (journey if journey in (ROOT_TRACE_CLEANUP, CASE_TRACE_CLEANUP)
                         else OWNED_TRACEPOINT_SETTLE)
            if journey == PROBE_GUARD:
                expected_target = record["rows"].get(PROBE_GUARD, {}).get("target")
            else:
                expected_target = record["rows"].get(owned_row, {}).get("trace", {}).get("target")
            if expected_target is None or debuggees != [list(expected_target)] or "debugger" not in cleanup.get("roles", []):
                record["issues"].append("the owned trace fixture process or its stock adapter was not confirmed")
        before, after = (record.get(key, {}).get("state") for key in ("before", "after"))
        terminal = ("idle", "exited", "terminated") if journey == CASE_TRACE_CLEANUP else ("idle",)
        if before != "idle" or after not in terminal:
            record["issues"].append("unexpected public debugger state before or after the journey")
        pair.save(evidence / "observations.json", record)
    return record


def settle_expectations(journey: str) -> dict:
    return {OWNED_TRACEPOINT_SETTLE: SETTLE_EXPECTED[OWNED_TRACEPOINT_SETTLE]} if journey == SETTLE_HIT_JOURNEY else SETTLE_EXPECTED


async def observe_pair(candidate: Path, reference: Path | None, adapter: Path, scratch: Path, archive: Path,
                       journey: str = "matrix", program: Path | None = None,
                       *, reference_program: Path | None = None) -> dict:
    return {side: await observe(side, cli, adapter, scratch / side, archive / side, journey,
                                program if side == "candidate" else reference_program)
            for side, cli in (("candidate", candidate), ("reference", reference)) if cli is not None}


def run(args: argparse.Namespace) -> int:
    checkout = Path(__file__).resolve().parent.parent
    smoke.require(os.environ.get("GITHUB_ACTIONS") == "true", "an isolated hosted GitHub Actions job is required")
    named_refusal = args.journey == named_monitor.REFUSAL_JOURNEY
    named = named_refusal or args.journey == named_monitor.JOURNEY
    native_only = named_refusal or args.journey in NATIVE_ONLY
    smoke.require(not named or args.platform == "windows-x64", "named monitor is a Windows x64 diagnostic")
    children = 1 if native_only else 3 if named else 2
    stamp = pair.admission("NCD-044", args.platform, checkout, args.source_sha, run_id=args.run_id,
                           attempt=args.attempt, owned_children=children)
    label = f"{named_monitor.LABEL}-refusal" if named_refusal else named_monitor.LABEL if named else LABEL
    scratch = pair.owned_scratch(label, args.platform, args.run_id, args.attempt)
    archive = pair.owned_evidence(label, args.platform, args.run_id, args.attempt)
    archive.mkdir()
    summary = {**stamp, "diagnostic": True, "productStatus": "NOT_QUALIFIED", "receipt": None, "passed": False}
    try:
        scratch.mkdir()
        try:
            package = pair.build(args.platform, checkout, scratch)
            host = pair.HOSTS[args.platform]
            candidate = pair.unpack(package, scratch / "native-install", host)
            host_hash = pair.sha256(candidate)
            smoke.require(host_hash == pair.packaged_host_sha(package, host), "installed host differs from package")
            reference = None
            reference_identity = {}
            if not native_only:
                wheel = smoke.fetch_wheel(scratch)
                wheel_hash = pair.sha256(wheel)
                smoke.require(wheel_hash == smoke.DIGEST, "wheel is not the pinned v0.23.17 release")
                interpreter, reference = smoke.install_reference(scratch / "wheel-install", wheel,
                                                                  smoke.release_dependencies(scratch))
                smoke.require(interpreter.is_file() and reference.is_file(), "reference public CLI not installed")
                reference_identity = {"wheel": wheel.name, "wheelSha256": wheel_hash, "referenceVersion": "0.23.17",
                                      "referenceReleaseCommit": smoke.RELEASE, "referenceEntrySha256": pair.sha256(reference)}
            adapter = pair.stock_adapter(args.platform, scratch)
            program = None
            reference_program = None
            fixture_hashes = {}
            if args.journey in (SETTLE_JOURNEY, *NATIVE_ONLY):
                fixture_name = instrumentation.FIXTURE
                fixture = scratch / "candidate" / "project" / fixture_name
                shutil.copytree(checkout / "tests" / "fixtures" / fixture_name, fixture,
                                ignore=shutil.ignore_patterns("bin", "obj"))
                sdk = pair.dotnet_host()
                smoke.require(sdk is not None, "the gated trace fixture requires the build SDK")
                pair.command([str(sdk), "build", f"{fixture_name}.csproj", "-c", "Debug",
                              "--disable-build-servers"], fixture, timeout=120)
                program = fixture / "bin" / "Debug" / "net8.0" / f"{fixture_name}.dll"
                sources = archive / "trace-fixture-source"
                sources.mkdir()
                for name in ("Program.cs", "ControlSites.cs", f"{fixture_name}.csproj"):
                    shutil.copyfile(fixture / name, sources / name)
                fixture_hashes = {"fixtureSha256": pair.sha256(program),
                                  "fixturePdbSha256": pair.sha256(program.with_suffix(".pdb"))}
            if args.journey == ROOT_TRACE_CLEANUP:
                fixture_name = instrumentation.FIXTURE
                sources = archive / "trace-fixture-source"
                shutil.copytree(checkout / "tests" / "fixtures" / fixture_name, sources,
                                ignore=shutil.ignore_patterns("bin", "obj"))
                sdk = pair.dotnet_host()
                if sdk is None:
                    raise RuntimeError("the stock trace fixture requires the build SDK")
                programs = {}
                for side in ("candidate", "reference"):
                    fixture = scratch / side / "project" / fixture_name
                    shutil.copytree(sources, fixture)
                    pair.command([str(sdk), "build", f"{fixture_name}.csproj", "-c", "Debug",
                                  "--disable-build-servers"], fixture, timeout=120)
                    bin_dir = fixture / "bin" / "Debug" / "net8.0"
                    built = programs[side] = bin_dir / f"{fixture_name}.dll"
                    fixture_hashes[f"{side}FixtureSha256"] = pair.sha256(built)
                    fixture_hashes[f"{side}FixturePdbSha256"] = pair.sha256(
                        built.with_suffix(".pdb")
                    )
                program, reference_program = programs["candidate"], programs["reference"]
            pair.save(archive / "identity.json", {
                **stamp, "package": package.name, "packageSha256": pair.sha256(package), "hostSha256": host_hash,
                **reference_identity,
                "stockRelease": pair.STOCK_RELEASE, "stockAdapterSha256": pair.sha256(adapter), **fixture_hashes,
            })
            with smoke.consumer_family() as family:
                if named:
                    if not named_refusal:
                        assert reference is not None
                    observed = asyncio.run(named_monitor.observe_pair(candidate, reference, adapter, scratch, archive))
                else:
                    observed = asyncio.run(observe_pair(
                        candidate, reference, adapter, scratch, archive, args.journey, program,
                        reference_program=reference_program,
                    ))
                summary["processFamily"] = family()
            summary["issues"] = {side: record["issues"] for side, record in observed.items()}
            rows = (tuple(scenario.name for scenario in SCENARIOS) if args.journey == "matrix"
                    else tuple(ORDERED_SCENARIOS) if args.journey == "transitions"
                    else tuple(FILE_ORACLE_SCENARIOS) if args.journey == "file-oracle" else (args.journey,))
            if args.journey == ROOT_TRACE_CLEANUP:
                summary["rootTraceErrors"] = {
                    side: record["rows"].get(ROOT_TRACE_CLEANUP, {}).get("errors")
                    for side, record in observed.items()
                }
            if args.journey == "phases":
                summary["phaseErrors"] = {side: record["rows"].get("phases", {}).get("errors")
                                          for side, record in observed.items()}
            if args.journey == "cancel":
                summary["cancelErrors"] = {side: record["rows"].get("cancel", {}).get("errors")
                                           for side, record in observed.items()}
            if args.journey == "relative-probe":
                summary["relativeProbeErrors"] = {side: record["rows"].get(args.journey, {}).get("errors")
                                                  for side, record in observed.items()}
            if args.journey == "no-operator-confidence":
                summary["confidenceErrors"] = {side: record["rows"].get(args.journey, {}).get("errors")
                                               for side, record in observed.items()}
            if named:
                summary["rows"] = {side: "UNPROVEN" if row["issues"] else "OBSERVED"
                                   for side, row in observed.items()}
                expected = ("candidateNonInput",) if named_refusal else ("candidate", "reference", "candidateNonInput")
                rows_verified = summary["rows"] == dict.fromkeys(expected, "OBSERVED")
            elif args.journey in (SETTLE_JOURNEY, SETTLE_HIT_JOURNEY):
                expected_verdicts = settle_expectations(args.journey)
                settle_rows = {
                    name: {side: observed[side]["rows"].get(name, {}) for side in expected}
                    for name, expected in expected_verdicts.items()
                }
                summary["rows"] = {name: {side: row.get("verdict", "UNPROVEN") for side, row in peers.items()}
                                   for name, peers in settle_rows.items()}
                summary["settleErrors"] = {name: {side: row.get("errors") for side, row in peers.items()}
                                           for name, peers in settle_rows.items()}
                rows_verified = summary["rows"] == expected_verdicts and all(
                    errors == [] for peers in summary["settleErrors"].values() for errors in peers.values()
                )
            elif args.journey == CASE_TRACE_CLEANUP:
                row = observed["candidate"]["rows"].get(CASE_TRACE_CLEANUP, {})
                summary["reference"] = "NOT_RUN_NATIVE_GUARD_ONLY"
                verdict = row.get("verdict", "UNPROVEN")
                summary["rows"] = {CASE_TRACE_CLEANUP: {"candidate": verdict}}
                summary["caseTraceErrors"] = row.get("errors")
                rows_verified = row.get("verdict") == CASE_TRACE_VERDICT and row.get("errors") == []
            else:
                summary["rows"] = {
                    name: grade(*(observed[side]["rows"].get(name, {}) for side in ("candidate", "reference")))
                    for name in rows
                }
                rows_verified = all(status == "MATCH" for status in summary["rows"].values())
            summary["passed"] = (
                rows_verified
                and not any(summary["issues"].values())
                and smoke.family_empty(args.platform, summary["processFamily"]))
        finally:
            shutil.rmtree(scratch)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        summary.update(passed=False, error=f"{type(error).__name__}: {error}")
    finally:
        pair.save(archive / "summary.json", summary)
    print(json.dumps(summary, sort_keys=True))
    return 0 if summary["passed"] else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform", choices=tuple(pair.HOSTS), required=True)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--attempt", type=int, required=True)
    parser.add_argument(
        "--journey", default="matrix",
        choices=("matrix", "phases", "cancel", "transitions", "file-oracle", "relative-probe",
                 "action-threshold", "headless-input-policy", "no-operator-confidence",
                 SETTLE_JOURNEY, SETTLE_HIT_JOURNEY, ROOT_TRACE_CLEANUP, CASE_TRACE_CLEANUP,
                 named_monitor.JOURNEY, named_monitor.REFUSAL_JOURNEY),
    )
    args = parser.parse_args()
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
