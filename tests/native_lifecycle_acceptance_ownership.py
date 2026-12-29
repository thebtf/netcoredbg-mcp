"""Replay NCD-037 ownership evidence without starting or inspecting live processes."""

from __future__ import annotations

import json
import math
import re
from pathlib import Path, PurePosixPath, PureWindowsPath
from xml.etree import ElementTree

from . import native_lifecycle_startup_failure as startup
from .native_debugger_platforms import ADDITIONAL, STANDALONE, linux_attach_retry, replay_platform
from .native_lifecycle_driver import clean_eof, validate_mux_archive
from .native_lifecycle_launch import (
    ATTACH_RETAINED_ERROR, ATTACH_RETRY_WITNESS, BIRTH_TOLERANCE_MS, FACTS_PREFIX, MUX_OTHER, MUX_OWNER,
    adapter_transcript, cleanup_process_scope, data_of, managed_attachment_transition, mux_reply,
    only_entry, owner_termination_kind, tool_payload, refusal_of, requested_generation, require,
    require_installed_passive_stop, require_mux_refusal, require_owned_cleanup, require_retry_snapshot,
    sha256, state_event, stop_overlap_reply,
)


SCOPES = {
    "full": "cold", "mux": "mux", "attach": "attach", "owner-tools": "ownerTools",
    "cleanup": "cleanup", "startup-failure": startup.STAGE, "stop-overlap": "stopOverlap",
    "launch-options": "launchOptions", "shim-alternate": "shimSelection",
}
OLD_ABORT = "ValueError: Terminate must report a terminal state and prove exit of the exact owned target before peer EOF"
EXTERNAL_TERMINATE = "Cannot terminate an externally owned process. Use stop_debug for passive detach."
HISTORICAL_LINUX_ATTACH = {
    (47572948015, 1, "b3655eda9f22388ef65b4eca55e91fc92137c622"),
    (47578083225, 1, "52574581215d97ad8c90a52ccc7177eaed27abf4"),
    (47579790853, 1, "9f364fd563ba705e831c7ad4625669c3cf909d5e"),
    (47581600396, 1, "06af1b64bd5300e9797e9d84605932817c3f8468"),
    (47582730665, 1, "7eb496962f72852f1ef6135f1cb09ee4aacc4eb5"),
    (47584377323, 1, "45fd0ce27fe8eca71b1ea6cc35a1caf9f5c9ba66"),
    (47589643109, 1, "9e181d34d10df3af30f82c67173ba16aaef9e1ef"),
}
_ATTACH_RETRY_RAW = f"witnesses/attach-oracle/{ATTACH_RETRY_WITNESS}"
_ATTACH_RETRY_GAP = "historical installed Linux attach did not exercise retained-owner cleanup retry"
WINDOWS_ATTACH = {
    "LegacyAttach_ConcurrentStopAndShutdownJoinOneDetach": 1,
    "LegacyAttach_ConfigurationRefusedWithoutAttachReply_SendsOnePassiveDisconnect": 1,
    "LegacyAttach_CloseBeforeAdmissionNeverWritesAttachLater": 2,
    "LegacyAttach_LateReplyStillAllowsOnePassiveDisconnect": 2,
    "LegacyAttach_JobDrainRetryDoesNotReplayDisconnect": 2,
    "LegacyAttach_TargetExitDuringPendingHandshakeDoesNotForceAdapter": 1,
    "LegacyCleanupProcesses_AttachedTargetSurvivesUnconfirmedDetachAndRetry": 1,
}
LINUX_ATTACH = {
    "Open_OriginalPair_LeasesOnlyItsTwoNamesAndLeavesOriginalsOnDispose": 1,
    "Open_RollbackCannotRemoveLinks_ReturnsExactLeaseForCleanupRetry": 1,
    "Dispose_ReplacedLeaseLink_ReportsFailureAndPreservesReplacementAndOriginals": 1,
}
WINDOWS_THEORIES = {
    "LegacyAttach_CloseBeforeAdmissionNeverWritesAttachLater": "registryShutdown",
    "LegacyAttach_LateReplyStillAllowsOnePassiveDisconnect": "targetExitsBeforeReply",
    "LegacyAttach_JobDrainRetryDoesNotReplayDisconnect": "targetExitedBeforeStop",
}
WINDOWS_CLEANUP = {"LegacyCleanupProcesses_RootTerminationFailureRetainsOwnerUntilRetry": 1}


def _lifetime(row):
    pid, birth = (row["pid"], row["birth"]) if isinstance(row, dict) else row
    require(type(pid) is int and pid > 0 and type(birth) in (int, float) and
            math.isfinite(birth) and birth > 0, "invalid OS PID/birth identity")
    return pid, birth


def _near_birth(first, second):
    return first[0] == second[0] and abs(first[1] - second[1]) * 1000 <= BIRTH_TOLERANCE_MS


def _json(path):
    return json.loads(path.read_bytes())


