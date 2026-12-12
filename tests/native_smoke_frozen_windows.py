"""Capture and replay the installed 0.23.17 ordinary Windows smoke peer."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path, PureWindowsPath
from time import perf_counter_ns
from uuid import uuid4

from . import native_installed_pair as install
from . import native_smoke_actions_pair as actions
from . import native_smoke_plan_files as smoke
from .installed_python_reference import DIGEST, REFERENCE, RELEASE
from .installed_reference_consumer import require
from .native_expression_consumer import Peer, same_path, spawn_options, tool_envelope
from .native_pointer_witness_check import delta
from .native_smoke_qualification_capture import wire_message

BEFORE_AFTER = ("before", "after")
V1 = "v1-mixed-invoke-assert"
BASELINE = "baseline-owned-invoke"
DRAG = actions.DRAG_NAMES
WAIT_ROWS = (
    ("noop-literal", {"kind": "noop"}, "file"), ("ui-noop-literal", actions.NOOP, "direct"),
    ("wait-zero", {"kind": "wait", "idle_ms": 0}, "file"),
    ("wait-positive-string", {"kind": "wait", "idle_ms": "60"}, "start"),
    ("wait-positive-number", {"kind": "wait", "idle_ms": 60.0}, "file"),
    ("wait-default", {"kind": "wait"}, "file"),
    *((f"wait-refuses-{label}", {"kind": "wait", "idle_ms": value}, "file") for label, value in (
        ("negative", -1), ("fractional", 1.5), ("bool", True), ("invalid", "abc"), ("ceiling", 2_147_483_648),
    )),
)
ROUTES = {"file": smoke.RUN, "start": actions.START, "direct": actions.DIRECT}


def load(path):
    return json.loads(path.read_bytes())


def same_json(left, right):
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


def file_identity(path):
    return {"path": str(path), "sha256": install.sha256(path)}


def identity_for(reference, bridge, stock, provider, wpf, env, cwd):
    wheel, entry, python = (Path(reference[key]).resolve(strict=True) for key in ("path", "entry", "python"))
    require(reference["sha256"] == install.sha256(wheel) == DIGEST and
            reference["entrySha256"] == install.sha256(entry), "installed reference inputs differ from the frozen wheel")
    require(entry.name == "netcoredbg-mcp.exe" and python.name == "python.exe" and entry.parent == python.parent,
            "reference entry and interpreter are not in the same installed venv")
    helper = Path(__file__).with_name("installed_reference_consumer.py")
    check = ("import json,runpy,sys; from pathlib import Path; "
             "print(json.dumps(runpy.run_path(sys.argv[1])['provenance'](Path(sys.argv[2]))))")
    verifier = subprocess.run([python, "-I", "-c", check, helper, wheel], cwd=cwd, env=env,
                              capture_output=True, check=True, timeout=30)
    installed = json.loads(verifier.stdout)
    require(installed["version"] == "0.23.17" and installed["sha256"] == DIGEST,
            "reference process would not load the frozen wheel installation")
    return {"referenceReleaseCommit": RELEASE, "referenceVersion": installed["version"],
            "wheel": file_identity(wheel), "entry": file_identity(entry), "python": file_identity(python),
            "bridge": file_identity(bridge), "stock": file_identity(stock),
            "fixtures": {"provider": file_identity(provider), "providerHost": file_identity(provider.with_suffix(".exe")),
                         "wpf": file_identity(wpf)},
            "catalogSha256": install.sha256(REFERENCE / "catalog.json"), "installation": installed}



def headless_plan(name, operands, route, project):
    probes = () if name.startswith("wait-refuses-") else (actions.ProbeCheck({
        "kind": "file.json", "name": "sentinel", "path": str(project / "headless-sentinel.json"),
        "jsonpath": "$.marker", "expected": "unchanged",
    }),)
    plan = actions.Cell(name, operands, route=route, probes=probes).plan()
    if name == "wait-refuses-ceiling":
        plan["budgets"] = {"max_elapsed_seconds": 1}
    return plan


def baseline_plan(launch, project):
    declaration = {"schema": "netcoredbg.runtime_smoke.diagnostics.v1", "app": {"name": "installed-action-observer"},
                   "status": "PASS", "observations": [], "redaction": {"omit_fields": ["raw_tree"]}}
    gates = {phase: project / f"{phase}-action-gate.json" for phase in BEFORE_AFTER}
    probes = tuple(actions.ProbeCheck({
        "kind": "app_diagnostics", "name": f"{phase}-witness", "phase": phase, **declaration,
        "limits": {"max_text_length": 240, "max_list_items": 8, "max_json_bytes": 8192},
        "wait_json": {"path": str(path), "condition": {"jsonpath": "$.status", "expected": "PASS"},
                      "timeout_ms": 20_000, "poll_interval_ms": 50},
    }) for phase, path in gates.items())
    plan = actions.Cell(BASELINE, {"kind": "ui.invoke", "selector": actions.BUTTON}, "invoke", protected=True,
                        probes=probes).plan()
    plan["baseline"] = {"steps": [{"id": "new-fixture", "kind": "isolated_profile.launch", "launch": launch}]}
    plan["cleanup"] = {"steps": [{"kind": kind} for kind in ("debug.stop", "ui.disconnect", "process.registry.assert_empty")]}
    return plan, gates, declaration


async def execute(peer, project, evidence, plan, route, row):
    path = project / f"{plan['name']}.json"
    install.save(path, plan)
    (evidence / path.name).write_bytes(path.read_bytes())
    kwargs = {"plan_path": str(path)} if route == "file" else {"plan": plan}
    row.update(plan=path.name, route=ROUTES[route])
    row["validationRequest"], validation = await actions.tool(peer, smoke.VALIDATE, **kwargs)
    if validation["can_run"] is not True:
        require(route == "file", "reference refused an inline plan before a safe execution route was available")
    row["runRequest"], result = await actions.tool(peer, ROUTES[route], **kwargs)
    if route != "direct" and result.get("status") == "RUNNING":
        run_id = result["run_id"]
        row["runId"] = run_id
        result = await actions.terminal_result(peer, run_id, row)
    row["status"] = result["status"]
    return result


async def bracket(receiver, decoy, desktop, project, evidence, plan, route, row, *, hold=None):
    name = plan["name"]
    await receiver.sample(name + "-before")
    untouched = await actions.foreign_sample(decoy, evidence, name + "-before", receiver.peer)
    with actions.released(desktop, evidence, name, receiver.peer):
        operation = execute(receiver.peer, project, evidence, plan, route, row)
        if hold:
            task = asyncio.create_task(operation)
            stamps = []
            try:
                while not task.done():
                    sample = await receiver.sample(None)
                    pointer = sample["pointer"]
                    cursor = pointer["cursor"]
                    if (cursor["y"] == hold["y"] and abs(cursor["x"] - hold["x"]) <= 1
                            and desktop.left_down() and pointer["drag"]["captured"]):
                        stamps.append({"monotonicNs": perf_counter_ns(), "observation": sample})
                await task
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                install.save(evidence / f"{name}-held.json", stamps)
        else:
            await operation
        after = await receiver.sample(name + "-after")
        foreign = await actions.foreign_sample(decoy, evidence, name + "-after", receiver.peer)
        actions.unchanged_decoy(untouched, foreign, receiver.bound)
    row["observed"] = True
    if name == "right-verified" and after["pointer"]["menuOpen"]:
        await receiver.sample(name + "-menu-closed", command="close-pointer-menu")
    if name == "grid-right-row" and actions.grid(after)["gestures"]["menuOpen"]:
        await receiver.sample(name + "-menu-closed", command="close-virtual-grid-menu")


async def capture_baseline(receiver, decoy, desktop, project, evidence, report):
    plan, gates, declaration = baseline_plan(receiver.launch, project)
    row = report["rows"][BASELINE] = {"before": await smoke.idle(receiver.peer)}
    task = asyncio.create_task(execute(receiver.peer, project, evidence, plan, "file", row))
    try:
        with actions.released(desktop, evidence, BASELINE, receiver.peer):
            row["fixture"] = await receiver.bind(desktop)
            await receiver.sample(BASELINE + "-before")
            untouched = await actions.foreign_sample(decoy, evidence, BASELINE + "-before", receiver.peer)
            require(not task.done(), "reference baseline crossed the unopened fixture gate")
            install.save(gates["before"], declaration)
            await receiver.observe_invoke(BASELINE, task)
            foreign = await actions.foreign_sample(decoy, evidence, BASELINE + "-after", receiver.peer)
            actions.unchanged_decoy(untouched, foreign, receiver.bound)
            require(not task.done(), "reference baseline retired before its receiver read")
            install.save(gates["after"], declaration)
            await task
        await receiver.confirm_retired()
        retired = await actions.foreign_sample(decoy, evidence, BASELINE + "-cleanup", receiver.peer)
        actions.unchanged_decoy(foreign, retired, receiver.bound, after_retirement=True)
        row["observed"] = True
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def capture_rows(peer, owned, provider, wpf, project, scratch, evidence, env, report):
    marker = project / "headless-sentinel.json"
    install.save(marker, {"marker": "unchanged"})
    (evidence / "sentinel-before.json").write_bytes(marker.read_bytes())
    rows = report["rows"]
    for name, operands, route in WAIT_ROWS:
        row = rows[name] = {}
        await execute(peer, project, evidence, headless_plan(name, operands, route, project), route, row)
        row["observed"] = True
    (evidence / "sentinel-after.json").write_bytes(marker.read_bytes())
    nonce = uuid4().hex
    decoy_dir = scratch / "decoy"
    decoy_dir.mkdir()
    decoy = actions.DecoyOracle(decoy_dir)
    foreign_env = {**env, **actions.POINTER, **actions.GRID_PROFILE, actions.NONCE: nonce,
                   "NATIVE_DISCOVERY_ORACLE_DIR": str(decoy_dir), "NATIVE_DISCOVERY_ROLE": "decoy",
                   "NATIVE_DISCOVERY_PHYSICAL_CLICK_WITNESS": "1"}
    with (evidence / "decoy.stderr").open("xb") as stderr, actions.DesktopWitness() as desktop:
        async with actions.managed([str(provider.with_suffix(".exe"))], provider.parent, foreign_env, stderr,
                                   report["decoyCleanup"], decoy_dir=decoy_dir):
            for name, profile, cases in actions.receiver_groups():
                directory = scratch / name
                directory.mkdir()
                receiver = actions.Receiver(peer, owned, directory, evidence, provider, profile, nonce=nonce)
                if profile is actions.GRID_PROFILE:
                    receiver.launch["env"][actions.NONCE] = nonce
                async with actions.bound_receiver(receiver, desktop, report["fixtures"], name):
                    if profile is actions.DRAG:
                        cases = actions.drag_cells(await receiver.sample("drag-geometry"))
                    for cell in cases:
                        row = rows[cell.name] = {"fixtureProfile": name}
                        await bracket(receiver, decoy, desktop, project, evidence, cell.plan(), cell.route, row,
                                      hold=cell.expected if cell.effect == "shaped-drag" else None)
                    if profile is actions.POINTER:
                        await bracket(receiver, decoy, desktop, project, evidence, actions.v1_invoke_plan(), "file",
                                      rows.setdefault(V1, {"fixtureProfile": name}))
            directory = scratch / "baseline"
            directory.mkdir()
            receiver = actions.Receiver(peer, owned, directory, evidence, provider, actions.POINTER, nonce=nonce)
            await capture_baseline(receiver, decoy, desktop, project, evidence, report)
            await actions.observe_held(peer, owned, wpf, decoy, desktop, project, evidence, report, reference_run=execute)
            await actions.observe_relaunch(peer, provider, wpf, scratch, project, evidence, report)
    require(actions.exited_cleanly(report["decoyCleanup"]), "reference decoy did not exit on its own fixture command")
    for name, plan in actions.cleanup_profile_plans().items():
        row = rows[name] = {}
        await execute(peer, project, evidence, plan, "file", row)
        row["observed"] = True
        if name == actions.CLEANUP_PROFILE_CASE:
            for index, (subrow, profile) in enumerate(actions.CLEANUP_PROFILE_ROWS):
                rows[subrow] = {"observed": True, "status": "BLOCKED", "parent": name, "runId": row.get("runId"),
                                "profile": profile, "attemptIndex": index}


async def observe_frozen(reference: dict, reference_bridge: Path, stock: Path, provider_fixture: Path, scratch: Path,
                         evidence: Path, *, wpf_fixture: Path, environment: dict[str, str] | None = None) -> dict:
    require(sys.platform == "win32" and os.environ.get("GITHUB_ACTIONS") == "true" and
            os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted" and os.environ.get("GITHUB_REPOSITORY") == "thebtf/netcoredbg-mcp",
            "the released smoke comparator requires the isolated hosted Windows executor")
    entry = Path(reference["entry"]).resolve(strict=True)
    bridge, stock, provider, wpf = (path.resolve(strict=True) for path in (reference_bridge, stock, provider_fixture, wpf_fixture))
    require(provider.name == "ProviderAttachFixture.dll" and wpf.name == "WpfSmokeApp.dll" and
            all(path.is_file() for path in (bridge, stock, provider, provider.with_suffix(".exe"), wpf)) and
            len({entry, bridge, stock, provider, wpf}) == 5, "missing separate release provider or Windows fixtures")
    scratch, evidence = scratch.resolve(), evidence.resolve()
    require(not scratch.exists() and not evidence.exists() and not scratch.is_relative_to(evidence) and
            not evidence.is_relative_to(scratch), "reference scratch and evidence must be fresh separate roots")
    project = scratch / "project"
    project.mkdir(parents=True)
    evidence.mkdir()
    env = install.hosted_windows_fixture_environment(install.environment(scratch, entry, stock))
    if environment is not None:
        for key in ("DOTNET_ROOT", "DOTNET_ROOT_X64", "DOTNET_MULTILEVEL_LOOKUP"):
            if key in environment:
                env[key] = environment[key]
    env.update(FLAUI_BRIDGE_PATH=str(bridge), NETCOREDBG_MCP_ARTIFACT_ROOT=str(scratch / "artifacts"))
    identity = identity_for(reference, bridge, stock, provider, wpf, env, project)
    install.save(evidence / "reference-identity.json", identity)
    command = [str(entry), "--project", str(project)]
    report = {"status": "UNPROVEN", "rows": {}, "fixtures": {}, "cleanup": {}, "decoyCleanup": {}, "issues": [],
              "command": command, "referenceBridge": str(bridge), "project": str(project)}
    owned = actions.ActionOwned(entry, stock, provider)
    peer = None
    try:
        with (evidence / "reference.stderr").open("xb") as stderr:
            process = await asyncio.create_subprocess_exec(*command, cwd=project, env=env, stdin=-1, stdout=-1,
                                                           stderr=stderr, limit=4 * 1024 * 1024, **spawn_options())
            peer = Peer(process, project)
            sampler = None
            try:
                owned.bind(process.pid)
                server, = owned.rows.values()
                require(same_path(server["executable"], entry), "stdio did not launch the frozen Windows console entry")
                report["host"] = server
                sampler = asyncio.create_task(smoke.sample(owned))
                peer.response_timeout = 90
                require((await peer.initialize())["protocolVersion"] == smoke.PROTOCOL, "reference MCP negotiation failed")
                await peer.load_tools()
                async with asyncio.timeout(540):
                    await capture_rows(peer, owned, provider, wpf, project, scratch, evidence, env, report)
                require(not peer.late_replies, "reference emitted an uncorrelated late reply")
            finally:
                try:
                    await smoke.close_peer(process, owned, report["cleanup"])
                finally:
                    if sampler is not None:
                        sampler.cancel()
                        await asyncio.gather(sampler, return_exceptions=True)
    except (AssertionError, OSError, RuntimeError, TypeError, ValueError, KeyError) as error:
        report["issues"].append(str(error) or type(error).__name__)
        if isinstance(error, smoke.InputReleaseUnconfirmed):
            raise
    finally:
        if peer is not None:
            install.save(evidence / "reference-frames.json", peer.frames)
        if not clean_peer(report["cleanup"]):
            report["issues"].append("reference did not naturally reach MCP EOF and empty owned process inventory")
        if peer is not None and not any(same_path(row["executable"], bridge) for row in report["cleanup"].get("observed", [])):
            report["issues"].append("released bridge was not observed in the original stdio peer's process family")
        report["status"] = "UNPROVEN" if report["issues"] else "OBSERVED"
        install.save(evidence / "reference-observations.json", report)
    return report


def clean_peer(cleanup):
    return (cleanup.get("exitCode") == 0 and cleanup.get("stdoutTail") == "" and
            cleanup.get("lookalike_scan", {}).get("performed") is True and
            all(cleanup.get(key) == 0 for key in ("remaining", "forced_terminations", "unowned_suspects")))


class Wire:
    def __init__(self, path):
        self.sent, self.received = {}, {}
        initializes = []
        frames = load(path)
        for index, frame in enumerate(frames):
            require(isinstance(frame.get("text"), str), "expected original stdio bytes")
            direction, message = wire_message(frame)
            if type(key := message.get("id")) is not int:
                continue
            if direction == "sent" and "method" in message:
                if message["method"] == "initialize":
                    initializes.append(key)
                index_by_id = self.sent
            elif direction == "received" and "method" not in message:
                index_by_id = self.received
            else:
                continue
            require(message.get("jsonrpc") == "2.0" and key not in index_by_id, "duplicate or invalid original MCP frame")
            index_by_id[key] = index, message
        require(len(initializes) == 1 and self.sent.keys() == self.received.keys(), "missing or foreign MCP connection")
        from .native_expression_receipt import transactions

        transactions(frames, single_session=True)
        key, = initializes
        require(self.sent[key][0] < self.received[key][0] and
                self.received[key][1]["result"]["protocolVersion"] == smoke.PROTOCOL, "invalid original initialization")

    def take(self, key, tool, args):
        require(type(key) is int, f"{tool}: missing exact request ID")
        start, request = self.sent[key]
        stop, reply = self.received[key]
        require(start < stop and request["method"] == "tools/call" and
                same_json(request["params"], {"name": tool, "arguments": args}), f"{tool}: foreign request or result-only evidence")
        raw = reply.get("result")
        require(isinstance(raw, dict), f"{tool}: expected an original MCP result object")
        data, envelope = tool_envelope(raw)
        require("error" not in reply and raw.get("isError") is not True and envelope.get("error") is None and data,
                f"{tool}: expected ordinary MCP data")
        return data, (start, stop)


def terminal_result(wire, row, run_id, admitted_at, wait_ms):
    waits = row["waitRequests"]
    require(isinstance(waits, list) and 1 <= len(waits) <= actions.MAX_WAITS, "missing or excessive waits")
    previous = admitted_at
    for index, key in enumerate(waits):
        waited, waiting = wire.take(key, actions.WAIT, {"run_id": run_id, "timeout_ms": wait_ms})
        require(previous < waiting[0] < waiting[1] and actions.wait_finished(waited, run_id) == (index == len(waits) - 1),
                "out-of-order or incomplete wait history")
        previous = waiting[1]
    result, read_at = wire.take(row["resultRequest"], smoke.RESULT, {"run_id": run_id})
    require(previous < read_at[0] and result.get("run_id") == run_id and result.get("final") is True
            and waited["result"]["status"] == result["status"], "uncorrelated terminal result")
    return result, [*waits, row["resultRequest"]]


def replay(wire, row, plan, project, route, *, wait_ms=30_000):
    validation, execution = row["validationRequest"], row["runRequest"]
    name = plan["name"]
    require(row.get("plan", f"{name}.json") == f"{name}.json" and row.get("route", ROUTES[route]) == ROUTES[route],
            f"{name}: foreign plan or route")
    args = {"plan_path": str(project / f"{name}.json")} if route == "file" else {"plan": plan}
    admitted, checked = wire.take(validation, smoke.VALIDATE, args)
    result, started = wire.take(execution, ROUTES[route], args)
    require(checked[1] < started[0], f"{name}: action did not follow its own validation")
    source = smoke.plan_source(project / f"{name}.json", "json") if route == "file" else None
    locators = {"validationRequest": validation, "runRequest": execution, "resultRequestIds": []}
    if admitted.get("can_run") is False:
        require(route == "file" and admitted.get("run_id") is None and result.get("run_id") is None and
                admitted.get("plan_source") == result.get("plan_source") == source and
                admitted.get("run_created") is not True and result.get("run_created") is not True and
                admitted.get("status") == result.get("status"), f"{name}: refusal admitted a run or lost its source")
        require(result.get("status") == row["status"], f"{name}: original refusal disagrees with observation")
        return admitted, result, locators
    actions.check_admission(admitted, source, plan, name)
    run_id = result.get("run_id")
    if name == actions.CLEANUP_CONTROL and result.get("status") == "BLOCKED":
        actions.check_admission(result["validation"], source, plan, name)
        require(run_id is None and result.get("run_created") is not True and not row.get("resultRequest") and
                row.get("status") == "BLOCKED", "follow-up admitted another run despite its cleanup-contract refusal")
        return admitted, result, locators
    if route != "direct":
        require(run_id and run_id == row["runId"] and result.get("status") == "RUNNING" and result.get("final") is False,
                f"{name}: execution did not admit its own durable run")
        if route == "file":
            actions.check_admission(result["validation"], source, plan, name)
        result, locators["resultRequestIds"] = terminal_result(wire, row, run_id, started[1], wait_ms)
    require(row.get("runId") == result.get("run_id") and row["status"] == result.get("status"), f"{name}: foreign terminal run")
    return admitted, result, locators


def original_peer(root, report, *, reference):
    host = report["host"]
    cleanup = report["cleanup"]
    require(clean_peer(cleanup) and host in cleanup["observed"] and host["role"] == "server" and
            host["pid"] > 0 and host["create_time"] > 0, "unproven live peer or cleanup")
    project = PureWindowsPath(report["command"][-1])
    entry = PureWindowsPath(report["command"][0])
    require(entry == PureWindowsPath(host["executable"]) and project.is_absolute(), "peer command did not start its pinned image")
    if reference:
        identity = report["referenceIdentity"] = load(root / "reference-identity.json")
        require(identity["referenceReleaseCommit"] == RELEASE and identity["referenceVersion"] == "0.23.17" and
                identity["wheel"]["sha256"] == identity["installation"]["sha256"] == DIGEST and
                identity["installation"]["version"] == "0.23.17" and
                identity["catalogSha256"] == install.sha256(REFERENCE / "catalog.json") and
                PureWindowsPath(identity["entry"]["path"]) == entry and report["command"][1:] == ["--project", str(project)] and
                identity["bridge"]["path"] == report["referenceBridge"],
                "frozen wheel, released provider, or launch identity differs")
    else:
        require(report["command"][1:] == ["--legacy-compat", "--project", str(project)], "native peer used another launch route")
    return host["pid"], host["create_time"], project


def fixture_launch(wire, report, project, group, request_limit):
    key = report["fixtures"][group]["launchRequest"]
    _, request = wire.sent[key]
    args = request["params"]["arguments"]
    program = PureWindowsPath(args["program"])
    expected_name = "WpfSmokeApp.dll" if group == "held-drag" else "ProviderAttachFixture.dll"
    location_key = "wpf" if group == "held-drag" else "provider"
    if identity := report.get("referenceIdentity"):
        require(program == PureWindowsPath(identity["fixtures"][location_key]["path"]), "reference launched another prepared fixture")
    require(key < request_limit and program.is_absolute() and program.name == expected_name and
            PureWindowsPath(args["cwd"]) == program.parent and args["pre_build"] is args["stop_at_entry"] is args["stealth_mode"] is False,
            "fixture launch used another program or launch mode")
    env = args["env"]
    if group == "held-drag":
        require(env == {"WPF_SMOKE_MUTABLE_FILE": str(project / "wpf-cue-order.txt")}, "held fixture used another receiver file")
    else:
        profile = next(profile for name, profile, _ in actions.receiver_groups() if name == group)
        expected = {**profile, "NATIVE_DISCOVERY_ORACLE_DIR": str(project.parent / group)}
        if profile is actions.GRID_PROFILE:
            token = env[actions.NONCE]
            require(len(token) == 32 and all(char in "0123456789abcdef" for char in token), "Grid launch lacks its receiver nonce")
            expected[actions.NONCE] = token
        require(env == expected, "profile launch used another receiver directory")
    started, _ = wire.take(key, "start_debug", args)
    require(started.get("success") is True, "original start_debug did not admit its fixture")
    return program


def ui_bracket(root, name, locators, report, *, group):
    before, after = (load(root / f"{name}-{phase}.json") for phase in BEFORE_AFTER)
    old_foreign, new_foreign = (load(root / f"{name}-{phase}-decoy.json") for phase in BEFORE_AFTER)
    original, later = old_foreign["observation"], new_foreign["observation"]
    desktop = load(root / f"{name}-desktop.json")
    require(actions.exited_cleanly(report["decoyCleanup"]), "original decoy did not retire")
    if "referenceBridge" in report:
        require(any(PureWindowsPath(row["executable"]) == PureWindowsPath(report["referenceBridge"])
                    for row in report["cleanup"]["observed"]), "released provider was not in the original peer family")
    ownership = report["fixtures"][group] if group != "baseline" else report["rows"][name]["fixture"]
    held = group == "held-drag"
    if held:
        bound = before["receiver"]
        require(bound == after["receiver"] and before["birth"] == after["birth"] == ownership["birth"] and
                after["released"] is True, f"{name}: wrong held WPF receiver or pressed mouse button")
    else:
        old, new = before["observation"], after["observation"]
        if "pointer" in old:
            pid, birth, hwnd = (old["pointer"][key] for key in ("pid", "processStartTicks", "hwnd"))
            delta(old["pointer"], new["pointer"])
        else:
            pid, birth, hwnd = actions.incarnation(actions.state(old, required=("main",)))
            require((pid, birth, hwnd) == actions.incarnation(actions.state(new, required=("main",))) and
                    new["seq"] > old["seq"], f"{name}: stale or foreign original receiver")
        require((pid, birth, hwnd) == (ownership["pid"], ownership["birthTicks"], ownership["hwnd"]),
                f"{name}: original receiver differs from installed fixture")
        bound = {"pid": pid, "windows": {"main": {"hwnd": hwnd}}}
    require(bound["pid"] == ownership["pid"] and str(bound["windows"]["main"]["hwnd"]) == str(ownership["hwnd"]) and
            any(row["pid"] == ownership["pid"] and row["role"] == "debuggee" and
                abs(row["create_time"] - (ownership["birth"] if held else int(ownership["birthTicks"]) / 10_000_000 - 62_135_596_800)) < 1
                for row in report["cleanup"]["observed"]), f"{name}: fixture not observed in the original peer family")
    actions.unchanged_decoy((original["seq"], original), (later["seq"], later), bound)
    require(desktop["heldKeys"] == [] and desktop["monotonicNs"] > new_foreign["monotonicNs"] > old_foreign["monotonicNs"],
            f"{name}: missing independent physical release after the receiver bracket")
    if group == "baseline":
        require(locators["runRequest"] < old_foreign["nextRequest"] <= new_foreign["nextRequest"] <= locators["resultRequestIds"][-1],
                f"{name}: witnesses do not bracket the running baseline")
        retired = load(root / f"{name}-cleanup-decoy.json")
        require(retired["monotonicNs"] > desktop["monotonicNs"] and retired["nextRequest"] > locators["resultRequestIds"][-1],
                f"{name}: the teardown witness did not follow the original result")
        final_foreign = retired["observation"]
        actions.unchanged_decoy((later["seq"], later), (final_foreign["seq"], final_foreign), bound, after_retirement=True)
    else:
        last = max(locators["resultRequestIds"] or [locators["runRequest"]])
        require(old_foreign["nextRequest"] == locators["validationRequest"] and new_foreign["nextRequest"] > last and
                old_foreign["nextRequest"] <= desktop["nextRequest"] == new_foreign["nextRequest"],
                f"{name}: witness samples do not enclose the exact run")
    require(before["monotonicNs"] <= old_foreign["monotonicNs"] < after["monotonicNs"] <= new_foreign["monotonicNs"],
            f"{name}: fixture and foreign samples are not ordered")
    if held:
        stamps = after["heldSamplesNs"]
        require(before["nextRequest"] == old_foreign["nextRequest"] and after["nextRequest"] == new_foreign["nextRequest"]
                and all(old_foreign["monotonicNs"] < stamp < after["monotonicNs"] for stamp in stamps)
                and all(a < b for a, b in zip(stamps, stamps[1:])), f"{name}: unbound mouse custody samples")
    return before, after, (ownership["pid"], ownership.get("birthTicks", ownership.get("birth")))


def v1_steps(result):
    invoke, assertion = result["completed_steps"]
    require(result["status"] == "PASS" and result["failed_assertions"] == [] and result["cleanup"]["status"] == "PASS" and
            [tuple(row[key] for key in ("phase", "name", "status")) for row in (invoke, assertion)] ==
            [("action", "ui.invoke", "PASS"), ("assertion", "ui.text.assert", "PASS")] and
            invoke["result"]["invoked"] is True and assertion["result"]["matched"] is True and
            "Pointer target" in assertion["result"]["text"], "v1 mixed action/assertion did not read the original button")
    return invoke["result"], assertion["result"]["text"]


def transition(result, cell, *, reference, cleanup="PASS"):
    case, = result["cases"]
    observed, = case["transitions"]
    records = observed["actions"]
    require(case["id"] == observed["id"] == cell.name and len(records) == int(cell.action is not None) and
            result["cleanup"]["status"] == cleanup and set(observed["probes"]) == set(BEFORE_AFTER),
            f"{cell.name}: foreign case/transition, occurrence count or cleanup")
    action = records[0] if records else {}
    if action:
        require((reference and "kind" not in action or action.get("kind") == cell.action["kind"]) and
                action.get("outcome_unknown") is not True and
                (action["status"] != "BLOCKED" or bool(action.get("reason")) or action.get("result", {}).get("reason")),
                f"{cell.name}: action report does not disclose a known result or refusal")
    return case, observed, action


def observed_probes(observed):
    answer = {}
    for phase in BEFORE_AFTER:
        answer[phase] = []
        for row in observed["probes"][phase]:
            value = row.get("value")
            if row["kind"] == "oracle_pack":
                value = (row.get("classification"), [(item["id"], item["kind"], item["status"], item.get("value"))
                                                       for item in value["sources"]])
            elif row["kind"] == "ui.grid.viewport" and isinstance(value, dict):
                value = ({key: value.get(key) for key in ("row_count", "first_visible_index", "last_visible_index")},
                         {key: row.get("comparison", {}).get(key) for key in (
                             "viewport_moved", "direction", "before_order", "after_order", "row_count_preserved",
                             "selected_payload_preserved", "identity_order_preserved")})
            elif row["kind"] == "ui.grid" and isinstance(value, list):
                value = [(item["index"], item["cells"]["Name"], item["cells"]["Note"]) for item in value]
            elif row["kind"] == "app_diagnostics":
                value = value.get("status") if isinstance(value, dict) else None
            answer[phase].append((row["kind"], row["name"], row["path"], row["status"], value))
    return answer


def reference_click(name, action, before, after):
    old, new = before["pointer"], after["pointer"]
    packets = actions.button_packets(old, new)
    require(action["status"] == "PASS" and action["result"]["clicked"] is True and action["result"]["method"] == "Click" and
            new["nonInvokeClicks"] == old["nonInvokeClicks"] + 1 and
            new["buttonClicks"] == old["buttonClicks"] and old["independentChildClicks"] == new["independentChildClicks"] and
            [p["kind"] for p in packets] == ["left-down", "left-up"] and
            all(p["mapped"] and p["left"] is pressed and p["right"] is False and
                actions.position(p) == old["nonInvokePoint"] for p, pressed in zip(packets, (True, False), strict=True)),
            f"{name}: released physical route did not click the exact original non-Invoke receiver")


def check_original_range(result, indices, names):
    require(result["confirmed_selection"] is True and result["selected_range"] == {"start": indices[0], "end": indices[-1]}
            and sorted(result["selected_identities"]) == names == sorted(result["observed_selected_identities"])
            and sorted((row["row_index"], row["name"]) for row in result["selected_rows"]) == list(zip(indices, names, strict=True))
            and all(row["selected"] is True for row in result["selected_rows"])
            and ("selected_count" not in result or result["selected_count"] == len(indices)),
            "released range does not identify exactly the selected rows")


def require_original_hold(samples, old, waypoint, movement, *, reference):
    points = {(packet["screenX"], packet["screenY"]) for packet in movement if packet["kind"] == "move" and packet["left"]}

    def captured(pointer):
        x, y = pointer["cursor"]["x"], pointer["cursor"]["y"]
        return ((x, y) in points and y == waypoint["y"] and abs(x - waypoint["x"]) <= (1 if reference else 0)
                and all(pointer[key] == old[key] for key in ("pid", "processStartTicks", "hwnd"))
                and pointer["drag"]["captured"] is True and pointer["drag"]["drops"] == old["drag"]["drops"])

    stamps = [sample["monotonicNs"] for sample in samples]
    require((waypoint["x"], waypoint["y"]) in points and len(stamps) > 1 and stamps[-1] - stamps[0] >= 350_000_000
            and all(a < b for a, b in zip(stamps, stamps[1:]))
            and all(captured(sample["observation"]["pointer"]) for sample in samples),
            "shaped drag lacked an independently sustained original hold")


def verify_effect(root, cell, observed, action, before, after, *, reference, group):
    name = cell.name
    if group == "held-drag":
        if not reference:
            actions.check_cue_effect(name, action, observed["probes"], before["file"], after["file"], after["heldSamplesNs"])
        elif name == "held-grid-select-source":
            require(before["file"] == after["file"] and action["result"]["confirmed_selection"] is True,
                    "released held source was not selected exactly")
        elif name == "drag-escape-no-reorder":
            actions.require_cancelled_selection(observed["probes"])
            require(after["heldSamplesNs"] and before["file"] == after["file"] and action["no_op"]["reason"] == "cancelled" and
                    action["cleanup"]["pointer_cleanup"]["left_button_released"] is True and
                    observed["probes"]["after"][0]["comparison"]["identity_order_preserved"] is True,
                    "released Escape did not prove a hold without a reorder")
        else:
            expected = list(actions.CUE_NAMES)
            expected.remove(actions.CUE_SOURCE)
            expected.insert(expected.index(actions.CUE_TARGET) + 1, actions.CUE_SOURCE)
            receipt = (f"drag-reorder={actions.CUE_SOURCE}->{actions.CUE_TARGET};selected={actions.CUE_SOURCE};order="
                       + ">".join(expected))
            require(after["heldSamplesNs"] and before["file"] != after["file"] == receipt and
                    action["selected_payload"]["preserved"] is True and
                    action["cleanup"]["pointer_cleanup"]["left_button_released"] is True,
                    "released held drag did not prove the exact selected reorder")
        return
    old, new = before["observation"], after["observation"]
    nonce = old["virtualGrid"]["gestures"]["nonce"] if "virtualGrid" in old else None
    if reference and name in ("click-noninvoke-ordinary", "click-noninvoke-inherited") and action["status"] == "PASS":
        reference_click(name, action, old, new)
    elif reference and cell.effect == "hover":
        first, last = old["pointer"], new["pointer"]
        packets = delta(first, last)
        point, report = first["buttonPoint"], action["result"]
        require(action["status"] == "PASS" and report["targetProcessId"] == first["pid"] and
                str(report["targetRootHwnd"]) == first["hwnd"] == first["foregroundHwnd"] == last["foregroundHwnd"] and
                report["requestedPoint"] == report["actualPointer"] == last["cursor"] == point != first["cursor"] and
                report["underPointer"] is report["hovered"] is report["foregroundVerified"] is report["focusUnchanged"] is True and
                report["click"] is False and report["pointerMutationState"] == "moved" and last["mouseOverTarget"] is True and
                all(first[key] == last[key] for key in ("focus", "buttonClicks", "nonInvokeClicks", "independentChildClicks")) and
                len(packets) == 1 and packets[0]["kind"] == "move" and packets[0]["mapped"] is True and
                packets[0]["left"] is packets[0]["right"] is False and actions.position(packets[0]) == point,
                f"{name}: released hover did not move to the original target without another effect")
    elif reference and cell.effect == "replacement":
        text = action["result"]
        require(action["verified"] is True and text["status"] == "PASS" and text["text"] == action["text"],
                "released replacement did not confirm the requested editor content")
        actions.check_effect(cell, {**action, "actual": text["text"]}, old, new, nonce)
    elif reference and cell.effect == "grid-set":
        first, last = actions.grid(old), actions.grid(new)
        selection = action["result"]
        names = sorted(f"Virtual row {index}" for index in cell.expected)
        require(action["status"] == selection["status"] == "PASS" and
                first["gridInstance"] == last["gridInstance"] and first["rowCount"] == last["rowCount"] and
                first["visibleIndices"] == last["visibleIndices"] and sorted(last["selectedRowNames"]) == names and
                sorted(selection["selected_indices"]) == cell.expected,
                f"{name}: released Grid selection does not match the original receiver")
        if cell.expected == list(range(cell.expected[0], cell.expected[-1] + 1)):
            check_original_range(selection, cell.expected, names)
        else:
            require(selection["selected_count"] == len(names), "released selection count differs from the original receiver")
        if "row_identities" in cell.action:
            require(selection["confirmed_selection"] is True and sorted(selection["observed_selected_identities"]) == names,
                    f"{name}: released Grid did not confirm the requested identities")
    elif reference and cell.effect in {"straight-drag", "shaped-drag"}:
        pointer_before, pointer_after = old["pointer"], new["pointer"]
        packets = delta(pointer_before, pointer_after)
        edges = [packet for packet in packets if packet["kind"] in ("left-down", "left-up")]
        start, end = (pointer_before["drag"][key] for key in ("start", "end"))
        require([packet["kind"] for packet in edges] == ["left-down", "left-up"] and
                all(packet["signature"] == actions.SIGNATURE for packet in edges) and
                [actions.position(packet) for packet in edges] == [start, end] and
                pointer_after["drag"]["drops"] == pointer_before["drag"]["drops"] + 1 and not pointer_after["drag"]["captured"] and
                action["route_evidence"]["final_pointer"] == end, f"{name}: frozen receiver did not record one signed original drop")
    else:
        actions.check_effect(cell, action, old, new, nonce)
    if name == "drag-shaped-hold":
        witnessed = load(root / f"{name}-held.json")
        packets = delta(old["pointer"], new["pointer"])
        down, up = [packet for packet in packets if packet["kind"] in ("left-down", "left-up")]
        require_original_hold(witnessed, old["pointer"], cell.expected,
                              [p for p in packets if down["seq"] < p["seq"] < up["seq"]], reference=reference)
    if not reference:
        actions.check_probe_values(cell, observed, old, new)


def cleanup_refusal(result, cell, *, reference):
    _, observed, action = transition(result, cell, reference=reference, cleanup="FAIL")
    evidence = result["cleanup"]
    require(action["status"] == observed["status"] == "PASS" and result["status"] != "PASS" and
            evidence["attempted"] == ["isolated_profile.teardown:isolated", "isolated_profile.teardown:auto"] and
            evidence["isolated_profiles_torn_down"] == 0 and len(evidence["failures"]) == 2,
            "retained cleanup did not report both refusals after real noop")
    for item in evidence["failures"]:
        require(item["kind"] == "isolated_profile.teardown" and item["result"]["status"] == "BLOCKED" and
                item["reason"] == item["result"]["reason"] and bool(item["reason"]), "untyped teardown failure")
        if reference:
            require(item["reason"] == "service adapter not available" and
                    item["result"]["requested"] == {"adapter": "isolated_profile.teardown"}, "wrong frozen teardown refusal")
    return [(item["result"]["status"], item["reason"]) for item in evidence["failures"]]


def plans_for(project):
    groups = {name: ("headless", headless_plan(name, operands, route, project), route,
                     actions.Cell(name, operands)) for name, operands, route in WAIT_ROWS}
    for group, _, cells in actions.receiver_groups():
        groups.update((cell.name, (group, cell.plan(), cell.route, cell)) for cell in cells)
    groups.update((cell.name, ("held-drag", cell.plan(), cell.route, cell)) for cell in actions.held_cells())
    groups[V1] = "pointer", actions.v1_invoke_plan(), "file", actions.Cell(V1, {"kind": "ui.invoke"}, "invoke")
    groups[actions.RELAUNCH] = "relaunch", None, "file", None
    groups.update((name, ("drag", None, None, None)) for name in DRAG)
    groups[BASELINE] = "baseline", None, "file", actions.Cell(BASELINE, {"kind": "ui.invoke", "selector": actions.BUTTON}, "invoke")
    for name, plan in actions.cleanup_profile_plans().items():
        groups[name] = "cleanup", plan, "file", actions.Cell(name, actions.NOOP)
    return groups


def dynamic_plan(root, name, project, report, wire):
    if name == actions.RELAUNCH:
        limit = report["rows"][name]["validationRequest"]
        first = fixture_launch(wire, report, project, "pointer", limit)
        second = fixture_launch(wire, report, project, "held-drag", limit)
        return actions.relaunch_plan(first, second, project.parent / name), "file", None
    if name in DRAG:
        cell = actions.drag_cells(load(root / "drag-geometry.json")["observation"])[DRAG.index(name)]
        return cell.plan(), cell.route, cell
    launch = load(root / f"{name}.json")["baseline"]["steps"][0]["launch"]
    request = report["fixtures"]["pointer"]["launchRequest"]
    require(PureWindowsPath(launch["program"]).name == "ProviderAttachFixture.dll" and
            PureWindowsPath(launch["cwd"]) == PureWindowsPath(launch["program"]).parent and
            launch["pre_build"] is launch["stop_at_entry"] is False and launch["env"] == {
                **actions.POINTER, "NATIVE_DISCOVERY_ORACLE_DIR": str(project.parent / "baseline")},
            "baseline plan binds another fixture launch")
    wire.take(request, "start_debug", {**launch, "stealth_mode": False,
              "env": {**actions.POINTER, "NATIVE_DISCOVERY_ORACLE_DIR": str(project.parent / "pointer")}})
    return baseline_plan(launch, project)[0], "file", actions.Cell(name, {"kind": "ui.invoke", "selector": actions.BUTTON}, "invoke")


def headless_effect(result, cell, observed, action):
    kind = cell.action["kind"]
    require(result["status"] == "PASS" and observed["status"] == action["status"] == "PASS" and
            action["route"] == ("wait" if kind == "wait" else "noop"), f"{cell.name}: wrong ordinary wait/noop")
    require([observed["probes"][phase][0]["value"] for phase in BEFORE_AFTER] == ["unchanged"] * 2,
            f"{cell.name}: original file probe did not observe the unchanged sentinel")
    if cell.name.startswith("wait-positive"):
        require(action["duration_ms"] >= 50, f"{cell.name}: wait reported no occupied interval")


TARGET_REQUIREMENTS = frozenset({
    "ensure-background", "focus-original", "left-verified", "left-verified-observed-mismatch",
    "right-verified", "double-verified",
})
ROW_WINDOWS = frozenset({"grid-state-window", "grid-probe-row-window"})


def released_precondition(cell, action, before, after):
    target = action["target"]
    selector = cell.action["selector"]
    require(action["status"] == "BLOCKED" and action["reason"] == "target precondition failed"
            and same_json(action["requested"], {"visible": None}) and same_json(action["accepted"], {"visible": True})
            and action["selector"] == target["selector"] == selector and target["found"] is True
            and target["automationId"] == selector["automation_id"] and "visible" not in target
            and "isVisible" not in target and "postcondition" not in action and "click_result" not in action,
            f"{cell.name}: not the released missing visibility refusal")
    actions.check_effect(actions.Cell(cell.name, cell.action), action, before, after, None)



def compare_window(cell, observed, action, old_observed, old_action, before, after):
    first, last = actions.grid(before), actions.grid(after)
    visible = first["visibleIndices"]
    require(first == last and {1, 2} < set(visible), "wheel did not capture a wider unchanged viewport")
    if cell.name == "grid-state-window":
        require(old_action["rows"] == cell.action["rows"] and not any(old_observed["probes"].values())
                and sorted(row["cells"]["Name"] for row in old_action["result"]["selected_rows"])
                == sorted(last["selectedRowNames"]) == ["Virtual row 1", "Virtual row 2"],
                "wheel changed the requested Grid window or lost selected identities")
        snapshots = [(action["result"].get("snapshot", action["result"])["visible_rows"],
                      old_action["result"]["visible_rows"])]
    else:
        snapshots = []
        for phase in BEFORE_AFTER:
            (native,) = observed["probes"][phase]
            (released,) = old_observed["probes"][phase]
            require(all(native[key] == released[key] for key in ("name", "kind", "path", "status")),
                    "wheel Grid window probe changed")
            snapshots.append((native["value"], released["value"]))
    for current, former in snapshots:
        # The bridge also enumerates realized containers outside the WPF viewport.
        indices = [row["index"] for row in former]
        require(indices[:len(visible)] == visible and indices == list(range(len(indices)))
                and len(indices) <= first["rowCount"], "release lost or reordered visible Grid rows")
        original = actions.grid_window(former, indices)
        require(actions.grid_window(current, [1, 2]) == [item for item in original if 1 <= item[0] <= 2],
                "native Grid window does not match the requested subset of the wheel")


def compare_reveal(cell, observed, action, before, after):
    first, last = actions.grid(before), actions.grid(after)
    actions.check_effect(cell, action, before, after, None)
    (prior,) = observed["probes"]["before"]
    (probe,) = observed["probes"]["after"]
    movement = probe["comparison"]
    require(prior["status"] == "PASS" and probe["status"] == "BLOCKED"
            and all(row["kind"] == "ui.grid.viewport" and row["name"] == "viewport" for row in (prior, probe))
            and probe["reason"] == "selected row evidence unavailable"
            and action["result"]["resolved_row"]["index"] == 0 and action["result"]["realized"] is True
            and movement["viewport_moved"] is True and movement["direction"] == "up"
            and movement["row_count_preserved"] is True and movement["selected_payload_preserved"] is None
            and movement["selected_before"] == first["selectedRowNames"] == last["selectedRowNames"] == ["Virtual row 120"]
            and movement["selected_after"] == [] and 120 in first["visibleIndices"] and 120 not in last["visibleIndices"],
            "not the wheel's offscreen selection evidence gap")


def compare_drop_views(native, wheel, receipt):
    order = list(actions.CUE_NAMES)
    order.remove(actions.CUE_SOURCE)
    order.insert(order.index(actions.CUE_TARGET) + 1, actions.CUE_SOURCE)
    source = order.index(actions.CUE_SOURCE)
    first, last = wheel["value"]["first_visible_index"], wheel["value"]["last_visible_index"]
    require(f"edgeFirstVisible={first} edgeLastVisible={last} " in receipt,
            "released row window is not the receiver's realized edge range")
    for view, start in ((wheel, first), (native, first + 1)):
        value, delta = view["value"], view["comparison"]
        require(0 <= start < source <= last < len(order) and value["row_count"] == len(order)
                and value["first_visible_index"] == start and value["last_visible_index"] == last,
                "reported window does not contain the actual drop and selected row")
        expected = [{"index": index, "identity": order[index], "derived": False}
                    for index in range(start, last + 1)]
        require(same_json(value["visible_rows"], expected)
                and same_json(value["selected_rows"], [expected[source - start]])
                and delta["after_order"] == order[start:last + 1]
                and delta["direction"] == "down" and delta["viewport_moved"] is True
                and delta["row_count_preserved"] is True and delta["selected_payload_preserved"] is True,
                "row identity, movement or selection differs from the persisted reorder")
    require(all(same_json(native["comparison"].get(key), wheel["comparison"].get(key))
                for key in (native["comparison"].keys() | wheel["comparison"].keys()) - {"after_order"}),
            "viewport comparisons disagree beyond the realized leading row")


def compare_grid_cells(observed, original):
    for phase in BEFORE_AFTER:
        for current, previous in zip(observed["probes"][phase], original["probes"][phase], strict=True):
            require(all(current[key] == previous[key] for key in ("kind", "name", "path", "status")),
                    "Grid probe metadata differs")
            for row, old in zip(current["value"], previous["value"], strict=True):
                index = row["index"]
                actions.grid_window([row], [index])
                actions.grid_window([old], [index])
                if row["cells"]["Note"] == old["cells"]["Note"]:
                    continue
                require(row["cells"]["Note"] == "" and index % 3 == 0 and all(
                    item["row_index"] == index and item["automation_id"] == f"VirtualRow{index}"
                    and [cell["text"] for cell in item["cell_values"] if cell["column"] == "Note"]
                    == [item["cells"]["Note"]] for item in (row, old)),
                    "empty Note has no independent column and logical row evidence")


def compare_probes(cell, observed, original):
    current, previous = observed_probes(observed), observed_probes(original)
    if current == previous:
        return {"probeObservations": current}
    if all(probe["kind"] == "ui.grid" for side in (observed, original)
           for phase in BEFORE_AFTER for probe in side["probes"][phase]):
        compare_grid_cells(observed, original)
        return {"probeObservations": current, "referenceProbeObservations": previous,
                "cellProjection": "empty provider value versus original automation caption"}
    require(cell is not None and cell.action is not None and cell.action.get("kind") == "ui.drag"
            and cell.action.get("drop", {}).get("ensure_visible") is True
            and current["before"] == previous["before"] and current["after"][1:] == previous["after"][1:]
            and current["after"][0][:4] == previous["after"][0][:4],
            "ordinary UI/text/Grid/oracle probe observations differ")
    view, receipt = observed["probes"]["after"]
    other, _ = original["probes"]["after"]
    compare_drop_views(view, other, receipt["value"])
    return {"probeObservations": current, "referenceProbeObservations": previous,
            "viewportProjection": "displayed rows versus realized rows at the receiver edge"}


def paired_outcome(name, row):
    if row["status"] == "REFERENCE_LIMIT":
        return name == "click-noninvoke-inherited" and row.get("approvedMainDelta") == 472
    if name in TARGET_REQUIREMENTS:
        return (row["status"] == "CORRECTED" and row.get("correction") == "observed-target-state"
                and row.get("candidateStatus") == ("FAIL" if name == "left-verified-observed-mismatch" else "PASS")
                and row.get("referenceStatus") == row.get("referenceActionStatus") == "BLOCKED"
                and row.get("candidateActionStatus") == row["candidateStatus"])
    if name in ROW_WINDOWS or name == "grid-ensure-visible-provider":
        window = name in ROW_WINDOWS
        return (row["status"] == "CORRECTED"
                and row.get("correction") == ("requested-row-window" if window else "retained-offscreen-selection")
                and row.get("referenceStatus") == ("PASS" if window else "BLOCKED")
                and row.get("candidateStatus") == row.get("candidateActionStatus") == row.get("referenceActionStatus") == "PASS")
    return row["status"] == "MATCH"


def compare_row(name, candidate, released, root_candidates, root_reference):
    left, right = candidate["result"], released["result"]
    group, cell = candidate["group"], candidate["cell"]
    if group == "headless" and name.startswith("wait-refuses-"):
        for peer, root, reference in ((candidate, root_candidates, False), (released, root_reference, True)):
            require(peer["validation"]["can_run"] is True and
                    load(root / "sentinel-before.json") == load(root / "sentinel-after.json") == {"marker": "unchanged"},
                    "wait did not pass validation or changed its independent file witness")
            result = peer["result"]
            if name == "wait-refuses-ceiling":
                case, = result["cases"]
                expired, = case["transitions"]
                require(case["id"] == expired["id"] == name and result["status"] == case["status"] == expired["status"] == "IMPASSE" and
                        expired["reason"] == "elapsed time budget exhausted" and expired["actions"] == [] and
                        result["action_count"] == 0 and result["cleanup"]["status"] == "PASS",
                        "ceiling wait did not reach the bounded transition timeout without an action result")
            else:
                case, refused, action = transition(result, cell, reference=reference)
                require(result["status"] == case["status"] == refused["status"] == action["status"] == "BLOCKED" and
                        action["reason"] == "invalid wait duration" and same_json(action["requested"]["idle_ms"], cell.action["idle_ms"]),
                        "wait did not give the typed refusal in its admitted action")
        if name == "wait-refuses-ceiling":
            return "MATCH", {"effect": "Both admitted waits reached their one-second plan budget without a completed action.",
                             "candidateStatus": "IMPASSE", "referenceStatus": "IMPASSE"}
        return "MATCH", {"effect": "Both admitted runs refused the invalid wait in the action phase.",
                         "candidateStatus": "BLOCKED", "referenceStatus": "BLOCKED"}
    if name == actions.CLEANUP_PROFILE_CASE:
        actions.check_profile_refusal(left, left["run_id"])
        candidate_reasons = cleanup_refusal(left, cell, reference=False)
        reference_reasons = cleanup_refusal(right, cell, reference=True)
        require(left["status"] == right["status"] == "FAIL", "cleanup refusal terminal statuses differ")
        return "MATCH", {"effect": "Both unavailable teardown adapters refused without a teardown.",
                         "candidateRefusals": candidate_reasons, "referenceRefusals": reference_reasons}
    if name == actions.CLEANUP_CONTROL:
        require(left["status"] == right["status"] == "BLOCKED" and left["contaminated"] is right["contaminated"] is True and
                left["reason"] in {"runtime smoke cleanup is unconfirmed", "runtime smoke cleanup contract required"} and
                right["reason"] == "runtime smoke cleanup contract required" and
                right["cleanup_contract"]["required"] is True and right["cleanup_contract"]["status"] == "REQUIRED",
                "following noop was not refused for retained unconfirmed cleanup on both peers")
        return "MATCH", {"effect": "Both peers retained the cleanup barrier and refused the following noop without a new run.",
                         "candidateStatus": "BLOCKED", "referenceStatus": "BLOCKED",
                         "candidateReason": left["reason"], "referenceReason": right["reason"]}
    if group == "relaunch":
        for original in (left, right):
            actions.check_relaunch(original)
        return "MATCH", {"effect": "Both clients checked text in two distinct applications in one plan.",
                         "candidateStatus": left["status"], "referenceStatus": right["status"]}
    if name == V1:
        new_action, new_text = v1_steps(left)
        old_action, old_text = v1_steps(right)
        require(new_text == old_text, "retained v1 assertion observed different text")
        for entry, action, root, reference in ((candidate, new_action, root_candidates, False),
                                                (released, old_action, root_reference, True)):
            actions.check_effect(cell, action, *(item["observation"] for item in entry["bracket"]), None)
        return "MATCH", {"effect": "One Invoke on each original fixture and the same asserted text."}
    if group not in {"headless", "baseline"}:
        actions.check_result(cell, left, left.get("run_id"))
    case, observed, action = transition(left, cell, reference=False)
    old_case, old_observed, old_action = transition(right, cell, reference=True)
    status = {"candidateStatus": left["status"], "referenceStatus": right["status"],
              "candidateActionStatus": action.get("status"), "referenceActionStatus": old_action.get("status")}
    if name in TARGET_REQUIREMENTS or name in ROW_WINDOWS or name == "grid-ensure-visible-provider":
        before, after = (row["observation"] for row in released["bracket"])
        verify_effect(root_candidates, cell, observed, action, *candidate["bracket"], reference=False, group=group)
        expected = "PASS" if name in ROW_WINDOWS else "BLOCKED"
        require(right["status"] == old_case["status"] == old_observed["status"] == expected
                and old_action["status"] == ("BLOCKED" if name in TARGET_REQUIREMENTS else "PASS")
                and not right["cleanup"]["failures"], f"unexpected released disposition: {status}")
        if cell.classification:
            require(old_action["input_policy"] == actions.PROTECTED and old_action["operator_isolated"] is True
                    and old_action["physical_fallback_attempted"] is False
                    and old_action["input_classification"] == cell.classification,
                    "released protected route changed input policy")
        if name in TARGET_REQUIREMENTS:
            require(not any(old_observed["probes"].values()), "unexpected probe on refused target")
            released_precondition(cell, old_action, before, after)
            actions.check_target_evidence(cell, action)
            correction = "observed-target-state"
        elif name in ROW_WINDOWS:
            compare_window(cell, observed, action, old_observed, old_action, before, after)
            correction = "requested-row-window"
        else:
            compare_reveal(cell, old_observed, old_action, before, after)
            correction = "retained-offscreen-selection"
        return "CORRECTED", {**status, "correction": correction, "effect": cell.effect,
                             "probeObservations": observed_probes(observed),
                             "referenceProbeObservations": observed_probes(old_observed)}
    if name == "grid-set-duplicate-identity":
        require(action["reason"] == old_action["reason"] == "grid identity selection contains duplicate identities",
                "duplicate selection did not give the typed row identity refusal")
    if name == "click-noninvoke-inherited":
        require(left["status"] == case["status"] == observed["status"] == action["status"] == "BLOCKED" and
                right["status"] == old_case["status"] == old_observed["status"] == old_action["status"] == "PASS" and
                old_action["input_policy"] == actions.PROTECTED and old_action["input_classification"] == "APP_DISPATCH_SAFE",
                "not the frozen protected click drift closed by #472")
        verify_effect(root_candidates, cell, observed, action, *candidate["bracket"], reference=False, group=group)
        verify_effect(root_reference, cell, old_observed, old_action, *released["bracket"], reference=True, group=group)
        return "REFERENCE_LIMIT", {**status, "approvedMainDelta": 472,
                                   "reason": "Released bridge physically clicked the original control despite plan protection; the native peer refused without input."}
    require(left["status"] == right["status"] == cell.status and case["status"] == old_case["status"] == cell.status and
            observed["status"] == old_observed["status"] == cell.status and action.get("status") == old_action.get("status") and
            (not action or action["status"] == cell.action_status), f"terminal action/transition statuses differ: {status}")
    if cell.classification:
        policy = {"input_policy": actions.PROTECTED, "input_classification": cell.classification,
                  "operator_isolated": True, "physical_fallback_attempted": False}
        for record in (action, old_action):
            require(all(record.get(key) == value for key, value in policy.items()), "protected input policy evidence differs")
        if cell.classification == "REQUIRES_GLOBAL_INPUT":
            require(old_action["reason"] == "global input prohibited by no_global_input policy" and
                    old_action["requested"]["action"] == cell.action["kind"], "not the inherited protected refusal")
    probes = compare_probes(cell, observed, old_observed)
    if group == "headless":
        headless_effect(left, cell, observed, action)
        headless_effect(right, cell, old_observed, old_action)
        for root in (root_candidates, root_reference):
            require(load(root / "sentinel-before.json") == load(root / "sentinel-after.json") == {"marker": "unchanged"},
                    "original headless sentinel changed")
    else:
        for entry, observed_row, action_row, root, reference in (
                (candidate, observed, action, root_candidates, False), (released, old_observed, old_action, root_reference, True)):
            verify_effect(root, cell, observed_row, action_row, *entry["bracket"], reference=reference, group=group)
        if name == BASELINE:
            for result in (left, right):
                launch, = result["baseline"]["steps"]
                cleanup = result["cleanup"]
                require(launch["id"] == "new-fixture" and launch["kind"] == "isolated_profile.launch" and launch["status"] == "PASS" and
                        cleanup["attempted"] == ["ui.disconnect", "debug.stop:graceful", "process.registry.assert_empty"] and
                        cleanup["debug_stop"]["status"] == "PASS" and cleanup["process_registry_after"] == 0,
                        "baseline action did not confirm ordered owned session cleanup")
    return "MATCH", {**status, "effect": cell.effect, **probes}


def require_relaunch_idle(wire, row, locators):
    key = row["idleRequest"]
    _, sampled = wire.take(key, smoke.STATE, {})
    previous, _ = wire.received[locators["resultRequestIds"][-1]]
    _, envelope = tool_envelope(wire.received[key][1]["result"])
    state = envelope.get("state")
    event = state.get("event") if isinstance(state, dict) else state
    require(previous < sampled[0] and event == "idle", "relaunch did not finish in an observed idle debugger")
    locators["idleRequest"] = key


def _replay_peer(root, label, rows):
    reference = label == "reference"
    prefix = "reference" if reference else "actions"
    report = load(root / f"{prefix}-observations.json")
    pid, birth, project = original_peer(root, report, reference=reference)
    wire = Wire(root / f"{prefix}-frames.json")
    spec = plans_for(project)
    foreign = set(report["rows"]) - set(spec) - {key for key, _ in actions.CLEANUP_PROFILE_ROWS}
    if foreign:
        report["issues"].append(f"foreign scenario rows: {sorted(foreign)}")
    consumed = set()
    observed = {}
    cleanup = None
    for name, (group, plan, route, cell) in spec.items():
        row = rows.setdefault(name, {"status": "UNPROVEN"})
        phase = "plan"
        try:
            local = report["rows"][name]
            if plan is None:
                plan, route, cell = dynamic_plan(root, name, project, report, wire)
            require(same_json(load(root / f"{name}.json"), plan), "scenario plan differs from its original")
            phase = "wire"
            validation, terminal, locators = replay(wire, local, plan, project, route)
            ids = {locators["validationRequest"], locators["runRequest"], *locators["resultRequestIds"]}
            require(consumed.isdisjoint(ids), "request reused outside its original case")
            consumed.update(ids)
            row[label] = locators
            row[f"{label}Status"] = terminal["status"]
            side = {"group": group, "cell": cell, "validation": validation, "result": terminal, "locators": locators}
            if group == "relaunch":
                phase = "retirement"
                require_relaunch_idle(wire, local, locators)
            elif group not in {"headless", "cleanup"}:
                phase = "receiver"
                if group != "baseline":
                    fixture_launch(wire, report, project, group, locators["validationRequest"])
                before, after, identity = ui_bracket(root, name, locators, report, group=group)
                side.update(bracket=(before, after), fixture=identity)
            phase = "capture"
            require(local.get("observed") is True, "observer did not finish this case")
            if name == actions.CLEANUP_PROFILE_CASE:
                phase = "cleanup"
                for index, (subrow, profile) in enumerate(actions.CLEANUP_PROFILE_ROWS):
                    require(report["rows"][subrow] == {"observed": True, "status": "BLOCKED", "parent": name,
                            "runId": terminal["run_id"], "profile": profile, "attemptIndex": index},
                            f"{subrow}: foreign teardown attempt")
                cleanup = terminal["run_id"], locators["resultRequestIds"][-1]
            if name == actions.CLEANUP_CONTROL:
                phase = "cleanup"
                require(cleanup is not None, "no preceding cleanup refusal")
                run_id, last_id = cleanup
                attempt = locators["runRequest"]
                intervening = [frame["params"]["name"] for key, (_, frame) in wire.sent.items() if last_id < key < attempt]
                require(last_id < locators["validationRequest"] < attempt and
                        set(intervening) <= {smoke.STATE, smoke.VALIDATE} and
                        terminal.get("cleanup_contract", {}).get("run_id", run_id) == run_id,
                        "following noop is not bound to the retained cleanup failure without recovery or retry")
            observed[name] = side
        except (OSError, ValueError, TypeError, KeyError, IndexError) as error:
            row.setdefault("gaps", {})[label] = {"phase": phase, "reason": str(error)}
    return (pid, birth), project, observed, report["issues"]


def compare_ordinary(candidate_evidence: Path, reference_evidence: Path) -> dict:
    """Reconstruct both recordings before asking whether their outcomes agree."""
    rows, issues = {}, []
    result = {"status": "UNPROVEN", "rows": rows, "issues": issues}
    peers, missing = [], {}
    for label, root in (("candidate", candidate_evidence), ("reference", reference_evidence)):
        try:
            host, project, observed, failures = _replay_peer(root, label, rows)
            peers.append((host, project, observed))
            issues.extend(f"{label}: {issue}" for issue in failures)
        except (OSError, ValueError, TypeError, KeyError, IndexError) as error:
            missing[label] = {"phase": "peer", "reason": str(error)}
            issues.append(f"{label}: {error}")
    if missing:
        for row in rows.values():
            row.setdefault("gaps", {}).update(missing)
        return result
    (candidate_host, candidate_project, candidate), (reference_host, reference_project, reference) = peers
    if candidate_host == reference_host or candidate_project == reference_project:
        issues.append("both halves reused one installed MCP peer or project")
        return result
    for name, left in candidate.items():
        if name not in reference:
            continue
        right, row = reference[name], rows[name]
        try:
            if "fixture" in left:
                require(left["fixture"] != right["fixture"], f"{name}: the original fixture was reused across peers")
            row["status"], details = compare_row(name, left, right, candidate_evidence, reference_evidence)
            row.update(details)
            if name == actions.CLEANUP_PROFILE_CASE:
                for index, (subrow, profile) in enumerate(actions.CLEANUP_PROFILE_ROWS):
                    rows[subrow] = {**row, "profile": profile, "attemptIndex": index}
        except (OSError, ValueError, TypeError, KeyError, IndexError) as error:
            row.update(status="DIVERGENT", reason=str(error))
    if not issues and rows and all(paired_outcome(name, row) for name, row in rows.items()):
        result["status"] = "COMPARED"
    elif any(row["status"] == "DIVERGENT" for row in rows.values()):
        result["status"] = "DIVERGENT"
    return result
