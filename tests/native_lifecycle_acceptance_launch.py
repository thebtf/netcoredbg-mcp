"""Replay installed launch evidence from MCP frames and independent archived witnesses."""

from __future__ import annotations

import json
import re
from pathlib import Path

from . import native_lifecycle_launch as launch
from . import native_lifecycle_launch_options as options
from . import native_lifecycle_observations as observe
from . import native_lifecycle_shim_alternate as alternate
from .native_debugger_platforms import darwin_adjacent_shim, replay_platform, shim_name, shim_source
from .native_lifecycle_acceptance_ownership import _Capture, _cold, _lifetime

require = launch.require
PROFILE_ENV = dict(zip(launch.FACT_ENVIRONMENT,
                       (launch.PROFILE_VALUE_A, launch.TOOL_VALUE_B, launch.TOOL_VALUE_C)))


def _args(call):
    return call[1]["params"]["arguments"]


def _id(call):
    return call[1]["id"]


def _inside(c, tool, first, last):
    return [call for call in c.tools(tool) if first[0] < call[0] < last[0]]


def _only(c, tool, first, last):
    calls = _inside(c, tool, first, last)
    require(len(calls) == 1, f"Expected one {tool} exchange within the launch boundary")
    return calls[0]


def _raw_state(c, first, last, expected):
    reads = _inside(c, "get_debug_state", first, last)
    require(bool(reads) and c.success(reads[-1], {}) == expected, "Missing matching wire state in launch boundary")
    return expected


