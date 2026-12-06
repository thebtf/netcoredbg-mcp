"""Offline replay and semantic mutations of the NCD-037 hosted originals."""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
from xml.etree import ElementTree

import pytest

from . import native_lifecycle_acceptance_ownership as ownership


ARCHIVED_RUN = "47572948015-1"
RELEASED_DEATH = "netcoredbg process died — pending request cancelled"


def _original(platform):
    root = Path(__file__).resolve().parents[1]
    work = root.parent.parent if root.parent.name == "wt" else root / ".work"
    original = work / "runs" / "NCD-037" / ARCHIVED_RUN / platform / "original"
    if not original.is_dir():
        pytest.skip(f"The original hosted {ARCHIVED_RUN}/{platform} capture is not present")
    return original, json.loads((original / "summary.json").read_bytes())["identity"]


class _Mutation:
    def __init__(self, monkeypatch, original, scope, side):
        self.root = original / "scopes" / scope
        self.raw = self.root / "raw" / side
        self.side_path = self.root / "sides" / f"{side}.json"
        self.record = json.loads(self.side_path.read_bytes())
        self.overrides = {}
        original_read = Path.read_bytes

        def read(path):
            if path in self.overrides:
                return self.overrides[path]
            return original_read(path)

        monkeypatch.setattr(Path, "read_bytes", read)
        monkeypatch.setattr(ownership, "sha256", lambda path: hashlib.sha256(path.read_bytes()).hexdigest())

    def replace(self, name, obj):
        self.replace_bytes(name, (json.dumps(obj, ensure_ascii=False) + "\n").encode())

    def replace_bytes(self, name, body):
        self.overrides[self.raw / name] = body
        self.record["evidence"][name] = hashlib.sha256(body).hexdigest()
        self.overrides[self.side_path] = json.dumps(self.record).encode()

    def edit(self, name, update):
        obj = json.loads((self.raw / name).read_bytes())
        update(obj)
        self.replace(name, obj)

    def replace_stage(self, key, update):
        self.edit("cleanup.json", lambda raw: update(raw["stages"][key]))
        self.edit("observation.json", lambda raw: update(raw.get("stages", raw)[key]))

    def replace_tool_reply(self, name, value):
        def update(frames):
            request_id, = (row["id"] for row in frames if row.get("method") == "tools/call" and
                           row["params"]["name"] == name)
            reply, = (row["result"] for row in frames if row.get("id") == request_id and row["direction"] == "received")
            reply["content"][0]["text"] = json.dumps(value)
            if "structuredContent" in reply:
                reply["structuredContent"] = value
        self.edit("frames.json", update)


@pytest.mark.parametrize("platform", ["windows", "linux"])
def test_originals_replay_preserves_controlled_released_error_and_named_gaps(platform):
    original, identity = _original(platform)
    traces = ownership.prove_ownership(original, identity)
    released = traces["reference"]["owner-tools"]
    native = traces["actual"]["owner-tools"]
    assert (released["terminationReply"]["error"], released["terminationReply"]["state"],
            released["terminationDisposition"], native["terminationDisposition"]) == (
                RELEASED_DEATH, "running", "released-stale-error-after-exit", "terminal-reply")
    assert released["exchanges"][-1]["reply"]["id"] == released["exchanges"][-1]["request"]["id"]
    assert released["targetExitedBeforeEof"] and native["targetExitedBeforeEof"]
    assert released["hygieneExplicit"] is None and native["hygieneExplicit"] is None
    expected_paths = {"scopes/owner-tools/raw/reference/observation.json", "managed/attach.trx",
                      *(f"scopes/startup-failure/raw/{side}/startup-failure-dap.jsonl"
                        for side in ("reference", "candidate"))}
    assert {gap["path"] for gap in traces["gaps"] if "omitted live hygieneExplicit" in gap["error"]} == {
        "scopes/owner-tools/raw/reference/witnesses/hygiene-oracle",
        "scopes/owner-tools/raw/candidate/witnesses/hygiene-oracle",
    }
    expected_paths.update(f"scopes/owner-tools/raw/{side}/witnesses/hygiene-oracle" for side in ("reference", "candidate"))
    if platform == "windows":
        expected_paths.add("managed/cleanup.trx")
    assert {gap["path"] for gap in traces["gaps"]} == expected_paths