class _Capture:
    def __init__(self, output, scope, side, identity):
        self.output = output
        self.scope = scope
        self.side = side
        self.native = side == "candidate"
        self.platform = identity["platform"]
        self.controlled_image = identity.get("controlledAdapter")
        self.path_type = PureWindowsPath if identity["platform"] == "windows-x64" else PurePosixPath
        scope_path = output / "scopes" / scope
        self.raw = scope_path / "raw" / side
        self.record = _json(scope_path / "sides" / f"{side}.json")
        self.files = {}
        obs, cleanup, self.frames = (self.read_json(name) for name in (
            "observation.json", "cleanup.json", "frames.json"))
        self.stage = cleanup["stages"][SCOPES[scope]]
        self.stages = cleanup["stages"]
        self.cleanup = cleanup
        self.peer = cleanup["peerIdentity"]
        self.processes = cleanup["observedProcesses"]
        self.index_processes()
        self.anchor = _lifetime(self.peer)
        self.eof = cleanup["eof"]
        self.old_abort = (scope == "owner-tools" and not self.native and
                          obs.get("complete") is False and obs.get("failure") == OLD_ABORT)
        role = "native" if self.native else "python"
        entry_digest = identity["hostSha256" if self.native else "referenceEntrySha256"]
        require(self.record["identity"] == identity and self.record["label"] == side and
                self.record["journey"] == scope and self.record["peer"] == obs["peer"] == role and
                obs["platform"] == identity["platform"] and self.record["entrySha256"] == entry_digest and
                self.path_type(self.record["entry"]) == self.path_type(self.peer["image"]) and
                self.peer["role"] == "peer" and self.peer in self.processes,
                "raw peer does not match the shared installed entry or platform")
        require(self.record["capture"]["peerIdentity"] == dict(zip(("pid", "birth"), self.anchor)) and
                self.record["capture"]["observerIdentity"] == self.peer["parent"] and
                self.record["capture"]["eof"] == self.eof and clean_eof(self.eof) and cleanup["remaining"] == [],
                "no natural EOF for the exact original peer and its owned processes")
        if self.old_abort:
            require(obs["stages"] == self.stages and cleanup["failure"] == OLD_ABORT and
                    self.record["outcome"] == {"error": "the observer exited with 1", "exitCode": 1,
                                                "passed": False, "timedOut": False},
                    "historical wheel observer abort does not match raw failure")
        else:
            require(obs["journey"] == scope and obs[SCOPES[scope]] == self.stage and
                    self.record["outcome"]["passed"] is True and cleanup["failure"] is None and
                    obs["eof"] == {"exit_code": 0, "remaining": 0},
                    "raw observation disagrees with completed observer stages")
        if scope == "attach":
            provenance = obs["provenance"]
            require(provenance["entrySha256"] == entry_digest and provenance["peerPid"] == self.anchor[0] and
                    provenance["sha"] == identity["sourceSha"] and
                    provenance["programSha256"] == identity["fixtureAssemblySha256"] and
                    provenance["debuggerSha256"] == identity["stockAdapterSha256"],
                    "passive attach did not use the stock adapter and shared installed peer")
        require(isinstance(self.frames, list) and bool(self.frames), "missing original MCP frames")
        self.calls = []
        self.replies = {}
        sent = set()
        for index, frame in enumerate(self.frames):
            request_id = frame.get("id")
            if request_id is None:
                continue
            require(type(request_id) is int and request_id > 0 and frame.get("jsonrpc") == "2.0",
                    "invalid MCP request identity")
            if frame.get("direction") == "sent":
                require(request_id not in sent and isinstance(frame.get("method"), str),
                        "duplicate or malformed MCP request")
                sent.add(request_id)
                if frame["method"] == "tools/call":
                    self.calls.append((index, frame))
            else:
                require(frame.get("direction") == "received" and request_id in sent and
                        request_id not in self.replies and "method" not in frame and
                        (("result" in frame) != ("error" in frame)), "unpaired or duplicate MCP reply")
                self.replies[request_id] = (index, frame)
        require(sent - self.replies.keys() <= ({self.calls[-1][1]["id"]} if scope == "stop-overlap" else set()),
                "missing MCP reply")

    def read_path(self, name):
        path = self.raw / name
        require(sha256(path) == self.record["evidence"][name], f"raw evidence digest differs: {name}")
        self.files[name] = path.relative_to(self.output).as_posix()
        return path

    def read_json(self, name):
        return _json(self.read_path(name))

    def tools(self, *names):
        return [call for call in self.calls if call[1]["params"]["name"] in names]

    def sequence(self, expected, *, ignored=()):
        calls = [call for call in self.calls if call[1]["params"]["name"] not in ignored]
        require([frame["params"]["name"] for _, frame in calls] == expected,
                f"MCP calls do not follow the {self.scope} sequence")
        for (_, frame), (next_index, _) in zip(self.calls, self.calls[1:]):
            require(self.replies[frame["id"]][0] < next_index,
                    f"MCP reply crossed the next {self.scope} request")
        return calls

    def transcript(self, name):
        path = self.read_path(name)
        require(path.read_bytes().endswith(b"\n"), f"incomplete DAP transcript: {name}")
        return adapter_transcript(path)

    def exchange(self, call, arguments=None, body=None, *, launch_generation=None):
        index, frame = call
        reply_index, reply = self.replies[frame["id"]]
        tool = frame["params"]["name"]
        require(index < reply_index and isinstance(reply.get("result"), dict),
                f"missing original tool reply for {tool}")
        if arguments is not None:
            require(json.dumps(frame["params"]["arguments"], sort_keys=True) == json.dumps(arguments, sort_keys=True),
                    f"wrong MCP operands for {tool}")
        result = tool_payload(tool, reply["result"],
                              launch_generation=requested_generation(tool, frame["params"]["arguments"]) or launch_generation)
        if body is not None:
            require(result[1] == body, f"{tool} reply differs from the raw observation")
        return result

    def success(self, call, arguments=None, body=None, *, launch_generation=None):
        result = self.exchange(call, arguments, body, launch_generation=launch_generation)
        require(refusal_of(*result) is None, f"{call[1]['params']['name']} refused the operation")
        return result[1]

    def index_processes(self):
        self.by_identity = {_lifetime(row): row for row in self.processes}
        require(len(self.by_identity) == len(self.processes), "duplicate lifetime in observed process inventory")
        for row in self.processes:
            _lifetime(row["parent"])

    def process(self, sample):
        identity = _lifetime(sample)
        require(identity in self.by_identity, "OS process lifetime missing from retained inventory")
        return self.by_identity[identity]

    def remaining_identities(self, samples):
        identities = set()
        for item in samples:
            if type(item) is int:
                # Historical stop archives record only a PID. Reject ambiguity on reuse.
                matches = [key for key in self.by_identity if key[0] == item]
                require(len(matches) == 1, "historical stop inventory has ambiguous PID")
                identity, = matches
            else:
                identity = _lifetime(item)
                require(item["role"] == self.process(item)["role"], "wrong role in remaining owned inventory")
            require(identity not in identities, "duplicate remaining owned lifetime")
            identities.add(identity)
        return identities

    def ancestry(self, sample):
        current = _lifetime(sample)
        row = self.process(current)
        require(_lifetime(row["parent"]) == _lifetime(sample["parent"]),
                "OS sample does not bind the retained process birth and parent")
        visited = set()
        while current != self.anchor:
            require(current not in visited, "cycle in OS process ancestry")
            visited.add(current)
            parent = _lifetime(row["parent"])
            require(parent in self.by_identity, "OS parent lifetime changed")
            current, row = parent, self.by_identity[parent]

    def launched(self, start, running):
        launch, = self.stages["launches"]
        target = _lifetime(launch)
        sample = launch["osProcess"]
        require(_lifetime(sample) == target and sample["role"] == "fixture", "wrong retained fixture lifetime")
        self.ancestry(sample)
        args = start[1]["params"]["arguments"]
        require(args["program"] == launch["program"] and args["cwd"] == launch["cwd"] and
                args["env"]["NCD037_FACTS"] == launch["generation"] and data_of(self.success(start))["success"] is True,
                "start did not launch the retained fixture")
        facts_line = launch["factsLine"]
        require(facts_line.startswith(FACTS_PREFIX), "missing fixture facts line")
        facts = json.loads(facts_line[len(FACTS_PREFIX):])
        require(facts["generation"] == launch["generation"] and facts["pid"] == target[0] and
                facts["startedUnixMs"] == launch["startedUnixMs"] and
                abs(facts["startedUnixMs"] - target[1] * 1000) <= BIRTH_TOLERANCE_MS and
                facts["cwd"] == launch["cwd"] and facts["argv"] == launch["argv"],
                "original fixture facts do not match retained process")
        state = self.success(running, {})
        require(state_event(state) == launch["state"] == "running" and data_of(state)["debuggeePid"] == target[0],
                "running state did not identify the exact fixture PID")
        publications = [call for call in self.tools("get_output") if start[0] < call[0] < running[0] and
                        facts_line in data_of(self.success(call)).get("output", "").splitlines()]
        require(bool(publications), "retained fixture facts were not present in the original MCP output")
        return target, publications[-1][1]["id"]

    def witness(self, directory, samples):
        for index, expected in enumerate(samples, 1):
            prefix = f"witnesses/{directory}/sample-{index}"
            require(self.read_path(f"{prefix}.request").read_bytes() == b"" and
                    self.read_json(f"{prefix}.json") == expected, "original fixture witness differs from observation")
        require(self.read_path(f"witnesses/{directory}/finish").read_bytes() == b"",
                "missing fixture's own exit signal")

    def trace(self, calls, **details):
        return {"peer": self.peer, "eof": self.eof, "files": self.files,
                "exchanges": [{"request": frame, "reply": self.replies.get(frame["id"], (None, None))[1]}
                              for _, frame in calls], **details}


