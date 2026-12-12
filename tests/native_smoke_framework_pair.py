"""Capture two installed v2 file-plan Invoke journeys against the original fixture windows."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path, PureWindowsPath
from time import monotonic_ns

from . import native_installed_pair as install
from . import native_smoke_actions_pair as actions
from . import native_smoke_frozen_windows as frozen
from . import native_smoke_plan_files as smoke
from .installed_python_reference import DIGEST
from .native_expression_consumer import Owned, Peer, spawn_options, tool_envelope
from .native_grid_stale_consumer import incarnation
from .native_pattern_actions_consumer import FIELDS, PatternOracle
from .native_window_discovery_consumer import (
    DecoyOracle,
    decoy_observation,
    require_fresh_pair,
    state,
    wait_for_phase,
)
from .native_window_discovery_runner import exited_cleanly, managed, wait_windows_processes

FRAMEWORKS = {"winforms": "SmokeTestApp.dll", "avalonia": "AvaloniaSmokeApp.dll"}
SIDES = ("candidate", "reference")
BUTTON_ID = "PatternInvoke"
SELECTOR = {"automation_id": BUTTON_ID}
PROBE = "original-button-id"
SCENE = {"NATIVE_DISCOVERY_PATTERNS": "1", "NATIVE_DISCOVERY_PATTERN_EDGES": "1"}
require = actions.require


def wait_limit(reference):
    return 40_000 if reference else 30_000


def framework_plan(name):
    probe = actions.ProbeCheck(
        actions.property_probe(PROBE, SELECTOR, "automationId", expected=BUTTON_ID)
    )
    plan = actions.Cell(
        name, {"kind": "ui.invoke", "selector": SELECTOR}, protected=True, probes=(probe,)
    ).plan()
    plan["cleanup"] = {"steps": [{"kind": "ui.disconnect"}]}
    return plan


def launch_arguments(fixture, oracle):
    return {
        "program": str(fixture),
        "cwd": str(fixture.parent),
        "pre_build": False,
        "stop_at_entry": False,
        "stealth_mode": False,
        "env": {**SCENE, "NATIVE_DISCOVERY_ORACLE_DIR": str(oracle)},
    }


def tick_seconds(ticks):
    return (int(ticks) - 621355968000000000) / 10_000_000


async def execute(peer, project, evidence, name, index, *, reference):
    path = project / f"{name}.json"
    install.save(path, framework_plan(name))
    (evidence / path.name).write_bytes(path.read_bytes())
    arguments = {"plan_path": str(path)}
    index.update(plan=path.name, route=smoke.RUN)
    index["validationRequest"], _ = await actions.tool(peer, smoke.VALIDATE, **arguments)
    index["runRequest"], run = await actions.tool(peer, smoke.RUN, **arguments)
    index["runId"] = run_id = smoke.run_id_of(run)
    if run_id:
        index["waitRequest"], _ = await actions.tool(
            peer, actions.WAIT, run_id=run_id, timeout_ms=wait_limit(reference)
        )
        index["resultRequest"], run = await actions.tool(peer, smoke.RESULT, run_id=run_id)
    index["status"] = run["status"]


async def sample_windows(peer, oracle, bound, decoy, evidence, phase):
    observation = await oracle.snapshot(bound, peer.next_id)
    install.save(
        evidence / f"{phase}.json",
        {"nextRequest": peer.next_id, "monotonicNs": monotonic_ns(), "observation": observation},
    )
    await actions.foreign_sample(decoy, evidence, phase, peer)


async def capture(
    peer, owned, framework, fixture, scratch, project, evidence, env, report, *, reference
):
    oracle_dir, decoy_dir = scratch / "target", scratch / "decoy"
    oracle_dir.mkdir()
    decoy_dir.mkdir()
    oracle = PatternOracle(oracle_dir, framework, edges=True)
    decoy = DecoyOracle(decoy_dir)
    launch = launch_arguments(fixture, oracle_dir)
    report["initial"] = await smoke.idle(peer)
    with (evidence / "decoy.stderr").open("xb") as stderr:
        async with managed(
            [str(fixture.with_suffix(".exe"))],
            fixture.parent,
            {
                **env,
                "NATIVE_DISCOVERY_ORACLE_DIR": str(decoy_dir),
                "NATIVE_DISCOVERY_ROLE": "decoy",
            },
            stderr,
            report["decoyCleanup"],
            decoy_dir=decoy_dir,
        ):
            await decoy_observation(decoy_dir)
            report["launchRequest"], launched = await actions.tool(peer, "start_debug", **launch)
            require(
                launched.get("success") is True,
                f"original {framework} fixture launch refused: {launched}",
            )
            bound = await wait_for_phase(
                oracle, "main", required=("main",), next_request=peer.next_id
            )
            oracle.sequence = bound["seq"]
            pid, ticks, hwnd = incarnation(bound)
            owned.capture()
            (identity,) = (
                key
                for key, row in owned.rows.items()
                if row["pid"] == pid and row["role"] == "debuggee"
            )
            target = Owned.live(identity)
            require(
                target is not None and abs(identity[1] - tick_seconds(ticks)) < 1,
                "fixture publisher is not the original debugger descendant",
            )
            report["receiver"] = {"pid": pid, "birthTicks": ticks, "hwnd": hwnd}
            await sample_windows(peer, oracle, bound, decoy, evidence, "before")
            await execute(
                peer, project, evidence, f"{framework}-invoke", report["run"], reference=reference
            )
            await sample_windows(peer, oracle, bound, decoy, evidence, "after")
            require(Owned.live(identity) is not None, "smoke run retired its caller-owned fixture")
            report["stopRequest"], stopped = await actions.tool(peer, "stop_debug")
            require(
                stopped.get("success") is True,
                f"original {framework} fixture stop refused: {stopped}",
            )
            pending, waits = await wait_windows_processes(
                [target], {target: {"pid": pid, "birth": identity[1]}}
            )
            require(not pending, "original framework receiver did not retire after stop")
            (report["retirement"],) = waits
            report["final"] = await smoke.idle(peer)


async def observe_side(framework, side, fixture, entry, stock, bridge, scratch, evidence):
    project = scratch / "project"
    project.mkdir(parents=True)
    evidence.mkdir(parents=True)
    reference = side == "reference"
    env = install.hosted_windows_fixture_environment(install.environment(scratch, entry, stock))
    env.update(
        FLAUI_BRIDGE_PATH=str(bridge), NETCOREDBG_MCP_ARTIFACT_ROOT=str(scratch / "artifacts")
    )
    if not reference:
        install.require_no_python(env)
    command = [str(entry), *([] if reference else ["--legacy-compat"]), "--project", str(project)]
    report = {"command": command, "run": {}, "cleanup": {}, "decoyCleanup": {}}
    owned = Owned(entry, stock, fixture)
    with (evidence / "peer.stderr").open("xb") as stderr:
        process = await asyncio.create_subprocess_exec(
            *command,
            cwd=project,
            env=env,
            stdin=-1,
            stdout=-1,
            stderr=stderr,
            limit=4 * 1024 * 1024,
            **spawn_options(),
        )
        peer = Peer(process, project)
        peer.response_timeout = 60
        sampler = None
        try:
            owned.bind(process.pid)
            (report["host"],) = owned.rows.values()
            sampler = asyncio.create_task(smoke.sample(owned))
            require(
                (await peer.initialize())["protocolVersion"] == smoke.PROTOCOL, "wrong MCP protocol"
            )
            await peer.load_tools()
            async with asyncio.timeout(120):
                await capture(
                    peer,
                    owned,
                    framework,
                    fixture,
                    scratch,
                    project,
                    evidence,
                    env,
                    report,
                    reference=reference,
                )
            require(not peer.late_replies, "framework capture received an uncorrelated late reply")
        finally:
            try:
                await smoke.close_peer(process, owned, report["cleanup"])
            finally:
                if sampler is not None:
                    sampler.cancel()
                    await asyncio.gather(sampler, return_exceptions=True)
                install.save(evidence / "wire.json", peer.frames)
                install.save(evidence / "observations.json", report)


async def observe_frameworks(
    candidate,
    stock,
    reference,
    reference_bridge,
    workspace,
    evidence,
    *,
    winforms_fixture,
    avalonia_fixture,
):
    require(
        sys.platform == "win32"
        and os.environ.get("GITHUB_ACTIONS") == "true"
        and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
        and os.environ.get("GITHUB_REPOSITORY") == "thebtf/netcoredbg-mcp",
        "framework Invoke requires the isolated hosted Windows executor",
    )
    candidate, stock, bridge, entry, wheel = (
        Path(path).resolve(strict=True)
        for path in (candidate, stock, reference_bridge, reference["entry"], reference["path"])
    )
    native_bridge = (candidate.parent / "bridge" / "FlaUIBridge.exe").resolve(strict=True)
    require(
        reference["sha256"] == install.sha256(wheel) == DIGEST
        and reference["entrySha256"] == install.sha256(entry),
        "different reference wheel or installed entry",
    )
    fixtures = {
        key: value.resolve(strict=True)
        for key, value in zip(FRAMEWORKS, (winforms_fixture, avalonia_fixture), strict=True)
    }
    require(
        all(
            path.name == FRAMEWORKS[key] and path.is_file() and path.with_suffix(".exe").is_file()
            for key, path in fixtures.items()
        ),
        "expected the published WinForms and Avalonia DLLs and apphosts",
    )
    workspace, evidence = workspace.resolve(), evidence.resolve()
    require(
        not workspace.exists()
        and not evidence.exists()
        and not workspace.is_relative_to(evidence)
        and not evidence.is_relative_to(workspace),
        "framework capture requires fresh separate roots",
    )
    evidence.mkdir()
    identity = {
        key: frozen.file_identity(path)
        for key, path in (
            ("candidate", candidate),
            ("stock", stock),
            ("entry", entry),
            ("wheel", wheel),
            ("bridge", bridge),
            ("nativeBridge", native_bridge),
        )
    }
    identity["fixtures"] = {
        **{key: frozen.file_identity(path) for key, path in fixtures.items()},
        **{
            key + "Host": frozen.file_identity(path.with_suffix(".exe"))
            for key, path in fixtures.items()
        },
    }
    install.save(evidence / "identity.json", identity)
    for framework, fixture in fixtures.items():
        for side, executable, provider in (
            ("candidate", candidate, native_bridge),
            ("reference", entry, bridge),
        ):
            await observe_side(
                framework,
                side,
                fixture,
                executable,
                stock,
                provider,
                workspace / framework / side,
                evidence / framework / side,
            )
    results = replay_frameworks(evidence)
    install.save(evidence / "comparison.json", results)
    return results


def invoke_result(name, result, delta, *, reference):
    cell = actions.Cell(name, {"kind": "ui.invoke", "selector": SELECTOR})
    case, observed, action = frozen.transition(result, cell, reference=reference)
    require(
        action["route"] == "invoke"
        and action["selector"] == SELECTOR
        and action["input_policy"] == actions.PROTECTED
        and action["input_classification"] == "APP_DISPATCH_SAFE"
        and action["operator_isolated"] is True
        and action["physical_fallback_attempted"] is False,
        f"{name}: wrong selector or protected route: {action}",
    )
    cleanup = result["cleanup"]
    require(
        cleanup["attempted"] == ["ui.disconnect"] and cleanup["failures"] == [],
        f"{name}: original plan did not perform its own disconnect",
    )
    actual = {result["status"], case["status"], observed["status"], action["status"]}
    if actual == {"BLOCKED"}:
        payload = action.get("result") or {}
        reason = action.get("reason") or payload.get("reason")
        require(
            delta == 0
            and isinstance(reason, str)
            and reason
            and payload.get("invoked") is not True
            and (reference or action.get("delivery") == "Refused")
            and payload.get("outcome_unknown") is not True,
            f"{name}: refusal crossed dispatch: {action}",
        )
        return {"status": "BLOCKED", "reason": reason}
    require(
        actual == {"PASS"} and delta == 1,
        f"{name}: exact Invoke request did not pass once: {action}",
    )
    payload = action["result"]
    require(
        payload.get("invoked") is True
        and payload.get("method") == "InvokePattern"
        and payload.get("automationId") == BUTTON_ID,
        f"{name}: wrong Invoke route or receiver: {action}",
    )
    require(
        frozen.observed_probes(observed)
        == {
            phase: [("ui.property", PROBE, f"ui.property.{PROBE}", "PASS", BUTTON_ID)]
            for phase in frozen.BEFORE_AFTER
        },
        f"{name}: provider did not read the selected receiver both before and after Invoke",
    )
    return {"status": "PASS"}


def check_samples(before, after, before_decoy, after_decoy, receiver, validation, stop):
    require(
        before["nextRequest"] == before_decoy["nextRequest"] == validation
        and after["nextRequest"] == after_decoy["nextRequest"] == stop
        and before["monotonicNs"]
        < before_decoy["monotonicNs"]
        < after["monotonicNs"]
        < after_decoy["monotonicNs"],
        "window witnesses did not bracket the original plan call and terminal result",
    )
    old, new = before["observation"], after["observation"]
    bound = state(old, required=("main",))
    require(
        incarnation(bound)
        == incarnation(state(new, required=("main",)))
        == (receiver["pid"], receiver["birthTicks"], receiver["hwnd"])
        and new["seq"] == old["seq"] + 1,
        "fixture samples changed the original window/lifetime or were not fresh",
    )
    left, right = old["patternControls"], new["patternControls"]
    require(FIELDS <= left.keys(), "incomplete original PatternScene observation")
    require(
        all(
            type(left[key]) is int and left[key] == 0
            for key in ("invokeCount", "replacementInvokeCount", "buttonPointerCount")
        )
        and all(
            type(left["edges"][key]) is int and left["edges"][key] == 0
            for key in ("pointerDown", "keyDown")
        ),
        "original receiver did not start with untouched handler and input counters",
    )
    delta = right["invokeCount"]
    require(
        type(delta) is int and delta in (0, 1) and right == {**left, "invokeCount": delta},
        "unexpected handler count, pointer/key input or another effect: "
        f"before={left} after={right}",
    )
    foreign = [item["observation"] for item in (before_decoy, after_decoy)]
    require(
        all(
            row.get("role") == "decoy"
            and row.get("title") == "Discovery Decoy"
            and row.get("visible") is True
            and row.get("exitRequested") is False
            and set(row["events"]) == {"activated", "focus", "key", "mouse", "invoke"}
            and set(row["childEvents"]) == {"focus", "mouse"}
            for row in foreign
        ),
        "incomplete independent decoy observation",
    )
    return require_fresh_pair(
        (foreign[0]["seq"], foreign[0]), (foreign[1]["seq"], foreign[1]), bound
    ), delta


def path_is(first, second):
    return PureWindowsPath(first) == PureWindowsPath(second)


def idle_from(wire, ident):
    start, request = wire.sent[ident]
    stop, reply = wire.received[ident]
    raw = reply.get("result", {})
    _, envelope = tool_envelope(raw)
    state_value = envelope.get("state")
    return (
        start < stop
        and request.get("method") == "tools/call"
        and "error" not in reply
        and raw.get("isError") is not True
        and envelope.get("error") is None
        and request["params"] == {"name": smoke.STATE, "arguments": {}}
        and (state_value.get("event") if isinstance(state_value, dict) else state_value) == "idle"
    )


def replay_side(root, framework, side, identity):
    load = frozen.load
    name = f"{framework}-invoke"
    reference = side == "reference"
    report = load(root / "observations.json")
    wire = frozen.Wire(root / "wire.json")
    project = PureWindowsPath(report["command"][-1])
    fixture = PureWindowsPath(identity["fixtures"][framework]["path"])
    entry = identity["entry" if reference else "candidate"]["path"]
    bridge = identity["bridge" if reference else "nativeBridge"]["path"]
    middle = ["--project"] if reference else ["--legacy-compat", "--project"]
    require(
        project.is_absolute() and report["command"] == [entry, *middle, str(project)],
        "wrong original peer command",
    )
    plan = load(root / f"{name}.json")
    require(
        frozen.same_json(plan, framework_plan(name)),
        f"{name}: retained plan differs from the original client input",
    )
    index = report["run"]
    _, result, locators = frozen.replay(wire, index, plan, project, "file", wait_ms=wait_limit(reference))
    first, last = report["initial"]["requestId"], report["final"]["requestId"]
    launch, stop = report["launchRequest"], report["stopRequest"]
    expected = [
        first,
        launch,
        locators["validationRequest"],
        locators["runRequest"],
        *locators["resultRequestIds"],
        stop,
        last,
    ]
    observed = [ident for ident, (_, msg) in wire.sent.items() if msg["method"] == "tools/call"]
    require(
        expected == observed and expected == sorted(set(expected)),
        "missing, extra or non-serial framework calls",
    )
    intervals = [(wire.sent[key][0], wire.received[key][0]) for key in expected]
    require(
        all(prev[1] < nxt[0] for prev, nxt in zip(intervals, intervals[1:])),
        "overlapping original framework calls",
    )
    require(
        idle_from(wire, first) and idle_from(wire, last),
        "framework peer did not enter and return to idle",
    )
    launched, _ = wire.take(
        launch, "start_debug", launch_arguments(fixture, project.parent / "target")
    )
    stopped, _ = wire.take(stop, "stop_debug", {})
    require(
        launched.get("success") is stopped.get("success") is True,
        "missing original fixture launch or stop receipt",
    )
    peer_cleanup, decoy_cleanup = report["cleanup"], report["decoyCleanup"]
    receiver, host, stop_wait = (report[key] for key in ("receiver", "host", "retirement"))
    require(
        frozen.clean_peer(peer_cleanup)
        and exited_cleanly(decoy_cleanup)
        and host in peer_cleanup["observed"]
        and host["role"] == "server"
        and path_is(host["executable"], entry),
        "missing natural original peer and decoy retirement",
    )
    rows = peer_cleanup["observed"]
    require(
        any(
            row["role"] == "debugger" and path_is(row["executable"], identity["stock"]["path"])
            for row in rows
        )
        and any(path_is(row["executable"], bridge) for row in rows),
        "original connection did not use the installed stock adapter and provider",
    )
    require(
        any(
            row["pid"] == receiver["pid"] == stop_wait["pid"]
            and row["role"] == "debuggee"
            and row["create_time"] == stop_wait["birth"]
            and abs(row["create_time"] - tick_seconds(receiver["birthTicks"])) < 1
            for row in rows
        )
        and stop_wait["state"] in ("gone", "exited", "pid_reused"),
        "wrong original target lifetime or unconfirmed retirement",
    )
    decoy, delta = check_samples(
        *(
            load(root / f"{label}.json")
            for label in ("before", "after", "before-decoy", "after-decoy")
        ),
        receiver,
        locators["validationRequest"],
        stop,
    )
    require(
        decoy["pid"] == decoy_cleanup["pid"]
        and any(
            row["pid"] == decoy["pid"]
            and path_is(row["imagePath"], identity["fixtures"][framework + "Host"]["path"])
            and abs(row["birth"] - tick_seconds(decoy["processStartTicks"])) < 1
            for row in decoy_cleanup["inventory"]
        ),
        "wrong or unretired independent decoy",
    )
    disposition = invoke_result(name, result, delta, reference=reference)
    return {
        **disposition,
        "invokeDelta": delta,
        "runRequest": locators["runRequest"],
        "resultRequest": index["resultRequest"],
    }


def replay_frameworks(evidence):
    identity = frozen.load(evidence / "identity.json")
    require(
        identity["wheel"]["sha256"] == DIGEST, "framework evidence is not bound to the pinned wheel"
    )
    cells = {
        f"{framework}-invoke": {
            side: replay_side(evidence / framework / side, framework, side, identity)
            for side in SIDES
        }
        for framework in FRAMEWORKS
    }
    refusals = {
        name: pair
        for name, pair in cells.items()
        if any(row["status"] != "PASS" for row in pair.values())
    }
    require(
        not refusals,
        f"required generic Invoke refused its exact PatternInvoke selector: {refusals}",
    )
    return cells
