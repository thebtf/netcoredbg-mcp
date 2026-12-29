from __future__ import annotations

import asyncio
import json
from io import BytesIO, StringIO
from pathlib import PurePosixPath

import pytest
from mcp import types

from . import native_macos_guest_session as mac


def test_original_input_keeps_bytes_that_sdk_normalization_would_change():
    async def drive():
        raw = b'{"jsonrpc": "2.0", "id": 8, "result": {"name":"\\u00e9"}}\r\n'
        reader = asyncio.StreamReader()
        reader.feed_data(raw)
        reader.feed_eof()
        observed, ledger = BytesIO(), StringIO()
        wire = mac._Wire(reader, None, observed, BytesIO(), ledger)

        messages = [item async for item in wire]

        assert isinstance(messages[0].message.root, types.JSONRPCResponse)
        assert observed.getvalue() == raw
        assert json.loads(ledger.getvalue()) == ["rx", len(raw)]

    asyncio.run(drive())


def test_attachment_rejects_recycled_original_pid():
    def sample(sequence, started, attached):
        return json.dumps(dict(sequence=sequence, pid=410, startedUnixMs=started, debuggerAttached=attached)).encode()

    before = mac._attach_sample(sample(1, 2000, False), 1, False)
    with pytest.raises(ValueError, match="different lifetime"):
        mac._attach_sample(sample(2, 2001, True), 2, True, before)


def test_launch_retirement_rejects_unrelated_adapter():
    live = dict(pid=110, startedUnixMs=600, alive=True, adapterPid=111, adapterStartedUnixMs=500,
                adapterAlive=True, serverPid=109)
    identity = mac._launch_witness(json.dumps(live).encode(), 110, 600, True)
    retired = dict(live, alive=False, adapterAlive=False, adapterPid=112)

    with pytest.raises(ValueError, match="different lifetime"):
        mac._launch_witness(json.dumps(retired).encode(), 110, 600, False, identity)


def test_launch_retirement_rejects_substituted_peer():
    live = dict(pid=110, startedUnixMs=600, alive=True, adapterPid=111, adapterStartedUnixMs=500,
                adapterAlive=True, serverPid=109)
    identity = mac._launch_witness(json.dumps(live).encode(), 110, 600, True)
    retired = dict(live, alive=False, adapterAlive=False, serverPid=999)

    with pytest.raises(ValueError, match="different lifetime"):
        mac._launch_witness(json.dumps(retired).encode(), 110, 600, False, identity)