def test_rehashed_mux_wrong_agent_is_rejected(monkeypatch):
    original, identity = _original("linux")
    mutation = _Mutation(monkeypatch, original, "mux", "candidate")

    def change(frames):
        frame = next(row for row in frames if row.get("params", {}).get("name") == "cleanup_processes")
        frame["params"]["_meta"]["muxSessionId"] = "agent-A"

    mutation.edit("frames.json", change)
    with pytest.raises(ValueError, match="cleanup_processes request .*mux identity"):
        ownership.prove_ownership(original, identity)


def test_rehashed_external_pid_reuse_is_rejected_even_if_both_reports_agree(monkeypatch):
    original, identity = _original("linux")
    mutation = _Mutation(monkeypatch, original, "attach", "candidate")
    sample = json.loads((mutation.raw / "witnesses/attach-oracle/sample-3.json").read_bytes())
    sample["startedUnixMs"] += 4000
    mutation.replace("witnesses/attach-oracle/sample-3.json", sample)
    mutation.replace_stage("attach", lambda stage: stage.update(afterPassiveStop=sample))
    with pytest.raises(ValueError, match="process birth disagrees"):
        ownership.prove_ownership(original, identity)


def test_rehashed_report_cannot_hide_owned_cleanup_survivor(monkeypatch):
    original, identity = _original("linux")
    mutation = _Mutation(monkeypatch, original, "cleanup", "candidate")

    def change(stage):
        stage["attempts"][0]["remainingDescendants"].append(stage["target"])

    mutation.replace_stage("cleanup", change)
    with pytest.raises(ValueError, match="owned process survived exact cleanup scope"):
        ownership.prove_ownership(original, identity)


@pytest.mark.parametrize("side,error", [("candidate", RELEASED_DEATH), ("reference", "some other adapter error")])
def test_stale_error_requires_exact_released_peer_and_message(monkeypatch, side, error):
    original, identity = _original("linux")
    mutation = _Mutation(monkeypatch, original, "owner-tools", side)
    changed = {"state": "running", "error": error}
    mutation.replace_stage("ownerTools", lambda stage: stage.update(terminateReply=changed))
    mutation.replace_tool_reply("terminate_debug", changed)
    with pytest.raises(ValueError, match="Unexpected terminate reply"):
        ownership.prove_ownership(original, identity)


def test_rehashed_released_exit_from_another_birth_is_rejected(monkeypatch):
    original, identity = _original("linux")
    mutation = _Mutation(monkeypatch, original, "owner-tools", "reference")

    def change(stage):
        stage["terminatedIdentity"]["birth"] += 0.01

    mutation.replace_stage("ownerTools", change)
    with pytest.raises(ValueError, match="exit does not identify the exact owned target"):
        ownership.prove_ownership(original, identity)


def test_rehashed_refusal_for_wrong_dap_request_is_rejected(monkeypatch):
    original, identity = _original("linux")
    mutation = _Mutation(monkeypatch, original, "startup-failure", "candidate")
    name = "startup-failure-dap.jsonl"
    rows = [json.loads(row) for row in (mutation.raw / name).read_bytes().splitlines()]
    refusal, = (row for row in rows if row.get("kind") == "response" and row.get("command") == "configurationDone")
    raw = json.loads(refusal["rawPayload"])
    raw["request_seq"] += 1
    refusal["rawPayload"] = json.dumps(raw)
    value = ("\n".join(json.dumps(row) for row in rows) + "\n").encode()
    mutation.replace_bytes(name, value)
    with pytest.raises(ValueError, match="DAP transcript record disagrees"):
        ownership.prove_ownership(original, identity)


def test_rehashed_stop_cancellation_must_acknowledge_the_held_request(monkeypatch):
    original, identity = _original("linux")
    mutation = _Mutation(monkeypatch, original, "stop-overlap", "candidate")

    def change(frames):
        cancellation, = (row for row in frames if row.get("method") == "notifications/cancelled")
        cancellation["params"]["requestId"] -= 1

    mutation.edit("frames.json", change)
    with pytest.raises(ValueError, match="stop/cancel order or request ID differs"):
        ownership.prove_ownership(original, identity)


