"""Offline launch replay checks. No subprocess, desktop or network access is required."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest

from . import native_lifecycle_acceptance_launch as replay
from . import native_lifecycle_launch as launch
from . import native_lifecycle_launch_options as options
from . import native_lifecycle_observations as observe
from .native_lifecycle_acceptance_ownership import _Capture


IDLE = {"state": "idle", "data": {"state": "idle", "debuggeePid": None, "debuggeeAlive": False}}
EOF = {"exit_code": 0, "escalated": False, "stdout_eof": True, "residual_stdout": ""}


def _load(path):
    return json.loads(path.read_bytes())


def _write(path, record):
    data = json.dumps(record).encode("utf-8")
    path.write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def _frames(exchanges):
    for request_id, (tool, args, body) in enumerate(exchanges, 3):
        yield {"direction": "sent", "jsonrpc": "2.0", "id": request_id, "method": "tools/call",
               "params": {"name": tool, "arguments": args}}
        yield {"direction": "received", "jsonrpc": "2.0", "id": request_id,
               "result": {"content": [{"type": "text", "text": json.dumps(body)}], "isError": False}}


@pytest.fixture
def option_archive(tmp_path):
    root = tmp_path / "scopes" / launch.LAUNCH_OPTIONS
    raw = root / "raw" / "candidate"
    raw.mkdir(parents=True)
    (root / "sides").mkdir()
    project = "/owned/project"
    cwd = f"{project}/bin/Release/net8.0"
    program = f"{cwd}/NativePauseApp.dll"
    project_file = f"{project}/NativePauseApp.csproj"
    debugger = "/installed/netcoredbg"
    entry = "/installed/native"
    gen = "launch-options-" + "a" * 32
    identity = {"platform": "linux-x64", "hostSha256": "a" * 64, "fixtureAssembly": "NativePauseApp.dll",
                "fixtureAssemblySha256": "b" * 64}
    peer = {"role": "peer", "pid": 70, "birth": 10.0, "parent": [60, 9.0], "image": entry, "arguments": [entry]}
    adapter = {"role": "adapter", "pid": 71, "birth": 11.0, "parent": [70, 10.0],
               "image": debugger, "arguments": [debugger, "--interpreter=vscode"]}
    fixture = {"role": "fixture", "pid": 72, "birth": 12.0, "parent": [71, 11.0],
               "image": "/usr/bin/dotnet", "arguments": ["dotnet", program]}
    sample = {key: fixture[key] for key in ("pid", "birth", "image", "arguments")} | {"cwd": cwd}
    facts = {"pid": 72, "startedUnixMs": 12000, "generation": gen, "argv": [program], "cwd": cwd,
             "env": {"NCD037_ENV_A": launch.PROFILE_VALUE_A, "NCD037_ENV_B": None, "NCD037_ENV_C": launch.PROFILE_VALUE_C}}
    line = launch.FACTS_PREFIX + json.dumps(facts)
    running = {"state": "running", "execState": "running", "stopReason": None, "debuggeePid": 72, "debuggeeAlive": True}
    state = {"state": "running", "data": running}
    build = {"state": "running", "data": {"state": "completed", "success": True, "command": "build", "configuration": "Release",
                      "projectPath": project_file, "exitCode": 0, "durationMs": 500}}
    fresh = {"state": "running", "data": {"status": "PASS", "process": {"process_id": 72, "expected_process_id": None,
             "expected_process_name": None}, "workspace": {"expected": None, "matched": None},
             "loaded_sources": {"expected": []}, "modules": {"expected": []}, "artifacts": {"existing": [], "missing": []}}}
    refusal = {"state": "running", "error": options.WINDOW_ERROR}
    stage = {"artifactBeforeLaunch": {"path": program, "exists": False}, "start": {"requestId": 3, "generation": gen},
             "assembly": {"path": program, "size": 512, "modifiedNs": 11500000000, "sha256": "c" * 64},
             "build": launch.build_report(build), "facts": facts, "factsLine": line, "osProcess": sample,
             "state": options.require_running_state(state, 72),
             "freshness": {"result": options.require_nullable_freshness(fresh, 72),
                           "stateAfter": options.require_running_state(state, 72), "osProcessAfter": sample},
             "activity": {"0": options.require_window_refusal(False, refusal),
                          "30001": options.require_window_refusal(False, refusal),
                          "stateAfterRefusals": options.require_running_state(state, 72)}}
    exchanges = [("start_debug", {"program": program, "cwd": None, "args": None, "env": None, "launch_profile": None,
                   "build_project": project_file, "build_configuration": "Release", "stealth_mode": False},
                  {"state": "running", "data": {"success": True}}),
                 ("get_build_diagnostics", {}, build), ("get_output", {}, {"state": "running", "data": {"output": line}}),
                 (observe.STATE, {}, state), (observe.FRESHNESS, dict(options.NULLABLE_FRESHNESS), fresh),
                 (observe.STATE, {}, state), (observe.ACTIVITY, {"window_ms": 0}, refusal),
                 (observe.ACTIVITY, {"window_ms": 30001}, refusal), (observe.STATE, {}, state)]
    for key, ms, args in (("1", 1, {"window_ms": 1}), ("default", 1000, {}), ("30000", 30000, {"window_ms": 30000})):
        window = {"data": {"windowMs": ms, "startedAt": 20, "endedAt": 20 + ms / 1000, "elapsedMs": ms,
                  "start": running, "end": running, "deltas": {"moduleEvents": {}, "outputEvents": 1},
                  "observedActivity": True, "activitySignals": ["outputEvents"], "instructionsExecuted": {"available": False,
                  "reason": "The current NetCoreDbg/DAP capability surface exposes no executed-instruction counter."}}}
        item = stage["activity"][key] = {"window": observe.activity(window), "osProcessAfter": sample,
                                          "clientElapsedMs": ms + 1}
        if ms > 1:
            before = line + "\n"
            heartbeat = f"{before}{observe.HEARTBEAT_PREFIX}{ms}\n"
            item["heartbeat"] = observe.require_heartbeat(before, heartbeat)
            exchanges.extend((("get_output", {"clear": False}, {"state": "running", "data": {"output": before}}),
                              (observe.ACTIVITY, args, window),
                              ("get_output", {"clear": False}, {"state": "running", "data": {"output": heartbeat}})))
        else:
            exchanges.append((observe.ACTIVITY, args, window))
    stage["stop"] = {"requestId": 3 + len(exchanges), "idleState": IDLE, "pid": 72, "birth": 12.0, "liveFixtures": 0,
                     "remainingOwned": [70], "generation": gen, "state": "idle", "kind": "stop_debug_success"}
    exchanges += [("stop_debug", {}, {"state": "idle", "data": {"success": True}}), (observe.STATE, {}, IDLE)]
    frames = list(_frames(exchanges))
    stage["requests"] = [{"id": frame["id"], "tool": frame["params"]["name"]} for frame in frames[::2]]
    cleanup = {"failure": None, "remaining": [], "peerIdentity": peer, "observedProcesses": [peer, adapter, fixture],
               "eof": EOF, "stages": {"launchOptions": stage}}
    side = {"identity": identity, "label": "candidate", "journey": launch.LAUNCH_OPTIONS, "peer": "native",
            "entrySha256": identity["hostSha256"], "entry": entry, "outcome": {"passed": True}, "evidence": {},
            "capture": {"peerIdentity": {"pid": 70, "birth": 10.0}, "observerIdentity": peer["parent"], "eof": EOF}}
    full = {"stockShim": {"adapter": {"image": debugger}}}
    return tmp_path, raw, side, cleanup, frames, full


def _option_replay(data):
    output, raw, side, cleanup, frames, full = data
    side["evidence"] = {name: _write(raw / name, value) for name, value in (
        ("cleanup.json", cleanup), ("frames.json", frames), ("observation.json", {
            "peer": "native", "platform": "linux-x64", "journey": launch.LAUNCH_OPTIONS,
            "launchOptions": cleanup["stages"]["launchOptions"], "eof": {"exit_code": 0, "remaining": 0}}))}
    _write(raw.parent.parent / "sides" / "candidate.json", side)
    capture = _Capture(output, launch.LAUNCH_OPTIONS, "candidate", side["identity"])
    return replay._launch_options(capture, side["identity"], full)["launchOptions"]


def _request(frames, tool, predicate=lambda _: True):
    return next(index for index, frame in enumerate(frames) if frame.get("method") == "tools/call" and
                frame["params"]["name"] == tool and predicate(frame["params"]["arguments"]))


def _reply(frames, index, update):
    request = frames[index]
    reply = next(frame for frame in frames if frame["direction"] == "received" and frame.get("id") == request["id"])
    item = reply["result"]["content"][0]
    body = json.loads(item["text"])
    update(body)
    item["text"] = json.dumps(body)
    if "structuredContent" in reply["result"]:
        reply["result"]["structuredContent"] = body


def test_launch_options_replays_release_build_and_three_activity_windows(option_archive):
    stage = _option_replay(option_archive)
    assert [stage["activity"][key]["window"]["windowMs"] for key in ("1", "default", "30000")] == [1, 1000, 30000]


@pytest.mark.parametrize("defect", ["duplicate-identity", "wrong-parent-epoch"])
def test_launch_options_rejects_an_unprovable_adapter_incarnation(option_archive, defect):
    cleanup = option_archive[3]
    process = cleanup["observedProcesses"]
    adapter, fixture = process[1:]
    if defect == "duplicate-identity":
        process.append(dict(adapter))
    else:
        process.append({**adapter, "birth": 10.5})
        fixture["parent"][1] = 10.75  # Neither of the two observed lifetimes.
    with pytest.raises(ValueError, match="duplicate lifetime|OS parent lifetime changed"):
        _option_replay(option_archive)


def test_launch_options_accepts_an_earlier_adapter_incarnation(option_archive):
    cleanup = option_archive[3]
    adapter = cleanup["observedProcesses"][1]
    cleanup["observedProcesses"].append({**adapter, "birth": 10.5})
    assert _option_replay(option_archive)["osProcess"]["pid"] == 72


@pytest.mark.parametrize("block", ["additional-field", "plain-text"])
def test_launch_options_rejects_environment_values_outside_normalized_reply(option_archive, block):
    reply = option_archive[4][1]["result"]
    body = json.loads(reply["content"][0]["text"])
    reply["structuredContent"] = body
    if block == "additional-field":
        reply["extra"] = {"value": launch.TOOL_VALUE_B}
    else:
        reply["content"].append({"type": "text", "text": "applied " + launch.TOOL_VALUE_B})
    with pytest.raises(ValueError, match="launch reply exposed"):
        _option_replay(option_archive)


@pytest.mark.parametrize("case, message", [
    ("explicit-prebuild", "wrong MCP operands"), ("nullable", "Nullable freshness retained"),
    ("wrong-config", "successful Release build"), ("early-window", "does not cover|did not cover"),
    ("stale-output", "No new heartbeat"), ("quiet-window", "reports no activity"),
    ("foreign-output", "original fixture stream"), ("foreign-stop", "different fixture lifetime"),
    ("missing-client-time", "positive finite client round trip"),
])
def test_launch_options_rejects_rehashed_raw_changes(option_archive, case, message):
    _, _, _, cleanup, frames, _ = option_archive
    stage = cleanup["stages"]["launchOptions"]
    if case == "explicit-prebuild":
        frames[0]["params"]["arguments"]["pre_build"] = True
    elif case == "nullable":
        _reply(frames, _request(frames, observe.FRESHNESS),
               lambda body: body["data"]["workspace"].update(expected="/old"))
    elif case == "wrong-config":
        _reply(frames, _request(frames, "get_build_diagnostics"), lambda body: body["data"].update(configuration="Debug"))
        stage["build"]["configuration"] = "Debug"
    elif case == "early-window":
        _reply(frames, _request(frames, observe.ACTIVITY, lambda args: args == {"window_ms": 1}),
               lambda body: body["data"]["end"].update(debuggeePid=73))
    elif case == "stale-output":
        index = _request(frames, observe.ACTIVITY, lambda args: args == {}) + 2
        _reply(frames, index, lambda body: body["data"].update(output=stage["factsLine"]))
    elif case == "quiet-window":
        def quiet(body):
            body["data"].update(observedActivity=False, activitySignals=[])
            body["data"]["deltas"]["outputEvents"] = 0
            stage["activity"]["default"]["window"] = observe.activity(body)

        _reply(frames, _request(frames, observe.ACTIVITY, lambda args: args == {}), quiet)
    elif case == "foreign-output":
        index = _request(frames, observe.ACTIVITY, lambda args: args == {})
        for bracket in (index - 2, index + 2):
            _reply(frames, bracket, lambda body: body["data"].update(
                output=body["data"]["output"].replace(stage["factsLine"], "foreign stream")))
    elif case == "foreign-stop":
        stage["stop"]["birth"] += 1
    elif case == "missing-client-time":
        stage["activity"]["1"].pop("clientElapsedMs")
    with pytest.raises(ValueError, match=message):
        _option_replay(option_archive)


@pytest.fixture
def originals():
    root = os.environ.get("NCD037_ARCHIVED_RUNS")
    if not root:
        pytest.skip("Set NCD037_ARCHIVED_RUNS to the retained run directory for original replay")
    return Path(root)


def test_released_linux_options_replay_original(originals):
    output = originals / "47576747899-1" / "linux" / "original"
    capture = _standalone_capture(output, "reference", PurePosixPath, launch.LAUNCH_OPTIONS)
    capture.stage = capture.stages["launchOptions"]
    command = capture.record["command"]
    debugger = command[command.index("--debugger") + 1]
    result = replay._launch_options(capture, _load(output / "identity.json"),
                                    {"stockShim": {"adapter": {"image": debugger}}})
    assert result["launchOptions"]["build"]["configuration"] == "Release"
    assert {sample["timing"] for key, sample in result["launchOptions"]["activity"].items()
            if key in ("1", "default", "30000")} == {"client-time-unavailable-unproven"}


@pytest.mark.parametrize(("archive", "error"), [
    ("historical", None), ("current", None),
    ("stale-minimum-label", "Activity timing witness does not match"),
    ("stale-maximum-label", "Activity timing witness does not match"),
    ("wrong-heartbeat", "Long activity window did not independently observe new output"),
])
def test_windows_reference_coarse_clock_uses_the_archive_timing_contract(tmp_path, originals, archive, error):
    original = originals / "47584377323-1" / "windows" / "original"
    identity = _load(original / "identity.json")
    output = original
    if archive != "historical":
        output = tmp_path
        scope = output / "scopes" / launch.LAUNCH_OPTIONS
        shutil.copytree(original / "scopes" / launch.LAUNCH_OPTIONS, scope)
        side_file = scope / "sides" / "reference.json"
        side = _load(side_file)
        identity["runId"] += 1
        side["identity"] = identity
        raw = scope / "raw" / "reference"
        cleanup = _load(raw / "cleanup.json")
        observation = _load(raw / "observation.json")
        frames = _load(raw / "frames.json")
        readings = {"startedAt": 612.359, "endedAt": 642.359, "elapsedMs": 30000.0}
        _reply(frames, _request(frames, observe.ACTIVITY, lambda args: args == {"window_ms": 30000}),
               lambda body: body["data"].update(readings))
        side["evidence"]["frames.json"] = _write(raw / "frames.json", frames)
        for name, record, stage in (
            ("cleanup.json", cleanup, cleanup["stages"]["launchOptions"]),
            ("observation.json", observation, observation["launchOptions"]),
        ):
            stage["activity"]["1"]["timing"] = (
                "monotonic-window" if archive == "stale-minimum-label" else "coarse-released-clock-unproven"
            )
            longest = stage["activity"]["30000"]
            longest["window"].update(readings)
            longest["clientElapsedMs"] = 29995.8427
            longest["timing"] = (
                "monotonic-window" if archive == "stale-maximum-label" else "coarse-released-clock-unproven"
            )
            if archive == "wrong-heartbeat":
                longest["heartbeat"]["new"] += 1
            side["evidence"][name] = _write(raw / name, record)
        _write(side_file, side)
    capture = _Capture(output, launch.LAUNCH_OPTIONS, "reference", identity)
    command = capture.record["command"]
    debugger = command[command.index("--debugger") + 1]
    full = {"stockShim": {"adapter": {"image": debugger}}}
    if error:
        with pytest.raises(ValueError, match=error):
            replay._launch_options(capture, identity, full)
    else:
        activity = replay._launch_options(capture, identity, full)["launchOptions"]["activity"]
        assert activity["1"]["timing"] == "coarse-released-clock-unproven"
        assert activity["1"]["clientElapsedMs"] == 10.6924
        assert activity["1"]["window"]["elapsedMs"] == 15.99999999996271
        if archive == "current":
            assert activity["30000"]["timing"] == "coarse-released-clock-unproven"
            assert activity["30000"]["clientElapsedMs"] == 29995.8427
            assert activity["30000"]["window"]["elapsedMs"] == 30000.0


@pytest.mark.parametrize("system", ["windows", "linux"])
def test_paired_full_originals_keep_other_scope_gaps_explicit(originals, system):
    output = originals / "47572948015-1" / system / "original"
    result = replay.prove_launch(output, _load(output / "identity.json"))
    gaps = ["missing-same-install-launch-options"]
    assert all(result[side]["full"]["inheritedEnvironmentRemoval"] is None for side in ("reference", "actual"))
    if system == "windows":
        gaps.append("missing-same-install-shim-alternate")
    gaps.append("missing-inherited-environment-removal-proof")
    if system == "linux":
        gaps.append("missing-linux-explicit-console-stealth")
    gaps.append("missing-exact-restart-predecessor-exit-witness")
    assert result["gaps"] == gaps and all(len(result[side]["full"]["launches"]) == 3 for side in ("reference", "actual"))


def test_current_full_rejects_missing_inherited_environment_probe(originals):
    output = originals / "47572948015-1" / "windows" / "original"
    identity = _load(output / "identity.json")
    capture = _Capture(output, "full", "candidate", identity)
    current = {**identity, "runId": identity["runId"] + 1}
    with pytest.raises(ValueError, match="peer environment sample"):
        replay._full(capture, current)


@pytest.mark.parametrize(("case", "message"), [
    ("valid", None), ("peer-absent", "peer environment sample"), ("wrong-peer", "peer environment sample"),
    ("outer-null", "wrong MCP operands for start_debug"), ("omitted-stealth", "wrong MCP operands for start_debug"),
    ("fixture-present", "inherited variable was absent"), ("restart-omitted", "inherited variable was absent"),
    ("canary-leak", "unexpected facts fields"),
])
def test_current_full_replays_peer_value_and_fixture_absence(tmp_path, originals, case, message):
    original = originals / "47572948015-1" / "linux" / "original"
    scope = tmp_path / "scopes" / "full"
    shutil.copytree(original / "scopes" / "full", scope)
    side_file = scope / "sides" / "candidate.json"
    raw = scope / "raw" / "candidate"
    side = _load(side_file)
    side["identity"]["runId"] += 1
    cleanup = _load(raw / "cleanup.json")
    observation = _load(raw / "observation.json")
    frames = _load(raw / "frames.json")
    stages = cleanup["stages"]
    starts = [index for index, frame in enumerate(frames) if frame.get("method") == "tools/call" and
              frame["params"]["name"] == "start_debug"]
    start = starts[2]
    args = frames[start]["params"]["arguments"]
    if case != "omitted-stealth":
        args["stealth_mode"] = True
    args["env"] = None if case == "outer-null" else {**args["env"], launch.INHERITED_ENV_NAME: None}
    peer = cleanup["peerIdentity"]
    sample = {"peer": [peer["pid"], peer["birth"] + (case == "wrong-peer")],
              "name": launch.INHERITED_ENV_NAME, "requestId": frames[start]["id"],
              "expectedValuePresent": case != "peer-absent"}
    stages["peerEnvironmentBeforeLaunch"] = sample

    def extend_metadata(body):
        metadata = launch.launch_metadata(body)
        names_key = "variable_names" if "variable_names" in metadata else "variableNames"
        count_key = "applied_count" if "applied_count" in metadata else "appliedCount"
        metadata[names_key] = sorted([*metadata[names_key], launch.INHERITED_ENV_NAME])
        metadata[count_key] += 1

    records = [*stages["launches"], *stages["restarts"]]
    restarts = [index for index, frame in enumerate(frames) if frame.get("method") == "tools/call" and
                frame["params"]["name"] == "restart_debug"]
    replacements = {}
    for index, (record, request) in enumerate(zip(records, [start, *restarts], strict=True)):
        if record["metadata"]["available"]:
            _reply(frames, request, extend_metadata)
            record["metadata"]["names"] = sorted([*record["metadata"]["names"], launch.INHERITED_ENV_NAME])
            record["metadata"]["count"] += 1
        line = record["factsLine"]
        facts = json.loads(line.removeprefix(launch.FACTS_PREFIX))
        if not (index == 1 and case == "restart-omitted"):
            facts["inheritedEnvironmentAbsent"] = not (index == 0 and case == "fixture-present")
        if index == 0 and case == "canary-leak":
            facts[launch.CANARY_VARIABLE] = launch.CANARY_VALUE
        record["factsLine"] = replacements[line] = launch.FACTS_PREFIX + json.dumps(facts)

    def extend_facts(body):
        data = launch.data_of(body)
        for old, new in replacements.items():
            data["output"] = data["output"].replace(old, new)

    for index, frame in enumerate(frames):
        if frame.get("method") == "tools/call" and frame["params"]["name"] == "get_output":
            _reply(frames, index, extend_facts)
    for name, record in (("frames.json", frames), ("cleanup.json", cleanup), ("observation.json", observation | stages)):
        side["evidence"][name] = _write(raw / name, record)
    _write(side_file, side)
    identity = side["identity"]
    capture = _Capture(tmp_path, "full", "candidate", identity)
    if message:
        with pytest.raises(ValueError, match=message):
            replay._full(capture, identity)
    else:
        assert replay._full(capture, identity)["inheritedEnvironmentRemoval"] == sample


@pytest.mark.parametrize("before_running", ["stopped", "foreign-running"])
def test_launch_replay_uses_first_running_poll_after_continue(tmp_path, originals, before_running):
    original = originals / "47572948015-1" / "linux" / "original"
    scope = tmp_path / "scopes" / "full"
    shutil.copytree(original / "scopes" / "full", scope)
    side_file = scope / "sides" / "candidate.json"
    raw = scope / "raw" / "candidate" / "frames.json"
    side = _load(side_file)
    frames = _load(raw)
    resumed = _request(frames, observe.CONTINUE)
    position = next(index for index in range(resumed + 2, len(frames))
                    if frames[index].get("params", {}).get("name") == observe.STATE)
    sent, received = frames[position:position + 2]
    request_id = max(frame.get("id", 0) for frame in frames) + 1
    stopped = {"state": "stopped", "data": {"state": "stopped"}}
    foreign = {"state": "running", "data": {"state": "running", "debuggeePid": 1, "debuggeeAlive": True}}
    first = stopped if before_running == "stopped" else foreign
    frames[position:position] = [{**sent, "id": request_id}, {**received, "id": request_id, "result": {
        "content": [{"type": "text", "text": json.dumps(first)}], "isError": False,
    }}]
    side["evidence"]["frames.json"] = _write(raw, frames)
    _write(side_file, side)
    identity = side["identity"]
    capture = _Capture(tmp_path, "full", "candidate", identity)
    if before_running == "stopped":
        assert len(replay._full(capture, identity)["launches"]) == 3
    else:
        with pytest.raises(ValueError, match="resumed session names debuggeePid 1, not"):
            replay._full(capture, identity)


@pytest.mark.parametrize("case, message", [
    ("stale-birth", "entry stop"), ("wrong-argv", "launch settings"), ("restart-build", "No-rebuild restart"),
    ("shim-parent", "parent adapter"), ("stale-heartbeat", "No new heartbeat"), ("surviving-adapter", "before EOF"),
    ("reused-fixture-pid", "unexpected or missing fixture lifetime"),
    ("late-predecessor-exit", "Restart did not prove the original lifetime exited"),
    ("raw-start-generation", "raw launch reply exposed"), ("raw-restart-generation", "raw launch reply exposed"),
])
def test_full_rejects_rehashed_mutations_of_original_witnesses(tmp_path, originals, case, message):
    output = originals / "47572948015-1" / "windows" / "original"
    source = output / "scopes" / "full"
    scope = tmp_path / "scopes" / "full"
    shutil.copytree(source, scope)
    side_file = scope / "sides" / "candidate.json"
    raw = scope / "raw" / "candidate"
    side = _load(side_file)
    cleanup = _load(raw / "cleanup.json")
    obs = _load(raw / "observation.json")
    frames = _load(raw / "frames.json")
    stage = cleanup["stages"]
    if case == "stale-birth":
        stage["entry"]["birth"] += 1
    elif case == "wrong-argv":
        stage["launches"][0]["argv"][1] = "another-arg"
    elif case == "restart-build":
        stage["restarts"][0]["artifact"]["after"]["modifiedNs"] += 1
    elif case == "shim-parent":
        stage["shimSelection"]["adapter"] = stage["terminalStop"]["adaptersBefore"][0]
    elif case == "stale-heartbeat":
        index = _request(frames, observe.ACTIVITY)
        before = json.loads(frames[index - 1]["result"]["content"][0]["text"])
        _reply(frames, index + 2, lambda body: body.update(before))
    elif case == "surviving-adapter":
        adapter = stage["terminalStop"]["adaptersBefore"][0]
        stage["terminalStop"]["remainingBeforeEof"].append({key: adapter[key] for key in ("pid", "birth", "role")})
    elif case == "late-predecessor-exit":
        previous, = stage["launches"]
        later = next(row["id"] for row in reversed(frames) if row.get("params", {}).get("name") == "get_debug_state")
        stage["restarts"][0]["replacedExit"] = {"pid": previous["pid"], "birth": previous["birth"],
                                               "exited": True, "beforeRequestId": later}
    elif case == "reused-fixture-pid":
        first = stage["launches"][0]["osProcess"]
        extra = {key: value for key, value in first.items() if key != "cwd"}
        cleanup["observedProcesses"].append({**extra, "birth": first["birth"] + 15})
    elif case in ("raw-start-generation", "raw-restart-generation"):
        generation = stage["launches"][0]["generation"]
        if case == "raw-start-generation":
            index = _request(frames, "start_debug", lambda args: args.get("env", {}).get(launch.GENERATION_VARIABLE) == generation)
        else:
            index = _request(frames, "restart_debug")
        request_id = frames[index]["id"]
        reply = next(row["result"] for row in frames if row["direction"] == "received" and row.get("id") == request_id)
        reply["sideChannel"] = generation
    for name, record in (("cleanup.json", cleanup), ("observation.json", obs | stage), ("frames.json", frames)):
        side["evidence"][name] = _write(raw / name, record)
    _write(side_file, side)
    with pytest.raises(ValueError, match=message):
        replay.prove_launch(tmp_path, _load(output / "identity.json"))


def _standalone_capture(output, side, path_type, scope):
    # These are older standalone diagnostics, not interchangeable compound captures.
    raw = output / "raw" / side
    capture = _Capture.__new__(_Capture)
    capture.record = _load(output / "sides" / f"{side}.json")
    capture.scope = scope
    capture.files = {}
    for name in ("cleanup.json", "frames.json", "observation.json"):
        path = raw / name
        assert hashlib.sha256(path.read_bytes()).hexdigest() == capture.record["evidence"][name]
        capture.files[name] = path.relative_to(output).as_posix()
    capture.cleanup = _load(raw / "cleanup.json")
    capture.frames = _load(raw / "frames.json")
    capture.path_type = path_type
    capture.native = side == "candidate"
    capture.stages = capture.cleanup["stages"]
    capture.processes = capture.cleanup["observedProcesses"]
    capture.index_processes()
    capture.peer = capture.cleanup["peerIdentity"]
    capture.eof = capture.cleanup["eof"]
    capture.anchor = replay._lifetime(capture.peer)
    capture.calls = [(i, frame) for i, frame in enumerate(capture.frames) if frame.get("method") == "tools/call"]
    capture.replies = {frame["id"]: (i, frame) for i, frame in enumerate(capture.frames)
                       if frame.get("direction") == "received" and "id" in frame}
    return capture


@pytest.mark.parametrize("side", ["candidate", "reference"])
def test_old_alternate_proves_loader_but_lacks_stage_teardown(originals, side):
    output = originals / "47574486470-1" / "original"
    capture = _standalone_capture(output, side, PureWindowsPath, launch.SHIM_ALTERNATE)
    start, = capture.tools("start_debug")
    launched, = capture.stages["launches"]
    selection = replay._alternate_loader(capture, _load(output / "identity.json"), launched, start)
    assert capture.record["outcome"]["passed"] is False and capture.cleanup["remaining"] == []
    with pytest.raises(ValueError, match="lacks the stage teardown witness"):
        replay._alternate(capture, _load(output / "identity.json"), {})
    selection["module"]["path"] = selection["alternate"]["cachePath"]
    with pytest.raises(ValueError, match="inside the original stock adapter"):
        replay._alternate_loader(capture, _load(output / "identity.json"), launched, start)
