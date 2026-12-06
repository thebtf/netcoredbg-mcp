"""Offline checks of the evidence judges, without a peer or debuggee."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests import native_lifecycle_launch_options as options
from tests import native_lifecycle_observations as observations


def freshness_reply() -> dict:
    return {
        "status": "PASS",
        "process": {"process_id": 42, "expected_process_id": None, "expected_process_name": None},
        "workspace": {"expected": None, "matched": None},
        "loaded_sources": {"expected": []},
        "modules": {"expected": []},
        "artifacts": {"existing": [], "missing": []},
        "warnings": [],
        "mismatches": [],
    }


@pytest.mark.parametrize(
    ("section", "key", "value"),
    [
        ("process", "expected_process_id", 42),
        ("workspace", "matched", False),
        ("loaded_sources", "expected", ["previous/Program.cs"]),
        ("modules", "expected", ["previous/App.dll"]),
        ("artifacts", "existing", ["previous/App.dll"]),
    ],
)
def test_nullable_freshness_rejects_stale_effect_even_on_pass(section, key, value):
    body = freshness_reply()
    options.require_nullable_freshness(body, 42)
    body[section][key] = value
    with pytest.raises(ValueError, match="retained a stale expectation"):
        options.require_nullable_freshness(body, 42)


def test_nullable_freshness_requires_null_evidence_instead_of_an_absent_key():
    body = freshness_reply()
    del body["process"]["expected_process_id"]
    with pytest.raises(ValueError, match="retained a stale expectation"):
        options.require_nullable_freshness(body, 42)


@pytest.mark.parametrize(
    "body",
    [
        {"error": "debuggee_activity requires state RUNNING", "state": "running"},
        {"error": "window_ms must be an integer from 1 to 30000", "state": "idle"},
        {"state": "running", "data": {"windowMs": 0}},
        {"error": options.WINDOW_ERROR, "state": "running", "windowMs": 0, "data": {}},
        {"error": options.WINDOW_ERROR, "state": "running", "success": True},
        {"error": options.WINDOW_ERROR, "state": "running", "data": {"success": True}},
        {"error": options.WINDOW_ERROR, "state": "running", "data": {"state": "idle"}},
        {"error": options.WINDOW_ERROR, "state": "running", "data": {"error": "different"}},
    ],
)
def test_window_refusal_requires_argument_failure_without_a_window(body):
    with pytest.raises(ValueError, match="window_ms bounds refusal"):
        options.require_window_refusal(False, body)


def test_window_refusal_accepts_agreeing_outer_and_inner_failure():
    body = {"error": options.WINDOW_ERROR, "state": "running",
            "data": {"success": False, "error": options.WINDOW_ERROR, "state": "running"}}
    assert options.require_window_refusal(False, body)["kind"] == "window_ms_out_of_range"


def activity_window(window_ms: int) -> dict:
    return observations.activity(
        {
            "windowMs": window_ms,
            "startedAt": 30.0,
            "endedAt": 30.0 + window_ms / 1000,
            "elapsedMs": window_ms,
            "start": {"state": "running", "debuggeePid": 42},
            "end": {"state": "running", "debuggeePid": 42},
            "deltas": {"outputEvents": 0, "moduleEvents": {}},
            "observedActivity": False,
        }
    )


def test_one_millisecond_window_does_not_need_a_heartbeat_but_needs_the_same_pid():
    record = activity_window(1)
    options.require_running_window(record, 42, 1, client_elapsed_ms=1.5)
    record["end"]["debuggeePid"] = 43
    with pytest.raises(ValueError, match="retained running PID 42"):
        options.require_running_window(record, 42, 1, client_elapsed_ms=1.5)


@pytest.mark.parametrize(("reported", "requested"), [(2, 1), (999, 1000), (29999, 30000)])
def test_activity_refuses_a_nearby_window_even_if_its_timing_is_consistent(reported, requested):
    with pytest.raises(ValueError, match=f"Expected exactly {requested} ms"):
        options.require_running_window(activity_window(reported), 42, requested, client_elapsed_ms=requested + 1)


def test_only_released_minimum_may_report_zero_without_proving_a_duration():
    record = activity_window(1)
    # Released Windows reference in run 47589643109/1.
    record.update(startedAt=957.343, endedAt=957.343, elapsedMs=0.0)
    with pytest.raises(ValueError, match="do not establish a 1 ms window"):
        options.require_running_window(record, 42, 1, client_elapsed_ms=1.5)
    assert options.require_running_window(
        record, 42, 1, allow_coarse_minimum=True, client_elapsed_ms=1.6008,
    ) == "coarse-released-clock-unproven"
    assert record["elapsedMs"] == 0


def test_coarse_minimum_rejects_a_round_trip_shorter_than_the_request():
    record = activity_window(1)
    record.update(endedAt=record["startedAt"], elapsedMs=0)
    with pytest.raises(ValueError, match="coarse released observation.*client round trip"):
        options.require_running_window(record, 42, 1, allow_coarse_minimum=True, client_elapsed_ms=0.7)


def test_positive_window_cannot_exceed_the_client_round_trip():
    with pytest.raises(ValueError, match="exceeds the client round trip"):
        options.require_running_window(activity_window(1000), 42, 1000, client_elapsed_ms=1)


def test_historical_positive_coarse_receipt_stays_unproven_without_changing_its_readings():
    record = activity_window(1)
    # Released Windows reference in run 47584377323/1.
    elapsed = 15.99999999996271
    record.update(startedAt=676.484, endedAt=676.5, elapsedMs=elapsed)
    with pytest.raises(ValueError, match="exceeds the client round trip"):
        options.require_running_window(record, 42, 1, allow_coarse_minimum=True, client_elapsed_ms=10.6924)
    assert options.require_running_window(
        record, 42, 1, allow_coarse_minimum=True, client_elapsed_ms=10.6924, historical_coarse_clock=True,
    ) == "coarse-released-clock-unproven"
    assert record["elapsedMs"] == elapsed


@pytest.mark.parametrize(("window", "elapsed", "client_elapsed"), [(1, 16, 0.7), (1, 1000, 10.6924), (1000, 1010, 1000)])
def test_historical_coarse_receipt_cannot_excuse_other_positive_overruns(window, elapsed, client_elapsed):
    record = activity_window(window)
    record.update(endedAt=record["startedAt"] + elapsed / 1000, elapsedMs=elapsed)
    with pytest.raises(ValueError, match="exceeds the client round trip"):
        options.require_running_window(
            record, 42, window, allow_coarse_minimum=True, client_elapsed_ms=client_elapsed,
            historical_coarse_clock=True,
        )


@pytest.mark.parametrize("window_ms", [1, 1000, 30000])
def test_a_real_short_measurement_does_not_prove_the_requested_wait(window_ms):
    record = activity_window(window_ms)
    elapsed = window_ms - 0.2441
    record.update(endedAt=record["startedAt"] + elapsed / 1000, elapsedMs=elapsed)
    assert options.require_running_window(
        record, 42, window_ms, client_elapsed_ms=window_ms,
    ) == "timer-short-unproven"


def test_maximum_activity_window_rejects_fabricated_short_timing():
    record = activity_window(30000)
    options.require_running_window(record, 42, 30000, client_elapsed_ms=30001)
    record.update(endedAt=31.0, elapsedMs=1000)
    with pytest.raises(ValueError, match="do not establish a 30000 ms window"):
        options.require_running_window(record, 42, 30000, client_elapsed_ms=30001)


def test_retained_fixture_rejects_a_reused_pid(monkeypatch):
    program = Path("NativePauseApp.dll")
    owned = options.launch.Owned((40, 0.8), (39, 0.7), Path("peer"), Path("adapter"), program)
    owned.generations["generation"] = (42, 1.0)
    monkeypatch.setattr(owned, "ancestry", lambda _: True)
    monkeypatch.setattr(options.launch, "live", lambda *_: None)
    with pytest.raises(ValueError, match="Retained fixture PID 42 is not live"):
        options.retained_process(owned, "generation", 42, 1.0)
