"""Observe the installed server DLL holding a real stock configuration request."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import psutil

from .native_darwin_clr_custody import TEMP_KEYS, namespace, path_stat
from .native_install_runner import REPO, require, run, sha256
from .native_install_target_trace import TargetRuntimeTrace
from .native_lifecycle_launch import (
    attached_adapter_matches, child_environment, identity, live, need, payload, sample_sibling,
)
from .native_posix_reference_attach import RUNTIME, pair, settle
from .stock_dap_client import StockDapClient

WITNESSED = "observed-original-exit-before-configuration"


def build(dotnet, name, work, record):
    directory = REPO / "tests" / "fixtures" / name
    project = directory / f"{name}.csproj"
    output = work / name
    run(dotnet, "build", project, "-c", "Release", "--disable-build-servers", "-o", output, timeout=120)
    binary = output / f"{name}.dll"
    record[name] = {"assemblySha256": sha256(binary),
                    "sources": {path.name: sha256(path) for path in (project, directory / "Program.cs")}}
    return binary


async def wire(data, *, receiving=False):
    reader = asyncio.StreamReader()
    reader.feed_data(data)
    reader.feed_eof()
    frames = []
    client = StockDapClient(SimpleNamespace(stdin=None, stdout=reader))
    while not reader.at_eof():
        try:
            frames.append(await client.read_frame(first_header_byte_already_read=receiving and not frames))
        except asyncio.IncompleteReadError:
            if not receiving:
                raise ValueError("A partial outgoing DAP frame reached the live pipe") from None
            # The reader can be between bytes of a later unsolicited event at the gate.
            break
    return frames


async def require_held(sent, received, pid, sequence):
    requests = await wire(sent)
    require(requests and all(request.get("type") == "request" and type(request.get("seq")) is int
                             for request in requests), "Invalid outgoing DAP request")
    commands = [request.get("command") for request in requests]
    sequences = [request["seq"] for request in requests]
    require(commands == ["initialize", "setExceptionBreakpoints", "attach"] and
            sequences == sorted(set(sequences)) and type(sequence) is int and sequence == sequences[-1] + 1,
            "The held request was not the one configurationDone after a single attach")
    attach = requests[-1]
    require(attach["arguments"]["processId"] == pid, "Stock attach did not name the original fixture")
    responses = [frame for frame in await wire(received, receiving=True)
                 if frame.get("type") == "response" and
                 (frame.get("command") == "attach" or frame.get("request_seq") == attach["seq"])]
    require(len(responses) == 1 and responses[0].get("command") == "attach" and
            type(responses[0].get("request_seq")) is int and responses[0]["request_seq"] == attach["seq"] and
            responses[0].get("success") is True, "No original correlated stock attach success before the gate")
    return responses[0]


async def require_retirement_wire(held, final, sequence):
    require(final.startswith(held), "Final outgoing capture does not retain the held prefix")
    remaining = await wire(final[len(held):])
    if not remaining:
        return
    require(len(remaining) == 1, "Unexpected additional DAP traffic after the original fixture exited")
    request = remaining[0]
    arguments = request.get("arguments") or {}
    require(request.get("type") == "request" and request.get("command") == "disconnect" and
            type(request.get("seq")) is int and request["seq"] > sequence and
            arguments.get("terminateDebuggee") is False and arguments.get("restart") is False,
            "A configuration write, command replay or non-passive request reached the live pipe")


def require_refusal(reply):
    _, body = payload(reply)
    require(body.get("state") == "unknown" and body.get("error") ==
            "Attach outcome and cleanup are unconfirmed; do not retry automatically." and
            (body.get("data") or {}).get("success") is not True and
            str((body.get("data") or {}).get("diagnostic", "")).endswith("error: InvalidOperationException)."),
            f"Expected an uncertain attach refusal without automatic retry, got {body}")


async def wait_until(predicate, message, timeout):
    deadline = time.monotonic() + timeout
    while not predicate():
        require(time.monotonic() < deadline, message)
        await asyncio.sleep(.025)


async def read_checkpoint(process, path):
    await wait_until(lambda: path.is_file() or process.returncode is not None,
                     f"The installed DLL probe did not publish {path.name}", 40)
    require(path.is_file(), f"The installed DLL probe exited before publishing {path.name}")
    return json.loads(path.read_bytes())


@asynccontextmanager
async def owned_process(argv, work, env, evidence, exit_record, on_cleanup):
    with (evidence / "stdout").open("xb") as stdout, (evidence / "stderr").open("xb") as stderr:
        child = await asyncio.create_subprocess_exec(*argv, env=env, cwd=work, stdin=asyncio.subprocess.DEVNULL,
                                                     stdout=stdout, stderr=stderr, start_new_session=True)
        try:
            yield child
        finally:
            if child.returncode is None:
                on_cleanup()
            await settle(child, exit_record)


@asynccontextmanager
async def fixture(dotnet, program, debugger, work, evidence, row):
    evidence.mkdir()
    temp = work / evidence.name
    temp.mkdir(mode=0o700)
    nonce = uuid.uuid4().hex
    trace = TargetRuntimeTrace(evidence)
    argv = [str(dotnet), "exec", "--fx-version", RUNTIME, str(program), str(evidence), nonce]
    env = child_environment(work, dotnet, debugger, dotnet)
    env.update(dict.fromkeys(TEMP_KEYS, str(temp)), **trace.environment())
    row.update(argv=argv, nonce=nonce, exit={})
    async with owned_process(argv, work, env, evidence, row["exit"], lambda: (evidence / "finish").touch()) as child:
        birth = identity(psutil.Process(child.pid))
        process = need(live(*birth), "The owned CLR fixture did not start")
        require(process.ppid() == os.getpid() and process.cmdline() == argv,
                "Refusing a target not bound to the independently started CLR fixture")
        row["identity"] = {"pid": birth[0], "birth": birth[1], "parent": os.getpid()}
        row["before"] = await sample_sibling(evidence, 1, birth)
        require(row["before"].get("nonce") == nonce and row["before"].get("debuggerAttached") is False,
                "The first oracle sample did not attest to this detached fixture")
        row["runtime"] = trace.observe([birth])
        require(row["runtime"]["frameworkPatch"] == RUNTIME and row["runtime"]["loadedCoreClr"],
                "The owned fixture did not load the pinned CoreCLR")
        names = {side: f"clr-debug-pipe-{birth[0]}-{int(birth[1])}-{side}" for side in ("in", "out")}
        row["namespace"] = namespace(temp, names)
        require(all(endpoint is not None and stat.S_ISFIFO(endpoint["mode"])
                    for endpoint in row["namespace"]["endpoints"].values()), "Missing original CLR FIFO pair")
        yield child, birth, names


async def observe(installed, debugger, work, capture, record):
    dotnet = need(pair.dotnet_host(), "The runner .NET host is missing")
    artifacts = record["witnessArtifacts"] = {}
    program = build(dotnet, "NativeDarwinHandoffTarget", work, artifacts)
    probe = build(dotnet, "NativeDarwinHandoffProbe", work, artifacts)
    server = Path(installed["server"])
    require(sha256(server) == installed["serverSha256"], "The verified installed server DLL changed")
    original = record["original"] = {}
    decoy = record["decoy"] = {}
    original_oracle, decoy_oracle = capture / "original", capture / "decoy"
    async with (fixture(dotnet, program, debugger, work, original_oracle, original) as (target, birth, names),
                fixture(dotnet, program, debugger, work, decoy_oracle, decoy) as (_, other, decoy_names)):
        require(birth[0] != other[0] and live(*birth) is not None, "Original and decoy must be separate live processes")
        argv = [str(dotnet), str(probe), str(server), installed["serverSha256"], str(debugger), str(target.pid), str(capture)]
        env = child_environment(work, dotnet, debugger, dotnet)
        record["probeArgv"], record["probeExit"] = argv, {}
        async with owned_process(argv, work, env, capture, record["probeExit"], lambda: (capture / "abandon").touch()) as child:
            held = await read_checkpoint(child, capture / "held.json")
            record["gateObservedMonotonicNs"] = time.monotonic_ns()
            require(held["server"] == str(server) and held["serverSha256"] == installed["serverSha256"],
                    "The gate belongs to a different server DLL")
            sent = (capture / "held-sent.dap").read_bytes()
            record["stockAttachReply"] = await require_held(sent, (capture / "held-received.dap").read_bytes(),
                                                            target.pid, held["sequence"])
            adapter = psutil.Process(held["adapterPid"])
            adapter_id = identity(adapter)
            image = Path(adapter.exe())
            stage, lease = Path(held["stage"]), Path(held["lease"])
            require(adapter.ppid() == child.pid and image.parent == stage and live(*adapter_id) is not None and
                    attached_adapter_matches(image, debugger, staged=True), "No live exact stock adapter at the gate")
            record["adapterAtGate"] = {"pid": adapter_id[0], "birth": adapter_id[1], "parent": child.pid,
                                       "image": str(image), "sha256": sha256(image), "stage": path_stat(stage)}
            linked = record["leaseAtGate"] = namespace(lease, names)
            require(linked["entries"] == sorted(names.values()) and
                    all(linked["endpoints"][side] is not None and
                        all(linked["endpoints"][side][key] == original["namespace"]["endpoints"][side][key]
                            for key in ("device", "inode")) for side in names),
                    "The private adapter lease did not contain the original CLR FIFO pair")
            require(target.returncode is None and live(*birth) is not None, "Original fixture was not live at the held gate")
            original["finishRequestedMonotonicNs"] = time.monotonic_ns()
            (original_oracle / "finish").touch(exist_ok=False)
            try:
                await asyncio.wait_for(target.wait(), 10)
            except TimeoutError:
                raise ValueError("Inconclusive: the original CLR could not service finish at the held gate") from None
            finish_path = original_oracle / "finished.json"
            require(target.returncode == 0 and live(*birth) is None and finish_path.is_file(),
                    "Inconclusive: the original CLR did not exit through its owned finish control")
            finish = original["finished"] = json.loads(finish_path.read_bytes())
            require(finish == {key: original["before"][key] for key in ("nonce", "pid", "startedUnixMs")},
                    "The finish receipt did not come from the original CLR lifetime")
            original["exitObservedMonotonicNs"] = time.monotonic_ns()
            record["verdict"] = "handoff-not-proven"
            (capture / "release").touch(exist_ok=False)
            resumed = await read_checkpoint(child, capture / "resumed.json")
            require(resumed == {"sequence": held["sequence"]}, "The held configuration did not resume")
            require_refusal(await read_checkpoint(child, capture / "reply.json"))
            await wait_until(lambda: live(*adapter_id) is None and path_stat(stage) is None and path_stat(lease) is None,
                             "The exact adapter, stage or FIFO lease survived automatic retirement", 20)
            record["retiredBeforeRegistryDisposalMonotonicNs"] = time.monotonic_ns()
            reading = decoy["afterRetirement"] = await sample_sibling(decoy_oracle, 2, other)
            require(reading == {**decoy["before"], "sequence": 2} and
                    namespace(Path(decoy["namespace"]["path"]), decoy_names) == decoy["namespace"],
                    "The same decoy did not remain detached with unchanged CLR endpoints")
            (capture / "observed").touch(exist_ok=False)
            await asyncio.wait_for(child.wait(), 10)
            require(child.returncode == 0, "The installed DLL probe did not drain cleanly")
            require(json.loads((capture / "sessions.json").read_bytes()) == {"preparedSessions": 1},
                    "The installed DLL prepared another stock adapter")
            await require_retirement_wire(sent, (capture / "final-sent.dap").read_bytes(), held["sequence"])
    require(all(row["exit"] == {"forced": False, "code": 0} for row in (original, decoy)),
            "The owned fixtures did not drain naturally")
    require((decoy_oracle / "finished.json").is_file(), "The decoy did not service its own finish control")
