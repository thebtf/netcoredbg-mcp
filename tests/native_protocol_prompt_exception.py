"""Observe the rendered Exception Investigation Protocol on an owned throw and restart per peer."""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from uuid import uuid4

from . import native_protocol_active as active
from . import native_protocol_prompt_examples as prompt_examples
from .installed_reference_consumer import PROTOCOL, require
from .native_inspection_oracle import (PHASES, frame_coordinates, marker_lines, matches_execution_location,
                                       matches_source_window, read_journal, require_exception_info, require_exception_profile)
from .native_inspection_runner import FIXTURE, data, top_fixture_frame
from .native_protocol_content import NOTICE, encoded
from .native_replacement_verify import target_path

JOURNEY = "prompt-exception-console"
PROMPT = {"name": "debug-exception"}
TITLE = "## Exception Investigation Protocol"
EPISODE = "caught-1"
THROW = f"throw-{EPISODE}"
VARIABLE_CALL = "get_variables(variables_reference=...)"
RELEASED_VARIABLE_CALL = "get_variables(ref=...)"
MISTAKES = {"name": "debug-mistakes"}
FRESH_VARIABLE_CALL = 'get_variables(variables_reference=new_scopes["data"][0]["variablesReference"])'
RELEASED_FRESH_VARIABLE_CALL = "get_variables(ref=new_scopes[0].ref)"
MISTAKE_SECTIONS = {
    "## 2. Polling for state": ("continue_execution()   # BLOCKS until stopped. One call. Done.",),
    "## 3. Using stale variable references": (
        "continue_execution()",
        "new_scopes = get_scopes(frame_id=...)   # fresh refs",
        FRESH_VARIABLE_CALL + "    # valid",
    ),
    '## 4. Telling user to "check the console"': (
        "output = get_output_tail(lines=30)",
        "\"The app logged: 'Connection timeout after 30s to database server'\"",
    ),
    "## 5. Leaving the app frozen at breakpoint": (
        "get_call_stack()", VARIABLE_CALL, "continue_execution()  # resume THEN think about findings",
    ),
    "## 6. Guessing instead of inspecting": (
        VARIABLE_CALL,
        '"The variable `customer` IS null. The `LoadCustomer()` returned null',
        'because the query found 0 results for ID=42."',
    ),
    "## 8. Ignoring build warnings": (
        "get_build_diagnostics()",
        "# CS8602: Possible null reference. Line 42 in Service.cs",
        "# THAT'S why — nullable dereference the compiler warned about!",
    ),
    "## 9. Not reading source context from execution response": (
        "continue_execution()",
        "# Response: stopped at Service.cs:42, source_context shows 5 lines around it",
        "# Already have the context — no need to read the file",
    ),
}
SECTIONS = (
    ("### Quick Path: One Call (preferred)", (("context", r"get_exception_context\(\)"),)),
    ("### Step 1: Get Exception Details", (("info", r"get_exception_info\(\)"),)),
    ("### Step 2: Get Stack Trace", (("stack", r"get_call_stack\(\)"),)),
    ("### Step 3: Inspect Local State", (("scopes", r"get_scopes\((?P<reference>frame_id)=<from step 2>\)"),
                                         ("variables", r"get_variables\((?P<reference>variables_reference)=<from scopes>\)"))),
    ("### Step 4: Check Recent Output", (("tail", r"get_output_tail\((?P<key>lines)=(?P<value>30)\)"),)),
    ("### If No Exception Was Caught", (
        ("configure", r'configure_exceptions\((?P<key>filters)=(?P<value>\["all"\])\)'),
        ("restart", r"restart_debug\(\)"),
    )),
)


def prepare(checkout, directory):
    fixture = checkout / "tests" / "fixtures" / FIXTURE
    directory.mkdir()
    files = ("Program.cs", f"{FIXTURE}.csproj")
    for name in files:
        (directory / name).write_bytes((fixture / name).read_bytes())
    source = directory / files[0]
    markers = marker_lines(source)
    return {"sources": {name: active.sha256(directory / name) for name in files}, "source": str(source),
            "buildProject": str(directory / files[1]),
            "program": str(directory / "bin" / "Debug" / "net8.0" / f"{FIXTURE}.dll"),
            "setupLine": markers["B_AFTER_FILTERED"], "throwLine": markers["B_THROW"],
            "restartLine": markers["B_BEGIN"]}


