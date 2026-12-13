"""Installed POSIX smoke probes against the registered NativePauseApp console fixture."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path, PurePosixPath
from uuid import uuid4

from . import native_posix_behavior as behavior
from . import native_posix_smoke_controls as controls
from . import native_smoke_plan_files as plans
from . import native_smoke_probe_profiles as probes
from .native_expression_receipt import transactions
from .native_install_runner import require

SCENARIO = behavior.ACTIVE_SMOKE
SOURCE = "fixture-source.cs"
FIXTURE = Path(__file__).parent / "fixtures" / "NativePauseApp" / "Program.cs"
CALLER_SITE = 'Console.WriteLine($"NATIVE_PAUSE_HEARTBEAT iteration={iteration}");'
GUARD_SITE = "iteration = unchecked(iteration + 1);"
SIBLING_SITE = "if (iteration % 20 == 0)"
HEARTBEAT = re.compile(r"NATIVE_PAUSE_HEARTBEAT iteration=([1-9][0-9]*)")
TRACE_FIELDS = ("timestamp", "file", "line", "expression", "value", "thread_id", "tracepoint_id")
TOOLS = {plans.STATE, "start_debug", "stop_debug", "get_output_tail", "output_checkpoint", "add_tracepoint",
         "get_trace_log", "pause_execution", "add_breakpoint", "list_breakpoints", "remove_tracepoint", probes.VALIDATE_PROBE, probes.RUN_PROBE,
         probes.WAIT, plans.RESULT, controls.MARK, probes.EVENT_DELTA}
PROFILES = {
    f"tool:{controls.MARK}/include_debug_output": ("mark-both", controls.MARK, "include_debug_output"),
    f"tool:{controls.MARK}/include_trace_source": ("mark-both", controls.MARK, "include_trace_source"),
    f"tool:{probes.RUN_PROBE}/tracepoint_guard": ("guard-run", probes.RUN_PROBE, "tracepoint_guard"),
}


def fixture_lines(raw):
    lines = raw.decode("utf-8-sig").splitlines()
    return tuple(next(n for n, line in enumerate(lines, 1) if line.strip() == marker)
                 for marker in (CALLER_SITE, GUARD_SITE, SIBLING_SITE))


def original_target(snapshot, pid, states):
    require(type(pid) is int and snapshot.get("debuggeePid") == pid and snapshot.get("debuggeeAlive") is True
            and snapshot.get("state") in states, "original debugger state does not identify the owned fixture")


def cursor_mark(packet, run_id, sources):
    cursor = packet["cursor"]
    require(packet["status"] == "PASS" and packet["final"] is True and packet["run_id"] == cursor["run_id"] == run_id
            and set(cursor.get("sources", {})) == sources
            and packet["agent_mode"]["profile"] == "compact", "mark changed the original run or source selection")
    return cursor


def source_page(packet, cursor, run_id):
    next_cursor = packet["cursor"]
    sources = packet.get("source_deltas", {})
    require(packet["status"] == "PASS" and packet["final"] is True and packet["run_id"] == next_cursor["run_id"] == run_id
            and packet["events"] == [] and next_cursor["after_cursor"] == cursor["after_cursor"]
            and sources.keys() == cursor["sources"].keys() == next_cursor["sources"].keys(),
            "delta changed the original run, lifecycle position or selected sources")
    for name, page in sources.items():
        previous, current = cursor["sources"][name], next_cursor["sources"][name]
        entries, available = page["entries"], page["available"]
        require(type(available) is int and available >= 0 and page["limit"] == 64
                and len(entries) == min(available, 64) and page["limited"] is (available > 64)
                and page["stale_cursor"] is False and page["dropped_count"] == 0
                and page.get("truncated", False) is False
                and ("session" not in previous or current.get("session") == previous["session"]),
                f"{name} lost, replaced or truncated original entries")
        if name == "debug_output":
            start = previous["after_sequence"]
            require([entry["sequence"] for entry in entries] == list(range(start + 1, start + 1 + len(entries)))
                    and current["after_sequence"] == start + len(entries), "debug output skipped or replayed a sequence")
        if name == "trace_source":
            timestamp = previous.get("after_timestamp")
            require(timestamp is None or all(row["timestamp"] >= timestamp for row in entries),
                    "trace page returned data before the mark")
            if "after_sequence" in previous:
                require(current["after_sequence"] == previous["after_sequence"] + len(entries),
                        "trace continuation skipped or replayed a sequence")
    return {name: page["entries"] for name, page in sources.items()}


def matching_heartbeat(entries, caller, source, line):
    output = {text for row in entries["debug_output"] if row["category"] == "stdout"
              for text in row["text"].splitlines() if HEARTBEAT.fullmatch(text)}
    for trace in entries["trace_source"]:
        text = f"NATIVE_PAUSE_HEARTBEAT iteration={trace['value']}"
        if (text in output and trace["tracepoint_id"] == caller and trace["file"] == str(source)
                and trace["line"] == line and trace["expression"] == "iteration"):
            return text, tuple(trace[key] for key in TRACE_FIELDS)
    return None


async def final_result(wire, label, run_id):
    waited = await wire.call(label + "-wait", probes.WAIT, run_id=run_id, timeout_ms=8000)
    result = await wire.call(label + "-result", plans.RESULT, run_id=run_id)
    require(waited.get("run_id") == result.get("run_id") == run_id
            and waited.get("final") is result.get("final") is True and waited["status"] == result["status"],
            f"{label}: wait and retained verdict disagree")
    return result


async def cursor_effect(wire, run_id, caller, source, line):
    sources = {"debug_output", "trace_source"}
    common = {"run_id": run_id, "agent_mode": True, "include_app_diagnostics": False}
    positive = await wire.call("mark-both", controls.MARK, **common, include_debug_output=True, include_trace_source=True)
    output_off = await wire.call("mark-no-output", controls.MARK, **common, include_debug_output=False,
                                 include_trace_source=True)
    trace_off = await wire.call("mark-no-trace", controls.MARK, **common, include_debug_output=True,
                                include_trace_source=False)
    both = cursor_mark(positive, run_id, sources)
    trace_only = cursor_mark(output_off, run_id, {"trace_source"})
    output_only = cursor_mark(trace_off, run_id, {"debug_output"})
    require(both["after_cursor"] == trace_only["after_cursor"] == output_only["after_cursor"],
            "toggle checks used different lifecycle positions")
    for index in range(75):
        packet = await wire.call(f"source-page-{index}", probes.EVENT_DELTA, cursor=both, event_limit=64)
        witness = matching_heartbeat(source_page(packet, both, run_id), caller, source, line)
        if witness is not None:
            break
        await wire.poll()
    else:
        raise ValueError("no owned heartbeat and trace arrived together after the mark")
    text, trace = witness
    raw_output = await wire.call("ordinary-output", "get_output_tail", lines=30)
    raw_trace = await wire.call("ordinary-trace", "get_trace_log", tracepoint_id=caller)
    require(raw_trace.get("truncated") is False and text in raw_output["output"].splitlines()
            and any(tuple(row[key] for key in TRACE_FIELDS) == trace for row in raw_trace["entries"]),
            "smoke cursor entries did not match ordinary output and trace from the same fixture")
    for label, cursor in (("delta-no-output", trace_only), ("delta-no-trace", output_only)):
        packet = await wire.call(label, probes.EVENT_DELTA, cursor=cursor, event_limit=64)
        source_page(packet, cursor, run_id)


def guard_projection(result, run_id, source, case_line, caller):
    controls.require_clean_terminal(result)
    probe = probes.terminal_probe(result, run_id, "run_probe", "probe", "before")
    cleanup = result["cleanup"]
    ref = probe.get("evidence_ref", "")
    prefix, _, ident = ref.partition(":")
    require(probe["kind"] == "debug.tracepoint" and probe["name"] == "owned-console-guard"
            and probe["status"] == "PASS" and controls.same(probe["value"], {"hit_count": 0, "logs": []})
            and prefix == "tracepoint" and bool(ident) and ident != caller
            and controls.same(cleanup["tracepoints_removed"], 1)
            and cleanup["attempted"] == [f"case:run_probe:{probes.REMOVE}:{source.name}:{case_line}"],
            "guard did not confirm removal of exactly its own probe breakpoint")
    return ident


def same_breakpoints(before, after, source, caller_line, sibling_line):
    lines = {row["line"] for row in before.get(str(source), []) if row["verified"] is True}
    require(set(before) == {str(source)} and lines in ({sibling_line}, {caller_line, sibling_line})
            and len(lines) == len(before[str(source)]) and controls.same(before, after),
            "guard changed a caller breakpoint or left its own breakpoint")


def application_reply(reply):
    data, envelope = behavior.application({"response": reply})
    error = envelope.get("error") or data.get("error")
    require(data and (error is None or isinstance(error, str) and error), "missing original guard application reply")
    return data, error


class Live(controls.Live):
    async def guard_command(self, label, name, /, **arguments):
        sent = time.monotonic_ns()
        ident = self.calls[label] = await self.peer.begin("tools/call", {"name": name, "arguments": arguments})
        reply = await self.peer.response(ident)
        self.timings[label] = [sent, time.monotonic_ns()]
        return application_reply(reply)


class Replay(controls.Replay):
    async def guard_command(self, label, name, /, **arguments):
        ident = self.calls[label]
        requests = [(index, msg) for index, msg in self.wire.tool_requests() if msg.get("id") == ident]
        replies = [(index, msg) for index, (direction, msg) in enumerate(self.wire.frames)
                   if direction == "received" and msg.get("id") == ident and "method" not in msg]
        require(len(requests) == len(replies) == 1, "missing or ambiguous original guard exchange")
        (sent, request), (received, reply) = requests[0], replies[0]
        require(next(reversed(self.used.values()))["received"] < sent < received
                and type(request["id"]) is type(reply["id"]) is int
                and request["jsonrpc"] == reply["jsonrpc"] == "2.0"
                and controls.same(request["params"], {"name": name, "arguments": arguments}),
                "original guard request, response or order differs")
        self.used[label] = {"id": ident, "sent": sent, "received": received, "tool": name, "arguments": arguments}
        return application_reply(reply)


def refusal(packet):
    return (packet.get("status") in {"BLOCKED", "FAIL", "IMPASSE", "INVALID_SETUP"}
            and (isinstance(packet.get("reason"), str) and bool(packet["reason"]) or bool(packet.get("validation_errors"))))


def require_absent_case(reply, ident):
    data, error = reply
    require(error in {"Tracepoint not found.", f"Tracepoint '{ident}' not found."} and data.get("removed") is None,
            "the exact case tracepoint ID did not return the original missing-ID refusal")


async def guard_effect(wire, pid, source, lines, caller):
    caller_line, case_line, sibling_line = lines
    pause = await wire.call("pause", "pause_execution")
    require(pause.get("success") is True, "pause was not acknowledged")
    for index in range(75):
        snapshot = await wire.call(f"pause-state-{index}", plans.STATE)
        if snapshot.get("state") == "stopped":
            original_target(snapshot, pid, {"stopped"})
            break
        original_target(snapshot, pid, behavior.ACTIVE)
        await wire.poll()
    else:
        raise ValueError("pause did not stop the original fixture")
    sibling = await wire.call("caller-breakpoint", "add_breakpoint", file=str(source), line=sibling_line)
    require(sibling["file"] == str(source) and sibling["line"] == sibling_line and sibling["verified"] is True,
            "caller breakpoint was not verified on the original source")
    before = await wire.call("before-guard-breakpoints", "list_breakpoints")
    same_breakpoints(before, before, source, caller_line, sibling_line)
    history = await wire.call("before-guard-history", "get_trace_log", tracepoint_id=caller)
    require(history["entries"] and history["truncated"] is False, "guard has no retained caller trace history")
    args = {"probe": {"kind": "debug.tracepoint", "name": "owned-console-guard", "file": str(source),
                      "line": case_line, "expression": "iteration", "expected_hit_count": 0},
            "phase": "before", "budgets": probes.BUDGETS, "tracepoint_guard": {"cleanup": {"operations": [probes.REMOVE]}}}
    validation, diagnostic = await wire.guard_command("guard-validate", probes.VALIDATE_PROBE, **args)
    if diagnostic or refusal(validation):
        require(validation.get("run_created", False) is False and plans.run_id_of(validation) is None,
                "guard validation refused after creating a run")
        passed = False
    else:
        error = probes.validation_error(validation, args)
        require(not error, f"guard validation: {error}")
        started, diagnostic = await wire.guard_command("guard-run", probes.RUN_PROBE, **args)
        run_id = plans.run_id_of(started)
        if run_id is None:
            require((diagnostic or refusal(started)) and started.get("run_created", False) is False,
                    "guard neither admitted a run nor returned a refusal")
            passed = False
        else:
            error = probes.wrapper_error(started, args) or probes.admission_error(started, run_id, agent_mode=False)
            require(started.get("run_created") is True and not diagnostic and not error, f"guard admission: {error}")
            result = await final_result(wire, "guard", run_id)
            if refusal(result):
                controls.require_clean_terminal(result)
                passed = False
            else:
                ident = guard_projection(result, run_id, source, case_line, caller)
                missing = await wire.guard_command("guard-removed-id", "remove_tracepoint", tracepoint_id=ident)
                require_absent_case(missing, ident)
                passed = True
    after = await wire.call("after-guard-breakpoints", "list_breakpoints")
    same_breakpoints(before, after, source, caller_line, sibling_line)
    retained = await wire.call("after-guard-history", "get_trace_log", tracepoint_id=caller)
    require(controls.same(history, retained), "guard changed the caller's retained trace history")
    original_target(await wire.call("target-before-stop", plans.STATE), pid, {"stopped"})
    return passed


async def exercise(wire, program, token, pid, lines):
    source = program.parents[3] / "Program.cs"
    caller_line = lines[0]
    args = behavior.output_request(token)
    started = await wire.call("output-run", probes.RUN_PROBE, **args)
    run_id = plans.run_id_of(started)
    error = probes.wrapper_error(started, args) or probes.admission_error(started, run_id, agent_mode=False)
    require(run_id and started.get("run_created") is True and not error, f"fixture output admission: {error}")
    packet = await final_result(wire, "output", run_id)
    controls.require_clean_terminal(packet)
    output = probes.terminal_probe(packet, run_id, "run_probe", "probe", "after")
    require(output["kind"] == "output.since" and output["name"] == behavior.OUTPUT and output["status"] == "PASS"
            and controls.same(output["value"], {"matched_line_count": 1, "missing_required": [], "forbidden_matches": []}),
            "run did not observe the original fixture marker")
    armed = await wire.call("caller-tracepoint", "add_tracepoint", file=str(source), line=caller_line, expression="iteration")
    caller = armed["id"]
    require(isinstance(caller, str) and caller and armed["file"] == str(source) and armed["line"] == caller_line
            and armed["breakpoint_verified"] is True, "caller tracepoint was not armed on the original source")
    await cursor_effect(wire, run_id, caller, source, caller_line)
    return await guard_effect(wire, pid, source, lines, caller)


async def capture(peer, owned, project, folder, record, scenario, *, program, target_path):
    """Use a fresh admitted regular stdio peer and its owned fixture. The caller retains frames and retires it."""
    require(scenario == SCENARIO and TOOLS <= set(peer.tools), "missing active smoke routes")
    source = program.parents[3] / "Program.cs"
    raw = source.read_bytes()
    require(raw == FIXTURE.read_bytes() and program.name == "NativePauseApp.dll", "not the prepared console fixture")
    with (folder / SOURCE).open("xb") as stream:
        stream.write(raw)
    wire = Live(peer, record)
    await controls.check_idle(wire, "before")
    checkpoint = await wire.call("checkpoint", "output_checkpoint", name=behavior.OUTPUT)
    require(checkpoint["status"] == "PASS", "could not open output checkpoint before launch")
    token = uuid4().hex
    record["launchEpochMs"] = time.time_ns() // 1_000_000
    start = await wire.call("launch", "start_debug", **behavior.fixture_launch(program, project, token, target_path))
    require(start.get("success") is True, "owned console launch refused")
    await behavior.active_fixture(peer, owned, program, project, folder, token, record)
    target = record["target"]
    passed = await exercise(wire, program, token, target["pid"], fixture_lines(raw))
    require(owned.live((target["pid"], target["create_time"])) is not None, "owned console lifetime changed")
    stop = await wire.call("stop", "stop_debug")
    require(stop.get("success") is True, "owned console stop refused")
    await controls.check_idle(wire, "after")
    record["guardPassed"] = passed


def replay_target(exchanges, target, receipt, launch_epoch, launch_id, exercise_id):
    pid = target["pid"]
    require(receipt["pid"] == pid and receipt["utcUnixMs"] >= launch_epoch
            and abs(receipt["writerStartUnixTicks"] / 10_000_000 - target["create_time"]) < 1,
            "entry receipt is not from the original owned console lifetime")
    ready = target["stateRequestId"], target["outputRequestId"]
    polls = sorted(ident for ident in exchanges if launch_id < ident < exercise_id)
    require(len(polls) >= 2 and len(polls) % 2 == 0 and tuple(polls[-2:]) == ready,
            "original readiness polls or their boundary differ")
    for state_id, output_id in zip(polls[::2], polls[1::2]):
        snapshot, _ = behavior.application(behavior.correlate(exchanges, state_id, plans.STATE, {}))
        output, _ = behavior.application(behavior.correlate(exchanges, output_id, "get_output_tail", {"lines": 30}))
    original_target(snapshot, pid, behavior.ACTIVE)
    lines = output["output"].splitlines()
    facts = [json.loads(line.removeprefix(behavior.FACTS_PREFIX)) for line in lines if line.startswith(behavior.FACTS_PREFIX)]
    require("NATIVE_PAUSE_READY" in lines and len(facts) == 1 and facts[0]["generation"] == receipt["token"]
            and facts[0]["pid"] == pid and facts[0]["argv"][0] == target["program"],
            "original console output did not identify the entry receipt and registered program")
    return polls


async def replay_cell(folder, record, platform):
    """Regrade the original stdio cell after the assembler checks package, fixture and reservation identities."""
    require(platform in behavior.PLATFORMS and record["scenario"] == SCENARIO and not record["issues"],
            "failed or foreign active fixture cell")
    controls.require_process_cleanup(record, platform)
    target = record["target"]
    matches = [row for row in record["cleanup"]["observed"] if row["role"] == "debuggee"]
    require(len(matches) == 1 and all(matches[0][key] == target[key] for key in ("pid", "create_time", "executable"))
            and "debugger" in record["cleanup"]["roles"], "original target or adapter is absent from owned retirement")
    raw = (folder / SOURCE).read_bytes()
    require(raw == FIXTURE.read_bytes(), "original console source differs")
    program = PurePosixPath(target["program"])
    require(program.is_absolute() and program.parts[-4:] == ("bin", "Debug", "net8.0", "NativePauseApp.dll"),
            "original program is not the prepared DLL")
    frames = behavior.load(folder / "frames.json")
    exchanges = {item["request"]["id"]: item for item in transactions(frames, single_session=True)}
    calls = record["controlCalls"]
    token = exchanges[calls["launch"]]["request"]["params"]["arguments"]["env"][behavior.ENTRY_RECEIPT]
    receipt = behavior.retained_fixture_receipt(folder, target["receipt"], token)
    polls = replay_target(exchanges, target, receipt, record["launchEpochMs"], calls["launch"], calls["output-run"])
    require(sorted([*calls.values(), *polls]) == sorted(exchanges), "unattributed original active fixture exchange")
    wire = Replay(frames, calls)
    await controls.check_idle(wire, "before")
    checkpoint = await wire.call("checkpoint", "output_checkpoint", name=behavior.OUTPUT)
    require(checkpoint["status"] == "PASS", "original output checkpoint did not open")
    started = await wire.call("launch", "start_debug", **behavior.fixture_launch(
        program, PurePosixPath(record["project"]), token, record["targetPath"]))
    require(started.get("success") is True, "original console launch refused")
    passed = await exercise(wire, program, token, target["pid"], fixture_lines(raw))
    stop = await wire.call("stop", "stop_debug")
    require(stop.get("success") is True, "original console stop refused")
    await controls.check_idle(wire, "after")
    require(wire.used.keys() == calls.keys() and record["guardPassed"] is passed,
            "original call labels or guard verdict differ")
    if not passed:
        # The addressed wire and its refused result remain available without earning a success row.
        wire.used.pop("guard-run", None)
    return wire.used


def profile_rows(captures):
    """Map only independently replayed reference/candidate observations into workbook rows."""
    cells = captures.get(SCENARIO, {})
    rows = {}
    for ident, (label, tool, operand) in PROFILES.items():
        if not all(label in cells.get(side, {}).get("calls", {}) for side in behavior.SIDES):
            continue
        locations = {}
        for side in behavior.SIDES:
            cell = cells[side]
            exchange = cell["calls"][label]
            require(exchange["tool"] == tool and operand in exchange["arguments"],
                    f"{ident}: original request omitted its literal operand")
            locations[side] = {"wire": cell["wire"], "requestId": exchange["id"], "arguments": exchange["arguments"]}
        rows[ident] = locations
    return rows
