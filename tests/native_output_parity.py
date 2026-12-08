"""Compare checkpoint boundaries and real stdout/stderr on installed console peers."""

from __future__ import annotations

import argparse
import os
import asyncio
import json
import re
import shlex
from collections import Counter
from contextlib import nullcontext
from itertools import count
from pathlib import Path
from shutil import copyfile, copytree
from time import monotonic
from typing import cast
from uuid import uuid4

import psutil

from . import native_smoke_cursor_observations as cursors
from . import native_smoke_cursor_ownership as custody
from .installed_reference_consumer import CLIENT, PROTOCOL
from .native_inspection_runner import InspectionWire, data, top_fixture_frame
from .native_install_journey import Family, private_env
from .native_install_preservation import run
from .native_install_runner import prepare, require, save, sha256
from .native_smoke_app_diagnostics import CONDITION, SCHEMA, exercise_diagnostics, exercise_directory_poll, read_document
from .native_smoke_plan_files import plan_source, validation_error

PLATFORMS = ("windows-x64", "linux-x64")
FIXTURE = "NativeOutputApp"
BASELINE_LAUNCH = "smoke-baseline-launch"
BASELINE_BUILD = "smoke-baseline-build"
LAUNCH_DIAGNOSTICS = "smoke-launch-diagnostics"
V1_OUTPUT = "smoke-v1-output"
V1_LAUNCH = "smoke-v1-launch"
V1_SCOPE = "smoke-v1-scope"
V2_PREFLIGHT = "smoke-v2-preflight"
DIRECTORY_POLL = "app-diagnostics-poll"
PAIRED_MODES = (BASELINE_LAUNCH, V1_OUTPUT, V1_LAUNCH)
PRE_EOF_JOURNEYS = (cursors.JOURNEY, custody.JOURNEY, "smoke-owned-cleanup", V1_SCOPE, V2_PREFLIGHT, BASELINE_BUILD, LAUNCH_DIAGNOSTICS, *PAIRED_MODES)
BEFORE, AFTER = "NCD042 before [β]", "NCD042 after [β]"


def require_limited_search(reply: dict, expected: list[str]) -> None:
    matches = reply.get("matches")
    require(
        reply.get("match_count") == 52 and isinstance(matches, list) and len(matches) == 50,
        "Released search counts 52 matches but returns only the first 50",
    )
    first = expected.index("NCD042 sample-01 Σ") + 1
    require(
        matches
        == [
            {"line_number": first + i, "match": row, "context": [row]}
            for i, row in enumerate(expected[first - 1 : first + 49])
        ],
        "Search limit returned the wrong category, line coordinates or matches",
    )


def require_bound_status(body: dict, status: str, forbidden: str | None = None):
    record = data(body)
    require(record.get("status") == status, f"Wrong assertion decision on retained bytes: {body}")
    if forbidden is not None:
        (match,) = record["forbidden_matches"]
        require(
            match["pattern"] == forbidden and match["text"] == forbidden,
            "The negative observation was not the actual marker after the boundary",
        )


def require_full_clear(consumed, following, stdout, stderr):
    require(
        Counter(consumed.splitlines()) == Counter([*stdout, *stderr]) and following == "",
        "Clear did not return and consume the complete buffer",
    )


def require_retired_checkpoint(body, side):
    record = data(body)
    if side == "candidate":
        require(
            record.get("status") == "FAIL"
            and record.get("reason") == "output checkpoint range trimmed",
            "The cleared native range was not explicitly retired",
        )
    else:
        require(
            record.get("status") == "PASS"
            and record.get("searched_range", {}).get("line_count") == 0,
            "The released wheel did not preserve its observed empty-range behavior",
        )


def require_mixed_oracle(result, file_value, output_value, kind):
    status = "PASS" if file_value == output_value else "BLOCKED"
    (case,) = result["cases"]
    (transition,) = case["transitions"]
    (probe,) = transition["probes"]["after"]
    require(
        result["status"] == probe["status"] == status
        and result["cleanup"]["status"] == "PASS"
        and case["id"] == "mixed-output"
        and probe["evidence_ref"] == "diagnostic:oracle_pack:mixed-output",
        "Wrong mixed-oracle result or cleanup",
    )
    sources = probe["value"]["sources"]
    require(
        [(row["id"], row["kind"], row["value"], row["status"]) for row in sources]
        == [("file", "file.json", file_value, "PASS"), ("output", kind, output_value, "PASS")],
        "Oracle did not retain the values from the written file and owned output",
    )
    classification = "ORACLE_SOURCE_PASS" if status == "PASS" else "DISAGREEING_SOURCES"
    manifest = probe["value"]["manifest"]["sources"]
    require(
        [(row["id"], row["kind"], row["classification"]) for row in manifest]
        == [("file", "file.json", classification), ("output", kind, classification)],
        "Wrong mixed-oracle source provenance",
    )
    if status == "BLOCKED":
        values = {"file": file_value, "output": output_value}
        require(
            probe["classification"] == probe["reason"] == "DISAGREEING_SOURCES"
            and probe["requested"]["source_values"] == probe["value"]["source_values"] == values,
            "Disagreement did not retain the two original values",
        )
    else:
        require("source_values" not in probe["value"], "Agreeing sources reported disagreement")


async def exercise_output_oracle(call, project, evidence, nonce):
    field = {"kind": "output.field", "checkpoint": "middle", "source": "oracle", "reason": "ready", "field": "marker"}
    since = {"kind": "output.since", "checkpoint": "middle", "required": ["NCD042 after barrier"], "regex": False}
    count = {"matched_line_count": 1, "missing_required": [], "forbidden_matches": []}
    for mode, file_value, output_value, output in (
        ("field-agree", nonce, nonce, field),
        ("field-disagree", f"different-{nonce}", nonce, field),
        ("count-agree", count, count, since),
    ):
        path = project / f"{nonce}-{mode}.json"
        save(path, {"value": file_value})
        (evidence / f"{mode}-file.json").write_bytes(path.read_bytes())
        probe = {"kind": "oracle_pack", "schema": "netcoredbg.runtime_smoke.diagnostics.v1", "phase": "after",
                 "id": "mixed-output", "status": "PASS", "checks": [],
                 "limits": {"max_text_length": 240, "max_list_items": 8, "max_json_bytes": 32_768},
                 "sources": [{"id": "file", "probe": {"kind": "file.json", "path": str(path), "jsonpath": "$.value"}},
                             {"id": "output", "probe": output}]}
        plan = {"schema": "netcoredbg.runtime_smoke.v2", "cases": [{"id": "mixed-output", "transitions": [
            {"id": "observe", "settle": {"idle_ms": 0}, "probes": [probe]}
        ]}]}
        save(evidence / f"{mode}-plan.json", plan)
        if mode == "field-disagree":
            admission = data(await call("runtime_smoke_run_plan", mode, plan=plan))
            run_id = admission["run_id"]
            async with asyncio.timeout(8):
                while True:
                    result = data(await call("runtime_smoke_get_result", "mixed-result", run_id=run_id))
                    require(result["run_id"] == run_id, "A different oracle run was returned")
                    if result["final"]:
                        break
                    await asyncio.sleep(.035)
        else:
            result = data(await call("run_runtime_smoke", mode, plan=plan))
        require_mixed_oracle(result, file_value, output_value, output["kind"])


async def exercise_output_phases(call, project, evidence, nonce):
    path = project / f"{nonce}-output-phase.json"
    save(path, {"value": nonce})
    (evidence / "phase-witness.json").write_bytes(path.read_bytes())
    field = {"kind": "output.field", "name": "owned", "checkpoint": "middle", "source": "oracle",
             "reason": "ready", "field": "marker", "expected": "not-the-original"}
    plan = {"schema": "netcoredbg.runtime_smoke.v2", "cases": [{"id": "output-phases", "transitions": [{
        "settle": {"idle_ms": 0}, "probes": [
            {"kind": "output.since", "name": "implicit", "checkpoint": "middle",
             "required": ["NCD042 after barrier"], "regex": False},
            {**field, "phases": ["before", "after"]},
            {"kind": "oracle_pack", "schema": "netcoredbg.runtime_smoke.diagnostics.v1", "phase": "before",
             "id": "before-only", "status": "PASS", "checks": [],
             "limits": {"max_text_length": 240, "max_list_items": 8, "max_json_bytes": 32_768},
             "sources": [{"id": "file", "probe": {"kind": "file.json", "path": str(path), "jsonpath": "$.value"}},
                         {"id": "output", "probe": field}]},
        ],
    }]}]}
    save(evidence / "output-phases-plan.json", plan)
    validation = data(await call("runtime_smoke_validate_plan", "output-phases-validate", plan=plan))
    require(validation.get("can_run") is True and not validation.get("run_id"), "output phase plan was not admitted without executing")
    result = data(await call("run_runtime_smoke", "output-phases-run", plan=plan))
    require_output_phases(result, nonce)


def require_output_phases(result, nonce):
    require(result["status"] == "FAIL" and result["action_count"] == 0, "the deliberate after-only mismatch was lost")
    (case,) = result["cases"]
    (transition,) = case["transitions"]
    before, after = (transition["probes"][phase] for phase in ("before", "after"))
    require(len(before) == 3 and len(after) == 2, "the actual output phases were not retained separately")
    for phase, rows in (("before", before), ("after", after)):
        since, marker = rows[:2]
        require((since["kind"], since["name"], since["status"], since["value"]["matched_line_count"])
                == ("output.since", "implicit", "PASS", 1), f"the implicit checkpoint probe lost its {phase} observation")
        require((marker["kind"], marker["name"], marker["status"], marker["value"], marker["expected"])
                == ("output.field", "owned", "PASS" if phase == "before" else "FAIL", nonce, "not-the-original"),
                f"the named output mismatch was judged in the wrong phase: {phase}")
    oracle = before[2]
    require(oracle["kind"] == "oracle_pack" and oracle["status"] == "PASS"
            and [(source["id"], source["value"]) for source in oracle["value"]["sources"]]
            == [("file", nonce), ("output", nonce)], "the before-only oracle did not preserve both original sources")


def require_owned_cleanup(result, run_id):
    require(
        result.get("run_id") == run_id and result.get("final") is True
        and result.get("stopped") is True and result.get("lifecycle_status") == "STOPPED"
        and result.get("status") == "IMPASSE",
        "The durable cleanup result did not retain the stopped run",
    )
    require_graceful_cleanup(result)


def require_graceful_cleanup(result):
    cleanup = result.get("cleanup")
    require(
        isinstance(cleanup, dict) and cleanup.get("status") == "PASS" and cleanup.get("failures") == []
        and cleanup.get("attempted") == ["debug.stop:graceful", "process.registry.assert_empty"]
        and type(cleanup.get("process_registry_after")) is int and cleanup["process_registry_after"] == 0,
        "The cleanup did not stop first and then observe an empty registry",
    )
    stop = cleanup.get("debug_stop")
    operation = stop.get("result") if isinstance(stop, dict) else None
    outcome = operation.get("result") if isinstance(operation, dict) else None
    require(
        isinstance(stop, dict) and isinstance(operation, dict) and isinstance(outcome, dict)
        and outcome.get("success") is True and stop.get("status") == operation.get("status") == "PASS"
        and stop.get("mode") == operation.get("mode") == "graceful",
        "The cleanup did not report a successful nested graceful stop",
    )


def process_observation(family, pid):
    try:
        process = family.process(pid)
        birth = process.create_time()
        require(birth is not None, f"Could not identify PID {pid}")
        status = process.status()
        return {"pid": pid, "birth": birth, "parent": process.ppid(), "status": status,
                "live": process.is_running() and status != psutil.STATUS_ZOMBIE}
    except psutil.NoSuchProcess:
        return {"pid": pid, "birth": None, "live": False}