def examples(exchange):
    request, response = exchange["request"], exchange["response"]
    require(request.get("method") == "prompts/get" and request.get("params") == PROMPT
            and type(request.get("id")) is int and type(response.get("id")) is int and response["id"] == request["id"],
            "wire does not contain the expected Exception prompt exchange")
    messages = prompt_examples.result(exchange).get("messages")
    if not isinstance(messages, list) or len(messages) != 3:
        raise ValueError("Exception prompt must render three messages")
    for message, role in zip(messages, ("user", "assistant", "user")):
        content = message.get("content") if isinstance(message, dict) else None
        require(isinstance(content, dict) and message.get("role") == role and content.get("type") == "text"
                and isinstance(content.get("text"), str), "invalid rendered Exception prompt conversation")
    lines = messages[2]["content"]["text"].splitlines()
    require(lines and lines[0] == TITLE and lines.count(TITLE) == 1, "not the rendered Exception Investigation Protocol")
    found = {}
    last = 0
    for heading, calls in SECTIONS:
        require(lines.count(heading) == 1 and lines.index(heading) > last,
                f"missing, repeated or moved Exception prompt section: {heading}")
        last = lines.index(heading)
        end = next((i for i in range(last + 1, len(lines)) if lines[i].startswith("#")), len(lines))
        fences = [i for i in range(last + 1, end) if lines[i] == "```"]
        require(len(fences) == 2 and fences[1] - fences[0] == len(calls) + 1,
                f"missing or altered Exception prompt example block: {heading}")
        for i, (label, pattern) in enumerate(calls, start=fences[0] + 1):
            match = re.fullmatch(pattern, lines[i])
            if match is None:
                raise ValueError(f"altered or moved Exception prompt example: {label}")
            groups = match.groupdict()
            literal = match[0]
            arguments = {groups["key"]: json.loads(groups["value"])} if "key" in groups else {}
            found[label] = {"promptRequestId": request["id"], "messageIndex": 2, "heading": heading,
                            "line": i + 1, "column": 1, "renderedLine": lines[i], "literal": literal,
                            "params": {"name": literal.partition("(")[0], "arguments": arguments}}
            if "reference" in groups:
                found[label]["referenceArgument"] = groups["reference"]
    return found


def console_text(exchange, params, header):
    request, response = exchange["request"], exchange["response"]
    name = params["name"]
    require(request.get("method") == "prompts/get" and request.get("params") == params
            and type(request.get("id")) is int and type(response.get("id")) is int and response["id"] == request["id"],
            f"wire does not contain the expected {name} prompt exchange")
    messages = prompt_examples.result(exchange).get("messages")
    if not isinstance(messages, list) or len(messages) != 1 or not isinstance(messages[0], dict):
        raise ValueError(f"{name} must render one user message")
    content = messages[0].get("content")
    require(messages[0].get("role") == "user" and isinstance(content, dict) and content.get("type") == "text"
            and isinstance(content.get("text"), str), f"invalid rendered {name} conversation")
    text = content["text"]
    lines = text.splitlines()
    start = NOTICE.count("\n") if text.startswith(NOTICE) else 0
    require("\n".join(lines[start:]).startswith(header + "\n"), f"not the expected console plan for {name}")
    return lines, start


def mistake_examples(exchange, *, released):
    lines, start = console_text(exchange, MISTAKES, "# Debugging Anti-Patterns")
    sections = {}
    for heading, expected in MISTAKE_SECTIONS.items():
        if released:
            expected = tuple(line.replace(VARIABLE_CALL, RELEASED_VARIABLE_CALL)
                             .replace(FRESH_VARIABLE_CALL, RELEASED_FRESH_VARIABLE_CALL) for line in expected)
        require(lines.count(heading) == 1 and lines.index(heading) >= start,
                f"missing, repeated or moved debug-mistakes section: {heading}")
        start = lines.index(heading) + 1
        end = next((i for i in range(start, len(lines)) if lines[i].startswith("## ")), len(lines))
        labels = [(i, lines[i]) for i in range(start, end) if lines[i] in ("WRONG:", "CORRECT:")]
        require([label for _, label in labels] == ["WRONG:", "CORRECT:"],
                f"missing or reordered WRONG/CORRECT blocks: {heading}")
        begin = labels[1][0] + 1
        fences = [i for i in range(start, end) if lines[i] == "```"]
        require(len(fences) == 4 and fences[2:] == [begin, begin + len(expected) + 1]
                and labels[0][0] < fences[0] < fences[1] < labels[1][0]
                and tuple(lines[begin + 1:fences[3]]) == expected,
                f"altered CORRECT block: {heading}")
        anchors = {}
        for index in range(begin + 1, fences[3]):
            match = re.fullmatch(r"(?:[a-z_]+ = )?(?P<literal>(?P<name>[a-z_]+)\(.*\))(?: +#.*)?", lines[index])
            if match is not None:
                anchors[match["name"]] = {
                    "promptRequestId": exchange["request"]["id"], "messageIndex": 0, "heading": heading,
                    "block": "CORRECT", "line": index + 1, "column": match.start("literal") + 1,
                    "renderedLine": lines[index], "literal": match["literal"],
                }
                if match["literal"] in (RELEASED_VARIABLE_CALL, RELEASED_FRESH_VARIABLE_CALL):
                    correction = {"released": "ref", "issued": "variables_reference"}
                    if match["literal"] == RELEASED_FRESH_VARIABLE_CALL:
                        correction.update(releasedSelector="new_scopes[0].ref",
                                          issuedSelector='new_scopes["data"][0]["variablesReference"]')
                    anchors[match["name"]]["argumentCorrection"] = correction
        sections[heading.split()[1].rstrip(".")] = anchors
    return sections


