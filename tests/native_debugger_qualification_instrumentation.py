"""Capture line, function and trace instrumentation on the prepared NCD-007 pair."""

import asyncio
import shutil
from functools import partial
from itertools import pairwise
from pathlib import Path, PurePosixPath, PureWindowsPath

from . import native_installed_pair as pair
from . import native_instrumentation_runner as runner
from .native_debugger_qualification_pair import CARD, PLATFORMS, PreparedDebuggerPair
from .native_inspection_wire_replay import bind_calls
from .native_instrumentation_oracle import check_entries, trace_values
from .native_instrumentation_qualification import (
    SIDES,
    TOOLS,
    bound_stop,
    frame_in_source,
    replay_trial,
    tool_request,
)
from .native_replacement_verify import frozen, load, require

TRIALS = ("stock", "programmable")
SOURCES = ("Program.cs", "ControlSites.cs")


def _platform(origin):
    platform = origin.get("platform")
    require(
        origin.get("card") == CARD
        and origin.get("scope") == "qualification"
        and platform in PLATFORMS,
        "Expected the NCD-007 instrumentation origin",
    )
    return platform


def _named(calls, label):
    return [call for key, call in calls.items() if key.partition(":")[2] == label]


def _one(calls, label):
    matching = _named(calls, label)
    require(len(matching) == 1, f"Missing or ambiguous instrumentation call: {label}")
    return matching[0]


def _exchange(call):
    return {"request": call.request, "response": call.response}


def _data(call, tool, arguments):
    require(
        tool_request(call, tool) == arguments
        and "error" not in call.body
        and "protocolError" not in call.body,
        f"Unexpected instrumentation exchange: {tool}",
    )
    return call.body["data"]


def _ordered(*calls):
    require(
        all(left.received < right.sent for left, right in pairwise(calls)),
        "Instrumentation effects were observed out of order",
    )


def _bind_stops(calls, stops):
    partners = [
        (state, key, stack)
        for (_, state), (key, stack) in pairwise(calls.items())
        if stack.request["params"]["name"] == "get_call_stack"
    ]
    require(len(partners) == len(stops), "Instrumentation stop observations do not match the wire")
    for (state, key, stack), stop in zip(partners, stops, strict=True):
        status = _data(state, "get_debug_state", {})
        frames = _data(stack, "get_call_stack", {"levels": 1})["frames"]
        require(
            key.partition(":")[2] == f"{stop['site']}-stack"
            and status["debuggeePid"] == stop["target"][0]
            and status["state"] == stack.body.get("state") == "stopped"
            and status["stopReason"] == "breakpoint"
            and bool(frames)
            and frames[0] == stop["frame"],
            "Instrumentation stack did not come from the original stopped owner",
        )


def _bind_trial(raw, side, origin, project):
    record = load(raw / "observation.json")
    entry, stock = origin[f"{side}Entry"], origin["stockAdapter"]
    flags = ["--legacy-compat"] if side == "candidate" else []
    cleanup = record["cleanup"]
    require(
        record["side"] == side
        and record["entry"] == entry
        and record["adapter"] == stock
        and record["arguments"] == [*flags, "--project", str(project.parent)]
        and record["error"] is None
        and record["eof"] is True
        and record["forced"] is False
        and type(record["peerExit"]) is int
        and record["peerExit"] == 0
        and cleanup["complete"] is True
        and cleanup["windowComplete"] is True
        and cleanup["remaining"] == []
        and cleanup["unidentifiedPids"] == [],
        f"{side} instrumentation did not drain the prepared installed peer",
    )
    path_type = type(project)
    adapter = path_type(stock["path"])
    images = [(row["pid"], path_type(row["image"])) for row in cleanup["observed"] if row["image"]]
    require(
        {image for _, image in images if image.stem.lower() == "netcoredbg"} == {adapter},
        f"{side} instrumentation did not observe the prepared adapter image",
    )
    if side == "candidate":
        require(
            (record["connection"]["pid"], path_type(entry)) in images
            and not any(image.name.lower().startswith(("python", "pypy")) for _, image in images),
            "Instrumentation did not use the standalone native peer",
        )
    calls = bind_calls(load(raw / "frames.json"), record["calls"])
    _ordered(*calls.values())
    _bind_stops(calls, record["stops"])
    launch = _one(calls, "start_debug")
    program = project.parent / "bin/Debug/net8.0" / f"{runner.FIXTURE}.dll"
    expected = {
        "program": str(program),
        "cwd": str(project.parent),
        "stop_at_entry": False,
        "pre_build": False,
        "build_project": str(project),
        "env": {
            "NCD039_ORACLE_DIR": str(project.parent.parent / raw.parent.name / side),
            "NCD039_ORACLE_NONCE": record["nonce"],
        },
    }
    started = _data(launch, "start_debug", expected)
    require(
        started.get("success") is True and path_type(started["program"]) == program,
        "Instrumentation did not launch the owned fixture",
    )
    return calls, record


