"""Observe the installed v1 named monitor on Windows, with a real canary and desktop refusal."""

from __future__ import annotations

import asyncio
import os
from contextlib import AsyncExitStack
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import cast
from uuid import uuid4

import psutil

from . import native_installed_pair as pair
from . import native_smoke_plan_files as smoke
from .native_smoke_windows_monitor_fixture import DesktopPeer, PrivateDesktop, WindowsWitness

JOURNEY = "v1-named-input-monitor"
REFUSAL_JOURNEY = "v1-named-input-monitor-refusal"
LABEL = "044-smoke-v1-named-input-monitor"
DIRECT = "run_runtime_smoke"
SCHEMA = "netcoredbg.runtime_smoke.v1"
MONITOR = "runtime.input_monitor.check"
RESTORE = "fixture.restore"
REFUSAL = "input observer pump desktop is not receiving input"
WINDOWS = ("before_action", "after_action")


@dataclass(frozen=True)
class Canary:
    path: Path
    original: str
    restored: str

    @classmethod
    def seed(cls, project):
        directory = project / "canary"
        directory.mkdir()
        canary = cls(directory / "value.txt", f"seed-{uuid4().hex}", f"restored-{uuid4().hex}")
        canary.path.write_bytes(canary.original.encode("ascii"))
        return canary

    def restore(self):
        return {"op": RESTORE, "path": str(self.path), "baseline_text": self.restored}


def plan(case: str, transition: str, canary: Canary | None = None) -> dict:
    before, after = ({"name": MONITOR, "args": {"window": window, "case_id": case, "transition_id": transition}}
                     for window in WINDOWS)
    return {"schema": SCHEMA, "steps": [before, *([canary.restore()] if canary else []), after]}


def op_mutation(named: dict) -> dict:
    mutant = deepcopy(named)
    step = mutant["steps"][0]
    step["op"] = step.pop("name")
    return mutant


def exchange_data(exchange: dict, tool: str, expected: dict) -> dict:
    request, response = exchange["request"], exchange["response"]
    request_id = request.get("id")
    smoke.require(type(request_id) is int and response.get("id") == request_id
                  and request.get("jsonrpc") == response.get("jsonrpc") == "2.0"
                  and request.get("method") == "tools/call"
                  and request.get("params") == {"name": tool, "arguments": {"plan": expected}},
                  "wire request, plan, or reply identity differs from the named v1 route")
    reply = response.get("result")
    smoke.require(isinstance(reply, dict) and reply.get("isError") is not True and "error" not in response,
                  "missing successful MCP tool envelope")
    data, _ = smoke.tool_envelope(reply)
    return data


def require_validation(exchange: dict, expected: dict, *, mutant=False) -> None:
    refusal = f"steps[0].op is not accepted: {MONITOR}" if mutant else None
    data = exchange_data(exchange, smoke.VALIDATE, expected)
    error = smoke.validation_error(data, None, refusal, case_count=0)
    smoke.require(error is None, error or "")
    if mutant:
        smoke.require(data["validation_errors"] == [refusal], "op mutation produced a different admission refusal")


