"""Capture attached memory with the already installed peers and prebuilt NativePauseApp."""

from __future__ import annotations

import json
import shutil
from pathlib import Path, PurePosixPath, PureWindowsPath

from . import native_installed_pair as pair
from . import native_lifecycle_launch as lifecycle
from .native_lifecycle_driver import WITNESS_DIRS, clean_eof, preserve
from .native_lifecycle_launch import ATTACH_CASE_MEMORY, ATTACH_METRIC, require

FIXTURE = lifecycle.FIXTURE_DIRECTORY.name
VERDICT_FILE = "memory-verdict.json"
ATTACHED_RSS_OBSERVED = "ATTACHED_RSS_OBSERVED"
NATIVE_THRESHOLD_ENFORCED = "NATIVE_THRESHOLD_ENFORCED"


def _peer(side: str, platform: str, journey: str, *, qualification: bool = False) -> str:
    peers = {"candidate": "native", "reference": "python"}
    require(side in peers and (
        (journey == ATTACH_METRIC and platform == "linux-x64") or
        (journey == ATTACH_CASE_MEMORY and platform in lifecycle.PLATFORMS and (side == "candidate" or qualification))
    ), f"Unsupported attached memory cell: {platform}/{journey}/{side}")
    return peers[side]


def _read(path: Path):
    return json.loads(path.read_bytes())


def _replay(frames: list[dict], expected: list[tuple[str, dict | None, dict]]) -> list[tuple[int, bool, dict, dict]]:
    calls = [(index, frame) for index, frame in enumerate(frames)
             if frame.get("direction") == "sent" and frame.get("method") == "tools/call"]
    require([frame["params"]["name"] for _, frame in calls] == [name for name, _, _ in expected],
            "Attached memory calls differ from the owned journey")
    ids = [frame["id"] for _, frame in calls]
    require(all(type(i) is int and i > 0 for i in ids) and ids == sorted(set(ids)), "Invalid attached memory request IDs")
    replies = {}
    for index, frame in enumerate(frames):
        if frame.get("direction") == "received" and frame.get("id") in ids and "method" not in frame:
            request_id = frame["id"]
            require(type(request_id) is int and request_id not in replies and frame.get("jsonrpc") == "2.0" and
                    "result" in frame and "error" not in frame, "Invalid attached memory response")
            replies[request_id] = (index, frame["result"])
    result = []
    for index, ((sent_at, frame), (name, arguments, body)) in enumerate(zip(calls, expected, strict=True)):
        request_id = frame["id"]
        next_call = calls[index + 1][0] if index + 1 < len(calls) else len(frames)
        require(request_id in replies and sent_at < replies[request_id][0] < next_call,
                f"Missing ordered original reply for {name}")
        params = frame["params"]
        require(frame.get("jsonrpc") == "2.0" and "_meta" not in params and
                (arguments is None or params["arguments"] == arguments), f"Unexpected wire operands for {name}")
        is_error, actual = lifecycle.tool_payload(name, replies[request_id][1])
        require(actual == body, f"{name} observation differs from the original reply")
        result.append((request_id, is_error, actual, params["arguments"]))
    return result


def require_adapter_identity(attach: dict, provenance: dict, platform: str, journey: str, native: bool,
                             expected_adapter: tuple[str, str] | None) -> None:
    staged = attach.get("stageVerified")
    path_type = PureWindowsPath if platform == "windows-x64" else PurePosixPath
    image = path_type(attach["adapter"]["image"])
    if native and staged is True:
        require(image.is_absolute() and image.parent.name.startswith(".native-passive-stage-"),
                "Attach adapter is not the observed staged stock image")
        return
    if not native and staged is False:
        return
    require(native and staged is False and platform == "windows-x64" and journey == ATTACH_CASE_MEMORY,
            "Attach adapter is not the observed staged stock image")
    configured, digest = lifecycle.need(expected_adapter, "Missing the original configured stock debugger identity")
    expected = path_type(configured)
    require(expected.is_absolute() and image == expected == path_type(provenance.get("debugger", "")) and
            len(digest) == 64 and all(char in "0123456789abcdef" for char in digest) and
            attach.get("adapterImageSha256") == provenance.get("debuggerSha256") == digest,
            "Direct Windows attach did not use the original configured stock debugger")


