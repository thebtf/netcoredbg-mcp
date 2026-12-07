"""Observe one frozen-wheel attach per hosted POSIX architecture. No qualification receipt."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import tarfile
import urllib.request
import uuid
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory

import psutil

from . import native_installed_pair as pair
from .installed_python_reference import DIGEST, RELEASE, fetch_wheel, install_reference, release_dependencies
from .native_install_metadata import DIRECTORY
from .native_install_runner import REPO, admit, require
from .native_install_target_trace import TargetRuntimeTrace
from .native_lifecycle_driver import build_fixture
from .native_lifecycle_launch import (
    Peer, data_of, identity, live, need, payload, refusal_of, sample_sibling, validate_attach_sample,
)
from .native_linux_clr_attach import RUNTIME, child_identity, observe_pair, pipe_names, private_dir, runtime_prerequisites

ASSETS = {
    "linux-arm64": ("3.2.0-1092", "netcoredbg-linux-arm64.tar.gz", "aarch64"),
    "macos-x64": ("3.1.3-1062", "netcoredbg-osx-amd64.tar.gz", "x86_64"),
    "macos-arm64": ("3.2.0-1092", "netcoredbg-osx-arm64.zip", "arm64"),
}
ATTACHED = "observed-attach-detach-live-target"
REFUSED = "observed-stock-refusal-live-target"
INCONCLUSIVE = "setup-or-inconclusive"
PERMISSION = re.compile(r"permission denied|operation not permitted|access (?:is )?denied|task_for_pid|0x80070005", re.I)


def mcp_reply(record, name, arguments):
    frames = record["mcpFrames"]
    (sent, request), = [(i, frame) for i, frame in enumerate(frames) if frame["direction"] == "sent"
                        and frame.get("method") == "tools/call" and frame["params"]["name"] == name]
    (received, reply), = [(i, frame) for i, frame in enumerate(frames) if frame["direction"] == "received"
                           and frame.get("id") == request["id"] and "method" not in frame]
    require(type(request["id"]) is int and type(reply["id"]) is int and sent < received
            and request["params"]["arguments"] == arguments, f"Uncorrelated public {name} exchange")
    return sent, received, payload(reply["result"])


def stock_exchange(frames, command):
    (request_index, request), = [(i, frame) for i, (kind, frame) in enumerate(frames)
                                 if kind == "-> (C) " and frame.get("command") == command]
    (response_index, response), = [(i, frame) for i, (kind, frame) in enumerate(frames)
                                   if kind == "<- (R) " and frame.get("command") == command]
    require(request.get("type") == "request" and response.get("type") == "response"
            and type(request.get("seq")) is int and type(response.get("request_seq")) is int
            and request["seq"] == response["request_seq"] and request_index < response_index
            and type(response.get("success")) is bool, f"Uncorrelated stock {command} exchange")
    return request_index, response_index, request, response


def stock_frames(text):
    return [(line[:7], json.loads(line[7:])) for line in text.splitlines() if line]


def decide(record):
    try:
        return conclude(record)
    except (KeyError, ValueError, TypeError) as error:
        return INCONCLUSIVE, str(error)


def conclude(record):
    frames = stock_frames(record["stockLog"])
    _, initialized, _, init = stock_exchange(frames, "initialize")
    sent, ready, request, answer = stock_exchange(frames, "attach")
    pid, birth = (record["target"][key] for key in ("pid", "birth"))
    require(init["success"] and initialized < sent and type(request["arguments"].get("processId")) is int
            and request["arguments"]["processId"] == pid, "Stock attach did not address the original CLR target")
    failure_prefix = "Attach failed: "
    if answer["success"]:
        configured, complete, _, answer = stock_exchange(frames, "configurationDone")
        require(ready < configured, "Stock configuration preceded the attach reply")
        ready = complete
        failure_prefix = "Configuration failed: "

    samples = record["samples"]
    before = samples["before"]
    during = samples["afterAttachReply"]
    after = samples["afterStop"]
    for number, reading in enumerate([before, *during, *after], 1):
        validate_attach_sample(reading, number, (pid, birth))
        require(reading["startedUnixMs"] == before["startedUnixMs"] and type(reading["debuggerAttached"]) is bool,
                "Fixture birth or managed state changed meaning across samples")
    require(before["debuggerAttached"] is False and during and after and after[-1]["debuggerAttached"] is False,
            "Missing original detached fixture samples before attach or after stop")
    require(record["adapter"]["pid"] != pid and record["adapterGoneBeforeFinalization"] is True
            and record["peerExit"] == record["targetExit"] == {"forced": False, "code": 0},
            "Adapter exit was unobserved before cleanup, or the harness forced a process")

    _, attach_replied, reply = mcp_reply(record, "attach_debug", {"process_id": pid})
    stop_sent, _, stop = mcp_reply(record, "stop_debug", {})
    require(attach_replied < stop_sent, "Public stop preceded the attach reply")
    begin_stop, end_stop, stop_request, stop_reply = stock_exchange(frames, "disconnect")
    require(ready < begin_stop and stop_request["arguments"].get("terminateDebuggee") is False
            and stop_reply["success"] and refusal_of(*stop) is None and data_of(stop[1]).get("success") is True,
            "No correlated public passive stop and stock disconnect")
    if answer["success"]:
        require(refusal_of(*reply) is None and data_of(reply[1]) == {"success": True, "processId": pid}
                and during[-1]["debuggerAttached"] is True,
                "The public success reply did not produce live CLR attachment")
        # Stock can emit terminated even after ICorDebugProcess::Detach reports an error.
        require(any(frame.get("type") == "event" and frame.get("event") == "terminated"
                    for _, frame in frames[begin_stop + 1:end_stop])
                and "process detach failed" not in record["stockDiagnostics"].lower(),
                "Stock disconnect did not witness detach without a reported CLR error")
        return ATTACHED, "Original target observed detached, attached, and detached alive after stock disconnect"

    message = answer.get("message")
    require(isinstance(message, str) and message and refusal_of(*reply) == failure_prefix + message,
            "Public refusal does not preserve the correlated stock reply")
    require(not any(reading["debuggerAttached"] for reading in [*during, *after]),
            "Stock refusal coincided with CLR attachment")
    require(not PERMISSION.search(message + "\n" + record["stockDiagnostics"]),
            f"Stock refusal may be a runner permission artifact: {message}")
    require(message == f"Failed command '{answer['command']}' : 0x80004001",
            f"Stock returned a refusal, but these bytes do not distinguish unsupported attach from setup: {message}")
    return REFUSED, message


def stock(label, root, evidence, record):
    release, name, arch = ASSETS[label]
    metadata = json.loads((DIRECTORY / f"{release}.json").read_bytes())
    (asset,) = (item for item in metadata["assets"] if item["name"] == name)
    record["stock"] = {"release": release, **asset}
    archive = root / name
    with urllib.request.urlopen(asset["browser_download_url"], timeout=90) as response, archive.open("xb") as output:
        output.write(response.read(asset["size"] + 1))
    require(archive.stat().st_size == asset["size"] and "sha256:" + pair.sha256(archive) == asset["digest"],
            "Stock debugger archive differs from the NCD-046 pin")
    directory = root / "stock"
    if archive.suffix == ".zip":
        with zipfile.ZipFile(archive) as source:
            source.extractall(directory)
    else:
        with tarfile.open(archive) as source:
            source.extractall(directory, filter="data")
    adapter, = (file for file in directory.rglob("netcoredbg") if file.is_file() and not file.is_symlink())
    if archive.suffix == ".zip":
        adapter.chmod(0o755)
    env = pair.environment(root, adapter, adapter)
    for key, argv in {"image": ["/usr/bin/file", "-b", str(adapter)],
                      "version": [str(adapter), "--version"],
                      "buildinfo": [str(adapter), "--buildinfo"]}.items():
        captured = subprocess.run(argv, env=env, cwd=root, capture_output=True, timeout=15)
        (evidence / f"stock-{key}.stdout").write_bytes(captured.stdout)
        (evidence / f"stock-{key}.stderr").write_bytes(captured.stderr)
        require(captured.returncode == 0 and captured.stdout, f"Unable to establish stock {key}")
        record["stock"][key] = captured.stdout.decode(errors="replace").strip()
    image = record["stock"]["image"]
    require(arch in image and "universal" not in image.lower(), f"Stock executable is not a single {arch} slice: {image}")
    record["stock"].update(path=str(adapter), sha256=pair.sha256(adapter), architecture=arch)
    return adapter


def launch_observer(root, evidence, adapter):
    launcher = root / "stock-with-log"
    engine = f"--engineLogging={evidence / 'stock.dap.log'}"
    diagnostic = f"--log={evidence / 'stock.runtime.log'}"
    argv = shlex.join([str(adapter), engine, diagnostic])
    stderr = shlex.quote(str(evidence / "stock.stderr"))
    launcher.write_text(f'#!/bin/sh\nexec {argv} "$@" 2>{stderr}\n', encoding="utf-8")
    launcher.chmod(0o700)
    shutil.copyfile(launcher, evidence / launcher.name)
    return launcher


async def settle(process, result, *, drain=None):
    result["forced"] = False
    try:
        async with asyncio.timeout(10):
            if drain:
                await drain
            await process.wait()
    except TimeoutError:
        if process.returncode is None:
            process.kill()
            result["forced"] = True
        await asyncio.wait_for(process.wait(), 5)
    finally:
        result["code"] = process.returncode


async def mcp_call(peer, name, arguments):
    return await peer.await_response(await peer.begin_tool(name, arguments), 40)


def adapter_identity(peer, diagnostics, adapter):
    (pid,) = re.findall(r"netcoredbg started with PID ([1-9][0-9]*)", diagnostics.read_text(encoding="utf-8"))
    process = psutil.Process(int(pid))
    birth = identity(process)
    require(Path(process.exe()).samefile(adapter) and peer.pid in {p.pid for p in process.parents()}
            and live(*birth) is not None, "The frozen peer's adapter is not the live pinned stock executable")
    return {"pid": birth[0], "birth": birth[1], "exe": str(adapter), "execution": "native (single-slice image on matching runner)"}


async def observe(root, output, reference, adapter, program, record):
    dotnet = need(pair.dotnet_host(), "Pinned .NET SDK not found")
    tmp = root / "t"
    tmp.mkdir(mode=0o700)
    tag = uuid.uuid4().hex
    oracle = output / f"fixture-{tag}"
    oracle.mkdir(mode=0o700)
    launcher = launch_observer(root, output, adapter)
    env = pair.environment(root, reference, launcher)
    env.update(TMPDIR=str(tmp), TEMP=str(tmp), TMP=str(tmp), LOG_LEVEL="DEBUG")
    target_env = {**env, "NCD037_ATTACH_ORACLE_DIR": str(oracle)}
    mac_trace = TargetRuntimeTrace(output) if record["platform"].startswith("macos-") else None
    if mac_trace:
        target_env.update(mac_trace.environment())
    argv = [str(dotnet), "exec", "--fx-version", RUNTIME, str(program), tag]
    record.update(referenceArgv=[str(reference)], targetArgv=argv, tag=tag, sharedTmp=str(tmp),
                  targetExit={}, samples={}, mcpFrames=[])
    with (output / "fixture.stdout").open("xb") as stdout, (output / "fixture.stderr").open("xb") as stderr:
        target = await asyncio.create_subprocess_exec(*argv, env=target_env, cwd=root, stdin=asyncio.subprocess.DEVNULL,
                                                      stdout=stdout, stderr=stderr, start_new_session=True)
        try:
            incarnation = identity(psutil.Process(target.pid))
            number = 0

            def require_original_target():
                process = live(*incarnation)
                require(process is not None and process.ppid() == os.getpid() and process.cmdline() == argv,
                        "Witness is not the original independently spawned tagged fixture")

            async def sample():
                nonlocal number
                require_original_target()
                number += 1
                return await sample_sibling(oracle, number, incarnation)

            record["target"] = {"pid": target.pid, "birth": incarnation[1], "parent": os.getpid()}
            record["samples"]["before"] = await sample()
            require(record["samples"]["before"]["debuggerAttached"] is False, "Fixture began attached")
            if mac_trace:
                record["runtime"] = mac_trace.observe([incarnation])
                require(record["runtime"]["frameworkPatch"] == RUNTIME and record["runtime"]["loadedCoreClr"],
                        "No observed pinned CoreCLR image in the independently started fixture")
            else:
                kernel = child_identity(target)
                record["target"].update(kernel)
                runtime_prerequisites(dotnet, kernel, tmp, record)
                record["originalFifos"] = {}
                with private_dir(tmp) as fd:
                    observe_pair(fd, pipe_names(kernel), record["originalFifos"])
                policy = Path("/proc/sys/kernel/yama/ptrace_scope")
                record["ptraceScope"] = policy.read_text().strip() if policy.is_file() else None
            diagnostics = output / "mcp.stderr"
            with diagnostics.open("xb") as peer_stderr:
                process = await asyncio.create_subprocess_exec(str(reference), env=env, cwd=root, stderr=peer_stderr,
                                                               stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                               start_new_session=True, limit=4 * 1024 * 1024)
                record["peerExit"] = {}
                peer = Peer(process, record["mcpFrames"])
                try:
                    async with asyncio.timeout(120):
                        await peer.initialize()
                        require({"attach_debug", "stop_debug"} <= set(await peer.catalog()), "Missing reference tools")
                        require_original_target()
                        reply = await mcp_call(peer, "attach_debug", {"process_id": target.pid})
                        record["adapter"] = adapter_identity(process, diagnostics, adapter)
                        attach = payload(reply["result"])
                        refused = refusal_of(*attach) is not None
                        record["samples"]["afterAttachReply"] = during = []
                        for _ in range(1 if refused else 5):
                            during.append(await sample())
                            if during[-1]["debuggerAttached"] is True:
                                break
                        await mcp_call(peer, "stop_debug", {})
                        record["adapterGoneBeforeFinalization"] = live(record["adapter"]["pid"], record["adapter"]["birth"]) is None
                        record["samples"]["afterStop"] = after = []
                        for _ in range(5):
                            after.append(await sample())
                            if after[-1]["debuggerAttached"] is False:
                                break
                finally:
                    peer.stdin.close()
                    await settle(process, record["peerExit"], drain=peer.stdout.read())
        finally:
            (oracle / "finish").touch(exist_ok=False)
            await settle(target, record["targetExit"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("platform", choices=ASSETS)
    label = parser.parse_args().platform
    admit(label)
    require(os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
            and getattr(os, "getuid")() == getattr(os, "geteuid")() != 0,
            "An unprivileged explicit hosted dispatch is required")
    run_id, attempt = (int(os.environ[key]) for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"))
    output = pair.owned_evidence("010-reference-attach", label, run_id, attempt)
    output.mkdir(mode=0o700)
    record = {"card": "NCD-010", "scope": "reference-attach", "platform": label, "runId": run_id, "attempt": attempt,
              "sourceSha": os.environ["GITHUB_SHA"], "runnerImage": os.environ["ImageOS"] + ":" + os.environ["ImageVersion"],
              "runnerArch": os.environ["RUNNER_ARCH"], "os": platform.uname()._asdict(),
              "wheelRelease": RELEASE, "wheelSha256": DIGEST, "runtimeVersion": RUNTIME, "phase": "stock"}
    try:
        # CLR diagnostics socket names need a short private TMPDIR shared by both untouched peers.
        with TemporaryDirectory(prefix="n10-", dir="/tmp") as scratch:
            root = Path(scratch).resolve(strict=True)
            adapter = stock(label, root, output, record)
            record["phase"] = "reference-install"
            wheel = fetch_wheel(root)
            requirements = release_dependencies(root)
            _, reference = install_reference(root / "reference", wheel, requirements)
            record["phase"] = "fixture-build"
            program, sources = build_fixture(REPO, root / "f")
            record.update(fixtureSources=sources, fixtureSha256=pair.sha256(program), phase="attach-observation")
            asyncio.run(observe(root, output, reference, adapter, program, record))
        record["phase"] = "classification"
        def text(filename):
            path = output / filename
            if not path.exists():
                return ""
            require(path.stat().st_size <= pair.MAX_ARTIFACT_BYTES, f"Excessive diagnostic output: {filename}")
            return path.read_text(encoding="utf-8", errors="replace")

        verdict, reason = decide({**record, "stockLog": text("stock.dap.log"),
                                  "stockDiagnostics": text("stock.runtime.log") + "\n" + text("stock.stderr")})
    except Exception as error:
        verdict, reason = INCONCLUSIVE, f"{type(error).__name__}: {error}"
    record.update(verdict=verdict, reason=reason, productStatus="NOT_QUALIFIED", adapterGroupCleanupClaim="none")
    pair.save(output / "summary.json", record)
    print(f"{label}: {verdict}: {reason}")
    return int(verdict == INCONCLUSIVE)


if __name__ == "__main__":
    raise SystemExit(main())