async def exercise_owned_cleanup(
    call, family, peer, workspace, program, evidence, adapter, environment, target, ticks, nonce, launched_at,
):
    require(family.sample(program), "Could not enumerate the fixture family before cleanup")
    (adapter_id,) = family.current_adapters(str(adapter))
    paths = {stage: workspace / f"{nonce}.{stage}" for stage in ("after", "exit")}
    owned = {"target": target, "adapter": adapter_id}
    neighbor_nonce = uuid4().hex
    neighbor_paths = {stage: workspace / f"{neighbor_nonce}.{stage}" for stage in ("identity", "after", "exit")}
    command = [environment["DOTNET_HOST_PATH"], str(program)]
    neighbor_proof = {"nonce": neighbor_nonce, "command": command, "forced": False}
    proof = {"owned": owned, "fixtureTicks": ticks, "nonce": nonce, "launchRequestedAt": launched_at,
             "neighbor": neighbor_proof, "driverPid": family.owner, "peerPid": peer.pid}
    neighbor = None
    stdout, stderr = evidence / "neighbor-stdout.log", evidence / "neighbor-stderr.log"

    async def wait_barrier(neighbor, out, err):
        async with asyncio.timeout(8):
            while not (stdout.read_bytes().splitlines()[-1:] == [out]
                       and stderr.read_bytes().splitlines()[-1:] == [err]):
                require(neighbor.returncode is None, "The independent fixture exited before its barrier")
                await asyncio.sleep(.035)

    def observe_owned():
        return {name: process_observation(family, pid) for name, (pid, _) in owned.items()}

    def observe_neighbor(neighbor):
        row = process_observation(family, neighbor.pid)
        peer_process = family.process(peer.pid)
        row["peerDescendants"] = [child.pid for child in peer_process.children(recursive=True)]
        require(peer.returncode is None and peer_process.is_running(), "The MCP peer exited before EOF")
        return row

    try:
        with stdout.open("xb") as out, stderr.open("xb") as err:
            neighbor = await asyncio.create_subprocess_exec(
                *command, cwd=program.parent, env={**environment, "NCD042_OUTPUT_DIR": str(workspace),
                                                   "NCD042_OUTPUT_NONCE": neighbor_nonce, "NCD042_SMOKE_ORACLE": "1"},
                stdin=asyncio.subprocess.DEVNULL, stdout=out, stderr=err,
            )
        await wait_barrier(neighbor, b"NCD042 before barrier", b"NCD042 before stderr")
        neighbor_pid, neighbor_ticks = map(int, neighbor_paths["identity"].read_text(encoding="utf-8").split())
        before = neighbor_proof["before"] = observe_neighbor(neighbor)
        neighbor_proof["beforeObservedAt"] = monotonic()
        neighbor_proof["fixtureTicks"] = neighbor_ticks
        require(
            before["live"] and neighbor_pid == neighbor.pid and abs(before["birth"] - neighbor_ticks / 10_000_000) < 1
            and before["parent"] == family.owner and neighbor_pid not in before["peerDescendants"]
            and neighbor_pid not in {target[0], adapter_id[0], peer.pid}
            and {target[0], adapter_id[0]}.issubset(before["peerDescendants"])
            and stdout.read_bytes().splitlines() == [BEFORE.encode(), b"NCD042 before barrier"]
            and stderr.read_bytes().splitlines() == [b"NCD042 before stderr"],
            "The neighbor did not independently reach its before barrier outside the MCP family",
        )
        normal = {"schema": "netcoredbg.runtime_smoke.v2", "cases": [{"id": "after-reset", "transitions": [
            {"action": {"kind": "noop"}, "settle": {"idle_ms": 0}, "probes": []},
        ]}]}
        refusal = {**normal, "cleanup": {"steps": [{"kind": "process.registry.assert_empty"}]}}
        save(evidence / "registry-refusal-plan.json", refusal)
        checkpoint = data(await call("output_checkpoint", "reset-checkpoint-before", name="reset-witness"))
        require(checkpoint["status"] == "PASS", "The original checkpoint was not created")
        direct = data(await call("run_runtime_smoke", "registry-direct", plan=refusal))
        require(direct["status"] == "FAIL" and direct["reason"] == "teardown failed" and direct["cleanup"]["process_registry_after"] > 0,
                "The direct assertion did not observe the live registry")
        require(data(await call("run_runtime_smoke", "direct-recovery", plan=normal))["status"] == "PASS",
                "A direct negative observation blocked the next diagnostic")
        failure_id = data(await call("runtime_smoke_run_plan", "registry-admit", plan=refusal))["run_id"]
        proof["recoveryRunId"] = failure_id
        await call("runtime_smoke_wait_for_result", "registry-wait", run_id=failure_id, timeout_ms=5000)
        failed = data(await call("runtime_smoke_get_result", "registry-failed", run_id=failure_id))
        require(failed["run_id"] == failure_id and failed["final"] is True and failed["status"] == "FAIL"
                and failed["cleanup"]["process_registry_after"] > 0
                and failed["cleanup"]["attempted"] == ["process.registry.assert_empty"],
                "The durable assertion did not retain its confirmed negative observation")
        blocked = data(await call("runtime_smoke_run_plan", "registry-reset-required", plan=normal))
        require(blocked["status"] == "BLOCKED" and not blocked.get("run_id"), "A new run bypassed the explicit reset")
        reset = data(await call("runtime_smoke_cleanup_contract", "registry-reset"))
        require(reset["status"] == "PASS" and reset["contaminated"] is False
                and reset["cleanup_contract"] == {"status": "PASS", "required_before": True,
                                                   "attempted": ["runtime_smoke_reset"], "failures": []},
                "The owner did not recover from the confirmed registry observation")
        replacement = data(await call("output_checkpoint", "reset-checkpoint-after", name="reset-witness"))
        require(replacement["status"] == "PASS"
                and data(await call("run_runtime_smoke", "registry-recovered", plan=normal))["status"] == "PASS",
                "Reset did not clear the old checkpoint and admit a new plan")

        wait_ms = 8000
        plan = {
            "schema": "netcoredbg.runtime_smoke.v2",
            "cases": [{"id": "owned-cleanup", "transitions": [
                {"id": "held-wait", "action": {"kind": "wait", "idle_ms": wait_ms},
                 "settle": {"idle_ms": 0}, "probes": []},
            ]}],
            "cleanup": {"steps": [{"kind": "process.registry.assert_empty"}, {"kind": "debug.stop"}]},
        }
        save(evidence / "owned-cleanup-plan.json", plan)
        proof["admissionRequestedAt"] = monotonic()
        admission = data(await call("runtime_smoke_run_plan", "cleanup-admit", plan=plan))
        run_id = proof["runId"] = admission["run_id"]
        require(isinstance(run_id, str) and bool(run_id), "Cleanup plan did not get a durable run ID")
        async with family.monitor_shutdown():
            active = data(await call("runtime_smoke_get_result", "cleanup-active", run_id=run_id))
            before_stop = proof["beforeStop"] = observe_owned()
            proof["barriersBeforeStop"] = {stage: path.exists() for stage, path in paths.items()}
            require(active.get("run_id") == run_id and active.get("final") is False and active.get("status") == "RUNNING",
                    "The wait was not pending before cancellation")
            require(all(before_stop[name]["live"] and before_stop[name]["birth"] == identity[1]
                        for name, identity in owned.items()) and not any(proof["barriersBeforeStop"].values()),
                    "The original target or adapter exited before plan cleanup, or an original barrier was released")
            proof["stopRequestedAt"] = monotonic()
            require((proof["stopRequestedAt"] - proof["admissionRequestedAt"]) * 1000 < wait_ms,
                    "The held wait could have expired before cancellation")
            stop = data(await call("runtime_smoke_stop", "cleanup-stop", run_id=run_id))
            require(stop.get("run_id") == run_id, "Cancellation did not address the admitted run")
            while True:
                result = data(await call("runtime_smoke_get_result", "cleanup-durable", run_id=run_id))
                require(result.get("run_id") == run_id, "The cleanup result belongs to another run")
                if result.get("final") is True:
                    break
                await asyncio.sleep(.035)
            require_owned_cleanup(result, run_id)
            async with asyncio.timeout(5):
                while True:
                    after_stop = proof["afterStop"] = observe_owned()
                    if not any(after_stop[name]["live"] and after_stop[name]["birth"] == identity[1]
                               for name, identity in owned.items()):
                        break
                    await asyncio.sleep(.035)
            proof["goneBeforeEofAt"] = monotonic()
            proof["barriersAfterStop"] = {stage: path.exists() for stage, path in paths.items()}
            require(peer.returncode is None and not any(proof["barriersAfterStop"].values())
                    and proof["goneBeforeEofAt"] - launched_at < 35,
                    "The original processes were not gone before EOF with their barriers still held")

        neighbor_paths["after"].touch(exist_ok=False)
        neighbor_proof["afterReleasedAt"] = monotonic()
        await wait_barrier(neighbor, b"NCD042 after barrier", b"NCD042 final stderr")
        after = neighbor_proof["after"] = observe_neighbor(neighbor)
        neighbor_proof["afterObservedAt"] = monotonic()
        require(after["live"] and after["birth"] == before["birth"] and after["parent"] == family.owner
                and neighbor.pid not in after["peerDescendants"], "The independent fixture did not survive cleanup")
        require(
            stdout.read_bytes().splitlines() == [
                BEFORE.encode(), b"NCD042 before barrier", BEFORE.encode(),
                *(f"NCD042 sample-{i:02} Σ".encode() for i in range(1, 53)),
                f"source=oracle reason=ready marker={neighbor_nonce}".encode(), b"NCD042 after barrier",
            ] and stderr.read_bytes().splitlines() == [b"NCD042 before stderr", AFTER.encode(), b"NCD042 final stderr"],
            "The independent fixture did not produce its own nonce-bound after output",
        )
        neighbor_paths["exit"].touch(exist_ok=False)
        neighbor_proof["exitReleasedAt"] = monotonic()
        neighbor_proof["exit"] = await neighbor.wait()
        require(neighbor_proof["exit"] == 0, "The independent fixture did not exit naturally")
        return proof
    finally:
        if neighbor is not None and neighbor.returncode is None:
            try:
                neighbor.kill()
            except ProcessLookupError:
                pass
            else:
                neighbor_proof["forced"] = True
            neighbor_proof["exit"] = await neighbor.wait()
        save(evidence / "owned-cleanup-observations.json", proof)


def baseline_build_outputs(project_root):
    return {name: (project_root / name).exists() for name in ("bin", "obj")}


def require_unbuilt_baseline(outputs):
    require(not any(outputs.values()), f"The fresh baseline project already has build output: {outputs}")


def require_baseline_build_requests(frames, project, program, *, plan_path=None):
    requests = []
    for frame in frames:
        if frame["direction"] == "sent":
            request = json.loads(frame["text"])
            if request.get("method") == "tools/call":
                requests.append(request["params"])
    tools = (["runtime_smoke_validate_plan", "run_runtime_smoke", "get_debug_state"] if plan_path is None else
             ["runtime_smoke_validate_plan", "runtime_smoke_run_plan", "runtime_smoke_wait_for_result",
              "runtime_smoke_get_result", "get_debug_state"])
    require([request["name"] for request in requests] == tools,
            "The declared build request was not the sole plan execution")
    validation, execution = requests[:2]
    validate_args, run_args = validation["arguments"], execution["arguments"]
    require(validate_args == run_args, "The declared build request differed from validation")
    if plan_path is None:
        plan = run_args["plan"]
    else:
        require(run_args == {"plan_path": str(plan_path)}, "The declared build request used a different plan file")
        plan = json.loads(plan_path.read_bytes())
    step, = plan["baseline"]["steps"]
    launch = step["launch"]
    require(step["kind"] == "isolated_profile.launch"
            and launch.get("pre_build") is True and launch.get("build_project") == str(project)
            and launch.get("program") == str(program), "The declared build request did not match validation or fixture")


def require_baseline_build_output(probe, nonce):
    require(probe.get("kind") == "output.field" and probe.get("status") == "PASS" and probe.get("value") == nonce,
            "The ordinary MCP plan output did not contain the fresh application nonce")


def prepare_baseline_build(program, workspace, evidence):
    project = program.parents[3] / f"{FIXTURE}.csproj"
    fresh = workspace / "build-project"
    fresh.mkdir()
    project_bytes = project.read_bytes()
    source = project.with_name("Program.cs").read_text(encoding="utf-8")
    marker = "source=oracle reason=ready marker={nonce:N}"
    require(source.count(marker) == 1, "The pinned console source marker changed")
    source_bytes = source.replace(marker, "source=smoke-build reason=fresh marker={nonce:N}").encode("utf-8")
    (fresh / project.name).write_bytes(project_bytes)
    (fresh / "Program.cs").write_bytes(source_bytes)
    (evidence / project.name).write_bytes(project_bytes)
    (evidence / "Program.cs").write_bytes(source_bytes)
    return fresh / program.relative_to(project.parent)


