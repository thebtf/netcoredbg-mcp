"""Bind the installed performance guide's literal query to SQLite SQL from the owned fixture."""

from __future__ import annotations

import asyncio
import json
import re
import time
from uuid import uuid4

from . import native_protocol_active as active
from .native_inspection_runner import data
from .native_install_runner import require, sha256
from .native_instrumentation_runner import terminal_continue_reply
from .native_protocol_content import INVESTIGATE_QUERY_NEW
from .native_protocol_prompt_examples import same_source
from .native_protocol_prompt_exception import console_examples, console_text, locals_reference, observe_exit, require_exit, stop

FIXTURE = "NativePromptQueryApp"
CASE = "literal-query"
PROMPT = {"name": "investigate", "arguments": {"symptom": "slow database query", "app_type": "console"}}
HEADING = "### Step 3: Inspect the bottleneck"
EXPRESSION = "query.ToQueryString()"
LITERAL = f'evaluate_expression("{EXPRESSION}")'
ARGS = {"expression": EXPRESSION}
QUERY_TYPE = r"(?:Microsoft\.EntityFrameworkCore\.Query\.Internal\.)?EntityQueryable<(?:int|System\.Int32)>"
SQL = re.compile(
    r'\.param set (?P<parameter>@\w+) (?P<minimum>\d+)\n\n'
    r'SELECT "(?P<alias>\w+)"\."Id"\nFROM "QueryRows" AS "(?P=alias)"\n'
    r'WHERE "(?P=alias)"\."Id" > (?P=parameter)'
)


def prompt_binding(exchange):
    header = "# Investigation Plan: slow database query\n\nApp type: console\n\n## Performance Issue Investigation"
    lines, start = console_text(exchange, PROMPT, header)
    if INVESTIGATE_QUERY_NEW in "\n".join(lines[start:]):
        anchors = console_examples(exchange, PROMPT, header, ((HEADING, ("get_variables(variables_reference=...)",)),))
        anchor = anchors["get_variables"]
        require(not any(line.startswith(LITERAL) for line in lines[start:]), "The corrected guide still invokes the query")
    else:
        anchor = console_examples(exchange, PROMPT, header, ((HEADING, (LITERAL,)),))["evaluate_expression"]
        require(anchor["renderedLine"] == LITERAL + "  # N+1 query?", "The historical query example changed")
    return {**anchor, "promptResponseId": exchange["response"]["id"]}


def breakpoint_line(source):
    lines = [number for number, line in enumerate(source.read_text(encoding="utf-8-sig").splitlines(), 1)
             if line.strip() == "GC.KeepAlive(query); // QUERY_STOP"]
    require(len(lines) == 1, "The staged query has no unique breakpoint marker")
    return lines[0]


def query_frame(reply, source, line):
    frames = data(reply, state="stopped")["frames"]
    require(bool(frames), "No stack at the query breakpoint")
    top = frames[0]
    location = top["source"]
    if isinstance(location, dict):
        location = location["path"]
    require(same_source(location, source) and top["line"] == line and type(top["id"]) is int
            and top["name"].partition("(")[0] == f"{FIXTURE}.Program.InspectQuery",
            "Evaluation did not use the owned query breakpoint frame")
    return top["id"]


def query_local(reply, expected):
    locals_ = data(reply, state="stopped")
    matching = [row for row in locals_ if row.get("name") == "query"]
    require(len(matching) == 1, "No unique query local in the owned frame")
    local = matching[0]
    require(isinstance(local.get("type"), str) and re.fullmatch(QUERY_TYPE, local["type"])
            and type(local.get("variablesReference")) is int and local["variablesReference"] > 0,
            "The stopped query was not a live EF Core EntityQueryable<int>")
    sql = [row for row in locals_ if row.get("name") == "sql"]
    require(len(sql) == 1 and sql[0].get("type") in ("string", "System.String")
            and sql[0].get("value") == json.dumps(expected), "The SQL local differs from the app-generated query")


def query_witness(directory, nonce, owner):
    require(re.fullmatch(r"[a-f0-9]{32}", nonce), "Invalid query witness nonce")
    rows = (directory / f"{nonce}.jsonl").read_bytes().splitlines(keepends=True)
    require(len(rows) == 1 and rows[0].endswith(b"\n"), "Expected one complete app-written SQL witness")
    row = json.loads(rows[0])
    birth = row.get("birthUnixTicks")
    require(row.get("nonce") == nonce and type(row.get("pid")) is int and row["pid"] == owner["pid"]
            and type(birth) is int and abs(birth / 10_000_000 - owner["createTime"]) < 1,
            "SQL witness does not belong to the owned fixture lifetime")
    require(row.get("provider") == "Microsoft.EntityFrameworkCore.Sqlite"
            and row.get("queryType") == "Microsoft.EntityFrameworkCore.Query.Internal.EntityQueryable`1"
            and isinstance(row.get("sql"), str), "The app did not report its real SQLite query")
    sql = SQL.fullmatch(row["sql"].replace("\r\n", "\n"))
    require(sql is not None and int(sql["minimum"]) == int(nonce[:7], 16),
            "The provider SQL does not describe the original fixture's seeded predicate")
    return row