def original_session_trace(directory, *, cancel_id=2, returned_root="file:///private/project", repeated_attach=False,
                           initialize_change=None, early_eof=False, request_pid=12, reply_pid=12, cancelled_reply_in_drain=False,
                           cancelled_reply_before_cancel=False, cancelled_reply_absent=False):
    tx, rx = "tx", "rx"
    root = PurePosixPath("/private/project")
    nonce = "9264254dfb6945d8a2e46f4fd6959f4f"
    program = str(root / "fixture.dll")
    marker = "NATIVE_PAUSE_READY"
    (directory / "session-inputs.json").write_text(json.dumps(dict(
        guestProject=str(root), nonce=nonce, program=program, cwd=str(root), launchMarker=marker,
    )), encoding="utf-8")
    inputs = mac._inputs(root, nonce)
    for name, raw in inputs.items():
        (directory / name).write_bytes(raw)
    lookup = {"name": mac.SOURCE, "arguments": {"file": mac.MARKER, "line": 1, "radius": 0}}
    error = {"code": 0, "message": "Request cancelled"}
    initialize = {"protocolVersion": "2025-11-25", "capabilities": {"roots": {"listChanged": True}},
                  "clientInfo": {"name": "test-client", "version": "1"}}
    initialized = {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}},
                   "serverInfo": {"name": "netcoredbg-mcp-stateless", "version": "1"}}
    if initialize_change == "empty":
        initialized.clear()
    elif initialize_change == "foreign-version":
        initialized["protocolVersion"] = "1900-01-01"
    elif initialize_change == "no-identity":
        initialized["serverInfo"].pop("version")
    elif initialize_change == "no-capabilities":
        initialized.pop("capabilities")
    elif initialize_change == "invalid-capabilities":
        initialized["capabilities"] = {"tools": False}
    elif initialize_change == "no-tools":
        initialized["capabilities"] = {}
    elif initialize_change == "no-roots":
        initialize["capabilities"] = {}
    cancelled_reply = (rx, {"id": 2, "error": error})
    cancel_at = (tx, {"method": "notifications/cancelled", "params": {"reason": mac.CANCEL_REASON, "requestId": cancel_id}})
    answered_at = (tx, {"id": "first-roots", "error": error})
    lookup_at = (tx, {"id": 2, "method": "tools/call", "params": lookup})
    placement = "after cancel"
    if cancelled_reply_absent:
        placement = "absent"
    elif cancelled_reply_before_cancel:
        placement = "before cancel"
    frames = [
        (tx, {"id": 0, "method": "initialize", "params": initialize}),
        (rx, {"id": 0, "result": initialized}),
        (tx, {"method": "notifications/initialized"}),
        (tx, {"id": 1, "method": "tools/list"}),
        (rx, {"id": 1, "result": {"tools": [{"name": name} for name in sorted(mac.TOOLS)]}}),
        lookup_at,
        (rx, {"id": "first-roots", "method": "roots/list"}),
        cancel_at,
        answered_at,
        *([cancelled_reply] if placement == "after cancel" and not cancelled_reply_in_drain else []),
        (tx, {"id": 3, "method": "tools/call", "params": lookup}),
        (rx, {"id": "second-roots", "method": "roots/list"}),
        (tx, {"id": "second-roots", "result": {"roots": [{"uri": returned_root}]}}),
        (rx, {"id": 3, "result": {"structuredContent": {"data": {
            "project_root": str(root), "lines": [{"text": inputs[mac.MARKER].decode().rstrip("\n")}],
        }}}}),
    ]
    if initialize_change == "late":
        frames[1], frames[2] = frames[2], frames[1]
    if placement == "before cancel":
        frames.insert(frames.index(cancel_at), cancelled_reply)
    key = 3

    def call(name, data, **arguments):
        nonlocal key
        key += 1
        frames.extend(((tx, {"id": key, "method": "tools/call", "params": {"name": name, "arguments": arguments}}),
                       (rx, {"id": key, "result": {"structuredContent": {"data": data}}})))

    def fact(name, raw):
        (directory / name).write_bytes(raw)
        frames.append(("fact", name))

    def state(pid=None):
        call(mac.STATE, dict(state="idle" if pid is None else "running", debuggeePid=pid, debuggeeAlive=pid is not None))

    def begin(name, run):
        path = str(root / name)
        call(mac.RUN, dict(run_id=run, final=False, validation=dict(
            plan_source=dict(kind="file", path=path, format="json"), status="PASS", can_run=True,
            case_count=1, validation_errors=[],
        )), plan_path=path)

    success = {"success": True}
    call(mac.START, success, program=program, cwd=str(root), stop_at_entry=False, pre_build=False, env={mac.FACTS: nonce})
    console = dict(pid=14, startedUnixMs=600, generation=nonce, argv=[program], cwd=str(root))
    call(mac.OUTPUT, {"output": f"{marker}\n{mac.FACTS} {json.dumps(console)}"}, lines=30)
    state(14)
    launch = dict(pid=14, startedUnixMs=600, serverPid=11, adapterPid=13, adapterStartedUnixMs=500)
    fact("launch-live.json", mac._json_bytes(dict(launch, alive=True, adapterAlive=True)))
    call(mac.STOP_DEBUG, success)
    fact("launch-stopped.json", mac._json_bytes(dict(launch, alive=False, adapterAlive=False)))
    state()
    original = dict(pid=12, startedUnixMs=100)
    fact("attach-before.json", mac._json_bytes(dict(original, sequence=1, debuggerAttached=False)))
    call(mac.ATTACH, dict(success=True, processId=reply_pid), process_id=request_pid)
    if repeated_attach:
        call(mac.ATTACH, dict(success=True, processId=12), process_id=12)
    state(12)
    fact("attach-during.json", mac._json_bytes(dict(original, sequence=2, debuggerAttached=True)))
    call(mac.STOP_DEBUG, success)
    fact("attach-after.json", mac._json_bytes(dict(original, sequence=3, debuggerAttached=False)))
    state()
    fact("target-exit.json", mac._json_bytes(dict(original, code=0, forced=False)))

    cleanup = dict(status="PASS", failures=[], failed_case_cleanups=[])
    stopped = dict(run_id="held", status="IMPASSE", lifecycle_status="STOPPED", stopped=True, final=True,
                   action_count=0, cases=[], completed_steps=[], cleanup=cleanup)
    absent = mac._json_bytes({"absent": str(root / mac.MISSING)})
    begin(mac.HELD, "held")
    call(mac.EVIDENCE, dict(run_id="held", final=False, event_cursor={"sources": {"app_diagnostics": {"entry_count": 1}}}),
         run_id="held")
    fact("held-waiting.json", absent)
    call(mac.STOP, stopped, run_id="held")
    call(mac.RESULT, stopped, run_id="held")
    call(mac.TAIL, dict(run_id="held", final=True, dropped_count=0, events=[
        dict(run_id="held", kind=kind) for kind in ("started", "stop_requested", "stopped")
    ]), run_id="held")
    fact("held-stopped.json", absent)
    fact("publication-before.json", inputs[mac.DESTINATION])
    begin(mac.EFFECT, "effect")
    completed = dict(run_id="effect", status="PASS", final=True, cleanup=cleanup)
    call(mac.WAIT, completed, run_id="effect", timeout_ms=10000)
    raw = inputs[mac.BASELINE]
    path = str(root / mac.DESTINATION)
    probe = dict(kind="file.json", status="PASS", jsonpath="$.run_id", resolved_path=path, value=json.loads(raw)["run_id"])
    restored = dict(status="PASS", path=path, source="baseline_file", char_count=len(raw.decode()), byte_count=len(raw))
    step = dict(status="PASS", id="effect", kind="fixture.restore", result=restored)
    call(mac.RESULT, dict(completed, action_count=0, baseline=dict(status="PASS", steps=[step]),
                          cases=[dict(transitions=[dict(probes=dict(before=[], after=[probe]))])]), run_id="effect")
    fact("publication-after.json", raw)
    fact("held-after-publication.json", absent)
    call(mac.RESULT, stopped, run_id="held")
    state()
    frames.insert(len(frames) - int(early_eof), ("stdin-eof", None))
    if cancelled_reply_in_drain:
        frames.append(cancelled_reply)
    frames.append(("stdout-eof", None))
    fact("peer-exit.json", mac._json_bytes(dict(pid=11, code=0, forced=False, remaining=[])))

    with ((directory / "stdio.client-to-server.jsonl").open("wb") as sent,
          (directory / "stdio.server-to-client.jsonl").open("wb") as received,
          (directory / "wire-order.jsonl").open("w", encoding="utf-8") as ledger):
        for direction, payload in frames:
            if direction in (tx, rx):
                raw = (json.dumps({"jsonrpc": "2.0", **payload}) + "\n").encode("utf-8")
                (sent if direction == tx else received).write(raw)
                payload = len(raw)
            ledger.write(json.dumps([direction] if payload is None else [direction, payload]) + "\n")


