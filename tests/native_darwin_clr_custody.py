"""Compare empty and hard-linked CLR transport namespaces on hosted Darwin only."""

from __future__ import annotations

import argparse
import asyncio
import os
import platform
import re
import stat
import subprocess
import time
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import psutil

from . import native_posix_reference_attach as ref
from .native_install_runner import REPO, admit, require
from .native_install_target_trace import TargetRuntimeTrace
from .native_lifecycle_launch import Peer, data_of, identity, live, refusal_of, sample_sibling, validate_attach_sample


PLATFORMS = ("macos-x64", "macos-arm64")
NATURAL_EXIT = {"forced": False, "code": 0}
TEMP_KEYS = ("TMPDIR", "TMP", "TEMP")
LSOF = "/usr/sbin/lsof"


def key(row):
    return row["device"], row["inode"]


def endpoint_evidence(raw, pids, original) -> dict[str, Any]:
    """Use only lsof's numeric FD and vnode fields; a displayed path is never identity."""
    missing = {"status": "unproven", "reason": "No unambiguous numeric FIFO FD pair on both processes"}
    if not raw.endswith(b"\0\n") or len(set(pids)) != 2:
        return missing
    ends = {key(value): side for side, value in original.items()}
    if set(ends.values()) != {"in", "out"}:
        return missing
    rows = {pid: {"in": [], "out": []} for pid in pids}
    seen_pids = set()
    seen_fds = set()
    pid = None
    for group in raw[:-2].split(b"\0\n"):
        fields = group.split(b"\0")
        first = fields[0]
        if first.startswith(b"p") and first[1:].isdigit():
            pid = int(first[1:])
            if pid not in rows or pid in seen_pids:
                return missing
            seen_pids.add(pid)
        elif pid is not None and first.startswith(b"f") and first[1:].isdigit():
            fd = int(first[1:])
            if (pid, fd) in seen_fds:
                return missing
            seen_fds.add((pid, fd))
            values = {field[:1]: field[1:] for field in fields[1:]}
            if (len(values) != len(fields) - 1 or values.get(b"t") != b"FIFO"
                    or not re.fullmatch(rb"0x[0-9a-fA-F]+", values.get(b"D", b""))
                    or not values.get(b"i", b"").isdigit()):
                continue
            device, inode = int(values[b"D"], 16), int(values[b"i"])
            side = ends.get((device, inode))
            if side is not None:
                rows[pid][side].append({"fd": fd, "device": device, "inode": inode,
                                        "access": os.fsdecode(values.get(b"a", b"")),
                                        "name": values.get(b"n", b"").decode(errors="replace")})
        elif not first.startswith(b"f"):
            return missing
    matches = {}
    for role, pid, access in zip(("target", "adapter"), pids, (("r", "w"), ("w", "r")), strict=True):
        left, right = rows[pid]["in"], rows[pid]["out"]
        if (len(left) != 1 or len(right) != 1 or left[0]["fd"] == right[0]["fd"]
                or (left[0]["access"], right[0]["access"]) != access):
            return missing
        matches[role] = {"pid": pid, "in": left[0], "out": right[0]}
    return {"status": "observed-matching-open-pair", "matches": matches}


