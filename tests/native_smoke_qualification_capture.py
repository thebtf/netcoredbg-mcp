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
from . import native_instrumentation_runner as trace
from . import native_output_parity as output
from . import native_smoke_memory_capture as memory
from . import native_smoke_plan_files as plans
from . import native_smoke_state_matrix as state
from . import native_value_runner as values
from .installed_python_reference import DIGEST, REFERENCE, RELEASE
from .native_expression_family import consumer_family, family_empty
from .native_install_journey import private_env
from .native_smoke_app_diagnostics import exercise_declared_diagnostics
from .native_smoke_plan_replay import replay_extra_files, replay_plan_files
from .native_smoke_probe_profiles import RUN_PROBE, VALIDATE_PROBE

CARD = "NCD-044"
MODULE = "tests.native_smoke_qualification_capture"
SIDES = ("candidate", "reference")
WINDOWS = ("windows-x64",)
SCENARIOS = ("plan-files", "plan-file-supplement", state.PROBE_PROFILES, state.PROBE_GUARD,
             state.PLAN_SOURCE_RETENTION, "direct-plan", "debug-preflight")
OPERATION_SCENARIOS = ("declared-diagnostics", "named-v1")
EVIDENCE_GUIDANCE_SCENARIOS = (state.PROBE_PROFILES, state.PROBE_GUARD)
FILE_EFFECT_SCENARIOS = (f"{output.BASELINE_BUILD}/plan-file", "smoke-evaluation/nested-plan-file")
TOOLS = (plans.VALIDATE, plans.RUN, state.DIRECT, VALIDATE_PROBE, RUN_PROBE)
WINDOWS_MONITOR = state.named_monitor.JOURNEY
LINUX_MEMORY = "linux-original-memory"
QUALIFICATION_CASES = {
    WINDOWS_MONITOR: ("named-monitor", WINDOWS, SIDES),
    state.named_monitor.REFUSAL_JOURNEY: ("named-monitor", WINDOWS, ("candidate",)),
    LINUX_MEMORY: ("linux-memory", ("linux-x64",), ("candidate",)),
}


@dataclass(frozen=True)
class AssembledCase:
    observer: str
    journey: str
    mode: str | None = None
    restore_version: int | None = None
    rows: tuple[str, ...] = ()
    sides: tuple[str, ...] = SIDES
    platforms: tuple[str, ...] = tuple(pair.HOSTS)
    trace_fixture_sides: tuple[str, ...] = ()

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
    AssembledCase("state", state.SETTLE_JOURNEY, rows=tuple(state.SETTLE_EXPECTED),
                  trace_fixture_sides=("candidate",)),
    AssembledCase("state", state.ROOT_TRACE_CLEANUP, rows=(state.ROOT_TRACE_CLEANUP,),
                  trace_fixture_sides=SIDES),
    AssembledCase("state", state.CASE_TRACE_CLEANUP, rows=(state.CASE_TRACE_CLEANUP,),
                  sides=("candidate",), trace_fixture_sides=("candidate",)),
    AssembledCase("files", "plan-file-grammar"),
    AssembledCase("restore", "fixture-restore", restore_version=1, rows=plans.RESTORE_ROWS),
    AssembledCase("restore", "fixture-restore-v2", restore_version=2, rows=plans.RESTORE_ROWS),
    *(AssembledCase("output", journey, mode=mode) for journey in (
        "mixed-output-oracle", "output-phases", output.BASELINE_LAUNCH, output.BASELINE_BUILD,
        "smoke-owned-cleanup", "app-diagnostics", output.LAUNCH_DIAGNOSTICS, output.DIRECTORY_POLL,
        output.V1_LAUNCH, output.V1_OUTPUT, output.V1_SCOPE,
    ) for mode in (("direct", "durable") if journey in output.PAIRED_MODES
                   else ("direct", "plan-file") if journey == output.BASELINE_BUILD else (None,))),
    *(AssembledCase("values", "smoke-evaluation", mode=mode, platforms=platforms) for mode, platforms in (
        ("stopped", tuple(pair.HOSTS)), ("running", tuple(pair.HOSTS)),
        ("nested", WINDOWS), ("nested-plan-file", tuple(pair.HOSTS)),
    )),
    AssembledCase("instrumentation", "smoke-tracepoint"),
    AssembledCase("instrumentation", "smoke-nested-tracepoint"),
    AssembledCase("instrumentation", "smoke-process-metric", platforms=WINDOWS),
    AssembledCase("attached-memory", memory.ATTACH_METRIC, platforms=("linux-x64",)),
    AssembledCase("attached-memory", memory.ATTACH_CASE_MEMORY),
)}

