"""Observe ordinary launch defaults and activity bounds on one freshly built console."""

from __future__ import annotations

import asyncio
import json
import math
import time
import uuid
from pathlib import Path
from typing import Any

from . import native_lifecycle_launch as launch
from . import native_lifecycle_observations as observations

CONFIGURATION = "Release"
WINDOW_ERROR = "window_ms must be an integer from 1 to 30000"
NULLABLE_FRESHNESS = {
    "expected_process_id": None,
    "expected_process_name": None,
    "expected_workspace": None,
    "expected_sources": None,
    "expected_modules": None,
    "expected_artifacts": None,
    "require_active_process": False,
}


def require_nullable_freshness(body: dict[str, Any], pid: int) -> dict[str, Any]:
    record = observations.freshness(body)
    data = launch.data_of(body)
    process, workspace = data["process"], data["workspace"]
    missing = object()
    launch.require(
        type(process.get("process_id")) is int and process["process_id"] == pid,
        "Nullable freshness did not report the retained PID",
    )
    launch.require(
        record["status"] == "PASS" and not record["warnings"] and not record["mismatches"],
        f"Nullable freshness applied a stale expectation: {record!r}",
    )
    launch.require(
        process.get("expected_process_id", missing) is None
        and process.get("expected_process_name", missing) is None
        and workspace.get("expected", missing) is None
        and workspace.get("matched", missing) is None
        and data["loaded_sources"].get("expected") == []
        and data["modules"].get("expected") == []
        and data["artifacts"].get("existing") == []
        and data["artifacts"].get("missing") == [],
        f"Nullable freshness retained a stale expectation: {record!r}",
    )
    return record


def require_window_refusal(is_error: bool, body: dict[str, Any]) -> dict[str, Any]:
    data = launch.data_of(body)
    launch.require(
        launch.refusal_of(is_error, body) == WINDOW_ERROR
        and body.get("error") == WINDOW_ERROR
        and launch.state_event(body) == "running"
        and all(
            "windowMs" not in level
            and ("success" not in level or level["success"] is False)
            and ("error" not in level or level["error"] == WINDOW_ERROR)
            and ("state" not in level or launch.state_event(level) == "running")
            for level in (body, data)
        ),
        f"Expected a running-session window_ms bounds refusal, got {body!r}",
    )
    return {"kind": "window_ms_out_of_range", "error": body["error"], "state": "running"}


def require_running_window(
    record: dict[str, Any], pid: int, window_ms: int, *,
    client_elapsed_ms: float | None, allow_coarse_clock: bool = False,
    historical_without_client_time: bool = False,
) -> str:
    launch.require(
        type(record["windowMs"]) is int and record["windowMs"] == window_ms,
        f"Expected exactly {window_ms} ms, got {record['windowMs']!r}",
    )
    start, end = record["start"], record["end"]
    for snapshot in (start, end):
        launch.require(
            snapshot["state"] == "running"
            and type(snapshot["debuggeePid"]) is int
            and snapshot["debuggeePid"] == pid,
            f"The window did not cover the retained running PID {pid}: {snapshot!r}",
        )
    started, ended, elapsed = (record[key] for key in ("startedAt", "endedAt", "elapsedMs"))
    launch.require(
        all(
            type(value) in (int, float) and math.isfinite(value)
            for value in (started, ended, elapsed)
        ),
        "Activity did not report finite timing readings",
    )
    coarse_minimum = allow_coarse_clock and window_ms == 1 and started == ended and elapsed == 0
    if not coarse_minimum:
        launch.require(
            ended > started
            and elapsed > 0
            and abs(elapsed - (ended - started) * 1000) <= observations.ELAPSED_CONSISTENCY_MS
            and elapsed >= window_ms - observations.TIMER_GRANULARITY_MS,
            f"Activity readings do not establish a {window_ms} ms window: "
            f"{started}, {ended}, {elapsed}",
        )
    if client_elapsed_ms is None and historical_without_client_time:
        return "client-time-unavailable-unproven"
    if (client_elapsed_ms is None or type(client_elapsed_ms) not in (int, float)
            or not math.isfinite(client_elapsed_ms) or client_elapsed_ms <= 0):
        raise ValueError(f"Activity did not report a positive finite client round trip: {client_elapsed_ms!r}")
    if coarse_minimum:
        launch.require(client_elapsed_ms >= window_ms,
                       "The coarse released observation lacks a client round trip at least as long as requested")
        return "coarse-released-clock-unproven"
    if elapsed > client_elapsed_ms + observations.CLIENT_CLOCK_TOLERANCE_MS:
        if allow_coarse_clock:
            quantum = math.ceil(observations.TIMER_GRANULARITY_MS)
            if window_ms == 1:
                rounding = observations.ELAPSED_CONSISTENCY_MS
                coarse_overrun = (client_elapsed_ms >= window_ms
                                  and math.floor(observations.TIMER_GRANULARITY_MS) - rounding
                                  <= elapsed <= quantum + rounding)
            else:
                coarse_overrun = (client_elapsed_ms >= window_ms - quantum
                                  and elapsed - client_elapsed_ms <= quantum)
            if coarse_overrun:
                return "coarse-released-clock-unproven"
        raise ValueError(f"Activity interval {elapsed} ms exceeds the client round trip {client_elapsed_ms} ms")
    return "monotonic-window" if elapsed >= window_ms else "timer-short-unproven"