@pytest.mark.parametrize(("placement", "reply_observed"), [("after", True), ("drain", True), ("absent", False)])
def test_original_record_qualifies_the_witnessed_lifecycle(tmp_path, placement, reply_observed):
    if placement == "drain":
        original_session_trace(tmp_path, cancelled_reply_in_drain=True)
    elif placement == "absent":
        original_session_trace(tmp_path, cancelled_reply_absent=True)
    else:
        original_session_trace(tmp_path)

    assert mac.replay_session(tmp_path) == {
        "serverPid": 11, "launchPid": 14, "originalPid": 12, "heldRunId": "held", "publishedRunId": "effect",
        "cancelRequestId": 2, "cancelReplyObserved": reply_observed, "rootsCallbacks": ["first-roots", "second-roots"],
    }


@pytest.mark.parametrize(("change", "message"), [
    ({"cancel_id": 3}, "cancel its original marker lookup"),
    ({"cancelled_reply_before_cancel": True}, "incorrectly accepted after cancellation"),
    ({"returned_root": "file:///private/sibling"}, "different guest directory"),
    ({"repeated_attach": True}, "position for original get_debug_state call"),
    ({"early_eof": True}, "stdin EOF"),
    ({"request_pid": 12.0}, "position for original attach_debug call"),
    ({"reply_pid": 12.0}, "attach did not bind"),
    *[({"initialize_change": change}, "initialize") for change in (
        "empty", "foreign-version", "no-identity", "no-capabilities", "invalid-capabilities", "late", "no-tools", "no-roots",
    )],
])
def test_replay_rejects_substituted_or_repeated_action(tmp_path, change, message):
    original_session_trace(tmp_path, **change)

    with pytest.raises(ValueError, match=message):
        mac.replay_session(tmp_path)