async def exercise_baseline_launch(call, family, peer, workspace, program, evidence, adapter, environment, mode,
                                   *, neighbor_program=None, hold_diagnostic_reader=False):
    nonce = uuid4().hex
    project = program.parents[3]
    build = neighbor_program is not None
    diagnostic = project / f"{nonce}.diagnostic.json"
    identity = workspace / f"{nonce}.identity"
    barriers = {stage: workspace / f"{nonce}.{stage}" for stage in
                ("after", "diagnostic-ready", "diagnostic-mismatch", "exit")}
    plan = {
        "schema": "netcoredbg.runtime_smoke.v2",
        "baseline": {"steps": [{"kind": "isolated_profile.launch", "launch": {
            "program": str(program), "cwd": str(program.parent), "pre_build": False, "stop_at_entry": False,
            "env": {"NCD042_OUTPUT_DIR": str(workspace), "NCD042_OUTPUT_NONCE": nonce,
                    "NCD044_DIAGNOSTIC_FILE": str(diagnostic)},
        }}]},
        "cases": [{"id": "baseline-launch", "transitions": [{
            "id": "observe", "settle": {"idle_ms": 0}, "probes": [
                {"kind": "app_diagnostics", "phase": "after", "schema": SCHEMA, "app": {"name": FIXTURE},
                 "status": "PASS", "observations": [], "redaction": {"omit_fields": ["raw_tree"]},
                 "limits": {"max_text_length": 240, "max_list_items": 8, "max_json_bytes": 32_768},
                 "wait_json": {"path": str(diagnostic), "condition": {"jsonpath": CONDITION, "expected": True},
                               "timeout_ms": 8000, "poll_interval_ms": 50}},
                {"kind": "output.since", "phase": "after"},
            ],
        }]}],
        "cleanup": {"steps": [{"kind": "debug.stop"}, {"kind": "process.registry.assert_empty"}]},
    }
    if build:
        launch = plan["baseline"]["steps"][0]["launch"]
        launch.update(pre_build=True, cwd=str(project), build_project=str(project / f"{FIXTURE}.csproj"))
        launch["env"]["NCD042_SMOKE_ORACLE"] = "1"
        plan["cases"][0]["transitions"][0]["probes"][1] = {
            "kind": "output.field", "phase": "after", "source": "smoke-build", "reason": "fresh", "field": "marker",
        }
    retained_plan = evidence / "baseline-plan.json"
    proof = {"mode": mode, "nonce": nonce, "peerPid": peer.pid, "driverPid": family.owner}
    plan_path = project / retained_plan.name if mode == "plan-file" else None
    if plan_path is None:
        save(retained_plan, plan)
        plan_args = {"plan": plan}
    else:
        require(build, "File-backed build requires a fresh owned project")
        save(plan_path, plan)
        copyfile(plan_path, retained_plan)
        plan_args = {"plan_path": str(plan_path)}
        proof["planPath"] = str(plan_path)

    def require_file_admission(validation):
        if plan_path is not None:
            reason = validation_error(validation, plan_source(plan_path, "json"))
            require(reason is None, f"File-backed build admission: {reason}")
    neighbor = execution = None
    neighbor_proof = {}

    async def execute():
        if mode == "direct":
            return data(await call("run_runtime_smoke", "baseline-direct", **plan_args))
        admitted = data(await call("runtime_smoke_run_plan", "baseline-admit", **plan_args))
        require_file_admission(admitted.get("validation", {}))
        run_id = proof["runId"] = admitted.get("run_id")
        require(isinstance(run_id, str) and bool(run_id), f"Baseline plan did not get a durable run ID: {admitted}")
        await call("runtime_smoke_wait_for_result", "baseline-wait", run_id=run_id, timeout_ms=12000)
        result = data(await call("runtime_smoke_get_result", "baseline-result", run_id=run_id))
        require(result.get("run_id") == run_id and result.get("final") is True,
                "The retained result is not the final result of the original run")
        return result

    def peer_children():
        return peer_descendants(family, peer)

    try:
        if build:
            proof["beforeValidationBuildOutputs"] = baseline_build_outputs(project)
            require_unbuilt_baseline(proof["beforeValidationBuildOutputs"])
        family.begin()
        async with family.monitor_shutdown():
            validation = data(await call("runtime_smoke_validate_plan", "baseline-validate", **plan_args))
        require_file_admission(validation)
        if build:
            proof["afterValidationBuildOutputs"] = baseline_build_outputs(project)
            require_unbuilt_baseline(proof["afterValidationBuildOutputs"])
        complete = family.sample(program)
        proof["afterValidation"] = {"identityCreated": identity.exists(), "diagnosticCreated": diagnostic.exists(),
                                    "targets": family.current_targets(), "adapters": family.current_adapters(str(adapter))}
        require(validation.get("can_run") is True and not validation.get("run_id") and complete
                and not any(proof["afterValidation"].values()), "Validation did not admit the plan without launching it")

        neighbor_nonce = uuid4().hex
        neighbor_paths = {stage: workspace / f"{neighbor_nonce}.{stage}" for stage in ("identity", "after", "exit")}
        neighbor_binary = neighbor_program or program
        command = [environment["DOTNET_HOST_PATH"], str(neighbor_binary)]
        proof["neighbor"] = neighbor_proof
        neighbor_proof.update(nonce=neighbor_nonce, command=command, forced=False)
        neighbor_env = {**environment, "NCD042_OUTPUT_DIR": str(workspace), "NCD042_OUTPUT_NONCE": neighbor_nonce}
        if build:
            neighbor_env["NCD042_SMOKE_ORACLE"] = "1"
            neighbor_proof["beforeSha256"] = sha256(neighbor_binary)
        with (evidence / "neighbor-stdout.log").open("xb") as stdout, (evidence / "neighbor-stderr.log").open("xb") as stderr:
            neighbor = await asyncio.create_subprocess_exec(
                *command, cwd=neighbor_binary.parent, stdin=asyncio.subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                env=neighbor_env,
            )
        async with asyncio.timeout(8):
            while (evidence / "neighbor-stdout.log").read_bytes().splitlines()[-1:] != [b"NCD042 before barrier"]:
                require(neighbor.returncode is None, "The independent console exited before its barrier")
                await asyncio.sleep(.035)
        neighbor_pid, neighbor_ticks = map(int, neighbor_paths["identity"].read_text(encoding="utf-8").split())
        neighbor_before = neighbor_proof["before"] = process_observation(family, neighbor.pid)
        neighbor_proof["fixtureTicks"] = neighbor_ticks
        require(neighbor_before["live"] and neighbor_pid == neighbor.pid and neighbor_before["parent"] == family.owner
                and abs(neighbor_before["birth"] - neighbor_ticks / 10_000_000) < 1 and neighbor.pid not in peer_children(),
                "The independent console was not a live sibling outside the peer family")
        require(family.sample(program), "Could not sample the process tree before baseline execution")
        family.begin()
        proof["launchRequestedAt"] = monotonic()
        execution = asyncio.create_task(execute())
        async with family.monitor_shutdown():
            while not diagnostic.is_file():
                if execution.done():
                    raise ValueError(f"Plan returned before the fixture published its initial diagnostic: {execution.result()}")
                await asyncio.sleep(.035)
            pid, ticks = map(int, identity.read_text(encoding="utf-8").split())
            initial = read_document(diagnostic, pid, False)
            save(evidence / "diagnostic-initial.json", initial)
            require(family.sample(program), "Could not sample the baseline process tree while the probe was held")
            (target,) = family.current_targets()
            (adapter_id,) = family.current_adapters(str(adapter))
            owned = proof["owned"] = {"target": target, "adapter": adapter_id}
            proof["fixtureTicks"] = ticks
            proof["beforeRelease"] = before_release = {name: process_observation(family, key[0]) for name, key in owned.items()}
            proof["aliveObservedAt"] = monotonic()
            proof["peerDescendantsBeforeRelease"] = descendants = peer_children()
            require(target[0] == pid and abs(target[1] - ticks / 10_000_000) < 1
                    and pid != adapter_id[0] and {pid, adapter_id[0]}.issubset(descendants)
                    and all(before_release[name]["live"] and before_release[name]["birth"] == birth
                            for name, (_, birth) in owned.items())
                    and not execution.done() and not any(path.exists() for path in barriers.values()),
                    "The held fixture and stock adapter are not the original live descendants of this plan")
            if build:
                sealed_dll = evidence / program.name
                dll = program.read_bytes()
                require(bool(dll), "The requested fresh fixture DLL is empty")
                sealed_dll.write_bytes(dll)
                digest = sha256(sealed_dll)
                proof["builtDll"] = {"program": str(program), "sha256": digest, "size": len(dll)}
                require(digest != neighbor_proof["beforeSha256"], "The built DLL is the prebuilt neighbor binary")
            staged = None
            held_reader = diagnostic.open("rb") if hold_diagnostic_reader else nullcontext()
            with held_reader:
                barriers["after"].touch(exist_ok=False)
                barriers["diagnostic-ready"].touch(exist_ok=False)
                proof["probeReleasedAt"] = monotonic()
                if hold_diagnostic_reader:
                    rejected_move = workspace / f"{nonce}.diagnostic-ready-contended"
                    async with asyncio.timeout(2):
                        while not (failure := rejected_move.read_bytes().strip() if rejected_move.is_file() else b""):
                            require(not execution.done(), "The plan ended before the held reader blocked the publisher")
                            await asyncio.sleep(.02)
                    require(failure in (b"5", b"32") and read_document(diagnostic, pid, False) == initial,
                            "The held reader did not witness a confirmed failed replacement of the original file")
                    staged = read_document(diagnostic.with_name(diagnostic.name + ".stage"), pid, True)
                    proof["publicationContention"] = {"windowsError": int(failure), "staged": staged}
            result = await execution
            ready = read_document(diagnostic, pid, True)
            require(staged is None or ready == staged, "The publisher did not commit the original staged bytes")
            save(evidence / "diagnostic-ready.json", ready)
            marker = ready["observations"][0]["value"]["marker"]
            require(re.fullmatch(r"[0-9a-f]{32}", marker) and marker != initial["observations"][0]["value"]["marker"],
                    "The fixture did not publish a fresh probe nonce")
            proof["marker"] = marker
            (step,) = result["baseline"]["steps"]
            launch = step["result"]["result"]
            require(result["status"] == result["baseline"]["status"] == step["status"] == "PASS"
                    and step["kind"] == "isolated_profile.launch" and launch.get("success") is True
                    and Path(launch["program"]).resolve() == program,
                    "The plan did not launch the requested baseline program")
            (case,) = result["cases"]
            (transition,) = case["transitions"]
            probe, checkpoint = transition["probes"]["after"]
            require(case["id"] == "baseline-launch" and transition["id"] == "observe"
                    and probe["kind"] == "app_diagnostics" and probe["status"] == "PASS"
                    and probe["value"]["app"]["process_id"] == pid
                    and probe["value"]["observations"] == ready["observations"]
                    and probe["value"]["wait_json"]["observed"] is True
                    and probe["value"]["wait_json"]["condition"] == {"jsonpath": CONDITION, "expected": True,
                                                                        "matched": True, "value": True},
                    "The following probe did not return the fixture's independently published nonce")
            if build:
                require_baseline_build_output(checkpoint, nonce)
            else:
                require(checkpoint["kind"] == "output.since" and checkpoint["status"] == "PASS",
                        "The baseline did not anchor the implicit default output checkpoint")
            require_graceful_cleanup(result)
            async with asyncio.timeout(5):
                while True:
                    after = proof["afterCleanup"] = {name: process_observation(family, key[0]) for name, key in owned.items()}
                    if not any(after[name]["live"] and after[name]["birth"] == birth
                               for name, (_, birth) in owned.items()):
                        break
                    await asyncio.sleep(.035)
            proof["goneBeforeEofAt"] = monotonic()
            live_start = proof["aliveObservedAt"] if build else proof["launchRequestedAt"]
            require(proof["goneBeforeEofAt"] - live_start < 35
                    and not any(barriers[stage].exists() for stage in ("diagnostic-mismatch", "exit")),
                    "A target self-exit could have been mistaken for plan cleanup")
            proof["peerDescendantsAfterCleanup"] = peer_children()
            idle = await call("get_debug_state", "baseline-idle")
            data(idle, state="idle")

        neighbor_after = neighbor_proof["after"] = process_observation(family, neighbor.pid)
        require(neighbor_after["live"] and neighbor_after["birth"] == neighbor_before["birth"]
                and neighbor_after["parent"] == family.owner and neighbor.pid not in peer_children()
                and not neighbor_paths["after"].exists() and not neighbor_paths["exit"].exists(),
                "Plan cleanup affected the independently owned console")
        neighbor_paths["after"].touch(exist_ok=False)
        neighbor_paths["exit"].touch(exist_ok=False)
        neighbor_proof["exit"] = await neighbor.wait()
        require(neighbor_proof["exit"] == 0, "The independent console did not exit naturally after its own release")
        if build:
            neighbor_proof["afterSha256"] = sha256(neighbor_binary)
            require(neighbor_proof["beforeSha256"] == neighbor_proof["afterSha256"]
                    and f"source=oracle reason=ready marker={neighbor_nonce}".encode()
                    in (evidence / "neighbor-stdout.log").read_bytes().splitlines(),
                    "The independent console did not preserve its binary and original nonce")
        return proof
    finally:
        if execution is not None:
            if not execution.done():
                execution.cancel()
            await asyncio.gather(execution, return_exceptions=True)
        if neighbor is not None and neighbor.returncode is None:
            try:
                neighbor.kill()
            except ProcessLookupError:
                pass
            else:
                neighbor_proof["forced"] = True
            neighbor_proof["exit"] = await neighbor.wait()
        if "probeReleasedAt" in proof and "marker" not in proof:
            for path, name in ((diagnostic, "diagnostic-last.json"),
                               (diagnostic.with_name(diagnostic.name + ".stage"), "diagnostic-unpublished.json")):
                try:
                    (evidence / name).write_bytes(path.read_bytes())
                except FileNotFoundError:
                    pass
                except OSError as error:
                    proof.setdefault("publicationEvidenceErrors", {})[name] = str(error)
        save(evidence / "baseline-observations.json", proof)


def require_v1_output(result, marker, *, durable):
    """Check the public plan projection from v0.23.17 (0532ba3b77daf7b1604d86d54c91b7a05a0d7e50)."""
    status = "FAIL" if durable else "PASS"
    steps = result["completed_steps"]
    expected = [
        ("step", "output_checkpoint", "PASS", "v1-step"),
        ("action", "output_checkpoint", "PASS", "v1-action"),
        ("assertion", "output_assert_since", status, "before"),
    ]
    if not durable:
        expected.append(("evidence", "output_checkpoint", "PASS", "v1-evidence"))
    require(
        result["status"] == status and result["action_count"] == len(expected)
        and [(row["phase"], row["name"], row["status"], row["result"]["checkpoint"]) for row in steps] == expected,
        f"Unexpected v1 result or phase order: {result}",
    )
    assertion = steps[2]["result"]
    missing = [f"never printed {marker}"] if durable else []
    require(
        assertion["status"] == status and assertion["missing_required"] == missing
        and assertion["forbidden_matches"] == []
        and [(row["pattern"], row["text"]) for row in assertion["matches"]] == [(marker, marker)],
        "The v1 assertion did not retain the actual matching line and exact missing requirements",
    )
    checkpoints = [row["result"] for row in steps if row["name"] == "output_checkpoint"]
    require(all(row["status"] == "PASS" and row["entry_count"] > 0 for row in checkpoints),
            "A reported v1 checkpoint did not capture the active output boundary")
    failures = result["failed_assertions"]
    require(
        failures == ([{"name": "output_assert_since", "reason": assertion["reason"], "result": assertion}]
                     if durable else []),
        "The terminal result did not retain the assertion outcome",
    )
    cleanup = result["cleanup"]
    stop = cleanup["debug_stop"]
    require(
        cleanup["status"] == "PASS" and cleanup["attempted"] == ["stop_debug:graceful", "runtime_smoke_reset"]
        and cleanup["failures"] == [] and cleanup["reset_failures"] == []
        and cleanup["remaining_runtime_smoke_state"]["output_checkpoints"] == []
        and stop["status"] == "PASS" and stop["mode"] == "graceful",
        "The v1 cleanup did not report graceful stop followed by reset",
    )