def console_examples(exchange, params, header, sections):
    name = params["name"]
    lines, start = console_text(exchange, params, header)
    found = {}
    for heading, literals in sections:
        require(lines.count(heading) == 1 and lines.index(heading) >= start,
                f"missing, repeated or moved {name} section: {heading}")
        start = lines.index(heading) + 1
        end = next((i for i in range(start, len(lines)) if lines[i].startswith(("## ", "### "))), len(lines))
        fences = [i for i in range(start, end) if lines[i] == "```"]
        require(len(fences) == 2, f"missing or altered {name} example block: {heading}")
        for literal in literals:
            pattern = re.escape(literal) + r"(?: +#.*)?"
            positions = [i for i in range(fences[0] + 1, fences[1]) if re.fullmatch(pattern, lines[i])]
            require(len(positions) == 1, f"missing, altered or repeated {name} example: {literal}")
            index = positions[0]
            found[literal.partition("(")[0]] = {
                "promptRequestId": exchange["request"]["id"], "messageIndex": 0, "heading": heading,
                "line": index + 1, "column": 1, "renderedLine": lines[index], "literal": literal,
            }
            if literal == RELEASED_VARIABLE_CALL:
                found["get_variables"]["argumentCorrection"] = {"released": "ref", "issued": "variables_reference"}
    return found


async def render_console_plans(call, source, *, released):
    symptom = "InvalidOperationException"
    variable_call = RELEASED_VARIABLE_CALL if released else VARIABLE_CALL
    investigate = {"name": "investigate", "arguments": {"symptom": symptom, "app_type": "console"}}
    scenario = {"name": "debug-scenario", "arguments": {"problem": symptom, "app_type": "console", "file_hint": source}}
    return {
        "investigate": console_examples(await call("prompts/get", investigate), investigate,
            f"# Investigation Plan: {symptom}\n\nApp type: console\n\n## {symptom} Investigation", (
                ("### Step 1: Quick context (one call)", ("get_exception_context()",)),
                ("### Step 2: Deeper investigation (if needed)", (variable_call,)),
            )),
        "debug-scenario": console_examples(await call("prompts/get", scenario), scenario,
            f"# Debug Plan: {symptom}\n\n**App type: Console** — breakpoints before or after launch.", (
                ("## Step 1: Start debug session", (
                    'start_debug(program="bin/Debug/<framework>/App.dll", build_project="App.csproj", pre_build=True)'
                    if released else 'start_debug(program="bin/Debug/<framework>/App.dll", build_project="App.csproj", pre_build=True, stop_at_entry=True)',
                )),
                ("## Step 2: Set breakpoints", (f'add_breakpoint(file="{source}", line=<suspected_line>)',)),
                ("## Step 3: Run to breakpoint", ("continue_execution()",)),
                ("## Step 4: Inspect state", ("get_call_stack()", "get_scopes(frame_id=...)", variable_call)),
                ("## Step 6: Clean up", ("stop_debug()",)),
            )),
    }


def stop(body, reason, pid=None):
    state = data(body, state="stopped")
    actual_pid = active.candidate_pid(state)
    thread = state.get("currentThreadId")
    timestamp = state.get("lastStopAt")
    require(state.get("state") == "stopped" and state.get("stopReason") == reason
            and actual_pid is not None and actual_pid > 0 and (pid is None or actual_pid == pid)
            and type(thread) is int and thread > 0 and type(timestamp) in (int, float) and timestamp > 0,
            f"missing owned {reason} stop")
    return actual_pid, thread, timestamp