def _cold(c):
    state = c.stage["state"]
    first = c.calls[0]
    require(first[1]["params"]["name"] == "get_debug_state" and c.peer in c.stage["processes"] and
            not any(row["role"] in ("adapter", "fixture") for row in c.stage["processes"]),
            "cold peer already observed an adapter or target")
    startup.require_no_session(c.success(first, {}, state), cold=True)
    return c.trace([first], processes=c.stage["processes"])


def _mux(c):
    validate_mux_archive({"journey": "mux", "eof": {"exit_code": 0, "remaining": 0}, "mux": c.stage},
                         c.frames, c.cleanup)
    start, running = c.tools("start_debug", "get_debug_state")[:2]
    target, facts_request = c.launched(start, running)
    require(c.stage["launch"]["lifetime"] == c.stages["launches"][0], "mux used another process lifetime")
    calls = c.tools("start_debug", "attach_debug", "terminate_debug", "cleanup_processes", "get_debug_state", "stop_debug")
    return c.trace(calls, target=target, fixtureFactsRequestId=facts_request, ownership=c.stage)


def _attach_retry(c, calls, target, adapter):
    retry = c.stage["retainedRetry"]
    failed, foreign, stopped = calls[-4:-1]
    for (_, frame), arguments, session in zip(calls, ({}, {"process_id": target[0]}, {}, {}, {}, {}, {}),
                                                   (MUX_OWNER,) * 4 + (MUX_OTHER, MUX_OWNER, MUX_OWNER), strict=True):
        mux_reply(c.frames, frame["id"], frame["params"]["name"], arguments, session)
    require([call[1]["id"] for call in (failed, foreign, stopped)] ==
            [retry[key] for key in ("failedStopRequestId", "foreignStopRequestId", "retryRequestId")],
            "Retained retry IDs do not name the ordered MCP shutdown requests")
    failure = c.exchange(failed, {}, retry["failedStopReply"])
    require(refusal_of(*failure) == ATTACH_RETAINED_ERROR and state_event(failure[1]) == "unknown",
            "The first owner stop did not report unconfirmed retained cleanup")
    denied = c.exchange(foreign, {}, retry["foreignStopReply"])
    require_mux_refusal("stop_debug", denied[1], MUX_OWNER)
    resources = c.read_json(_ATTACH_RETRY_RAW)
    require(resources == retry["resources"], "Raw retained retry resources differ from the observation")
    stage = PurePosixPath(resources["stagePath"])
    lease = PurePosixPath(resources["leasePath"])
    command = c.record["command"]
    observer_args = command[:command.index("--")]
    require(observer_args.count("--root") == 1 and observer_args.index("--root") + 1 < len(observer_args),
            "No unique private observer root for the CLR lease")
    root = PurePosixPath(observer_args[observer_args.index("--root") + 1])
    temporary = root / "tmp"
    if c.platform in ADDITIONAL:
        require(observer_args.count("--attach-temp") == 1, "Missing the original short socket namespace")
        temporary = PurePosixPath(observer_args[observer_args.index("--attach-temp") + 1])
        require(temporary.parent == PurePosixPath("/tmp") and temporary.name.startswith("n47-"),
                "Wrong private Linux CLR socket namespace")
    require(stage == adapter.parent and stage.parent == PurePosixPath("/tmp") and
            re.fullmatch(r"\.native-passive-stage-[0-9a-f]{32}", stage.name) is not None and
            root.is_absolute() and ".." not in root.parts and lease.parent == temporary and
            re.fullmatch(r"netcoredbg-clr-[0-9a-f]{32}", lease.name) is not None and
            resources["adapterSha256"] == c.record["identity"]["stockAdapterSha256"] and
            resources["adapter"] == c.stage["adapter"] and resources["targetPid"] == target[0],
            "Raw retry resources are not bound to the exact stock adapter and independent fixture")
    for phase in ("beforeStop", "afterFailure", "afterForeign", "beforeRetry", "afterRetry"):
        require_retry_snapshot(resources, phase)
    require(not any((row["role"] == "adapter" or c.path_type(row["image"]).name == adapter.name) and
                    _lifetime(row) != _lifetime(c.stage["adapter"]) for row in c.processes),
            "An additional adapter lifetime was observed across passive cleanup and retry")
    samples = (c.stage["before"], c.stage["duringAttach"], retry["afterFailedStop"])
    require(managed_attachment_transition(*samples, target) == "observed-detached",
            "The same fixture did not prove CLR detach before the original owner retried")
    return retry


