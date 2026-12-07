"""Host-independent readers and staging for the remaining installed console prompts."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

from . import native_installed_pair as pair
from . import native_inspection_runner as inspection
from . import native_protocol_prompt_movement as movement
from .native_inspection_oracle import marker_lines, matches_execution_location, read_journal
from .native_install_runner import require, save, sha256


def stage_fixture(checkout: Path, stage: Path, name: str) -> tuple[Path, Path]:
    sdk = pair.dotnet_host()
    require(sdk is not None, "The hosted worker needs dotnet to stage its console fixture")
    original = checkout / "tests" / "fixtures" / name
    shutil.copytree(original, stage, ignore=shutil.ignore_patterns("bin", "obj"))
    project = stage / f"{name}.csproj"
    subprocess.run([sdk, "build", project, "-c", "Debug", "--disable-build-servers"],
                   cwd=stage, check=True, timeout=120)
    return stage / "Program.cs", stage / "bin" / "Debug" / "net8.0" / f"{name}.dll"


def exchanges(frames: list[dict]) -> dict[int, dict]:
    """Index original JSON-RPC exchanges without changing physical arrival order."""
    requests, replies = {}, {}
    for position, row in enumerate(frames):
        frame = json.loads(row["text"])
        direction = row["direction"]
        require(frame.get("jsonrpc") == "2.0" and direction in ("sent", "received"),
                "Not an original console RPC frame")
        if "id" not in frame:
            require(isinstance(frame.get("method"), str) and "result" not in frame and "error" not in frame,
                    "Console stream contains an invalid notification")
            continue
        key = frame["id"]
        require(type(key) is int and key > 0, "Console stream contains an invalid request ID")
        if direction == "sent":
            require(key not in requests and isinstance(frame.get("method"), str)
                    and "result" not in frame and "error" not in frame,
                    f"Duplicate or malformed client request {key}")
            requests[key] = (position, frame)
        else:
            require(key in requests and key not in replies and "method" not in frame
                    and ("result" in frame) != ("error" in frame),
                    f"Unmatched or malformed peer reply {key}")
            replies[key] = (position, frame)
    require(requests.keys() == replies.keys(), "The console connection ended with unanswered requests")
    return {key: {"sent": sent, "received": replies[key][0], "request": request, "response": replies[key][1]}
            for key, (sent, request) in requests.items()}


def requested(record: dict, operation: str, arguments=None) -> dict:
    call = record["request"]
    params = call.get("params", {})
    require(call.get("method") == "tools/call" and params.get("name") == operation
            and isinstance(params.get("arguments"), dict)
            and (arguments is None or params["arguments"] == arguments), f"Wrong installed tool call: {call}")
    return params["arguments"]


def tool_body(exchange: dict) -> dict:
    return inspection.tool_body(exchange["response"])


def verify_movement(capture: Path, source: Path) -> dict:
    records = exchanges(json.loads((capture / "frames.json").read_bytes()))
    observation = json.loads((capture / "observation.json").read_bytes())
    report = observation["scenario"]
    require(report["markers"] == marker_lines(source) and report["staging"]["sha256"]["source"] == sha256(source),
            "The reported movement markers do not identify this fixture")
    require(observation["failure"] is None and observation["eof"] is True and not observation["forced"]
            and observation["peerExit"] == 0 and observation["cleanup"]["complete"] is True
            and not observation["cleanup"]["remaining"], "Movement capture did not prove clean EOF")
    prompt_receipts = {}
    for label, params in movement.PROMPTS.items():
        found = [r for r in records.values() if r["request"].get("method") == "prompts/get"
                 and r["request"].get("params") == params]
        require(len(found) == 1, f"Missing or repeated installed {label} render")
        prompt_receipts[label] = found[0]
    anchors = movement.prompt_bindings({label: {"request": row["request"], "response": row["response"]}
                                        for label, row in prompt_receipts.items()})
    seen = set()
    for binding in report["promptBindings"]:
        key = binding["prompt"], binding["params"]["name"], binding["toolRequestId"]
        label, operation, request_id = key
        anchor = anchors[label][operation]
        require(key not in seen and all(binding[field] == value for field, value in anchor.items()),
                f"Wrong original render binding: {key}")
        seen.add(key)
        row = records[request_id]
        args = requested(row, operation)
        expected = movement.bound_params(anchor, args.get("thread_id") if anchor["params"]["arguments"] else None)
        require(row["request"]["params"] == expected == binding["boundParams"]
                and records[anchor["promptRequestId"]]["received"] < row["sent"],
                f"The actual call did not consume its rendered literal: {key}")
    calls = report["calls"]
    wanted = {(label, op, calls[call]) for label, op, call in (
        ("scenario-start", "continue_execution", "continue-to-a"),
        ("arithmetic", "step_into", "step-into"), ("scenario", "step_into", "step-into"),
        ("arithmetic", "step_over", "step-over"), ("scenario", "step_over", "step-over"),
        ("arithmetic", "step_out", "step-out"), ("deadlock", "pause_execution", "pause"),
        ("deadlock", "get_threads", "live-threads"), ("debug", "get_threads", "live-threads"),
        ("debug", "continue_execution", "continue-to-b"),
        ("scenario", "continue_execution", "continue-to-next-breakpoint"),
    )}
    for row in report["threadStacks"]:
        thread = row["thread"]["id"]
        request_id = row["requestId"]
        require(request_id == calls[f"stack-{thread}"] and row["reply"] == tool_body(records[request_id]),
                "A listed stack is not the matching peer reply")
        requested(records[request_id], "get_call_stack", {"thread_id": thread})
        wanted.update((label, "get_call_stack", request_id) for label in ("deadlock", "debug"))
    require(seen == wanted, "Missing or substituted movement prompt examples")

    advance, pause = (records[calls[label]] for label in ("continue-to-pause", "pause"))
    require(advance["sent"] < pause["sent"] < min(advance["received"], pause["received"])
            and max(advance["received"], pause["received"]) < records[calls["live-threads"]]["sent"],
            "The raw frames do not show the live pause consumed while continue was pending")
    _verify_movement_effect(records, report, observation, capture / "fixture.jsonl")
    stopped = records[report["stopRequestId"]]
    requested(stopped, "stop_debug", {})
    require(stopped["received"] == max(row["received"] for row in records.values())
            and inspection.data(tool_body(stopped), state="idle")["success"] is True
            and report["exitedBeforeEof"] == {"target": True, "adapter": True},
            "Movement did not retire its original debugger and target before EOF")
    return {"recordedExamples": len(seen), "target": report["target"], "gaps": report["gaps"]}


def _verify_movement_effect(records, report, observation, journal_path):
    target = report["target"]
    identity = target["pid"], target["createTime"]
    require(tuple(observation["target"]) == identity and observation["nonce"] == report["nonce"],
            "Movement evidence conflicts with the original process claim")
    journal = read_journal(journal_path.read_bytes(), nonce=report["nonce"], target=identity, closed=True)
    later = ("b-begin", "throw-omitted-filter", "catch-omitted-filter")
    phases = tuple(journal)
    require(set(phases[:2]) == movement.READY and phases[2:] == (*movement.RUNNING, *later),
            "Unexpected fixture route")
    running = list(journal.values())[:-len(later)]
    require(report["runningWitness"]["journal"] == running
            and report["gateReleases"]["b-begin"]["journal"] == running,
            "The observed running prefix does not match the original journal")
    calls, stops = report["calls"], report["checkpoints"]
    markers = report["markers"]
    previous = 0
    for label, reason, marker in (
        ("entry", "entry", None), ("continue-to-a", "breakpoint", "A_CALL"),
        ("step-into", "step", "INNER_VALUE"), ("step-over", "step", "INNER_EFFECT"),
        ("step-out", "step", "A_CALL"), ("continue-to-pause", "pause", None),
        ("continue-to-b", "breakpoint", "B_BEGIN"),
        ("continue-to-next-breakpoint", "breakpoint", "B_AFTER_OMITTED"),
    ):
        recorded = stops[label]
        live = records[recorded["stateRequestId"]]
        requested(live, "get_debug_state", {})
        _, thread, stamped = movement.stop(tool_body(live), reason, identity[0])
        require(thread == recorded["threadId"] and stamped == recorded["lastStopAt"] > previous,
                f"Wrong or stale live stop: {label}")
        previous = stamped
        if label == "entry":
            continue
        require(recorded["movementRequestId"] == calls[label], "Movement stop belongs to another request")
        returned = records[calls[label]]
        wrapper = tool_body(returned)
        require(wrapper.get("state") == "stopped" and wrapper.get("reason") == reason
                and wrapper.get("thread_id") == thread and wrapper.get("timed_out") is False
                and returned["received"] < live["sent"], f"No original movement reply at {label}")
        stack = records[recorded["stackRequestId"]]
        requested(stack, "get_call_stack")
        frame = inspection.data(tool_body(stack), state="stopped")["frames"][0]
        require(frame == recorded["frame"] and live["received"] < stack["sent"]
                and matches_execution_location(wrapper, frame), f"Fresh movement stack did not match {label}")
        if marker is not None and reason == "breakpoint":
            require(frame["line"] == markers[marker], f"The original movement missed {marker}")
    listed = inspection.data(tool_body(records[calls["live-threads"]]), state="stopped")
    require(listed == [row["thread"] for row in report["threadStacks"]], "Missing stack for a listed thread")
    pause_thread = stops["continue-to-pause"]["threadId"]
    b_thread = stops["continue-to-b"]["threadId"]
    requested(records[calls["continue-to-b"]], "continue_execution", {"thread_id": pause_thread})
    require(report["crossThreadResume"] == (pause_thread != b_thread), "Incorrect cross-thread result")


async def capture_movement(checkout: Path, work: Path, output: Path, adapter: Path, peers: dict) -> dict:
    workspace = work / "movement"
    workspace.mkdir()
    witness = output / "movement"
    witness.mkdir()
    source, program = stage_fixture(checkout, workspace / "project", inspection.FIXTURE)
    markers = marker_lines(source)
    archived_source = witness / source.name
    shutil.copyfile(source, archived_source)
    save(witness / "fixture.json", {"source": sha256(source), "assembly": sha256(program),
                                    "pdb": sha256(program.with_suffix(".pdb")), "markers": markers})
    outcomes = {}
    for side, entry in peers.items():
        peer_work = workspace / side
        peer_work.mkdir()
        env = pair.environment(peer_work, entry, adapter)
        if side == "candidate":
            pair.require_no_python(env)
        side_output = witness / side
        try:
            await inspection.observe(side, entry, adapter, env, peer_work, side_output, program, source, markers,
                                     exercise=movement.exercise_and_retire)
            outcomes[side] = verify_movement(side_output, archived_source)
        except (ValueError, KeyError, TypeError, TimeoutError, OSError) as failure:
            outcomes[side] = {"error": f"{type(failure).__name__}: {failure}"}
    save(witness / "summary.json", outcomes)
    return outcomes
