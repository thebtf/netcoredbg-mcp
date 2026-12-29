"""Observe a bounded subset of the installed POSIX UI and smoke contract."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections import Counter
from contextlib import asynccontextmanager, nullcontext, suppress
from pathlib import Path, PurePosixPath
from uuid import uuid4
from zipfile import ZipFile

import psutil

from . import native_install_runner as install
from . import native_posix_ui_profiles as ui_profiles
from . import native_posix_smoke_controls as controls
from . import native_smoke_plan_files as plans
from . import native_smoke_probe_profiles as probes
from . import native_smoke_qualification_receipt as replay
from . import native_smoke_state_matrix as state
from .installed_python_reference import DIGEST, REFERENCE, RELEASE
from .native_expression_consumer import CLIENT, Owned, Peer, spawn_options
from .native_expression_family import consumer_family
from .native_expression_receipt import transactions
from .native_install_journey import ENTRY_RECEIPT, installed_intel_companion, private_env
from .native_lifecycle_launch import FACTS_PREFIX, GENERATION_VARIABLE
from .native_posix_qualification import PLATFORMS
from .native_smoke_plan_replay import replay_plan_files

SIDES = ("reference", "candidate")
FILES = "plan-files"
DIRECT = "direct-plan"
WRAPPERS = state.PROBE_PROFILES
UI = "ui-discovery"
OUTPUT = "fixture-output"
ACTIVE_SMOKE = "smoke-active-fixture"
DIAGNOSTICS = "darwin-diagnostics"
FIXTURE_SCENARIOS = (UI, OUTPUT, ACTIVE_SMOKE)
STATE = plans.STATE
FIXTURE_POLL = ((STATE, {}), ("get_output_tail", {"lines": 30}))
FIXTURE_TOOLS = {STATE, "start_debug", "stop_debug", "get_output_tail"}
UI_FILE = "ncd047-file-dialog.txt"
UI_FILE_CONTENT = b"NCD-047 owned file-dialog input\n"
BRIDGE_SOURCE = "netcoredbg_mcp/bridge/"
# The frozen wheel may spend 120 seconds publishing its own bridge on first use.
REFERENCE_UI_TIMEOUT = 300
REFERENCE_FIRST_UI_REPLY = 145
ACTIVE = {"running", "launch", "continued"}
HEADLESS_VERSION = 5
RECEIVER_VERSIONS = (4, HEADLESS_VERSION)
RECEIVER_JOB_SCOPES = {"diagnostic": ("candidate-install", "candidate-ui-refusals"),
                       "qualification": ("candidate-behavior", "candidate-assembled")}
DISPLAY_ENV = {"DISPLAY", "WAYLAND_DISPLAY", "WAYLAND_SOCKET", "XAUTHORITY", "MIR_SOCKET",
               "DBUS_SESSION_BUS_ADDRESS", "FLAUI_BRIDGE_PATH", "PYTHONPATH", "PYTHONHOME"}
BINDING = ("card", "platform", "sourceSha", "runId", "attempt", "producerJobId", "packageArtifactId",
           "packageArchiveSha256", "packageSha256", "hostSha256", "payloadSha256", "packageMembers",
           "observer", "jobId")


def load(path):
    return json.loads(path.read_bytes())


def receiver_reservation(root, inputs, env):
    from .native_assembled_candidate import Origin

    job, scope = env.get("GITHUB_JOB"), env.get("CANDIDATE_SCOPE")
    if (job, scope) not in RECEIVER_JOB_SCOPES.values():
        return None
    install.require(RECEIVER_JOB_SCOPES.get(env.get("CANDIDATE_MODE")) == (job, scope),
                    "receiver job and scope do not match the workflow mode")
    platform = inputs["platform"]
    install.require(platform in PLATFORMS and env.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
                    and install.admit(platform) == root and not DISPLAY_ENV.intersection(env),
                    "receiver requires a fresh hosted POSIX job without an inherited desktop or bridge")
    observer = Origin(platform, env["GITHUB_SHA"], int(env["GITHUB_RUN_ID"]),
                      int(env["GITHUB_RUN_ATTEMPT"])).stamp()
    install.require(inputs["observer"] == observer and type(inputs["jobId"]) is int and inputs["jobId"] > 0,
                    "foreign receiver observer reservation")
    return {"observer": observer, "jobId": inputs["jobId"], "job": job, "scope": scope}


def receiver_binding(inputs, record, job, scope):
    server = record["installedProcess"]
    return {"observer": inputs["observer"], "jobId": inputs["jobId"], "job": job, "scope": scope,
            "side": record["side"], "observerPid": record["observerPid"], "serverPid": server["pid"],
            "serverStart": server["create_time"], "home": str(PurePosixPath(record["cwd"]) / "home")}


def validate_receiver_binding(inputs, record, job_scope):
    binding = record.get("headlessReceiver", {})
    observer = inputs["observer"]
    install.require(job_scope in RECEIVER_JOB_SCOPES.values()
                    and observer["platform"] == inputs["platform"] and observer["card"] == "NCD-047"
                    and inputs["wheelSha256"] == DIGEST
                    and binding == receiver_binding(inputs, record, *job_scope),
                    "headless receiver proof does not identify this hosted job and installed peer")
    server = record["installedProcess"]
    pinned = {"role": "server", "pid": server["pid"], "create_time": server["create_time"]}
    target = record["target"]
    install.require(server["parentPid"] == record["observerPid"] and server["cwd"] == record["cwd"]
                    and type(server["pid"]) is int and type(target["pid"]) is int
                    and server["pid"] != target["pid"]
                    and server["create_time"] <= target["create_time"]
                    and sum(all(row.get(k) == v for k, v in pinned.items())
                            for row in record["cleanup"]["observed"]) == 1,
                    "headless receiver proof does not identify the fresh owned process group")


SERVER_IDENTITIES = {"reference": "netcoredbg-mcp", "candidate": "netcoredbg-mcp-stateless"}


def validate_initialize(initialized, side):
    """Reject an initialize reply that did not negotiate MCP with the installed peer's identity."""
    install.require(side in SIDES, f"unknown installed side {side!r}")
    install.require(isinstance(initialized, dict) and initialized.get("protocolVersion") == plans.PROTOCOL,
                    "protocol negotiation failed")
    server = initialized.get("serverInfo")
    install.require(isinstance(server, dict) and server.get("name") == SERVER_IDENTITIES[side]
                    and isinstance(server.get("version"), str) and server["version"].strip(),
                    f"initialize reply does not identify the installed {side} server: {server}")
    capabilities = initialized.get("capabilities")
    install.require(isinstance(capabilities, dict) and capabilities
                    and all(value is None or isinstance(value, dict) for value in capabilities.values()),
                    f"initialize reply advertises no usable capabilities: {capabilities}")
    install.require(isinstance(capabilities.get("tools"), dict),
                    "initialize reply does not advertise the tool catalog it answers")
    return initialized


async def negotiate(peer, side):
    """Read and check the initialize reply before the server is told the session initialized."""
    initialized = await peer.request("initialize", {
        "protocolVersion": plans.PROTOCOL, "clientInfo": CLIENT, "capabilities": {"roots": {}},
    })
    validate_initialize(initialized, side)
    await peer.send(method="notifications/initialized", params={})
    return initialized