def require_terminal(exchange: dict, expected: dict, *, side: str, canary: Canary | None = None,
                     blocked=False) -> None:
    data = exchange_data(exchange, DIRECT, expected)
    names = [step.get("name", step.get("op")) for step in expected["steps"]]
    if blocked:
        names = [MONITOR]
    status = "BLOCKED" if blocked else "PASS"
    for view in (data, data.get("compact", {})):
        smoke.require(view.get("status") == status and type(view.get("action_count")) is int
                      and view["action_count"] == len(names) and view.get("failed_assertions") == []
                      and view.get("cleanup", {}).get("status") == "PASS"
                      and view["cleanup"].get("failures") == [], "missing direct v1 accounting or cleanup")
        rows = view.get("completed_steps")
        smoke.require(isinstance(rows, list) and len(rows) == len(names)
                      and [(row.get("phase"), row.get("name"), row.get("status")) for row in rows]
                      == [("step", name, status) for name in names], "unexpected completed v1 steps")
        if blocked:
            smoke.require(view.get("reason") == REFUSAL and rows[0].get("result") == {
                "status": status, "basis": "monitor_unavailable", "window": WINDOWS[0], "reason": REFUSAL,
            }, "missing exact real before-action desktop refusal")
            continue
        if canary is not None:
            length = len(canary.restored)
            smoke.require(rows[1].get("result") == {"status": status, "path": str(canary.path),
                          "source": "baseline_text", "char_count": length, "byte_count": length},
                          "restore receipt does not bind the private canary path and nonce size")
        samples = []
        basis = "input_event_stream" if side == "reference" else "win32_raw_input"
        for row, window in zip((rows[0], rows[-1]), WINDOWS, strict=True):
            result = row.get("result", {})
            monitor = result.get("monitor", {})
            smoke.require(result.get("status") == status and result.get("basis") == basis
                          and result.get("window") == window and monitor.get("events") == [],
                          "missing matched clean input windows")
            if side == "candidate":
                sequence, tick = monitor.get("sequence"), monitor.get("last_input_tick_ms")
                smoke.require(monitor.get("registration") == "active" and type(monitor.get("queue_depth")) is int
                              and monitor["queue_depth"] == 0 and type(sequence) is int and sequence >= 0
                              and type(tick) is int and 0 <= tick <= 0xffffffff,
                              "missing healthy Raw Input registration, empty queue, or clock sample")
                samples.append((sequence, tick))
        if samples:
            smoke.require(samples[0] == samples[1], "the input sequence or last-input tick moved inside the interval")


def require_canary(snapshot: dict, canary: Canary, *, restored: bool, original: dict | None = None) -> None:
    expected = canary.restored if restored else canary.original
    smoke.require(snapshot.get("path") == str(canary.path) and snapshot.get("bytesHex") == expected.encode("ascii").hex()
                  and snapshot.get("notified") is restored and isinstance(snapshot.get("fileId"), list)
                  and type(snapshot.get("lastWriteNs")) is int, "the watched canary has an unexpected write or value")
    if original is not None and not restored:
        smoke.require(snapshot == original, "the refused or validate-only canary was modified")


def require_desktop(snapshot: dict, identity: dict, expected: dict) -> None:
    threads = snapshot["threads"]
    smoke.require(snapshot["pid"] == identity["pid"] and snapshot["createTime"] == identity["create_time"]
                  and bool(threads) and all(desktop == expected for desktop in threads.values()),
                  "the original installed peer was not observed on the expected desktop")


def require_launch(launch: dict, pid: int, installed: Path, desktop_target: str) -> None:
    birth, image = launch.get("creationFileTime"), launch.get("image")
    smoke.require(launch.get("desktop") == desktop_target and launch.get("pid") == pid
                  and launch.get("inheritedHandles") == ["stdin", "stdout", "stderr"]
                  and type(birth) is int and birth > 0 and isinstance(image, str) and smoke.same_path(image, installed),
                  "explicit desktop launch does not bind the intended desktop, installed peer, and stdio only")


def require_launch_peer(snapshot: dict, launch: dict) -> None:
    smoke.require(snapshot.get("live") is True and type(snapshot.get("pid")) is int
                  and type(snapshot.get("creationFileTime")) is int
                  and all(snapshot.get(key) == launch[key] for key in ("pid", "creationFileTime", "image")),
                  "the original installed peer PID, exact FILETIME, image, or lifetime changed")


def require_watch_control(snapshot: dict, seed: dict) -> None:
    smoke.require(snapshot == {**seed, "notified": True},
                  "the still-armed negative write witness did not report its post-EOF control")


def require_refusal_pair(private: dict) -> None:
    control = private["defaultLauncherControl"]
    smoke.require(not control["issues"], "the explicit Default launcher control did not pass")
    smoke.require(private["privateDesktop"].get("closed") is True, "the owned non-input desktop did not close")
    private_launch, default_launch = private.get("launch", {}), control.get("launch", {})
    if not private["issues"]:
        smoke.require((private_launch["pid"], private_launch["creationFileTime"])
                      != (default_launch["pid"], default_launch["creationFileTime"])
                      and private_launch["image"] == default_launch["image"],
                      "the explicit desktop arms did not use fresh peers from the same installed image")


