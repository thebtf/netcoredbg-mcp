"""Execute and replay four named generated templates through the installed Windows peers."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path, PureWindowsPath
from time import monotonic_ns

from . import native_installed_pair as install
from . import native_smoke_actions_pair as actions
from . import native_smoke_frozen_windows as frozen
from . import native_smoke_plan_files as smoke
from .installed_python_reference import DIGEST, RELEASE
from .native_expression_consumer import Owned, Peer, spawn_options
from .native_smoke_frozen_comparison import Disposition
from .native_smoke_framework_pair import idle_from, tick_seconds
from .native_window_discovery_consumer import DecoyOracle, decoy_observation
from .native_window_discovery_runner import exited_cleanly, managed, wait_windows_processes

TEMPLATES = (
    "radio-group-set",
    "toggle-setting-ab",
    "setting-ab-row-effect",
    "novascript-action-oracle",
)
JOURNAL = "generated-receiver.json"
WAIT_MS = 30_000
MAX_WAITS = 2
SIDES = ("candidate", "reference")
require = actions.require


def generated_plan(template, journal):
    controls = [{"value": str(i), "automation_id": f"GeneratedMode{i}"} for i in range(3)]
    if template == TEMPLATES[0]:
        matrix = [
            {
                "id": "mode",
                "value": str(i),
                "expression": "WpfSmokeApp.MainWindow.GeneratedMode",
                "controls": controls,
                "property": "found",
                "assert_siblings": False,
            }
            for i in (1, 2, 0)
        ]
    elif template == TEMPLATES[1]:
        matrix = [
            {
                "id": "setting",
                "value": str(i),
                "control": "GeneratedToggle",
                "setting_expression": "WpfSmokeApp.MainWindow.GeneratedToggle",
                "consumer_selector": {"automation_id": "GeneratedConsumer"},
                "property": "Text",
            }
            for i in (1, 0)
        ]
    elif template == TEMPLATES[2]:
        matrix = [
            {
                "id": "row",
                "value": str(i),
                "control": "GeneratedRowToggle",
                "grid": "GeneratedGrid",
                "setting_expression": "WpfSmokeApp.MainWindow.GeneratedRow",
                "row_index": 0,
                "row_expected": {"index": 0, "contains": {"Identity": "target"}},
                "columns": ["Identity", "Effect"],
            }
            for i in (1, 0)
        ]
    elif template == TEMPLATES[3]:
        matrix = [
            {
                "id": "apply",
                "action": {"kind": "ui.invoke", "selector": {"automation_id": "GeneratedApply"}},
                "settle": {"idle_ms": 0},
                "oracles": [
                    {
                        "name": "applied-count",
                        "path": str(journal),
                        "jsonpath": "$.applyCount",
                        "expected": 1,
                    },
                ],
            }
        ]
    else:
        raise ValueError(f"foreign generated template: {template}")
    plan = {
        "schema": actions.SCHEMA,
        "name": template,
        "generate": {"template": template, "matrix": matrix},
        "cleanup": {"steps": [{"kind": "ui.disconnect"}]},
    }
    if template == TEMPLATES[3]:
        plan["input_policy"] = actions.PROTECTED
    return plan


def launch_arguments(fixture, journal):
    return {
        "program": str(fixture),
        "cwd": str(fixture.parent),
        "pre_build": False,
        "stop_at_entry": False,
        "stealth_mode": False,
        "env": {"WPF_SMOKE_GENERATED_JOURNAL": str(journal)},
    }


def read_journal(path):
    return json.loads(path.read_bytes())


def receiver(original):
    return {key: original[key] for key in ("pid", "birthTicks", "hwnd")}


def bound_window(original):
    return {"pid": original["pid"], "windows": {"main": {"hwnd": original["hwnd"]}}}


def wait_finished(reply, run_id):
    require(reply.get("run_id") == run_id, "generated wait belongs to another run")
    if reply.get("final") is True:
        return True
    require(
        reply.get("final") is False
        and reply.get("status") == "BLOCKED"
        and reply.get("reason") == "runtime smoke wait timed out"
        and reply.get("contaminated") is not True,
        "generated wait did not return a pending run or a terminal reply",
    )
    return False


async def execute(peer, project, evidence, template, row):
    path = project / f"{template}.json"
    install.save(path, generated_plan(template, project / JOURNAL))
    (evidence / path.name).write_bytes(path.read_bytes())
    arguments = {"plan_path": str(path)}
    row["validationRequest"], _ = await actions.tool(peer, smoke.VALIDATE, **arguments)
    row["runRequest"], admitted = await actions.tool(peer, smoke.RUN, **arguments)
    row["runId"] = run_id = smoke.run_id_of(admitted)
    if run_id is None:
        return
    row["waitRequests"] = []
    for _ in range(MAX_WAITS):
        request, waited = await actions.tool(peer, actions.WAIT, run_id=run_id, timeout_ms=WAIT_MS)
        row["waitRequests"].append(request)
        if wait_finished(waited, run_id):
            row["resultRequest"], _ = await actions.tool(peer, smoke.RESULT, run_id=run_id)
            return
    raise ValueError(f"{template}: durable run did not finish within the observation budget")


async def finish_generated(peer, desktop, evidence, template, report, process, target):
    row = report["row"]
    try:
        if row.get("runId") and "resultRequest" not in row:
            with smoke.cleanup_step("cancel generated run"):
                row["stopRunRequest"], stopped = await actions.tool(peer, "runtime_smoke_stop", run_id=row["runId"])
                require(stopped.get("run_id") == row["runId"] and stopped.get("final") is True,
                        "generated run cancellation was not confirmed")
    finally:
        try:
            with smoke.cleanup_step("check input release"):
                actions.check_released(desktop, evidence, template, peer)
                require(desktop.user.GetAsyncKeyState(0x20) >= 0, "generated input left Space held")
        finally:
            try:
                with smoke.cleanup_step("stop generated debugger"):
                    report["stopRequest"], stopped = await actions.tool(peer, "stop_debug")
                    require(stopped.get("success") is True, "ordinary stop did not retire the generated fixture")
            finally:
                with smoke.cleanup_step("retire generated receiver"):
                    pending, waits = await wait_windows_processes(
                        [process], {process: {"pid": target[0], "birth": target[1]}}
                    )
                    require(not pending, "generated fixture did not retire after stop")
                    (report["retirement"],) = waits
                    report["final"] = await smoke.idle(peer)


async def capture(peer, owned, fixture, decoy_fixture, scratch, project, evidence, env, report, template):
    journal = project / JOURNAL
    decoy_dir = scratch / "decoy"
    decoy_dir.mkdir()
    decoy = DecoyOracle(decoy_dir)
    decoy_env = {
        **env,
        "NATIVE_DISCOVERY_ORACLE_DIR": str(decoy_dir),
        "NATIVE_DISCOVERY_ROLE": "decoy",
    }
    report["initial"] = await smoke.idle(peer)
    with (evidence / "decoy.stderr").open("xb") as stderr, actions.DesktopWitness() as desktop:
        async with managed(
            [str(decoy_fixture.with_suffix(".exe"))],
            decoy_fixture.parent,
            decoy_env,
            stderr,
            report["decoyCleanup"],
            decoy_dir=decoy_dir,
        ):
            await decoy_observation(decoy_dir)
            launch = launch_arguments(fixture, journal)
            report["launchRequest"], launched = await actions.tool(peer, "start_debug", **launch)
            require(
                launched.get("success") is True, f"generated fixture launch refused: {launched}"
            )
            async with asyncio.timeout(15):
                while not journal.is_file():
                    await asyncio.sleep(0.05)
            original = read_journal(journal)
            report["receiver"] = identity = receiver(original)
            owned.capture()
            (target,) = (
                key
                for key, row in owned.rows.items()
                if row["pid"] == identity["pid"] and row["role"] == "debuggee"
            )
            process = Owned.live(target)
            require(
                process is not None and abs(target[1] - tick_seconds(identity["birthTicks"])) < 1,
                "generated journal did not come from its original debuggee lifetime",
            )

            def sample(label):
                raw = journal.read_bytes()
                snapshot = json.loads(raw)
                require(
                    receiver(snapshot) == identity
                    and Owned.live(target) is not None
                    and desktop.owner(int(identity["hwnd"])) == identity["pid"],
                    "generated receiver changed its original live window or process",
                )
                (evidence / f"{label}-receiver.json").write_bytes(raw)
                install.save(
                    evidence / f"{label}.json",
                    {
                        "nextRequest": peer.next_id,
                        "monotonicNs": monotonic_ns(),
                        "spaceReleased": desktop.user.GetAsyncKeyState(0x20) >= 0,
                    },
                )

            try:
                before, after = f"{template}-before", f"{template}-after"
                sample(before)
                foreign = await actions.foreign_sample(decoy, evidence, before, peer)
                await execute(
                    peer, project, evidence, template, report["row"]
                )
                sample(after)
                later = await actions.foreign_sample(decoy, evidence, after, peer)
                actions.unchanged_decoy(foreign, later, bound_window(original))
            finally:
                await finish_generated(peer, desktop, evidence, template, report, process, target)


async def observe_side(side, entry, bridge, stock, fixture, decoy, scratch, evidence, template):
    project = scratch / "project"
    project.mkdir(parents=True)
    evidence.mkdir(parents=True)
    env = install.hosted_windows_fixture_environment(install.environment(scratch, entry, stock))
    env.update(
        FLAUI_BRIDGE_PATH=str(bridge), NETCOREDBG_MCP_ARTIFACT_ROOT=str(scratch / "artifacts")
    )
    command = [
        str(entry),
        *(["--legacy-compat"] if side == "candidate" else []),
        "--project",
        str(project),
    ]
    report = {"command": command, "template": template, "row": {}, "cleanup": {}, "decoyCleanup": {}}
    owned = Owned(entry, stock, fixture)
    frames = []
    try:
        if side == "candidate":
            install.require_no_python(env)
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
            frames = peer.frames
            peer.response_timeout = 65
            sampler = None
            try:
                owned.bind(process.pid)
                (report["host"],) = owned.rows.values()
                sampler = asyncio.create_task(smoke.sample(owned))
                require(
                    (await peer.initialize())["protocolVersion"] == smoke.PROTOCOL,
                    "wrong MCP protocol",
                )
                await peer.load_tools()
                async with asyncio.timeout(240):
                    await capture(
                        peer, owned, fixture, decoy, scratch, project, evidence, env, report, template
                    )
                require(
                    not peer.late_replies, "generated capture received an uncorrelated late reply"
                )
            finally:
                try:
                    await smoke.close_peer(process, owned, report["cleanup"])
                finally:
                    if sampler is not None:
                        sampler.cancel()
                        await asyncio.gather(sampler, return_exceptions=True)
    except (OSError, RuntimeError, TypeError, ValueError, KeyError, smoke.psutil.Error) as error:
        report["error"] = f"{type(error).__name__}: {error}"
        report["cleanupNotes"] = getattr(error, "__notes__", [])
    finally:
        install.save(evidence / "wire.json", frames)
        install.save(evidence / "observations.json", report)


async def observe_generated(
    candidate,
    stock,
    wpf_fixture,
    workspace,
    evidence,
    *,
    reference,
    reference_bridge,
    provider_fixture,
):
    install.require(
        sys.platform == "win32"
        and os.environ.get("GITHUB_ACTIONS") == "true"
        and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
        and os.environ.get("GITHUB_REPOSITORY") == "thebtf/netcoredbg-mcp",
        "generated smoke requires the isolated hosted Windows executor",
    )
    candidate, stock, reference_bridge, fixture, decoy, entry, wheel = (
        Path(path).resolve(strict=True)
        for path in (
            candidate,
            stock,
            reference_bridge,
            wpf_fixture,
            provider_fixture,
            reference["entry"],
            reference["path"],
        )
    )
    bridge = (candidate.parent / "bridge" / "FlaUIBridge.exe").resolve(strict=True)
    require(
        fixture.name == "WpfSmokeApp.dll"
        and decoy.name == "ProviderAttachFixture.dll"
        and decoy.with_suffix(".exe").is_file()
        and len({candidate, stock, reference_bridge, fixture, decoy, entry, wheel, bridge}) == 8,
        "generated capture requires the two isolated installs, shared stock and original fixtures",
    )
    workspace, evidence = workspace.resolve(), evidence.resolve()
    require(
        not workspace.exists()
        and not evidence.exists()
        and not workspace.is_relative_to(evidence)
        and not evidence.is_relative_to(workspace),
        "generated capture requires fresh separate roots",
    )
    workspace.mkdir()
    evidence.mkdir()
    reference_home = workspace / "verify-reference"
    reference_home.mkdir()
    pinned = frozen.identity_for(
        reference,
        reference_bridge,
        stock,
        decoy,
        fixture,
        install.environment(reference_home, entry, stock),
        reference_home,
    )
    identity = {
        "referenceReleaseCommit": RELEASE,
        "referenceInstallation": pinned["installation"],
        **{
            key: frozen.file_identity(path)
            for key, path in (
                ("candidate", candidate),
                ("candidateBridge", bridge),
                ("stock", stock),
                ("wpfFixture", fixture),
                ("providerFixture", decoy),
                ("providerAppHost", decoy.with_suffix(".exe")),
                ("referenceBridge", reference_bridge),
                ("referenceEntry", entry),
                ("referenceWheel", wheel),
            )
        },
    }
    install.save(evidence / "identity.json", identity)
    for side, executable, provider in (
        ("candidate", candidate, bridge),
        ("reference", entry, reference_bridge),
    ):
        for template in TEMPLATES:
            await observe_side(
                side, executable, provider, stock, fixture, decoy,
                workspace / side / template, evidence / side / template, template,
            )
    result = compare_generated(evidence)
    install.save(evidence / "comparison.json", result)
    return result


def check_journal(template, matrix, before, after):
    old, new = before["states"], after["states"]
    require(
        old
        and before["sequence"] == len(old) - 1
        and after["sequence"] == len(new) - 1
        and new[: len(old)] == old
        and len(new) == len(old) + len(matrix)
        and before["applyCount"] == old[-1]["applyCount"]
        and after["applyCount"] == new[-1]["applyCount"],
        f"{template}: receiver history was stale, replaced, or advanced more than once per case",
    )
    pairs = list(zip(new[len(old) - 1 : -1], new[len(old) :], strict=True))
    for (prior, actual), record in zip(pairs, matrix, strict=True):
        if template == TEMPLATES[3]:
            require(
                prior["applyCount"] == 0,
                "NovaScript file oracle started from an already-true result",
            )
            expected = {**prior, "cause": "apply", "applyCount": 1}
        else:
            value = int(record["value"])
            if template == TEMPLATES[0]:
                require(prior["mode"] != value, "radio was already in the requested mode")
                expected = {
                    **prior,
                    "cause": "radio",
                    "mode": value,
                    "selected": [i == value for i in range(3)],
                }
            elif template == TEMPLATES[1]:
                require(prior["toggle"] != value, "toggle was already in the requested state")
                expected = {**prior, "cause": "toggle", "toggle": value, "consumer": str(value)}
            else:
                require(prior["row"] != value, "Grid was already in the requested setting")
                expected = {
                    **prior,
                    "cause": "row",
                    "row": value,
                    "effect": "enabled" if value else "disabled",
                }
        require(
            frozen.same_json(actual, expected),
            f"{template}: original action changed the wrong or an unrelated receiver state",
        )
    return pairs


def check_terminal(plan, result, pairs, journal, *, reference):
    template = plan["name"]
    matrix = plan["generate"]["matrix"]
    count = len(matrix)
    cleanup = result["cleanup"]
    timeout = "Program did not pause within 5 seconds"
    historical = reference and template in TEMPLATES[:3] and result["status"] == "BLOCKED" and result.get("reason") == timeout
    completed = 1 if historical else count
    expected = "BLOCKED" if historical else "PASS"
    require(
        result["status"] == expected
        and result["generated_case_count"] == count
        and result["action_count"] == len(result["cases"]) == len(pairs) == completed
        and cleanup["status"] == "PASS"
        and cleanup["attempted"] == ["ui.disconnect"]
        and cleanup["failures"] == [],
        f"{template}: generation, action count or cleanup failed: {result.get('reason')}",
    )
    for case, record, (prior, actual) in zip(result["cases"], matrix[:completed], pairs, strict=True):
        (transition,) = case["transitions"]
        (action,) = transition["actions"]
        before, after = (transition["probes"][phase] for phase in ("before", "after"))
        require(
            case["status"] == transition["status"] == expected
            and (not historical or case.get("reason") == transition.get("reason") == timeout)
            and action["status"] == "PASS"
            and frozen.same_json(case["rendered_from"], record)
            and case["actions"] == [action]
            and action.get("outcome_unknown") is not True,
            f"{template}: result did not execute its own rendered matrix record",
        )
        if template == TEMPLATES[3]:
            (probe,) = after
            require(
                case["id"] == "apply"
                and before == []
                and action["route"] == "invoke"
                and action.get("kind", "ui.invoke" if reference else None) == "ui.invoke"
                and action["selector"] == record["action"]["selector"]
                and action["input_policy"] == actions.PROTECTED
                and action["physical_fallback_attempted"] is False
                and action["input_classification"] == "APP_DISPATCH_SAFE"
                and action["operator_isolated"] is True
                and action["result"]["invoked"] is True
                and action["result"]["method"] == "InvokePattern"
                and action["result"]["automationId"] == "GeneratedApply"
                and probe["name"] == "applied-count"
                and probe["kind"] == "file.json"
                and probe["status"] == "PASS"
                and probe["jsonpath"] == "$.applyCount"
                and PureWindowsPath(probe["resolved_path"]) == journal
                and frozen.same_json(probe["value"], actual["applyCount"]),
                "NovaScript result did not read the app-written post-Invoke value",
            )
            continue
        if template == TEMPLATES[0]:
            case_id, target = f"mode.{record['value']}", f"GeneratedMode{record['value']}"
            field, dap_name = "mode", "selected_value"
            observed_name, observed_kind = f"{record['value']}_selected", "ui.property"
        elif template == TEMPLATES[1]:
            case_id, target = f"setting.{record['value']}", "GeneratedToggle"
            field, dap_name = "toggle", "setting"
            observed_name, observed_kind = "consumer", "ui.property"
        else:
            case_id, target = f"row.row-0.{record['value']}", "GeneratedRowToggle"
            field, dap_name = "row", "setting"
            observed_name, observed_kind = "row_effect", "ui.grid"
        require(
            case["id"] == case_id
            and action["route"] == "key_sequence"
            and action.get("kind", "ui.key_sequence" if reference else None) == "ui.key_sequence"
            and action["selector"] == {"automation_id": target}
            and action["keys"] == "{SPACE}",
            f"{template}: wrong original generated keyboard dispatch",
        )
        for probes, independent in ((before, prior), (after, actual)):
            dap, ui = probes
            require(
                dap["kind"] == "debug.evaluate"
                and dap["name"] == dap_name
                and dap["status"] == expected
                and (dap["value"] is None and dap.get("reason") == timeout if historical
                     else dap["value"] == str(independent[field])),
                f"{template}: generated DAP value differs from the original application state",
            )
            require(
                ui["kind"] == observed_kind
                and ui["name"] == observed_name
                and ui["status"] == "PASS",
                f"{template}: wrong original generated UI probe",
            )
            if template == TEMPLATES[2]:
                rows = {}
                for row in ui["value"]:
                    index = row["index"]
                    require(type(index) is int and index not in rows, "invalid or duplicate Grid row index")
                    rows[index] = row["cells"]
                require(
                    rows[0] == {"Identity": "target", "Effect": independent["effect"]}
                    and rows[1] == {"Identity": "decoy", "Effect": "unchanged"},
                    "Grid changed a decoy or missed the independently observed row effect",
                )
            elif template == TEMPLATES[1]:
                require(
                    ui["value"] == independent["consumer"],
                    "toggle result missed its independent consumer value",
                )
            else:
                require(
                    ui["value"] is True, "radio result did not find the original target selector"
                )
    return Disposition.RUNNING_EVALUATE_TIMEOUT.value if historical else "PASS"


def replay_row(root, side, template, wire, report, project, identity):
    row = report["row"]
    path = f"{template}.json"
    journal = project / JOURNAL
    plan = frozen.load(root / path)
    require(
        frozen.same_json(plan, generated_plan(template, journal)),
        f"{template}: retained plan was substituted",
    )
    validation_id, run_id = row["validationRequest"], row["runRequest"]
    arguments = {"plan_path": str(project / path)}
    checked, check_at = wire.take(validation_id, smoke.VALIDATE, arguments)
    admitted, admit_at = wire.take(run_id, smoke.RUN, arguments)
    run = row["runId"]
    count = len(plan["generate"]["matrix"])
    for validation in (checked, admitted.get("validation", admitted)):
        require(
            not smoke.validation_error(
                validation, smoke.plan_source(project / path, "json"), case_count=count
            )
            and validation.get("generated_case_count") == count > 0,
            f"{template}: invalid rendered plan: {validation.get('validation_errors')}",
        )
    require(
        isinstance(run, str)
        and run
        and admitted["run_id"] == run
        and admitted["status"] == "RUNNING"
        and admitted["final"] is False,
        f"{template}: durable run refused: {admitted.get('reason', admitted.get('status'))}",
    )
    waits = row["waitRequests"]
    require(1 <= len(waits) <= MAX_WAITS, "missing or excessive generated waits")
    ids = [validation_id, run_id, *waits, row["resultRequest"]]
    previous = admit_at[1]
    for key in waits[:-1]:
        pending, wait_at = wire.take(key, actions.WAIT, {"run_id": run, "timeout_ms": WAIT_MS})
        require(previous < wait_at[0] and not wait_finished(pending, run),
                f"{template}: repeated terminal wait")
        previous = wait_at[1]
    waited, wait_at = wire.take(waits[-1], actions.WAIT, {"run_id": run, "timeout_ms": WAIT_MS})
    require(previous < wait_at[0] and wait_finished(waited, run), f"{template}: missing terminal wait")
    result, read_at = wire.take(ids[-1], smoke.RESULT, {"run_id": run})
    require(
        check_at[1] < admit_at[0] < admit_at[1] and wait_at[1] < read_at[0]
        and result["run_id"] == run and result["final"] is True
        and waited["result"]["status"] == result["status"],
        f"{template}: uncorrelated durable terminal result",
    )
    witnesses = [
        f"{template}-{phase}{suffix}.json"
        for phase in ("before", "after")
        for suffix in ("", "-receiver", "-decoy")
    ]
    stamps = [frozen.load(root / name) for name in witnesses]
    first, before, old_decoy, last, after, new_decoy = stamps
    desktop_path = f"{template}-desktop.json"
    desktop = frozen.load(root / desktop_path)
    require(
        first["nextRequest"] == old_decoy["nextRequest"] == ids[0]
        and last["nextRequest"] == new_decoy["nextRequest"] == desktop["nextRequest"] == ids[-1] + 1
        and first["monotonicNs"]
        < old_decoy["monotonicNs"]
        < last["monotonicNs"]
        < new_decoy["monotonicNs"]
        < desktop["monotonicNs"]
        and desktop["heldKeys"] == []
        and first["spaceReleased"] is last["spaceReleased"] is True
        and receiver(before) == receiver(after) == report["receiver"],
        f"{template}: receiver and decoy did not bracket the original run on its own lifetime",
    )
    old, new = old_decoy["observation"], new_decoy["observation"]
    actions.unchanged_decoy((old["seq"], old), (new["seq"], new), bound_window(before))
    cleanup = report["decoyCleanup"]
    require(
        old["pid"] == cleanup["pid"]
        and any(
            item["pid"] == old["pid"]
            and PureWindowsPath(item["imagePath"])
            == PureWindowsPath(identity["providerAppHost"]["path"])
            and abs(item["birth"] - tick_seconds(old["processStartTicks"])) < 1
            for item in cleanup["inventory"]
        ),
        "wrong generated decoy owner or retirement",
    )
    matrix = plan["generate"]["matrix"]
    pairs = check_journal(template, matrix[:len(result["cases"])], before, after)
    disposition = check_terminal(plan, result, pairs, journal, reference=side == "reference")
    return (
        {
            "plan": f"{side}/{template}/{path}",
            "disposition": disposition,
            "observedCases": [case["id"] for case in result["cases"]],
            "generatedCases": len(matrix),
            "wire": f"{side}/{template}/wire.json",
            "runId": run,
            "validationRequest": ids[0],
            "runRequest": ids[1],
            "resultRequestIds": ids[2:],
            "witnesses": [
                f"{side}/{template}/{name}" for name in (*witnesses, desktop_path, "observations.json")
            ],
        },
        pairs,
    )


def replay_peer(root, side, template, identity):
    report = frozen.load(root / "observations.json")
    require(not report.get("error"), report.get("error"))
    wire = frozen.Wire(root / "wire.json")
    entry = identity["candidate" if side == "candidate" else "referenceEntry"]["path"]
    bridge = identity["candidateBridge" if side == "candidate" else "referenceBridge"]["path"]
    command = report["command"]
    project = PureWindowsPath(command[-1])
    require(
        project.is_absolute()
        and report["template"] == project.parent.name == template
        and project.parent.parent.name == side
        and project.name == "project"
        and command
        == [
            entry,
            *(["--legacy-compat"] if side == "candidate" else []),
            "--project",
            str(project),
        ],
        "generated connection did not use its isolated original install and project root",
    )
    launch, stop = report["launchRequest"], report["stopRequest"]
    first, last = report["initial"]["requestId"], report["final"]["requestId"]
    row = report["row"]
    require(isinstance(row.get("waitRequests"), list) and row.get("runId"),
            f"{template}: durable run not admitted or missing wait history")
    ids = [first, launch, row["validationRequest"], row["runRequest"], *row["waitRequests"],
           row["resultRequest"], stop, last]
    calls = [key for key, (_, request) in wire.sent.items() if request["method"] == "tools/call"]
    require(
        ids == calls == sorted(set(ids)) and idle_from(wire, first) and idle_from(wire, last),
        "foreign, reordered or incomplete generated calls and debugger-idle lifecycle",
    )
    fixture = PureWindowsPath(identity["wpfFixture"]["path"])
    launched, _ = wire.take(launch, "start_debug", launch_arguments(fixture, project / JOURNAL))
    stopped, _ = wire.take(stop, "stop_debug", {})
    host, cleanup, decoy = report["host"], report["cleanup"], report["decoyCleanup"]
    require(
        launched["success"] is stopped["success"] is True
        and frozen.clean_peer(cleanup)
        and exited_cleanly(decoy)
        and host in cleanup["observed"]
        and host["role"] == "server"
        and host["create_time"] > 0
        and PureWindowsPath(host["executable"]) == PureWindowsPath(entry),
        "unproven live generated peer or natural retirement",
    )
    require(
        any(
            item["role"] == "debugger"
            and PureWindowsPath(item["executable"]) == PureWindowsPath(identity["stock"]["path"])
            for item in cleanup["observed"]
        )
        and any(
            PureWindowsPath(item["executable"]) == PureWindowsPath(bridge)
            for item in cleanup["observed"]
        ),
        "generated connection did not use the installed stock adapter and provider",
    )
    owner, retired = report["receiver"], report["retirement"]
    require(
        retired["state"] in {"gone", "exited", "pid_reused"}
        and any(
            item["role"] == "debuggee"
            and item["pid"] == retired["pid"] == owner["pid"]
            and item["create_time"] == retired["birth"]
            and abs(item["create_time"] - tick_seconds(owner["birthTicks"])) < 1
            for item in cleanup["observed"]
        ),
        "generated receiver did not retire on its own original lifetime",
    )
    return wire, report, project


def compare_generated(evidence):
    identity = frozen.load(evidence / "identity.json")
    require(
        identity["referenceReleaseCommit"] == RELEASE
        and identity["referenceWheel"]["sha256"]
        == identity["referenceInstallation"]["sha256"]
        == DIGEST
        and identity["referenceInstallation"]["version"] == "0.23.17",
        "foreign frozen installation",
    )
    rows, errors = {}, {}
    projects, hosts, receivers = set(), set(), set()
    for template in TEMPLATES:
        pair = {}
        for side in SIDES:
            root = evidence / side / template
            try:
                wire, report, project = replay_peer(root, side, template, identity)
                host = report["host"]["pid"], report["host"]["create_time"]
                target = report["receiver"]["pid"], report["receiver"]["birthTicks"]
                require(
                    project not in projects and host not in hosts and target not in receivers,
                    "generated templates reused one project, receiver or installed host lifetime",
                )
                projects.add(project)
                hosts.add(host)
                receivers.add(target)
                pair[side] = replay_row(root, side, template, wire, report, project, identity)
            except (OSError, KeyError, TypeError, ValueError, IndexError) as error:
                errors[f"{side}/{template}"] = str(error)
        if len(pair) != 2:
            continue
        released = pair["reference"][1]
        if not frozen.same_json(pair["candidate"][1][:len(released)], released):
            errors[template] = "installed peers observed different original effects"
            continue
        rows[template] = {side: pair[side][0] for side in SIDES}
    return {"status": "UNPROVEN" if errors else "OBSERVED", "rows": rows, "errors": errors}