def require_observation(out: Path, side: str, platform: str, source_sha: str, journey: str, *,
                        qualification: bool = False, expected_adapter: tuple[str, str] | None = None) -> dict:
    peer = _peer(side, platform, journey, qualification=qualification)
    native = peer == "native"
    linux = platform == "linux-x64"
    observed = _read(out / "observation.json")
    cleanup = _read(out / "cleanup.json")
    eof = cleanup.get("eof")
    require(clean_eof(eof) and cleanup.get("remaining") == [] and cleanup.get("failure", False) is None and
            cleanup.get("teardownErrors") == [], "Missing clean peer EOF without escalation or owned residue")
    require(observed.get("peer") == peer and observed.get("platform") == platform and
            observed.get("journey") == journey and observed.get("eof") == {"exit_code": 0, "remaining": 0},
            "No completed observation for this attached memory cell")
    attach = observed["attach"]
    stages = cleanup["stages"]
    require(attach == stages["attach"] and attach["route"] == "attached" and
            attach["targetExit"] == {"code": 0, "forcedByObserver": False} and attach["remainingAttachScratch"] == [],
            "Original attach, natural target exit or passive cleanup evidence is missing")
    target, adapter, anchor = attach["target"], attach["adapter"], cleanup["peerIdentity"]
    provenance = observed["provenance"]
    require(provenance["sha"] == source_sha and provenance["peerPid"] == anchor["pid"] and
            adapter in cleanup["observedProcesses"], "Attach did not use the observed installed peer and adapter")
    require_adapter_identity(attach, provenance, platform, journey, native, expected_adapter)
    if native:
        require(attach["stageVerified"] is True, "Direct Windows stock attach does not prove passive stop")
        path_type = PurePosixPath if linux else PureWindowsPath
        require(not any(path_type(row["image"]).name.casefold().startswith("python")
                        for row in cleanup["observedProcesses"]), "Observed Python in the native peer process tree")

    witness = out / "witnesses" / WITNESS_DIRS[journey]
    incarnation = target["pid"], target["birth"]
    before, during, after = (_read(witness / f"sample-{number}.json") for number in (1, 2, 3))
    require((before, during, after) == (attach["before"], attach["duringAttach"], attach["afterPassiveStop"]) and
            before["startedUnixMs"] == during["startedUnixMs"] == after["startedUnixMs"] and
            lifecycle.managed_attachment_transition(before, during, after, incarnation) == "observed-detached",
            "The original target samples do not prove attach and passive detach")

    expected = []
    if native and linux:
        expected.append(("get_debug_state", {}, attach["stateBefore"]))
    attach_index = len(expected)
    expected.append(("attach_debug", {"process_id": target["pid"]}, attach["attachReply"]))
    if native:
        expected.append(("terminate_debug", {}, attach["terminateRefusal"]))
    measure_index = len(expected)
    measurement = attach["caseMemory" if journey == ATTACH_CASE_MEMORY else "memory"]
    metric_specs = [("owned", target["pid"])]
    if native:
        metric_specs.append(("adapter", adapter["pid"]))
    if journey == ATTACH_CASE_MEMORY:
        expected.extend((name, {"plan": measurement["plan"]}, measurement[field]) for name, field in (
            ("runtime_smoke_validate_plan", "validation"), ("run_runtime_smoke", "reply")))
    else:
        expected.extend(("run_runtime_smoke", None, measurement[name]["reply"]) for name, _ in metric_specs)
    stop_index = len(expected)
    expected.extend((("stop_debug", {}, attach["stopReply"]), ("get_debug_state", {}, attach["stateAfterStop"])))
    if journey == ATTACH_METRIC and native:
        expected.append(("run_runtime_smoke", None, measurement["detached"]["reply"]))

    frames = _read(out / "frames.json")
    exchanges = _replay(frames, expected)
    replies = [(error, body) for _, error, body, _ in exchanges]
    for (name, _, _), reply in zip(expected, replies, strict=True):
        refusal = lifecycle.refusal_of(*reply)
        if name == "terminate_debug":
            require(refusal == "Cannot terminate an externally owned process. Use stop_debug for passive detach.",
                    "Native termination did not refuse the independent target")
        else:
            require(refusal is None, f"{name} returned a tool error instead of a journey outcome")
    if attach_index:
        require(lifecycle.state_event(replies[0][1]) == "idle", "Peer was not idle before attach")
    require(lifecycle.data_of(replies[attach_index][1]) == {"success": True, "processId": target["pid"]},
            "Attach named a different process")
    lifecycle.require_installed_passive_stop(attach, replies[stop_index])
    if native:
        require("CLR detach is unconfirmed" in attach["stopReply"].get("message", ""),
                "The reply claims generic CLR detach rather than the independent witness")
    custody = observed["portCustody"]
    require(custody == stages["portCustody"], "Port custody differs from the original cleanup evidence")
    lifecycle.ports.verify_record(custody, "attach", stages, anchor, cleanup["observedProcesses"], eof,
                                  cleanup["remaining"], frames)

    if journey == ATTACH_CASE_MEMORY:
        validated, run = exchanges[measure_index:stop_index]
        require((validated[0], run[0]) == (measurement["validationRequestId"], measurement["runRequestId"]) and
                lifecycle.data_of(validated[2]).get("can_run") is True, "Missing original case admission or run")
        allocation = _read(witness / "allocated-memory.json")
        kernel_birth = measurement["kernelBirth"]
        require(measurement["pid"] == allocation["pid"] == target["pid"] and allocation == measurement["allocation"] and
                allocation["allocatedBytes"] == 32 * 1024 * 1024 and
                abs(allocation["startedUnixMs"] - target["birth"] * 1000) <= lifecycle.BIRTH_TOLERANCE_MS and
                ((type(kernel_birth) is int and kernel_birth > 0) if linux else kernel_birth is None),
                "Allocation was not independently witnessed on the original target")
        verdict = lifecycle.classify_case_memory(measurement, released=not native, linux=linux)
        expected_verdict = NATIVE_THRESHOLD_ENFORCED if native else "REFERENCE_TARGET_UNOBSERVED"
        require(measurement.get("metricDisposition") == verdict == expected_verdict,
                "Missing or contradicted case threshold disposition")
        return {"verdict": verdict, "requests": {"validate": validated[0], "run": run[0]}}

    require(measurement["pid"] == target["pid"] and type(measurement["startTicks"]) is int and
            measurement["startTicks"] > 0, "Missing the original Linux kernel lifetime for the RSS samples")
    metric_calls = exchanges[measure_index:stop_index]
    if native:
        metric_specs.append(("detached", target["pid"]))
        metric_calls.append(exchanges[-1])
    requests = {}
    for (name, pid), (request_id, _, reply, arguments) in zip(metric_specs, metric_calls, strict=True):
        metric_case, = arguments["plan"]["cases"]
        transition, = metric_case["transitions"]
        require(request_id == measurement[name]["requestId"] and metric_case["id"] == name and
                transition["probes"] == [{"kind": "process.metric", "name": name, "phase": "both", "pid": pid}],
                "Metric request did not name the expected witness PID and probe")
        data = lifecycle.data_of(reply)
        if name == "owned":
            lifecycle.require_attached_memory(data, pid, measurement["rssBeforeBytes"], measurement["rssAfterBytes"])
        else:
            lifecycle.require_metric_refusal(data)
            require(data["cleanup"]["status"] == "PASS", "Refused metric did not report clean runtime cleanup")
        requests[name] = request_id
    return {"verdict": ATTACHED_RSS_OBSERVED, "requests": requests}


