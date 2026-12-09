from copy import deepcopy

import pytest

from .native_smoke_cursor_observations import require_cursor_pages, require_live_marks


@pytest.fixture
def live_interval():
    run_id = "original-run"
    initial = {"run_id": run_id, "after_cursor": 4, "sources": {
        "debug_output": {"after_sequence": 10, "trimmed_before": 0},
        "trace_source": {"after_ordinal": 13},
        "app_diagnostics": {"after_index": 1, "entry_count": 1},
    }}
    tail = [{"run_id": run_id, "cursor": sequence, "kind": kind, "status": "RUNNING"}
            for sequence, kind in ((5, "transition_completed"), (6, "transition_started"))]
    stdout = ["first λ", "second λ"]
    trace = [{"timestamp": 39.5, "file": "Program.cs", "line": 23, "expression": "result", "value": "42",
              "thread_id": 1, "tracepoint_id": "tp-2"}]
    diagnostic = {"app": {"process_id": 381}, "observations": [{"value": {"marker": "original"}}]}
    diagnostic_entry = {"case_id": "published", "phase": "after", "status": "PASS", "value": deepcopy(diagnostic)}
    held_path = "terminal.json"
    progress = {"case_id": "held", "phase": "after", "status": "RUNNING", "progress": {
        "field": "wait_json", "metadata": {"path": held_path, "observed": False},
    }}
    exchanges = []
    cursor = initial
    for index in range(3):
        def page(entries, available):
            return {"entries": entries, "available": available, "limit": 1, "limited": available > 1,
                    "stale_cursor": False, "dropped_count": 0}

        continuation = deepcopy(cursor)
        if index < 2:
            continuation["after_cursor"] += 1
            continuation["sources"]["debug_output"]["after_sequence"] += 1
        if index == 0:
            continuation["sources"]["trace_source"]["after_ordinal"] += 1
        if index < 2:
            continuation["sources"]["app_diagnostics"].update(after_index=2 + index, entry_count=3)
        output = ([{"text": stdout[index] + "\n", "category": "stdout", "sequence": 11 + index,
                    "variables_reference": 0}]
                  if index < 2 else [])
        reply = {"status": "PASS", "final": False, "run_id": run_id, "events": deepcopy(tail[index:index + 1]),
                 "event_cursor": {"after_cursor": cursor["after_cursor"], "limit": 1,
                                  "stale_cursor": False, "dropped_count": 0}, "cursor": continuation,
                 "source_deltas": {"debug_output": page(output, 2 - index),
                                   "trace_source": page(deepcopy(trace) if not index else [], int(not index)),
                                   "app_diagnostics": page([diagnostic_entry, progress][index:index + 1], 2 - index)}}
        exchanges.append(({"cursor": deepcopy(cursor), "event_limit": 1}, reply))
        cursor = continuation
    expected = {"tail": tail, "outputs": {"stdout": stdout}, "trace": trace, "diagnostic": diagnostic, "held_path": held_path}
    return run_id, initial, exchanges, expected


def test_held_interval_accepts_actual_tail_output_trace_and_diagnostic(live_interval):
    run_id, initial, exchanges, expected = live_interval
    cursor = require_cursor_pages(run_id, initial, exchanges, **expected)
    assert cursor["after_cursor"] == 6 and cursor["sources"]["debug_output"]["after_sequence"] == 12


@pytest.mark.parametrize(("path", "replacement", "reason"), [
    (("events", 0, "cursor"), 6, "Lifecycle page"),
    (("source_deltas", "debug_output", "entries", 0, "sequence"), 12, "Output page"),
    (("source_deltas", "debug_output", "entries", 0, "text"), "replaced\n", "ordinary output"),
    (("source_deltas", "debug_output", "entries", 0, "variables_reference"), None, "Output page"),
    (("source_deltas", "trace_source", "entries", 0, "tracepoint_id"), "tp-decoy", "ordinary trace"),
    (("source_deltas", "app_diagnostics", "entries", 0, "value", "app", "process_id"), 382, "fixture JSON"),
])
def test_rejects_substituted_or_skipped_evidence(live_interval, path, replacement, reason):
    run_id, initial, exchanges, expected = live_interval
    target = exchanges[0][1]
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = replacement
    with pytest.raises(ValueError, match=reason):
        require_cursor_pages(run_id, initial, exchanges, **expected)


@pytest.mark.parametrize("counter", [None, False])
def test_page_cannot_claim_no_loss_without_a_numeric_counter(live_interval, counter):
    run_id, initial, exchanges, expected = live_interval
    exchanges[0][1]["source_deltas"]["debug_output"]["dropped_count"] = counter
    with pytest.raises(ValueError, match="lost retained entries"):
        require_cursor_pages(run_id, initial, exchanges, **expected)


def test_pages_cannot_understate_the_remaining_records(live_interval):
    run_id, initial, exchanges, expected = live_interval
    exchanges[0][1]["source_deltas"]["app_diagnostics"].update(available=1, limited=False)
    with pytest.raises(ValueError, match="wrong remaining entries"):
        require_cursor_pages(run_id, initial, exchanges, **expected)


def test_empty_page_cannot_discard_a_future_trace_record(live_interval):
    run_id, initial, exchanges, expected = live_interval
    exchanges[-1][1]["cursor"]["sources"]["trace_source"]["after_ordinal"] += 1
    with pytest.raises(ValueError, match="empty trace page advanced"):
        require_cursor_pages(run_id, initial, exchanges, **expected)


def test_pending_case_cannot_pass_with_another_files_progress(live_interval):
    run_id, initial, exchanges, expected = live_interval
    progress = exchanges[1][1]["source_deltas"]["app_diagnostics"]["entries"][0]["progress"]
    progress["metadata"]["path"] = "decoy.json"
    with pytest.raises(ValueError, match="pending diagnostic progress"):
        require_cursor_pages(run_id, initial, exchanges, **expected)


def test_rejects_agents_ignoring_explicit_source_exclusion(live_interval):
    run_id, initial, *_ = live_interval
    implicit = {"status": "PASS", "final": False, "run_id": run_id, "cursor": initial}
    explicit = deepcopy(implicit)
    del explicit["cursor"]["sources"]["trace_source"]
    require_live_marks(run_id, implicit, explicit)
    with pytest.raises(ValueError, match="explicit trace exclusion"):
        require_live_marks(run_id, implicit, implicit)
