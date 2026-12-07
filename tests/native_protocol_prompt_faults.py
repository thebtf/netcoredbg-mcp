"""Bind installed investigate examples to owned console fault episodes."""

from __future__ import annotations

import asyncio
import json
import re
import time
from itertools import count
from pathlib import Path
from uuid import uuid4

import psutil

from . import native_protocol_active as active
from .native_inspection_oracle import frame_coordinates
from .native_inspection_runner import data, tool_body
from .native_install_runner import require, sha256
from .native_protocol_content import INVESTIGATE_NULL_NEW
from .native_protocol_prompt_build import _build_data
from .native_protocol_prompt_examples import same_source
from .native_protocol_prompt_exception import console_text, locals_reference, observe_exit, require_exit, stop

FIXTURE = "NativePromptFaultApp"
EPISODES = ("null", "dispose", "crash", "cancellation")
BRANCHES = {
    "null": ("NullReferenceException", "NullReferenceException Investigation"),
    "dispose": ("ObjectDisposedException", "ObjectDisposedException Investigation"),
    "crash": ("crash", "App Crash Investigation"),
    "cancellation": ("OperationCanceledException", "TaskCanceledException / OperationCanceledException Investigation"),
}
NULL_ASSIGNMENT = b"object? suspect = FindSuspect(); // NULL_ASSIGNMENT"
NULL_REPAIR = b"object? suspect = new object(); // NULL_ASSIGNMENT"
CONTEXT = "get_exception_context()"
VARIABLES = "get_variables(variables_reference=...)"
CONTEXT_STEP = "Quick context (one call)"
DEEPER = "Deeper investigation (if needed)"
SECTIONS = {
    "null": (
        (f"1: {CONTEXT_STEP}", {"context": CONTEXT}),
        (f"2: {DEEPER}", {"scopes": "get_scopes(frame_id=...)", "variables": VARIABLES}),
        ("3: Trace the null backwards", {"assignment": 'add_breakpoint(file="...", line=<assignment_line>)',
                                         "restart": "restart_debug(rebuild=False)"}),
        ("5: Verify fix", {"mutation": 'set_variable(variables_reference=..., name="suspect", value="new object()")',
                           "resume-fixed": "continue_execution()"}),
    ),
    "dispose": (
        (f"1: {CONTEXT_STEP}", {"context": CONTEXT}),
        (f"2: {DEEPER}", {"dispose-breakpoint": 'add_function_breakpoint(function_name="Dispose")',
                          "restart": "restart_debug(rebuild=False)"}),
    ),
    "crash": (
        ("1: Catch everything", {"idle-filter": 'configure_exceptions(filters=["all"])',
                                 "launch": 'start_debug(program="...", build_project="...")'}),
        ("3: When exception hits", {"context": CONTEXT}),
        (f"4: {DEEPER}", {"variables": VARIABLES, "tail": "get_output_tail(lines=50)"}),
        ("5: If no exception caught", {"no-exception-output": "get_output()"}),
    ),
    "cancellation": ((f"1: {CONTEXT_STEP}", {"context": CONTEXT}), (f"2: {DEEPER}", {"variables": VARIABLES})),
}
NULL_LIVE_SECTIONS = (*SECTIONS["null"][:-1],
                      ("5: Verify fix", {"rebuild": "restart_debug(rebuild=True)",
                                         "resume-fixed": "continue_execution()"}))
CRASH_LIVE_SETUP = "1: Start and configure the debug session"
CRASH_LIVE_SECTIONS = (
    (CRASH_LIVE_SETUP, {"launch": 'start_debug(program="...", build_project="...", stop_at_entry=True)',
                        "active-filter-setup": 'configure_exceptions(filters=["all"])'}),
    ("2: Reproduce the crash", {"reach-throw": "continue_execution()"}),
    *SECTIONS["crash"][1:],
)
PREFIX = {
    "null": ("null-ready", "null-about-to-dereference"),
    "dispose": ("dispose-ready", "before-dispose", "dispose-entered", "disposed", "before-disposed-use"),
    "crash": ("crash-ready", "fatal-about-to-throw"),
    "cancellation": ("cancellation-ready", "token-initial", "cancelled-by-fixture"),
}
NORMAL = {
    "null": (*PREFIX["null"], "null-used-system-object", "normal-exit"),
    "cancellation": (*PREFIX["cancellation"], "cancellation-caught", "normal-exit"),
}


def prompt_params(episode):
    return {"name": "investigate", "arguments": {"symptom": BRANCHES[episode][0], "app_type": "console"}}