def _prove_stock(directory, source, calls, effect):
    def one(label):
        return _one(calls, label)

    def site(label):
        return {"file": str(source), "line": runner.marker(directory / source.name, label)}

    direct_site = {**site("TRACE"), "expression": "counter"}
    grouped_site = {**site("GROUP_TRACE"), "expression": "traced"}
    group_point = site("GROUP_POINT")
    direct = _data(one("add_tracepoint"), "add_tracepoint", direct_site)
    group = _data(
        one("instrumentation_group_create"),
        "instrumentation_group_create",
        {
            "name": runner.GROUP,
            "breakpoints": [group_point],
            "tracepoints": [grouped_site],
        },
    )
    (grouped,) = group["tracepoints"]
    direct_id, group_id = direct["id"], grouped["id"]
    require(
        all(isinstance(ident, str) and ident for ident in (direct_id, group_id))
        and direct_id != group_id
        and group["status"] == "PASS"
        and group["group"] == runner.GROUP
        and all(direct.get(key) == value for key, value in direct_site.items())
        and all(grouped.get(key) == value for key, value in grouped_site.items()),
        "The direct and grouped tracepoints did not bind to their original fixture sites",
    )

    marked, filtered = one("mark_trace_cursor"), one("mark-filtered-cursor")
    cursor = _data(marked, "mark_trace_cursor", {})["cursor"]
    filtered_cursor = _data(filtered, "mark_trace_cursor", {"tracepoint_id": direct_id})["cursor"]
    require(
        cursor["buffer_size"] == filtered_cursor["buffer_size"] == 0
        and cursor["tracepoint_id"] is None
        and filtered_cursor["tracepoint_id"] == direct_id,
        "The original trace cursors were not empty and scoped as requested",
    )
    other = source.with_name("ControlSites.cs")
    (file_clear, *global_clear) = _named(calls, "clear_breakpoints")
    readback = one("readback-after-file-clear")
    require(
        _data(file_clear, "clear_breakpoints", {"file": str(other)})["removed"] == 1
        and _data(readback, "list_breakpoints", {"file": str(other)}) == {str(other): []},
        "Scoped clear did not remove only the requested file breakpoint",
    )
    initial_stack, *_ = _named(calls, "after-function-stack")
    initial = effect["stops"][0]
    require(
        initial["phase"] == "first"
        and initial["site"] == "after-function"
        and initial["target"] == effect["generations"][0]
        and frame_in_source(initial["frame"], other)
        and initial["frame"]["line"] == runner.marker(directory / other.name, "OTHER_FILE")
        and _data(initial_stack, "get_call_stack", {"levels": 1})["frames"][0] == initial["frame"],
        "Scoped clear did not follow the original secondary file stop",
    )
    observed_stop = one("before-group-point-stack")
    inspect = one("instrumentation_group_inspect")
    _ordered(
        marked,
        filtered,
        initial_stack,
        file_clear,
        readback,
        one("continue-before-group-point"),
        observed_stop,
        inspect,
    )
    inspected = _data(inspect, "instrumentation_group_inspect", {"name": runner.GROUP})
    (point,), (point_trace,) = inspected["breakpoints"], inspected["tracepoints"]
    require(
        inspected["group"] == runner.GROUP
        and point["hit_count"] == 1
        and all(point.get(key) == value for key, value in group_point.items())
        and point_trace["id"] == group_id,
        "Group inspection reported a hit for a different breakpoint or tracepoint",
    )

    deltas, logs = _named(calls, "get_trace_delta"), _named(calls, "get_trace_log")
    require(len(deltas) == len(logs) == 2, "Expected the original direct and grouped trace streams")
    first_journal = next(iter(effect["journal"].values()))
    limited, second_page = one("filtered-limit-one"), one("filtered-next-page")
    for index, (ident, location) in enumerate(((direct_id, direct_site), (group_id, grouped_site))):
        delta = _data(deltas[index], "get_trace_delta", {"cursor": cursor, "tracepoint_id": ident})
        log = _data(logs[index], "get_trace_log", {"tracepoint_id": ident, "since": None})
        entries = delta["entries"]
        require(
            delta["stale"] is False
            and delta["truncated"] is False
            and log["truncated"] is False
            and delta["cursor"] == cursor
            and delta["next_cursor"]["tracepoint_id"] == ident
            and entries == log["entries"],
            "Trace cursor and log did not retain the same evaluations",
        )
        check_entries(
            entries,
            ident,
            source,
            location["line"],
            location["expression"],
            trace_values(first_journal, "first", group_trace=index == 1),
        )
        if index == 0:
            page = _data(limited, "get_trace_delta", {"cursor": filtered_cursor, "limit": 1})
            next_cursor = page.get("next_cursor")
            require(
                page["cursor"] == filtered_cursor
                and page["entries"] == entries[:1]
                and page["stale"] is False
                and page["limited"] is True
                and isinstance(next_cursor, dict) and next_cursor != filtered_cursor
                and next_cursor.get("tracepoint_id") == direct_id,
                "The filtered cursor did not return the first direct trace entry and advance",
            )
            next_page = _data(second_page, "get_trace_delta", {"cursor": next_cursor, "limit": 1})
            require(
                len(entries) >= 2 and next_page["entries"] == entries[1:2]
                and next_page["cursor"] == next_cursor and next_page["stale"] is False,
                "The advanced cursor did not return the second direct trace entry",
            )
        else:
            require(
                point_trace["hit_count"] == len(entries)
                and point_trace["logs"]
                == [
                    {key: row[key] for key in ("line", "expression", "value", "tracepoint_id")}
                    for row in entries
                ],
                "Group inspection did not retain the witnessed trace evaluations",
            )
    group_clear, remove = one("instrumentation_group_clear"), one("remove_tracepoint")
    log_clear, expired = one("clear_trace_log"), one("cleared-cursor")
    cleared = _data(group_clear, "instrumentation_group_clear", {"name": runner.GROUP})
    require(
        cleared["status"] == "PASS"
        and cleared["group"] == runner.GROUP
        and cleared["removed"] == {"breakpoints": 1, "tracepoints": 1}
        and _data(remove, "remove_tracepoint", {"tracepoint_id": direct_id})["removed"] == direct_id
        and _data(log_clear, "clear_trace_log", {})["cleared"] == 6
        and runner.expired_cursor(_data(expired, "get_trace_delta", {"cursor": cursor})),
        "Group, direct tracepoint, or original cursor did not retire",
    )
    first_pass, second_pass = _named(calls, "continue-before-checkpoint")
    checkpoints = _named(calls, "before-checkpoint-stack")
    first_stop = next(stop for stop in effect["stops"] if stop["site"] == "before-checkpoint")
    bound_stop(first_pass, checkpoints[0], first_stop, source, site("CHECKPOINT")["line"])
    _ordered(
        inspect,
        deltas[0],
        logs[0],
        deltas[1],
        logs[1],
        limited,
        second_page,
        group_clear,
        first_pass,
        checkpoints[0],
        remove,
        log_clear,
        expired,
        second_pass,
    )
    if effect["confirmedReferenceDifference"] is None:
        after_pass = one("removed-traces-before-restart")
        restart, retired = one("restart_debug"), one("retired-cursor")
        (remaining,) = global_clear
        original_stop = effect["stops"][-2]
        bound_stop(second_pass, checkpoints[1], original_stop, source, site("CHECKPOINT")["line"])
        _ordered(
            second_pass,
            after_pass,
            restart,
            checkpoints[-1],
            retired,
            remaining,
            one("continue-through-natural-exit"),
        )
        require(
            original_stop["target"] == effect["generations"][0]
            and effect["stops"][-1]["target"] == effect["generations"][1]
            and _data(restart, "restart_debug", {"rebuild": False})["success"] is True
            and runner.expired_cursor(_data(retired, "get_trace_delta", {"cursor": cursor}))
            and _data(remaining, "clear_breakpoints", {})["removed"] == 1,
            "The same cursor did not expire across the owned replacement and global clear",
        )
    else:
        require(
            not global_clear and not _named(calls, "restart_debug"),
            "The released scoped-clear difference cannot also prove restart or global clear",
        )