async def exercise_v1_output(call, family, peer, workspace, program, evidence, adapter, environment,
                             mode, target, ticks, nonce, marker, launched_at):
    durable = mode == "durable"
    plan = {
        "steps": [{"op": "debug.output_checkpoint", "name": "v1-step"}],
        "actions": [{"name": "output_checkpoint", "args": {"name": "v1-action"}}],
        "assertions": [{"op": "debug.output_assert_since", "checkpoint": "before", "regex": False,
                        "required": [marker]}],
        "evidence": [{"name": "output_checkpoint", "args": {"name": "v1-evidence"}}],
        "teardown": {"stop_debug": "graceful", "reset_runtime_smoke": False},
        "cleanup": {"reset_runtime_smoke": True},
    }
    if durable:
        plan["assertions"] = [{"name": "output_assert_since", "args": {
            "checkpoint": "before", "regex": False, "required": [marker, f"never printed {marker}"],
        }}]
        path = program.parents[3] / f"{nonce}-v1-plan.json"
        save(path, plan)
        (evidence / "v1-plan.json").write_bytes(path.read_bytes())
        arguments = {"plan_path": str(path)}
        source = {"kind": "file", "path": str(path.resolve()), "format": "json"}
    else:
        plan["schema"] = "netcoredbg.runtime_smoke.v1"
        save(evidence / "v1-plan.json", plan)
        arguments = {"plan": plan}

    require(family.sample(program), "Could not enumerate the original debugger family")
    require(family.current_targets() == [target], "The output did not come from one original fixture")
    (adapter_id,) = family.current_adapters(str(adapter))
    owned = {"target": target, "adapter": adapter_id}
    exit_path = workspace / f"{nonce}.exit"
    proof = {"mode": mode, "nonce": nonce, "marker": marker, "fixtureTicks": ticks, "owned": owned,
             "launchRequestedAt": launched_at, "peerPid": peer.pid, "driverPid": family.owner}
    neighbor_nonce = uuid4().hex
    neighbor_paths = {stage: workspace / f"{neighbor_nonce}.{stage}" for stage in ("identity", "after", "exit")}
    command = [environment["DOTNET_HOST_PATH"], str(program)]
    neighbor_proof = proof["neighbor"] = {"nonce": neighbor_nonce, "command": command, "forced": False}
    neighbor = None
    stdout = evidence / "neighbor-stdout.log"
    stderr = evidence / "neighbor-stderr.log"

    def peer_children():
        process = family.process(peer.pid)
        require(peer.returncode is None and process.is_running() and not peer.stdin.is_closing(),
                "The original MCP peer did not stay live with input open")
        return [child.pid for child in process.children(recursive=True)]

    def observe_owned(label, *, live):
        rows = proof[label] = {name: process_observation(family, pid) for name, (pid, _) in owned.items()}
        children = proof[f"{label}PeerDescendants"] = peer_children()
        if live:
            require(all(rows[name]["live"] and rows[name]["birth"] == birth and pid in children
                        for name, (pid, birth) in owned.items()) and not exit_path.exists(),
                    "The original target or adapter was not live at the held exit barrier")
        return rows

    async def missing_checkpoint(name, label):
        result = data(await call("output_assert_since", label, checkpoint=name))
        require(result["status"] == "FAIL" and result["reason"] == "output checkpoint not found",
                f"Checkpoint {name} unexpectedly exists at {label}")

    try:
        with stdout.open("xb") as out, stderr.open("xb") as err:
            neighbor = await asyncio.create_subprocess_exec(
                *command, cwd=program.parent, stdin=asyncio.subprocess.DEVNULL, stdout=out, stderr=err,
                env={**environment, "NCD042_OUTPUT_DIR": str(workspace), "NCD042_OUTPUT_NONCE": neighbor_nonce,
                     "NCD042_SMOKE_ORACLE": "1"},
            )
        async with asyncio.timeout(8):
            while not (stdout.read_bytes().splitlines()[-1:] == [b"NCD042 before barrier"]
                       and stderr.read_bytes().splitlines()[-1:] == [b"NCD042 before stderr"]):
                require(neighbor.returncode is None, "The independent fixture exited before its first barrier")
                await asyncio.sleep(.035)
        pid, neighbor_ticks = map(int, neighbor_paths["identity"].read_text(encoding="utf-8").split())
        neighbor_before = neighbor_proof["before"] = process_observation(family, neighbor.pid)
        neighbor_proof["fixtureTicks"] = neighbor_ticks
        require(pid == neighbor.pid and neighbor_before["live"] and neighbor_before["parent"] == family.owner
                and abs(neighbor_before["birth"] - neighbor_ticks / 10_000_000) < 1 and pid not in peer_children(),
                "The independent fixture was not a same-birth sibling outside the peer family")
        observe_owned("beforeValidation", live=True)
        async with family.monitor_shutdown():
            validation = data(await call("runtime_smoke_validate_plan", "v1-validate", **arguments))
            require(validation["can_run"] is True and validation["status"] == "PASS"
                    and validation["validation_errors"] == [] and not validation.get("run_id"),
                    f"Validation did not admit the v1 plan without running it: {validation}")
            if durable:
                require(validation["plan_source"] == source, "Validation did not read the in-root JSON plan")
            for checkpoint in ("v1-step", "v1-action", "v1-evidence"):
                await missing_checkpoint(checkpoint, "v1-validate-no-checkpoint")
            original = data(await call("output_assert_since", "v1-original-after-validation", checkpoint="before",
                                       required=[marker], regex=False))
            require(original["status"] == "PASS" and [row["text"] for row in original["matches"]] == [marker],
                    "Validation touched the original checkpoint or its real output")
            observe_owned("beforeExecution", live=True)
            proof["executionRequestedAt"] = monotonic()
            if durable:
                admission = data(await call("runtime_smoke_run_plan", "v1-admit-file", **arguments))
                run_id = proof["runId"] = admission.get("run_id")
                require(isinstance(run_id, str) and bool(run_id) and admission["validation"]["plan_source"] == source,
                        f"The durable run did not admit the validated in-root file: {admission}")
                await call("runtime_smoke_wait_for_result", "v1-wait", run_id=run_id, timeout_ms=10000)
                result = data(await call("runtime_smoke_get_result", "v1-final", run_id=run_id))
                require(result["run_id"] == run_id and result["final"] is True
                        and result["lifecycle_status"] == "FAIL" and not result.get("stopped"),
                        "The durable failure was not the original uncancelled terminal result")
            else:
                result = data(await call("run_runtime_smoke", "v1-direct-inline", **arguments))
            observe_owned("atTerminalReply", live=False)
            require_v1_output(result, marker, durable=durable)
            async with asyncio.timeout(5):
                while True:
                    after = observe_owned("afterCleanup", live=False)
                    if not any(after[name]["live"] and after[name]["birth"] == birth
                               for name, (_, birth) in owned.items()):
                        break
                    await asyncio.sleep(.035)
            proof["goneBeforeEofAt"] = monotonic()
            proof["exitBarrierReleased"] = exit_path.exists()
            require(not proof["exitBarrierReleased"] and proof["goneBeforeEofAt"] - launched_at < 35,
                    "The original processes could have self-exited rather than being stopped by the plan")
            data(await call("get_debug_state", "v1-idle"), state="idle")
            for checkpoint in ("before", "v1-step", "v1-action", "v1-evidence"):
                await missing_checkpoint(checkpoint, "v1-reset-cleared-checkpoint")

        neighbor_after = neighbor_proof["after"] = process_observation(family, neighbor.pid)
        require(neighbor_after["live"] and neighbor_after["birth"] == neighbor_before["birth"]
                and neighbor_after["parent"] == family.owner and neighbor.pid not in peer_children()
                and not any(neighbor_paths[stage].exists() for stage in ("after", "exit")),
                "Plan cleanup affected the independent fixture or released its barriers")
        neighbor_paths["after"].touch(exist_ok=False)
        neighbor_paths["exit"].touch(exist_ok=False)
        neighbor_proof["exitReleasedAt"] = monotonic()
        neighbor_proof["exit"] = await neighbor.wait()
        require(neighbor_proof["exit"] == 0
                and f"source=oracle reason=ready marker={neighbor_nonce}".encode() in stdout.read_bytes().splitlines(),
                "The independent fixture did not emit its own nonce and exit after release")
        return proof
    finally:
        if neighbor is not None and neighbor.returncode is None:
            try:
                neighbor.kill()
            except ProcessLookupError:
                pass
            else:
                neighbor_proof["forced"] = True
            neighbor_proof["exit"] = await neighbor.wait()
        save(evidence / "v1-observations.json", proof)


def require_v1_launch(result, program, *, phase, run_id):
    if run_id is not None:
        require(result.get("run_id") == run_id and result.get("final") is True,
                f"The durable v1 launch did not return the original run's final result: {result}")
    steps = result["completed_steps"]
    require(result["status"] == "PASS" and result["action_count"] == 2 and result["failed_assertions"] == []
            and [(row["phase"], row["name"], row["status"]) for row in steps]
            == [(phase, "launch", "PASS"), ("assertion", "output_assert_since", "PASS")],
            f"Wrong v1 launch phase or operation result: {result}")
    launch, output = (row["result"] for row in steps)
    require(launch["status"] == "PASS" and launch["result"]["success"] is True
            and Path(launch["result"]["program"]).resolve() == program,
            "The v1 launch did not report the original program")
    require(output["status"] == "PASS" and output["checkpoint"] == "before"
            and output["forbidden_matches"] == [] and output["missing_required"] == [],
            "The v1 launch did not use the original output checkpoint or kept foreign output")
    if run_id is None:
        require(not result.get("run_id"), "The direct v1 launch returned a different run receipt")
    else:
        require(result.get("lifecycle_status") == "PASS" and not result.get("stopped"),
                "The durable v1 launch did not return the admitted run's successful final result")
    cleanup = result["cleanup"]
    stop = cleanup["debug_stop"]
    require(cleanup["status"] == "PASS" and cleanup["attempted"] == ["stop_debug:graceful", "runtime_smoke_reset"]
            and cleanup["failures"] == cleanup["reset_failures"] == []
            and cleanup["remaining_runtime_smoke_state"]["output_checkpoints"] == []
            and stop["status"] == "PASS" and stop["mode"] == "graceful" and stop["result"]["success"] is True,
            "The v1 launch did not confirm graceful stop of its debugger followed by reset")


def require_v1_launch_lifetimes(proof):
    owned = proof["owned"]
    descendants = proof["livePeerDescendants"]
    before, after = proof["live"], proof["afterCleanup"]
    require(owned["target"][0] != owned["adapter"][0]
            and all(pid in descendants and before[role]["pid"] == after[role]["pid"] == pid
                    and before[role]["live"] and before[role]["birth"] == birth
                    and not (after[role]["live"] and after[role]["birth"] == birth)
                    for role, (pid, birth) in owned.items())
            and proof["exitBarrierReleased"] is False,
            "The v1 launch did not prove both original peer descendants alive and then gone with exit held")
    neighbor = proof["neighbor"]
    prior, following = neighbor["before"], neighbor["after"]
    require(prior["live"] and following["live"] and prior["pid"] == following["pid"]
            and prior["birth"] == following["birth"] and prior["parent"] == following["parent"] == proof["driverPid"]
            and prior["pid"] not in descendants and prior["pid"] not in proof["afterCleanupPeerDescendants"]
            and neighbor["exitBarrierReleased"] is False,
            "The v1 launch did not preserve the independently owned neighbor")


def peer_descendants(family, peer):
    process = family.process(peer.pid)
    require(peer.returncode is None and process.is_running() and not peer.stdin.is_closing(),
            "The original MCP peer did not stay live with input open")
    return [child.pid for child in process.children(recursive=True)]


def read_v1_target_inputs(process, target, cwd, expected_env):
    pid, birth = target
    try:
        original = process(pid)
        if original.create_time() != birth or original.status() == psutil.STATUS_ZOMBIE:
            return None
        observed_cwd = original.cwd()
        env = original.environ()
        markers = {key: env[key] for key in expected_env if key in env}
        current = process(pid)
        if (current.create_time() == birth and current.is_running() and current.status() != psutil.STATUS_ZOMBIE
                and Path(observed_cwd) == cwd and markers == expected_env):
            return {"cwd": observed_cwd, "env": markers}
    except (OSError, psutil.Error):
        return None
    return None


def stock_launch_phase(path: Path) -> dict:
    try:
        with path.open("rb") as stream:
            payload = stream.read(256 * 1024 + 1)
    except FileNotFoundError:
        return {"observed": False}
    except OSError as exc:
        return {"observed": False, "readError": type(exc).__name__}
    commands = {"initialize", "launch", "configurationDone", "terminate", "disconnect"}
    entries = []
    requests = {}
    ignored_incomplete = 0
    for line in payload.splitlines(keepends=True):
        if not line.endswith(b"\n"):
            ignored_incomplete += 1
            break
        prefix = line[:7]
        if prefix not in (b"-> (C) ", b"<- (R) ", b"<- (E) "):
            continue
        try:
            message = json.loads(line[7:])
        except (ValueError, UnicodeError):
            ignored_incomplete += 1
            continue
        if not isinstance(message, dict):
            continue
        command = message.get("command")
        if prefix == b"-> (C) " and isinstance(command, str) and command in commands:
            sequence = message.get("seq")
            if type(sequence) is int:
                requests[sequence] = command
                entries.append({"kind": "request", "seq": sequence, "command": command})
        elif prefix == b"<- (R) " and type(sequence := message.get("request_seq")) is int:
            if sequence in requests and requests[sequence] == command and type(message.get("success")) is bool:
                entries.append({"kind": "response", "requestSeq": sequence, "command": command, "success": message["success"]})
        elif prefix == b"<- (E) " and message.get("event") in ("process", "continued", "stopped", "exited", "terminated"):
            event = {"kind": "event", "event": message["event"]}
            body = message.get("body")
            if event["event"] == "process" and isinstance(body, dict) and type(body.get("systemProcessId")) is int:
                event["pid"] = body["systemProcessId"]
            entries.append(event)
    return {"observed": True, "truncated": len(payload) > 256 * 1024, "ignoredIncomplete": ignored_incomplete,
            "entries": entries}


def stock_phase_launcher(cwd: Path, adapter: Path) -> Path:
    launch = cwd / "stock-phase-launch"
    engine = cwd / "stock-engine.log"
    with open(engine, "xb", opener=lambda path, flags: os.open(path, flags, 0o600)):
        pass
    command = f'exec {shlex.quote(str(adapter))} {shlex.quote(f"--engineLogging={engine}")} "$@"'
    with open(launch, "x", encoding="utf8", newline="\n", opener=lambda path, flags: os.open(path, flags, 0o700)) as script:
        script.write(f"#!/bin/sh\n{command}\n")
    return launch