def prompt_bindings(exchange, episode):
    symptom, branch = BRANCHES[episode]
    header = f"# Investigation Plan: {symptom}\n\nApp type: console\n\n## {branch}"
    lines, start = console_text(exchange, prompt_params(episode), header)
    branch_line = f"## {branch}"
    require(lines.count(branch_line) == 1, f"Repeated investigation branch: {branch}")
    start = lines.index(branch_line, start) + 1
    end = next((i for i in range(start, len(lines)) if lines[i].startswith("## ")), len(lines))
    result = {}
    sections = (CRASH_LIVE_SECTIONS if episode == "crash"
                and f"### Step {CRASH_LIVE_SETUP}" in lines[start:end] else SECTIONS[episode])
    if episode == "null" and "restart_debug(rebuild=True)" in lines[start:end]:
        require("\n".join(lines[start:end]).count(INVESTIGATE_NULL_NEW) == 1,
                "Null guide must explain the exact source repair and same-input check")
        sections = NULL_LIVE_SECTIONS
    for step, examples in sections:
        heading = f"### Step {step}"
        require(lines.count(heading) == 1 and heading in lines[start:end], f"Wrong investigation step: {heading}")
        start = lines.index(heading) + 1
        stop_at = next((i for i in range(start, end) if lines[i].startswith("### ")), end)
        fences = [i for i in range(start, stop_at) if lines[i] == "```"]
        require(len(fences) == 2, f"Expected one example block at {heading}")
        previous = fences[0]
        for label, literal in examples.items():
            alternatives = {literal, literal.replace("variables_reference=...", "ref=...")}
            found = [(i, candidate) for i in range(fences[0] + 1, fences[1]) for candidate in alternatives
                     if re.fullmatch(re.escape(candidate) + r"(?: +#.*)?", lines[i])]
            require(len(found) == 1 and found[0][0] > previous, f"Missing, altered or reordered example: {literal}")
            previous, rendered = found[0]
            result[label] = {"episode": episode, "promptRequestId": exchange["request"]["id"],
                             "promptResponseId": exchange["response"]["id"], "messageIndex": 0,
                             "heading": heading, "line": previous + 1, "column": 1,
                             "renderedLine": lines[previous], "literal": rendered}
    return result


def verify_prompt_bindings(records, report):
    """Replay prompt and tool IDs against native_protocol_prompt_console.exchanges()."""
    episode = report["episode"]
    renders = [row for row in records.values() if row["request"].get("method") == "prompts/get"
               and row["request"].get("params") == prompt_params(episode)]
    require(len(renders) == 1, "Fault episode must have one matching installed render")
    render = renders[0]
    anchors = prompt_bindings(render, episode)
    bindings = report["promptBindings"]
    unobserved = report["unobserved"]
    require(not set(bindings).intersection(unobserved) and set(anchors) == set(bindings).union(unobserved),
            "Fault report omitted or duplicated a printed example")
    previous = render["received"]
    for label, anchor in anchors.items():
        if label not in bindings:
            continue
        binding = bindings[label]
        key = binding["toolRequestId"]
        raw = records[key]
        request = raw["request"]
        name = anchor["literal"].partition("(")[0]
        params = request.get("params", {})
        args = params["arguments"]
        require(all(binding.get(k) == v for k, v in anchor.items()) and previous < raw["sent"]
                and request["id"] == raw["response"]["id"] == binding["toolResponseId"] == key
                and request["method"] == "tools/call" and params == binding["params"] and params["name"] == name,
                f"Fault example is not tied to its original dispatch: {label}")
        previous = raw["received"]
        handles = binding.get("placeholderBindings", {})
        if label in ("variables", "mutation"):
            (arg,) = handles
            require(arg in ("ref", "variables_reference"), "Unexpected reference argument")
            origin = records[handles[arg]["requestId"]]
            scopes = data(tool_body(origin["response"]), state="stopped")
            require(origin["request"]["params"]["name"] == "get_scopes" and origin["received"] < raw["sent"]
                    and args[arg] == handles[arg]["value"] == locals_reference(scopes), "Detached Locals reference")
            props = [tool["inputSchema"]["properties"] for catalog in records.values()
                     if catalog["request"]["method"] == "tools/list" and catalog["received"] < raw["sent"]
                     for tool in catalog["response"]["result"]["tools"] if tool["name"] == name]
            require(len(props) == 1 and arg in props[0], "Issued reference name is missing from the installed schema")
            if label == "mutation":
                require(args == {arg: args[arg], "name": "suspect", "value": "new object()"}, "Mutation literal changed")
        elif label == "scopes":
            item = handles["frame_id"]
            origin = records[item["requestId"]]
            frames = data(tool_body(origin["response"]), state="stopped")["frames"]
            require(origin["request"]["params"]["name"] == "get_call_stack" and origin["received"] < raw["sent"]
                    and args == {"frame_id": item["value"]} and frames[0]["id"] == item["value"],
                    "Null scopes are detached from the original throw frame")
        elif label == "assignment":
            require(args == {"file": handles["file"], "line": handles["assignment_line"]}
                    and args["line"] == report["markers"]["NULL_ASSIGNMENT"], "Assignment literal moved")
        elif label == "launch":
            require(args["program"] == handles["program"] and args["build_project"] == handles["build_project"]
                    and args["stop_at_entry"] is True and args["pre_build"] is False, "Crash launch left the owned setup")
        else:
            expected = {"restart": {"rebuild": False}, "rebuild": {"rebuild": True}, "dispose-breakpoint": {"function_name": "Dispose"},
                        "idle-filter": {"filters": ["all"]}, "active-filter-setup": {"filters": ["all"]},
                        "tail": {"lines": 50}}.get(label, {})
            require(args == expected, f"Unexpected parameters for fault example {label}")
    if episode == "crash" and "idle-filter" in bindings:
        requests = (row for row in records.values() if row["request"]["method"] == "tools/call")
        require(min(requests, key=lambda row: row["sent"])["request"]["id"] == bindings["idle-filter"]["toolRequestId"],
                "Crash pre-launch filter was not the first tool call")
    if "mutation" in bindings:
        refusals = [gap["reply"] for gap in report["gaps"] if gap["kind"] == "reference-mutation-refused"]
        if refusals:
            reply = tool_body(records[bindings["mutation"]["toolRequestId"]]["response"])
            require(refusals == [reply] and is_refusal(reply) and "resume-fixed" not in bindings,
                    "Historical mutation refusal does not match the original reply")
    return len(bindings)