def _attach(c):
    stage = c.stage
    linux_candidate = c.native and linux_attach_retry(c.platform)
    identity = c.record["identity"]
    historical = linux_candidate and (identity["runId"], identity["attempt"], identity["sourceSha"]) in HISTORICAL_LINUX_ATTACH
    needs_retry = linux_candidate and not historical
    if needs_retry:
        require(isinstance(stage.get("retainedRetry"), dict), "Missing installed Linux retained-owner cleanup retry evidence")
    else:
        require("retainedRetry" not in stage and _ATTACH_RETRY_RAW not in c.record["evidence"],
                "A historical or unaffected attach observation cannot supply retained retry proof")
    names = (["get_debug_state"] if linux_candidate else []) + ["attach_debug"]
    if c.native:
        names.append("terminate_debug")
    calls = c.sequence(names + ["stop_debug"] * (3 if needs_retry else 1) + ["get_debug_state"])
    target = _lifetime(stage["target"])
    require(stage["route"] == "attached" and target not in c.by_identity and
            stage["target"]["parent"] == c.peer["parent"][0], "attested attach target is not a separate sibling")
    c.ancestry(stage["adapter"])
    adapter = c.path_type(stage["adapter"]["image"])
    require(adapter.name.casefold() in {"netcoredbg", "netcoredbg.exe"} and
            c.path_type(c.process(stage["adapter"])["image"]) == adapter and
            (not c.native or adapter.parent.name.startswith(".native-passive-stage-")) and
            stage["stageVerified"] is c.native, "attach adapter is not the observed stock or staged stock image")
    if names[0] == "get_debug_state":
        startup.require_no_session(c.success(calls[0], {}, stage["stateBefore"]), cold=True)
    attached, = c.tools("attach_debug")
    require(data_of(c.success(attached, {"process_id": target[0]}, stage["attachReply"])) ==
            {"success": True, "processId": target[0]}, "attach reply identifies another process")
    if c.native:
        termination, = c.tools("terminate_debug")
        require(refusal_of(*c.exchange(termination, {}, stage["terminateRefusal"])) == EXTERNAL_TERMINATE,
                "native termination did not refuse the external target")
    stopped, state = calls[-2:]
    c.success(state, {}, stage["stateAfterStop"])
    retry = _attach_retry(c, calls, target, adapter) if needs_retry else None
    samples = [stage["before"], stage["duringAttach"]]
    if retry is not None:
        samples.append(retry["afterFailedStop"])
    samples.append(stage["afterPassiveStop"])
    c.witness("attach-oracle", samples)
    require(len({sample["startedUnixMs"] for sample in samples}) == 1,
            "external target process birth disagrees between consecutive fixture samples")
    require(managed_attachment_transition(samples[0], samples[1], samples[-1], target,
                                          after_sequence=len(samples)) == "observed-detached" and
            stage["targetExit"] == {"code": 0, "forcedByObserver": False} and
            stage["remainingAttachScratch"] == [], "same external lifetime did not detach and exit naturally")
    require_installed_passive_stop(stage, c.exchange(stopped, {}, stage["stopReply"]))
    if c.native:
        require("CLR detach is unconfirmed" in stage["stopReply"].get("message", ""),
                "native passive stop claimed generic CLR detach confirmation")
    return c.trace(calls, target=stage["target"], adapter=stage["adapter"], samples=samples,
                   targetExit=stage["targetExit"], remainingAttachScratch=[], retainedRetry=retry)


def _cleanup(c):
    calls = c.sequence(["start_debug", "get_debug_state", "cleanup_processes", "get_debug_state",
                        "cleanup_processes", "get_debug_state"], ignored=("get_output",))
    target, facts_request = c.launched(*calls[:2])
    stage = c.stage
    rows = {_lifetime(row): row for row in stage["processes"]}
    require(len(rows) == len(stage["processes"]), "duplicate cleanup process identity")
    baseline = {_lifetime(row) for row in stage["beforeLaunch"]}
    require(c.anchor in baseline and baseline <= rows.keys() and target == _lifetime(stage["target"]) and
            rows[target]["role"] == "fixture", "cleanup scope does not own the newly launched fixture")
    adapters = {_lifetime(row) for row in stage["adapters"]}
    require(bool(adapters) and all(rows[key]["role"] == "adapter" for key in adapters) and
            not baseline.intersection(adapters | {target}), "cleanup has no newly owned adapter")
    for row in rows.values():
        c.ancestry(row)
    scope = cleanup_process_scope(rows, c.anchor, (target, *adapters), baseline)
    require(len(stage["attempts"]) == 2, "missing forced cleanup and idle repeat")
    for index, attempt in enumerate(stage["attempts"]):
        clean, state = calls[2 + index * 2:4 + index * 2]
        remaining = {_lifetime(row) for row in attempt["remainingDescendants"]}
        require(remaining <= rows.keys() - {c.anchor} and not remaining.intersection(scope) and
                attempt["remainingCleanupScope"] == [], "owned process survived exact cleanup scope")
        result = c.exchange(clean, {"force": True}, attempt["reply"])
        require(result[0] is attempt["isError"], "cleanup error envelope changed")
        require_owned_cleanup(result, attempt["remainingCleanupScope"], repeated=index == 1)
        startup.require_no_session(c.success(state, {}, attempt["state"]), cold=True)
    return c.trace(calls, target=target, fixtureFactsRequestId=facts_request, exitedScope=sorted(scope),
                   attempts=stage["attempts"])


_HYGIENE_ORACLE = "witnesses/hygiene-oracle"
_HYGIENE_GAP = "historical owner-tools capture omitted live hygieneExplicit evidence"