def receiver_wire(frames, project, side):
    def unique(pairs):
        values = dict(pairs)
        install.require(len(values) == len(pairs), "duplicate JSON key in receiver frame")
        return values

    def message(frame):
        direction = frame["direction"]
        value = json.loads(frame["text"], object_pairs_hook=unique)
        install.require(direction in ("sent", "received") and isinstance(value, dict)
                        and value.get("jsonrpc") == "2.0", "invalid receiver frame")
        return direction, value

    wire = iter(map(message, frames))
    end = (None, None)
    next_id = 1

    def exchange(frame, method, params):
        nonlocal next_id
        direction, request = frame
        ident = next_id
        install.require(direction == "sent" and type(request.get("id")) is int and request == {
            "jsonrpc": "2.0", "id": ident, "method": method, "params": params,
        }, f"foreign receiver operation: expected {method} request {ident}")
        next_id += 1
        for direction, response in wire:
            install.require(direction == "received", "overlapping receiver request")
            if "method" not in response:
                install.require(type(response.get("id")) is int and response["id"] == ident,
                                "unexpected late receiver reply")
                install.require(("result" in response) != ("error" in response), "invalid receiver reply")
                return response
            if "id" in response:
                if response["method"] == "roots/list":
                    fields = {"result": {"roots": [{"uri": PurePosixPath(project).as_uri(),
                                                    "name": "expression fixture"}]}}
                else:
                    fields = {"error": {"code": -32601, "message": "unsupported by consumer"}}
                install.require(next(wire, end) == ("sent", {"jsonrpc": "2.0", "id": response["id"], **fields}),
                                "foreign receiver callback response")
        raise ValueError("receiver reply is absent")

    initialized = exchange(next(wire, end), "initialize", {
        "protocolVersion": plans.PROTOCOL, "clientInfo": CLIENT, "capabilities": {"roots": {}},
    }).get("result")
    validate_initialize(initialized, side)
    install.require(next(wire, end) == ("sent", {
        "jsonrpc": "2.0", "method": "notifications/initialized", "params": {},
    }), "foreign receiver operation: expected initialized notification")

    tools, cursors, params = set(), set(), {}
    while True:
        page = exchange(next(wire, end), "tools/list", params).get("result")
        install.require(isinstance(page, dict) and isinstance(page.get("tools"), list), "invalid receiver catalog")
        for item in page["tools"]:
            install.require(isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"] not in tools,
                            "invalid or duplicate original catalog entry")
            tools.add(item["name"])
        cursor = page.get("nextCursor")
        if cursor is None:
            break
        install.require(isinstance(cursor, str) and cursor not in cursors and len(cursors) < 999,
                        "invalid receiver catalog cursor chain")
        cursors.add(cursor)
        params = {"cursor": cursor}

    install.require(FIXTURE_TOOLS <= tools, "receiver catalog lacks fixture tools")
    calls = {}
    for direction, request in wire:
        install.require(direction == "sent", "unexpected late receiver reply")
        params = request.get("params")
        install.require(isinstance(params, dict) and params.keys() == {"name", "arguments"}
                        and isinstance(params["name"], str) and isinstance(params["arguments"], dict),
                        "foreign receiver operation: expected tools/call")
        response = exchange((direction, request), "tools/call", params)
        calls[request["id"]] = {"request": request, "response": response}
    return calls, {name for name in tools if name.startswith("ui_")}


def scenarios(platform, scope=None):
    if scope == "candidate-ui-refusals":
        return (UI,)
    if scope == "candidate-controls":
        return controls.DURABLE, ACTIVE_SMOKE
    if scope == "candidate-darwin":
        return FILES, DIRECT, controls.DURABLE, ACTIVE_SMOKE, DIAGNOSTICS
    if scope == "candidate-wrappers":
        return (WRAPPERS,)
    base = (FILES, DIRECT, WRAPPERS)
    if platform.startswith("macos-"):
        base = (*base, DIAGNOSTICS)
    return (*base, *FIXTURE_SCENARIOS, *controls.TOOLS)


def application(exchange):
    response = exchange["response"]
    if not isinstance(response, dict) or "error" in response:
        return {}, {}
    reply = response.get("result")
    if not isinstance(reply, dict) or reply.get("isError", False) is not False:
        return {}, {}
    envelope = ui_profiles.reply_payload(reply)
    if envelope is None:
        return {}, {}
    data = envelope.get("data")
    return (data if isinstance(data, dict) else envelope), envelope


def refusal(exchange):
    """Only a delivered application diagnostic can establish a platform refusal."""
    data, envelope = application(exchange)
    error = envelope.get("error") or data.get("error")
    return error if isinstance(error, str) else None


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


def runtime_lookup(env, sdk):
    dotnet = shutil.which("dotnet", path=env["PATH"])
    install.require(dotnet is not None and Path(dotnet).samefile(sdk),
                    "reference server cannot resolve the selected SDK on PATH")
    install.require("FLAUI_BRIDGE_PATH" not in env and not shutil.which("FlaUIBridge.exe", path=env["PATH"]),
                    "reference can select a bridge outside the wheel")
    return str(Path(dotnet).resolve(strict=True))


def wheel_bridge_sources(entry, wheel):
    venv = entry.parent.parent
    sources = list(venv.glob("lib/python*/site-packages/netcoredbg_mcp/bridge"))
    install.require(len(sources) == 1 and sources[0].resolve() == sources[0],
                    "frozen wheel bridge source is absent or not private")
    source = sources[0]
    with ZipFile(wheel) as archive:
        names = {name.removeprefix(BRIDGE_SOURCE): name for name in archive.namelist()
                 if name.startswith(BRIDGE_SOURCE) and not name.endswith("/")}
        installed = {path.relative_to(source).as_posix() for path in source.rglob("*") if path.is_file()}
        install.require(installed == names.keys() and "FlaUIBridge.csproj" in names,
                        "installed bridge source members differ from the wheel")
        for path, member in names.items():
            target = source / path
            install.require(target.resolve() == target and target.read_bytes() == archive.read(member),
                            f"installed bridge source differs from the wheel: {path}")
    return {"directory": str(source), "members": sorted(names)}


def fixture_application(exchange, tool):
    data, envelope = application(exchange)
    install.require(envelope and not (data.get("error") or envelope.get("error")),
                    f"{tool} did not return application data: {exchange['response']}")
    return data, envelope


async def application_call(peer, tool, args):
    exchange = await peer.call_raw(tool, args)
    return exchange["request"]["id"], *fixture_application(exchange, tool)


async def send_ui_request(peer, record, profile, decision, *, require_live):
    if require_live:
        live = record["target"]
        install.require(Owned.live((live["pid"], live["create_time"])) is not None,
                        "owned UI target disappeared before action")
    if profile.tool == "ui_file_dialog":
        path = Path(decision["arguments"]["path"])
        install.require(path == Path(record["project"]) / UI_FILE and not path.is_symlink()
                        and path.read_bytes() == UI_FILE_CONTENT, "dialog input is not the owned file")
    record["uiTransportInterrupted"] = True
    params = {"name": profile.tool, "arguments": decision["arguments"]}
    ident = await peer.begin("tools/call", params)
    decision["requestId"] = ident
    response = await peer.response(ident)
    if record["uiCaptureVersion"] == HEADLESS_VERSION:
        install.require(not peer.late_replies, "unexpected late receiver reply")
    if profile.tool == "ui_file_dialog":
        install.require(not path.is_symlink() and path.read_bytes() == UI_FILE_CONTENT,
                        "dialog changed its owned input file")
    record.pop("uiTransportInterrupted")
    return {"request": {"id": ident, "method": "tools/call", "params": params}, "response": response}