def repaired_null_source(raw):
    require(raw.count(NULL_ASSIGNMENT) == 1, "Expected one diagnosed assignment in the staged source")
    return raw.replace(NULL_ASSIGNMENT, NULL_REPAIR)


def is_refusal(body):
    return isinstance(body.get("error"), str) and bool(body["error"]) or "protocolError" in body


def marker_lines(source):
    markers = {}
    for number, line in enumerate(source.read_text(encoding="utf-8-sig").splitlines(), 1):
        tag = re.search(r"// ((?:NULL|DISPOSE|FATAL|CANCELLATION)_[A-Z_]+)$", line.rstrip())
        if tag:
            require(tag[1] not in markers, f"Repeated fixture marker: {tag[1]}")
            markers[tag[1]] = number
    return markers


def journal_rows(path, nonce, owner, *, closed):
    rows = []
    for ordinal, line in enumerate(path.read_bytes().splitlines(keepends=True), 1):
        if not line.endswith(b"\n"):
            require(not closed, "Incomplete final fault journal row")
            break
        row = json.loads(line)
        birth = row.get("birthUnixTicks")
        require(row.get("nonce") == nonce and type(row.get("sequence")) is int and row["sequence"] == ordinal
                and type(row.get("pid")) is int and row["pid"] == owner["pid"] and type(birth) is int
                and abs(birth / 10_000_000 - owner["createTime"]) < 1
                and path.name == f"{nonce}.{owner['pid']}.{birth}.jsonl" and isinstance(row.get("phase"), str),
                "Fault journal row does not belong to the pinned fixture birth")
        rows.append(row)
    return rows


def require_output(body, nonce, rows):
    output = data(body)["output"]
    require(isinstance(output, str), "Missing actual debugger output")
    prefix = f"NCD043:{nonce}:"
    wanted = [f"{prefix}{row['pid']}:{row['birthUnixTicks']}:{row['phase']}" for row in rows]
    actual = [line for line in output.splitlines() if line.startswith(prefix)]
    require(actual == wanted, "MCP output does not match the independently journaled fixture lifetime")


