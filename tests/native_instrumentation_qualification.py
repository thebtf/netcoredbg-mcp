"""Bind installed stock, programmable breakpoint and controlled ownership evidence."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path, PurePosixPath, PureWindowsPath

from .installed_python_reference import DIGEST
from .native_inspection_wire_replay import bind_calls
from .native_install_runner import admit, archive_member, prepare, sha256
from .native_instrumentation_oracle import witness
from .native_instrumentation_runner import (
    FIXTURE,
    capture,
    expired_cursor,
    marker,
    require_programmable_capabilities,
    terminal_continue_reply,
)
from .native_replacement_verify import frozen, load, require, save

CARD = "NCD-039"
SIDES = ("candidate", "reference")
TOOLS = (
    "add_breakpoint",
    "remove_breakpoint",
    "clear_breakpoints",
    "list_breakpoints",
    "add_function_breakpoint",
    "remove_function_breakpoint",
    "add_tracepoint",
    "remove_tracepoint",
    "instrumentation_group_create",
    "instrumentation_group_inspect",
    "instrumentation_group_clear",
    "mark_trace_cursor",
    "get_trace_delta",
    "get_trace_log",
    "clear_trace_log",
)
CONTROLS = {
    "AC-039-1": (
        "LegacyCompat_FunctionBreakpoints_ReplaceFullSetAndPersistAcrossStops",
        "LegacyCompat_SourceBreakpointOptions_PersistAndRequireAdapterCapabilities",
        "LegacyCompat_Continue_WaitsForTheExactHitObservationBeforeTraceResume",
        "LegacyCompat_Continue_ColdTraceReplyCanArriveAfterWarmDeadline",
    ),
    "AC-039-2": (
        "LegacyCompat_BreakpointClear_RejectsForeignOwnerAndRetainsIntentOnRefusal",
        "LegacyCompat_BreakpointClear_MultiFileRefusalRetainsIntentWithoutRetry",
        "LegacyCompat_InstrumentationGroups_RefusedClearRetainsGroupForRecovery",
        "LegacyCompat_Continue_CancelledTraceEvaluationNeverResumes",
        "LegacyCompat_Continue_ExpiredTraceEvaluationNeverResumes",
        "LegacyCompat_Continue_ExplicitTraceDeadlineRemainsAuthoritative",
    ),
}


async def exercise(platform):
    root, inputs = prepare(platform, FIXTURE)
    for profile in ("stock", "programmable"):
        scratch, output = root / profile, root / "evidence" / profile
        scratch.mkdir()
        output.mkdir()
        await capture(platform, profile=profile, prepared=(scratch, inputs, output))


ATTACHED_CONTROL = "LegacyCompat_Attach_ContinueProtocolFailureReturnsBeforeTargetExits"


def recorded_controls(path, *, windows=False):
    rows = list(ET.parse(path).iterfind(".//{*}UnitTestResult"))
    require(
        rows and all(row.get("outcome") == "Passed" for row in rows),
        "A controlled test failed or was absent",
    )
    available = {
        row.get("testName", "")
        .partition("(")[0]
        .removeprefix("NetCoreDbg.Mcp.Stateless.Tests.ModernMcp.ModernProtocolContractTests.")
        for row in rows
    }
    required = {case: list(names) for case, names in CONTROLS.items()}
    if windows:
        required["AC-039-2"].append(ATTACHED_CONTROL)
    for names in required.values():
        require(
            set(names) <= available, "A required exact ownership or capability case did not run"
        )
    return required


def tool_request(call, name):
    require(call.request["params"]["name"] == name and call.cancelled is None,
            f"Unrelated or cancelled {name} call")
    return call.request["params"]["arguments"]


def frame_in_source(frame, source):
    path = frame.get("source")
    if isinstance(path, dict):
        path = path.get("path")
    return isinstance(path, str) and type(source)(path) == source


def bound_stop(continued, stack, observed, source, line, *, location_required=False):
    tool_request(continued, "continue_execution")
    tool_request(stack, "get_call_stack")
    path_type = type(source)
    located = continued.body.get("location")
    frame = observed["frame"]
    frames = stack.body.get("data", {}).get("frames")
    require(
        continued.body.get("state") == "stopped" and not continued.body.get("timed_out")
        and "error" not in continued.body and "protocolError" not in continued.body
        and (not location_required or located is not None)
        and (located is None or (isinstance(located, dict)
            and type(located.get("line")) is int and located["line"] == line
            and isinstance(located.get("file"), str) and path_type(located["file"]) == source))
        and frame["line"] == line and frame_in_source(frame, source)
        and continued.received < stack.sent and stack.body.get("state") == "stopped"
        and isinstance(frames, list) and bool(frames) and frames[0] == frame,
        "The continued call and bound stack did not establish the witnessed stop",
    )


def confirmed_wheel_file_clear(cleared, continued, stack, observed, source, line):
    require(
        tool_request(cleared, "clear_breakpoints") == {"file": str(source)}
        and cleared.body.get("state") == "stopped" and "error" not in cleared.body
        and "protocolError" not in cleared.body
        and type(cleared.body.get("data", {}).get("removed")) is int
        and cleared.body["data"]["removed"] == 1 and cleared.received < continued.sent,
        "Historical wheel stop did not follow an acknowledged clear of the exact file",
    )
    bound_stop(continued, stack, observed, source, line, location_required=True)


def replay(output, inputs, side, profile):
    directory = output / profile
    captured = load(directory / "identity.json")
    require(
        all(captured.get(key) == value for key, value in inputs.items()),
        "Profiles used different installed inputs",
    )
    require(
        all(sha256(directory / source) == digest for source, digest in captured["sources"].items()),
        "Fixture source differed from the observed build",
    )
    path = directory / side
    record = load(path / "observation.json")
    cleanup = record["cleanup"]
    require(
        record["side"] == side
        and record["entry"] == inputs["host" if side == "candidate" else "reference"]
        and record["error"] is None
        and record["eof"] is True
        and record["forced"] is False
        and record["peerExit"] == 0
        and cleanup["complete"] is True
        and cleanup["windowComplete"] is True
        and not cleanup["remaining"]
        and not cleanup["unidentifiedPids"],
        "Unexpected peer identity or teardown",
    )
    windows = inputs["platform"] == "windows-x64"
    path_type = PureWindowsPath if windows else PurePosixPath
    image = (
        path_type(inputs["host"]).parent.parent
        / profile
        / side
        / "stock"
        / ("netcoredbg.exe" if windows else "netcoredbg")
    )
    seen = {path_type(row["image"]) for row in cleanup["observed"] if row["image"]}
    require(
        path_type(record["adapter"]["path"]) == image
        and record["adapter"]["sha256"] == captured["stockSha256"]
        and {entry for entry in seen if entry.stem.lower() == "netcoredbg"} == {image},
        "Observed instrumentation adapter was not the verified profile-specific copy",
    )
    calls = bind_calls(load(path / "frames.json"), record["calls"])
    project = path_type(inputs["project"]).parent
    effect = replay_trial(directory, side, profile, inputs["platform"], project, record, calls)
    return [{"request": call.request, "response": call.response} for call in calls.values()], effect


def replay_trial(directory, side, profile, platform, project, record, calls):
    """Check the original journey effects after the caller admits its install and fixture."""
    path = directory / side
    cleanup = record["cleanup"]
    generations = [tuple(item) for item in record["generations"]]
    actual_targets = sorted(
        (row["pid"], row["birth"]) for row in cleanup["observed"] if row["target"]
    )
    require(
        actual_targets == sorted(generations) and len(set(generations)) == len(generations),
        "Fixture lifetime records did not match owned process births",
    )
    normalized = [(key.split(":", 1)[1], call) for key, call in calls.items()]

    def original(label):
        (matching,) = [call for name, call in normalized if name == label]
        return matching

    def reply(label):
        return original(label).body

    nonce = record["nonce"]
    require(re.fullmatch(r"[a-f0-9]{32}", nonce), "Invalid fixture nonce")
    journals = {}
    for target in generations:
        (journal,) = list(path.glob(f"{nonce}-{target[0]}-*.jsonl"))
        journals[journal.name] = witness(journal.read_bytes(), nonce, target, closed=True)
    raw_difference = record.get("confirmedReferenceDifference")
    if raw_difference is not None:
        require(
            side == "reference"
            and platform == "windows-x64"
            and profile == "stock"
            and raw_difference["kind"] == "stopped-after-acknowledged-file-clear"
            and raw_difference["location"]["phase"] == "second"
            and raw_difference["location"]["frame"]["name"].endswith("ControlSites.OtherFile()")
            and len(generations) == 1
            and tuple(raw_difference["location"]["target"]) == generations[0]
            and raw_difference["location"] == record["stops"][-1],
            "Misclassified legacy file-clear behavior",
        )
        _, second = [call for label, call in normalized if label == "continue-before-checkpoint"]
        _, stopped_stack = [call for label, call in normalized if label == "after-function-stack"]
        confirmed_wheel_file_clear(original("clear_breakpoints"), second, stopped_stack,
                                   raw_difference["location"], project / "ControlSites.cs",
                                   marker(directory / "ControlSites.cs", "OTHER_FILE"))
    else:
        require(
            len(generations) == (2 if profile == "stock" else 1)
            and list(journals.values())[-1][-1]["site"] == "exit"
            and tool_request(original("continue-through-natural-exit"), "continue_execution") == {}
            and terminal_continue_reply(
                reply("continue-through-natural-exit"), released=side == "reference"
            ),
            "No real terminal fixture or replacement birth",
        )

    if profile == "stock":
        (group_stop,) = [
            row for row in record["stops"]
            if (row["phase"], row["site"]) == ("first", "before-group-point")
        ]
        require(tuple(group_stop["target"]) == generations[0], "Group stop changed fixture birth")
        bound_stop(
            original("continue-before-group-point"), original("before-group-point-stack"),
            group_stop, project / "Program.cs", marker(directory / "Program.cs", "GROUP_POINT"),
        )
        observed = reply("instrumentation_group_inspect")["data"]
        require(
            observed["status"] == "PASS"
            and observed["summary"]["hit_count"] == 1
            and observed["summary"]["trace_log_count"] == 3
            and reply("clear_trace_log")["data"]["cleared"] == 6,
            "The group effect was not the actual user stop",
        )
        rows = [
            call.body["data"]["entries"] for name, call in normalized if name == "get_trace_delta"
        ]
        values = [[row["value"] for row in group] for group in rows]
        require(
            values == [["24", "26", "28"], ["23", "25", "27"]]
            and len(reply("filtered-limit-one")["data"]["entries"]) == 1
            and expired_cursor(reply("cleared-cursor")["data"])
            and tool_request(original("cleared-cursor"), "get_trace_delta")
            == {"cursor": reply("mark_trace_cursor")["data"]["cursor"]},
            "Wrong trace values, limit or cleared cursor",
        )
        if raw_difference is None:
            proof = original("removed-traces-before-restart")
            checkpoints = [call for label, call in normalized if label == "before-checkpoint-stack"]
            require(
                len(checkpoints) >= 2 and checkpoints[1].received < proof.sent
                and proof.received < original("restart_debug").sent
                and tool_request(proof, "get_trace_log") == {}
                and "error" not in proof.body and "protocolError" not in proof.body
                and proof.body["data"]["entries"] == [],
                "A removed tracepoint could have fired before restart",
            )
            require(
                expired_cursor(reply("retired-cursor")["data"])
                and tool_request(original("retired-cursor"), "get_trace_delta")
                == tool_request(original("cleared-cursor"), "get_trace_delta"),
                "Retired process exposed an earlier trace",
            )
        else:
            require(
                list(journals.values())[-1][-1]["phase"] == "second"
                and list(journals.values())[-1][-1]["site"] == "after-function",
                "Historic shifted breakpoint did not match the independent witness",
            )
    else:
        capability = load(directory / "stock-initialize.json")
        require(
            capability["request"]["command"] == "initialize" and capability["exit"] == 0,
            "Missing original stock adapter capability exchange",
        )
        (response,) = [
            frame for frame in capability["responses"] if frame.get("type") == "response"
        ]
        require(
            response["success"] is True and response["request_seq"] == capability["request"]["seq"],
            "Unrelated stock capability reply",
        )
        require_programmable_capabilities(response["body"])
        require(
            [(row["phase"], row["site"]) for row in record["stops"]]
            == [("first", "before-function"), ("second", "before-checkpoint")],
            "Wrong real programmable stops",
        )
        if side == "candidate":
            require(
                "does not advertise support" in reply("hit-count-not-advertised")["error"],
                "The actual stock hit condition was not explicitly refused",
            )
    return {
        "generations": record["generations"],
        "stops": record["stops"],
        "journal": journals,
        "confirmedReferenceDifference": raw_difference,
        "cleanup": cleanup,
    }


def assemble(output, *, store, run, attempt, job):
    inputs = load(output / "inputs.json")
    require(inputs["wheelSha256"] == DIGEST, "Wrong frozen release wheel")
    header = {
        "card": CARD,
        **{key: inputs[key] for key in ("sourceSha", "platform", "packageSha256")},
    }
    peers = {
        side: {
            profile: replay(output, inputs, side, profile) for profile in ("stock", "programmable")
        }
        for side in SIDES
    }
    controlled = recorded_controls(
        output / "managed" / "instrumentation.trx", windows=inputs["platform"] == "windows-x64"
    )

    def retain(relative, value):
        path = output / relative
        if store:
            save(path, value)
        else:
            require(load(path) == value, f"Evidence differs from its originals: {relative}")

    def emit(key, pair):
        native, released = pair
        source = f"traces/{key.replace(':', '-').replace('/', '-')}.json"
        observed = (
            f"{inputs['platform']}: installed and controlled instrumentation observations for {key}"
        )
        record = {
            "id": key,
            "observed": observed,
            "request": native,
            "reference": released,
            "actual": native,
        }
        retain(source, {**header, "records": [record]})
        return {"id": key, "observed": observed, "source": source, "status": "PRODUCT_WORKS"}

    if store:
        (output / "traces").mkdir()
    properties = frozen("catalog")["catalog"]["tools"]
    profiles = []
    for tool in TOOLS:
        fields = properties[tool]["inputSchema"]["properties"]
        for field in (None, *fields):
            pair = []
            for side, trials in peers.items():
                selected = [
                    row
                    for calls, _ in trials.values()
                    for row in calls
                    if row["request"]["params"]["name"] == tool
                    and (field is None or field in row["request"]["params"]["arguments"])
                ]
                if not selected and field == "hit_condition":
                    require(
                        tool in ("add_breakpoint", "add_function_breakpoint"),
                        "Wrong controlled option",
                    )
                    if side == "candidate":
                        pair.append(
                            {
                                "controlled": controlled["AC-039-1"],
                                "result": "forwarded with supporting adapter",
                            }
                        )
                    else:
                        capability = load(output / "programmable" / "stock-initialize.json")
                        pair.append(
                            {
                                "input": fields[field],
                                "stockCapability": capability,
                                "result": "no stock hit-count claim",
                            }
                        )
                    continue
                require(bool(selected), f"Missing explicit observed input {side}/{tool}/{field}")
                pair.append({"calls": selected})
            profiles.append(emit(f"tool:{tool}" + (f"/{field}" if field else ""), pair))
    retain("profiles.json", {**header, "rows": profiles})
    cases = []
    for case, tests in controlled.items():
        pair = [
            {
                "profiles": {
                    key: {"calls": calls, "witness": effect}
                    for key, (calls, effect) in trials.items()
                },
                **(
                    {"controlledDap": {"path": "managed/instrumentation.trx", "cases": tests}}
                    if side == "candidate"
                    else {}
                ),
            }
            for side, trials in peers.items()
        ]
        cases.append(emit(case, pair))
    receipt = {
        **header,
        "coverage": {"tools": list(TOOLS), "prompts": [], "resources": []},
        "ownedCleanup": True,
        "runId": run,
        "attempt": attempt,
        "jobId": job,
        "hostSha256": inputs["hostSha256"],
        "artifact": f"{CARD}-{inputs['platform']}-{run}-{attempt}",
        "cases": cases,
    }
    retain("qualification.json", receipt)
    return receipt


def main():
    mode, platform, *extra = sys.argv[1:]
    if mode == "exercise":
        asyncio.run(exercise(platform))
        return
    require(mode in ("capture", "receipt"), "Unexpected instrumentation qualification operation")
    (raw_job,) = extra
    job = int(raw_job)
    output = admit(platform) / "evidence"
    inputs = load(output / "inputs.json")
    require(
        job > 0
        and inputs["sourceSha"] == os.environ["GITHUB_SHA"]
        and inputs["platform"] == platform
        and all(
            sha256(Path(inputs[key])) == inputs[key + "Sha256"]
            for key in ("host", "package", "server", "wheel")
        )
        and archive_member(Path(inputs["package"]), "NetCoreDbg.Mcp.Stateless.dll")
        == inputs["serverSha256"],
        "Installed instrumentation inputs do not match hosted evidence",
    )
    result = assemble(
        output,
        store=mode == "capture",
        run=int(os.environ["GITHUB_RUN_ID"]),
        attempt=int(os.environ["GITHUB_RUN_ATTEMPT"]),
        job=job,
    )
    if mode == "receipt":
        digest = os.environ["INSTRUMENTATION_ARCHIVE_DIGEST"]
        require(re.fullmatch(r"[0-9a-f]{64}", digest), "Missing exact archived evidence digest")
        print(
            "NATIVE_REPLACEMENT_EVIDENCE "
            + json.dumps({**result, "archiveSha256": digest}, separators=(",", ":"))
        )


if __name__ == "__main__":
    main()