async def ui_read_calls(peer, record, profiles, phase, history=None):
    if phase == "idle":
        # capture_cell admits a disposable POSIX worker and strips the desktop
        # and external bridge environment before starting the installed peer.
        record.setdefault("uiCaptureVersion", 3)
    version = record["uiCaptureVersion"]
    headless = version in (2, 3, *RECEIVER_VERSIONS)
    if history is not None:
        history.headless = headless
        history.receiver_refusals = version in RECEIVER_VERSIONS
    rows = record["uiCalls"][phase] = {}
    advertised = set(record["advertisedUiTools"])
    original_timeout = peer.response_timeout
    first_backend = phase == "active" and record["side"] == "reference"
    try:
        for profile in ui_profiles.phase_profiles(profiles, phase, headless=headless,
                                                  offscreen=version == HEADLESS_VERSION):
            decision = ui_decision(profile, advertised, history)
            rows[ui_profiles.identity(profile)] = decision
            exchange = outcome = None
            if "arguments" in decision:
                if first_backend and profile.route == "backend":
                    peer.response_timeout = REFERENCE_FIRST_UI_REPLY
                    first_backend = False
                else:
                    peer.response_timeout = 30
                action = ui_profiles.mutation(profile) or ui_profiles.requires_input_receiver(profile)
                exchange = await send_ui_request(peer, record, profile, decision,
                                                 require_live=history is not None and (
                                                     action or version == HEADLESS_VERSION))
                if history is not None:
                    outcome = remember_ui(history, profile, decision, exchange)
            if history is None or version not in (3, HEADLESS_VERSION):
                continue
            control = history.console_control(profile, decision, exchange, outcome)
            if control is not None:
                selected, sources = control
                control_row = {"arguments": selected.request({}), "sources": sources}
                decision["consoleControl"] = control_row
                peer.response_timeout = 30
                reply = await send_ui_request(peer, record, selected, control_row, require_live=True)
                if version == HEADLESS_VERSION or ui_profiles.identity(profile) == ui_profiles.TEXT_SET:
                    remember_ui(history, selected, control_row, reply)
    finally:
        peer.response_timeout = original_timeout


def ui_decision(profile, advertised, history):
    if history is not None:
        return history.decision(profile, advertised)
    if profile.tool not in advertised:
        return {"status": "NOT_ADVERTISED"}
    return {"arguments": profile.request({}), "sources": []}


def remember_ui(history, profile, decision, exchange):
    outcome = ui_profiles.classify(profile, exchange, bindings={key: decision["arguments"][key]
                                   for key in profile.bound_fields}, side=history.side,
                                   phase="active", target_pid=history.pid)
    return history.remember(profile, decision, exchange, outcome)


async def active_fixture(peer, owned, program, project, evidence, token, record):
    receipt = project / f".ncd-entry-{token}.json"
    deadline = time.monotonic() + 22
    while time.monotonic() < deadline:
        (state_id, snapshot, _), (output_id, output, _) = [
            await application_call(peer, tool, args) for tool, args in FIXTURE_POLL
        ]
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
            retained_name = f"ncd-entry-{token}.json"
            shutil.copyfile(receipt, evidence / retained_name)
            record["target"] = {**row, "stateRequestId": state_id, "outputRequestId": output_id,
                                "receipt": retained_name, "program": str(program)}
            return
        await asyncio.sleep(.2)
    raise ValueError("could not establish an active, owned console fixture")


def fixture_launch(program, project, token, target_path):
    return {"program": str(program), "cwd": str(project), "pre_build": False, "stop_at_entry": False,
            "env": {ENTRY_RECEIPT: token, GENERATION_VARIABLE: token, "PATH": target_path}}


def output_request(token):
    return {"probe": {"kind": "output.since", "name": "fixture-output", "checkpoint": OUTPUT,
                      "required": [token], "regex": False, "max_matches": 1}}


@asynccontextmanager
async def preserve_primary(cleanup, *args):
    try:
        yield
    except BaseException as primary:
        try:
            await cleanup(*args)
        except (Exception, asyncio.CancelledError) as secondary:
            primary.add_note(f"{cleanup.__name__}: {type(secondary).__name__}: {secondary}")
        raise
    else:
        await cleanup(*args)


async def stop_fixture(peer, record):
    # An unanswered action may still have executed. Do not send further commands on that wire.
    if not record.get("uiTransportInterrupted") and "uiRefusalHaltRequestId" not in record:
        stop, reply, _ = await application_call(peer, "stop_debug", {})
        record["stopRequestId"] = stop
        install.require(reply.get("success") is True, f"fixture stop refused: {reply}")


async def observe_fixture(peer, owned, project, evidence, record, program, target_path, scenario):
    history = None
    if scenario == UI:
        owned_file = project / UI_FILE
        with owned_file.open("xb") as stream:
            stream.write(UI_FILE_CONTENT)
        shutil.copyfile(owned_file, evidence / UI_FILE)
        profiles = ui_profiles.build_profiles(owned_file)
        record["uiCalls"] = {}
        record["beforeUi"] = await plans.idle(peer)
        install.require(record["beforeUi"]["state"] == "idle", "UI history did not start idle")
        await ui_read_calls(peer, record, profiles, "idle")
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
    async with preserve_primary(stop_fixture, peer, record):
        await active_fixture(peer, owned, program, project, evidence, token, record)
        if scenario == UI:
            history = ui_profiles.ActiveHistory(record["side"], record["target"]["pid"])
            record["uiPrerequisites"] = history.facts
            await ui_read_calls(peer, record, profiles, "active", history)
            if record["uiCaptureVersion"] == HEADLESS_VERSION and history.stop_after is not None:
                record["uiRefusalHaltRequestId"] = history.stop_after
                return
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
    record["after"] = await plans.idle(peer)
    install.require(record["after"]["state"] == "idle", "debugger did not return to idle")
    if history is not None and history.stop_after is None:
        await ui_read_calls(peer, record, profiles, "afterStop")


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


