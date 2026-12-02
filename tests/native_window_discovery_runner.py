"""Run the released and native discovery journeys on the same disposable runner."""

from __future__ import annotations

import argparse
import asyncio
import os
import shutil
import subprocess
import tempfile
from contextlib import asynccontextmanager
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
from .native_window_discovery_receipt import (
    CARD,
    CASES,
    FRAMEWORKS,
    profiles,
    receipt,
    write_evidence,
)


def private_environment(workspace, host, debugger, bridge, dotnet):
    env = environment(workspace, host, debugger)
    env.update(
        DOTNET_ROOT=str(dotnet.parent),
        FLAUI_BRIDGE_PATH=str(bridge),
        DOTNET_CLI_HOME=str(workspace),
        DOTNET_NOLOGO="1",
        DOTNET_CLI_TELEMETRY_OPTOUT="1",
    )
    env["PATH"] += os.pathsep + str(dotnet.parent)
    return env


@asynccontextmanager
async def managed(command, cwd, env, stderr, proof, *, decoy_dir=None):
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

    def observe():
        if owner.is_running():
            try:
                seen.update(owner.children(recursive=True))
            except psutil.NoSuchProcess:
                pass
        for process in tuple(seen):
            if process.is_running():
                try:
                    images.add(process.exe())
                except psutil.NoSuchProcess:
                    pass

    async def watch():
        while True:
            observe()
            await asyncio.sleep(0.08)

    monitor = asyncio.create_task(watch())
    forced = False
    try:
        yield proc, seen
    finally:
        try:
            observe()
            if not is_peer and proc.returncode is None:
                tmp = decoy_dir / "exit.tmp"
                save(tmp, {"seq": 2**31, "action": "exit"})
                tmp.replace(decoy_dir / "decoy.command.json")
            if proc.stdin is not None:
                proc.stdin.close()
            tail, _ = await asyncio.wait_for(proc.communicate(), 20)
            require(not tail or not tail.strip(), "unexpected MCP messages on EOF")
            _, remaining = await asyncio.to_thread(psutil.wait_procs, list(seen), timeout=5)
            require(proc.returncode == 0 and not remaining, "owned process did not exit cleanly")
        finally:
            monitor.cancel()
            try:
                await monitor
            except asyncio.CancelledError:
                pass
            finally:
                for process in seen:
                    if process.is_running():
                        try:
                            process.kill()
                            forced = True
                        except psutil.NoSuchProcess:
                            pass
                await asyncio.wait_for(proc.wait(), 10)
                _, remaining = await asyncio.to_thread(psutil.wait_procs, list(seen), timeout=5)
                proof.update(
                    exit_code=proc.returncode,
                    forced=forced,
                    remaining_observed_processes=len(remaining),
                    images=sorted(images),
                    pid=owner.pid,
                )


async def capture_side(side, framework, paths, workspace, output, proof):
    from .native_window_discovery_consumer import journey

    fixture, host, bridge, debugger, dotnet = paths
    oracle, decoy = workspace / "fixture", workspace / "decoy"
    oracle.mkdir(parents=True)
    decoy.mkdir()
    env = private_environment(workspace, host, debugger, bridge, dotnet)
    if side == "candidate":
        require(shutil.which("python", path=env["PATH"]) is None, "candidate PATH resolves Python")
    label = f"{framework}-{side}"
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
                    "NATIVE_DISCOVERY_ROLE": "decoy",
                    "NATIVE_DISCOVERY_ORACLE_DIR": str(decoy),
                },
                de,
                shares["decoy"],
                decoy_dir=decoy,
            ) as (decoy_proc, _):
                args = ["--legacy-compat"] if side == "candidate" else []
                async with managed(
                    [host, *args, "--project", fixture.parent], workspace, env, pe, shares["peer"]
                ) as (proc, seen):
                    wire = RecordingWire(proc)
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
                    from .native_window_discovery_receipt import TOOLS

                    require(set(TOOLS) <= catalog.keys(), "incomplete installed discovery surface")
                    async with asyncio.timeout(240):
                        observations = await journey(wire, fixture, oracle, decoy, framework, side)
                    target = load(oracle / "observation.json")
                    witness = load(decoy / "decoy.json")
                    require(witness["pid"] == decoy_proc.pid, "wrong decoy process")
                    seen.update(psutil.Process(proc.pid).children(recursive=True))
                    require(
                        psutil.Process(target["pid"]) in seen,
                        "fixture was not launched by the installed peer",
                    )
                    stopped = await wire.request(
                        "tools/call", {"name": "stop_debug", "arguments": {}}
                    )
                    require(
                        not stopped.get("isError") and not _tool_error(stopped), "stop_debug failed"
                    )
        images = {Path(path) for path in shares["peer"]["images"]}
        require(
            debugger in images and bridge in images,
            "installed peer did not run its own bridge and the stock debugger",
        )
        if side == "candidate":
            require(
                not any(p.name.lower().startswith(("python", "pypy")) for p in images),
                "candidate launched Python",
            )
        proof[side] = shares["peer"]
        proof[side + "Decoy"] = shares["decoy"]
        return observations
    finally:
        save(output / f"{label}-wire.json", frames)
        save(output / f"{label}-processes.json", shares)
        for root, file in ((oracle, "observation.json"), (decoy, "decoy.json")):
            if (root / file).is_file():
                shutil.copyfile(root / file, output / f"{label}-{file}")
        for peer in ("peer", "decoy"):
            error = workspace / (peer + ".stderr")
            if error.is_file():
                shutil.copyfile(error, output / f"{label}-{peer}.stderr")


def _tool_error(result):
    import json

    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return structured.get("error")
    for block in result.get("content", []):
        if block.get("type") == "text":
            return json.loads(block["text"]).get("error")
    raise ValueError("No stop_debug response envelope")


def capture(args, stamp):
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
    dotnet = Path(shutil.which("dotnet") or "").resolve(strict=True)
    require(dotnet.is_file(), "fixture runtime not found")
    with tempfile.TemporaryDirectory(dir=scratch, prefix="installed-windows-") as staging:
        root = Path(staging)
        wheel = fetch_wheel(root)
        captured = install_and_capture(
            root / "released", wheel, release_dependencies(root), args.debugger
        )
        compare(REFERENCE, captured)
        reference = root / "released" / "env" / "Scripts" / "netcoredbg-mcp.exe"
        candidate = unpack(args.package, root / "candidate")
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
        cleanup = {}
        for framework in sorted(FRAMEWORKS):
            fixture = getattr(args, framework)
            peers = []
            cleanup[framework] = {}
            for side, host, bridge in (
                ("reference", reference, args.reference_bridge),
                ("candidate", candidate, native_bridge),
            ):
                paths = (fixture, host, bridge, args.debugger, dotnet)
                peers.append(
                    asyncio.run(
                        capture_side(
                            side,
                            framework,
                            paths,
                            root / f"{framework}-{side}",
                            raw,
                            cleanup[framework],
                        )
                    )
                )
            for key, samples in peers[0].merge(peers[1], keys).items():
                observations[key].extend(samples)
    write_evidence(args.output, stamp, observations, cleanup)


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