HISTORICAL_SCENARIOS = ("debug-preflight", "smoke-evaluation/running", memory.ATTACH_CASE_MEMORY)
PENDING_HISTORICAL_COMPARISON = "PENDING_HISTORICAL_COMPARISON"

_WINDOWS_PREFLIGHT_REFERENCE = {
    "sourceSha": "db18dde2f55420c6075c9bd553da0c11cefcd2e5",
    "runId": 47746226274,
    "attempt": 1,
    "jobId": 146388548191,
    "artifactId": 16027952377,
    "member": "scenarios/debug-preflight/reference/frames.json",
    "artifactSha256": "49d2826b10c89a793a5f0fc586daf8a7da9e6d432fef1e93b67febd1e5c1d061",
    "observation": "Request 29 stopped again at a breakpoint after request 26 listed no point. "
                   "There was no post-line output or normal fixture exit.",
    "limitation": "No current reference frames. The unchanged wheel operation was not repeated.",
}


_RUNNING_EVALUATION_REFERENCE = {
    "linux-x64": (146237507436, 16007608338, "c5de170fb39514ba8e51d0550173c8b566c1940bf96638401bf92c23b2b01fe8"),
    "windows-x64": (146237507109, 16008067512, "d77775f84caa1240e8a66bf36b4f1ebe94a02d22d313d8dca6edae940845d828"),
}


_CASE_MEMORY_REFERENCE = {
    "windows-x64": (146278606925, 16013122744, "d034a1f206405af88386c564e6d70f0764be0a7511b0ed98b0f3202a789f5ecc"),
    "linux-x64": (146278606725, 16013253066, "2a3bccbe760db7b0a838a4ea6557e7c4640df2900adc6fa17ed0fcb269618e8c"),
}


def historical_reference(platform: str, scenario: str) -> dict | None:
    if (platform, scenario) == ("windows-x64", "debug-preflight"):
        return _WINDOWS_PREFLIGHT_REFERENCE
    if scenario == "smoke-evaluation/running" and platform in _RUNNING_EVALUATION_REFERENCE:
        job, artifact, digest = _RUNNING_EVALUATION_REFERENCE[platform]
        return {"sourceSha": "918a7f969cebb5840cc8d0c0f99e3d2daaafeca8", "runId": 47698696775,
                "attempt": 1, "jobId": job, "artifactId": artifact, "artifactSha256": digest, "member": "reference/frames.json",
                "observation": "The released wheel admitted the plan, then request 5 returned BLOCKED: "
                               "Program did not pause within 5 seconds. No value was reported.",
                "limitation": "Historical provenance only. The unchanged wheel operation was not repeated."}
    if scenario == memory.ATTACH_CASE_MEMORY and platform in _CASE_MEMORY_REFERENCE:
        job, artifact, digest = _CASE_MEMORY_REFERENCE[platform]
        return {"sourceSha": "6bdcf65d1014a01d2f9416e3f4608390468ab1a1", "runId": 47711686381,
                "attempt": 1, "jobId": job, "artifactId": artifact, "artifactSha256": digest, "member": "raw/reference/frames.json",
                "observation": "The released wheel completed request 5 with PASS but both memory fields were "
                               "blocked: target process id unavailable. It did not assert the observed growth.",
                "limitation": "Historical provenance only. The unchanged wheel operation was not repeated."}
    return None


def selected_scenarios(*, operations: bool = False, assembled: bool = False, file_effects: bool = False,
                       evidence_guidance: bool = False) -> tuple[str, ...]:
    if evidence_guidance:
        return EVIDENCE_GUIDANCE_SCENARIOS
    if file_effects:
        return FILE_EFFECT_SCENARIOS
    if assembled:
        return (*SCENARIOS, *OPERATION_SCENARIOS, *_ASSEMBLED_CASES)
    return OPERATION_SCENARIOS if operations else SCENARIOS


