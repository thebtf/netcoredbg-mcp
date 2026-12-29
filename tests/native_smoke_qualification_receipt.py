"""Build the formal NCD-044 receipt from the installed observations, never from a diagnostic verdict."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from dataclasses import asdict
from pathlib import Path, PurePosixPath, PureWindowsPath
from zipfile import ZipFile

from . import native_installed_pair as pair
from . import native_smoke_guard_stock as stock_guard
from . import native_smoke_probe_profiles as probe
from . import native_smoke_qualification_capture as capture
from .native_expression_family import family_empty
from .native_smoke_frozen_comparison import Disposition, FrozenComparison, classify_frozen_reference
from .native_smoke_plan_replay import PlanWire, replay_extra_files, replay_plan_files

IDENTITY = ("card", "sourceSha", "platform", "runId", "attempt", "jobId", "packageSha256", "hostSha256")
CRITERIA = {
    "AC-044-1": (
        "plan-files", "plan-file-supplement", "plan-file-grammar", "probe-profiles", "probe-guard", "debug-preflight",
        "named-v1", "relative-probe", "transitions", "phases", "file-oracle", "settle-contract", "fixture-restore",
        "fixture-restore-v2", "mixed-output-oracle", "output-phases", "smoke-baseline-launch/direct",
        "smoke-baseline-launch/durable", *capture.FILE_EFFECT_SCENARIOS, "smoke-baseline-build/direct",
        "declared-diagnostics", "app-diagnostics", "smoke-launch-diagnostics", "app-diagnostics-poll",
        "smoke-v1-launch/direct", "smoke-v1-launch/durable", "smoke-v1-output/direct", "smoke-v1-output/durable",
        "smoke-evaluation/stopped", "smoke-evaluation/running", "smoke-tracepoint", "smoke-nested-tracepoint",
        capture.memory.ATTACH_CASE_MEMORY,
    ),
    "AC-044-2": (
        "plan-files", "plan-file-supplement", "plan-file-grammar", "probe-profiles", "plan-source-retention",
        "direct-plan", "action-threshold", "cancel", "smoke-owned-cleanup", "smoke-v1-scope", "root-trace-cleanup",
        "case-trace-cleanup", "headless-input-policy", "no-operator-confidence",
    ),
}
PLATFORM_CELLS = {
    "windows-x64": ((capture.WINDOWS_MONITOR, "smoke-evaluation/nested", "smoke-process-metric"),
                    (capture.state.named_monitor.REFUSAL_JOURNEY,)),
    "linux-x64": ((capture.LINUX_MEMORY, capture.memory.ATTACH_METRIC), ()),
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(value):
    require(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value), "expected a lowercase SHA-256")
    return value


def binding(record):
    return {key: record[key] for key in IDENTITY}


def members(root):
    return {path.relative_to(root).as_posix(): pair.sha256(path)
            for path in sorted(root.rglob("*")) if path.is_file() and not path.is_symlink()}


def member(root, name):
    path = root / name
    require(path.is_relative_to(root) and path.resolve().is_relative_to(root.resolve())
            and path.is_file() and not path.is_symlink(), f"absent or unsafe evidence member: {name}")
    return {"member": path.relative_to(root).as_posix(), "sha256": pair.sha256(path)}


def package_identity(root, identity):
    platform = identity["platform"]
    path = root / f"netcoredbg-mcp-native-{platform}.zip"
    entry = root / "installed" / pair.HOSTS[platform]
    require(Path(identity["package"]) == path and Path(identity["host"]) == entry and not path.is_symlink(),
            "candidate must use the single canonical installed ZIP")
    require(digest(identity["packageSha256"]) == pair.sha256(path)
            and digest(identity["hostSha256"]) == pair.sha256(entry)
            and pair.packaged_host_sha(path, entry.name) == identity["hostSha256"], "wrong installed package or apphost")
    hashes = pair.qualification_package_members(path, entry.parent, platform)
    runtime = "coreclr.dll" if platform == "windows-x64" else "libcoreclr.so"
    require(hashes == identity["packageMembers"] and hashes[runtime] == identity["runtimeSha256"]
            and hashes["NetCoreDbg.Mcp.Stateless.dll"] == identity["serverSha256"], "wrong installed package members")
    return path


class Connection:
    def __init__(self, frames):
        self.frames = [capture.wire_message(frame) for frame in frames]

    def tool_requests(self):
        return ((index, msg) for index, (direction, msg) in enumerate(self.frames)
                if direction == "sent" and msg.get("method") == "tools/call")

    def take(self, ident, tool, arguments=None):
        require(type(ident) is int, f"{tool}: missing original numeric call ID")
        sent = [(i, msg) for i, msg in self.tool_requests() if msg.get("id") == ident]
        replies = [(i, msg) for i, (direction, msg) in enumerate(self.frames)
                   if direction == "received" and msg.get("id") == ident and "method" not in msg]
        require(len(sent) == len(replies) == 1 and sent[0][0] < replies[0][0], f"{tool}: ambiguous wire exchange")
        start, request = sent[0]
        finish, response = replies[0]
        require(not any(direction == "sent" and msg.get("method") == "initialize"
                        for direction, msg in self.frames[start + 1:finish]), "reply crossed a peer connection")
        params = request.get("params", {})
        require(request.get("method") == "tools/call" and params.get("name") == tool
                and isinstance(params.get("arguments"), dict)
                and (arguments is None or params["arguments"] == arguments), f"{tool}: wrong original arguments")
        result = response.get("result")
        require(isinstance(result, dict) and result.get("isError") is not True, f"{tool}: unusable original reply")
        require(type(request["id"]) is type(response["id"]) is int
                and request.get("jsonrpc") == response.get("jsonrpc") == "2.0", f"{tool}: invalid protocol identity")
        data, envelope = capture.plans.tool_envelope(result)
        require(isinstance(data, dict) and not envelope.get("error"), f"{tool}: missing application data")
        return params["arguments"], data, envelope, {"id": ident, "sent": start, "received": finish}


def live_image(image, entry):
    return Path(image).samefile(entry)


def stdio_process(cleanup, observer_pid):
    peers = [row for row in cleanup["observed"]
             if row["role"] == "server" and row["parent"][0] == observer_pid]
    require(len(peers) == 1, "expected one original stdio peer with the observer parent")
    return peers[0]


def candidate_connections(folder, observation, identity, observer_pid, scenario, image_check):
    path_type = PureWindowsPath if identity["platform"] == "windows-x64" else PurePosixPath
    entry = identity["host"]

    def anchor(record, observer, *, kernel=False):
        pid = record["pid"]
        birth = record["startTicks"] if kernel else record.get("birth", record.get("create_time"))
        image = record.get("image", record.get("executable"))
        require(observer == observer_pid and type(pid) is int and pid > 0 and pid != observer_pid
                and type(birth) in (int, float) and 0 < birth < float("inf")
                and path_type(image) == path_type(entry) and image_check(image, entry),
                "raw installed peer image, birth or observer parent differs")
        return {"pid": pid, "birth": birth, "image": image, "observerPid": observer}

    def standard(record):
        if "connection" in record:
            connection = record["connection"]
            cleanup = record["cleanup"]
            require(cleanup["complete"] is True and cleanup["windowComplete"] is True
                    and not cleanup["remaining"] and not cleanup["unidentifiedPids"], "consumer process census is incomplete")
            original, = (item for item in cleanup["observed"] if item["pid"] == connection["pid"])
            return anchor(original, connection["observerPid"])
        cleanup = record["cleanup"]
        original = stdio_process(cleanup, observer_pid)
        require(record.get("peer", original) == original and cleanup.get("exitCode") == 0
                and cleanup.get("stdoutTail") == "" and cleanup.get("remaining") == cleanup.get("forced_terminations") == 0,
                "raw installed server or natural EOF differs")
        return anchor(original, original["parent"][0])

    if scenario == capture.LINUX_MEMORY:
        connections = {}
        for name, label in (("explicit", "explicit"), ("threshold-only", "thresholdOnly"), ("nested-oracle", "nestedOracle")):
            births = observation[label]["births"]
            peer = births["peer"]
            require(peer["pid"] == births["guardian"]["parent"], "Linux guardian was not owned by this installed peer")
            connections[f"{name}/mcp-frames.json"] = anchor(peer, peer["parent"], kernel=True)
        return connections
    if scenario in (capture.memory.ATTACH_CASE_MEMORY, capture.memory.ATTACH_METRIC):
        original = capture.load(folder / "cleanup.json")["peerIdentity"]
        provenance = observation["provenance"]
        require(provenance["peerPid"] == original["pid"] and provenance["entrySha256"] == identity["hostSha256"],
                "attached journey used different installed bytes or process")
        return {"frames.json": anchor(original, original["parent"][0])}
    result = {"frames.json": standard(observation)}
    if scenario == capture.state.named_monitor.REFUSAL_JOURNEY:
        control = capture.load(folder / "default-launcher-control" / "observations.json")
        result["default-launcher-control/frames.json"] = standard(control)
    return result


def peer_cell(evidence, identity, scenarios, scenario, side, *, image_check=live_image):
    cell = scenarios[scenario]["sides"][side]
    require(cell.get("workerExit") == 0 and cell.get("issues") == []
            and all(not errors for errors in cell["rowErrors"].values()), f"{scenario}/{side}: installed observation failed")
    _, _, folder, worker_path = capture._cell_locations(evidence.parent, scenario, side)
    require(folder == evidence / cell["evidence"] and worker_path.with_suffix(".json") == evidence / cell["worker"],
            f"{scenario}/{side}: original cell or worker path was substituted")
    worker_ref = member(evidence, cell["worker"])
    worker = capture.load(evidence / worker_ref["member"])
    require(binding(worker) == binding(identity) and worker["scenario"] == scenario and worker["side"] == side
            and worker["error"] is None and family_empty(identity["platform"], worker["processFamily"])
            and bool(worker["members"]) and worker["members"] == members(folder),
            f"{scenario}/{side}: worker identity, cleanup or original members differ")
    observations = next(name for name in ("observations.json", "observation.json") if name in worker["members"])
    original = capture.load(folder / observations)
    if "installedProcess" in original:
        require(original["installedProcess"]["parentPid"] == worker["processFamily"]["observerPid"],
                f"{scenario}/{side}: installed process has a different consumer parent")
    require(not original.get("issues") and not original.get("error") and not original.get("failure"),
            f"{scenario}/{side}: original observer failed")
    files = worker["members"]
    if "forced" in original:
        require(original["forced"] is False and original.get("eof") is True
                and original.get("exit", original.get("peerExit")) == 0, f"{scenario}/{side}: non-natural consumer exit")
    cleanup = original.get("cleanup", {})
    if "forced_terminations" in cleanup:
        require(cleanup["forced_terminations"] == 0 and cleanup["remaining"] == 0,
                f"{scenario}/{side}: consumer required forced cleanup")
    streams = {name for name in files if Path(name).name in ("frames.json", "mcp-frames.json")}
    require(bool(streams), f"{scenario}/{side}: no original frames")
    provenance = {"worker": worker_ref, "directory": cell["evidence"], "members": files}
    if side == "candidate":
        connections = candidate_connections(folder, original, identity, worker["processFamily"]["observerPid"], scenario, image_check)
        require(connections.keys() == streams, f"{scenario}: each original stream needs its own installed peer birth")
        provenance["connections"] = connections
    for stream in sorted(streams):
        protocol = Connection(capture.load(folder / stream)).frames
        initial, = [(index, message) for index, (direction, message) in enumerate(protocol)
                    if direction == "sent" and message.get("method") == "initialize"]
        agreed, = [index for index, (direction, message) in enumerate(protocol)
                   if direction == "received" and message.get("id") == initial[1]["id"] and "method" not in message
                   and message.get("result", {}).get("protocolVersion") == capture.plans.PROTOCOL]
        initialized, = [index for index, (direction, message) in enumerate(protocol)
                        if direction == "sent" and message.get("method") == "notifications/initialized"]
        calls = [index for index, (direction, message) in enumerate(protocol)
                 if direction == "sent" and message.get("method") == "tools/call"]
        require(calls and initial[0] < agreed < initialized < calls[0], "missing original negotiated tool connection")
    return folder, original, provenance


def replay_evidence_followup(wire, calls, label, run_id, admission, start, terminal):
    request = admission["agent_mode"]["next_request"]
    _, bundle, _, evidence = wire.take(calls.get(f"{label}-evidence"), request["tool"], request["arguments"])
    delta_request = probe.bundle_followup(bundle, run_id)
    _, waited, _, wait = wire.take(calls.get(f"{label}-wait"), probe.WAIT, {"run_id": run_id, "timeout_ms": 8000})
    arguments, delta, _, followup = wire.take(calls.get(f"{label}-delta"), delta_request["tool"], delta_request["arguments"])
    require(json.dumps(arguments, sort_keys=True) == json.dumps(delta_request["arguments"], sort_keys=True),
            f"{label}: raw delta request changed the advertised cursor types")
    require(start["received"] < evidence["sent"] < evidence["received"] < wait["sent"]
            < wait["received"] < followup["sent"] < followup["received"] < terminal["sent"],
            f"{label}: advertised exchanges are out of order")
    require(not any(direction == "sent" and message.get("method") == "initialize"
                    for direction, message in wire.frames[start["received"]:terminal["sent"]]),
            f"{label}: evidence crossed a peer connection")
    require(waited.get("run_id") == run_id and waited.get("final") is True,
            f"{label}: wait did not settle the admitted run before delta")
    probe.verify_evidence_delta(delta, bundle, run_id)
    return {"evidence": evidence, "delta": followup}


def witness_interval(interval):
    start, end = interval
    require(type(start) is type(end) is int and 0 < start < end, "invalid marker clock interval")
    return start, end


def darwin_wait_elapsed(row, label):
    proof = row["darwinFileWitness"]
    timings = proof["timings"]
    sent, admitted = witness_interval(timings[label])
    sampled, active = witness_interval(timings[f"{label}-active"])
    observed_before, observed_after = witness_interval(proof["absences"][label])
    written, ready = witness_interval(proof["publications"][label])
    wait_sent, finished = witness_interval(timings[f"{label}-wait"])
    retained, received = witness_interval(timings[f"{label}-result"])
    floor = (probe.DARWIN_WAIT_MS - probe.WAIT_CLOCK_TOLERANCE_MS) * probe.NS_PER_MS
    require(observed_before <= sent < admitted <= sampled < active <= observed_after
            <= written < ready <= wait_sent < finished <= retained < received
            and ready < sent + floor <= finished,
            f"{label}: marker was not published while the original wait was held")
    return finished - sent


def replay_darwin_stopped_marker(folder, project, row, wire):
    from .native_posix_smoke_controls import require_stopped

    label = "plan-stop"
    plan, marker = probe.wrapper_plan(
        PurePosixPath(project), label, wait_ms=probe.DARWIN_STOP_WAIT_MS
    )
    run_id = row["runIds"][label]
    require(isinstance(run_id, str) and run_id and list(row["runIds"].values()).count(run_id) == 1,
            "stopped marker reused another run identity")
    calls = row["calls"]
    _, started, _, admission = wire.take(calls[label], capture.plans.RUN, {"plan": plan})
    require(capture.plans.run_id_of(started) == run_id
            and not probe.admission_error(started, run_id, agent_mode=False),
            "stopped marker did not start its original wait")
    args = {"run_id": run_id}
    _, active, _, sampled = wire.take(calls[f"{label}-active"], capture.plans.RESULT, args)
    _, stopped, _, stop = wire.take(calls[f"{label}-stop"], probe.STOP, args)
    _, retained, _, result = wire.take(calls[f"{label}-result"], capture.plans.RESULT, args)
    require(capture.state.active_result(active, run_id) and admission["received"] < sampled["sent"]
            and sampled["received"] < stop["sent"] and stop["received"] < result["sent"],
            "stopped marker is missing the original ordered active, stop and retained exchanges")
    require_stopped(stopped, retained, run_id)
    require(retained["cleanup"]["attempted"] == [], "stopped wait performed unrelated cleanup")
    proof = row["darwinFileWitness"]
    timings = proof["timings"]
    sent, admitted = witness_interval(timings[label])
    sampled, active_reply = witness_interval(timings[f"{label}-active"])
    stop_sent, stopped_at = witness_interval(timings[f"{label}-stop"])
    retained_sent, _ = witness_interval(timings[f"{label}-result"])
    absent_before, absent_after = witness_interval(proof["absences"][label])
    written, ready = witness_interval(proof["publications"][label])
    floor = (probe.DARWIN_STOP_WAIT_MS - probe.WAIT_CLOCK_TOLERANCE_MS) * probe.NS_PER_MS
    require(absent_before <= sent < admitted <= sampled < active_reply <= stop_sent < stopped_at
            <= absent_after <= written < ready <= retained_sent
            and stopped_at < sent + floor,
            "stopped marker was not kept absent until the original stop completed")
    return darwin_marker_value(folder / capture.state.PROBE_PROFILES / marker.name)


def darwin_marker_value(path):
    seed = capture.load(path)
    value = seed.get("run_id")
    require(seed.keys() == {"run_id"} and isinstance(value, str)
            and re.fullmatch(r"[0-9a-f]{32}", value),
            "invalid original Darwin marker nonce")
    return value


def probe_profile(folder, observation, label, tool, platform, *, historical=False):
    row = observation["rows"][capture.state.PROBE_PROFILES]
    wire = Connection(capture.load(folder / "frames.json"))
    args, body, envelope, locator = wire.take(row["calls"][label], tool)
    omitted = label.startswith("default-") or label == "plan-run-omitted"
    wrapped = tool in (probe.VALIDATE_PROBE, probe.RUN_PROBE)
    darwin = platform.startswith("macos-") and not historical
    if wrapped:
        keys = {"probe"} if omitted else {"probe", "name", "phase", "budgets", "agent_mode"}
        require(args.keys() == keys, f"{label}: optional argument substitution")
        if not omitted:
            require(args["agent_mode"] is True and args["phase"] == "before" and args["budgets"] == probe.BUDGETS,
                    f"{label}: incorrect explicit probe settings")
        spec = args["probe"]
        marker = row["markers"][{"probe-run": "probe-validate", "default-run": "default-validate"}.get(label, label)]
        original = folder / capture.state.PROBE_PROFILES / marker["artifact"]
        original_value = marker["value"]
        require(spec["path"] == marker["path"] and capture.load(original) == {"run_id": original_value},
                f"{label}: original file value or path differs")
        if tool == probe.VALIDATE_PROBE:
            if not darwin:
                require(marker["opened"] == [], f"{label}: validate-only opened the original file")
    else:
        require(args.keys() == ({"plan"} if omitted else {"plan", "agent_mode"})
                and (omitted or args["agent_mode"] is True), "incorrect direct plan agent profile")
        (spec,) = args["plan"]["cases"][0]["transitions"][0]["probes"]
        path_type = PureWindowsPath if platform == "windows-x64" else PurePosixPath
        filename = f"wrapper-plan-{label.removeprefix('plan-run-')}-marker.json"
        path = path_type(observation["project"]) / filename
        require(path.is_absolute() and spec["path"] == str(path), f"{label}: plan points to a different marker")
        original = folder / capture.state.PROBE_PROFILES / filename
        seed = capture.load(original)
        require(seed.keys() == {"run_id"} and isinstance(seed["run_id"], str) and seed["run_id"],
                f"{label}: invalid original plan marker")
        original_value = seed["run_id"]
        if darwin:
            plan, marker = probe.wrapper_plan(path.parent, label, wait_ms=probe.DARWIN_WAIT_MS)
            require(path == marker and args["plan"] == plan, f"{label}: Darwin wait plan differs")
    result = None
    followups = {}
    if tool == probe.VALIDATE_PROBE:
        require(label not in row["runIds"] and not capture.plans.run_id_of(body)
                and not probe.validation_error(body, args) and not probe.admission_hints_error(envelope, running=False),
                f"{label}: validate-only probe performed work or differed from the request")
    else:
        run_id = row["runIds"][label]
        require(list(row["runIds"].values()).count(run_id) == 1 and capture.plans.run_id_of(body) == run_id
                and not probe.admission_error(body, run_id, agent_mode=not omitted), f"{label}: wrong durable admission")
        _, terminal, _, result = wire.take(row["calls"][f"{label}-result"], capture.plans.RESULT, {"run_id": run_id})
        require(locator["received"] < result["sent"], f"{label}: result precedes admission")
        if not omitted and not historical:
            followups = replay_evidence_followup(wire, row["calls"], label, run_id, body, locator, result)
        if wrapped:
            require(body.get("run_created") is True and not probe.wrapper_error(body, args),
                    f"{label}: wrong generated wrapper")
        elapsed = wait_ms = None
        if darwin:
            from .native_posix_smoke_controls import require_clean_terminal

            _, waited, _, wait = wire.take(row["calls"][f"{label}-wait"], probe.WAIT,
                                          {"run_id": run_id, "timeout_ms": 8000})
            require_clean_terminal(terminal)
            require(waited.get("run_id") == run_id and waited.get("status") == "PASS"
                    and waited.get("final") is True and waited.get("cleanup") == terminal["cleanup"]
                    and terminal["cleanup"]["attempted"] == []
                    and locator["received"] < wait["sent"] < wait["received"] < result["sent"],
                    f"{label}: wait and retained completion did not confirm the same cleanup")
            if not wrapped:
                _, active, _, sample = wire.take(
                    row["calls"][f"{label}-active"], capture.plans.RESULT, {"run_id": run_id}
                )
                require(capture.state.active_result(active, run_id)
                        and locator["received"] < sample["sent"]
                        and sample["received"] < wait["sent"],
                        f"{label}: missing same-run active result before the original wait")
                wait_ms, elapsed = probe.DARWIN_WAIT_MS, darwin_wait_elapsed(row, label)
        phase = args.get("phase", "after")
        effect = probe.terminal_probe(terminal, run_id, "run_probe" if wrapped else "observe-file",
                                      "probe" if wrapped else "observe", phase,
                                      wait_ms=wait_ms, elapsed_ns=elapsed)
        require(effect["status"] == "PASS" and effect["kind"] == "file.json"
                and effect["name"] == spec["name"]
                and effect["resolved_path"] == spec["path"] and effect["jsonpath"] == capture.plans.EXPRESSION
                and effect["value"] == original_value and terminal["cleanup"]["status"] == "PASS",
                f"{label}: terminal evidence did not observe the original file")
        if label == "default-run":
            require(not terminal.get("baseline") and not terminal["cleanup"].get("attempted"),
                    "omitted preflight or guard performed work")
    return {"call": locator, "terminal": result, "arguments": args, **followups,
            "effect": member(folder, original.relative_to(folder).as_posix())}


def exact_profile(folder, observation, scenario, label, tool):
    if scenario == "plan-files":
        row = observation["rows"][label]
        ident = row["requestId"]
    elif scenario == "debug-preflight":
        (ident,) = (request for name, request in observation["calls"].items() if name.split(":", 1)[-1] == label)
    else:
        row = observation["rows"][scenario if scenario == capture.state.PROBE_GUARD else label]
        ident = row["calls"][label] if scenario == capture.state.PROBE_GUARD else row["runRequestId"]
    wire = Connection(capture.load(folder / "frames.json"))
    args, body, _, locator = wire.take(ident, tool)
    if scenario == "debug-preflight":
        require(args == capture.load(folder / "v2-preflight-request.json") and args.get("debug_preflight") is True
                and body.get("generated_plan", {}).get("debug_preflight") is True, "preflight request was substituted")
        proof = capture.load(folder / "v2-preflight-observations.json")
        launch_id, = (request for name, request in observation["calls"].items() if name.split(":", 1)[-1] == "start_debug")
        launch, _, _, _ = wire.take(launch_id, "start_debug")
        require(set(launch["env"]) == {"NCD042_OUTPUT_DIR", "NCD042_OUTPUT_NONCE", "NCD042_SMOKE_ORACLE"}
                and launch["env"]["NCD042_SMOKE_ORACLE"] == "1" and launch["pre_build"] is launch["stop_at_entry"] is False,
                "current preflight used different fixture inputs")
        if tool == probe.RUN_PROBE:
            run_id = capture.plans.run_id_of(body)
            require(run_id and run_id == proof["runId"], "preflight did not admit the original run")
            result_id, = (request for name, request in observation["calls"].items() if name.split(":", 1)[-1] == "v2-preflight-result")
            _, terminal, _, _ = wire.take(result_id, capture.plans.RESULT, {"run_id": run_id})
            capture.output.require_v2_preflight_result(terminal, run_id, proof["nonce"])
            cleared, = (request for name, request in observation["calls"].items() if name.split(":", 1)[-1] == "v2-preflight-after-clear")
            _, remaining, _, _ = wire.take(cleared, "list_breakpoints", {})
            require(remaining == {}, "original preflight breakpoint still present")
        else:
            require(body.get("run_created") is False and not capture.plans.run_id_of(body), "validation admitted preflight")
    elif scenario == capture.state.PROBE_GUARD:
        require(args["tracepoint_guard"] == {"cleanup": {"operations": [probe.REMOVE]}}
                and not probe.wrapper_error(body, args), "trace guard request was substituted")
        if tool == probe.RUN_PROBE:
            run_id = row["runIds"][label]
            require(run_id == capture.plans.run_id_of(body), "guard admission ID differs")
            _, result, _, _ = wire.take(row["calls"][f"{label}-result"], capture.plans.RESULT, {"run_id": run_id})
            require(probe.verify_guard_result(result, run_id, row["lines"]["case"], Path(row["source"]), row["callerId"])
                    == row["caseTracepointId"], "guard did not retire its original point")
        else:
            require(not probe.validation_error(body, args), "guard validation did not preserve ownership")
    elif scenario == "direct-plan":
        require(args == {"plan": capture.load(folder / label / "plan.json")} and body == row["runReply"]
                and bool(row["terminalFiles"]), "direct terminal evidence did not bind to the original plan and files")
    return {"call": locator, "arguments": args}


FROZEN_ROUTES = {
    "debug-preflight": ("output-fixture", Disposition.WINDOWS_PREFLIGHT_RESTOP, "PASS"),
    "smoke-evaluation/running": ("value-fixture", Disposition.RUNNING_EVALUATE_TIMEOUT, "BLOCKED"),
    capture.memory.ATTACH_CASE_MEMORY: ("attach-fixture", Disposition.IMPLICIT_CASE_MEMORY_PID_UNAVAILABLE, "PASS"),
}
FROZEN_PREFLIGHT_CALLS = {"v2-preflight-validate": 21, "v2-preflight-run": 23}


def frozen_archive_name(artifact_id):
    return f"frozen-reference/{artifact_id}.zip"


def prepare_frozen_reference(evidence, identity, scenarios, scenario, candidate) -> FrozenComparison:
    pin = capture.historical_reference(identity["platform"], scenario)
    require(pin is not None, "scenario has no pinned historical reference")
    _, _, folder, worker = capture._cell_locations(evidence.parent, scenario, "reference")
    require(scenarios[scenario]["sides"]["reference"] == {
        "evidence": folder.relative_to(evidence).as_posix(), "historicalReference": pin,
        "status": capture.PENDING_HISTORICAL_COMPARISON,
    } and not any(worker.with_suffix(suffix).exists() for suffix in (".json", ".log"))
      and not (folder / "frames.json").exists() and capture.load(folder / "historical-reference.json") == pin,
        "expected the exact pending historical reference cell without a live worker")
    require("comparatorInputs" in candidate, "missing fresh native comparator inputs")
    source = Path(os.environ["NCD044_FROZEN_REFERENCE_DIR"]) / f"{pin['artifactId']}.zip"
    fixture_name, disposition, status = FROZEN_ROUTES[scenario]
    comparison = classify_frozen_reference(source, scenario=scenario, pin=pin, identity=identity,
                                           fixture_dir=evidence / fixture_name / "source", **candidate["comparatorInputs"])
    require((comparison.disposition, comparison.status, comparison.member) == (disposition, status, pin["member"]),
            "comparison does not identify the pinned historical negative outcome")
    name = frozen_archive_name(comparison.artifactId)
    retained = evidence / name
    retained.parent.mkdir(exist_ok=True)
    shutil.copyfile(source, retained)
    require(member(evidence, name)["sha256"] == comparison.archiveSha256, "copied reference archive bytes changed")
    return comparison


def profile_inputs():
    def entry(scenario, label):
        return scenario, label

    plan = "plan-files"
    wrapper = capture.state.PROBE_PROFILES
    guard = capture.state.PROBE_GUARD
    rows = {
        capture.plans.VALIDATE: {"": entry(plan, "inline/validate"), "plan": entry(plan, "inline/validate"),
                                 "plan_path": entry(plan, "yaml/validate")},
        capture.plans.RUN: {"": entry(plan, "inline/run"), "plan": entry(plan, "inline/run"),
                            "plan_path": entry(plan, "yaml/run"), "agent_mode": entry(wrapper, "plan-run-agent")},
        capture.state.DIRECT: {"": entry("direct-plan", "inline"), "plan": entry("direct-plan", "inline")},
    }
    for tool, mode in ((probe.VALIDATE_PROBE, "validate"), (probe.RUN_PROBE, "run")):
        rows[tool] = {key: entry(wrapper, f"probe-{mode}") for key in ("", "probe", "name", "phase", "budgets", "agent_mode")}
        rows[tool]["tracepoint_guard"] = entry(guard, f"guard-{mode}")
        rows[tool]["debug_preflight"] = entry("debug-preflight", f"v2-preflight-{mode}")
    catalog = capture.load(capture.REFERENCE / "catalog.json")["catalog"]["tools"]
    require(all(set(fields) == {"", *catalog[tool]["inputSchema"]["properties"]} for tool, fields in rows.items()),
            "qualification profile map differs from the frozen tool schema")
    return {f"tool:{tool}" + (f"/{key}" if key else ""): (tool, key, *witness)
            for tool, fields in rows.items() for key, witness in fields.items()}


def profile_work_root(identity):
    path_type = PureWindowsPath if identity["platform"] == "windows-x64" else PurePosixPath
    reservation = path_type(identity["package"]).parent
    work = path_type(identity["scenarioWorkRoot"]) if "scenarioWorkRoot" in identity else reservation / "work"
    require(work.is_absolute() and work.is_relative_to(reservation) and work != reservation
            and ".." not in work.parts, "profile work root is outside the installed reservation")
    return work


def installed_process(identity, observation, image_check):
    path_type = PureWindowsPath if identity["platform"] == "windows-x64" else PurePosixPath
    entry = path_type(identity["host"])
    process = observation["installedProcess"]
    cwd = path_type(process["cwd"])
    work = profile_work_root(identity)
    require(observation["command"][0] == str(entry) and path_type(process["image"]) == entry
            and image_check(process["image"], str(entry))
            and observation["cwd"] == process["cwd"] and not cwd.is_relative_to(path_type(capture.install.REPO))
            and cwd.is_relative_to(work) and cwd.is_absolute(), "candidate bypassed the installed consumer path")
    targets = (identity["runtimeLibrary"], "NetCoreDbg.Mcp.Stateless.dll", "YamlDotNet.dll")
    mapped = {path_type(path) for path in process["mapped"]}
    require(all(entry.parent / name in mapped for name in targets), "bundled runtime, server or YAML reader not observed in the installed process")
    observed = stdio_process(observation["cleanup"], process["parentPid"])
    require((observed["pid"], observed["create_time"]) == (process["pid"], process["birth"])
            and path_type(observed["executable"]) == entry
            and process["parentPid"] > 0, "installed process birth differs from natural cleanup")
    searches = observation["pythonPathProbe"]
    require(bool(searches["directories"]) and searches["lookups"].keys() == pair.PYTHON_NAMES
            and all(value is None for value in searches["lookups"].values()), "candidate PATH has a Python launcher")


def named_monitor(folder, observation, side, refused, identity, *, default_control=False):
    monitor = capture.state.named_monitor
    plans = capture.load(folder / "plans.json")
    original = plans["named"]
    seed = observation["canary"]["seed"]
    restore = original["steps"][1]
    canary = monitor.Canary(Path(restore["path"]), bytes.fromhex(seed["bytesHex"]).decode("ascii"), restore["baseline_text"])
    connection = Connection(capture.load(folder / "frames.json"))

    def exchange(tool, plan):
        calls = [msg["id"] for direction, msg in connection.frames if direction == "sent"
                 and msg.get("params") == {"name": tool, "arguments": {"plan": plan}}]
        require(len(calls) == 1, "missing original named monitor exchange")
        _, _, _, where = connection.take(calls[0], tool, {"plan": plan})
        return {"request": connection.frames[where["sent"]][1], "response": connection.frames[where["received"]][1]}

    monitor.require_validation(exchange(capture.plans.VALIDATE, original), original)
    monitor.require_canary(observation["canary"]["validated"], canary, restored=False, original=seed)
    monitor.require_terminal(exchange(monitor.DIRECT, original), original, side=side, canary=canary, blocked=refused)
    monitor.require_canary(observation["canary"]["terminal"], canary, restored=not refused, original=seed)
    require(observation["canary"]["eof"] == observation["canary"]["terminal"] and
            monitor.cleanup_confirmed(observation["cleanup"], observation["peer"],
                                      system_directory=observation.get("systemDirectory")), "named monitor cleanup did not drain naturally")
    if refused or default_control:
        require(plans["opMutation"] is plans["reacquire"] is None,
                "explicit desktop parity arms cannot use standalone active-peer requests")
        desktop = observation["desktop"]
        active = desktop["before"]
        require(active == desktop["terminal"] == desktop["eof"] and active["station"] == "WinSta0"
                and active["input"] == active["observer"] == {"name": "Default", "receivesInput": True},
                "explicit launcher arm lost the active Default desktop observation")
        target = "Default"
        if refused:
            private = observation["privateDesktop"]
            created = private["created"]
            target = created["name"]
            require(target and "\\" not in target and target.casefold() != "default" and created["receivesInput"] is False
                    and private["before"] == private["terminal"] == created, "non-input desktop was not held through refusal")
        launch = observation["launch"]
        monitor.require_launch(launch, observation["peer"]["pid"], Path(identity["host"]), f"WinSta0\\{target}")
        for label in ("preValidationPeer", "preRunPeer", "peer"):
            monitor.require_launch_peer(desktop[label], launch)
        if refused:
            monitor.require_watch_control(observation["canary"]["watchControl"], seed)
            monitor.require_refusal_pair(observation)
            control = observation["defaultLauncherControl"]
            control_folder = folder / "default-launcher-control"
            require(control == capture.load(control_folder / "observations.json"), "explicit Default observation was substituted")
            named_monitor(control_folder, control, side, False, identity, default_control=True)
        return
    mutant = plans["opMutation"]
    require(isinstance(mutant, dict), "standalone active monitor needs the distinct op-dialect control")
    monitor.require_validation(exchange(capture.plans.VALIDATE, mutant), mutant, mutant=True)
    if side == "candidate":
        second = plans["reacquire"]
        require(isinstance(second, dict), "standalone active monitor did not reacquire the native registration")
        monitor.require_validation(exchange(capture.plans.VALIDATE, second), second)
        monitor.require_terminal(exchange(monitor.DIRECT, second), second, side=side)


def linux_memory(folder, observation, identity, image_check):
    from . import native_linux_owned_memory as memory
    from .native_protocol_stock_guardian import require_handoff

    stock = identity["stockAdapter"]
    require_handoff(observation["explicit"]["stdoutHandoff"], PurePosixPath(stock))
    original_targets = set()
    for directory, key in (("explicit", "explicit"), ("threshold-only", "thresholdOnly"), ("nested-oracle", "nestedOracle")):
        lifetime = observation[key]
        target = lifetime["births"]["target"]
        adapter = lifetime["births"]["adapter"]
        require(PurePosixPath(adapter["image"]) == PurePosixPath(stock) and image_check(adapter["image"], stock)
                and target["parent"] == adapter["pid"],
                "memory observation used a different stock adapter or target")
        original_targets.add((target["pid"], target["startTicks"]))
        cleanup, eof = lifetime["cleanup"], lifetime["eof"]
        require(cleanup["groupEmpty"] is cleanup["rendezvousAbsent"] is cleanup["unrelatedSiblingSurvived"] is True
                and set(cleanup["pidfdExit"]) == {"target", "adapter", "guardian"}
                and eof["stdout_eof"] and not eof["escalated"] and eof["exit_code"] == 0 and not eof["residual_stdout"],
                "memory target stop or natural EOF not proven")
        frames = capture.load(folder / directory / "mcp-frames.json")
        metric = lifetime["memory"]
        wire = Connection(frames)
        for tool, locator, field in ((capture.plans.VALIDATE, "validationRequestId", "validation"),
                                     (capture.state.DIRECT, "runRequestId", "reply")):
            _, _, original_reply, _ = wire.take(metric[locator], tool, {"plan": metric["plan"]})
            require(original_reply == metric[field], "Linux owned metric observation differs from the original reply")
        if key == "nestedOracle":
            memory.require_metric_wire(frames, metric, nested_pid=target["pid"])
            memory.require_nested_result(metric)
        elif key == "thresholdOnly":
            memory.require_metric_wire(frames, metric)
            memory.require_threshold_result(metric)
        else:
            require(metric["kernelBirth"] == target["startTicks"] and
                    memory.classify_case_memory(metric, released=False, linux=True) == "NATIVE_THRESHOLD_ENFORCED",
                    "explicit memory effect differs from the owned target")
    require(len(original_targets) == 3, "memory profiles reused a target birth")


def replay_cancel(folder, observation, platform, side):
    state = capture.state
    row = observation["rows"]["cancel"]
    windows = platform == "windows-x64"
    path_type = PureWindowsPath if windows else PurePosixPath
    project = path_type(observation["project"])
    require(project.is_absolute(), "cancellation project path was not absolute")
    marker, recovery = project / "cancel.json", project / "recovery.json"
    after = project / "after.json" if windows else None
    files = {"before": marker, "recovery": recovery}
    if after is not None:
        files["after"] = after
    require(row["files"].keys() == files.keys()
            and all(row["files"][stage] == capture.load(folder / "cancel" / path.name)
                    for stage, path in files.items()), "cancellation file witnesses differ from retained bytes")
    require(windows or bool(row["fileReceiver"]["reads"]), "missing Linux cancellation file receiver reads")
    frames = capture.load(folder / "frames.json")
    errors = state.cancel_errors(frames, row, marker, recovery, candidate=side == "candidate", after_marker=after)
    require(not errors, "; ".join(errors))
    return {"frames": "frames.json", "effects": [f"cancel/{path.name}" for path in files.values()]}


def replay_trace_journal(directory, trace, wire):
    from .native_instrumentation_oracle import check_entries, trace_values, witness

    journal, = directory.glob("*.jsonl")
    rows = witness(journal.read_bytes(), journal.name.split("-", 1)[0], tuple(trace["target"]), closed=True)
    require(rows[-1]["site"] == "exit", "original trace fixture did not exit")
    deltas = [wire.take(message["id"], "get_trace_delta")[1] for direction, message in wire.frames if direction == "sent"
              and message.get("params", {}).get("name") == "get_trace_delta"]
    if "guardId" in trace:
        first, second = (trace[key] for key in ("firstPass", "secondPass"))
        require([d["entries"] for d in deltas] == [[], first, first, second] and second[:len(first)] == first,
                "case cleanup changed the original trace history")
        caller = trace["caller"]
        verify = capture.state.verify_case_trace_pass
        require(verify(first, rows, "first", Path(caller["file"]), caller["id"], trace["callerLine"], trace["guardLine"])
                == trace["guardId"], "trace guard did not hit under its original ID")
        verify(second[len(first):], rows, "second", Path(caller["file"]), caller["id"], trace["callerLine"], trace["guardLine"])
    elif "firstPass" in trace:
        first, second = trace["firstPass"], trace["secondPass"]
        require(deltas[-3:] == [first, first, second] and second["entries"][:len(first["entries"])] == first["entries"],
                "root cleanup changed original trace history")
        for role, armed in trace["armed"].items():
            matching = [item for item in second["entries"] if item["tracepoint_id"] == armed["id"]]
            values = [item for phase in ("first", "second") for item in trace_values(rows, phase, group_trace=False)] if role == "caller" else [122]
            check_entries(matching, armed["id"], Path(armed["file"]), armed["line"], armed["expression"], values)
    else:
        hit, = trace["delta"]["entries"]
        require(trace["delta"] in deltas and any(item["site"] == "before-group-point" and str(item["value"]) == hit["value"]
                                                for item in rows), "settle hit differs from the original fixture")


def replay_plan_grammar(folder, platform):
    wire = PlanWire(folder, platform)
    wire.idle(("before", "after"))
    plan = capture.load(folder / "valid.json")
    require((folder / "invalid-utf8.json").read_bytes() == b'{"description":"\xc3"}'
            and (folder / "sequence.YML").read_bytes() == b"- 1\n- 2\n", "grammar input bytes changed")
    choice_refusal = "provide exactly one runtime smoke plan input: plan or plan_path"
    for name, args in (("neither", {}), ("both", {"plan": plan, "plan_path": str(wire.project / "valid.json")})):
        wire.validate(f"{name}/validate", args, None, choice_refusal)
        wire.run(f"{name}/run", args, None, refusal=choice_refusal)
    for name, kind, refusal in (("directory.json", "json", "plan_path read failed"),
                                ("invalid-utf8.json", "json", "plan_path UTF-8 decode failed"),
                                ("sequence.YML", "yaml", "plan_path YAML root must be an object")):
        path = wire.project / name
        args, source = {"plan_path": str(path)}, capture.plans.plan_source(path, kind)
        wire.validate(f"{name}/validate", args, source, refusal)
        wire.run(f"{name}/run", args, source, refusal=refusal)
    require(all(row["opened"] == [] for row in wire.rows.values()) and not any(
        capture.state.receiver_events(record) if isinstance(record, dict) else True
        for record in wire.observation["fileObservations"].values()), "grammar refusal opened a watched input")
    return wire.complete()


def replay_declared_diagnostics(folder, platform):
    wire = PlanWire(folder, platform, consumer_inside_project=True)
    wire.idle(("before", "after"))
    original = folder / "declared-inputs"
    plan = capture.load(original / "plan.json")
    args = {"plan": plan}
    wire.validate("declared/validate", args, None)
    row = wire.rows["declared/run"]
    admission, envelope = wire.take(row["requestId"], capture.plans.RUN, args)
    run_id = capture.plans.run_id_of(admission)
    require(run_id and not capture.plans.validation_error(admission["validation"], None)
            and not probe.admission_hints_error(envelope, running=True), "declared diagnostics did not admit the original plan")
    polls = row["resultRequestIds"]
    require(polls and sorted({row["requestId"], *polls}) == [row["requestId"], *polls], "missing diagnostic polls")
    result = {}
    for index, request in enumerate(polls):
        result, _ = wire.take(request, capture.plans.RESULT, {"run_id": run_id})
        require(result["run_id"] == run_id and result["final"] is (index == len(polls) - 1), "wrong diagnostic result lifecycle")
    require(result["status"] == result["cleanup"]["status"] == "PASS" and result["action_count"] == 1
            and wire.rows["declared/validate"]["opened"] == [] and set(row["opened"]) == {"report", "literal"},
            "declared diagnostics lost the validated and executed open boundary")
    watchers = wire.observation["fileObservations"]
    opened = set(watchers) if platform == "windows-x64" else {
        label for label, sample in watchers.items() if capture.state.receiver_events(sample)}
    require(opened == {"report", "literal"}, "declared diagnostics opened the wrong original file")
    diagnostic, alias, literal = result["cases"][0]["transitions"][0]["probes"]["after"]
    report = wire.cwd / "external-reports" / "diagnostic-report.json"
    literal_path = wire.cwd / "snapshots" / "diagnostic-latest.json"
    markers = {label: capture.load(original / f"{label}.json")["observations"][0]["value"]["marker"]
               for label in ("report", "literal", "ignored", "project-decoy", "literal-decoy")}
    require(len(set(markers.values())) == len(markers) and diagnostic["status"] == "PASS"
            and diagnostic["value"]["wait_json"]["matched_path"] == str(report)
            and diagnostic["value"]["observations"][0]["value"]["marker"] == markers["report"],
            "declared diagnostic did not resolve the original server-CWD report")
    for item, key, path in ((alias, "report", report), (literal, "literal", literal_path)):
        require(item["status"] == "PASS" and item["resolved_path"] == str(path) and item["value"] == markers[key],
                "latest alias or literal did not select its original fixture")
    return wire.complete()


def replay_restore(folder, platform, *, version):
    plans = capture.plans
    wire = PlanWire(folder, platform)
    wire.idle(("beforeValidation", "afterValidation", "afterRuns"))
    v2 = version == 2
    seeds = plans.RESTORE_V2_SEEDS if v2 else plans.RESTORE_SEEDS
    files = {name: type(wire.project)(path) for name, path in wire.observation["restoreFiles"].items()}
    seeded = {name: seeds[name].hex() if name in seeds else None for name in files}
    seen = set()
    for label, row in wire.rows.items():
        name, phase = label.split("/")
        path = wire.project / f"{name}.json"
        source = plans.plan_source(path, "json")
        args = {"plan_path": str(path)}
        validation = phase == "validate"
        outside = name == "outside-restore"
        data, _ = wire.take(row["requestId"], plans.VALIDATE if validation else plans.RUN, args)
        require(not plans.validation_error(data if validation else data["validation"], source, case_count=int(v2)),
                "restore admission did not bind the original file plan")
        snapshot = {}
        for boundary in ("before", "after"):
            original = snapshot[boundary] = {}
            for key in files:
                path = folder / "fixture-bytes" / f"{name}-{boundary}-{phase.replace('validate', 'validation')}-{key}.bin"
                original[key] = path.read_bytes().hex() if path.is_file() else None
            require(original == row[f"{boundary}Bytes"], "restore bytes do not match the retained snapshots")
        before, after = snapshot["before"], snapshot["after"]
        if validation:
            require(before == after == seeded, "restore validation changed the fixture")
            continue
        run_id = plans.run_id_of(data)
        require(run_id and run_id not in seen, "restore run did not have a distinct admitted run ID")
        seen.add(run_id)
        polls = row["resultRequestIds"]
        require(polls and sorted({row["requestId"], *polls}) == [row["requestId"], *polls], "missing restore result polls")
        for index, request in enumerate(polls):
            result, _ = wire.take(request, plans.RESULT, {"run_id": run_id})
            require(result["run_id"] == run_id and result["final"] is (index == len(polls) - 1), "wrong restore result lifecycle")
        if v2:
            target = files["outside" if outside else "restored"]
            error = plans.restore_v2_result_error(result, run_id, name, target, seeds["baseline"], outside=outside)
            expected_before = seeded
            expected_after = before if outside else {**seeded, "restored": seeds["baseline"].hex()}
        else:
            error = plans.restore_result_error(result, run_id, files, outside=outside)
            expected_before = {key: seeded[key] for key in ("earlier", "outside")} if outside else seeded
            cleanup = plans.CLEANUP_TEXT.replace("\n", "\r\n" if platform == "windows-x64" else "\n")
            expected_after = before if outside else {**seeded, "created": plans.RESTORE_TEXT.encode().hex(),
                                                    "restored": cleanup.encode().hex()}
        require(not error and not plans.restore_bytes_error(before, expected_before, "restore input") and after == expected_after,
                error or "restore input or terminal bytes do not match the declared effect")
    return wire.complete()


def replay_state(folder, observation, platform, scenario, side, *, require_windows_open_clock=True):
    state, plans = capture.state, capture.plans
    path_type = PureWindowsPath if platform == "windows-x64" else PurePosixPath
    project = path_type(observation["project"])
    frames = capture.load(folder / "frames.json")
    wire = Connection(frames)
    rows = observation["rows"]
    seen = set()
    for label in ("before", "after"):
        sample = observation[label]
        _, _, envelope, _ = wire.take(sample["requestId"], plans.STATE, {})
        observed = envelope.get("state")
        require((observed.get("event") if isinstance(observed, dict) else observed) == sample["state"]
                and (sample["state"] == "idle" or label == "after" and scenario == state.CASE_TRACE_CLEANUP
                     and sample["state"] in ("terminated", "exited")), "original debugger state differs")

    def start(row, args, *, source=None, readiness=plans.validation_error, direct=False):
        _, validation, _, before = wire.take(row.get("validateRequestId", row.get("validationRequestId")), plans.VALIDATE, args)
        _, admission, envelope, where = wire.take(row["runRequestId"], state.DIRECT if direct else plans.RUN, args)
        require(before["received"] < where["sent"] and not readiness(validation, source), "validation did not admit the declared plan")
        if not direct:
            require(not readiness(admission["validation"], source), "durable admission differs from validation")
        return validation, admission, envelope

    def terminal(admission, row, request):
        run_id = plans.run_id_of(admission)
        require(run_id is not None and run_id not in seen and state.active_result(admission, run_id), "not a fresh running admission")
        seen.add(run_id)
        ids = row["resultRequestIds"]
        require(ids and sorted({request, *ids}) == [request, *ids], "missing, reused or unordered result poll")
        result = None
        for index, request_id in enumerate(ids):
            _, result, _, _ = wire.take(request_id, plans.RESULT, {"run_id": run_id})
            require(result.get("run_id") == run_id and result.get("final") is (index == len(ids) - 1), "wrong original terminal lifecycle")
        return run_id, result

    def watch_names(row):
        observations = row["fileObservations"]
        if platform == "windows-x64":
            require(all(type(stamp) is int and stamp > 0 for stamp in observations.values()), "invalid Windows open timestamps")
            return set(observations)
        return {label for label, sample in observations.items() if state.receiver_events(sample)}

    for label, row in rows.items():
        directory = folder / label
        if scenario == "phases":
            marker = project / "phase-state.json"
            plan = capture.load(directory / "plan.json")
            require(plan == state.make_phase_plan(marker, row["expectedGeneration"]), "phase source differs")
            for stage, filename in (("beforeValidation", "before.json"), ("terminalFile", "after.json"),
                                    ("publishedFile", "published.json")):
                require(row[stage] == capture.load(directory / filename), "phase file differs from archived bytes")
            errors = state.phase_errors(frames, row, marker, project / "phase-plan.json")
        elif scenario == "relative-probe":
            markers = {name: capture.load(directory / f"{name}.json") for name in ("target", "decoy", "outside")}
            require(watch_names(row) == {"target"} and row["nonfile"] == {
                "path": str(project.parent / state.RELATIVE_NONFILE), "isDirectory": True}, "wrong relative file witnesses")
            errors = state.relative_probe_errors(frames, project, markers, row["readsByStage"])
        elif scenario == "headless-input-policy":
            require(row["scopes"].keys() == {"plan", "action"}, "missing opposite policy scopes")
            for name, scope in row["scopes"].items():
                plan = capture.load(directory / f"{name}-plan.json")
                marker = project / f"{name}-input-policy.json"
                require(scope["value"] == capture.load(directory / marker.name)["nonce"], "policy marker differs")
                validation, result, envelope = start(scope, {"plan": plan}, direct=True)
                state.require_headless_policy(validation, result, envelope, name == "plan", scope["value"])
            errors = []
        elif scenario == state.PLAN_SOURCE_RETENTION:
            filenames = {name: project / f"{name}.json" for name in ("before", "original", "replacement")}
            require(capture.load(directory / "admitted-plan.json") == state.make_cancel_plan(filenames["before"], filenames["original"])
                    and capture.load(directory / "replacement-plan.json") == state.make_recovery_plan(filenames["replacement"])
                    and row["planPath"] == str(project / "import.json"), "retention source files were substituted")
            args = {"plan_path": row["planPath"]}
            source = plans.plan_source(project / "import.json", "json")
            _, admitted, _ = start(row, args, source=source)
            run_id, result = terminal(admitted, row, row["runRequestId"])
            _, pending, _, pending_at = wire.take(row["pendingRequestId"], plans.RESULT, {"run_id": run_id})
            _, replacement, _, replacement_at = wire.take(row["replacementRequestId"], plans.RUN, args)
            other_id, other = terminal(replacement, row["replacement"], row["replacementRequestId"])
            require(state.active_result(pending, run_id) and pending_at["received"] < replacement_at["sent"]
                    and row["dispatchNs"] <= row["replacedNs"] < row["dispatchNs"] + state.CANCEL_WAIT_MS * state.NS_PER_MS
                    and not plans.validation_error(replacement["validation"], source)
                    and row["originalOpens"] == ["before", "original"]
                    and row["replacementOpens"] == sorted(filenames) and watch_names(row) == filenames.keys(),
                    "open and replacement witnesses did not distinguish the two runs")
            for name, ident, reply in (("original", run_id, result), ("replacement", other_id, other)):
                state.require_retained_plan_file(reply, ident, filenames[name], capture.load(directory / f"{name}.json")["run_id"])
            errors = []
        elif scenario in ("transitions", "action-threshold", "file-oracle", "no-operator-confidence", state.SETTLE_JOURNEY):
            plan = capture.load(directory / ("no-operator-plan.json" if scenario == "no-operator-confidence" else "plan.json"))
            file_input = scenario == "transitions" and label == "complete"
            plan_path = project / label / "plan.json"
            args = {"plan_path": str(plan_path)} if file_input else {"plan": plan}
            _, admitted, _ = start(row, args, source=plans.plan_source(plan_path, "json") if file_input else None)
            run_id, result = terminal(admitted, row, row["runRequestId"])
            if scenario == "transitions":
                effects = {name: {f"{phase}.json": capture.load(directory / name / f"{phase}.json") for phase in ("before", "after")}
                           for name in state.ORDERED_STEPS}
                errors = state.ordered_errors(result, run_id, label, effects)
            elif scenario == "action-threshold":
                witnesses = {name: capture.load(directory / f"{name}.json")["witness"] for name in state.THRESHOLD_MARKERS}
                require(watch_names(row) == witnesses.keys(), "action threshold lacks the original reads")
                errors = state.action_threshold_errors(result, run_id, plan, {**row, "witnesses": witnesses})
            elif scenario == "file-oracle":
                right = directory / "right.json"
                require(right.exists() == (label != "missing-source"), "oracle right-side file presence differs")
                files = {"left": capture.load(directory / "left.json")["value"],
                         "right": capture.load(right)["value"] if right.exists() else None}
                errors = state.file_oracle_errors(result, run_id, label, files)
            elif scenario == "no-operator-confidence":
                marker = project / "no-operator-marker.json"
                require(not watch_names(row) if platform == "linux-x64" else True, "Linux refusal opened the watched file")
                errors = state.no_operator_confidence_errors(result, run_id, marker, capture.load(directory / marker.name)["nonce"],
                                                            row["readsByStage"], windows=platform == "windows-x64")
            else:
                phases = ("before", "after")
                witnesses = {phase: capture.load(directory / f"{label}-{phase}.json")["witness"] for phase in phases}
                linux = platform == "linux-x64"
                if not (linux and label == state.OWNED_TRACEPOINT_SETTLE):
                    require(watch_names(row) == row["firstOpenNs"].keys(), "settle open records differ from the receiver")
                if require_windows_open_clock and not linux and label == state.OWNED_TRACEPOINT_SETTLE:
                    ready = row["kernelOpens"]["ready"]
                    (server,) = (item for item in observation["cleanup"]["observed"] if item["role"] == "server")
                    require(ready["pid"] == server["pid"] and
                            abs((ready["birth"] - 116444736000000000) / 10_000_000 - server["create_time"]) < .001,
                            "the file-open observer did not bind the original installed server")
                checked = {**row, "admission": admitted, "durableResult": result, "runId": run_id, "witnesses": witnesses}
                require(state.verify_settle_contract(side, label, plan, checked, linux=linux) == state.SETTLE_EXPECTED[label][side],
                        "wrong original settle outcome")
                if label == state.OWNED_TRACEPOINT_SETTLE:
                    replay_trace_journal(directory, row["trace"], wire)
                errors = []
        elif scenario == "direct-plan":
            case, = (case for case in state.SCENARIOS if case.name == label)
            plan = capture.load(directory / "plan.json")
            cases = tuple(state.Case(ident, project / label / f"{ident}.json", 1000 + index * 11,
                                      state.HELD_MS if case.held and index == 1 else state.WAIT_MS,
                                      capture.load(directory / f"{ident}.json")["witness"] if index < case.completed else "")
                          for index, ident in enumerate(state.IDS))
            require(plan == state.make_plan(case, cases) and row["terminalFiles"] == {
                sample.id: capture.load(directory / sample.marker.name) for sample in cases[:case.completed]},
                "direct or retained plan operands differ from the archived witnesses")
            source = None if label == "inline" else plans.plan_source(project / label / "plan.json", "json")
            args = {"plan_path": source["path"]} if source else {"plan": plan}
            _, admission, _ = start(row, args, source=source, readiness=lambda data, source: not state.readiness(data, source),
                                    direct=source is None)
            run_id, result = terminal(admission, row, row["runRequestId"]) if source else (None, admission)
            errors = state.result_errors(result, case, cases, plan, run_id)
            errors.extend(state.artifact_errors(row, cases, case.completed, held=case.held))
        elif scenario in (state.ROOT_TRACE_CLEANUP, state.CASE_TRACE_CLEANUP):
            plan = capture.load(directory / "plan.json")
            args = {"plan": plan}
            if scenario == state.ROOT_TRACE_CLEANUP:
                _, validation, _, _ = wire.take(row["validateRequestId"], plans.VALIDATE, args)
                _, admission, _, _ = wire.take(row["runRequestId"], plans.RUN, args)
                if state.root_trace_cleanup_refused({"validation": validation, "admission": admission}, side):
                    require(not row.get("resultRequestIds"), "native root refusal created a run")
                else:
                    run_id, result = terminal(admission, row, row["runRequestId"])
                    trace_id = row["trace"]["armed"]["remove"]["id"]
                    require(not state.root_trace_cleanup_error({**row, "validation": validation, "admission": admission,
                                "runId": run_id, "durableResult": result}, trace_id), "root trace cleanup reply differs")
            else:
                _, admission, _ = start(row, args)
                run_id, result = terminal(admission, row, row["runRequestId"])
                pending, = [message["id"] for direction, message in wire.frames if direction == "sent"
                            and message.get("params") == {"name": plans.RESULT, "arguments": {"run_id": run_id}}
                            and message["id"] < row["stopRequestId"]]
                _, active, _, _ = wire.take(pending, plans.RESULT, {"run_id": run_id})
                _, stopped, _, _ = wire.take(row["stopRequestId"], state.STOP, {"run_id": run_id})
                state.verify_case_trace_stop({**row, "pending": active, "stop": stopped, "durableResult": result}, run_id)
                require(watch_names(row) == {"before"}, "case trace never opened its arm witness")
            replay_trace_journal(directory, row["trace"], wire)
            errors = []
        else:
            raise ValueError(f"missing state replay for {scenario}/{label}")
        require(not errors, "; ".join(errors))


def replay_inspection(folder, observation, scenario, side):
    from .native_inspection_wire_replay import bind_calls
    from .native_smoke_app_diagnostics import checked_probe, require_acquired, require_directory_poll_result, require_directory_poll_validation

    frames = capture.load(folder / "frames.json")
    calls = bind_calls(frames, observation["calls"])
    labels = {key: key.split(":", 1)[-1] for key in calls}
    output, values, plans = capture.output, capture.values, capture.plans

    def originals(label, tool):
        result = [call for key, call in calls.items() if labels[key] == label]
        require(result and all(call.request["params"]["name"] == tool and call.cancelled is None for call in result),
                f"missing original {label}/{tool} exchanges")
        return result

    def one(label, tool, arguments=None):
        call, = originals(label, tool)
        require(arguments is None or call.request["params"]["arguments"] == arguments, f"{label}: original operands changed")
        return call

    def data(label, tool, arguments=None):
        return capture.trace.data(one(label, tool, arguments).body)

    def poll(label, run_id):
        entries = originals(label, plans.RESULT)
        for index, call in enumerate(entries):
            require(call.request["params"]["arguments"] == {"run_id": run_id}, f"{label}: result queried a different run")
            result = capture.trace.data(call.body)
            require(result["run_id"] == run_id and result["final"] is (index == len(entries) - 1), f"{label}: wrong result lifecycle")
        return capture.trace.data(entries[-1].body)

    if scenario == "named-v1" or scenario.startswith("smoke-evaluation/"):
        target = tuple(observation["target"])
        raw = (folder / "fixture.jsonl").read_bytes()
        rows = values.fixture_rows(raw, observation["nonce"], target, closed=True)
        original_value = values.only(rows, "phase", "before")["value"]
        if scenario == "named-v1":
            proof = capture.load(folder / "named-v1.json")
            context = data("named-v1-context", "get_stop_context", {"include_output_tail": 0})
            after = data("named-v1-validated-context", "get_stop_context", {"include_output_tail": 0})
            thread, frame = proof["threadId"], proof["frameId"]
            actual, = (sample for sample in context["frames"] if sample["id"] == frame)
            args = {"plan": {"schema": "netcoredbg.runtime_smoke.v1", "assertions": [
                {"name": name, "args": operands} for name, operands in zip(values.NAMED_V1_OPERATIONS,
                    ({"expression": "selectedValue + 1", "thread_id": thread, "frame_name": actual["name"]},
                     {}, {"mode": "graceful"}, {}), strict=True)]}}
            validation = data("named-v1-validate", plans.VALIDATE, args)
            require(validation["can_run"] is True and capture.state.no_run(validation) and context["threadId"] == after["threadId"] == thread
                    and context["frames"][0] == after["frames"][0] == actual
                    and values.only(context["locals"], "name", "selectedValue")["value"] == str(original_value)
                    and bytes.fromhex(proof["witnessBeforeHex"]) == bytes.fromhex(proof["witnessAfterHex"]) == raw
                    and not any(proof["aliveBeforeEof"].values()) and proof["stdinOpen"] and not proof["finishMarkerExists"],
                    "named v1 did not retain the original stopped fixture through cleanup")
            result = data("named-v1-result", capture.state.DIRECT, args)
            values.require_named_v1_smoke(result, side=side, target_value=original_value, thread=thread,
                                          frame=frame, registry_pids=proof["registryPids"])
        elif scenario in ("smoke-evaluation/stopped", "smoke-evaluation/running"):
            running = scenario.endswith("/running")
            validate_label, run_label = ("running-smoke-validate", "running-smoke-run") if running else ("smoke-validate", "smoke-evaluate")
            validation = one(validate_label, plans.VALIDATE)
            args = validation.request["params"]["arguments"]
            probe_spec, = args["plan"]["cases"][0]["transitions"][0]["probes"]
            require(capture.trace.data(validation.body)["can_run"] is True, "evaluation was not admitted")
            result = data(run_label, capture.state.DIRECT, args)
            if running:
                operand = int(observation["nonce"][:3], 16)
                require(probe_spec["expression"] == f"{operand} * 13 + 7" and
                        data("before-running-smoke", plans.STATE, {})["debuggeePid"] == target[0]
                        and sum(row["phase"] == "running" for row in rows) >= 6, "original running operand or fixture differs")
                values.require_running_smoke_evaluation(result, str(operand * 13 + 7))
            else:
                require(probe_spec["expression"] == "selectedValue + 1", "stopped expression differs")
                values.require_smoke_evaluation(result, original_value)
        else:
            validation = one("nested-validate", plans.VALIDATE)
            args = validation.request["params"]["arguments"]
            if scenario.endswith("-plan-file"):
                require(set(args) == {"plan_path"}, "nested file route did not send a file path")
                plan, = (capture.load(path) for path in folder.glob("*plan.json"))
            else:
                plan = args["plan"]
            admitted = data("nested-admit", plans.RUN, args)
            run_id = plans.run_id_of(admitted)
            result = poll("nested-result", run_id)
            require(capture.trace.data(validation.body)["can_run"] and result["status"] == result["cleanup"]["status"] == "PASS"
                    and len(plan["cases"]) == len(result["cases"]) == 1 and result["action_count"] == 1,
                    "original nested result did not complete")
            phases = result["cases"][0]["transitions"][0]["probes"]
            expression, diagnostic = phases["after"][-2:]
            expected_value, = expression["value"]["sources"]
            diagnostic_value, = diagnostic["value"]["sources"]
            artifact, = (capture.load(path) for path in folder.glob("*diagnostic*.json"))
            require(expected_value["kind"] == "debug.evaluate" and expected_value["value"] == str(original_value + 1)
                    and diagnostic_value["kind"] == "app_diagnostics"
                    and diagnostic_value["value"]["observations"] == artifact["observations"]
                    and diagnostic_value["value"]["freshness"]["process"]["process_id"] == target[0], "nested source did not match the original target or artifact")
            if scenario.endswith("/nested"):
                bracket = capture.load(folder / "memory-bracket.json")
                require((bracket["pid"], bracket["birth"]) == target, "nested memory bracket belongs to another target")
                first, = phases["before"]
                last = phases["after"][0]
                baseline = first["value"]["sources"][0]["value"]
                change = last["value"]["sources"][0]["value"]
                for index, field, delta in ((0, "working_set_mb", "working_set_delta_mb"), (1, "private_bytes_mb", "private_bytes_delta_mb")):
                    low, high = sorted(bracket[name][index] / 1048576 for name in ("beforeBytes", "afterBytes"))
                    require(all(0 < value and low - 1 <= value <= high + 1 for value in (baseline[field], baseline[field] + change[delta])),
                            "nested memory differs from kernel measurements")
        require(result == observation["smokeEvaluation"], "value observation differs from the original MCP result")
        if scenario == "smoke-evaluation/running":
            launch = one("launch", "start_debug").request["params"]["arguments"]
            require(observation["nonce"] in launch["env"].values(), "running fixture nonce differs from the launch")
            return {"arguments": args, "launch_arguments": launch, "nonce": observation["nonce"]}
        return None

    proof = observation.get("fixture") or {}
    if scenario == "mixed-output-oracle":
        nonce = proof["nonce"]
        for label, expected, kind in (("field-agree", nonce, "output.field"), ("field-disagree", nonce, "output.field"),
                                      ("count-agree", {"matched_line_count": 1, "missing_required": [], "forbidden_matches": []}, "output.since")):
            args = {"plan": capture.load(folder / f"{label}-plan.json")}
            if label == "field-disagree":
                result = poll("mixed-result", data(label, plans.RUN, args)["run_id"])
            else:
                result = data(label, capture.state.DIRECT, args)
            output.require_mixed_oracle(result, capture.load(folder / f"{label}-file.json")["value"], expected, kind)
        require(any(f"source=oracle reason=ready marker={nonce}" in str(call.body) for call in originals("get_output", "get_output")),
                "mixed oracle has no original process output for its nonce")
    elif scenario == "output-phases":
        args = {"plan": capture.load(folder / "output-phases-plan.json")}
        validation = data("output-phases-validate", plans.VALIDATE, args)
        result = data("output-phases-run", capture.state.DIRECT, args)
        nonce = capture.load(folder / "phase-witness.json")["value"]
        require(nonce == proof["nonce"] and any(f"source=oracle reason=ready marker={nonce}" in str(call.body)
                for call in originals("get_output", "get_output")), "phase nonce differs from owned output")
        require(validation.get("can_run") is True and capture.state.no_run(validation), "output phase validation did work")
        output.require_output_phases(result, nonce)
    elif scenario == "app-diagnostics":
        fixture = proof["pid"]
        documents = {label: capture.load(folder / f"diagnostic-{label}.json") for label in ("initial", "ready", "wrong-pid")}
        denied = checked_probe(data("diagnostic-not-ready", capture.state.DIRECT), "BLOCKED", "diagnostic JSON condition not satisfied")
        require(denied["wait_json"]["condition"]["value"] is documents["initial"]["observations"][0]["value"]["ready"] is False,
                "not-ready refusal was not from the retained initial file")
        cancelled = data("diagnostic-cancel-start", plans.RUN)["run_id"]
        args = {"run_id": cancelled}
        active, stopped = data("diagnostic-cancel-active", plans.RESULT, args), data("diagnostic-cancel-stop", capture.state.STOP, args)
        require(capture.state.active_result(active, cancelled) and capture.state.stopped_result(stopped, cancelled), "diagnostic cancellation differs")
        validation = one("diagnostic-validate", plans.VALIDATE)
        args = validation.request["params"]["arguments"]
        path_type = PureWindowsPath if "\\" in args["plan_path"] else PurePosixPath
        diag = capture.load(folder / "diagnostic-replay-plan.json")["cases"][0]["transitions"][0]["probes"][0]["wait_json"]["path"]
        require(capture.trace.data(validation.body)["can_run"] and path_type(diag).parent == path_type(args["plan_path"]).parent,
                "diagnostic file plan did not use the independent fixture")
        run = data("diagnostic-replay", plans.RUN, args)["run_id"]
        require(run != cancelled, "diagnostic recovery reused the canceled run")
        require_acquired(poll("diagnostic-result", run), documents["ready"], fixture, path_type(diag).name, delayed=True)
        require_acquired(data("diagnostic-wrong-pid", capture.state.DIRECT), documents["wrong-pid"], fixture, path_type(diag).name)
    elif scenario == "app-diagnostics-poll":
        record = capture.load(folder / "diagnostic-directory-observations.json")
        plan = capture.load(folder / "directory-poll-plan.json")
        args = {"plan": plan}
        validation = data("diagnostic-directory-validate", plans.VALIDATE, args)
        require_directory_poll_validation(validation, record["validationOpened"])
        admitted = data("diagnostic-directory-start", plans.RUN, args)
        source = plan["cases"][0]["transitions"][0]["probes"][0]["poll"]
        candidates = []
        for filename, item in record["files"].items():
            require(item["document"] == capture.load(folder / filename), "diagnostic directory input differs from retained file")
            if filename.startswith("diagnostic-") and (item["mtime_ns"], filename) > (source["since"]["mtime_ns"], source["since"]["name"]):
                candidates.append(item)
        winner = max(candidates, key=lambda item: (item["mtime_ns"], item["path"]))
        require_directory_poll_result(data("diagnostic-directory-stale", capture.state.DIRECT, args), source["path"], source["since"])
        require_directory_poll_result(poll("diagnostic-directory-result", admitted["run_id"]), source["path"], source["since"],
                                      run_id=admitted["run_id"], winner=winner)
    else:
        return replay_output_or_instrumentation(folder, observation, scenario, side, one, data, poll, labels)


def output_plan_source(args, plan, validation, *, file_input, expected_path=None):
    if not file_input:
        require(args == {"plan": plan}, "output plan did not validate the original inline operands")
        return None
    require(set(args) == {"plan_path"} and isinstance(args["plan_path"], str) and bool(args["plan_path"]),
            "output plan did not validate an original JSON file path")
    require(expected_path is None or args["plan_path"] == expected_path, "output plan used a different captured path")
    source = {"kind": "file", "format": "json", "path": args["plan_path"]}
    require(validation["plan_source"] == source, "output validation used a different file source")
    return source


def replay_output_or_instrumentation(folder, observation, scenario, side, one, data, poll, labels):
    output, plans, state = capture.output, capture.plans, capture.state
    proof = observation.get("fixture") or {}
    journey, _, mode = scenario.partition("/")

    def pair_plan(filename, validation_label, run_label, *, file_input=False, expected_path=None, admit=None, terminal=None):
        validation = one(validation_label, plans.VALIDATE)
        args = validation.request["params"]["arguments"]
        plan = capture.load(folder / filename)
        validation_body = capture.trace.data(validation.body)
        require(validation_body["can_run"] is True and state.no_run(validation_body),
                "output plan did not validate its original operands")
        source = output_plan_source(args, plan, validation_body, file_input=file_input, expected_path=expected_path)
        if admit:
            started = data(admit, plans.RUN, args)
            require(source is None or started["validation"]["plan_source"] == source,
                    "output admission substituted its validated file source")
            return plan, poll(terminal, started["run_id"])
        return plan, data(run_label, state.DIRECT, args)

    def owned_effect(live, gone):
        for name, (pid, birth) in proof["owned"].items():
            require(live[name]["pid"] == pid and live[name]["birth"] == birth and live[name]["live"] is True
                    and (not gone[name]["live"] or gone[name]["birth"] != birth), "cleanup did not retire the same observed birth")
        neighbor = proof["neighbor"]
        require(neighbor["before"]["live"] and neighbor["after"]["live"] and neighbor["before"]["birth"] == neighbor["after"]["birth"]
                and neighbor["exit"] == 0 and not neighbor["forced"], "cleanup did not preserve the independent neighbor")

    if journey in (output.BASELINE_LAUNCH, output.BASELINE_BUILD):
        durable = mode != "direct"
        file_input = mode == "plan-file"
        plan, result = pair_plan("baseline-plan.json", "baseline-validate", "baseline-direct", file_input=file_input,
                                 expected_path=proof["planPath"] if file_input else None,
                                 admit="baseline-admit" if durable else None, terminal="baseline-result")
        ready = capture.load(folder / "diagnostic-ready.json")
        pid = proof["owned"]["target"][0]
        step, = result["baseline"]["steps"]
        diagnostic, checkpoint = result["cases"][0]["transitions"][0]["probes"]["after"]
        require(result["status"] == step["status"] == diagnostic["status"] == "PASS"
                and step["result"]["result"]["program"] == plan["baseline"]["steps"][0]["launch"]["program"]
                and diagnostic["value"]["app"]["process_id"] == ready["app"]["process_id"] == pid
                and diagnostic["value"]["observations"] == ready["observations"]
                and ready["observations"][0]["value"]["marker"] == proof["marker"], "baseline result did not observe the original published fixture")
        output.require_graceful_cleanup(result)
        owned_effect(proof["beforeRelease"], proof["afterCleanup"])
        if journey == output.BASELINE_BUILD:
            output.require_baseline_build_output(checkpoint, proof["nonce"])
            built = proof["builtDll"]
            image = folder / built["program"].replace("\\", "/").split("/")[-1]
            require(pair.sha256(image) == built["sha256"] and image.stat().st_size == built["size"]
                    and built["sha256"] != proof["neighbor"]["beforeSha256"] == proof["neighbor"]["afterSha256"],
                    "baseline build did not produce a fresh original binary")
        else:
            require(checkpoint["kind"] == "output.since" and checkpoint["status"] == "PASS", "baseline output checkpoint differs")
    elif journey in (output.V1_LAUNCH, output.V1_OUTPUT):
        durable = mode == "durable"
        launch = journey == output.V1_LAUNCH
        prefix = "v1-launch" if launch else "v1"
        filename = "v1-launch-plan.json" if launch else "v1-plan.json"
        plan, result = pair_plan(filename, f"{prefix}-validate", f"{prefix}-inline" if launch else "v1-direct-inline",
                                 file_input=durable, admit=("v1-launch-admit" if launch else "v1-admit-file") if durable else None,
                                 terminal="v1-launch-result" if launch else "v1-final")
        if launch:
            program = plan["steps"][0]["program"] if durable else plan["launch"]["program"]
            output.require_v1_launch(result, Path(program).resolve(), phase="step" if durable else "launch", run_id=proof.get("runId"))
            output.require_v1_launch_lifetimes(proof)
            owned_effect(proof["live"], proof["afterCleanup"])
        else:
            output.require_v1_output(result, proof["marker"], durable=durable)
            owned_effect(proof["beforeExecution"], proof["afterCleanup"])
    elif scenario == output.V1_SCOPE:
        _, result = pair_plan("v1-scope-positive-plan.json", "v1-scope-validate", "v1-scope-positive")
        negative = capture.load(folder / "v1-scope-negative-plan.json")
        owned = proof["owned"]
        target, adapter = (owned[name][0] for name in ("target", "adapter"))
        output.require_v1_scope_result(result, target, target)
        admitted = data("v1-scope-admit-negative", plans.RUN, {"plan": negative})
        result = poll("v1-scope-final-negative", admitted["run_id"])
        freshness = output.require_v1_scope_result(result, target, adapter, run_id=admitted["run_id"])
        output.require_v1_scope_modules(freshness["modules"], data("v1-scope-module-inventory", "get_modules"))
        require(data("v1-scope-after-preflight", "list_breakpoints", {}) == {}
                and "NCD042 after barrier" in proof["afterOutput"]["stdout"], "original target never passed its retired breakpoint")
    elif scenario == output.LAUNCH_DIAGNOSTICS:
        _, result = pair_plan("launch-diagnostics-plan.json", "launch-diagnostic-validate", "launch-diagnostic-run")
        fresh = capture.load(folder / "fresh.json")
        observed, = result["cases"][0]["transitions"][0]["probes"]["after"]
        require(result == proof["result"] and result["status"] == observed["status"] == result["cleanup"]["status"] == "PASS"
                and observed["value"]["observations"] == fresh["observations"]
                and fresh["app"]["process_id"] == proof["target"][0] and result["cleanup"]["process_registry_after"] == 0,
                "launch diagnostics did not retain the original owned publication")
    elif scenario == "smoke-owned-cleanup":
        admitted = data("cleanup-admit", plans.RUN)
        run_id = admitted["run_id"]
        args = {"run_id": run_id}
        require(capture.state.active_result(data("cleanup-active", plans.RESULT, args), run_id), "cleanup run was not held before stop")
        for label, tool in (("cleanup-stop", state.STOP), ("cleanup-durable", plans.RESULT)):
            output.require_owned_cleanup(data(label, tool, args), run_id)
        owned_effect(proof["beforeStop"], proof["afterStop"])
    elif scenario == "debug-preflight":
        proof = capture.load(folder / "v2-preflight-observations.json")
        request = capture.load(folder / "v2-preflight-request.json")
        validation = data("v2-preflight-validate", probe.VALIDATE_PROBE, request)
        admitted = data("v2-preflight-run", probe.RUN_PROBE, request)
        run_id = admitted["run_id"]
        result = poll("v2-preflight-result", run_id)
        output.require_v2_preflight_result(result, run_id, proof["nonce"])
        output.require_v2_preflight_output(proof["pausedOutput"]["stdout"], proof["continuedOutput"]["stdout"],
                                           f"source=oracle reason=ready marker={proof['nonce']}")
        require(validation["run_created"] is False and run_id == proof["runId"]
                and capture.trace.terminal_continue_reply(one("v2-preflight-continue", "continue_execution", {}).body,
                                                          released=side == "reference")
                and data("v2-preflight-after-clear", "list_breakpoints", {}) == {}
                and data("v2-preflight-owner-stop", "stop_debug", {})["success"] is True
                and all(row["live"] for row in proof["pastBreakpoint"]["processes"].values())
                and not any(row["live"] for row in proof["goneBeforeEof"]["processes"].values()),
                "preflight did not clear and pass the original breakpoint")
        launch = one("start_debug", "start_debug").request["params"]["arguments"]
        require(launch["env"]["NCD042_OUTPUT_NONCE"] == proof["nonce"], "preflight launch used a different fixture nonce")
        return {"arguments": request, "launch_arguments": launch, "nonce": proof["nonce"]}
    elif scenario in ("smoke-tracepoint", "smoke-nested-tracepoint", "smoke-process-metric"):
        replay_instrumentation(folder, observation, scenario, side, one, data, poll, labels)
    else:
        raise ValueError(f"missing installed inspection replay for {scenario}")


def replay_instrumentation(folder, observation, scenario, side, one, data, poll, labels):
    from .native_instrumentation_oracle import check_entries, witness

    target, = observation["generations"]
    journal, = folder.glob(f"{observation['nonce']}-*.jsonl")
    rows = witness(journal.read_bytes(), observation["nonce"], tuple(target), closed=True)
    require(rows[-1]["site"] == "exit", "instrumentation fixture did not exit")
    if scenario == "smoke-process-metric":
        proof = capture.load(folder / "process-metric.json")
        request = one("ready-fixture-memory", capture.state.DIRECT)
        transition, = request.request["params"]["arguments"]["plan"]["cases"][0]["transitions"]
        require(transition["probes"][0]["pid"] == target[0] and transition["action"]["idle_ms"] == proof["waitMs"]
                and proof["ready"] == rows[0], "metric request used a different target or wait")
        result = capture.trace.data(request.body)
        require(result["status"] == result["cleanup"]["status"] == "PASS", "metric evidence was not successful")
        probes = result["cases"][0]["transitions"][0]["probes"]
        before, after = (probes[phase][0] for phase in ("before", "after"))
        for sample in (before, after):
            require(sample["kind"] == "process.metric" and sample["status"] == "PASS" and sample["pid"] == target[0],
                    "metric reply observed a different original process")
        samples = proof["requestBracket"]
        require(len(samples) == 2 and all([sample["pid"], sample["birth"]] == target for sample in samples)
                and proof["waitMs"] - 32 <= after["value"]["action_latency_ms"] <= proof["requestElapsedMs"] + 32,
                "metric evidence does not span the requested wait")
        for field, key in (("working_set", "rssBytes"), ("private_bytes", "privateBytes")):
            low, high = sorted(sample[key] / 1048576 for sample in samples)
            base, delta = before["value"][f"{field}_mb"], after["value"][f"{field}_delta_mb"]
            require(all(0 < value and low - 1 <= value <= high + 1 for value in (base, base + delta)), "metric values differ from the kernel bracket")
        if side == "candidate":
            invalid = data("reject-zero-pid", capture.plans.VALIDATE)
            require(invalid["can_run"] is False and invalid["status"] == "BLOCKED" and "positive PID" in invalid["reason"],
                    "zero PID was not refused")
    else:
        nested = scenario == "smoke-nested-tracepoint"
        delta = data("released-route-delta", "get_trace_delta")
        hit, = delta["entries"]
        site, = [row for row in rows if (row["phase"], row["site"]) == ("first", "before-group-point")]

        def sample(label, phase, status):
            call = one(label, probe.RUN_PROBE)
            args = call.request["params"]["arguments"]
            admitted = capture.trace.data(call.body)
            run_id = admitted["run_id"]
            require(args["phase"] == phase and admitted["run_created"] is True, "trace wrapper did not admit the requested phase")
            result = poll(f"{label}-result", run_id)
            require(result["status"] == status and result["cleanup"]["status"] == "PASS", "wrong original trace result")
            phase_rows = result["cases"][0]["transitions"][0]["probes"]
            observed, = phase_rows[phase]
            require(not phase_rows["after" if phase == "before" else "before"] and observed["status"] == status
                    and observed["kind"] == args["probe"]["kind"], "trace result moved to a different phase or probe")
            if nested:
                source, = observed["value"]["sources"]
                manifest, = observed["value"]["manifest"]["sources"]
                require(manifest["classification"] == "ORACLE_SOURCE_PASS" and source["status"] == status
                        and source["kind"] == args["probe"]["sources"][0]["probe"]["kind"], "nested trace source differs")
                return source
            return observed

        armed = sample("arm-before-release", "before", "PASS")
        observed = sample("observe-one-hit", "after", "PASS")
        trace_id = hit["tracepoint_id"]
        source = Path(hit["file"])
        check_entries(delta["entries"], trace_id, source, hit["line"], "sum", [site["value"]])
        require(armed["evidence_ref"] == observed["evidence_ref"] == f"tracepoint:{trace_id}"
                and armed["value"] == {"hit_count": 0, "logs": []} and observed["value"] == {"hit_count": 1, "logs": delta["entries"]}
                and data("unchanged-route-delta", "get_trace_delta") == delta
                and data("remove_tracepoint", "remove_tracepoint", {"tracepoint_id": trace_id})["removed"] == trace_id,
                "tracepoint did not move from unhit to one independently witnessed hit and retire")
        if nested:
            require(data("retired-trace-after-second-pass", "get_trace_log")["entries"] == delta["entries"], "retired tracepoint fired again")
        else:
            require(sample("observe-unreleased-route", "after", "BLOCKED")["value"] == armed["value"]
                    and sample("observe-wrong-count", "after", "FAIL")["value"] == observed["value"], "tracepoint refusal controls differ")
    exit_label = "continue-retained-user-breakpoint" if "continue-retained-user-breakpoint" in labels.values() else "continue-through-natural-exit"
    require(capture.trace.terminal_continue_reply(one(exit_label, "continue_execution", {}).body, released=side == "reference"),
            "original instrumentation wire did not reach natural target exit")


def guard_stock_birth(proof, observation, identity, target, path_type, observer_pid, *, side):
    cleanup = observation["cleanup"]
    require(cleanup["exitCode"] == 0 and cleanup["stdoutTail"] == "" and cleanup["remaining"] == 0
            and cleanup["forced_terminations"] == 0 and cleanup["unowned_suspects"] == 0,
            "stock guard did not complete with natural MCP EOF and no forced cleanup")
    process = proof["process"]
    birth = process["pid"], process["create_time"]
    rows = {(row["pid"], row["create_time"]): row for row in cleanup["observed"]}
    require(len(rows) == len(cleanup["observed"]), "stock guard process births are ambiguous")
    require(birth in rows, "stock guard used a different image, log or process birth")
    stock = rows[birth]
    adapter = path_type(identity["stockAdapter"])
    work = path_type(observation["cwd"])
    log = work / stock_guard.LOG
    require(adapter.is_absolute() and stock["role"] == "debugger" and path_type(stock["executable"]) == adapter
            and path_type(process["image"]) == adapter and stock["parent"] == process["parent"]
            and digest(process["imageSha256"]) == identity["stockAdapterSha256"] == identity["stockArchiveMemberSha256"]
            and identity["stockRelease"] == pair.STOCK_RELEASE and proof["log"] == str(log)
            and process["argv"] == [str(adapter), f"--engineLogging={log}", "--interpreter=vscode"],
            "stock guard used a different image, log or process birth")
    fixture = rows[tuple(target)]
    require(fixture["role"] == "debuggee" and tuple(fixture["parent"]) == birth,
            "fixture was not born under the original stock child")
    parent = tuple(stock["parent"])
    peer = stdio_process(cleanup, observer_pid)
    if path_type is PureWindowsPath:
        require(proof["launcher"] == identity["guardStockLauncher"]
                and path_type(rows[parent]["executable"]) == path_type(proof["launcher"])
                and rows[parent]["role"] == "descendant" and process["pipes"] is None
                and digest(process["launcherSha256"]) == identity["guardStockLauncherSha256"],
                "stock adapter birth does not belong to the distinct Windows stdio launcher")
        parent = tuple(rows[parent]["parent"])
    else:
        pipes = process["pipes"]
        custody = proof.get("linuxCustody", {})
        require(proof["launcher"] == str(work / "stock-phase-launch") and set(custody) == set(stock_guard.BOUNDARIES),
                "missing original Linux DAP pipe custody at a stock guard boundary")
        for witness in custody.values():
            stock_guard.require_linux_custody(witness, rows, peer, stock, pipes, proof["launcher"],
                                              observation["command"][0], side)
        return birth
    peer_birth = peer["pid"], peer["create_time"]
    ancestry = set()
    while parent != peer_birth and parent in rows and parent not in ancestry:
        ancestry.add(parent)
        parent = tuple(rows[parent]["parent"])
    require(parent == peer_birth,
            "stock adapter was not descended from the original installed MCP peer")
    return birth


def guard_stock_updates(messages, cuts, source, lines, path_type):
    before, run, release, second = cuts
    requests = stock_guard.breakpoint_requests(messages)
    baseline_lines = {lines["checkpoint"], lines["caller"]}
    source_key = None
    before_run = []
    changed = []
    for index, request in requests:
        arguments = request["arguments"]
        raw_path = arguments["source"]["path"]
        source_path = path_type(raw_path)
        key = source_path if path_type is PureWindowsPath else raw_path
        require(source_path == source and (source_key is None or key == source_key),
                "stock breakpoint replacements changed their exact source key")
        source_key = key
        points = arguments["breakpoints"]
        requested = {point["line"] for point in points}
        require(len(points) == len(requested) and all(type(point["line"]) is int and not point.get("condition")
                                                       for point in points), "stock breakpoint request was not an exact line set")
        if index < before:
            require(lines["checkpoint"] in requested and requested <= baseline_lines,
                    "case was armed before the original guard")
            before_run.append((index, request, requested))
        elif run <= index < release:
            changed.append((index, request, requested))
        elif index < second:
            raise ValueError("stock changed a breakpoint outside the guard run before the second checkpoint")
        else:
            require(lines["case"] not in requested, "stock rearmed the retired guard case")
    require(bool(before_run) and len(changed) == 2, "stock breakpoint log must contain one arm and one removal")
    baseline = before_run[-1]
    arm, retire = changed
    require(baseline[2] == retire[2] == baseline_lines and arm[2] == baseline_lines | {lines["case"]},
            "stock arm/removal did not preserve the caller and checkpoint")

    def confirmation(update, end):
        index, request, requested = update
        matches = [(i, response) for i, response in enumerate(messages) if response.get("type") == "response"
                   and response.get("request_seq") == request["seq"]]
        require(len(matches) == 1, "stock breakpoint update lacks a unique original response")
        response_index, response = matches[0]
        require(index < response_index < end and response.get("command") == "setBreakpoints"
                and response.get("success") is True, "stock breakpoint response did not confirm the requested update in order")
        points = response["body"]["breakpoints"]
        require(len(points) == len(requested) and {point["line"] for point in points} == requested
                and all(point["verified"] is True and type(point["id"]) is int and point["id"] > 0
                        and ("source" not in point or path_type(point["source"]["path"]) == source) for point in points)
                and len({point["id"] for point in points}) == len(points),
                "stock did not verify every original breakpoint at its exact line with a distinct ID")
        return {point["line"]: point["id"] for point in points}, response_index

    original, base_reply = confirmation(baseline, before)
    armed, arm_reply = confirmation(arm, retire[0])
    remaining, removal_reply = confirmation(retire, release)
    require(original == remaining == {line: armed[line] for line in baseline_lines},
            "stock replaced rather than retained an original caller/checkpoint ID")
    return {"baseline": base_reply, "arm": arm_reply, "removal": removal_reply, "caseId": armed[lines["case"]]}


def replay_guard(folder, observation, identity, *, side, observer_pid):
    scenario = capture.state.PROBE_GUARD
    row = observation["rows"][scenario]
    platform = identity["platform"]
    path_type = PureWindowsPath if platform == "windows-x64" else PurePosixPath
    require((folder / stock_guard.PROOF).is_file() and (folder / stock_guard.LOG).is_file(),
            "missing current original stock guard witness")
    proof = capture.load(folder / stock_guard.PROOF)
    fixture = folder / "fixture"
    retained = capture.load(fixture / "identity.json")
    require(retained["files"] == {name: sha for name, sha in members(fixture).items() if name != "identity.json"},
            "stock guard retained fixture files do not match their original build")
    project = path_type(observation["project"])
    name = probe.instrumentation.FIXTURE
    source = project / name / "Program.cs"
    csproj = source.with_name(f"{name}.csproj")
    program = csproj.parent / "bin" / "Debug" / "net8.0" / f"{name}.dll"
    work = profile_work_root(identity) / scenario / side
    require(project.is_absolute() and project == work / "project" and observation["cwd"] == str(work)
            and observation["command"][0] == identity["host" if side == "candidate" else "reference"]
            and retained["project"] == str(csproj) and retained["program"] == str(program)
            and {f"source/{csproj.name}", "source/Program.cs", program.name, program.with_suffix(".pdb").name}
            <= retained["files"].keys() and row["source"] == str(source),
            "stock guard did not use the retained original source and program")
    require(retained["files"]["source/Program.cs"] == pair.sha256(capture.install.TESTS / "fixtures" / name / "Program.cs"),
            "retained guard source differs from this checkout's fixture")
    lines = {key: probe.instrumentation.marker(fixture / "source" / "Program.cs", marker) for key, marker in
             (("checkpoint", "CHECKPOINT"), ("case", "GROUP_POINT"), ("caller", "TRACE"))}
    require(lines == row["lines"], "guard source markers differ from the retained fixture")
    calls = row["calls"]
    wire = Connection(capture.load(folder / "frames.json"))
    guard = {"probe": {"kind": "debug.tracepoint", "name": "wrapper-guarded-sum", "file": str(source),
                       "line": lines["case"], "expression": "sum", "expected_hit_count": 0},
             "name": "wrapper-exact-removal", "phase": "before", "budgets": probe.BUDGETS,
             "tracepoint_guard": {"cleanup": {"operations": [probe.REMOVE]}}, "agent_mode": True}

    def take(label, tool, arguments):
        args, body, _, locator = wire.take(calls[label], tool, arguments)
        require(json.dumps(args, sort_keys=True) == json.dumps(arguments, sort_keys=True),
                f"{label}: original argument types differ")
        return body, locator

    _, validation = take("guard-validate", probe.VALIDATE_PROBE, guard)
    _, run = take("guard-run", probe.RUN_PROBE, guard)
    terminal, result = take("guard-run-result", capture.plans.RESULT, {"run_id": row["runIds"]["guard-run"]})
    require(terminal["final"] is True, "stock guard has no terminal original verdict")
    launch_args = {"program": str(program), "cwd": str(csproj.parent), "stop_at_entry": False, "pre_build": False,
                   "build_project": str(csproj), "env": {"NCD039_ORACLE_DIR": str(project),
                                                         "NCD039_ORACLE_NONCE": row["nonce"]}}
    launch_reply, launch = take("start_debug", "start_debug", launch_args)
    checkpoint_reply, checkpoint_setup = take("caller-checkpoint", "add_breakpoint",
                                                {"file": str(source), "line": lines["checkpoint"]})
    caller_reply, caller_setup = take("caller-tracepoint", "add_tracepoint",
                                     {"file": str(source), "line": lines["caller"], "expression": "counter"})
    require(launch_reply["success"] is True and checkpoint_reply["line"] == lines["checkpoint"]
            and caller_reply["id"] == row["callerId"] and caller_reply["breakpoint_verified"] is True,
            "original launch or caller breakpoint setup was not admitted")
    target = row["target"]
    birth = guard_stock_birth(proof, observation, identity, target, path_type, observer_pid, side=side)
    checkpoints = []
    for label in calls:
        if re.fullmatch(r"before-checkpoint-stack(?:-[2-9]\d*)?", label):
            stack, locator = take(label, "get_call_stack", {"levels": 1})
            frame = stack["frames"][0]
            require(frame["name"] == f"{name}.Program.RunPass()" and frame["source"] == str(source)
                    and frame["line"] == lines["checkpoint"], "guard stack did not witness the original checkpoint")
            checkpoints.append((locator, frame))
    checkpoints.sort(key=lambda stop: stop[0]["sent"])
    require(len(checkpoints) == 3, "guard needs three original checkpoint stack exchanges")
    states = []
    for label in calls:
        if re.fullmatch(r"before-checkpoint-state(?:-\d+)?", label):
            state, locator = take(label, "get_debug_state", {})
            states.append((locator, state))
    for locator, _ in checkpoints:
        prior = max(((candidate["received"], state) for candidate, state in states
                     if candidate["received"] < locator["sent"]), default=(-2, {}), key=lambda item: item[0])
        require(prior[0] + 1 == locator["sent"] and prior[1].get("state") == "stopped"
                and prior[1].get("stopReason") == "breakpoint" and prior[1].get("debuggeePid") == target[0]
                and prior[1].get("debuggeeAlive") is True, "original guard stack did not follow a breakpoint state in the same target")
    first, held, second = [locator for locator, _ in checkpoints]
    require(row["stops"] == [{"frame": frame, "site": "before-checkpoint", "phase": phase, "target": target}
                            for (_, frame), phase in zip(checkpoints, ("first", "first", "second"))],
            "original checkpoint locations were substituted")
    _, continued = take("continue-before-checkpoint", "continue_execution", {})
    final_reply, final = take("continue-through-natural-exit", "continue_execution", {})
    require(capture.trace.terminal_continue_reply(final_reply, released=side == "reference")
            and checkpoint_setup["received"] < launch["sent"] < launch["received"] < caller_setup["sent"]
            < caller_setup["received"] < first["sent"] < validation["sent"] < validation["received"]
            < run["sent"] < run["received"] < result["received"] < held["sent"] < continued["sent"]
            < second["sent"] < final["sent"], "guard MCP checkpoints and terminal operations are out of order")
    mutations = {"start_debug": [launch["sent"]], "continue_execution": [continued["sent"], final["sent"]],
                 "add_breakpoint": [checkpoint_setup["sent"]], "add_tracepoint": [caller_setup["sent"]],
                 probe.VALIDATE_PROBE: [validation["sent"]], probe.RUN_PROBE: [run["sent"]]}
    forbidden = {"attach_debug", "restart_debug", "pause_execution", "step_into", "step_out", "step_over",
                 "remove_breakpoint", "remove_tracepoint", "clear_breakpoints", "clear_tracepoints"}
    for index, (direction, message) in enumerate(wire.frames):
        if direction == "sent" and message.get("method") == "tools/call":
            tool = message["params"]["name"]
            if tool in mutations:
                require(index in mutations[tool], f"guard replayed {tool} or used a different target")
            require(tool not in forbidden and not (tool == "stop_debug" and index < final["received"]),
                    "guard stopped, moved or modified the original target outside the guarded operation")

    raw = (folder / stock_guard.LOG).read_bytes()
    require(hashlib.sha256(raw).hexdigest() == proof["completeSha256"],
            "complete original stock engine log was changed after MCP EOF")
    messages = stock_guard.stock_messages(raw)
    cuts = proof["boundaries"]
    require(set(cuts) == set(stock_guard.BOUNDARIES), "missing exact stock guard boundary")
    limits = []
    previous = 0
    for boundary, frames in zip(stock_guard.BOUNDARIES,
                                (validation["sent"], run["sent"], continued["sent"], second["received"] + 1)):
        cut = cuts[boundary]
        require(type(cut["bytes"]) is int and previous <= cut["bytes"] <= len(raw) and cut["frames"] == frames
                and (cut["pid"], cut["create_time"]) == birth, "mixed stock log boundary, peer or process birth")
        previous = cut["bytes"]
        prefix = raw[:previous]
        require(hashlib.sha256(prefix).hexdigest() == cut["sha256"] and prefix.endswith(b"\n")
                and prefix.count(b"\n") == cut["entries"], "original stock guard prefix was replaced or truncated")
        limits.append(cut["entries"])
    updates = guard_stock_updates(messages, limits, source, lines, path_type)
    launches = [message for message in messages if message.get("type") == "request"
                and message.get("command") in ("launch", "attach")]
    launch_event = [message["body"]["systemProcessId"] for message in messages[:limits[0]]
                    if message.get("type") == "event" and message.get("event") == "process"]
    require(len(launches) == 1 and launches[0]["command"] == "launch"
            and path_type(launches[0]["arguments"]["program"]) == program and launch_event == [target[0]],
            "original stock DAP log was not for the retained fixture birth")
    guard_interval = messages[limits[0]:limits[2]]
    require(not any(message.get("command") in ("continue", "stepIn", "stepOut", "next", "goto", "disconnect", "terminate")
                    or message.get("event") in ("continued", "stopped", "process", "terminated", "exited")
                    for message in guard_interval), "stock target changed state during the guard stop")
    require([message.get("body", {}).get("exitCode") for message in messages[limits[-1]:]
             if message.get("event") == "exited"] == [0], "stock did not observe natural fixture exit")

    from .native_instrumentation_oracle import witness

    journal = Path(row["journal"])
    require(journal.name == str(journal), "stock guard fixture journal must be a member name")
    release_files = {journal.with_suffix(f".{phase}.release").name for phase in ("first", "second", "exit")}
    effect = folder / scenario
    require(set(row["releaseFiles"]) == release_files == {file.name for file in effect.glob("*.release")}
            and all((effect / file).read_bytes() == b"" for file in release_files), "missing original fixture release effects")
    rows = witness((effect / journal).read_bytes(), row["nonce"], tuple(target), closed=True)
    checkpoint_rows = [item for item in rows if item["site"] == "before-checkpoint"]
    require([item["phase"] for item in checkpoint_rows] == ["first", "second"]
            and set(row["checkpoints"].values()) == {checkpoint_rows[0]["ordinal"]},
            "original guard fixture advanced outside its release or missed a checkpoint")
    replay = replay_wrapper(folder, observation, scenario, platform, side=side)
    replay["guard-run"]["stock"] = {"log": member(folder, stock_guard.LOG), "boundaries": member(folder, stock_guard.PROOF),
                                   "source": member(folder, "fixture/source/Program.cs"), "updates": updates}
    return replay


def replay_wrapper(folder, observation, scenario, platform, *, side):
    return _replay_wrapper(folder, observation, scenario, platform, side=side, historical=False)


def replay_current_wrapper(evidence, original, folder, observation, identity, scenario, side):
    if scenario == capture.state.PROBE_GUARD:
        worker = capture.load(evidence / original["worker"]["member"])
        return replay_guard(folder, observation, identity, side=side,
                            observer_pid=worker["processFamily"]["observerPid"])
    return replay_wrapper(folder, observation, scenario, identity["platform"], side=side)


def replay_darwin_marker_witness(folder, observation, row, wire):
    proof = row["darwinFileWitness"]
    project = PurePosixPath(observation["project"])
    require(project.is_absolute(), "Darwin markers are not in the original project")
    validation_paths = {
        "probe-validate": project / "wrapper-probe-marker.json",
        "default-validate": project / "wrapper-default-marker.json",
        "malformed-validate": project / "wrapper-malformed-budget-marker.json",
        "malformed-run": project / "wrapper-malformed-budget-marker.json",
    }
    direct = {"plan-run-agent", "plan-run-omitted", "plan-stop"}
    require(proof["absences"].keys() == validation_paths.keys() | direct
            and proof["publications"].keys() == {"probe-run", "default-run", *direct}
            and proof["timings"].keys() == row["calls"].keys(), "incomplete Darwin marker witness")
    calls = {ident: label for label, ident in row["calls"].items()}
    require(len(calls) == len(row["calls"]), "Darwin marker witness reused an original request ID")
    end_time, end_frame = 0, -1
    seen = set()
    for index, request in wire.tool_requests():
        label = calls.get(request["id"])
        if label is None:
            continue
        _, _, _, loc = wire.take(request["id"], request["params"]["name"])
        start, end = witness_interval(proof["timings"][label])
        require(end_frame < index and end_time <= start, "marker clocks disagree with wire order")
        end_time, end_frame = end, loc["received"]
        seen.add(label)
    require(seen == row["calls"].keys(), "Darwin marker witness contains an unobserved request")
    last_validation = 0
    for label, path in validation_paths.items():
        tool = probe.RUN_PROBE if label == "malformed-run" else probe.VALIDATE_PROBE
        args, _, _, _ = wire.take(row["calls"][label], tool)
        start, end = witness_interval(proof["timings"][label])
        before, after = witness_interval(proof["absences"][label])
        require(row["markers"][label]["path"] == args["probe"]["path"] == str(path)
                and before <= start < end <= after, f"{label}: missing absent-file bracket")
        last_validation = max(last_validation, after)
    markers = folder / capture.state.PROBE_PROFILES
    values = [replay_darwin_stopped_marker(folder, str(project), row, wire)]
    for label in direct - {"plan-stop"}:
        _, path = probe.wrapper_plan(project, label, wait_ms=probe.DARWIN_WAIT_MS)
        values.append(darwin_marker_value(markers / path.name))
    for label, validation in (("probe-run", "probe-validate"), ("default-run", "default-validate")):
        marker = row["markers"][validation]
        start, _ = witness_interval(proof["timings"][label])
        written, ready = witness_interval(proof["publications"][label])
        name = validation_paths[validation].name
        require(last_validation <= written < ready <= start and marker["artifact"] == name,
                f"{label}: wrapper marker was not published between validation and execution")
        values.append(darwin_marker_value(markers / name))
    require(not (markers / validation_paths["malformed-run"].name).exists()
            and len(set(values)) == len(values)
            and not any(value in json.dumps(message) for direction, message in wire.frames
                        if direction == "sent" for value in values),
            "Darwin marker value was reused or disclosed to the installed peer outside its file")


def _replay_wrapper(folder, observation, scenario, platform, *, side, historical):
    row = observation["rows"][scenario]
    wire = Connection(capture.load(folder / "frames.json"))
    if historical:
        require(not any(direction == "sent" and message.get("params", {}).get("name") in
                        (probe.EVIDENCE_BUNDLE, probe.EVENT_DELTA) for direction, message in wire.frames),
                "historical admission replay cannot contain current evidence follow-ups")
    if scenario == capture.state.PROBE_GUARD:
        original = row["calls"]
        result = {label: exact_profile(folder, observation, scenario, label, tool) for label, tool in (
            ("guard-validate", probe.VALIDATE_PROBE), ("guard-run", probe.RUN_PROBE))}
        run_id = row["runIds"]["guard-run"]
        if not historical:
            args, body, _, admission = wire.take(original["guard-run"], probe.RUN_PROBE)
            require(args.get("agent_mode") is True and not probe.admission_error(body, run_id, agent_mode=True),
                    "guard-run: wrong durable admission or guidance")
            _, _, _, terminal = wire.take(original["guard-run-result"], capture.plans.RESULT, {"run_id": run_id})
            result["guard-run"].update(replay_evidence_followup(
                wire, original, "guard-run", run_id, body, admission, terminal))
        _, waited, _, _ = wire.take(original["guard-run-wait"], probe.WAIT, {"run_id": run_id, "timeout_ms": 8000})
        require(waited["run_id"] == run_id and waited["final"] is True, "guard wait did not settle the original run")
        from .native_instrumentation_oracle import witness

        journal = folder / scenario / row["journal"]
        records = witness(journal.read_bytes(), row["nonce"], tuple(row["target"]), closed=True)
        first = [item for item in records if item["ordinal"] <= row["checkpoints"]["afterGuard"]]
        second = records[:next(index for index, item in enumerate(records, 1)
                               if (item["phase"], item["site"]) == ("second", "before-checkpoint"))]
        histories = [wire.take(original[label], "get_trace_log")[1]["entries"] for label in
                     ("history-before-validation", "history-after-guard", "history-after-second-pass")]
        probe.verify_guard_history(*histories, first, second, Path(row["source"]), row["lines"]["caller"], row["callerId"])
        require(records[-1]["site"] == "exit", "guard fixture did not drain naturally")
        return result

    labels = {"probe-validate": probe.VALIDATE_PROBE, "default-validate": probe.VALIDATE_PROBE,
              "probe-run": probe.RUN_PROBE, "default-run": probe.RUN_PROBE,
              "plan-run-agent": capture.plans.RUN, "plan-run-omitted": capture.plans.RUN}
    malformed = {"malformed-validate": probe.VALIDATE_PROBE, "malformed-run": probe.RUN_PROBE}
    darwin = platform.startswith("macos-") and not historical
    expected_runs = {"probe-run", "default-run", "plan-run-agent", "plan-run-omitted"}
    expected_ids = expected_runs | {"plan-stop"} if darwin else expected_runs
    require(row["markers"].keys() == {"probe-validate", "default-validate", *malformed}
            and row["runIds"].keys() == expected_ids,
            "wrapper omitted an explicit, malformed or default observation")
    for label, tool in malformed.items():
        args, result, envelope, _ = wire.take(row["calls"][label], tool)
        marker = row["markers"][label]
        require(args["budgets"]["max_actions"] == "not-an-integer" and args["probe"]["path"] == marker["path"]
                and not capture.plans.run_id_of(result)
                and not probe.validation_error(result, args, malformed=True) and not probe.admission_hints_error(envelope, running=False),
                "malformed wrapper budget did not refuse before running the probe")
        if not darwin:
            original = capture.load(folder / scenario / marker["artifact"])
            require(marker["opened"] == [] and original == {"run_id": marker["value"]},
                    "malformed wrapper budget did not refuse before opening the marker")
    if darwin:
        replay_darwin_marker_witness(folder, observation, row, wire)
    else:
        watchers = row["validationFileObservations"]
        linux_watches = watchers.keys() == {"valid", "invalid", "default"}
        require(not watchers if platform == "windows-x64" else linux_watches
                and not any(capture.state.receiver_events(sample) for sample in watchers.values()),
                "wrapper validation opened an independently seeded file")
    result = {label: probe_profile(folder, observation, label, tool, platform, historical=historical)
              for label, tool in labels.items()}
    for label in expected_runs:
        run_id = row["runIds"][label]
        _, waited, _, _ = wire.take(row["calls"][f"{label}-wait"], probe.WAIT, {"run_id": run_id, "timeout_ms": 8000})
        require(waited["run_id"] == run_id and waited["final"] is True, "wrapper wait did not settle the admitted run")
    return result


def attach_baseline(folder, observation, platform):
    record = observation["attach"]["caseMemory"]
    spec, = record["plan"]["cases"][0]["transitions"][0]["probes"]
    path_type = PureWindowsPath if platform == "windows-x64" else PurePosixPath
    marker = path_type(spec["path"])
    require(marker.is_absolute() and marker.name == "case-memory-baseline.json"
            and capture.load(folder / marker.name) == {"nonce": record["nonce"]}, "attached memory marker differs from retained fixture bytes")
    terminal = capture.memory.lifecycle.data_of(record["reply"])
    baseline, = terminal["cases"][0]["transitions"][0]["probes"]["before"]
    require(baseline["kind"] == "file.json" and baseline["name"] == "baseline" and baseline["status"] == "PASS"
            and baseline["resolved_path"] == str(marker) and baseline["value"] == record["nonce"],
            "raw attached memory result did not observe the retained marker")
    watched = record["readWitness"]["marker"]
    if platform == "windows-x64":
        require(type(watched) is int and 0 < watched <= record["markerObservedAtNs"], "attached Windows marker was not observed open")
    else:
        require(watched["path"] == str(marker) and any(at <= record["markerObservedAtNs"] and event == capture.state.IN_ACCESS
                for at, event in capture.state.receiver_events(watched)), "attached Linux marker was not observed open")
    return {"arguments": {"plan": record["plan"]}, "baseline_path": str(marker)}


def require_subrows(scenario, side, observation, comparison):
    case = capture._ASSEMBLED_CASES.get(scenario)
    expected = {
        "plan-files": capture.plans.ROW_NAMES,
        "plan-file-supplement": ("relative-yaml/validate", "relative-yaml/run", "unreadable/validate",
                                 "unreadable/run", "unreadable-restored/validate"),
        "plan-file-grammar": tuple(f"{name}/{phase}" for name in ("both", "neither", "directory.json",
                                    "invalid-utf8.json", "sequence.YML") for phase in ("validate", "run")),
        "declared-diagnostics": ("declared/validate", "declared/run"),
        "direct-plan": tuple(row.name for row in capture.state.SCENARIOS),
        capture.state.PLAN_SOURCE_RETENTION: (capture.state.PLAN_SOURCE_RETENTION,),
        capture.state.PROBE_PROFILES: (capture.state.PROBE_PROFILES,),
        capture.state.PROBE_GUARD: (capture.state.PROBE_GUARD,),
    }.get(scenario, case.rows if case else ())
    if scenario == capture.state.SETTLE_JOURNEY:
        expected = tuple(name for name, sides in capture.state.SETTLE_EXPECTED.items() if side in sides)
    require(observation.get("rows", {}).keys() == set(expected), f"{scenario}/{side}: incomplete original subrows")
    comparison_rows = set(case.rows) if case else set()
    require(comparison.keys() == comparison_rows and all(
        comparison[name] == ("NATIVE_VERIFIED" if case.sides == ("candidate",)
                             or scenario == capture.state.SETTLE_JOURNEY
                             and name == capture.state.OWNED_TRACEPOINT_SETTLE else "MATCH")
        for name in comparison_rows), f"{scenario}: missing or failed comparison subrows")


def criterion_scenarios(platform, ident):
    return (*CRITERIA[ident], *PLATFORM_CELLS[platform][tuple(CRITERIA).index(ident)])


def criterion_sides(scenario):
    if scenario in capture.QUALIFICATION_CASES:
        return capture.QUALIFICATION_CASES[scenario][2]
    case = capture._ASSEMBLED_CASES.get(scenario)
    return case.sides if case else capture.SIDES


def require_criterion_cells(rows, platform):
    for row in rows:
        scenarios = criterion_scenarios(platform, row["id"])
        require(row["request"].get("requiredCells") == list(scenarios), "criterion request lists different cells")
        for field, side in (("actual", "candidate"), ("reference", "reference")):
            require(row[field].keys() == {scenario for scenario in scenarios if side in criterion_sides(scenario)},
                    f"{row['id']}: missing or unexpected {side} cell")


def row_sets(rows, expected):
    ids = [row["id"] for row in rows]
    require(len(ids) == len(set(ids)) and set(ids) == set(expected), "missing or duplicate qualification rows")
    require(all(row["observed"].strip() and row["request"] and row["reference"] and row["actual"] for row in rows),
            "qualification row lacks a request, actual effect or comparator")


def replay(evidence, manifest, identity, *, image_check):
    """Verify current recorded operations without emitting or authorizing a qualification receipt."""
    return _replay(evidence, manifest, identity, image_check=image_check)


def replay_original_formal_attempt(evidence, manifest, identity, *, image_check):
    """Inspect admission-only originals from the failed formal attempt, never qualify them."""
    require((identity["sourceSha"], identity["runId"], identity["attempt"], identity["jobId"]) == (
        "f2bc6a8263ebae5fd4208eebd949af14f81fa0b1", 47887024660, 1,
        {"windows-x64": 146866756780, "linux-x64": 146866756951}.get(identity["platform"]),
    ) and manifest["productStatus"] == "NOT_QUALIFIED", "not the original failed formal attempt")
    gaps = {}
    rows = _replay(evidence, manifest, identity, image_check=image_check, archived_gaps=gaps)
    return (*rows, gaps)


def _replay(evidence, manifest, identity, *, image_check, archived_gaps=None):
    platform = identity["platform"]
    historical_wrappers = archived_gaps is not None
    require(all(manifest[key] == identity[key] for key in IDENTITY[:-2])
            and manifest["captureMode"] == identity["captureMode"] == "qualification", "mixed hosted qualification identity")
    scenarios = manifest["scenarios"]
    cells = {}
    errors = []
    profiles = []
    criteria = []
    births = set()
    wrappers = {}

    def get(scenario, side):
        key = scenario, side
        if key not in cells:
            result = peer_cell(evidence, identity, scenarios, scenario, side, image_check=image_check)
            folder, observation, provenance = result
            require_subrows(scenario, side, observation, scenarios[scenario].get("rowComparison", {}))
            if scenario == "cancel":
                provenance["replay"] = replay_cancel(folder, observation, platform, side)
            elif scenario == "plan-files":
                replay_plan_files(folder, platform)
                if side == "candidate":
                    installed_process(identity, observation, image_check)
            elif scenario == "plan-file-supplement":
                replay_extra_files(folder, platform)
            elif scenario in (capture.WINDOWS_MONITOR, capture.state.named_monitor.REFUSAL_JOURNEY):
                named_monitor(folder, observation, side, scenario != capture.WINDOWS_MONITOR, identity)
            elif scenario == capture.LINUX_MEMORY:
                linux_memory(folder, observation, identity, image_check)
            elif scenario in (capture.memory.ATTACH_CASE_MEMORY, capture.memory.ATTACH_METRIC):
                provenance["replay"] = capture.memory.require_observation(
                    folder, side, platform, identity["sourceSha"], scenario, qualification=True,
                    expected_adapter=(identity["stockAdapter"], identity["stockArchiveMemberSha256"]))
                if scenario == capture.memory.ATTACH_CASE_MEMORY:
                    provenance["comparatorInputs"] = attach_baseline(folder, observation, platform)
            elif scenario == "plan-file-grammar":
                provenance["replay"] = replay_plan_grammar(folder, platform)
            elif scenario == "declared-diagnostics":
                provenance["replay"] = replay_declared_diagnostics(folder, platform)
            elif scenario in ("fixture-restore", "fixture-restore-v2"):
                provenance["replay"] = replay_restore(folder, platform, version=2 if scenario.endswith("-v2") else 1)
            elif scenario in (capture.state.PROBE_PROFILES, capture.state.PROBE_GUARD):
                if historical_wrappers:
                    wrappers[key] = _replay_wrapper(folder, observation, scenario, platform, side=side, historical=True)
                else:
                    wrappers[key] = replay_current_wrapper(evidence, provenance, folder, observation, identity,
                                                           scenario, side)
                    provenance["replay"] = wrappers[key]
            elif "rows" in observation:
                replay_state(folder, observation, platform, scenario, side,
                             require_windows_open_clock=not historical_wrappers)
            else:
                inputs = replay_inspection(folder, observation, scenario, side)
                if inputs:
                    provenance["comparatorInputs"] = inputs
            if side == "candidate":
                lifetimes = [(anchor["pid"], anchor["birth"]) for anchor in provenance["connections"].values()]
                require(len(lifetimes) == len(set(lifetimes)) and not births.intersection(lifetimes),
                        "candidate connection reused a process birth from another original stream")
                births.update(lifetimes)
            cells[key] = result
        return cells[key]

    def record_errors(name, operation):
        try:
            return operation()
        except (OSError, ValueError, LookupError, TypeError, AttributeError, RuntimeError, StopIteration) as exc:
            failure = capture.error_text(exc)
            archived_settle_gap = {
                "windows-x64": "ValueError: after witness did not follow the exact owned hit",
                "linux-x64": "ValueError: invalid file receiver event or lost watch",
            }
            if (archived_gaps is not None and name == "AC-044-1/settle-contract/candidate"
                    and failure == archived_settle_gap[platform]):
                archived_gaps[name] = failure
            else:
                errors.append(f"{name}: {failure}")
            return None

    historical = {scenario for scenario in capture.HISTORICAL_SCENARIOS if capture.historical_reference(platform, scenario)}
    comparisons: dict[str, FrozenComparison] = {}
    for scenario in capture.HISTORICAL_SCENARIOS:
        if scenario not in historical:
            continue
        comparison = record_errors(f"{scenario}/reference", lambda: prepare_frozen_reference(
            evidence, identity, scenarios, scenario, get(scenario, "candidate")[2]))
        if comparison is not None:
            comparisons[scenario] = comparison
    frozen = {scenario: {**asdict(comparison), "retainedArchive": {
        "member": frozen_archive_name(comparison.artifactId), "sha256": comparison.archiveSha256,
    }} for scenario, comparison in comparisons.items()}

    def profile_row(scenario, label, tool, key):
        sides = {}
        for side in capture.SIDES:
            if side == "reference" and scenario in historical:
                sides[side] = {**frozen[scenario], "call": {"id": FROZEN_PREFLIGHT_CALLS[label]}}
                continue
            folder, observation, artifacts = get(scenario, side)
            original = (wrappers[scenario, side][label] if (scenario, side) in wrappers
                        else exact_profile(folder, observation, scenario, label, tool))
            require(not key or key in original["arguments"], "required profile argument omitted")
            sides[side] = {**original, "artifacts": artifacts}
        return sides

    for ident, (tool, key, scenario, label) in profile_inputs().items():
        sides = record_errors(ident, lambda: profile_row(scenario, label, tool, key))
        if sides:
            profiles.append({"id": ident, "observed": f"Verified original {scenario}/{label} exchange and effect",
                             "request": {"tool": tool, "profile": key, "case": scenario, "call": label},
                             "reference": sides["reference"], "actual": sides["candidate"]})
    defaults = {side: {label: wrappers[capture.state.PROBE_PROFILES, side][label]
                       for label in ("default-validate", "default-run", "plan-run-omitted")}
                for side in capture.SIDES if (capture.state.PROBE_PROFILES, side) in wrappers}

    for ident in CRITERIA:
        required = criterion_scenarios(platform, ident)
        actual, reference = {}, {}
        for scenario in required:
            for side in criterion_sides(scenario):
                if side == "reference" and scenario in historical:
                    if scenario in frozen:
                        reference[scenario] = frozen[scenario]
                    continue
                result = record_errors(f"{ident}/{scenario}/{side}", lambda: get(scenario, side))
                if result:
                    (actual if side == "candidate" else reference)[scenario] = result[2]
        criteria.append({"id": ident, "observed": f"Validated the required installed {ident} journeys",
                         "request": {"requiredCells": list(required)},
                         "reference": reference, "actual": actual})
    require(not errors, "qualification has open evidence cells:\n" + "\n".join(errors))
    require(not manifest["failures"], "one or more captured observer failures remain undisposed")
    row_sets(profiles, profile_inputs())
    row_sets(criteria, CRITERIA)
    if archived_gaps is None:
        require_criterion_cells(criteria, platform)
    require(defaults.keys() == set(capture.SIDES), "missing verified omitted-wrapper defaults")
    return profiles, criteria, defaults, comparisons


def prepare(evidence, manifest):
    identity = capture.load(evidence / "identity.json")
    stamp = binding(identity)
    package_identity(evidence.parent, identity)
    profiles, criteria, defaults, comparisons = replay(evidence, manifest, identity, image_check=live_image)
    traces = {}
    for name, rows in (("profiles", profiles), ("criteria", criteria)):
        source = f"traces/{name}.json"
        trace = {**stamp, "records": rows}
        if name == "profiles":
            trace["omittedDefaults"] = {"installedObservations": defaults, "numericBudgetMagnitudes": {
                "status": "SOURCE_ONLY", "max_actions": 1, "max_elapsed_seconds": 5,
                "candidate": {"sourceSha": identity["sourceSha"],
                              "path": "host/NetCoreDbg.Mcp.Stateless/DebugAdapter/LegacyRuntimeSmokeProbe.cs"},
                "reference": {"sourceSha": capture.RELEASE, "path": "src/netcoredbg_mcp/tools/runtime_smoke.py"},
                "limitation": "Public generated_plan does not expose budgets. The wrapper generates one transition; "
                              "one completed action does not distinguish a larger cap."}}
        pair.save(evidence / source, trace)
        traces[name] = [{"id": row["id"], "observed": row["observed"], "status": "PRODUCT_WORKS", "source": source}
                        for row in rows]
    pair.save(evidence / "profiles.json", {**stamp, "rows": traces["profiles"]})
    pair.save(evidence / "qualification.json", {**stamp, "ownedCleanup": True,
              "packageMembers": identity["packageMembers"], "cases": traces["criteria"],
              "coverage": {"tools": list(capture.TOOLS), "prompts": [], "resources": []}})
    for scenario, comparison in comparisons.items():
        manifest["scenarios"][scenario]["sides"]["reference"].update(
            status="HISTORICAL_REFERENCE_VERIFIED", disposition=comparison.disposition)


def verify_trace_members(evidence, rows):
    directories = {}

    def check(node):
        if not isinstance(node, dict):
            return
        if {"worker", "directory", "members"} <= node.keys():
            location = node["directory"]
            if location not in directories:
                worker = node["worker"]
                require(member(evidence, worker["member"]) == worker, "trace worker locator differs from original bytes")
                report = capture.load(evidence / worker["member"])
                folder = evidence / location
                require(folder.resolve().is_relative_to(evidence.resolve()) and not folder.is_symlink()
                        and node["members"] == report["members"] == members(folder), "trace frame or effect member digest differs")
                directories[location] = node
            require(node == directories[location], "one cell has inconsistent trace locators")
            return
        for child in node.values():
            check(child)

    streams = {}
    for row in rows:
        for side in ("actual", "reference"):
            original = row[side]
            check(original)
            if "tool" not in row["request"]:
                continue
            if side == "reference" and "retainedArchive" in original:
                continue
            directory = original["artifacts"]["directory"]
            if directory not in streams:
                streams[directory] = Connection(capture.load(evidence / directory / "frames.json"))
            where = original["call"]
            _, _, _, measured = streams[directory].take(where["id"], row["request"]["tool"], original["arguments"])
            require(where == measured, "profile frame locator does not identify its original exchange")
    require(bool(directories), "trace does not identify any original cell members")


def verify_frozen_trace_members(evidence, platform, name, rows):
    def check(scenario, original):
        pin = capture.historical_reference(platform, scenario)
        require(pin is not None, "unexpected frozen reference locator")
        _, disposition, status = FROZEN_ROUTES[scenario]
        require(original.get("disposition") == disposition and original["status"] == status
                and original["version"] == "0.23.17" and all(
                    type(original[key]) is type(pin[key]) and original[key] == pin[key]
                    for key in ("sourceSha", "runId", "attempt", "jobId", "artifactId", "member")),
                "frozen reference locator does not identify the pinned historical cell")
        name = frozen_archive_name(pin["artifactId"])
        require(original["retainedArchive"] == member(evidence, name)
                and original["retainedArchive"]["sha256"] == original["archiveSha256"] == pin["artifactSha256"],
                "frozen comparator archive locator differs")
        with ZipFile(evidence / name) as archive:
            frames = archive.read(pin["member"])
        require(hashlib.sha256(frames).hexdigest() == original["memberSha256"], "frozen comparator wire member differs")
        return frames

    if name == "criteria":
        for row in rows:
            expected = {scenario for scenario in CRITERIA[row["id"]] if capture.historical_reference(platform, scenario)}
            require(expected <= row["reference"].keys(), "criterion lacks the pinned frozen reference")
            for scenario, original in row["reference"].items():
                if scenario in expected:
                    check(scenario, original)
                else:
                    require("retainedArchive" not in original, "unexpected frozen criterion reference")
        return

    expected = profile_inputs()
    for row in rows:
        tool, key, scenario, label = expected[row["id"]]
        original = row["reference"]
        if capture.historical_reference(platform, scenario) is None:
            require("retainedArchive" not in original, "unexpected frozen profile reference")
            continue
        require(row["request"] == {"tool": tool, "profile": key, "case": scenario, "call": label}
                and original.get("call") == {"id": FROZEN_PREFLIGHT_CALLS[label]},
                "frozen profile locator does not identify its original request")
        wire = Connection(json.loads(check(scenario, original)))
        wire.take(original["call"]["id"], tool, original["arguments"])
        require(not key or key in original["arguments"], "frozen profile omitted the required argument")


def verify_wrapper_replays(evidence, identity, rows):
    for row in rows:
        for field, side in (("actual", "candidate"), ("reference", "reference")):
            for scenario in CRITERIA[row["id"]]:
                if scenario in capture.EVIDENCE_GUIDANCE_SCENARIOS:
                    original = row[field][scenario]
                    folder = evidence / original["directory"]
                    measured = replay_current_wrapper(evidence, original, folder,
                                                      capture.load(folder / "observations.json"), identity,
                                                      scenario, side)
                    require(original.get("replay") == measured,
                            f"{scenario}/{side}: wrapper trace lacks the original evidence chain")


def emit(root, stamp, archive_digest, package_digest):
    evidence = root / "evidence"
    receipt = capture.load(evidence / "qualification.json")
    identity = capture.load(evidence / "identity.json")
    require(all(receipt[key] == stamp[key] for key in IDENTITY[:-2]) and binding(receipt) == binding(identity),
            "the staged receipt is not for this job")
    require(receipt["packageMembers"] == identity["packageMembers"] and receipt["ownedCleanup"] is True,
            "the staged receipt lacks original installed bytes or cleanup")
    path = package_identity(root, identity)
    index = capture.load(evidence / "profiles.json")
    require(binding(index) == binding(receipt), "wrong profile index identity")
    for name, rows, expected in (("criteria", receipt["cases"], CRITERIA), ("profiles", index["rows"], profile_inputs())):
        source = f"traces/{name}.json"
        trace = capture.load(evidence / source)
        require(binding(trace) == binding(receipt), "wrong trace job identity")
        row_sets(trace["records"], expected)
        verify_trace_members(evidence, trace["records"])
        verify_frozen_trace_members(evidence, identity["platform"], name, trace["records"])
        if name == "criteria":
            require_criterion_cells(trace["records"], identity["platform"])
            verify_wrapper_replays(evidence, identity, trace["records"])
        require(rows == [{"id": row["id"], "observed": row["observed"], "status": "PRODUCT_WORKS", "source": source}
                         for row in trace["records"]], "index does not bind the exact trace rows")
    artifact = f"{receipt['card']}-{receipt['platform']}-{receipt['runId']}-{receipt['attempt']}"
    receipt.update(artifact=artifact, archiveSha256=digest(archive_digest.removeprefix("sha256:")),
                   packageArtifact=f"package-{artifact}", packageFile=path.name,
                   packageArchiveSha256=digest(package_digest.removeprefix("sha256:")))
    print("NATIVE_REPLACEMENT_EVIDENCE", json.dumps(receipt, separators=(",", ":")))