async def observe(side: str, entry: Path, adapter: Path, directory: Path, out: Path, program: Path,
                  platform: str, source_sha: str, journey: str, *, qualification: bool = False) -> dict:
    peer = _peer(side, platform, journey, qualification=qualification)
    lifecycle.admit(platform, source_sha)
    entry, adapter, program = (path.resolve(strict=True) for path in (entry, adapter, program))
    require(all(path.is_file() for path in (entry, adapter, program)) and program.name == f"{FIXTURE}.dll" and
            program.with_suffix(".runtimeconfig.json").is_file(), "Expected the prebuilt private console fixture and installed peer")
    directory, out = directory.resolve(), out.resolve()
    for folder in (directory, out):
        folder.mkdir(parents=True, exist_ok=True)
        require(not any(folder.iterdir()), f"Attached memory capture directory is not fresh: {folder}")
    inputs = lifecycle.Inputs(peer, platform, entry, ["--legacy-compat"] if peer == "native" else [],
                              adapter, program, directory, out, source_sha, journey)
    if peer == "native":
        dotnet = lifecycle.need(shutil.which("dotnet"), "No SDK for the private console fixture")
        env = lifecycle.child_environment(directory, entry, adapter, Path(dotnet))
        directories = pair.require_no_python(env)
        lookups = {name: shutil.which(name, path=env["PATH"]) for name in sorted(pair.PYTHON_NAMES)}
        require(not any(lookups.values()), "A Python entry is discoverable on candidate PATH")
        lifecycle.write_evidence(out, "candidate-python-path.json", {"directories": directories, "lookups": lookups})
    witness = WITNESS_DIRS[journey]
    try:
        observed = await lifecycle.observe(inputs)
    finally:
        if (directory / witness).is_dir():
            preserve(directory / witness, out / "witnesses" / witness)
    provenance = observed["provenance"]
    require(all(provenance[key] == pair.sha256(path) for key, path in (
        ("entrySha256", entry), ("debuggerSha256", adapter), ("programSha256", program))),
        "Observed bytes differ from the supplied installed peer, stock adapter or prebuilt fixture")
    anchor = _read(out / "cleanup.json")["peerIdentity"]
    require(Path(anchor["image"]) == entry, "Observed peer image differs from the installed entry")
    verdict = require_observation(out, side, platform, source_sha, journey, qualification=qualification,
                                  expected_adapter=(str(adapter), provenance["debuggerSha256"]))
    lifecycle.write_evidence(out, VERDICT_FILE, verdict)
    return verdict