async def capture_cell(root, evidence, inputs, scenario, side, family, *, reservation=None):
    from . import native_posix_active_smoke as active_smoke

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
    sdk = Path(inputs["buildSdk"])
    env = private_env(work, label, sdk, entry, native)
    env["NETCOREDBG_PATH"] = str(adapter)
    if reservation is not None:
        home = work / "home"
        install.require(env["HOME"] == str(home) and home.resolve(strict=True) == home
                        and not (home / ".netcoredbg-mcp").exists()
                        and not DISPLAY_ENV.intersection(env)
                        and not shutil.which("FlaUIBridge.exe", path=env["PATH"])
                        and not any("flaui" in member.lower() for member in inputs["packageMembers"]),
                        "headless receiver has an ambient bridge, desktop, or nonprivate home")
    timeout = REFERENCE_UI_TIMEOUT if scenario == UI and not native else 110
    if not native:
        env["PATH"] = os.pathsep.join(dict.fromkeys([*env["PATH"].split(os.pathsep), "/usr/bin", "/bin"]))
    # The adapter is born before any per-debuggee environment overrides apply.
    target_path = env["PATH"]
    record = {"side": side, "scenario": scenario, "cwd": str(work), "project": str(project),
              "command": args, "entrySha256": install.sha256(entry), "adapterSha256": install.sha256(adapter),
              "rows": {}, "cleanup": {}, "issues": [], "observerPid": os.getpid(),
              "serverPath": env["PATH"], "targetPath": target_path}
    frames = []
    try:
        if scenario == UI:
            install.require(not {"DISPLAY", "WAYLAND_DISPLAY", "FLAUI_BRIDGE_PATH"}.intersection(env),
                            "POSIX UI observer may not inherit a desktop or external bridge")
        if native:
            lookup = {name: shutil.which(name, path=env["PATH"]) for name in ("python", "python3", "py", "uv")}
            install.require(not any(lookup.values()), "candidate PATH exposes an interpreter")
            record["pythonPathProbe"] = {"directories": env["PATH"].split(os.pathsep), "lookups": lookup}
        else:
            setup = record["referenceSetup"] = {"dotnet": runtime_lookup(env, sdk), "dotnetRoot": env["DOTNET_ROOT"]}
            if scenario == UI:
                setup["bridgeSource"] = wheel_bridge_sources(entry, Path(inputs["wheel"]))
        owned = Owned(entry, adapter, program)
        with (folder / "stderr.txt").open("xb") as stderr:
            process = await asyncio.create_subprocess_exec(*args, cwd=work, env=env, stdin=-1, stdout=-1,
                                                           stderr=stderr, limit=4 * 1024 * 1024, **spawn_options())
            sampler = None

            async def stop_sampler():
                if sampler is not None:
                    sampler.cancel()
                    with suppress(asyncio.CancelledError):
                        await sampler

            async with preserve_primary(stop_sampler), preserve_primary(retire, process, owned, record["cleanup"]):
                owned.bind(process.pid)
                install.require(os.getpgid(process.pid) == process.pid, "stdio peer is not its own process group")
                sampler = asyncio.create_task(plans.sample(owned))
                peer = Peer(process, project)
                frames = peer.frames
                async with asyncio.timeout(timeout):
                    await negotiate(peer, side)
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
                    if reservation is not None:
                        record["uiCaptureVersion"] = HEADLESS_VERSION
                        record["headlessReceiver"] = receiver_binding(inputs, record, reservation["job"], reservation["scope"])
                    tools = set(await peer.load_tools())
                    required = {STATE}
                    if scenario == DIAGNOSTICS:
                        from . import native_darwin_diagnostic_controls as diagnostics
                        required.update(diagnostics.REQUIRED_TOOLS)
                    elif scenario in controls.TOOLS:
                        required.update(controls.TOOLS[scenario])
                    elif scenario == ACTIVE_SMOKE:
                        required.update(active_smoke.TOOLS)
                    elif scenario in FIXTURE_SCENARIOS:
                        required.update(FIXTURE_TOOLS)
                        if scenario == UI:
                            record["advertisedUiTools"] = sorted(name for name in tools if name.startswith("ui_"))
                        else:
                            required.update(("output_checkpoint", probes.VALIDATE_PROBE, probes.RUN_PROBE, plans.RESULT))
                    else:
                        required.update((plans.VALIDATE, plans.RUN, plans.RESULT))
                        if scenario == DIRECT:
                            required.add(state.DIRECT)
                        elif scenario == WRAPPERS:
                            required.update((probes.VALIDATE_PROBE, probes.RUN_PROBE))
                            if label.startswith("macos-"):
                                required.add(probes.STOP)
                    install.require(required <= tools, f"missing public routes: {sorted(required - tools)}")
                    if scenario == DIAGNOSTICS:
                        await diagnostics.capture(peer, project, folder, record, side=side)
                    elif scenario in controls.TOOLS:
                        await controls.capture(peer, project, folder, record, scenario)
                    elif scenario == ACTIVE_SMOKE:
                        await active_smoke.capture(peer, owned, project, folder, record, scenario,
                                                   program=program, target_path=target_path)
                    elif scenario in FIXTURE_SCENARIOS:
                        await observe_fixture(peer, owned, project, folder, record, program, target_path, scenario)
                    else:
                        await smoke(peer, owned, work, project, folder, record, scenario)
                    install.require(not peer.late_replies, "uncorrelated late replies")
    except (OSError, ValueError, TimeoutError, RuntimeError, LookupError, TypeError, psutil.Error) as exc:
        record["issues"].append(f"{type(exc).__name__}: {exc}")
        record["issues"].extend(getattr(exc, "__notes__", ()))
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
    install.require(json.dumps(exchange["request"]["params"], sort_keys=True) == json.dumps(
                    {"name": tool, "arguments": args}, sort_keys=True)
                    and exchange["response"] is not None, f"foreign or incomplete {tool} exchange")
    return exchange


def retained_fixture_receipt(folder, name, token):
    install.require(isinstance(token, str) and re.fullmatch(r"[0-9a-f]{32}", token) is not None,
                    "original fixture launch nonce is invalid")
    install.require(name == f"ncd-entry-{token}.json", "original fixture entry witness name differs")
    path = folder / name
    install.require(path.is_file() and not path.is_symlink(), "original fixture entry witness is missing or not owned")
    proof = load(path)
    install.require(isinstance(proof, dict) and proof.get("token") == token,
                    "original fixture entry witness token differs")
    return proof


def state_event(value):
    return value.get("event") if isinstance(value, dict) else value


def idle_witness(calls, witness):
    data, envelope = application(correlate(calls, witness["requestId"], STATE, {}))
    state = state_event(envelope.get("state"))
    return (witness.get("state") == state == "idle" and state_event(data.get("state", state)) == state
            and data.get("debuggeePid") is None and data.get("debuggeeAlive", False) is False
            and not (data.get("error") or envelope.get("error")))


def fixture_calls(frames):
    return {call["request"]["id"]: call for call in transactions(frames, single_session=True)}


def receiver_poll_ids(calls, record):
    target = record["target"]
    last_pair = (target["stateRequestId"], target["outputRequestId"])
    polls = tuple(ident for ident in calls if record["launchRequestId"] < ident <= last_pair[1])
    install.require(len(polls) % len(FIXTURE_POLL) == 0 and polls[-2:] == last_pair,
                    "foreign receiver operation: expected complete fixture poll pairs")
    for index, ident in enumerate(polls[:-2]):
        tool, args = FIXTURE_POLL[index % len(FIXTURE_POLL)]
        fixture_application(correlate(calls, ident, tool, args), tool)
    return polls


def replay_fixture(folder, record, *, calls=None):
    if calls is None:
        calls = fixture_calls(load(folder / "frames.json"))
    target = record["target"]
    start = record["launchRequestId"]
    halt = record.get("uiRefusalHaltRequestId")
    if halt is not None:
        install.require(record.get("uiCaptureVersion") in RECEIVER_VERSIONS and type(halt) is int
                        and next(reversed(calls), None) == halt and calls[halt]["response"] is not None
                        and "stopRequestId" not in record and "after" not in record
                        and "lastStateRequestId" not in target,
                        "MCP request followed the recorded receiver halt")
    install.require(type(start) is int and start in calls, "missing start_debug request ID")
    token = calls[start]["request"]["params"]["arguments"]["env"][ENTRY_RECEIPT]
    receipt = retained_fixture_receipt(folder, target["receipt"], token)
    start_args = fixture_launch(target["program"], record["project"], token, record["targetPath"])
    launch, _ = fixture_application(correlate(calls, start, "start_debug", start_args), "start_debug")
    install.require(launch.get("success") is True
                    and receipt["pid"] == target["pid"] and receipt["utcUnixMs"] >= record["launchEpochMs"]
                    and abs(receipt["writerStartUnixTicks"] / 10_000_000 - target["create_time"]) < 1,
                    "original fixture lifetime witness differs")
    target_rows = [row for row in record["cleanup"]["observed"] if row["role"] == "debuggee"]
    install.require(len(target_rows) == 1 and target_rows[0]["pid"] == target["pid"]
                    and target_rows[0]["create_time"] == target["create_time"], "target not bound to retained process tree")
    before = target["stateRequestId"]
    after = target.get("lastStateRequestId")
    state_tool, state_args = FIXTURE_POLL[0]
    for ident in (before,) if halt is not None else (before, after):
        snapshot, envelope = fixture_application(correlate(calls, ident, state_tool, state_args), state_tool)
        status = snapshot.get("state")
        reported = state_event(envelope.get("state", status))
        install.require(type(snapshot.get("debuggeePid")) is int and snapshot["debuggeePid"] == target["pid"]
                        and snapshot.get("debuggeeAlive") is True and status == reported and status in ACTIVE,
                        "raw state does not identify a live owned fixture")
    output_tool, output_args = FIXTURE_POLL[1]
    output, _ = fixture_application(correlate(calls, target["outputRequestId"], output_tool, output_args), output_tool)
    install.require(start < before < target["outputRequestId"]
                    and "NATIVE_PAUSE_READY" in output.get("output", "").splitlines(), "raw fixture window differs")
    if halt is not None:
        install.require(target["outputRequestId"] < halt, "receiver halt precedes its live fixture")
        return calls, output, receipt
    stop = record["stopRequestId"]
    stopped, _ = fixture_application(correlate(calls, stop, "stop_debug", {}), "stop_debug")
    install.require(target["outputRequestId"] < after < stop and stopped.get("success") is True,
                    "raw fixture window differs")
    final = record["after"]
    install.require(type(final["requestId"]) is int and stop < final["requestId"] and idle_witness(calls, final),
                    "raw fixture stop not idle")
    return calls, output, receipt