class Episode:
    def __init__(self, wire, workspace, source, program, project, family, episode):
        self.wire, self.family, self.episode = wire, family, episode
        self.workspace, self.source, self.program, self.project = map(Path, (workspace, source, program, project))
        self.nonce = uuid4().hex
        self.markers = marker_lines(self.source)
        self.owners = {}
        self.bound = {}
        self.anchors = {}
        self.ref_args = {}
        self.poll_ids = count(1)
        self.report = {"episode": episode, "nonce": self.nonce, "markers": self.markers,
                       "calls": {}, "promptBindings": self.bound, "lifetimes": self.owners,
                       "checkpoints": {}, "journals": {}, "gaps": [], "unobserved": []}

    def hashes(self):
        return {name: sha256(path) for name, path in (("source", self.source), ("project", self.project),
                ("assembly", self.program), ("pdb", self.program.with_suffix(".pdb")))}

    async def render(self):
        params = prompt_params(self.episode)
        start = len(self.wire.frames)
        key = await self.wire.begin("prompts/get", params)
        response = await self.wire.response(key)
        self.anchors = prompt_bindings({"request": json.loads(self.wire.frames[start]["text"]),
                                        "response": response}, self.episode)
        if self.episode == "null":
            require("rebuild" in self.anchors, "The frozen null example is archive-only")
        if self.episode == "dispose":
            return
        catalog, _, _ = await self.wire.catalog("tools/list", "tools", "name")
        tool = "get_variables"
        schema = catalog[tool]["inputSchema"]["properties"]
        printed = "ref" if "(ref=" in self.anchors["variables"]["literal"] else "variables_reference"
        issued = printed if printed in schema else "variables_reference"
        require(issued in schema, f"Installed schema has no usable reference argument for {tool}")
        self.ref_args[tool] = issued

    async def call(self, label, name, /, *, credit=None, handles=None, **args):
        anchor = self.anchors[credit] if credit is not None else None
        if anchor is not None:
            require(credit not in self.bound and anchor["literal"].partition("(")[0] == name,
                    f"Wrong example attribution: {credit}")
        self.family.sample(self.program)
        key = await self.wire.request_tool(label, name, **args)
        self.report["calls"][label] = key
        if anchor is not None:
            record = {**anchor, "toolRequestId": key, "params": {"name": name, "arguments": args}}
            if handles:
                record["placeholderBindings"] = handles
            if "(ref=" in anchor["literal"] and self.ref_args.get(name) == "variables_reference":
                record["argumentCorrection"] = {"released": "ref", "issued": "variables_reference"}
            self.bound[credit] = record
        try:
            reply = await self.wire.take(key)
            if credit is not None:
                self.bound[credit]["toolResponseId"] = key
            return reply
        finally:
            self.family.sample(self.program)

    def journal_paths(self, owner):
        files = []
        for path in self.workspace.glob(f"{self.nonce}.{owner['pid']}.*.jsonl"):
            ticks = path.name.split(".")[-2]
            if ticks.isascii() and ticks.isdecimal() and abs(int(ticks) / 10_000_000 - owner["createTime"]) < 1:
                files.append(path)
        return files

    def rows(self, lifetime, expected, *, closed=False):
        owner = self.owners[lifetime]
        files = self.journal_paths(owner)
        require(len(files) == 1, f"Missing or ambiguous original journal for {lifetime}")
        rows = journal_rows(files[0], self.nonce, owner, closed=closed)
        actual = tuple(row["phase"] for row in rows)
        self.report["journals"][lifetime] = {"file": files[0].name, "rows": rows}
        require(actual == expected, f"{lifetime} fixture journal was {actual}, expected {expected}")
        for row in rows:
            actual = row["value"]
            wanted = {"token-initial": False, "cancelled-by-fixture": True, "cancellation-caught": True}.get(row["phase"])
            require(actual is wanted, f"Wrong independent Boolean witness at {row['phase']}")
        return rows

    async def state(self):
        label = f"state-{next(self.poll_ids)}"
        return label, await self.call(label, "get_debug_state")

    async def enter(self, lifetime, credit=None, *, mode=None):
        launched_at = time.time()
        if lifetime == "original":
            env = {"NCD043_FAULT_DIR": str(self.workspace), "NCD043_FAULT_NONCE": self.nonce,
                   "NCD043_FAULT_MODE": mode if mode is not None else self.episode}
            reply = await self.call("launch", "start_debug", credit=credit, program=str(self.program),
                                    build_project=str(self.project), cwd=str(self.source.parent),
                                    build_configuration="Debug", pre_build=False, stop_at_entry=True, env=env,
                                    handles={"program": str(self.program), "build_project": str(self.project)} if credit else None)
        else:
            label = "rebuild" if lifetime == "rebuilt" else "restart"
            reply = await self.call(label, "restart_debug", credit=label, rebuild=lifetime == "rebuilt")
        if lifetime == "replacement" and is_refusal(reply):
            self.report["gaps"].append({"kind": "false-restart-refused", "reply": reply})
            return None
        require(data(reply)["success"] is True, f"{lifetime} launch was not acknowledged")
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            label, state = await self.state()
            if state.get("state") == "stopped":
                pid, thread, stamp = stop(state, "entry")
                peer = self.family.process(self.wire.process.pid)
                owner = active.bind_identity(data(state), peer, {"program": str(self.program)}, launched_at)
                require(owner["error"] is None and self.family.entry_identity(pid, owner["createTime"]),
                        f"{lifetime} entry was not a live owned fixture: {owner}")
                self.owners[lifetime] = owner
                require(not self.journal_paths(owner), "Fixture passed entry before debugger proved its stop")
                self.report["checkpoints"][f"{lifetime}-entry"] = {"stateRequestId": self.report["calls"][label],
                    "threadId": thread, "lastStopAt": stamp, "lifetime": lifetime}
                return pid, thread, stamp
            require(state.get("state") == "running", f"Unexpected {lifetime} entry state: {state}")
            await asyncio.sleep(.075)
        raise TimeoutError(f"No {lifetime} entry stop")

    async def movement_stop(self, label, motion, lifetime, last, reason):
        state_label, state = await self.state()
        owner = self.owners[lifetime]
        current = stop(state, reason, owner["pid"])
        require(self.family.process(current[0]).create_time() == owner["createTime"]
                and current[:2] == last[:2] and current[2] > last[2] and motion.get("state") == "stopped"
                and motion.get("reason") == reason and motion.get("thread_id") == current[1]
                and motion.get("timed_out") is False, f"{label} did not reach a fresh owned {reason} stop")
        self.report["checkpoints"][label] = {"stateRequestId": self.report["calls"][state_label],
            "movementRequestId": self.report["calls"][label], "threadId": current[1],
            "lastStopAt": current[2], "lifetime": lifetime}
        return current

    async def stack(self, label, checkpoint):
        response = await self.call(label, "get_call_stack")
        self.report["checkpoints"][checkpoint]["stackRequestId"] = self.report["calls"][label]
        return data(response, state="stopped")["frames"]

    def at(self, frame, method, *markers):
        location = frame.get("source")
        if isinstance(location, dict):
            location = location.get("path")
        name = str(frame.get("name", "")).partition("(")[0].replace("+", ".")
        return same_source(location, str(self.source)) and name == f"{FIXTURE}.Program.{method}" and frame.get("line") in markers

    async def variables(self, label, stack_label, frame, *, credited=False):
        scopes_label = f"{label}-scopes"
        require(type(frame.get("id")) is int and frame["id"] >= 0, "Missing fresh stopped frame ID")
        manual = credited and self.episode == "null"
        scopes = data(await self.call(scopes_label, "get_scopes", credit="scopes" if manual else None,
                      handles={"frame_id": {"requestId": self.report["calls"][stack_label], "value": frame["id"]}} if manual else None,
                      frame_id=frame["id"]), state="stopped")
        ref = locals_reference(scopes)
        arg = self.ref_args["get_variables"]
        values = await self.call(label, "get_variables", credit="variables" if credited else None,
            handles={arg: {"requestId": self.report["calls"][scopes_label], "value": ref}} if credited else None,
            **{arg: ref})
        return ref, data(values, state="stopped")

    @staticmethod
    def value(variables, name):
        found = [row["value"] for row in variables if row.get("name") == name]
        require(len(found) == 1 and isinstance(found[0], str), f"No unique local named {name}")
        return found[0]

    async def exception(self, checkpoint, motion, lifetime, last, *, credited=False):
        current = await self.movement_stop(checkpoint, motion, lifetime, last, "exception")
        stack_label = f"{checkpoint}-stack"
        frames = await self.stack(stack_label, checkpoint)
        profile = data(await self.call(f"{checkpoint}-context", "get_exception_context", credit="context" if credited else None), state="stopped")
        expected_type, marker, method, message = {
            "null": ("NullReferenceException", "NULL_THROW", "Dereference", None),
            "dispose": ("ObjectDisposedException", "DISPOSE_THROW", "OwnedResource.Use", None),
            "crash": ("InvalidOperationException", "FATAL_THROW", "Crash", "NCD043_FATAL_THROW"),
            "cancellation": ("OperationCanceledException", "CANCELLATION_THROW", "ThrowCancellation", None),
        }[self.episode]
        details = profile["exception"]["details"]
        require(details.get("fullTypeName") == f"System.{expected_type}" and profile["threadId"] == current[1]
                and (message is None or message in details.get("message", "")), f"Wrong {self.episode} exception")
        index = next((i for i, frame in enumerate(frames) if self.at(frame, method, self.markers[marker])), -1)
        require(index >= 0 and (self.episode == "cancellation" or index == 0)
                and len(profile["frames"]) > index
                and frame_coordinates(profile["frames"][index]) == frame_coordinates(frames[index]),
                "Exception context and fresh stack do not identify the same fixture throw")
        frame = frames[index]
        caller = {"dispose": ("UseAfterDispose", "DISPOSE_USE_CALLER"),
                  "cancellation": ("CancelAndCatch", "CANCELLATION_CALLER")}.get(self.episode)
        if caller is not None:
            method, tag = caller
            require(len(frames) > index + 1 and len(profile["frames"]) > index + 1
                    and self.at(frames[index + 1], method, self.markers[tag])
                    and frame_coordinates(profile["frames"][index + 1]) == frame_coordinates(frames[index + 1]),
                    "Exception context did not contain the original fixture caller")
            if self.episode == "cancellation":
                frame = frames[index + 1]
        self.report["checkpoints"][checkpoint].update(contextRequestId=self.report["calls"][f"{checkpoint}-context"],
                                                      frameId=frame["id"])
        return current, stack_label, frame

    async def output(self, label, rows, *, credit=None):
        require_output(await self.call(label, "get_output_tail", credit=credit, lines=50), self.nonce, rows)

    async def natural_exit(self, reply, last_label, last_stop, *, fatal=False):
        if fatal:
            for repeat in range(1, 4):
                if reply.get("state") != "stopped":
                    break
                last_stop, _, _ = await self.exception(last_label, reply, "original", last_stop)
                self.rows("original", PREFIX["crash"])
                last_label = f"resume-terminal-{repeat}"
                reply = await self.call(last_label, "continue_execution")
        require(reply.get("state") == "terminated" and reply.get("timed_out") is False,
                f"No debugger-observed natural termination: {reply}")
        lifetime = "rebuilt" if self.episode == "null" else "original"
        owner = self.owners[lifetime]
        exit_record = await observe_exit(owner)
        require_exit(exit_record, owner, "Natural termination did not retire the original fixture birth")
        code = reply.get("exit_code")
        code_request_id = self.report["calls"][last_label]
        deadline = time.monotonic() + 2
        while code is None and time.monotonic() < deadline:
            label, state = await self.state()
            observed = data(state)
            require(state.get("state") == "terminated" and active.candidate_pid(observed) in (None, owner["pid"]),
                    "Exit-code read left the terminating fixture session")
            code = observed.get("exitCode")
            code_request_id = self.report["calls"][label]
            if code is None:
                await asyncio.sleep(.075)
        require(type(code) is int and (code != 0 if fatal else code == 0),
                f"Missing or wrong actual fixture exit code: {code}")
        self.report["naturalExit"] = {**exit_record, "lifetime": lifetime, "code": code,
            "requestId": self.report["calls"][last_label], "exitCodeRequestId": code_request_id}
        self.rows(lifetime, PREFIX["crash"] if fatal else NORMAL[self.episode], closed=True)

    async def replacement(self):
        rows = self.report["journals"]["original"]["rows"]
        current = await self.enter("replacement")
        if current is None:
            return None
        original = self.owners["original"]
        retired = await observe_exit(original)
        require_exit(retired, original, "False restart did not retire the original fixture birth")
        require(self.owners["replacement"] != original and self.hashes() == self.report["staging"],
                "False restart reused the original lifetime or changed staged artifact bytes")
        self.report["retiredOriginal"] = retired
        require(self.rows("original", PREFIX[self.episode], closed=True) == rows,
                "Original fixture advanced after its recorded throw")
        return current

    async def null_restart(self):
        point = await self.call("assignment", "add_breakpoint", credit="assignment", file=str(self.source),
            line=self.markers["NULL_ASSIGNMENT"], handles={"file": str(self.source),
                                                        "assignment_line": self.markers["NULL_ASSIGNMENT"]})
        require(data(point).get("line") == self.markers["NULL_ASSIGNMENT"], "Assignment breakpoint moved")
        current = await self.replacement()
        if current is None:
            return
        move = await self.call("reach-assignment", "continue_execution")
        current = await self.movement_stop("reach-assignment", move, "replacement", current, "breakpoint")
        frames = await self.stack("assignment-stack", "reach-assignment")
        require(self.at(frames[0], "Dereference", self.markers["NULL_ASSIGNMENT"]), "Restart missed the assignment")
        self.rows("replacement", ("null-ready",))
        move = await self.call("past-assignment", "step_over")
        current = await self.movement_stop("past-assignment", move, "replacement", current, "step")
        frames = await self.stack("pre-dereference-stack", "past-assignment")
        require(self.at(frames[0], "Dereference", self.markers["NULL_BEFORE_USE"]), "Step did not execute only the assignment")
        _, before = await self.variables("pre-dereference", "pre-dereference-stack", frames[0])
        require(self.value(before, "suspect") == "null", "Fresh assignment did not yield null")
        await self.output("replacement-ready-output", self.rows("replacement", ("null-ready",)))
        removed = data(await self.call("clear-assignment", "clear_breakpoints", file=str(self.source)))
        require(removed.get("removed") == 1, "The diagnostic assignment breakpoint was not removed")
        rows = self.rows("replacement", ("null-ready",))
        require(self.hashes() == self.report["staging"], "Diagnosis changed the staged inputs")
        self.source.write_bytes(repaired_null_source(self.source.read_bytes()))
        label, live = await self.state()
        require(stop(live, "step", current[0]) == current, "The diagnostic lifetime moved before the rebuild")
        repair = self.report["repair"] = {"beforeRestart": self.hashes(),
                                          "heldStateRequestId": self.report["calls"][label]}

        rebuilt = await self.enter("rebuilt")
        previous = self.owners["replacement"]
        retired = await observe_exit(previous)
        require_exit(retired, previous, "Rebuild did not retire the diagnostic lifetime")
        repair["retiredDiagnostic"] = retired
        identities = {(owner["pid"], owner["createTime"]) for owner in self.owners.values()}
        require(len(identities) == 3 and self.rows("replacement", ("null-ready",), closed=True) == rows,
                "The rebuild reused an earlier lifetime or the diagnostic fixture advanced")
        diagnostics = await self.call("rebuild-diagnostics", "get_build_diagnostics")
        _build_data(diagnostics, self.project, success=True)
        repair["rebuilt"] = self.hashes()
        require(repair["rebuilt"]["assembly"] != self.report["staging"]["assembly"],
                "The rebuilt lifetime did not use a different DLL")
        resumed = await self.call("resume-fixed", "continue_execution", credit="resume-fixed")
        await self.natural_exit(resumed, "resume-fixed", rebuilt)
        await self.output("rebuilt-output", self.report["journals"]["rebuilt"]["rows"])

    async def dispose_restart(self):
        reply = await self.call("dispose-breakpoint", "add_function_breakpoint", credit="dispose-breakpoint",
                                function_name="Dispose")
        if is_refusal(reply):
            self.report["gaps"].append({"kind": "bare-dispose-refused", "reply": reply})
            self.report["unobserved"].append("restart")
            return
        require(data(reply).get("function") == "Dispose", "Function tool did not acknowledge the exact printed name")
        current = await self.replacement()
        if current is None:
            return
        move = await self.call("reach-dispose", "continue_execution")
        if move.get("state") != "stopped" or move.get("reason") != "breakpoint":
            self.report["gaps"].append({"kind": "bare-dispose-did-not-stop", "reply": move})
            return
        await self.movement_stop("reach-dispose", move, "replacement", current, "breakpoint")
        frames = await self.stack("dispose-stack", "reach-dispose")
        entry = self.markers["DISPOSE_DEFINITION"]
        if (len(frames) < 2 or not self.at(frames[0], "OwnedResource.Dispose", entry, entry + 1, self.markers["DISPOSE_BODY"])
                or not self.at(frames[1], "UseAfterDispose", self.markers["DISPOSE_CALLER"])):
            self.report["gaps"].append({"kind": "bare-dispose-stopped-outside-owned-call", "frames": frames})
            return
        rows = self.rows("replacement", ("dispose-ready", "before-dispose"))
        await self.output("replacement-dispose-output", rows)

    async def run(self):
        self.report["staging"] = self.hashes()
        await self.render()
        if "idle-filter" in self.anchors:
            reply = await self.call("idle-filter", "configure_exceptions", credit="idle-filter", filters=["all"])
            _, idle = await self.state()
            require(idle.get("state") == "idle" and active.candidate_pid(data(idle)) is None
                    and not self.family.current_targets(), "Printed pre-launch crash filter was not tried while idle")
            reason = str(reply.get("error", "")).lower()
            if "no active debug session" in reason or "dap client not running" in reason:
                self.report["gaps"].append({"kind": "idle-crash-filter-refused", "reply": reply})
            else:
                self.report["gaps"].append({"kind": "idle-crash-filter-outcome-changed", "reply": reply})
        if self.episode == "crash":
            self.report["unobserved"].append("no-exception-output")
        entry = await self.enter("original", "launch" if "launch" in self.anchors else None)
        configured = data(await self.call("active-filter-setup", "configure_exceptions", filters=["all"],
                                          credit="active-filter-setup" if "active-filter-setup" in self.anchors else None),
                          state="stopped")
        require(configured.get("configured") is True and configured.get("filters") == ["all"],
                "Installed adapter did not acknowledge live all-exception setup")
        move = await self.call("reach-throw", "continue_execution",
                               credit="reach-throw" if "reach-throw" in self.anchors else None)
        current, stack, frame = await self.exception("reach-throw", move, "original", entry, credited=True)
        rows = self.rows("original", PREFIX[self.episode])
        if self.episode == "null":
            _, values = await self.variables("throw-locals", stack, frame, credited=True)
            require(self.value(values, "suspect") == "null", "Original dereference did not inspect null")
            await self.output("original-throw-output", rows)
            await self.null_restart()
        elif self.episode == "dispose":
            await self.dispose_restart()
        elif self.episode == "crash":
            _, values = await self.variables("fatal-locals", stack, frame, credited=True)
            require(self.value(values, "crashCause") == '"NCD043_FATAL_THROW"', "Wrong fatal local")
            await self.output("fatal-tail", rows, credit="tail")
            resumed = await self.call("resume-fatal", "continue_execution")
            await self.natural_exit(resumed, "resume-fatal", current, fatal=True)
        else:
            _, values = await self.variables("cancellation-caller-locals", stack, frame, credited=True)
            require(self.value(values, "cancellationRequested").lower() == "true", "Wrong caller Boolean at cancellation")
            resumed = await self.call("resume-cancellation", "continue_execution")
            await self.natural_exit(resumed, "resume-cancellation", current)

    async def retire(self):
        async with self.family.monitor_shutdown():
            reply = await self.call("retire", "stop_debug")
        require(data(reply, state="idle")["success"] is True, "Fixture session did not retire")
        exits = {key: await observe_exit(owner) for key, owner in self.owners.items()}
        for key, record in exits.items():
            require_exit(record, self.owners[key], f"{key} fixture remained live after debugger retirement")
        self.report["retirement"] = {"requestId": self.report["calls"]["retire"], "exits": exits}