@pytest.mark.parametrize("case", ["missing", "child-live", "wrong-birth", "wrong-reply", "before-release", "settled"])
def test_stop_success_requires_contemporaneous_exit_of_exact_child(monkeypatch, case):
    original, identity = _original("linux")
    mutation = _Mutation(monkeypatch, original, "stop-overlap", "reference")
    frames = json.loads((mutation.raw / "frames.json").read_bytes())
    index, reply = next((i, row) for i, row in enumerate(frames)
                        if row.get("id") == frames[-1]["id"] and row["direction"] == "received")
    reply.pop("error", None)
    reply["result"] = {"isError": False, "content": [{"type": "text", "text": json.dumps(
        {"data": {"success": True}, "state": "idle"})}]}
    mutation.replace("frames.json", frames)

    def change(stage):
        stage["stop"] = {"kind": "success", "reply": reply}
        stage["releaseFrameCount"] = index + (case == "before-release")
        if case != "missing":
            child = list(stage["child"])
            if case == "wrong-birth":
                child[1] += 1
            stage["stopReplySample"] = {"requestId": reply["id"] + (case == "wrong-reply"),
                                        "frameIndex": index, "child": child,
                                        "childGone": case != "child-live", "releaseObserved": case != "before-release"}

    mutation.replace_stage("stopOverlap", change)
    if case == "settled":
        trace = ownership._overlap(ownership._Capture(original, "stop-overlap", "reference", identity))
        assert trace["stopReplySample"]["childGone"] is True
    else:
        with pytest.raises(ValueError, match="stop success lacks"):
            ownership._overlap(ownership._Capture(original, "stop-overlap", "reference", identity))


def test_rehashed_decoy_reply_from_replacement_lifetime_is_rejected(monkeypatch):
    original, identity = _original("linux")
    mutation = _Mutation(monkeypatch, original, "stop-overlap", "reference")
    witness = "witnesses/overlap-decoy/sample-2.json"
    replacement = json.loads((mutation.raw / witness).read_bytes())
    replacement["startedUnixMs"] += 1
    mutation.replace(witness, replacement)
    mutation.replace_stage("stopOverlap", lambda stage: stage.update(decoyAfter=replacement))
    with pytest.raises(ValueError, match="same detached decoy"):
        ownership.prove_ownership(original, identity)


def _hosted_hygiene(platform):
    previous, _ = _original(platform)
    original = previous.parents[2] / "47578083225-1" / platform / "original"
    if not original.is_dir():
        pytest.skip(f"The hosted 47578083225-1/{platform} capture is not present")
    return original, json.loads((original / "summary.json").read_bytes())["identity"]


@pytest.mark.parametrize("platform", ["windows", "linux"])
@pytest.mark.parametrize("side", ["reference", "candidate"])
def test_hosted_live_hygiene_replays_peer_specific_breakpoint_projection(platform, side):
    original, identity = _hosted_hygiene(platform)
    capture = ownership._Capture(original, "owner-tools", side, identity)
    assert ownership._owner_tools(capture)["hygieneExplicit"]["completions"][1]["sequence"] == 2


@pytest.mark.parametrize("case", ["trace-omitted", "foreign-line", "foreign-source", "duplicate", "native-extra"])
def test_hosted_live_hygiene_rejects_wrong_breakpoint_projection(monkeypatch, case):
    original, identity = _hosted_hygiene("linux")
    side = "candidate" if case == "native-extra" else "reference"
    mutation = _Mutation(monkeypatch, original, "owner-tools", side)
    capture = ownership._Capture(original, "owner-tools", side, identity)
    request_id, = capture.stage["hygieneExplicit"]["requestIds"]["beforeBreakpoints"]

    def change(frames):
        reply = next(row["result"] for row in frames
                     if row.get("id") == request_id and row["direction"] == "received")
        item = reply["content"][0]
        body = json.loads(item["text"])
        points = body.get("data", body)
        source, = points
        entries = points[source]
        if case == "trace-omitted":
            entries.pop(0)
        elif case == "foreign-source":
            points[source.replace("Program.cs", "Sibling.cs")] = [entries[-1]]
        elif case == "foreign-line":
            entries.append({"line": 1})
        elif case == "native-extra":
            entries.append({"line": entries[0]["line"] + 5})
        else:
            entries.append(entries[-1])
        item["text"] = json.dumps(body)
        if "structuredContent" in reply:
            reply["structuredContent"] = body

    mutation.edit("frames.json", change)
    with pytest.raises(ValueError, match="breakpoint projection"):
        ownership._owner_tools(ownership._Capture(original, "owner-tools", side, identity))