def journal_rows(text, nonce, identity):
    return read_journal(text.encode("utf-8"), nonce=nonce, target=(identity["pid"], identity["createTime"]), closed=True)


def locals_reference(scopes):
    refs = [row.get("variablesReference") for row in scopes if row.get("name") == "Locals"]
    require(len(refs) == 1 and type(refs[0]) is int and refs[0] > 0,
            "manual scopes did not produce one live Locals reference")
    return refs[0]


async def exercise(call, bind_owner, witness, prepared, workspace, nonce, *, live=False, released=False, stale_example=False):
    source = Path(prepared["source"]) if live else target_path(prepared["source"])
    fixture_source = Path(__file__).parent / "fixtures" / FIXTURE / "Program.cs"
    source_lines = fixture_source.read_text(encoding="utf-8-sig").splitlines()
    rendered = examples(await call("prompts/get", PROMPT))
    recovery = {label: rendered.pop(label) for label in ("configure", "restart")}
    plans = await render_console_plans(call, str(source), released=released)
    mistake_render = await call("prompts/get", MISTAKES)
    mistakes = mistake_examples(mistake_render, released=released)
    requests = {}

    def bind_mistake(section, *request_ids):
        anchors = mistakes[str(section)]
        require(len(anchors) == len(request_ids), f"unbound debug-mistakes section {section}")
        for request_id, (name, anchor) in zip(request_ids, anchors.items()):
            params = requests[request_id]
            require(params["name"] == name, f"wrong tool for debug-mistakes section {section}")
            anchor.update(toolRequestId=request_id, params=params)

    async def tool(name, arguments, *, bind_console_plans=True, **extra):
        params = {"name": name, "arguments": arguments, **extra}
        exchange = await call("tools/call", params)
        reply = exchange["response"]
        value = active.payload(reply)
        active.refusal(value, name, reply)
        request_id = exchange["request"]["id"]
        requests[request_id] = exchange["request"]["params"]
        if bind_console_plans:
            for plan in plans.values():
                if (anchor := plan.get(name)) is not None and "toolRequestId" not in anchor:
                    anchor.update(toolRequestId=request_id, params=params)
        return request_id, value

    async def setup(name, **arguments):
        return (await tool(name, arguments))[1]

    async def example(label, reference=None):
        row = rendered[label]
        params = row["params"]
        if reference is not None:
            params["arguments"][row["referenceArgument"]] = reference
        row["toolRequestId"], value = await tool(**params)
        return data(value, state="stopped")

    async def entry_stop(*, restarted=False):
        for _ in range(active.SETTLE_ATTEMPTS):
            state = await setup("get_debug_state")
            if state.get("state") == "stopped":
                pid, thread, timestamp = stop(state, "entry")
                identity = bind_owner(state["data"], restarted=restarted)
                return pid, thread, timestamp, identity
            require(state.get("state") == "running", "fixture left the launch before its entry stop")
            if live:
                await asyncio.sleep(active.SETTLE_INTERVAL)
        raise ValueError("owned inspection fixture did not reach its entry stop")

    _, launched = await tool("start_debug", {
        "program": prepared["program"], "cwd": str(source.parent), "pre_build": True, "stop_at_entry": True,
        "build_project": prepared["buildProject"], "build_configuration": "Debug",
        "env": {"NCD038_ORACLE_DIR": workspace, "NCD038_ORACLE_NONCE": nonce},
    }, _meta={"progressToken": "owned-exception-start"})
    require(data(launched).get("success") is True, "inspection fixture launch was not acknowledged")
    # Launch acknowledgement can precede the adapter's entry stop. Read the build at the owned stop.
    pid, entry_thread, entry_at, identity = await entry_stop()
    build_id, build = await tool("get_build_diagnostics", {})
    diagnostics = data(build, state="stopped")
    require(diagnostics.get("success") is True and diagnostics.get("command") == "build"
            and prompt_examples.same_source(diagnostics.get("projectPath"), prepared["buildProject"])
            and diagnostics.get("configuration") == "Debug" and diagnostics.get("errorCount") == 0
            and type(diagnostics.get("warningCount")) is int and diagnostics["warningCount"] >= 0,
            "build diagnostics did not describe the owned fixture build")
    if diagnostics["warningCount"]:
        warnings = diagnostics.get("diagnostics")
        require(isinstance(warnings, list) and any(row.get("severity") == "warning" for row in warnings),
                "build diagnostics counted warnings without returning warning details")
    bind_mistake(8, build_id)
    require(stop(await setup("get_debug_state"), "entry", pid) == (pid, entry_thread, entry_at),
            "build diagnostics did not stay on the owned entry stop")
    require(not await witness("entry"), "fixture ran before the observed entry stop")

    await setup("add_breakpoint", file=str(source), line=prepared["setupLine"])
    checkpoint_id, checkpoint = await tool("continue_execution", {})
    require(checkpoint.get("state") == "stopped" and checkpoint.get("reason") == "breakpoint"
            and checkpoint.get("timed_out") is False
            and (checkpoint.get("location") or {}).get("line") == prepared["setupLine"]
            and prompt_examples.same_source((checkpoint.get("location") or {}).get("file"), str(source)),
            "did not reach the owned fixture checkpoint before enabling caught exceptions")
    bind_mistake(2, checkpoint_id)
    configured = data(await setup("configure_exceptions", filters=["all"]), state="stopped")
    require(configured.get("configured") is True and configured.get("filters") == ["all"],
            "adapter did not acknowledge breaking on caught exceptions")
    stack_id, checkpoint_stack = await tool("get_call_stack", {}, bind_console_plans=False)
    checkpoint_frame = top_fixture_frame(checkpoint_stack, lambda line: line == prepared["setupLine"],
                                         source, lambda name: isinstance(name, str) and name.startswith("NativeInspectApp.Program.WorkerB("))
    require(type(checkpoint_frame.get("id")) is int and checkpoint_frame["id"] >= 0
            and matches_execution_location(checkpoint, checkpoint_frame), "checkpoint stack did not match the actual breakpoint")
    require(matches_source_window(checkpoint["location"].get("source_context"), source_lines, checkpoint_frame["line"]),
            "continue reply did not carry the exact fixture source context")
    bind_mistake(9, checkpoint_id)
    scopes_id, checkpoint_scopes = await tool("get_scopes", {"frame_id": checkpoint_frame["id"]}, bind_console_plans=False)
    checkpoint_ref = locals_reference(data(checkpoint_scopes, state="stopped"))
    vars_id, checkpoint_vars = await tool("get_variables", {"variables_reference": checkpoint_ref}, bind_console_plans=False)
    require(any(row.get("name") == "oracle" and isinstance(row.get("value"), str) and row["value"] not in ("", "null")
                for row in data(checkpoint_vars, state="stopped")), "checkpoint locals did not show the fixture oracle")

    throw_id, thrown = await tool("continue_execution", {})
    _, thread, throw_at = stop(await setup("get_debug_state"), "exception", pid)
    require(thrown.get("reason") == "exception" and thrown.get("timed_out") is False
            and type(thrown.get("thread_id")) is int and thrown["thread_id"] == thread
            and checkpoint.get("thread_id") == thread and throw_at > entry_at,
            "continue did not reach a fresh owned exception stop on the checkpoint thread")
    stale = {}
    if stale_example:
        from .native_protocol_qualification_desktop import tool_refusal

        literal = f'get_variables({"ref" if released else "variables_reference"}=42)'
        lines = mistake_render["response"]["result"]["messages"][0]["content"]["text"].splitlines()
        begin = lines.index("## 3. Using stale variable references")
        end = lines.index("CORRECT:", begin)
        locations = [(i + 1, lines[i].index(literal) + 1) for i in range(begin, end) if literal in lines[i]]
        require(len(locations) == 2, "The stale example did not name the same handle twice")
        tried = await call("tools/call", {"name": "get_variables", "arguments": {"variables_reference": checkpoint_ref}})
        refusal = tool_refusal(tried["response"])
        require(released or refusal == "Call get_call_stack for the current stopped context first.",
                "The native runtime did not explicitly refuse the old handle at the fresh stop")
        stale = {"literal": literal, "promptRequestId": mistake_render["request"]["id"], "messageIndex": 0,
                 "current": {"line": locations[0][0], "column": locations[0][1], "toolRequestId": vars_id},
                 "stale": {"line": locations[1][0], "column": locations[1][1], "toolRequestId": tried["request"]["id"]},
                 "scopesRequestId": scopes_id, "refusal": refusal, "originalReply": tried["response"]}
    journal = await witness("exception")
    rows = journal_rows(journal, nonce, identity)
    expected = PHASES["inspection-b"][:PHASES["inspection-b"].index(THROW) + 1]
    require(tuple(phase for phase in rows if rows[phase]["thread"] == "inspection-b") == expected
            and set(rows) <= {*expected, "a-ready"}, "journal did not end at the exact outstanding caught throw")
    bind_mistake(5, stack_id, vars_id, throw_id)
    mistakes["5"]["get_variables"]["scopesRequestId"] = scopes_id

    context = await example("context")
    info = await example("info")
    stack = await example("stack")
    top = top_fixture_frame({"state": "stopped", "data": stack}, lambda line: type(line) is int and line == prepared["throwLine"],
                            source, lambda name: isinstance(name, str) and re.match(r"^NativeInspectApp\.Program\.Throw(?:\(|$)", name))
    require(type(top.get("id")) is int and top["id"] >= 0 and matches_execution_location(thrown, top),
            "manual stack did not resolve the actual exception movement location")
    require_exception_info(info, EPISODE, "always")
    require_exception_profile(context, thread, top, EPISODE, 10, True, True)
    require(context["exception"]["details"] == info["details"] and len(stack["frames"]) >= len(context["frames"])
            and all(frame_coordinates(a) == frame_coordinates(b) for a, b in zip(context["frames"], stack["frames"])),
            "quick context and manual reads disagree about the same throw")

    scopes = await example("scopes", top["id"])
    live_ref = locals_reference(scopes)
    require(scopes[0].get("variablesReference") == live_ref,
            "debug-mistakes fresh reference was not in the first scope")
    variables = await example("variables", live_ref)
    episodes = [row.get("value") for row in variables if row.get("name") == "episode"]
    require(episodes == [f'"{EPISODE}"'], "manual variables did not identify the actual throw episode")
    bind_mistake(3, throw_id, rendered["scopes"]["toolRequestId"], rendered["variables"]["toolRequestId"])
    mistakes["3"]["get_scopes"]["frameRequestId"] = rendered["stack"]["toolRequestId"]
    bind_mistake(6, rendered["variables"]["toolRequestId"])

    tail = await example("tail")
    total, returned, output = (tail.get(key) for key in ("total_lines", "returned_lines", "output"))
    limit = rendered["tail"]["params"]["arguments"]["lines"]
    require(isinstance(output, str) and type(total) is int and type(returned) is int
            and returned == min(total, limit) == len(output.splitlines()), "invalid rendered output-tail line accounting")
    phases = [line.removeprefix("NCD038:") for line in output.splitlines() if line.startswith("NCD038:")]
    worker_phases = tuple(phase for phase in phases if phase != "a-ready")
    require(bool(worker_phases) and worker_phases == expected[-len(worker_phases):]
            and all(phase in rows for phase in phases),
            "rendered tail did not show the journaled throw in order")
    bind_mistake(4, rendered["tail"]["toolRequestId"])

    require(stop(await setup("get_debug_state"), "exception", pid) == (pid, thread, throw_at),
            "the prompt's reads did not stay on the original throw")
    configure, restart = recovery["configure"], recovery["restart"]
    configure["toolRequestId"], value = await tool(**configure["params"])
    configured = data(value, state="stopped")
    require(configured.get("configured") is True and configured.get("filters") == configure["params"]["arguments"]["filters"],
            "the rendered recovery filter was not acknowledged")
    restart["toolRequestId"], value = await tool(**restart["params"])
    restarted = data(value)
    require(restarted.get("success") is True and prompt_examples.same_source(restarted.get("program"), prepared["program"]),
            "the rendered restart did not acknowledge the saved fixture launch")

    new_pid, _, new_entry_at, new_identity = await entry_stop(restarted=True)
    require(new_identity["createTime"] > identity["createTime"] and new_entry_at > throw_at,
            "restart did not produce an independent fresh entry stop")
    require(await witness("retired") == journal, "the retired fixture advanced past the original throw")
    require(not await witness("restartEntry"), "the restarted fixture ran before its fresh entry stop")

    async def startup_tail():
        request_id, value = await tool(**rendered["tail"]["params"])
        output = data(value, state="stopped").get("output")
        require(isinstance(output, str), "missing restarted fixture output")
        return request_id, [line.removeprefix("NCD038:") for line in output.splitlines() if line.startswith("NCD038:")]

    entry_tail_id, entry_phases = await startup_tail()
    require(not entry_phases, "retired fixture output remained at the fresh entry stop")
    await setup("add_breakpoint", file=str(source), line=prepared["restartLine"])
    fresh_id, fresh = await tool("continue_execution", {})
    _, fresh_thread, fresh_at = stop(await setup("get_debug_state"), "breakpoint", new_pid)
    location = fresh.get("location") or {}
    require(fresh.get("state") == "stopped" and fresh.get("reason") == "breakpoint" and fresh.get("timed_out") is False
            and fresh.get("thread_id") == fresh_thread and fresh_at > new_entry_at
            and location.get("line") == prepared["restartLine"] and prompt_examples.same_source(location.get("file"), str(source)),
            "restarted fixture did not reach its fresh startup breakpoint")
    fresh_journal = await witness("restartBreakpoint")
    fresh_rows = journal_rows(fresh_journal, nonce, new_identity)
    require("b-ready" in fresh_rows and set(fresh_rows) <= {"a-ready", "b-ready"},
            "restarted fixture did not write a fresh startup journal")
    for _ in range(active.SETTLE_ATTEMPTS):
        fresh_tail_id, fresh_phases = await startup_tail()
        require(len(set(fresh_phases)) == len(fresh_phases) and set(fresh_phases) <= fresh_rows.keys(),
                "restarted output did not match the fresh startup journal")
        if "b-ready" in fresh_phases:
            break
        if live:
            await asyncio.sleep(active.SETTLE_INTERVAL)
    else:
        raise ValueError("restarted fixture output did not reach the installed client")
    stop_id, final = await tool("stop_debug", {})
    require(final.get("state") == "idle", "stop_debug did not return the exception session to idle")
    cleaned_journal = await witness("cleanup")
    cleaned_rows = journal_rows(cleaned_journal, nonce, new_identity)
    require(set(cleaned_rows) <= {"a-ready", "b-ready"} and cleaned_journal.startswith(fresh_journal),
            "the restarted fixture advanced during cleanup")
    require(all("toolRequestId" in anchor for plan in plans.values() for anchor in plan.values()),
            "a rendered console plan example did not resolve to an observed tool call")
    return {"examples": rendered, "consolePlans": plans, "debugMistakes": mistakes, "buildWarningCount": diagnostics["warningCount"],
            "frame": top, "threadId": thread, "exception": info, "outputPhases": phases,
            "stopTime": throw_at, "stopRequestId": stop_id, "episode": EPISODE, **({"staleExample": stale} if stale_example else {}),
            "recovery": {"examples": recovery, "entryStopTime": new_entry_at, "breakpointStopTime": fresh_at,
                         "entryTailRequestId": entry_tail_id, "breakpointRequestId": fresh_id,
                         "tailRequestId": fresh_tail_id, "outputPhases": fresh_phases}}