def classify_arm(arm, wire, diagnostics, target, *, linked):
    samples = arm["samples"]
    before = samples["before"]
    pending, during, after = (samples[phase] for phase in ("pending", "afterAttachReply", "afterStop"))
    for number, row in enumerate([before, *pending, *during, *after], before["sequence"]):
        validate_attach_sample(row, number, target)
        require(row["startedUnixMs"] == before["startedUnixMs"] and type(row["debuggerAttached"]) is bool,
                "Independent original CLR witness changed birth or state type")
    if not linked:
        require(not any(row["debuggerAttached"] for row in [*pending, *during, *after]),
                "Empty TMPDIR witnessed attachment: unexpected native task/transport route")
    require(before["debuggerAttached"] is False and during and after and after[-1]["debuggerAttached"] is False,
            "Missing detached original before admission or after passive stop")

    frames = ref.stock_frames(wire)
    sequences = [frame.get("seq") for kind, frame in frames if kind == "-> (C) "]
    require(all(type(seq) is int and seq > 0 for seq in sequences) and sequences == sorted(set(sequences)),
            "Stock request sequence was missing, reused, or reordered")
    _, initialized, _, init = ref.stock_exchange(frames, "initialize")
    start, ready, request, answer = ref.stock_exchange(frames, "attach")
    pid = request["arguments"].get("processId")
    require(init["success"] and initialized < start and type(pid) is int and pid == target[0],
            "Stock attach did not address the original target after initialize")
    if answer["success"]:
        config, complete, _, answer = ref.stock_exchange(frames, "configurationDone")
        require(ready < config, "Stock configuration preceded the attach reply")
        ready = complete
    begin, end, stop_request, stopped = ref.stock_exchange(frames, "disconnect")
    attach_sent, attach_received, attach = ref.mcp_reply(arm, "attach_debug", {"process_id": pid})
    stop_sent, _, stop = ref.mcp_reply(arm, "stop_debug", {})
    attach_id, stop_id = (arm["mcpFrames"][i]["id"] for i in (attach_sent, stop_sent))
    require(attach_received < stop_sent and attach_id != stop_id and ready < begin
            and stop_request["arguments"].get("terminateDebuggee") is False and stopped["success"]
            and refusal_of(*stop) is None and data_of(stop[1]).get("success") is True,
            "No correlated MCP stop and stock passive disconnect")
    require(arm["adapter"]["pid"] != pid and arm["adapterGoneBeforeFinalization"] is True
            and arm["peerExit"] == NATURAL_EXIT, "The pinned adapter remained live or the frozen peer did not exit naturally")
    require("process detach failed" not in diagnostics.lower(), "Stock reported a native detach error")
    if linked:
        require(answer["success"] and refusal_of(*attach) is None and data_of(attach[1]) == {"success": True, "processId": pid}
                and during[-1]["debuggerAttached"] is True,
                "Linked TMPDIR did not produce correlated stock success and original CLR attachment")
        require(any(kind == "<- (E) " and frame.get("type") == "event" and frame.get("event") == "terminated"
                    for kind, frame in frames[begin + 1:end]), "Missing incoming stock detach event")
        outcome = "attached-detached"
    else:
        require(not answer["success"], "Empty TMPDIR returned stock success: unexpected native task/transport route")
        message = answer.get("message")
        prefix = "Configuration" if answer["command"] == "configurationDone" else "Attach"
        require(isinstance(message, str) and message and refusal_of(*attach) == f"{prefix} failed: {message}",
                "The public refusal did not preserve the correlated stock failure")
        require(not ref.PERMISSION.search(message + "\n" + diagnostics), "Empty control has a runner permission refusal")
        outcome = "refused-unattached"
    return {"outcome": outcome, "stockResult": answer, "mcpAttachId": attach_id, "mcpStopId": stop_id}


def compare_admissions(record):
    empty, linked = (record["arms"][kind] for kind in ("empty", "linked"))
    require(record["targetExit"] == NATURAL_EXIT and all("classification" in arm for arm in (empty, linked)),
            "Both controls and the original fixture must complete without forced cleanup; see arm evidence")
    require(empty["classification"]["outcome"] == "refused-unattached"
            and linked["classification"]["outcome"] == "attached-detached", "Unexpected results in the two controls")
    require(len({(arm["adapter"]["pid"], arm["adapter"]["birth"]) for arm in (empty, linked)}) == 2
            and empty["tmpdir"] != linked["tmpdir"], "Admissions reused a stock lifetime or TMPDIR")
    previous, following = empty["samples"]["afterStop"][-1], linked["samples"]["before"]
    require((previous["pid"], previous["startedUnixMs"], previous["sequence"] + 1)
            == (following["pid"], following["startedUnixMs"], following["sequence"]),
            "The second admission did not continue the original fixture witness")
    return linked["observer"]["status"]


