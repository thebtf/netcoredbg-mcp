"""Capture original installed NCD-044 MCP exchanges on one isolated hosted runner."""

from __future__ import annotations

import argparse
import asyncio
import errno
import json
import os
import shutil
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from stat import S_IMODE
from uuid import uuid4

from . import native_installed_pair as pair
from . import native_install_runner as install
from . import native_output_parity as output
from . import native_smoke_plan_files as plans
from . import native_smoke_state_matrix as state
from .installed_python_reference import DIGEST, REFERENCE, RELEASE
from .native_expression_family import consumer_family, family_empty
from .native_install_journey import private_env
from .native_instrumentation_runner import FIXTURE as TRACE_FIXTURE
from .native_smoke_app_diagnostics import exercise_declared_diagnostics
from .native_value_runner import FIXTURE as VALUE_FIXTURE
from .native_smoke_plan_replay import replay_extra_files, replay_plan_files
from .native_smoke_probe_profiles import RUN_PROBE, VALIDATE_PROBE

CARD = "NCD-044"
MODULE = "tests.native_smoke_qualification_capture"
SIDES = ("candidate", "reference")
SCENARIOS = ("plan-files", "plan-file-supplement", state.PROBE_PROFILES, state.PROBE_GUARD,
             state.PLAN_SOURCE_RETENTION, "direct-plan", "debug-preflight")
OPERATION_SCENARIOS = ("declared-diagnostics", "named-v1")
TOOLS = (plans.VALIDATE, plans.RUN, state.DIRECT, VALIDATE_PROBE, RUN_PROBE)


@dataclass(frozen=True)
class AssembledCase:
    observer: str
    journey: str
    mode: str | None = None
    restore_version: int | None = None
    rows: tuple[str, ...] = ()

    @property
    def key(self) -> str:
        return f"{self.journey}/{self.mode}" if self.mode else self.journey


_ASSEMBLED_CASES = {case.key: case for case in (
    *(AssembledCase("state", name, rows=rows) for name, rows in (
        ("relative-probe", ("relative-probe",)),
        ("transitions", tuple(state.ORDERED_SCENARIOS)),
        ("phases", ("phases",)),
        ("action-threshold", ("action-threshold",)),
        ("file-oracle", tuple(state.FILE_ORACLE_SCENARIOS)),
        ("headless-input-policy", ("headless-input-policy",)),
        ("no-operator-confidence", ("no-operator-confidence",)),
        ("cancel", ("cancel",)),
    )),
    AssembledCase("restore", "fixture-restore", restore_version=1, rows=plans.RESTORE_ROWS),
    AssembledCase("restore", "fixture-restore-v2", restore_version=2, rows=plans.RESTORE_ROWS),
    *(AssembledCase("output", journey, mode=mode) for journey in (
        "mixed-output-oracle", "output-phases", output.BASELINE_LAUNCH, output.BASELINE_BUILD,
        "smoke-owned-cleanup", "app-diagnostics", output.LAUNCH_DIAGNOSTICS, output.DIRECTORY_POLL,
        output.V1_LAUNCH, output.V1_OUTPUT, output.V1_SCOPE,
    ) for mode in (("direct", "durable") if journey in output.PAIRED_MODES
                   else ("direct",) if journey == output.BASELINE_BUILD else (None,))),
)}

_WINDOWS_PREFLIGHT_REFERENCE = {
    "sourceSha": "db18dde2f55420c6075c9bd553da0c11cefcd2e5",
    "runId": 47746226274,
    "attempt": 1,
    "artifactId": 16027952377,
    "artifactSha256": "49d2826b10c89a793a5f0fc586daf8a7da9e6d432fef1e93b67febd1e5c1d061",
    "observation": "Request 29 stopped again at a breakpoint after request 26 listed no point. "
                   "There was no post-line output or normal fixture exit.",
    "limitation": "Historical provenance only. This attempt has no authenticated reference frames for this cell. "
                  "The unchanged wheel continuation was not repeated.",
}