def advertised_ui(frames):
    pending, tools = set(), set()
    for frame in frames:
        msg = json.loads(frame["text"])
        if frame["direction"] == "sent" and msg.get("method") == "tools/list":
            pending.add(msg["id"])
        elif frame["direction"] == "received" and "method" not in msg and msg.get("id") in pending:
            pending.remove(msg["id"])
            for row in msg["result"]["tools"]:
                name = row["name"]
                install.require(name not in tools, "duplicate original catalog entry")
                tools.add(name)
    install.require(not pending and tools, "original catalog did not complete")
    return {name for name in tools if name.startswith("ui_")}


def ui_exchanges(folder, record, *, receiver_job_scope=None):
    inputs = load(folder.parent.parent / "inputs.json")
    platform = inputs["platform"]
    install.require(platform in PLATFORMS and isinstance(inputs["packageMembers"], dict)
                    and not any("flaui" in member.lower() for member in inputs["packageMembers"]),
                    "UI profiles require a POSIX package without a Windows bridge")
    version = record.get("uiCaptureVersion", 1)
    install.require(type(version) is int and version in (1, 2, 3, *RECEIVER_VERSIONS),
                    "unrecognized POSIX UI capture version")
    receiver = version in RECEIVER_VERSIONS
    headless = version in (2, 3, *RECEIVER_VERSIONS)
    frames = load(folder / "frames.json")
    if receiver:
        validate_receiver_binding(inputs, record, receiver_job_scope)
        calls, advertised = receiver_wire(frames, record["project"], record["side"])
    else:
        install.require("headlessReceiver" not in record and "uiRefusalHaltRequestId" not in record,
                        "receiver proof belongs to a different capture version")
        calls, advertised = fixture_calls(frames), advertised_ui(frames)
    calls, output, receipt = replay_fixture(folder, record, calls=calls)
    target = record["target"]
    facts = [json.loads(line.removeprefix(FACTS_PREFIX)) for line in output["output"].splitlines()
             if line.startswith(FACTS_PREFIX)]
    install.require(any(fact.get("pid") == target["pid"] and fact.get("generation") == receipt["token"]
                        for fact in facts), "original fixture output does not match the entry receipt")
    owned_file = folder / UI_FILE
    install.require(not owned_file.is_symlink() and owned_file.read_bytes() == UI_FILE_CONTENT,
                    "original file-dialog input differs")
    baseline = record["beforeUi"]
    before, launch = baseline["requestId"], record["launchRequestId"]
    install.require(type(before) is int and before < launch and idle_witness(calls, baseline),
                    "original UI history did not start idle")
    halt = record.get("uiRefusalHaltRequestId")
    if receiver:
        witness_ids = {before, launch, *receiver_poll_ids(calls, record)}
        if halt is None:
            witness_ids.update((target["lastStateRequestId"], record["stopRequestId"], record["after"]["requestId"]))
    phases = {"idle": (before, record["launchRequestId"]),
              "active": (target["outputRequestId"], halt + 1 if halt is not None else target["lastStateRequestId"])}
    if halt is None:
        phases["afterStop"] = (record["after"]["requestId"], sys.maxsize)
    else:
        install.require("afterStop" not in record["uiCalls"], "observation continued after its receiver halt")
    profiles = ui_profiles.build_profiles(PurePosixPath(record["project"]) / UI_FILE)
    install.require(sorted(advertised) == record["advertisedUiTools"], "original UI catalog differs")
    history = ui_profiles.ActiveHistory(record["side"], target["pid"], headless=headless, receiver_refusals=receiver)
    exchanges, request_ids = {}, set()
    last_path_refusal = archived_path_stop = None
    for phase, (first, last) in phases.items():
        if phase == "afterStop" and (history.stop_after is not None or archived_path_stop is not None):
            install.require(phase not in record["uiCalls"], "observation continued after its recorded halt")
            break
        captures = record["uiCalls"][phase]
        expected = ui_profiles.phase_profiles(profiles, phase, headless=headless,
                                              offscreen=version == HEADLESS_VERSION)
        install.require(captures.keys() == {ui_profiles.identity(profile) for profile in expected},
                        "missing or foreign UI profile")
        rows = exchanges[phase] = {}

        def take(profile, submitted, decision):
            nonlocal first
            ident = submitted.get("requestId")
            key = ui_profiles.identity(profile)
            install.require(type(ident) is int and first < ident < last and ident not in request_ids
                            and submitted == dict(decision, requestId=ident), f"{key}: UI request or its provenance differs")
            first = ident
            request_ids.add(ident)
            return correlate(calls, ident, profile.tool, decision["arguments"])

        for profile in expected:
            key = ui_profiles.identity(profile)
            submitted = captures[key]
            if phase == "active" and version == 2 and (last_path_refusal or archived_path_stop):
                # Older collectors stopped on this verified refusal. The recorded suffix
                # must still contain only omissions, and raw calls must all be attributed.
                stop = archived_path_stop or last_path_refusal
                recorded_omission = {"status": "NOT_SENT_AFTER_UNCERTAIN_ACTION", "requestId": stop}
                last_path_refusal = None
                if archived_path_stop is not None or submitted == recorded_omission:
                    install.require(submitted == recorded_omission, f"{key}: UI request or its recorded halt differs")
                    archived_path_stop = stop
                    rows[key] = {"status": "NOT_SENT_AFTER_PRE_DISPATCH_REFUSAL", "requestId": stop}
                    continue
            decision = ui_decision(profile, advertised, history if phase == "active" else None)
            primary = {name: value for name, value in submitted.items() if name != "consoleControl"}
            exchange = outcome = None
            if "arguments" not in decision:
                install.require(primary == decision, f"{key}: UI prerequisite decision differs")
                rows[key] = dict(decision)
            else:
                exchange = take(profile, primary, decision)
                if phase == "active":
                    prerequisite_evidence = {need: history.facts[need]["requestIds"] for need in profile.prerequisites}
                    backend_witness = (history.headless_tree_refusal if headless and (
                        ui_profiles.mutation(profile) or ui_profiles.requires_input_receiver(profile)) else None)
                    outcome = remember_ui(history, profile, decision, exchange)
                    if outcome == ui_profiles.FILE_DIALOG_PATH_REFUSAL:
                        last_path_refusal = primary["requestId"]
                else:
                    outcome = ui_profiles.classify(profile, exchange, bindings={}, side=history.side,
                                                   phase=phase, target_pid=None)
                row = rows[key] = {**primary, "status": outcome, "wireOutcome": wire_outcome(exchange)}
                if phase == "active":
                    if prerequisite_evidence:
                        row["prerequisiteEvidence"] = prerequisite_evidence
                    if backend_witness is not None:
                        row["backendAdmissionRequestId"] = backend_witness
                    platform_route = ui_profiles.platform_refusal(profile, exchange, history.side, outcome)
                    if platform_route is not None:
                        row["platformRefusal"] = platform_route
                if outcome == "CANDIDATE_INVOKE_CACHE_PRECONDITION":
                    row["failedFindRequestId"] = history.failed_find_request_id
            control = (history.console_control(profile, decision, exchange, outcome)
                       if version in (3, *RECEIVER_VERSIONS) and phase == "active" else None)
            install.require(("consoleControl" in submitted) == (control is not None),
                            f"{key}: console control admission differs")
            if control is not None:
                selected, sources = control
                control_row = submitted["consoleControl"]
                original = take(selected, control_row, {"arguments": selected.request({}), "sources": sources})
                control_outcome = ui_profiles.classify(selected, original, bindings={}, side=history.side,
                                                       phase=phase, target_pid=history.pid)
                if receiver or key == ui_profiles.TEXT_SET:
                    control_outcome = history.remember(selected, control_row, original, control_outcome)
                row = rows[key]["consoleControl"] = {
                    **control_row, "status": control_outcome, "wireOutcome": wire_outcome(original),
                }
                if key == ui_profiles.TEXT_SET:
                    route = ui_profiles.platform_refusal(selected, original, history.side, control_outcome)
                    if route is not None:
                        row["platformRefusal"] = route
    if receiver:
        install.require(witness_ids.isdisjoint(request_ids) and calls.keys() == witness_ids | request_ids,
                        "foreign receiver operation outside the original UI fixture sequence")
    else:
        install.require(request_ids == {ident for ident, call in calls.items()
                        if call["request"]["params"]["name"].startswith("ui_")}, "unattributed original UI request")
    install.require(record["uiPrerequisites"] == history.facts, "replayed live prerequisite values differ")
    install.require(not receiver or halt == history.stop_after, "receiver halt does not match the original wire")
    stop_reason = ("PRE_DISPATCH_REFUSAL" if archived_path_stop is not None else
                   "UNCERTAIN_ACTION" if history.stop_after is not None else None)
    return {"platform": platform, "captureVersion": version, "phases": exchanges,
            "prerequisites": history.facts, "stoppedAfterRequestId": archived_path_stop or history.stop_after,
            "stopReason": stop_reason}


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


