import asyncio
import json
from copy import deepcopy
from pathlib import PurePosixPath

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
    summary = {"status": "IMPASSE", "reason": "runtime smoke run stopped", "elapsed_ms": 103,
               "action_count": 0, "case_count": 0, "generated_case_count": 0,
               "cleanup": {"status": "PASS", "failures": []}, "evidence_refs": []}
    events[-1]["reason"] = summary["reason"]
    with pytest.raises(ValueError, match="result_compact"):
        controls.require_stop_events(events, run, summary)
    events[-1]["result_compact"] = deepcopy(summary)
    controls.require_stop_events(events, run, summary)
    altered = deepcopy(events)
    altered[-1]["result_compact"]["cleanup"]["failures"] = ["fixture.restore"]
    with pytest.raises(ValueError, match="result_compact"):
        controls.require_stop_events(altered, run, summary)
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
        controls.require_stop_events(events, run, summary)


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


def guide(tool, arguments):
    return {"profile": "compact", "primary_next_action": tool,
            "next_request": {"tool": tool, "arguments": arguments},
            "defaults": {"profile": "agent", "event_limit": 20,
                         "raw_evidence": {"include_raw_dumps": False, "tree_dump_policy": "omit",
                                          "screenshot_policy": "artifact-reference"}}}


def test_held_diagnostics_mark_consumes_history_but_waits_preserve_it():
    plan = controls.held_plan("/owned/pending.json")
    entry = {"case_id": "pending", "transition_index": 0, "phase": "after", "probe": "pending",
             "status": "RUNNING", "reason": "waiting for app_diagnostics.wait_json",
             "progress": {"field": "wait_json", "metadata": {
                 "path": "/owned/pending.json", "observed": False, "polls": 1, "timeout_ms": 14000}},
             "evidence_ref": "diagnostic:app_diagnostics:NativeOutputApp"}
    active = {"run_id": "held", "app_diagnostics_history": [entry]}
    marked = {"app_diagnostics": {"after_index": 1, "entry_count": 1}}
    buffered = {"app_diagnostics": {"after_index": 0, "entry_count": 1}}
    mark = {"cursor": {"sources": marked}}
    plain = {"event_cursor": {"sources": buffered}}
    cursor = {**controls.lifecycle_token("held", 1), "sources": buffered}
    args = {"cursor": cursor, "agent_mode": True, "event_limit": 20}
    zero = {**plain, "agent_mode": {**guide(controls.DELTA, args), "cursor": cursor}}
    controls.require_held_diagnostics(plan, active, mark, plain, zero)
    with pytest.raises(ValueError, match="active diagnostics history"):
        controls.require_held_diagnostics(plan, {"run_id": "held"}, mark, plain, zero)
    with pytest.raises(ValueError, match="mark did not advance"):
        controls.require_held_diagnostics(plan, active, {"cursor": {"sources": buffered}}, plain, zero)
    skipped = {"event_cursor": {"sources": marked}}
    for first, second in ((skipped, zero), (plain, skipped)):
        with pytest.raises(ValueError, match="wait skipped"):
            controls.require_held_diagnostics(plan, active, mark, first, second)


@pytest.mark.parametrize(("first_final", "with_source"), [(False, False), (False, True), (True, False)])
@pytest.mark.parametrize("changed", [None, "truncated", "cleanup", "clock", "window", "nonce",
                                     "missing-summary", "altered-summary", "history"])