def path_stat(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return {"device": info.st_dev, "inode": info.st_ino, "uid": info.st_uid, "gid": info.st_gid,
            "mode": info.st_mode, "links": info.st_nlink}


def namespace(directory, names):
    info = path_stat(directory)
    require(info is not None and stat.S_ISDIR(info["mode"]) and stat.S_IMODE(info["mode"]) == 0o700
            and info["uid"] == getattr(os, "geteuid")(), "Expected an owned private transport directory")
    return {"path": str(directory), "directory": info, "entries": sorted(p.name for p in directory.iterdir()),
            "endpoints": {side: path_stat(directory / name) for side, name in names.items()}}


async def read_fds(output, phase, lifetimes):
    argv = [LSOF, "-nP", "-p", ",".join(str(pid) for pid, _ in lifetimes), "-F0puftaDikn"]
    result = {"argv": argv, "lifetimes": lifetimes, "reliable": False, "startedMonotonicNs": time.monotonic_ns()}
    if not all(live(*item) is not None for item in lifetimes):
        return {**result, "reason": "An original process was gone before lsof"}, b""
    try:
        proc = await asyncio.to_thread(subprocess.run, argv, capture_output=True, timeout=6,
                                       env={"PATH": "/usr/bin:/usr/sbin", "LC_ALL": "C"})
    except (OSError, subprocess.TimeoutExpired) as error:
        return {**result, "reason": str(error)}, b""
    for suffix, contents in (("stdout", proc.stdout), ("stderr", proc.stderr)):
        require(len(contents) <= ref.pair.MAX_ARTIFACT_BYTES, "Excessive lsof diagnostic output")
        (output / f"{phase}.lsof.{suffix}").write_bytes(contents)
    observed = all(live(*item) is not None for item in lifetimes)
    return {**result, "finishedMonotonicNs": time.monotonic_ns(), "returnCode": proc.returncode,
            "reliable": observed and proc.returncode == 0}, proc.stdout


def saved_text(output, name):
    path = output / name
    if not path.exists():
        return ""
    require(path.stat().st_size <= ref.pair.MAX_ARTIFACT_BYTES, f"Excessive diagnostic output: {name}")
    return path.read_text(encoding="utf-8", errors="replace")


async def admission(root, output, reference, adapter, target, private, sample, original, snapshot, arm, *, linked):
    output.mkdir(mode=0o700)
    work = root / output.name
    work.mkdir(mode=0o700)
    launcher = ref.launch_observer(work, output, adapter)
    env = ref.pair.environment(root, reference, launcher)
    env.update(dict.fromkeys(TEMP_KEYS, str(private)), LOG_LEVEL="DEBUG")
    arm.update(mcpFrames=[], peerExit={}, snapshots={}, samples={"pending": [], "afterAttachReply": [], "afterStop": []},
               observer={"status": "unproven", "reason": "No matching open FD pair observed"}, tmpdir=str(private))
    samples = arm["samples"]
    diagnostics = output / "mcp.stderr"
    with diagnostics.open("xb") as stderr:
        process = await asyncio.create_subprocess_exec(str(reference), env=env, cwd=root, stderr=stderr,
                                                       stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                       start_new_session=True, limit=4 * 1024 * 1024)
        peer = Peer(process, arm["mcpFrames"])
        try:
            async with asyncio.timeout(120):
                await peer.initialize()
                require({"attach_debug", "stop_debug"} <= set(await peer.catalog()), "Missing frozen reference tools")
                samples["before"] = await sample()
                require(samples["before"]["debuggerAttached"] is False, "Original fixture was attached before admission")
                arm["snapshots"]["beforeAttach"] = snapshot(private)
                before = arm["snapshots"]["beforeAttach"]["private"]
                require(set(before["entries"]) == ({Path(path).name for path in arm["linkedPaths"]} if linked else set())
                        and before == arm["preparedNamespace"], "The prepared adapter TMPDIR changed before admission")
                request = await peer.begin_tool("attach_debug", {"process_id": target[0]})
                result = asyncio.create_task(peer.await_response(request, 40))
                try:
                    while not result.done():
                        samples["pending"].append(await sample())
                    await result
                finally:
                    if not result.done():
                        result.cancel()
                    await asyncio.gather(result, return_exceptions=True)
                try:
                    arm["adapter"] = ref.adapter_identity(process, diagnostics, adapter)
                    handle = arm["adapter"]["pid"], arm["adapter"]["birth"]
                    for _ in range(5 if linked else 3):
                        samples["afterAttachReply"].append(await sample())
                        if samples["afterAttachReply"][-1]["debuggerAttached"]:
                            break
                    arm["snapshots"]["beforeStop"] = snapshot(private)
                    attached_before = samples["afterAttachReply"][-1]["debuggerAttached"]
                    fd, raw = await read_fds(output, "before-stop", (target, handle))
                    arm["fdCapture"] = fd
                    samples["afterAttachReply"].append(await sample())
                    attached_after = samples["afterAttachReply"][-1]["debuggerAttached"]
                    if fd["reliable"]:
                        arm["fdObservation"] = endpoint_evidence(raw, (target[0], handle[0]), original)
                        if linked and attached_before is True and attached_after is True:
                            arm["observer"] = arm["fdObservation"]
                finally:
                    await ref.mcp_call(peer, "stop_debug", {})
                arm["adapterGoneBeforeFinalization"] = live(*handle) is None
                arm["snapshots"]["afterStop"] = snapshot(private)
                for _ in range(5):
                    samples["afterStop"].append(await sample())
                    if samples["afterStop"][-1]["debuggerAttached"] is False:
                        break
        finally:
            peer.stdin.close()
            await ref.settle(process, arm["peerExit"], drain=peer.stdout.read())
    arm["classification"] = classify_arm(arm, saved_text(output, "stock.dap.log"),
                                         saved_text(output, "stock.runtime.log") + "\n" + saved_text(output, "stock.stderr"),
                                         target, linked=linked)


async def observe(root, output, reference, adapter, program, record):
    source, empty, links = (root / name for name in ("s", "e", "l"))
    oracle = output / "fixture-oracle"
    for directory in (source, empty, links, oracle):
        directory.mkdir(mode=0o700)
    trace = TargetRuntimeTrace(output)
    dotnet = ref.need(ref.pair.dotnet_host(), "Pinned .NET SDK not found")
    argv = [str(dotnet), "exec", "--fx-version", ref.RUNTIME, str(program), uuid.uuid4().hex]
    env = ref.pair.environment(root, dotnet, adapter)
    env.update(dict.fromkeys(TEMP_KEYS, str(source)), NCD037_ATTACH_ORACLE_DIR=str(oracle), **trace.environment())
    record.update(targetArgv=argv, targetExit={}, arms={})
    with (output / "fixture.stdout").open("xb") as stdout, (output / "fixture.stderr").open("xb") as stderr:
        child = await asyncio.create_subprocess_exec(*argv, env=env, cwd=root, stdin=asyncio.subprocess.DEVNULL,
                                                     stdout=stdout, stderr=stderr, start_new_session=True)
        try:
            target = identity(psutil.Process(child.pid))
            record["target"] = {"pid": target[0], "birth": target[1], "parent": os.getpid()}
            number = 0

            async def sample():
                nonlocal number
                process = live(*target)
                require(process is not None and process.ppid() == os.getpid() and process.cmdline() == argv,
                        "Witness is not the original independently started tagged fixture")
                number += 1
                requested = time.monotonic_ns()
                row = await sample_sibling(oracle, number, target)
                row.update(requestedMonotonicNs=requested, readMonotonicNs=time.monotonic_ns())
                if number == 1:
                    record["baseline"] = row
                require(row["startedUnixMs"] == record["baseline"]["startedUnixMs"], "Target CLR birth changed")
                return row

            require((await sample())["debuggerAttached"] is False, "Fixture began attached")
            record["runtime"] = trace.observe([target])
            require(record["runtime"]["frameworkPatch"] == ref.RUNTIME and record["runtime"]["loadedCoreClr"],
                    "No observed pinned CoreCLR image in the original fixture")
            names = {side: f"clr-debug-pipe-{target[0]}-{int(target[1])}-{side}" for side in ("in", "out")}
            record["endpointNames"] = names
            record["originalNamespace"] = namespace(source, names)
            record["initialTargetFDs"], _ = await read_fds(output, "baseline", (target,))
            original = record["originalNamespace"]["endpoints"]
            require(all(row and stat.S_ISFIFO(row["mode"]) and row["uid"] == getattr(os, "geteuid")() and row["links"] == 1
                        for row in original.values()), "Original CLR pair not found in the owned TMPDIR: transport route unproven")
            require(len({key(row) for row in original.values()}) == 2, "Original CLR endpoints are not distinct FIFO inodes")

            def snapshot(private):
                return {"source": namespace(source, names), "private": namespace(private, names)}

            for kind, private in (("empty", empty), ("linked", links)):
                linked = kind == "linked"
                arm: dict[str, Any] = {"linkedPaths": []}
                record["arms"][kind] = arm
                require(namespace(source, names)["endpoints"] == original,
                        "The original CLR pair changed before the next admission")
                if linked:
                    for name in names.values():
                        os.link(source / name, private / name, follow_symlinks=False)
                        arm["linkedPaths"].append(str(private / name))
                    staged = snapshot(private)
                    arm["linkCreation"] = staged
                    expected = {side: {**row, "links": 2} for side, row in original.items()}
                    require(staged["source"]["endpoints"] == staged["private"]["endpoints"] == expected,
                            "Staging did not produce only hard links to the original CLR pair")
                arm["preparedNamespace"] = namespace(private, names)
                try:
                    await admission(root, output / kind, reference, adapter, target, private, sample, original, snapshot, arm,
                                    linked=linked)
                except Exception as error:
                    arm["error"] = f"{type(error).__name__}: {error}"
                if not linked:
                    require(arm.get("peerExit") == NATURAL_EXIT and arm.get("adapterGoneBeforeFinalization") is True
                            and bool(after := arm.get("samples", {}).get("afterStop")) and after[-1]["debuggerAttached"] is False,
                            "The empty admission did not retire safely before the linked admission")
        finally:
            (oracle / "finish").touch(exist_ok=False)
            await ref.settle(child, record["targetExit"])
            if "endpointNames" in record:
                record["afterTargetExit"] = {label: namespace(directory, record["endpointNames"])
                                             for label, directory in (("source", source), ("empty", empty), ("linked", links))}
                for label, arm in record["arms"].items():
                    snapshots = arm.get("snapshots", {})
                    if snapshots:
                        snapshots["afterTargetExit"] = {"source": record["afterTargetExit"]["source"],
                                                         "private": record["afterTargetExit"][label]}
                        arm["observedPathDisappearances"] = [
                            {"path": str(Path(old[area]["path"]) / name), "previous": first, "later": second}
                            for (first, old), (second, new) in zip(snapshots.items(), list(snapshots.items())[1:])
                            for area in ("source", "private") for side, name in record["endpointNames"].items()
                            if old[area]["endpoints"][side] is not None and new[area]["endpoints"][side] is None
                        ]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("platform", choices=PLATFORMS)
    label = parser.parse_args().platform
    admit(label)
    require(os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch" and getattr(os, "getuid")() == getattr(os, "geteuid")() != 0,
            "An unprivileged explicit hosted dispatch is required")
    run_id, attempt = (int(os.environ[key]) for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"))
    output = ref.pair.owned_evidence("010-darwin-clr-custody", label, run_id, attempt)
    output.mkdir(mode=0o700)
    record = {"card": "NCD-010", "scope": "darwin-clr-custody", "platform": label, "runId": run_id, "attempt": attempt,
              "sourceSha": os.environ["GITHUB_SHA"], "runnerImage": os.environ["ImageOS"] + ":" + os.environ["ImageVersion"],
              "runnerArch": os.environ["RUNNER_ARCH"], "os": platform.uname()._asdict(), "runtimeVersion": ref.RUNTIME,
              "wheelRelease": ref.RELEASE, "wheelSha256": ref.DIGEST, "productStatus": "NOT_QUALIFIED",
              "numericPidAuthority": "unproven", "unlinkActor": "unproven", "fifoAuthority": "unproven",
              "adapterExitStatus": "unproven",
              "verdict": "inconclusive-or-unexpected-route"}
    try:
        with TemporaryDirectory(prefix="n10-", dir="/tmp") as scratch:
            root = Path(scratch).resolve(strict=True)
            adapter = ref.stock(label, root, output, record)
            wheel = ref.fetch_wheel(root)
            _, reference = ref.install_reference(root / "reference", wheel, ref.release_dependencies(root))
            program, sources = ref.build_fixture(REPO, root / "f")
            record.update(fixtureSources=sources, fixtureSha256=ref.pair.sha256(program))
            asyncio.run(observe(root, output, reference, adapter, program, record))
        record["fifoAuthority"] = compare_admissions(record)
        record["verdict"] = "transport-contrast-observed"
    except Exception as error:
        record["error"] = f"{type(error).__name__}: {error}"
    ref.pair.save(output / "summary.json", record)
    print(f"{label}: {record['verdict']}; FIFO descriptor evidence: {record['fifoAuthority']}")
    return int(record["verdict"] != "transport-contrast-observed")


if __name__ == "__main__":
    raise SystemExit(main())
