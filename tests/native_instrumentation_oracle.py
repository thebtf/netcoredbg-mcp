"""Bind retained instrumentation effects to one admitted fixture generation."""

from __future__ import annotations

import json
from math import isfinite
from pathlib import Path, PurePath

from .native_install_runner import require

PHASES = ("first", "second")
ITERATIONS = (1, 2, 3)


def expected_rows():
    yield "ready", "ready", None, None
    for phase in PHASES:
        yield phase, "before-function", None, None
        yield phase, "after-function", None, 21
        yield phase, "after-other-file", None, 32
        for iteration in ITERATIONS:
            yield phase, "before-iteration", iteration, 10 + iteration
            yield phase, "after-iteration", iteration, 26 + 2 * iteration
        yield phase, "before-group-point", None, 122
        yield phase, "before-checkpoint", None, 122
        yield phase, "completed", None, 122
    yield "exit", "exit", None, None


def witness(
    raw: bytes, nonce: str, target: tuple[int, float], *, closed: bool = False
) -> list[dict]:
    rows = []
    expected = iter(expected_rows())
    for ordinal, line in enumerate(raw.splitlines(keepends=True), 1):
        if not line.endswith(b"\n"):
            require(not closed, "Fixture journal ends in an incomplete row")
            break
        row = json.loads(line)
        require(
            isinstance(row, dict)
            and row.get("nonce") == nonce
            and type(row.get("ordinal")) is int
            and row["ordinal"] == ordinal,
            "Repeated, reordered or foreign fixture row",
        )
        birth = row.get("birthUnixTicks")
        require(
            type(row.get("pid")) is int
            and row["pid"] == target[0]
            and type(birth) is int
            and abs(birth / 10_000_000 - target[1]) < 1
            and (not rows or birth == rows[0]["birthUnixTicks"]),
            "Fixture row does not belong to the admitted OS process birth",
        )
        require(
            all(
                row.get(field) is None or type(row[field]) is int
                for field in ("iteration", "value")
            ),
            "Fixture row does not contain independent integer values",
        )
        require(
            next(expected, None) == tuple(row[k] for k in ("phase", "site", "iteration", "value")),
            "Fixture did not execute the expected sites, iterations or values in order",
        )
        rows.append(row)
    return rows


def trace_values(rows: list[dict], phase: str, *, group_trace: bool) -> list[int]:
    completed = [row for row in rows if row["phase"] == phase and row["site"] == "after-iteration"]
    require(
        tuple(row["iteration"] for row in completed) == ITERATIONS,
        "Trace is missing independent fixture progress",
    )
    # The fixture records `grouped = traced + 5`, with `traced = counter - 1`.
    return [row["value"] - (5 if group_trace else 4) for row in completed]


def check_entries(
    entries, trace_id: str, source: PurePath, line: int, expression: str, values: list[int]
) -> None:
    def normalize(file: str) -> PurePath:
        return Path(file).resolve() if isinstance(source, Path) else type(source)(file)

    expected_source = normalize(str(source))
    require(
        isinstance(entries, list) and len(entries) == len(values),
        "Missing or repeated trace evaluations",
    )
    timestamp = float("-inf")
    for row, value in zip(entries, values, strict=True):
        observed_stamp = row.get("timestamp")
        require(
            row.get("tracepoint_id") == trace_id
            and isinstance(row.get("file"), str)
            and normalize(row["file"]) == expected_source
            and row.get("line") == line
            and row.get("expression") == expression
            and row.get("value") == str(value)
            and type(row.get("thread_id")) is int
            and row["thread_id"] > 0
            and type(observed_stamp) in (float, int)
            and isfinite(observed_stamp)
            and observed_stamp >= timestamp,
            "Trace value, target source, owner or order differs from the witnessed execution",
        )
        timestamp = observed_stamp
