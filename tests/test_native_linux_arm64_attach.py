import copy

import pytest

from .native_linux_arm64_attach import MUX_OWNER, require_platform_refusal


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