def _cell_locations(root: Path, scenario: str, side: str) -> tuple[Path, Path, Path, Path]:
    case = _ASSEMBLED_CASES.get(scenario)
    journey = case.journey if case else scenario
    work, archive = root / "work" / journey, root / "evidence" / "scenarios" / journey
    if case and case.mode:
        return work, archive, archive / side / case.mode, archive / side / f"{case.mode}-worker"
    directory = "candidate-non-input" if scenario == state.named_monitor.REFUSAL_JOURNEY else side
    return work, archive, archive / directory, archive / f"{side}-worker"


def load(path: Path):
    return json.loads(path.read_bytes())


def error_text(exc: Exception) -> str:
    return f"{type(exc).__name__}: {exc}"


def wire_message(raw: dict) -> tuple[str, dict]:
    direction = raw["direction"]
    message = json.loads(raw["text"]) if "text" in raw else raw
    if direction not in ("sent", "received") or not isinstance(message, dict):
        raise ValueError("invalid retained MCP frame")
    return direction, message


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
                frames = [wire_message(raw) for raw in load(path)]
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


def build_trace_fixture(root: Path, sdk: Path, archive: Path) -> dict:
    fixture = install.TESTS / "fixtures" / trace.FIXTURE
    project_dir = root / "project" / trace.FIXTURE
    shutil.copytree(fixture, project_dir, ignore=shutil.ignore_patterns("bin", "obj"))
    project = project_dir / f"{trace.FIXTURE}.csproj"
    pair.command([str(sdk), "build", str(project), "-c", "Debug", "--disable-build-servers"], project_dir, timeout=120)
    program = project_dir / "bin" / "Debug" / "net8.0" / f"{trace.FIXTURE}.dll"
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


async def exercise_file_grammar(peer, project: Path, archive: Path, record: dict) -> None:
    marker = project / "grammar-marker.json"
    plan = plans.file_json_plan({"id": "one-source", "expression": plans.EXPRESSION}, marker)
    valid = project / "valid.json"
    pair.save(valid, plan)
    pair.save(marker, {"run_id": uuid4().hex})
    choice_refusal = "provide exactly one runtime smoke plan input: plan or plan_path"
    cases = [("neither", {}, None, choice_refusal),
             ("both", {"plan": plan, "plan_path": str(valid)}, None, choice_refusal)]
    for filename, kind, payload, reason in (
        ("directory.json", "json", None, "plan_path read failed"),
        ("invalid-utf8.json", "json", b'{"description":"\xc3"}', "plan_path UTF-8 decode failed"),
        ("sequence.YML", "yaml", b'- 1\n- 2\n', "plan_path YAML root must be an object"),
    ):
        path = project / filename
        if payload is None:
            path.mkdir()
        else:
            path.write_bytes(payload)
            shutil.copyfile(path, archive / filename)
        cases.append((filename, {"plan_path": str(path)}, plans.plan_source(path, kind), reason))
    for source_file in (valid, marker):
        shutil.copyfile(source_file, archive / source_file.name)

    observations = record["fileObservations"] = {}
    with state.watch_relative_payloads({"plan": valid, "marker": marker}, observations) as poll:
        for name, args, source, reason in cases:
            for stage, tool in (("validate", plans.VALIDATE), ("run", plans.RUN)):
                request, data, _ = await plans.call(peer, tool, args)
                row = record["rows"][f"{name}/{stage}"] = {"requestId": request, "opened": poll(), "error": None}
                error = plans.validation_error(data, source, reason)
                if row["opened"] or data.get("action_count", 0) != 0 or data.get("cases"):
                    error = error or "refused source choice opened the valid input or performed an action"
                row["error"] = error
                if run_id := plans.run_id_of(data):
                    await plans.durable(peer, run_id, row)
                    row["openedAfterRun"] = poll()
                    return


async def observe_extra_files(side: str, entry: Path, adapter: Path, work: Path, archive: Path,
                              scenario: str) -> None:
    project = work / "project"
    declared = scenario == "declared-diagnostics"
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
                    exercise = (exercise_declared_diagnostics if declared else exercise_file_grammar
                                if scenario == "plan-file-grammar" else exercise_extra_files)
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


