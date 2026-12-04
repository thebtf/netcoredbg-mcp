"""Validate the progress journal produced by the original inspection debuggee."""

from __future__ import annotations

import json
from pathlib import Path

from .native_install_runner import require

PHASES = {
    "inspection-a": (
        "a-ready", "inner", "outer", "a-running-1", "a-running-2", "a-parked",
    ),
    "inspection-b": (
        "b-ready", "b-begin", "throw-filtered", "catch-filtered", "b-filtered-checkpoint",
        "throw-caught-1", "catch-caught-1", "throw-caught-2", "catch-caught-2",
        "b-before-fatal", "throw-terminal-filter-sentinel", "catch-terminal-filter-sentinel",
        "b-fatal-about-to-throw",
    ),
}
VALUES = {"inner": 42, "outer": 84, "a-running-1": 84, "a-running-2": 84, "a-parked": 84}
MARKERS = (
    "A_CALL", "INNER_VALUE", "INNER_EFFECT", "OUTER_VALUE", "OUTER_EFFECT",
    "B_BEGIN", "B_AFTER_FILTERED", "B_BEFORE_FATAL", "B_THROW",
)


def matches_execution_location(reply: dict, frame: dict) -> bool:
    location = reply.get("location")
    source = frame.get("source")
    if isinstance(source, dict):
        source = source.get("path")
    return (reply.get("state") == "stopped" and "error" not in reply and "protocolError" not in reply
            and isinstance(location, dict) and "file" in location
            and type(location.get("line")) is int and location["line"] == frame.get("line")
            and isinstance(location.get("function"), str) and location["function"] == frame.get("name")
            and location["file"] == source)


def matches_source_window(window, source_lines: list[str], line: int) -> bool:
    if not isinstance(window, list) or not 1 <= line <= len(source_lines):
        return False
    first, last = max(1, line - 5), min(len(source_lines), line + 5)
    if len(window) != last - first + 1:
        return False
    return all(isinstance(row, dict) and type(row.get("line")) is int and row["line"] == number
               and row.get("text") == source_lines[number - 1] and row.get("current") is (number == line)
               for number, row in enumerate(window, start=first))


def marker_lines(source: Path) -> dict[str, int]:
    lines = source.read_text(encoding="utf-8-sig").splitlines()
    result = {}
    for tag in MARKERS:
        found = [i for i, line in enumerate(lines, start=1) if line.rstrip().endswith(f"// {tag}")]
        require(len(found) == 1, f"Expected one fixture source marker: {tag}")
        result[tag] = found[0]
    return result


def read_journal(data: bytes, *, nonce: str, target: tuple[int, float], closed: bool = False) -> dict[str, dict]:
    pid, os_birth = target
    records = {}
    threads: dict[str, int] = {}
    counts = dict.fromkeys(PHASES, 0)
    fixture_birth = None
    for ordinal, line in enumerate(data.splitlines(keepends=True), start=1):
        if not line.endswith(b"\n"):
            require(not closed, "Incomplete final fixture row")
            break
        row = json.loads(line)
        require(isinstance(row, dict) and row.get("nonce") == nonce
                and type(row.get("sequence")) is int and row["sequence"] == ordinal,
                "Fixture row is not a new ordered response to this run")
        birth = row.get("birthUnixTicks")
        require(type(row.get("pid")) is int and row["pid"] == pid and type(birth) is int
                and abs(birth / 10_000_000 - os_birth) < 1 and (fixture_birth is None or fixture_birth == birth),
                "Fixture response does not belong to the same admitted process birth")
        fixture_birth = birth
        role, thread, phase = (row.get(k) for k in ("thread", "managedThreadId", "phase"))
        if not isinstance(role, str) or role not in PHASES or type(thread) is not int or thread <= 0:
            raise ValueError("Fixture row has no expected managed worker")
        require(threads.setdefault(role, thread) == thread
                and len(set(threads.values())) == len(threads), "Fixture workers changed or share a thread")
        index = counts[role]
        if not isinstance(phase, str) or index >= len(PHASES[role]) or phase != PHASES[role][index]:
            raise ValueError(f"Out-of-order, duplicate or wrong-worker fixture phase: {phase}")
        counts[role] += 1
        expected = VALUES.get(phase)
        value = row.get("value")
        require((expected is None and value is None) or (type(value) is int and value == expected),
                f"Fixture computation differs at {phase}")
        records[phase] = row
    return records