def cleanup_confirmed(cleanup: dict, peer: dict | None, *, system_directory: str | None = None) -> bool:
    if (cleanup.get("exitCode") != 0 or cleanup.get("stdoutTail") != "" or cleanup.get("remaining") != 0
            or cleanup.get("remaining_identities") != [] or cleanup.get("forced_terminations") != 0
            or cleanup.get("unowned_suspects") != 0
            or cleanup.get("lookalike_scan") != {"performed": True, "error": None, "suspects": []}
            or {"debugger", "debuggee"}.intersection(cleanup.get("roles", []))):
        return False
    if system_directory is None:
        return True
    rows = cleanup.get("observed", [])
    if not peer or len(rows) not in (1, 2) or cleanup.get("observed_total") != len(rows):
        return False
    if cleanup.get("roles") != (["server"] if len(rows) == 1 else ["descendant", "server"]):
        return False
    if rows.count(peer) != 1 or peer.get("role") != "server":
        return False
    if len(rows) == 1:
        return True
    child = rows[1] if rows[0] == peer else rows[0]
    return (child.get("role") == "descendant" and type(child.get("pid")) is int
            and child["pid"] > 0 and child["pid"] != peer["pid"]
            and type(child.get("create_time")) in (int, float) and child["create_time"] >= peer["create_time"]
            and tuple(child.get("parent") or ()) == (peer["pid"], peer["create_time"])
            and isinstance(child.get("executable"), str)
            and PureWindowsPath(child["executable"]) == PureWindowsPath(system_directory) / "conhost.exe")


