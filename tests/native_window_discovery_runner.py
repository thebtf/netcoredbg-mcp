"""Run the released and native discovery journeys on the same disposable runner."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import shutil
import subprocess
import tempfile
from contextlib import ExitStack, asynccontextmanager, nullcontext
from pathlib import Path

import psutil

from .installed_python_reference import (
    REFERENCE,
    compare,
    fetch_wheel,
    install_and_capture,
    release_dependencies,
)
from .installed_reference_consumer import PROTOCOL
from .native_replacement_bootstrap import unpack
from .native_replacement_probe import RecordingWire, environment
from .native_replacement_verify import identity, load, require, save, sha256
from .native_target_binding_consumer import require_runner
from .native_window_discovery_consumer import DECOY_EXIT_SEQUENCE, publish_fixture_command
from .native_window_discovery_receipt import (
    CARD,
    CASES,
    FRAMEWORKS,
    TOOLS,
    profiles,
    receipt,
    write_evidence,
)


def fixture_runtime(installed_dotnet, directory, *, major=8):
    directory.mkdir()
    cli = directory / installed_dotnet.name
    shutil.copyfile(installed_dotnet, cli)
    for relative in (
        Path("host/fxr"),
        Path("shared/Microsoft.NETCore.App"),
        Path("shared/Microsoft.WindowsDesktop.App"),
    ):
        versions = [
            p
            for p in (installed_dotnet.parent / relative).glob(f"{major}.*")
            if p.is_dir() and all(x.isdecimal() for x in p.name.split("."))
        ]
        require(versions, f".NET {major} runtime component missing: {relative}")
        version = max(versions, key=lambda p: tuple(map(int, p.name.split("."))))
        shutil.copytree(version, directory / relative / version.name)
    result = subprocess.run(
        [cli, "--list-sdks"],
        cwd=directory,
        env={**os.environ, "DOTNET_MULTILEVEL_LOOKUP": "0"},
        capture_output=True,
        check=True,
        timeout=15,
    )
    require(not result.stdout.strip(), "fixture runtime can still build the release bridge")
    return cli


def installed_entry(host, env, fixture, expected_bridge, output):
    retain_exit = os.environ.get("PARITY_MODE") == "grid-row-gestures"
    exit_path = output.with_name(output.stem + "-exit.json")
    try:
        setup = subprocess.run(
            [host, "--legacy-compat", "--setup"],
            cwd=fixture.parent,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=60,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired as exc:
        if retain_exit:
            save(exit_path, {"exitCode": None, "timeout": True,
                "stdoutHex": (exc.stdout or b"").hex(), "stderrHex": (exc.stderr or b"").hex()})
        raise
    if retain_exit:
        save(exit_path, {"exitCode": setup.returncode, "timeout": False,
            "stdoutHex": setup.stdout.hex(), "stderrHex": setup.stderr.hex()})
    require(
        setup.returncode == 0,
        f"native setup failed: {setup.stderr.decode(errors='replace')[-800:]}",
    )
    config = json.loads(setup.stdout)
    command, emitted = read_installed_entry(config, host, Path(env["NETCOREDBG_PATH"]), expected_bridge)
    save(output, config)
    return command, {**env, **emitted}


def read_installed_entry(config, host, adapter, expected_bridge):
    entry = config["mcpServers"]["netcoredbg"]
    require(Path(entry["command"]).resolve(strict=True) == host, "setup selected another host")
    require(
        entry["args"] == ["--legacy-compat", "--project-from-cwd"],
        "setup did not select the released client surface",
    )
    emitted = entry["env"]
    require(
        set(emitted) <= {"NETCOREDBG_PATH", "FLAUI_BRIDGE_PATH"}
        and Path(emitted["NETCOREDBG_PATH"]) == adapter,
        "setup selected another adapter",
    )
    bridge = emitted.get("FLAUI_BRIDGE_PATH")
    require(
        (Path(bridge) if bridge else None) == expected_bridge, "setup selected the wrong bridge"
    )
    return [entry["command"], *entry["args"]], emitted


def private_environment(workspace, host, debugger, bridge, dotnet):
    env = environment(workspace, host, debugger)
    for key in ("GITHUB_ACTIONS", "RUNNER_ENVIRONMENT", "GITHUB_REPOSITORY"):
        if key in os.environ:
            env[key] = os.environ[key]
    env.update(
        DOTNET_ROOT=str(dotnet.parent),
        DOTNET_ROOT_X64=str(dotnet.parent),
        DOTNET_MULTILEVEL_LOOKUP="0",
        DOTNET_CLI_HOME=str(workspace),
        DOTNET_NOLOGO="1",
        DOTNET_CLI_TELEMETRY_OPTOUT="1",
    )
    env["PATH"] += os.pathsep + str(dotnet.parent)
    if bridge is not None:
        env["FLAUI_BRIDGE_PATH"] = str(bridge)
    return env


_WAIT_ACCESS = 0x00100000 | 0x1000  # SYNCHRONIZE | QUERY_LIMITED_INFORMATION


class _ProcessInventory(dict):
    def __init__(self):
        super().__init__()
        self.handles = {}
        self.cleanup = ExitStack()

    def retain(self, process):
        import _winapi

        handle = None
        try:
            handle = _winapi.OpenProcess(_WAIT_ACCESS, False, process.pid)
            if psutil.Process(process.pid).create_time() == self[process]["birth"]:
                self.handles[process] = handle
                self.cleanup.callback(_winapi.CloseHandle, handle)
        except (OSError, psutil.NoSuchProcess, psutil.AccessDenied):
            # Without a verified handle the final PID check must still establish retirement.
            return
        finally:
            if handle is not None and process not in self.handles:
                _winapi.CloseHandle(handle)


def _terminate_child(process, birth):
    import _winapi

    try:
        handle = _winapi.OpenProcess(_WAIT_ACCESS | 0x0001, False, process.pid)  # PROCESS_TERMINATE
        try:
            if (psutil.Process(process.pid).create_time() != birth
                    or _winapi.WaitForSingleObject(handle, 0) != _winapi.WAIT_TIMEOUT):
                return False
            _winapi.TerminateProcess(handle, 1)
            return True
        finally:
            _winapi.CloseHandle(handle)
    except (OSError, psutil.NoSuchProcess, psutil.AccessDenied):
        return False


def _confirm_windows_wait(processes, inventory):
    """Classify each observed incarnation independently; inaccessible is not gone."""
    import _winapi

    remaining, evidence = [], []
    retained = inventory.handles if isinstance(inventory, _ProcessInventory) else {}
    for process in processes:
        record = dict(inventory.get(process, {"pid": process.pid}))
        handle = retained.get(process)
        try:
            if handle is None:
                handle = _winapi.OpenProcess(_WAIT_ACCESS, False, process.pid)
                birth = psutil.Process(process.pid).create_time()
            else:
                birth = record["birth"]
            status = _winapi.WaitForSingleObject(handle, 0)
            record["current_birth"] = birth
            if record.get("birth") not in (None, birth):
                record["state"] = "pid_reused"
            elif status == _winapi.WAIT_OBJECT_0:
                record.update(state="exited", exit_code=_winapi.GetExitCodeProcess(handle))
            elif status == _winapi.WAIT_TIMEOUT:
                record["state"] = "running"
            else:
                record.update(state="unknown", wait_result=status)
        except psutil.NoSuchProcess:
            record["state"] = "gone"
        except (OSError, psutil.AccessDenied) as error:
            # No such PID (ERROR_INVALID_PARAMETER) is distinct from missing rights.
            record.update(state="gone" if handle is None and getattr(error, "winerror", None) == 87 else "unknown",
                          error=getattr(error, "winerror", None) or type(error).__name__)
        finally:
            if handle is not None and process not in retained:
                _winapi.CloseHandle(handle)
        if record["state"] not in ("exited", "gone", "pid_reused"):
            remaining.append(process)
        evidence.append(record)
    return remaining, evidence


async def wait_windows_processes(processes, inventory, *, timeout=5):
    pending, evidence = list(processes), {}
    clock = asyncio.get_running_loop()
    deadline = clock.time() + timeout
    while pending:
        sampled = pending
        pending, rows = _confirm_windows_wait(sampled, inventory)
        evidence.update(zip(sampled, rows, strict=True))
        remaining = deadline - clock.time()
        if not pending or remaining <= 0:
            break
        await asyncio.sleep(min(0.08, remaining))
    return pending, list(evidence.values())


def exited_cleanly(row):
    return (isinstance(row, dict) and type(row.get("pid")) is int and row["pid"] > 0
            and type(row.get("exit_code")) is int and row["exit_code"] == 0
            and row.get("forced") is False and type(row.get("remaining_observed_processes")) is int
            and row["remaining_observed_processes"] == 0)


@asynccontextmanager
async def managed(command, cwd, env, stderr, proof, *, decoy_dir=None, on_eof=None):
    is_peer = decoy_dir is None
    proc = await asyncio.create_subprocess_exec(
        *command,
        cwd=cwd,
        env=env,
        stdin=-1 if is_peer else subprocess.DEVNULL,
        stdout=-1 if is_peer else subprocess.DEVNULL,
        stderr=stderr,
        limit=8 * 1024**2,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    owner = psutil.Process(proc.pid)
    seen = {owner}
    images = set()
    inventory = _ProcessInventory()
    waits = {}

    def observe():
        if owner.is_running():
            try:
                seen.update(owner.children(recursive=True))
            except psutil.NoSuchProcess:
                pass
        for process in tuple(seen):
            if process.is_running():
                try:
                    image = process.exe()
                    images.add(image)
                    if process not in inventory:
                        inventory[process] = {"pid": process.pid, "birth": process.create_time(),
                                              "parent": process.ppid(), "image": Path(image).name, "imagePath": image}
                        if process != owner:
                            inventory.retain(process)
                except psutil.NoSuchProcess:
                    pass

    async def watch():
        while True:
            observe()
            await asyncio.sleep(0.08)

    monitor = asyncio.create_task(watch())

    async def retire():
        forced = False
        remaining = None
        proof.update(pid=owner.pid, wait_outcomes=waits)
        try:
            observe()
            if not is_peer and proc.returncode is None:
                tmp = decoy_dir / "exit.tmp"
                # The reserved exit sequence is the only command the runner ever writes here;
                # it is above every sample the consumer can ask for.
                save(tmp, {"seq": DECOY_EXIT_SEQUENCE, "action": "exit"})
                publish_fixture_command(tmp, decoy_dir / "decoy.command.json")
            if proc.stdin is not None:
                proc.stdin.close()
            tail, _ = await asyncio.wait_for(proc.communicate(), 20)
            if tail and tail.strip():
                try:
                    require(on_eof is not None, "unexpected MCP messages on EOF")
                    on_eof(tail)
                except Exception:
                    proof["unexpectedEofOutput"] = {"bytes": len(tail), "prefix": tail[:4096].decode("utf-8", errors="replace")}
                    raise
            remaining, waits["beforeForcedCleanup"] = await wait_windows_processes(seen, inventory)
            require(proc.returncode == 0 and not remaining, "owned process did not exit cleanly")
        finally:
            monitor.cancel()
            try:
                await monitor
            except asyncio.CancelledError:
                pass
            finally:
                try:
                    if remaining is None:
                        remaining, waits["beforeForcedCleanup"] = _confirm_windows_wait(seen, inventory)
                    running = {(row["pid"], row.get("birth")) for row in waits["beforeForcedCleanup"]
                               if row["state"] == "running"}
                    for process in remaining:
                        if process.pid == owner.pid or process not in inventory:
                            continue
                        birth = inventory[process]["birth"]
                        if (process.pid, birth) in running and _terminate_child(process, birth):
                            forced = True
                    if proc.returncode is None:
                        try:
                            proc.kill()
                            forced = True
                        except ProcessLookupError:
                            pass
                        await asyncio.wait_for(proc.wait(), 10)
                    remaining, waits["afterForcedCleanup"] = await wait_windows_processes(remaining, inventory)
                finally:
                    proof.update(
                        inventory=list(inventory.values()),
                        exit_code=proc.returncode,
                        forced=forced,
                        remaining_observed_processes=None if remaining is None else len(remaining),
                        images=sorted(images),
                    )

    failed = False
    try:
        yield proc, seen
    except BaseException as failure:
        failed = True
        proof["journeyFailure"] = f"{type(failure).__name__}: {failure}"[:2048]
        raise
    finally:
        try:
            await retire()
        except Exception as failure:
            proof["retirementFailure"] = f"{type(failure).__name__}: {failure}"[:2048]
            if not failed:
                raise
        finally:
            inventory.cleanup.close()


async def capture_side(side, framework, paths, workspace, output, proof, cell="primary", *,
                       journey=None, tools=TOOLS, at_idle=None, after_stop=None, reopen=None, configured_bridge=False,
                      archive_held_invoke=False, reference_command=None, decoy_environment=None, literal_prompt_grid=False,
                       before_stop=None, window_stage=None):
    require(reference_command is None or side == "reference", "diagnostic launchers cannot replace the native candidate")
    if journey is None:
        if cell == "fallback":
            from .native_window_fallback_consumer import fallback_journey as journey
        else:
            from .native_window_discovery_consumer import journey

    fixture, host, bridge, debugger, dotnet = paths
    oracle, decoy = workspace / "fixture", workspace / "decoy"
    oracle.mkdir(parents=True)
    decoy.mkdir()
    env = private_environment(
        workspace, host, debugger, bridge if side == "reference" or configured_bridge else None, dotnet
    )
    label = f"{framework}-{side}" if cell == "primary" else f"{cell}-{framework}-{side}"
    if side == "candidate":
        require(shutil.which("python", path=env["PATH"]) is None, "candidate PATH resolves Python")
        command, env = installed_entry(host, env, fixture, bridge, output / f"{label}-setup.json")
        pointer_qualification_click = (os.environ.get("PARITY_CARD"), os.environ.get("PARITY_MODE"),
                                       os.environ.get("PARITY_POINTER_CASE")) == ("NCD-031", "qualification", "click")
        if (pointer_qualification_click or os.environ.get("PARITY_MODE") in ("owned-reads", "grid-row-actions", "literal-prompt-open")
            or window_stage in ("reads", "controls", "control-focus", "foreground", "foreground-denial")):
            env["NETCOREDBG_MCP_WINDOW_TRACE"] = "1"
    else:
        command = [*(reference_command or (host,)), "--project", fixture.parent]
    mode = os.environ.get("PARITY_MODE")
    holds_reply = archive_held_invoke or os.environ.get("PROVIDER_SLICE") in ("invoke-reply-loss", "invoke-cancel")
    shares = {"peer": {}, "decoy": {}}
    frames = []
    try:
        with (
            (workspace / "decoy.stderr").open("wb") as de,
            (workspace / "peer.stderr").open("wb") as pe,
        ):
            async with managed(
                [fixture.with_suffix(".exe")],
                workspace,
                {
                    **env,
                    **(decoy_environment or {}),
                    "NATIVE_DISCOVERY_ROLE": "decoy",
                    **({"NATIVE_DISCOVERY_PROMPT_GRID": "1"} if literal_prompt_grid else {}),
                    **({"NATIVE_DISCOVERY_SCOPED_KEYS": "1"} if mode in ("scoped-keys", "scoped-keys-remaining", "scoped-keys-boundary", "owned-text-keys", "owned-text-long-batch", "fallback-text-shortcut") else {}),
                    **({"NATIVE_DISCOVERY_PHYSICAL_CLICK_WITNESS": "1"} if literal_prompt_grid or os.environ.get("PARITY_POINTER_CASE") in ("click", "click-remaining", "click-window-name", "click-foreground-order", "click-foreground-control", "physical-click", "minimized-click", "minimized-click-corrective", "element-gestures", "owned-drag", "drag-modifier-drift", "owned-hover") else {}),
                    **({"NATIVE_DISCOVERY_ELEMENT_GESTURES": "1"} if os.environ.get("PARITY_POINTER_CASE") == "element-gestures" else {}),
                    **({"NATIVE_DISCOVERY_OWNED_DRAG": "1"} if os.environ.get("PARITY_POINTER_CASE") in ("owned-drag", "drag-modifier-drift") else {}),
                    **({"NATIVE_DISCOVERY_FOREGROUND_GUARD": "owner"} if window_stage == "foreground-denial" else {}),
                    "NATIVE_DISCOVERY_ORACLE_DIR": str(decoy),
                },
                de,
                shares["decoy"],
                decoy_dir=decoy,
            ) as (decoy_proc, _):
                async with managed(command, fixture.parent, env, pe, shares["peer"], on_eof=lambda tail: wire.accept_tail(tail)) as (
                    proc,
                    seen,
                ):
                    wire = RecordingWire(proc, response_timeout=40 if mode == "owned-text-long-batch" else 15)
                    frames = wire.frames
                    hello = await wire.request(
                        "initialize",
                        {
                            "protocolVersion": PROTOCOL,
                            "clientInfo": {"name": "window-discovery", "version": "1"},
                            "capabilities": {},
                        },
                    )
                    require(hello.get("protocolVersion") == PROTOCOL, "wrong negotiated protocol")
                    await wire.send(method="notifications/initialized", params={})
                    catalog, _, _ = await wire.catalog("tools/list", "tools", "name")
                    require(set(tools) <= catalog.keys(), f"missing installed read tools: {sorted(set(tools) - catalog.keys())}")
                    if at_idle is not None:
                        async with asyncio.timeout(60):
                            await at_idle(wire, catalog, side)
                    async with asyncio.timeout(240):
                        observations = await journey(wire, fixture, oracle, decoy, framework, side)
                    target = published_observation(oracle / "observation.json")
                    witness = published_observation(decoy / "decoy.json")
                    require(witness["pid"] == decoy_proc.pid, "wrong decoy process")
                    seen.update(psutil.Process(proc.pid).children(recursive=True))
                    try:
                        receiver = psutil.Process(target["pid"])
                        birth = receiver.create_time()
                        # Fixture ticks are exact; psutil exposes birth as a Unix timestamp float.
                        ticks = int(target["processStartTicks"]) - 621355968000000000
                        require(receiver.pid != proc.pid and receiver in seen and receiver.is_running()
                                and abs(round(birth * 10_000_000) - ticks) <= math.ceil(2 * math.ulp(birth) * 10_000_000),
                                "original fixture lifetime was not live under the installed peer before stop")
                    except psutil.NoSuchProcess as error:
                        raise ValueError("original fixture lifetime disappeared before stop") from error
                    if before_stop is not None:
                        await before_stop(wire, oracle, decoy, target)
                    stopped = await wire.request(
                        "tools/call", {"name": "stop_debug", "arguments": {}}
                    )
                    require(
                        not stopped.get("isError") and not _tool_error(stopped), "stop_debug failed"
                    )
                    if after_stop is not None:
                        async with asyncio.timeout(15):
                            await after_stop(wire, observations)
                    if reopen is not None:
                        async with asyncio.timeout(120):
                            await reopen(wire, proc, seen, oracle, shares["peer"])
        for root, name in ((oracle, "observation.json"), (decoy, "decoy.json")):
            require(not (root / (name + ".failed.json")).exists(),
                    f"{label}: final {name} was not published")
        images = {Path(path) for path in shares["peer"]["images"]}
        require(debugger in images, "installed peer did not run the stock debugger")
        if bridge is None:
            require(
                not any(p.name.lower() == "flauibridge.exe" for p in images),
                "bridge-less cell launched FlaUIBridge",
            )
        else:
            require(bridge in images, "installed peer did not run its selected bridge")
        if side == "candidate":
            require(
                not any(p.name.lower().startswith(("python", "pypy")) for p in images),
                "candidate launched Python",
            )
        if holds_reply:
            require(sorted(path.name for path in oracle.glob("invoke-effect-*.json")) == ["invoke-effect-1.json"],
                    "a further provider action was observed during teardown")
        if side == "candidate" and window_stage in ("controls", "control-focus"):
            from .native_control_focus_consumer import verify_executions
            witnesses = [json.loads(line) for line in (oracle / "witnesses.jsonl").read_text(encoding="utf-8").splitlines()]
            receipts = verify_executions(frames, (workspace / "peer.stderr").read_text(encoding="utf-8", errors="replace"),
                                         witnesses, target["pid"], cell)
            save(output / f"{label}-focus-execution.json", receipts)
        if side == "candidate" and os.environ.get("PARITY_POINTER_CASE") == "click-foreground-order":
            from .native_pointer_scroll_consumer import bridge_foreground_order

            cases = observations.rows["tool:ui_click"]["facts"]["cases"]
            fact = next(row["foregroundOrder"] for row in cases if row["case"] == "stealth-provider")
            stderr = (workspace / "peer.stderr").read_text(encoding="utf-8", errors="replace")
            execution = bridge_foreground_order(stderr, fact, target["pid"])
            save(output / f"{label}-selector-foreground-execution.json", execution)
        if side == "candidate" and window_stage in ("foreground", "foreground-denial"):
            from .native_foreground_consumer import native_receipt
            receipt = native_receipt(frames, (workspace / "peer.stderr").read_text(encoding="utf-8", errors="replace"), observations.rows['tool:ui_bring_to_front']['facts'])
            save(output / f"{label}-foreground-execution.json", receipt)
        proof[side] = shares["peer"]
        proof[side + "Decoy"] = shares["decoy"]
        return observations
    finally:
        save(output / f"{label}-wire.json", frames)
        save(output / f"{label}-processes.json", shares)
        for root, file in ((oracle, "observation.json"), (decoy, "decoy.json")):
            marker = root / (file + ".failed.json")
            if marker.is_file():
                shutil.copyfile(marker, output / f"{label}-{marker.name}")
            if (root / file).is_file():
                shutil.copyfile(root / file, output / f"{label}-{file}")
            if (root / "witnesses.jsonl").is_file():
                shutil.copyfile(
                    root / "witnesses.jsonl", output / f"{label}-{root.name}-witnesses.jsonl"
                )
        if holds_reply:
            for path in sorted(oracle.glob("invoke-*.json")):
                shutil.copyfile(path, output / f"{label}-{path.name}")
        for peer in ("peer", "decoy"):
            error = workspace / (peer + ".stderr")
            if error.is_file():
                shutil.copyfile(error, output / f"{label}-{peer}.stderr")


def published_observation(path):
    marker = path.with_name(path.name + ".failed.json")
    require(not marker.exists(), f"{path.name}: fixture has an unpublished observation")
    value = load(path)
    require(not marker.exists(), f"{path.name}: fixture could not publish its latest observation")
    return value


def _tool_error(result):
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return structured.get("error")
    for block in result.get("content", []):
        if block.get("type") == "text":
            return json.loads(block["text"]).get("error")
    raise ValueError("No stop_debug response envelope")


def capture(args, stamp, *, prepared=None):
    require_runner(args.source_sha)
    temp = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
    scratch = args.scratch_parent.resolve(strict=True)
    require(scratch.is_relative_to(temp) and scratch != temp, "invalid run scratch")
    for key in ("output", "package", "debugger", "reference_bridge", *sorted(FRAMEWORKS)):
        path = getattr(args, key).resolve(strict=key != "output")
        require(path.is_relative_to(scratch) and path != scratch, f"{key} outside run scratch")
        setattr(args, key, path)
    args.output.mkdir()
    raw = args.output / "raw"
    raw.mkdir()
    if prepared is None:
        stage = tempfile.TemporaryDirectory(dir=scratch, prefix="installed-windows-")
    else:
        work = prepared.work / "discovery"
        work.mkdir()
        stage = nullcontext(work)
    with stage as staging:
        root = Path(staging)
        if prepared is None:
            dotnet = Path(shutil.which("dotnet") or "").resolve(strict=True)
            require(dotnet.is_file(), "fixture runtime not found")
            wheel = fetch_wheel(root)
            captured = install_and_capture(
                root / "released", wheel, release_dependencies(root), args.debugger
            )
            compare(REFERENCE, captured)
            reference = root / "released" / "env" / "Scripts" / "netcoredbg-mcp.exe"
            candidate = unpack(args.package, root / "candidate")
            runtime = fixture_runtime(dotnet, root / "runtime")
        else:
            reference = Path(prepared.wheel["entry"])
            candidate = prepared.primary.host
            runtime = prepared.fixture_runtime
        native_bridge = candidate.parent / "bridge" / "FlaUIBridge.exe"
        require(sha256(candidate) == stamp["hostSha256"], "extracted native host digest mismatch")
        require(
            native_bridge.resolve() != args.reference_bridge,
            "comparison used one bridge for both peers",
        )
        save(
            raw / "identity.json",
            {
                **stamp,
                "candidateBridgeSha256": sha256(native_bridge),
                "referenceBridgeSha256": sha256(args.reference_bridge),
                "stockDebuggerSha256": sha256(args.debugger),
                "fixtureSha256": {f: sha256(getattr(args, f)) for f in FRAMEWORKS},
            },
        )
        keys = [*CASES, *profiles()]
        observations = {key: [] for key in keys}
        cleanup = {framework: {} for framework in FRAMEWORKS}

        failures = {}

        def run(framework, side, host, bridge, cell):
            label = f"{framework}-{side}" if cell == "primary" else f"{cell}-{framework}-{side}"
            paths = (getattr(args, framework), host, bridge, args.debugger, runtime)
            try:
                return asyncio.run(
                    capture_side(
                        side,
                        framework,
                        paths,
                        root / f"{cell}-{framework}-{side}",
                        raw,
                        cleanup[framework].setdefault(cell, {}),
                        cell,
                    )
                )
            except Exception as exc:
                failures[label] = f"{type(exc).__name__}: {exc}"
                save(raw / f"{label}-failure.json", {"error": failures[label]})
                print(f"FAILED {label}: {failures[label][:600]}", flush=True)
                process_log = raw / f"{label}-processes.json"
                if not process_log.is_file():
                    raise
                observed = load(process_log)
                require(
                    all(p.get("remaining_observed_processes") == 0 for p in observed.values()),
                    f"cannot start another desktop cell after unconfirmed cleanup in {label}",
                )
                return None

        def collect(left, right, rows, left_cell, right_cell):
            if left is None or right is None:
                return
            try:
                merged = left.merge(right, rows)
            except ValueError as exc:
                label = f"{right.framework}-{right_cell}-comparison"
                failures[label] = str(exc)
                save(raw / f"{label}-failure.json", {"error": str(exc)})
                return
            for key, samples in merged.items():
                for sample in samples:
                    sample["reference"]["cell"] = left_cell
                    sample["actual"]["cell"] = right_cell
                observations[key].extend(samples)

        from .native_window_fallback_consumer import compare as compare_backends

        references = {}
        primaries = {}
        for framework in sorted(FRAMEWORKS):
            references[framework] = run(
                framework, "reference", reference, args.reference_bridge, "primary"
            )
            primaries[framework] = run(framework, "candidate", candidate, native_bridge, "primary")
            collect(references[framework], primaries[framework], keys, "primary", "primary")
        if prepared is None:
            alternate = unpack(args.package, root / "alternate")
            require(sha256(alternate) == stamp["hostSha256"], "wrong alternate host")
            original = alternate.parent / "bridge" / "FlaUIBridge.exe"
            parked = root / "optional-bridge.exe"
            original.rename(parked)
        else:
            alternate = prepared.fallback.host
            original = alternate.parent / "bridge" / "FlaUIBridge.exe"
            parked = prepared.fallback.parked
            require(parked is not None and not original.exists(), "expected the prepared bridge-less profile")
        try:
            for framework in sorted(FRAMEWORKS):
                left = run(framework, "reference", reference, None, "fallback")
                right = run(framework, "candidate", alternate, None, "fallback")
                collect(left, right, keys, "fallback", "fallback")
                if left is not None and primaries[framework] is not None:
                    save(
                        raw / f"{framework}-no-external-bridge.json",
                        compare_backends(left, primaries[framework], require_equal=False),
                    )
        finally:
            if prepared is None:
                parked.rename(original)
        if prepared is not None:
            require(not original.exists(), "unexpected bridge blocks discovery restoration")
            parked.rename(original)
        try:
            require(sha256(original) == sha256(native_bridge), "restored bridge differs from package")
            restored = run("wpf", "candidate", alternate, original, "restored")
            collect(references["wpf"], restored, keys, "primary", "restored")
        finally:
            if prepared is not None:
                require(not parked.exists(), "parked bridge was replaced during restoration")
                original.rename(parked)
        require(not failures, "Failed installed comparisons: " + ", ".join(failures))
    return write_evidence(args.output, stamp, observations, cleanup)


def capture_prepared_discovery(prepared, debugger: Path, output: Path):
    """Capture and replay discovery using the integrated job's installed peers."""
    from .native_ui_qualification_pair import attachment_identity

    members = prepared.identity["members"]
    primary = attachment_identity(prepared.primary.root, members)
    attachment_identity(prepared.fallback.root, members, parked_bridge=prepared.fallback.parked)
    stamp = {key: prepared.boundary[key] for key in ("sourceSha", "runnerImage", "runId", "attempt", "jobId", "platform")}
    stamp.update(card=prepared.boundary["card"], packageSha256=prepared.identity["packageSha256"], hostSha256=primary["hostSha256"])
    args = argparse.Namespace(source_sha=stamp["sourceSha"], scratch_parent=prepared.scratch, output=output,
        package=prepared.package, debugger=debugger, reference_bridge=Path(prepared.reference_bridge["path"]),
        **{framework: Path(prepared.fixtures[framework]["dll"]) for framework in FRAMEWORKS})
    summary = capture(args, stamp, prepared=prepared)
    require(summary["ownedCleanup"] is True, "discovery did not prove owned cleanup")
    groups = {}
    for row in load(output / "profiles.json")["rows"]:
        record, = load(output / row["source"])["records"]
        tool = record["id"].removeprefix("tool:").partition("/")[0]
        groups.setdefault(tool, []).append({**record, "status": row["status"]})
    return groups


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("capture", "receipt"):
        options = sub.add_parser(command)
        for key in ("package", "output"):
            options.add_argument("--" + key, type=Path, required=True)
        for key in ("source-sha", "runner-image"):
            options.add_argument("--" + key, required=True)
        for key in ("run-id", "attempt", "job-id"):
            options.add_argument("--" + key, type=int, required=True)
        if command == "capture":
            for key in ("scratch-parent", "debugger", "reference-bridge", *sorted(FRAMEWORKS)):
                options.add_argument("--" + key, type=Path, required=True)
        else:
            options.add_argument("--archive-sha256", required=True)
    args = parser.parse_args()
    stamp = identity(
        args.package, args.source_sha, args.runner_image, args.run_id, args.attempt, args.job_id
    )
    stamp["card"] = CARD
    if args.command == "capture":
        capture(args, stamp)
    else:
        receipt(args.output, stamp, args.archive_sha256)


if __name__ == "__main__":
    main()
