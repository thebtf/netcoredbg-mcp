import copy
import sys
from contextlib import nullcontext
from pathlib import Path, PurePosixPath

import pytest

from . import native_linux_arm64_attach as runner
from .native_linux_arm64_attach import MUX_OWNER, require_platform_refusal
from .native_lifecycle_launch import child_environment


@pytest.mark.parametrize("socket_name", [
    "dotnet-diagnostic-3179-127289-socket",
    "dotnet-diagnostic-4194304-99999999-socket",
])
def test_arm_fixture_leaves_room_for_full_adapter_socket(tmp_path, monkeypatch, socket_name):
    def scratch(*, prefix, dir):
        assert dir == "/tmp"
        path = tmp_path / f"{prefix}1g3d3lvd"
        path.mkdir()
        return nullcontext(path)

    async def observe(inputs):
        env = child_environment(inputs.root, inputs.entry, inputs.debugger, None)
        temp = PurePosixPath("/tmp", *Path(env["TMPDIR"]).relative_to(tmp_path).parts)
        socket = temp / ("netcoredbg-clr-" + "0" * 32) / socket_name
        assert len(str(socket).encode("utf-8")) < 108, socket

    stock = dict.fromkeys(("release", "name", "size", "digest", "sha256", "architecture"))
    program = Path(__file__)

    def stock_adapter(_platform, _work, _output, record):
        record["stock"] = stock
        return program

    (tmp_path / "evidence").mkdir()
    monkeypatch.setattr(sys, "argv", ["arm-attach", "reference.zip"])
    for key, value in {"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_SHA": "abc",
                       "GITHUB_RUN_ID": "1", "GITHUB_RUN_ATTEMPT": "1"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(runner.os, "getuid", lambda: 1001, raising=False)
    monkeypatch.setattr(runner.os, "geteuid", lambda: 1001, raising=False)
    monkeypatch.setattr(runner, "admit", lambda _: None)
    monkeypatch.setattr(runner, "prepare", lambda _platform, *, fixture: (tmp_path, {"host": program}))
    monkeypatch.setattr(runner, "frozen_observation", lambda _: {"stock": stock, "fixtureSources": {}})
    monkeypatch.setattr(runner, "stock", stock_adapter)
    monkeypatch.setattr(runner, "build_fixture", lambda *_: (program, {}))
    monkeypatch.setattr(runner, "TemporaryDirectory", scratch)
    monkeypatch.setattr(runner, "observe", observe)
    runner.main()


@pytest.fixture
def refusal_capture():
    pid = 671
    reply = {"success": False, "error": "Safe process-bound attach is unavailable on this platform."}
    fifo_pair = {"clr-debug-pipe-671-8045-in": {"inode": 101}, "clr-debug-pipe-671-8045-out": {"inode": 102}}
    sample = {"pid": pid, "startedUnixMs": 1760000000000, "debuggerAttached": False}
    attach = {
        "target": {"pid": pid, "birth": 1760000000., "startTicks": 8045},
        "route": "refused",
        "attachReply": dict(reply),
        "before": {**sample, "sequence": 1},
        "afterRefusal": {**sample, "sequence": 2},
        "stateBefore": {"state": "idle"},
        "stateAfterRefusal": {"state": "idle"},
        "originalFifos": fifo_pair,
        "afterRefusalFifos": copy.deepcopy(fifo_pair),
        "remainingAttachScratch": [],
        "refusalNewDescendants": [],
        "targetExit": {"code": 0, "forcedByObserver": False},
    }
    frames = [
        {"direction": "sent", "jsonrpc": "2.0", "id": 4, "method": "tools/call",
         "params": {"name": "attach_debug", "arguments": {"process_id": pid}, "_meta": {"muxSessionId": MUX_OWNER}}},
        {"direction": "received", "jsonrpc": "2.0", "id": 4,
         "result": {"isError": True, "structuredContent": reply}},
    ]
    return {"stages": {"attach": attach}, "remaining": [], "teardownErrors": [],
            "eof": {"exit_code": 0, "stdout_eof": True, "escalated": False, "residual_stdout": ""}}, frames


@pytest.mark.parametrize("target_key,value,message", [
    ("pid", 672, "mux identity and operands"),
    ("birth", 1760000020., "process birth disagrees"),
])
def test_refusal_record_does_not_move_to_a_different_process(refusal_capture, target_key, value, message):
    cleanup, frames = refusal_capture
    require_platform_refusal(cleanup, frames)
    cleanup["stages"]["attach"]["target"][target_key] = value
    with pytest.raises(ValueError, match=message):
        require_platform_refusal(cleanup, frames)


def test_refusal_record_requires_unchanged_fifos(refusal_capture):
    cleanup, frames = refusal_capture
    cleanup["stages"]["attach"]["afterRefusalFifos"]["clr-debug-pipe-671-8045-out"]["inode"] = 103
    with pytest.raises(ValueError, match="preserve the owned target and CLR endpoints"):
        require_platform_refusal(cleanup, frames)


def test_refusal_record_requires_natural_peer_exit(refusal_capture):
    cleanup, frames = refusal_capture
    cleanup["eof"]["escalated"] = True
    with pytest.raises(ValueError, match="natural peer EOF"):
        require_platform_refusal(cleanup, frames)