def _explicit_hygiene(c, calls, source_file, launch, environment):
    from .native_lifecycle_hygiene import _heartbeat, _line, _output_text, advancing_heartbeat
    from .native_lifecycle_observations import HEARTBEAT_PREFIX, stopped_state

    source = c.path_type(source_file)
    stage = c.stage["hygieneExplicit"]
    require(isinstance(stage, dict), "invalid hygieneExplicit stage")
    require(c.path_type(environment["NCD037_HYGIENE_ORACLE_DIR"]) == source.parent.parent / "hygiene-oracle",
            "live hygiene oracle was not opted into for the launched fixture")
    source_name = f"{_HYGIENE_ORACLE}/Program.cs"
    lines = c.read_path(source_name).read_bytes().decode("utf-8-sig").splitlines()
    require(c.record["evidence"][source_name] == c.record["identity"]["fixtureSources"]["Program.cs"],
            "live hygiene source does not match the built fixture")
    throw_line = _line(lines, "// NCD037_HYGIENE_THROW")
    barrier_line = _line(lines, "// NCD037_HYGIENE_AFTER_CATCH")
    trace_line = _line(lines, HEARTBEAT_PREFIX)
    source_arg = {"file": source_file}
    identity = {key: launch[key] for key in ("generation", "pid", "birth", "startedUnixMs")}
    require(stage["identity"] == identity and isinstance(identity["generation"], str) and
            bool(identity["generation"]) and type(identity["startedUnixMs"]) is int,
            "live hygiene identity is not the original launch generation")

    ids = stage["requestIds"]
    require(isinstance(ids, dict), "invalid live hygiene request ID map")
    phase = iter(calls)
    consumed = {}

    def read_group(label, tool, args, *, repeated=False):
        group = ids[label]
        require(isinstance(group, list) and bool(group) and (repeated or len(group) == 1),
                f"invalid live hygiene request ID group: {label}")
        expected = json.dumps({"name": tool, "arguments": args}, sort_keys=True)
        values = []
        for request_id in group:
            call = next(phase, None)
            if (type(request_id) is not int or call is None or call[1]["id"] != request_id or
                    call[1]["params"]["name"] != tool):
                raise ValueError(f"wrong or out-of-order live hygiene request ID for {label}")
            require(json.dumps(call[1]["params"], sort_keys=True) == expected,
                    f"wrong MCP operands for live hygiene {label}")
            body = c.success(call)
            data = body.get("data", body)
            require(isinstance(data, dict), f"missing live hygiene result data for {label}")
            values.append(data)
        consumed[label] = group
        return values

    def read(label, tool, args):
        return read_group(label, tool, args)[0]

    def agrees(key, value):
        require(stage[key] == value, f"live hygiene {key} differs from the original evidence")
        return value

    def state(data, expected, reason=None):
        value = stopped_state(data)
        require(type(value["debuggeePid"]) is int and value["debuggeePid"] == identity["pid"] and
                value["state"] == expected and value["stopReason"] == reason and value["debuggeeAlive"] is True,
                "live hygiene state lost the owned fixture or reached the wrong stop")
        if expected == "stopped":
            thread = value["currentThreadId"]
            require(type(thread) is int and thread > 0, "live hygiene stop has no selected fixture thread")
        return value

    def frame(label, key, line, method):
        top = read(label, "get_call_stack", {"levels": 1})["frames"][0]
        location = top["source"]
        if isinstance(location, dict):
            location = location["path"]
        require(c.path_type(location) == source and type(top["line"]) is int and top["line"] == line and
                method in top["name"], f"live hygiene {label} did not stop at the sourced fixture site")
        return agrees(key, top)

    def completion(sequence, key):
        prefix = f"{_HYGIENE_ORACLE}/sample-{sequence}"
        sample = c.read_json(f"{prefix}.json")
        expected = {key: identity[key] for key in ("generation", "pid", "startedUnixMs")}
        require(c.read_path(f"{prefix}.request").read_bytes() == b"" and
                type(sample["pid"]) is int and type(sample["startedUnixMs"]) is int and
                type(sample["sequence"]) is int and sample == {**expected, "sequence": sequence},
                f"live hygiene completion {sequence} did not come from the original fixture generation")
        return agrees(key, sample)

    def breakpoints(label, expected):
        points = read(label, "list_breakpoints", source_arg)
        message = f"Wrong live hygiene breakpoint projection for {label}"
        require(len(points) <= 1 and all(c.path_type(path) == source and isinstance(entries, list)
                                         for path, entries in points.items()), message)
        lines = [point["line"] for entries in points.values() for point in entries]
        require(all(type(line) is int for line in lines) and len(lines) == len(expected) and
                set(lines) == expected, message)

    def iterations(log):
        entries = log["entries"]
        require(isinstance(entries, list) and type(log["total"]) is int and log["total"] == len(entries) and
                log["truncated"] is False, "live hygiene did not capture a complete trace log")
        result = []
        for entry in entries:
            value = entry["value"]
            require(entry["tracepoint_id"] == trace_id and c.path_type(entry["file"]) == source and
                    type(entry["line"]) is int and entry["line"] == trace_line and entry["expression"] == "iteration" and
                    isinstance(value, str) and value.isascii() and value.isdecimal() and int(value) > 0 and
                    int(value) % 20 == 0, "live hygiene trace entry did not evaluate the original heartbeat site")
            result.append(int(value))
        return result

    def enable_filters():
        filters = agrees("filterAcknowledgement", read("enableFilters", "configure_exceptions", {"filters": ["all"]}))
        require(filters["configured"] is True and filters["filters"] == ["all"], "live hygiene did not enable caught throws")

    state(read("initialState", "get_debug_state", {}), "running")
    filters_before_trace = ids["enableFilters"][0] < ids["seedTrace"][0]
    if filters_before_trace:
        enable_filters()
    trace_id = read("seedTrace", "add_tracepoint", {**source_arg, "line": trace_line, "expression": "iteration"})["id"]
    require(isinstance(trace_id, str) and bool(trace_id), "live hygiene did not identify the seeded tracepoint")
    waited = [iterations(log) for log in read_group("waitTrace", "get_trace_log", {}, repeated=True)]
    require(not any(waited[:-1]) and bool(waited[-1]), "live hygiene did not first observe a real trace before the throw")
    if not filters_before_trace:
        enable_filters()

    observed = read_group("exceptionState", "get_debug_state", {}, repeated=True)
    for running in observed[:-1]:
        state(running, "running")
    exception = agrees("exceptionStop", state(observed[-1], "stopped", "exception"))
    info = agrees("exceptionInfo", read("exceptionInfo", "get_exception_info", {}))
    require(info["breakMode"] == "always" and info["details"]["fullTypeName"] == "System.InvalidOperationException" and
            info["details"]["message"] == "NCD037_HYGIENE_CAUGHT_1", "live hygiene did not stop on the first caught throw")
    frame("exceptionStack", "exceptionFrame", throw_line, "RunHygieneEpisode")
    point = read("seedBreakpoint", "add_breakpoint", {**source_arg, "line": barrier_line})
    require(type(point["line"]) is int and point["line"] == barrier_line, "live hygiene added the wrong catch breakpoint")
    read("resumeException", "continue_execution", {})
    before = agrees("beforeState", state(read("beforeState", "get_debug_state", {}), "stopped", "breakpoint"))
    before_frame = frame("beforeStack", "beforeFrame", barrier_line, "RunLoop")
    require(before["currentThreadId"] == exception["currentThreadId"], "live hygiene catch moved to another fixture thread")
    first = completion(1, "firstCompletion")
    breakpoints("beforeBreakpoints", {barrier_line, trace_line})
    logged = iterations(agrees("beforeTraceLog", read("beforeTrace", "get_trace_log", {})))
    require(logged[:len(waited[-1])] == waited[-1], "live hygiene did not retain the real seeded trace before clearing")
    before_output = read("beforeOutput", "get_output", {})
    before_heartbeat = _heartbeat(before_output)

    clear = agrees("clearReply", read("clearExplicit", "debug_hygiene_preflight", {
        **source_arg, "clear_breakpoints": True, "clear_trace_log": True, "clear_exception_filters": True,
    }))
    counts = clear["cleared"]
    require(clear["status"] == "PASS" and clear["remaining_breakpoints"] == [] and clear["cleanup_errors"] == [] and
            type(counts.get("breakpoints")) is int and counts["breakpoints"] == 2 and
            type(clear.get("tracepoints_removed")) is int and clear["tracepoints_removed"] == 1 and
            type(counts["exception_filters"]) is int and counts["exception_filters"] == 1 and
            type(counts["trace_log_entries"]) is int and counts["trace_log_entries"] == len(logged),
            "live hygiene failed to acknowledge explicit clearing")
    after = agrees("afterState", state(read("afterState", "get_debug_state", {}), "stopped", "breakpoint"))
    after_frame = frame("afterStack", "afterFrame", barrier_line, "RunLoop")
    require(after == before and after_frame["name"] == before_frame["name"],
            "live hygiene changed the original selected stop")
    breakpoints("afterBreakpoints", set())
    require(not iterations(agrees("afterTraceLog", read("afterTrace", "get_trace_log", {}))),
            "live hygiene left the seeded trace log")
    agrees("resumeAfterClear", read("resumeAfterClear", "continue_execution", {}))
    agrees("finalState", state(read("finalState", "get_debug_state", {}), "running"))
    second = completion(2, "secondCompletion")
    threshold = max(before_heartbeat, *logged)
    outputs = read_group("afterOutput", "get_output", {}, repeated=True)
    after_heartbeat = None
    for index, current in enumerate(outputs):
        after_heartbeat = advancing_heartbeat(_output_text(before_output), current, threshold)
        if after_heartbeat is not None:
            require(index == len(outputs) - 1, "live hygiene kept polling after confirming the heartbeat")
            break
    require(after_heartbeat is not None, "live hygiene did not resume past the original trace site")
    agrees("heartbeat", {"before": before_heartbeat, "after": after_heartbeat})
    require(not iterations(agrees("finalTraceLog", read("finalTrace", "get_trace_log", {}))),
            "live hygiene tracepoint fired again after resuming")
    require(next(phase, None) is None and ids == consumed, "unaccounted live hygiene tools or request IDs")
    return {**stage, "source": str(source), "lines": {"throw": throw_line, "barrier": barrier_line, "trace": trace_line},
            "tracepointId": trace_id, "traceIterations": logged, "completions": [first, second]}