def wire_outcome(exchange):
    reply = exchange["response"]
    if reply is None:
        return {"kind": "NO_REPLY"}
    if "error" in reply:
        return {"kind": "JSON_RPC_ERROR", "error": reply["error"]}
    result = reply.get("result")
    if not isinstance(result, dict):
        return {"kind": "UNRECOGNIZED_RESULT"}
    if result.get("isError", False) is not False:
        return {"kind": "MCP_TOOL_ERROR"}
    data, envelope = application(exchange)
    if not envelope or envelope.keys() == {"text"}:
        kind = "IMAGE_APPLICATION_UNVERIFIED" if ui_profiles.image_reply(exchange) else "UNRECOGNIZED_RESULT"
        return {"kind": kind}
    return {"kind": "APPLICATION", "error": refusal(exchange),
            **{key: data[key] for key in (
                "success", "status", "reason", "run_id", "final", "invalid_fields", "allowed_fields", "modifiers",
            ) if key in data},
            **({"state": envelope["state"]} if "state" in envelope else {})}


def original_outcomes(frames):
    outcomes = {}
    for exchange in transactions(frames, single_session=True):
        request = exchange["request"]
        ident = request["id"]
        install.require(ident not in outcomes, "reused request ID in original cell")
        outcomes[ident] = {"tool": request["params"]["name"], **wire_outcome(exchange)}
    return outcomes


def smoke_pairs(captures, outcomes):
    return {
        scenario: {
            "status": "BOTH_REPLAYED" if all(side in sides for side in SIDES) else "UNPAIRED",
            "originals": {side: outcomes[f"{scenario}/{side}"] for side in SIDES
                          if f"{scenario}/{side}" in outcomes},
        }
        for scenario, sides in captures.items() if scenario != UI
    }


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


def workbook(evidence, captures):
    from . import native_posix_active_smoke as active_smoke

    catalog = load(REFERENCE / "catalog.json")["catalog"]["tools"]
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
    for extra in (controls.profile_rows(captures), active_smoke.profile_rows(captures)):
        install.require(not rows.keys() & extra.keys() and extra.keys() <= expected, "conflicting smoke observations")
        rows.update(extra)
    ui = ui_workbook(catalog, captures.get(UI, {}))
    originals = {scenario: {side: {key: capture[key] for key in ("calls", "wire")}
                            for side, capture in sides.items()}
                 for scenario, sides in captures.items() if scenario != UI}
    return {**ui, "smokeProfiles": rows, "smokeScenarios": originals,
            "unresolvedSmokeProfiles": sorted(expected - rows.keys()),
            "remainingSmokeScope": ("Unselected grammar, cancellation, ownership, debugger, generated UI and media effects "
                                    "are unverified.")}


def console_observed(row, status=None):
    wire = row.get("wireOutcome", {})
    return (type(row.get("requestId")) is int and "arguments" in row
            and wire.get("kind") == "APPLICATION" and ui_profiles.active_state(wire.get("state"))
            and (status is None or row.get("status") == status))


def console_text_delta(rows):
    reference, candidate = (rows[side] for side in SIDES)
    explicit = candidate.get("consoleControl", {})
    return (console_observed(reference, "REFERENCE_WINDOWS_BACKEND_MISSING")
            and reference.get("platformRefusal") == "windows-backend"
            and console_observed(candidate, "CANDIDATE_REQUIRES_NEW_WRITE_ARGUMENT")
            and console_observed(explicit, "CANDIDATE_WINDOWS_BACKEND_UNAVAILABLE")
            and explicit.get("platformRefusal") == "windows-desktop-unavailable"
            and explicit["arguments"] == candidate["arguments"] | {"replacement_mode": "provider_value"}
            and explicit.get("sources") == [candidate.get("backendAdmissionRequestId"), candidate["requestId"]]
            and type(candidate.get("backendAdmissionRequestId")) is int
            and candidate["backendAdmissionRequestId"] < candidate["requestId"] < explicit["requestId"])


def console_disposition(profile, active):
    need = ui_profiles.console_resource(profile)
    if need is None and (not ui_profiles.requires_input_receiver(profile)
                         or ui_profiles.headless_receiver_probe(profile)):
        return None
    key = ui_profiles.identity(profile)
    requests = {side: active.get(side, {}).get(key, {}) for side in SIDES}
    if not any(row.get("status") == "UNMET_PREREQUISITES" for row in requests.values()):
        return None
    if need is not None:
        producers, guard = ui_profiles.console_resource_probes(profile, need)
        status = ui_profiles.CONSOLE_GUARD_OUTCOMES.get(need)
        sides = {}
        for side, row in requests.items():
            rows = active.get(side, {})
            refusals = {}
            for producer in producers:
                observed = rows.get(producer, {})
                if (console_observed(observed)
                        and observed.get("platformRefusal") in ui_profiles.EXACT_WINDOWS_REFUSALS[side]):
                    refusals[producer] = observed["requestId"]
            witness = {"producerRefusalRequestIds": refusals}
            guarded = rows.get(guard, {})
            if status is not None and console_observed(guarded, status):
                witness["emptyGuardRequestId"] = guarded["requestId"]
            control = row.get("consoleControl")
            if control is not None and console_observed(control, status):
                witness["failedProducerLookupRequestId"] = control["requestId"]
            blocked = (row.get("status") == "UNMET_PREREQUISITES" and need in row.get("missing", ())
                       and len(refusals) == len(producers)
                       and (guard is None or ("emptyGuardRequestId" in witness and
                            guarded["requestId"] < min(refusals.values())))
                       and (control is None or "failedProducerLookupRequestId" in witness))
            sides[side] = {**witness, "status": ("WINDOWS_PRODUCER_REFUSAL_OBSERVED" if blocked
                                                 else "PREREQUISITE_EVIDENCE_INCOMPLETE")}
        return {"resource": need, "sides": sides}
    note = {"status": "UNTESTED_WITHOUT_ISOLATED_INPUT_OR_DESKTOP",
            "requires": list(ui_profiles.windows_requirements(profile))}
    adjacent = ui_profiles.CONSOLE_RELATED_PROBES.get(profile.tool)
    for side in SIDES:
        sibling = active.get(side, {}).get(adjacent, {})
        if console_observed(sibling) and (
                sibling.get("platformRefusal") in ui_profiles.EXACT_WINDOWS_REFUSALS[side]
                or sibling.get("status") == "DRAG_CACHE_PREREQUISITE_OBSERVED"):
            note.setdefault("adjacentRouteObservations", {})[side] = {
                "profile": adjacent, "requestId": sibling["requestId"],
            }
    return note


