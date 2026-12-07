"""Observe the installed Debug guide's rebuild and compiler-correction examples."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from pathlib import Path
from uuid import uuid4

from .native_inspection_runner import data, top_fixture_frame
from .native_install_runner import require, sha256
from .native_lifecycle_launch import BIRTH_TOLERANCE_MS, FACTS_PREFIX, parse_facts
from .native_lifecycle_observations import require_not_live
from .native_protocol_active import termination
from .native_protocol_prompt_examples import PROMPT, same_source
from .native_protocol_prompt_exception import console_text, stop

OLD_READY = "NATIVE_PAUSE_READY"
REBUILT_READY = "NCD043_REBUILT_READY"
CORRECTED_READY = "NCD043_CORRECTED_READY"
BUILD_ERROR = "NCD043_BUILD_PROBE"
BREAKPOINT = "iteration = unchecked(iteration + 1);"
CYCLE = "## Edit-Rebuild-Retest Cycle"
FAILURES = "## Build Failures"
EXAMPLES = {
    CYCLE: (
        ("unfreeze", "stop_debug", "stop_debug()", "1. continue_execution() or ", " — unfreeze the app"),
        ("rebuild", "restart_debug", "restart_debug(rebuild=True)", "3. ", " — rebuilds and relaunches"),
    ),
    FAILURES: (
        ("failed-diagnostics", "get_build_diagnostics", "get_build_diagnostics()", "2. ",
         " — see all compiler errors and warnings"),
        ("retry", "start_debug", "start_debug(...)", "4. Retry: ", " or restart_debug(rebuild=True)"),
    ),
}


def prompt_bindings(exchange, heading):
    lines, start = console_text(exchange, PROMPT, "# .NET Debugger Guide")
    require(lines.count(heading) == 1 and lines.index(heading) > start, f"Missing or repeated section: {heading}")
    begin = lines.index(heading) + 1
    end = next((i for i in range(begin, len(lines)) if lines[i].startswith("## ")), len(lines))
    found = {}
    previous = begin - 1
    for label, name, literal, prefix, suffix in EXAMPLES[heading]:
        pattern = re.compile(re.escape(prefix) + "(?P<literal>" + re.escape(literal) + ")" + re.escape(suffix))
        matches = [(i, match) for i in range(begin, end) if (match := pattern.fullmatch(lines[i]))]
        require(len(matches) == 1 and matches[0][0] > previous
                and sum(line.count(literal) for line in lines[begin:end]) == 1,
                f"Missing, changed, repeated or reordered example: {literal}")
        index, match = matches[0]
        previous = index
        found[label] = {
            "promptRequestId": exchange["request"]["id"], "promptResponseId": exchange["response"]["id"],
            "messageIndex": 0, "heading": heading, "line": index + 1, "column": match.start("literal") + 1,
            "renderedLine": lines[index], "literal": literal, "name": name,
        }
    return found


def _source(raw):
    return {"text": raw.decode("utf-8"), "sha256": hashlib.sha256(raw).hexdigest()}


def _edit_ready(raw, marker):
    original = f'Console.WriteLine("{OLD_READY}");'.encode()
    require(raw.count(original) == 1, "The staged fixture needs exactly one ready write")
    return raw.replace(original, f'Console.WriteLine("{marker}");'.encode())


def _build_data(body, project, *, success):
    report = data(body)
    require(same_source(report.get("projectPath"), str(project)) and report.get("configuration") == "Debug"
            and report.get("command") == "build" and report.get("success") is success
            and report.get("state") == ("ready" if success else "failed")
            and report.get("diagnosticsIncomplete") is not True, "Build report lacks the requested project/configuration outcome")
    exit_code, count = report.get("exitCode"), report.get("errorCount")
    require(type(exit_code) is int and type(count) is int
            and (exit_code == count == 0 if success else exit_code != 0 and count > 0),
            "Build report has the wrong SDK exit or compiler error count")
    return report


def _compiler_error(body, source, project):
    report = _build_data(body, project, success=False)
    streams = report.get("stdout"), report.get("stderr")
    require(all(isinstance(stream, str) for stream in streams) and any(BUILD_ERROR in stream for stream in streams),
            "Captured compiler output did not include the injected error")
    require(any(row.get("severity") == "error" and row.get("code") == "CS1029"
                and type(row.get("line")) is int and row["line"] == 1
                and type(row.get("column")) is int and row["column"] > 0
                and same_source(row.get("file"), str(source)) and same_source(row.get("project"), str(project))
                and BUILD_ERROR in row.get("message", "") for row in report.get("diagnostics", [])),
            "The compiler diagnostic did not identify the injected directive in this staged file")


class BuildObservation:
    def __init__(self, wire, workspace, source, program, project, family):
        self.wire, self.family = wire, family
        self.source, self.program, self.project = Path(source), Path(program), Path(project)
        self.nonce = uuid4().hex
        self.anchors = {}
        self.report = {"status": "unresolved", "phase": "prompt-render", "nonce": self.nonce,
                       "workspace": str(workspace), "project": str(self.project), "source": str(self.source),
                       "program": str(self.program), "calls": {}, "promptBindings": {}}

    async def render(self, heading):
        start = len(self.wire.frames)
        request_id = await self.wire.begin("prompts/get", PROMPT)
        self.report["promptRequestId"] = request_id
        response = await self.wire.response(request_id)
        self.anchors = prompt_bindings({"request": json.loads(self.wire.frames[start]["text"]), "response": response}, heading)

    async def call(self, label, name, *, anchor=None, sampled=False, **arguments):
        start = len(self.wire.frames)
        before = self.family.sample(self.program) if sampled else None
        key = await self.wire.request_tool(label, name, **arguments)
        record = self.report["calls"][label] = {"requestId": key, "params": {"name": name, "arguments": arguments}}
        if sampled:
            reply, complete = await self._sample_reply(key)
            record["sampleComplete"] = bool(before and complete)
        else:
            reply = await self.wire.take(key)
        frame = json.loads(self.wire.frames[-1]["text"])
        require(self.wire.frames[-1]["direction"] == "received" and frame.get("id") == key,
                "The original tool reply doesn't match the request")
        record.update(replyId=key, body=reply)
        if anchor is not None:
            sent = json.loads(self.wire.frames[start]["text"])
            rendered = self.anchors[anchor]
            require(rendered["name"] == name and sent.get("id") == key and sent.get("method") == "tools/call"
                    and sent.get("params") == record["params"], "The actual tool dispatch did not match its example")
            binding = {**rendered, "requestId": key, "replyId": key, "boundParams": sent["params"]}
            if anchor == "retry":
                binding["placeholderBindings"] = {"...": arguments}
            self.report["promptBindings"][anchor] = binding
        return reply

    async def _sample_reply(self, key):
        before = self.family.sample(self.program)
        receiver = asyncio.create_task(self.wire.take(key))
        try:
            complete = before
            while not receiver.done():
                await asyncio.wait((receiver,), timeout=.05)
                complete = self.family.sample(self.program) and complete
            return await receiver, self.family.sample(self.program) and complete
        finally:
            if not receiver.done():
                receiver.cancel()
                await asyncio.gather(receiver, return_exceptions=True)

    def launch_args(self, *, pre_build, **environment):
        return {"program": str(self.program), "cwd": str(self.project.parent), "build_project": str(self.project),
                "build_configuration": "Debug", "pre_build": pre_build, "stop_at_entry": False,
                "env": {"NCD037_FACTS": self.nonce, **environment}}

    async def launch(self, label, name, arguments, *, anchor=None):
        self.report["phase"] = label
        self.family.begin()
        return await self.call(label, name, anchor=anchor, sampled=True, **arguments)

    async def fixture(self, label, marker, *, breakpoint=None, replaced=()):
        for poll in range(120):
            self.family.sample(self.program)
            state_label = f"{label}-state-{poll}"
            snapshot = await self.call(state_label, "get_debug_state")
            state = data(snapshot)
            if (state.get("state") == "stopped" if breakpoint is not None else state.get("state") == "running"):
                pid = stop(snapshot, "breakpoint")[0] if breakpoint is not None else state.get("debuggeePid")
                targets = self.family.current_targets()
                if len(targets) == 1 and targets[0][0] == pid:
                    identity = targets[0]
                    require(identity not in replaced, "The launch returned an earlier fixture lifetime")
                    output_label = f"{label}-output-{poll}"
                    text = data(await self.call(output_label, "get_output", category="stdout"))["output"]
                    facts = parse_facts(text, self.nonce)
                    if facts:
                        require(len(facts) == 1 and facts[0]["pid"] == pid
                                and abs(facts[0]["startedUnixMs"] - identity[1] * 1000) <= BIRTH_TOLERANCE_MS,
                                "Output is not unique to the currently owned fixture lifetime")
                        markers = [line for line in text.splitlines()
                                   if line in (OLD_READY, REBUILT_READY, CORRECTED_READY)]
                        require(markers == [marker] and re.search(r"(?m)^" + re.escape(marker)
                                + r"\r?\n" + re.escape(FACTS_PREFIX), text) is not None,
                                "The current lifetime did not emit exactly its own ready line")
                        report = {"identity": identity, "facts": facts[0], "ready": marker,
                                  "stateRequestId": self.wire.calls[state_label],
                                  "outputRequestId": self.wire.calls[output_label]}
                        if breakpoint is not None:
                            stack_label = f"{label}-stack"
                            frame = top_fixture_frame(await self.call(stack_label, "get_call_stack", levels=1),
                                                      lambda line: line == breakpoint, self.source,
                                                      lambda method: "NativePauseApp.Program.RunLoop" in method)
                            report.update(frame=frame, stackRequestId=self.wire.calls[stack_label])
                        return report
            await asyncio.sleep(.075)
        raise ValueError(f"No owned {label} fixture reached the required state, source and output")

    async def gone(self, identity):
        pid, birth = identity
        result = await termination({"pid": pid, "createTime": birth, "error": None})
        self.report.setdefault("exits", []).append({**result, "createTime": birth})
        require(result["terminated"] is True, "The original owned process lifetime did not exit")

    async def retire(self, label, fixture, *, anchor=None):
        self.report["phase"] = label
        reply = await self.call(label, "stop_debug", anchor=anchor, sampled=True)
        await self.gone(fixture["identity"])
        require(data(reply, state="idle").get("success") is True, "Stop did not acknowledge retirement")

    async def rebuild(self):
        await self.render(CYCLE)
        raw = self.source.read_bytes()
        (point,) = (i for i, line in enumerate(raw.decode("utf-8").splitlines(), 1) if line.strip() == BREAKPOINT)
        self.report.update(breakpoint=point, sources={"original": _source(raw)}, assembly={"seeded": sha256(self.program)})
        assembly = self.report["assembly"]
        started = await self.launch("initial", "start_debug", self.launch_args(pre_build=False))
        require(data(started).get("success") is True, "The seeded fixture did not launch")
        armed = data(await self.call("arm", "add_breakpoint", file=str(self.source), line=point))
        require(armed.get("line") == point, "The installed peer moved the RunLoop breakpoint")
        initial = self.report["initial"] = await self.fixture("initial", OLD_READY, breakpoint=point)
        require(sha256(self.program) == assembly["seeded"], "The seeded launch changed the assembly")
        await self.retire("unfreeze", initial, anchor="unfreeze")
        edited = _edit_ready(raw, REBUILT_READY)
        self.source.write_bytes(edited)
        self.report["sources"]["edited"] = _source(edited)
        old = await self.launch("no-rebuild-control", "restart_debug", {"rebuild": False})
        diagnostics = await self.call("no-rebuild-diagnostics", "get_build_diagnostics")
        assembly["noRebuild"] = sha256(self.program)
        require(data(old).get("success") is True, "The explicit false control did not relaunch")
        require(data(diagnostics).get("message") == "No build has been performed yet."
                and assembly["noRebuild"] == assembly["seeded"], "The explicit false control rebuilt the staged fixture")
        control = self.report["noRebuild"] = await self.fixture("control", OLD_READY, breakpoint=point,
                                                               replaced=(initial["identity"],))
        new = await self.launch("rebuild", "restart_debug", {"rebuild": True}, anchor="rebuild")
        diagnostics = await self.call("rebuild-diagnostics", "get_build_diagnostics")
        await self.gone(control["identity"])
        assembly["rebuilt"] = sha256(self.program)
        require(data(new).get("success") is True, "The rendered true restart did not relaunch")
        _build_data(diagnostics, self.project, success=True)
        require(assembly["rebuilt"] != assembly["seeded"], "The true restart did not replace the seeded assembly")
        rebuilt = self.report["rebuilt"] = await self.fixture("rebuilt", REBUILT_READY, breakpoint=point,
                                                              replaced=(initial["identity"], control["identity"]))
        await self.retire("retire-rebuilt", rebuilt)

    async def correct(self):
        await self.render(FAILURES)
        raw = self.source.read_bytes()
        bom = b"\xef\xbb\xbf" if raw.startswith(b"\xef\xbb\xbf") else b""
        directive = f"#error {BUILD_ERROR}"
        inserted = (directive + ("\r\n" if b"\r\n" in raw else "\n")).encode()
        invalid = bom + inserted + raw[len(bom):]
        self.report.update(directive={"line": 1, "text": directive},
                           sources={"original": _source(raw), "invalid": _source(invalid)},
                           assembly={"seeded": sha256(self.program)})
        assembly = self.report["assembly"]
        entry = self.project.parent / f".ncd-entry-{self.nonce}.json"
        require(not entry.exists(), "The fresh correction entry witness already exists")
        self.report["entryWitness"] = str(entry)
        args = self.launch_args(pre_build=True, NCD_INSTALL_ENTRY_RECEIPT=self.nonce)
        self.source.write_bytes(invalid)
        refused = await self.launch("start-invalid", "start_debug", args)
        failed = await self.call("failed-diagnostics", "get_build_diagnostics", anchor="failed-diagnostics")
        idle = await self.call("state-after-invalid", "get_debug_state")
        self.family.sample(self.program)
        command_rows = [dict(row) for row in self.family.seen.values()
                        if row["target"] or Path(row["image"] or "").stem.lower() == "netcoredbg"]
        self.report["failedLaunchWitness"] = {"entryExists": entry.exists(), "debuggerRows": command_rows,
                                              "sampleComplete": bool(self.family.cost["complete"])}
        assembly["afterFailure"] = sha256(self.program)
        require(isinstance(refused.get("error"), str) and bool(refused["error"].strip()),
                "The installed peer did not return a definite start_debug refusal")
        _compiler_error(failed, self.source, self.project)
        require_not_live(idle)
        require(not entry.exists() and not command_rows and self.family.cost["complete"],
                "A debugger/target was observed or the failed-build ownership sample was incomplete")
        require(assembly["afterFailure"] == assembly["seeded"], "The failed compiler call changed the seeded assembly")
        require(self.source.read_bytes() == invalid, "The failed launch changed the injected source")
        corrected_source = _edit_ready(bom + invalid[len(bom) + len(inserted):], CORRECTED_READY)
        self.source.write_bytes(corrected_source)
        self.report["sources"]["corrected"] = _source(corrected_source)
        retry = await self.launch("retry", "start_debug", args, anchor="retry")
        diagnostics = await self.call("retry-diagnostics", "get_build_diagnostics")
        assembly["corrected"] = sha256(self.program)
        require(data(retry).get("success") is True, "The rendered retry did not start the corrected fixture")
        _build_data(diagnostics, self.project, success=True)
        require(assembly["corrected"] != assembly["seeded"], "Successful correction did not replace the seeded assembly")
        corrected = self.report["corrected"] = await self.fixture("corrected", CORRECTED_READY)
        witness = self.report["entryReceipt"] = json.loads(entry.read_bytes())
        pid, birth = corrected["identity"]
        ticks = witness.get("writerStartUnixTicks")
        require(witness.get("token") == self.nonce and witness.get("pid") == pid and type(ticks) is int
                and abs(ticks / 10_000 - birth * 1000) <= BIRTH_TOLERANCE_MS,
                "The retry entry receipt does not belong to the newly owned fixture")
        await self.retire("retire-corrected", corrected)

    async def observe(self, journey):
        try:
            await journey()
        except (ValueError, TimeoutError, OSError, KeyError, TypeError) as error:
            self.report["gap"] = {"kind": f"{journey.__name__}-unresolved", "error": f"{type(error).__name__}: {error}",
                                  "lastCall": next(reversed(self.report["calls"]), None)}
        else:
            self.report["status"] = "observed"
        finally:
            self.family.sample(self.program)
        return self.report


async def exercise(wire, workspace, source, program, project, family) -> dict:
    """Rebuild branch. The false restart is a control, not an investigation example."""
    observer = BuildObservation(wire, workspace, source, program, project, family)
    return await observer.observe(observer.rebuild)


async def exercise_correction(wire, workspace, source, program, project, family) -> dict:
    """Compiler correction branch. Use a different peer process and staged project."""
    observer = BuildObservation(wire, workspace, source, program, project, family)
    return await observer.observe(observer.correct)