def _owner_tools(c):
    calls = c.calls
    names = [frame["params"]["name"] for _, frame in calls]
    start_index = 9
    running_index = start_index + 1
    while names[running_index] == "get_output":
        c.success(calls[running_index], {})
        running_index += 1
    phase_start = running_index + 3
    c.sequence([
        "add_breakpoint", "add_breakpoint", "list_breakpoints", "debug_hygiene_preflight",
        "list_breakpoints", "debug_hygiene_preflight", "list_breakpoints", "debug_hygiene_preflight",
        "list_breakpoints", "start_debug", *(["get_output"] * (running_index - start_index - 1)),
        "get_debug_state", "cleanup_processes", "get_debug_state", *names[phase_start:-1], "terminate_debug",
    ])
    first, sibling = (c.path_type(call[1]["params"]["arguments"]["file"]) for call in calls[:2])
    cwd = c.path_type(calls[9][1]["params"]["arguments"]["cwd"])
    require(first == cwd / "Program.cs" and sibling == cwd / "Sibling.cs", "hygiene did not address two staged files")
    for path, call in zip((first, sibling), calls[:2], strict=True):
        raw_path = call[1]["params"]["arguments"]["file"]
        require(c.path_type(raw_path) == path and data_of(c.success(call, {"file": raw_path, "line": 1}))["line"] == 1,
                "hygiene fixture could not set an independent breakpoint")
    for index, expected in zip((2, 4, 6, 8), ([1, 1], [1, 1], [0, 1], [0, 0]), strict=True):
        points = data_of(c.success(calls[index], {}))
        actual = []
        for path in (first, sibling):
            lines = [item["line"] for file, items in points.items() if c.path_type(file) == path for item in items]
            require(all(line == 1 for line in lines), "unexpected breakpoint line in hygiene scope")
            actual.append(len(lines))
        require(actual == expected, "hygiene changed the wrong breakpoint set")
    stage = c.stage
    file = calls[0][1]["params"]["arguments"]["file"]
    disabled = data_of(c.success(calls[3], {"file": file, "clear_breakpoints": False, "clear_trace_log": False,
                                             "clear_exception_filters": False}))
    scoped = data_of(c.success(calls[5], {"file": file}))
    reset = data_of(c.success(calls[7], {"file": calls[1][1]["params"]["arguments"]["file"]}))
    require(disabled == stage["hygieneDisabled"] and disabled["status"] == "FAIL" and
            scoped == stage["hygieneScoped"] and scoped["status"] == reset["status"] == "PASS" and
            scoped["cleared"]["breakpoints"] == 1, "hygiene disabled/scoped/reset outcomes disagree")
    target, facts_request = c.launched(calls[start_index], calls[running_index])
    launch, = c.stages["launches"]
    adapter = c.process(launch["osProcess"]["parent"])
    adapter_image = c.path_type(adapter["image"])
    argv = c.record["command"]
    require(argv.count("--debugger") == 1 and adapter["role"] == "adapter" and
            c.path_type(argv[argv.index("--debugger") + 1]) == adapter_image and
            adapter_image.name == c.record["identity"]["stockAdapter"] and
            _near_birth(_lifetime(adapter), _lifetime(launch["osProcess"]["parent"])),
            "the owned fixture was not launched under the captured stock adapter")
    c.ancestry(adapter)
    status = data_of(c.success(calls[running_index + 1], {"force": False}))
    state = c.success(calls[running_index + 2], {})
    require(status == stage["nonmutatingCleanup"] and status["action"] == "status" and
            status.get("terminated", 0) == 0 and state_event(state) == "running" and
            data_of(state)["debuggeePid"] == target[0], "read-only cleanup changed the owned session")
    phase = calls[phase_start:-1]
    environment = calls[start_index][1]["params"]["arguments"]["env"]
    hygiene = None
    if "hygieneExplicit" in stage:
        hygiene = _explicit_hygiene(c, phase, file, launch, environment)
    else:
        require(not phase and "NCD037_HYGIENE_ORACLE_DIR" not in environment and
                not any(name.startswith(f"{_HYGIENE_ORACLE}/") for name in c.record["evidence"]),
                "missing hygieneExplicit stage for a live hygiene capture")
    result = c.exchange(calls[-1], {}, stage["terminateReply"])
    require(_lifetime(stage["terminatedIdentity"]) == target, "terminate exit does not identify the exact owned target")
    kind = owner_termination_kind(result, stage["targetExitedBeforeEof"] is True, released=not c.native)
    if kind == "terminal-reply":
        require(state_event(result[1]) == data_of(result[1]).get("state"), "contradictory terminal state")
    else:
        require("success" not in result[1], "stale released error also claims a successful outcome")
    if c.old_abort:
        require(kind == "released-stale-error-after-exit" and "terminationDisposition" not in stage,
                "historical observer aborted without the exact released termination error")
    if "terminationDisposition" in stage:
        require(stage["terminationDisposition"] == kind, "recorded termination disposition contradicts raw reply")
    return c.trace(calls, target=target, fixtureFactsRequestId=facts_request, terminationDisposition=kind,
                   terminationReply=result[1], targetExitedBeforeEof=True,
                   observerAbort=OLD_ABORT if c.old_abort else None, stockAdapter=adapter,
                   hygieneExplicit=hygiene)