async def read_v1_launch_result(call, run_id, proof, observe_timeout=None):
    async def read(record, name, label, **kwargs):
        record["requestedAt"] = monotonic()
        try:
            record["reply"] = await call(name, label, **kwargs)
            return record["reply"]
        finally:
            record["returnedAt"] = monotonic()

    wait_record = proof["wait"] = {}
    wait = data(await read(wait_record, "runtime_smoke_wait_for_result", "v1-launch-wait",
                           run_id=run_id, timeout_ms=12000))
    result_record = proof["result"] = {}
    result = data(await read(result_record, "runtime_smoke_get_result", "v1-launch-result", run_id=run_id))
    expired = (wait.get("reason") == "runtime smoke wait timed out" and wait.get("status") == "BLOCKED"
               and wait.get("lifecycle_status") == "RUNNING" and wait.get("run_id") == run_id
               and wait.get("final") is False)
    if (observe_timeout is not None and expired and result.get("status") == "RUNNING"
            and result.get("run_id") == run_id and result.get("final") is False):
        observe_timeout()
        status = proof["cleanupStatus"] = {}
        try:
            async with asyncio.timeout(2):
                await read(status, "cleanup_processes", "v1-launch-timeout-process-status", force=False)
        except (TimeoutError, OSError, ValueError) as exc:
            status["failure"] = type(exc).__name__
        # Two server waits cross the first 30-second DAP deadline without exceeding the wire's 15-second read.
        late = proof["lateWaits"] = []
        for attempt in (1, 2):
            receipt = {}
            late.append(receipt)
            try:
                reply = await read(receipt, "runtime_smoke_wait_for_result", f"v1-launch-late-wait-{attempt}",
                                   run_id=run_id, timeout_ms=12000)
            except (TimeoutError, OSError, ValueError) as exc:
                receipt["failure"] = type(exc).__name__
                break
            outcome = reply.get("data") or {}
            if (outcome.get("final") is not False or outcome.get("run_id") != run_id
                    or outcome.get("reason") != "runtime smoke wait timed out"):
                break
    if observe_timeout is not None and expired and result.get("run_id") == run_id and result.get("final") is True:
        raise ValueError(f"The durable v1 launch settled only after the original wait timed out: {result}")
    return result


async def exercise_v1_launch(call, family, peer, workspace, program, evidence, adapter, environment, mode,
                             *, diagnostic=False):
    durable = mode == "durable"
    nonce, neighbor_nonce = uuid4().hex, uuid4().hex
    identity = workspace / f"{nonce}.identity"
    neighbor_paths = {stage: workspace / f"{neighbor_nonce}.{stage}" for stage in ("identity", "after", "exit")}
    marker = f"source=oracle reason=ready marker={neighbor_nonce}"
    launch_cwd = workspace / "fixture-cwd"
    launch_cwd.mkdir()
    launch = {"program": str(program), "cwd": str(launch_cwd),
              "env": {"NCD042_OUTPUT_DIR": str(workspace), "NCD042_OUTPUT_NONCE": nonce}}
    plan = {"schema": "netcoredbg.runtime_smoke.v1",
            "assertions": [{"op": "debug.output_assert_since", "checkpoint": "before", "regex": False,
                            "forbidden": [marker]}],
            "teardown": {"stop_debug": "graceful", "reset_runtime_smoke": True}}
    plan_record = evidence / "v1-launch-plan.json"
    if durable:
        plan["steps"] = [{"op": "launch", "program": str(program),
                          "args": {**launch, "program": str(program.with_name("must-not-launch.dll")), "args": []}}]
        path = program.parents[3] / f"{nonce}-v1-launch.json"
        save(path, plan)
        plan_record.write_bytes(path.read_bytes())
        arguments = {"plan_path": str(path)}
        source = {"kind": "file", "path": str(path.resolve()), "format": "json"}
    else:
        plan["launch"] = launch
        save(plan_record, plan)
        arguments = {"plan": plan}
        source = None

    stdout = evidence / "neighbor-stdout.log"
    stderr = evidence / "neighbor-stderr.log"
    command = [environment["DOTNET_HOST_PATH"], str(program)]
    sibling = {"nonce": neighbor_nonce, "command": command, "forced": False}
    proof = {"mode": mode, "nonce": nonce, "peerPid": peer.pid, "driverPid": family.owner, "neighbor": sibling}
    execution = neighbor = None
    if diagnostic:
        peer_identity = process_observation(family, peer.pid)

    def observe_timeout():
        proof["atTimeout"] = snapshot = {"sampledAt": monotonic(), "inputOpen": not peer.stdin.is_closing(),
                                        "fixtureIdentityPublished": identity.exists()}
        snapshot["stockProtocol"] = stock_launch_phase(workspace / "stock-engine.log")
        identities = {"peer": (peer.pid, peer_identity["birth"]), **proof.get("owned", {})}
        if "sessionHost" in proof:
            identities["sessionHost"] = proof["sessionHost"]
        for role, (pid, birth) in identities.items():
            try:
                row = snapshot[role] = process_observation(family, pid)
            except (OSError, psutil.Error) as exc:
                snapshot[role] = {"pid": pid, "originalBirth": birth, "unavailable": type(exc).__name__}
                continue
            row["originalBirth"] = birth
            if row["live"] and row["birth"] == birth:
                try:
                    wchan = Path(f"/proc/{pid}/wchan").read_text(encoding="ascii").strip()
                    if wchan not in {"", "0"} and family.process(pid).create_time() == birth:
                        row["wchan"] = wchan
                except (OSError, psutil.Error):
                    pass

    async def execute():
        if not durable:
            return data(await call("run_runtime_smoke", "v1-launch-inline", **arguments))
        admission = data(await call("runtime_smoke_run_plan", "v1-launch-admit", **arguments))
        run_id = proof["runId"] = admission.get("run_id")
        require(isinstance(run_id, str) and bool(run_id) and admission["validation"]["plan_source"] == source,
                f"The durable v1 launch did not admit the validated JSON file: {admission}")
        return await read_v1_launch_result(call, run_id, proof, observe_timeout if diagnostic else None)

    try:
        data(await call("get_debug_state", "v1-launch-initial-idle"), state="idle")
        require_bound_status(await call("output_checkpoint", "v1-launch-checkpoint", name="before"), "PASS")
        empty = data(await call("output_assert_since", "v1-launch-empty-checkpoint", checkpoint="before"))
        require(empty["status"] == "PASS" and empty["searched_range"]["line_count"] == 0,
                "The v1 launch checkpoint was not empty while idle")
        initial_children = set(peer_descendants(family, peer))
        family.begin()
        async with family.monitor_shutdown():
            validation = data(await call("runtime_smoke_validate_plan", "v1-launch-validate", **arguments))
        complete = family.sample(program)
        proof["afterValidation"] = {"identityCreated": identity.exists(), "targets": family.current_targets(),
                                    "adapters": family.current_adapters(str(adapter)),
                                    "newPeerDescendants": sorted(set(peer_descendants(family, peer)) - initial_children)}
        require(validation["can_run"] is True and validation["status"] == "PASS"
                and validation["validation_errors"] == [] and not validation.get("run_id") and complete
                and not any(proof["afterValidation"].values()),
                f"Validation did not admit the v1 plan without launching it: {validation}")
        if durable:
            require(validation["plan_source"] == source, "Validation did not read the original JSON plan")

        with stdout.open("xb") as out, stderr.open("xb") as err:
            neighbor = await asyncio.create_subprocess_exec(
                *command, cwd=program.parent, stdin=asyncio.subprocess.DEVNULL, stdout=out, stderr=err,
                env={**environment, "NCD042_OUTPUT_DIR": str(workspace), "NCD042_OUTPUT_NONCE": neighbor_nonce,
                     "NCD042_SMOKE_ORACLE": "1"},
            )
        async with asyncio.timeout(8):
            while stdout.read_bytes().splitlines()[-1:] != [b"NCD042 before barrier"]:
                require(neighbor.returncode is None, "The independent fixture exited before its barrier")
                await asyncio.sleep(.035)
        pid, ticks = map(int, neighbor_paths["identity"].read_text(encoding="utf-8").split())
        sibling["fixtureTicks"] = ticks
        sibling["before"] = process_observation(family, neighbor.pid)
        require(pid == neighbor.pid and sibling["before"]["live"]
                and abs(sibling["before"]["birth"] - ticks / 10_000_000) < 1,
                "The independent fixture did not report its own lifetime")
        neighbor_paths["after"].touch(exist_ok=False)
        async with asyncio.timeout(8):
            while not (stdout.read_bytes().splitlines()[-2:] == [marker.encode(), b"NCD042 after barrier"]
                       and stderr.read_bytes().splitlines()[-1:] == [b"NCD042 final stderr"]):
                require(neighbor.returncode is None, "The independent fixture exited before publishing its marker")
                await asyncio.sleep(.035)
        sibling["markerObservedAt"] = monotonic()

        require(family.sample(program), "Could not enumerate the baseline tree before v1 launch")
        family.begin()
        proof["launchRequestedAt"] = monotonic()
        execution = asyncio.create_task(execute())
        while not execution.done():
            if family.sample(program):
                targets = family.current_targets()
                adapters = family.current_adapters(str(adapter))
                require(len(targets) <= 1 and len(adapters) <= 1, "The v1 plan launched a second debugger family")
                if targets and adapters and "owned" not in proof:
                    owned = {"target": targets[0], "adapter": adapters[0]}
                    live = {name: process_observation(family, key[0]) for name, key in owned.items()}
                    descendants = peer_descendants(family, peer)
                    if all(live[name]["live"] and live[name]["birth"] == birth and pid in descendants
                           for name, (pid, birth) in owned.items()):
                        proof.update(owned=owned, live=live, livePeerDescendants=descendants, aliveObservedAt=monotonic())
                        if diagnostic and live["adapter"]["parent"] in descendants:
                            host = process_observation(family, live["adapter"]["parent"])
                            if host["live"]:
                                proof["sessionHost"] = (host["pid"], host["birth"])
                if "owned" in proof and "launchInputs" not in proof:
                    observed = read_v1_target_inputs(family.process, proof["owned"]["target"], launch_cwd, launch["env"])
                    if observed is not None:
                        proof["launchInputs"] = observed
            # The v1 plan does not wait for console output. Observe the family while the call is in flight.
            await asyncio.wait({execution}, timeout=.01)
        result = await execution
        require_v1_launch(result, program, phase="step" if durable else "launch", run_id=proof.get("runId"))
        require("owned" in proof, "The v1 launch returned without an independently observed target and stock adapter")
        require("launchInputs" in proof, "The original live v1 target did not prove its requested cwd and two fixture markers")
        require(family.current_targets() == [proof["owned"]["target"]]
                and family.current_adapters(str(adapter)) == [proof["owned"]["adapter"]],
                "The v1 launch did not use one original debugger family")
        receipt = identity.read_text(encoding="utf-8") if identity.exists() else ""
        if receipt.endswith("\n"):
            pid, ticks = map(int, receipt.split())
            observed_pid, birth = proof["owned"]["target"]
            require(pid == observed_pid and abs(birth - ticks / 10_000_000) < 1,
                    "The application identity did not match the observed v1 target")
            proof["fixtureTicks"] = ticks
        async with asyncio.timeout(5):
            while True:
                after = proof["afterCleanup"] = {name: process_observation(family, key[0])
                                                 for name, key in proof["owned"].items()}
                if not any(after[name]["live"] and after[name]["birth"] == birth
                           for name, (_, birth) in proof["owned"].items()):
                    break
                await asyncio.sleep(.035)
        proof["goneBeforeEofAt"] = monotonic()
        proof["afterCleanupPeerDescendants"] = peer_descendants(family, peer)
        proof["exitBarrierReleased"] = (workspace / f"{nonce}.exit").exists()
        require(proof["goneBeforeEofAt"] - proof["launchRequestedAt"] < 35,
                "The v1 fixture could have self-exited rather than being stopped by the plan")
        data(await call("get_debug_state", "v1-launch-idle-before-eof"), state="idle")
        reset = data(await call("output_assert_since", "v1-launch-reset-checkpoint", checkpoint="before"))
        require(reset["status"] == "FAIL" and reset["reason"] == "output checkpoint not found",
                "Declared v1 cleanup did not reset the idle output checkpoint")

        sibling["after"] = process_observation(family, neighbor.pid)
        sibling["exitBarrierReleased"] = neighbor_paths["exit"].exists()
        require_v1_launch_lifetimes(proof)
        neighbor_paths["exit"].touch(exist_ok=False)
        sibling["exitReleasedAt"] = monotonic()
        sibling["exit"] = await neighbor.wait()
        require(sibling["exit"] == 0, "The independent fixture did not exit after its own release")
        return proof
    finally:
        if execution is not None:
            if not execution.done():
                execution.cancel()
            await asyncio.gather(execution, return_exceptions=True)
        if neighbor is not None and neighbor.returncode is None:
            try:
                neighbor.kill()
            except ProcessLookupError:
                pass
            else:
                sibling["forced"] = True
            sibling["exit"] = await neighbor.wait()
        save(evidence / "v1-launch-observations.json", proof)


def require_v1_scope_breakpoint(points, source, line):
    require(len(points) == 1, "Expected one exact verified breakpoint in the original session")
    file, rows = next(iter(points.items()))
    require(Path(file).resolve() == source.resolve() and len(rows) == 1,
            f"Expected one exact verified breakpoint on {source}:{line}, got {points}")
    point = rows[0]
    require(point["line"] == line and point["dap_line"] in (None, line) and point["verified"] is True
            and point["condition"] is None and point["hit_count"] == 0,
            f"Expected an exact verified breakpoint on {source}:{line}, got {point}")


def require_v1_scope_result(result, actual_pid, expected_pid, *, run_id=None):
    negative = run_id is not None
    status = "FAIL" if negative else "PASS"
    reason = "debug freshness mismatch" if negative else "runtime smoke scenario passed"
    phases = [("freshness", "verify_debug_freshness", status)]
    if not negative:
        phases.insert(0, ("preflight", "debug_hygiene_preflight", "PASS"))
    steps = result["completed_steps"]
    require(result["status"] == status and result["reason"] == reason and result["failed_assertions"] == []
            and result["action_count"] == len(phases)
            and [(step["phase"], step["name"], step["status"]) for step in steps] == phases,
            f"Unexpected v1 scope operation result: {result}")
    if negative:
        require(actual_pid != expected_pid and result["run_id"] == run_id and result["final"] is True
                and result["lifecycle_status"] == "FAIL" and not result.get("stopped"),
                "The v1 scope mismatch was not the original, uncancelled durable result")
    else:
        preflight = steps[0]["result"]
        require(preflight["status"] == "PASS" and preflight["cleared"]["breakpoints"] == 1
                and preflight["remaining_breakpoints"] == preflight["cleanup_errors"] == [],
                f"The v1 scope preflight did not acknowledge removal of the original breakpoint: {preflight}")
    freshness = steps[-1]["result"]
    process = freshness["process"]
    mismatches = [{"kind": "process_id_mismatch", "expected": expected_pid, "actual": actual_pid}] if negative else []
    require(freshness["status"] == status and process["process_id"] == actual_pid
            and process["expected_process_id"] == expected_pid and freshness["warnings"] == []
            and freshness["mismatches"] == mismatches,
            f"The v1 scope freshness result did not distinguish the original target and expected PID: {freshness}")
    cleanup = result["cleanup"]
    require(cleanup["status"] == "PASS" and cleanup["attempted"] == cleanup["failures"] == []
            and cleanup["debug_stop"] is None,
            f"The v1 scope plan reported an unexpected cleanup action: {cleanup}")
    return freshness