def selected_scenarios(*, operations: bool = False, assembled: bool = False) -> tuple[str, ...]:
    if assembled:
        return (*SCENARIOS, *OPERATION_SCENARIOS, *_ASSEMBLED_CASES)
    return OPERATION_SCENARIOS if operations else SCENARIOS


def _cell_locations(root: Path, scenario: str, side: str) -> tuple[Path, Path, Path, Path]:
    case = _ASSEMBLED_CASES.get(scenario)
    journey = case.journey if case else scenario
    work, archive = root / "work" / journey, root / "evidence" / "scenarios" / journey
    if case and case.mode:
        return work, archive, archive / side / case.mode, archive / side / f"{case.mode}-worker"
    return work, archive, archive / side, archive / f"{side}-worker"


def load(path: Path):
    return json.loads(path.read_bytes())


def error_text(exc: Exception) -> str:
    return f"{type(exc).__name__}: {exc}"


def locate_profiles(scenarios: dict, evidence: Path, failures: list) -> dict:
    catalog = load(REFERENCE / "catalog.json")["catalog"]["tools"]
    arguments = {name: catalog[name]["inputSchema"]["properties"] for name in TOOLS}
    hits = {profile: {side: [] for side in SIDES}
            for name, fields in arguments.items() for profile in (f"tool:{name}", *(f"tool:{name}/{key}" for key in fields))}
    install.require(len(hits) == 25, "unexpected frozen NCD-044 profile inventory")
    for scenario, record in scenarios.items():
        for side, cell in record["sides"].items():
            path = evidence / cell["evidence"] / "frames.json"
            if not path.is_file():
                continue
            try:
                frames = [(raw["direction"], json.loads(raw["text"])) for raw in load(path)]
            except (KeyError, TypeError, ValueError, OSError) as exc:
                failures.append(f"{scenario}/{side}: cannot index raw MCP frames: {error_text(exc)}")
                continue
            replies = {}
            for index, (direction, message) in enumerate(frames):
                if direction == "received" and "id" in message and ("result" in message or "error" in message):
                    replies.setdefault(message["id"], []).append(index)
            for index, (direction, message) in enumerate(frames):
                if direction != "sent" or message.get("method") != "tools/call":
                    continue
                params = message["params"]
                tool = params["name"]
                if tool not in arguments:
                    continue
                key = message["id"]
                locator = {"scenario": scenario, "frames": path.relative_to(evidence).as_posix(),
                           "requestId": key,
                           "responseObserved": len(received := replies.get(key, [])) == 1 and received[0] > index}
                hits[f"tool:{tool}"][side].append(locator)
                for name in params["arguments"].keys() & arguments[tool].keys():
                    hits[f"tool:{tool}/{name}"][side].append(locator)
    return hits


def retained_fixture(project: Path, program: Path, archive: Path) -> dict:
    shutil.copytree(project.parent, archive / "source", ignore=shutil.ignore_patterns("bin", "obj"))
    files = sorted(path for path in (archive / "source").rglob("*") if path.is_file())
    for member in (program, program.with_suffix(".pdb")):
        files.append(Path(shutil.copy2(member, archive / member.name)))
    return {"project": str(project), "program": str(program),
            "files": {path.relative_to(archive).as_posix(): pair.sha256(path) for path in files}}


def build_guard(root: Path, sdk: Path, archive: Path) -> dict:
    fixture = install.TESTS / "fixtures" / TRACE_FIXTURE
    project_dir = root / "project" / TRACE_FIXTURE
    shutil.copytree(fixture, project_dir, ignore=shutil.ignore_patterns("bin", "obj"))
    project = project_dir / f"{TRACE_FIXTURE}.csproj"
    pair.command([str(sdk), "build", str(project), "-c", "Debug", "--disable-build-servers"], project_dir, timeout=120)
    program = project_dir / "bin" / "Debug" / "net8.0" / f"{TRACE_FIXTURE}.dll"
    return retained_fixture(project, program, archive)