def _append_exchange(frames, request_id, name, arguments, body):
    frames.extend([
        {"direction": "sent", "id": request_id, "jsonrpc": "2.0", "method": "tools/call",
         "params": {"name": name, "arguments": arguments}},
        {"direction": "received", "id": request_id, "jsonrpc": "2.0",
         "result": {"isError": False, "content": [{"type": "text", "text": json.dumps(body)}]}},
    ])


@pytest.fixture
def hygiene_archive(tmp_path):
    import asyncio
    from typing import cast

    from .native_lifecycle_hygiene import observe_explicit_hygiene
    from .native_lifecycle_launch import Peer
    from .test_native_lifecycle_hygiene import OfflinePeer

    root = tmp_path / "fixture-run"
    cwd, oracle = root / "project", root / "hygiene-oracle"
    cwd.mkdir(parents=True)
    oracle.mkdir()
    program = cwd / "NativePauseApp.dll"
    identity: dict = {"hostSha256": "installed-host", "controlledAdapter": "ControlledDapAdapter.exe",
                "stockAdapter": "netcoredbg.exe", "platform": "windows-x64"}
    entry = str(root / "NetCoreDbg.Mcp.Stateless.exe")
    debugger = str(root / "stock" / "netcoredbg.exe")
    peer_row = {"pid": 10, "birth": 2999.0, "parent": [9, 2998.0], "role": "peer", "image": entry}
    adapter = {"pid": 11, "birth": 3000.0, "parent": [10, 2999.0], "role": "adapter", "image": debugger}
    target = {"pid": 12, "birth": 3001.0, "parent": [11, 3000.0], "role": "fixture", "image": "dotnet.exe"}
    facts = {"generation": "one-owned-generation", "pid": target["pid"], "startedUnixMs": 3001000,
             "cwd": str(cwd), "argv": [str(program)]}
    facts_line = ownership.FACTS_PREFIX + json.dumps(facts)
    launch = {**facts, "birth": target["birth"], "osProcess": target, "state": "running",
              "program": str(program), "factsLine": facts_line}
    env = {"NCD037_FACTS": facts["generation"], "NCD037_HYGIENE_ORACLE_DIR": str(oracle)}
    frames = []

    class RecordingPeer(OfflinePeer):
        async def call(self, tool, arguments):
            request_id = self.next_id
            is_error, body = await super().call(tool, arguments)
            if tool == "get_debug_state":
                body["data"].update(debuggeeAlive=True, currentThreadId=7 if self.reason else None)
            _append_exchange(frames, request_id, tool, arguments, body)
            return is_error, body

    peer = RecordingPeer(cwd, oracle, launch, "native", "")
    source, sibling = {"file": str(peer.source)}, {"file": str(cwd / "Sibling.cs")}
    point = {"line": 1}
    both = {source["file"]: [point], sibling["file"]: [point]}
    disabled = {"status": "FAIL"}
    scoped = {"status": "PASS", "cleared": {"breakpoints": 1}}
    status = {"action": "status", "terminated": 0}
    running = {"state": "running", "debuggeePid": target["pid"]}
    for request_id, (name, args, body) in enumerate([
        ("add_breakpoint", {**source, **point}, point), ("add_breakpoint", {**sibling, **point}, point),
        ("list_breakpoints", {}, both),
        ("debug_hygiene_preflight", {**source, "clear_breakpoints": False, "clear_trace_log": False,
                                    "clear_exception_filters": False}, disabled),
        ("list_breakpoints", {}, both), ("debug_hygiene_preflight", source, scoped),
        ("list_breakpoints", {}, {sibling["file"]: [point]}), ("debug_hygiene_preflight", sibling, scoped),
        ("list_breakpoints", {}, {}),
        ("start_debug", {"cwd": str(cwd), "program": str(program), "env": env}, {"success": True}),
        ("get_output", {}, {"output": facts_line}), ("get_debug_state", {}, running),
        ("cleanup_processes", {"force": False}, status), ("get_debug_state", {}, running),
    ], 1):
        _append_exchange(frames, request_id, name, args, body)
    peer.next_id = len(frames) // 2 + 1
    hygiene = {}
    asyncio.run(observe_explicit_hygiene(cast("Peer", peer), program, cwd, launch, hygiene, oracle=oracle))
    terminated = {"state": "terminated", "success": True}
    _append_exchange(frames, peer.next_id, "terminate_debug", {}, terminated)
    stage = {"hygieneDisabled": disabled, "hygieneScoped": scoped, "nonmutatingCleanup": status,
             "hygieneExplicit": hygiene, "terminateReply": terminated, "targetExitedBeforeEof": True,
             "terminationDisposition": "terminal-reply", "terminatedIdentity": target}
    stages = {"launches": [launch], "ownerTools": stage}
    eof = {"stdout_eof": True, "exit_code": 0, "escalated": False, "residual_stdout": ""}
    scope = tmp_path / "scopes" / "owner-tools"
    raw, sides = scope / "raw" / "candidate", scope / "sides"
    witness = raw / "witnesses" / "hygiene-oracle"
    witness.mkdir(parents=True)
    sides.mkdir()
    (witness / "Program.cs").write_bytes(peer.source.read_bytes())
    for path in oracle.iterdir():
        (witness / path.name).write_bytes(path.read_bytes())
    identity["fixtureSources"] = {"Program.cs": ownership.sha256(witness / "Program.cs")}
    for name, value in {
        "frames.json": frames,
        "observation.json": {"platform": identity["platform"], "peer": "native", "journey": "owner-tools",
                             "ownerTools": stage, "eof": {"exit_code": 0, "remaining": 0}},
        "cleanup.json": {"stages": stages, "peerIdentity": peer_row, "observedProcesses": [peer_row, adapter, target],
                         "eof": eof, "remaining": [], "failure": None},
    }.items():
        (raw / name).write_bytes(json.dumps(value).encode())
    record = {"identity": identity, "label": "candidate", "journey": "owner-tools", "peer": "native",
              "entrySha256": identity["hostSha256"], "entry": entry, "command": ["--debugger", debugger],
              "outcome": {"passed": True}, "capture": {"peerIdentity": {"pid": 10, "birth": 2999.0},
                                                       "observerIdentity": [9, 2998.0], "eof": eof},
              "evidence": {path.relative_to(raw).as_posix(): ownership.sha256(path)
                           for path in raw.rglob("*") if path.is_file()}}
    (sides / "candidate.json").write_bytes(json.dumps(record).encode())
    return tmp_path, identity, hygiene