def require_v1_scope_modules(modules, inventory):
    def identities(records):
        return Counter((row["name"], Path(row["path"]).resolve() if row["path"] else None) for row in records)

    records = modules["records"]
    require(modules["expected"] == [] and modules["count"] == len(records) == inventory["count"]
            and identities(records) == identities(inventory["modules"])
            and modules["paths"] == [row["path"] for row in records if row["path"]]
            and modules["names"] == sorted({(row["name"] or "").casefold() for row in records}),
            "Freshness evidence disagreed with the original session module inventory")


async def exercise_v1_scope(call, wire, family, workspace, program, evidence, adapter, target, ticks, nonce,
                            launched_at, before_out, wait_outputs):
    source = program.parents[3] / "Program.cs"
    marker = "NCD042 after barrier"
    lines = [line for line, text in enumerate(source.read_text(encoding="utf-8").splitlines(), 1)
             if text.strip() == f'Console.WriteLine("{marker}");']
    after_path, exit_path = (workspace / f"{nonce}.{phase}" for phase in ("after", "exit"))
    proof = {"nonce": nonce, "fixtureTicks": ticks, "launchRequestedAt": launched_at,
             "source": str(source), "sourceLines": lines, "beforeStdout": before_out, "peerPid": wire.process.pid}

    def observe_owned(stage, *, live, after):
        children = peer_descendants(family, wire.process)
        rows = {role: process_observation(family, pid) for role, (pid, _) in owned.items()}
        proof[stage] = {"processes": rows, "peerDescendants": children, "observedAt": monotonic(),
                        "afterReleased": after_path.exists(), "exitReleased": exit_path.exists()}
        require(proof[stage]["afterReleased"] is after and not proof[stage]["exitReleased"],
                f"Wrong fixture barrier at {stage}")
        for role, (pid, birth) in owned.items():
            original_live = rows[role]["live"] and rows[role]["birth"] == birth
            require(original_live is live and (not live or pid in children),
                    f"Unexpected original {role} lifetime at {stage}: {rows[role]}")

    try:
        require(len(lines) == 1 and marker not in before_out, "The future breakpoint line was not uniquely identified")
        line = lines[0]
        require(family.sample(program) and family.current_targets() == [target],
                "Could not observe the original fixture family")
        adapters = family.current_adapters(str(adapter))
        require(len(adapters) == 1 and adapters[0][0] != target[0],
                f"Expected one distinct stock adapter for the original fixture, got {adapters}")
        adapter_id = adapters[0]
        owned = proof["owned"] = {"target": target, "adapter": adapter_id}
        observe_owned("beforeArm", live=True, after=False)
        armed = data(await call("add_breakpoint", "v1-scope-arm", file=str(source), line=line), state="running")
        require(Path(armed["file"]).resolve() == source.resolve() and armed["line"] == line,
                f"Breakpoint write did not acknowledge the original source line: {armed}")
        points = data(await call("list_breakpoints", "v1-scope-armed"), state="running")
        require_v1_scope_breakpoint(points, source, line)

        plan = {"schema": "netcoredbg.runtime_smoke.v1", "cleanup": {"reset_runtime_smoke": False},
                "freshness": {"expected_process_id": target[0]}}
        positive = {**plan, "preflight": {"file": str(source), "clear_breakpoints": True, "clear_trace_log": False}}
        negative = {**plan, "freshness": {"expected_process_id": adapter_id[0]}}
        save(evidence / "v1-scope-positive-plan.json", positive)
        save(evidence / "v1-scope-negative-plan.json", negative)
        validation = data(await call("runtime_smoke_validate_plan", "v1-scope-validate", plan=positive))
        require(validation["can_run"] is True and validation["status"] == "PASS"
                and validation["validation_errors"] == [] and not validation.get("run_id"),
                f"Validation did not admit the v1 scope plan without running it: {validation}")
        after_validation = data(await call("list_breakpoints", "v1-scope-after-validation"), state="running")
        require(after_validation == points, "Validation changed the original verified breakpoint")
        observe_owned("afterValidation", live=True, after=False)

        result = data(await call("run_runtime_smoke", "v1-scope-positive", plan=positive))
        require_v1_scope_result(result, target[0], target[0])
        require(data(await call("list_breakpoints", "v1-scope-after-preflight"), state="running") == {},
                "The original breakpoint was still listed after v1 preflight")
        observe_owned("beforeAfterRelease", live=True, after=False)
        after_path.touch(exist_ok=False)
        proof["afterReleasedAt"] = monotonic()
        stdout, stderr = await wait_outputs(marker, "NCD042 final stderr")
        proof["afterOutput"] = {"stdout": stdout, "stderr": stderr}
        data(await call("get_debug_state", "v1-scope-running-past-breakpoint"), state="running")
        observe_owned("pastBreakpoint", live=True, after=True)

        admission = data(await call("runtime_smoke_run_plan", "v1-scope-admit-negative", plan=negative))
        run_id = proof["runId"] = admission.get("run_id")
        require(isinstance(run_id, str) and bool(run_id) and admission["validation"]["can_run"] is True,
                f"The negative v1 scope plan was not admitted: {admission}")
        await call("runtime_smoke_wait_for_result", "v1-scope-wait-negative", run_id=run_id, timeout_ms=10000)
        result = data(await call("runtime_smoke_get_result", "v1-scope-final-negative", run_id=run_id))
        freshness = require_v1_scope_result(result, target[0], adapter_id[0], run_id=run_id)
        inventory = data(await call("get_modules", "v1-scope-module-inventory"), state="running")
        require_v1_scope_modules(freshness["modules"], inventory)
        data(await call("get_debug_state", "v1-scope-running-before-owner-stop"), state="running")
        observe_owned("beforeOwnerStop", live=True, after=True)
        proof["ownerStop"] = await stop_output_fixture(call, family, target, ticks, nonce)
        async with asyncio.timeout(5):
            while True:
                remaining = process_observation(family, adapter_id[0])
                if not remaining["live"] or remaining["birth"] != adapter_id[1]:
                    break
                await asyncio.sleep(.035)
        observe_owned("afterOwnerStop", live=False, after=True)
        data(await call("get_debug_state", "v1-scope-idle-before-eof"), state="idle")
        return proof
    finally:
        save(evidence / "v1-scope-observations.json", proof)


def require_v2_preflight_result(result, run_id, nonce):
    require(result.get("run_id") == run_id and result.get("final") is True
            and result.get("status") == result.get("lifecycle_status") == "PASS" and not result.get("stopped"),
            f"The v2 preflight did not retain the original passing durable run: {result}")
    baseline = result["baseline"]
    steps = baseline["steps"]
    require(baseline["status"] == "PASS" and [(step["id"], step["kind"], step["status"]) for step in steps]
            == [("debug_preflight", "debug_hygiene_preflight", "PASS")],
            f"Wrong v2 preflight baseline status or step order: {baseline}")
    clear = steps[0]["result"]
    require(clear["status"] == "PASS" and clear["cleared"]["breakpoints"] == 1
            and clear["remaining_breakpoints"] == clear["cleanup_errors"] == [],
            f"The v2 preflight did not report clearing the original breakpoint: {clear}")
    (case,) = result["cases"]
    (transition,) = case["transitions"]
    (probe,) = transition["probes"]["after"]
    require(case["id"] == "run_probe" and transition["id"] == "probe"
            and case["status"] == transition["status"] == probe["status"] == result["cleanup"]["status"] == "PASS"
            and [action["status"] for action in transition["actions"]] == ["PASS"]
            and transition["probes"]["before"] == []
            and probe["path"] == "output.field.original" and probe["value"] == nonce,
            f"The v2 preflight did not observe the original fixture nonce in its after phase: {transition}")


def require_v2_preflight_output(paused, continued, marker):
    line_output = "NCD042 after barrier"
    require(paused[-1:] == [marker] and paused.count(marker) == 1 and line_output not in paused
            and continued == [*paused, line_output],
            "The v2 preflight did not cross the original line only after continue with the original output retained")


async def exercise_v2_preflight(call, wire, family, workspace, program, evidence, adapter, environment,
                                target, ticks, nonce, launched_at, read, wait_outputs):
    source = program.parents[3] / "Program.cs"
    lines = source.read_text(encoding="utf-8").splitlines()
    stage_line = lines.index('Console.Error.WriteLine("NCD042 final stderr");') + 1
    original_line = lines.index('Console.WriteLine("NCD042 after barrier");') + 1
    marker = f"source=oracle reason=ready marker={nonce}"
    after_path, exit_path = (workspace / f"{nonce}.{phase}" for phase in ("after", "exit"))
    proof = {"nonce": nonce, "fixtureTicks": ticks, "source": str(source), "stageLine": stage_line,
             "originalLine": original_line, "peerPid": wire.process.pid, "driverPid": family.owner,
             "launchRequestedAt": launched_at}
    neighbor = None
    neighbor_nonce = uuid4().hex
    neighbor_paths = {phase: workspace / f"{neighbor_nonce}.{phase}" for phase in ("identity", "after", "exit")}
    neighbor_proof = proof["neighbor"] = {"nonce": neighbor_nonce, "forced": False}
    stdout_log, stderr_log = evidence / "neighbor-stdout.log", evidence / "neighbor-stderr.log"

    def observe_original(stage, *, live):
        pids = peer_descendants(family, wire.process)
        rows = {role: process_observation(family, pid) for role, (pid, _) in owned.items()}
        proof[stage] = {"processes": rows, "peerDescendants": pids, "observedAt": monotonic()}
        require(all((rows[role]["live"] and rows[role]["birth"] == birth) is live
                    and (not live or pid in pids) for role, (pid, birth) in owned.items()),
                f"The original v2 preflight process lifetime changed at {stage}: {rows}")

    async def staged_frame(label):
        return top_fixture_frame(await call("get_call_stack", label, levels=1),
                                 lambda line: line == stage_line, source, lambda _: True)

    try:
        require(stage_line < original_line and family.sample(program) and family.current_targets() == [target],
                "Could not identify the original v2 preflight target and future breakpoint")
        (adapter_id,) = family.current_adapters(str(adapter))
        require(adapter_id[0] != target[0], "Expected a distinct stock debugger for v2 preflight")
        owned = proof["owned"] = {"target": target, "adapter": adapter_id}
        observe_original("beforeRelease", live=True)
        neighbor_cmd = [environment["DOTNET_HOST_PATH"], str(program)]
        with stdout_log.open("xb") as stdout, stderr_log.open("xb") as stderr:
            neighbor = await asyncio.create_subprocess_exec(
                *neighbor_cmd, cwd=program.parent, stdin=asyncio.subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                env={**environment, "NCD042_OUTPUT_DIR": str(workspace), "NCD042_OUTPUT_NONCE": neighbor_nonce,
                     "NCD042_SMOKE_ORACLE": "1"},
            )
        async with asyncio.timeout(8):
            while stdout_log.read_bytes().splitlines()[-1:] != [b"NCD042 before barrier"]:
                require(neighbor.returncode is None, "The independent fixture exited before its first barrier")
                await asyncio.sleep(.035)
        pid, neighbor_ticks = map(int, neighbor_paths["identity"].read_text(encoding="utf-8").split())
        before = neighbor_proof["before"] = process_observation(family, neighbor.pid)
        neighbor_proof["fixtureTicks"] = neighbor_ticks
        require(pid == neighbor.pid and before["live"] and before["parent"] == family.owner
                and abs(before["birth"] - neighbor_ticks / 10_000_000) < 1
                and pid not in peer_descendants(family, wire.process),
                "The independent fixture was not a live sibling outside the debugger family")

        require_bound_status(await call("output_checkpoint", "v2-preflight-checkpoint", name="before-release"), "PASS")
        for line, label in ((stage_line, "stage"), (original_line, "original")):
            data(await call("add_breakpoint", f"v2-preflight-arm-{label}", file=str(source), line=line), state="running")
        after_path.touch(exist_ok=False)
        proof["afterReleasedAt"] = monotonic()
        async with asyncio.timeout(8):
            while True:
                state = await call("get_debug_state", "v2-preflight-await-stage")
                data(state)
                if state["state"] == "stopped":
                    break
                await asyncio.sleep(.035)
        proof["stageFrame"] = await staged_frame("v2-preflight-stage-frame")
        paused_stdout, paused_stderr = await wait_outputs(marker, AFTER)
        proof["pausedOutput"] = {"stdout": paused_stdout, "stderr": paused_stderr}
        require("NCD042 after barrier" not in paused_stdout and not exit_path.exists(),
                "The future breakpoint line was reached before generated v2 preflight")
        data(await call("remove_breakpoint", "v2-preflight-remove-stage", file=str(source), line=stage_line), state="stopped")
        points = data(await call("list_breakpoints", "v2-preflight-before-validation"), state="stopped")
        require_v1_scope_breakpoint(points, source, original_line)

        arguments = {"debug_preflight": True, "probe": {"kind": "output.field", "name": "original",
                     "checkpoint": "before-release", "source": "oracle", "reason": "ready", "field": "marker"}}
        generated = {"schema": "netcoredbg.runtime_smoke.v2", "plan_name": "run-probe-original", "case_count": 1,
                     "transition_count": 1, "action_kind": "ui.noop", "probe_kind": "output.field",
                     "probe_name": "original", "probe_phase": "after", "debug_preflight": True}
        save(evidence / "v2-preflight-request.json", arguments)
        validation = data(await call("runtime_smoke_validate_probe", "v2-preflight-validate", **arguments))
        require(validation.get("can_run") is True and validation.get("run_created") is False
                and not validation.get("run_id") and validation.get("generated_plan") == generated,
                f"The released generated v2 preflight was not admitted without execution: {validation}")
        require(data(await call("list_breakpoints", "v2-preflight-after-validation"), state="stopped") == points,
                "Validation changed the original verified breakpoint")
        observe_original("afterValidation", live=True)

        admission = data(await call("runtime_smoke_run_probe", "v2-preflight-run", **arguments))
        run_id = proof["runId"] = admission.get("run_id")
        require(isinstance(run_id, str) and bool(run_id) and admission.get("run_created") is True
                and admission.get("generated_plan") == generated and admission["validation"]["can_run"] is True,
                f"The validated generated v2 preflight was not admitted: {admission}")
        await call("runtime_smoke_wait_for_result", "v2-preflight-wait", run_id=run_id, timeout_ms=8000)
        result = data(await call("runtime_smoke_get_result", "v2-preflight-result", run_id=run_id))
        require(data(await call("list_breakpoints", "v2-preflight-after-clear"), state="stopped") == {},
                f"The original breakpoint remained after the generated v2 preflight: {result}")
        proof["clearedFrame"] = await staged_frame("v2-preflight-cleared-frame")
        require((await read("stdout", label="v2-preflight-still-paused")).splitlines() == paused_stdout,
                "The original fixture crossed the future breakpoint before the consumer continued it")
        observe_original("beforeContinue", live=True)

        async with family.monitor_shutdown():
            resume = await wire.request_tool("v2-preflight-continue", "continue_execution")
            stdout, stderr = await wait_outputs("NCD042 after barrier", "NCD042 final stderr")
            proof["continuedOutput"] = {"stdout": stdout, "stderr": stderr}
            require_v2_preflight_output(paused_stdout, stdout, marker)
            require(stderr == [*paused_stderr, "NCD042 final stderr"] and not exit_path.exists(),
                    "Unexpected original output or released exit barrier after crossing the breakpoint")
            observe_original("pastBreakpoint", live=True)
            exit_path.touch(exist_ok=False)
            proof["exitReleasedAt"] = monotonic()
            terminal = await wire.take(resume)
            require("error" not in terminal and "protocolError" not in terminal
                    and (terminal.get("state") == "terminated"
                         or (terminal.get("state") == "running" and terminal.get("exit_code") == 0)),
                    f"The original fixture did not exit on its own release: {terminal}")
            require(data(await call("stop_debug", "v2-preflight-owner-stop")).get("success") is True,
                    "The original debugger did not settle after the fixture exited")
            async with asyncio.timeout(5):
                while any((row := process_observation(family, pid))["live"] and row["birth"] == birth
                          for pid, birth in owned.values()):
                    await asyncio.sleep(.035)
        observe_original("goneBeforeEof", live=False)
        data(await call("get_debug_state", "v2-preflight-idle-before-eof"), state="idle")
        after = neighbor_proof["after"] = process_observation(family, neighbor.pid)
        require(after["live"] and after["birth"] == before["birth"] and after["parent"] == family.owner
                and neighbor.pid not in peer_descendants(family, wire.process)
                and not any(neighbor_paths[phase].exists() for phase in ("after", "exit")),
                "The original cleanup affected the independent fixture or released its barriers")
        neighbor_paths["after"].touch(exist_ok=False)
        neighbor_paths["exit"].touch(exist_ok=False)
        neighbor_proof["exit"] = await neighbor.wait()
        require(neighbor_proof["exit"] == 0
                and f"source=oracle reason=ready marker={neighbor_nonce}".encode() in stdout_log.read_bytes().splitlines(),
                "The independent fixture did not emit its distinct nonce and exit after release")
        require_v2_preflight_result(result, run_id, nonce)
        return proof
    finally:
        if neighbor is not None and neighbor.returncode is None:
            try:
                neighbor.kill()
            except ProcessLookupError:
                pass
            else:
                neighbor_proof["forced"] = True
            neighbor_proof["exit"] = await neighbor.wait()
        save(evidence / "v2-preflight-observations.json", proof)