def _prove_programmable(directory, source, side, calls, effect):
    function = "NativeInstrumentApp.Program.FunctionSite"
    function_line = runner.marker(directory / source.name, "FUNCTION")
    checkpoint = runner.marker(directory / source.name, "CHECKPOINT")
    condition = 'phase == "second"'
    first, second = effect["stops"]
    function_add, line_add = (
        _one(calls, name) for name in ("add_function_breakpoint", "add_breakpoint")
    )
    function_remove = _one(calls, "remove_function_breakpoint")
    function_stack = _one(calls, "before-function-stack")
    continued = _one(calls, "continue-before-checkpoint")
    require(
        _data(
            function_add,
            "add_function_breakpoint",
            {
                "function_name": function,
                "condition": None,
                "hit_condition": None,
            },
        )["function"]
        == function
        and _data(
            line_add,
            "add_breakpoint",
            {
                "file": str(source),
                "line": checkpoint,
                "condition": condition,
                "hit_condition": None,
            },
        )["condition"]
        == condition
        and _data(function_remove, "remove_function_breakpoint", {"function_name": function})[
            "removed"
        ]
        is True
        and tool_request(function_stack, "get_call_stack") == {"levels": 1}
        and function_stack.body.get("state") == "stopped"
        and function_stack.body["data"]["frames"][0] == first["frame"]
        and first["frame"]["line"] in (function_line - 1, function_line)
        and frame_in_source(first["frame"], source)
        and first["frame"]["name"].endswith(".FunctionSite()")
        and first["target"] == second["target"] == effect["generations"][0],
        "Function breakpoint and condition were not observed on the owned fixture",
    )
    _ordered(
        function_add,
        line_add,
        _one(calls, "start_debug"),
        function_stack,
        function_remove,
        continued,
    )
    stopped = _one(calls, "before-checkpoint-stack")
    bound_stop(continued, stopped, second, source, checkpoint)
    cleared = _one(calls, "remove_breakpoint")
    require(
        _data(cleared, "remove_breakpoint", {"file": str(source), "line": checkpoint})["removed"]
        is True,
        "The condition was not retired after the true stop",
    )
    _ordered(stopped, cleared, _one(calls, "continue-through-natural-exit"))
    if side == "candidate":
        rejected, removed = (
            _one(calls, label)
            for label in ("hit-count-not-advertised", "remove-unsupported-intent")
        )
        other = {
            "file": str(source.with_name("ControlSites.cs")),
            "line": runner.marker(directory / "ControlSites.cs", "OTHER_FILE"),
        }
        require(
            tool_request(rejected, "add_breakpoint") == {**other, "hit_condition": "2"}
            and rejected.body.get("state") == "stopped"
            and _data(removed, "remove_breakpoint", other)["removed"] is True,
            "The refused stock hit-condition intent was not the one removed",
        )
        _ordered(function_remove, rejected, removed, continued)


