"""Exercise installed provider replacement via attach and stock launch of a controlled WPF app."""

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


async def response_sequence(root: Path, pid: int) -> int:
    async with asyncio.timeout(15):
        while True:
            report = read_app_report(root)
            if report.get("pid") == pid:
                return report["sequence"]
            await asyncio.sleep(0.05)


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


def provider_transition(before: dict[str, Any], after: dict[str, Any], target: str) -> dict[str, Any]:
    """Compare two fresh observations from one fixture; counters contain no input payload."""
    for key in ("pid", "processStartTicks", "hwnd"):
        if not before.get(key) or before[key] != after[key]:
            raise ValueError(f"provider receiver changed: {key}")
    if after["sequence"] <= before["sequence"]:
        raise ValueError("stale provider observation")
    if after["target"] != target or after["sibling"] != before["sibling"]:
        raise ValueError("provider field value mismatch")
    for key in ("keyEvents", "textInputEvents", "siblingChanges"):
        for sample in (before, after):
            if type(sample.get(key)) is not int or sample[key] < 0:
                raise ValueError(f"missing provider counter: {key}")
        if after[key] != before[key]:
            raise ValueError(f"unexpected provider side effect: {key}")
    return {"before": before, "after": after}


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


async def launched_entry(session: ClientSession) -> psutil.Process:
    async with asyncio.timeout(15):
        while True:
            state = await call(session, "get_debug_state", {})
            if state["state"] == "stopped" and state["data"].get("processId"):
                assert state["data"]["stopReason"] == "entry", state
                return psutil.Process(state["data"]["processId"])
            assert state["state"] not in {"idle", "terminated"}, state
            await asyncio.sleep(0.1)


async def launched_observation(
    root: Path, process: psutil.Process, target: str | None, *, after: int = 0,
) -> dict[str, Any]:
    async with asyncio.timeout(15):
        while True:
            report = read_app_report(root)
            assert process.is_running(), report
            if (report.get("pid") == process.pid and report["sequence"] > after
                    and (target is None or report["target"] == target)):
                assert report["sibling"] == "initial sibling" and not report["exiting"], report
                return report
            await asyncio.sleep(0.05)


async def launch_owners(session: ClientSession, debugger: Path) -> list[psutil.Process]:
    status = await call(session, "cleanup_processes", {"force": False})
    live = [p for p in status["data"]["processes"] if p["alive"] is True]
    adapters = [psutil.Process(p["pid"]) for p in live if p["role"] == "netcoredbg"]
    assert len(adapters) == 1 and Path(adapters[0].exe()).samefile(debugger), live
    return adapters + [psutil.Process(p["pid"]) for p in live if p["role"] == "flaui_bridge"]


async def require_exit(processes: list[psutil.Process]) -> None:
    _, alive = await asyncio.to_thread(psutil.wait_procs, processes, timeout=8)
    assert not alive, alive


async def launch_proof(args: argparse.Namespace, env: dict[str, str]) -> dict[str, Any]:
    source = args.source.resolve(strict=True)
    lines = [i for i, line in enumerate(source.read_text(encoding="utf-8").splitlines(), 1)
             if line.strip() == 'TargetBox.Text = "initial target";']
    assert len(lines) == 1, lines
    breakpoint = {"file": str(source), "line": lines[0]}
    target = {"action": "set_text", "automation_id": "providerAttachTarget"}
    explicit = {**target, "replacement_mode": "provider_value", "text": "installed launch value"}
    server = StdioServerParameters(
        command=sys.executable, args=["-m", "netcoredbg_mcp"], env=env, cwd=args.root,
    )
    async with stdio_client(server) as (reader, writer), ClientSession(reader, writer) as session:
        async with asyncio.timeout(30):
            await session.initialize()
        started = await call(session, "start_debug", {
            "program": str(args.fixture.with_suffix(".dll")), "cwd": str(args.fixture.parent),
            "env": {"PROVIDER_ATTACH_ORACLE_DIR": str(args.root)},
            "stop_at_entry": True, "pre_build": False,
        })
        assert started.get("data", {}).get("success") is True, started
        original = await launched_entry(session)
        added = await call(session, "add_breakpoint", breakpoint)
        assert "error" not in added, added
        hit = await call(session, "continue_execution", {})
        assert hit["state"] == "stopped" and hit["reason"] == "breakpoint", hit
        assert Path(hit["location"]["file"]).samefile(source), hit
        assert hit["location"]["line"] == lines[0], hit
        removed = await call(session, "remove_breakpoint", breakpoint)
        assert "error" not in removed, removed
        running = await call(session, "continue_execution", {})
        assert running["state"] == "running", running
        before = await launched_observation(args.root, original, "initial target")
        assert before["exitedHelperPid"] is None, before
        refusal = await call(session, "ui_text", {**target, "text": "unrequested"})
        assert refusal["data"] == {
            "status": "BLOCKED", "effect_state": "not_started", "verified": False,
            "reason": "replacement_mode_required",
        }, refusal
        after_refusal = await launched_observation(
            args.root, original, None, after=await response_sequence(args.root, original.pid),
        )
        missing_mode = provider_transition(before, after_refusal, before["target"])
        written = await call(session, "ui_text", explicit)
        assert written["data"] == {
            "status": "PASS", "effect_state": "completed", "verified": True, "reason": "verified",
        }, written
        changed = await launched_observation(
            args.root, original, explicit["text"], after=await response_sequence(args.root, original.pid),
        )
        assignment = provider_transition(after_refusal, changed, explicit["text"])
        first_owners = await launch_owners(session, args.debugger)
        (args.root / "helper.request").touch()
        restarted = await call(session, "restart_debug", {"rebuild": False})
        assert restarted.get("data", {}).get("success") is True, restarted
        await require_exit([original, first_owners[0]])
        current = await launched_entry(session)
        assert current != original
        running = await call(session, "continue_execution", {})
        assert running["state"] == "running", running
        ambiguous = await launched_observation(args.root, current, "initial target")
        helper_pid = ambiguous["exitedHelperPid"]
        assert type(helper_pid) is int and helper_pid > 0, ambiguous
        refused = await call(session, "ui_text", explicit)
        assert refused["data"] == {
            "status": "BLOCKED", "effect_state": "not_started", "verified": False,
            "reason": "process_identity_unavailable",
        }, refused
        after_refusal = await launched_observation(
            args.root, current, None, after=await response_sequence(args.root, current.pid),
        )
        restart_refusal = provider_transition(ambiguous, after_refusal, ambiguous["target"])
        owners = await launch_owners(session, args.debugger)
        stopped = await call(session, "stop_debug", {})
        assert stopped["state"] == "idle", stopped
        inactive = await call(session, "ui_text", explicit)
        assert inactive["data"] == {
            "status": "BLOCKED", "effect_state": "not_started", "verified": False,
            "reason": "no_active_session",
        }, inactive
        cleanup = await call(session, "cleanup_processes", {"force": True})
        assert cleanup["data"]["complete"] is True, cleanup
        assert cleanup["data"]["remaining_owners"] == 0, cleanup
        await require_exit([current, *owners, *first_owners[1:]])
    return {
        "sha": args.sha, "wheel_sha256": sha256(args.wheel),
        "debugger_sha256": sha256(args.debugger),
        "bridge_sha256": sha256(args.bridge),
        "fixture_assembly_sha256": sha256(args.fixture.with_suffix(".dll")),
        "entry_stop": True, "first_breakpoint": True, "assignment_verified": True,
        "sibling_unchanged": True, "ambiguous_refused": True, "restart_verified": True,
        "owned_cleanup": True, "inactive_refused": True,
        "launch_pid": original.pid, "restart_pid": current.pid,
        "exited_helper_pid": ambiguous["exitedHelperPid"],
        "observations": {"missing_mode": missing_mode, "assignment": assignment, "restart_refusal": restart_refusal},
    }