def require_running_state(body: dict[str, Any], pid: int) -> dict[str, Any]:
    data = launch.data_of(body)
    record = observations.stopped_state(body)
    launch.require(
        record["state"] == "running"
        and record["execState"] == "running"
        and record["stopReason"] is None
        and record["debuggeeAlive"] is True
        and type(record["debuggeePid"]) is int
        and record["debuggeePid"] == pid,
        f"Peer does not report the retained PID {pid} running: {record!r}",
    )
    return {**record, **{key: data[key] for key in ("lastResumeAt", "lastStopAt") if key in data}}


def retained_process(
    owned: launch.Owned, generation: str, pid: int, birth: float
) -> dict[str, Any]:
    lifetime = (pid, birth)
    launch.require(
        owned.generations.get(generation) == lifetime and owned.ancestry(lifetime),
        f"The original fixture identity {lifetime!r} is no longer retained",
    )
    process = launch.need(launch.live(*lifetime), f"Retained fixture PID {pid} is not live")
    cwd, arguments = process.cwd(), process.cmdline()
    launch.require(
        launch.same_path(cwd, owned.program.parent),
        f"OS cwd {cwd!r} is not the staged program directory {owned.program.parent}",
    )
    launch.require(
        bool(arguments)
        and launch.same_program(arguments[-1], owned.program)
        and owned.names_program(process, arguments),
        f"OS command line does not end at the staged program (no extra argv): {arguments!r}",
    )
    return {"pid": pid, "birth": birth, "image": process.exe(), "cwd": cwd, "arguments": arguments}


async def _read(
    peer: launch.Peer, tool: str, arguments: dict[str, Any], timeout: float = launch.CALL_TIMEOUT
) -> dict[str, Any]:
    is_error, body = await peer.call(tool, arguments, timeout)
    refusal = launch.refusal_of(is_error, body)
    launch.require(refusal is None, f"{tool} was refused: {refusal}")
    return body


async def _output(peer: launch.Peer) -> str:
    return launch.output_text(await _read(peer, "get_output", {"clear": False}))


async def _align_default_window(peer: launch.Peer) -> None:
    # The fixture sleeps 50 ms per iteration. A Windows timer tick can push 20
    # sleeps past 1 s, so start the default window partway into a heartbeat period.
    before = (await _output(peer)).count(observations.HEARTBEAT_PREFIX)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        await asyncio.sleep(0.05)
        if (await _output(peer)).count(observations.HEARTBEAT_PREFIX) > before:
            await asyncio.sleep(0.4)
            return
    raise ValueError("The running fixture never produced a heartbeat for the default window")


