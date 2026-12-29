"""Replay NCD-009 originals from one admitted Windows install and bind both uploads."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any
from zipfile import ZipFile

from . import installed_python_reference as frozen
from . import native_installed_pair as pair
from . import native_smoke_cursor_qualification as cursors
from . import native_smoke_media_pair as media
from . import native_smoke_qualification_capture as capture
from . import native_smoke_qualification_receipt as replay
from .native_expression_receipt import transactions
from .native_smoke_plan_replay import replay_plan_files
from .native_window_discovery_runner import exited_cleanly, read_installed_entry

CARD = "NCD-009"
PLATFORM = "windows-x64"
HOST = pair.HOSTS[PLATFORM]
PACKAGE = f"netcoredbg-mcp-native-{PLATFORM}.zip"
CRITERIA = ("AC-009-1", "AC-009-2")
MEDIA_CASES = ("plain", "positive", "stale", "missing", "conflict", "ordinary-fail", "held", "recovery", "fresh")
PLAN_GRAMMAR = tuple(dict.fromkeys(name for criterion in replay.CRITERIA
                                  for name in replay.criterion_scenarios(PLATFORM, criterion)))
ACTIONS = frozenset({
    "noop", "ui.noop", "wait", "ui.invoke", "ui.click", "ui.input.ensure_target", "ui.click_verified",
    "ui.right_click_verified", "ui.double_click_verified", "ui.hover", "ui.drag", "ui.key_sequence",
    "ui.text.type_replace_selection", "ui.grid.assert_range", "ui.grid.get_state", "ui.grid.ensure_visible",
    "ui.grid.select_row", "ui.grid.select", "ui.grid.click_row", "ui.grid.right_click_row", "ui.grid.double_click_row",
})
UI_PROBES = frozenset({"ui.property", "ui.text", "ui.grid", "ui.grid.viewport", "oracle_pack"})
REQUIRED_UI = frozenset({"baseline-owned-invoke", "drag-held-grid-reveal", "drag-escape-no-reorder",
                         "v1-mixed-invoke-assert"})
FRAMEWORKS = frozenset({"winforms-invoke", "avalonia-invoke"})
UI_TEMPLATES = frozenset({"radio-group-set", "toggle-setting-ab", "setting-ab-row-effect", "novascript-action-oracle"})
CLEANUP_CASES = frozenset({"cleanup-profile-teardown", "cleanup-profile-teardown-default",
                           "cleanup-profile-teardown-explicit", "cleanup-profile-teardown-following-noop"})
MEDIA_DELTA = {"approvedMainDelta": 498, "sourceSha": "b922a4d02efeff40662fc3c3d1db9f1a2cb6fb49",
               "runId": 46826848990, "jobId": 143273929206,
               "scope": "Opt-in media lineage and private versus public identity; the frozen wheel does not implement this option."}

load = capture.load
require = replay.require


WINDOWS_QUALIFICATION = ("qualification", "smoke-installed-windows")
WINDOWS_ASSEMBLY = ("qualification", "candidate-assembled")
WINDOWS_OBSERVERS = {
    ("diagnostic", "smoke-installed-actions"): ("actions", "actions-reference"),
    ("diagnostic", "smoke-installed-frameworks"): ("frameworks",),
    ("diagnostic", "smoke-installed-generated"): ("generated",),
    ("diagnostic", "smoke-installed-media"): ("media",),
    ("diagnostic", "smoke-installed-profiles"): ("installed-profiles",),
}
WINDOWS_OBSERVERS[WINDOWS_QUALIFICATION] = tuple(name for group in WINDOWS_OBSERVERS.values() for name in group)
WINDOWS_OBSERVERS[WINDOWS_ASSEMBLY] = WINDOWS_OBSERVERS[WINDOWS_QUALIFICATION]
WINDOWS_OBSERVERS["diagnostic", "smoke-installed-custody"] = ("custody",)
WINDOWS_OBSERVERS["diagnostic", "smoke-installed-grid-refresh"] = ("grid-refresh",)
WINDOWS_OBSERVERS["diagnostic", "smoke-installed-attachment"] = ("attachment",)


def selected_observers(mode, scope):
    try:
        return WINDOWS_OBSERVERS[mode, scope]
    except KeyError:
        raise ValueError("unsupported Windows smoke mode and scope") from None


async def run_observers(mode, scope, lanes, evidence, qualify):
    from .native_smoke_frozen_windows import compare_ordinary

    selected = selected_observers(mode, scope)
    outcomes = {}
    for name in selected:
        stage = "capture"
        try:
            record = await lanes[name]()
            stage = "validate"
            if name == "installed-profiles":
                require(not load(evidence / name / "replayed.json")["gaps"], "incomplete profile observations")
            elif name == "frameworks":
                require(set(record) == FRAMEWORKS and all(
                    set(sides) == set(capture.SIDES) and all(arm["status"] == "PASS" for arm in sides.values())
                    for sides in record.values()), "incomplete framework comparison")
            else:
                require(record["status"] == "OBSERVED" and not record.get("issues") and not record.get("errors")
                        and not record.get("gaps"),
                        "incomplete smoke observations")
            outcomes[name] = "OBSERVED"
        except capture.plans.InputReleaseUnconfirmed as error:
            outcomes[name] = {"stage": stage, "error": type(error).__name__}
            pair.save(evidence / "reservation-outcomes.json", outcomes)
            raise
        except (AssertionError, OSError, RuntimeError, TypeError, ValueError, KeyError, IndexError) as error:
            outcomes[name] = {"stage": stage, "error": type(error).__name__}
    pair.save(evidence / "reservation-outcomes.json", outcomes)
    if "actions" in selected:
        comparison = compare_ordinary(evidence / "actions", evidence / "actions-reference")
        pair.save(evidence / "ordinary-comparison.json", comparison)
        require(comparison["status"] == "COMPARED", "paired action evidence is incomplete or divergent")
    require(all(status == "OBSERVED" for status in outcomes.values()), "incomplete installed smoke observations")
    if mode == "qualification":
        qualify()


def verify_smoke_receiver(root, evidence, stamp, package, candidate, inputs):
    from .native_assembled_candidate import Origin, require_assembly_dispatch, require_consumer, verify_install

    env = os.environ
    mode = env["CANDIDATE_MODE"]
    route = (env.get("NCD009_MODE"), env.get("NCD009_SCOPE"))
    require(env.get("SMOKE_CARD") == stamp["card"] == "NCD-047"
            and env.get("GITHUB_JOB") == "smoke-installed-windows"
            and mode == route[0] and route in (("diagnostic", "candidate-smoke"), WINDOWS_ASSEMBLY),
            "wrong installed smoke dispatch")
    if mode == "qualification":
        from .native_assembled_profiles import check_registration, positive, same_keys

        require(env.get("GITHUB_ACTIONS") == "true", "Expected a hosted smoke qualification")
        require_assembly_dispatch(env)
        run, attempt = int(env["GITHUB_RUN_ID"]), int(env["GITHUB_RUN_ATTEMPT"])
        current = Origin(PLATFORM, env["GITHUB_SHA"], run, attempt)
        observer = current.stamp()
        admitted = pair.admission(stamp["card"], PLATFORM, frozen.TESTS.parent, current.source,
                                  run_id=run, attempt=attempt, owned_children=0)
        check_registration(inputs)
        require(same_keys(stamp, admitted, admitted)
                and positive(stamp["jobId"]) and str(stamp["jobId"]) == env.get("NCD009_JOB_ID")
                and stamp["jobId"] != inputs["producerJobId"] and inputs.get("runnerImage") == admitted["runnerImage"]
                and isinstance(inputs.get("observer"), dict)
                and same_keys(inputs["observer"], observer, observer)
                and root == pair.owned_scratch("009", PLATFORM, run, attempt)
                and evidence == pair.owned_evidence("009", PLATFORM, run, attempt)
                and package == root / current.package and candidate == root / "installed" / HOST
                and inputs == load(root / "received.json"), "wrong assembled smoke producer or observer")
    require(candidate == Path(inputs["host"])
            and package == Path(inputs["package"]) and candidate.parent.parent == root,
            "wrong installed smoke receiver")
    require_consumer(inputs, stamp, mode)
    verify_install(inputs)


def reserve_smoke(root, evidence, stamp, package, candidate, inputs):
    verify_smoke_receiver(root, evidence, stamp, package, candidate, inputs)
    pair.save(evidence / "candidate.json", inputs)


def reservation_identity(reservation, package, candidate):
    stamp = replay.binding(reservation)
    require(stamp["card"] in (CARD, "NCD-047") and stamp["platform"] == PLATFORM
            and pair.SHA_PATTERN.fullmatch(stamp["sourceSha"])
            and all(type(stamp[key]) is int and stamp[key] > 0 for key in ("runId", "attempt", "jobId")),
            "invalid exact Windows reservation")
    expected_package = "candidate.zip" if stamp["card"] == "NCD-047" else PACKAGE
    require(package.name == expected_package and candidate.name == HOST
            and not package.is_symlink() and not candidate.is_symlink()
            and pair.sha256(package) == stamp["packageSha256"]
            and pair.sha256(candidate) == pair.packaged_host_sha(package, HOST) == stamp["hostSha256"],
            "candidate ZIP and installed executable do not match the reservation")
    members = pair.qualification_package_members(package, candidate.parent, PLATFORM)
    bridge = "bridge/FlaUIBridge.exe"
    installed_bridge = candidate.parent / bridge
    bridge_hash = pair.sha256(installed_bridge)
    require(not installed_bridge.is_symlink() and bridge_hash == pair.packaged_host_sha(package, bridge),
            "installed UI bridge is not the package member")
    members[bridge] = bridge_hash
    return stamp, members


def private_plan_reference(original, retained):
    raw = original.read_bytes()
    require(raw == retained.read_bytes(), "private plan changed")
    return {"privateMember": original.name, "sha256": hashlib.sha256(raw).hexdigest()}


def source_member(evidence, path):
    return replay.member(evidence, path.relative_to(evidence).as_posix())


def profile_ids():
    catalog = load(frozen.REFERENCE / "catalog.json")["catalog"]["tools"]
    return {f"tool:{name}{'/' + operand if operand else ''}"
            for name, schema in catalog.items() if name == "run_runtime_smoke" or name.startswith("runtime_smoke_")
            for operand in ("", *schema["inputSchema"]["properties"])}


def profile_rows(profile_root, identity, scenarios):
    evidence = profile_root / "evidence"
    cells = {}
    wrappers = {}
    errors = {}
    mapping = replay.profile_inputs()
    for scenario in PLAN_GRAMMAR:
        cells[scenario] = {}
        for side, cell in scenarios.get(scenario, {}).get("sides", {}).items():
            if cell.get("status") == capture.PENDING_HISTORICAL_COMPARISON:
                continue
            try:
                folder, observation, provenance = replay.peer_cell(evidence, identity, scenarios, scenario, side)
                replay.require_subrows(scenario, side, observation, scenarios[scenario].get("rowComparison", {}))
                if scenario == "cancel":
                    provenance["replay"] = replay.replay_cancel(folder, observation, PLATFORM, side)
                elif scenario == "plan-files":
                    replay_plan_files(folder, PLATFORM)
                    if side == "candidate":
                        replay.installed_process(identity, observation, replay.live_image)
                elif scenario == "plan-file-supplement":
                    replay.replay_extra_files(folder, PLATFORM)
                elif scenario in (capture.WINDOWS_MONITOR, capture.state.named_monitor.REFUSAL_JOURNEY):
                    replay.named_monitor(folder, observation, side, scenario != capture.WINDOWS_MONITOR, identity)
                elif scenario == capture.memory.ATTACH_CASE_MEMORY:
                    provenance["replay"] = capture.memory.require_observation(
                        folder, side, PLATFORM, identity["sourceSha"], scenario, qualification=True,
                        expected_adapter=(identity["stockAdapter"], identity["stockAdapterSha256"]))
                    if side == "candidate":
                        provenance["comparatorInputs"] = replay.attach_baseline(folder, observation, PLATFORM)
                elif scenario == "plan-file-grammar":
                    provenance["replay"] = replay.replay_plan_grammar(folder, PLATFORM)
                elif scenario == "declared-diagnostics":
                    provenance["replay"] = replay.replay_declared_diagnostics(folder, PLATFORM)
                elif scenario in ("fixture-restore", "fixture-restore-v2"):
                    replay.replay_restore(folder, PLATFORM, version=2 if scenario.endswith("-v2") else 1)
                elif scenario in capture.EVIDENCE_GUIDANCE_SCENARIOS:
                    wrappers[scenario, side] = replay.replay_current_wrapper(
                        evidence, provenance, folder, observation, identity, scenario, side)
                elif "rows" in observation:
                    replay.replay_state(folder, observation, PLATFORM, scenario, side)
                elif inputs := replay.replay_inspection(folder, observation, scenario, side):
                    provenance["comparatorInputs"] = inputs
                cells[scenario][side] = (folder, observation, provenance)
            except (OSError, ValueError, LookupError, TypeError, StopIteration) as exc:
                errors[f"{scenario}/{side}"] = capture.error_text(exc)
    historical = {}
    for scenario in capture.HISTORICAL_SCENARIOS:
        try:
            comparison = replay.prepare_frozen_reference(evidence, identity, scenarios, scenario, cells[scenario]["candidate"][2])
            archive = evidence / replay.frozen_archive_name(comparison.artifactId)
            historical[scenario] = {**asdict(comparison), "original": source_member(evidence, archive)}
        except (OSError, ValueError, LookupError, TypeError) as exc:
            errors[f"{scenario}/reference"] = capture.error_text(exc)
    rows = []
    for ident, (tool, operand, scenario, label) in mapping.items():
        sides = {}
        try:
            for side in capture.SIDES:
                if scenario == "debug-preflight" and side == "reference":
                    sides[side] = {**historical[scenario], "call": {"id": replay.FROZEN_PREFLIGHT_CALLS[label]}}
                    continue
                folder, observation, provenance = cells[scenario][side]
                calls = wrappers.get((scenario, side))
                original = (calls[label] if calls is not None else
                            replay.exact_profile(folder, observation, scenario, label, tool))
                require(not operand or operand in original["arguments"], f"missing literal operand {operand}")
                sides[side] = {**original, "originals": provenance}
        except (OSError, ValueError, LookupError, TypeError, StopIteration) as exc:
            errors[ident] = capture.error_text(exc)
        else:
            rows.append({"id": ident, "observed": f"Replayed the paired {scenario}/{label} exchanges and their witnesses.",
                         "request": {"tool": tool, "profile": operand, "case": scenario, "call": label},
                         "reference": sides["reference"], "actual": sides["candidate"]})
    grammar = {name: {side: cell[2] for side, cell in sides.items()} for name, sides in cells.items()}
    for scenario, original in historical.items():
        grammar[scenario]["reference"] = original
    return rows, grammar, errors


def profile_inputs(reservation, package, candidate, stock, root, evidence):
    stamp, members = reservation_identity(reservation, package, candidate)
    run, attempt, job = (int(os.environ[name]) for name in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "NCD009_JOB_ID"))
    admitted = pair.admission(stamp["card"], PLATFORM, frozen.TESTS.parent, os.environ["GITHUB_SHA"], run_id=run, attempt=attempt, owned_children=0)
    require(os.environ["GITHUB_EVENT_NAME"] == "workflow_dispatch" and job == stamp["jobId"]
            and all(reservation[key] == admitted[key] for key in admitted)
            and root == pair.owned_scratch("009", PLATFORM, run, attempt)
            and evidence == pair.owned_evidence("009", PLATFORM, run, attempt)
            and reservation == load(evidence / "reservation.json") and pair.sha256(stock) == reservation["stockSha256"],
            "profile consumers received another reservation's inputs")
    scratch = root / "profile-capture"
    scratch.mkdir()
    private = scratch / "evidence"
    private.mkdir()
    sdk = pair.dotnet_host()
    require(sdk is not None, "the paired profile observer requires the installed .NET SDK")
    identity = {**stamp, "runnerOs": reservation["runnerOs"], "runnerArch": reservation["runnerArch"],
                "captureMode": "qualification", "host": str(candidate), "package": str(package),
                "scenarioWorkRoot": str(scratch / "work"),
                "buildSdk": str(sdk), "server": str(candidate.parent / "NetCoreDbg.Mcp.Stateless.dll"),
                "serverSha256": members["NetCoreDbg.Mcp.Stateless.dll"], "runtimeSha256": members["coreclr.dll"],
                "runtimeLibrary": "coreclr.dll", "packageMembers": members, "stockAdapter": str(stock),
                "stockRelease": pair.STOCK_RELEASE, "stockArchiveMemberSha256": reservation["stockSha256"],
                "stockAdapterSha256": reservation["stockSha256"]}
    return scratch, identity


def run_profile_worker(scratch, scenario, side, worker):
    worker.parent.mkdir(parents=True, exist_ok=True)
    worker_file = worker.with_suffix(".json")
    script = ("import sys; from pathlib import Path; from tests.native_smoke_qualification_capture "
              "import load, observe_worker; root = Path(sys.argv[1]); "
              "raise SystemExit(observe_worker(root, load(root / 'evidence/identity.json'), *sys.argv[2:]))")
    with worker.with_suffix(".log").open("xb") as log:
        child = subprocess.run([sys.executable, "-B", "-c", script, str(scratch), scenario, side],
                               cwd=frozen.TESTS.parent, stdout=log, stderr=subprocess.STDOUT,
                               check=False, timeout=180)
    record = load(worker_file)
    require(capture.family_empty(PLATFORM, record["processFamily"]),
            f"{scenario}/{side}: owned process family did not retire; refusing another installed peer")
    return worker_file, record, child.returncode


async def observe_attachment(reservation, package, candidate, stock, root, evidence):
    scratch, identity = profile_inputs(reservation, package, candidate, stock, root, evidence)
    scenario = capture.memory.ATTACH_CASE_MEMORY
    archive = scratch / "evidence"
    try:
        identity.update(capture.prepare_fixtures(scratch, identity, (scenario,)))
        pair.save(archive / "identity.json", identity)
        _, _, folder, worker = capture._cell_locations(scratch, scenario, "candidate")
        _, report, code = run_profile_worker(scratch, scenario, "candidate", worker)
        require(code == 0 and report["error"] is None and report["members"] == replay.members(folder),
                "the installed attachment or its retirement was not observed")
        capture.memory.require_observation(folder, "candidate", PLATFORM, identity["sourceSha"], scenario,
                                           qualification=True, expected_adapter=(str(stock), identity["stockAdapterSha256"]))
        replay.attach_baseline(folder, load(folder / "observation.json"), PLATFORM)
        return {"status": "OBSERVED"}
    finally:
        shutil.copytree(archive, evidence / "attachment")


async def observe_profiles(reservation, package, candidate, stock, root, evidence, *, reference):
    """Run the established profile consumers using these candidate bytes, without rebuilding them."""
    scratch, identity = profile_inputs(reservation, package, candidate, stock, root, evidence)
    try:
        await capture_profiles(scratch, identity, reference)
    finally:
        shutil.copytree(scratch / "evidence", evidence / "installed-profiles")


async def capture_profiles(scratch, identity, reference):
    stamp = replay.binding(identity)
    sdk, stock = Path(identity["buildSdk"]), Path(identity["stockAdapter"])
    private = scratch / "evidence"
    wheel, reference_entry = (Path(reference[key]) for key in ("path", "entry"))
    require(pair.sha256(wheel) == reference["sha256"] == frozen.DIGEST
            and pair.sha256(reference_entry) == reference["entrySha256"], "the shared frozen install changed")
    identity.update(reference=str(reference_entry), referenceVersion="0.23.17",
                    referenceEntrySha256=reference["entrySha256"], referenceReleaseCommit=frozen.RELEASE,
                    wheel=str(wheel), wheelSha256=frozen.DIGEST)
    identity.update(capture.prepare_fixtures(scratch, identity, PLAN_GRAMMAR))
    launcher = scratch / "fixtures" / "NativeStockGuardLauncher"
    shutil.copytree(frozen.TESTS / "fixtures" / launcher.name, launcher, ignore=shutil.ignore_patterns("bin", "obj"))
    pair.command([str(sdk), "build", str(launcher / f"{launcher.name}.csproj"), "-c", "Release",
                  "--disable-build-servers"], launcher, 120)
    identity["guardStockLauncher"] = str(launcher / "bin/Release/net8.0" / f"{launcher.name}.exe")
    identity["guardStockLauncherSha256"] = pair.sha256(Path(identity["guardStockLauncher"]))
    clock = scratch / "fixtures" / "HostedFileOpenClock"
    shutil.copytree(frozen.TESTS / "fixtures" / clock.name, clock, ignore=shutil.ignore_patterns("bin", "obj"))
    binary = clock / "published"
    pair.command([str(sdk), "publish", str(clock / f"{clock.name}.csproj"), "-c", "Release", "-o", str(binary),
                  "--disable-build-servers"], clock, 120)
    witness = binary / f"{clock.name}.exe"
    identity.update(windowsFileOpenClock=str(witness), windowsFileOpenClockSha256=pair.sha256(witness))
    pair.save(private / "identity.json", identity)
    scenarios = {}
    for scenario in PLAN_GRAMMAR:
        sides = scenarios[scenario] = {"sides": {}}
        observed_rows = {}
        case = capture._ASSEMBLED_CASES.get(scenario)
        for side in replay.criterion_sides(scenario):
            _, _, folder, worker = capture._cell_locations(scratch, scenario, side)
            cell: dict[str, Any] = {"evidence": folder.relative_to(private).as_posix()}
            sides["sides"][side] = cell
            pin = capture.historical_reference(PLATFORM, scenario) if side == "reference" else None
            if pin:
                cell.update(status=capture.PENDING_HISTORICAL_COMPARISON, historicalReference=pin)
                pair.save(folder / "historical-reference.json", pin)
                continue
            worker_file, record, worker_exit = run_profile_worker(scratch, scenario, side, worker)
            singular = (scenario in ("debug-preflight", "named-v1") or (case is not None and
                        case.observer in ("output", "values", "instrumentation", "attached-memory")))
            original_path = folder / ("observation.json" if singular else "observations.json")
            if not original_path.is_file():
                cell.update(worker=worker_file.relative_to(private).as_posix(), workerExit=worker_exit,
                            issues=[record["error"] or "missing original installed observation"], rowErrors={})
                continue
            original = load(original_path)
            observed_rows[side] = original.get("rows", {})
            cell.update(worker=worker_file.relative_to(private).as_posix(), workerExit=worker_exit,
                        issues=[item for item in (*original.get("issues", []), original.get("error"),
                                                 original.get("failure")) if item],
                        rowErrors=capture.file_row_errors(observed_rows[side]))
        if case is not None and case.rows:
            sides["rowComparison"] = {key: capture.assembled_row_status(case, key, observed_rows) for key in case.rows}
    pair.save(private / "scenario-index.json", {**stamp, "scenarios": scenarios})
    rows, grammar, gaps = profile_rows(scratch, identity, scenarios)
    parity = cursors.parity
    program = Path(identity["outputFixture"]["program"])
    for directory, journey in (("sources", parity.cursors.JOURNEY), ("ownership", parity.custody.JOURNEY)):
        failures = await parity.observe_cells(scratch / "cursor-work" / directory, private / directory, identity,
                                              (program, stock, identity["stockAdapterSha256"]), journey,
                                              discover_tools=directory == "sources")
        if failures:
            gaps[journey] = failures
    durable = []
    if not any(journey in gaps for journey in (parity.cursors.JOURNEY, parity.custody.JOURNEY)):
        actual = cursors.InstalledExchange(private, "sources/candidate")
        legacy = cursors.InstalledExchange(private, "sources/reference")
        owner = cursors.InstalledExchange(private, "ownership/candidate")
        for original in (actual, owner):
            record = original.observation
            replay.candidate_connections(private / original.directory, record, identity,
                                         record["connection"]["observerPid"], "durable-smoke", replay.live_image)
        rows.extend(cursors.profile_records(actual, legacy))
        durable = cursors.cases(private, actual, legacy, owner)
    pair.save(private / "replayed.json", {**stamp, "rows": rows, "grammar": grammar, "durable": durable,
                                         "gaps": gaps, "originalMembers": replay.members(private)})


def exact_peer(report, candidate, command):
    require(report["status"] == "OBSERVED" and report["issues"] == [] and bool(report["pythonFreePath"]),
            "installed observer did not complete")
    host, cleanup = report["host"], report["cleanup"]
    require(report["command"] == command
            and Path(host["executable"]) == candidate and host["role"] == "server"
            and (host["pid"], host["create_time"]) in {
                (entry["pid"], entry["create_time"]) for entry in cleanup["observed"] if entry["role"] == "server"}
            and cleanup["exitCode"] == 0 and cleanup.get("stdoutTail", "") == ""
            and cleanup["lookalike_scan"]["performed"] is True and not any(
                cleanup[key] != 0 for key in ("remaining", "forced_terminations", "unowned_suspects")),
            "installed observer lost its original host or exact natural cleanup")
    return host["pid"], host["create_time"]


def action_originals(evidence, candidate, reservation):
    from .native_smoke_actions_pair import (
        CLEANUP_CONTROL, CLEANUP_PROFILE_CASE, CLEANUP_PROFILE_ROWS, MAX_WAITS, check_cue_effect,
        RELAUNCH, check_profile_refusal, check_relaunch, wait_finished,
    )

    root = evidence / "actions"
    report = load(root / "actions-observations.json")
    project = candidate.parent.parent / "actions/project"
    birth = exact_peer(report, candidate, [str(candidate), "--legacy-compat", "--project", str(project)])
    require(exited_cleanly(report["decoyCleanup"]), "unrelated action fixture did not retire naturally")
    require(report["inputs"][HOST] == reservation["hostSha256"]
            and report["inputs"]["ProviderAttachFixture.dll"] == reservation["actionFixtureSha256"]
            and report["inputs"]["netcoredbg.exe"] == reservation["stockSha256"]
            and report["inputs"]["WpfSmokeApp.dll"] == reservation["fixtureSha256"],
            "action observer used foreign inputs")
    frames = load(root / "actions-frames.json")
    transactions(frames, single_session=True)
    wire = replay.Connection(frames)
    records = {}
    seen = set()
    terminal_runs = {}
    cleanup_details = dict(CLEANUP_PROFILE_ROWS)
    for name, row in report["rows"].items():
        if name in cleanup_details:
            continue
        require(re.fullmatch(r"[a-z0-9-]+", name) and row["observed"] is True, "invalid action observation label")
        plan = root / f"{name}.json"
        payload = load(plan)
        require(payload["name"] == name and row["plan"] == plan.name, f"{name}: mislabeled retained action plan")
        paths = {"plan_path": str(project / plan.name)}
        validation = row.get("validationRequest")
        if validation is None:
            validation, execution = row["requestIds"]
            route, arguments = capture.plans.RUN, paths
        else:
            execution, route = row["runRequest"], row["route"]
            require(route in (capture.plans.RUN, "runtime_smoke_start", "run_runtime_smoke"),
                    f"{name}: unrecognized smoke plan entry")
            arguments = paths if route == capture.plans.RUN else {"plan": payload}
        _, admitted, _, checked = wire.take(validation, capture.plans.VALIDATE, arguments)
        _, result, _, acted = wire.take(execution, route, arguments)
        require(checked["received"] < acted["sent"] and not seen.intersection((validation, execution)),
                f"{name}: the action does not follow its own validation")
        seen.update((validation, execution))
        locators = [checked, acted]
        if "requestIds" in row:
            require(admitted["can_run"] is result["can_run"] is False
                    and admitted["status"] == result["status"] == row["status"]
                    and not capture.plans.run_id_of(result),
                    f"{name}: refusal admitted a run")
        elif name == CLEANUP_CONTROL and row["runId"] is None:
            require(admitted["can_run"] is True and result["status"] == row["status"] == "BLOCKED"
                    and result["contaminated"] is True and result["run_created"] is False
                    and not capture.plans.run_id_of(result) and not row.get("resultRequestIds"), "plan after cleanup refusal did not retain the no-run contamination gate")
        else:
            run_id = row["runId"]
            require(admitted["can_run"] is True and result.get("run_id") == run_id, f"{name}: different admitted run")
            if route != "run_runtime_smoke":
                require(bool(run_id) and result.get("status") == "RUNNING" and result.get("final") is False,
                        f"{name}: no original running admission")
                waits = row["waitRequests"]
                require(isinstance(waits, list) and 1 <= len(waits) <= MAX_WAITS, f"{name}: invalid wait count")
                previous = acted["received"]
                for index, request_id in enumerate(waits):
                    _, waited, _, waiting = wire.take(request_id, media.WAIT, {"run_id": run_id, "timeout_ms": 30_000})
                    require(previous < waiting["sent"] < waiting["received"]
                            and wait_finished(waited, run_id) == (index == len(waits) - 1),
                            f"{name}: invalid durable wait sequence")
                    previous = waiting["received"]
                    locators.append(waiting)
                _, result, _, where = wire.take(row["resultRequest"], capture.plans.RESULT, {"run_id": run_id})
                require(previous < where["sent"] and result.get("run_id") == run_id and result.get("final") is True
                        and waited["result"]["status"] == result.get("status"),
                        f"{name}: original durable wait and readback do not bind to the run")
                locators.append(where)
            require(result.get("status") == row["status"], f"{name}: no matching original terminal")
            if run_id is not None:
                require(run_id not in terminal_runs.values(), f"{name}: aliased durable run ID")
                terminal_runs[name] = run_id
            if name == RELAUNCH:
                check_relaunch(result)
            if name == CLEANUP_PROFILE_CASE:
                check_profile_refusal(result, run_id)
        witnesses = [source_member(evidence, path) for suffix in ("before", "after", "before-decoy", "after-decoy")
                     if (path := root / f"{name}-{suffix}.json").is_file()]
        if name in REQUIRED_UI:
            require(len(witnesses) == 4 and row["status"] == "PASS", f"{name}: missing original successful receiver samples")
        if name in {"drag-held-grid-reveal", "drag-escape-no-reorder", "held-grid-select-source"}:
            before, after = (load(root / f"{name}-{phase}.json") for phase in ("before", "after"))
            require(before["receiver"] == after["receiver"] and before["birth"] == after["birth"]
                    and after["released"] is True, f"{name}: foreign receiver or pointer not released")
            case, = result["cases"]
            transition, = case["transitions"]
            action, = transition["actions"]
            check_cue_effect(name, action, transition["probes"], before["file"], after["file"], after["heldSamplesNs"])
        transitions = [item for case in payload.get("cases", ()) for item in case.get("transitions", ())]
        kinds = {item["action"]["kind"] for item in transitions if item.get("action")}
        probes = {probe["kind"] for item in transitions for probe in item.get("probes", ())}
        records[name] = {"plan": source_member(evidence, plan), "requests": locators,
                         "status": row["status"], "witnesses": witnesses,
                         "effects": sorted(kinds) if row["status"] == "PASS" else [], "probes": sorted(probes)}
    require(RELAUNCH in records, "missing v1 sequential launch evidence")
    if CLEANUP_PROFILE_CASE in records:
        parent = records[CLEANUP_PROFILE_CASE]
        for attempt, (name, profile) in enumerate(CLEANUP_PROFILE_ROWS):
            row = report["rows"][name]
            require(row["observed"] is True and row["status"] == "BLOCKED" and row["parent"] == CLEANUP_PROFILE_CASE
                    and row["runId"] == terminal_runs[CLEANUP_PROFILE_CASE]
                    and row["attemptIndex"] == attempt and row["profile"] == profile,
                    f"{name}: refusal subrow does not bind to its original cleanup attempt")
            records[name] = {**parent, "status": "BLOCKED", "attemptIndex": attempt, "profile": profile}
    return birth, {"report": source_member(evidence, root / "actions-observations.json"),
                   "wire": source_member(evidence, root / "actions-frames.json"), "cases": records}


def worker_observation(matched, label, expected):
    (before,) = matched(label, "worker-before", "ui_text")
    (arm,) = matched(label, "worker-arm", "add_breakpoint")
    paused = matched(label, "worker-poll", capture.plans.STATE)[-1]
    (stack,) = matched(label, "worker-stack", "get_call_stack")
    (worker,) = matched(label, "worker-private-pair", "evaluate_expression")
    (disarm,) = matched(label, "worker-disarm", "remove_breakpoint")
    (resume,) = matched(label, "worker-resume", "continue_execution")
    running = matched(label, "worker-resumed", capture.plans.STATE)[-1]
    (after,) = matched(label, "worker-after", "ui_text")
    window = (before, arm, paused, stack, worker, disarm, resume, running, after)
    require(all(a[3]["received"] < b[3]["sent"] for a, b in zip(window, window[1:])),
            "worker samples did not enclose one stopped interval")
    thread = paused[1]["currentThreadId"]
    require(paused[1]["state"] == "stopped" and resume[1]["state"] == running[1]["state"] == "running"
            and type(thread) is int and thread > 0 and resume[0] == {"thread_id": thread}
            and arm[0] == disarm[0] and arm[1]["line"] == arm[0]["line"],
            "worker thread or breakpoint changed before resumption")
    (frame,) = (item for item in stack[1]["frames"] if item.get("name") == media.media.WORKER_FRAME_NAME)
    require(frame["line"] == arm[0]["line"] and Path(frame["source"]) == Path(arm[0]["file"])
            and worker[0] == {"frame_id": frame["id"], "expression": media.media.COMPOSITE_EXPRESSION},
            "worker sample did not read the stopped frame")
    first, last = (json.loads(item[1]["text"]) for item in (before, after))
    require(before[0] == after[0] == {"action": "read", "automation_id": "mediaReceipt"}
            and first == last and media.media_identity(first) == expected
            and media.media._decode_string_scalar(str(media.media._result_value(worker[1]))) == "|".join(expected),
            "worker and running receiver did not observe one identity")
    return {"call": worker[3], "frameId": frame["id"], "threadId": thread,
            "before": before[3], "resume": resume[3], "after": after[3]}


def replacement_teardown(matched, project, private, report, *, launch, measured):
    """Credit the replacement retirement only to its own retained teardown plan.

    A dead process and an empty log do not say which plan retired the owner, so bind
    the declared cleanup sequence to this run's validation, admission and terminal
    RESULT, then require both later state reads to start after that final reply. The
    block also has to follow the replacement launch reply and the fresh run's own full
    final reply, so a replayed archive cannot credit an earlier retirement to it.
    """
    replacement = report["cases"]["fresh"]
    run = replacement.get("teardownRunId")
    require(isinstance(run, str) and run and run != replacement.get("runId"),
            "replacement teardown is not its own admitted run")
    retained = private / "teardown.plan.json"
    admitted_plan = project / "teardown.json"
    require(retained.is_file() and retained.read_bytes() == admitted_plan.read_bytes(),
            "retained teardown plan differs from the admitted input")
    declared = [step.get("kind") for step in load(retained)["cleanup"]["steps"]]
    require(
        declared == list(media.TEARDOWN_STEPS),
        "retained teardown plan changed its declared steps",
    )
    expected = []
    for kind in reversed(declared):
        if kind == "process.registry.assert_empty":
            continue
        expected.append("debug.stop:graceful" if kind == "debug.stop" else kind)
    expected.extend(kind for kind in declared if kind == "process.registry.assert_empty")
    args = {"plan_path": str(admitted_plan)}
    src = capture.plans.plan_source(admitted_plan, "json")
    (checked,), (admitted,), (finished,), (idle,), (empty,) = (
        matched("teardown", phase, tool)
        for phase, tool in (
            ("validate", capture.plans.VALIDATE),
            ("admit", capture.plans.RUN),
            ("full-final", capture.plans.RESULT),
            ("retired-debugger-state", capture.plans.STATE),
            ("retired-trace-log", "get_trace_log"),
        )
    )
    launch_reply, measured_final = launch, measured
    cleanup = finished[1].get("cleanup") or {}
    require(
        checked[0] == admitted[0] == args
        and capture.plans.validation_error(checked[1], src) is None
        and capture.plans.validation_error(admitted[1].get("validation", {}), src) is None
        and capture.plans.run_id_of(admitted[1]) == run
        and finished[0] == {"run_id": run}
        and finished[1].get("run_id") == run
        and finished[1].get("final") is True
        and finished[1].get("status") == "PASS"
        # The owner this teardown retires is the replacement debugger, so its plan can
        # only begin after that launch answered and the fresh run published its own
        # final result. Otherwise a replayed archive could credit an earlier block.
        and launch_reply[1].get("success") is True
        and launch_reply[3]["received"] < checked[3]["sent"]
        and measured_final[1].get("run_id") == replacement["runId"]
        and measured_final[1].get("final") is True
        and measured_final[3]["received"] < checked[3]["sent"]
        and checked[3]["received"] < admitted[3]["sent"] < admitted[3]["received"]
        and finished[3]["sent"] > admitted[3]["received"]
        and idle[3]["sent"] > finished[3]["received"]
        and empty[3]["sent"] > idle[3]["received"],
        "replacement retirement was not the retained teardown plan's own run",
    )
    require(
        cleanup.get("status") == "PASS"
        and cleanup.get("attempted") == expected
        and cleanup.get("failures") == []
        and cleanup.get("process_registry_after") == 0
        and cleanup.get("debug_stop", {}).get("status") == "PASS",
        "replacement teardown did not clear the declared order",
    )
    return idle, empty


def media_originals(evidence, private, candidate, reservation):
    root = evidence / "media"
    report = load(root / "media-observations.json")
    project = private.parent / "project"
    setup = root / "media-setup.json"
    command, _ = read_installed_entry(load(setup), candidate, Path(report["inputs"]["stock"]["path"]),
                                      candidate.parent / "bridge" / "FlaUIBridge.exe")
    birth = exact_peer(report, candidate, command)
    for name, key in (("candidate", "hostSha256"), ("stock", "stockSha256"),
                      ("program", "fixtureSha256"), ("source", "fixtureSourceSha256"),
                      ("publisher", "publisherSha256")):
        path = Path(report["inputs"][name]["path"])
        require(pair.sha256(path) == report["inputs"][name]["sha256"] == reservation[key],
                f"media observer used foreign {name}")
    requests, records = replay_media(root, private, project, report)
    pair.save(root / "public-requests.json", requests)
    return birth, {"report": source_member(evidence, root / "media-observations.json"),
                   "setup": source_member(evidence, setup), "requests": source_member(evidence, root / "public-requests.json"),
                   "replies": source_member(evidence, root / "public-replies.json"), "cases": records,
                   "privateMemberSha256": replay.members(private)}


def replay_media(root, private, project, report):
    from .native_media_publication import validate_publication

    require(report["cases"].keys() == set(MEDIA_CASES), "missing or foreign media cases")
    frames = load(private / "frames.json")
    calls = {int(key): item for key, item in load(private / "requests.json").items()}
    transactions(frames, single_session=True)
    wire = replay.Connection(frames)
    publications = {}
    launches = {}
    for origin in ("original", "replacement"):
        (request_id,) = (key for key, row in calls.items() if row["case"] == origin and row["phase"] == "launch")
        launches[origin] = launch_exchange = wire.take(request_id, "start_debug")
        arguments, started = launch_exchange[0], launch_exchange[1]
        paths = {label: project / f"{origin}-{label}.json" for label in ("live", "conflict")}
        require(started["success"] is True and arguments["program"] == report["inputs"]["program"]["path"]
                and arguments["env"]["WPF_SMOKE_MEDIA_DIAGNOSTICS"] == str(paths["live"])
                and arguments["env"]["WPF_SMOKE_MEDIA_CONFLICT"] == str(paths["conflict"]),
                f"{origin}: diagnostic publication paths did not come from the original fixture launch")
        publications[origin] = paths
    tokens = set()
    identities = {}
    for name, record in report["cases"].items():
        if name == "recovery":
            continue
        changed = {}
        for phase in ("before", "after"):
            for label, sample in record[phase].items():
                path = private / f"{name}-{phase}-{label}.json"
                require(path.name == sample["file"] and pair.sha256(path) == sample["sha256"],
                        f"{name}: independent diagnostic original changed")
                identity = media.media_identity(load(path)["correlation"])
                tokens.update(identity)
                if phase == "after":
                    changed[label] = identity
        require(record["afterSequence"] == record["beforeSequence"] + 1
                and record["after"]["live"]["mtimeNs"] > record["before"]["live"]["mtimeNs"]
                and record["after"]["baseline"] | {"file": record["before"]["baseline"]["file"]} == record["before"]["baseline"],
                f"{name}: no independent original receiver advance or freshness")
        pid, birth_seconds = record["process"]
        publisher_birth = record["publisherBirthFileTime"]
        require(type(publisher_birth) is int
                and abs((publisher_birth - 116_444_736_000_000_000) / 10_000_000 - birth_seconds) < 0.00001,
                f"{name}: publisher FILETIME is not the observed WPF lifetime")
        publication = load(private / f"{name}-publication.json")
        require(publication["hwnd"] == record["hwnd"], f"{name}: publisher witness names another WPF receiver")
        origin = "replacement" if name == "fresh" else "original"
        validate_publication(publication, pid, publisher_birth, name, publications[origin], record["after"])
        identities[name] = changed
    replies = media.public_replies(frames, calls, tokens)
    require(replies == load(root / "public-replies.json"), "published media replies differ from the private originals")
    requests = []
    records = {}
    for index, request in wire.tool_requests():
        ident = request.get("id")
        if ident in calls and calls[ident]["tool"] in media.PUBLIC:
            media.check_public_text(frames[index]["text"], tokens)
            requests.append({"frameIndex": index, "requestId": ident, **frames[index]})
    def matched(case, phase, tool):
        exchanges = [wire.take(key, tool) for key, row in calls.items() if row["case"] == case and row["phase"] == phase]
        return sorted(exchanges, key=lambda exchange: exchange[3]["sent"])

    def foreign_refusal(case, phase, tool, run):
        (reply,) = [row for row in replies if row["case"] == case and row["phase"] == phase]
        ident = reply["requestId"]
        (sent,) = [(index, msg) for index, msg in wire.tool_requests() if msg.get("id") == ident]
        params = sent[1]["params"]
        envelope = media.tool_body(wire.frames[reply["frameIndex"]][1])
        require(sent[0] < reply["frameIndex"] and reply["runId"] == run
                and params["name"] == tool and params["_meta"] == {"muxSessionId": media.FOREIGN}
                and envelope.get("error") == "Debug session is owned by another agent." and "data" not in envelope,
                f"{case}: a foreign logical owner was not refused on its original request")
        return {"id": ident, "sent": sent[0], "received": reply["frameIndex"]}

    for name, record in report["cases"].items():
        run = record["runId"]
        rows = {phase: [key for key, row in calls.items() if row["case"] == name and row["phase"] == phase]
                for phase in ("validate", "admit", "full-final", "mark-retained")}
        (validation,), (admission,), (terminal,) = (rows[phase] for phase in ("validate", "admit", "full-final"))
        path = private / f"{name}.plan.json"
        args = {"plan_path": str(project / f"{name}.json")}
        src = capture.plans.plan_source(project / f"{name}.json", "json")
        plan_reference = private_plan_reference(path, project / f"{name}.json")
        _, prepared, _, checked = wire.take(validation, capture.plans.VALIDATE, args)
        _, started, _, admitted = wire.take(admission, capture.plans.RUN, args)
        _, result, _, finished = wire.take(terminal, capture.plans.RESULT, {"run_id": run})
        require(checked["received"] < admitted["sent"] < admitted["received"] < finished["sent"]
                and capture.plans.validation_error(prepared, src) is None
                and capture.plans.validation_error(started["validation"], src) is None
                and capture.plans.run_id_of(started) == result["run_id"] == run
                and result["status"] == record["verdict"] and result["final"] is True,
                f"{name}: mismatched retained plan, admission or terminal read")
        lifecycle = {}
        independent_proof = {}
        if name not in {"plain", "recovery"}:
            (retired,) = matched(name, "no-handler-breakpoint", "list_breakpoints")
            (observed_hit,) = matched(name, "private-handler-trace", "get_trace_delta")
            (handler,) = observed_hit[1]["entries"]
            require(retired[0] == {"file": handler["file"]} and retired[3]["sent"] > finished["received"],
                    f"{name}: retirement was not observed on the original handler after completion")
            media.require_retired_trace(handler["file"], retired[1])
            independent_proof["retirement"] = retired[3]
        if name == "held":
            (stopped,), (repeated,) = (matched(name, phase, media.STOP) for phase in ("stop-once", "stop-repeat"))
            (zero_wait,) = matched(name, "zero-time-live-wait", media.WAIT)
            require(admitted["received"] < zero_wait[3]["sent"] and zero_wait[3]["received"] < stopped[3]["sent"]
                    and stopped[3]["received"] < repeated[3]["sent"] and repeated[3]["received"] < finished["sent"]
                    and stopped[0] == repeated[0] == {"run_id": run} and zero_wait[1]["run_id"] == run
                    and stopped[1] == repeated[1] == result and result["status"] == "IMPASSE"
                    and result["stopped"] is True and result["lifecycle_status"] == "STOPPED"
                    and zero_wait[1]["final"] is False and zero_wait[0] == {"run_id": run, "timeout_ms": 0},
                    "held media run did not stop exactly once after a read-only wait")
            media.trace_cleanup(result, name)
            lifecycle = {"zeroWait": zero_wait[3], "stop": stopped[3], "repeat": repeated[3],
                         "foreign": foreign_refusal(name, "foreign-live-cursor", media.DELTA, run)}
        elif name == "recovery":
            (stale,) = matched(name, "original-cursor-after-replacement", media.DELTA)
            (cleared,) = matched(name, "original-owner-recovery", media.RECOVER)
            (preserved,) = matched(name, "failure-retained-after-recovery", capture.plans.RESULT)
            require(finished["received"] < cleared[3]["sent"] and cleared[3]["received"] < preserved[3]["sent"]
                    and preserved[0] == {"run_id": run} and preserved[1]["run_id"] == run
                    and preserved[1]["final"] is True and not preserved[1].get("contaminated")
                    and stale[1]["run_id"] == record["previousRunId"] == report["cases"]["held"]["runId"]
                    and all(stale[1]["source_deltas"][key]["stale_cursor"] is True
                            and stale[1]["source_deltas"][key]["entries"] == [] for key in ("debug_output", "trace_source"))
                    and result["status"] == preserved[1]["status"] == "FAIL" and result["contaminated"] is True
                    and cleared[1]["status"] == "PASS" and cleared[1]["contaminated"] is False
                    and result["cleanup"] == preserved[1]["cleanup"]
                    and any(item["kind"] == "process.registry.assert_empty" and item["result"]["count"] > 0
                            for item in result["cleanup"]["failures"]), "original failure or fresh recovery lineage was lost")
            lifecycle = {"stale": stale[3], "recover": cleared[3], "preserved": preserved[3],
                         "foreign": foreign_refusal(name, "foreign-recovery", media.RECOVER, run)}
        else:
            session = ""
            thread = 0
            if name != "plain":
                (mark,) = rows["mark-retained"]
                _, marked, _, _ = wire.take(mark, media.MARK, {"run_id": run, "agent_mode": True})
                session = marked["cursor"]["sources"]["trace_source"]["session"]["session_id"]
                label = "replacement-worker" if name == "fresh" else "worker"
                worker = worker_observation(matched, label, identities[name]["live"])
                thread = worker["threadId"]
                (trace_hit,) = matched(name, "private-handler-trace", "get_trace_delta")
                (original_hit,) = trace_hit[1]["entries"]
                independent = "|".join(identities[name]["live"])
                require(media.media._decode_string_scalar(original_hit["value"]) == independent
                        and original_hit["tracepoint_id"] == record["tracepointId"],
                        f"{name}: private stopped-frame or handler hit differs from the original receiver")
                independent_proof.update(
                    dap=worker,
                    trace={"call": trace_hit[3], "file": original_hit["file"], "line": original_hit["line"],
                           "tracepointId": original_hit["tracepoint_id"]},
                )
            observed = identities[name]
            media.assert_comparison(result, media.MediaCase(name, run, record["process"][0], observed["live"],
                                                            thread, session, observed["conflict"] if name == "conflict" else None))
        if name != "recovery":
            before_label = "receiver-before" if name == "held" else "receiver-before-validation"
            (receiver_before,) = matched(name, before_label, "ui_text")
            receiver_after = matched(name, "receiver-after", "ui_text")[-1]
            first, last = (json.loads(item[1]["text"]) for item in (receiver_before, receiver_after))
            require((first["sequence"], last["sequence"]) == (record["beforeSequence"], record["afterSequence"])
                    and first["state"] != last["state"]
                    and media.media_identity(first) == media.media_identity(last) == identities[name]["live"],
                    f"{name}: original UI receipt and diagnostic producer disagree")
            independent_proof["receiver"] = {"process": record["process"], "hwnd": record["hwnd"],
                                             "before": {"call": receiver_before[3], "sequence": first["sequence"], "state": first["state"]},
                                             "after": {"call": receiver_after[3], "sequence": last["sequence"], "state": last["state"]}}
            independent_proof["diagnostics"] = {phase: record[phase] for phase in ("before", "after")}
            independent_proof["publication"] = {"privateMember": f"{name}-publication.json",
                                                "publisherBirthFileTime": record["publisherBirthFileTime"]}
        records[name] = {"plan": plan_reference, "runId": run,
                         "lifecycle": lifecycle, "independent": independent_proof,
                         "requests": [checked, admitted, finished], "terminal": record["verdict"],
                         "independentIdentity": media.identity_digests(identities[name]["live"]) if name in identities else {}}
    require(len({row["runId"] for row in records.values()}) == len(records), "media cases share one substituted run")
    (stopped_debugger,) = matched("held", "retire-owned-debugger", "stop_debug")
    (idle,) = matched("held", "retired-debugger-state", capture.plans.STATE)
    (history,) = matched("held", "retained-handler-history", "get_trace_log")
    (clear,) = matched("held", "clear-retired-history", "clear_trace_log")
    (empty,) = matched("held", "retired-trace-log", "get_trace_log")
    (restart,) = matched("replacement", "launch", "start_debug")
    shutdown = [stopped_debugger, idle, history, clear, empty, restart]
    original_hits = []
    for case in MEDIA_CASES[1:MEDIA_CASES.index("held") + 1]:
        (sample,) = matched(case, "private-handler-trace", "get_trace_delta")
        (entry,) = sample[1]["entries"]
        original_hits.append(entry)
    require(stopped_debugger[1].get("success") is True and idle[1].get("state") == "idle"
            and not any(item[0] for item in shutdown[:-1])
            and records["held"]["requests"][-1]["received"] < stopped_debugger[3]["sent"]
            and all(a[3]["received"] < b[3]["sent"] for a, b in zip(shutdown, shutdown[1:]))
            and clear[1].get("cleared") == len(original_hits), "original trace lifetime did not close before replacement")
    media.require_trace_history(history[1], original_hits)
    media.require_trace_history(empty[1], [])
    (fresh_request,) = (key for key, row in calls.items()
                        if row["case"] == "fresh" and row["phase"] == "full-final")
    final_idle, final_empty = replacement_teardown(
        matched, project, private, report,
        launch=launches["replacement"],
        measured=wire.take(fresh_request, capture.plans.RESULT),
    )
    require(
        final_idle[1].get("state") == "idle"
        and final_idle[3]["received"] < final_empty[3]["sent"],
        "replacement debugger did not retire",
    )
    media.require_trace_history(final_empty[1], [])
    records["held"]["lifecycle"]["retire"] = [item[3] for item in shutdown]
    records["fresh"]["lifecycle"]["retire"] = [final_idle[3], final_empty[3]]
    records["fresh"]["teardown"] = {"runId": report["cases"]["fresh"]["teardownRunId"],
                                    "plan": private_plan_reference(private / "teardown.plan.json",
                                                                   project / "teardown.json")}
    original = report["cases"]["held"]
    replacement = report["cases"]["fresh"]
    require(original["process"] != replacement["process"]
            and original["process"] in original["retiredProcesses"]
            and replacement["process"] in replacement["retiredProcesses"]
            and report["cases"]["recovery"]["process"] == replacement["process"],
            "original and replacement media owner retirement was not observed")
    for path in root.glob("*.json"):
        media.check_public_text(path.read_text(encoding="utf-8"), tokens)
    return requests, records


def verify_profile_inputs(root):
    profiles = load(root / "replayed.json")
    originals = replay.members(root)
    originals.pop("replayed.json")
    require(originals == profiles["originalMembers"], "profile originals changed after their replay")
    return profiles


def verify_profile_records(root, records, expected):
    """Require literal frozen profile labels to resolve to both original MCP exchanges."""
    ids = {row["id"] for row in records}
    require(len(ids) == len(records) and ids <= expected, "duplicate or foreign profile rows")
    wires = {}
    digests = {}
    for row in records:
        tool, _, operand = row["id"].removeprefix("tool:").partition("/")
        require(row["request"]["tool"] == tool and row["request"].get("profile", row["request"].get("operand", "")) == operand,
                f"mislabeled profile {row['id']}")
        for side in ("actual", "reference"):
            original = row[side]
            arm = "candidate" if side == "actual" else "reference"
            claimed_arguments = original.get("arguments")
            if "wire" in original:
                path = original["wire"]
                require(path == f"sources/{arm}/frames.json", "foreign durable wire locator")
                observed_digest = original["wireSha256"]
                ident = original["requestId"]
            elif "originals" in original:
                provenance = original["originals"]
                path = f"{provenance['directory']}/frames.json"
                case = row["request"]["case"]
                _, _, folder, _ = capture._cell_locations(root.parent, case, arm)
                require(path == folder.relative_to(root.parent / "evidence").as_posix() + "/frames.json", "foreign profile wire locator")
                observed_digest = provenance["members"]["frames.json"]
                ident = original["call"]["id"]
            else:
                pin = capture.historical_reference(PLATFORM, row["request"]["case"])
                if side != "reference" or pin is None:
                    raise ValueError(f"{row['id']}: no original reference wire")
                original_ref = original["original"]
                path = original_ref["member"]
                require(path == replay.frozen_archive_name(pin["artifactId"]) and original_ref["sha256"] == pin["artifactSha256"],
                        "foreign frozen reference archive locator")
                observed_digest = pin["artifactSha256"]
                ident = original["call"]["id"]
                if path not in wires:
                    with ZipFile(root / path) as archive:
                        wires[path] = replay.Connection(json.loads(archive.read(pin["member"])))
            if path not in digests:
                digests[path] = replay.member(root, path)["sha256"]
            require(digests[path] == observed_digest, "original profile wire or archive bytes changed")
            if path not in wires:
                wires[path] = replay.Connection(load(root / path))
            arguments, _, _, _ = wires[path].take(ident, tool, claimed_arguments)
            require(not operand or operand in arguments, f"{row['id']}: named operand not on the original wire")
    return ids


def ordinary_originals(evidence, reservation, profile_identity, candidate):
    from .native_smoke_frozen_windows import compare_ordinary

    root = evidence / "actions-reference"
    reference = load(root / "reference-identity.json")
    require(reference["referenceReleaseCommit"] == frozen.RELEASE and reference["referenceVersion"] == "0.23.17",
            "ordinary comparison used a different frozen release")
    for component, expected in (("wheel", frozen.DIGEST), ("entry", profile_identity["referenceEntrySha256"]),
                                ("stock", reservation["stockSha256"]), ("bridge", reservation["referenceBridgeSha256"])):
        entry = reference[component]
        require(pair.sha256(Path(entry["path"])) == entry["sha256"] == expected,
                f"ordinary comparison {component} does not match the reservation")
    require(reference["entry"]["path"] == profile_identity["reference"]
            and reference["wheel"]["path"] == profile_identity["wheel"]
            and reference["bridge"]["sha256"] != pair.sha256(candidate.parent / "bridge/FlaUIBridge.exe")
            and reference["fixtures"]["provider"]["sha256"] == reservation["actionFixtureSha256"]
            and reference["fixtures"]["wpf"]["sha256"] == reservation["fixtureSha256"],
            "ordinary comparison was not made with the shared wheel, frozen bridge and original fixtures")
    comparison = compare_ordinary(evidence / "actions", root)
    require(json.loads(json.dumps(comparison)) == load(evidence / "ordinary-comparison.json"),
            "ordinary replay differs from staged comparison")
    return comparison, {"identity": source_member(evidence, root / "reference-identity.json"),
                        "wire": source_member(evidence, root / "reference-frames.json"),
                        "report": source_member(evidence, root / "reference-observations.json"),
                        "comparison": source_member(evidence, evidence / "ordinary-comparison.json")}


def framework_originals(evidence, candidate, reservation, profile_identity):
    from .native_smoke_framework_pair import replay_frameworks

    root = evidence / "frameworks"
    identity = load(root / "identity.json")
    ordinary = load(evidence / "actions-reference/reference-identity.json")
    require(Path(identity["candidate"]["path"]) == candidate and identity["candidate"]["sha256"] == reservation["hostSha256"]
            and identity["stock"]["sha256"] == reservation["stockSha256"]
            and identity["wheel"]["sha256"] == frozen.DIGEST
            and identity["wheel"]["path"] == profile_identity["wheel"]
            and identity["entry"]["path"] == profile_identity["reference"]
            and identity["entry"]["sha256"] == profile_identity["referenceEntrySha256"]
            and identity["bridge"] == ordinary["bridge"]
            and Path(identity["nativeBridge"]["path"]) == candidate.parent / "bridge/FlaUIBridge.exe"
            and identity["nativeBridge"]["sha256"] == pair.sha256(candidate.parent / "bridge/FlaUIBridge.exe"),
            "sibling frameworks did not use this reserved package and shared frozen installation")
    for framework, reservation_key in (("winforms", "winformsFixtureSha256"), ("avalonia", "avaloniaFixtureSha256")):
        fixture = identity["fixtures"][framework]
        require(pair.sha256(Path(fixture["path"])) == fixture["sha256"] == reservation[reservation_key],
                f"{framework} did not use its reservation's fixture bytes")
    rows = replay_frameworks(root)
    require(rows.keys() <= FRAMEWORKS, "unexpected sibling framework in installed evidence")
    for name, sides in rows.items():
        require(sides.keys() == set(capture.SIDES) and all(original["status"] == "PASS" and original["invokeDelta"] == 1
                and type(original["runRequest"]) is type(original["resultRequest"]) is int
                and original["runRequest"] < original["resultRequest"] for original in sides.values()),
                f"{name}: missing paired retained Invoke and original effect")
    return rows


def generated_originals(evidence, candidate, reservation, profile_identity, bridge_digest):
    from .native_smoke_actions_pair import MAX_WAITS
    from .native_smoke_generated_pair import compare_generated

    root = evidence / "generated"
    identity = load(root / "identity.json")
    require(identity["referenceReleaseCommit"] == frozen.RELEASE and Path(identity["candidate"]["path"]) == candidate
            and identity["referenceEntry"]["path"] == profile_identity["reference"]
            and identity["referenceWheel"]["path"] == profile_identity["wheel"],
            "generated templates used a different reservation or frozen installation")
    for key, expected in (("candidate", reservation["hostSha256"]), ("candidateBridge", bridge_digest),
                          ("stock", reservation["stockSha256"]), ("wpfFixture", reservation["fixtureSha256"]),
                          ("providerFixture", reservation["actionFixtureSha256"]),
                          ("referenceBridge", reservation["referenceBridgeSha256"]),
                          ("referenceEntry", profile_identity["referenceEntrySha256"]), ("referenceWheel", frozen.DIGEST)):
        entry = identity[key]
        require(pair.sha256(Path(entry["path"])) == entry["sha256"] == expected,
                f"generated templates used another {key}")
    comparison = compare_generated(root)
    rows = comparison["rows"]
    require(rows.keys() <= UI_TEMPLATES and comparison["status"] in {"OBSERVED", "UNPROVEN"},
            "unexpected generated template result")
    calls = set()
    for template, sides in rows.items():
        require(sides.keys() == set(capture.SIDES), f"{template}: unpaired generated template")
        for side, original in sides.items():
            ids = [original["validationRequest"], original["runRequest"], *original["resultRequestIds"]]
            require(4 <= len(ids) <= MAX_WAITS + 3 and all(type(ident) is int for ident in ids) and sorted(set(ids)) == ids
                    and isinstance(original["runId"], str) and bool(original["runId"]) and bool(original["witnesses"])
                    and (original["wire"], ids[1]) not in calls, f"{template}/{side}: missing or aliased generated observations")
            calls.add((original["wire"], ids[1]))
            wire = root / original["wire"]
            plan = root / original["plan"]
            directory = root / side / template
            require(wire.parent == plan.parent == directory
                    and load(plan)["generate"]["template"] == template, f"{template}/{side}: foreign generated plan or wire")
            files = [plan, wire, *(root / witness for witness in original["witnesses"])]
            require(all(item.parent == directory for item in files), f"{template}/{side}: foreign generated witness")
            original["originals"] = [source_member(evidence, item) for item in files]
    return comparison


def criterion_rows(actions, composed, frameworks, generated, comparison, reference, profiles, expected_profiles):
    from .native_smoke_actions_pair import grid_cells, held_cells, keyboard_cells, pointer_cells
    from .native_smoke_frozen_windows import DRAG, WAIT_ROWS, paired_outcome

    cases = actions["cases"]
    action_cases = (REQUIRED_UI | set(DRAG) | {name for name, _, _ in WAIT_ROWS}
                    | {cell.name for group in (pointer_cells(), keyboard_cells(), grid_cells(), held_cells()) for cell in group})
    paired = {name: row for name, row in comparison["rows"].items() if paired_outcome(name, row)}
    require(not paired.keys() - cases.keys(), "reference comparison names a foreign action case")
    action_kinds = {kind for row in cases.values() for kind in row["effects"]}
    probe_kinds = {kind for row in cases.values() for kind in row["probes"]}
    grammar = profiles["grammar"]
    grammar_gaps = sorted(name for name in PLAN_GRAMMAR if set(grammar.get(name, ())) != set(replay.criterion_sides(name)))
    templates = generated["rows"]
    first_gaps = {"actions": sorted(ACTIONS - action_kinds), "uiProbes": sorted(UI_PROBES - probe_kinds),
                  "generatedTemplates": sorted(UI_TEMPLATES - templates.keys()), "generatedErrors": generated["errors"],
                  "generatedStatus": [] if generated["status"] == "OBSERVED" else [generated["status"]],
                  "integratedCases": sorted(action_cases - cases.keys()), "planGrammar": grammar_gaps,
                  "siblingFrameworks": sorted(FRAMEWORKS - frameworks.keys()),
                  "mediaCases": sorted(set(MEDIA_CASES) - composed["cases"].keys())}
    first_gaps = {name: value for name, value in first_gaps.items() if value}
    second_gaps = {"unpairedCases": sorted((cases.keys() | CLEANUP_CASES) - paired.keys()),
                   "comparisonIssues": comparison["issues"], "missingProfiles": sorted(expected_profiles),
                   "durableJourneys": [] if {row["id"] for row in profiles["durable"]} == {"AC-045-1", "AC-045-2"}
                   else ["smoke-live-cursors", "smoke-cursor-ownership"]}
    second_gaps = {name: value for name, value in second_gaps.items() if value}
    rows = []
    if not first_gaps:
        rows.append({"id": CRITERIA[0], "observed": "The installed Windows host replayed retained smoke grammar, original WPF effects and redacted four-origin media evidence.",
                     "request": {"planGrammar": list(PLAN_GRAMMAR), "actionCases": sorted(cases), "mediaCases": list(MEDIA_CASES),
                                 "siblingFrameworks": sorted(FRAMEWORKS), "generatedTemplates": sorted({"state-only-file-json", *templates})},
                     "reference": {"mediaDelta": MEDIA_DELTA, "siblingFrameworks": {key: value["reference"] for key, value in frameworks.items()},
                                   "generatedTemplates": {key: value["reference"] for key, value in templates.items()},
                                   "planGrammar": {name: value["reference"] for name, value in grammar.items() if "reference" in value}},
                     "actual": {"actions": actions, "media": composed, "siblingFrameworks": {key: value["candidate"] for key, value in frameworks.items()},
                                "generatedTemplates": {key: value["candidate"] for key, value in templates.items()},
                                "planGrammar": {name: value["candidate"] for name, value in grammar.items()}}})
    if not first_gaps and not second_gaps and not profiles["gaps"]:
        rows.append({"id": CRITERIA[1], "observed": "Paired original installed requests and witnesses confirmed ordinary behavior, exact-owner stop and recovery, and preserved negative media evidence.",
                     "request": {"actionCases": sorted(paired), "runtimeProfiles": sorted(profile_ids()),
                                 "siblingFrameworks": sorted(FRAMEWORKS), "generatedTemplates": sorted(templates),
                                 "mediaCases": ["stale", "missing", "conflict", "ordinary-fail", "held", "recovery", "fresh"]},
                     "reference": {"ordinary": reference, "mediaDelta": MEDIA_DELTA,
                                   "siblingFrameworks": {key: value["reference"] for key, value in frameworks.items()},
                                   "generatedTemplates": {key: value["reference"] for key, value in templates.items()},
                                   "durable": {row["id"]: row["reference"] for row in profiles["durable"]}},
                     "actual": {"actions": actions, "media": composed,
                                "siblingFrameworks": {key: value["candidate"] for key, value in frameworks.items()},
                                "generatedTemplates": {key: value["candidate"] for key, value in templates.items()},
                                "durable": {row["id"]: row["actual"] for row in profiles["durable"]}}})
    return rows, {key: value for key, value in zip(CRITERIA, (first_gaps, second_gaps), strict=True) if value}


def index(evidence, stamp, group, rows):
    source = f"traces/{group}.json"
    path = evidence / source
    pair.save(path, {**stamp, "records": rows})
    require(path.stat().st_size <= 4 * 1024 * 1024, f"{source} exceeds the independent judge's trace limit")
    return [{"id": row["id"], "observed": row["observed"], "status": "PRODUCT_WORKS", "source": source} for row in rows]


def assemble(reservation, package, candidate, evidence, *, media_private, job_id):
    """Revalidate joined originals; preserve partial evidence without emitting an acceptance receipt."""
    stamp, members = reservation_identity(reservation, package, candidate)
    require(stamp["jobId"] == job_id and reservation == load(evidence / "reservation.json")
            and media_private == candidate.parent.parent / "media/private", "observer was outside this reservation")
    if stamp["card"] == "NCD-047" and (os.environ.get("CANDIDATE_MODE") == "qualification"
                                     or os.environ.get("NCD009_SCOPE") == WINDOWS_ASSEMBLY[1]):
        verify_smoke_receiver(candidate.parent.parent, evidence, reservation, package, candidate,
                              load(evidence / "candidate.json"))
    actions_birth, actions = action_originals(evidence, candidate, reservation)
    media_birth, composed = media_originals(evidence, media_private, candidate, reservation)
    require(actions_birth != media_birth, "media and actions reused the same installed process lifetime")
    profile_root = evidence / "installed-profiles"
    profiles = verify_profile_inputs(profile_root)
    require(replay.binding(profiles) == stamp, "original profiles belong to another job")
    identity = load(profile_root / "identity.json")
    require(replay.binding(identity) == stamp and identity["host"] == str(candidate)
            and identity["package"] == str(package), "original profile inputs are not the reserved installation")
    expected = profile_ids()
    missing = expected - verify_profile_records(profile_root, profiles["rows"], expected)
    comparison, reference = ordinary_originals(evidence, reservation, identity, candidate)
    frameworks = framework_originals(evidence, candidate, reservation, identity)
    generated = generated_originals(evidence, candidate, reservation, identity, members["bridge/FlaUIBridge.exe"])
    cases, gaps = criterion_rows(actions, composed, frameworks, generated, comparison, reference, profiles, missing)
    gaps.update(profiles["gaps"])
    pair.save(evidence / "joined-observations.json", {**stamp, "actions": actions, "media": composed, "ordinary": reference,
                                                       "frameworks": frameworks, "generated": generated, "gaps": gaps})
    pair.save(evidence / "profiles.json", {**stamp, "rows": index(evidence, stamp, "profiles", profiles["rows"])})
    pair.save(evidence / "qualification.json", {**stamp, "cases": index(evidence, stamp, "criteria", cases),
              "ownedCleanup": True, "packageMembers": members, "gaps": gaps,
              "coverage": {"tools": [], "prompts": [], "resources": []}, "originalMembers": replay.members(evidence)})
    pair.save(candidate.parent.parent / "qualification-seal.json",
              {**stamp, "sha256": pair.sha256(evidence / "qualification.json")})


def emit(reservation, package, candidate, evidence, *, archive_digest, package_digest, private_media_digest):
    stamp, members = reservation_identity(reservation, package, candidate)
    require(stamp["card"] == CARD, "an assembly consumer cannot issue standalone smoke acceptance")
    seal = load(candidate.parent.parent / "qualification-seal.json")
    require(replay.binding(seal) == stamp and seal["sha256"] == pair.sha256(evidence / "qualification.json"),
            "staged qualification does not match the pre-upload reservation seal")
    receipt = load(evidence / "qualification.json")
    require(replay.binding(receipt) == stamp and receipt["packageMembers"] == members
            and receipt["ownedCleanup"] is True, "staged qualification is foreign or changed")
    require(not receipt["gaps"], f"NCD-009 qualification remains open: {json.dumps(receipt['gaps'], sort_keys=True)}")
    originals = receipt.pop("originalMembers")
    public = replay.members(evidence)
    public.pop("qualification.json")
    require(originals == public, "original observation members changed after staging")
    joined = load(evidence / "joined-observations.json")
    require(joined["media"]["privateMemberSha256"] == replay.members(candidate.parent.parent / "media/private"),
            "private media originals changed before sealing")
    index_stamp = load(evidence / "profiles.json")
    require(replay.binding(index_stamp) == stamp, "profile index belongs to another reservation")
    for group, rows, expected in (("criteria", receipt["cases"], CRITERIA),
                                  ("profiles", index_stamp["rows"], profile_ids())):
        source = f"traces/{group}.json"
        trace = load(evidence / source)
        require(replay.binding(trace) == stamp, "trace belongs to another reservation")
        replay.row_sets(trace["records"], expected)
        require(rows == [{"id": row["id"], "observed": row["observed"], "status": "PRODUCT_WORKS", "source": source}
                         for row in trace["records"]], "staged index does not match the original trace")
    artifact = f"{CARD}-{PLATFORM}-{stamp['runId']}-{stamp['attempt']}"
    receipt.pop("gaps")
    receipt.update(artifact=artifact, archiveSha256=replay.digest(archive_digest.removeprefix("sha256:")),
                   packageArtifact=f"package-{artifact}", packageFile=PACKAGE,
                   packageArchiveSha256=replay.digest(package_digest.removeprefix("sha256:")),
                   privateMediaArtifact=f"{CARD}-private-media-{stamp['runId']}-{stamp['attempt']}",
                   privateMediaArchiveSha256=replay.digest(private_media_digest.removeprefix("sha256:")))
    print("NATIVE_REPLACEMENT_EVIDENCE", json.dumps(receipt, separators=(",", ":")))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receipt", action="store_true", required=True)
    parser.parse_args()
    run, attempt, job_id = (int(os.environ[name]) for name in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "NCD009_JOB_ID"))
    stamp = pair.admission(CARD, PLATFORM, Path.cwd(), os.environ["GITHUB_SHA"],
                           run_id=run, attempt=attempt, owned_children=0)
    require(os.environ["GITHUB_EVENT_NAME"] == "workflow_dispatch", "a formal hosted dispatch is required")
    root = pair.owned_scratch("009", PLATFORM, run, attempt)
    evidence = pair.owned_evidence("009", PLATFORM, run, attempt)
    reservation = load(evidence / "reservation.json")
    require(all(reservation[key] == stamp[key] for key in stamp) and reservation["jobId"] == job_id,
            "staged reservation does not belong to the running job")
    emit(reservation, root / PACKAGE, root / "install" / HOST, evidence,
         archive_digest=os.environ["NCD009_EVIDENCE_DIGEST"], package_digest=os.environ["NCD009_PACKAGE_DIGEST"],
         private_media_digest=os.environ["NCD009_PRIVATE_MEDIA_DIGEST"])


if __name__ == "__main__":
    main()
