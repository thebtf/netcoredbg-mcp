"""Observe explicit hygiene on one already-running NativePauseApp lifecycle."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tests.native_lifecycle_observations import (
    HEARTBEAT_PREFIX, heartbeat_candidate, heartbeat_iterations, require, same_path, stopped_state,
)

if TYPE_CHECKING:
    from tests.native_lifecycle_launch import Peer


def _line(lines: list[str], marker: str) -> int:
    matches = [number for number, text in enumerate(lines, 1) if marker in text]
    require(len(matches) == 1, f"Expected exactly one source site for {marker}")
    return matches[0]


def _trace_values(log: dict[str, Any], source: Path, line: int, trace_id: str) -> list[int]:
    entries = log.get("entries")
    if (
        not isinstance(entries, list)
        or log.get("total") != len(entries)
        or log.get("truncated") is not False
    ):
        raise ValueError("Trace reader did not return a complete log")
    values = []
    for entry in entries:
        require(
            isinstance(entry, dict)
            and entry.get("tracepoint_id") == trace_id
            and isinstance(entry.get("file"), str)
            and same_path(entry["file"], source)
            and entry.get("line") == line
            and entry.get("expression") == "iteration",
            f"Trace entry does not belong to the owned heartbeat site: {entry}",
        )
        value = entry.get("value")
        if not isinstance(value, str) or not value.isascii() or not value.isdecimal():
            raise ValueError(f"Heartbeat trace did not evaluate the actual loop iteration: {entry}")
        iteration = int(value)
        require(
            iteration > 0 and iteration % 20 == 0,
            f"Heartbeat trace hit the wrong iteration: {entry}",
        )
        values.append(iteration)
    return values


def _breakpoint_lines(points: dict[str, Any], source: Path) -> list[int]:
    return [
        item["line"]
        for file, entries in points.items()
        if same_path(file, source)
        for item in entries
    ]


def _top_frame(stack: dict[str, Any], source: Path, line: int, method: str) -> dict[str, Any]:
    frames = stack.get("frames")
    if not isinstance(frames, list) or not frames:
        raise ValueError("The fixture stop has no stack frame")
    frame = frames[0]
    location = frame.get("source")
    if isinstance(location, dict):
        location = location.get("path")
    require(
        isinstance(location, str)
        and same_path(location, source)
        and frame.get("line") == line
        and method in frame.get("name", ""),
        f"Unexpected fixture stop frame: {frame}",
    )
    return frame


def _completion(path: Path, sequence: int, generation: dict[str, Any]) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    expected = {key: generation[key] for key in ("generation", "pid", "startedUnixMs")}
    require(value == {**expected, "sequence": sequence}, f"Wrong fixture completion: {value}")
    return value


def _output_text(output: dict[str, Any]) -> str:
    text = output.get("output")
    if not isinstance(text, str):
        raise ValueError("The debugger returned no fixture output text")
    return text


def _heartbeat(output: dict[str, Any]) -> int:
    return max(heartbeat_iterations(_output_text(output)), default=0)


def advancing_heartbeat(before: str, current: dict[str, Any], threshold: int) -> int | None:
    candidate = heartbeat_candidate(before, _output_text(current), after_iteration=threshold)
    return None if candidate is None else int(candidate["sample"].removeprefix(HEARTBEAT_PREFIX))


async def observe_explicit_hygiene(
    peer: Peer,
    program: Path,
    cwd: Path,
    generation: dict[str, Any],
    report: dict[str, Any],
    *,
    oracle: Path,
) -> None:
    """Leave the same owned fixture running for the caller's termination check."""
    require(
        same_path(generation["program"], program) and same_path(generation["cwd"], cwd),
        "Hygiene must use the originally admitted program and working directory",
    )
    require(oracle.is_dir(), "The opted-in fixture oracle directory is missing")
    requests = [oracle / f"sample-{sequence}.request" for sequence in (1, 2)]
    completions = [oracle / f"sample-{sequence}.json" for sequence in (1, 2)]
    require(
        not any(path.exists() for path in (*requests, *completions)),
        "Hygiene oracle contains a previous episode",
    )
    source = cwd / "Program.cs"
    lines = source.read_text(encoding="utf-8-sig").splitlines()
    throw_line = _line(lines, "// NCD037_HYGIENE_THROW")
    barrier_line = _line(lines, "// NCD037_HYGIENE_AFTER_CATCH")
    trace_line = _line(lines, HEARTBEAT_PREFIX)
    scope = {"file": str(source)}
    report["identity"] = {
        key: generation[key] for key in ("generation", "pid", "birth", "startedUnixMs")
    }
    wire = report["requestIds"] = {}

    async def read(label: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        wire.setdefault(label, []).append(peer.next_id)
        is_error, body = await peer.call(tool, arguments)
        require(
            not is_error and "error" not in body and body.get("success") is not False,
            f"{label} refused the owned fixture: {body}",
        )
        data = body.get("data", body)
        require(isinstance(data, dict), f"{label} returned no object data: {body}")
        return data

    async def state(label: str) -> dict[str, Any]:
        record = stopped_state(await read(label, "get_debug_state", {}))
        require(
            record["debuggeePid"] == generation["pid"],
            f"{label} lost the original fixture: {record}",
        )
        return record

    require(
        (await state("initialState"))["state"] == "running",
        "Hygiene requires the original running fixture",
    )
    trace = await read(
        "seedTrace", "add_tracepoint", {**scope, "line": trace_line, "expression": "iteration"}
    )
    trace_id = trace.get("id")
    if not isinstance(trace_id, str) or not trace_id:
        raise ValueError("The real tracepoint was not identified")
    async def wait_trace():
        while not _trace_values(
            await read("waitTrace", "get_trace_log", {}), source, trace_line, trace_id
        ):
            await asyncio.sleep(0.15)

    try:
        await asyncio.wait_for(wait_trace(), 12)
    except asyncio.TimeoutError as error:
        raise ValueError(
            "The owned heartbeat produced no real trace entry before hygiene"
        ) from error

    async def wait_exception_stop():
        while (observed := await state("exceptionState"))["state"] == "running":
            require(
                not completions[0].exists(),
                "The enabled filter did not stop before the first catch",
            )
            await asyncio.sleep(0.1)
        return observed

    report["filterAcknowledgement"] = filters = await read(
        "enableFilters", "configure_exceptions", {"filters": ["all"]}
    )
    require(
        filters.get("configured") is True and filters.get("filters") == ["all"],
        "The exception filter write was not acknowledged",
    )
    requests[0].touch(exist_ok=False)
    try:
        exception_stop = await asyncio.wait_for(wait_exception_stop(), 12)
    except asyncio.TimeoutError as error:
        raise ValueError(
            "The armed caught throw produced no observable first-chance stop"
        ) from error
    report["exceptionStop"] = exception_stop
    require(
        exception_stop["state"] == "stopped"
        and exception_stop["stopReason"] == "exception"
        and not completions[0].exists(),
        "The enabled filter did not stop before the first catch",
    )
    info = report["exceptionInfo"] = await read("exceptionInfo", "get_exception_info", {})
    details = info.get("details") or {}
    require(
        info.get("breakMode") == "always"
        and details.get("fullTypeName") == "System.InvalidOperationException"
        and details.get("message") == "NCD037_HYGIENE_CAUGHT_1",
        "The exception stop does not identify the armed throw",
    )
    report["exceptionFrame"] = _top_frame(
        await read("exceptionStack", "get_call_stack", {"levels": 1}),
        source,
        throw_line,
        "RunHygieneEpisode",
    )

    point = await read("seedBreakpoint", "add_breakpoint", {**scope, "line": barrier_line})
    require(point.get("line") == barrier_line, "The catch barrier breakpoint moved")
    await read("resumeException", "continue_execution", {})
    stopped = report["beforeState"] = await state("beforeState")
    require(
        stopped["state"] == "stopped" and stopped["stopReason"] == "breakpoint",
        "The catch did not pass through the original fixture's breakpoint",
    )
    before_frame = report["beforeFrame"] = _top_frame(
        await read("beforeStack", "get_call_stack", {"levels": 1}), source, barrier_line, "RunLoop"
    )
    report["firstCompletion"] = _completion(completions[0], 1, generation)
    before_points = await read("beforeBreakpoints", "list_breakpoints", scope)
    require(
        sorted(_breakpoint_lines(before_points, source)) == sorted((barrier_line, trace_line)),
        "Expected the breakpoint and tracepoint before hygiene",
    )
    before_log = report["beforeTraceLog"] = await read("beforeTrace", "get_trace_log", {})
    iterations = _trace_values(before_log, source, trace_line, trace_id)
    require(bool(iterations), "The trace log was empty before explicit hygiene")
    before_output = await read("beforeOutput", "get_output", {})

    cleaned = report["clearReply"] = await read(
        "clearExplicit",
        "debug_hygiene_preflight",
        {
            **scope,
            "clear_breakpoints": True,
            "clear_trace_log": True,
            "clear_exception_filters": True,
        },
    )
    counts = cleaned.get("cleared") or {}
    require(
        cleaned.get("status") == "PASS"
        and cleaned.get("remaining_breakpoints") == []
        and cleaned.get("cleanup_errors") == []
        and counts.get("breakpoints") == 2
        and type(cleaned.get("tracepoints_removed")) is int and cleaned["tracepoints_removed"] == 1
        and counts.get("exception_filters") == 1
        and counts.get("trace_log_entries") == len(iterations),
        f"Explicit hygiene did not acknowledge all selected clears: {cleaned}",
    )
    after = report["afterState"] = await state("afterState")
    require(after == stopped, "Hygiene changed the original selected stop")
    after_frame = report["afterFrame"] = _top_frame(
        await read("afterStack", "get_call_stack", {"levels": 1}), source, barrier_line, "RunLoop"
    )
    require(
        after_frame.get("name") == before_frame.get("name"),
        "Hygiene changed the original stopped frame",
    )
    after_points = await read("afterBreakpoints", "list_breakpoints", scope)
    require(
        _breakpoint_lines(after_points, source) == [],
        "A targeted breakpoint survived explicit hygiene",
    )
    after_log = report["afterTraceLog"] = await read("afterTrace", "get_trace_log", {})
    require(
        not _trace_values(after_log, source, trace_line, trace_id),
        "The original trace log survived explicit hygiene",
    )

    requests[1].touch(exist_ok=False)
    report["resumeAfterClear"] = await read("resumeAfterClear", "continue_execution", {})
    running = report["finalState"] = await state("finalState")
    require(
        running["state"] == "running",
        f"The second caught throw or a cleared breakpoint stopped the original fixture: {running}",
    )

    async def wait_completion():
        while not completions[1].is_file():
            await asyncio.sleep(0.1)
        return _completion(completions[1], 2, generation)

    try:
        report["secondCompletion"] = await asyncio.wait_for(wait_completion(), 12)
    except asyncio.TimeoutError as error:
        raise ValueError("The second caught throw published no fixture completion") from error

    before_text = _output_text(before_output)
    before_heartbeat = _heartbeat(before_output)
    last_iteration = max(before_heartbeat, *iterations)

    async def wait_heartbeat():
        while True:
            latest = advancing_heartbeat(before_text, await read("afterOutput", "get_output", {}), last_iteration)
            if latest is not None:
                return latest
            await asyncio.sleep(0.15)

    try:
        after_heartbeat = await asyncio.wait_for(wait_heartbeat(), 12)
    except asyncio.TimeoutError as error:
        raise ValueError("The owned fixture did not pass a live heartbeat site after clearing its tracepoint") from error
    report["heartbeat"] = {"before": before_heartbeat, "after": after_heartbeat}
    final_log = report["finalTraceLog"] = await read("finalTrace", "get_trace_log", {})
    require(
        not _trace_values(final_log, source, trace_line, trace_id),
        "The cleared tracepoint fired again after resume",
    )
