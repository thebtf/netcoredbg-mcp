"""Diagnose explicit provider replacement in installed peers on an isolated Windows worker."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path, PureWindowsPath

import psutil
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from .installed_reference_consumer import CLIENT, PROTOCOL, Wire, provenance
from .native_replacement_bootstrap import unpack
from .native_replacement_verify import require, save, sha256
from .native_target_binding_consumer import require_runner
from .native_window_discovery_runner import (
    exited_cleanly,
    fixture_runtime,
    installed_entry,
    managed,
    private_environment,
    wait_windows_processes,
)
from .provider_attach_consumer import provider_transition, read_app_report

MAINTAINED = "67d1a515a6c2cee5b89f1798de95542d86b7558c"
FIELD = {"action": "set_text", "automation_id": "providerAttachTarget"}
MODE = {"replacement_mode": "provider_value"}
LITERAL = "測試 Ж😀 e\u0301 {ENTER} ^+%"
RESTART_REFUSAL = {"status": "BLOCKED", "effect_state": "not_started", "verified": False,
                   "reason": "process_identity_unavailable"}
CASES = (
    ("missing-mode", {**FIELD, "text": "not written"}, "replacement_mode_required"),
    ("unicode", {**FIELD, **MODE, "text": LITERAL}, "verified"),
    ("read-only", {**FIELD, **MODE, "automation_id": "providerReadOnlyTarget", "text": "no change"}, "value_read_only"),
    ("absent", {**FIELD, **MODE, "automation_id": "providerAbsentTarget", "text": "no change"}, "target_unavailable"),
    ("unsupported", {**FIELD, **MODE, "automation_id": "providerAttachHeading", "text": "no change"}, "value_unsupported"),
    ("empty", {**FIELD, **MODE, "text": ""}, "verified"),
)


def field_result(data, before, after, text, reason):
    written = reason == "verified"
    expected = {"status": "PASS" if written else "BLOCKED", "effect_state": "completed" if written else "not_started",
                "verified": written, "reason": reason}
    require(data == expected, f"wrong provider result: {data!r}, expected {expected!r}")
    require(before.get("readOnlyWitness") == after.get("readOnlyWitness") == "read-only witness", "read-only field changed or absent")
    require(before.get("headingWitness") == after.get("headingWitness") == ["Provider attach fixture"], "heading is absent, ambiguous or changed")
    return provider_transition(before, after, text if written else before["target"])


async def sample(root, pid=None, after=0, *, replacing=None):
    async with asyncio.timeout(20):
        while True:
            row = read_app_report(root)
            if row and row["sequence"] > after and (row["pid"], row["processStartTicks"]) != replacing:
                require(pid is None or row["pid"] == pid, "receiver process changed")
                require(not row["exiting"], "receiver is exiting")
                return row
            await asyncio.sleep(.05)


class UnsafeToContinue(RuntimeError):
    """Ownership or cleanup was not confirmed; no next fixture may be started."""


@asynccontextmanager
async def attached_target(fixture, oracle, env, launched):
    if launched:
        yield None
        return
    process = await asyncio.create_subprocess_exec(str(fixture.with_suffix(".exe")), cwd=oracle, env=env)
    try:
        await sample(oracle, process.pid)
        yield process
    finally:
        (oracle / "exit.request").touch()
        try:
            code = await asyncio.wait_for(process.wait(), 12)
        except TimeoutError:
            process.kill()
            await process.wait()
            raise UnsafeToContinue("attached fixture required forced cleanup")
        if code != 0:
            raise UnsafeToContinue(f"fixture exit code {code}")

def check_stop(stopped, *, launched, published, native=False):
    idle = (stopped.get("state") == "idle" and stopped.get("data", {}).get("success") is True
            and "error" not in stopped)
    if launched or published:
        require(idle, f"stop did not complete: {stopped}")
    elif native and stopped.get("state") == "idle":
        require(idle and stopped.get("message") == "Debugger adapter stopped; CLR detach is unconfirmed.",
                f"wrong passive adapter stop: {stopped}")
    else:
        reason = stopped.get("error", "").lower()
        require("detach" in reason and "unconfirmed" in reason, f"unknown attach stop: {stopped}")


def checked_staging_parent(value):
    require(isinstance(value, str) and value == value.strip() and not any(char in value for char in "\0\r\n"),
            "missing or malformed measured staging parent")
    path = PureWindowsPath(value)
    require(path.is_absolute() and ".." not in path.parts, "measured staging parent is not an absolute Windows directory")
    return path


def staged_provider_adapter(image, debugger, parent):
    image = PureWindowsPath(image)
    return (image.parent.parent == parent
            and image.name.casefold() == PureWindowsPath(debugger).name.casefold()
            and re.fullmatch(r"\.native-passive-stage-[0-9a-f]{32}", image.parent.name) is not None)


STAGING_PARENT_QUERY = ("[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
                        "[Console]::Write([Environment]::GetFolderPath([Environment+SpecialFolder]::LocalApplicationData))")


def staging_parent(env, cwd):
    """Resolve the effective Windows staging root the way the installed peer resolves it.

    Resolve the shell on the runner, then run it headless in the peer's scrubbed
    environment and working directory.
    """
    profile = env.get("USERPROFILE")
    if profile and profile == env.get("LOCALAPPDATA") == env.get("TEMP"):
        # GetFolderPath verifies the known folder beneath the disposable profile.
        (Path(profile) / "AppData" / "Local").mkdir(parents=True, exist_ok=True)
    shell = shutil.which("pwsh")
    if shell is None:
        inbox = Path(os.environ.get("SystemRoot", "")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        require(inbox.is_absolute() and inbox.is_file(), "staging lookup shell is unavailable")
        shell = str(inbox)
    try:
        result = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-Command", STAGING_PARENT_QUERY],
            cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=30,
            creationflags=subprocess.CREATE_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError("staging lookup did not complete") from error
    require(result.returncode == 0 and result.stderr == b"", "staging lookup was not clean")
    try:
        value = result.stdout.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError("staging lookup is not UTF-8") from error
    return checked_staging_parent(value)


async def restart_field(call, oracle, peer, target, old, record, facts):
    (oracle / "helper.request").touch(exist_ok=False)
    response = await call("restart_debug", {"rebuild": False})
    require(response.get("data", {}).get("success") is True, f"restart did not complete: {response}")
    await asyncio.to_thread(target.wait, 10)
    before = await sample(oracle, replacing=(old["pid"], old["processStartTicks"]))
    require(before["processStartTicks"] != old["processStartTicks"] and
            (before["target"], before["sibling"]) == ("initial target", "initial sibling") and
            type(before.get("exitedHelperPid")) is int and before["exitedHelperPid"] > 0,
            "expected a fresh, ambiguous fixture generation")
    replacement = psutil.Process(before["pid"])
    require(replacement in peer.children(recursive=True), "replacement is not an owned fixture")
    record({"case": "restart", "before": before, "retired": old})
    refused = await call("ui_text", {**FIELD, **MODE, "text": "ambiguous replacement must remain unchanged"})
    after = await sample(oracle, replacement.pid, (await sample(oracle, replacement.pid))["sequence"])
    record({"case": "restart", "after": after})
    require(refused.get("data") == RESTART_REFUSAL, f"ambiguous generation did not refuse: {refused}")
    facts["restart"] = {"data": refused["data"], "retired": old, **provider_transition(before, after, "initial target")}
    return replacement, after


async def cells(session, oracle, fixture, launched, record, facts, peer, env, attached, read_fields, side, clipboard):
    published = side == "published"
    wire = session if isinstance(session, Wire) else None

    async def call(name, args):
        ident = {"requestId": wire.next_id} if wire else {}
        record({"method": "tools/call", "name": name, "arguments": args, **ident})
        try:
            async with asyncio.timeout(45):
                if wire:
                    response = await wire.request("tools/call", {"name": name, "arguments": args})
                else:
                    reply = await session.call_tool(name, args)
                    response = reply.model_dump(mode="json", by_alias=True, exclude_none=True)
            if not clipboard:
                record({"name": name, "result": response, **ident})
            require(response.get("isError") is not True, f"{name} protocol refusal")
            body = response.get("structuredContent")
            if body is None:
                body = json.loads(response["content"][0]["text"])
            return body.get("result", body)
        except Exception:
            if clipboard and name in ("ui_clipboard_read", "ui_clipboard_write"):
                raise ValueError(f"{name} failed; unverified reply not recorded") from None
            raise

    if launched:
        started = await call("start_debug", {"program": str(fixture), "cwd": str(fixture.parent), "pre_build": False,
            "stop_at_entry": False, "env": {k: env[k] for k in ("PROVIDER_ATTACH_ORACLE_DIR", "PROVIDER_TEXT_FIELD_PROOF", *CLIPBOARD_ENV) if k in env}})
    else:
        started = await call("attach_debug", {"process_id": attached.pid})
    require(started.get("data", {}).get("success") is True, f"could not start: {started}")
    if clipboard:
        record({"name": "start_debug" if launched else "attach_debug", "lifecycleReply": "started"})
    if attached:
        # Stock netcoredbg may stop on attach. Only resume this known, externally owned fixture.
        watermark = read_app_report(oracle)["sequence"]
        async with asyncio.timeout(20):
            resumed = False
            while read_app_report(oracle)["sequence"] <= watermark + 4:
                state = await call("get_debug_state", {})
                require(state["data"]["processId"] == attached.pid, "not the original attach target")
                if state["state"] == "stopped":
                    require(not resumed and state["data"].get("stopReason") != "exception", f"unexpected stop: {state}")
                    resumed = True
                    continued = await call("continue_execution", {})
                    require(continued["state"] == "running", f"could not resume: {continued}")
                await asyncio.sleep(.1)
    first = await sample(oracle, attached.pid if attached else None)
    require((first["target"], first["sibling"]) == ("initial target", "initial sibling"), "fixture not fresh")
    target = psutil.Process(first["pid"])
    require((target in peer.children(recursive=True)) == launched, "wrong target ownership")
    if wire:
        facts["receiver"] = {"sample": first, "image": target.exe()}
        if clipboard:
            actual = process_session(target)
            require(actual == int(env["PROVIDER_CLIPBOARD_SESSION"]), "clipboard receiver belongs to another session")
            facts["receiver"]["session"] = actual
        record({"ownedReceiver": facts["receiver"]})
    if read_fields is None:
        previous = first
        for label, arguments, expected in CASES:
            before = await sample(oracle, target.pid, previous["sequence"])
            provider_transition(previous, before, previous["target"])
            record({"case": label, "before": before})
            body = await call("ui_text", arguments)
            watermark = (await sample(oracle, target.pid))["sequence"]
            after = await sample(oracle, target.pid, watermark)
            record({"case": label, "after": after})
            facts[label] = {"data": body.get("data"), **field_result(body.get("data"), before, after, arguments["text"], expected)}
            previous = after
        last = previous
        if launched and os.environ["PARITY_MODE"] == "qualification":
            target, last = await restart_field(call, oracle, peer, target, last, record, facts)
    else:
        last = await read_fields(call, sample, oracle, target.pid, first, record, facts)
    stopped = await call("stop_debug", {})
    check_stop(stopped, launched=launched, published=published, native=side == "native")
    if clipboard:
        record({"name": "stop_debug", "lifecycleReply": "stopped" if launched or published else "detach-unconfirmed"})
    if read_fields is None:
        inactive = await call("ui_text", {**FIELD, **MODE, "text": "after stop"})
        require(inactive.get("data") == {"status": "BLOCKED", "effect_state": "not_started", "verified": False, "reason": "no_active_session"}, f"retired target accepted: {inactive}")
        facts["inactive"] = inactive["data"]
    if attached:
        after = await sample(oracle, attached.pid, (await sample(oracle, attached.pid))["sequence"])
        facts["retired"] = provider_transition(last, after, last["target"])
        if wire:
            record({"retiredReceiver": facts["retired"]})
    else:
        await asyncio.to_thread(target.wait, 10)
        if wire:
            require(not target.is_running(), "launched receiver still running after stop")
            record({"exitedReceiver": {"pid": last["pid"], "birth": last["processStartTicks"]}})


CLIPBOARD_ENV = ("GITHUB_ACTIONS", "GITHUB_JOB", "GITHUB_REPOSITORY", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT",
                 "RUNNER_TEMP", "RUNNER_ENVIRONMENT", "PROVIDER_CLIPBOARD_SESSION", "PROVIDER_CLIPBOARD_STATION")


def provider_schemas(side, clipboard):
    from .installed_python_reference import REFERENCE

    names = ("ui_clipboard_read", "ui_clipboard_write") if clipboard else ("ui_text",)
    tools = json.loads((REFERENCE / "catalog.json").read_text(encoding="utf-8"))["catalog"]["tools"]
    wanted = {name: tools[name]["inputSchema"] for name in names}
    if not clipboard and side in ("native", "maintained"):
        wanted["ui_text"]["properties"]["replacement_mode"] = {
            "anyOf": [{"type": "string"}, {"type": "null"}], "default": None, "title": "Replacement Mode",
        }
    return wanted


def process_session(process):
    import ctypes
    from ctypes import wintypes

    query = ctypes.WinDLL("kernel32", use_last_error=True).ProcessIdToSessionId
    query.argtypes = (wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))
    query.restype = wintypes.BOOL
    session = wintypes.DWORD()
    if not query(process.pid, ctypes.byref(session)):
        if not process.is_running():
            return None
        raise ctypes.WinError(ctypes.get_last_error())
    return session.value if process.is_running() else None


async def finish_cell(watcher, driver, existing, inventory, facts, output, label, staging=None):
    observer_error = None
    if watcher is not None:
        watcher.cancel()
        try:
            await watcher
        except asyncio.CancelledError:
            pass
        except Exception as error:
            observer_error = error
    try:
        remaining, waits = await wait_windows_processes(inventory, inventory)
        unknown = [p.pid for p in driver.children() if p not in existing and p.is_running()]
        observed = {"observed": list(inventory.values()), "waits": waits, "newDirectChildren": unknown}
        if staging is not None:
            observed["stagingParent"] = str(staging)
        save(output / f"{label}-processes.json", observed)
        save(output / f"{label}-fields.json", facts)
    except Exception as error:
        raise UnsafeToContinue(f"{label} cleanup could not be checked") from error
    if remaining or unknown:
        raise UnsafeToContinue(f"{label} cleanup unconfirmed: {remaining}, {unknown}") from observer_error
    if observer_error is not None:
        raise UnsafeToContinue(f"{label} process observation failed; inventory may be incomplete") from observer_error


@asynccontextmanager
async def provider_client(server, err, proof):
    if proof is None:
        async with stdio_client(server, errlog=err) as (reader, writer), ClientSession(reader, writer) as client:
            yield client
        return
    async with managed([server.command, *server.args], server.cwd, server.env, err, proof) as (process, _):
        # Keep only references and validated clipboard replies, never unrestricted clipboard bytes.
        yield Wire(process, response_timeout=45)


async def run_cell(side, lifecycle, command, env, debugger, bridge, fixture, root, output, *, read_fields=None,
                   expect_ui_helper=True, clipboard=False, integrated=False, clipboard_admission=None):
    label = f"{side}-{lifecycle}"
    oracle = root / label
    oracle.mkdir()
    facts, inventory = {}, {}
    child_env = {**env, "PROVIDER_ATTACH_ORACLE_DIR": str(oracle), "PROVIDER_TEXT_FIELD_PROOF": "read" if read_fields else "1"}
    if clipboard:
        require(read_fields is not None, "clipboard proof must not run provider replacement")
        clipboard_env = {k: os.environ[k] for k in CLIPBOARD_ENV[:-2]}
        if integrated:
            require(clipboard_admission is not None, "missing integrated clipboard admission")
            session = clipboard_admission["sessionId"]
            require(process_session(psutil.Process()) == session, "clipboard driver left the admitted console session")
            clipboard_env.update(PROVIDER_CLIPBOARD_SESSION=str(session),
                                 PROVIDER_CLIPBOARD_STATION=clipboard_admission["station"])
        else:
            clipboard_env.update({k: os.environ[k] for k in CLIPBOARD_ENV[-2:]})
        child_env.update(clipboard_env, PROVIDER_TEXT_FIELD_PROOF="clipboard")
    server = StdioServerParameters(command=str(command[0]), args=list(map(str, command[1:])), cwd=fixture.parent, env=env)
    launched = lifecycle == "launch"
    implementation = side.split("-", 1)[0]
    staged = integrated and implementation == "native" and not launched
    staging = staging_parent(env, fixture.parent) if staged else None
    peer_cleanup = {} if integrated else None
    async with attached_target(fixture, oracle, child_env, launched) as attached:
        with (output / f"{label}.jsonl").open("x", encoding="utf-8") as stream, (output / f"{label}.stderr").open("w", encoding="utf-8") as err:
            client = None

            def record(row):
                if integrated and ("reply" in row or "lifecycleReply" in row):
                    row = {**row, "requestId": client.next_id - 1}
                print(json.dumps(row, ensure_ascii=True), file=stream, flush=True)

            driver, peer, watcher = psutil.Process(), None, None
            existing = set(driver.children())
            try:
                async with provider_client(server, err, peer_cleanup) as client:
                    roots = [p for p in driver.children() if p not in existing and Path(p.exe()).samefile(command[0])]
                    require(len(roots) == 1, f"failed to identify {label} stdio peer")
                    peer = roots[0]
                    def inspect():
                        try:
                            children = peer.children(recursive=True)
                        except psutil.NoSuchProcess:
                            children = []
                        for p in [peer, *children]:
                            if p not in inventory:
                                try:
                                    row = {"pid": p.pid, "birth": p.create_time(), "image": p.exe()}
                                    if staged and staged_provider_adapter(row["image"], debugger, staging):
                                        row["sha256"] = sha256(Path(row["image"]))
                                    if clipboard and (p == peer or (bridge and Path(row["image"]) == bridge)):
                                        actual = process_session(p)
                                        if actual is None:
                                            continue
                                        row["session"] = actual
                                        require(actual == int(child_env["PROVIDER_CLIPBOARD_SESSION"]),
                                                "clipboard peer or helper belongs to another session")
                                    inventory[p] = row
                                except psutil.NoSuchProcess:
                                    pass
                    async def watch():
                        while peer.is_running():
                            inspect()
                            await asyncio.sleep(.04)
                    inspect()
                    watcher = asyncio.create_task(watch())
                    async with asyncio.timeout(30):
                        if integrated:
                            hello = await client.request("initialize", {"protocolVersion": PROTOCOL,
                                "clientInfo": CLIENT, "capabilities": {}})
                            require(hello.get("protocolVersion") == PROTOCOL, "MCP protocol negotiation failed")
                            await client.send(method="notifications/initialized", params={})
                        else:
                            hello = (await client.initialize()).model_dump(mode="json", by_alias=True, exclude_none=True)
                    record({"initialize": hello})
                    if integrated or read_fields is not None:
                        wanted = provider_schemas(side.split("-", 1)[0], clipboard)
                        if integrated:
                            catalog, _, _ = await client.catalog("tools/list", "tools", "name")
                            matches = [(name, catalog[name]["inputSchema"]) for name in wanted if name in catalog]
                        else:
                            cursor, matches, cursors = None, [], set()
                            while True:
                                page = await client.list_tools(cursor=cursor)
                                matches.extend((tool.name, tool.inputSchema) for tool in page.tools if tool.name in wanted)
                                cursor = page.nextCursor
                                if not cursor:
                                    break
                                require(cursor not in cursors, "repeated tool catalog cursor")
                                cursors.add(cursor)
                        record({"schemas": matches})
                        require(len(matches) == len(wanted) and dict(matches) == wanted, "missing or incompatible advertised tool schema")
                    await cells(client, oracle, fixture, launched, record, facts, peer, child_env, attached, read_fields, implementation, clipboard)
                if attached:
                    (oracle / "post-close.marker").touch()
                    after = await sample(oracle, attached.pid, (await sample(oracle, attached.pid))["sequence"])
                    require(after["lifecycle"] == "post-close" and attached.returncode is None, "attach target did not survive client close")
                    facts["postClose"] = provider_transition(facts["retired"]["after"], after, facts["retired"]["after"]["target"])
                    if integrated:
                        record({"postCloseReceiver": facts["postClose"]})
            except BaseException as error:
                record({"failure": repr(error)})
                raise
            finally:
                await finish_cell(watcher, driver, existing, inventory, facts, output, label, staging)
    exit_record = {"peer": peer_cleanup,
                   "attached": {"pid": attached.pid, "exitCode": attached.returncode} if attached else None}
    if staged:
        adapters = [row for row in inventory.values() if staged_provider_adapter(row["image"], debugger, staging)]
        require(len(adapters) == 1 and adapters[0].get("sha256") == sha256(debugger),
                f"missing or changed staged stock adapter in {label}")
        adapter = adapters[0]
        try:
            Path(adapter["image"]).parent.lstat()
        except FileNotFoundError:
            exit_record["attachedAdapter"] = {**adapter, "stageRemoved": True}
        else:
            raise ValueError(f"passive adapter stage survived in {label}")
    if integrated:
        require(exited_cleanly(peer_cleanup), f"{label} did not drain on MCP input EOF")
        save(output / f"{label}-exit.json", exit_record)
    images = {Path(p["image"]) for p in inventory.values()}
    if not staged:
        require(debugger in images, f"missing stock adapter in {label}")
    if bridge is None:
        require(not any(p.name.lower() == "flauibridge.exe" for p in images), f"unexpected bridge in {label}")
    elif expect_ui_helper:
        require(bridge in images, f"missing selected helper in {label}: {images}")
    if implementation == "native":
        require(not any(p.name.lower().startswith(("python", "pypy")) for p in images), "native peer invoked Python")
    return {name: row["data"] for name, row in facts.items() if isinstance(row, dict) and "data" in row}


def provider_locations(name):
    require_runner(os.environ["GITHUB_SHA"])
    scratch = Path(os.environ["PARITY_SCRATCH"]).resolve(strict=True)
    require(scratch == Path(os.environ["RUNNER_TEMP"]).resolve(strict=True) / f"native-replacement-{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}", "wrong run scratch")
    if os.environ["PARITY_MODE"] != "qualification":
        return scratch, scratch, scratch / "provider-fields", scratch
    require(os.environ["PARITY_CARD"] == "NCD-033" and os.environ["GITHUB_JOB"] == "parity", "wrong qualification owner")
    group = scratch / "provider-qualification"
    work = group / name
    work.mkdir()
    return scratch, work, scratch / "evidence" / name, group / ("maintained" if name == "writes" else "published")


def main():
    sha = os.environ["GITHUB_SHA"]
    scratch, work, output, ref = provider_locations("writes")
    output.mkdir()
    package = Path(os.environ["PARITY_PACKAGE"]).resolve(strict=True)
    debugger = Path(os.environ["PARITY_DEBUGGER"]).resolve(strict=True)
    wheel = Path(os.environ["PROVIDER_REFERENCE_WHEEL"]).resolve(strict=True)
    fixture = scratch / "ProviderAttachFixture" / "ProviderAttachFixture.dll"
    reference_bridge = ref / "maintained-bridge" / "FlaUIBridge.exe"
    for item in (wheel, package, debugger, fixture, reference_bridge):
        require(item.resolve(strict=True).is_relative_to(scratch), "input outside run scratch")
    require(os.environ["PROVIDER_REFERENCE_SHA"] == MAINTAINED, "wrong maintained provider revision")
    native = unpack(package, work / "installed-native")
    native_bridge = native.parent / "bridge" / "FlaUIBridge.exe"
    runtime = fixture_runtime(Path(shutil.which("dotnet")).resolve(strict=True), work / "fixture-runtime")
    save(output / "identity.json", {"sha": sha, "referenceSource": MAINTAINED, "reference": provenance(wheel),
        "packageSha256": sha256(package), "hostSha256": sha256(native), "bridgeSha256": sha256(native_bridge),
        "referenceBridgeSha256": sha256(reference_bridge), "adapterSha256": sha256(debugger), "fixtureSha256": sha256(fixture)})
    reference = Path(sys.prefix) / "Scripts" / "netcoredbg-mcp.exe"
    pairs, failures = {}, {}
    for side, executable, bridge in (("native", native, native_bridge), ("maintained", reference, reference_bridge)):
        workspace = work / f"{side}-home"
        workspace.mkdir()
        env = private_environment(workspace, executable, debugger, bridge if side == "maintained" else None, runtime)
        if side == "native":
            require(not shutil.which("python", path=env["PATH"]), "candidate PATH resolves Python")
            command, env = installed_entry(native, env, fixture, native_bridge, output / "native-setup.json")
        else:
            command = [str(reference), "--project", str(fixture.parent)]
        for lifecycle in ("launch", "attach"):
            try:
                pair = asyncio.run(run_cell(side, lifecycle, command, env, debugger, bridge, fixture, workspace, output))
            except UnsafeToContinue:
                raise
            except Exception as error:
                failures[f"{side}-{lifecycle}"] = repr(error)
                save(output / f"{side}-{lifecycle}-failure.json", {"error": repr(error)})
                print(f"PROVIDER_FIELDS_FAILED {side} {lifecycle}: {error!r}", flush=True)
                continue
            pairs.setdefault(lifecycle, {})[side] = pair
            print(f"PROVIDER_FIELDS {side} {lifecycle}: {len(pair)} field cases witnessed and peer exited", flush=True)
    require(not failures, f"installed provider field failures: {failures}")
    for lifecycle in ("launch", "attach"):
        require(pairs[lifecycle]["native"] == pairs[lifecycle]["maintained"], f"{lifecycle} installed results differ")
    save(output / "compared.json", pairs)


if __name__ == "__main__":
    main()
