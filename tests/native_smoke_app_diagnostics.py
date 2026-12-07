from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from shutil import copyfile
from uuid import uuid4

from .native_inspection_runner import data
from .native_install_runner import require, save

SCHEMA = "netcoredbg.runtime_smoke.diagnostics.v1"
CONDITION = "$.observations[0].value.ready"
DIRECTORY_PATTERN = "diagnostic-*.json"
STALE_REASON = "diagnostic JSON not observed after since cursor"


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


def require_directory_poll_validation(validation, opened):
    require(validation.get("status") == "PASS" and validation.get("can_run") is True
            and validation.get("case_count") == 1 and validation.get("validation_errors") == []
            and all(validation.get(key) is None for key in ("run_id", "active_run_id"))
            and validation.get("run_created") is not True and not validation.get("actions")
            and validation.get("action_count", 0) == 0,
            f"Validation did not admit the directory poll without running it: {validation}")
    require(not opened, f"Validation opened a diagnostic payload: {opened}")


def require_directory_poll_result(result, directory, since, *, run_id=None, winner=None):
    status = "BLOCKED" if winner is None else "PASS"
    reason = STALE_REASON if winner is None else None
    value = checked_probe(result, status, reason)
    (case,) = result["cases"]
    (transition,) = case["transitions"]
    (probe,) = transition["probes"]["after"]
    require(probe.get("kind") == "app_diagnostics" and "wait_json" not in value
            and type(result.get("action_count")) is int and result["action_count"] == 0,
            "Directory poll did not execute as an action-free app diagnostics probe")
    require(run_id is None or (bool(run_id) and result.get("run_id") == run_id and result.get("final") is True),
            "Directory poll result is not the original final durable run")
    acquisition = value["poll"]
    require(acquisition.get("path") == str(directory) and acquisition.get("pattern") == DIRECTORY_PATTERN
            and acquisition.get("since") == since and type(acquisition["since"]["mtime_ns"]) is int
            and acquisition.get("timeout_ms") == 0 and acquisition.get("polls") == 1,
            "Directory poll lost the immediate directory selection boundary or exact since cursor")
    (manifest,) = value["manifest"]["sources"]
    classification = "APP_DIAGNOSTICS_STALE" if winner is None else "APP_DIAGNOSTICS_OBSERVED"
    require(manifest.get("id") == "app_diagnostics.poll" and manifest.get("status") == status
            and manifest.get("classification") == classification,
            "Directory poll manifest lost its explicit source or classification")
    if winner is None:
        require(acquisition.get("observed") is False and acquisition.get("reason") == reason
                and "matched_path" not in acquisition and "cursor" not in acquisition
                and "artifact_path" not in manifest and manifest.get("reason") == reason
                and value.get("observation_count") == 0 and value.get("observations") == [],
                "Directory poll retained an artifact or observations despite the stale cursor")
        return
    name = Path(winner["path"]).name
    require(acquisition.get("observed") is True and acquisition.get("matched_path") == winner["path"]
            and acquisition.get("cursor") == {"name": name, "mtime_ns": winner["mtime_ns"]}
            and type(acquisition["cursor"]["mtime_ns"]) is int and manifest.get("artifact_path") == name
            and value.get("observation_count") == 1 and value.get("observations") == winner["document"]["observations"],
            "Directory poll did not retain the elected artifact, exact cursor and independently published marker")