def private_observer_environment(cwd: Path, out: Path, identity: dict, entry: Path, side: str) -> dict:
    candidate = side == "candidate"
    env = private_env(cwd, identity["platform"], Path(identity["buildSdk"]), entry, candidate)
    if candidate:
        directories = pair.require_no_python(env)
        lookups = {name: shutil.which(name, path=env["PATH"]) for name in sorted(pair.PYTHON_NAMES)}
        install.require(not any(lookups.values()), "a Python entry is discoverable on candidate PATH")
        pair.save(out.parent / f"{out.name}-python-path.json", {"directories": directories, "lookups": lookups})
    return env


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
    if scenario == LINUX_MEMORY:
        from . import native_linux_owned_memory as linux_memory

        directory, out = work / side, archive / side
        directory.mkdir(parents=True)
        out.mkdir(parents=True)
        record = {"explicit": {}}
        try:
            explicit, original = directory / "explicit", out / "explicit"
            explicit.mkdir()
            original.mkdir()
            fixture = Path(identity["attachFixture"]["program"])
            await linux_memory.observe(entry, adapter, fixture, explicit, original, record["explicit"], attest_stdout=True)
            await linux_memory.observe_remaining(entry, adapter, fixture, directory, out, record)
        finally:
            pair.save(out / "observations.json", record)
    elif scenario == WINDOWS_MONITOR:
        monitor = state.named_monitor
        witness = monitor.WindowsWitness()
        desktop = witness.input_state()
        pair.save(archive / f"{side}-input-desktop.json", desktop)
        install.require(desktop["station"].casefold() == "winsta0" and desktop["input"]["receivesInput"]
                        and desktop["observer"] == desktop["input"], "no active hosted Windows input desktop")
        await monitor.observe(side, entry, adapter, work / side, archive / side, witness, desktop)
    elif scenario == state.named_monitor.REFUSAL_JOURNEY:
        await state.named_monitor.observe_pair(entry, None, adapter, work, archive)
    elif scenario == state.PROBE_GUARD and identity.get("captureMode") in ("qualification", "guard-diagnostic"):
        install.require(program is not None, "missing retained stock guard fixture")
        launcher = Path(identity["guardStockLauncher"]) if identity["platform"] == "windows-x64" else None
        await state.observe(side, entry, adapter, work / side, archive / side, scenario, program,
                            guard_stock=(identity["stockAdapterSha256"], launcher))
    elif case and case.observer == "state":
        args = (side, entry, adapter, work / side, archive / side, case.journey)
        if side in case.trace_fixture_sides:
            install.require(program is not None, "missing owned trace fixture")
            windows_clock = None
            if (identity.get("captureMode") == "qualification" and identity["platform"] == "windows-x64"
                    and side == "candidate" and scenario == state.SETTLE_JOURNEY):
                windows_clock = Path(identity["windowsFileOpenClock"])
                install.require(pair.sha256(windows_clock) == identity["windowsFileOpenClockSha256"],
                                "the file-open observer differs from the one built for this job")
            await state.observe(*args, program=program, windows_clock=windows_clock)
        else:
            await state.observe(*args)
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
    elif scenario in ("plan-file-supplement", "declared-diagnostics", "plan-file-grammar"):
        await observe_extra_files(side, entry, adapter, work / side, archive / side, scenario)
    elif scenario == "named-v1" or case and case.observer == "values":
        relative = Path(side, case.mode) if case and case.mode else Path(side)
        directory, out = work / relative, archive / relative
        directory.mkdir(parents=True)
        source = Path(identity["valueFixture"]["project"]).with_name("Program.cs")
        marker, = (i for i, line in enumerate(source.read_text(encoding="utf-8-sig").splitlines(), 1)
                   if line.endswith("// NCD040_VALUE_STOP"))
        env = private_observer_environment(directory, out, identity, entry, side)
        await values.observe(side, entry, adapter, env, directory, out,
                             Path(identity["valueFixture"]["program"]), source, marker,
                             smoke_evaluation=case.mode if case else "named-v1")
    elif case and case.observer == "instrumentation":
        directory, out = work / side, archive / side
        directory.mkdir()
        env = private_observer_environment(directory, out, identity, entry, side)
        if side == "candidate":
            env["LOG_LEVEL"] = "DEBUG"
        fixture = identity["traceFixture"]
        await trace.observe(side, entry, adapter, env, directory, out,
                            Path(fixture["program"]), Path(fixture["project"]).with_name("Program.cs"), case.journey)
    elif case and case.observer == "attached-memory":
        out = archive / side
        qualification = identity.get("captureMode") == "qualification"
        await memory.observe(side, entry, adapter, work / side, out,
                             Path(identity["attachFixture"]["program"]), identity["platform"],
                             identity["sourceSha"], case.journey, qualification=qualification)
        if qualification and case.journey == memory.ATTACH_CASE_MEMORY:
            record = load(out / "observation.json")["attach"]["caseMemory"]
            marker, = record["plan"]["cases"][0]["transitions"][0]["probes"]
            source = Path(marker["path"])
            install.require(source.name == "case-memory-baseline.json" and source.resolve().is_relative_to((work / side).resolve())
                            and not source.is_symlink(), "attached case used a different baseline file")
            shutil.copyfile(source, out / source.name)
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
    work, archive, cell, worker = _cell_locations(root, scenario, side)
    report: dict = {"error": None, "processFamily": None}
    try:
        program = None
        case = _ASSEMBLED_CASES.get(scenario)
        if scenario == state.PROBE_GUARD or case and side in case.trace_fixture_sides:
            fixture_dir = archive / "fixtures" / side
            fixture = build_trace_fixture(work / side, Path(identity["buildSdk"]), fixture_dir)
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
        if identity.get("captureMode") in ("qualification", "guard-diagnostic"):
            from .native_smoke_qualification_receipt import binding, members

            try:
                if scenario == state.PROBE_GUARD and cell.is_dir() and (fixture_dir := archive / "fixtures" / side).is_dir():
                    shutil.move(fixture_dir, cell / "fixture")
                report["members"] = members(cell)
            except OSError as exc:
                report["error"] = report["error"] or error_text(exc)
            report.update(binding(identity), scenario=scenario, side=side)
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


