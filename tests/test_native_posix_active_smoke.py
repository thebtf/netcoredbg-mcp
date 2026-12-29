import asyncio
import json
from copy import deepcopy
from pathlib import PurePosixPath

import pytest

from . import native_posix_active_smoke as smoke


SOURCE = PurePosixPath("/fixture/Program.cs")
OUTPUT = "NATIVE_PAUSE_HEARTBEAT iteration=40"
TRACE = {"tracepoint_id": "tp-1", "line": 175, "file": str(SOURCE), "expression": "iteration", "value": "40",
         "timestamp": 100.0, "thread_id": 1}


def test_heartbeat_cannot_be_substituted_by_old_or_foreign_trace():
    page = {"debug_output": [{"category": "stdout", "text": OUTPUT + "\n"}], "trace_source": [TRACE]}
    assert smoke.matching_heartbeat(page, "tp-1", SOURCE, 175)[0] == OUTPUT
    page["trace_source"] = [{**TRACE, "value": "20"}, {**TRACE, "tracepoint_id": "tp-2"}]
    assert smoke.matching_heartbeat(page, "tp-1", SOURCE, 175) is None


def test_excluded_output_is_rejected_if_an_empty_page_leaks_it():
    cursor = {"run_id": "original", "after_cursor": 2, "sources": {"trace_source": {"after_timestamp": 99.0}}}
    trace = {"entries": [], "available": 0, "limit": 64, "limited": False, "stale_cursor": False, "dropped_count": 0}
    packet = {"status": "PASS", "final": True, "run_id": "original", "cursor": cursor,
              "events": [], "source_deltas": {"trace_source": trace}}
    assert smoke.source_page(packet, cursor, "original") == {"trace_source": []}
    packet["source_deltas"]["debug_output"] = deepcopy(trace)
    with pytest.raises(ValueError, match="selected sources"):
        smoke.source_page(packet, cursor, "original")


def test_trace_from_before_the_original_mark_is_rejected():
    cursor = {"run_id": "original", "after_cursor": 2, "sources": {"trace_source": {"after_timestamp": 101.0}}}
    trace = {"entries": [TRACE], "available": 1, "limit": 64, "limited": False, "stale_cursor": False, "dropped_count": 0}
    packet = {"status": "PASS", "final": True, "run_id": "original", "cursor": cursor,
              "events": [], "source_deltas": {"trace_source": trace}}
    with pytest.raises(ValueError, match="before the mark"):
        smoke.source_page(packet, cursor, "original")


def test_removed_case_must_return_application_missing_id_not_generic_error_or_removal():
    args = {"tracepoint_id": "tp-2"}
    prior = {"pre": {"received": 0}}

    def reply(structured):
        sent = {"jsonrpc": "2.0", "id": 8, "method": "tools/call",
                "params": {"name": "remove_tracepoint", "arguments": args}}
        received = {"jsonrpc": "2.0", "id": 8, "result": {"structuredContent": structured}}
        frames = [{"direction": direction, "text": json.dumps(message)}
                  for direction, message in (("sent", {"method": "notifications/initialized"}),
                                             ("sent", sent), ("received", received))]
        replay = smoke.Replay(frames, {"removed": 8})
        replay.used.update(prior)
        return asyncio.run(replay.guard_command("removed", "remove_tracepoint", **args))

    smoke.require_absent_case(reply({"error": "Tracepoint 'tp-2' not found."}), "tp-2")
    smoke.require_absent_case(reply({"error": "Tracepoint not found."}), "tp-2")
    with pytest.raises(ValueError, match="missing-ID refusal"):
        smoke.require_absent_case(reply({"error": "Tracepoint 'tp-1' not found."}), "tp-2")
    with pytest.raises(ValueError, match="missing-ID refusal"):
        smoke.require_absent_case(reply({"data": {"removed": "tp-2"}}), "tp-2")


def test_removing_guard_does_not_authorize_deleting_a_caller_breakpoint():
    before = {str(SOURCE): [{"line": 174, "verified": True}, {"line": 175, "verified": True}]}
    smoke.same_breakpoints(before, deepcopy(before), SOURCE, 175, 174)
    missing = {str(SOURCE): [before[str(SOURCE)][0]]}
    with pytest.raises(ValueError, match="caller breakpoint"):
        smoke.same_breakpoints(missing, missing, SOURCE, 175, 174)
    with pytest.raises(ValueError, match="caller breakpoint"):
        smoke.same_breakpoints(before, {str(SOURCE): [before[str(SOURCE)][1]]}, SOURCE, 175, 174)


def test_unpaired_guard_admission_cannot_earn_removal_credit():
    calls = {"mark-both": {"tool": smoke.controls.MARK, "id": 8,
                           "arguments": {"include_debug_output": True, "include_trace_source": True}},
             "guard-run": {"tool": smoke.probes.RUN_PROBE, "id": 9,
                           "arguments": {"tracepoint_guard": {"cleanup": {"operations": [smoke.probes.REMOVE]}}}}}
    proof = {smoke.SCENARIO: {"candidate": {"calls": calls, "wire": {"member": "candidate/frames.json"}},
                              "reference": {"calls": {"mark-both": calls["mark-both"]},
                                            "wire": {"member": "reference/frames.json"}}}}
    assert set(smoke.profile_rows(proof)) == {f"tool:{smoke.controls.MARK}/{name}"
                                             for name in ("include_debug_output", "include_trace_source")}


@pytest.mark.parametrize("platform", ["linux-arm64", "linux-x64", "macos-arm64", "macos-x64"])
def test_recovery_diagnostics_do_not_replace_full_installed_coverage(platform):
    focus = smoke.behavior.scenarios(platform, "candidate-controls")
    full = smoke.behavior.scenarios(platform)
    assert set(focus) == {smoke.controls.DURABLE, smoke.SCENARIO}
    assert set(focus) < set(full)
    assert smoke.behavior.UI in full and smoke.behavior.UI not in focus
    assert smoke.behavior.WRAPPERS in full and smoke.behavior.WRAPPERS not in focus


def test_active_console_line_anchors_match_the_fixture_program():
    caller, guard, sibling = smoke.fixture_lines(smoke.FIXTURE.read_bytes())
    assert len({caller, guard, sibling}) == 3
