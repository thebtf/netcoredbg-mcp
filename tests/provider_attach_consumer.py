"""Exercise the installed #391 provider route against one externally owned WPF app."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import sys
import sysconfig
from pathlib import Path
from typing import Any

import psutil
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import netcoredbg_mcp


async def call(session: ClientSession, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    async with asyncio.timeout(60):
        response = await session.call_tool(name, arguments)
    assert response.isError is not True, response
    body = response.structuredContent
    if body is None:
        body = json.loads(response.content[0].text)
    assert isinstance(body, dict), body
    return body.get("result", body)


async def await_attached_fixture(
    session: ClientSession, root: Path, fixture: subprocess.Popen, *, after: int,
) -> dict[str, Any]:
    deadline = asyncio.get_running_loop().time() + 15
    after = max(after, read_app_report(root).get("sequence", after))
    resumed = False
    while asyncio.get_running_loop().time() < deadline:
        state = await call(session, "get_debug_state", {})
        assert state["data"]["processId"] == fixture.pid, state
        if state["state"] == "stopped":
            assert not resumed and state["data"].get("stopReason") != "exception", state
            resumed = True
            after = read_app_report(root).get("sequence", after)
            print(f"PROVIDER_ATTACH_INITIAL_STOP {state['data'].get('stopReason')}", flush=True)
            continued = await call(session, "continue_execution", {})
            assert "error" not in continued and continued["state"] == "running", continued
            deadline = asyncio.get_running_loop().time() + 15
        else:
            assert state["state"] == "running", state
        report = read_app_report(root)
        if report and report["sequence"] > after + 4:
            assert report["pid"] == fixture.pid and fixture.poll() is None, report
            return report
        await asyncio.sleep(0.10)
    raise AssertionError("attached fixture did not leave its initial debug stop")


def read_app_report(root: Path) -> dict[str, Any]:
    try:
        return json.loads((root / "app.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, PermissionError):
        return {}


async def observe(
    root: Path,
    fixture: subprocess.Popen,
    *,
    after: int = 0,
    exiting: bool = False,
    target: str | None = None,
    lifecycle: str | None = None,
) -> dict[str, Any]:
    deadline = asyncio.get_running_loop().time() + 15
    while asyncio.get_running_loop().time() < deadline:
        report = read_app_report(root)
        if (
            report and report["sequence"] > after and report["exiting"] is exiting
            and (target is None or report["target"] == target)
            and (lifecycle is None or report["lifecycle"] == lifecycle)
        ):
            assert report["pid"] == fixture.pid, report
            if not exiting:
                assert fixture.poll() is None, "externally owned fixture exited"
            return report
        if not exiting:
            assert fixture.poll() is None, ("fixture exited before expected observation", report)
        await asyncio.sleep(0.05)
    raise AssertionError(f"fixture did not publish the expected observation after {after}")


def values(report: dict[str, Any]) -> tuple[str, str]:
    return report["target"], report["sibling"]


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


async def main(args: argparse.Namespace) -> dict[str, Any]:
    assert os.name == "nt" and os.environ.get("GITHUB_ACTIONS") == "true"
    assert os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
    site = Path(sysconfig.get_path("purelib")).resolve()
    installed = Path(netcoredbg_mcp.__file__).resolve()
    assert installed.is_relative_to(site), installed
    assert Path(sys.prefix).resolve() != Path(sys.base_prefix).resolve()
    assert args.sha == os.environ["GITHUB_SHA"]
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env.update({"NETCOREDBG_PATH": str(args.debugger), "FLAUI_BRIDGE_PATH": str(args.bridge)})
    args.root.mkdir()
    fixture = subprocess.Popen(
        [str(args.fixture)], cwd=args.root,
        env={**env, "PROVIDER_ATTACH_ORACLE_DIR": str(args.root)},
    )
    try:
        initial = await observe(args.root, fixture)
        assert values(initial) == ("initial target", "initial sibling"), initial
        server = StdioServerParameters(
            command=sys.executable, args=["-m", "netcoredbg_mcp"], env=env, cwd=args.root,
        )
        async with stdio_client(server) as (reader, writer):
            async with ClientSession(reader, writer) as mcp:
                async with asyncio.timeout(30):
                    await mcp.initialize()
                attached = await call(mcp, "attach_debug", {"process_id": fixture.pid})
                assert attached["data"] == {"success": True, "processId": fixture.pid}, attached
                observed = await call(mcp, "cleanup_processes", {"force": False})
                adapters = [
                    entry["pid"] for entry in observed["data"]["processes"]
                    if entry["role"] == "netcoredbg" and entry["alive"] is True
                ]
                assert len(adapters) == 1 and adapters[0] != fixture.pid, observed
                adapter = psutil.Process(adapters[0])
                assert Path(adapter.exe()).samefile(args.debugger), adapter
                before = await await_attached_fixture(
                    mcp, args.root, fixture, after=initial["sequence"],
                )
                assert values(before) == values(initial), before
                target = {"action": "set_text", "automation_id": "providerAttachTarget"}
                refusal = await call(mcp, "ui_text", {**target, "text": "must not be written"})
                assert refusal["data"] == {
                    "status": "BLOCKED", "effect_state": "not_started",
                    "verified": False, "reason": "replacement_mode_required",
                }, refusal
                refused_snapshot = await observe(args.root, fixture, after=before["sequence"])
                assert values(refused_snapshot) == values(before), refused_snapshot
                text = "updated by the installed provider"
                written = await call(mcp, "ui_text", {
                    **target, "text": text, "replacement_mode": "provider_value",
                })
                assert written["data"] == {
                    "status": "PASS", "effect_state": "completed", "verified": True,
                    "reason": "verified",
                }, written
                # Allow the app to publish its own first Dispatcher observation after UIA.
                changed = await observe(
                    args.root, fixture, after=refused_snapshot["sequence"], target=text,
                )
                assert values(changed) == (text, before["sibling"]), changed
                print("PROVIDER_ATTACH_ASSIGNMENT_VERIFIED", flush=True)
                stopped = await call(mcp, "stop_debug", {})
                refusal = stopped.get("error", "")
                assert refusal.startswith("CLR detach unconfirmed ("), stopped
                acknowledged = "disconnect acknowledged;" in refusal
                print(f"PROVIDER_ATTACH_DISCONNECT {refusal}", flush=True)
                (args.root / "post-disconnect.marker").touch()
                after_disconnect = await observe(
                    args.root, fixture, after=changed["sequence"], lifecycle="post-disconnect",
                )
        await asyncio.to_thread(adapter.wait, 8)
        assert not adapter.is_running(), adapter
        (args.root / "post-close.marker").touch()
        survived = await observe(
            args.root, fixture, after=after_disconnect["sequence"], lifecycle="post-close",
        )
        assert values(survived) == values(changed), survived
        (args.root / "exit.request").touch()
        await observe(args.root, fixture, after=survived["sequence"], exiting=True)
        assert await asyncio.to_thread(fixture.wait, 10) == 0
        print(json.dumps({
            "attach_target_survived_disconnect_request": True,
            "attach_target_survived_mcp_close": True,
            "owned_target_exited": True,
            "disconnect_acknowledged": acknowledged,
            "owned_adapter_exited": True,
        }), flush=True)
        assert acknowledged, stopped
        return {
            "sha": args.sha,
            "wheel_sha256": sha256(args.wheel),
            "bridge_sha256": sha256(args.bridge),
            "fixture_sha256": sha256(args.fixture),
            "fixture_assembly_sha256": sha256(args.fixture.with_suffix(".dll")),
            "debugger_sha256": sha256(args.debugger),
            "assignment_verified": True,
            "sibling_unchanged": True,
            "omitted_mode_unchanged": True,
            "detached_target_alive": True,
            "clr_detach_confirmed": False,
            "owned_target_exited": True,
            "owned_adapter_exited": True,
            "owner_pid": fixture.pid,
            "after_disconnect_sequence": after_disconnect["sequence"],
            "after_close_sequence": survived["sequence"],
        }
    finally:
        if fixture.poll() is None:
            (args.root / "exit.request").touch()
            try:
                await asyncio.to_thread(fixture.wait, 5)
            except subprocess.TimeoutExpired:
                fixture.kill()
                await asyncio.to_thread(fixture.wait, 5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sha", required=True)
    for name in ("wheel", "bridge", "fixture", "debugger", "root"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    proof = asyncio.run(main(parser.parse_args()))
    print("PROVIDER_ATTACH_INSTALLED_PASS " + json.dumps(proof, sort_keys=True))