def _digest(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None and int(value, 16) != 0


def _artifact(c, row, program):
    require(c.path_type(row["path"]) == program and _digest(row["sha256"]) and
            type(row["modifiedNs"]) is int and row["modifiedNs"] > 0 and
            type(row["size"]) is int and row["size"] > 0, "Invalid independent assembly artifact witness")
    return row["sha256"]


def _healthy_reply(c, call, operands, *, launch_generation=None):
    body = c.success(call, operands, launch_generation=launch_generation)
    require(launch.data_of(body).get("success") is True, "Launch, restart or stop reply did not report success")
    return body


def _facts(c, first, last, line, program, cwd, argv, environment, generation, target, started=None):
    calls = _inside(c, "get_output", first, last)
    require(all(_args(call) in ({}, {"clear": False}) for call in calls), "Fixture output read changed the output buffer")
    output = [launch.output_text(c.success(call)) for call in calls]
    require(line.startswith(launch.FACTS_PREFIX) and any(line in text.splitlines() for text in output),
            "The independent fixture facts did not appear in the original MCP output")
    facts = json.loads(line[len(launch.FACTS_PREFIX):])
    require(isinstance(facts, dict) and set(facts) - {"inheritedEnvironmentAbsent"} ==
            {"generation", "pid", "startedUnixMs", "cwd", "argv", "env"} and
            ("inheritedEnvironmentAbsent" not in facts or type(facts["inheritedEnvironmentAbsent"]) is bool),
            "The fixture output reported unexpected facts fields")
    pid, birth = target
    stamp = facts["startedUnixMs"]
    require(type(stamp) is int and stamp > 0 and (started is None or stamp == started) and
            type(facts["pid"]) is int and facts["pid"] == pid and
            abs(stamp - birth * 1000) <= launch.BIRTH_TOLERANCE_MS and facts["generation"] == generation and
            c.path_type(facts["cwd"]) == cwd and [c.path_type(facts["argv"][0]), *facts["argv"][1:]] == [program, *argv] and
            set(facts["env"]) == set(launch.FACT_ENVIRONMENT) and launch.fact_environment(facts) == environment,
            "The fixture output did not reconstruct the exact PID, birth, cwd, argv and environment")
    return facts


def _process(c, sample, target, program, cwd, argv, *, full):
    row = c.process(target)
    c.ancestry(row)
    require(_lifetime(sample) == _lifetime(row) == target and row["role"] == "fixture" and
            c.path_type(sample["cwd"]) == cwd and c.path_type(sample["image"]) == c.path_type(row["image"]) and
            sample["arguments"] == row["arguments"], "The independent OS sample did not identify the original fixture")
    arguments = sample["arguments"]
    require(len(arguments) == 2 + len(argv) and c.path_type(arguments[1]) == program and arguments[2:] == argv,
            "OS argv or staged program does not match the requested fixture")
    if full:
        require({k: sample[k] for k in row} == row, "Retained fixture ancestry differs from the process inventory")
    return row


def _launch_lifetime(c, start, end, record, entry, resumed, program, cwd, reply, *, restart=False, removal=None):
    target = _lifetime(record)
    pid, _ = target
    argv = list(launch.ARGUMENTS)
    require(record["environment"] == PROFILE_ENV and c.path_type(record["program"]) == program and
            c.path_type(record["cwd"]) == cwd and c.path_type(record["argv"][0]) == program and record["argv"][1:] == argv,
            "Recorded launch settings do not match the staged profile and explicit overrides")
    row = _process(c, record["osProcess"], target, program, cwd, argv, full=True)
    require(_lifetime(entry) == target and entry["arguments"] == row["arguments"] and entry["image"] == row["image"],
            "The entry stop was not the independently retained lifetime")
    resume = _only(c, observe.CONTINUE, start, end)
    states = _inside(c, observe.STATE, start, resume)
    require(bool(states) and observe.require_entry_stop(observe.stopped_state(c.success(states[-1], {})),
                                                  pid, program) == entry["state"],
            "Entry stop is not on the wire before resume")
    require(not any(record["factsLine"] in launch.output_text(c.success(call)).splitlines()
                    for call in _inside(c, "get_output", start, resume)), "Fixture output preceded the entry stop")
    states = _inside(c, observe.STATE, resume, end)
    call = observe.require_resume(observe.resume_outcome(c.success(resume, observe.request_continue())))
    running_exchange, running_state = launch.need(next(
        ((exchange, state) for exchange in states
         if (state := observe.stopped_state(c.success(exchange, {})))["state"] == "running"), None),
        "Resume never reached a running state",
    )
    require(resumed == {"pid": pid, "call": call, "state": observe.require_resumed_lifetime(
        running_state, pid, program)}, "Resume did not run the exact entry lifetime")
    require(record["state"] == "running" and bool(states) and observe.require_resumed_lifetime(
        observe.stopped_state(c.success(states[-1], {})), pid, program) == resumed["state"],
        "Running-state read lost the retained lifetime")
    require(not _inside(c, "get_output", resume, running_exchange),
            "The observer read fixture output before confirming resumed execution")
    facts = _facts(c, running_exchange, states[-1], record["factsLine"], program, cwd, argv, PROFILE_ENV,
                   record["generation"], target, record["startedUnixMs"])
    require(facts["argv"] == record["argv"], "Archived argv does not match fixture output")
    if removal is not None:
        require(facts.get("inheritedEnvironmentAbsent") is True,
                "Fixture output does not prove the inherited variable was absent")
    metadata = launch.launch_metadata(reply)
    require(not launch.redaction_problems(reply, metadata, facts["env"], fixture_environment=removal) and
            record["generation"] not in json.dumps(reply), "Launch reply leaked or misreported profile variables")
    collected = {"available": False, "reason": "this peer returns no launch metadata on a restart reply"}
    if metadata is not None:
        collected = {"available": True, "names": launch.metadata_names(metadata), "count": launch.metadata_count(metadata),
                     "source": metadata.get("source"), "profile": metadata.get("profile")}
    require((restart or metadata is not None) and record["metadata"] == collected, "Launch profile metadata differs from wire")
    if metadata is not None:
        require(metadata["source"] == "project-launch-profile" and metadata["profile"] == launch.PROFILE_NAME,
                "Launch did not resolve the intended project-local profile")
    return target


def _parent_adapter(c, record, adapter, *, alternate_selection=False):
    original = c.process(adapter)
    sample = {k: v for k, v in adapter.items() if not (alternate_selection and k == "sha256")}
    expected_role = {"adapter", "descendant"} if alternate_selection else {"adapter"}
    require(sample == {**original, "role": "adapter"} and original["role"] in expected_role and
            _lifetime(original) == _lifetime(record["osProcess"]["parent"]),
            "The loaded module was not sampled from the fixture's original parent adapter")
    c.ancestry(original)
    return c.path_type(original["image"])


def _stock(c, identity, record, start, debugger):
    shim = c.stages["shimSelection"]
    target = dict(zip(("pid", "birth"), _lifetime(record)))
    platform = identity["platform"]
    windows = platform == "windows-x64"
    image = _parent_adapter(c, record, shim["adapter"])
    path = image.with_name(shim_name(platform))
    if platform.startswith("macos-"):
        darwin_adjacent_shim(shim["loader"], _lifetime(shim["adapter"]), platform)
    baseline, module = shim["stock"], shim["module"]
    require(image == debugger and image.name == identity["stockAdapter"] and image.is_absolute() and
            shim["startRequestId"] == _id(start) and shim["target"] == target and
            shim["source"] == shim_source(platform) and
            shim["selection"] == "stock-adjacent" and shim["alternateSelection"] == "not-exercised" and
            shim["nativePrivateStagingPlatformApplicable"] is windows and
            baseline == shim["stockAfterStops"] and baseline["adapterSha256"] == identity["stockAdapterSha256"] and
            c.path_type(baseline["path"]) == c.path_type(module["path"]) == path and
            _digest(baseline["sha256"]) and baseline["sha256"] == module["sha256"],
            "Stock shim witness does not bind the real loaded adjacent module and original stock adapter")
    return shim


def _heartbeat(before, after, facts_line):
    heartbeat = observe.require_heartbeat(before, after)
    require(facts_line in before.splitlines() and after.startswith(before) and
            re.fullmatch(re.escape(observe.HEARTBEAT_PREFIX) + r"[1-9][0-9]*", heartbeat["sample"] or "") is not None,
            "The activity output did not extend the original fixture stream")
    return heartbeat


def _running_observations(c, calls, program, project, record_lifetime):
    pid = record_lifetime["pid"]
    good, wrong, before, activity, after = calls
    source = project / launch.PROJECT_SOURCE
    expected = observe.request_freshness(process_id=pid, workspace=project, sources=[source],
                                         modules=[program], artifacts=[program], require_active=True)
    fresh = observe.freshness(c.success(good, expected))
    bad = observe.freshness(c.success(wrong, {**expected, "expected_process_name": observe.MISMATCH_LABEL}))
    record = c.stages["observations"]
    require(record["pid"] == pid and record["freshness"] == observe.require_matching_freshness(fresh, pid, program, source=source) and
            record["mismatchedFreshness"] == observe.require_mismatched_freshness(bad, pid, observe.MISMATCH_LABEL) and
            fresh["process"]["expected_process_id"] == bad["process"]["expected_process_id"] == pid and
            fresh["process"]["process_name"] == bad["process"]["process_name"] and
            all(c.path_type(row["workspace"][key]) == project for row in (fresh, bad)
                for key in ("expected", "session_project_path")) and
            all([c.path_type(path) for path in row["modules"]["expected"]] == [program] for row in (fresh, bad)),
            "Freshness did not establish the expected process, workspace, module and artifact")
    window = observe.activity(c.success(activity, observe.request_activity()))
    require(record["activity"] == observe.require_activity(window, pid, observe.ACTIVITY_WINDOW_MS),
            "Recorded activity differs from the measured running window")
    previous, current = (launch.output_text(c.success(call, {"clear": False})) for call in (before, after))
    heartbeat = _heartbeat(previous, current, record_lifetime["factsLine"])
    require(record["heartbeat"] == heartbeat, "New output was not observed across the activity interval")
    return record


def _stop(c, start, end, row, generation):
    body = _healthy_reply(c, start, {})
    observe.require_not_live(_raw_state(c, start, end, row["idleState"]))
    require(launch.state_event(body) == "idle" and row["generation"] == generation and
            row["state"] == "idle" and row["liveFixtures"] == 0 and
            row["kind"] == (body.get("kind") or "stop_debug_success") and
            all(c.process(identity)["role"] != "fixture" for identity in c.remaining_identities(row["remainingOwned"])),
            "Terminal stop did not reach idle without a retained fixture")


def _archived_stock(identity):
    return (identity.get("runId"), identity.get("attempt"), identity.get("sourceSha")) == (
        47572948015, 1, "b3655eda9f22388ef65b4eca55e91fc92137c622",
    )


def _full(c, identity):
    stages = c.stages
    obs = c.read_json("observation.json")
    require(all(obs.get(key) == value for key, value in stages.items()), "Full stages disagree across original captures")
    provenance = obs["provenance"]
    debugger = c.path_type(provenance["debugger"])
    program = c.path_type(provenance["program"])
    project = program.parents[3]
    cwd = project / "launch cwd"
    require(program == project / "bin" / launch.BUILD_CONFIGURATION / launch.BUILD_TARGET / identity["fixtureAssembly"] and
            provenance["peerPid"] == c.anchor[0] and c.path_type(provenance["entry"]) == c.path_type(c.record["entry"]) and
            provenance["entrySha256"] == c.record["entrySha256"] and provenance["sha"] == identity["sourceSha"] and
            provenance["debuggerSha256"] == identity["stockAdapterSha256"], "Full capture used a different install or project")
    initial, = stages["launches"]
    kept, rebuilt = stages["restarts"]
    require(_artifact(c, stages["artifactBeforeLaunch"], program) == identity["fixtureAssemblySha256"],
            "Initial target did not start with the build supplied by this install")
    names = ["start_debug", "start_debug", observe.INSPECT, "start_debug", observe.CONTINUE,
             observe.FRESHNESS, observe.FRESHNESS, "get_output", observe.ACTIVITY, "get_output",
             "get_build_diagnostics", "restart_debug", observe.CONTINUE, "get_build_diagnostics",
             "get_build_diagnostics", "restart_debug", observe.CONTINUE, "get_build_diagnostics",
             "stop_debug", observe.FRESHNESS, observe.ACTIVITY, "start_debug", "get_build_diagnostics"]
    # The observer polls state/output while waiting, but the mutation and diagnostic order is fixed.
    activity = c.tools(observe.ACTIVITY)[0]
    neighbors = [call for call in c.calls if call[0] != activity[0]]
    bracket_before = max(call[0] for call in neighbors if call[0] < activity[0])
    bracket_after = min(call[0] for call in neighbors if call[0] > activity[0])
    route = [call for call in c.calls if call[1]["params"]["name"] not in ("get_output", observe.STATE) or
             call[0] in (bracket_before, bracket_after)]
    require([call[1]["params"]["name"] for call in route] == names and
            all(c.replies[_id(a)][0] < b[0] for a, b in zip(c.calls, c.calls[1:])), "Full wire order or reply chronology differs")
    unknown, corrupt, inspection, start, _, good, bad, before_out, window, after_out, before_keep, keep, _, after_keep, \
        before_build, build, _, after_build, stop, inactive_fresh, inactive_activity, failed, failed_build = route
    _cold(c)
    require(c.calls[0][0] < unknown[0] and all(c.process(row) == row for row in c.stage["processes"]),
            "Cold process inventory does not belong to the installed peer")
    missing, broken = stages["refusals"]
    for call, limit, row, case, profile, generation in (
        (unknown, corrupt, missing, "unknown-profile", launch.MISSING_PROFILE, "refused-unknown-profile"),
        (corrupt, inspection, broken, "corrupt-profile", launch.PROFILE_NAME, "refused-corrupt"),
    ):
        expected = {**launch.launch_request(program, cwd, generation), "launch_profile": profile}
        refusal = launch.refusal_of(*c.exchange(call, expected))
        expected_refusal = ("START_DEBUG_LAUNCH_PROFILE_INVALID" if c.native else
                            f"Launch profile '{profile}' not found" if case == "unknown-profile" else
                            "Invalid launch profile JSON: Expecting property name enclosed in double quotes")
        require(refusal == row["refusal"] == expected_refusal and row["case"] == case and
                row["fixtureStartObserved"] is False, "Invalid launch profile did not produce its original refusal")
        observe.require_not_live(_raw_state(c, call, limit, row["stateAfter"]))
    body = c.success(inspection, observe.request_inspection(program))
    require(launch.state_event(body) == "idle" and observe.require_inspection(
        observe.inspection(body), program, mutates_shared=not c.native) == stages["inspection"],
        "Compatibility inspection did not describe the idle staged target")
    generation = initial["generation"]
    require(re.fullmatch(r"[0-9a-f]{12}-g1", generation) is not None and initial["label"] == generation,
            "Initial launch fixture generation is malformed")
    console_stealth = True if identity["platform"] != "windows-x64" and not _archived_stock(identity) else None
    peer_sample = stages.get("peerEnvironmentBeforeLaunch")
    removal = None
    if peer_sample is not None or not _archived_stock(identity):
        require(isinstance(peer_sample, dict) and set(peer_sample) == {
                    "peer", "name", "requestId", "expectedValuePresent"} and
                _lifetime(peer_sample["peer"]) == c.anchor and peer_sample["name"] == launch.INHERITED_ENV_NAME and
                type(peer_sample["requestId"]) is int and peer_sample["requestId"] == _id(start) and
                peer_sample["expectedValuePresent"] is True,
                "Missing or invalid peer environment sample before the full launch")
        removal = launch.INHERITED_ENV_REMOVAL
    operands = launch.launch_request(program, cwd, generation, project, True, stealth_mode=console_stealth,
                                     fixture_environment=removal)
    _launch_lifetime(c, start, good, initial, stages["entry"], stages["resume"], program, cwd,
                     _healthy_reply(c, start, operands), removal=removal)
    running = _running_observations(c, (good, bad, before_out, window, after_out), program, project, initial)
    previous = initial
    previous_artifact = stages["artifactBeforeLaunch"]
    project_file = project / launch.PROJECT_FILE
    for rebuild, row, before, call, after in ((False, kept, before_keep, keep, after_keep),
                                               (True, rebuilt, before_build, build, after_build)):
        label = generation + ("-built" if rebuild else "-kept")
        attempt = stages["restartEntries"][label]
        require(row["label"] == label and row["rebuild"] is rebuild and row["generation"] == generation and
                (row["replacedPid"], row["replacedBirth"]) == _lifetime(previous) and
                row["birth"] > previous["birth"] and row["startedUnixMs"] > previous["startedUnixMs"],
                "Restart did not replace the prior fixture lifetime with the saved settings")
        if (witness := row.get("replacedExit")) is not None:
            next_call = next(item for item in c.calls if item[0] > call[0])
            require(next_call[1]["params"]["name"] == observe.STATE and
                    _lifetime(witness) == _lifetime(previous) and witness["exited"] is True and
                    type(witness["beforeRequestId"]) is int and witness["beforeRequestId"] == _id(next_call) and
                    c.replies[_id(call)][0] < next_call[0],
                    "Restart did not prove the original lifetime exited before observing its replacement")
        _launch_lifetime(c, call, after, row, attempt["entry"], attempt["resume"], program, cwd,
                         _healthy_reply(c, call, launch.restart_request(rebuild), launch_generation=generation),
                         restart=True, removal=removal)
        diagnostics_before, diagnostics_after = (launch.build_report(c.success(exchange, {})) for exchange in (before, after))
        require(row["build"] == {"before": diagnostics_before, "after": diagnostics_after} and
                diagnostics_before["available"] is False and row["artifact"]["before"] == previous_artifact,
                "Restart diagnostics or initial artifact did not bind to the original build")
        artifact = row["artifact"]["after"]
        digest = _artifact(c, artifact, program)
        if rebuild:
            require(diagnostics_after["available"] is True and diagnostics_after["success"] is True and
                    diagnostics_after["command"] == "build" and diagnostics_after["configuration"] == launch.BUILD_CONFIGURATION and
                    c.path_type(diagnostics_after["projectPath"]) == project_file and
                    type(diagnostics_after["exitCode"]) is int and diagnostics_after["exitCode"] == 0 and
                    digest != previous_artifact["sha256"], "Rebuilding restart did not successfully replace the staged assembly")
        else:
            require(diagnostics_after["available"] is False and artifact == previous_artifact,
                    "No-rebuild restart reported a build or changed the assembly")
        previous_artifact, previous = artifact, row
    require(set(stages["restartEntries"]) == {kept["label"], rebuilt["label"]} and
            {_lifetime(row) for row in c.processes if row["role"] == "fixture"} ==
            {_lifetime(row) for row in (initial, kept, rebuilt)},
            "Process inventory has an unexpected or missing fixture lifetime")
    stock = _stock(c, identity, initial, start, debugger)
    for row in (kept, rebuilt):
        adapter = c.process(row["osProcess"]["parent"])
        require(_parent_adapter(c, row, adapter) == debugger, "Restart used a foreign adapter image")
    terminal = stages["terminalStop"]
    require(terminal["target"] == rebuilt["osProcess"] and len(terminal["adaptersBefore"]) == 1 and
            _parent_adapter(c, rebuilt, terminal["adaptersBefore"][0]) == debugger and
            c.anchor in {_lifetime(row) for row in terminal["remainingBeforeEof"]} and
            all(c.process(row)["role"] == row["role"] and row["role"] not in ("adapter", "fixture")
                for row in terminal["remainingBeforeEof"]),
            "Terminal stop did not retire the final owned target and adapter before EOF")
    stopped, = stages["stops"]
    # Two idle reads are emitted: one to settle the stop and one before inactive probes.
    reads = _inside(c, observe.STATE, stop, inactive_fresh)
    require(len(reads) >= 2, "Expected independent idle reads after terminal stop")
    _stop(c, stop, reads[-1], stopped, rebuilt["label"])
    state = observe.require_not_live(c.success(reads[-1], {}))
    fresh_reply = c.exchange(inactive_fresh, observe.request_freshness(require_active=True))
    refused = launch.refusal_of(*fresh_reply)
    fresh = {"refused": refused} if refused is not None else observe.require_stopped_freshness(observe.freshness(fresh_reply[1]))
    is_error, body = c.exchange(inactive_activity, observe.request_activity())
    refusal = launch.refusal_of(is_error, body)
    require(refusal is not None and stages["stopped"] == {"state": state, "freshness": fresh,
            "activity": observe.require_stopped_activity(refusal, launch.state_event(body))},
            "Inactive freshness/activity did not agree with the stopped session")
    failure = stages["failedStartup"]
    failed_args = {**launch.launch_request(program, cwd, generation.removesuffix("-g1") + "-failed-prebuild", project),
                   "pre_build": True}
    reply = c.exchange(failed, failed_args, failure["reply"])
    report = launch.build_report(c.success(failed_build, {}))
    launch.require_failed_startup(reply, report, project_file, failure["remainingDebuggerProcesses"])
    idle = c.calls[-1]
    require(failed_build[0] < idle[0] and idle[1]["params"]["name"] == observe.STATE and
            report == failure["build"] and reply[0] is failure["isError"] and launch.state_event(reply[1]) == "idle" and
            _digest(failure["projectSha256"]) and
            failure["projectSha256"] != identity["fixtureSources"][launch.PROJECT_FILE] and
            failure["artifactBefore"] == failure["artifactAfter"] == previous_artifact and
            previous_artifact["sha256"] == provenance["programSha256"], "Failed prebuild changed the assembly or lacked its original results")
    observe.require_not_live(c.success(idle, {}, failure["stateAfter"]))
    return c.trace(c.calls, launches=[initial, kept, rebuilt], stockShim=stock, running=running,
                   terminalStop=terminal, failedStartup=failure, consoleStealth=console_stealth,
                   inheritedEnvironmentRemoval=peer_sample)


def _launch_options(c, identity, full):
    stage = c.stage
    start, = c.tools("start_debug")
    stop, = c.tools("stop_debug")
    diagnostics, = c.tools("get_build_diagnostics")
    fresh, = c.tools(observe.FRESHNESS)
    require(c.calls[0] == start and start[0] < diagnostics[0] < fresh[0] < stop[0] and
            all(c.replies[_id(a)][0] < b[0] for a, b in zip(c.calls, c.calls[1:])) and
            all(call[1]["params"]["name"] in {"start_debug", "stop_debug", "get_build_diagnostics",
                                             "get_output", observe.STATE, observe.FRESHNESS, observe.ACTIVITY}
                for call in c.calls), "Launch-options wire crossed or skipped a required boundary")
    require(stage["requests"] == [{"id": _id(call), "tool": call[1]["params"]["name"]} for call in c.calls],
            "Launch-options requests differ from the original wire")
    program = c.path_type(stage["artifactBeforeLaunch"]["path"])
    cwd = program.parent
    project = program.parents[3]
    project_file = project / launch.PROJECT_FILE
    require(program.is_absolute() and program == project / "bin" / options.CONFIGURATION / launch.BUILD_TARGET /
            identity["fixtureAssembly"] and stage["artifactBeforeLaunch"] == {"path": str(program), "exists": False},
            "Release assembly was not absent at the original launch boundary")
    generation = stage["start"]["generation"]
    require(stage["start"]["requestId"] == _id(start) and
            re.fullmatch(r"launch-options-[0-9a-f]{32}", generation) is not None,
            "Launch-options generation or request identity differs")
    _healthy_reply(c, start, {"program": str(program), "cwd": None, "args": None, "env": None,
                              "launch_profile": None, "build_project": str(project_file),
                              "build_configuration": options.CONFIGURATION, "stealth_mode": False})
    build = launch.build_report(c.success(diagnostics, {}))
    require(stage["build"] == build and build["available"] is True and build["success"] is True and
            type(build["exitCode"]) is int and build["exitCode"] == 0 and build["command"] == "build" and
            build["configuration"] == options.CONFIGURATION and c.path_type(build["projectPath"]) == project_file and
            _artifact(c, stage["assembly"], program) != identity["fixtureAssemblySha256"],
            "Default pre_build did not report a successful Release build of the selected project")
    target = _lifetime(stage["osProcess"])
    pid, birth = target
    fixture = _process(c, stage["osProcess"], target, program, cwd, [], full=False)
    require({_lifetime(row) for row in c.processes if row["role"] == "fixture"} == {target},
            "Launch options did not produce exactly one fixture lifetime")
    image = _parent_adapter(c, {"osProcess": fixture}, c.process(fixture["parent"]))
    require(image == c.path_type(full["stockShim"]["adapter"]["image"]),
            "Launch options did not use the same stock adapter image")
    environment = dict(zip(launch.FACT_ENVIRONMENT, (launch.PROFILE_VALUE_A, None, launch.PROFILE_VALUE_C)))
    facts = _facts(c, diagnostics, fresh, stage["factsLine"], program, cwd, [], environment, generation, target)
    require(facts == stage["facts"], "Default profile facts differ from the original MCP output")
    before_state = _inside(c, observe.STATE, diagnostics, fresh)
    require(bool(before_state) and options.require_running_state(c.success(before_state[-1], {}), pid) == stage["state"],
            "Default stop_at_entry did not let the original target run")
    freshness = stage["freshness"]
    result = options.require_nullable_freshness(c.success(fresh, options.NULLABLE_FRESHNESS), pid)
    require(result == freshness["result"] and freshness["osProcessAfter"] == stage["osProcess"],
            "Nullable freshness retained unexpected operands or changed the original lifetime")
    invalid_low, invalid_high, shortest, default, longest = c.tools(observe.ACTIVITY)
    require(fresh[0] < invalid_low[0] < invalid_high[0] < shortest[0] < default[0] < longest[0] < stop[0],
            "Launch-options activity request order differs")
    for first, last, witness in ((fresh, invalid_low, freshness["stateAfter"]),
                                  (invalid_high, shortest, stage["activity"]["stateAfterRefusals"])):
        state = _only(c, observe.STATE, first, last)
        require(options.require_running_state(c.success(state, {}), pid) == witness == stage["state"],
                "A read or argument refusal changed launch-options execution state")
    for invalid, call in ((0, invalid_low), (30001, invalid_high)):
        require(options.require_window_refusal(*c.exchange(call, {"window_ms": invalid})) == stage["activity"][str(invalid)],
                "Window bounds refusal is missing from the original wire")
    activity = dict(stage["activity"])
    for key, ms, call, args in (("1", 1, shortest, {"window_ms": 1}), ("default", 1000, default, {}),
                                ("30000", 30000, longest, {"window_ms": 30000})):
        sample = stage["activity"][key]
        window = observe.activity(c.success(call, args))
        allow_coarse = not c.native and identity["platform"] == alternate.PLATFORM
        historical_timing = (identity.get("runId"), identity.get("attempt"), identity.get("sourceSha")) == (
            47584377323, 1, "45fd0ce27fe8eca71b1ea6cc35a1caf9f5c9ba66")
        historical_without_client_time = (not c.native and "clientElapsedMs" not in sample and (
            identity.get("runId"), identity.get("attempt"), identity.get("sourceSha"),
            identity.get("journey"), identity["platform"],
        ) == (47576747899, 1, "3e12ecfbafb25196586247c2d24012b7ce8c87db", launch.LAUNCH_OPTIONS, "linux-x64"))
        timing = options.require_running_window(window, pid, ms, allow_coarse_clock=allow_coarse,
                                                client_elapsed_ms=sample.get("clientElapsedMs"),
                                                historical_without_client_time=historical_without_client_time)
        expected_timing = {"timer-short-unproven": "monotonic-window",
                           "client-time-unavailable-unproven": "monotonic-window",
                           "coarse-released-clock-unproven": (
                               "monotonic-window" if window["elapsedMs"] > 0 else "coarse-released-clock"
                           )}
        require(sample.get("timing", "monotonic-window") == (expected_timing.get(timing, timing)
                if historical_timing or historical_without_client_time else timing),
                "Activity timing witness does not match the measured window")
        activity[key] = {**sample, "timing": timing}
        require(sample["window"] == window and sample["osProcessAfter"] == stage["osProcess"],
                "Activity window or retained process differs from the original sample")
        if ms > 1:
            index = c.calls.index(call)
            before, after = c.calls[index - 1], c.calls[index + 1]
            require(before[1]["params"]["name"] == after[1]["params"]["name"] == "get_output",
                    "Long activity window lacked bracketing output reads")
            previous, current = (launch.output_text(c.success(item, {"clear": False})) for item in (before, after))
            heartbeat = options.require_activity_output(
                window, pid, ms, previous, current, stage["factsLine"],
            )
            require(heartbeat == sample["heartbeat"],
                    "Long activity window did not independently observe new output")
    terminal = stage["stop"]
    require(terminal["requestId"] == _id(stop) and _lifetime(terminal) == (pid, birth),
            "Launch-options stop refers to a different fixture lifetime")
    _stop(c, stop, (len(c.frames), {}), terminal, generation)
    return c.trace(c.calls, launchOptions={**stage, "activity": activity})


def _alternate_loader(c, identity, launched, start):
    selection = c.stages["shimSelection"]
    adapter, target = selection["adapter"], selection["target"]
    image = _parent_adapter(c, launched, adapter, alternate_selection=True)
    module, stock, other = (selection[key] for key in ("module", "stock", "alternate"))
    pin = identity["alternateShim"]
    archive, archive_digest, _ = alternate.pair.STOCK[alternate.PLATFORM]
    shim = module["sha256"]
    require(selection["startRequestId"] == _id(start) and _lifetime(target) == _lifetime(launched) and
            selection["source"] == "windows-toolhelp-modules" and image.is_absolute() and
            image.name == identity["stockAdapter"] and image.parent.name == "netcoredbg" and
            adapter["sha256"] == stock["adapterSha256"] == identity["stockAdapterSha256"] and
            c.path_type(module["path"]) == image.with_name("dbgshim.dll") and
            _digest(shim) and shim == other["memberSha256"] == pin["memberSha256"] and
            stock["archive"] == archive and stock["release"] == identity["stockRelease"] == alternate.pair.STOCK_RELEASE and
            stock["archiveSha256"] == pin["stockArchiveSha256"] == archive_digest and _digest(pin["packageSha256"]) and
            _digest(stock["adjacentShimSha256"]) and stock["adjacentShimSha256"] != shim and
            (other["catalog"], other["package"], other["version"], other["packageSha512"], other["member"]) ==
            (alternate.CATALOG, alternate.PACKAGE, alternate.VERSION, alternate.PACKAGE_SHA512, alternate.MEMBER),
            "Alternate loader did not observe the pinned Microsoft member inside the original stock adapter")
    candidate_stage = image.parent.parent
    managed = candidate_stage.parent
    cache = c.path_type(other["cachePath"])
    require(cache.is_absolute() and cache == managed / "dbgshim" / alternate.VERSION / "dbgshim.dll" and
            managed.name == ".netcoredbg-mcp", "Alternate shim cache was not inside the private managed tree")
    if c.native:
        manifest = selection["privateManifest"]
        require(selection["selection"] == "native-private-stage" and c.path_type(selection["stage"]) == candidate_stage and
                re.fullmatch(re.escape(alternate.STAGE_PREFIX) + r"[0-9a-f]{32}", candidate_stage.name) is not None and
                manifest["origin"] == "test-fixture-derived-from-verified-samsung-zip" and _digest(manifest["sha256"]),
                "Native did not load the alternate shim from its private manifest-bound stage")
    else:
        require(selection["selection"] == "reference-disposable-adjacent" and selection["stage"] is None and
                selection["privateManifest"] is None and candidate_stage.name == "reference-adapter",
                "Released adapter did not load the alternate shim from its disposable adjacent tree")
    program = c.path_type(launched["program"])
    config, runtime = selection["runtimeConfig"], selection["runtimeModule"]
    runtime_path = c.path_type(runtime["path"])
    require(c.path_type(config["path"]) == program.with_suffix(".runtimeconfig.json") and _digest(config["sha256"]) and
            runtime_path.is_absolute() and runtime_path.name.casefold() == "coreclr.dll" and
            runtime_path.parent.parent.name.casefold() == "microsoft.netcore.app" and
            re.fullmatch(r"8\.[0-9]+\.[0-9]+", config["requestedVersion"]) is not None and
            re.fullmatch(r"8\.[0-9]+\.[0-9]+", runtime["version"]) is not None and runtime["version"] == runtime_path.parent.name,
            "Alternate shim did not reach a real same-target .NET 8 runtime")
    return selection


def _alternate(c, identity, full):
    launched, = c.stages["launches"]
    stopped, = c.stages["stops"]
    start, resume, stop = c.sequence(["start_debug", observe.CONTINUE, "stop_debug"], ignored=(observe.STATE, "get_output"))
    require(c.calls[0][1]["params"]["name"] == observe.STATE and c.calls[0][0] < start[0],
            "Alternate scope did not start from a cold wire state")
    observe.require_not_live(c.success(c.calls[0], {}))
    program = c.path_type(launched["program"])
    cwd = program.parents[3]
    generation = launched["generation"]
    require(program == cwd / "bin" / launch.BUILD_CONFIGURATION / launch.BUILD_TARGET / identity["fixtureAssembly"] and
            generation.endswith("-alternate") and launched["label"] == generation and start[0] < resume[0] < stop[0],
            "Alternate request did not name the admitted stock-launch fixture")
    target = _launch_lifetime(c, start, stop, launched, c.stages["entry"], c.stages["resume"], program, cwd,
                              _healthy_reply(c, start, launch.launch_request(program, cwd, generation, stop_at_entry=True)))
    selection = _alternate_loader(c, identity, launched, start)
    _stop(c, stop, (len(c.frames), {}), stopped, generation)
    require({"stop", "stockAfterStop", "stockAfterEof", "teardown"} <= selection.keys(),
            "Alternate shim archive lacks the stage teardown witness")
    terminal = selection["stop"]
    original, remaining = (terminal[key] for key in ("originalPeerTree", "remainingOwned"))
    alternate.require_original_peer_only(original, remaining, c.anchor)
    require(terminal["requestId"] == _id(stop) and terminal["generation"] == generation and
            terminal["retainedStagePaths"] == [] and
            {_lifetime(selection["adapter"]), target}.isdisjoint(_lifetime(row) for row in (*original, *remaining)) and
            {_lifetime(row) for row in remaining} <= c.remaining_identities(stopped["remainingOwned"]) and
            all(row["role"] == c.process(row)["role"] and row["role"] not in ("adapter", "fixture")
                for row in (*original, *remaining)) and
            selection["teardown"] == {"exitCode": 0, "remainingOwned": [], "retainedStagePaths": []},
            "Alternate owned adapter, target or private stage survived stop/EOF")
    intact = selection["stockAfterStop"]
    stock = selection["stock"]
    shim = stock["adjacentShimSha256"]
    require(shim == full["stockShim"]["stock"]["sha256"] and intact == selection["stockAfterEof"] and
            all(intact[key] == stock[key] for key in ("archiveSha256", "adapterSha256", "adjacentShimSha256")) and
            type(intact["stockFileCount"]) is int and intact["stockFileCount"] > 1 and
            intact["privateInstallShimSha256"] == (shim if c.native else selection["module"]["sha256"]),
            "Alternate launch changed the shared stock tree or lost its post-EOF custody record")
    return c.trace(c.calls, target=target, shimSelection=selection)


def prove_launch(output: Path, identity: dict) -> dict:
    """Return AC-037-1 launch evidence. The caller must reject every gap for current captures."""
    windows = replay_platform(identity) == alternate.PLATFORM
    gaps = []
    side_evidence = {}
    optional = [(launch.LAUNCH_OPTIONS, _launch_options)]
    if windows:
        optional.append((launch.SHIM_ALTERNATE, _alternate))
    for side in ("reference", "candidate"):
        full = _full(_Capture(output, "full", side, identity), identity)
        side_evidence[side] = {"full": full}
        for scope, judge in optional:
            path = output / "scopes" / scope
            if path.exists():
                side_evidence[side][scope] = judge(_Capture(output, scope, side, identity), identity, full)
            elif side == "reference":
                require(_archived_stock(identity) and (scope != launch.SHIM_ALTERNATE or "alternateShim" not in identity),
                        f"The install omitted the required same-install raw scope: {scope}")
                gaps.append(f"missing-same-install-{scope}")
    if any(side["full"]["inheritedEnvironmentRemoval"] is None for side in side_evidence.values()):
        gaps.append("missing-inherited-environment-removal-proof")
    if not windows and side_evidence["candidate"]["full"]["consoleStealth"] is None:
        gaps.append("missing-linux-explicit-console-stealth")
    if any(any(row.get("replacedExit") is None for row in side["full"]["launches"][1:])
           for side in side_evidence.values()):
        gaps.append("missing-exact-restart-predecessor-exit-witness")
    require(side_evidence["reference"]["full"]["stockShim"]["stock"] ==
            side_evidence["candidate"]["full"]["stockShim"]["stock"],
            "Installed peers did not share the same stock adapter and adjacent shim bytes")
    return {"request": {"platform": identity["platform"], "scopes": ["full", *(scope for scope, _ in optional)]},
            "reference": side_evidence["reference"], "actual": side_evidence["candidate"], "gaps": gaps}