@contextmanager
def deny_file_open(path: Path, witness: dict):
    if os.name == "nt":
        import ctypes

        from .native_windows_file_open_watch import _bind_kernel32

        kernel = _bind_kernel32()
        local = f"\\\\?\\{path}"
        invalid = ctypes.c_void_p(-1).value
        access, open_existing = 0x80000000, 3
        handle = kernel.CreateFileW(local, access, 0, None, open_existing, 0, None)
        if handle == invalid:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            witness.update(method="CreateFileW", shareMode=0, path=str(path))
            denied = kernel.CreateFileW(local, access, 7, None, open_existing, 0, None)
            if denied != invalid:
                kernel.CloseHandle(denied)
                raise ValueError("independent open succeeded with the exclusive read handle held")
            code = witness["winerror"] = ctypes.get_last_error()
            install.require(code == 32, f"independent open did not fail with ERROR_SHARING_VIOLATION: {code}")
            yield
        finally:
            if not kernel.CloseHandle(handle):
                raise ctypes.WinError(ctypes.get_last_error())
    else:
        mode = S_IMODE(path.stat().st_mode)
        path.chmod(0)
        try:
            witness.update(method="chmod", mode=S_IMODE(path.stat().st_mode), uid=os.geteuid(), path=str(path))
            try:
                with path.open("rb"):
                    raise ValueError("independent open succeeded on mode 000 under the runner identity")
            except PermissionError as exc:
                witness["errno"] = exc.errno
                install.require(exc.errno == errno.EACCES, f"independent open did not fail with EACCES: {exc}")
            yield
        finally:
            path.chmod(mode)


async def poll_opens(poll) -> None:
    while True:
        poll()
        await asyncio.sleep(.02)


async def exercise_extra_files(peer, project: Path, archive: Path, record: dict) -> None:
    marker = project / "yaml-marker.json"
    closed_marker = project / "unreadable-marker.json"
    relative_yaml = project / "relative.yaml"
    unreadable = project / "unreadable.json"
    for path, payload in ((relative_yaml, marker), (unreadable, closed_marker)):
        plan = plans.file_json_plan({"id": path.stem, "expression": plans.EXPRESSION}, payload)
        plan["cases"][0]["transitions"][0]["settle"] = {"idle_ms": 0}
        text = (f"schema: {plan['schema']}\ncases:\n  - {json.dumps(plan['cases'][0])}\n"
                if path == relative_yaml else json.dumps(plan))
        path.write_bytes(text.encode("utf-8"))
        shutil.copyfile(path, archive / path.name)
    value = uuid4().hex
    for path, token in ((marker, value), (closed_marker, uuid4().hex)):
        pair.save(path, {"run_id": token})
        shutil.copyfile(path, archive / path.name)
    observations = record["fileObservations"] = {}
    rows = record["rows"]
    with state.watch_relative_payloads({"relative": marker, "unreadable": closed_marker}, observations) as poll:
        observer = asyncio.create_task(poll_opens(poll))
        try:
            args = {"plan_path": str(relative_yaml.relative_to(project.parent))}
            source = plans.plan_source(relative_yaml, "yaml")
            request, data, _ = await plans.call(peer, plans.VALIDATE, args)
            rows["relative-yaml/validate"] = {"requestId": request, "opened": poll(),
                                               "error": plans.validation_error(data, source)}
            request, started, _ = await plans.call(peer, plans.RUN, args)
            row = rows["relative-yaml/run"] = {"requestId": request}
            run_id = plans.run_id_of(started)
            if run_id:
                result = await plans.durable(peer, run_id, row)
                row["error"] = plans.validation_error(started.get("validation", {}), source) or plans.result_error(
                    result, run_id, marker, value)
            else:
                row["error"] = "relative YAML returned no durable run ID"
            row["opened"] = poll()
            original = (archive / unreadable.name).read_bytes()
            witness = record["unreadableSetup"] = {"readableBefore": unreadable.read_bytes() == original}
            try:
                with deny_file_open(unreadable, witness):
                    for stage, tool in (("validate", plans.VALIDATE), ("run", plans.RUN)):
                        request, data, _ = await plans.call(peer, tool, {"plan_path": str(unreadable)})
                        refused = data.get("status") == "INVALID_SETUP" and data.get("can_run") is False
                        refusal = rows[f"unreadable/{stage}"] = {"requestId": request, "opened": poll(), "error": None}
                        if (not refused or not state.no_run(data) or not data.get("validation_errors")
                                or "unreadable" in refusal["opened"]):
                            refusal["error"] = "unreadable plan did not refuse before any probe or run"
                        if unexpected_id := plans.run_id_of(data):
                            await plans.durable(peer, unexpected_id, refusal)
                            refusal["openedAfterRun"] = poll()
            except (OSError, ValueError) as exc:
                record["issues"].append(f"unreadable plan witness: {error_text(exc)}")
            finally:
                witness["readableAfter"] = unreadable.read_bytes() == original
            if not (witness["readableBefore"] and witness["readableAfter"]):
                record["issues"].append("the unreadable plan bytes changed during the witness")
            request, restored, _ = await plans.call(peer, plans.VALIDATE, {"plan_path": str(unreadable)})
            rows["unreadable-restored/validate"] = {
                "requestId": request, "opened": poll(),
                "error": plans.validation_error(restored, plans.plan_source(unreadable, "json")),
            }
            if "unreadable" in rows["unreadable-restored/validate"]["opened"]:
                record["issues"].append("the unreadable plan marker was opened before or during restored validation")
            if rows["relative-yaml/validate"]["opened"] or rows["relative-yaml/run"]["opened"] != ["relative"]:
                record["issues"].append("relative YAML validation or execution had unexpected marker open evidence")
        finally:
            observer.cancel()
            (outcome,) = await asyncio.gather(observer, return_exceptions=True)
            if isinstance(outcome, Exception):
                raise outcome


