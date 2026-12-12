"""Observe a bounded subset of the installed POSIX UI and smoke contract."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
from contextlib import nullcontext
from pathlib import Path
from uuid import uuid4

import psutil

from . import native_install_runner as install
from . import native_smoke_plan_files as plans
from . import native_smoke_probe_profiles as probes
from . import native_smoke_qualification_receipt as replay
from . import native_smoke_state_matrix as state
from .installed_python_reference import DIGEST, REFERENCE, RELEASE
from .native_expression_consumer import Owned, Peer, spawn_options, tool_envelope
from .native_expression_family import consumer_family
from .native_expression_receipt import transactions
from .native_install_journey import ENTRY_RECEIPT, installed_intel_companion, private_env
from .native_lifecycle_launch import FACTS_PREFIX, GENERATION_VARIABLE
from .native_posix_qualification import PLATFORMS
from .native_smoke_plan_replay import replay_plan_files
from .native_window_discovery_receipt import TOOLS as DISCOVERY

SIDES = ("reference", "candidate")
UI_CASES = {
    "tree-default": ("ui_get_window_tree", {}),
    "tree-bounded": ("ui_get_window_tree", {"max_depth": 1, "max_children": 4}),
    "find-missing-id": ("ui_find_element", {"automation_id": "Ncd047AbsentControl"}),
    "query-name": ("ui_query", {"automation_id": "Ncd047AbsentControl", "fields": ["name"], "max_results": 1}),
}
FILES = "plan-files"
DIRECT = "direct-plan"
WRAPPERS = state.PROBE_PROFILES
UI = "ui-discovery"
OUTPUT = "fixture-output"
FIXTURE_SCENARIOS = (UI, OUTPUT)
STATE = plans.STATE
IDLE_REFUSAL = "No debug session is active. Start debugging first."
CANDIDATE_REFUSAL = "The local discovery helper is unavailable."
CANDIDATE_IDLE = "An owned local launch is required."
ACTIVE = {"running", "launch", "continued"}
BINDING = ("card", "platform", "sourceSha", "runId", "attempt", "producerJobId", "packageArtifactId",
           "packageArchiveSha256", "packageSha256", "hostSha256", "payloadSha256", "packageMembers",
           "observer", "jobId")


def load(path):
    return json.loads(path.read_bytes())


def scenarios(platform):
    return (FILES, DIRECT, WRAPPERS, OUTPUT, UI) if platform.startswith("linux-") else (FILES, DIRECT, OUTPUT, UI)


def application(exchange):
    reply = exchange["response"].get("result")
    if not isinstance(reply, dict) or reply.get("isError") is True:
        return {}, {}
    return tool_envelope(reply)


def refusal(exchange):
    """Only a delivered application diagnostic can establish a platform refusal."""
    data, envelope = application(exchange)
    error = envelope.get("error") or data.get("error")
    return error if isinstance(error, str) else None


def applicability(idle, active, stopped, pid):
    arm = {"idle": idle, "active": active, "afterStop": stopped}
    errors = {phase: {side: refusal(exchange) for side, exchange in values.items()}
              for phase, values in arm.items()}
    reference_error = f"Cannot connect to process {pid['reference']}: No module named 'pywinauto'"
    reference_controls = all(errors[phase]["reference"] == IDLE_REFUSAL
                             for phase in ("idle", "afterStop"))
    candidate_controls = all(errors[phase]["candidate"] in (CANDIDATE_IDLE, IDLE_REFUSAL)
                             for phase in ("idle", "afterStop"))
    if not reference_controls:
        status = "UNRESOLVED_REFERENCE_CONTROL"
    elif errors["active"]["reference"] != reference_error:
        data, _ = application(active["reference"])
        status = "REFERENCE_RETURNED_DATA_UNVERIFIED_EFFECT" if (
            data and errors["active"]["reference"] is None
        ) else "UNRESOLVED_REFERENCE_FAILURE"
    elif not candidate_controls or errors["active"]["candidate"] != CANDIDATE_REFUSAL:
        status = "CANDIDATE_PLATFORM_REFUSAL_MISMATCH"
    else:
        status = "PAIRED_BACKEND_REFUSAL_OBSERVED_ENVIRONMENT"
    return {"status": status, "errors": errors}


def process_group_empty(pgid):
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    return False


async def retire(process, owned, cleanup):
    owned.capture()
    process.stdin.close()
    try:
        async with asyncio.timeout(20):
            cleanup["stdoutTail"] = (await process.stdout.read(4096)).decode("utf-8", errors="replace")
            cleanup["exitCode"] = await process.wait()
    finally:
        cleanup.update(owned.cleanup())
        if process.returncode is None and not owned.rows:
            # Admission failed before a PID could be pinned. Only the original subprocess handle is owned.
            try:
                process.kill()
            except ProcessLookupError:
                pass
            cleanup["forced_terminations"] += 1
        await asyncio.wait_for(process.wait(), 5)
        cleanup["processGroupEmpty"] = process_group_empty(process.pid)


def published_reference(entry, root):
    expected = root / "oracle/env/bin/netcoredbg-mcp"
    install.require(entry == expected and not entry.is_symlink(), "foreign frozen-wheel entry")
    with entry.open("rb") as stream:
        shebang = stream.readline(4096).rstrip(b"\r\n")
    interpreter = expected.with_name("python")
    install.require(shebang == b"#!" + os.fsencode(interpreter), "unexpected frozen-wheel console script interpreter")
    return interpreter.resolve(strict=True)


async def application_call(peer, tool, args):
    exchange = await peer.call_raw(tool, args)
    data, envelope = application(exchange)
    result = exchange["response"].get("result", {})
    install.require(isinstance(result, dict) and result.get("isError") is not True and envelope
                    and not refusal(exchange), f"{tool} did not return application data: {exchange['response']}")
    return exchange["request"]["id"], data, envelope


async def ui_read_calls(peer, record, phase):
    requests = record["uiCalls"][phase] = {}
    for name, (tool, args) in UI_CASES.items():
        exchange = await peer.call_raw(tool, args)
        requests[name] = exchange["request"]["id"]


async def active_fixture(peer, owned, program, project, evidence, token, record):
    receipt = project / f".ncd-entry-{token}.json"
    deadline = time.monotonic() + 22
    while time.monotonic() < deadline:
        state_id, snapshot, _ = await application_call(peer, STATE, {})
        output_id, output, _ = await application_call(peer, "get_output_tail", {"lines": 30})
        pid = snapshot.get("debuggeePid")
        if (snapshot.get("state") in ACTIVE and snapshot.get("debuggeeAlive") is True
                and type(pid) is int and receipt.is_file() and not receipt.is_symlink()
                and "NATIVE_PAUSE_READY" in output.get("output", "").splitlines()
                and any(line.startswith(FACTS_PREFIX) and token in line
                        for line in output.get("output", "").splitlines())):
            target = psutil.Process(pid)
            proof = load(receipt)
            peers = owned.observe()
            row, = (row for row in peers if row["role"] == "debuggee" and row["pid"] == pid)
            install.require(any(row["role"] == "debugger" for row in peers)
                            and row["create_time"] == target.create_time()
                            and any(Path(arg) == program for arg in target.cmdline())
                            and proof["token"] == token and proof["pid"] == pid
                            and proof["utcUnixMs"] >= record["launchEpochMs"]
                            and abs(proof["writerStartUnixTicks"] / 10_000_000 - row["create_time"]) < 1,
                            "entry witness did not come from the owned fixture lifetime")
            shutil.copyfile(receipt, evidence / receipt.name)
            record["target"] = {**row, "stateRequestId": state_id, "outputRequestId": output_id,
                                "receipt": receipt.name, "program": str(program)}
            return
        await asyncio.sleep(.2)
    raise ValueError("could not establish an active, owned console fixture")


def fixture_launch(program, project, token, target_path):
    return {"program": str(program), "cwd": str(project), "pre_build": False, "stop_at_entry": False,
            "env": {ENTRY_RECEIPT: token, GENERATION_VARIABLE: token, "PATH": target_path}}


def output_request(token):
    return {"probe": {"kind": "output.since", "name": "fixture-output", "checkpoint": OUTPUT,
                      "required": [token], "regex": False, "max_matches": 1}}


async def observe_fixture(peer, owned, project, evidence, record, program, target_path, scenario):
    if scenario == UI:
        record["uiCalls"] = {}
        await ui_read_calls(peer, record, "idle")
    else:
        request, checkpoint, _ = await application_call(peer, "output_checkpoint", {"name": OUTPUT})
        install.require(checkpoint.get("status") == "PASS", "output checkpoint did not open")
        record["outputCheckpointRequestId"] = request
    token = uuid4().hex
    launch = fixture_launch(program, project, token, target_path)
    record["launchEpochMs"] = time.time_ns() // 1_000_000
    start, reply, _ = await application_call(peer, "start_debug", launch)
    install.require(reply.get("success") is True, f"fixture launch refused: {reply}")
    record["launchRequestId"] = start
    try:
        await active_fixture(peer, owned, program, project, evidence, token, record)
        if scenario == UI:
            await ui_read_calls(peer, record, "active")
        else:
            args = output_request(token)
            validation, _, _ = await application_call(peer, probes.VALIDATE_PROBE, args)
            admission, started, _ = await application_call(peer, probes.RUN_PROBE, args)
            run_id = plans.run_id_of(started)
            install.require(run_id is not None, f"output probe did not admit its run: {started}")
            record["outputProbe"] = {"validateRequestId": validation, "runRequestId": admission, "runId": run_id}
            await plans.durable(peer, run_id, record["outputProbe"])
        ident, snapshot, _ = await application_call(peer, STATE, {})
        target = record["target"]
        install.require(snapshot.get("debuggeePid") == target["pid"]
                        and snapshot.get("state") in ACTIVE and snapshot.get("debuggeeAlive") is True
                        and Owned.live((target["pid"], target["create_time"])) is not None,
                        "fixture lifetime changed during observation")
        target["lastStateRequestId"] = ident
    finally:
        stop, reply, _ = await application_call(peer, "stop_debug", {})
        record["stopRequestId"] = stop
        install.require(reply.get("success") is True, f"fixture stop refused: {reply}")
    record["after"] = await plans.idle(peer)
    install.require(record["after"]["state"] == "idle", "debugger did not return to idle")
    if scenario == UI:
        await ui_read_calls(peer, record, "afterStop")


async def smoke(peer, owned, work, project, evidence, record, scenario):
    if scenario == FILES:
        marker, safe = project / "sentinel.json", project / "safe-outside-sentinel.json"
        inputs = plans.make_inputs(work, evidence, marker, safe)
        await plans.exercise(peer, owned, inputs, marker, safe, record, uuid4().hex)
        for path in (marker, safe):
            shutil.copyfile(path, evidence / path.name)
        return
    record["before"] = await plans.idle(peer)
    if scenario == DIRECT:
        direct, = (case for case in state.SCENARIOS if case.name == "inline")
        await state.exercise(peer, project, evidence / direct.name, record["rows"].setdefault(direct.name, {}), direct, set())
    elif scenario == WRAPPERS:
        await probes.exercise_data_profiles(peer, owned, project, evidence / scenario,
                                            record["rows"].setdefault(scenario, {}))
    record["after"] = await plans.idle(peer)
    install.require(all(record[key]["state"] == "idle" for key in ("before", "after")), "smoke changed debug state")


async def capture_cell(root, evidence, inputs, scenario, side, family):
    native = side == "candidate"
    label = inputs["platform"]
    entry = Path(inputs["host" if native else "reference"])
    adapter = Path(inputs["stockAdapter"])
    companion = installed_intel_companion(label, entry) if native and scenario in FIXTURE_SCENARIOS else None
    if companion is not None:
        adapter = companion.adapter
    work = root / "posix-profile-work" / scenario / side
    project = work / "project"
    project.mkdir(parents=True)
    program = Path(inputs["project"]).parent / "bin/Debug/net8.0/NativePauseApp.dll"
    folder = evidence / scenario / side
    folder.mkdir(parents=True)
    args = [str(entry), *(["--legacy-compat"] if native else []), "--project", str(project)]
    env = private_env(work, label, Path(inputs["buildSdk"]), entry, native)
    env["NETCOREDBG_PATH"] = str(adapter)
    target_path = env["PATH"]
    if scenario == UI and not native:
        # The frozen wheel auto-publishes a Windows bridge if dotnet is on the server PATH.
        # The owned fixture receives the runtime path, while the reference keeps its installed backend.
        env["PATH"] = str(entry.parent)
        install.require(shutil.which("dotnet", path=env["PATH"]) is None, "reference can auto-build a bridge")
    record = {"side": side, "scenario": scenario, "cwd": str(work), "project": str(project),
              "command": args, "entrySha256": install.sha256(entry), "adapterSha256": install.sha256(adapter),
              "rows": {}, "cleanup": {}, "issues": [], "observerPid": os.getpid(),
              "serverPath": env["PATH"], "targetPath": target_path}
    if native:
        lookup = {name: shutil.which(name, path=env["PATH"]) for name in ("python", "python3", "py", "uv")}
        install.require(not any(lookup.values()), "candidate PATH exposes an interpreter")
        record["pythonPathProbe"] = {"directories": env["PATH"].split(os.pathsep), "lookups": lookup}
    frames = []
    try:
        owned = Owned(entry, adapter, program)
        with (folder / "stderr.txt").open("xb") as stderr:
            process = await asyncio.create_subprocess_exec(*args, cwd=work, env=env, stdin=-1, stdout=-1,
                                                           stderr=stderr, limit=4 * 1024 * 1024, **spawn_options())
            sampler = None
            try:
                owned.bind(process.pid)
                install.require(os.getpgid(process.pid) == process.pid, "stdio peer is not its own process group")
                sampler = asyncio.create_task(plans.sample(owned))
                peer = Peer(process, project)
                frames = peer.frames
                async with asyncio.timeout(110):
                    init = await peer.initialize()
                    install.require(init.get("protocolVersion") == plans.PROTOCOL, "protocol negotiation failed")
                    actual = psutil.Process(process.pid)
                    expected = entry if native else published_reference(entry, root)
                    command = actual.cmdline()
                    server, = (item for item in owned.observe() if item["role"] == "server")
                    install.require(Path(actual.exe()).samefile(expected) and Path(actual.cwd()).samefile(work)
                                    and actual.ppid() == os.getpid() and actual.create_time() == server["create_time"]
                                    and (native or len(command) > 1 and Path(command[1]).samefile(entry)),
                                    "stdio transport did not run the exact installed entry")
                    record["installedProcess"] = {**server, "parentPid": actual.ppid(), "cwd": actual.cwd(),
                                                  "argv": command, "imageSha256": install.sha256(Path(actual.exe()))}
                    tools = set(await peer.load_tools())
                    required = {STATE}
                    if scenario in FIXTURE_SCENARIOS:
                        required.update(("start_debug", "stop_debug", "get_output_tail"))
                        if scenario == UI:
                            required.update(row[0] for row in UI_CASES.values())
                        else:
                            required.update(("output_checkpoint", probes.VALIDATE_PROBE, probes.RUN_PROBE, plans.RESULT))
                    else:
                        required.update((plans.VALIDATE, plans.RUN, plans.RESULT))
                        if scenario == DIRECT:
                            required.add(state.DIRECT)
                        elif scenario == WRAPPERS:
                            required.update((probes.VALIDATE_PROBE, probes.RUN_PROBE))
                    install.require(required <= tools, f"missing public routes: {sorted(required - tools)}")
                    if scenario in FIXTURE_SCENARIOS:
                        await observe_fixture(peer, owned, project, folder, record, program, target_path, scenario)
                    else:
                        await smoke(peer, owned, work, project, folder, record, scenario)
                    install.require(not peer.late_replies, "uncorrelated late replies")
            finally:
                try:
                    await retire(process, owned, record["cleanup"])
                finally:
                    if sampler is not None:
                        sampler.cancel()
                        try:
                            await sampler
                        except asyncio.CancelledError:
                            pass
    except (OSError, ValueError, TimeoutError, RuntimeError, LookupError, TypeError, psutil.Error) as exc:
        record["issues"].append(f"{type(exc).__name__}: {exc}")
    finally:
        if family is not None:
            record["processFamily"] = family()
        install.save(folder / "frames.json", frames)
        install.save(folder / "observations.json", record)


def validate_cleanup(record, linux):
    clean = record["cleanup"]
    install.require(clean.get("exitCode") == 0 and clean.get("stdoutTail") == ""
                    and clean.get("processGroupEmpty") is True
                    and clean.get("remaining") == clean.get("forced_terminations") == clean.get("unowned_suspects") == 0
                    and clean.get("lookalike_scan", {}).get("performed") is True,
                    f"natural EOF and owned cleanup unconfirmed: {clean}")
    if linux:
        family = record["processFamily"]
        install.require(family == {"kind": "child-subreaper", "observerPid": record["observerPid"],
                                   "waitStatus": "ECHILD"}, "owned Linux process family did not retire")
    if record["side"] == "candidate":
        install.require(not any(Path(row["executable"]).name.lower().startswith(("python", "pypy"))
                                for row in clean["observed"]), "candidate owned tree exposed a Python interpreter")
    if record["scenario"] not in FIXTURE_SCENARIOS:
        install.require(set(clean["roles"]) <= {"server", "descendant"}, "data-only session launched a debugger or target")


def correlate(calls, ident, tool, args):
    install.require(type(ident) is int and ident in calls, f"missing {tool} request ID")
    exchange = calls[ident]
    install.require(exchange["request"]["params"] == {"name": tool, "arguments": args}
                    and exchange["response"] is not None, f"foreign or incomplete {tool} exchange")
    return exchange


def replay_fixture(folder, record):
    calls = {call["request"]["id"]: call for call in transactions(load(folder / "frames.json"), single_session=True)}
    target = record["target"]
    receipt = load(folder / target["receipt"])
    start, stop = record["launchRequestId"], record["stopRequestId"]
    start_args = fixture_launch(target["program"], record["project"], receipt["token"], record["targetPath"])
    install.require(application(correlate(calls, start, "start_debug", start_args))[0].get("success") is True
                    and application(correlate(calls, stop, "stop_debug", {}))[0].get("success") is True
                    and receipt["pid"] == target["pid"] and receipt["utcUnixMs"] >= record["launchEpochMs"]
                    and abs(receipt["writerStartUnixTicks"] / 10_000_000 - target["create_time"]) < 1,
                    "original fixture lifetime witness differs")
    target_rows = [row for row in record["cleanup"]["observed"] if row["role"] == "debuggee"]
    install.require(len(target_rows) == 1 and target_rows[0]["pid"] == target["pid"]
                    and target_rows[0]["create_time"] == target["create_time"], "target not bound to retained process tree")
    before, after = target["stateRequestId"], target["lastStateRequestId"]
    for ident in (before, after):
        snapshot, _ = application(correlate(calls, ident, STATE, {}))
        install.require(snapshot.get("debuggeePid") == target["pid"] and snapshot.get("debuggeeAlive") is True
                        and snapshot.get("state") in ACTIVE, "raw state does not identify a live owned fixture")
    output, _ = application(correlate(calls, target["outputRequestId"], "get_output_tail", {"lines": 30}))
    install.require(start < before < target["outputRequestId"] < after < stop
                    and "NATIVE_PAUSE_READY" in output.get("output", "").splitlines(), "raw fixture window differs")
    _, final = application(correlate(calls, record["after"]["requestId"], STATE, {}))
    final_state = final.get("state")
    if isinstance(final_state, dict):
        final_state = final_state.get("event")
    install.require(stop < record["after"]["requestId"] and final_state == "idle", "raw fixture stop not idle")
    return calls, output, receipt


def ui_exchanges(folder, record):
    calls, _, _ = replay_fixture(folder, record)
    target = record["target"]
    start = record["launchRequestId"]
    after = target["lastStateRequestId"]
    phases = {"idle": (0, start), "active": (target["outputRequestId"], after),
              "afterStop": (record["after"]["requestId"], sys.maxsize)}
    exchanges = {}
    for phase, (first, last) in phases.items():
        rows = record["uiCalls"][phase]
        install.require(rows.keys() == UI_CASES.keys() and len(set(rows.values())) == len(rows)
                        and all(first < ident < last for ident in rows.values()), "UI exchange outside its original fixture window")
        exchanges[phase] = {name: correlate(calls, rows[name], *case) for name, case in UI_CASES.items()}
    return exchanges


def output_replay(folder, record):
    _, output, receipt = replay_fixture(folder, record)
    wire = replay.Connection(load(folder / "frames.json"))
    token = receipt["token"]
    facts, = (json.loads(line.removeprefix(FACTS_PREFIX)) for line in output["output"].splitlines()
              if line.startswith(FACTS_PREFIX))
    install.require(facts["generation"] == token and facts["pid"] == receipt["pid"],
                    "output marker is not from the original target")
    _, checkpoint, _, checkpoint_at = wire.take(record["outputCheckpointRequestId"], "output_checkpoint", {"name": OUTPUT})
    row = record["outputProbe"]
    run_id, args = row["runId"], output_request(token)
    _, validation, _, validate_at = wire.take(row["validateRequestId"], probes.VALIDATE_PROBE, args)
    _, admission, _, start_at = wire.take(row["runRequestId"], probes.RUN_PROBE, args)
    install.require(checkpoint["status"] == "PASS" and not probes.validation_error(validation, args)
                    and not probes.wrapper_error(admission, args) and admission.get("run_created") is True
                    and plans.run_id_of(admission) == run_id and not probes.admission_error(admission, run_id, agent_mode=False),
                    "invalid original checkpoint or wrapper admission")
    poll_ids = row["resultRequestIds"]
    install.require(poll_ids and sorted(set(poll_ids)) == poll_ids
                    and checkpoint_at["id"] < record["launchRequestId"] < validate_at["id"] < start_at["id"]
                    < poll_ids[0] <= poll_ids[-1] < record["target"]["lastStateRequestId"], "wrong original poll order")
    for index, ident in enumerate(poll_ids):
        _, result, _, terminal_at = wire.take(ident, plans.RESULT, {"run_id": run_id})
        install.require(result.get("run_id") == run_id and result.get("final") is (index == len(poll_ids) - 1),
                        "result poll is not from the admitted run")
    effect = probes.terminal_probe(result, run_id, "run_probe", "probe", "after")
    install.require(effect["kind"] == "output.since" and effect["name"] == OUTPUT and effect["status"] == "PASS"
                    and effect["value"] == {"matched_line_count": 1, "missing_required": [], "forbidden_matches": []}
                    and result["cleanup"]["status"] == "PASS", "terminal probe did not observe the owned output marker")
    return {"output-checkpoint": checkpoint_at, "output-validate": validate_at, "output-admit": start_at,
            "output-terminal": terminal_at}


def smoke_replay(folder, record, platform, scenario, side):
    if scenario == OUTPUT:
        return output_replay(folder, record)
    failures = {name: row.get("error") or row.get("errors") for name, row in record["rows"].items()
                if row.get("error") or row.get("errors")}
    install.require(not failures, f"live smoke checks failed: {failures}")
    if scenario == FILES:
        ids = replay_plan_files(folder, platform)
        return {name: {"id": ident} for name, ident in ids.items()}
    if scenario == DIRECT:
        install.require(record["rows"].keys() == {"inline"}, "missing original inline plan")
        replay.replay_state(folder, record, platform, DIRECT, side)
        return {"inline": replay.exact_profile(folder, record, DIRECT, "inline", state.DIRECT)["call"]}
    return {key: value["call"] for key, value in replay.replay_wrapper(folder, record, WRAPPERS, platform, side=side).items()}


def workbook(evidence, inputs, captures):
    catalog = load(REFERENCE / "catalog.json")["catalog"]["tools"]
    ui_tools = {name for name in catalog if name.startswith("ui_")}
    install.require({row[0] for row in UI_CASES.values()} <= set(DISCOVERY) <= ui_tools, "UI profile owner changed")
    smoke_tools = {name for name in catalog if name == state.DIRECT or name.startswith("runtime_smoke_")}
    expected = {f"tool:{name}{'/' + operand if operand else ''}" for name in smoke_tools
                for operand in ("", *catalog[name]["inputSchema"]["properties"])}
    rows = {}
    for ident, (tool, operand, scenario, key) in replay.profile_inputs().items():
        if scenario not in captures or any(side not in captures[scenario] for side in SIDES):
            continue
        locations = {}
        for side in SIDES:
            original = captures[scenario][side]
            loc = original["calls"][key]
            wire = replay.Connection(load(evidence / original["wire"]["member"]))
            args, _, _, _ = wire.take(loc["id"], tool)
            install.require(not operand or operand in args, f"{ident}: original request omitted its literal operand")
            locations[side] = {"wire": original["wire"], "requestId": loc["id"], "arguments": args}
        rows[ident] = locations
    ui = {}
    if all(side in captures[UI] for side in SIDES):
        for name, (tool, args) in UI_CASES.items():
            snippets = {phase: {side: captures[UI][side]["calls"][phase][name] for side in SIDES}
                        for phase in ("idle", "active", "afterStop")}
            pids = {side: captures[UI][side]["targetPid"] for side in SIDES}
            ui[name] = {"tool": tool, "arguments": args, **applicability(snippets["idle"], snippets["active"], snippets["afterStop"], pids),
                        "originals": {side: {"wire": captures[UI][side]["wire"],
                            "requests": {phase: values[side]["request"]["id"] for phase, values in snippets.items()}}
                            for side in SIDES}}
    originals = {scenario: {side: {key: capture[key] for key in ("calls", "wire")}
                            for side, capture in sides.items()}
                 for scenario, sides in captures.items() if scenario != UI}
    return {"uiCases": ui, "smokeProfiles": rows, "smokeScenarios": originals,
            "unresolvedSmokeProfiles": sorted(expected - rows.keys()),
            "untestedUiTools": sorted(ui_tools - {row["tool"] for row in ui.values()}),
            "remainingUiScope": ("Only the exact console-fixture requests are in scope. The frozen server runs without "
                                 "the SDK on PATH to avoid building its Windows bridge. Missing modules, build "
                                 "tools or windows do not settle an unrestricted platform capability. Other "
                                 "option values, positive UI effects and composed journeys are unverified."),
            "remainingSmokeScope": ("Unselected grammar, cancellation, ownership, debugger, generated UI and media effects "
                                    "are unverified. The wrapper witness uses Linux inotify and has no macOS observer.")}


def worker(root, evidence, scenario, side):
    inputs = load(evidence / "inputs.json")
    install.require(install.admit(inputs["platform"]) == root and evidence.resolve().is_relative_to(root)
                    and scenario in scenarios(inputs["platform"]) and side in SIDES, "foreign POSIX worker reservation")
    with (consumer_family() if sys.platform == "linux" else nullcontext(None)) as observe:
        asyncio.run(capture_cell(root, evidence, inputs, scenario, side, observe))


async def capture_installed(root: Path, inputs: dict, evidence: Path) -> dict:
    """Pair the prepared wheel and archive without rebuilding either. Return partial trace coverage."""
    from .native_assembled_candidate import Origin, require_consumer, verify_install

    platform = inputs["platform"]
    install.require(platform in PLATFORMS and install.admit(platform) == root
                    and evidence.parent.resolve(strict=True).is_relative_to(root)
                    and os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch", "non-disposable POSIX receiver")
    stamp = Origin(platform, os.environ["GITHUB_SHA"], int(os.environ["GITHUB_RUN_ID"]),
                   int(os.environ["GITHUB_RUN_ATTEMPT"])).stamp()
    require_consumer(inputs, {**inputs, **stamp}, os.environ["CANDIDATE_MODE"])
    install.require(all(Path(inputs[key]).resolve(strict=True).is_relative_to(root)
                        for key in ("wheel", "reference", "project", "host", "server", "package")),
                    "prepared input escaped the disposable installation root")
    verify_install(inputs)
    reference = Path(inputs["reference"])
    published_reference(reference, root)
    wheel, adapter = Path(inputs["wheel"]), Path(inputs["stockAdapter"])
    install.require(inputs["wheelSha256"] == install.sha256(wheel) == DIGEST
                    and adapter.is_absolute() and not adapter.is_symlink() and os.access(adapter, os.X_OK)
                    and install.sha256(adapter) == inputs["stockAdapterSha256"], "prepared reference or stock changed")
    project = Path(inputs["project"])
    program = project.parent / "bin/Debug/net8.0/NativePauseApp.dll"
    install.require(project == root / "project/NativePauseApp.csproj" and program.is_file(), "missing prepared console fixture")
    entry_sha, program_sha = install.sha256(reference), install.sha256(program)
    evidence.mkdir()
    install.save(evidence / "inputs.json", inputs)
    result = {"binding": {key: inputs[key] for key in BINDING}, "referenceRelease": RELEASE,
              "wheelSha256": DIGEST, "referenceEntrySha256": entry_sha, "fixtureSha256": program_sha,
              "stockAdapterSha256": inputs["stockAdapterSha256"], "status": "PARTIAL", "cells": {}, "issues": {}}
    captures = {scenario: {} for scenario in scenarios(platform)}
    try:
        for scenario in captures:
            logs = evidence / scenario
            logs.mkdir()
            for side in SIDES:
                folder = logs / side
                with (logs / f"{side}-worker.log").open("xb") as log:
                    run = await asyncio.to_thread(subprocess.run, [sys.executable, "-B", "-m", __name__,
                        str(root), str(evidence), scenario, side], cwd=install.REPO, stdout=log,
                        stderr=subprocess.STDOUT, check=False, timeout=165)
                selected = f"{scenario}/{side}"
                install.require(run.returncode == 0, f"{selected}: worker failed; see retained worker log")
                record = load(folder / "observations.json")
                result["cells"][selected] = replay.member(evidence, f"{selected}/observations.json")
                install.require((record["side"], record["scenario"]) == (side, scenario)
                                and record["entrySha256"] == (entry_sha if side == "reference" else inputs["hostSha256"]),
                                f"{selected}: substituted peer evidence")
                validate_cleanup(record, platform.startswith("linux-"))
                try:
                    install.require(not record["issues"], "; ".join(record["issues"]))
                    if scenario == UI:
                        calls = ui_exchanges(folder, record)
                    else:
                        calls = smoke_replay(folder, record, platform, scenario, side)
                except (OSError, ValueError, LookupError, TypeError) as exc:
                    result["issues"][selected] = f"{type(exc).__name__}: {exc}"
                else:
                    captures[scenario][side] = {"calls": calls, "wire": replay.member(evidence, f"{selected}/frames.json"),
                                                "members": replay.members(folder),
                                                "targetPid": record.get("target", {}).get("pid")}
        result.update(workbook(evidence, inputs, captures))
        for name, row in result["uiCases"].items():
            if row["status"] != "PAIRED_BACKEND_REFUSAL_OBSERVED_ENVIRONMENT":
                result["issues"][f"{UI}/{name}"] = {"status": row["status"], "errors": row["errors"]}
    except (OSError, ValueError, LookupError, TypeError, subprocess.SubprocessError) as exc:
        result["issues"]["observer"] = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        result["replayedCells"] = {f"{scenario}/{side}": capture["members"]
                                   for scenario, sides in captures.items() for side, capture in sides.items()}
        try:
            verify_install(inputs)
            install.require(install.sha256(reference) == entry_sha and install.sha256(wheel) == DIGEST
                            and install.sha256(program) == program_sha
                            and install.sha256(adapter) == inputs["stockAdapterSha256"], "an observed input was changed")
        except (OSError, ValueError) as exc:
            result["issues"]["postCaptureIdentity"] = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            install.save(evidence / "comparison.json", result)
    return result


if __name__ == "__main__":
    worker(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], sys.argv[4])
