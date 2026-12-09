from __future__ import annotations

import json

import pytest

from .native_protocol_execution import verify_wire
from .native_protocol_replay import execution_records

SOURCE = "/owned/Program.cs"
LINE = 33
TARGET = [233, 12345.0]


def replay():
    frames = []

    def emit(direction, **fields):
        frames.append((direction, {"jsonrpc": "2.0", **fields}))

    def call(key, name, arguments=None, token=None):
        params = {"name": name, "arguments": arguments or {}}
        if token:
            params["_meta"] = {"progressToken": token}
        emit("sent", method="tools/call", id=key, params=params)

    def reply(key, body):
        emit("received", id=key, result={"content": [{"type": "text", "text": json.dumps(body)}]})

    def progress(token, value, message):
        emit("received", method="notifications/progress",
             params={"progressToken": token, "progress": value, "total": 100, "message": message})

    def state(key, phase, **values):
        reply(key, {"state": phase, "data": {"state": phase, "debuggeePid": TARGET[0], **values}})

    call(3, "add_breakpoint", {"file": SOURCE, "line": LINE})
    reply(3, {"state": "stopped", "data": {"verified": True}})
    call(4, "continue_execution", token="nonce:stop")
    progress("nonce:stop", 0, "continue_execution...")
    progress("nonce:stop", 30, "Waiting for stop event...")
    progress("nonce:stop", 30, "Still waiting... (5s)")
    held_stop = len(frames)
    progress("nonce:stop", 100, "Program stopped: breakpoint")
    reply(4, {"state": "stopped", "reason": "breakpoint", "timed_out": False, "thread_id": 7,
              "location": {"file": SOURCE, "line": LINE}})
    call(5, "get_debug_state")
    state(5, "stopped", stopReason="breakpoint", currentThreadId=7)
    call(6, "continue_execution", token="nonce:cancel")
    progress("nonce:cancel", 0, "continue_execution...")
    progress("nonce:cancel", 30, "Waiting for stop event...")
    progress("nonce:cancel", 30, "Still waiting... (5s)")
    held_cancel = len(frames)
    emit("sent", method="notifications/cancelled", params={"requestId": 6})
    emit("received", id=6, error={"code": 0, "message": "Request cancelled"})
    call(7, "get_debug_state")
    state(7, "running")
    resumed = len(frames)
    call(8, "stop_debug")
    reply(8, {"state": "idle", "data": {"success": True}})
    journal = {phase: {"phase": phase, "sequence": index} for index, phase in enumerate((
        "b-ready", "a-ready", "inner", "outer", "a-running-1", "a-running-2",
    ), 1)}
    rows = list(journal.values())
    observation = {
        "eof": True, "forced": False, "peerExit": 0, "failure": None, "nonce": "nonce", "target": TARGET,
        "cleanup": {"complete": True, "remaining": [], "observed": [{"target": True, "pid": 233, "birth": 12345.0}]},
        "calls": {"initial-breakpoint": 3, "post-stop": 5, "post-cancel": 7, "stop-owner": 8},
        "scenario": {"success": {"requestId": 4, "heldThrough": held_stop, "heldJournal": rows[:2]},
                     "cancelled": {"requestId": 6, "heldThrough": held_cancel, "heldJournal": rows[:-1]},
                     "beforeSecondRelease": resumed, "postCancelJournal": rows},
    }
    return frames, observation, journal


def verify(frames, observation, journal):
    original = [{"direction": direction, "text": json.dumps(frame)} for direction, frame in frames]
    return verify_wire(original, observation, SOURCE, LINE, journal)


def test_receiver_progress_binds_the_stop_and_cancel_to_the_original_target():
    report = verify(*replay())
    assert report["cancelResponse"]["id"] == 6
    assert report["postCancelState"]["id"] == 7
    assert [(row["progressToken"], row["progress"]) for row in report["progress"]["stop"]] == [
        ("nonce:stop", 0), ("nonce:stop", 30), ("nonce:stop", 30), ("nonce:stop", 100),
    ]
    assert [row["progress"] for row in report["progress"]["cancel"]] == [0, 30, 30]


def test_missing_journal_does_not_replace_the_original_execution_failure():
    record = {"frames": [], "observation": {"failure": "TimeoutError: fixture callback never arrived"},
              "journal": None}
    with pytest.raises(ValueError, match="TimeoutError: fixture callback never arrived"):
        execution_records(record)


@pytest.mark.parametrize("damage, diagnostic", [
    ("wrong-token", "lost held progress"),
    ("stop-before-release", "out of order"),
    ("late-progress", "continued after its outcome"),
    ("cancel-as-success", "terminal cancellation"),
    ("cancel-wrong-request", "wrong request"),
    ("replacement-target", "original fixture still running"),
    ("no-post-cancel-motion", "held and resumed fixture"),
    ("forced-eof", "clean EOF"),
])
def test_replay_refuses_incomplete_installed_motion(damage, diagnostic):
    frames, observation, journal = replay()
    stopped = observation["scenario"]["success"]["heldThrough"]
    cancelled = observation["scenario"]["cancelled"]["heldThrough"]
    if damage == "wrong-token":
        frames[stopped - 1][1]["params"]["progressToken"] = "nonce:cancel"
    elif damage == "stop-before-release":
        frames[stopped - 1], frames[stopped + 1] = frames[stopped + 1], frames[stopped - 1]
    elif damage == "late-progress":
        frames.append(frames[stopped - 1])
    elif damage == "cancel-as-success":
        payload = frames[cancelled + 1][1]
        payload.pop("error")
        payload["result"] = {"content": [{"type": "text", "text": '{"state":"running"}'}]}
    elif damage == "cancel-wrong-request":
        frames[cancelled][1]["params"]["requestId"] = 4
    elif damage == "replacement-target":
        body = frames[cancelled + 3][1]["result"]["content"][0]
        body["text"] = body["text"].replace("233", "234")
    elif damage == "no-post-cancel-motion":
        journal.pop("a-running-2")
    else:
        observation["forced"] = True
    with pytest.raises(ValueError, match=diagnostic):
        verify(frames, observation, journal)