async def observe_exit(identity):
    return {**await active.termination(identity), "createTime": identity["createTime"]}


def require_exit(exit_record, identity, message):
    require(isinstance(exit_record, dict) and exit_record.get("pid") == identity["pid"]
            and exit_record.get("createTime") == identity["createTime"]
            and exit_record.get("terminated") is True and exit_record.get("error") is None, message)


async def observe(wire, prepared, peer, sample_children, workspace, *, released, stale_example=False):
    nonce = uuid4().hex
    journal = Path(workspace) / f"{nonce}.jsonl"
    retired_journal = journal.with_suffix(".retired.jsonl")
    gate = Path(workspace) / f"{nonce}.b-begin.release"
    record = {"prepared": prepared, "launchTime": None, "identity": None, "cleanup": None, "error": None,
              "workspace": str(workspace), "nonce": nonce, "journal": {},
              "restartTime": None, "restartIdentity": None, "retirement": None}
    needs_stop = False

    async def call(method, params):
        nonlocal needs_stop
        name = params.get("name") if method == "tools/call" else None
        if name == "start_debug":
            record["launchTime"] = time.time()
            needs_stop = True
        elif name == "restart_debug":
            sample_children()
            record["restartTime"] = time.time()
        elif name == "stop_debug":
            sample_children()
            needs_stop = False
        exchange = await wire.call(method, params)
        if name == "start_debug" and Path(prepared["program"]).is_file():
            record["builtProgramSha256"] = active.sha256(Path(prepared["program"]))
        return exchange

    def bind(state, *, restarted):
        sample_children()
        launched = record["restartTime" if restarted else "launchTime"]
        identity = active.bind_identity(state, peer, prepared, launched)
        record["restartIdentity" if restarted else "identity"] = identity
        require(identity["error"] is None, f"cannot bind the owned inspection fixture: {identity['error']}")
        return identity

    async def witness(phase):
        path = journal
        if phase == "retired":
            record["retirement"] = await observe_exit(record["identity"])
            require_exit(record["retirement"], record["identity"], "original fixture survived restart")
            # The restarted fixture reuses the saved nonce and creates its journal exclusively.
            path = journal.rename(retired_journal)
        elif phase == "cleanup":
            record["cleanup"] = await observe_exit(record["restartIdentity"])
        text = path.read_bytes().decode("utf-8") if path.is_file() else ""
        record["journal"][phase] = text
        if phase == "entry" and not text:
            gate.touch(exist_ok=False)
        return text

    try:
        record["observed"] = await exercise(call, bind, witness, prepared, str(workspace), nonce, live=True, released=released,
                                            stale_example=stale_example)
    except Exception as error:
        record["error"] = f"{type(error).__name__}: {error}"
        if needs_stop:
            try:
                reply = (await call("tools/call", {"name": "stop_debug", "arguments": {}}))["response"]
                active.refusal(active.payload(reply), "cleanup stop_debug", reply)
            except Exception as cleanup_error:
                record["cleanupStopError"] = f"{type(cleanup_error).__name__}: {cleanup_error}"
    finally:
        if record["identity"] is not None and record["retirement"] is None:
            record["retirement"] = await observe_exit(record["identity"])
        if record["restartIdentity"] is not None and record["cleanup"] is None:
            record["cleanup"] = await observe_exit(record["restartIdentity"])
    return record