def _profiles(platform, trials):
    definitions = frozen("catalog")["catalog"]["tools"]
    profiles = {}
    for tool in TOOLS:
        rows = []
        for option in (None, *definitions[tool]["inputSchema"]["properties"]):
            anchor = f"tool:{tool}" if option is None else f"tool:{tool}/{option}"
            samples = {side: {} for side in SIDES}
            for scope, peers in trials.items():
                for side, calls in peers.items():
                    selected = [
                        _exchange(call)
                        for call in calls.values()
                        if call.request["params"]["name"] == tool
                        and (option is None or option in call.request["params"]["arguments"])
                    ]
                    if selected:
                        samples[side][scope] = {
                            "wire": f"instrumentation/{scope}/{side}/frames.json",
                            "exchanges": selected,
                        }
            actual, reference = (samples[side] for side in SIDES)
            require(
                bool(actual) and bool(reference), f"No installed instrumentation call: {anchor}"
            )
            observed = f"{platform}: {tool} in {', '.join(actual)}"
            if option == "hit_condition":
                observed += "; explicit null on both peers, no capable-adapter hit count exercised"
                if tool == "add_breakpoint":
                    observed += "; native non-null stock refusal retained"
            rows.append(
                {
                    "id": anchor,
                    "observed": observed,
                    "request": {
                        scope: [item["request"] for item in sample["exchanges"]]
                        for scope, sample in actual.items()
                    },
                    "actual": actual,
                    "reference": reference,
                }
            )
        profiles[tool] = rows
    return profiles