async def observe_extra_files(side: str, entry: Path, adapter: Path, work: Path, archive: Path,
                              *, declared=False) -> None:
    project = work / "project"
    cwd = project / "consumer" if declared else work
    project.mkdir(parents=True)
    if declared:
        cwd.mkdir()
    archive.mkdir()
    env = pair.environment(work, entry, adapter)
    command = [str(entry)]
    record = {"rows": {}, "issues": [], "cleanup": {}, "cwd": str(cwd), "project": str(project), "command": command}
    frames = []
    try:
        if side == "candidate":
            directories = pair.require_no_python(env)
            lookups = {name: shutil.which(name, path=env["PATH"]) for name in sorted(pair.PYTHON_NAMES)}
            install.require(not any(lookups.values()), "a Python entry is discoverable on candidate PATH")
            record["pythonPathProbe"] = {"directories": directories, "lookups": lookups}
            command.append("--legacy-compat")
        command.extend(("--project", str(project)))
        owned = plans.Owned(entry, adapter, project / "unused-debuggee.dll")
        with (archive / "stderr.txt").open("xb") as stderr:
            process = await asyncio.create_subprocess_exec(*command, cwd=cwd, env=env, stdin=-1, stdout=-1,
                                                           stderr=stderr, limit=4 * 1024 * 1024, **plans.spawn_options())
            sampler = None
            try:
                owned.bind(process.pid)
                if side == "candidate":
                    (server,) = owned.rows.values()
                    install.require(plans.same_path(server["executable"], entry), "wrong candidate process image")
                sampler = asyncio.create_task(plans.sample(owned))
                peer = plans.Peer(process, project)
                frames = peer.frames
                async with asyncio.timeout(60):
                    init = await peer.initialize()
                    install.require(init.get("protocolVersion") == plans.PROTOCOL, "protocol negotiation failed")
                    tools = await peer.load_tools()
                    install.require({plans.VALIDATE, plans.RUN, plans.RESULT, plans.STATE} <= set(tools),
                                    "missing required public tools")
                    record["before"] = await plans.idle(peer)
                    exercise = exercise_declared_diagnostics if declared else exercise_extra_files
                    await exercise(peer, project, archive, record)
                    record["after"] = await plans.idle(peer)
                    install.require(not peer.late_replies, "uncorrelated late public replies")
            finally:
                try:
                    await plans.close_peer(process, owned, record["cleanup"])
                finally:
                    if sampler is not None:
                        sampler.cancel()
                        await asyncio.gather(sampler, return_exceptions=True)
    finally:
        cleanup = record["cleanup"]
        if (cleanup.get("exitCode") != 0 or cleanup.get("stdoutTail") != ""
                or cleanup.get("remaining") != 0 or cleanup.get("forced_terminations") != 0
                or cleanup.get("unowned_suspects") != 0 or not cleanup.get("lookalike_scan", {}).get("performed")):
            record["issues"].append("natural MCP EOF and owned process cleanup not confirmed")
        if {"debugger", "debuggee"}.intersection(cleanup.get("roles", [])):
            record["issues"].append("adapter or debuggee activity was observed")
        if any(record.get(stage, {}).get("state") != "idle" for stage in ("before", "after")):
            record["issues"].append("unexpected public debugger state before or after the file exercise")
        pair.save(archive / "frames.json", frames)
        pair.save(archive / "observations.json", record)