async def exercise(wire, work, source, program, project, family):
    nonce = uuid4().hex
    line = breakpoint_line(source)
    start = len(wire.frames)
    render = await wire.begin("prompts/get", PROMPT)
    anchor = prompt_binding({"request": json.loads(wire.frames[start]["text"]), "response": await wire.response(render)})
    require(anchor["literal"] != LITERAL, "The frozen method-evaluation failure is archive-only")
    point = data(await wire.tool("query-breakpoint", "add_breakpoint", file=str(source), line=line))
    require(point["line"] == line, "Query breakpoint moved")
    launched_at = time.time()
    try:
        launch = await wire.tool("query-launch", "start_debug", program=str(program), build_project=str(project),
                                 cwd=str(source.parent), pre_build=False,
                                 env={"NCD043_QUERY_DIR": str(work), "NCD043_QUERY_NONCE": nonce})
        require(data(launch)["success"] is True, "Query fixture launch was refused")
        async with asyncio.timeout(12):
            ordinal = 0
            while True:
                ordinal += 1
                state_label = f"query-poll-{ordinal}"
                snapshot = await wire.tool(state_label, "get_debug_state")
                family.sample(program)
                if snapshot.get("state") == "stopped":
                    break
                require(snapshot.get("state") == "running", "Fixture left the session before its query breakpoint")
                await asyncio.sleep(.075)
        stopped = stop(snapshot, "breakpoint")
        peer = family.process(wire.process.pid)
        prepared = {"program": str(program)}
        owner = active.bind_identity(data(snapshot), peer, prepared, launched_at)
        require(owner["error"] is None and family.entry_identity(owner["pid"], owner["createTime"]),
                f"No independently observed query fixture lifetime: {owner}")
        witness = query_witness(work, nonce, owner)
        frame = query_frame(await wire.tool("query-frame", "get_call_stack", levels=1), str(source), line)
        scope = locals_reference(data(await wire.tool("query-scope", "get_scopes", frame_id=frame), state="stopped"))
        query_local(await wire.tool("query-local", "get_variables", variables_reference=scope), witness["sql"])
        held = await wire.tool("query-held", "get_debug_state")
        require(stop(held, "breakpoint", owner["pid"]) == stopped
                and active.bind_identity(data(held), peer, prepared, launched_at) == owner
                and query_witness(work, nonce, owner) == witness, "The SQL read left the original query stop")
        await wire.tool("query-resume", "continue_execution")
        natural_exit = await observe_exit(owner)
        require_exit(natural_exit, owner, "The original query fixture did not exit after continue")
    finally:
        if not wire.outstanding and "query-launch" in wire.calls:
            async with family.monitor_shutdown():
                retired = await wire.tool("query-retire", "stop_debug")
            require(data(retired, state="idle")["success"] is True, "The query session did not retire")
    return {"anchor": anchor, "stopLabel": state_label, "owner": owner, "nonce": nonce, "witness": witness,
            "naturalExit": natural_exit}


def evaluation_outcome(reply, side, expected):
    require(reply.get("state") == "stopped" and "protocolError" not in reply,
            "The evaluation did not return from the owned stop")
    payload = reply.get("data") or {}
    require(isinstance(payload, dict), "The evaluator payload is not an object")
    error = reply.get("error")
    adapter_failure = (side == "candidate" and error == "DAP_EVALUATE_FAILED"
                       or side == "reference" and error is None
                       and isinstance(payload.get("error"), str) and bool(payload["error"]))
    if adapter_failure:
        require("result" not in payload, "The evaluator mixed a refusal and a successful result")
        return "stock-query-evaluation-refused"
    if (error is None and payload.get("type") == "System.Reflection.TargetParameterCountException"
            and payload.get("result") == "{System.Reflection.TargetParameterCountException}"):
        return "stock-query-evaluation-exception"
    require(error is None and "error" not in payload and payload.get("type") in ("string", "System.String")
            and payload.get("result") == json.dumps(expected),
            "The debugger did not return the exact independently witnessed SQL string")
    return "observed"