def test_recovery_requires_all_original_effects_and_followups(first_final, with_source, changed):
    run = "recovery"
    marker = PurePosixPath("/owned/project") / controls.MARKER
    plan = controls.state.make_recovery_plan(marker)
    ref = f"file:{marker.name}:$.run_id"
    refs = [{"case_id": "recover", "phase": "after", "probe": "file.json", "evidence_ref": ref}]
    cleanup = {"status": "PASS", "attempted": [], "failures": [], "failed_case_cleanups": [],
               "tracepoints_removed": 0, "isolated_profiles_torn_down": 0,
               "debug_stop": None, "process_registry_after": None}
    result_fields = {"status": "PASS", "reason": "runtime smoke v2 scenario passed", "elapsed_ms": 9,
                     "action_count": 0, "cleanup": cleanup, "evidence_refs": refs}
    compact = {**result_fields, "case_count": 1, "generated_case_count": 0}
    summary = {**result_fields, "compact": compact, "failed_assertions": []}
    events = [{"run_id": run, "cursor": pos, "status": status, "kind": kind}
              for pos, (status, kind) in enumerate((("RUNNING", "started"), ("PASS", "completed")), 1)]
    events[-1].update(reason=summary["reason"], result_compact=deepcopy(compact))
    end = 2 if first_final else 1
    initial_status = "PASS" if first_final else "RUNNING"

    def window(after, limit):
        return {"after_cursor": after, "next_cursor": 2, "oldest_cursor": 1, "dropped_count": 0,
                "stale_cursor": False, "limit": limit}

    bundle_args = {"run_id": run, "agent_mode": True, "event_limit": 20}
    admission = {"run_id": run, "status": "RUNNING", "final": False, "app_diagnostics_history": [],
                 "validation": {"status": "PASS", "can_run": True, "case_count": 1, "validation_errors": []},
                 "agent_mode": guide(controls.BUNDLE, bundle_args)}
    cursor = controls.lifecycle_token(run, end)
    delta_args = {"cursor": cursor, "agent_mode": True, "event_limit": 20}
    bundle = {"run_id": run, "status": initial_status, "lifecycle_status": initial_status, "final": first_final,
              "events": events[:end], "event_cursor": {**window(0, 20), "next_cursor": end},
              "result": summary if first_final else None, "cleanup": cleanup if first_final else None,
              "evidence_refs": refs if first_final else [],
              "agent_mode": {**guide(controls.DELTA, delta_args), "cursor": cursor}}
    waited = {"run_id": run, "status": "PASS", "lifecycle_status": "PASS", "final": True,
              "events": events, "event_cursor": window(0, 50), "result": summary,
              "cleanup": cleanup, "evidence_refs": refs}
    last = controls.lifecycle_token(run, 2)
    delta = {"run_id": run, "status": "PASS", "final": True, "events": events[end:],
             "event_cursor": window(end, 20), "cursor": last,
             "agent_mode": {**guide(controls.DELTA, {**delta_args, "cursor": last}), "cursor": last}}
    if with_source:
        sources = {"app_diagnostics": {"after_index": 0, "entry_count": 0}}
        bundle["event_cursor"]["sources"] = cursor["sources"] = last["sources"] = sources
        delta["source_deltas"] = {"app_diagnostics": {"entries": [], "available": 0, "limit": 20,
                                                    "limited": False, "stale_cursor": False, "dropped_count": 0}}
    file_probe = {"kind": "file.json", "name": "file.json", "status": "PASS", "value": "witness",
                  "resolved_path": str(marker), "jsonpath": "$.run_id", "evidence_ref": ref}
    result = {**summary, "run_id": run, "lifecycle_status": "PASS", "final": True,
              "cases": [{"id": "recover", "status": "PASS", "actions": [], "failed_assertions": [],
                         "cleanup": {"status": "PASS", "case_id": "recover", "attempted": [], "failures": []},
                         "transitions": [{"id": "t1", "status": "PASS", "actions": [],
                                          "settle": {"status": "PASS", "idle_ms": 0},
                                          "probes": {"before": [], "after": [file_probe]}}]}]}
    replies = [("recover-evidence", controls.BUNDLE, bundle_args, bundle),
               ("recover-wait", controls.WAIT, {"run_id": run, "timeout_ms": 8000}, waited),
               ("recover-delta", controls.DELTA, delta_args, delta),
               ("recover-result", controls.RESULT, {"run_id": run}, result)]
    timings = {"recover-wait": [1, 100_000_001]}
    if changed == "truncated":
        replies = replies[:1]
    if changed == "cleanup":
        del waited["cleanup"]
    if changed == "clock":
        timings.clear()
    if changed == "window":
        delta["event_cursor"]["dropped_count"] = 1
    if changed == "nonce":
        file_probe["value"] = "foreign"
    if changed == "missing-summary":
        del events[-1]["result_compact"]
    if changed == "altered-summary":
        events[-1]["result_compact"]["cleanup"]["failures"] = ["fixture.restore"]
    if changed == "history":
        del admission["app_diagnostics_history"]

    frames = []
    calls = {}
    for ident, (label, tool, args, data) in enumerate(replies, 1):
        calls[label] = ident
        sent = {"jsonrpc": "2.0", "id": ident, "method": "tools/call", "params": {"name": tool, "arguments": args}}
        content = {"type": "text", "text": json.dumps({"data": data})}
        reply = {"jsonrpc": "2.0", "id": ident, "result": {"content": [content]}}
        frames.extend(({"direction": "sent", "text": json.dumps(sent)},
                       {"direction": "received", "text": json.dumps(reply)}))
    wire = controls.Replay(frames, calls, timings=timings)
    messages = {"truncated": "recover-wait: original exchange was not observed", "cleanup": "unconfirmed result cleanup",
                "clock": "missing original clock interval", "window": "bounded lifecycle window",
                "nonce": "original marker", "missing-summary": "result_compact", "altered-summary": "result_compact",
                "history": "empty diagnostics history"}
    if changed:
        with pytest.raises(ValueError, match=messages[changed]):
            asyncio.run(controls.compact_result(wire, admission, plan, "witness"))
    else:
        asyncio.run(controls.compact_result(wire, admission, plan, "witness"))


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