async def observe(
    peer: launch.Peer,
    owned: launch.Owned,
    profile: Path,
    program: Path,
    project: Path,
    stages: dict,
    *,
    allow_coarse_minimum: bool = False,
) -> dict[str, Any]:
    report: dict[str, Any] = {"activity": {}, "requests": []}
    stages["launchOptions"] = report
    first_frame = len(peer.frames)
    generation = f"launch-options-{uuid.uuid4().hex}"
    project_file = project / launch.PROJECT_FILE
    expected_program = project / "bin" / CONFIGURATION / launch.BUILD_TARGET / program.name
    try:
        launch.require(
            program.is_absolute()
            and launch.same_path(program, expected_program)
            and program.name == "NativePauseApp.dll"
            and launch.same_path(program, owned.program)
            and not program.exists(),
            f"Expected the absent pinned Release assembly: {program}",
        )
        launch.require(
            project_file.is_file(), f"The staged project file is missing: {project_file}"
        )
        report["artifactBeforeLaunch"] = {"path": str(program), "exists": False}

        profile_data = json.loads(profile.read_text(encoding="utf-8"))
        profile_data["profiles"][profile_data["defaultProfile"]]["env"][
            launch.GENERATION_VARIABLE
        ] = generation
        profile.write_text(json.dumps(profile_data, indent=2), encoding="utf-8")
        launch_request = {
            "program": str(program),
            "cwd": None,
            "args": None,
            "env": None,
            "launch_profile": None,
            "build_project": str(project_file),
            "build_configuration": CONFIGURATION,
            "stealth_mode": False,
        }
        start_id = peer.next_id
        await _read(peer, "start_debug", launch_request, launch.RESTART_TIMEOUT)
        report["start"] = {"requestId": start_id, "generation": generation}

        build = launch.build_report(await _read(peer, "get_build_diagnostics", {}))
        report["build"] = build
        launch.require(
            build.get("success") is True
            and type(build.get("exitCode")) is int
            and build["exitCode"] == 0
            and build.get("command") == "build"
            and build.get("configuration") == CONFIGURATION
            and launch.names_project(build, project_file),
            f"Public diagnostics do not prove a successful Release build of {project_file}: "
            f"{build!r}",
        )
        report["assembly"] = launch.artifact(program)
        launch.require(
            report["assembly"]["size"] > 0, f"Release build created an empty assembly: {program}"
        )

        facts, text = await launch.await_facts(peer, generation)
        report["facts"] = facts
        report["factsLine"] = launch.facts_line(text, facts)
        state = await launch.await_state(peer, "running")
        pid = facts["pid"]
        report["state"] = require_running_state(state, pid)
        observations.require_same_lifetime(facts, pid, program)
        launch.require(
            launch.same_path(facts["cwd"], program.parent) and len(facts["argv"]) == 1,
            f"Null cwd/argv did not select the program directory and no arguments: {facts!r}",
        )
        environment = dict(
            zip(launch.FACT_ENVIRONMENT, (launch.PROFILE_VALUE_A, None, launch.PROFILE_VALUE_C))
        )
        launch.require(
            launch.fact_environment(facts) == environment,
            f"The fixture did not receive the default profile environment: {facts['env']!r}",
        )
        owned.sample()
        row = owned.retain(facts, generation, arguments=())
        birth = row["birth"]
        report["osProcess"] = retained_process(owned, generation, pid, birth)

        fresh = await _read(peer, observations.FRESHNESS, dict(NULLABLE_FRESHNESS))
        report["freshness"] = {"result": require_nullable_freshness(fresh, pid)}
        after_freshness = require_running_state(await launch.state_body(peer), pid)
        report["freshness"]["stateAfter"] = after_freshness
        launch.require(
            after_freshness == report["state"], "Freshness changed the public execution state"
        )
        report["freshness"]["osProcessAfter"] = retained_process(owned, generation, pid, birth)

        for invalid in (0, 30001):
            is_error, body = await peer.call(observations.ACTIVITY, {"window_ms": invalid})
            report["activity"][str(invalid)] = require_window_refusal(is_error, body)
        report["activity"]["stateAfterRefusals"] = require_running_state(
            await launch.state_body(peer), pid
        )

        for key, args, expected_ms in (
            ("1", {"window_ms": 1}, 1),
            ("default", {}, 1000),
            ("30000", {"window_ms": 30000}, 30000),
        ):
            if key == "default":
                await _align_default_window(peer)
            before = await _output(peer) if expected_ms > 1 else ""
            client_start = time.perf_counter_ns()
            body = await _read(peer, observations.ACTIVITY, args)
            client_elapsed_ms = (time.perf_counter_ns() - client_start) / 1_000_000
            record = observations.activity(body)
            sample = report["activity"][key] = {
                "window": record, "clientElapsedMs": client_elapsed_ms,
            }
            sample["timing"] = require_running_window(
                record, pid, expected_ms, allow_coarse_clock=allow_coarse_minimum,
                client_elapsed_ms=client_elapsed_ms,
            )
            if expected_ms > 1:
                after = await _output(peer)
                observations.require_activity(record, pid, expected_ms)
                sample["heartbeat"] = observations.require_heartbeat(before, after)
            sample["osProcessAfter"] = retained_process(owned, generation, pid, birth)

        stop_id = peer.next_id
        stop = await launch.stop_and_confirm(peer, owned, generation)
        report["stop"] = {**stop, "requestId": stop_id, "pid": pid, "birth": birth}
        launch.require(
            stop["state"] == "idle"
            and stop["liveFixtures"] == 0
            and launch.live(pid, birth) is None,
            f"The original fixture survived the terminal stop: {stop!r}",
        )
        return report
    finally:
        # Keep the actual outgoing IDs, including failed calls and intermediate polls.
        report["requests"] = [
            {"id": frame["id"], "tool": frame["params"]["name"]}
            for frame in peer.frames[first_frame:]
            if frame["direction"] == "sent" and frame.get("method") == "tools/call"
        ]