def replay(output: Path, origin: dict) -> dict:
    """Reconstruct instrumentation profiles and effects from this attempt's retained originals."""
    platform = _platform(origin)
    identity = load(output / "identity.json")
    require(identity["origin"] == origin, "Instrumentation capture used a different installed pair")
    path_type = PureWindowsPath if platform == "windows-x64" else PurePosixPath
    project = path_type(identity["project"])
    require(
        project.is_absolute() and project.name == f"{runner.FIXTURE}.csproj",
        "Invalid instrumentation fixture project",
    )
    capability = load(output / "programmable" / "stock-initialize.json")
    require(
        capability["adapter"] == origin["stockAdapter"]["path"],
        "Capability probe used a different stock debugger",
    )
    trials, witness = {}, {side: {} for side in SIDES}
    for scope in TRIALS:
        directory = output / scope
        sources = identity["sources"]
        require(
            sources.keys() == set(SOURCES)
            and all(pair.sha256(directory / name) == sources[name] for name in SOURCES),
            "Instrumentation source differs from the built fixture",
        )
        trials[scope] = {}
        for side in SIDES:
            raw = directory / side
            calls, record = _bind_trial(raw, side, origin, project)
            effect = replay_trial(directory, side, scope, platform, project.parent, record, calls)
            source = project.with_name("Program.cs")
            if scope == "stock":
                _prove_stock(directory, source, calls, effect)
            else:
                _prove_programmable(directory, source, side, calls, effect)
            witness[side][scope] = {"wire": f"instrumentation/{scope}/{side}/frames.json", **effect}
            trials[scope][side] = calls
    return {
        "profiles": _profiles(platform, trials),
        "witness": witness,
        "stockCapability": capability,
    }


async def _observe_pair(prepared, work, output, sdk, project, program):
    entries = {"candidate": prepared.candidate, "reference": prepared.reference.executable}
    for scope in TRIALS:
        directory = output / scope
        directory.mkdir()
        for name in SOURCES:
            shutil.copyfile(project.with_name(name), directory / name)
        for side, entry in entries.items():
            peer_work = work / scope / side
            peer_work.mkdir(parents=True)
            environment = runner.private_env(
                peer_work, prepared.origin["platform"], sdk, entry, side == "candidate"
            )
            exercise = None
            if scope == "programmable":
                exercise = partial(runner.Journey.exercise_programmable, explicit_hit_default=True)
                if side == "candidate":
                    await runner.stock_capabilities(
                        prepared.adapter, environment, peer_work, directory
                    )
            elif side == "candidate":
                environment["LOG_LEVEL"] = "DEBUG"
            await runner.observe(
                side,
                entry,
                prepared.adapter,
                environment,
                peer_work,
                directory / side,
                program,
                project.with_name("Program.cs"),
                scope,
                exercise=exercise,
            )


def capture(prepared: PreparedDebuggerPair, checkout: Path) -> dict:
    """Build only the owned fixture and run both installed instrumentation trials."""
    origin = prepared.origin
    _platform(origin)
    require(
        str(prepared.candidate) == origin["candidateEntry"]
        and str(prepared.reference.executable) == origin["referenceEntry"]
        and origin["stockAdapter"]
        == {"path": str(prepared.adapter), "sha256": pair.sha256(prepared.adapter)},
        "Instrumentation inputs differ from the prepared installed pair",
    )
    sdk = pair.dotnet_host()
    require(sdk is not None, "Instrumentation needs the hosted .NET SDK")
    work, output = prepared.scratch / "instrumentation", prepared.evidence / "instrumentation"
    fixture = work / "fixture"
    fixture.mkdir(parents=True)
    output.mkdir()
    project = fixture / f"{runner.FIXTURE}.csproj"
    for name in (project.name, *SOURCES):
        shutil.copyfile(checkout / "tests" / "fixtures" / runner.FIXTURE / name, fixture / name)
    pair.command(
        [str(sdk), "build", str(project), "-c", "Debug", "--disable-build-servers"], fixture, 120
    )
    program = fixture / "bin/Debug/net8.0" / f"{runner.FIXTURE}.dll"
    pair.save(
        output / "identity.json",
        {
            "origin": origin,
            "project": str(project),
            "fixtureSha256": pair.sha256(program),
            "pdbSha256": pair.sha256(program.with_suffix(".pdb")),
            "sources": {name: pair.sha256(fixture / name) for name in SOURCES},
        },
    )
    asyncio.run(_observe_pair(prepared, work, output, sdk, project, program))
    return replay(output, origin)