async def exercise_directory_poll(call, project: Path, evidence: Path):
    from .native_smoke_state_matrix import watch_relative_payloads

    directory = project / "reports"
    directory.mkdir()
    directory = directory.resolve(strict=True)
    files = {}
    proof: dict = {"files": files, "validationFileObservations": {}}

    def publish(name, timestamp):
        path = directory / name
        save(path, {"schema": SCHEMA, "app": {"name": "DirectoryWriter"}, "status": "PASS",
                    "observations": [{"kind": "app.snapshot", "status": "PASS", "value": {"marker": uuid4().hex}}]})
        os.utime(path, ns=(timestamp, timestamp))
        archive = evidence / name
        copyfile(path, archive)
        row = {"path": str(path), "mtime_ns": path.stat().st_mtime_ns, "document": json.loads(archive.read_bytes())}
        files[name] = row
        return row

    try:
        timestamp = 1_700_000_000_123_456_700 if os.name == "nt" else 1_700_000_000_123_456_789
        stale_name = "diagnostic-a.json"
        stale = publish(stale_name, timestamp)
        since = {"name": stale_name, "mtime_ns": stale["mtime_ns"]}
        decoy = publish("unrelated.json", since["mtime_ns"] + 2_000_000_000)
        require(decoy["mtime_ns"] > since["mtime_ns"], "The nonmatching decoy is not newer than the cursor")
        plan = {"schema": "netcoredbg.runtime_smoke.v2", "cases": [{"id": "directory-poll", "transitions": [
            {"id": "observe", "probes": [
                {"kind": "app_diagnostics", "phase": "after", "schema": SCHEMA, "app": {"name": "Declared"},
                 "status": "PASS", "observations": [], "redaction": {"omit_fields": ["raw_tree"]},
                 "limits": {"max_text_length": 240, "max_list_items": 8, "max_json_bytes": 32_768},
                 "poll": {"path": str(directory), "pattern": DIRECTORY_PATTERN, "since": since, "timeout_ms": 0}},
            ]},
        ]}]}
        save(evidence / "directory-poll-plan.json", plan)
        stale_result = data(await call("run_runtime_smoke", "diagnostic-directory-stale", plan=plan))

        # Put both fresh names in place before either peer can choose. Watch them while
        # validating so an invalid validation-time acquisition has a real payload to open.
        loser = publish("diagnostic-b.json", since["mtime_ns"])
        winner = publish("diagnostic-c.json", since["mtime_ns"])
        require(loser["mtime_ns"] == winner["mtime_ns"] == since["mtime_ns"],
                "Fixture filesystem did not reproduce the cursor timestamp")
        proof["directoryBeforeValidation"] = sorted(path.name for path in directory.iterdir())
        data(await call("get_debug_state", "diagnostic-directory-before-validation"), state="idle")
        paths = {name: Path(row["path"]) for name, row in files.items()}
        with watch_relative_payloads(paths, proof["validationFileObservations"]) as poll:
            async def monitor():
                while True:
                    poll()
                    await asyncio.sleep(.02)

            watcher = asyncio.create_task(monitor())
            try:
                validation = data(await call("runtime_smoke_validate_plan", "diagnostic-directory-validate", plan=plan))
                data(await call("get_debug_state", "diagnostic-directory-after-validation"), state="idle")
            finally:
                watcher.cancel()
                (outcome,) = await asyncio.gather(watcher, return_exceptions=True)
                if isinstance(outcome, Exception):
                    raise outcome
                proof["validationOpened"] = poll()
        require_directory_poll_validation(validation, proof["validationOpened"])
        proof["directoryAfterValidation"] = sorted(path.name for path in directory.iterdir())
        require(proof["directoryBeforeValidation"] == proof["directoryAfterValidation"]
                and all(path.read_bytes() == (evidence / name).read_bytes()
                        and path.stat().st_mtime_ns == files[name]["mtime_ns"] for name, path in paths.items()),
                "Validation changed the private diagnostic artifacts")

        admission = data(await call("runtime_smoke_run_plan", "diagnostic-directory-start", plan=plan))
        run_id = admission.get("run_id")
        require(isinstance(run_id, str) and bool(run_id), "Directory poll was not admitted durably")
        proof["runId"] = run_id
        async with asyncio.timeout(8):
            while True:
                result = data(await call("runtime_smoke_get_result", "diagnostic-directory-result", run_id=run_id))
                require(result.get("run_id") == run_id, "Directory poll returned another run")
                if result.get("final") is True:
                    break
                await asyncio.sleep(.035)
        require_directory_poll_result(stale_result, directory, since)
        require_directory_poll_result(result, directory, since, run_id=run_id, winner=winner)
    finally:
        save(evidence / "diagnostic-directory-observations.json", proof)