async def exercise_launch_diagnostic(call, family, peer, workspace, program, evidence, adapter):
    project = program.parents[3]
    nonce = uuid4().hex
    relative = f"launch-diagnostic-{nonce}"
    directory = project / relative
    directory.mkdir()
    stale, fresh = directory / "older.json", directory / "live-report.json"
    identity = workspace / f"{nonce}.identity"
    save(stale, {"schema": SCHEMA, "app": {"name": "StaleApp"}, "status": "PASS", "observations": []})
    os.utime(stale, ns=(1_700_000_000_000_000_000,) * 2)
    plan = {"schema": "netcoredbg.runtime_smoke.v2", "baseline": {"steps": [{
        "kind": "isolated_profile.launch", "app_diagnostics": {"evidence_dir": relative}, "launch": {
            "program": str(program), "cwd": str(project), "pre_build": False,
            "env": {"NCD042_OUTPUT_DIR": str(workspace), "NCD042_OUTPUT_NONCE": nonce, "NCD044_PUBLISH_LAUNCH_DIAGNOSTIC": "1"},
        },
    }]}, "cases": [{"id": "owned-launch-diagnostic", "transitions": [{
        "action": {"kind": "wait", "idle_ms": 750}, "settle": {"idle_ms": 0}, "probes": [{
            "kind": "app_diagnostics", "phase": "after", "schema": SCHEMA, "app": {"name": "declared"},
            "status": "PASS", "observations": [], "redaction": {"omit_fields": ["raw_tree"]},
            "limits": {"max_text_length": 240, "max_list_items": 8, "max_json_bytes": 32768},
        }],
    }]}], "cleanup": {"steps": [{"kind": "debug.stop"}, {"kind": "process.registry.assert_empty"}]}}
    save(evidence / "launch-diagnostics-plan.json", plan)
    (evidence / "stale.json").write_bytes(stale.read_bytes())
    validation = data(await call("runtime_smoke_validate_plan", "launch-diagnostic-validate", plan=plan))
    require(validation["can_run"] is True and not validation.get("run_id") and not identity.exists() and not fresh.exists(),
            f"Validation did not admit the original unpublished launch diagnostic: {validation}")
    family.begin()
    run = asyncio.create_task(call("run_runtime_smoke", "launch-diagnostic-run", plan=plan))
    try:
        async with family.monitor_shutdown():
            while not fresh.is_file() or not identity.is_file():
                family.sample(program)
                require(not run.done(), f"Plan ended before its owned application published: {run.result() if run.done() else ''}")
                await asyncio.sleep(.025)
            pid, birth_ticks = map(int, identity.read_text(encoding="utf-8").split())
            actual = process_observation(family, pid)
            family.sample(program)
            (target,) = family.current_targets()
            (adapter_id,) = family.current_adapters(str(adapter))
            require(actual["live"] and target[0] == pid and actual["birth"] == target[1]
                    and abs(actual["birth"] - birth_ticks / 10_000_000) < 1
                    and {pid, adapter_id[0]}.issubset(peer_descendants(family, peer)),
                    "The diagnostic publisher was not the original live owned target")
            published = json.loads(fresh.read_bytes())
            save(evidence / "fresh.json", published)
            result = data(await run)
            (case,) = result["cases"]
            (transition,) = case["transitions"]
            (probe,) = transition["probes"]["after"]
            value = probe["value"]
            source = value["poll"]
            advertised = f"{relative}/app-diagnostics.json"
            publication = published["observations"][0]["value"]
            require(result["status"] == probe["status"] == "PASS" and value["observations"] == published["observations"]
                    and published["app"]["process_id"] == pid and publication["advertisedPath"] == advertised
                    and publication["advertisedDirectory"] == relative and publication["launchNonce"] == nonce
                    and result["diagnostic_launch"]["evidence"]["path"] == advertised
                    and source["observed"] is True and source["matched_path"] == str(fresh.resolve())
                    and source["since"] == {"name": stale.name, "mtime_ns": stale.stat().st_mtime_ns}
                    and value["freshness"]["status"] == "PASS", "Launch did not return the original fresh application diagnostic")
            require(result["cleanup"]["status"] == "PASS" and result["cleanup"]["process_registry_after"] == 0
                    and not identity.with_suffix(".after").exists(), "The original plan reported incomplete cleanup or target release")
            async with asyncio.timeout(5):
                while any((row := process_observation(family, pid))["live"] and row["birth"] == birth
                          for pid, birth in (target, adapter_id)):
                    await asyncio.sleep(.035)
            peer_descendants(family, peer)
            return {"target": target, "adapter": adapter_id, "fixtureTicks": birth_ticks,
                    "live": actual, "result": result, "marker": publication["marker"]}
    finally:
        if not run.done():
            run.cancel()
            await asyncio.gather(run, return_exceptions=True)


async def exercise(wire, family, workspace: Path, program: Path | None, side, evidence, journey, *, adapter, environment,
                   mode=None, diagnostic=False, neighbor_program=None):
    ids = count(1)

    owner = custody.OWNER if journey == custody.JOURNEY else None

    async def call(name, label=None, /, *, mux_owner=owner, **args):
        return await wire.tool(f"{next(ids)}:{label or name}", name, mux_owner=mux_owner, **args)

    if journey == DIRECTORY_POLL:
        return await exercise_directory_poll(call, workspace / "project", evidence)
    assert program is not None
    if journey == LAUNCH_DIAGNOSTICS:
        return await exercise_launch_diagnostic(call, family, wire.process, workspace, program, evidence, adapter)
    if journey in (BASELINE_LAUNCH, BASELINE_BUILD):
        proof = await exercise_baseline_launch(call, family, wire.process, workspace, program, evidence, adapter,
                                               environment, mode, neighbor_program=neighbor_program,
                                               hold_diagnostic_reader=diagnostic and journey == BASELINE_LAUNCH)
        if journey == BASELINE_BUILD:
            path = Path(proof["planPath"]) if mode == "plan-file" else None
            if path is not None:
                require(path.read_bytes() == (evidence / path.name).read_bytes(), "The admitted build plan file changed")
            require_baseline_build_requests(wire.frames, program.parents[3] / f"{FIXTURE}.csproj", program, plan_path=path)
        return proof
    if journey == V1_LAUNCH:
        return await exercise_v1_launch(call, family, wire.process, workspace, program, evidence, adapter, environment,
                                        mode, diagnostic=diagnostic)

    nonce = uuid4().hex
    identity = workspace / f"{nonce}.identity"

    async def read(category=None, *, label=None, **args):
        return data(await call("get_output", label, category=category, **args))["output"]

    async def wait_outputs(stdout, stderr):
        async with asyncio.timeout(12):
            while True:
                family.sample(program)
                out = (await read("stdout")).splitlines()
                err = (await read("stderr")).splitlines()
                if out and out[-1] == stdout and err and err[-1] == stderr:
                    return out, err
                await asyncio.sleep(0.035)

    project = program.parents[3]
    oracle_output = journey in ("mixed-output-oracle", "output-phases", V1_OUTPUT, V2_PREFLIGHT)
    launch_env = {"NCD042_OUTPUT_DIR": str(workspace), "NCD042_OUTPUT_NONCE": nonce,
                  "NCD042_SMOKE_ORACLE": "1" if oracle_output else "0"}
    if journey == V1_OUTPUT:
        data(await call("get_debug_state", "v1-initial-idle"), state="idle")
        require_bound_status(await call("output_checkpoint", "v1-before-launch", name="before"), "PASS")
        empty = data(await call("output_assert_since", "v1-empty-before-launch", checkpoint="before"))
        require(empty["status"] == "PASS" and empty["searched_range"]["line_count"] == 0 and not identity.exists(),
                "The idle checkpoint did not start with an empty range")
    if journey in ("app-diagnostics", cursors.JOURNEY):
        launch_env["NCD044_DIAGNOSTIC_FILE"] = str(project / f"{nonce}.diagnostic.json")
    if journey == cursors.JOURNEY:
        launch_env["NCD045_CURSOR_CONTROL"] = "1"
    launched_at = monotonic()
    family.begin()
    started = data(
        await call(
            "start_debug",
            program=str(program),
            cwd=str(program.parent),
            pre_build=False,
            stop_at_entry=False,
            env=launch_env,
        )
    )
    require(started.get("success") is True, "Could not launch the isolated output fixture")
    before_out, before_err = await wait_outputs("NCD042 before barrier", "NCD042 before stderr")
    pid_text, ticks_text = identity.read_text(encoding="utf-8").split()
    pid, ticks = int(pid_text), int(ticks_text)
    targets = family.current_targets()
    require(
        len(targets) == 1 and targets[0][0] == pid and abs(targets[0][1] - ticks / 10_000_000) < 1,
        "Output was not independently produced by the admitted target",
    )
    target = targets[0]
    if journey == "app-diagnostics":
        (workspace / f"{nonce}.after").touch(exist_ok=False)
        await exercise_diagnostics(call, project, workspace, evidence, nonce, pid)
        return await stop_output_fixture(call, family, target, ticks, nonce)
    require(
        before_out == [BEFORE, "NCD042 before barrier"] and before_err == ["NCD042 before stderr"],
        "Unexpected early output or category",
    )

    if journey == custody.JOURNEY:
        return await custody.exercise(call, family, program, workspace, evidence, target, ticks, nonce, wait_outputs, stop_output_fixture)

    if journey == cursors.JOURNEY:
        proof = await cursors.exercise_live_sources(call, program, workspace, evidence, nonce, pid,
                                                   (before_out, before_err), wait_outputs)
        cleanup = await stop_output_fixture(call, family, target, ticks, nonce)
        return {**cleanup, "cursors": proof}

    if journey == "smoke-owned-cleanup":
        return await exercise_owned_cleanup(
            call, family, wire.process, workspace, program, evidence, adapter, environment, target, ticks, nonce, launched_at,
        )

    if journey == V1_SCOPE:
        return await exercise_v1_scope(call, wire, family, workspace, program, evidence, adapter, target, ticks, nonce,
                                       launched_at, before_out, wait_outputs)

    if journey == V2_PREFLIGHT:
        return await exercise_v2_preflight(call, wire, family, workspace, program, evidence, adapter, environment,
                                           target, ticks, nonce, launched_at, read, wait_outputs)

    if journey != V1_OUTPUT:
        require_bound_status(await call("output_checkpoint", "mark-middle", name="middle"), "PASS")
        require_bound_status(
            await call("output_assert_since", "before-forbidden", checkpoint="middle", forbidden=[BEFORE], regex=False),
            "PASS",
        )
    (workspace / f"{nonce}.after").touch(exist_ok=False)
    stdout, stderr = await wait_outputs("NCD042 after barrier", "NCD042 final stderr")
    require(stderr == [*before_err, AFTER, "NCD042 final stderr"], "Wrong real stderr ordering")
    expected = [
        *before_out,
        BEFORE,
        *(f"NCD042 sample-{i:02} Σ" for i in range(1, 53)),
        "NCD042 after barrier",
    ]
    marker = f"source=oracle reason=ready marker={nonce}"
    if oracle_output:
        expected.insert(-1, marker)
    require(stdout == expected, "Wrong real stdout ordering")
    if journey == V1_OUTPUT:
        save(evidence / "v1-fixture-output.json", {"stdout": stdout, "stderr": stderr})
        return await exercise_v1_output(call, family, wire.process, workspace, program, evidence, adapter,
                                        environment, mode, target, ticks, nonce, marker, launched_at)
    if journey == "mixed-output-oracle":
        await exercise_output_oracle(call, program.parents[3], evidence, nonce)
        return await stop_output_fixture(call, family, target, ticks, nonce)
    if journey == "output-phases":
        await exercise_output_phases(call, program.parents[3], evidence, nonce)
        return await stop_output_fixture(call, family, target, ticks, nonce)
    for lines, selected in ((50, stdout[-50:]), (0, stdout), (-2, stdout[2:]), (-1000, [])):
        args = {} if lines == 50 else {"lines": lines}
        result = data(await call("get_output_tail", f"tail-{lines}", category="stdout", **args))
        require(
            result
            == {
                "total_lines": len(stdout),
                "returned_lines": len(selected),
                "output": "\n".join(selected),
            },
            f"Wrong stdout tail boundary: {lines}",
        )
    search = data(
        await call(
            "search_output",
            "unicode-search",
            pattern=r"sample-\d+ σ$",
            category="stdout",
            context_lines=0,
        )
    )
    require_limited_search(search, stdout)
    bad = await call("search_output", "invalid-expression", pattern="[")
    require(
        isinstance(bad.get("error"), str)
        and "regex" in bad["error"].lower()
        and not bad.get("data"),
        "Invalid regex looked like a valid empty result",
    )
    require_bound_status(
        await call(
            "output_assert_since",
            "after-required",
            checkpoint="middle",
            required=[re.escape(AFTER)],
        ),
        "PASS",
    )
    require_bound_status(
        await call(
            "output_assert_since",
            "after-forbidden",
            checkpoint="middle",
            forbidden=[BEFORE],
            regex=False,
        ),
        "FAIL",
        BEFORE,
    )
    capped = await call(
        "output_assert_since",
        "assertion-cap",
        checkpoint="middle",
        required=["NCD042 sample-"],
        regex=False,
        max_matches=1,
    )
    require_bound_status(capped, "PASS")
    require(
        [row["text"] for row in data(capped)["matches"]] == ["NCD042 sample-01 Σ"],
        "The assertion cap did not retain the first of many matches",
    )
    require(
        (await read("stderr", clear=True, label="filtered-clear")).splitlines() == stderr
        and (await read("stderr", label="filtered-readback")).splitlines() == stderr,
        "Filtered reads must not consume output",
    )
    consumed = await read(clear=True, label="whole-clear")
    require_full_clear(consumed, await read(label="empty-after-clear"), stdout, stderr)
    require_retired_checkpoint(
        await call("output_assert_since", "retired-range-empty-assertion", checkpoint="middle"),
        side,
    )
    require_bound_status(
        await call(
            "output_assert_since",
            "stale-after-clear",
            checkpoint="middle",
            required=[re.escape(AFTER)],
        ),
        "FAIL",
    )
    return await stop_output_fixture(call, family, target, ticks, nonce)


