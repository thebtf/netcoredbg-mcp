import json

import pytest

from .native_instrumentation_oracle import check_entries, trace_values, witness
from .native_instrumentation_runner import require_programmable_capabilities


@pytest.mark.parametrize(
    ("field", "contradiction"),
    [
        ("supportsFunctionBreakpoints", False),
        ("supportsConditionalBreakpoints", False),
        ("supportsHitConditionalBreakpoints", True),
    ],
)
def test_programmable_profile_rejects_misreported_adapter_support(field, contradiction):
    capabilities = {"supportsFunctionBreakpoints": True, "supportsConditionalBreakpoints": True}
    require_programmable_capabilities(capabilities)
    with pytest.raises(ValueError, match="actual stock capability profile"):
        require_programmable_capabilities({**capabilities, field: contradiction})


PID = 827
TICKS = 17_592_780_000_000_000
NONCE = "b7f9a4f5d9284e29ad554a795ea783ba"


def row(ordinal, phase, site, iteration=None, value=None, **changes):
    result = {
        "nonce": NONCE,
        "pid": PID,
        "birthUnixTicks": TICKS,
        "ordinal": ordinal,
        "phase": phase,
        "site": site,
        "iteration": iteration,
        "value": value,
    }
    result.update(changes)
    return (json.dumps(result) + "\n").encode()


@pytest.mark.parametrize(
    "bad", [dict(pid=826), dict(birthUnixTicks=TICKS + 100_000_000), dict(nonce="other")]
)
def test_witness_rejects_replayed_process_or_run(bad):
    with pytest.raises(ValueError, match="foreign|birth"):
        witness(row(1, "ready", "ready", **bad), NONCE, (PID, TICKS / 10_000_000))


def test_witness_rejects_skipped_iteration_at_same_pid():
    raw = b"".join(
        [
            row(1, "ready", "ready"),
            row(2, "first", "before-function"),
            row(3, "first", "after-function", value=21),
            row(4, "first", "after-other-file", value=32),
            row(5, "first", "before-iteration", 2, 12),
        ]
    )
    with pytest.raises(ValueError, match="in order"):
        witness(raw, NONCE, (PID, TICKS / 10_000_000))


def test_witness_rejects_final_corrupt_row_but_can_read_a_live_prefix():
    raw = row(1, "ready", "ready") + b'{"phase":'
    assert witness(raw, NONCE, (PID, TICKS / 10_000_000))[0]["site"] == "ready"
    with pytest.raises(ValueError, match="incomplete"):
        witness(raw, NONCE, (PID, TICKS / 10_000_000), closed=True)


def test_trace_compares_ordered_debugger_values_with_actual_fixture_values(tmp_path):
    source = tmp_path / "fixture.cs"
    raw = [
        row(1, "ready", "ready"),
        row(2, "first", "before-function"),
        row(3, "first", "after-function", value=21),
        row(4, "first", "after-other-file", value=32),
        row(5, "first", "before-iteration", 1, 11),
        row(6, "first", "after-iteration", 1, 28),
        row(7, "first", "before-iteration", 2, 12),
        row(8, "first", "after-iteration", 2, 30),
        row(9, "first", "before-iteration", 3, 13),
        row(10, "first", "after-iteration", 3, 32),
    ]
    fixture = witness(b"".join(raw), NONCE, (PID, TICKS / 10_000_000))
    entries = [
        {
            "tracepoint_id": "tp-18",
            "timestamp": stamp,
            "file": str(source),
            "line": 17,
            "expression": "counter",
            "value": value,
            "thread_id": 3,
        }
        for stamp, value in ((1.2, "24"), (1.3, "26"), (1.4, "28"))
    ]
    actual = trace_values(fixture, "first", group_trace=False)
    check_entries(entries, "tp-18", source, 17, "counter", actual)
    entries[1]["value"] = "28"
    with pytest.raises(ValueError, match="differs"):
        check_entries(entries, "tp-18", source, 17, "counter", actual)