def _startup_failure(c):
    before, start, after = calls = c.sequence(["get_debug_state", "start_debug", "get_debug_state"])
    stage = c.stage
    startup.require_no_session(c.success(before, {}, stage["stateBefore"]), cold=True)
    args = start[1]["params"]["arguments"]
    marker, = args["args"]
    require(marker.startswith("startup-refusal-") and args["pre_build"] is False, "wrong controlled refusal request")
    rows = c.transcript(startup.TRANSCRIPT)
    gate = only_entry(rows, "configuration-refusal-held")
    held = rows[:rows.index(gate) + 1]
    release_code = stage.get("releaseCode")
    identity = c.record["identity"]
    historical = (identity["runId"], identity["attempt"], identity["sourceSha"]) in {
        (47572948015, 1, "b3655eda9f22388ef65b4eca55e91fc92137c622"),
        (47584377323, 1, "45fd0ce27fe8eca71b1ea6cc35a1caf9f5c9ba66"),
    }
    require(release_code is not None or historical, "missing post-admission startup refusal evidence")
    seq = startup.require_refused_wire(held, rows, args["program"], args["cwd"], marker,
                                       platform=c.platform, release_code=release_code)
    request_id = start[1]["id"]
    c.exchange(start)
    reply = c.replies[request_id][1]
    require(seq == stage["dapRefusalSequence"] and stage["heldRequest"] == gate and
            stage["startRequestId"] == request_id and
            stage["startReply"] == {key: value for key, value in reply.items() if key != "direction"} and
            startup.require_mcp_refusal(reply, request_id, release_code=release_code) == stage["startupError"],
            "post-adapter refusal does not match the original MCP and DAP requests")
    state = startup.require_no_session(c.success(after, {}, stage["stateAfter"]))
    require(state == stage["publicStateAfter"] and stage["peer"] == c.peer and
            not any(row["role"] == "fixture" for row in c.processes), "refused startup left a fixture or a public session")
    chain = stage["chain"]
    require(chain[0] == stage["adapter"] and chain[-1] == stage["root"] and
            all(_lifetime(child["parent"]) == _lifetime(parent) for child, parent in zip(chain, chain[1:])) and
            all(row in stage["newLifetimes"] for row in chain), "refused startup lost its original owner chain")
    for row in stage["newLifetimes"]:
        c.ancestry(row)
    require(all(_lifetime(row) in {_lifetime(sample) for sample in stage["newLifetimes"]}
                for row in stage["remainingBeforeEof"]), "unaccounted lifetime after startup refusal")
    _controlled(c, only_entry(rows, "startup"), _lifetime(stage["adapter"]))
    return c.trace(calls, dapSequence=seq, held=gate, ownerChain=chain, releaseCode=release_code,
                   remainingBeforeEof=stage["remainingBeforeEof"], startupError=stage["startupError"])


def _controlled(c, transcript_row, identity):
    pid, ticks = transcript_row["processId"], transcript_row["processStartTimeUtcTicks"]
    row = c.process(identity)
    require(type(pid) is int and type(ticks) is int and pid == identity[0] and row["role"] == "adapter" and
            c.path_type(row["image"]).name == c.controlled_image and
            abs((ticks - 621355968000000000) / 10000 - identity[1] * 1000) <= BIRTH_TOLERANCE_MS and
            _near_birth(identity, _lifetime(row)), "controlled transcript disagrees with original OS PID/birth")
    c.ancestry(row)
    return row


def _overlap(c):
    start, stop = calls = c.sequence(["start_debug", "stop_debug"])
    stage = c.stage
    require(data_of(c.success(start, body=stage["start"]))["success"] is True and
            stop[1]["params"]["arguments"] == {}, "controlled stop did not follow a successful launch")
    stop_id = stop[1]["id"]
    notices = [(index, frame) for index, frame in enumerate(c.frames) if frame.get("method") == "notifications/cancelled"]
    require(len(notices) == 1, "expected exactly one cancellation for controlled stop")
    cancel_pos, cancel = notices[0]
    require(c.replies[start[1]["id"]][0] < stop[0] < cancel_pos and
            cancel == {"direction": "sent", "jsonrpc": "2.0", "method": "notifications/cancelled",
                       "params": {"requestId": stop_id}} and
            (stop_id not in c.replies or cancel_pos < c.replies[stop_id][0]),
            "stop/cancel order or request ID differs")
    result = stop_overlap_reply([row for row in c.frames[stop[0] + 1:] if row["direction"] == "received"], stop_id)
    require(result == stage["stop"] and result["kind"] in {"eof-without-reply", "cancelled", "success"},
            "stop disposition differs from raw wire or reports an unexpected failure")
    rows = c.transcript("controlled-dap.jsonl")
    entered, spawned = only_entry(rows, "startup"), only_entry(rows, "descendant")
    adapter, child = _lifetime(stage["adapter"]), _lifetime(stage["child"])
    sample = stage.get("stopReplySample")
    release_count = stage.get("releaseFrameCount")
    if release_count is not None:
        require(type(release_count) is int and cancel_pos < release_count <= len(c.frames),
                "The stop release boundary does not follow the matching cancellation")
    sampled_reply = (isinstance(sample, dict) and
                     set(sample) == {"requestId", "frameIndex", "child", "childGone", "releaseObserved"} and
                     type(sample["requestId"]) is int and sample["requestId"] == stop_id and
                     type(sample["frameIndex"]) is int and stop_id in c.replies and
                     sample["frameIndex"] == c.replies[stop_id][0] and _lifetime(sample["child"]) == child and
                     type(sample["childGone"]) is bool and release_count is not None and
                     sample["releaseObserved"] is (sample["frameIndex"] >= release_count))
    if result["kind"] == "success":
        require(sampled_reply and sample["childGone"] is True and sample["releaseObserved"] is True,
                "The stop success lacks the exact child exit sample at reply receipt after release")
    elif sample is not None:
        require(sampled_reply, "The stop reply sample does not match the exact request and child")
    outer, inner = _controlled(c, entered, adapter), _controlled(c, spawned, child)
    require(entered["simpleControlledTree"] is True and _lifetime(inner["parent"]) == adapter and
            c.path_type(outer["image"]) == c.path_type(inner["image"]), "wrong controlled adapter/child tree")
    disconnect = only_entry(rows, "request", "disconnect")
    response = only_entry(rows, "disconnect-response")
    seq = disconnect["sequence"]
    wire = startup._wire(disconnect, "request", seq)["arguments"]
    require(type(seq) is int and seq > 0 and seq == stage["disconnectSequence"] == response["sequence"] and
            wire == json.loads(disconnect["arguments"]) and wire.get("terminateDebuggee") is True and
            wire.get("restart", False) is False and rows.index(entered) < rows.index(spawned) <
            rows.index(disconnect) < rows.index(response) and stage["writerClosedBeforeRelease"] is True and
            stage["ownedTerminated"] is True, "held disconnect was not released after input EOF and settled")
    samples = [stage["decoyBefore"], stage["decoyAfter"]]
    c.witness("overlap-decoy", samples)
    before, after = samples
    decoy = stage.get("decoyIdentity")
    external = (_lifetime(decoy) not in c.by_identity and decoy["pid"] == before["pid"] and
                abs(decoy["birth"] * 1000 - before["startedUnixMs"]) <= BIRTH_TOLERANCE_MS
                if decoy is not None else not any(key[0] == before["pid"] for key in c.by_identity))
    require(type(before["pid"]) is int and before["pid"] > 0 and before["pid"] == after["pid"] and
            external and type(before["startedUnixMs"]) is int and
            before["startedUnixMs"] > 0 and before["startedUnixMs"] == after["startedUnixMs"] and
            type(before["sequence"]) is type(after["sequence"]) is int and
            [before["sequence"], after["sequence"]] == [1, 2] and
            before["debuggerAttached"] is after["debuggerAttached"] is False and
            stage["decoyExit"] == {"exitCode": 0, "forced": False},
            "the same detached decoy did not answer after teardown and exit naturally")
    return c.trace(calls, adapter=adapter, child=child, cancellation=cancel, stop=result,
                   stopReplySample=sample, releaseFrameCount=release_count, dapSequence=seq,
                   disconnect=disconnect, dapAcknowledgement=response, writerClosedBeforeRelease=True,
                   ownedTerminated=True, decoySamples=samples, decoyExit=stage["decoyExit"])