def ui_workbook(catalog, captures):
    profiles = ui_profiles.build_profiles(Path(UI_FILE))
    inventory = ui_profiles.inventory(profiles, catalog)
    install.require(not any(inventory.values()), f"incomplete frozen UI profile inventory: {inventory}")
    tools = {name: row["inputSchema"]["properties"] for name, row in catalog.items() if name.startswith("ui_")}
    rows = {}
    tallies = {side: Counter() for side in SIDES}
    active_pairs = set()
    guarded = set()
    correlated = Counter()
    active_membership = {}
    deltas = {"CANDIDATE_EMPTY_MODIFIER_LEDGER", "CANDIDATE_INVOKE_CACHE_PRECONDITION",
              "CANDIDATE_REQUIRES_NEW_WRITE_ARGUMENT"}
    resolved = {"PAIRED_ACTIVE_GUARD_OBSERVED", "PAIRED_PLATFORM_REFUSALS_OBSERVED"}
    platforms = {cell["calls"]["platform"] for cell in captures.values() if "platform" in cell["calls"]}
    install.require(len(platforms) <= 1, "cannot pair POSIX UI cells from different platforms")
    active = {side: cell["calls"]["phases"]["active"] for side, cell in captures.items()}
    for profile in profiles:
        key = ui_profiles.identity(profile)
        originals, active_status = {}, {}
        for side in SIDES:
            if side not in captures:
                active_status[side] = "CELL_UNREPLAYED"
                continue
            cell = captures[side]
            phases = {phase: values[key] for phase, values in cell["calls"]["phases"].items() if key in values}
            originals[side] = {"wire": cell["wire"], "phases": phases}
            active_status[side] = phases["active"]["status"]
        delivered = set()
        for side in SIDES:
            status = active_status[side]
            tallies[side][status] += 1
            row = originals.get(side, {}).get("phases", {}).get("active", {})
            if "arguments" in row and status != "UNCORRELATED":
                delivered.add(side)
                correlated[side] += 1
        sides = set(active_status.values())
        if delivered == set(SIDES):
            active_pairs.add(key)
        active_rows = {side: original["phases"]["active"] for side, original in originals.items()}
        if key in active_pairs and len(sides) == 1 and sides <= ui_profiles.ACTIVE_GUARDS:
            status = "PAIRED_ACTIVE_GUARD_OBSERVED"
            guarded.add(key)
        elif key in active_pairs and key == ui_profiles.TEXT_SET and console_text_delta(active_rows):
            status = "PAIRED_PLATFORM_REFUSALS_OBSERVED"
        elif key in active_pairs and sides & deltas:
            status = "PAIRED_REQUESTS_UI_DELTA_OBSERVED"
        elif key in active_pairs and all(ui_profiles.credited_platform_refusal(side, row)
                                         for side, row in active_rows.items()):
            status = "PAIRED_PLATFORM_REFUSALS_OBSERVED"
        elif (key in active_pairs and ui_profiles.FILE_DIALOG_PATH_REFUSAL in sides
              and ui_profiles.credited_platform_refusal("reference", active_rows["reference"])):
            status = "PAIRED_DIFFERENT_PRE_DISPATCH_REFUSALS_OBSERVED"
        elif key in active_pairs and "PROTOCOL_OR_TOOL_ERROR" in sides:
            status = "PAIRED_REQUESTS_PROTOCOL_OR_TOOL_FAILURE"
        elif key in active_pairs:
            status = "PAIRED_REQUESTS_EFFECT_UNVERIFIED"
        elif sides & deltas:
            status = "ONE_SIDED_UI_DELTA_OBSERVED"
        else:
            status = "NO_PAIRED_ACTIVE_REQUEST"
        active_membership.setdefault(status, []).append(key)
        phase_guards = {}
        for phase in ("idle", "afterStop"):
            guards = {side: originals.get(side, {}).get("phases", {}).get(phase, {}).get("status") for side in SIDES}
            if any(value is not None for value in guards.values()):
                phase_guards[phase] = guards
        requirements = {}
        for need in ui_profiles.windows_requirements(profile):
            requirements[need] = {}
            for side in SIDES:
                witness = active_rows.get(side, {}).get("prerequisiteEvidence", {}).get(need)
                requirements[need][side] = ({"status": "OBSERVED", "requestIds": witness} if witness
                                            else {"status": "UNVERIFIED"})
        route = profile.route
        if key in ui_profiles.OFFSCREEN_ARGUMENTS and key in active_pairs:
            route = "offscreen-refusal"
        rows[key] = {"tool": profile.tool, "route": route, "windowsPrerequisites": requirements,
                     "operands": sorted(profile.arguments.keys() | set(profile.bound_fields)),
                     "preconditions": list(profile.prerequisites), "status": status,
                     "activeStatus": active_status, "lifetimeGuards": phase_guards, "originals": originals}
        disposition = console_disposition(profile, active)
        if disposition is not None:
            rows[key]["consoleDisposition"] = disposition
    return {
        "uiCases": rows,
        "uiProfileAccounting": {
            "schemaInventory": inventory, "plannedProfiles": len(profiles), "plannedTools": len(tools),
            "plannedOperands": sum(len(props) for props in tools.values()),
            "plannedDefaults": sum("default" in prop for props in tools.values() for prop in props.values()),
            "phasePlan": {phase: len(ui_profiles.phase_profiles(profiles, phase))
                          for phase in ("idle", "active", "afterStop")},
            "activeBySide": {side: dict(counts) for side, counts in tallies.items()},
            "correlatedActiveRequestsBySide": {side: correlated[side] for side in SIDES},
            "pairedActiveRequests": len(active_pairs), "pairedActiveGuardObservations": len(guarded),
            "activeMembership": {status: sorted(keys) for status, keys in active_membership.items()},
            "pairedPlatformRefusals": len(active_membership.get("PAIRED_PLATFORM_REFUSALS_OBSERVED", ())),
            "pairedDifferentPreDispatchRefusals": len(active_membership.get(
                "PAIRED_DIFFERENT_PRE_DISPATCH_REFUSALS_OBSERVED", ())),
            "captureVersions": {side: cell["calls"].get("captureVersion") for side, cell in captures.items()},
            "verifiedUiEffects": 0,
        },
        "unresolvedUiProfiles": sorted(key for key, row in rows.items() if row["status"] not in resolved),
        "untestedUiTools": sorted(tools),
        "uiLivePrerequisites": {side: {"wire": row["wire"], "observations": row["calls"]["prerequisites"],
                                       "stoppedAfterRequestId": row["calls"]["stoppedAfterRequestId"],
                                       "stopReason": row["calls"].get("stopReason")}
                                for side, row in captures.items()},
        "remainingUiScope": ("The console receipts prove only the observed guards, refusals and reply differences. "
                             "Windows effects need independent positive evidence from the owned Windows fixture. "
                             "Console dispositions locate producer refusals and separate safe missing-resource "
                             "controls from untested global routes. Neither an unsent request nor a missing-resource "
                             "control satisfies the live-resource profile."),
    }