async def observe(side: str, cli: Path, adapter: Path, workspace: Path, out: Path,
                  windows: WindowsWitness, desktop: dict, *, default_launcher: bool = False,
                  private: PrivateDesktop | None = None, deferred_receipt: dict | None = None) -> dict:
    out.mkdir()
    project = workspace / "project"
    project.mkdir(parents=True)
    canary = Canary.seed(project)
    case, transition = uuid4().hex, uuid4().hex
    named = plan(case, transition, canary)
    blocked = private is not None
    explicit_desktop = blocked or default_launcher
    control = canary.path.with_name("notification-control.txt")
    if blocked:
        control.write_bytes(b"seed")
    mutant = None if explicit_desktop else op_mutation(named)
    second = plan(case, uuid4().hex) if side == "candidate" and not explicit_desktop else None
    expected_desktop = private.expected if private is not None else desktop["input"]
    target = f"{desktop['station']}\\{expected_desktop['name']}"
    row = deferred_receipt if deferred_receipt is not None else {}
    row.update(issues=[], cleanup={}, canary={}, command=[], desktop={}, wire=[])
    if private is not None:
        row["privateDesktop"] = private.evidence
    frames = []
    pair.save(out / "plans.json", {"named": named, "opMutation": mutant, "reacquire": second})
    try:
        env = pair.environment(workspace, cli, adapter)
        command = [str(cli)]
        if side == "candidate":
            row["pythonPathDirectories"] = pair.require_no_python(env)
            command.append("--legacy-compat")
        command += ["--project", str(project)]
        row.update(command=command, cwd=str(workspace))
        owned = smoke.Owned(cli, adapter, project / "unused-debuggee.dll")
        if side == "candidate":
            row["systemDirectory"] = windows.system_directory()
        async with AsyncExitStack() as resources:
            snapshot = resources.enter_context(windows.watch_canary(canary.path))
            stderr = resources.enter_context((out / "stderr.txt").open("xb"))
            observations = row["canary"]
            observations["seed"] = snapshot()
            require_canary(observations["seed"], canary, restored=False)
            explicit_peer = None
            if explicit_desktop:
                # The wire and drain helpers only need pid, stdin, stdout and wait().
                explicit_peer = await resources.enter_async_context(
                    windows.start_desktop_peer(command, workspace, env, stderr, target),
                )
                process = cast(asyncio.subprocess.Process, explicit_peer)
            else:
                process = await asyncio.create_subprocess_exec(
                    *command, cwd=workspace, env=env, stdin=-1, stdout=-1, stderr=stderr,
                    limit=4 * 1024 * 1024, **smoke.spawn_options(),
                )
            sampler = None
            try:
                owned.bind(process.pid)
                (identity,) = owned.rows.values()
                row["peer"] = identity
                if side == "candidate":
                    smoke.require(smoke.same_path(identity["executable"], cli), "wrong installed native process")
                sampler = asyncio.create_task(smoke.sample(owned))
                peer = smoke.Peer(process, project)
                frames = peer.frames
                row["wire"] = peer.exchanges

                def check_explicit_peer(key: str, launched: DesktopPeer) -> None:
                    observation = launched.observe_identity()
                    row["desktop"][key] = observation
                    require_launch_peer(observation, row["launch"])

                def check_owned_desktop(key: str, owned_desktop: PrivateDesktop) -> None:
                    sample = owned_desktop.snapshot()
                    owned_desktop.evidence[key] = sample
                    smoke.require(sample == expected_desktop, "the owned desktop changed its name or input state")

                if explicit_peer is not None:
                    row["launch"] = dict(explicit_peer.launch)
                    original = explicit_peer.observe_identity()
                    row["launch"].update(image=original["image"], creationFileTime=original["creationFileTime"])
                    require_launch(row["launch"], identity["pid"], cli, target)
                    require_launch_peer(original, row["launch"])

                async with asyncio.timeout(60):
                    init = await peer.initialize()
                    smoke.require(init.get("protocolVersion") == smoke.PROTOCOL, "protocol negotiation failed")
                    smoke.require({smoke.VALIDATE, DIRECT} <= set(await peer.load_tools()), "missing public v1 tools")
                    if explicit_peer is not None:
                        check_explicit_peer("preValidationPeer", explicit_peer)
                        smoke.require(windows.input_state() == desktop, "the active input desktop changed before validation")
                    if private is not None:
                        check_owned_desktop("preValidation", private)
                    require_validation(await peer.call_raw(smoke.VALIDATE, {"plan": named}), named)
                    observations["validated"] = snapshot()
                    require_canary(observations["validated"], canary, restored=False, original=observations["seed"])
                    if mutant is not None:
                        require_validation(await peer.call_raw(smoke.VALIDATE, {"plan": mutant}), mutant, mutant=True)
                        observations["opRefused"] = snapshot()
                        require_canary(observations["opRefused"], canary, restored=False, original=observations["seed"])
                    if explicit_peer is not None:
                        check_explicit_peer("preRunPeer", explicit_peer)
                    if private is not None:
                        check_owned_desktop("before", private)
                    row["desktop"]["before"] = windows.input_state()
                    smoke.require(row["desktop"]["before"] == desktop, "the active input desktop changed before the call")
                    exchange = await peer.call_raw(DIRECT, {"plan": named})
                    if explicit_peer is not None:
                        check_explicit_peer("peer", explicit_peer)
                    if private is not None:
                        check_owned_desktop("terminal", private)
                    observations["terminal"] = snapshot(1500 if not blocked else 0)
                    row["desktop"]["terminal"] = windows.input_state()
                    if explicit_peer is None and side == "candidate":
                        row["desktop"]["peer"] = windows.peer_desktops(process.pid)
                    require_canary(observations["terminal"], canary, restored=not blocked, original=observations["seed"])
                    require_terminal(exchange, named, side=side, canary=canary, blocked=blocked)
                    smoke.require(row["desktop"]["terminal"] == desktop, "the active input desktop changed during the call")
                    if side == "candidate" and explicit_peer is None:
                        require_desktop(row["desktop"]["peer"], identity, expected_desktop)
                    if second is not None:
                        require_validation(await peer.call_raw(smoke.VALIDATE, {"plan": second}), second)
                        reacquired = await peer.call_raw(DIRECT, {"plan": second})
                        require_terminal(reacquired, second, side=side)
                        assert process.stdin is not None
                        smoke.require(process.returncode is None and not process.stdin.is_closing(),
                                      "the original peer did not remain live through reacquisition")
                        row["desktop"]["reacquiredPeer"] = windows.peer_desktops(process.pid)
                        require_desktop(row["desktop"]["reacquiredPeer"], identity, expected_desktop)
                    smoke.require(not peer.late_replies, "uncorrelated late public replies")
            finally:
                try:
                    await smoke.close_peer(process, owned, row["cleanup"])
                finally:
                    if sampler is not None:
                        sampler.cancel()
                        await asyncio.gather(sampler, return_exceptions=True)
                    observations["eof"] = snapshot(250 if blocked else 0)
                    row["desktop"]["eof"] = windows.input_state()
            require_canary(observations["eof"], canary, restored=not blocked, original=observations["seed"])
            smoke.require(observations["eof"] == observations["terminal"], "canary changed after the terminal reply")
            smoke.require(row["desktop"]["eof"] == desktop, "the active input desktop changed before EOF")
            if blocked:
                with control.open("r+b") as stream:
                    stream.write(b"watch control after peer EOF")
                    stream.flush()
                    os.fsync(stream.fileno())
                observations["watchControl"] = snapshot(1500)
                require_watch_control(observations["watchControl"], observations["seed"])
    except (KeyError, TypeError, ValueError, OSError, RuntimeError, psutil.Error) as error:
        row["issues"].append(f"{type(error).__name__}: {error}")
    finally:
        if not cleanup_confirmed(row["cleanup"], row.get("peer"), system_directory=row.get("systemDirectory")):
            row["issues"].append("natural MCP EOF and owned cleanup without adapter or debuggee were not confirmed")
        pair.save(out / "frames.json", frames)
        if deferred_receipt is None:
            pair.save(out / "observations.json", row)
    return row