def _replay_hygiene(root, identity):
    return ownership._owner_tools(ownership._Capture(root, "owner-tools", "candidate", identity))


def test_live_hygiene_replays_scoped_clear_without_losing_owned_termination(hygiene_archive):
    root, identity, stage = hygiene_archive
    trace = _replay_hygiene(root, identity)
    assert (trace["hygieneExplicit"]["completions"], trace["hygieneExplicit"]["traceIterations"],
            trace["targetExitedBeforeEof"]) == ([stage["firstCompletion"], stage["secondCompletion"]], [20], True)


@pytest.mark.parametrize("spoof", ["arguments", "boolean", "tool", "same-tool-id", "early", "missing-stage"])
def test_rehashed_hygiene_cannot_reassign_explicit_clear_wire(monkeypatch, hygiene_archive, spoof):
    root, identity, stage = hygiene_archive
    mutation = _Mutation(monkeypatch, root, "owner-tools", "candidate")
    ids = stage["requestIds"]
    if spoof == "same-tool-id":
        mutation.replace_stage("ownerTools", lambda owner: owner["hygieneExplicit"]["requestIds"].update(
            beforeStack=ids["afterStack"], afterStack=ids["beforeStack"]))
        reason = "wrong or out-of-order live hygiene request ID"
    elif spoof == "missing-stage":
        mutation.replace_stage("ownerTools", lambda owner: owner.pop("hygieneExplicit"))
        reason = "missing hygieneExplicit stage"
    else:
        def change(frames):
            index = next(i for i, row in enumerate(frames)
                         if row["id"] == ids["clearExplicit"][0] and row["direction"] == "sent")
            params = frames[index]["params"]
            if spoof == "tool":
                params["name"] = "clear_breakpoints"
            elif spoof == "early":
                status_state = next(i + 2 for i, row in enumerate(frames)
                                    if row.get("params", {}).get("name") == "cleanup_processes")
                frames[status_state:status_state] = [frames.pop(index), frames.pop(index)]
            elif spoof == "boolean":
                params["arguments"]["clear_exception_filters"] = 1
            else:
                params["arguments"]["file"] = params["arguments"]["file"].replace("Program.cs", "Sibling.cs")

        mutation.edit("frames.json", change)
        reason = {"tool": "wrong or out-of-order live hygiene request ID",
                  "early": "do not follow the owner-tools sequence"}.get(spoof, "wrong MCP operands for live hygiene")
    with pytest.raises(ValueError, match=reason):
        _replay_hygiene(root, identity)