def replay_ui_archive(archive: Path, *, diagnostic: bool) -> dict:
    """Recompute UI coverage using the independently known observer mode."""
    from hashlib import sha256
    from stat import S_ISLNK
    from zipfile import Path as ArchivePath

    from .native_posix_qualification import INTEL_COMPANION

    with ZipFile(archive) as zipped:
        names = zipped.namelist()
        install.require(len(names) == len(set(names)), "duplicate evidence member")
        evidence = ArchivePath(zipped, "behavior/")
        inputs = load(evidence / "inputs.json")
        report = load(evidence / "comparison.json")
        observer_mode = "diagnostic" if diagnostic else "qualification"
        binding = {key: inputs[key] for key in BINDING}
        install.require(report["mode"] == observer_mode and report["binding"] == binding and binding["platform"] in PLATFORMS
                        and inputs["wheelSha256"] == report["wheelSha256"] == DIGEST
                        and report["referenceRelease"] == RELEASE,
                        "retained UI evidence does not bind to the installed pair")
        captures = {}
        for side in SIDES:
            member = f"{UI}/{side}"
            folder = evidence / UI / side
            hashes = report["replayedCells"][member]
            original = report["uiOriginals"][side]["retained"]
            record = load(folder / "observations.json")
            expected_files = {"frames.json", "observations.json", "stderr.txt", UI_FILE, record["target"]["receipt"]}
            install.require(expected_files <= hashes.keys(), f"{member}: retained UI evidence incomplete")
            for name in sorted(expected_files):
                path = folder / name
                mode = zipped.getinfo(f"behavior/{member}/{name}").external_attr >> 16
                install.require(PurePosixPath(name).name == name and not S_ISLNK(mode)
                                and sha256(path.read_bytes()).hexdigest() == hashes[name],
                                f"{member}: substituted evidence member {name}")
                if name in ("frames.json", "observations.json", "stderr.txt"):
                    install.require(original[name] == {"member": f"{member}/{name}", "sha256": hashes[name]},
                                    f"{member}: mismatched original member identity")
            native = side == "candidate"
            expected_entry = inputs["hostSha256"] if native else report["referenceEntrySha256"]
            adapter = inputs["stockAdapterSha256"]
            if native and binding["platform"] == "macos-x64":
                adapter = inputs["packageMembers"][f"{INTEL_COMPANION}/netcoredbg"]
            fixture = PurePosixPath(inputs["project"]).parent / "bin/Debug/net8.0/NativePauseApp.dll"
            expected_command = [inputs["reference"] if side == "reference" else inputs["host"],
                                *(["--legacy-compat"] if side == "candidate" else []), "--project", record["project"]]
            install.require((record["side"], record["scenario"]) == (side, UI) and not record["issues"]
                            and record["entrySha256"] == expected_entry and record["command"] == expected_command
                            and record["adapterSha256"] == adapter and record["target"]["program"] == str(fixture)
                            and (not native or record["installedProcess"]["imageSha256"] == expected_entry)
                            and record["installedProcess"]["parentPid"] == record["observerPid"]
                            and record["installedProcess"]["cwd"] == record["cwd"],
                            f"{member}: substituted or incomplete installed process")
            validate_cleanup(record, binding["platform"].startswith("linux-"))
            calls = ui_exchanges(folder, record, receiver_job_scope=RECEIVER_JOB_SCOPES[observer_mode])
            captures[side] = {"wire": original["frames.json"], "calls": calls}
        catalog = load(REFERENCE / "catalog.json")["catalog"]["tools"]
        return {"binding": binding, "archiveSha256": install.sha256(archive), **ui_workbook(catalog, captures)}


def worker(root, evidence, scenario, side):
    inputs = load(evidence / "inputs.json")
    install.require(install.admit(inputs["platform"]) == root and evidence.resolve().is_relative_to(root)
                    and scenario in scenarios(inputs["platform"]) and side in SIDES, "foreign POSIX worker reservation")
    reservation = receiver_reservation(root, inputs, os.environ) if scenario == UI else None
    with (consumer_family() if sys.platform == "linux" else nullcontext(None)) as observe:
        asyncio.run(capture_cell(root, evidence, inputs, scenario, side, observe, reservation=reservation))


async def capture_installed(root: Path, inputs: dict, evidence: Path) -> dict:
    """Pair the prepared wheel and archive without rebuilding either. Return partial trace coverage."""
    from .native_assembled_candidate import Origin, require_consumer, verify_install
    from . import native_posix_active_smoke as active_smoke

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
              "stockAdapterSha256": inputs["stockAdapterSha256"], "status": "PARTIAL",
              "mode": os.environ["CANDIDATE_MODE"], "qualificationCredit": False, "cells": {}, "issues": {}}
    scope = os.environ["CANDIDATE_SCOPE"] if result["mode"] == "diagnostic" else None
    receiver_job_scope = (os.environ.get("GITHUB_JOB"), os.environ.get("CANDIDATE_SCOPE"))
    captures = {scenario: {} for scenario in scenarios(platform, scope)}
    outcomes = {}
    collection_failures = []
    try:
        for scenario in captures:
            logs = evidence / scenario
            logs.mkdir()
            for side in SIDES:
                folder = logs / side
                selected = f"{scenario}/{side}"
                timeout = REFERENCE_UI_TIMEOUT + 40 if scenario == UI and side == "reference" else 165
                try:
                    with (logs / f"{side}-worker.log").open("xb") as log:
                        try:
                            run = await asyncio.to_thread(subprocess.run, [sys.executable, "-B", "-m", __name__,
                                str(root), str(evidence), scenario, side], cwd=install.REPO, stdout=log,
                                stderr=subprocess.STDOUT, check=False, timeout=timeout)
                        finally:
                            if (folder / "observations.json").is_file():
                                result["cells"][selected] = replay.member(evidence, f"{selected}/observations.json")
                            retained = {name: replay.member(evidence, f"{selected}/{name}")
                                        for name in ("frames.json", "stderr.txt", "observations.json")
                                        if (folder / name).is_file()}
                            outcomes[selected] = {"retained": retained, "workerLog": replay.member(
                                evidence, f"{scenario}/{side}-worker.log")}
                            if "frames.json" in retained:
                                outcomes[selected]["wire"] = retained["frames.json"]
                                outcomes[selected]["calls"] = original_outcomes(load(folder / "frames.json"))
                    install.require(run.returncode == 0, f"{selected}: worker failed; see retained worker log")
                    record = load(folder / "observations.json")
                    install.require((record["side"], record["scenario"]) == (side, scenario)
                                    and record["entrySha256"] == (entry_sha if side == "reference" else inputs["hostSha256"]),
                                    f"{selected}: substituted peer evidence")
                    validate_cleanup(record, platform.startswith("linux-"))
                except (OSError, ValueError, LookupError, TypeError, subprocess.SubprocessError) as exc:
                    result["issues"][selected] = f"{type(exc).__name__}: {exc}"
                    collection_failures.append(selected)
                    continue
                try:
                    install.require(not record["issues"], "; ".join(record["issues"]))
                    if scenario in FIXTURE_SCENARIOS:
                        cell_project = root / "posix-profile-work" / scenario / side / "project"
                        companion = installed_intel_companion(platform, Path(inputs["host"])) if side == "candidate" else None
                        observed_adapter = companion.adapter if companion is not None else adapter
                        install.require(record["project"] == str(cell_project) and record["target"]["program"] == str(program)
                                        and record["adapterSha256"] == install.sha256(observed_adapter),
                                        f"{selected}: fixture or adapter evidence differs")
                    if scenario == DIAGNOSTICS:
                        outcomes[selected]["diagnostics"] = record["diagnosticOutcomes"]
                        continue
                    if scenario == UI:
                        calls = ui_exchanges(folder, record, receiver_job_scope=receiver_job_scope)
                    elif scenario == ACTIVE_SMOKE:
                        calls = await active_smoke.replay_cell(folder, record, platform)
                    elif scenario in controls.TOOLS:
                        calls = await controls.replay_cell(folder, record, platform)
                    else:
                        calls = smoke_replay(folder, record, platform, scenario, side)
                    captures[scenario][side] = {
                        "calls": calls, "wire": outcomes[selected]["wire"], "members": replay.members(folder),
                        "targetPid": record.get("target", {}).get("pid"),
                    }
                except (OSError, ValueError, LookupError, TypeError) as exc:
                    result["issues"][selected] = f"{type(exc).__name__}: {exc}"
        result.update(workbook(evidence, captures))
        install.require(not collection_failures, f"failed to collect or authenticate cells: {collection_failures}")
    except (OSError, ValueError, LookupError, TypeError, subprocess.SubprocessError) as exc:
        result["issues"]["observer"] = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        result["uiOriginals"] = {side: outcomes[f"{UI}/{side}"] for side in SIDES if f"{UI}/{side}" in outcomes}
        result["smokePairs"] = smoke_pairs(captures, outcomes)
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
