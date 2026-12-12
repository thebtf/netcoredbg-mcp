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
                adapterAlive=True)
    identity = mac._launch_witness(json.dumps(live).encode(), 110, 600, True)
    retired = dict(live, alive=False, adapterAlive=False, adapterPid=112)

    with pytest.raises(ValueError, match="different lifetime"):
        mac._launch_witness(json.dumps(retired).encode(), 110, 600, False, identity)


def original_roots_trace(directory, *, cancel_id=2, returned_root="file:///private/project", repeated_attach=False):
    tx, rx = "tx", "rx"
    root = PurePosixPath("/private/project")
    outbound = directory / "stdio.client-to-server.jsonl"
    inbound = directory / "stdio.server-to-client.jsonl"
    order = directory / "wire-order.jsonl"
    lookup = {"name": mac.SOURCE, "arguments": {"file": mac.MARKER, "line": 1, "radius": 0}}
    error = {"code": 0, "message": "Request cancelled"}
    frames = [
        (tx, {"id": 0, "method": "initialize"}),
        (rx, {"id": 0, "result": {}}),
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
])
def test_replay_rejects_substituted_or_repeated_action(tmp_path, change, message):
    root = original_roots_trace(tmp_path, **change)

    with pytest.raises(ValueError, match=message):
        mac._replay_wire(tmp_path, root)
