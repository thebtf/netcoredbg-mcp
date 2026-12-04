"""Reconstruct NCD-038 acceptance rows from the two installed trials and their independent witnesses."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import sys

from .installed_python_reference import DIGEST
from .native_inspection_oracle import (
    PHASES, frame_coordinates, marker_lines, matches_execution_location, matches_source_window,
    read_journal, require_exception_info, require_exception_profile, require_stop_context, require_unavailable,
)
from .native_inspection_wire_replay import bind_calls
from .native_install_runner import admit, archive_member, sha256
from .native_replacement_verify import frozen, load, require, save

CARD = "NCD-038"
STOCK_MOVES = {
    "continue-to-a": "default-stack", "step-into-a": "step-in-stack", "step-over-inner": "step-over-stack",
    "step-out-inner": "step-out-stack", "run-a-1": "pause-stack-1", "run-a-2": "pause-stack-2", "continue-to-b": "b-stack",
    "continue-omitted-filter": "omitted-filter-checkpoint", "continue-null-filter": "null-filter-checkpoint",
    "continue-filtered": "filtered-checkpoint", "continue-exception-1": "exception-stack-1",
    "continue-exception-2": "exception-stack-2", "continue-terminal-checkpoint": "terminal-checkpoint", "continue-fatal": "fatal-stack",
}
# Each profile has a positive observation. Unavailable, omitted and expired controls supplement it.
ANCHORS = {
    "pause_execution": ("pause-a-2", "pause-a-1"),
    "continue_execution": ("continue-to-a", "continue-to-b"),
    "step_into": ("step-into-a", "controlled-step-into"),
    "step_over": ("step-over-inner", "controlled-cancel-step"),
    "step_out": ("step-out-inner", "controlled-step-out-explicit"),
    "get_threads": ("live-threads",),
    "get_call_stack": ("default-stack", "default-depth-b", "expanded-depth-b", "invalid-live-thread"),
    "get_step_in_targets": ("controlled-target-default", "controlled-target", "targets-explicit", "controlled-stale-target"),
    "get_stop_context": ("stop-context-default", "stop-context-explicit", "stop-context-single-tail"),
    "get_exception_context": ("exception-context-1", "exception-shallow-1", "exception-inner-1"),
    "get_exception_info": ("exception-info-1", "exception-info-2", "fatal-exception"),
    "configure_exceptions": ("filters-omitted", "filters-null", "filters-none", "filters-all", "filters-unhandled"),
    "get_modules": ("modules",),
    "get_loaded_sources": ("controlled-sources", "sources"),
    "get_locations": ("controlled-location", "controlled-old-location", "controlled-new-location", "location-without-advertised-reference"),
    "get_progress": ("controlled-progress-initial", "controlled-progress-updated", "live-progress"),
}


def data(call):
    result = call.body
    require("data" in result and "error" not in result and "protocolError" not in result, "Expected a successful tool outcome")
    return result["data"]


def args(call):
    return call.request["params"]["arguments"]


def exit_code(continued, stopped, side):
    code = continued.get("exit_code")
    terminal = "terminated" if side == "candidate" else "running"
    require(type(code) is int and continued.get("timed_out") is False and continued.get("state") == terminal
            and stopped.get("state") == "idle" and stopped.get("data", {}).get("success") is True,
            "Terminal result differs from the original exited family")
    return code


@dataclass(frozen=True)
class Trial:
    side: str
    calls: dict
    observation: dict
    raw: Path
    path_type: type

    def prove_family(self, inputs):
        ob = self.observation
        cleanup = ob["cleanup"]
        require(ob["side"] == self.side and ob["peer"] == inputs["host" if self.side == "candidate" else "reference"]
                and ob["eof"] is True and ob["forced"] is False and ob["peerExit"] == 0 and ob["failure"] is None
                and cleanup["complete"] is True and cleanup["windowComplete"] is True and cleanup["remaining"] == []
                and cleanup["unidentifiedPids"] == [], "Original installed family did not exit naturally")
        observed = cleanup["observed"]
        names = [self.path_type(row["image"]).name.lower() for row in observed]
        if self.side == "candidate":
            require(not any(name.startswith(("python", "pypy")) for name in names)
                    and any(row["image"] == inputs["host"] for row in observed), "Candidate is not the installed standalone peer")
        else:
            require(any(name.startswith(("python", "pypy")) for name in names), "Released wheel process was not observed")
        return observed, names

    def prove_stock(self, inputs, identity, source):
        observed, names = self.prove_family(inputs)
        target = self.observation["target"]
        require(isinstance(target, list) and len(target) == 2
                and [[r["pid"], r["birth"]] for r in observed if r["target"]] == [target]
                and any(name in ("netcoredbg", "netcoredbg.exe") for name in names), "Stock proof lacks original target or adapter")
        journal = read_journal((self.raw / "fixture.jsonl").read_bytes(), nonce=self.observation["nonce"], target=target, closed=True)
        require(set(journal) == {phase for phases in PHASES.values() for phase in phases}, "Missing real fixture effects")
        calls, markers = self.calls, identity["sourceMarkers"]
        entry = [call for label, call in calls.items() if label.startswith("entry-state-") and call.body.get("state") == "stopped"]
        require(len(entry) == 1 and data(entry[0])["debuggeePid"] == target[0] and data(entry[0])["stopReason"] == "entry",
                "First breakpoint is not the original entry stop")
        a, b = [calls[k].body["thread_id"] for k in ("continue-to-a", "continue-to-b")]
        require(args(calls["continue-to-a"]) == {} and args(calls["continue-to-b"]) == {"thread_id": b}
                and args(calls["step-into-a"]) == args(calls["step-over-inner"]) == {"thread_id": a}
                and args(calls["step-out-inner"]) == {}, "Wrong requested worker profile")
        inventory = {row["id"] for row in data(calls["live-threads"])}
        require(a != b and {a, b} <= inventory, "Worker IDs are not independently live")
        for movement, stack in STOCK_MOVES.items():
            reply = calls[movement].body
            top = data(calls[stack])["frames"][0]
            require(matches_execution_location(reply, top) and reply.get("timed_out") is False, f"Wrong current stop: {movement}")
            spot = reply["location"]
            if spot["file"] is not None:
                require(self.path_type(spot["file"]) == self.path_type(inputs["project"]).with_name("Program.cs")
                        and matches_source_window(spot["source_context"], source, spot["line"]), f"Wrong source excerpt: {movement}")
            else:
                require(spot["line"] == 0 and spot["source_context"] is None, "Source-free frame acquired synthetic source")
        for label, marker, reason, thread in (
            ("continue-to-a", "A_CALL", "breakpoint", a), ("continue-to-b", "B_BEGIN", "breakpoint", b),
            ("continue-omitted-filter", "B_AFTER_OMITTED", "breakpoint", b), ("continue-null-filter", "B_AFTER_NULL", "breakpoint", b),
            ("continue-filtered", "B_AFTER_FILTERED", "breakpoint", b), ("continue-terminal-checkpoint", "B_BEFORE_FATAL", "breakpoint", b),
            *((label, "B_THROW", "exception", b) for label in ("continue-exception-1", "continue-exception-2", "continue-fatal")),
        ):
            reply = calls[label].body
            require((reply.get("reason"), reply.get("thread_id"), reply["location"]["line"]) == (reason, thread, markers[marker]),
                    f"Wrong owner or fixture marker: {label}")
        for label in ("step-into-a", "step-over-inner", "step-out-inner"):
            require((calls[label].body.get("reason"), calls[label].body.get("thread_id")) == ("step", a), "Wrong stepped worker")
        current_threads = calls["default-pause-live-threads"]
        for i in (1, 2):
            pause, resume = calls[f"pause-a-{i}"], calls[f"run-a-{i}"]
            selected = data(pause)["threadId"]
            require(resume.sent < pause.sent and data(pause)["success"] is True and resume.body.get("reason") == "pause"
                    and resume.body["thread_id"] == selected and (selected == a if i == 1 else
                         current_threads.sent > resume.received and any(row["id"] == selected for row in data(current_threads)))
                    and args(pause) == ({"thread_id": a} if i == 1 else {}), "Wrong paused worker")
        shallow, deep = [data(calls[k])["frames"] for k in ("default-depth-b", "expanded-depth-b")]
        require(len(shallow) == 20 and 20 < len(deep) <= 40 and any("WorkerBAtDepth" in row["name"] for row in deep[20:])
                and all(frame_coordinates(x) == frame_coordinates(y) for x, y in zip(shallow, deep)), "Frame depth was not exercised")
        require(args(calls["invalid-live-thread"])["thread_id"] not in inventory, "Missing-thread control selected a live worker")
        require_unavailable(calls["invalid-live-thread"].body, "frames", "DAP_STACK_TRACE_REFUSED", explicit=self.side == "candidate")
        require_unavailable(calls["sources"].body, "sources", "DAP_LOADED_SOURCES_UNSUPPORTED", "Adapter does not support loadedSources.", explicit=True)
        require_unavailable(calls["location-without-advertised-reference"].body, "location", "Adapter does not support locations.", explicit=True)
        require_unavailable(calls["targets-explicit"].body, "targets", "DAP_STEP_TARGETS_UNSUPPORTED", explicit=self.side == "candidate")
        require_unavailable(calls["old-a-frame"].body, "targets", "Call get_call_stack for the current stopped context first.",
                            explicit=self.side == "candidate")
        require(data(calls["live-progress"]) == {"count": 0, "progress": []}, "Stock adapter invented progress")
        require(any(row.get("name") == "NativeInspectApp.dll" and row.get("path") and
                    self.path_type(row["path"]) == self.path_type(args(calls["entry"])["program"]) for row in data(calls["modules"])["modules"]),
                "Fixture assembly missing from module inventory")
        require_stop_context([data(calls[k]) for k in ("stop-context-default", "stop-context-explicit", "stop-context-single-tail")],
                             a, data(calls["default-stack"])["frames"][0])
        for name, argument, filters in (("omitted", {}, []), ("null", {"filters": None}, []), ("none", {"filters": []}, []),
                                        ("all", {"filters": ["all"]}, ["all"]), ("unhandled", {"filters": ["user-unhandled"]}, ["user-unhandled"])):
            call = calls["filters-" + name]
            require(args(call) == argument and data(call) == {"configured": True, "filters": filters}, "Filter control did not apply")
        for i in (1, 2):
            episode = f"caught-{i}"
            require_exception_info(data(calls[f"exception-info-{i}"]), episode, "always")
            top = data(calls[f"exception-stack-{i}"])["frames"][0]
            for k, depth, variables, inner in (("context", 10, True, True), ("shallow", 1, False, False), ("inner", 2, True, True)):
                require_exception_profile(data(calls[f"exception-{k}-{i}"]), b, top, episode, depth, variables, inner)
        require_exception_info(data(calls["fatal-exception"]), "fatal", "unhandled")
        code = exit_code(calls["continue-exit"].body, calls["stop-owner"].body, self.side)
        return {"ownedTarget": target, "workerA": a, "workerB": b, "expandedFrames": len(deep), "phases": list(journal), "exitCode": code}

    def prove_controlled(self, inputs):
        observed, names = self.prove_family(inputs)
        calls = self.calls
        journal = [json.loads(row) for row in (self.raw / "controlled.jsonl").read_bytes().splitlines()]
        adapter, = (r for r, n in zip(observed, names) if n in ("controlleddapadapter", "controlleddapadapter.exe"))
        startup, = (row for row in journal if row.get("kind") == "startup")
        require(not self.observation["target"] and not any(r["target"] for r in observed)
                and startup["processId"] == adapter["pid"]
                and abs(startup["processStartTimeUtcTicks"] / 10_000_000 - 62_135_596_800 - adapter["birth"]) < 1,
                "Controlled transcript is not from the original console adapter")
        for label, expected in (("controlled-progress-initial", 20), ("controlled-progress-updated", 75)):
            item, = data(calls[label])["progress"]
            require(item["progressId"] == "inspection" and item["percentage"] == expected and item["title"] == "Fixture work",
                    "Unexpected progress event projection")
        source, = data(calls["controlled-sources"])["sources"]
        require(source["name"] == "ControlledMarker.cs" and source["path"] == "src/ControlledMarker.cs", "Loaded source is not from the fixture")
        for label in ("controlled-target-default", "controlled-target"):
            require(data(calls[label])["targets"] == [{"id": 42, "label": "Call"}], "Advertised step target not returned")
        steps = [r for r in journal if r.get("kind") == "request" and r.get("command") in ("stepIn", "stepOut", "next")]
        require([(row["command"], json.loads(row["arguments"])) for row in steps] == [
            ("stepIn", {"threadId": 1, "targetId": 42}), ("stepOut", {"threadId": 1}), ("next", {"threadId": 1})],
            "Wrong number or binding of real step commands")
        for label in ("controlled-step-into", "controlled-step-out-explicit"):
            result = calls[label].body
            require(result.get("state") == "stopped" and result.get("reason") == "step" and result.get("thread_id") == 1
                    and result.get("timed_out") is False, "Advertised step did not stop the selected thread")
        issued = [r for r in journal if r.get("kind") == "inspection-location-issued"]
        lookups = [r for r in journal if r.get("kind") == "inspection-location"]
        old, fresh = (row["reference"] for row in issued)
        require(old != fresh and [(r["reference"], r["current"]) for r in lookups] == [(old, True), (old, False), (fresh, True)],
                "Location lookup was not bound to a retired and a fresh variable")
        require(issued[0]["sequence"] < lookups[0]["sequence"] < steps[0]["sequence"] < issued[1]["sequence"] < lookups[1]["sequence"],
                "Location witnesses are out of stop order")
        for label, ref, line in (("controlled-location", old, 12), ("controlled-new-location", fresh, 13)):
            call = calls[label]
            location = data(call)
            require(args(call) == {"location_reference": ref} and location["source"]["path"] == "C:/src/Program.cs"
                    and (location["line"], location["column"], location["endLine"], location["endColumn"]) == (line, 3, line + 1, 8),
                    "Wrong coordinate range for the issued reference")
        stale = calls["controlled-old-location"]
        require(args(stale) == {"location_reference": old} and "data" not in stale.body
                and stale.body.get("error") in ("Adapter refused locations.", "Failed to resolve location"), "Stale location produced a success")
        cancel = calls["controlled-cancel-step"]
        gate = load(self.raw / "controlled-observations.json")["replies"]["heldCancellation"]
        prefix = journal[:gate["beforeReleaseRecordCount"]]
        sequence = steps[-1]["sequence"]
        require(gate["dapSequence"] == sequence and gate["mcpRequest"] == cancel.request["id"]
                and cancel.cancelled is not None and cancel.sent < cancel.cancelled < cancel.received
                and cancel.body == {"protocolError": {"code": 0, "message": "Request cancelled"}}
                and {r["kind"] for r in prefix if r.get("sequence") == sequence} == {"request", "next-response-gated"},
                "No cancellation while the original step was held")
        if self.side == "candidate":
            for label in ("controlled-stale-frame", "controlled-stale-target"):
                require(calls[label].body.get("error") == "Call get_call_stack for the current stopped context first."
                        and "data" not in calls[label].body, "Candidate admitted an old stopped context")
        require(calls["controlled-stop"].body["state"] == "idle", "Controlled owner did not retire")
        return {"originalAdapter": [adapter["pid"], adapter["birth"]], "locationReferences": [old, fresh],
                "heldCancellation": gate, "commands": steps, "noDebuggee": True}


def _samples(calls, labels):
    return {label: {"request": calls[label].request, "response": calls[label].response} for label in labels}


def assemble(output, *, store, run, attempt, job):
    inputs = load(output / "inputs.json")
    header = {"card": CARD, **{k: inputs[k] for k in ("sourceSha", "platform", "packageSha256")}}
    require(inputs["wheelSha256"] == DIGEST and all(re.fullmatch(r"[0-9a-f]{64}", inputs[k]) for k in ("packageSha256", "hostSha256", "serverSha256")),
            "Unexpected installed input identity")
    path_type = PureWindowsPath if inputs["platform"] == "windows-x64" else PurePosixPath
    source = output / "stock" / "fixture-source.cs"
    peers, witness = {}, {}
    for trial in ("stock", "controlled"):
        raw = output / trial
        identity = load(raw / "identity.json")
        require(all(identity.get(key) == value for key, value in inputs.items()), "Trial used different installed bytes")
        for side in ("candidate", "reference"):
            path = raw / side
            observation = load(path / "observation.json")
            bound = Trial(side, bind_calls(load(path / "frames.json"), observation["calls"]), observation, path, path_type)
            if trial == "stock":
                require(sha256(source) == identity["sourceSha256"] and marker_lines(source) == identity["sourceMarkers"], "Source artifact differs from fixture markers")
                witness[side] = {"stock": bound.prove_stock(inputs, identity, source.read_text(encoding="utf-8-sig").splitlines())}
                peers[side] = bound.calls
            else:
                witness[side]["controlled"] = bound.prove_controlled(inputs)
                require(not (peers[side].keys() & bound.calls.keys()), "Ambiguous cross-trial labels")
                peers[side].update(bound.calls)

    require(witness["candidate"]["stock"]["exitCode"] == witness["reference"]["stock"]["exitCode"],
            "Installed peers reported different stock adapter exit codes")

    def retain(path, value):
        if store:
            save(output / path, value)
        else:
            require(load(output / path) == value, f"Archived row differs from original evidence: {path}")

    if store:
        (output / "traces").mkdir()

    def emit(key, labels, *, case=False):
        details = f"{inputs['platform']}: " + ", ".join(labels)
        source = "traces/" + key.replace(":", "-").replace("/", "-") + ".json"
        native, released = (_samples(peers[side], labels) for side in ("candidate", "reference"))
        record = {"id": key, "observed": details, "request": {label: item["request"] for label, item in native.items()},
                  "actual": native, "reference": released}
        if case:
            record["actual"]["ownedWitness"] = witness["candidate"]
            record["reference"]["ownedWitness"] = witness["reference"]
        retain(source, {**header, "records": [record]})
        return {"id": key, "observed": details, "source": source, "status": "PRODUCT_WORKS"}

    definitions = frozen("catalog")["catalog"]["tools"]
    profiles = []
    for tool, labels in ANCHORS.items():
        for label in labels:
            require(all(peers[side][label].request["params"]["name"] == tool for side in peers), f"Wrong tool for {label}")
        profiles.append(emit(f"tool:{tool}", labels))
        for option in definitions[tool]["inputSchema"]["properties"]:
            matches = [label for label in labels if all(option in args(peers[side][label]) for side in peers)]
            require(bool(matches), f"Missing explicit input {tool}/{option}")
            profiles.append(emit(f"tool:{tool}/{option}", matches))
    retain("profiles.json", {**header, "rows": profiles})
    cases = [emit("AC-038-1", tuple(dict.fromkeys((*STOCK_MOVES, *STOCK_MOVES.values(), *(n for rows in ANCHORS.values() for n in rows)))), case=True),
             emit("AC-038-2", ("invalid-live-thread", "old-a-frame", "controlled-stale-target", "controlled-stale-frame", "controlled-old-location",
                               "controlled-new-location", "controlled-cancel-step", "exception-info-1", "exception-info-2", "fatal-exception",
                               "continue-exit", "stop-owner", "controlled-stop"), case=True)]
    result = {**header, "coverage": {"tools": list(ANCHORS), "prompts": [], "resources": []}, "ownedCleanup": True,
              "runId": run, "attempt": attempt, "jobId": job, "hostSha256": inputs["hostSha256"],
              "artifact": f"{CARD}-{inputs['platform']}-{run}-{attempt}", "cases": cases}
    retain("qualification.json", result)
    return result


def main():
    mode, platform, raw_job = sys.argv[1:]
    require(mode in ("capture", "receipt"), "Unknown receipt operation")
    root = admit(platform)
    output = root / "evidence"
    inputs = load(output / "inputs.json")
    job = int(raw_job)
    package = Path(inputs["package"])
    require(job > 0 and inputs["sourceSha"] == os.environ["GITHUB_SHA"] and inputs["platform"] == platform
            and all(sha256(Path(inputs[key])) == inputs[key + "Sha256"] for key in ("host", "package", "server"))
            and archive_member(package, "NetCoreDbg.Mcp.Stateless.dll") == inputs["serverSha256"], "Installed bytes do not match hosted evidence")
    result = assemble(output, store=mode == "capture", run=int(os.environ["GITHUB_RUN_ID"]), attempt=int(os.environ["GITHUB_RUN_ATTEMPT"]), job=job)
    if mode == "receipt":
        digest = os.environ.get("INSPECTION_ARCHIVE_DIGEST", "").removeprefix("sha256:")
        require(re.fullmatch(r"[0-9a-f]{64}", digest) is not None, "Missing uploaded archive digest")
        print("NATIVE_REPLACEMENT_EVIDENCE " + json.dumps({**result, "archiveSha256": digest}, separators=(",", ":")))


if __name__ == "__main__":
    main()
