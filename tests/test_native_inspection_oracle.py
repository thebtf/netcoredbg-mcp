"""Negative controls for accepting a stopped worker's independently observed effects."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from .native_inspection_oracle import read_journal
from .native_inspection_runner import InspectionWire

NONCE = "f1e2d3c4b5a64789a0b1c2d3e4f50617"
TARGET = (9120, 1_800_000_000.0)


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
