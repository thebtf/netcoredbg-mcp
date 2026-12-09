"""Observe scoped stock line breakpoints, grouped trace and restart in two installed peers."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from itertools import count
from pathlib import Path
from shutil import copyfile, copytree
from typing import cast
from uuid import uuid4

import psutil

from .installed_reference_consumer import PROTOCOL
from .native_inspection_oracle import matches_execution_location
from .native_inspection_runner import InspectionWire, data, top_fixture_frame
from .native_install_journey import Family, private_env
from .native_install_preservation import run
from .native_install_runner import prepare, require, save, sha256
from .native_instrumentation_oracle import check_entries, trace_values, witness
from .stock_dap_client import StockDapClient

FIXTURE = "NativeInstrumentApp"
TAG = "ncd039-stock"
GROUP = "stock-pass"
PLATFORMS = ("windows-x64", "linux-x64")


def marker(source: Path, label: str) -> int:
    lines = [
        i
        for i, line in enumerate(source.read_text(encoding="utf-8-sig").splitlines(), 1)
        if line.rstrip().endswith(f"// NCD039_{label}")
    ]
    require(len(lines) == 1, f"Missing or repeated fixture site: {label}")
    return lines[0]


def expired_cursor(data):
    return data.get("entries") == [] and data.get("stale") is True


def terminal_continue_reply(reply, *, released):
    return (
        (reply.get("state") == "terminated"
         or (released and reply.get("state") == "running"
             and type(reply.get("exit_code")) is int and reply["exit_code"] == 0))
        and "error" not in reply
        and "protocolError" not in reply
        and not reply.get("timed_out")
    )


class Journey:
    def __init__(self, wire, directory, program, source, family, side):
        self.side = side
        self.reference_difference = None
        self.wire, self.directory, self.program, self.source, self.family = (
            wire,
            directory,
            program,
            source,
            family,
        )
        self.nonce = uuid4().hex
        self.ordinal = count(1)
        self.generations = []
        self.stops = []

    async def call(self, operation, label=None, **args):
        return data(
            await self.wire.tool(f"{next(self.ordinal)}:{label or operation}", operation, **args)
        )

    async def generation(self):
        async with asyncio.timeout(16):
            while True:
                self.family.sample(self.program)
                births = self.family.current_targets()
                if births:
                    require(
                        len(births) == 1
                        and births[0] not in [known for known, _ in self.generations],
                        "Did not observe exactly one new owned target",
                    )
                    pid, os_birth = births[0]
                    paths = [
                        path
                        for path in self.directory.glob(f"{self.nonce}-{pid}-*.jsonl")
                        if abs(int(path.stem.rsplit("-", 1)[-1]) / 10_000_000 - os_birth) < 1
                    ]
                    if paths:
                        require(
                            len(paths) == 1, "Ambiguous fixture witness for the admitted process"
                        )
                        rows = witness(paths[0].read_bytes(), self.nonce, births[0])
                        if rows:
                            require(
                                len(rows) == 1, "Fixture advanced before its first explicit release"
                            )
                            self.generations.append((births[0], paths[0]))
                            return
                await asyncio.sleep(0.035)

    def live(self, identity) -> bool:
        pid, birth = identity
        try:
            process = self.family.process(pid)
            return (
                process.create_time() == birth
                and process.is_running()
                and process.status() != psutil.STATUS_ZOMBIE
            )
        except psutil.NoSuchProcess:
            return False

    def rows(self):
        identity, path = self.generations[-1]
        require(self.live(identity), "Original fixture was not live at the effect observation")
        return witness(path.read_bytes(), self.nonce, identity)

    def release(self, phase):
        identity, path = self.generations[-1]
        require(self.live(identity), "Refusing to release a retired fixture")
        path.with_suffix(f".{phase}.release").touch(exist_ok=False)

    async def stop_at(self, phase, site, file, line, method):
        async with asyncio.timeout(14):
            while True:
                rows = self.rows()
                if (rows[-1]["phase"], rows[-1]["site"]) == (phase, site):
                    state = await self.call("get_debug_state", f"{site}-state")
                    if state.get("state") == "stopped":
                        pid, _ = self.generations[-1][0]
                        require(
                            state.get("debuggeePid") == pid
                            and state.get("stopReason") == "breakpoint",
                            "The stop was not a breakpoint in the independently witnessed target",
                        )
                        frame = top_fixture_frame(
                            await self.wire.tool(
                                f"{next(self.ordinal)}:{site}-stack", "get_call_stack", levels=1
                            ),
                            lambda n: n == line if isinstance(line, int) else n in line,
                            file,
                            lambda name: method in name,
                        )
                        self.stops.append(
                            {
                                "phase": phase,
                                "site": site,
                                "frame": frame,
                                "target": self.generations[-1][0],
                            }
                        )
                        return rows
                await asyncio.sleep(0.035)

    async def continue_to(self, *expected, known_wheel_stop=None):
        # Never issue another continue to clear a tracepoint's internal stop. The fixture
        # must reach the next actual user breakpoint after this single client request.
        reply = await self.wire.tool(
            f"{next(self.ordinal)}:continue-{expected[1]}", "continue_execution"
        )
        require(
            reply.get("state") == "stopped"
            and "error" not in reply
            and "protocolError" not in reply
            and not reply.get("timed_out"),
            f"Continue did not reach a stopped outcome: {reply}",
        )
        location = reply.get("location") or {}
        if known_wheel_stop is not None and location.get("line") == known_wheel_stop[3]:
            reported = location.get("file")
            if (
                isinstance(reported, str)
                and Path(reported).resolve() == known_wheel_stop[2].resolve()
            ):
                await self.stop_at(*known_wheel_stop)
                self.reference_difference = {
                    "kind": "stopped-after-acknowledged-file-clear",
                    "location": self.stops[-1],
                }
                return None
        require(
            location.get("line") in (None, expected[3]),
            f"Unexpected stop before {expected[1]}: {location.get('file')}:{location.get('line')}",
        )
        rows = await self.stop_at(*expected)
        require(
            reply.get("state") == "stopped"
            and "error" not in reply
            and "protocolError" not in reply
            and (
                reply.get("location") is None
                or matches_execution_location(reply, self.stops[-1]["frame"])
            ),
            "The client received an error or a stop outside the witnessed next user breakpoint",
        )
        return rows

    async def start(self):
        self.family.begin()
        launch = await self.call(
            "start_debug",
            program=str(self.program),
            cwd=str(self.source.parent),
            stop_at_entry=False,
            pre_build=False,
            build_project=str(self.source.with_name(f"{FIXTURE}.csproj")),
            env={"NCD039_ORACLE_DIR": str(self.directory), "NCD039_ORACLE_NONCE": self.nonce},
        )
        require(launch.get("success") is True, "Stock adapter did not start the owned fixture")
        await self.generation()

    async def exercise_programmable(self, *, explicit_hit_default=False):
        src = self.source
        function_line, conditional_line = marker(src, "FUNCTION"), marker(src, "CHECKPOINT")
        function = "NativeInstrumentApp.Program.FunctionSite"
        condition = 'phase == "second"'
        options = {"hit_condition": None} if explicit_hit_default else {}
        function_point = await self.call(
            "add_function_breakpoint", function_name=function, condition=None, **options
        )
        require(
            function_point["function"] == function, "Could not set the fixture function breakpoint"
        )
        conditional = await self.call(
            "add_breakpoint", file=str(src), line=conditional_line, condition=condition, **options
        )
        require(
            conditional.get("condition") == condition, "Could not admit the fixture line condition"
        )
        await self.start()
        self.release("first")
        await self.stop_at(
            "first", "before-function", src, (function_line - 1, function_line), "FunctionSite"
        )
        require(
            (await self.call("remove_function_breakpoint", function_name=function))["removed"]
            is True,
            "The actual function breakpoint was not removed",
        )
        if self.side == "candidate":
            other = src.with_name("ControlSites.cs")
            line = marker(other, "OTHER_FILE")
            refused = await self.wire.tool(
                f"{next(self.ordinal)}:hit-count-not-advertised",
                "add_breakpoint",
                file=str(other),
                line=line,
                hit_condition="2",
            )
            require(
                refused.get("state") == "stopped"
                and "does not advertise support" in refused.get("error", ""),
                "The stock adapter's unsupported hit condition looked applied",
            )
            require(
                (
                    await self.call(
                        "remove_breakpoint", "remove-unsupported-intent", file=str(other), line=line
                    )
                )["removed"]
                is True,
                "The unapplied hit-condition intent could not be retired",
            )
        self.release("second")
        reached = await self.continue_to(
            "second", "before-checkpoint", src, conditional_line, "RunPass"
        )
        assert reached is not None
        require(
            any(row["phase"] == "first" and row["site"] == "completed" for row in reached)
            and any(
                row["phase"] == "second" and row["site"] == "after-function" for row in reached
            ),
            "The false condition or retired function breakpoint prevented fixture execution",
        )
        require(
            (await self.call("remove_breakpoint", file=str(src), line=conditional_line))["removed"]
            is True,
            "Could not remove the condition after observing its true case",
        )
        await self.finish()

    async def exercise_smoke_tracepoint(self, *, nested=False):
        src = self.source
        trace_line, checkpoint = marker(src, "GROUP_POINT"), marker(src, "CHECKPOINT")
        require(trace_line < checkpoint, "The tracepoint must precede a distinct user stop")
        expression = "sum"
        probe = {
            "kind": "debug.tracepoint",
            "name": "fixture-sum",
            "file": str(src),
            "line": trace_line,
            "expression": expression,
        }
        before = {**probe, "expected_hit_count": 0}
        after = {**probe, "expected_hit_count": 1, "expected_route": "before-group-point"}

        pack_id = "fixture-tracepoint-pack"
        schema = "netcoredbg.runtime_smoke.diagnostics.v1"

        def request_for(leaf):
            if not nested:
                return leaf
            return {
                "kind": "oracle_pack",
                "name": pack_id,
                "id": pack_id,
                "schema": schema,
                "status": "PASS",
                "checks": [],
                "limits": {"max_text_length": 240, "max_list_items": 8, "max_json_bytes": 32_768},
                "sources": [{"id": probe["name"], "probe": leaf}],
            }

        async def sample(label, phase, leaf, status):
            requested = request_for(leaf)
            started = await self.call("runtime_smoke_run_probe", label, probe=requested, phase=phase)
            run_id = started.get("run_id")
            require(
                started.get("run_created") is True and isinstance(run_id, str) and run_id,
                f"{label}: durable probe did not start: {started}",
            )
            waited = await self.call(
                "runtime_smoke_wait_for_result", f"{label}-wait", run_id=run_id, timeout_ms=8000
            )
            require(
                waited.get("run_id") == run_id and waited.get("final") is True,
                f"{label}: the original probe did not settle: {waited}",
            )
            # The wait bundle can omit full cases; the durable result retains the actual sample.
            result = await self.call("runtime_smoke_get_result", f"{label}-result", run_id=run_id)
            require(
                result.get("run_id") == run_id and result.get("final") is True
                and result.get("status") == status and result["cleanup"]["status"] == "PASS",
                f"{label}: unexpected durable probe outcome: {result}",
            )
            (case,) = result["cases"]
            (transition,) = case["transitions"]
            samples = transition["probes"]
            (observed,) = samples[phase]
            require(
                samples["after" if phase == "before" else "before"] == []
                and observed.get("kind") == requested["kind"]
                and observed.get("name") == requested["name"]
                and observed.get("status") == status,
                f"{label}: wrong phase or probe observation: {transition}",
            )
            if not nested:
                return observed
            pack = observed["value"]
            (source,) = pack["sources"]
            (manifest,) = pack["manifest"]["sources"]
            require(
                observed.get("evidence_ref") == f"diagnostic:oracle_pack:{pack_id}"
                and pack.get("id") == pack_id and pack.get("schema") == schema
                and pack.get("status") == status and pack.get("source_count") == 1
                and source.get("id") == probe["name"] and source.get("kind") == probe["kind"]
                and source.get("status") == status
                and manifest == {
                    "id": source["id"], "kind": source["kind"], "status": source["status"],
                    "classification": "ORACLE_SOURCE_PASS", "evidence_ref": source.get("evidence_ref"),
                },
                f"{label}: wrong nested source or provenance: {observed}",
            )
            return source

        for phase, leaf in (("before", before), ("after", after)):
            validation = await self.call(
                "runtime_smoke_validate_probe", f"validate-{phase}", probe=request_for(leaf), phase=phase
            )
            require(
                validation.get("status") == "PASS" and validation.get("can_run") is True
                and validation.get("run_created") is False and validation.get("run_id") is None
                and validation["generated_plan"]["probe_phase"] == phase,
                f"Validation did not admit {phase} without running it: {validation}",
            )
        point = await self.call("add_breakpoint", "add-user-checkpoint", file=str(src), line=checkpoint)
        require(
            point.get("line") == checkpoint and Path(point["file"]).resolve() == src.resolve(),
            "The user checkpoint was not accepted at the requested source location",
        )
        await self.start()
        armed = await sample("arm-before-release", "before", before, "PASS")
        evidence_ref = armed.get("evidence_ref")
        require(isinstance(evidence_ref, str), "Arming did not identify its tracepoint")
        prefix, _, trace_id = evidence_ref.partition(":")
        require(prefix == "tracepoint" and trace_id, f"Invalid arming evidence: {armed}")
        require(
            armed.get("value") == {"hit_count": 0, "logs": []}, f"Unexpected arming sample: {armed}"
        )

        cursor = (await self.call("mark_trace_cursor", tracepoint_id=trace_id))["cursor"]
        require(
            cursor.get("tracepoint_id") == trace_id and cursor.get("buffer_size") == 0,
            "Pre-release cursor was not empty and bound to the armed ID",
        )
        if nested:
            require(self.rows()[-1]["phase"] == "ready", "The nested before probe advanced the fixture")
        else:
            no_hit = await sample("observe-unreleased-route", "after", after, "BLOCKED")
            require(
                no_hit.get("classification") == "NO_ROUTE_HIT"
                and no_hit.get("evidence_ref") == evidence_ref
                and no_hit.get("value") == armed["value"]
                and self.rows()[-1]["phase"] == "ready",
                f"The armed route reported a hit before release: {no_hit}",
            )

        self.release("first")
        rows = await self.stop_at("first", "before-checkpoint", src, checkpoint, "RunPass")
        (site,) = [
            row for row in rows if (row["phase"], row["site"]) == ("first", "before-group-point")
        ]
        delta = await self.call("get_trace_delta", "released-route-delta", cursor=cursor)
        require(
            delta.get("stale") is False and delta.get("truncated") is False,
            f"The pre-release cursor lost trace evidence: {delta}",
        )
        check_entries(delta["entries"], trace_id, src, trace_line, expression, [site["value"]])
        observed = await sample("observe-one-hit", "after", after, "PASS")
        value = observed["value"]
        require(
            observed.get("evidence_ref") == evidence_ref
            and type(value.get("hit_count")) is int and value["hit_count"] == 1
            and value.get("logs") == delta["entries"],
            f"After probe did not observe exactly one hit for the armed ID: {observed}",
        )
        if not nested:
            mismatch = await sample(
                "observe-wrong-count", "after", {**after, "expected_hit_count": 2}, "FAIL"
            )
            require(
                mismatch.get("evidence_ref") == evidence_ref and mismatch.get("value") == value
                and mismatch.get("reason") == "tracepoint hit count did not match"
                and mismatch.get("expected") == {"hit_count": 2, "route": after["expected_route"]},
                f"The incorrect count did not preserve the actual observed hit: {mismatch}",
            )
        retained = await self.call("get_trace_delta", "unchanged-route-delta", cursor=cursor)
        require(
            retained == delta and self.rows() == rows,
            "The after probes changed the stopped fixture or its retained trace evidence",
        )
        require(
            (await self.call("remove_tracepoint", tracepoint_id=trace_id)).get("removed") == trace_id,
            "Could not remove the tracepoint armed by the probe",
        )
        if nested:
            self.release("second")
            await self.continue_to("second", "before-checkpoint", src, checkpoint, "RunPass")
            retired = await self.call("get_trace_log", "retired-trace-after-second-pass")
            require(
                retired.get("entries") == delta["entries"] and retired.get("truncated") is False,
                "The second pass changed the retained trace log at the preserved checkpoint",
            )
            await self.finish()
            return
        require(
            (await self.call("remove_breakpoint", file=str(src), line=checkpoint)).get("removed") is True,
            "Could not remove the user checkpoint",
        )
        self.release("second")
        await self.finish(retained_checkpoint=checkpoint, cleared_trace=(cursor, delta))

    async def exercise_smoke_process_metric(self, output):
        checkpoint = marker(self.source, "CHECKPOINT")
        point = await self.call("add_breakpoint", file=str(self.source), line=checkpoint)
        require(point.get("line") == checkpoint, "Could not set the natural-exit checkpoint")
        await self.start()
        identity, _ = self.generations[-1]
        pid, birth = identity
        ready = self.rows()
        require(len(ready) == 1 and ready[0]["phase"] == "ready", "Fixture is not ready-held")

        def sample():
            process = self.family.process(pid)
            require(process.create_time() == birth, "Process birth changed before memory read")
            info = process.memory_info()
            require(self.live(identity), "Process birth changed during memory read")
            return {"pid": pid, "birth": birth, "rssBytes": info.rss, "privateBytes": info.private}

        idle_ms = 200
        name = "ready-fixture-memory"
        kind = "process.metric"

        def plan_for(requested_pid):
            return {
                "schema": "netcoredbg.runtime_smoke.v2",
                "name": name,
                "cases": [{"id": name, "transitions": [{
                    "action": {"kind": "wait", "idle_ms": idle_ms},
                    "settle": {"idle_ms": 0},
                    "probes": [{"kind": kind, "name": name, "phase": "both", "pid": requested_pid}],
                }]}],
            }

        bracket_start = sample()
        started = self.family.now()
        result = await self.call("run_runtime_smoke", name, plan=plan_for(pid))
        elapsed_ms = (self.family.now() - started) * 1000
        bracket_end = sample()
        # Allow modest working-set changes between OS reads and both peers' 0.001 MiB rounding.
        slack_mb = 1
        save(output / "process-metric.json", {
            "requestBracket": [bracket_start, bracket_end],
            "requestElapsedMs": elapsed_ms,
            "waitMs": idle_ms,
            "memorySlackMiB": slack_mb,
            "ready": ready[0],
        })
        require(
            result.get("status") == "PASS" and result["cleanup"]["status"] == "PASS",
            f"Metric plan did not pass with clean smoke state: {result}",
        )
        (case,) = result["cases"]
        (transition,) = case["transitions"]
        (baseline,) = transition["probes"]["before"]
        (difference,) = transition["probes"]["after"]
        for observation in (baseline, difference):
            require(
                observation.get("kind") == kind and observation.get("name") == name
                and observation.get("status") == "PASS"
                and type(observation.get("pid")) is int and observation["pid"] == pid,
                f"Metric sample was not for the original fixture: {observation}",
            )
        before, after = baseline["value"], difference["value"]
        require(
            set(before) == {"working_set_mb", "private_bytes_mb"}
            and set(after) == {"working_set_delta_mb", "private_bytes_delta_mb", "action_latency_ms"},
            f"Incorrect metric value fields: {before}, {after}",
        )
        latency = after["action_latency_ms"]
        require(
            type(latency) is int and idle_ms - 32 <= latency <= elapsed_ms + 32,
            f"Metric elapsed time {latency} ms does not span the wait inside the {elapsed_ms} ms call",
        )
        for field, counter in (("working_set", "rssBytes"), ("private_bytes", "privateBytes")):
            measured = [bracket_start[counter], bracket_end[counter]]
            require(all(type(value) is int and value > 0 for value in measured),
                    f"No positive independent {counter} measurements: {measured}")
            base, delta = before[f"{field}_mb"], after[f"{field}_delta_mb"]
            require(type(base) in (int, float) and type(delta) in (int, float),
                    f"Non-numeric Windows {field} metric: {base}, {delta}")
            lower = min(measured) / (1024 * 1024) - slack_mb
            upper = max(measured) / (1024 * 1024) + slack_mb
            require(
                all(value > 0 and lower <= value <= upper for value in (base, base + delta)),
                f"{field} baseline {base} and delta {delta} do not fit OS samples {measured}",
            )

        if self.side == "candidate":
            invalid = await self.call("runtime_smoke_validate_plan", "reject-zero-pid", plan=plan_for(0))
            require(
                invalid.get("can_run") is False and invalid.get("status") == "BLOCKED"
                and "positive PID" in invalid.get("reason", "") and invalid.get("run_id") is None,
                f"Native validation did not refuse an invalid supplied PID: {invalid}",
            )
        require(self.rows() == ready, "Metric calls advanced or retired the original ready fixture")
        self.release("first")
        await self.stop_at("first", "before-checkpoint", self.source, checkpoint, "RunPass")
        self.release("second")
        await self.continue_to("second", "before-checkpoint", self.source, checkpoint, "RunPass")
        await self.finish()

    async def exercise(self, *, candidate_prefix=False):
        src = self.source
        other = src.with_name("ControlSites.cs")
        other_line, main_line = marker(other, "OTHER_FILE"), marker(src, "CHECKPOINT")
        group_line, trace_line = marker(src, "GROUP_POINT"), marker(src, "TRACE")
        group_trace = marker(src, "GROUP_TRACE")

        def primary(phase):
            return phase, "before-checkpoint", src, main_line, "RunPass"

        for file, line in ((other, other_line), (src, main_line)):
            point = await self.call("add_breakpoint", file=str(file), line=line)
            require(
                point["line"] == line and Path(point["file"]).resolve() == file.resolve(),
                "Breakpoint intent changed",
            )
        await self.start()
        active = await self.call(
            "add_tracepoint", file=str(src), line=trace_line, expression="counter"
        )
        trace_id = active["id"]
        group = await self.call(
            "instrumentation_group_create",
            name=GROUP,
            breakpoints=[{"file": str(src), "line": group_line}],
            tracepoints=[{"file": str(src), "line": group_trace, "expression": "traced"}],
        )
        require(
            group["status"] == "PASS" and group["group"] == GROUP,
            "Could not create the group on the same owned fixture",
        )
        (grouped,) = group["tracepoints"]
        group_id = grouped["id"]
        cursor = (await self.call("mark_trace_cursor"))["cursor"]
        filtered_cursor = (
            await self.call("mark_trace_cursor", "mark-filtered-cursor", tracepoint_id=trace_id)
        )["cursor"]
        self.release("first")
        # The secondary-file stop is inside OtherFile, before the next journal row.
        await self.stop_at("first", "after-function", other, other_line, "OtherFile")
        removed = await self.call("clear_breakpoints", file=str(other))
        require(removed["removed"] == 1, "File clear did not select only the secondary file")
        await self.call("list_breakpoints", "readback-after-file-clear", file=str(other))
        rows = await self.continue_to("first", "before-group-point", src, group_line, "RunPass")
        assert rows is not None
        if candidate_prefix:
            return
        inspected = await self.call("instrumentation_group_inspect", name=GROUP)
        require(
            inspected["status"] == "PASS"
            and inspected["summary"]["hit_count"] == 1
            and inspected["summary"]["trace_log_count"] == 3,
            "Group did not observe the actual hit and three trace values",
        )
        for ident, line, expression, is_group in (
            (trace_id, trace_line, "counter", False),
            (group_id, group_trace, "traced", True),
        ):
            expected = trace_values(rows, "first", group_trace=is_group)
            delta = await self.call("get_trace_delta", cursor=cursor, tracepoint_id=ident)
            log = await self.call("get_trace_log", tracepoint_id=ident, since=None)
            check_entries(delta["entries"], ident, src, line, expression, expected)
            check_entries(log["entries"], ident, src, line, expression, expected)
        first_only = await self.call(
            "get_trace_delta", "filtered-limit-one", cursor=filtered_cursor, limit=1
        )
        direct_values = trace_values(rows, "first", group_trace=False)
        check_entries(first_only["entries"], trace_id, src, trace_line, "counter", direct_values[:1])
        next_cursor = first_only.get("next_cursor")
        require(isinstance(next_cursor, dict) and next_cursor != filtered_cursor
                and next_cursor.get("tracepoint_id") == trace_id, "The direct trace cursor did not advance")
        next_page = await self.call("get_trace_delta", "filtered-next-page", cursor=next_cursor, limit=1)
        check_entries(next_page["entries"], trace_id, src, trace_line, "counter", direct_values[1:2])
        cleared = await self.call("instrumentation_group_clear", name=GROUP)
        require(cleared["status"] == "PASS", "Group clear did not settle")
        await self.continue_to(*primary("first"))
        require(
            (await self.call("remove_tracepoint", tracepoint_id=trace_id))["removed"] == trace_id,
            "Direct tracepoint was not removed",
        )
        require(
            (await self.call("clear_trace_log"))["cleared"] == 6,
            "Trace clear did not drain the observed log",
        )
        require(
            expired_cursor(await self.call("get_trace_delta", "cleared-cursor", cursor=cursor)),
            "Cleared cursor returned old trace evaluations",
        )
        self.release("second")
        difference = (
            ("second", "after-function", other, other_line, "OtherFile")
            if self.side == "reference" and os.name == "nt"
            else None
        )
        if await self.continue_to(*primary("second"), known_wheel_stop=difference) is None:
            return
        require(
            (await self.call("get_trace_log", "removed-traces-before-restart"))["entries"] == [],
            "A removed group or direct tracepoint still fired on the original second pass",
        )
        old = self.generations[-1][0]
        self.family.begin()
        async with self.family.monitor_shutdown():
            await self.call("restart_debug", rebuild=False)
        await self.generation()
        require(not self.live(old), "Restart did not retire the original observed process")
        self.release("first")
        await self.stop_at(*primary("first"))
        require(
            expired_cursor(await self.call("get_trace_delta", "retired-cursor", cursor=cursor)),
            "Retired fixture leaked earlier trace entries",
        )
        require(
            (await self.call("clear_breakpoints"))["removed"] == 1,
            "Global clear did not select the remaining point",
        )
        self.release("second")
        await self.finish()

    async def finish(self, *, retained_checkpoint=None, cleared_trace=None):
        self.release("exit")
        async with self.family.monitor_shutdown():
            reply = await self.wire.tool(
                f"{next(self.ordinal)}:continue-through-natural-exit", "continue_execution"
            )
            location = reply.get("location") or {}
            if (
                self.side == "reference" and os.name == "nt" and retained_checkpoint is not None
                and reply.get("state") == "stopped" and not reply.get("timed_out")
                and "error" not in reply and "protocolError" not in reply
                and location.get("line") == retained_checkpoint
                and isinstance(location.get("file"), str)
                and Path(location["file"]).resolve() == self.source.resolve()
            ):
                await self.stop_at("second", "before-checkpoint", self.source, retained_checkpoint, "RunPass")
                cursor, delta = cleared_trace
                require(
                    await self.call("get_trace_delta", "retired-trace-after-wheel-stop", cursor=cursor) == delta,
                    "A retired tracepoint produced another evaluation on the second pass",
                )
                self.reference_difference = {
                    "kind": "stopped-after-acknowledged-checkpoint-removal",
                    "location": self.stops[-1],
                }
                reply = await self.wire.tool(
                    f"{next(self.ordinal)}:continue-retained-user-breakpoint", "continue_execution"
                )
            require(
                terminal_continue_reply(reply, released=self.side == "reference"),
                f"The fixture did not run through to its terminal event: {reply}",
            )
            identity, path = self.generations[-1]
            async with asyncio.timeout(8):
                while self.live(identity):
                    await asyncio.sleep(0.035)
        rows = witness(path.read_bytes(), self.nonce, identity, closed=True)
        require(
            rows and rows[-1]["site"] == "exit", "Missing independent second-pass and exit evidence"
        )


async def observe(side, entry, adapter, environment, directory, output, program, source, profile, *, exercise=None):
    output.mkdir()
    family = Family()
    arguments = (["--legacy-compat"] if side == "candidate" else []) + [
        "--project",
        str(source.parent),
    ]
    with (output / "stderr.log").open("xb") as stderr:
        process = await asyncio.create_subprocess_exec(
            str(entry),
            *arguments,
            cwd=directory,
            env={**environment, "NETCOREDBG_PATH": str(adapter)},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=stderr,
            limit=1024 * 1024,
        )
        wire = InspectionWire(process)
        journey = Journey(wire, directory, program, source, family, side)
        error, eof, forced = None, False, False
        scenario = None
        try:
            init = await wire.request(
                "initialize",
                {
                    "protocolVersion": PROTOCOL,
                    "capabilities": {},
                    "clientInfo": {"name": TAG, "version": "1"},
                },
            )
            require(init.get("protocolVersion") == PROTOCOL, "Wrong installed MCP dialect")
            await wire.send(method="notifications/initialized", params={})
            family.sample()
            if exercise is not None:
                scenario = await exercise(journey)
            elif profile == "programmable":
                await journey.exercise_programmable()
            elif profile in ("smoke-tracepoint", "smoke-nested-tracepoint"):
                await journey.exercise_smoke_tracepoint(nested=profile == "smoke-nested-tracepoint")
            elif profile == "smoke-process-metric":
                await journey.exercise_smoke_process_metric(output)
            else:
                await journey.exercise(candidate_prefix=profile == "candidate-prefix")
        except (ValueError, KeyError, TypeError, TimeoutError, OSError, psutil.Error) as exc:
            error = f"{type(exc).__name__}: {exc}"
        finally:
            async with family.monitor_shutdown():
                cast(asyncio.StreamWriter, process.stdin).close()
                try:
                    async with asyncio.timeout(10):
                        tail = await cast(asyncio.StreamReader, process.stdout).read(65536)
                        if tail:
                            (output / "stdout-after-eof.log").write_bytes(tail)
                        else:
                            eof = True
                        await process.wait()
                except TimeoutError:
                    if process.returncode is None:
                        forced = True
                        process.kill()
                        await process.wait()
            cleanup = await family.closed()
            save(output / "frames.json", wire.frames)
            for path in directory.glob(f"{journey.nonce}-*.jsonl"):
                copyfile(path, output / path.name)
            save(
                output / "observation.json",
                {
                    "side": side,
                    "entry": str(entry),
                    "arguments": arguments,
                    "adapter": {"path": str(adapter.resolve()), "sha256": sha256(adapter)},
                    "calls": wire.calls,
                    "connection": {"pid": process.pid, "observerPid": family.owner},
                    "stops": journey.stops,
                    "generations": [identity for identity, _ in journey.generations],
                    "nonce": journey.nonce,
                    "cleanup": cleanup,
                    "error": error,
                    "confirmedReferenceDifference": journey.reference_difference,
                    **({"scenario": scenario} if scenario is not None else {}),
                    "eof": eof,
                    "forced": forced,
                    "peerExit": process.returncode,
                },
            )
    require(error is None, f"{side}: {error}")
    require(
        eof
        and not forced
        and process.returncode == 0
        and cleanup["complete"]
        and not cleanup["remaining"]
        and any(
            row["image"] and Path(row["image"]).resolve() == adapter.resolve()
            for row in cleanup["observed"]
        ),
        f"{side}: the stock adapter and its family did not drain naturally",
    )
    for identity, path in journey.generations:
        witness(path.read_bytes(), journey.nonce, identity, closed=True)
    if side == "candidate":
        require(
            any(
                row["image"] and Path(row["image"]).resolve() == entry.resolve()
                for row in cleanup["observed"]
            )
            and not any(
                Path(row["image"] or "").name.lower().startswith(("python", "pypy"))
                for row in cleanup["observed"]
            ),
            "Native observation did not stay on the installed standalone route",
        )


def require_programmable_capabilities(capabilities):
    require(
        capabilities.get("supportsFunctionBreakpoints") is True
        and capabilities.get("supportsConditionalBreakpoints") is True
        and capabilities.get("supportsHitConditionalBreakpoints") is not True,
        "The actual stock capability profile differs from this journey",
    )


async def stock_capabilities(adapter, environment, cwd, evidence):
    start = {
        "seq": 1,
        "type": "request",
        "command": "initialize",
        "arguments": {
            "adapterID": "coreclr",
            "linesStartAt1": True,
            "columnsStartAt1": True,
            "pathFormat": "path",
        },
    }
    frames = []
    with (evidence / "stock-initialize.stderr").open("xb") as stderr:
        peer = await asyncio.create_subprocess_exec(
            str(adapter),
            "--interpreter=vscode",
            env=environment,
            cwd=cwd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=stderr,
        )
        client = StockDapClient(peer)
        try:
            await client.send(start)
            async with asyncio.timeout(8):
                for _ in range(8):
                    frame = await client.read_frame()
                    frames.append(frame)
                    if frame.get("type") == "response":
                        break
                else:
                    raise ValueError("Missing stock DAP initialize reply")
            require(
                frame.get("request_seq") == 1
                and frame.get("command") == "initialize"
                and frame.get("success") is True,
                "The pinned stock adapter refused initialize",
            )
            require_programmable_capabilities(frame["body"])
        finally:
            client.sink.close()
            try:
                await asyncio.wait_for(peer.wait(), 8)
            except TimeoutError:
                peer.kill()
                await peer.wait()
                raise
            save(
                evidence / "stock-initialize.json",
                {
                    "request": start,
                    "responses": frames,
                    "adapter": str(adapter),
                    "exit": peer.returncode,
                },
            )
    require(peer.returncode == 0, "The stock capability-only probe did not close normally")


async def capture(platform, *, profile, prepared=None):
    if profile == "smoke-process-metric":
        require(platform == "windows-x64" and os.name == "nt", "The process metric profile requires Windows x64")
    if prepared is None:
        root, inputs = prepare(platform, FIXTURE)
        evidence = root / "evidence"
    else:
        root, inputs, evidence = prepared
    native, wheel, project, sdk = (
        Path(inputs[key]) for key in ("host", "reference", "project", "buildSdk")
    )
    program = project.parent / "bin/Debug/net8.0" / f"{FIXTURE}.dll"
    source = project.with_name("Program.cs")
    sources = (source, source.with_name("ControlSites.cs"))
    for file in sources:
        copyfile(file, evidence / file.name)
    setup_dir = root / "stock-setup"
    setup_dir.mkdir()
    env = private_env(setup_dir, platform, sdk, native, True)
    setup = await run(native, ["--legacy-compat", "--setup"], cwd=setup_dir, env=env)
    save(evidence / "stock-setup.json", setup)
    require(setup["code"] == 0, "Could not provision stock debugger on this isolated worker")
    stock = Path(
        json.loads(setup["stdout"])["mcpServers"]["netcoredbg"]["env"]["NETCOREDBG_PATH"]
    ).resolve(strict=True)
    require(stock.is_relative_to(setup_dir / "home"), "Adapter did not come from the private setup")
    digest = sha256(stock)
    save(
        evidence / "identity.json",
        {
            **inputs,
            "stockSha256": digest,
            "fixtureSha256": sha256(program),
            "pdbSha256": sha256(program.with_suffix(".pdb")),
            "sources": {file.name: sha256(file) for file in sources},
        },
    )
    if profile == "programmable":
        await stock_capabilities(stock, env, setup_dir, evidence)
    failures = []
    peers = (("candidate", native),)
    if profile != "candidate-prefix":
        peers += (("reference", wheel),)
    for side, entry in peers:
        directory = root / side
        directory.mkdir()
        environment = private_env(directory, platform, sdk, entry, side == "candidate")
        if side == "candidate" and profile != "programmable":
            environment["LOG_LEVEL"] = "DEBUG"
        copytree(stock.parent, directory / "stock")
        adapter = directory / "stock" / stock.name
        require(sha256(adapter) == digest, "Installed peer would use a different debugger")
        try:
            await observe(
                side,
                entry,
                adapter,
                environment,
                directory,
                evidence / side,
                program,
                source,
                profile,
            )
        except (ValueError, OSError) as exc:
            failures.append(str(exc))
    save(
        evidence / "summary.json",
        {
            "card": "NCD-044" if profile in (
                "smoke-tracepoint", "smoke-nested-tracepoint", "smoke-process-metric"
            ) else "NCD-039",
            "diagnostic": profile,
            "failures": failures,
        },
    )
    require(not failures, "; ".join(failures))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("platform", choices=PLATFORMS)
    parser.add_argument(
        "--profile",
        choices=(
            "stock", "programmable", "candidate-prefix", "smoke-tracepoint",
            "smoke-nested-tracepoint", "smoke-process-metric",
        ),
        default="stock",
    )
    args = parser.parse_args()
    asyncio.run(capture(args.platform, profile=args.profile))
