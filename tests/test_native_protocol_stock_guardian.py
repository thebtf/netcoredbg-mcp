"""Verify the installed stock witness against retained frames and lifetime observations."""

import json

import pytest

from tests import native_protocol_stock_guardian as stock


@pytest.fixture
def capture(tmp_path):
    source = tmp_path / "fixture" / "Program.cs"
    program = source.with_name("NativeInspectApp.dll")
    entry = tmp_path / "install" / "NetCoreDbg.Mcp.Stateless"
    adapter = tmp_path / "stock" / "netcoredbg"
    session = tmp_path / "session"
    guardian = {"pid": 101, "birth": 2, "image": str(entry), "parent": 100,
                "argv": [str(entry), "--unix-process-group-proxy", str(adapter), "4", "8"], "fds": {"1": "/dev/null"}}
    debugger = {"pid": 102, "birth": 3, "image": str(adapter), "parent": 101,
                "argv": [str(adapter), "--interpreter=vscode"], "fds": {"1": "pipe:[36]"}}
    target = {"pid": 103, "birth": 4, "image": str(tmp_path / "dotnet")}
    owners = {"guardian": guardian, "adapter": debugger, "target": target}
    observed = [{"pid": 100, "birth": 1, "image": str(entry), "target": False},
                {**guardian, "target": False}, {**debugger, "target": False}, {**target, "target": True}]
    observation = {"side": "candidate", "peer": str(entry), "arguments": ["--legacy-compat", "--project", str(source.parent)],
                   "nonce": "run-owned-fixture", "target": [103, 4], "failure": None, "forced": False,
                   "eof": True, "peerExit": 0, "cleanup": {"complete": True, "remaining": [], "observed": observed},
                   "scenario": {"retiredBeforeInputEof": {
                       role: {"pid": row["pid"], "terminated": True, "error": None} for role, row in owners.items()}}}
    calls = [
        ("start_debug", {"program": str(program), "cwd": str(source.parent), "pre_build": False, "stop_at_entry": True,
                         "env": {"NCD038_ORACLE_DIR": str(session), "NCD038_ORACLE_NONCE": observation["nonce"]}},
         {"state": "running", "data": {"success": True}}),
        ("get_debug_state", {}, {"state": "stopped", "data": {"state": "stopped", "stopReason": "entry",
                                                               "debuggeePid": 103, "currentThreadId": 103}}),
        ("stop_debug", {}, {"state": "idle", "data": {"success": True}}),
        ("get_debug_state", {}, {"state": "idle", "data": {"state": "idle"}}),
    ]
    handoff = {"hostPid": 100, "owners": owners, "hostFds": {"42": "pipe:[36]"}}
    return tmp_path, {"source": source, "program": program, "entry": entry, "adapter": adapter, "session": session}, observation, calls, handoff


def verify(capture):
    directory, inputs, observation, calls, handoff = capture
    frames = []
    for key, (name, arguments, body) in enumerate(calls, 1):
        for direction, frame in (
            ("sent", {"method": "tools/call", "params": {"name": name, "arguments": arguments}}),
            ("received", {"result": {"content": [{"type": "text", "text": json.dumps(body)}]}}),
        ):
            frames.append({"direction": direction, "text": json.dumps({"jsonrpc": "2.0", "id": key, **frame})})
    (directory / "frames.json").write_text(json.dumps(frames), encoding="utf-8")
    (directory / "observation.json").write_text(json.dumps(observation), encoding="utf-8")
    (directory / "handoff.json").write_text(json.dumps(handoff), encoding="utf-8")
    return stock.verify(directory, **inputs)


def test_stock_witness_accepts_original_ordinary_stop(capture):
    summary = verify(capture)
    assert summary["stopRequestId"] == 3
    assert summary["owners"]["target"]["birth"] == 4
    assert summary["naturalEof"] is True


@pytest.mark.parametrize("guardian_fds", [{"0": "pipe:[35]"}, {"0": "pipe:[35]", "1": "anon_inode:[eventpoll]"}])
def test_stock_witness_accepts_released_guardian_stdout(capture, guardian_fds):
    capture[4]["owners"]["guardian"]["fds"] = guardian_fds
    assert verify(capture)["stopRequestId"] == 3


def test_stock_witness_rejects_guardian_retaining_the_stock_pipe(capture):
    capture[4]["owners"]["guardian"]["fds"]["14"] = "pipe:[36]"
    with pytest.raises(ValueError, match="guardian still holds the stock stdout pipe"):
        verify(capture)


def test_stock_witness_rejects_stock_pipe_disconnected_from_host(capture):
    capture[4]["hostFds"]["42"] = "pipe:[99]"
    with pytest.raises(ValueError, match="host does not hold the stock stdout pipe"):
        verify(capture)


def test_stock_witness_rejects_different_entry_pid(capture):
    capture[3][1][2]["data"]["debuggeePid"] = 113
    with pytest.raises(ValueError, match="original owned fixture"):
        verify(capture)


def test_stock_witness_rejects_adapter_outside_guardian(capture):
    capture[4]["owners"]["adapter"]["parent"] = 100
    with pytest.raises(ValueError, match="direct stock adapter"):
        verify(capture)


def test_stock_witness_rejects_cleanup_only_after_eof(capture):
    capture[2]["scenario"]["retiredBeforeInputEof"]["guardian"]["terminated"] = False
    with pytest.raises(ValueError, match="before input EOF"):
        verify(capture)


def test_stock_witness_rejects_forced_mcp_close(capture):
    capture[2]["forced"] = True
    with pytest.raises(ValueError, match="clean EOF"):
        verify(capture)
