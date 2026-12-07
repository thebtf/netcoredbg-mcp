"""Negative controls for accepting a stopped worker's independently observed effects."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from .native_inspection_oracle import (matches_execution_location, matches_source_window, read_journal,
                                       require_exception_profile, require_stop_context, require_unavailable)
from .native_inspection_runner import InspectionWire, Journal, inspect

NONCE = "f1e2d3c4b5a64789a0b1c2d3e4f50617"
TARGET = (9120, 1_800_000_000.0)


@pytest.mark.parametrize("frame", [
    {"source": {"path": "src/Program.cs"}, "line": 42, "name": "Managed.Run()"},
    {"source": None, "line": 0, "name": "System.Threading.Monitor.Wait()"},
])
def test_execution_location_requires_current_frame_coordinates(frame):
    file = frame["source"]["path"] if frame["source"] else None
    location = {"file": file, "line": frame["line"], "function": frame["name"]}
    reply = {"state": "stopped", "location": location}
    assert matches_execution_location(reply, frame)
    assert not matches_execution_location({"state": "stopped"}, frame)
    assert not matches_execution_location({**reply, "state": "unknown"}, frame)
    assert not matches_execution_location({**reply, "error": "unconfirmed"}, frame)
    for key, wrong in [("line", frame["line"] + 1), ("file", "Different.cs"), ("function", "Stale.Stop"), ("line", False)]:
        assert not matches_execution_location({**reply, "location": {**location, key: wrong}}, frame)
    assert not matches_execution_location({**reply, "location": {"line": frame["line"], "function": frame["name"]}}, frame)


def test_source_window_rejects_replayed_text_or_current_line():
    source = ["// header", "  // current", "// next"]
    window = [{"line": 1, "text": "// header", "current": False},
              {"line": 2, "text": "  // current", "current": True},
              {"line": 3, "text": "// next", "current": False}]
    assert matches_source_window(window, source, 2)
    assert not matches_source_window(window, source, 1)
    assert not matches_source_window(window[:2], source, 2)
    assert not matches_source_window([window[0], {**window[1], "text": "// current"}, window[2]], source, 2)
    assert not matches_source_window([window[0], {**window[1], "current": 1}, window[2]], source, 2)


def test_unavailable_outcome_does_not_certify_an_unrelated_error_or_fabricated_frames():
    require_unavailable({"state": "stopped", "data": {"frames": []}}, "frames", "DAP_STACK_TRACE_REFUSED")
    require_unavailable({"state": "stopped", "error": "DAP_STACK_TRACE_REFUSED"}, "frames", "DAP_STACK_TRACE_REFUSED")
    for result in ({"data": {"frames": [{"id": 12}]}}, {"error": "session ended"},
                   {"error": "DAP_STACK_TRACE_REFUSED", "data": {"frames": []}}):
        with pytest.raises(ValueError):
            require_unavailable({"state": "stopped", **result}, "frames", "DAP_STACK_TRACE_REFUSED")


def test_stop_context_rejects_an_ignored_output_limit_or_wrong_fixture_value():
    frame = {"name": "WorkerA", "source": "Program.cs", "line": 33}
    common = {"state": "stopped", "reason": "breakpoint", "threadId": 12, "hitCount": 1, "frames": [frame]}
    output = [{"text": f"NCD038:{name}-ready", "category": "stdout"} for name in ("a", "b")]
    full = {**common, "locals": [{"name": "seed", "value": "41"}], "recentOutput": output}
    require_stop_context((full, common, {**common, "recentOutput": output[-1:]}), 12, frame)
    with pytest.raises(ValueError, match="output-tail"):
        require_stop_context((full, common, {**common, "recentOutput": output}), 12, frame)
    with pytest.raises(ValueError, match="fixture seed"):
        require_stop_context(({**full, "locals": [{"name": "seed", "value": "42"}]}, common,
                              {**common, "recentOutput": output[-1:]}), 12, frame)


def test_exception_profile_rejects_data_from_a_different_stop_or_beyond_the_limit():
    top = {"name": "Throw", "source": "Program.cs", "line": 92}
    profile = {"threadId": 19, "totalFrames": 1, "frames": [top], "innerExceptions": [],
               "exception": {"breakMode": "always", "details": {"fullTypeName": "System.InvalidOperationException",
                             "message": "outer-caught-2", "innerException": [{"message": "inner-caught-2"}]}}}
    require_exception_profile(profile, 19, top, "caught-2", 1, False, False)
    with pytest.raises(ValueError, match="payload"):
        require_exception_profile(profile, 19, top, "caught-1", 1, False, False)
    with pytest.raises(ValueError, match="variable limit"):
        require_exception_profile({**profile, "frames": [{**top, "variables": {}}]}, 19, top, "caught-2", 1, False, False)


def sample(n, worker, phase, value=None):
    return {"sequence": n, "nonce": NONCE, "pid": TARGET[0], "birthUnixTicks": 18_000_000_000_000_000,
            "thread": f"inspection-{worker}", "managedThreadId": 2 if worker == "a" else 3,
            "phase": phase, "value": value}


def capture(*records):
    return b"".join(json.dumps(row).encode() + b"\n" for row in records)


def test_fresh_threads_are_distinct_and_run_the_expected_computation():
    data = capture(sample(1, "b", "b-ready"), sample(2, "a", "a-ready"),
                   sample(3, "a", "inner", 42), sample(4, "a", "outer", 84))
    phases = read_journal(data, nonce=NONCE, target=TARGET)
    assert phases["outer"]["value"] == 84 and phases["b-ready"]["managedThreadId"] != phases["a-ready"]["managedThreadId"]


@pytest.mark.parametrize(("field", "replacement", "why"), [
    ("pid", 9121, "process birth"),
    ("birthUnixTicks", 18_000_000_000_000_001, "process birth"),
    ("nonce", "other", "ordered response"),
    ("sequence", 1, "ordered response"),
    ("managedThreadId", 2, "share a thread"),
    ("phase", "catch-caught-2", "fixture phase"),
])
def test_reused_or_wrong_worker_event_cannot_prove_progress(field, replacement, why):
    stale_worker = sample(2, "b", "b-ready")
    stale_worker[field] = replacement
    with pytest.raises(ValueError, match=why):
        read_journal(capture(sample(1, "a", "a-ready"), stale_worker), nonce=NONCE, target=TARGET)


def test_wrong_nested_computation_is_not_correct_stepping_evidence():
    data = capture(sample(1, "a", "a-ready"), sample(2, "a", "inner", 43))
    with pytest.raises(ValueError, match="computation"):
        read_journal(data, nonce=NONCE, target=TARGET)


def test_partial_row_never_counts_and_is_an_error_after_exit():
    data = capture(sample(1, "a", "a-ready"), sample(2, "a", "inner", 42))[:-8]
    assert set(read_journal(data, nonce=NONCE, target=TARGET)) == {"a-ready"}
    with pytest.raises(ValueError, match="Incomplete final fixture row"):
        read_journal(data, nonce=NONCE, target=TARGET, closed=True)


def test_pause_notice_and_reverse_order_replies_are_not_misattributed():
    async def probe():
        def reply(key, body):
            return {"jsonrpc": "2.0", "id": key, "result": {"isError": False, "content": [
                {"type": "text", "text": json.dumps(body)},
            ]}}

        notice = {"jsonrpc": "2.0", "method": "notifications/resources/updated", "params": {"uri": "debug://state"}}
        pause = reply(2, {"state": "running", "data": {"paused": True}})
        continuation = reply(1, {"state": "stopped", "reason": "pause", "thread_id": 209})
        source = asyncio.StreamReader()
        source.feed_data(capture(notice, pause, continuation))
        source.feed_eof()
        wire = InspectionWire(SimpleNamespace(stdout=source))
        wire.outstanding.update({1: "continue", 2: "pause"})
        first = await wire.take(1)
        second = await wire.take(2)
        return first, second, wire.frames

    first, second, frames = asyncio.run(probe())
    assert first["thread_id"] == 209 and second["data"]["paused"] is True
    assert frames is not None and json.loads(frames[0]["text"])["method"] == "notifications/resources/updated"


@pytest.mark.parametrize(("reason", "pid", "failure"), [
    ("entry", TARGET[0], None),
    ("breakpoint", TARGET[0], "not an entry stop"),
    ("entry", TARGET[0] + 1, "not the original owned console"),
])
def test_first_running_reply_does_not_decide_entry_or_allow_wrong_stop(tmp_path, reason, pid, failure):
    class FirstBreakpoint(Exception):
        pass

    async def probe():
        process = SimpleNamespace(create_time=lambda: TARGET[1], status=lambda: "running")
        family = SimpleNamespace(sample=lambda _: True, current_targets=lambda: [TARGET], process=lambda _: process)
        program = tmp_path / "NativeInspectApp.dll"
        journal = Journal(tmp_path, NONCE, family, program)
        running = {"state": "running", "data": {"state": "running", "debuggeePid": TARGET[0],
                                                 "stopReason": None, "currentThreadId": None}}
        stopped = {"state": "stopped", "data": {"state": "stopped", "debuggeePid": pid,
                                                 "stopReason": reason, "currentThreadId": 37}}
        states = iter([running, running, stopped])

        async def tool(_label, name, **_arguments):
            if name == "start_debug":
                return {"state": "running", "data": {"success": True}}
            if name == "get_debug_state":
                return next(states)
            if name == "add_breakpoint":
                assert journal.target == TARGET
                raise FirstBreakpoint
            raise AssertionError(f"Unexpected operation before entry proof: {name}")

        await inspect(SimpleNamespace(tool=tool), journal, tmp_path / "Program.cs", program, {"A_CALL": 20})

    if failure is None:
        with pytest.raises(FirstBreakpoint):
            asyncio.run(probe())
    else:
        with pytest.raises(ValueError, match=failure):
            asyncio.run(probe())