async def observe_cell(identity: dict, scenario: str, side: str, work: Path, archive: Path,
                       program: Path | None) -> None:
    path_key, digest_key = ("host", "hostSha256") if side == "candidate" else ("reference", "referenceEntrySha256")
    entry = Path(identity[path_key])
    adapter = Path(identity["stockAdapter"])
    install.require(pair.sha256(entry) == identity[digest_key], "installed peer entry changed")
    install.require(pair.sha256(adapter) == identity["stockAdapterSha256"], "stock adapter changed")
    if side == "candidate":
        install.require(pair.sha256(Path(identity["server"])) == identity["serverSha256"], "installed server changed")
    sdk = Path(identity["buildSdk"])
    case = _ASSEMBLED_CASES.get(scenario)
    if case and case.observer == "state":
        await state.observe(side, entry, adapter, work / side, archive / side, case.journey)
    elif case and case.observer == "restore":
        await plans.observe_pair({side: entry}, adapter, work, archive, identity, restore_version=case.restore_version)
    elif case and case.observer == "output":
        relative = Path(side, case.mode) if case.mode else Path(side)
        cwd, out = work / relative, archive / relative
        cwd.mkdir(parents=True)
        env = private_env(cwd, identity["platform"], sdk, entry, side == "candidate")
        python_path = None
        if side == "candidate":
            directories = pair.require_no_python(env)
            lookups = {name: shutil.which(name, path=env["PATH"]) for name in sorted(pair.PYTHON_NAMES)}
            install.require(not any(lookups.values()), "a Python entry is discoverable on candidate PATH")
            python_path = {"directories": directories, "lookups": lookups}
        fixture = None if case.journey == output.DIRECTORY_POLL else Path(identity["outputFixture"]["program"])
        try:
            await output.observe(side, entry, adapter, env, cwd, out, fixture, case.journey, case.mode)
        finally:
            if python_path is not None:
                pair.save(out / "candidate-python-path.json", python_path)
    elif scenario == "plan-files":
        try:
            await plans.observe_pair({side: entry}, adapter, work, archive, identity)
        finally:
            for name in ("sentinel.json", "safe-outside-sentinel.json"):
                witness = work / side / "project" / name
                if witness.is_file():
                    shutil.copyfile(witness, archive / side / name)
    elif scenario in ("plan-file-supplement", "declared-diagnostics"):
        await observe_extra_files(side, entry, adapter, work / side, archive / side,
                                  declared=scenario == "declared-diagnostics")
    elif scenario == "named-v1":
        from . import native_value_runner as values

        directory = work / side
        directory.mkdir()
        source = Path(identity["valueFixture"]["project"]).with_name("Program.cs")
        marker, = (i for i, line in enumerate(source.read_text(encoding="utf-8-sig").splitlines(), 1)
                   if line.endswith("// NCD040_VALUE_STOP"))
        env = private_env(directory, identity["platform"], sdk, entry, side == "candidate")
        if side == "candidate":
            pair.require_no_python(env)
        await values.observe(side, entry, adapter, env, directory, archive / side,
                             Path(identity["valueFixture"]["program"]), source, marker,
                             smoke_evaluation="named-v1")
    elif scenario == "debug-preflight":
        cwd = work / side
        cwd.mkdir()
        env = private_env(cwd, identity["platform"], sdk, entry, side == "candidate")
        if side == "candidate":
            directories = pair.require_no_python(env)
            lookups = {name: shutil.which(name, path=env["PATH"]) for name in sorted(pair.PYTHON_NAMES)}
            install.require(not any(lookups.values()), "a Python entry is discoverable on candidate PATH")
            pair.save(archive / "candidate-python-path.json", {"directories": directories, "lookups": lookups})
        await output.observe(side, entry, adapter, env, cwd, archive / side,
                             Path(identity["outputFixture"]["program"]), output.V2_PREFLIGHT)
    else:
        await state.observe_pair(entry if side == "candidate" else None, entry if side == "reference" else None,
                                 adapter, work, archive, "matrix" if scenario == "direct-plan" else scenario,
                                 program if side == "candidate" else None,
                                 reference_program=program if side == "reference" else None)