def needs_observer(scenarios: tuple[str, ...], observer: str) -> bool:
    return any(case.observer == observer for name in scenarios if (case := _ASSEMBLED_CASES.get(name)))


def prepare_fixtures(root: Path, inputs: dict, scenarios: tuple[str, ...]) -> dict:
    selected = [(key, fixture, archived) for needed, key, fixture, archived in (
        (_needs_output_fixture(scenarios), "outputFixture", output.FIXTURE, "output-fixture"),
        ("named-v1" in scenarios or needs_observer(scenarios, "values"),
         "valueFixture", values.FIXTURE, "value-fixture"),
        (needs_observer(scenarios, "instrumentation"), "traceFixture", trace.FIXTURE, "trace-fixture"),
        (needs_observer(scenarios, "attached-memory") or LINUX_MEMORY in scenarios,
         "attachFixture", memory.FIXTURE, "attach-fixture"),
    ) if needed]
    evidence: dict = {}
    for key, fixture, archived in selected:
        project = Path(value) if (value := inputs.get("project")) else None
        if project is None or project.stem != fixture:
            destination = root / "fixtures" / fixture
            shutil.copytree(install.TESTS / "fixtures" / fixture, destination,
                            ignore=shutil.ignore_patterns("bin", "obj"))
            project = destination / f"{fixture}.csproj"
            install.run(inputs["buildSdk"], "build", project, "-c", "Debug", "--disable-build-servers", cwd=destination)
        program = project.parent / "bin/Debug/net8.0" / f"{fixture}.dll"
        evidence[key] = retained_fixture(project, program, root / "evidence" / archived)
    return evidence


def assembled_row_status(case: AssembledCase, name: str, observations: dict) -> str:
    peers = {side: rows.get(name, {}) for side, rows in observations.items()}
    if case.journey == state.SETTLE_JOURNEY or case.journey == state.CASE_TRACE_CLEANUP:
        expected = (state.SETTLE_EXPECTED[name] if case.journey == state.SETTLE_JOURNEY
                    else {"candidate": state.CASE_TRACE_VERDICT})
        for side, verdict in expected.items():
            row = peers.get(side, {})
            if row.get("errors") != [] or row.get("verdict") != verdict:
                return "NATIVE_UNPROVEN" if side == "candidate" else "REFERENCE_UNPROVEN"
        return "MATCH" if len(expected) == len(SIDES) else "NATIVE_VERIFIED"
    native, released = (peers.get(side, {}) for side in SIDES)
    return plans.compare_row(native, released) if case.observer == "restore" else state.grade(native, released)