EXIT_OUTPUT_CASE = "exit-output"
EXIT_OUTPUT_CODE = 23
EXIT_OUTPUT_PHASES = ("exit-output-ready", "exit-with-diagnostic")


async def exercise_exit_output(wire, workspace, source, program, project, family):
    probe = Episode(wire, workspace, source, program, project, family, "crash")
    await probe.render()
    try:
        await probe.enter("original", mode=EXIT_OUTPUT_CASE)
        configured = data(await probe.call("active-filter-setup", "configure_exceptions", filters=["all"]),
                          state="stopped")
        require(configured.get("configured") is True and configured.get("filters") == ["all"],
                "All-exception filter was not active before the fixture returned")
        motion = await probe.call("resume-to-exit", "continue_execution")
        require_exit_output_motion(motion)
        owner = probe.owners["original"]
        exited = await observe_exit(owner)
        require_exit(exited, owner, "Original non-exception exit is unconfirmed")
        rows = probe.rows("original", EXIT_OUTPUT_PHASES, closed=True)
        result = await probe.call("exit-output", "get_output", credit="no-exception-output")
        require_exit_output_text(result, probe.nonce, rows)
        probe.report["naturalExit"] = exited
        probe.report["unobserved"] = [label for label in probe.anchors if label not in probe.bound]
    finally:
        if not wire.outstanding and "launch" in probe.report["calls"]:
            await probe.retire()
    return probe.report


