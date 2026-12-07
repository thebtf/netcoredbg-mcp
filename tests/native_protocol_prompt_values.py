"""Follow the installed Debug prompt's stopped collection and object examples."""

from __future__ import annotations

import asyncio
import json

from .native_inspection_runner import data, top_fixture_frame
from .native_install_runner import require
from .native_protocol_prompt_examples import PROMPT, same_source
from .native_protocol_prompt_exception import console_text, stop
from .native_value_runner import NUMBERS, only, require_collection

PERFORMANCE = {"name": "investigate", "arguments": {"symptom": "slow collection processing", "app_type": "console"}}
PERFORMANCE_HEADING = "### Step 3: Inspect the bottleneck"
COLLECTION_EXPRESSION = "numbers.Length"
COUNT_EXPRESSION = "collection.Count"
COUNT_MODE = "NCD043_LITERAL_COUNT"
HEADING = "## The Inspect-Resume Cycle"
DEEP_INSPECTION = "3b. (Optional) Deep inspection:"
EXAMPLES = (
    ("analyze_collection", "ref", "count, nulls, min/max for collections"),
    ("summarize_object", "ref, max_depth=2", "flatten nested objects"),
)


def prompt_bindings(exchange):
    """Locate the two positional examples in the actual rendered Debug guide."""
    request, response = exchange["request"], exchange["response"]
    require(all(frame.get("jsonrpc") == "2.0" for frame in (request, response))
            and "method" not in response, "Malformed stopped-value prompt exchange")
    lines, start = console_text(exchange, PROMPT, "# .NET Debugger Guide")
    require(lines.count(HEADING) == 1 and lines.index(HEADING) > start, "Missing or repeated Inspect-Resume section")
    begin = lines.index(HEADING) + 1
    end = next((i for i in range(begin, len(lines)) if lines[i].startswith("## ")), len(lines))
    section = lines[begin:end]
    require(section.count(DEEP_INSPECTION) == 1, "Missing or repeated Deep inspection block")
    first = section.index(DEEP_INSPECTION) + 1
    found = {}
    for offset, (tool, arguments, description) in enumerate(EXAMPLES):
        literal = f"{tool}({arguments})"
        prefix = "   - "
        line = f"{prefix}{literal} — {description}"
        index = first + offset
        require(section.count(line) == 1 and section[index:index + 1] == [line],
                f"Missing, altered or reordered Debug guide example: {literal}")
        found[tool] = {"promptRequestId": request["id"], "promptResponseId": response["id"],
                       "messageIndex": 0, "heading": HEADING, "line": begin + index + 1,
                       "column": len(prefix) + 1, "renderedLine": line, "literal": literal}
    return found


def count_binding(exchange):
    lines, start = console_text(exchange, PERFORMANCE,
                                "# Investigation Plan: slow collection processing\n\nApp type: console\n\n## Performance Issue Investigation")
    require(lines.count(PERFORMANCE_HEADING) == 1 and lines.index(PERFORMANCE_HEADING) > start,
            "Missing or repeated bottleneck example")
    begin = lines.index(PERFORMANCE_HEADING) + 1
    end = next((i for i in range(begin, len(lines)) if lines[i].startswith("### ")), len(lines))
    literal = f'evaluate_expression("{COUNT_EXPRESSION}")'
    matches = [i for i in range(begin, end) if lines[i] == literal + "  # large collection?"]
    require(len(matches) == 1, "The performance guide did not render its collection expression")
    line, = matches
    return {"promptRequestId": exchange["request"]["id"], "promptResponseId": exchange["response"]["id"],
            "heading": PERFORMANCE_HEADING, "line": line + 1, "column": 1, "renderedLine": lines[line], "literal": literal,
            "params": {"name": "evaluate_expression", "arguments": {"expression": COUNT_EXPRESSION}}}


def performance_binding(exchange):
    return {**count_binding(exchange),
            "params": {"name": "evaluate_expression", "arguments": {"expression": COLLECTION_EXPRESSION}},
            "operand": "numbers (the staged array exposes Length instead of Count)"}


