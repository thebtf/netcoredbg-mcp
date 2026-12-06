from __future__ import annotations

import asyncio
import json
from pathlib import Path

from .native_inspection_runner import data
from .native_install_runner import require, save

SCHEMA = "netcoredbg.runtime_smoke.diagnostics.v1"
CONDITION = "$.observations[0].value.ready"


def read_document(path, pid, ready):
    file = json.loads(path.read_bytes())
    (observation,) = file["observations"]
    require(file["app"]["process_id"] == pid and observation["value"]["ready"] is ready,
            "The fixture did not publish the requested diagnostic stage")
    return file


def checked_probe(result, status, reason=None):
    (case,) = result["cases"]
    (transition,) = case["transitions"]
    (probe,) = transition["probes"]["after"]
    require(result["status"] == probe["status"] == status and probe.get("reason") == reason
            and result["cleanup"]["status"] == "PASS", "Wrong diagnostic outcome or cleanup")
    return probe["value"]


def require_acquired(result, file, actual_pid, name, *, delayed=False):
    declared_pid = file["app"]["process_id"]
    matches = actual_pid == declared_pid
    value = checked_probe(result, "PASS" if matches else "FAIL", None if matches else "app diagnostics freshness mismatch")
    source = value["wait_json"]
    require(source["observed"] is True and source["condition"] == {"jsonpath": CONDITION, "expected": True, "matched": True, "value": True}
            and (not delayed or source["polls"] >= 2), "The run did not wait for the received JSON condition")
    (manifest,) = value["manifest"]["sources"]
    require(manifest["classification"] == "APP_DIAGNOSTICS_OBSERVED" and manifest["artifact_path"] == name
            and value["observations"] == file["observations"], "The probe did not retain the independently published observation")
    freshness = value["freshness"]
    require(freshness["process"]["process_id"] == actual_pid and freshness["process"]["expected_process_id"] == declared_pid
            and freshness["status"] == ("PASS" if matches else "FAIL"), "Freshness did not compare with the live owned PID")
    if not matches:
        require(any(item == {"kind": "process_id_mismatch", "expected": declared_pid, "actual": actual_pid}
                    for item in freshness["mismatches"]), "Wrong-process artifact was not contradicted by live evidence")


async def exercise_diagnostics(call, project: Path, workspace: Path, evidence: Path, nonce: str, pid: int):
    path = project / f"{nonce}.diagnostic.json"
    initial = read_document(path, pid, False)
    save(evidence / "diagnostic-initial.json", initial)

    async def release(stage, expected_pid):
        (workspace / f"{nonce}.diagnostic-{stage}").touch(exist_ok=False)
        published = workspace / f"{nonce}.diagnostic-{stage}-published"
        async with asyncio.timeout(8):
            while not published.is_file():
                await asyncio.sleep(.025)
        return read_document(path, expected_pid, True)
    probe = {"kind": "app_diagnostics", "phase": "after", "schema": SCHEMA, "app": {"name": "Declared"},
             "status": "PASS", "observations": [], "redaction": {"omit_fields": ["raw_tree"]},
             "limits": {"max_text_length": 240, "max_list_items": 8, "max_json_bytes": 32_768},
             "wait_json": {"path": str(path), "condition": {"jsonpath": CONDITION, "expected": True}, "timeout_ms": 0}}
    plan = {"schema": "netcoredbg.runtime_smoke.v2", "cases": [{"id": "app-diagnostic", "transitions": [
        {"id": "observe", "settle": {"idle_ms": 0}, "probes": [probe]}
    ]}]}
    denied = checked_probe(data(await call("run_runtime_smoke", "diagnostic-not-ready", plan=plan)),
                           "BLOCKED", "diagnostic JSON condition not satisfied")
    require(denied["wait_json"]["condition"]["value"] is False and denied["observation_count"] == 0,
            "A nonmatching file was accepted or yielded diagnostic observations")

    probe["wait_json"].update(timeout_ms=8000, poll_interval_ms=50)
    cancelled = data(await call("runtime_smoke_run_plan", "diagnostic-cancel-start", plan=plan))["run_id"]
    active = data(await call("runtime_smoke_get_result", "diagnostic-cancel-active", run_id=cancelled))
    require(active["run_id"] == cancelled and active["final"] is False, "The diagnostic was not pending before cancellation")
    stopped = data(await call("runtime_smoke_stop", "diagnostic-cancel-stop", run_id=cancelled))
    require(stopped["run_id"] == cancelled and stopped["final"] is True and stopped["stopped"] is True
            and stopped["lifecycle_status"] == "STOPPED" and stopped["cleanup"]["status"] == "PASS",
            "Stopping a pending diagnostic did not return its cleaned result")
    require(json.loads(path.read_bytes()) == initial, "The held fixture published before the next run")

    probe["wait_json"].update(timeout_ms=5000, poll_interval_ms=50)
    plan_path = project / f"{nonce}-diagnostic-plan.json"
    save(plan_path, plan)
    save(evidence / "diagnostic-replay-plan.json", plan)
    validation = data(await call("runtime_smoke_validate_plan", "diagnostic-validate", plan_path=str(plan_path)))
    require(validation["can_run"] is True and not validation.get("run_id"), "Validation did not admit the plan without running it")

    async def publish():
        await asyncio.sleep(.35)
        ready = await release("ready", pid)
        save(evidence / "diagnostic-ready.json", ready)
        return ready

    publisher = asyncio.create_task(publish())
    try:
        admission = data(await call("runtime_smoke_run_plan", "diagnostic-replay", plan_path=str(plan_path)))
        run_id = admission["run_id"]
        ready = await publisher
        async with asyncio.timeout(8):
            while True:
                retained = data(await call("runtime_smoke_get_result", "diagnostic-result", run_id=run_id))
                require(retained["run_id"] == run_id, "Returned diagnostics are not from the admitted run")
                if retained["final"]:
                    break
                await asyncio.sleep(.035)
    finally:
        if not publisher.done():
            publisher.cancel()
            await asyncio.gather(publisher, return_exceptions=True)
    require_acquired(retained, ready, pid, path.name, delayed=True)

    wrong = await release("mismatch", pid + 1)
    save(evidence / "diagnostic-wrong-pid.json", wrong)
    probe["wait_json"].update(timeout_ms=0)
    mismatched = data(await call("run_runtime_smoke", "diagnostic-wrong-pid", plan=plan))
    require_acquired(mismatched, wrong, pid, path.name)
