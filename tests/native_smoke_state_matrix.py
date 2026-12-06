"""Compare the retained headless v2 state matrix on both installed MCP peers."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import psutil

from . import native_installed_pair as pair
from . import native_smoke_plan_files as smoke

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


async def observe(side: str, executable: Path, adapter: Path, project_root: Path, evidence: Path) -> dict:
    project = project_root / "project"
    project.mkdir(parents=True)
    evidence.mkdir()
    record = {"rows": {}, "cleanup": {}, "issues": []}
    frames = []
    try:
        env = pair.environment(project_root, executable, adapter)
        command = [str(executable)]
        if side == "candidate":
            directories = pair.require_no_python(env)
            lookups = {name: shutil.which(name, path=env["PATH"]) for name in sorted(pair.PYTHON_NAMES)}
            smoke.require(not any(lookups.values()), "a Python entry is discoverable on candidate PATH")
            record["pythonPathProbe"] = {"directories": directories, "lookups": lookups}
            command.append("--legacy-compat")
        command += ["--project", str(project)]
        record.update(command=command, cwd=str(project_root), project=str(project))
        owned = smoke.Owned(executable, adapter, project / "unused-debuggee.dll")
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
                peer = smoke.Peer(process, project)
                frames = peer.frames
                async with asyncio.timeout(60):
                    init = await peer.initialize()
                    smoke.require(init.get("protocolVersion") == smoke.PROTOCOL, "protocol negotiation failed")
                    tools = await peer.load_tools()
                    smoke.require({smoke.VALIDATE, smoke.RUN, smoke.RESULT, smoke.STATE, DIRECT} <= set(tools),
                                  "peer did not advertise the requested public tools")
                    record["before"] = await smoke.idle(peer)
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
        cleanup = record["cleanup"]
        if (cleanup.get("exitCode") != 0 or cleanup.get("stdoutTail") != ""
                or cleanup.get("remaining") != 0 or cleanup.get("forced_terminations") != 0
                or cleanup.get("unowned_suspects") != 0 or not cleanup.get("lookalike_scan", {}).get("performed")):
            record["issues"].append("natural MCP EOF and owned process cleanup not confirmed")
        if {"debugger", "debuggee"}.intersection(cleanup.get("roles", [])):
            record["issues"].append("adapter or debuggee activity was observed")
        if any(record.get(key, {}).get("state") != "idle" for key in ("before", "after")):
            record["issues"].append("public debugger state was not idle before and after the matrix")
        pair.save(evidence / "observations.json", record)
    return record


async def observe_pair(candidate: Path, reference: Path, adapter: Path, scratch: Path, archive: Path) -> dict:
    return {side: await observe(side, cli, adapter, scratch / side, archive / side)
            for side, cli in (("candidate", candidate), ("reference", reference))}


def run(args: argparse.Namespace) -> int:
    checkout = Path(__file__).resolve().parent.parent
    smoke.require(os.environ.get("GITHUB_ACTIONS") == "true", "an isolated hosted GitHub Actions job is required")
    stamp = pair.admission("NCD-044", args.platform, checkout, args.source_sha,
                           run_id=args.run_id, attempt=args.attempt, owned_children=2)
    scratch = pair.owned_scratch(LABEL, args.platform, args.run_id, args.attempt)
    archive = pair.owned_evidence(LABEL, args.platform, args.run_id, args.attempt)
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
            wheel = smoke.fetch_wheel(scratch)
            wheel_hash = pair.sha256(wheel)
            smoke.require(wheel_hash == smoke.DIGEST, "wheel is not the pinned v0.23.17 release")
            interpreter, reference = smoke.install_reference(scratch / "wheel-install", wheel,
                                                          smoke.release_dependencies(scratch))
            smoke.require(interpreter.is_file() and reference.is_file(), "reference public CLI not installed")
            adapter = pair.stock_adapter(args.platform, scratch)
            pair.save(archive / "identity.json", {
                **stamp, "package": package.name, "packageSha256": pair.sha256(package), "hostSha256": host_hash,
                "wheel": wheel.name, "wheelSha256": wheel_hash, "referenceVersion": "0.23.17",
                "referenceReleaseCommit": smoke.RELEASE, "referenceEntrySha256": pair.sha256(reference),
                "stockRelease": pair.STOCK_RELEASE, "stockAdapterSha256": pair.sha256(adapter),
            })
            with smoke.consumer_family() as family:
                observed = asyncio.run(observe_pair(candidate, reference, adapter, scratch, archive))
                summary["processFamily"] = family()
            summary["issues"] = {side: record["issues"] for side, record in observed.items()}
            summary["rows"] = {
                scenario.name: grade(*(observed[side]["rows"].get(scenario.name, {}) for side in ("candidate", "reference")))
                for scenario in SCENARIOS
            }
            summary["passed"] = (all(status == "MATCH" for status in summary["rows"].values())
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
    return run(parser.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