def performance_gap(reply):
    require(reply.get("state") == "stopped" and "protocolError" not in reply,
            "Performance evaluation lost the original stopped session")
    payload = reply.get("data") or {}
    error = reply.get("error") or payload.get("error")
    if isinstance(error, str) and error and "result" not in payload:
        return {"kind": "collection-expression-refused", "detail": error}
    require(not error and payload.get("result") == str(len(NUMBERS)),
            "Stopped evaluation did not read the fixture collection's length")
    return None


def bound_params(anchor, reference):
    """Translate only the rendered positional placeholder to the public MCP keyword."""
    require(type(reference) is int and reference > 0, "A rendered ref needs a live variablesReference")
    if anchor["literal"] == "analyze_collection(ref)":
        return {"name": "analyze_collection", "arguments": {"variables_reference": reference}}
    require(anchor["literal"] == "summarize_object(ref, max_depth=2)", "Unknown stopped-value prompt literal")
    return {"name": "summarize_object", "arguments": {"variables_reference": reference, "max_depth": 2}}


async def start_value_stop(wire, witness, source, marker, **fixture_env):
    point = data(await wire.tool("set-inspection-breakpoint", "add_breakpoint", file=str(source), line=marker))
    require(point["line"] == marker, "Value breakpoint moved away from the compiled marker")
    launch = asyncio.create_task(wire.tool("launch", "start_debug", program=str(witness.program), cwd=str(source.parent),
        pre_build=False, env={"NCD040_ORACLE_DIR": str(witness.path.parent), "NCD040_ORACLE_NONCE": witness.nonce,
                              **fixture_env}))
    try:
        while not launch.done():
            witness.sample()
            await asyncio.wait((launch,), timeout=.05)
        require(data(await launch)["success"] is True, "Value fixture launch was refused")
    finally:
        if not launch.done():
            launch.cancel()
            await asyncio.gather(launch, return_exceptions=True)

    await witness.until(lambda rows: witness.live() and any(row["phase"] == "before" for row in rows),
                        "Original value fixture never reached the breakpoint")
    async with asyncio.timeout(12):
        for ordinal in range(1, 150):
            stop_label = f"value-stop-{ordinal}"
            state = data(await wire.tool(stop_label, "get_debug_state"))
            if state["state"] == "stopped":
                break
            require(state["state"] == "running", "Original fixture exited before the value stop")
            await asyncio.sleep(.075)
        else:
            raise ValueError("The original value fixture did not report a stopped state")
    return stop_label, state


def count_frame(reply, source, marker):
    frames = data(reply, state="stopped")["frames"]
    require(bool(frames), "No stack at the Count breakpoint")
    frame = frames[0]
    location = frame["source"]
    if isinstance(location, dict):
        location = location["path"]
    require(same_source(location, str(source)) and frame["line"] == marker
            and frame["name"].split("(", 1)[0].endswith(".InspectCount") and type(frame["id"]) is int,
            "Not the original InspectCount breakpoint frame")
    return frame


def count_locals(reply):
    reference = only(data(reply, state="stopped"), "name", "Locals")["variablesReference"]
    require(type(reference) is int and reference > 0, "InspectCount has no live Locals scope")
    return reference


def count_local(reply, scope):
    local = only(data(reply, state="stopped"), "name", "collection")
    kind = local.get("type")
    if isinstance(kind, str):
        kind = kind.removeprefix("System.Collections.Generic.")
    reference = local["variablesReference"]
    require(kind in ("List<int>", "List<System.Int32>") and type(reference) is int and reference > 0
            and reference != scope, "The stopped collection is not a live List<int> local")
    return local