async def stop_output_fixture(call, family, target, ticks, nonce):
    pid = target[0]
    async with family.monitor_shutdown():
        live = family.process(pid)
        require(
            live.create_time() == target[1]
            and live.is_running()
            and live.status() != psutil.STATUS_ZOMBIE,
            "The original output fixture exited before stop_debug",
        )
        require(
            data(await call("stop_debug")).get("success") is True,
            "Original owned stop did not settle",
        )
    try:
        retained = family.process(pid)
        require(
            retained.create_time() != target[1]
            or not retained.is_running()
            or retained.status() == psutil.STATUS_ZOMBIE,
            "Original output fixture survived stop",
        )
    except psutil.NoSuchProcess:
        pass
    return {
        "pid": pid,
        "birth": target[1],
        "fixtureTicks": ticks,
        "nonce": nonce,
        "liveBeforeStop": list(target),
    }


async def observe(side, entry, adapter, environment, cwd, out, program, journey, mode=None, *, diagnostic=False,
                  discover_tools=False):
    family = Family()
    out.mkdir()
    directory_poll = journey == DIRECTORY_POLL
    neighbor_program = None
    if journey == BASELINE_BUILD:
        assert program is not None
        neighbor_program, program = program, prepare_baseline_build(program, cwd, out)
    command = [str(entry)] + (["--legacy-compat"] if side == "candidate" else [])
    if directory_poll:
        project = cwd / "project"
        project.mkdir()
    else:
        assert program is not None
        project = program.parents[3]
    command += ["--project", str(project)]
    eof, forced, failure, fixture = False, False, None, None
    eof_requested_at = None
    trace_stock_protocol = diagnostic and journey == V1_LAUNCH
    configured_adapter = stock_phase_launcher(cwd, adapter) if trace_stock_protocol else adapter
    with (out / "stderr.log").open("xb") as err:
        peer = await asyncio.create_subprocess_exec(
            *command,
            cwd=project if journey == LAUNCH_DIAGNOSTICS else cwd,
            env={**environment, "NETCOREDBG_PATH": str(configured_adapter)},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=err,
            limit=1024 * 1024,
        )
        wire = InspectionWire(peer)
        try:
            init = await wire.request(
                "initialize",
                {"protocolVersion": PROTOCOL, "clientInfo": CLIENT, "capabilities": {}},
            )
            require(init.get("protocolVersion") == PROTOCOL, "Wrong output MCP dialect")
            await wire.send(method="notifications/initialized", params={})
            if discover_tools:
                await wire.catalog("tools/list", "tools", "name")
            family.sample()
            # NativeOutputApp exits on its own after 45 seconds without the first release.
            # Bound this journey from before launch so such an exit cannot pass as cleanup.
            owned_cleanup = journey in PRE_EOF_JOURNEYS
            async with asyncio.timeout(60 if trace_stock_protocol else 35 if owned_cleanup else 20 if directory_poll else None):
                fixture = await exercise(wire, family, cwd, program, side, out, journey,
                                         adapter=adapter, environment=environment, mode=mode, diagnostic=diagnostic,
                                         neighbor_program=neighbor_program)
        except (ValueError, KeyError, TypeError, TimeoutError, OSError, psutil.Error) as exc:
            failure = f"{type(exc).__name__}: {exc}"
        finally:
            protocol_before_eof = stock_launch_phase(cwd / "stock-engine.log") if trace_stock_protocol else None
            async with family.monitor_shutdown():
                if journey in PRE_EOF_JOURNEYS:
                    eof_requested_at = monotonic()
                cast(asyncio.StreamWriter, peer.stdin).close()
                try:
                    async with asyncio.timeout(10):
                        tail = await cast(asyncio.StreamReader, peer.stdout).read(65536)
                        eof = not tail
                        if tail:
                            (out / "stdout-after-eof.log").write_bytes(tail)
                        await peer.wait()
                except TimeoutError:
                    if peer.returncode is None:
                        forced = True
                        peer.kill()
                        await peer.wait()
            cleanup = await family.closed()
            if protocol_before_eof is not None:
                save(out / "stock-protocol-before-eof.json", protocol_before_eof)
            save(out / "frames.json", wire.frames)
            for path in cwd.glob("*.identity"):
                (out / path.name).write_bytes(path.read_bytes())
            save(
                out / "observation.json",
                {
                    "side": side,
                    "command": command,
                    "adapter": {"path": str(adapter.resolve()), "sha256": sha256(adapter)},
                    "calls": wire.calls,
                    "connection": {"pid": peer.pid, "observerPid": family.owner},
                    "fixture": fixture,
                    "exit": peer.returncode,
                    "forced": forced,
                    "eof": eof,
                    **({"eofRequestedAt": eof_requested_at} if eof_requested_at is not None else {}),
                    "cleanup": cleanup,
                    "failure": failure,
                },
            )
    require(failure is None, f"{side}: {failure}")
    require(
        eof
        and not forced
        and peer.returncode == 0
        and cleanup["complete"]
        and not cleanup["remaining"]
        and bool(family.current_adapters(str(adapter))) != directory_poll,
        f"{side}: output peers did not drain",
    )
    if journey == custody.JOURNEY and fixture is not None:
        await custody.require_retired_host_refusal(command, cwd, {**environment, "NETCOREDBG_PATH": str(adapter)},
                                                  out, fixture["ownedCursor"])
    if side == "candidate":
        images = [Path(row["image"]) for row in cleanup["observed"] if row["image"]]
        require(
            any(image.resolve() == entry.resolve() for image in images)
            and not any(image.name.lower().startswith(("python", "pypy")) for image in images),
            "Output did not use only the installed native runtime",
        )


def capture_cells(platform, journey, *, diagnostic):
    if journey == custody.JOURNEY:
        require(not diagnostic, "Owner isolation uses the single native installed path")
        return [("candidate", None)]
    if diagnostic:
        if platform == "windows-x64" and journey == BASELINE_LAUNCH:
            return [("candidate", "direct")]
        require(platform == "linux-x64" and journey == V1_LAUNCH,
                "Diagnostic mode requires the installed Linux durable v1 launch or Windows direct publication")
        return [("candidate", "durable")]
    modes = ("direct",) if journey == BASELINE_BUILD else ("direct", "durable") if journey in PAIRED_MODES else (None,)
    return [(side, mode) for side in ("candidate", "reference") for mode in modes]


async def prepare_smoke_inputs(root, inputs, platform, native, sdk):
    evidence = root / "evidence"
    setup_dir = root / "stock-setup"
    setup_dir.mkdir()
    setup = await run(
        native,
        ["--legacy-compat", "--setup"],
        cwd=setup_dir,
        env=private_env(setup_dir, platform, sdk, native, True),
    )
    save(evidence / "stock-setup.json", setup)
    require(setup["code"] == 0, "Could not provision stock debugger on isolated worker")
    config = json.loads(setup["stdout"])["mcpServers"]["netcoredbg"]
    stock = Path(config["env"]["NETCOREDBG_PATH"]).resolve(strict=True)
    require(stock.is_relative_to(setup_dir / "home"), "Unexpected stock adapter path")
    digest = sha256(stock)
    identity = {**inputs, "stockSha256": digest}
    program = None
    if "project" in inputs:
        project = Path(inputs["project"])
        program = project.parent / "bin/Debug/net8.0" / f"{FIXTURE}.dll"
        source = project.with_name("Program.cs")
        (evidence / source.name).write_bytes(source.read_bytes())
        identity.update(fixtureSha256=sha256(program), sourceSha256=sha256(source))
    save(evidence / "identity.json", identity)
    return program, stock, digest


async def observe_cells(root, evidence, inputs, prepared, journey, *, diagnostic=False, discover_tools=False):
    platform = inputs["platform"]
    native, wheel, sdk = (Path(inputs[k]) for k in ("host", "reference", "buildSdk"))
    program, stock, digest = prepared
    failures = []
    for side, mode in capture_cells(platform, journey, diagnostic=diagnostic):
        entry = native if side == "candidate" else wheel
        path = Path(side, mode) if mode else Path(side)
        cwd = root / path
        cwd.mkdir(parents=True)
        env = private_env(cwd, platform, sdk, entry, side == "candidate")
        copytree(stock.parent, cwd / "stock")
        adapter = cwd / "stock" / stock.name
        require(sha256(adapter) == digest, "Installed peer would use a different debugger")
        out = evidence / path
        out.parent.mkdir(exist_ok=True)
        try:
            await observe(side, entry, adapter, env, cwd, out, program, journey, mode,
                          diagnostic=diagnostic, discover_tools=discover_tools)
        except (ValueError, OSError) as exc:
            failures.append(f"{mode}: {exc}" if mode else str(exc))
    return failures


async def capture(platform, journey="stock-output-boundary", *, diagnostic=False):
    cells = capture_cells(platform, journey, diagnostic=diagnostic)
    root, inputs = prepare(platform, None if journey == DIRECTORY_POLL else FIXTURE,
                           qualification_zip=journey == custody.JOURNEY)
    evidence = root / "evidence"
    prepared = await prepare_smoke_inputs(root, inputs, platform, Path(inputs["host"]), Path(inputs["buildSdk"]))
    failures = await observe_cells(root, evidence, inputs, prepared, journey, diagnostic=diagnostic)
    card = "NCD-045" if journey in (cursors.JOURNEY, custody.JOURNEY) else "NCD-042" if journey == "stock-output-boundary" else "NCD-044"
    save(
        evidence / "summary.json",
        {"card": card,
         "diagnostic": journey, **({"cells": cells} if diagnostic or journey == BASELINE_BUILD else {}), "failures": failures},
    )
    require(not failures, "; ".join(failures))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("platform", choices=PLATFORMS)
    parser.add_argument("--journey", choices=("stock-output-boundary", "mixed-output-oracle", "output-phases", "app-diagnostics",
                                              DIRECTORY_POLL, *PRE_EOF_JOURNEYS),
                        default="stock-output-boundary")
    parser.add_argument("--diagnostic", action="store_true", help="Observe only a native Linux durable v1 launch or Windows direct publication contention")
    args = parser.parse_args()
    asyncio.run(capture(args.platform, args.journey, diagnostic=args.diagnostic))