def require_exit_output_motion(reply, *, released=True):
    require(not is_refusal(reply) and reply.get("state") in (
                ("terminated", "running") if released else ("terminated",))
            and reply.get("reason") is None and reply.get("thread_id") is None
            and reply.get("timed_out") is False and type(reply.get("exit_code")) is int
            and reply["exit_code"] == EXIT_OUTPUT_CODE,
            "The continue reply does not report the fixture exit without an exception stop")


def require_exit_output_text(body, nonce, rows):
    output = data(body)["output"]
    require(isinstance(output, str), "The fixture exit returned no output text")
    prefix = f"NCD043:{nonce}:"
    expected = sorted(f"{prefix}{row['pid']}:{row['birthUnixTicks']}:{row['phase']}" for row in rows)
    actual = sorted(line for line in output.splitlines() if line.startswith(prefix))
    require(actual == expected, "The exit output does not match the original fixture journal")


async def exercise(wire, workspace, source, program, project, family, episode) -> dict:
    """One fresh staged project and initialized connection; caller owns EOF, raw frame/journal capture and census."""
    require(episode in EPISODES, f"Unknown fault episode: {episode}")
    probe = Episode(wire, workspace, source, program, project, family, episode)

    async def sample():
        while True:
            family.sample(probe.program)
            await asyncio.sleep(.05)

    sampler = asyncio.create_task(sample())
    try:
        try:
            await probe.run()
        except (KeyError, OSError, TimeoutError, TypeError, ValueError, IndexError, psutil.Error) as error:
            probe.report["failure"] = f"{type(error).__name__}: {error}"
        try:
            if not wire.outstanding and "launch" in probe.report["calls"]:
                await probe.retire()
            elif wire.outstanding:
                probe.report["cleanupFailure"] = "Outstanding requests; caller must drain the original wire"
        except (KeyError, OSError, TimeoutError, TypeError, ValueError, psutil.Error) as error:
            probe.report["cleanupFailure"] = f"{type(error).__name__}: {error}"
        if "staging" in probe.report:
            try:
                probe.report["finalStaging"] = probe.hashes()
                expected = probe.report.get("repair", {}).get("rebuilt", probe.report["staging"])
                if probe.report["finalStaging"] != expected:
                    probe.report["stagingFailure"] = "Staged fault fixture changed outside its recorded rebuild"
            except OSError as error:
                probe.report["stagingFailure"] = str(error)
        bound_or_unobserved = set(probe.bound) | set(probe.report["unobserved"])
        probe.report["unobserved"].extend(label for label in probe.anchors if label not in bound_or_unobserved)
        return probe.report
    finally:
        sampler.cancel()
        await asyncio.gather(sampler, return_exceptions=True)