def capture(platform: str, stamp: dict, root: Path, scenarios: tuple[str, ...], *, assembled: bool = False,
            qualification: bool = False, guard_diagnostic: bool = False) -> int:
    from . import native_smoke_qualification_receipt as receipt

    install.require(not root.exists(), "this hosted attempt already has an install directory")
    evidence = root / "evidence"
    mode = ({"captureMode": "qualification"} if qualification else
            {"captureMode": "guard-diagnostic"} if guard_diagnostic else
            {"captureMode": "assembled"} if assembled else {})
    bound_worker = qualification or guard_diagnostic
    manifest = {**stamp, **mode, "scenarios": {}, "failures": []}
    if assembled:
        manifest["productStatus"] = "NOT_QUALIFIED"
    failures = manifest["failures"]
    try:
        fixture = (output.FIXTURE if _needs_output_fixture(scenarios)
                   else values.FIXTURE if (not assembled and not guard_diagnostic) or "named-v1" in scenarios else None)
        prepared, inputs = install.prepare(platform, fixture, qualification_zip=True)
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
        if qualification and platform == "windows-x64" and state.SETTLE_JOURNEY in scenarios:
            name = "HostedFileOpenClock"
            source = root / "fixtures" / name
            shutil.copytree(install.TESTS / "fixtures" / name, source, ignore=shutil.ignore_patterns("bin", "obj"))
            built = source / "published"
            install.run(inputs["buildSdk"], "publish", source / f"{name}.csproj", "-c", "Release", "-o", built,
                        "--disable-build-servers", cwd=source)
            witness = built / f"{name}.exe"
            fixtures.update(windowsFileOpenClock=str(witness), windowsFileOpenClockSha256=pair.sha256(witness))
        if bound_worker and platform == "windows-x64" and state.PROBE_GUARD in scenarios:
            name = "NativeStockGuardLauncher"
            location = root / "fixtures" / name
            shutil.copytree(install.TESTS / "fixtures" / name, location, ignore=shutil.ignore_patterns("bin", "obj"))
            install.run(inputs["buildSdk"], "build", location / f"{name}.csproj", "-c", "Release",
                        "--disable-build-servers", cwd=location)
            launcher = location / "bin" / "Release" / "net8.0" / f"{name}.exe"
            fixtures.update(guardStockLauncher=str(launcher), guardStockLauncherSha256=pair.sha256(launcher))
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
            comparison: dict = {"sides": sides}
            manifest["scenarios"][scenario] = comparison
            qualification_case = QUALIFICATION_CASES.get(scenario) if qualification else None
            if qualification_case:
                observer, platforms, applicable_sides = qualification_case
                comparison.update(observer=observer, journey=scenario)
                if platform not in platforms:
                    comparison["status"] = "NOT_APPLICABLE"
                    continue
            else:
                applicable_sides = case.sides if case else SIDES
            if case:
                comparison.update(observer=case.observer, journey=case.journey)
                if platform not in case.platforms:
                    comparison["status"] = "NOT_APPLICABLE"
                    continue
                if case.mode is not None:
                    comparison["mode"] = case.mode
                if case.restore_version is not None:
                    comparison["restoreVersion"] = case.restore_version
            observed_rows = {}
            for side in applicable_sides:
                work, _, path, worker = _cell_locations(root, scenario, side)
                work.mkdir(parents=True, exist_ok=True)
                worker.parent.mkdir(parents=True, exist_ok=True)
                cell: dict = {"evidence": path.relative_to(evidence).as_posix()}
                sides[side] = cell
                historical = historical_reference(platform, scenario) if assembled and side == "reference" else None
                if historical is not None:
                    cell.update(status=PENDING_HISTORICAL_COMPARISON if qualification else "REFERENCE_DIVERGENCE",
                                historicalReference=historical)
                    pair.save(path / "historical-reference.json", historical)
                    if not qualification:
                        failures.append(f"{scenario}/{side}: historical comparison missing; no current reference observation")
                    continue
                if residue is not None:
                    cell.update(status="NOT_RUN_PROCESS_RESIDUE", residueFrom=residue)
                    continue
                try:
                    command = [sys.executable, "-B", "-m", MODULE, platform]
                    if qualification:
                        command.append("--qualification")
                    elif guard_diagnostic:
                        command.append("--probe-guard")
                    elif assembled:
                        command.append("--assembled")
                    command.extend(("--observe", scenario, side))
                    with worker.with_suffix(".log").open("xb") as log:
                        residue = f"{scenario}/{side}"
                        cell["familyEmpty"] = False
                        child = subprocess.run(command, cwd=install.REPO, stdout=log, stderr=subprocess.STDOUT, check=False)
                    cell["workerExit"] = child.returncode
                    if bound_worker:
                        cell["worker"] = worker.with_suffix(".json").relative_to(evidence).as_posix()
                    report = load(worker.with_suffix(".json"))
                    install.require(isinstance(report, dict) and (report.get("error") is None
                                    or isinstance(report["error"], str)) and "error" in report, "invalid worker report")
                    family = report["processFamily"]
                    cell.update(error=report["error"], processFamily=family)
                    if bound_worker:
                        install.require(receipt.binding(report) == receipt.binding(identity)
                                        and report["scenario"] == scenario and report["side"] == side,
                                        "worker report belongs to a different cell")
                        cell.update(receipt.binding(report), scenario=scenario, side=side, members=report.get("members", {}))
                    family_keys = ({"kind", "observerPid", "activeProcesses", "totalProcesses"} if platform == "windows-x64"
                                   else {"kind", "observerPid", "waitStatus"})
                    if family_empty(platform, family) and family.keys() == family_keys:
                        cell["familyEmpty"] = True
                        residue = None
                    else:
                        failures.append(f"{residue}: owned process family was not proved empty; no subsequent peers will start")
                    singular = (case is not None and case.observer in ("output", "values", "instrumentation", "attached-memory")
                                or scenario in ("debug-preflight", "named-v1"))
                    observation = load(path / ("observation.json" if singular else "observations.json"))
                    rows = observed_rows[side] = observation.get("rows", {})
                    cell.update(rows=list(rows or observation.get("calls", {})), issues=observation.get("issues", []),
                                rowErrors=file_row_errors(rows),
                                differences={name: row["differences"] for name, row in rows.items() if row.get("differences")})
                    for error in (observation.get("failure"), observation.get("error")):
                        if error:
                            cell["issues"].append(error)
                    if difference := observation.get("confirmedReferenceDifference"):
                        cell["confirmedReferenceDifference"] = difference
                    if (child.returncode or cell["issues"] or any(cell["rowErrors"].values())
                            or (assembled and not cell["familyEmpty"])):
                        failures.append(f"{scenario}/{side}: see the worker, observation and raw frames")
                    elif case and case.observer == "attached-memory":
                        cell["metricEvidence"] = load(path / memory.VERDICT_FILE)
                    elif scenario == "plan-files":
                        cell["replayedRequests"] = replay_plan_files(path, platform)
                    elif scenario == "plan-file-supplement":
                        cell["replayedRequests"] = replay_extra_files(path, platform)
                    elif guard_diagnostic:
                        folder, original, _ = receipt.peer_cell(evidence, identity, manifest["scenarios"], scenario, side)
                        cell["replayedRequests"] = receipt.replay_guard(folder, original, identity, side=side,
                                                                        observer_pid=family["observerPid"])
                    elif not qualification and scenario in EVIDENCE_GUIDANCE_SCENARIOS:
                        cell["replayedRequests"] = receipt.replay_wrapper(path, observation, scenario, platform, side=side)
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    cell["captureError"] = error_text(exc)
                    failures.append(f"{scenario}/{side}: {cell['captureError']}")
            if case and case.rows:
                results = comparison["rowComparison"] = {
                    name: assembled_row_status(case, name, observed_rows) for name in case.rows
                }
                if any(result not in ("MATCH", "NATIVE_VERIFIED") for result in results.values()):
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
            if qualification:
                try:
                    receipt.prepare(evidence, manifest)
                except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
                    manifest["qualificationError"] = error_text(exc)
                else:
                    manifest["productStatus"] = "PRODUCT_WORKS"
            pair.save(evidence / "manifest.json", manifest)
    if qualification:
        return int(manifest["productStatus"] != "PRODUCT_WORKS")
    return int(bool(failures or manifest.get("missingResponses")))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("platform", choices=tuple(pair.HOSTS))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--operations", action="store_true", help="observe only declared diagnostics and named v1 operations")
    mode.add_argument("--evidence-guidance", action="store_true", help="observe only probe admission evidence follow-ups")
    mode.add_argument("--probe-guard", action="store_true", help="observe only the exact stock tracepoint guard")
    mode.add_argument("--assembled", action="store_true", help="capture installed headless witnesses using one package and wheel")
    mode.add_argument("--file-effects", action="store_true", help="capture only the file-backed build and nested evaluation")
    mode.add_argument("--qualification", action="store_true", help="verify all required installed evidence")
    mode.add_argument("--receipt", action="store_true", help="emit the receipt after both hosted uploads")
    parser.add_argument("--observe", nargs=2, metavar=("SCENARIO", "SIDE"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    root = install.admit(args.platform)
    stamp = pair.admission(CARD, args.platform, install.REPO, os.environ["GITHUB_SHA"],
                           run_id=int(os.environ["GITHUB_RUN_ID"]), attempt=int(os.environ["GITHUB_RUN_ATTEMPT"]),
                           owned_children=1)
    formal = args.qualification or args.receipt
    bound_worker = formal or args.probe_guard
    if bound_worker:
        if args.platform not in ("windows-x64", "linux-x64"):
            parser.error("qualification and guard diagnostics require Windows x64 or Linux x64")
        install.require(os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch", "requires a hosted dispatch")
        job_id = int(os.environ["NCD044_JOB_ID"])
        install.require(job_id > 0, "invalid hosted qualification job ID")
        stamp["jobId"] = job_id
    if args.receipt:
        from .native_smoke_qualification_receipt import emit

        emit(root, stamp, os.environ["NCD044_EVIDENCE_DIGEST"], os.environ["NCD044_PACKAGE_DIGEST"])
        return 0
    if args.observe:
        scenario, side = args.observe
        if scenario not in (*selected_scenarios(assembled=True), *QUALIFICATION_CASES) or side not in SIDES:
            parser.error("unknown capture worker cell")
        identity = load(root / "evidence" / "identity.json")
        install.require(all(identity[key] == stamp[key] for key in ("sourceSha", "platform", "runId", "attempt")),
                        "worker identity differs from the installed capture")
        mode = ("qualification" if formal else "guard-diagnostic" if args.probe_guard
                else "assembled" if args.assembled else None)
        install.require(identity.get("captureMode") == mode, "worker mode differs from the installed capture")
        if bound_worker:
            install.require(identity["jobId"] == stamp["jobId"], "worker belongs to a different hosted job")
        if args.probe_guard and scenario != state.PROBE_GUARD:
            parser.error("guard diagnostic worker accepts only probe-guard")
        if scenario in QUALIFICATION_CASES:
            _, platforms, sides = QUALIFICATION_CASES[scenario]
            if not formal or args.platform not in platforms or side not in sides:
                parser.error("observer not applicable to this qualification job")
        if not (args.assembled or formal) and scenario in _ASSEMBLED_CASES:
            parser.error("assembled worker cell requires --assembled")
        if (case := _ASSEMBLED_CASES.get(scenario)) and (side not in case.sides or args.platform not in case.platforms):
            parser.error("observer not applicable to this platform or installed peer")
        if (args.assembled or formal) and side == "reference" and historical_reference(args.platform, scenario):
            parser.error("the assembled reference observation is historical only")
        return observe_worker(root, identity, scenario, side)
    if args.probe_guard:
        return capture(args.platform, stamp, root, (state.PROBE_GUARD,), guard_diagnostic=True)
    scenarios = selected_scenarios(operations=args.operations, assembled=args.assembled or formal,
                                   file_effects=args.file_effects, evidence_guidance=args.evidence_guidance)
    if formal:
        scenarios = (*scenarios, *QUALIFICATION_CASES)
    return capture(args.platform, stamp, root, scenarios,
                   assembled=args.assembled or args.file_effects or args.evidence_guidance or formal,
                   qualification=args.qualification)


if __name__ == "__main__":
    raise SystemExit(main())