async def exercise_count(wire, witness, source, marker):
    start = len(wire.frames)
    prompt = await wire.begin("prompts/get", PERFORMANCE)
    anchor = count_binding({"request": json.loads(wire.frames[start]["text"]), "response": await wire.response(prompt)})
    _, state = await start_value_stop(wire, witness, source, marker, **{COUNT_MODE: "1"})
    require(witness.target is not None and witness.live(), "The Count fixture lifetime is not live")
    identity = stop({"state": "stopped", "data": state}, "breakpoint", witness.target[0])
    frame = count_frame(await wire.tool("count-frame", "get_call_stack", levels=1), source, marker)
    scope = count_locals(await wire.tool("count-scope", "get_scopes", frame_id=frame["id"]))
    count_local(await wire.tool("count-local", "get_variables", variables_reference=scope), scope)
    before = witness.rows()
    require(witness.live() and [row["phase"] for row in before] == ["before"],
            "The Count fixture was not at its first journal row")

    params = anchor["params"]
    await wire.tool("literal-count", params["name"], **params["arguments"])
    after = await wire.tool("count-state-after", "get_debug_state")
    require(stop(after, "breakpoint", witness.target[0]) == identity and witness.live() and witness.rows() == before,
            "The evaluation lost the original stopped Count lifetime")
    await wire.tool("count-natural-exit", "continue_execution")
    await witness.until(lambda rows: not witness.live() and any(row["phase"] == "after" for row in rows),
                        "The Count fixture did not exit naturally")
    async with witness.family.monitor_shutdown():
        await wire.tool("count-retire", "stop_debug")
    return {"before": before[0]}


