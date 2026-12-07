"""Host-independent readers and staging for the remaining installed console prompts."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from functools import partial
from pathlib import Path
from uuid import UUID

from . import native_installed_pair as pair
from . import native_inspection_runner as inspection
from . import native_instrumentation_runner as trace_fixture
from . import native_protocol_prompt_build as build
from . import native_protocol_prompt_faults as faults
from . import native_protocol_prompt_movement as movement
from . import native_protocol_prompt_query as query
from . import native_protocol_prompt_trace as trace
from . import native_protocol_prompt_values as values
from . import native_value_runner as value_fixture
from .native_inspection_oracle import marker_lines, matches_execution_location, read_journal
from .native_instrumentation_oracle import check_entries, trace_values, witness
from .native_install_runner import require, save, sha256
from .native_protocol_prompt_examples import same_source

JOURNEY = "prompt-remaining-console"
COUNT_CASE = "literal-count"
NULL_CASE = "null"
NATIVE_ONLY_CASES = frozenset({NULL_CASE, query.CASE})
CONSOLE_CASES = ("movement", "values", "trace", "rebuild", "compiler-correction", *faults.EPISODES,
                 faults.EXIT_OUTPUT_CASE, query.CASE)
SIDES = {"candidate", "reference"}


def stage_fixture(checkout: Path, stage: Path, name: str) -> tuple[Path, Path]:
    sdk = pair.dotnet_host()
    require(sdk is not None, "The hosted worker needs dotnet to stage its console fixture")
    original = checkout / "tests" / "fixtures" / name
    shutil.copytree(original, stage, ignore=shutil.ignore_patterns("bin", "obj"))
    project = stage / f"{name}.csproj"
    subprocess.run([sdk, "build", project, "-c", "Debug", "--disable-build-servers"],
                   cwd=stage, check=True, timeout=120)
    return stage / "Program.cs", stage / "bin" / "Debug" / "net8.0" / f"{name}.dll"


def exchanges(frames: list[dict]) -> dict[int, dict]:
    """Index original JSON-RPC exchanges without changing physical arrival order."""
    requests, replies = {}, {}
    for position, row in enumerate(frames):
        frame = json.loads(row["text"])
        direction = row["direction"]
        require(frame.get("jsonrpc") == "2.0" and direction in ("sent", "received"),
                "Not an original console RPC frame")
        if "id" not in frame:
            require(isinstance(frame.get("method"), str) and "result" not in frame and "error" not in frame,
                    "Console stream contains an invalid notification")
            continue
        key = frame["id"]
        require(type(key) is int and key > 0, "Console stream contains an invalid request ID")
        if direction == "sent":
            require(key not in requests and isinstance(frame.get("method"), str)
                    and "result" not in frame and "error" not in frame,
                    f"Duplicate or malformed client request {key}")
            requests[key] = (position, frame)
        else:
            require(key in requests and key not in replies and "method" not in frame
                    and ("result" in frame) != ("error" in frame),
                    f"Unmatched or malformed peer reply {key}")
            replies[key] = (position, frame)
    require(requests.keys() == replies.keys(), "The console connection ended with unanswered requests")
    return {key: {"sent": sent, "received": replies[key][0], "request": request, "response": replies[key][1]}
            for key, (sent, request) in requests.items()}


def requested(record: dict, operation: str, arguments=None) -> dict:
    call = record["request"]
    params = call.get("params", {})
    require(call.get("method") == "tools/call" and params.get("name") == operation
            and isinstance(params.get("arguments"), dict)
            and (arguments is None or params["arguments"] == arguments), f"Wrong installed tool call: {call}")
    return params["arguments"]


def tool_body(exchange: dict) -> dict:
    return inspection.tool_body(exchange["response"])


def require_clean_close(observation, error_field="failure"):
    require(observation[error_field] is None and observation["eof"] is True and not observation["forced"]
            and observation["peerExit"] == 0 and observation["cleanup"]["complete"] is True
            and not observation["cleanup"]["remaining"], "Console capture did not prove clean EOF")


def closed_capture(capture):
    records = exchanges(json.loads((capture / "frames.json").read_bytes()))
    observation = json.loads((capture / "observation.json").read_bytes())
    require_clean_close(observation)
    return records, observation


def verify_movement(capture: Path, source: Path) -> dict:
    records, observation = closed_capture(capture)
    report = observation["scenario"]
    require(report["markers"] == marker_lines(source) and report["staging"]["sha256"]["source"] == sha256(source),
            "The reported movement markers do not identify this fixture")
    prompt_receipts = {}
    for label, params in movement.PROMPTS.items():
        found = [r for r in records.values() if r["request"].get("method") == "prompts/get"
                 and r["request"].get("params") == params]
        require(len(found) == 1, f"Missing or repeated installed {label} render")
        prompt_receipts[label] = found[0]
    anchors = movement.prompt_bindings({label: {"request": row["request"], "response": row["response"]}
                                        for label, row in prompt_receipts.items()})
    seen = set()
    for binding in report["promptBindings"]:
        key = binding["prompt"], binding["params"]["name"], binding["toolRequestId"]
        label, operation, request_id = key
        anchor = anchors[label][operation]
        require(key not in seen and all(binding[field] == value for field, value in anchor.items()),
                f"Wrong original render binding: {key}")
        seen.add(key)
        row = records[request_id]
        args = requested(row, operation)
        expected = movement.bound_params(anchor, args.get("thread_id") if anchor["params"]["arguments"] else None)
        require(row["request"]["params"] == expected == binding["boundParams"]
                and records[anchor["promptRequestId"]]["received"] < row["sent"],
                f"The actual call did not consume its rendered literal: {key}")
    calls = report["calls"]
    wanted = {(label, op, calls[call]) for label, op, call in (
        ("scenario-start", "continue_execution", "continue-to-a"),
        ("arithmetic", "step_into", "step-into"), ("scenario", "step_into", "step-into"),
        ("arithmetic", "step_over", "step-over"), ("scenario", "step_over", "step-over"),
        ("arithmetic", "step_out", "step-out"), ("deadlock", "pause_execution", "pause"),
        ("deadlock", "get_threads", "live-threads"), ("debug", "get_threads", "live-threads"),
        ("debug", "continue_execution", "continue-to-b"),
        ("scenario", "continue_execution", "continue-to-next-breakpoint"),
    )}
    for row in report["threadStacks"]:
        thread = row["thread"]["id"]
        request_id = row["requestId"]
        require(request_id == calls[f"stack-{thread}"] and row["reply"] == tool_body(records[request_id]),
                "A listed stack is not the matching peer reply")
        requested(records[request_id], "get_call_stack", {"thread_id": thread})
        wanted.update((label, "get_call_stack", request_id) for label in ("deadlock", "debug"))
    require(seen == wanted, "Missing or substituted movement prompt examples")

    advance, pause = (records[calls[label]] for label in ("continue-to-pause", "pause"))
    require(advance["sent"] < pause["sent"] < min(advance["received"], pause["received"])
            and max(advance["received"], pause["received"]) < records[calls["live-threads"]]["sent"],
            "The raw frames do not show the live pause consumed while continue was pending")
    _verify_movement_effect(records, report, observation, capture / "fixture.jsonl")
    stopped = records[report["stopRequestId"]]
    requested(stopped, "stop_debug", {})
    require(stopped["received"] == max(row["received"] for row in records.values())
            and inspection.data(tool_body(stopped), state="idle")["success"] is True
            and report["exitedBeforeEof"] == {"target": True, "adapter": True},
            "Movement did not retire its original debugger and target before EOF")
    return {"recordedExamples": len(seen), "target": report["target"], "gaps": report["gaps"]}


def _verify_movement_effect(records, report, observation, journal_path):
    target = report["target"]
    identity = target["pid"], target["createTime"]
    require(tuple(observation["target"]) == identity and observation["nonce"] == report["nonce"],
            "Movement evidence conflicts with the original process claim")
    journal = read_journal(journal_path.read_bytes(), nonce=report["nonce"], target=identity, closed=True)
    later = ("b-begin", "throw-omitted-filter", "catch-omitted-filter")
    phases = tuple(journal)
    require(set(phases[:2]) == movement.READY and phases[2:] == (*movement.RUNNING, *later),
            "Unexpected fixture route")
    running = list(journal.values())[:-len(later)]
    require(report["runningWitness"]["journal"] == running
            and report["gateReleases"]["b-begin"]["journal"] == running,
            "The observed running prefix does not match the original journal")
    calls, stops = report["calls"], report["checkpoints"]
    markers = report["markers"]
    previous = 0
    for label, reason, marker in (
        ("entry", "entry", None), ("continue-to-a", "breakpoint", "A_CALL"),
        ("step-into", "step", "INNER_VALUE"), ("step-over", "step", "INNER_EFFECT"),
        ("step-out", "step", "A_CALL"), ("continue-to-pause", "pause", None),
        ("continue-to-b", "breakpoint", "B_BEGIN"),
        ("continue-to-next-breakpoint", "breakpoint", "B_AFTER_OMITTED"),
    ):
        recorded = stops[label]
        live = records[recorded["stateRequestId"]]
        requested(live, "get_debug_state", {})
        _, thread, stamped = movement.stop(tool_body(live), reason, identity[0])
        require(thread == recorded["threadId"] and stamped == recorded["lastStopAt"] > previous,
                f"Wrong or stale live stop: {label}")
        previous = stamped
        if label == "entry":
            continue
        require(recorded["movementRequestId"] == calls[label], "Movement stop belongs to another request")
        returned = records[calls[label]]
        wrapper = tool_body(returned)
        require(wrapper.get("state") == "stopped" and wrapper.get("reason") == reason
                and wrapper.get("thread_id") == thread and wrapper.get("timed_out") is False
                and returned["received"] < live["sent"], f"No original movement reply at {label}")
        stack = records[recorded["stackRequestId"]]
        requested(stack, "get_call_stack")
        frame = inspection.data(tool_body(stack), state="stopped")["frames"][0]
        require(frame == recorded["frame"] and live["received"] < stack["sent"]
                and matches_execution_location(wrapper, frame), f"Fresh movement stack did not match {label}")
        if marker is not None and reason == "breakpoint":
            require(frame["line"] == markers[marker], f"The original movement missed {marker}")
    listed = inspection.data(tool_body(records[calls["live-threads"]]), state="stopped")
    require(listed == [row["thread"] for row in report["threadStacks"]], "Missing stack for a listed thread")
    pause_thread = stops["continue-to-pause"]["threadId"]
    b_thread = stops["continue-to-b"]["threadId"]
    requested(records[calls["continue-to-b"]], "continue_execution", {"thread_id": pause_thread})
    require(report["crossThreadResume"] == (pause_thread != b_thread), "Incorrect cross-thread result")


def verify_values(capture: Path, source: Path) -> dict:
    records, observation = closed_capture(capture)
    report = observation["scenario"]
    identity = report["target"]["pid"], report["target"]["createTime"]
    require(tuple(observation["target"]) == identity and report["nonce"] == observation["nonce"],
            "Values receipt names another lifetime")
    rows = value_fixture.fixture_rows((capture / "fixture.jsonl").read_bytes(), report["nonce"], identity, closed=True)
    actual = [(row["phase"], row["value"]) for row in rows]
    require(actual[:3] == [("entry", 909), ("before", 41), ("after", 73)]
            and actual[-2:] == [("final", 86), ("caller-after", 909)]
            and any(row["phase"] == "running" for row in rows), "Original journal does not prove the selected write")
    renders = {r["request"]["params"]["name"]: r for r in records.values() if r["request"].get("method") == "prompts/get"}
    require(renders.keys() == {"debug", "investigate"}, "The value session lacks its paired prompt renders")
    render = renders["debug"]
    anchors = values.prompt_bindings({"request": render["request"], "response": render["response"]})
    performance = renders["investigate"]
    expression = values.performance_binding({"request": performance["request"], "response": performance["response"]})
    calls = report["calls"]
    raw_stop = records[report["stopRequestId"]]
    requested(raw_stop, "get_debug_state", {})
    movement.stop(tool_body(raw_stop), "breakpoint", identity[0])
    frame = records[calls["value-frame"]]
    requested(frame, "get_call_stack", {"levels": 1})
    frame_data = inspection.data(tool_body(frame), state="stopped")["frames"][0]
    frame_source = frame_data.get("source")
    if isinstance(frame_source, dict):
        frame_source = frame_source.get("path")
    require(frame_data["line"] == report["marker"] == value_marker(source)
            and same_source(frame_source, report["source"]) and "Inspect" in frame_data["name"], "The raw frame is not the staged value breakpoint")
    real_locals = records[calls["value-locals"]]
    requested(real_locals, "get_variables")
    local_values = inspection.data(tool_body(real_locals), state="stopped")
    refs = {name: value_fixture.only(local_values, "name", name)["variablesReference"] for name in ("numbers", "model")}
    require(refs == report["references"] and len(set(refs.values())) == len(refs), "Unbound inspection references")
    for tool, local in (("analyze_collection", "numbers"), ("summarize_object", "model")):
        match = report["promptBindings"][tool]
        require(all(match[key] == value for key, value in anchors[tool].items())
                and match["referenceRequestId"] == calls["value-locals"], f"Wrong rendered value binding: {tool}")
        params = values.bound_params(anchors[tool], refs[local])
        raw = records[calls[tool]]
        requested(raw, tool, params["arguments"])
        require(render["received"] < raw["sent"] and real_locals["received"] < raw["sent"]
                and match["requestId"] == match["responseId"] == calls[tool], f"Detached value request: {tool}")
        observed = inspection.data(tool_body(raw), state="stopped")
        if local == "numbers":
            value_fixture.require_collection(observed, 5)
        else:
            require(observed["depth_reached"] == 2
                    and value_fixture.only(observed["properties"], "path", "Child.Branch.Number")["value"] == "17",
                    "The original object reply lost its nested value")
    evaluated = records[calls["evaluate-collection"]]
    requested(evaluated, "evaluate_expression", expression["params"]["arguments"])
    evaluation_gap = values.performance_gap(tool_body(evaluated))
    require({**expression, "requestId": calls["evaluate-collection"]} == report["performanceBinding"]
            and performance["received"] < evaluated["sent"] and evaluation_gap == report["performanceGap"],
            "The original performance evaluation outcome does not match the rendered call")
    output = records[calls["changed-output"]]
    requested(output, "get_output_tail", {"lines": 10, "category": "stdout"})
    require("NCD040_VALUE=73" in inspection.data(tool_body(output), state="running")["output"].splitlines(),
            "The independently witnessed mutation did not reach MCP output")
    stopped = records[report["fixtureProof"]["retireRequestId"]]
    requested(stopped, "stop_debug", {})
    require(inspection.data(tool_body(stopped), state="idle")["success"] is True,
            "The original stopped-value session did not retire")
    return {"recordedExamples": len(anchors) + (evaluation_gap is None), "target": report["target"],
            "gaps": [] if evaluation_gap is None else [evaluation_gap]}


def value_marker(source: Path) -> int:
    return value_site(source, "NCD040_VALUE_STOP")


def value_site(source, site):
    (line,) = (number for number, text in enumerate(source.read_text(encoding="utf-8-sig").splitlines(), 1)
               if text.endswith(f"// {site}"))
    return line


async def capture_fixture(checkout: Path, work: Path, output: Path, adapter: Path, peers: dict,
                          *, label, fixture, measure, observe, exercise, verify, replay_on_failure=False) -> dict:
    workspace = work / label
    workspace.mkdir()
    witness = output / label
    witness.mkdir()
    source, program = stage_fixture(checkout, workspace / "project", fixture)
    marker = measure(source)
    archived_source = witness / source.name
    for original in source.parent.glob("*.cs"):
        shutil.copyfile(original, witness / original.name)
    save(witness / "fixture.json", {"source": sha256(source), "assembly": sha256(program),
                                    "pdb": sha256(program.with_suffix(".pdb")), "marker": marker})
    outcomes = {}
    for side, entry in peers.items():
        peer_work = workspace / side
        peer_work.mkdir()
        env = pair.environment(peer_work, entry, adapter)
        if side == "candidate":
            pair.require_no_python(env)
        side_output = witness / side
        observation_error = None
        try:
            try:
                await observe(side, entry, adapter, env, peer_work, side_output, program, source, marker, exercise=exercise)
            except (ValueError, KeyError, TypeError, TimeoutError, OSError) as failure:
                if not replay_on_failure or not (side_output / "observation.json").is_file():
                    raise
                observation_error = str(failure)
            outcomes[side] = verify(side_output, archived_source)
            if observation_error is not None:
                outcomes[side]["error"] = observation_error
        except (ValueError, KeyError, TypeError, TimeoutError, OSError) as failure:
            outcomes[side] = {"error": f"{type(failure).__name__}: {failure}"}
    save(witness / "summary.json", outcomes)
    return outcomes


async def capture_movement(checkout, work, output, adapter, peers):
    return await capture_fixture(checkout, work, output, adapter, peers, label="movement", fixture=inspection.FIXTURE,
                                 measure=marker_lines, observe=inspection.observe,
                                 exercise=movement.exercise_and_retire, verify=verify_movement)


async def capture_values(checkout, work, output, adapter, peers):
    return await capture_fixture(checkout, work, output, adapter, peers, label="values", fixture=value_fixture.FIXTURE,
                                 measure=value_marker, observe=value_fixture.observe,
                                 exercise=values.exercise, verify=verify_values)


def verify_count(capture: Path, source: Path) -> dict:
    observation = json.loads((capture / "observation.json").read_bytes())
    calls = observation["calls"]
    records = exchanges(json.loads((capture / "frames.json").read_bytes()))
    evaluation = records.get(calls.get(COUNT_CASE))
    report = {"evaluation": evaluation, "cleanup": "unproven"}
    target = observation["target"]
    journal = capture / "fixture.jsonl"
    nonce = observation["nonce"]

    try:
        require_clean_close(observation | {"failure": None})
        if target:
            rows = value_fixture.fixture_rows(journal.read_bytes(), nonce, target, closed=True)
            after = records[calls["count-state-after"]]
            resumed, retired = (records[calls[label]] for label in ("count-natural-exit", "count-retire"))
            requested(resumed, "continue_execution", {})
            requested(retired, "stop_debug", {})
            terminal = tool_body(resumed)
            require(trace_fixture.terminal_continue_reply(terminal, released=observation["side"] == "reference")
                    and terminal.get("exit_code", 0) in (0, None)
                    and tuple(row["phase"] for row in rows) == ("before", "after")
                    and rows[0]["value"] == rows[1]["value"]
                    and (observation["scenario"] or {}).get("before") == rows[0]
                    and after["received"] < resumed["sent"] < resumed["received"] < retired["sent"]
                    and retired["received"] == max(row["received"] for row in records.values())
                    and inspection.data(tool_body(retired), state="idle")["success"] is True,
                    "Count fixture did not exit naturally and retire")
        else:
            require(not any(row["target"] for row in observation["cleanup"]["observed"]), "An unclaimed Count fixture ran")
        report["cleanup"] = "clean"
    except (KeyError, TypeError, ValueError, OSError) as error:
        report["cleanupError"] = str(error)

    stage = "absent-literal"
    try:
        (render,) = (row for row in records.values() if row["request"].get("method") == "prompts/get")
        anchor = report["binding"] = values.count_binding(render)
        previous = render["received"]

        def read(label, name, arguments=None):
            nonlocal previous
            raw = records[calls[label]]
            args = requested(raw, name, arguments)
            require(previous < raw["sent"], f"The Count wire replay is out of order at {label}")
            previous = raw["received"]
            return args, tool_body(raw)

        stage = "unrelated-or-stale-frame"
        require(target is not None and len(target) == 2
                and {(row["pid"], row["birth"]) for row in observation["cleanup"]["observed"] if row["target"]}
                == {tuple(target)}, "Missing original Count fixture lifetime")
        marker = value_site(source, f"{values.COUNT_MODE}_STOP")
        staged = json.loads((capture.parent / "fixture.json").read_bytes())
        point, point_reply = read("set-inspection-breakpoint", "add_breakpoint")
        launch, launch_reply = read("launch", "start_debug")
        path = point["file"]
        require(staged["source"] == sha256(source) and staged["marker"] == point["line"] == marker
                and inspection.data(point_reply)["line"] == marker and inspection.data(launch_reply)["success"] is True
                and launch["pre_build"] is False and launch["env"][values.COUNT_MODE] == "1"
                and launch["env"]["NCD040_ORACLE_NONCE"] == nonce
                and same_source(f"{launch['cwd']}/{source.name}", path), "Count did not launch the staged fixture")
        stop_label = max((label for label in calls if label.startswith("value-stop-")), key=calls.__getitem__)
        identity = movement.stop(read(stop_label, "get_debug_state", {})[1], "breakpoint", target[0])
        frame = values.count_frame(read("count-frame", "get_call_stack", {"levels": 1})[1], path, marker)
        stage = "unrelated-or-stale-local"
        scope = values.count_locals(read("count-scope", "get_scopes", {"frame_id": frame["id"]})[1])
        local_args = {"variables_reference": scope}
        report["local"] = values.count_local(read("count-local", "get_variables", local_args)[1], scope)
        stage = "wrong-request"
        require(evaluation is not None and [row for row in records.values()
                if row["request"].get("params", {}).get("name") == "evaluate_expression"] == [evaluation],
                "Expected exactly one literal evaluation request")
        requested(evaluation, anchor["params"]["name"], anchor["params"]["arguments"])
        after = records[calls["count-state-after"]]
        order = [records[calls[label]] for label in (stop_label, "count-frame", "count-scope", "count-local", COUNT_CASE, "count-state-after")]
        require([row for row in records.values() if order[0]["sent"] <= row["sent"] <= after["sent"]] == order
                and previous < evaluation["sent"] < evaluation["received"] < after["sent"],
                "Wrong or interrupted literal evaluation request")
        previous = evaluation["received"]
        stage = "unrelated-or-stale-frame"
        require(movement.stop(read("count-state-after", "get_debug_state", {})[1], "breakpoint", target[0]) == identity,
                "The literal evaluation did not retain the original stop")

        stage = "inconclusive-fixture-count"
        rows = value_fixture.fixture_rows(journal.read_bytes(), nonce, target, closed=True)
        count = 11 + UUID(nonce).bytes_le[0] % 17
        require(rows and (rows[0]["phase"], rows[0]["value"]) == ("before", count),
                "The independent Count fixture journal did not record the expected seed")
        report["expectedCount"] = count
        stage = "bogus-value"
        reply = tool_body(evaluation)
        payload = reply.get("data") or {}
        require(isinstance(payload, dict), "Evaluation payload is not an object")
        refusal = reply.get("error") or reply.get("protocolError") or payload.get("error")
        if refusal and "result" not in payload:
            report.update(outcome="refused", detail=refusal)
            return report
        require(not refusal and reply.get("state") == "stopped" and payload.get("result") == str(count),
                "Evaluation did not return the independently witnessed Count")
        report["outcome"] = "observed"
    except (IndexError, KeyError, TypeError, ValueError, OSError) as error:
        report.update(outcome=stage, detail=str(error))
    return report


async def capture_count(checkout, work, output, adapter, peers):
    return await capture_fixture(checkout, work, output, adapter, peers, label=COUNT_CASE, fixture=value_fixture.FIXTURE,
                                 measure=partial(value_site, site=f"{values.COUNT_MODE}_STOP"), observe=value_fixture.observe,
                                 exercise=values.exercise_count, verify=verify_count, replay_on_failure=True)


def verify_trace(capture: Path, source: Path) -> dict:
    observation = json.loads((capture / "observation.json").read_bytes())
    require_clean_close(observation, "error")
    report = observation["scenario"]
    fixture, second = report["fixture"], report["second"]
    require([fixture["identity"]] == observation["generations"] and fixture["nonce"] == observation["nonce"],
            "Trace evidence did not identify the observed original console")
    rows = witness((capture / fixture["journal"]).read_bytes(), fixture["nonce"], tuple(fixture["identity"]),
                   closed=second["status"] == "observed")
    records = exchanges(json.loads((capture / "frames.json").read_bytes()))
    (render,) = [r for r in records.values() if r["request"].get("method") == "prompts/get"]
    trace_line = trace_fixture.marker(source, "TRACE")
    original = Path(fixture["source"])
    expected = trace.rendered_examples({"request": render["request"], "response": render["response"]}, original, trace_line)
    require(expected == report["examples"], "Trace bindings do not match the original Debug guide")
    replies = {}
    previous = render["received"]
    for label, row in expected.items():
        receipt = report["receipts"][label]
        require(receipt["requestId"] == receipt["replyId"], f"Unmatched reset or trace request: {label}")
        raw = records[receipt["requestId"]]
        require(previous < raw["sent"], f"The actual trace/reset flow reordered {label}")
        requested(raw, row["params"]["name"], row["params"]["arguments"])
        replies[label] = raw
        previous = raw["received"]
    first = report["first"]
    entries = inspection.data(tool_body(replies["readTrace"]), state="stopped")["entries"]
    first_rows = first["throwRows"]
    require(rows[:len(first_rows)] == first_rows and first_rows[-1]["site"] == "before-group-point",
            "The first trace stop is detached from its fixture journal")
    check_entries(entries, first["tracepointId"], original, trace_line, "counter",
                  trace_values(first_rows, "first", group_trace=False))
    require(second["status"] == "observed", f"Reset was not observed: {second.get('error')}")
    require(bool(rows) and rows[-1]["site"] == "exit" and rows == second["exitRows"],
            "Successful reset needs the original second pass and its natural exit")

    def read(label, name, arguments):
        receipt = report["receipts"][label]
        require(receipt["requestId"] == receipt["replyId"], f"Unmatched reset request: {label}")
        raw = records[receipt["requestId"]]
        requested(raw, name, arguments)
        return raw

    before_history_clear = read("readTraceBeforeHistoryClear", "get_trace_log", {})
    readback = read("readClearedTrace", "get_trace_log", {})
    second_trace = read("readSecondTrace", "get_trace_log", {})
    retired = read("removeClearedTrace", "remove_tracepoint", {"tracepoint_id": first["tracepointId"]})
    second_run = read("secondPass", "continue_execution", {})
    natural_exit = read("naturalExit", "continue_execution", {})
    order = (replies["clearBreakpoints"], replies["clearFilters"], before_history_clear, replies["clearTrace"],
             readback, second_run, second_trace, retired, natural_exit)
    require(all(left["received"] < right["sent"] for left, right in zip(order, order[1:])),
            "Reset, second pass and retirement were not performed in order")
    require(trace.movement_reached(tool_body(second_run), second["stop"])
            and trace.terminal_continue_reply(tool_body(natural_exit), released=observation["side"] == "reference"),
            "Original wire did not traverse the second gate and exit")

    def result(raw):
        return inspection.data(tool_body(raw), state="stopped")

    filters = result(replies["clearFilters"])
    require(filters.get("configured") is True, "Original filter reset did not acknowledge the empty list")
    trace.check_clean_slate(
        removed=result(replies["clearBreakpoints"])["removed"], filters=filters["filters"],
        first_entries=entries, old_entries=result(before_history_clear)["entries"],
        erased=result(replies["clearTrace"])["cleared"], cleared_entries=result(readback)["entries"],
        new_entries=result(second_trace)["entries"],
    )
    require(result(retired).get("removed") == first["tracepointId"] and result(retired).get("hit_count") == len(entries),
            "Original retired tracepoint ID or hit count did not survive the breakpoint clear")
    return {"recordedExamples": len(expected), "target": fixture["identity"], "gaps": []}


async def _observe_trace(side, entry, adapter, env, work, output, program, source, _marker, *, exercise):
    await trace_fixture.observe(side, entry, adapter, env, work, output, program, source, "stock", exercise=exercise)


async def capture_trace(checkout, work, output, adapter, peers):
    return await capture_fixture(checkout, work, output, adapter, peers, label="trace", fixture=trace_fixture.FIXTURE,
                                 measure=lambda source: trace_fixture.marker(source, "TRACE"), observe=_observe_trace,
                                 exercise=trace.exercise, verify=verify_trace)


async def observe_mutable_peer(side, entry, adapter, env, work, output, source, program, project, exercise):
    output.mkdir()
    reader = inspection.Family()
    args = ["--legacy-compat"] if side == "candidate" else []
    args += ["--project", str(source.parent)]
    observed, failure = None, None
    with (output / "stderr.log").open("xb") as stderr:
        process = await asyncio.create_subprocess_exec(
            str(entry), *args, cwd=work, env=env, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=stderr, limit=4 * 1024 * 1024,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        wire = inspection.InspectionWire(process)
        eof, forced = False, False
        try:
            init = await wire.request("initialize", {
                "protocolVersion": inspection.PROTOCOL,
                "clientInfo": {"name": "native-console-prompt", "version": "1"}, "capabilities": {},
            })
            require(init.get("protocolVersion") == inspection.PROTOCOL, "Wrong installed console dialect")
            await wire.send(method="notifications/initialized", params={})
            reader.sample()
            reader.begin()
            observed = await exercise(wire, work, source, program, project, reader)
        except (KeyError, TypeError, ValueError, OSError, TimeoutError) as error:
            failure = f"{type(error).__name__}: {error}"
        finally:
            assert process.stdin is not None and process.stdout is not None
            async with reader.monitor_shutdown():
                process.stdin.close()
                try:
                    async with asyncio.timeout(10):
                        tail = await process.stdout.read(65_536)
                        if tail:
                            (output / "stdout-after-eof.log").write_bytes(tail)
                        await process.wait()
                        eof = not tail and process.stdout.at_eof()
                except TimeoutError:
                    if process.returncode is None:
                        forced = True
                        process.kill()
                        await process.wait()
            cleanup = await reader.closed()
            save(output / "frames.json", wire.frames)
            save(output / "observation.json", {"side": side, "peer": str(entry), "arguments": args,
                     "adapterSha256": sha256(adapter), "scenario": observed, "calls": wire.calls,
                     "failure": failure, "eof": eof, "forced": forced, "peerExit": process.returncode,
                     "cleanup": cleanup})
            after = output / "after"
            after.mkdir()
            for staged in (*project.parent.glob("*.cs"), *project.parent.glob(".ncd-entry-*.json"), project, program):
                if staged.is_file():
                    shutil.copyfile(staged, after / staged.name)
            for journal in work.glob("*.jsonl"):
                shutil.copyfile(journal, output / journal.name)
    require(failure is None, f"{side} editable prompt fixture failed: {failure}")
    require_clean_close({"failure": failure, "eof": eof, "forced": forced, "peerExit": process.returncode,
                         "cleanup": cleanup})
    if side == "candidate":
        paths = [row["image"] for row in cleanup["observed"] if row["image"]]
        require(any(same_source(path, str(entry)) for path in paths)
                and not any(Path(path).name.lower().startswith(("python", "pypy")) for path in paths),
                "The native console journey invoked Python or did not use its installed entry point")
    return observed


async def capture_mutable_fixture(checkout, work, output, adapter, peers, *, label, fixture,
                                  exercise, extra_env, verify):
    outcomes = {}
    for side, entry in peers.items():
        peer_work = work / label / side
        peer_work.mkdir(parents=True)
        source, program = stage_fixture(checkout, peer_work / "project", fixture)
        project = source.with_name(f"{fixture}.csproj")
        evidence = output / label / side
        before = evidence.with_name(f"{side}-before")
        before.mkdir(parents=True)
        for staged in (*project.parent.glob("*.cs"), project, program):
            shutil.copyfile(staged, before / staged.name)
        save(before / "fixture.json", {"source": sha256(source), "program": sha256(program),
                                        "pdb": sha256(program.with_suffix(".pdb"))})
        env = pair.environment(peer_work, entry, adapter)
        env.update(extra_env(peer_work))
        if side == "candidate":
            pair.require_no_python(env)
        try:
            await observe_mutable_peer(side, entry, adapter, env, peer_work, evidence, source, program, project, exercise)
            outcomes[side] = verify(evidence, before)
        except (KeyError, TypeError, ValueError, TimeoutError, OSError) as error:
            outcomes[side] = {"error": f"{type(error).__name__}: {error}"}
    save(output / label / "summary.json", outcomes)
    return outcomes


def verify_build(capture, before, *, correction):
    records, observation = closed_capture(capture)
    report = observation["scenario"]
    if report["status"] != "observed":
        return {"cleanEof": True, "gaps": [report["gap"]]}
    heading = build.FAILURES if correction else build.CYCLE
    render = records[report["promptRequestId"]]
    anchors = build.prompt_bindings({"request": render["request"], "response": render["response"]}, heading)
    called = {}
    for label, stored in report["calls"].items():
        key = stored["requestId"]
        raw = records[key]
        requested(raw, stored["params"]["name"], stored["params"]["arguments"])
        require(key == stored["replyId"] and tool_body(raw) == stored["body"], f"Detached original build reply: {label}")
        called[label] = raw
    for label, anchor in anchors.items():
        proof = report["promptBindings"][label]
        raw = called[label]
        require(all(proof[key] == value for key, value in anchor.items()) and render["received"] < raw["sent"]
                and raw["request"]["id"] == proof["requestId"] == proof["replyId"]
                and raw["request"]["params"] == proof["boundParams"], f"Wrong build prompt binding: {label}")
    source, assembly = Path(report["source"]), Path(report["program"])
    final_digest = sha256(capture / "after" / assembly.name)
    seeded = sha256(before / assembly.name)
    require(seeded == report["assembly"]["seeded"] and seeded != final_digest,
            "The original staged and resulting assemblies do not prove a rebuild")
    require(sha256(before / source.name) == report["sources"]["original"]["sha256"], "The original source was replaced")
    if correction:
        before_retry = called["start-invalid"]["request"]["params"]["arguments"]
        requested(called["retry"], "start_debug", before_retry)
        require(before_retry["pre_build"] is True and report["assembly"]["afterFailure"] == seeded
                and report["assembly"]["corrected"] == final_digest
                and sha256(capture / "after" / source.name) == report["sources"]["corrected"]["sha256"],
                "The compiler correction changed the wrong input or reused old bytes")
        build._compiler_error(tool_body(called["failed-diagnostics"]), source, Path(report["project"]))
        entry = capture / "after" / f".ncd-entry-{report['nonce']}.json"
        require(json.loads(entry.read_bytes()) == report["entryReceipt"], "The corrected entry receipt was not written by its fixture")
        lifetimes = [report["corrected"]]
    else:
        requested(called["no-rebuild-control"], "restart_debug", {"rebuild": False})
        requested(called["rebuild"], "restart_debug", {"rebuild": True})
        require(report["assembly"]["noRebuild"] == seeded and report["assembly"]["rebuilt"] == final_digest
                and sha256(capture / "after" / source.name) == report["sources"]["edited"]["sha256"],
                "Restart did not preserve seeded bytes for false and replace them for true")
        lifetimes = [report[key] for key in ("initial", "noRebuild", "rebuilt")]
    seen = {(row["pid"], row["birth"]) for row in observation["cleanup"]["observed"] if row["target"]}
    require(seen == {tuple(row["identity"]) for row in lifetimes} and len(seen) == len(lifetimes),
            "The original process census does not confirm each distinct fixture lifetime")
    for row in lifetimes:
        output = records[row["outputRequestId"]]
        requested(output, "get_output", {"category": "stdout"})
        text = inspection.data(tool_body(output))["output"]
        require(row["ready"] in text.splitlines() and build.parse_facts(text, report["nonce"]) == [row["facts"]],
                "The output does not belong to the fixture lifetime with this ready line")
    return {"recordedExamples": len(anchors), "lifetimes": [row["identity"] for row in lifetimes], "gaps": []}


async def capture_builds(checkout, work, output, adapter, peers, extra_env, selection):
    result = {}
    for label, scenario, correction in (("rebuild", build.exercise, False),
                                        ("compiler-correction", build.exercise_correction, True)):
        if label not in selection:
            continue
        try:
            result[label] = await capture_mutable_fixture(
                checkout, work, output, adapter, peers, label=label, fixture="NativePauseApp", exercise=scenario,
                extra_env=extra_env, verify=lambda evidence, before: verify_build(evidence, before, correction=correction),
            )
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            result[label] = {"stagingError": f"{type(error).__name__}: {error}"}
    return result


def verify_fault(capture, before):
    records, observation = closed_capture(capture)
    report = observation["scenario"]
    gaps = list(report["gaps"])
    for key in ("failure", "cleanupFailure", "stagingFailure"):
        if report.get(key):
            gaps.append({"kind": key, "detail": report[key]})
    if report["unobserved"]:
        gaps.append({"kind": "unobserved-literals", "examples": report["unobserved"]})
    paths = {"source": "Program.cs", "project": f"{faults.FIXTURE}.csproj", "assembly": f"{faults.FIXTURE}.dll"}
    after = capture / "after"
    repair = report.get("repair")
    for kind, name in paths.items():
        require(sha256(before / name) == report["staging"][kind], f"Wrong seeded exception fixture {kind}")
        if repair is None:
            require(sha256(after / name) == report["staging"][kind], "The immutable exception fixture changed")
    require(faults.marker_lines(before / "Program.cs") == report["markers"], "Wrong staged exception markers")
    count = faults.verify_prompt_bindings(records, report)
    identities = {(row["pid"], row["birth"]) for row in observation["cleanup"]["observed"] if row["target"]}
    journals = {}
    for name, owner in report["lifetimes"].items():
        require((owner["pid"], owner["createTime"]) in identities, "The recorded exception lifetime was not observed")
        expected = report["journals"].get(name)
        if expected is None:
            require(bool(gaps), f"Missing independent journal for {name}")
            continue
        filename = Path(expected["file"]).name
        rows = faults.journal_rows(capture / filename, report["nonce"], owner, closed=True)
        require(rows[:len(expected["rows"])] == expected["rows"], "The archived fault movement does not match its original witness")
        journals[name] = rows
    if repair is not None:
        require(not gaps and observation["side"] == "candidate" and report["episode"] == "null",
                f"The native null repair is incomplete: {gaps}")
        verify_null_artifacts(before, after, paths, report)
        verify_null_rebuild(records, report, identities, journals)
        return {"recordedExamples": count, "lifetimes": report["lifetimes"], "gaps": [], "outcome": "source-repaired"}
    return {"recordedExamples": count, "lifetimes": report["lifetimes"], "gaps": gaps}


def verify_null_artifacts(before, after, paths, report):
    repair = report["repair"]
    staged = report["staging"]
    edited = (after / paths["source"]).read_bytes()
    require(edited == faults.repaired_null_source((before / paths["source"]).read_bytes()),
            "The rebuild edited more than the diagnosed assignment")
    observed = {kind: sha256(after / name) for kind, name in paths.items()}
    require(observed["source"] != staged["source"] and observed["assembly"] != staged["assembly"]
            and observed["project"] == staged["project"]
            and repair["beforeRestart"] == {**staged, "source": observed["source"]}
            and repair["rebuilt"] == report["finalStaging"]
            and all(repair["rebuilt"][kind] == digest for kind, digest in observed.items()),
            "The restart does not prove a rebuild of the edited source with the same project")


def verify_null_rebuild(records, report, identities, journals):
    owners, calls, points = report["lifetimes"], report["calls"], report["checkpoints"]
    require(set(owners) == journals.keys() == {"original", "replacement", "rebuilt"}
            and identities == {(owner["pid"], owner["createTime"]) for owner in owners.values()}
            and len(identities) == 3, "Null repair needs exactly three independently observed lifetimes")
    for name, phases in (("original", faults.PREFIX["null"]), ("replacement", ("null-ready",)),
                         ("rebuilt", faults.NORMAL["null"])):
        require(tuple(row["phase"] for row in journals[name]) == phases, f"Wrong closed journal for {name}")

    def raw(label, operation, args=None):
        entry = records[calls[label]]
        requested(entry, operation, args)
        return entry

    def stopped(checkpoint, reason, lifetime):
        point = points[checkpoint]
        entry = records[point["stateRequestId"]]
        requested(entry, "get_debug_state", {})
        status = faults.stop(tool_body(entry), reason, owners[lifetime]["pid"])
        require(point["lifetime"] == lifetime and status[1:] == (point["threadId"], point["lastStopAt"]),
                f"Null checkpoint does not match its raw stop: {checkpoint}")
        return entry, status

    launch = raw("launch", "start_debug")["request"]["params"]["arguments"]
    require(not any(row["request"].get("params", {}).get("name") == "set_variable"
                    for row in records.values() if row["request"]["method"] == "tools/call"),
            "A debugger mutation cannot prove the null source repair")
    require(launch["stop_at_entry"] is True and launch["pre_build"] is False
            and launch["env"]["NCD043_FAULT_MODE"] == "null" and launch["env"]["NCD043_FAULT_NONCE"] == report["nonce"],
            "Null repair did not use the original staged input")
    throw, _ = stopped("reach-throw", "exception", "original")
    context = raw("reach-throw-context", "get_exception_context", {})
    details = inspection.data(tool_body(context), state="stopped")["exception"]["details"]
    require(details["fullTypeName"] == "System.NullReferenceException", "Original fixture did not stop at the null throw")
    original_output = raw("original-throw-output", "get_output_tail", {"lines": 50})
    diagnose = raw("restart", "restart_debug", {"rebuild": False})
    assignment = raw("assignment", "add_breakpoint")
    source = assignment["request"]["params"]["arguments"]["file"]
    for checkpoint, marker in (("reach-throw", "NULL_THROW"), ("past-assignment", "NULL_BEFORE_USE")):
        stack = records[points[checkpoint]["stackRequestId"]]
        requested(stack, "get_call_stack", {})
        frame = inspection.data(tool_body(stack), state="stopped")["frames"][0]
        location = frame["source"]
        if isinstance(location, dict):
            location = location["path"]
        require(frame["line"] == report["markers"][marker] and same_source(location, source)
                and frame["name"].partition("(")[0] == f"{faults.FIXTURE}.Program.Dereference",
                f"Null checkpoint missed the diagnosed dereference: {checkpoint}")
    faults.require_output(tool_body(original_output), report["nonce"], journals["original"])
    diagnostic, step = stopped("past-assignment", "step", "replacement")
    held = records[report["repair"]["heldStateRequestId"]]
    requested(held, "get_debug_state", {})
    require(faults.stop(tool_body(held), "step", owners["replacement"]["pid"]) == step,
            "Diagnostic fixture left the stopped assignment before the rebuild")
    rebuild = raw("rebuild", "restart_debug", {"rebuild": True})
    entry, _ = stopped("rebuilt-entry", "entry", "rebuilt")
    diagnostics = raw("rebuild-diagnostics", "get_build_diagnostics", {})
    build._build_data(tool_body(diagnostics), launch["build_project"], success=True)
    resumed = raw("resume-fixed", "continue_execution", {})
    output = raw("rebuilt-output", "get_output_tail", {"lines": 50})
    retired = raw("retire", "stop_debug", {})
    require(throw["received"] < context["sent"] < original_output["sent"] < diagnose["sent"]
            and diagnose["received"] < diagnostic["sent"] < held["sent"] < rebuild["sent"]
            and rebuild["received"] < entry["sent"] < diagnostics["sent"] < resumed["sent"]
            and resumed["received"] < output["sent"] < retired["sent"]
            and retired["received"] == max(row["received"] for row in records.values()),
            "Null proof detached the observed operation from its restart or retirement")
    for label, exchange in (("rebuild", rebuild), ("resume-fixed", resumed)):
        require(report["promptBindings"][label]["toolRequestId"] == exchange["request"]["id"],
                f"Null outcome is not tied to the rendered {label} call")
    require(inspection.data(tool_body(rebuild))["success"] is True, "Rebuild was not acknowledged")
    result = tool_body(resumed)
    natural = report["naturalExit"]
    code = result.get("exit_code")
    if natural["exitCodeRequestId"] != resumed["request"]["id"]:
        status = records[natural["exitCodeRequestId"]]
        requested(status, "get_debug_state", {})
        require(resumed["received"] < status["sent"] < output["sent"], "Exit code came from another operation")
        code = inspection.data(tool_body(status), state="terminated")["exitCode"]
    require(result["state"] == "terminated" and result["timed_out"] is False and type(code) is int
            and code == natural["code"] == 0 and natural["lifetime"] == "rebuilt"
            and natural["requestId"] == resumed["request"]["id"], "Repaired fixture did not exit normally")
    faults.require_output(tool_body(output), report["nonce"], journals["rebuilt"])
    require(inspection.data(tool_body(retired), state="idle")["success"] is True
            and report["retirement"]["requestId"] == retired["request"]["id"], "Null family retirement was not acknowledged")
    faults.require_exit(report["retiredOriginal"], owners["original"], "Original throw lifetime was not retired")
    faults.require_exit(report["repair"]["retiredDiagnostic"], owners["replacement"], "Diagnostic lifetime was not retired")
    faults.require_exit(natural, owners["rebuilt"], "Rebuilt lifetime was not retired by its normal exit")
    for name, owner in owners.items():
        faults.require_exit(report["retirement"]["exits"][name], owner, f"Fixture survived retirement: {name}")


def verify_exit_output(capture, before):
    records, observed = closed_capture(capture)
    run = observed["scenario"]
    bindings = run["promptBindings"]
    require(set(bindings) == {"no-exception-output"}, "Exit output case must credit only the rendered output call")
    faults.verify_prompt_bindings(records, run)
    owner = run["lifetimes"]["original"]
    require({(row["pid"], row["birth"]) for row in observed["cleanup"]["observed"] if row["target"]}
            == {(owner["pid"], owner["createTime"])}, "Exit output proof belongs to a different process")
    faults.require_exit(run["naturalExit"], owner, "The original fixture did not exit before the read")
    faults.require_exit(run["retirement"]["exits"]["original"], owner, "Stop did not retire the original fixture")
    for name in ("Program.cs", f"{faults.FIXTURE}.csproj", f"{faults.FIXTURE}.dll"):
        require(sha256(before / name) == sha256(capture / "after" / name), "Exit output fixture changed")
    original = run["journals"]["original"]
    rows = faults.journal_rows(capture / Path(original["file"]).name, run["nonce"], owner, closed=True)
    require(rows == original["rows"] and tuple(row["phase"] for row in rows) == faults.EXIT_OUTPUT_PHASES,
            "Fixture did not emit its independently recorded exit diagnostic")

    def call(label, name, args=None):
        record = records[run["calls"][label]]
        requested(record, name, args)
        return record

    launch = call("launch", "start_debug")
    args = launch["request"]["params"]["arguments"]
    require(args["stop_at_entry"] is True and args["env"]["NCD043_FAULT_MODE"] == faults.EXIT_OUTPUT_CASE
            and args["env"]["NCD043_FAULT_NONCE"] == run["nonce"], "Wrong exit-output fixture launch")
    entry = records[run["checkpoints"]["original-entry"]["stateRequestId"]]
    requested(entry, "get_debug_state", {})
    faults.stop(tool_body(entry), "entry", owner["pid"])
    configured = call("active-filter-setup", "configure_exceptions", {"filters": ["all"]})
    setting = inspection.data(tool_body(configured), state="stopped")
    require(setting.get("configured") is True and setting.get("filters") == ["all"], "Exception filter was not active")
    resumed = call("resume-to-exit", "continue_execution", {})
    read = call("exit-output", "get_output", {})
    retired = call("retire", "stop_debug", {})
    order = (launch, entry, configured, resumed, read, retired)
    require(all(a["received"] < b["sent"] for a, b in zip(order, order[1:]))
            and read["request"]["id"] == bindings["no-exception-output"]["toolRequestId"]
            and retired["request"]["id"] == run["retirement"]["requestId"], "Output was not read after the witnessed exit")
    faults.require_exit_output_motion(tool_body(resumed), released=observed["side"] == "reference")
    faults.require_exit_output_text(tool_body(read), run["nonce"], rows)
    require(inspection.data(tool_body(retired), state="idle")["success"] is True, "Exit-output debugger did not retire")
    return {"recordedExamples": 1, "outcome": "exit-output-observed", "gaps": [], "identity": owner}


async def capture_remaining(checkout, work, output, adapter, peers, extra_env, selection):
    require(peers.keys() == SIDES, "Remaining console proof requires both already installed peers")
    result = {}
    for label, capture_case in (("movement", capture_movement), ("values", capture_values), ("trace", capture_trace),
                                (COUNT_CASE, capture_count)):
        if label not in selection:
            continue
        try:
            result[label] = await capture_case(checkout, work, output, adapter, peers)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            result[label] = {"stagingError": f"{type(error).__name__}: {error}"}
    result.update(await capture_builds(checkout, work, output, adapter, peers, extra_env, selection))
    for label, fixture, exercise, verify in (
        (faults.EXIT_OUTPUT_CASE, faults.FIXTURE, faults.exercise_exit_output, verify_exit_output),
        (query.CASE, query.FIXTURE, query.exercise, query.verify),
    ):
        if label not in selection:
            continue
        try:
            result[label] = await capture_mutable_fixture(
                checkout, work, output, adapter,
                {"candidate": peers["candidate"]} if label in NATIVE_ONLY_CASES else peers,
                label=label, fixture=fixture, exercise=exercise, extra_env=extra_env, verify=verify,
            )
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            result[label] = {"stagingError": f"{type(error).__name__}: {error}"}
    for label in faults.EPISODES:
        if label not in selection:
            continue
        try:
            result[label] = await capture_mutable_fixture(
                checkout, work, output, adapter,
                {"candidate": peers["candidate"]} if label == NULL_CASE else peers, label=label, fixture=faults.FIXTURE,
                exercise=partial(faults.exercise, episode=label), extra_env=extra_env, verify=verify_fault,
            )
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            result[label] = {"stagingError": f"{type(error).__name__}: {error}"}
    return result


def require_remaining(result, selection=CONSOLE_CASES):
    require(result.keys() == set(selection), "Missing or unexpected console journey outcomes")
    errors = []
    for label, pair_result in result.items():
        expected_sides = {"candidate"} if label in NATIVE_ONLY_CASES else SIDES
        if pair_result.keys() != expected_sides:
            errors.append(f"{label}: {pair_result.get('stagingError', 'missing peer evidence')}")
            continue
        for side, row in pair_result.items():
            if "error" in row:
                errors.append(f"{label}/{side}: {row['error']}")
            if label == NULL_CASE and (row.get("outcome") != "source-repaired" or row.get("gaps")):
                errors.append(f"{label}/{side}: no verified source repair: {row.get('gaps', [])}")
            if label == faults.EXIT_OUTPUT_CASE and row.get("outcome") != "exit-output-observed":
                errors.append(f"{label}/{side}: no verified post-exit output")
            if label == query.CASE and row.get("outcome") != "observed":
                errors.append(f"{label}/{side}: {row.get('outcome', 'no verified SQL result')}")
            if label == COUNT_CASE and (row.get("outcome") != "observed" or row.get("cleanup") != "clean"):
                errors.append(f"{label}/{side}: {row.get('outcome', 'inconclusive')}, cleanup={row.get('cleanup', 'unknown')}")
    require(not errors, "; ".join(errors))
