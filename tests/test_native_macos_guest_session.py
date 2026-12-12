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


def original_roots_trace(directory, *, cancel_id=2, returned_root="file:///private/project", repeated_attach=False,
                         initialize_change=None):
    tx, rx = "tx", "rx"
    root = PurePosixPath("/private/project")
    outbound = directory / "stdio.client-to-server.jsonl"
    inbound = directory / "stdio.server-to-client.jsonl"
    order = directory / "wire-order.jsonl"
    lookup = {"name": mac.SOURCE, "arguments": {"file": mac.MARKER, "line": 1, "radius": 0}}
    error = {"code": 0, "message": "Request cancelled"}
    initialize = {"protocolVersion": "2025-11-25", "capabilities": {"roots": {"listChanged": True}},
                  "clientInfo": {"name": "test-client", "version": "1"}}
    initialized = {"protocolVersion": "2025-11-25", "capabilities": {},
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
    frames = [
        (tx, {"id": 0, "method": "initialize", "params": initialize}),
        (rx, {"id": 0, "result": initialized}),
        (tx, {"method": "notifications/initialized"}),
        (tx, {"id": 1, "method": "tools/list"}),
        (rx, {"id": 1, "result": {}}),
        (tx, {"id": 2, "method": "tools/call", "params": lookup}),
        (rx, {"id": "first-roots", "method": "roots/list"}),
        (tx, {"method": "notifications/cancelled", "params": {"reason": mac.CANCEL_REASON, "requestId": cancel_id}}),
        (tx, {"id": "first-roots", "error": error}),
        (rx, {"id": 2, "error": error}),
        (tx, {"id": 3, "method": "tools/call", "params": lookup}),
        (rx, {"id": "second-roots", "method": "roots/list"}),
        (tx, {"id": "second-roots", "result": {"roots": [{"uri": returned_root}]}}),
        (rx, {"id": 3, "result": {}}),
    ]
    if initialize_change == "late":
        frames[1], frames[2] = frames[2], frames[1]
    mutations = ["start_debug", "stop_debug", "attach_debug", "stop_debug", "runtime_smoke_run_plan",
                 "runtime_smoke_stop", "runtime_smoke_run_plan", "get_debug_state"]
    if repeated_attach:
        mutations.insert(3, "attach_debug")
    for key, name in enumerate(mutations, start=4):
        frames.extend(((tx, {"id": key, "method": "tools/call", "params": {"name": name, "arguments": {}}}),
                       (rx, {"id": key, "result": {}})))
    with outbound.open("wb") as sent, inbound.open("wb") as received, order.open("w", encoding="utf-8") as ledger:
        for direction, frame in frames:
            raw = (json.dumps({"jsonrpc": "2.0", **frame}) + "\n").encode("utf-8")
            (sent if direction == tx else received).write(raw)
            ledger.write(json.dumps([direction, len(raw)]) + "\n")
        ledger.write('["stdin-eof"]\n["stdout-eof"]\n')
    return root


def test_original_record_correlates_cancellation_to_held_callback(tmp_path):
    root = original_roots_trace(tmp_path)

    _, _, _, _, callbacks = mac._replay_wire(tmp_path, root)

    assert callbacks == ["first-roots", "second-roots"]


@pytest.mark.parametrize(("change", "message"), [
    ({"cancel_id": 3}, "cancel its original marker lookup"),
    ({"returned_root": "file:///private/sibling"}, "different guest directory"),
    ({"repeated_attach": True}, "unordered SDK lifecycle mutation"),
    *[({"initialize_change": change}, "initialize") for change in (
        "empty", "foreign-version", "no-identity", "no-capabilities", "invalid-capabilities", "late",
    )],
])
def test_replay_rejects_substituted_or_repeated_action(tmp_path, change, message):
    root = original_roots_trace(tmp_path, **change)

    with pytest.raises(ValueError, match=message):
        mac._replay_wire(tmp_path, root)


@pytest.mark.parametrize("journey_fails", [True, False])
def test_connector_second_timeout_keeps_first_failure_and_closes_stdin(tmp_path, monkeypatch, journey_fails):
    primary = ValueError("original tool failure")
    timeout, wait_for = asyncio.timeout, asyncio.wait_for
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
        monkeypatch.setattr(mac.asyncio, "timeout", lambda seconds: timeout(0 if seconds in (5, 15) else seconds))
        monkeypatch.setattr(mac.asyncio, "wait_for", lambda awaitable, seconds: wait_for(
            awaitable, 0 if seconds == 5 else seconds))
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