async def main(args: argparse.Namespace) -> dict[str, Any]:
    assert os.name == "nt" and os.environ.get("GITHUB_ACTIONS") == "true"
    assert os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
    import netcoredbg_mcp

    site = Path(sysconfig.get_path("purelib")).resolve()
    installed = Path(netcoredbg_mcp.__file__).resolve()
    assert installed.is_relative_to(site), installed
    assert Path(sys.prefix).resolve() != Path(sys.base_prefix).resolve()
    assert args.sha == os.environ["GITHUB_SHA"]
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env.update({"NETCOREDBG_PATH": str(args.debugger), "FLAUI_BRIDGE_PATH": str(args.bridge)})
    args.root.mkdir()
    if args.launch:
        return await launch_proof(args, env)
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
                refused_snapshot = await observe(
                    args.root, fixture, after=await response_sequence(args.root, fixture.pid),
                )
                missing_mode = provider_transition(before, refused_snapshot, before["target"])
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
                    args.root, fixture, after=await response_sequence(args.root, fixture.pid), target=text,
                )
                assignment = provider_transition(refused_snapshot, changed, text)
                print("PROVIDER_ATTACH_ASSIGNMENT_VERIFIED", flush=True)
                stopped = await call(mcp, "stop_debug", {})
                refusal = stopped.get("error", "")
                assert refusal.startswith("CLR detach unconfirmed ("), stopped
                acknowledged = "disconnect acknowledged;" in refusal
                print(f"PROVIDER_ATTACH_DISCONNECT {refusal}", flush=True)
                inactive = await call(mcp, "ui_text", {
                    **target, "text": "after disconnect", "replacement_mode": "provider_value",
                })
                assert inactive["data"] == {
                    "status": "BLOCKED", "effect_state": "not_started", "verified": False,
                    "reason": "no_active_session",
                }, inactive
                (args.root / "post-disconnect.marker").touch()
                after_disconnect = await observe(
                    args.root, fixture, after=changed["sequence"], lifecycle="post-disconnect",
                )
                disconnect = provider_transition(changed, after_disconnect, text)
        await asyncio.to_thread(adapter.wait, 8)
        assert not adapter.is_running(), adapter
        (args.root / "post-close.marker").touch()
        survived = await observe(
            args.root, fixture, after=after_disconnect["sequence"], lifecycle="post-close",
        )
        closed = provider_transition(after_disconnect, survived, text)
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
            "observations": {"missing_mode": missing_mode, "assignment": assignment,
                             "disconnect": disconnect, "close": closed},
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
    parser.add_argument("--launch", action="store_true")
    parser.add_argument("--source", type=Path)
    args = parser.parse_args()
    if args.launch and args.source is None:
        parser.error("--launch requires --source")
    proof = asyncio.run(main(args))
    mode = "LAUNCH" if args.launch else "ATTACH"
    print(f"PROVIDER_{mode}_INSTALLED_PASS " + json.dumps(proof, sort_keys=True))