async def verify(side, prepared, workspace, *, released=False, stale_example=False):
    record = side["promptException"]
    require(record["error"] is None, f"exception prompt stopped: {record['error']}")
    require(record["prepared"] == prepared and record["workspace"] == str(workspace)
            and isinstance(record["nonce"], str) and re.fullmatch(r"[0-9a-f]{32}", record["nonce"]) is not None, "exception fixture identity changed")
    eof = side["eof"]
    require(eof["natural"] is True and eof["forced"] is False and type(eof["exit_code"]) is int
            and eof["exit_code"] == 0 and type(eof["remaining_observed_processes"]) is int
            and eof["remaining_observed_processes"] == 0 and eof["stdout_residue"] == "",
            "exception prompt peer did not close at clean EOF")
    exchanges = iter(prompt_examples.ordered_exchanges(side["frames"]))
    init = next(exchanges, None)
    require(init is not None and init["request"].get("method") == "initialize"
            and init["request"]["params"].get("protocolVersion") == prompt_examples.result(init).get("protocolVersion") == PROTOCOL,
            "exception prompt did not negotiate the installed protocol")

    async def call(method, params):
        exchange = next(exchanges, None)
        require(exchange is not None and exchange["request"].get("method") == method
                and encoded(exchange["request"].get("params")) == encoded(params),
                f"wire does not contain the expected {method} {params}")
        return exchange

    def bind(state, *, restarted):
        identity = record["restartIdentity" if restarted else "identity"]
        launched = record["restartTime" if restarted else "launchTime"]
        require(isinstance(identity, dict) and identity.get("error") is None
                and type(identity.get("pid")) is int and identity["pid"] == active.candidate_pid(state)
                and type(launched) in (int, float) and type(identity.get("createTime")) in (int, float)
                and active.born_after(identity["createTime"], launched), "missing bound exception fixture identity")
        return identity

    async def witness(phase):
        if phase == "retired":
            require_exit(record["retirement"], record["identity"], "original fixture survived restart")
        return record["journal"][phase]

    observed = await exercise(call, bind, witness, prepared, str(workspace), record["nonce"], released=released,
                              stale_example=stale_example)
    require(next(exchanges, None) is None, "extra request in the exception prompt wire")
    require(encoded(observed) == encoded(record["observed"]), "stored exception prompt evidence does not match the raw wire")
    cleanup, digest = record["cleanup"], record.get("builtProgramSha256")
    require_exit(cleanup, record["restartIdentity"], "the restarted fixture was not observed gone at cleanup")
    require(isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) is not None, "missing hash for the built inspection fixture")
    return {**observed, "identity": record["identity"], "retirement": record["retirement"],
            "restartIdentity": record["restartIdentity"], "cleanup": cleanup, "builtProgramSha256": digest,
            "cleanEof": True}


def require_pair(observations):
    require(observations.keys() == {"reference", "candidate"}
            and all(row.get("cleanEof") is True for row in observations.values()),
            "both installed peers must complete the rendered exception prompt journey")
    lifetimes = {(row[key]["pid"], row[key]["createTime"])
                 for row in observations.values() for key in ("identity", "restartIdentity")}
    require(len(lifetimes) == 4, "the installed peers reused an exception fixture lifetime")