def verify(capture, before):
    from .native_protocol_prompt_console import closed_capture, requested, tool_body

    records, observation = closed_capture(capture)
    proof, calls = observation["scenario"], observation["calls"]
    owner, nonce = proof["owner"], proof["nonce"]
    require(owner["error"] is None and {(row["pid"], row["birth"]) for row in observation["cleanup"]["observed"]
                                       if row["target"]} == {(owner["pid"], owner["createTime"])},
            "Capture did not isolate the original query fixture lifetime")
    source = before / "Program.cs"
    manifest = json.loads((before / "fixture.json").read_bytes())
    for name in (source.name, f"{FIXTURE}.csproj", f"{FIXTURE}.dll"):
        require(sha256(before / name) == sha256(capture / "after" / name), "The staged query fixture changed")
    require(manifest["source"] == sha256(source) and manifest["program"] == sha256(before / f"{FIXTURE}.dll"),
            "The query proof does not identify the original staged source and assembly")
    witness = query_witness(capture, nonce, owner)
    require(witness == proof["witness"], "The archived SQL does not match the app witness read while stopped")
    require_exit(proof["naturalExit"], owner, "Missing original query process exit")

    renders = [row for row in records.values() if row["request"]["method"] == "prompts/get"]
    require(len(renders) == 1, "Expected exactly one rendered query guide")
    anchor = prompt_binding(renders[0])
    require(anchor == proof["anchor"], "The replay is detached from the exact rendered example")
    previous = renders[0]["received"]
    checked = set()

    def raw(label, operation, args=None):
        nonlocal previous
        key = calls[label]
        exchange = records[key]
        requested(exchange, operation, args)
        require(previous < exchange["sent"] and key not in checked, f"Wrong query call order at {label}")
        previous = exchange["received"]
        checked.add(key)
        return exchange

    point = raw("query-breakpoint", "add_breakpoint")
    launch = raw("query-launch", "start_debug")
    point_args = point["request"]["params"]["arguments"]
    launch_args = launch["request"]["params"]["arguments"]
    line, path = breakpoint_line(source), point_args["file"]
    cwd = launch_args["cwd"]
    env = launch_args["env"]
    require(point_args["line"] == data(tool_body(point))["line"] == line
            and same_source(path, f"{cwd}/{source.name}")
            and same_source(launch_args["program"], f"{cwd}/bin/Debug/net8.0/{FIXTURE}.dll")
            and same_source(launch_args["build_project"], f"{cwd}/{FIXTURE}.csproj")
            and env["NCD043_QUERY_NONCE"] == nonce
            and same_source(cwd, f"{env['NCD043_QUERY_DIR']}/project")
            and launch_args["pre_build"] is False and data(tool_body(launch))["success"] is True,
            "The query launch or breakpoint is detached from the staged project")
    polls = sorted((label for label in calls if label.startswith("query-poll-")), key=calls.__getitem__)
    require(bool(polls) and polls[-1] == proof["stopLabel"], "No unique final query stop")
    for label in polls[:-1]:
        require(tool_body(raw(label, "get_debug_state", {})).get("state") == "running", "Unexpected pre-stop query state")
    stopped = stop(tool_body(raw(polls[-1], "get_debug_state", {})), "breakpoint", owner["pid"])
    frame = query_frame(tool_body(raw("query-frame", "get_call_stack", {"levels": 1})), path, line)
    scope = locals_reference(data(tool_body(raw("query-scope", "get_scopes", {"frame_id": frame})), state="stopped"))
    local_read = raw("query-local", "get_variables", {"variables_reference": scope})
    query_local(tool_body(local_read), witness["sql"])
    historical = anchor["literal"] == LITERAL
    call = raw(CASE, "evaluate_expression", ARGS) if historical else local_read
    held = tool_body(raw("query-held", "get_debug_state", {}))
    require(stop(held, "breakpoint", owner["pid"]) == stopped, "The query was not inspected in the original stop")
    terminal = tool_body(raw("query-resume", "continue_execution", {}))
    require(terminal_continue_reply(terminal, released=observation["side"] == "reference")
            and terminal.get("exit_code") in (None, 0), "The query fixture did not terminate normally")
    retired = tool_body(raw("query-retire", "stop_debug", {}))
    require(data(retired, state="idle")["success"] is True
            and checked == {row["request"]["id"] for row in records.values() if row["request"]["method"] == "tools/call"},
            "Query proof included other commands or did not retire the original session")
    outcome = evaluation_outcome(tool_body(call), observation["side"], witness["sql"]) if historical else "observed"
    gaps = [] if outcome == "observed" else [{"kind": outcome, "reply": call["response"]}]
    return {"outcome": outcome, "recordedExamples": int(not gaps), "gaps": gaps, "cleanEof": True,
            "binding": anchor, "toolCall": call, "sqlLocalRequestId": local_read["request"]["id"],
            "witness": witness, "target": owner}