async def observe_pair(candidate: Path, reference: Path | None, adapter: Path, scratch: Path, archive: Path) -> dict:
    smoke.require(os.name == "nt" and os.environ.get("GITHUB_ACTIONS") == "true"
                  and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted",
                  "named input monitor requires an isolated hosted Windows run")
    windows = WindowsWitness()
    desktop = windows.input_state()
    pair.save(archive / "input-desktop.json", desktop)
    smoke.require(desktop["station"].casefold() == "winsta0" and desktop["input"]["receivesInput"]
                  and desktop["observer"] == desktop["input"], "the hosted observer is not on the active input desktop")
    results = {}
    if reference is not None:
        for side, exe in (("candidate", candidate), ("reference", reference)):
            results[side] = await observe(side, exe, adapter, scratch / side, archive / side, windows, desktop)
    smoke.require(desktop["input"]["name"].casefold() == "default", "the hosted input desktop is not Default")
    private = {}
    refusal = {}
    private_out = archive / "candidate-non-input"
    try:
        try:
            with windows.private_desktop(private) as owned_desktop:
                smoke.require(windows.input_state() == desktop, "creating the fixture changed the active desktop")
                await observe(
                    "candidate", candidate, adapter, scratch / "candidate-non-input", private_out,
                    windows, desktop, private=owned_desktop, deferred_receipt=refusal,
                )
        finally:
            pair.save(archive / "private-desktop.json", private)
        refusal["defaultLauncherControl"] = await observe(
            "candidate", candidate, adapter, scratch / "default-launcher-control",
            private_out / "default-launcher-control", windows, desktop, default_launcher=True,
        )
        try:
            require_refusal_pair(refusal)
            if reference is not None and not refusal["issues"]:
                active, fresh = results["candidate"].get("peer"), refusal.get("peer")
                smoke.require(active is not None and fresh is not None
                              and (active["pid"], active["create_time"]) != (fresh["pid"], fresh["create_time"]),
                              "the refusal did not run in a fresh installed native process")
            smoke.require(windows.input_state() == desktop, "the active input desktop changed after fixture cleanup")
        except ValueError as error:
            refusal["issues"].append(str(error))
    finally:
        if refusal:
            pair.save(private_out / "observations.json", refusal)
    results["candidateNonInput"] = refusal
    return results