@pytest.mark.parametrize("journey_fails", [True, False])
def test_connector_second_timeout_keeps_first_failure_and_closes_stdin(tmp_path, monkeypatch, journey_fails):
    primary = ValueError("original tool failure")
    real = mac._timeout
    share = tmp_path / "share"
    share.mkdir()
    project = mac.GuestProject(share, PurePosixPath("/private/project"))

    async def drive():
        class Connector:
            returncode = None
            closed = False
            killed = False
            stdout = asyncio.StreamReader()

            def write_eof(self):
                pass

            def close(self):
                self.closed = True

            def kill(self):
                self.killed = True
                self.stdout.feed_eof()

            async def wait(self):
                await asyncio.Event().wait()

        process = Connector()
        process.stdin = process

        async def spawn(*args, **kwargs):
            return process

        async def exercise(*args):
            if journey_fails:
                raise primary

        monkeypatch.setattr(mac.asyncio, "create_subprocess_exec", spawn)
        monkeypatch.setattr(mac, "_timeout", lambda seconds: real(0 if seconds in (5, 15) else seconds))
        monkeypatch.setattr(mac, "_exercise", exercise)
        with pytest.raises(ValueError if journey_fails else TimeoutError) as captured:
            await mac.run_session(project=project, console=mac.ConsolePaths(project.inside / "fixture.dll", project.inside),
                                  evidence=tmp_path / "session", hooks=None, launch_marker="marker", argv=("fake",))
        assert process.closed and process.killed
        if journey_fails:
            assert captured.value is primary
            assert any("EOF" in note and "TimeoutError" in note for note in primary.__notes__)
        assert any("after kill" in note and "TimeoutError" in note for note in captured.value.__notes__)

    asyncio.run(drive())


def test_session_rejects_exit_from_another_peer(tmp_path, monkeypatch):
    share = tmp_path / "share"
    share.mkdir()
    project = mac.GuestProject(share, PurePosixPath("/private/project"))

    class Input:
        def can_write_eof(self):
            return True

        def write_eof(self):
            pass

        def close(self):
            pass

    async def exercise(*args):
        return 54

    async def peer_exit():
        return b'{"pid":55,"code":0,"forced":false,"remaining":[]}\n'

    async def drive():
        source = asyncio.StreamReader()
        source.feed_eof()
        await mac.run_session(project=project, console=mac.ConsolePaths(project.inside / "fixture.dll", project.inside),
                              evidence=tmp_path / "session", hooks=mac.LifecycleHooks(None, None, None, peer_exit),
                              launch_marker="marker", streams=(source, Input()))

    monkeypatch.setattr(mac, "_exercise", exercise)
    monkeypatch.setattr(mac, "replay_session", lambda evidence: {})
    with pytest.raises(ValueError, match="Different original peer"):
        asyncio.run(drive())
    assert json.loads((tmp_path / "session" / "peer-exit.json").read_bytes())["pid"] == 55