async def exercise(wire, witness, source, marker) -> dict:
    """Drive an initialized InspectionWire using a fresh ValueWitness and staged NativeValueApp."""
    prompt_start = len(wire.frames)
    prompt_id = await wire.begin("prompts/get", PROMPT)
    rendered = await wire.response(prompt_id)
    anchors = prompt_bindings({"request": json.loads(wire.frames[prompt_start]["text"]), "response": rendered})
    performance_start = len(wire.frames)
    performance_id = await wire.begin("prompts/get", PERFORMANCE)
    performance = performance_binding({"request": json.loads(wire.frames[performance_start]["text"]),
                                       "response": await wire.response(performance_id)})

    stop_label, state = await start_value_stop(wire, witness, source, marker)
    pid, birth = witness.target
    require(witness.live() and state["stopReason"] == "breakpoint" and state["debuggeePid"] == pid
            and [(r["phase"], r["value"]) for r in witness.rows()] == [("entry", 909), ("before", 41)],
            "Value stop was not the original owned fixture before mutation")

    def fixture_frame(reply):
        return top_fixture_frame(reply, lambda line: line == marker, source, lambda name: "Inspect" in name)

    frame = fixture_frame(await wire.tool("value-frame", "get_call_stack", levels=1))
    scopes = data(await wire.tool("value-scopes", "get_scopes", frame_id=frame["id"]), state="stopped")
    local_ref = only(scopes, "name", "Locals")["variablesReference"]
    values = data(await wire.tool("value-locals", "get_variables", variables_reference=local_ref), state="stopped")
    require(only(values, "name", "selectedValue")["value"] == "41", "Debugger selected a different stopped value")
    references = {name: only(values, "name", name)["variablesReference"] for name in ("numbers", "model")}
    require(all(type(ref) is int and ref > 0 for ref in (local_ref, *references.values()))
            and len({local_ref, *references.values()}) == 3, "Missing or aliased live stopped references")

    bindings = {}
    for tool, local in (("analyze_collection", "numbers"), ("summarize_object", "model")):
        anchor = anchors[tool]
        params = bound_params(anchor, references[local])
        start = len(wire.frames)
        payload = data(await wire.tool(tool, params["name"], **params["arguments"]), state="stopped")
        sent = json.loads(wire.frames[start]["text"])
        received = json.loads(wire.frames[-1]["text"])
        require(wire.frames[start]["direction"] == "sent" and wire.frames[-1]["direction"] == "received"
                and sent["method"] == "tools/call" and sent["params"] == params
                and sent["id"] == wire.calls[tool] == received["id"], "Prompt call does not match its raw exchange")
        bindings[tool] = {**anchor, "params": params, "requestId": sent["id"], "responseId": received["id"],
                          "referenceRequestId": wire.calls["value-locals"], "local": local}
        if local == "numbers":
            require_collection(payload, 5)
            require(payload["null_count"] == 0, "Collection null count does not match the fixture")
        else:
            properties = payload["properties"]
            require(payload["depth_reached"] == 2
                    and only(properties, "path", "Child.Label")["value"] == '"NCD040-child"'
                    and only(properties, "path", "Child.Branch.Number")["value"] == "17",
                    "Depth-two object did not expose the original nested fixture values")

    expression = performance["params"]
    evaluation_gap = performance_gap(await wire.tool("evaluate-collection", expression["name"], **expression["arguments"]))
    performance["requestId"] = wire.calls["evaluate-collection"]
    renewed = fixture_frame(await wire.tool("before-write-frame", "get_call_stack", levels=1))
    scopes = data(await wire.tool("before-write-scope", "get_scopes", frame_id=renewed["id"]), state="stopped")
    write_ref = only(scopes, "name", "Locals")["variablesReference"]
    require(type(write_ref) is int and write_ref > 0, "Mutation needs a renewed stopped Locals reference")
    changed = data(await wire.tool("set-selected", "set_variable", variables_reference=write_ref,
                                   name="selectedValue", value="73"), state="stopped")
    require(changed["value"] == "73", "Debugger refused the selected local mutation")

    resume = await wire.request_tool("resume-after-mutation", "continue_execution")
    try:
        running = await witness.until(lambda rows: witness.live() and sum(r["phase"] == "running" for r in rows) >= 3,
                                      "The original fixture did not resume after mutation")
        require(only(running, "phase", "after")["value"] == 73, "The original fixture did not observe the selected local write")
        output = data(await wire.tool("changed-output", "get_output_tail", lines=10, category="stdout"), state="running")
        require("NCD040_VALUE=73" in output["output"].splitlines(), "The installed peer did not return the changed value")
    finally:
        witness.path.with_suffix(".finish").touch(exist_ok=False)
    reply = await wire.take(resume)
    await witness.until(lambda rows: not witness.live() and any(r["phase"] == "caller-after" for r in rows),
                        "Original value fixture did not finish and exit naturally")
    final = witness.rows(closed=True)
    phases = [(r["phase"], r["value"]) for r in final]
    require(len(phases) >= 8 and phases[:3] == [("entry", 909), ("before", 41), ("after", 73)]
            and phases[3:-2] == [("running", i) for i in range(1, len(phases) - 4)]
            and phases[-2:] == [("final", 86), ("caller-after", 909)],
            "Original fixture journal did not show only the intended mutation and natural return")
    exit_code = reply.get("exit_code")
    require((reply.get("state") == "terminated" or (reply.get("state") == "running" and exit_code == 0))
            and "error" not in reply and "protocolError" not in reply and reply.get("timed_out") is not True
            and (exit_code is None or (type(exit_code) is int and exit_code == 0)),
            f"Continue did not report terminal completion: {reply}")

    async with witness.family.monitor_shutdown():
        closed = await wire.tool("retire-value-session", "stop_debug")
    require(data(closed, state="idle")["success"] is True, "Value session was not retired after natural fixture exit")
    return {"scope": "ordinary stopped values and local mutation", "source": str(source), "marker": marker,
            "program": str(witness.program), "target": {"pid": pid, "createTime": birth}, "nonce": witness.nonce,
            "stopRequestId": wire.calls[stop_label], "calls": dict(wire.calls), "promptBindings": bindings,
            "references": references, "performanceBinding": performance, "performanceGap": evaluation_gap,
            "fixtureProof": {"journal": final, "resumeRequestId": resume,
            "retireRequestId": wire.calls["retire-value-session"], "exitedBeforeRetirement": True}}