def observe_worker(root: Path, identity: dict, scenario: str, side: str) -> int:
    work, archive, _, worker = _cell_locations(root, scenario, side)
    report = {"error": None, "processFamily": None}
    try:
        program = None
        if scenario == state.PROBE_GUARD:
            fixture_dir = archive / "fixtures" / side
            fixture = build_guard(work / side, Path(identity["buildSdk"]), fixture_dir)
            pair.save(fixture_dir / "identity.json", fixture)
            program = Path(fixture["program"])
        with consumer_family() as family:
            try:
                asyncio.run(observe_cell(identity, scenario, side, work, archive, program))
            finally:
                report["processFamily"] = family()
    except Exception as exc:
        report["error"] = error_text(exc)
    finally:
        pair.save(worker.with_suffix(".json"), report)
    return int(report["error"] is not None or not family_empty(identity["platform"], report["processFamily"]))


def file_row_errors(rows: dict) -> dict:
    return {name: [row["error"]] if row.get("error") else row.get("errors", [])
            for name, row in rows.items()}


def _needs_output_fixture(scenarios: tuple[str, ...]) -> bool:
    return "debug-preflight" in scenarios or any(
        case.observer == "output" and case.journey != output.DIRECTORY_POLL
        for name in scenarios if (case := _ASSEMBLED_CASES.get(name)) is not None
    )


def prepare_fixtures(root: Path, inputs: dict, scenarios: tuple[str, ...]) -> dict:
    selected = [(key, fixture, archived) for needed, key, fixture, archived in (
        (_needs_output_fixture(scenarios), "outputFixture", output.FIXTURE, "output-fixture"),
        ("named-v1" in scenarios, "valueFixture", VALUE_FIXTURE, "value-fixture"),
    ) if needed]
    evidence: dict = {}
    for key, fixture, archived in selected:
        project = Path(inputs["project"])
        if project.stem != fixture:
            destination = root / "fixtures" / fixture
            shutil.copytree(install.TESTS / "fixtures" / fixture, destination,
                            ignore=shutil.ignore_patterns("bin", "obj"))
            project = destination / f"{fixture}.csproj"
            install.run(inputs["buildSdk"], "build", project, "-c", "Debug", "--disable-build-servers", cwd=destination)
        program = project.parent / "bin/Debug/net8.0" / f"{fixture}.dll"
        evidence[key] = retained_fixture(project, program, root / "evidence" / archived)
    return evidence