@pytest.mark.parametrize(("field", "replacement"), [("generation", "replacement"), ("startedUnixMs", 3001001)])
def test_rehashed_hygiene_rejects_cross_generation_oracle_completion(monkeypatch, hygiene_archive, field, replacement):
    root, identity, stage = hygiene_archive
    mutation = _Mutation(monkeypatch, root, "owner-tools", "candidate")
    sample = {**stage["secondCompletion"], field: replacement}
    mutation.replace("witnesses/hygiene-oracle/sample-2.json", sample)
    mutation.replace_stage("ownerTools", lambda owner: owner["hygieneExplicit"].update(secondCompletion=sample))
    with pytest.raises(ValueError, match="completion 2 did not come from the original fixture generation"):
        _replay_hygiene(root, identity)


def test_rehashed_hygiene_rejects_trace_that_returns_after_a_successful_clear(monkeypatch, hygiene_archive):
    root, identity, stage = hygiene_archive
    mutation = _Mutation(monkeypatch, root, "owner-tools", "candidate")
    stale = stage["beforeTraceLog"]
    mutation.replace_stage("ownerTools", lambda owner: owner["hygieneExplicit"].update(finalTraceLog=stale))

    def change(frames):
        request_id, = stage["requestIds"]["finalTrace"]
        reply, = (row["result"] for row in frames if row["id"] == request_id and row["direction"] == "received")
        reply["content"][0]["text"] = json.dumps({"state": "running", "data": stale})

    mutation.edit("frames.json", change)
    with pytest.raises(ValueError, match="tracepoint fired again after resuming"):
        _replay_hygiene(root, identity)


def test_rehashed_hygiene_source_must_match_the_original_built_fixture(monkeypatch, hygiene_archive):
    root, identity, _ = hygiene_archive
    mutation = _Mutation(monkeypatch, root, "owner-tools", "candidate")
    name = "witnesses/hygiene-oracle/Program.cs"
    source = (mutation.raw / name).read_bytes()
    mutation.replace_bytes(name, source + b"// wrong fixture source\n")
    with pytest.raises(ValueError, match="source does not match the built fixture"):
        _replay_hygiene(root, identity)


def _trx(entries):
    run = ElementTree.Element("TestRun", xmlns="http://microsoft.com/schemas/VisualStudio/TeamTest/2010")
    results = ElementTree.SubElement(run, "Results")
    for test, outcome in entries:
        ElementTree.SubElement(results, "UnitTestResult", testName=test, outcome=outcome)
    return io.BytesIO(ElementTree.tostring(run))


@pytest.mark.parametrize("outcome", ["Failed", "NotExecuted"])
def test_managed_retry_does_not_accept_a_failed_or_skipped_case(outcome):
    method, = ownership.WINDOWS_CLEANUP
    document = _trx([(f"NetCoreDbg.Mcp.Stateless.Tests.ModernMcp.RegistryShutdownContractTests.{method}", outcome)])
    with pytest.raises(ValueError, match=method):
        ownership._managed(document, ownership.WINDOWS_CLEANUP)


def test_managed_retry_distinguishes_both_target_exit_orderings():
    method = "LegacyAttach_JobDrainRetryDoesNotReplayDisconnect"
    full_name = f"NetCoreDbg.Mcp.Stateless.Tests.ModernMcp.RegistryShutdownContractTests.{method}"
    false_case = f"{full_name}(targetExitedBeforeStop: False)"
    true_case = f"{full_name}(targetExitedBeforeStop: True)"
    required = {method: 2}
    assert ownership._managed(_trx([(false_case, "Passed"), (true_case, "Passed")]), required) == {
        false_case: "Passed", true_case: "Passed"}
    with pytest.raises(ValueError, match="two exact retry orderings"):
        ownership._managed(_trx([(false_case, "Passed"), (false_case, "Passed")]), required)
