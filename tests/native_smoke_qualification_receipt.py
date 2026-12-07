"""Build the formal NCD-044 receipt from the installed observations, never from a diagnostic verdict."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from pathlib import Path
from zipfile import ZipFile

from . import native_installed_pair as pair
from . import native_smoke_probe_profiles as probe
from . import native_smoke_qualification_capture as capture
from .native_expression_family import family_empty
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

    def take(self, ident, tool, arguments=None):
        require(type(ident) is int, f"{tool}: missing original numeric call ID")
        sent = [(i, msg) for i, (direction, msg) in enumerate(self.frames)
                if direction == "sent" and msg.get("id") == ident]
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


def peer_cell(evidence, identity, scenarios, scenario, side):
    cell = scenarios[scenario]["sides"][side]
    require(cell.get("workerExit") == 0 and cell.get("issues") == []
            and all(not errors for errors in cell["rowErrors"].values()), f"{scenario}/{side}: installed observation failed")
    worker_ref = member(evidence, cell["worker"])
    worker = capture.load(evidence / worker_ref["member"])
    folder = evidence / cell["evidence"]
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
    require(any(name.endswith("frames.json") for name in files), f"{scenario}/{side}: no original frames")
    return folder, original, {"worker": worker_ref, "directory": cell["evidence"], "members": files}


def probe_profile(folder, observation, label, tool):
    row = observation["rows"][capture.state.PROBE_PROFILES]
    wire = Connection(capture.load(folder / "frames.json"))
    args, body, envelope, locator = wire.take(row["calls"][label], tool)
    omitted = label.startswith("default-") or label == "plan-run-omitted"
    if tool in (probe.VALIDATE_PROBE, probe.RUN_PROBE):
        keys = {"probe"} if omitted else {"probe", "name", "phase", "budgets", "agent_mode"}
        require(args.keys() == keys, f"{label}: optional argument substitution")
        if not omitted:
            require(args["agent_mode"] is True and args["phase"] == "before" and args["budgets"] == probe.BUDGETS,
                    f"{label}: incorrect explicit probe settings")
    else:
        require(args.keys() == ({"plan"} if omitted else {"plan", "agent_mode"})
                and (omitted or args["agent_mode"] is True), "incorrect direct plan agent profile")
    marker = row["markers"][label]
    original = folder / capture.state.PROBE_PROFILES / marker["artifact"]
    require(capture.load(original) == {"run_id": marker["value"]}, f"{label}: original file value differs")
    result = None
    if tool == probe.VALIDATE_PROBE:
        require(args["probe"]["path"] == marker["path"] and marker["opened"] == []
                and label not in row["runIds"] and not capture.plans.run_id_of(body)
                and not probe.validation_error(body, args) and not probe.admission_hints_error(envelope, running=False),
                f"{label}: validate-only probe performed work or differed from the request")
    else:
        run_id = row["runIds"][label]
        require(list(row["runIds"].values()).count(run_id) == 1 and capture.plans.run_id_of(body) == run_id
                and not probe.admission_error(body, run_id, agent_mode=not omitted), f"{label}: wrong durable admission")
        _, terminal, _, result = wire.take(row["calls"][f"{label}-result"], capture.plans.RESULT, {"run_id": run_id})
        require(locator["received"] < result["sent"], f"{label}: result precedes admission")
        wrapped = tool == probe.RUN_PROBE
        if wrapped:
            require(args["probe"]["path"] == marker["path"] and body.get("run_created") is True
                    and not probe.wrapper_error(body, args), f"{label}: wrong generated wrapper")
        else:
            probe_spec, = args["plan"]["cases"][0]["transitions"][0]["probes"]
            require(probe_spec["path"] == marker["path"], f"{label}: plan points to a different marker")
        phase = args.get("phase", "after")
        effect = probe.terminal_probe(terminal, run_id, "run_probe" if wrapped else "observe-file",
                                      "probe" if wrapped else "observe", phase)
        require(effect["status"] == "PASS" and effect["kind"] == "file.json"
                and effect["name"] == (args["probe"]["name"] if wrapped else probe_spec["name"])
                and effect["resolved_path"] == marker["path"] and effect["jsonpath"] == capture.plans.EXPRESSION
                and effect["value"] == marker["value"] and terminal["cleanup"]["status"] == "PASS",
                f"{label}: terminal evidence did not observe the original file")
        if label == "default-run":
            require(not terminal.get("baseline") and not terminal["cleanup"].get("attempted"),
                    "omitted preflight or guard performed work")
    return {"call": locator, "terminal": result, "arguments": args, "effect": member(folder, original.relative_to(folder).as_posix())}


def exact_profile(folder, observation, scenario, label, tool):
    if scenario == capture.state.PROBE_PROFILES:
        return probe_profile(folder, observation, label, tool)
    if scenario == "plan-files":
        plan_wire = PlanWire(folder, "windows-x64" if os.name == "nt" else "linux-x64")
        row = plan_wire.rows[label]
        ident = row["requestId"]
    elif scenario == "debug-preflight":
        ident = observation["calls"][label]
    else:
        row = observation["rows"][scenario if scenario == capture.state.PROBE_GUARD else label]
        ident = row["calls"][label] if scenario == capture.state.PROBE_GUARD else row["runRequestId"]
    wire = Connection(capture.load(folder / "frames.json"))
    args, body, _, locator = wire.take(ident, tool)
    if scenario == "debug-preflight":
        require(args == capture.load(folder / "v2-preflight-request.json") and args.get("debug_preflight") is True
                and body.get("generated_plan", {}).get("debug_preflight") is True, "preflight request was substituted")
        proof = capture.load(folder / "v2-preflight-observations.json")
        launch, _, _, _ = wire.take(observation["calls"]["start_debug"], "start_debug")
        require(set(launch["env"]) == {"NCD042_OUTPUT_DIR", "NCD042_OUTPUT_NONCE", "NCD042_SMOKE_ORACLE"}
                and launch["env"]["NCD042_SMOKE_ORACLE"] == "1" and launch["pre_build"] is launch["stop_at_entry"] is False,
                "current preflight used different fixture inputs")
        if tool == probe.RUN_PROBE:
            run_id = capture.plans.run_id_of(body)
            require(run_id and run_id == proof["runId"], "preflight did not admit the original run")
            result_id = observation["calls"]["v2-preflight-result"]
            _, terminal, _, _ = wire.take(result_id, capture.plans.RESULT, {"run_id": run_id})
            capture.output.require_v2_preflight_result(terminal, run_id, proof["nonce"])
            _, remaining, _, _ = wire.take(observation["calls"]["v2-preflight-after-clear"], "list_breakpoints", {})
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


def frozen_preflight(path, fixture_path, identity, candidate_arguments):
    pin = capture.historical_reference("windows-x64", "debug-preflight")
    require(pin is not None and path.stat().st_size <= 2 * 1024 * 1024 and pair.sha256(path) == pin["artifactSha256"],
            "frozen preflight archive digest differs")
    prefix = "scenarios/debug-preflight/reference/"
    with ZipFile(path) as archive:
        require(len(set(archive.namelist())) == len(archive.namelist()), "ambiguous frozen preflight members")

        def read(name):
            require(archive.getinfo(name).file_size <= 4 * 1024 * 1024, "oversized frozen preflight member")
            return archive.read(name)

        original = json.loads(read("identity.json"))
        require(all(original[key] == value for key, value in pin.items() if key in ("sourceSha", "runId", "attempt"))
                and all(original[key] == identity[key] for key in ("platform", "wheelSha256", "stockAdapterSha256",
                                                                    "runnerOs", "runnerArch")),
                "frozen preflight wheel, host or adapter inputs differ")
        for name in ("NativeOutputApp.csproj", "Program.cs"):
            source = f"source/{name}"
            old, current = read(f"output-fixture/{source}"), (fixture_path / name).read_bytes()
            require(hashlib.sha256(old).hexdigest() == original["outputFixture"]["files"][source]
                    and hashlib.sha256(current).hexdigest() == identity["outputFixture"]["files"][source],
                    "preflight fixture bytes differ from their observed sources")
            if name == "Program.cs":
                # Only the diagnostic publication function is excluded. Neither preflight launch enables it.
                def exercised_source(data):
                    head, rest = data.replace(b"\r\n", b"\n").split(b"void WriteDiagnostic(bool ready, int pid)\n", 1)
                    _, tail = rest.split(b"bool Released(string phase)\n", 1)
                    return head, tail

                require(exercised_source(old) == exercised_source(current), "executed preflight fixture input changed")
            else:
                require(old == current, "preflight project inputs changed")
        frames = read(f"{prefix}frames.json")
        wire = Connection(json.loads(frames))
        starts = [msg["id"] for direction, msg in wire.frames
                  if direction == "sent" and msg.get("params", {}).get("name") == "start_debug"]
        start, = starts
        launch, _, _, _ = wire.take(start, "start_debug")
        require(set(launch["env"]) == {"NCD042_OUTPUT_DIR", "NCD042_OUTPUT_NONCE", "NCD042_SMOKE_ORACLE"}
                and launch["env"]["NCD042_SMOKE_ORACLE"] == "1" and launch["pre_build"] is launch["stop_at_entry"] is False,
                "frozen reference used a different preflight route")
        for call, tool in ((21, probe.VALIDATE_PROBE), (23, probe.RUN_PROBE)):
            _, body, _, _ = wire.take(call, tool, candidate_arguments)
            require(body["generated_plan"]["debug_preflight"] is True and body["run_created"] is (call == 23),
                    "frozen preflight did not validate then admit the same generated probe")
        run_id = body["run_id"]
        _, terminal, _, _ = wire.take(25, capture.plans.RESULT, {"run_id": run_id})
        proof = json.loads(read(f"{prefix}v2-preflight-observations.json"))
        capture.output.require_v2_preflight_result(terminal, run_id, proof["nonce"])
        _, listed, _, _ = wire.take(26, "list_breakpoints", {})
        _, _, stopped, _ = wire.take(29, "continue_execution", {})
        require(listed == {} and stopped.get("state") == "stopped" and stopped.get("reason") == "breakpoint",
                "frozen reference discrepancy no longer matches")
        return {"status": "REFERENCE_PREFIX_ONLY", "artifactId": pin["artifactId"], "archiveSha256": pin["artifactSha256"],
                "member": f"{prefix}frames.json", "memberSha256": hashlib.sha256(frames).hexdigest(),
                "requests": [21, 23, 25, 26, 29], "wholeJourney": "OPEN_UNDISPOSED_REFERENCE_RESTOP"}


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


def installed_process(identity, observation):
    entry = Path(identity["host"])
    process = observation["installedProcess"]
    cwd = Path(process["cwd"])
    require(observation["command"][0] == str(entry) and Path(process["image"]).samefile(entry)
            and observation["cwd"] == process["cwd"] and not cwd.is_relative_to(capture.install.REPO)
            and cwd.is_relative_to(entry.parent.parent / "work") and cwd.is_absolute(), "candidate bypassed the installed consumer path")
    targets = (identity["runtimeLibrary"], "NetCoreDbg.Mcp.Stateless.dll", "YamlDotNet.dll")
    mapped = {os.path.normcase(path) for path in process["mapped"]}
    require(all(os.path.normcase(str(entry.parent / name)) in mapped for name in targets), "bundled runtime, server or YAML reader not observed in the installed process")
    observed = [row for row in observation["cleanup"]["observed"] if row["role"] == "server"]
    require(len(observed) == 1 and (observed[0]["pid"], observed[0]["create_time"]) == (process["pid"], process["birth"])
            and os.path.normcase(observed[0]["executable"]) == os.path.normcase(str(entry))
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


def linux_memory(folder, observation, identity):
    from . import native_linux_owned_memory as memory
    from .native_protocol_stock_guardian import require_handoff

    require_handoff(observation["explicit"]["stdoutHandoff"], Path(identity["stockAdapter"]))
    original_targets = set()
    for directory, key in (("explicit", "explicit"), ("threshold-only", "thresholdOnly"), ("nested-oracle", "nestedOracle")):
        lifetime = observation[key]
        target = lifetime["births"]["target"]
        adapter = lifetime["births"]["adapter"]
        require(Path(adapter["image"]).samefile(identity["stockAdapter"]) and target["parent"] == adapter["pid"],
                "memory observation used a different stock adapter or target")
        original_targets.add((target["pid"], target["startTicks"]))
        cleanup, eof = lifetime["cleanup"], lifetime["eof"]
        require(cleanup["groupEmpty"] is cleanup["rendezvousAbsent"] is cleanup["unrelatedSiblingSurvived"] is True
                and set(cleanup["pidfdExit"]) == {"target", "adapter", "guardian"}
                and eof["stdout_eof"] and not eof["escalated"] and eof["exit_code"] == 0 and not eof["residual_stdout"],
                "memory target stop or natural EOF not proven")
        frames = capture.load(folder / directory / "mcp-frames.json")
        metric = lifetime["memory"]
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


def row_sets(rows, expected):
    ids = [row["id"] for row in rows]
    require(len(ids) == len(set(ids)) and set(ids) == set(expected), "missing or duplicate qualification rows")
    require(all(row["observed"].strip() and row["request"] and row["reference"] and row["actual"] for row in rows),
            "qualification row lacks a request, actual effect or comparator")


def prepare(evidence, manifest):
    identity = capture.load(evidence / "identity.json")
    platform = identity["platform"]
    stamp = binding(identity)
    require(all(manifest[key] == stamp[key] for key in IDENTITY[:-2])
            and manifest["captureMode"] == identity["captureMode"] == "qualification", "mixed hosted qualification identity")
    package_identity(evidence.parent, identity)
    scenarios = manifest["scenarios"]
    cells = {}
    errors = []
    profiles = []
    criteria = []

    def get(scenario, side):
        key = scenario, side
        if key not in cells:
            result = peer_cell(evidence, identity, scenarios, scenario, side)
            folder, observation, _ = result
            if scenario == "plan-files":
                replay_plan_files(folder, platform)
                if side == "candidate":
                    installed_process(identity, observation)
            elif scenario == "plan-file-supplement":
                replay_extra_files(folder, platform)
            elif scenario in (capture.WINDOWS_MONITOR, capture.state.named_monitor.REFUSAL_JOURNEY):
                named_monitor(folder, observation, side, scenario != capture.WINDOWS_MONITOR, identity)
            elif scenario == capture.LINUX_MEMORY:
                linux_memory(folder, observation, identity)
            elif scenario in (capture.memory.ATTACH_CASE_MEMORY, capture.memory.ATTACH_METRIC):
                capture.memory.require_observation(folder, side, platform, identity["sourceSha"], scenario,
                                                   qualification=True)
            cells[key] = result
        return cells[key]

    def record_errors(name, operation):
        try:
            return operation()
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, StopIteration) as exc:
            errors.append(f"{name}: {capture.error_text(exc)}")
            return None

    def profile_row(scenario, label, tool, key):
        sides = {}
        for side in capture.SIDES:
            if side == "reference" and platform == "windows-x64" and scenario == "debug-preflight":
                archive = Path(os.environ["NCD044_FROZEN_PREFLIGHT"])
                fixture = evidence / "output-fixture" / "source"
                candidate = sides["candidate"]
                sides[side] = frozen_preflight(archive, fixture, identity, candidate["arguments"])
                retained = evidence / "frozen-reference" / f"{sides[side]['artifactId']}.zip"
                if not retained.exists():
                    retained.parent.mkdir(exist_ok=True)
                    shutil.copyfile(archive, retained)
                sides[side]["retainedArchive"] = member(evidence, retained.relative_to(evidence).as_posix())
                require(sides[side]["retainedArchive"]["sha256"] == sides[side]["archiveSha256"],
                        "copied preflight archive bytes changed")
                manifest["frozenPreflightComparison"] = sides[side]
                continue
            folder, observation, artifacts = get(scenario, side)
            original = exact_profile(folder, observation, scenario, label, tool)
            require(not key or key in original["arguments"], "required profile argument omitted")
            sides[side] = {**original, "artifacts": artifacts}
        return sides

    for ident, (tool, key, scenario, label) in profile_inputs().items():
        sides = record_errors(ident, lambda: profile_row(scenario, label, tool, key))
        if sides:
            profiles.append({"id": ident, "observed": f"Verified original {scenario}/{label} exchange and effect",
                             "request": {"tool": tool, "profile": key, "case": scenario, "call": label},
                             "reference": sides["reference"], "actual": sides["candidate"]})
    for side in capture.SIDES:
        for label, tool in (("default-validate", probe.VALIDATE_PROBE), ("default-run", probe.RUN_PROBE),
                            ("plan-run-omitted", capture.plans.RUN)):
            record_errors(f"{side}/{label}", lambda: probe_profile(*get(capture.state.PROBE_PROFILES, side)[:2], label, tool))

    for index, (ident, required) in enumerate(CRITERIA.items()):
        actual, reference = {}, {}
        for scenario in (*required, *PLATFORM_CELLS[platform][index]):
            if scenario in capture.QUALIFICATION_CASES:
                sides = capture.QUALIFICATION_CASES[scenario][2]
            else:
                case = capture._ASSEMBLED_CASES.get(scenario)
                sides = case.sides if case else capture.SIDES
            for side in sides:
                if side == "reference" and platform == "windows-x64" and scenario == "debug-preflight":
                    errors.append(f"{ident}/{scenario}: the frozen reference whole journey lacks a disposition")
                    continue
                result = record_errors(f"{ident}/{scenario}/{side}", lambda: get(scenario, side))
                if result:
                    (actual if side == "candidate" else reference)[scenario] = result[2]
            if comparison := scenarios.get(scenario, {}).get("rowComparison"):
                if any(status not in ("MATCH", "NATIVE_VERIFIED") for status in comparison.values()):
                    errors.append(f"{ident}/{scenario}: semantic comparison did not pass")
        criteria.append({"id": ident, "observed": f"Validated the required installed {ident} journeys",
                         "request": {"requiredCells": [*required, *PLATFORM_CELLS[platform][index]]},
                         "reference": reference, "actual": actual})
    require(not errors, "qualification has open evidence cells:\n" + "\n".join(errors))
    require(not manifest["failures"], "one or more captured observer failures remain undisposed")
    row_sets(profiles, profile_inputs())
    row_sets(criteria, CRITERIA)
    traces = {}
    for name, rows in (("profiles", profiles), ("criteria", criteria)):
        source = f"traces/{name}.json"
        pair.save(evidence / source, {**stamp, "records": rows})
        traces[name] = [{"id": row["id"], "observed": row["observed"], "status": "PRODUCT_WORKS", "source": source}
                        for row in rows]
    pair.save(evidence / "profiles.json", {**stamp, "rows": traces["profiles"]})
    pair.save(evidence / "qualification.json", {**stamp, "ownedCleanup": True,
              "packageMembers": identity["packageMembers"], "cases": traces["criteria"],
              "coverage": {"tools": list(capture.TOOLS), "prompts": [], "resources": []}})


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
        require(rows == [{"id": row["id"], "observed": row["observed"], "status": "PRODUCT_WORKS", "source": source}
                         for row in trace["records"]], "index does not bind the exact trace rows")
    artifact = f"{receipt['card']}-{receipt['platform']}-{receipt['runId']}-{receipt['attempt']}"
    receipt.update(artifact=artifact, archiveSha256=digest(archive_digest.removeprefix("sha256:")),
                   packageArtifact=f"package-{artifact}", packageFile=path.name,
                   packageArchiveSha256=digest(package_digest.removeprefix("sha256:")))
    print("NATIVE_REPLACEMENT_EVIDENCE", json.dumps(receipt, separators=(",", ":")))
