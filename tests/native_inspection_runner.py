"""One stock-adapter inspection diagnostic per installed peer, on hosted console workers."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
from itertools import count
from pathlib import Path
from uuid import uuid4

import psutil

from .installed_reference_consumer import PROTOCOL, Wire
from .native_inspection_oracle import (frame_coordinates, marker_lines, matches_execution_location, matches_source_window,
                                       read_journal, require_exception_info, require_exception_profile, require_stop_context,
                                       require_unavailable)
from .native_install_journey import Family, private_env
from .native_install_preservation import run
from .native_install_runner import prepare, require, save, sha256

FIXTURE = "NativeInspectApp"
PLATFORMS = ("windows-x64", "linux-x64")


class InspectionWire(Wire):
    """One reader retains notices and correlates even out-of-order pause/continue replies."""

    def __init__(self, process):
        super().__init__(process, frames=[])
        self.outstanding: dict[int, str] = {}
        self.inbox: dict[int, dict] = {}
        self.calls: dict[str, int] = {}

    async def request_tool(self, label, name, /, *, mux_owner=None, **arguments):
        require(label not in self.calls, f"Duplicate inspection operation: {label}")
        params = {"name": name, "arguments": arguments}
        if mux_owner is not None:
            params["_meta"] = {"muxSessionId": mux_owner}
        key = await self.begin("tools/call", params)
        self.calls[label] = key
        self.outstanding[key] = label
        return key

    async def take(self, key):
        require(key in self.outstanding, f"Unregistered inspection request: {key}")
        while key not in self.inbox:
            frame = await self.receive()
            if "id" not in frame:
                require(isinstance(frame.get("method"), str) and "result" not in frame and "error" not in frame,
                        "Malformed inspection stream notification")
                continue
            incoming = frame["id"]
            require(type(incoming) is int and incoming in self.outstanding and incoming not in self.inbox
                    and "method" not in frame and (("result" in frame) != ("error" in frame)),
                    "Unexpected or duplicate response in inspection stream")
            self.inbox[incoming] = frame
        self.outstanding.pop(key)
        return tool_body(self.inbox.pop(key))

    async def tool(self, label, name=None, /, **arguments):
        return await self.take(await self.request_tool(label, name or label, **arguments))


def tool_body(frame):
    if "error" in frame:
        return {"protocolError": frame["error"]}
    result = frame["result"]
    content, = result["content"]
    require(content["type"] == "text", "The tool did not deliver a released text reply")
    text = content["text"]
    try:
        body = json.loads(text)
    except json.JSONDecodeError:
        require(result.get("isError") is True, "Non-JSON success in inspection stream")
        return {"error": text}
    require(isinstance(body, dict), "Inspection tool body is not an object")
    require(not result.get("isError") or "error" in body, "Tool error arrived without an explicit refusal")
    return body


def data(reply, *, state=None):
    require("error" not in reply and "protocolError" not in reply and "data" in reply,
            f"Expected a successful inspection reply: {reply}")
    if state is not None:
        require(reply.get("state") == state, f"Unexpected inspection state: {reply}")
    return reply["data"]


def top_fixture_frame(reply, marker, source, method):
    frames = data(reply, state="stopped")["frames"]
    require(isinstance(frames, list) and bool(frames), "Missing actual stack")
    top = frames[0]
    location = top.get("source")
    if isinstance(location, dict):
        location = location.get("path")
    matches = isinstance(location, str) and (Path(location).resolve() == source.resolve()
              if isinstance(source, Path) else source.is_absolute() and type(source)(location) == source)
    require(matches and marker(top["line"]) and method(top["name"]),
            f"Unexpected source or frame for the actual stop: {top}")
    return top


class Journal:
    def __init__(self, directory, nonce, family, program):
        self.directory, self.nonce, self.family, self.program = directory, nonce, family, program
        self.path = directory / f"{nonce}.jsonl"
        self.target = None

    def release(self, phase):
        (self.directory / f"{self.nonce}.{phase}.release").touch(exist_ok=False)

    def rows(self, *, closed=False):
        if self.target is None or not self.path.is_file():
            return {}
        return read_journal(self.path.read_bytes(), nonce=self.nonce, target=self.target, closed=closed)

    def sample(self):
        self.family.sample(self.program)
        births = self.family.current_targets()
        if births:
            require(len(births) == 1 and self.target in (None, births[0]), "Ambiguous or replaced inspection target")
            self.target = births[0]

    def alive(self):
        if self.target is None:
            return False
        pid, birth = self.target
        try:
            current = self.family.process(pid)
            return current.create_time() == birth and current.status() != psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            return False

    async def wait(self, *phases):
        async with asyncio.timeout(12):
            while True:
                self.sample()
                if self.alive():
                    rows = self.rows()
                    if all(phase in rows for phase in phases):
                        return rows
                await asyncio.sleep(.035)


async def start_and_observe_entry(wire, journal, source, program):
    launch = asyncio.create_task(wire.tool("entry", "start_debug", program=str(program), cwd=str(source.parent),
        pre_build=False, stop_at_entry=True,
        env={"NCD038_ORACLE_DIR": str(journal.directory), "NCD038_ORACLE_NONCE": journal.nonce}))
    try:
        while not launch.done():
            journal.sample()
            await asyncio.wait((launch,), timeout=.05)
        require(data(await launch)["success"] is True, "Inspection launch was refused")
    finally:
        if not launch.done():
            launch.cancel()
            await asyncio.gather(launch, return_exceptions=True)

    try:
        async with asyncio.timeout(12):
            for ordinal in count(1):
                body = await wire.tool(f"entry-state-{ordinal}", "get_debug_state")
                state = data(body)
                journal.sample()
                if body.get("state") == "stopped":
                    require(state.get("state") == "stopped" and state.get("stopReason") == "entry",
                            "The first observed stop was not an entry stop")
                    pid, thread = state.get("debuggeePid"), state.get("currentThreadId")
                    require(type(pid) is int and pid > 0 and type(thread) is int and thread > 0,
                            "Entry stop did not identify a target PID and thread")
                    if journal.target is not None:
                        require(journal.target[0] == pid and journal.alive(),
                                "The entry PID is not the original owned console")
                        require(not journal.rows(), "Fixture ran before its observed entry stop")
                        return
                else:
                    require(body.get("state") == "running", f"Unexpected state before entry: {body}")
                await asyncio.sleep(.075)
    except TimeoutError as exc:
        raise TimeoutError("No observed entry stop for the original owned console") from exc


async def inspect(wire, journal, source, program, lines):
    mismatches = []

    await start_and_observe_entry(wire, journal, source, program)
    for tag in ("A_CALL", "B_BEGIN", "B_AFTER_OMITTED", "B_AFTER_NULL", "B_AFTER_FILTERED", "B_BEFORE_FATAL"):
        data(await wire.tool(f"breakpoint-{tag}", "add_breakpoint", file=str(source), line=lines[tag]))
    with source.open(encoding="utf-8", errors="replace") as fixture:
        source_lines = [line.rstrip("\r\n") for line in fixture]
    actual_source = source.resolve()

    def compare_location(label, reply, frame):
        if not matches_execution_location(reply, frame):
            mismatches.append(label)
            return
        location = reply["location"]
        file, line = location["file"], location["line"]
        if isinstance(file, str) and Path(file).resolve() == actual_source and line > 0:
            if not matches_source_window(location.get("source_context"), source_lines, line):
                mismatches.append(label + ":source_context")
        elif not file and ("source_context" not in location or location["source_context"] is not None):
            mismatches.append(label + ":source_context")

    async def fixture_stack(label, expected_line, method, **arguments):
        reply = await wire.tool(label, "get_call_stack", **arguments)
        top = top_fixture_frame(reply, expected_line, source, method)
        if not matches_source_window(reply["data"].get("source_context"), source_lines, top["line"]):
            mismatches.append(label + ":source_context")
        return top

    pending = await wire.request_tool("continue-to-a", "continue_execution")
    ready = await journal.wait("a-ready", "b-ready")
    require(not {"inner", "b-begin"} & ready.keys(), "A worker advanced before its gate")
    journal.release("a-call")
    first = await wire.take(pending)
    thread_a = first.get("thread_id")
    require(first.get("state") == "stopped" and first.get("reason") == "breakpoint"
            and type(thread_a) is int and thread_a > 0, "A's breakpoint did not identify a live thread")
    entry_frame = await fixture_stack("default-stack", lambda line: line == lines["A_CALL"], lambda name: "WorkerA" in name)
    compare_location("continue-to-a", first, entry_frame)
    threads = data(await wire.tool("live-threads", "get_threads"), state="stopped")
    require(isinstance(threads, list) and any(t["id"] == thread_a for t in threads), "Breakpoint thread absent from live inventory")
    parked = []
    for thread in threads:
        if thread["id"] == thread_a:
            continue
        label = f"parked-stack-{thread['id']}"
        reply = await wire.tool(label, "get_call_stack", thread_id=thread["id"], levels=20)
        if any("WorkerB" in f["name"] for f in (reply.get("data") or {}).get("frames", [])):
            parked.append(thread["id"])
    require(len(parked) == 1, "Could not independently identify worker B from its managed method")
    thread_b, = parked
    default_frames = data(await wire.tool("default-depth-b", "get_call_stack", thread_id=thread_b), state="stopped")["frames"]
    expanded_frames = data(await wire.tool("expanded-depth-b", "get_call_stack", thread_id=thread_b, levels=40), state="stopped")["frames"]
    require(len(default_frames) == 20 and 20 < len(expanded_frames) <= 40
            and all(frame_coordinates(short) == frame_coordinates(expanded) for short, expanded in zip(default_frames, expanded_frames))
            and any("WorkerBAtDepth" in frame["name"] for frame in expanded_frames[20:]),
            "Stack limits did not change the actual frame count for the known deep worker")
    invalid = await wire.tool("invalid-live-thread", "get_call_stack", thread_id=max(t["id"] for t in threads) + 1, levels=1)
    require_unavailable(invalid, "frames", "DAP_STACK_TRACE_REFUSED")
    modules = data(await wire.tool("modules", "get_modules"), state="stopped")
    require(any(m.get("name") == program.name and isinstance(m.get("path"), str) and Path(m["path"]).resolve() == program.resolve()
                for m in modules["modules"]), "The debugger did not report the fixture's loaded managed assembly")
    require_unavailable(await wire.tool("sources", "get_loaded_sources"), "sources", "DAP_LOADED_SOURCES_UNSUPPORTED",
                        "Adapter does not support loadedSources.", explicit=True)
    progress = data(await wire.tool("live-progress", "get_progress"), state="stopped")
    require(progress.get("count") == 0 and progress.get("progress") == [], "Stock adapter invented progress")
    default_context = data(await wire.tool("stop-context-default", "get_stop_context"), state="stopped")
    restricted_context = data(await wire.tool("stop-context-explicit", "get_stop_context", include_variables=False, include_output_tail=0), state="stopped")
    one_line_context = data(await wire.tool("stop-context-single-tail", "get_stop_context", include_output_tail=1), state="stopped")
    require_stop_context((default_context, restricted_context, one_line_context), thread_a, entry_frame)
    # Acquire A's frame again after reading other threads; native inspection references are scoped.
    a = await fixture_stack("bound-a-stack", lambda line: line == lines["A_CALL"], lambda name: "WorkerA" in name,
                            thread_id=thread_a, levels=1)
    require_unavailable(await wire.tool("targets-default", "get_step_in_targets"), "targets", "DAP_STEP_TARGETS_UNSUPPORTED")
    require_unavailable(await wire.tool("targets-explicit", "get_step_in_targets", frame_id=a["id"]), "targets", "DAP_STEP_TARGETS_UNSUPPORTED")
    location = a.get("locationReference")
    if type(location) is int and location > 0:
        await wire.tool("real-location", "get_locations", location_reference=location)
    else:
        require_unavailable(await wire.tool("location-without-advertised-reference", "get_locations", location_reference=1),
                            "location", "Adapter does not support locations.", explicit=True)

    into = await wire.tool("step-into-a", "step_into", thread_id=thread_a)
    require(into.get("state") == "stopped" and "error" not in into, f"Step into A did not stop: {into}")
    require_unavailable(await wire.tool("old-a-frame", "get_step_in_targets", frame_id=a["id"]), "targets",
                        "Call get_call_stack for the current stopped context first.", "DAP_STEP_TARGETS_UNSUPPORTED")
    if type(location) is int and location > 0:
        await wire.tool("old-location", "get_locations", location_reference=location)
    inner = await fixture_stack("step-in-stack", lambda line: lines["INNER_VALUE"] - 1 <= line <= lines["INNER_EFFECT"],
                                lambda name: "Inner" in name, thread_id=thread_a, levels=2)
    compare_location("step-into-a", into, inner)
    over = await wire.tool("step-over-inner", "step_over", thread_id=thread_a)
    require(over.get("state") == "stopped" and "error" not in over, f"Step over did not stop: {over}")
    over_frame = top_fixture_frame(await wire.tool("step-over-stack", "get_call_stack", thread_id=thread_a, levels=2),
                                   lambda line: inner["line"] < line <= lines["INNER_EFFECT"] + 2,
                                   source, lambda name: "Inner" in name)
    compare_location("step-over-inner", over, over_frame)
    out = await wire.tool("step-out-inner", "step_out")
    require(out.get("state") == "stopped" and "error" not in out, f"Step out did not stop: {out}")
    out_frame = top_fixture_frame(await wire.tool("step-out-stack", "get_call_stack", thread_id=thread_a, levels=1),
                                  lambda line: lines["A_CALL"] <= line <= lines["A_CALL"] + 2,
                                  source, lambda name: "WorkerA" in name)
    compare_location("step-out-inner", out, out_frame)

    for ordinal in (1, 2):
        resume = await wire.request_tool(f"run-a-{ordinal}", "continue_execution")
        rows = await journal.wait(f"a-running-{ordinal}")
        require("b-begin" not in rows, "Worker B bypassed the running-phase gate")
        pause = await wire.request_tool(f"pause-a-{ordinal}", "pause_execution", **({"thread_id": thread_a} if ordinal == 1 else {}))
        pause_body, resumed = await wire.take(pause), await wire.take(resume)
        selected = data(pause_body)
        require(selected.get("success") is True and resumed.get("state") == "stopped" and resumed.get("reason") == "pause"
                and type(selected.get("threadId")) is int and resumed.get("thread_id") == selected["threadId"]
                and (ordinal != 1 or selected["threadId"] == thread_a), "Pause did not stop the selected live thread")
        pause_frames = data(await wire.tool(f"pause-stack-{ordinal}", "get_call_stack"), state="stopped")["frames"]
        require(bool(pause_frames), "Pause left no inspectable stack")
        compare_location(f"run-a-{ordinal}", resumed, pause_frames[0])
        if ordinal == 2:
            live = data(await wire.tool("default-pause-live-threads", "get_threads"), state="stopped")
            require(any(thread["id"] == selected["threadId"] for thread in live),
                    "Default pause did not select a thread in its current stop")
        journal.release(f"a-resume-{ordinal}")

    pending = await wire.request_tool("continue-to-b", "continue_execution", thread_id=thread_b)
    journal.release("b-begin")
    second = await wire.take(pending)
    require(second.get("state") == "stopped" and second.get("reason") == "breakpoint"
            and second.get("thread_id") == thread_b, "Breakpoint did not reach independent worker B")
    b_frame = top_fixture_frame(await wire.tool("b-stack", "get_call_stack", thread_id=thread_b, levels=1),
                                lambda line: line == lines["B_BEGIN"], source, lambda name: "WorkerB" in name)
    compare_location("continue-to-b", second, b_frame)
    for filter_label, movement_label, stack_label, arguments, marker, episode in (
        ("filters-omitted", "continue-omitted-filter", "omitted-filter-checkpoint", {}, "B_AFTER_OMITTED", "omitted-filter"),
        ("filters-null", "continue-null-filter", "null-filter-checkpoint", {"filters": None}, "B_AFTER_NULL", "null-filter"),
        ("filters-none", "continue-filtered", "filtered-checkpoint", {"filters": []}, "B_AFTER_FILTERED", "filtered"),
    ):
        filters = data(await wire.tool(filter_label, "configure_exceptions", **arguments), state="stopped")
        require(filters.get("configured") is True and filters.get("filters") == [], "A disabled filter request did not apply")
        resumed = await wire.tool(movement_label, "continue_execution")
        require(resumed.get("reason") == "breakpoint" and resumed.get("thread_id") == thread_b,
                "A disabled filter stopped on the wrong condition or thread")
        checkpoint = await fixture_stack(stack_label, lambda line: line == lines[marker], lambda name: "WorkerB" in name,
                                         thread_id=thread_b, levels=1)
        compare_location(movement_label, resumed, checkpoint)
        require(f"catch-{episode}" in journal.rows(), "A disabled filter did not allow the fixture's own catch")
    data(await wire.tool("filters-all", "configure_exceptions", filters=["all"]))
    for ordinal in (1, 2):
        thrown = await wire.tool(f"continue-exception-{ordinal}", "continue_execution")
        thrown_frame = top_fixture_frame(await wire.tool(f"exception-stack-{ordinal}", "get_call_stack", thread_id=thread_b, levels=2),
                                        lambda line: line == lines["B_THROW"], source, lambda name: "Throw" in name)
        compare_location(f"continue-exception-{ordinal}", thrown, thrown_frame)
        rows = journal.rows()
        require(f"throw-caught-{ordinal}" in rows and f"catch-caught-{ordinal}" not in rows,
                "Exception stop was not the distinct still-uncaught iteration")
        episode = f"caught-{ordinal}"
        info_arguments = {"thread_id": thread_b} if ordinal == 1 else {}
        info = data(await wire.tool(f"exception-info-{ordinal}", "get_exception_info", **info_arguments), state="stopped")
        require_exception_info(info, episode, "always")
        default_context = data(await wire.tool(f"exception-context-{ordinal}", "get_exception_context"), state="stopped")
        shallow_context = data(await wire.tool(f"exception-shallow-{ordinal}", "get_exception_context", max_frames=1,
                               include_variables_for_frames=0, max_inner_exceptions=0), state="stopped")
        inner_context = data(await wire.tool(f"exception-inner-{ordinal}", "get_exception_context", max_frames=2,
                             include_variables_for_frames=1, max_inner_exceptions=1), state="stopped")
        for profile, count, variables, inner in ((default_context, 10, True, True), (shallow_context, 1, False, False),
                                                 (inner_context, 2, True, True)):
            require_exception_profile(profile, thread_b, thrown_frame, episode, count, variables, inner)
    terminal = await wire.tool("continue-terminal-checkpoint", "continue_execution")
    terminal_frame = top_fixture_frame(await wire.tool("terminal-checkpoint", "get_call_stack", thread_id=thread_b, levels=1),
                                     lambda line: line == lines["B_BEFORE_FATAL"], source, lambda name: "WorkerB" in name)
    compare_location("continue-terminal-checkpoint", terminal, terminal_frame)
    require({"catch-caught-1", "catch-caught-2"} <= journal.rows().keys(), "Repeated exception did not complete two distinct catches")
    data(await wire.tool("filters-unhandled", "configure_exceptions", filters=["user-unhandled"]))
    fatal = await wire.tool("continue-fatal", "continue_execution")
    fatal_frame = top_fixture_frame(await wire.tool("fatal-stack", "get_call_stack", thread_id=thread_b, levels=2),
                                    lambda line: line == lines["B_THROW"], source, lambda name: "Throw" in name)
    compare_location("continue-fatal", fatal, fatal_frame)
    fatal_info = data(await wire.tool("fatal-exception", "get_exception_info"), state="stopped")
    require_exception_info(fatal_info, "fatal", "unhandled")
    require({"catch-terminal-filter-sentinel", "b-fatal-about-to-throw"} <= journal.rows().keys(),
            "Terminal filter did not reach the originally owned fatal throw")
    await wire.tool("continue-exit", "continue_execution")
    require(journal.target is not None, "Missing target identity at terminal exception")
    async with asyncio.timeout(8):
        while journal.alive():
            await asyncio.sleep(.035)
    async with journal.family.monitor_shutdown():
        await wire.tool("stop-owner", "stop_debug")
    require(not mismatches, f"Stopped coordinates or excerpts disagree with the fixture: {mismatches}")


async def observe(side, entry, adapter, environment, cwd, out, program, source, lines, *, controlled=None, exercise=inspect):
    family = Family()
    journal = Journal(cwd, uuid4().hex, family, program)
    args = ["--legacy-compat"] if side == "candidate" else []
    args += ["--project", str(source.parent)]
    env = {**environment, "NETCOREDBG_PATH": str(adapter)}
    out.mkdir()
    with (out / "stderr.log").open("xb") as stderr:
        proc = await asyncio.create_subprocess_exec(str(entry), *args, cwd=cwd, env=env,
                                                   stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                   stderr=stderr, limit=4 * 1024 * 1024,
                                                   creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        wire = InspectionWire(proc)
        failure, eof, forced = None, False, False
        scenario = None
        try:
            init = await wire.request("initialize", {"protocolVersion": PROTOCOL,
                                      "clientInfo": {"name": "native-inspection", "version": "1"}, "capabilities": {}})
            require(init.get("protocolVersion") == PROTOCOL, "Wrong installed MCP dialect")
            await wire.send(method="notifications/initialized", params={})
            family.sample()
            family.begin()
            if controlled is None:
                scenario = await exercise(wire, journal, source, program, lines)
            else:
                await controlled.capture(wire, family, program)
        except (ValueError, KeyError, TypeError, TimeoutError, OSError) as exc:
            failure = f"{type(exc).__name__}: {exc}"
        finally:
            async with family.monitor_shutdown():
                proc.stdin.close()
                try:
                    async with asyncio.timeout(10):
                        remaining = await proc.stdout.read()
                        if remaining:
                            (out / "stdout-after-input-eof.log").write_bytes(remaining)
                        require(not remaining, "Unexpected stdout remained after inspection requests")
                        await proc.wait()
                        eof = True
                except (TimeoutError, ValueError) as exc:
                    failure = failure or f"{type(exc).__name__}: {exc}"
                    if proc.returncode is None:
                        forced = True
                        proc.kill()
                        await proc.wait()
            cleanup = await family.closed()
            save(out / "frames.json", wire.frames)
            if journal.path.is_file():
                shutil.copyfile(journal.path, out / "fixture.jsonl")
            if controlled is not None and controlled.transcript.is_file():
                shutil.copyfile(controlled.transcript, out / "controlled.jsonl")
                save(out / "controlled-observations.json", {"adapterBirth": controlled.adapter_birth, "replies": controlled.observed})
            save(out / "observation.json", {"side": side, "peer": str(entry), "arguments": args,
                 "calls": wire.calls, "target": journal.target, "nonce": journal.nonce, "eof": eof,
                 "forced": forced, "peerExit": proc.returncode, "cleanup": cleanup, "failure": failure,
                 **({"scenario": scenario} if scenario is not None else {})})
    require(failure is None, f"{side} inspection reached a real difference or failed: {failure}")
    fixture_proved = (journal.target is not None if controlled is None
                      else controlled.adapter_birth is not None and not family.current_targets())
    require(eof and not forced and proc.returncode == 0 and cleanup["complete"] and not cleanup["remaining"]
            and fixture_proved and family.current_adapters(str(adapter)),
            f"{side} did not prove the entire original family drained")
    if side == "candidate":
        require(any(row["image"] and Path(row["image"]).resolve() == entry.resolve() for row in cleanup["observed"])
                and not any(Path(row["image"] or "").name.lower().startswith(("python", "pypy"))
                            for row in cleanup["observed"]), "Native inspection did not stay on the standalone route")
    if controlled is None:
        journal.rows(closed=True)
    return scenario


async def capture_controlled(root, inputs, evidence, *, prompt_step=False):
    from .native_inspection_adapter import ControlledInspection, publish_adapter

    platform = inputs["platform"]
    native, wheel, project, sdk = (Path(inputs[k]) for k in ("host", "reference", "project", "buildSdk"))
    program = project.parent / "bin/Debug/net8.0" / f"{FIXTURE}.dll"
    adapter = publish_adapter(root, inputs)
    save(evidence / "identity.json", {**inputs, "controlledAdapterSha256": sha256(adapter), "diagnostic": True})
    failures = []
    for side, entry in (("candidate", native), ("reference", wheel)):
        directory = root / ("controlled-" + side)
        directory.mkdir()
        fixture = ControlledInspection(adapter, directory, prompt_step=prompt_step)
        environment = private_env(directory, platform, sdk, entry, side == "candidate")
        try:
            await observe(side, entry, adapter, {**environment, **fixture.environment()}, directory, evidence / side,
                          program, project.with_name("Program.cs"), {}, controlled=fixture)
        except ValueError as exc:
            failures.append(str(exc))
    save(evidence / "summary.json", {"diagnostic": True, "card": "NCD-043" if prompt_step else "NCD-038",
         "failures": failures, "receipt": None})
    require(not failures, "; ".join(failures))


async def capture_stock(root, inputs, evidence):
    platform = inputs["platform"]
    native, wheel, project, sdk = (Path(inputs[k]) for k in ("host", "reference", "project", "buildSdk"))
    source = project.with_name("Program.cs")
    program = project.parent / "bin/Debug/net8.0" / f"{FIXTURE}.dll"
    pdb = program.with_suffix(".pdb")
    lines = marker_lines(source)
    shutil.copyfile(source, evidence / "fixture-source.cs")
    setup_dir = root / "stock-setup"
    setup_dir.mkdir()
    env = private_env(setup_dir, platform, sdk, native, True)
    setup = await run(native, ["--legacy-compat", "--setup"], cwd=setup_dir, env=env)
    save(evidence / "stock-setup.json", setup)
    require(setup["code"] == 0, "Could not provision verified stock adapter on the isolated worker")
    config = json.loads(setup["stdout"])["mcpServers"]["netcoredbg"]
    stock = Path(config["env"]["NETCOREDBG_PATH"]).resolve(strict=True)
    require(stock.is_relative_to(setup_dir / "home"), "Unexpected adapter path outside the private setup")
    save(evidence / "identity.json", {**inputs, "stockSha256": sha256(stock), "fixtureSha256": sha256(program),
         "pdbSha256": sha256(pdb), "sourceSha256": sha256(source), "sourceMarkers": lines, "diagnostic": True})
    failures = []
    for side, entry in (("candidate", native), ("reference", wheel)):
        directory = root / side
        directory.mkdir()
        private = private_env(directory, platform, sdk, entry, side == "candidate")
        shutil.copytree(stock.parent, directory / "stock")
        adapter = directory / "stock" / stock.name
        require(sha256(adapter) == sha256(stock), "The two sides did not start with the same stock adapter")
        try:
            await observe(side, entry, adapter, private, directory, evidence / side, program, source, lines)
        except ValueError as exc:
            failures.append(str(exc))
    save(evidence / "summary.json", {"diagnostic": True, "card": "NCD-038", "failures": failures, "receipt": None})
    require(not failures, "; ".join(failures))


async def capture(platform, *, controlled_only=False, prompt_step=False):
    root, inputs = prepare(platform, FIXTURE)
    evidence = root / "evidence"
    if controlled_only or prompt_step:
        await capture_controlled(root, inputs, evidence, prompt_step=prompt_step)
        return

    failures = []
    for tag, observe_pair in (("stock", capture_stock), ("controlled", capture_controlled)):
        output = evidence / tag
        output.mkdir()
        try:
            await observe_pair(root, inputs, output)
        except (ValueError, KeyError, OSError) as exc:
            failures.append({"trial": tag, "error": f"{type(exc).__name__}: {exc}"})
    save(evidence / "summary.json", {"diagnostic": True, "card": "NCD-038", "failures": failures, "receipt": None})
    require(not failures, f"Installed inspection did not pass: {failures}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("platform", choices=PLATFORMS)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--controlled-only", action="store_true")
    mode.add_argument("--prompt-step", action="store_true")
    args = parser.parse_args()
    asyncio.run(capture(args.platform, controlled_only=args.controlled_only, prompt_step=args.prompt_step))
