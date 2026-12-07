"""Verify native desktop authority on a disposable GitHub-hosted Windows runner."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
from contextlib import asynccontextmanager
from pathlib import Path

import psutil

from tests.installed_reference_consumer import Wire, require

META = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientInfo": {"name": "native-target-binding", "version": "1"},
    "io.modelcontextprotocol/clientCapabilities": {},
}
ACTION = "nativeBindingAction"


def require_runner(sha: str) -> None:
    require(os.name == "nt" and os.getenv("GITHUB_ACTIONS") == "true"
            and os.getenv("RUNNER_ENVIRONMENT") == "github-hosted" and os.getenv("RUNNER_ARCH") == "X64"
            and os.getenv("GITHUB_REPOSITORY") == "thebtf/netcoredbg-mcp" and os.getenv("GITHUB_SHA") == sha,
            "An isolated GitHub-hosted Windows x64 checkout is required")


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


async def call(wire: Wire, name: str, arguments: dict, *, refused: bool = False) -> dict:
    result = await wire.request("tools/call", {"_meta": META, "name": name, "arguments": arguments})
    require(result.get("isError", False) is refused, f"{name}: {result}")
    return result["structuredContent"]


async def observation(root: Path, after: int = 0) -> dict:
    async with asyncio.timeout(30):
        while True:
            try:
                value = json.loads((root / "app.json").read_text(encoding="utf-8"))
                if value["sequence"] > after:
                    require(not value["exiting"] and int(value["hwnd"]) != 0, f"inactive fixture: {value}")
                    return value
            except (FileNotFoundError, PermissionError):
                pass
            await asyncio.sleep(.1)


def state(report: dict) -> tuple:
    return tuple(report[key] for key in ("pid", "processStartTicks", "hwnd", "target", "sibling", "invokeCount"))


def identify(tree: dict, report: dict) -> dict:
    identity = f"process_{report['pid']}_start_{report['processStartTicks']}"
    require(tree.get("kind") == "ui_window_tree" and tree["process"] == {
        "processId": report["pid"], "processIdentity": identity,
    } and tree["window"]["hwnd"] == report["hwnd"], f"wrong process/window: {tree.get('process')}, {tree.get('window')}, {report}")
    actions = [node for node in tree["nodes"] if node["automationId"] == ACTION]
    require(len(actions) == 1 and actions[0]["supportsInvoke"] is True, "missing unique invokable fixture action")
    return {"processIdentity": identity, "hwnd": report["hwnd"], "rootRuntimeId": tree["window"]["runtimeId"],
            "elementRuntimeId": actions[0]["runtimeId"]}


def bundle_processes(paths: set[Path]) -> set[psutil.Process]:
    return {p for p in psutil.process_iter(["exe"]) if p.info["exe"] and Path(p.info["exe"]) in paths}


async def launch(wire: Wire, parent: psutil.Process, args: argparse.Namespace, root: Path):
    root.mkdir()
    started = await call(wire, "start_debug", {"program": str(args.fixture), "cwd": str(args.fixture.parent),
                         "env": {"PROVIDER_ATTACH_ORACLE_DIR": str(root)}, "stopAtEntry": False, "preBuild": False})
    require(started["kind"] == "start_debug_success", str(started))
    session = started["debugSessionId"]
    report = await observation(root)
    fixture = psutil.Process(report["pid"])
    require(fixture in parent.children(recursive=True), "fixture not in this host's descendants")
    require((report["target"], report["sibling"], report["invokeCount"]) == ("initial target", "initial sibling", 0), str(report))
    tree = await call(wire, "ui_get_window_tree", {"debugSessionId": session, "maxDepth": 16, "maxChildren": 64})
    return session, fixture, report, identify(tree, report)


async def stop(wire: Wire, session: str, fixture: psutil.Process) -> None:
    result = await call(wire, "stop_debug", {"debugSessionId": session})
    require(result["kind"] == "stop_debug_success", str(result))
    await asyncio.to_thread(fixture.wait, 10)


@asynccontextmanager
async def unbound_witness(fixture: Path, root: Path, *, role: str | None = None, env: dict[str, str] | None = None):
    root.mkdir()
    environment = {**os.environ, **(env or {}), "PROVIDER_ATTACH_ORACLE_DIR": str(root)}
    if role is not None:
        environment["NATIVE_WPF_JOURNEY_ROLE"] = role
    process = await asyncio.create_subprocess_exec(str(fixture.with_suffix(".exe")), cwd=root,
        env=environment, creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        initial = await observation(root)
        require(initial["pid"] == process.pid and initial["invokeCount"] == 0, "wrong unbound witness")
        yield initial
        watermark = await observation(root, initial["sequence"])
        fresh = await observation(root, watermark["sequence"])
        require(state(fresh) == state(initial) and process.returncode is None, "unbound fixture changed")
    finally:
        (root / "exit.request").touch()
        try:
            await asyncio.wait_for(process.wait(), 10)
        except TimeoutError:
            process.kill()
            await process.wait()
            raise
    require(process.returncode == 0, f"unbound fixture exit {process.returncode}")


async def qualify(args: argparse.Namespace) -> dict:
    require_runner(args.sha)
    temp = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
    for key in ("host", "bridge", "fixture", "debugger"):
        path = getattr(args, key).resolve(strict=True)
        require(path.is_relative_to(temp), f"{key} is not in this runner's scratch directory")
        setattr(args, key, path)
    root = args.root.resolve()
    require(root.is_relative_to(temp), "oracle directory must be in the runner scratch directory")
    root.mkdir()
    watched = {args.host, args.bridge, args.debugger, args.fixture.with_suffix(".exe")}
    baseline = bundle_processes(watched)
    require(not baseline, "bundle binaries were already running")
    stderr = root / "host.stderr"
    with stderr.open("wb") as diagnostics:
        host = await asyncio.create_subprocess_exec(str(args.host), cwd=root, env={**os.environ,
            "NETCOREDBG_PATH": str(args.debugger), "FLAUI_BRIDGE_PATH": str(args.bridge)},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=diagnostics,
            creationflags=subprocess.CREATE_NO_WINDOW, limit=2 * 1024 * 1024)
    parent = psutil.Process(host.pid)
    seen = {parent}
    wire = Wire(host)
    try:
        try:
            old_session, original, old, target = await launch(wire, parent, args, root / "original")
            seen.update(parent.children(recursive=True))
            new_root = root / "replacement"
            new_session, replacement, current, new_target = await launch(wire, parent, args, new_root)
            seen.update(parent.children(recursive=True))
            require(old_session != new_session and original != replacement and old["hwnd"] != current["hwnd"]
                    and target["processIdentity"] != new_target["processIdentity"]
                    and Path(original.exe()).samefile(replacement.exe()), "expected two live distinct same-image windows")
            require(any(Path(p.exe()) == args.debugger for p in seen if p.is_running()), "stock adapter not observed")
            async with unbound_witness(args.fixture, root / "unbound") as witness:
                require(witness["pid"] not in (original.pid, replacement.pid) and
                        witness["hwnd"] not in (old["hwnd"], current["hwnd"]), "unbound fixture not distinct")
                await stop(wire, old_session, original)
                before = await observation(new_root, current["sequence"])
                refusal = await call(wire, "ui_invoke_observed", {"debugSessionId": new_session,
                                     "target": target, "expectedAutomationId": ACTION}, refused=True)
                require(refusal.get("code") == "UI_INVOKE_TARGET_CHANGED" and refusal.get("outcome") == "not_invoked", str(refusal))
                watermark = await observation(new_root, before["sequence"])
                after = await observation(new_root, watermark["sequence"])
                require(state(before) == state(after) == state(current) and replacement.is_running(), "refusal changed the live replacement")
                await stop(wire, new_session, replacement)
        finally:
            host.stdin.close()
            try:
                await asyncio.wait_for(host.wait(), 20)
            except TimeoutError:
                host.kill()
                await host.wait()
                raise
        require(host.returncode == 0, f"host exit {host.returncode}")
        _, live = await asyncio.to_thread(psutil.wait_procs, list(seen), timeout=10)
        require(not live and bundle_processes(watched) == baseline, f"owned processes survived: {live}")
    except BaseException:
        print(stderr.read_text(encoding="utf-8", errors="replace")[-4000:], flush=True)
        raise
    return {"sha": args.sha, "original_bound": True, "replacement_bound": True, "stale_refused": True,
            "unchanged_after_refusal": True, "unbound_unchanged": True, "owned_cleanup": True, "original": target["processIdentity"],
            "replacement": new_target["processIdentity"], "original_hwnd": old["hwnd"], "replacement_hwnd": current["hwnd"],
            **{key + "_sha256": digest(getattr(args, key)) for key in ("host", "bridge", "fixture", "debugger")}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sha", required=True)
    for argument in ("host", "bridge", "debugger", "fixture", "root"):
        parser.add_argument("--" + argument, type=Path, required=True)
    print("NATIVE_BINDING_INSTALLED_PASS", json.dumps(asyncio.run(qualify(parser.parse_args()))), flush=True)
