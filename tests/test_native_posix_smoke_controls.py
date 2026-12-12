import asyncio
import json
from copy import deepcopy

import pytest

from . import native_posix_smoke_controls as controls


def test_stop_replay_rejects_cleanup_failure_even_with_pass_status():
    final = {
        "status": "IMPASSE", "final": True, "lifecycle_status": "STOPPED",
        "run_id": "original", "stopped": True, "action_count": 0,
        "cases": [], "completed_steps": [], "evidence_refs": [],
        "cleanup": {"status": "PASS", "failures": [], "failed_case_cleanups": []},
    }
    controls.require_stopped(final, final, "original")
    altered = deepcopy(final)
    altered["cleanup"]["failures"] = [{"kind": "fixture.restore"}]
    with pytest.raises(ValueError, match="stopped cleanup"):
        controls.require_stopped(final, altered, "original")


def test_cleanup_replay_needs_natural_eof_and_no_owned_processes():
    record = {"side": "reference", "scenario": controls.DURABLE, "observerPid": 42,
              "processFamily": {"kind": "child-subreaper", "observerPid": 42, "waitStatus": "ECHILD"},
              "cleanup": {"exitCode": 0, "stdoutTail": "", "processGroupEmpty": True,
                          "remaining": 0, "forced_terminations": 0, "unowned_suspects": 0,
                          "lookalike_scan": {"performed": True}, "roles": ["server"],
                          "remaining_identities": []}}
    controls.require_process_cleanup(record, "linux-x64")
    record["cleanup"]["remaining_identities"] = [{"pid": 97}]
    with pytest.raises(ValueError, match="retained process identity"):
        controls.require_process_cleanup(record, "linux-x64")


def test_lifecycle_replay_rejects_skipped_page_and_foreign_stop():
    run = "owned"
    events = [{"run_id": run, "cursor": i, "kind": kind, "status": status}
              for i, (kind, status) in enumerate(controls.STOP_SEQUENCE, 1)]
    controls.require_stop_events(events, run)
    packet = {"run_id": run, "final": True, "status": "PASS", "events": events[1:2],
              "event_cursor": {"after_cursor": 1, "next_cursor": 3, "oldest_cursor": 1,
                               "dropped_count": 0, "limit": 1, "stale_cursor": False},
              "cursor": {**controls.lifecycle_token(run, 2)}}
    controls.require_delta(packet, run, events, 1, compact=False)
    skipped = {**packet, "cursor": controls.lifecycle_token(run, 3)}
    with pytest.raises(ValueError, match="continuation"):
        controls.require_delta(skipped, run, events, 1, compact=False)
    events[-1]["run_id"] = "foreign"
    with pytest.raises(ValueError, match="stop event sequence"):
        controls.require_stop_events(events, run)


def test_timeout_does_not_get_credit_from_status_alone():
    run_id = "owned"
    packet = {"run_id": run_id, "status": "BLOCKED", "final": False,
              "lifecycle_status": "RUNNING", "reason": "runtime smoke wait timed out", "cleanup": None}
    controls.require_timeout(packet, run_id, 80_000_000)
    with pytest.raises(ValueError, match="wait timeout"):
        controls.require_timeout(packet, run_id, 1_000_000)
    with pytest.raises(ValueError, match="wait timeout"):
        controls.require_timeout({**packet, "final": True}, run_id, 80_000_000)


def test_missing_run_must_be_an_application_refusal_and_not_leak_a_run():
    packet = {"status": "FAIL", "reason": "runtime smoke run not found", "run_id": "unknown"}
    controls.require_missing(packet, "unknown")
    with pytest.raises(ValueError, match="missing-run refusal"):
        controls.require_missing({**packet, "run_id": "owned"}, "unknown")
    with pytest.raises(ValueError, match="missing-run refusal"):
        controls.require_missing({**packet, "result": {"run_id": "owned"}}, "unknown")


def test_archived_call_requires_a_reply_to_the_exact_request():
    def frame(direction, **data):
        return {"direction": direction, "text": json.dumps({"jsonrpc": "2.0", **data})}

    frames = [frame("sent", id=1, method="tools/call", params={"name": controls.RESULT,
                                                               "arguments": {"run_id": "original"}}),
              frame("received", id=1, result={"content": [{"type": "text", "text": json.dumps({
                  "data": {"status": "PASS", "run_id": "original"}})}]})]
    wire = controls.Replay(frames, {"result": 1})
    with pytest.raises(ValueError, match="wrong original arguments"):
        asyncio.run(wire.call("result", controls.RESULT, run_id="foreign"))
    frames[1] = frame("received", id=1, error={"code": -32603, "message": "runtime smoke run not found"})
    wire = controls.Replay(frames, {"result": 1})
    with pytest.raises(ValueError, match="unusable original reply"):
        asyncio.run(wire.call("result", controls.RESULT, run_id="original"))


def test_workbook_does_not_credit_a_validated_guard_as_an_executed_guard():
    label = controls.GUARD
    tool = controls.probes.VALIDATE_PROBE
    cell = {"wire": {"member": "frames.json"}, "calls": {"validate": {
        "id": 8, "tool": tool, "arguments": {"tracepoint_guard": {"cleanup": {"operations": [controls.probes.REMOVE]}}},
    }}}
    assert controls.profile_rows({label: {"candidate": cell}}) == {}
    paired = {label: {"candidate": cell, "reference": cell}}
    assert set(controls.profile_rows(paired)) == {f"tool:{tool}/tracepoint_guard"}
    cell["calls"]["validate"]["arguments"] = {}
    with pytest.raises(ValueError, match="omitted its literal operand"):
        controls.profile_rows(paired)
