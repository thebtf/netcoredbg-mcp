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

    async def exercise_programmable(self):
        src = self.source
        function_line, conditional_line = marker(src, "FUNCTION"), marker(src, "CHECKPOINT")
        function = "NativeInstrumentApp.Program.FunctionSite"
        condition = 'phase == "second"'
        require(
            (await self.call("add_function_breakpoint", function_name=function, condition=None))[
                "function"
            ]
            == function,
            "Could not set the fixture function breakpoint",
        )
        conditional = await self.call(
            "add_breakpoint", file=str(src), line=conditional_line, condition=condition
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
        check_entries(
            first_only["entries"],
            trace_id,
            src,
            trace_line,
            "counter",
            trace_values(rows, "first", group_trace=False)[:1],
        )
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

    async def finish(self):
        self.release("exit")
        async with self.family.monitor_shutdown():
            reply = await self.wire.tool(
                f"{next(self.ordinal)}:continue-through-natural-exit", "continue_execution"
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


async def observe(side, entry, adapter, environment, directory, output, program, source, profile):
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
            if profile == "programmable":
                await journey.exercise_programmable()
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
                    "stops": journey.stops,
                    "generations": [identity for identity, _ in journey.generations],
                    "nonce": journey.nonce,
                    "cleanup": cleanup,
                    "error": error,
                    "confirmedReferenceDifference": journey.reference_difference,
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
    text = json.dumps(start).encode("utf-8")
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
        sink = cast(asyncio.StreamWriter, peer.stdin)
        wire = cast(asyncio.StreamReader, peer.stdout)
        try:
            sink.write(f"Content-Length: {len(text)}\r\n\r\n".encode("ascii") + text)
            await sink.drain()
            async with asyncio.timeout(8):
                for _ in range(8):
                    header = await wire.readuntil(b"\r\n\r\n")
                    lengths = [
                        line.partition(b":")[2].strip()
                        for line in header.splitlines()
                        if line.lower().startswith(b"content-length:")
                    ]
                    require(
                        len(lengths) == 1 and 0 < int(lengths[0]) <= 64 * 1024,
                        "Invalid bounded DAP initialize reply",
                    )
                    frame = json.loads(await wire.readexactly(int(lengths[0])))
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
            sink.close()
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
        {"card": "NCD-039", "diagnostic": profile, "failures": failures},
    )
    require(not failures, "; ".join(failures))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("platform", choices=PLATFORMS)
    parser.add_argument(
        "--profile", choices=("stock", "programmable", "candidate-prefix"), default="stock"
    )
    args = parser.parse_args()
    asyncio.run(capture(args.platform, profile=args.profile))