_REPLAY = {"full": _cold, "mux": _mux, "attach": _attach, "cleanup": _cleanup,
           "owner-tools": _owner_tools, "startup-failure": _startup_failure, "stop-overlap": _overlap}


def _managed(path, required):
    root = ElementTree.parse(path).getroot()
    require(root.tag.rsplit("}", 1)[-1] == "TestRun", "managed retry input is not a VSTest TRX run")
    rows = root.findall("./{*}Results/{*}UnitTestResult")
    results = {}
    for method, expected_count in required.items():
        owner = ("DebugAdapter.LinuxClrAttachPipeLeaseTests" if method in LINUX_ATTACH else
                 "ModernMcp.RegistryShutdownContractTests")
        name_prefix = f"NetCoreDbg.Mcp.Stateless.Tests.{owner}.{method}"
        matched = [(row.attrib["testName"], row.attrib["outcome"]) for row in rows
                   if row.attrib["testName"].split("(", 1)[0] == name_prefix]
        require(len(matched) == expected_count and all(value == "Passed" for _, value in matched),
                f"managed retry evidence does not pass every exact case of {method}")
        if argument := WINDOWS_THEORIES.get(method):
            variants = {match.group(1).lower() for name, _ in matched
                        if (match := re.search(rf"\({argument}:\s*(true|false)\)$", name, re.IGNORECASE))}
            require(variants == {"false", "true"}, f"missing one of the two exact retry orderings for {method}")
        results.update(matched)
    return results


def prove_ownership(output: Path, identity: dict) -> dict:
    """Return raw traces and explicit unproved inputs; reject malformed or mismatched evidence."""
    platform = identity.get("platform")
    require(platform in {"linux-x64", "windows-x64"} and identity.get("card") == "NCD-037" and
            identity.get("journey") == "compound", "wrong NCD-037 compound install identity")
    result = replay_ownership(output, identity)
    managed = {"managed/attach.trx": WINDOWS_ATTACH if platform == "windows-x64" else LINUX_ATTACH}
    if platform == "windows-x64":
        managed["managed/cleanup.trx"] = WINDOWS_CLEANUP
    result["request"]["managedRetry"] = list(managed)
    result["actual"]["managedRetry"] = retry = {}
    for name, required in managed.items():
        path = output / name
        if not path.is_file():
            result["gaps"].append({"path": name, "error": "missing same-job managed retry evidence"})
            continue
        try:
            retry[name] = _managed(path, required)
        except (OSError, KeyError, ElementTree.ParseError, ValueError) as error:
            raise ValueError(f"{name}: {error}") from error
    return result


def replay_ownership(output: Path, identity: dict) -> dict:
    """Rebuild installed ownership observations without relying on managed test receipts."""
    platform = replay_platform(identity)
    require((identity.get("card") == "NCD-007" or
             (platform in STANDALONE and identity.get("card") == "NCD-037"))
            and identity.get("journey") == "compound", "wrong installed ownership identity")
    traces = {}
    gaps = []
    seen = set()
    for side in ("reference", "candidate"):
        trace = traces[side] = {}
        for scope, replay in _REPLAY.items():
            try:
                capture = _Capture(output, scope, side, identity)
                require(capture.anchor not in seen, "repeated peer lifetime across isolated scopes")
                seen.add(capture.anchor)
                trace[scope] = replay(capture)
                if (scope == "attach" and capture.native and linux_attach_retry(platform)
                        and trace[scope]["retainedRetry"] is None):
                    gaps.append({"path": (capture.raw / _ATTACH_RETRY_RAW).relative_to(output).as_posix(),
                                 "error": _ATTACH_RETRY_GAP})
                if scope == "owner-tools" and trace[scope]["hygieneExplicit"] is None:
                    gaps.append({"path": (capture.raw / _HYGIENE_ORACLE).relative_to(output).as_posix(),
                                 "error": _HYGIENE_GAP})
                if scope == "startup-failure" and trace[scope]["releaseCode"] is None:
                    gaps.append({"path": capture.files[startup.TRANSCRIPT],
                                 "error": "historical startup capture has no post-admission refusal code"})
                if capture.old_abort:
                    gaps.append({"path": capture.files["observation.json"], "error": OLD_ABORT})
            except (OSError, KeyError, TypeError, AttributeError, ValueError, IndexError) as error:
                raise ValueError(f"{scope}/{side}: {error}") from error
    return {"request": {"platform": platform, "scopes": list(_REPLAY)},
            "reference": traces["reference"], "actual": traces["candidate"], "gaps": gaps}