def capture(platform: str, stamp: dict, root: Path, scenarios: tuple[str, ...], *, assembled: bool = False) -> int:
    install.require(not root.exists(), "this hosted attempt already has an install directory")
    evidence = root / "evidence"
    mode = {"captureMode": "assembled"} if assembled else {}
    manifest = {**stamp, **mode, "scenarios": {}, "failures": []}
    if assembled:
        manifest["productStatus"] = "NOT_QUALIFIED"
    failures = manifest["failures"]
    try:
        fixture = (output.FIXTURE if _needs_output_fixture(scenarios)
                   else VALUE_FIXTURE if not assembled or "named-v1" in scenarios else None)
        prepared, inputs = install.prepare(platform, fixture)
        install.require(root == prepared and inputs["sourceSha"] == stamp["sourceSha"], "install identity changed")
        stock_dir = root / "stock-input"
        stock_dir.mkdir()
        stock = pair.stock_adapter(platform, stock_dir)
        archive_name, pinned_archive, _ = pair.STOCK[platform]
        stock_archive = stock_dir / archive_name
        stock_member = stock.relative_to(stock_dir / "stock").as_posix()
        stock_digest = pair.sha256(stock)
        wheel_digest = pair.sha256(Path(inputs["wheel"]))
        install.require(wheel_digest == DIGEST, "installed wheel does not match the frozen reference digest")
        install.require(install.archive_member(Path(inputs["package"]), pair.HOSTS[platform]) == inputs["hostSha256"],
                        "installed apphost is not the packaged member")
        install.require(install.archive_member(stock_archive, stock_member) == stock_digest,
                        "stock adapter is not the published archive member")
        fixtures = prepare_fixtures(root, inputs, scenarios)
        identity = {**stamp, **inputs, **mode, "wheelSha256": wheel_digest, "referenceReleaseCommit": RELEASE,
                    "referenceVersion": "0.23.17", "referenceEntrySha256": pair.sha256(Path(inputs["reference"])),
                    "stockRelease": pair.STOCK_RELEASE, "stockAdapter": str(stock), "stockAdapterSha256": stock_digest,
                    "stockArchive": str(stock_archive), "stockArchiveSha256": pinned_archive,
                    "stockArchiveMember": stock_member, "stockArchiveMemberSha256": stock_digest,
                    **fixtures}
        pair.save(evidence / "identity.json", identity)
        residue = None
        for scenario in scenarios:
            case = _ASSEMBLED_CASES.get(scenario)
            sides = {}
            comparison = manifest["scenarios"][scenario] = {"sides": sides}
            if case:
                comparison.update(observer=case.observer, journey=case.journey)
                if case.mode is not None:
                    comparison["mode"] = case.mode
                if case.restore_version is not None:
                    comparison["restoreVersion"] = case.restore_version
            observed_rows = {}
            for side in SIDES:
                work, _, path, worker = _cell_locations(root, scenario, side)
                work.mkdir(parents=True, exist_ok=True)
                worker.parent.mkdir(parents=True, exist_ok=True)
                cell: dict = {"evidence": path.relative_to(evidence).as_posix()}
                sides[side] = cell
                if assembled and (platform, scenario, side) == ("windows-x64", "debug-preflight", "reference"):
                    cell.update(status="REFERENCE_DIVERGENCE", historicalReference=_WINDOWS_PREFLIGHT_REFERENCE)
                    pair.save(path / "historical-reference.json", _WINDOWS_PREFLIGHT_REFERENCE)
                    failures.append(f"{scenario}/{side}: historical frozen wheel divergence; no current reference observation")
                    continue
                if residue is not None:
                    cell.update(status="NOT_RUN_PROCESS_RESIDUE", residueFrom=residue)
                    continue
                try:
                    command = [sys.executable, "-B", "-m", MODULE, platform]
                    if assembled:
                        command.append("--assembled")
                    command.extend(("--observe", scenario, side))
                    with worker.with_suffix(".log").open("xb") as log:
                        child = subprocess.run(command, cwd=install.REPO, stdout=log, stderr=subprocess.STDOUT, check=False)
                    cell["workerExit"] = child.returncode
                    report = load(worker.with_suffix(".json"))
                    cell.update(report)
                    family = report["processFamily"]
                    cell["familyEmpty"] = family_empty(platform, family)
                    if assembled and isinstance(family, dict) and (
                        family.get("waitStatus") == "child-live"
                        or (type(active := family.get("activeProcesses")) is int and active > 1)
                    ):
                        residue = f"{scenario}/{side}"
                        failures.append(f"{residue}: live owned processes remain; no subsequent peers will start")
                    singular = (case is not None and case.observer == "output") or scenario in ("debug-preflight", "named-v1")
                    observation = load(path / ("observation.json" if singular else "observations.json"))
                    rows = observed_rows[side] = observation.get("rows", {})
                    cell.update(rows=list(rows or observation.get("calls", {})), issues=observation.get("issues", []),
                                rowErrors=file_row_errors(rows),
                                differences={name: row["differences"] for name, row in rows.items() if row.get("differences")})
                    if observation.get("failure"):
                        cell["issues"].append(observation["failure"])
                    if (child.returncode or cell["issues"] or any(cell["rowErrors"].values())
                            or (assembled and not cell["familyEmpty"])):
                        failures.append(f"{scenario}/{side}: see the worker, observation and raw frames")
                    elif scenario == "plan-files":
                        cell["replayedRequests"] = replay_plan_files(path, platform)
                    elif scenario == "plan-file-supplement":
                        cell["replayedRequests"] = replay_extra_files(path, platform)
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    cell["captureError"] = error_text(exc)
                    failures.append(f"{scenario}/{side}: {cell['captureError']}")
            if case and case.rows:
                results = comparison["rowComparison"] = {}
                for name in case.rows:
                    native, released = (observed_rows.get(side, {}).get(name) for side in SIDES)
                    results[name] = (plans.compare_row(native, released) if case.observer == "restore"
                                     else state.grade(native or {}, released or {}))
                if any(result != "MATCH" for result in results.values()):
                    failures.append(f"{scenario}: required installed comparison rows are unmatched or unproven")
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        failures.append(error_text(exc))
    finally:
        if evidence.is_dir():
            try:
                manifest["profiles"] = locate_profiles(manifest["scenarios"], evidence, failures)
                if "plan-files" in scenarios:
                    manifest["missingResponses"] = {
                        profile: missing for profile, peers in manifest["profiles"].items()
                        if (missing := [side for side, hits in peers.items() if not any(hit["responseObserved"] for hit in hits)])
                    }
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
                failures.append(f"profile indexing: {error_text(exc)}")
            pair.save(evidence / "manifest.json", manifest)
    return int(bool(failures or manifest.get("missingResponses")))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("platform", choices=tuple(pair.HOSTS))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--operations", action="store_true", help="observe only declared diagnostics and named v1 operations")
    mode.add_argument("--assembled", action="store_true", help="capture installed headless witnesses using one package and wheel")
    parser.add_argument("--observe", nargs=2, metavar=("SCENARIO", "SIDE"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    root = install.admit(args.platform)
    stamp = pair.admission(CARD, args.platform, install.REPO, os.environ["GITHUB_SHA"],
                           run_id=int(os.environ["GITHUB_RUN_ID"]), attempt=int(os.environ["GITHUB_RUN_ATTEMPT"]),
                           owned_children=1)
    if args.observe:
        scenario, side = args.observe
        if scenario not in selected_scenarios(assembled=True) or side not in SIDES:
            parser.error("unknown capture worker cell")
        identity = load(root / "evidence" / "identity.json")
        install.require(all(identity[key] == stamp[key] for key in ("sourceSha", "platform", "runId", "attempt")),
                        "worker identity differs from the installed capture")
        install.require(identity.get("captureMode") == ("assembled" if args.assembled else None),
                        "worker mode differs from the installed capture")
        if not args.assembled and scenario in _ASSEMBLED_CASES:
            parser.error("assembled worker cell requires --assembled")
        if args.assembled and (args.platform, scenario, side) == ("windows-x64", "debug-preflight", "reference"):
            parser.error("the assembled Windows reference preflight is historical only")
        return observe_worker(root, identity, scenario, side)
    scenarios = selected_scenarios(operations=args.operations, assembled=args.assembled)
    return capture(args.platform, stamp, root, scenarios, assembled=args.assembled)


if __name__ == "__main__":
    raise SystemExit(main())