async def exercise_declared_diagnostics(peer, project: Path, archive: Path, record: dict) -> None:
    from . import native_smoke_plan_files as smoke
    from .native_smoke_state_matrix import watch_relative_payloads

    cwd = project / "consumer"
    report_directory = cwd / "external-reports"
    report = report_directory / "diagnostic-report.json"
    ignored = cwd / "ignored" / report.name
    project_decoy = project / report_directory.name / report.name
    literal = cwd / "snapshots" / "diagnostic-latest.json"
    literal_decoy = literal.with_name("diagnostic-newer.json")
    paths = {"report": report, "ignored": ignored, "project-decoy": project_decoy,
             "literal": literal, "literal-decoy": literal_decoy}
    markers = {label: uuid4().hex for label in paths}
    evidence = archive / "declared-inputs"
    evidence.mkdir()
    for label, path in paths.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        save(path, {"observations": [{"status": "PASS", "value": {"marker": markers[label]}}]})
        copyfile(path, evidence / f"{label}.json")
    os.utime(literal, (1_750_000_000, 1_750_000_000))
    os.utime(literal_decoy, (1_750_000_001, 1_750_000_001))

    declaration = {"evidence": {"directory": "external-reports", "path": "ignored/diagnostic-report.json"}}
    app = {"kind": "app_diagnostics", "name": "declaration", "phase": "after", "schema": SCHEMA,
           "app": {"name": "headless"}, "status": "PASS", "observations": [], "redaction": {"omit_fields": []},
           "limits": {"max_text_length": 240, "max_list_items": 8, "max_json_bytes": 32768}}
    alias_probes = [{"kind": "file.json", "name": label, "phase": "after", "path": str(path),
                     "path_expr": "$.observations[0].value.marker"}
                    for label, path in (("latest-sibling", report.with_name("diagnostic-latest.json")), ("literal", literal))]
    plan = {"schema": "netcoredbg.runtime_smoke.v2", "name": "declared-inputs", "diagnostics": {
        "app_diagnostics": {"diagnostic_launch": declaration}}, "cases": [{"id": "declarations", "transitions": [
        {"id": "read", "action": {"kind": "ui.noop"}, "settle": {"idle_ms": 0}, "probes": [app, *alias_probes]}]}]}
    save(evidence / "plan.json", plan)
    arguments = {"plan": plan}
    observed = record["fileObservations"] = {}
    rows = record["rows"]
    with watch_relative_payloads(paths, observed) as poll:
        async def monitor():
            while True:
                poll()
                await asyncio.sleep(.02)

        watcher = asyncio.create_task(monitor())
        try:
            ident, validation, _ = await smoke.call(peer, smoke.VALIDATE, arguments)
            rows["declared/validate"] = {"requestId": ident, "opened": poll()}
            require(not smoke.validation_error(validation, None) and not rows["declared/validate"]["opened"],
                    "Declaration was not admitted without opening an artifact")
            ident, admission, envelope = await smoke.call(peer, smoke.RUN, arguments)
            row: dict = {"requestId": ident}
            rows["declared/run"] = row
            run_id = smoke.run_id_of(admission)
            if run_id is None or smoke.validation_error(admission.get("validation") or {}, None):
                raise ValueError("Declared diagnostic plan did not start")
            next_actions = [action for action in envelope["next_actions"] if action.startswith("runtime_smoke_")]
            require(next_actions == ["runtime_smoke_evidence_bundle", "runtime_smoke_wait_for_result",
                                     "runtime_smoke_tail_events", "runtime_smoke_get_result", "runtime_smoke_stop"],
                    "Missing actionable evidence or event read after admission")
            result = await smoke.durable(peer, run_id, row)
            row["opened"] = poll()
            require(set(row["opened"]) == {"report", "literal"}, "A declared probe used an unexpected payload")
        finally:
            watcher.cancel()
            (outcome,) = await asyncio.gather(watcher, return_exceptions=True)
            if isinstance(outcome, Exception):
                raise outcome
    require(result.get("run_id") == run_id and result.get("final") is True and result.get("status") == "PASS"
            and result.get("action_count") == 1 and result["cleanup"]["status"] == "PASS",
            "Declared diagnostic plan did not complete cleanly on its original ID")
    report_case, = result["cases"]
    transition, = report_case["transitions"]
    diagnostic, newest, explicit = transition["probes"]["after"]
    payload = diagnostic["value"]
    require(diagnostic["status"] == "PASS" and payload["wait_json"]["matched_path"] == str(report)
            and payload["observations"][0]["value"]["marker"] == markers["report"],
            "Released diagnostic declaration did not use the real server-CWD report")
    for item, key in ((newest, "report"), (explicit, "literal")):
        require(item["status"] == "PASS" and item["resolved_path"] == str(paths[key]) and item["value"] == markers[key],
                "file.json path_expr did not resolve the expected latest alias or literal")
