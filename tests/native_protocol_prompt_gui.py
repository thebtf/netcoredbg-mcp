"""Execute narrow rendered GUI examples on the two installed Windows peers."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import re
import time
from pathlib import Path

import psutil

from .native_inspection_runner import top_fixture_frame
from .native_pattern_actions_consumer import (
    BRANCH, FIELDS, LIST, RANGE, TOGGLE, PatternOracle, item_automation_id,
    primary_selection_observation, require_effect, require_receiver, toggle_result,
)
from .native_protocol_prompt_exception import MISTAKES, console_text, stop
from .native_provider_evidence import original_tool_pairs
from .native_replacement_verify import load, require, save, sha256
from .native_window_discovery_consumer import (
    Call, DecoyOracle, MARKERS, MARKER_ID, MARKER_TYPE, Oracle, Recorder, call,
    depth, find_facts, read_observation, require_fresh_pair, state, tree_facts, wait_for_phase,
)
from .native_window_read_pair import drained, run

SOURCE = Path(__file__).resolve().parent / "fixtures/ProviderAttachFixture/DiscoveryScene.cs"
MARKER = "// DEBUG_MISTAKES_DISPATCHER_BREAKPOINT"
METHOD = "SampleMistakesDispatcher"
OPT_IN = "NATIVE_DISCOVERY_MISTAKES_DISPATCHER"
SAMPLE = "pattern-sample"
HELD_SECONDS = 0.35
SECTIONS = {
    "## 1. Setting breakpoints before GUI window loads": (
        'start_debug(program="App.dll", ...)',
        'ui_get_window_tree()   # wait for window',
        'add_breakpoint(file="MainWindow.xaml.cs", line=10)',
    ),
    "## 10. Asking user to interact with paused app": (
        'get_debug_state()        # state=STOPPED',
        'continue_execution()     # resume app',
        '"Please click the Save button"',
    ),
}
TOOLS = ("start_debug", "ui_get_window_tree", "add_breakpoint", "get_debug_state", "continue_execution")


def anchors(exchange):
    lines, start = console_text(exchange, MISTAKES, "# Debugging Anti-Patterns")
    found = {}
    for heading, expected in SECTIONS.items():
        require(lines.count(heading) == 1 and lines.index(heading) >= start, f"missing or misplaced {heading}")
        start = lines.index(heading) + 1
        end = next((i for i in range(start, len(lines)) if lines[i].startswith("## ")), len(lines))
        blocks = [i for i in range(start, end) if lines[i] in ("WRONG:", "CORRECT:")]
        fences = [i for i in range(start, end) if lines[i] == "```"]
        require(len(blocks) == 2 and lines[blocks[0]] == "WRONG:" and lines[blocks[1]] == "CORRECT:"
                and len(fences) == 4 and blocks[0] < fences[0] < fences[1] < blocks[1]
                and fences[2:] == [blocks[1] + 1, blocks[1] + len(expected) + 2]
                and tuple(lines[fences[2] + 1:fences[3]]) == expected, f"altered CORRECT block: {heading}")
        for index in range(fences[2] + 1, fences[3]):
            match = re.fullmatch(r"(?P<literal>(?P<tool>[a-z_]+)\(.*\))(?: +#.*)?", lines[index])
            if match:
                found[match["tool"]] = {"promptRequestId": exchange["request"]["id"], "messageIndex": 0,
                                        "heading": heading, "block": "CORRECT", "line": index + 1, "column": 1,
                                        "renderedLine": lines[index], "literal": match["literal"]}
    require(tuple(found) == TOOLS, "wrong GUI prompt call sequence")
    return found


def source_line(source):
    locations = [i for i, line in enumerate(source.read_text(encoding="utf-8-sig").splitlines(), 1)
                 if line.strip() == f"_mistakesCompleted = sequence; {MARKER}"]
    require(len(locations) == 1, "dispatcher breakpoint is not a unique fixture statement")
    return locations[0]


def launch_arguments(program, oracle):
    return {"program": str(program), "cwd": str(program.parent), "pre_build": False, "stop_at_entry": False,
            "env": {"NATIVE_DISCOVERY_ORACLE_DIR": str(oracle), OPT_IN: "1"}}


def point_arguments(source):
    return {"file": str(source), "line": source_line(source)}


def owned_window(raw, observed):
    bound = state(raw, required=("main",))
    window = bound["windows"]["main"]
    require(observed["pid"] == bound["pid"] and observed["hwnd"] == window["hwnd"]
            and observed["visible"] is True and type(observed["thread"]) is int and observed["thread"] > 0
            and isinstance(observed["birth"], (int, float)) and observed["birth"] > 0
            and bound["started"].isdigit(), "fixture window did not match the independently observed live HWND")
    require(raw.get("post") is None and bound["input"]["count"] == 0, "fixture received scoped input")
    return bound


def require_foreign_window(raw, main):
    require(isinstance(raw, dict) and raw.get("visible") is True and raw.get("title") == "Discovery Decoy"
            and raw.get("marker", {}).get("text") == "Decoy marker"
            and type(raw.get("pid")) is int and raw["pid"] != main["pid"]
            and isinstance(raw.get("handle"), str) and raw["handle"] != main["windows"]["main"]["hwnd"],
            "window readiness was not observed alongside a distinct live decoy")


def observe_window(raw):
    return observe_hwnd(state(raw, required=("main",))["windows"]["main"]["hwnd"])


def observe_hwnd(hwnd):
    import ctypes
    from ctypes import wintypes

    user = ctypes.windll.user32
    owner = wintypes.DWORD()
    thread = user.GetWindowThreadProcessId(wintypes.HWND(int(hwnd)), ctypes.byref(owner))
    require(thread != 0 and owner.value > 0, "the fixture HWND no longer has a live owner")
    return {"hwnd": hwnd, "pid": owner.value, "thread": thread,
            "visible": bool(user.IsWindowVisible(wintypes.HWND(int(hwnd)))),
            "birth": psutil.Process(owner.value).create_time()}


def cursor(raw):
    sample = raw["mistakesDispatcher"]
    return raw["seq"], sample["entered"], sample["completed"]


def tree_ready(reply, main):
    facts = tree_facts(reply.body)
    require(reply.error is None and facts["count"] == 1, "window tree is not ready")
    root, = facts["roots"]
    require(root["title"] == main["title"] and root["automationId"] == main["automationId"]
            and root["markers"] == [{"automationId": MARKER_ID, "name": MARKERS["main"], "controlType": MARKER_TYPE}],
            "window tree did not return the independently owned root and marker")


def point_enabled(reply, point):
    require(reply.error is None and reply.body.get("verified") is True
            and reply.body.get("line") == point["line"]
            and os.path.normcase(reply.body.get("file", "")) == os.path.normcase(point["file"]),
            "the debugger did not verify the requested fixture breakpoint")


def stopped_at(reply, source, line):
    return top_fixture_frame(reply.envelope, lambda actual: actual == line, source,
                             lambda method: METHOD in method)


def require_resume(reply, top, source, line, thread):
    body = reply.envelope
    location = body.get("location") or {}
    require(reply.error is None and body.get("state") == "stopped" and body.get("reason") == "breakpoint"
            and body.get("timed_out") is False and body.get("thread_id") == thread
            and os.path.normcase(location.get("file") or "") == os.path.normcase(str(source))
            and location.get("line") == line and location.get("function") == top["name"],
            "continue did not terminate at the bounded second dispatcher breakpoint")


def replay(frames, witnesses, program, source, oracle, *, section_one_only=False):
    witnesses = [row for row in witnesses if row.get("label") != "main"]
    expected_labels = ["dispatcher-ready", "breakpoint-enabled"]
    if not section_one_only:
        expected_labels += ["dispatcher-held", "dispatcher-resumed"]
    require([row["label"] for row in witnesses[:len(expected_labels)]] == expected_labels
            and (section_one_only or len(witnesses) == len(expected_labels)), "missing dispatcher chronology")
    if section_one_only:
        witnesses = witnesses[:2]
        frames = frames[:witnesses[-1]["frameCount"]]
    raw = [json.loads(row["text"]) for row in frames]
    render, = [i for i, frame in enumerate(raw) if frames[i]["direction"] == "sent" and frame.get("method") == "prompts/get"]
    render_id = raw[render]["id"]
    rendered, = [i for i, frame in enumerate(raw) if i > render and frames[i]["direction"] == "received"
                 and frame.get("id") == render_id]
    bindings = anchors({"request": raw[render], "response": raw[rendered]})
    calls = []
    for pair in original_tool_pairs(frames).values():
        params = pair["request"]["params"]
        calls.append(Call(params["name"], params["arguments"], pair["request"], pair["response"]))
    require(len(calls) == 3 if section_one_only else len(calls) >= 6, "missing or extra GUI prompt calls")
    launch, tree, breakpoint = calls[:3]
    point = point_arguments(source)
    bound_calls = {}

    def bind(row, name, arguments):
        require(row.name == name and row.arguments == arguments, f"incorrect literal binding for {name}")
        bindings[name].update(toolRequestId=row.request["id"], params=row.request["params"])
        bound_calls[name] = row

    bind(launch, "start_debug", launch_arguments(program, oracle))
    bind(tree, "ui_get_window_tree", {})
    bind(breakpoint, "add_breakpoint", point)
    require(launch.error is None and launch.body.get("success") is True, "the installed fixture did not start")

    def position(row, direction):
        expected = row.request if direction == "sent" else row.response
        index, = [i for i, frame in enumerate(raw) if frame == expected and frames[i]["direction"] == direction]
        return index

    ready, enabled = witnesses[:2]
    require(rendered < position(launch, "sent") < position(launch, "received") < ready["frameCount"]
            <= position(tree, "sent") < position(tree, "received") < position(breakpoint, "sent")
            < position(breakpoint, "received") < enabled["frameCount"] <= len(frames),
            "the window tree did not precede the breakpoint on the wire")
    main = owned_window(ready["observation"], ready["window"])
    require_foreign_window(ready["decoy"], main)
    require(ready["sourceSha256"] == sha256(source) and ready["programSha256"] == sha256(program),
            "fixture source or assembly does not match the acquisition")
    for row, expected in zip(witnesses, ((1, 1, 1), (1, 1, 1), (2, 2, 1), (3, 3, 2))):
        fact = owned_window(row["observation"], row["window"])
        require(fact["started"] == main["started"] and row["window"] == ready["window"], "fixture lifetime changed")
        require(cursor(row["observation"]) == expected and row["observation"].get("rejections") == [],
                f"incorrect dispatcher completion at {row['label']}")
    tree_ready(tree, main["windows"]["main"])
    point_enabled(breakpoint, point)
    if section_one_only:
        return {name: bindings[name] for name in bound_calls}, bound_calls

    held, resumed = witnesses[2:]
    trailing = int(calls[-1].name == "stop_debug")
    motion = calls[3:len(calls) - trailing]
    require(len(motion) >= 3, "missing pause or resume call")
    paused, stack, resume = motion[-3:]
    require(all(row.name == "get_debug_state" and row.arguments == {} and row.error is None
                and row.envelope.get("state") == "running" for row in motion[:-3]), "unexpected preparation request")
    bind(paused, "get_debug_state", {})
    bind(resume, "continue_execution", {})
    require(stack.name == "get_call_stack" and stack.arguments == {}, "missing actual dispatcher stack")
    require(enabled["frameCount"] <= position(paused, "sent") < position(paused, "received")
            < position(stack, "sent") < position(stack, "received") < held["frameCount"]
            <= position(resume, "sent") < position(resume, "received") < resumed["frameCount"] <= len(frames),
            "pause and resumed dispatcher evidence are not in wire order")
    if trailing:
        end = calls[-1]
        require(resumed["frameCount"] <= position(end, "sent") and end.arguments == {}
                and end.error is None and end.body.get("success") is True,
                "the original stop did not retire the fixture after its resumed observation")
    require(held["queuedCommand"] == {"seq": 3, "action": SAMPLE}
            and held["heldNs"] >= int(HELD_SECONDS * 1_000_000_000), "no pending dispatcher command was held")
    require_fresh_pair(held["decoyBefore"], held["decoyAfter"], main)
    _, thread, _ = stop(paused.envelope, "breakpoint", pid=main["pid"])
    top = stopped_at(stack, source, point["line"])
    require_resume(resume, top, source, point["line"], thread)
    return bindings, bound_calls


class DispatcherOracle(Oracle):
    commands = (SAMPLE,)

    async def observe(self, sequence, completed):
        async with asyncio.timeout(15):
            while True:
                require(not (self.directory / "observation.json.failed.json").exists(), "dispatcher observation write failed")
                raw = read_observation(self.directory)
                if isinstance(raw, dict) and raw.get("seq", -1) >= sequence:
                    if cursor(raw) == (sequence, sequence, completed):
                        return raw
                    require(raw.get("seq") == sequence and raw["mistakesDispatcher"]["completed"] < completed,
                            "dispatcher callback advanced while stopped or skipped the required observation")
                await asyncio.sleep(0.05)


async def journey(wire, program, oracle_dir, decoy_dir, framework, side, *, source=SOURCE):
    require(framework == "wpf", "GUI prompt witness requires WPF")
    plan = anchors(await wire.call("prompts/get", MISTAKES))
    dispatcher = DispatcherOracle(oracle_dir)
    decoy = DecoyOracle(decoy_dir)
    witnesses = []

    def witness(label, raw, **facts):
        row = {"label": label, "frameCount": len(wire.frames), "observation": raw,
               "window": observe_window(raw), **facts}
        with (oracle_dir / "witnesses.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row) + "\n")
        witnesses.append(row)

    async def send(name, arguments=None):
        require(name in plan, "unbound GUI prompt call")
        return await call(wire, name, arguments)

    launch = await send("start_debug", launch_arguments(program, oracle_dir))
    require(launch.error is None and launch.body.get("success") is True, "the installed fixture did not start")
    await wait_for_phase(dispatcher, "main", required=("main",))
    warmup = dispatcher.send(SAMPLE)
    ready = await dispatcher.observe(warmup, warmup)
    _, foreign = await decoy.bracket()
    witness("dispatcher-ready", ready, sourceSha256=sha256(source), programSha256=sha256(program), decoy=foreign)
    main = owned_window(ready, witnesses[-1]["window"])
    require_foreign_window(foreign, main)
    tree_ready(await send("ui_get_window_tree"), main["windows"]["main"])
    point = point_arguments(source)
    point_enabled(await send("add_breakpoint", point), point)
    witness("breakpoint-enabled", await dispatcher.observe(warmup, warmup))

    held_seq = dispatcher.send(SAMPLE)
    await dispatcher.observe(held_seq, warmup)
    async with asyncio.timeout(15):
        while True:
            paused = await send("get_debug_state")
            if paused.envelope.get("state") == "stopped":
                break
            require(paused.error is None and paused.envelope.get("state") == "running", "unexpected state awaiting the dispatcher hit")
            await asyncio.sleep(0.05)
    stop(paused.envelope, "breakpoint", pid=main["pid"])
    stopped_at(await call(wire, "get_call_stack"), source, point["line"])
    decoy_before = await decoy.bracket()
    queued = dispatcher.send(SAMPLE)
    issued_ns = time.monotonic_ns()
    await asyncio.sleep(HELD_SECONDS)
    decoy_after = await decoy.bracket()
    require_fresh_pair(decoy_before, decoy_after, main)
    held = await dispatcher.observe(held_seq, warmup)
    witness("dispatcher-held", held, queuedCommand={"seq": queued, "action": SAMPLE},
            heldNs=time.monotonic_ns() - issued_ns, decoyBefore=decoy_before, decoyAfter=decoy_after)

    # The next callback acknowledges the resume and re-stops at the same point,
    # so the released blocking continue returns without an arbitrary timeout.
    await send("continue_execution")
    witness("dispatcher-resumed", await dispatcher.observe(queued, held_seq))
    bindings, calls = replay(wire.frames, witnesses, program, source, oracle_dir)
    recorder = Recorder(framework, side)
    for name, row in calls.items():
        anchor = bindings[name]
        recorder.record(f"tool:{name}", f"executed {anchor['heading']} CORRECT literal {anchor['literal']}",
                        {"section": anchor["heading"], "literal": anchor["literal"]}, [row])
    return recorder


DEBUG_GUI_PROMPT = {"name": "debug-gui"}
WINFORMS_HEADING = "## WinForms Differences"
WINDOW_BIRTH_TOLERANCE_SECONDS = 1
WINFORMS_STEPS = (
    ('ui_find_element(name="Save")', {"name": MARKERS["main"]}),
    ("ui_get_window_tree(max_depth=3)", {"max_depth": 3}),
)
WINFORMS_TOOLS = tuple(literal.split("(", 1)[0] for literal, _ in WINFORMS_STEPS)


def winforms_anchors(exchange):
    lines, start = console_text(exchange, DEBUG_GUI_PROMPT, "# Debugging WPF / Avalonia / WinForms Apps")
    require(lines.count(WINFORMS_HEADING) == 1 and lines.index(WINFORMS_HEADING) > start,
            "missing or misplaced WinForms Differences heading")
    start = lines.index(WINFORMS_HEADING) + 1
    end = next((i for i in range(start, len(lines)) if lines[i].startswith("## ")), len(lines))
    first = next((i for i in range(start, end) if re.match(r"^[0-9]+\. ", lines[i])), end)
    bindings = {}
    for offset, (literal, arguments) in enumerate(WINFORMS_STEPS):
        index = first + offset
        prefix = f"{offset + 1}. "
        require(index < end and lines[index].startswith(prefix + literal + " — "),
                f"missing or altered WinForms literal {literal}")
        name = WINFORMS_TOOLS[offset]
        bindings[name] = {"promptRequestId": exchange["request"]["id"], "messageIndex": 0,
                          "heading": WINFORMS_HEADING, "line": index + 1, "column": len(prefix) + 1,
                          "renderedLine": lines[index], "sourceLiteral": literal, "arguments": arguments}
    return bindings


def winforms_launch(program, oracle):
    return {"program": str(program), "cwd": str(program.parent), "pre_build": False, "stop_at_entry": False,
            "env": {"NATIVE_DISCOVERY_ORACLE_DIR": str(oracle)}}


def require_live_identity(window, pid, hwnd, started):
    birth = window["birth"]
    require(window["pid"] == pid and window["hwnd"] == hwnd and window["visible"] is True
            and type(window["thread"]) is int and window["thread"] > 0
            and isinstance(birth, (int, float)) and birth > 0 and started.isdecimal()
            and math.isclose(birth, (int(started) - 621355968000000000) / 10_000_000,
                             abs_tol=WINDOW_BIRTH_TOLERANCE_SECONDS, rel_tol=0),
            "the live HWND owner does not match the fixture birth")


def replay_winforms(frames, witnesses, program, oracle):
    samples = [row for row in witnesses if row.get("label") != "main"]
    require([row["label"] for row in samples] == ["winforms-before-reads", "winforms-after-reads"],
            "missing WinForms read brackets")
    before, after = samples
    raw = [json.loads(row["text"]) for row in frames]
    render, = [i for i, message in enumerate(raw) if frames[i]["direction"] == "sent"
               and message.get("method") == "prompts/get"]
    render_id = raw[render]["id"]
    rendered, = [i for i, message in enumerate(raw) if frames[i]["direction"] == "received"
                 and message.get("id") == render_id]
    bindings = winforms_anchors({"request": raw[render], "response": raw[rendered]})

    calls = []
    positions = []
    for pair in original_tool_pairs(frames).values():
        request, response = pair["request"], pair["response"]
        params = request["params"]
        calls.append(Call(params["name"], params["arguments"], request, response))
        sent, = [i for i, message in enumerate(raw) if frames[i]["direction"] == "sent" and message == request]
        received, = [i for i, message in enumerate(raw) if frames[i]["direction"] == "received" and message == response]
        positions.extend((sent, received))
    names = tuple(row.name for row in calls)
    expected = ("start_debug", *WINFORMS_TOOLS)
    require(names in (expected, (*expected, "stop_debug")), "unexpected WinForms prompt tool sequence")
    launch, found, tree = calls[:3]
    launch_sent, launch_reply, find_sent, find_reply, tree_sent, tree_reply = positions[:6]
    require(render < rendered < launch_sent < launch_reply < before["frameCount"]
            <= find_sent < find_reply < tree_sent < tree_reply < after["frameCount"] <= len(frames),
            "the original render, readiness and WinForms reads did not occur in order")
    require(launch.arguments == winforms_launch(program, oracle) and launch.error is None
            and launch.body.get("success") is True, "the installed peer did not launch the requested fixture")
    if len(calls) == 4:
        stop_call = calls[3]
        require(after["frameCount"] <= positions[6] < positions[7] and stop_call.arguments == {}
                and stop_call.error is None and stop_call.body.get("success") is True,
                "the runner did not stop after the WinForms reads")

    initial, settled = (owned_window(sample["observation"], sample["window"]) for sample in samples)
    require(initial == settled and before["window"] == after["window"], "the owned main window changed across the reads")
    main = settled["windows"]["main"]
    require_fresh_pair(before["decoy"], after["decoy"], settled)
    require(before["decoyWindow"] == after["decoyWindow"], "the live decoy window changed across the reads")
    for sample in samples:
        require_live_identity(sample["window"], settled["pid"], main["hwnd"], settled["started"])
        decoy = sample["decoy"][1]
        require_foreign_window(decoy, settled)
        require_live_identity(sample["decoyWindow"], decoy["pid"], decoy["handle"], decoy["processStartTicks"])
        require(sample["programSha256"] == sha256(program), "WinForms fixture bytes changed")

    marker = {"automationId": MARKER_ID, "name": main["marker"], "controlType": MARKER_TYPE}
    require(find_facts(found) == {"found": True, **marker}, "name lookup did not find the owned Main marker")
    tree_ready(tree, main)
    require(depth(tree.body["windows"][0]) <= 4, "the tree exceeded max_depth=3")
    for row in (found, tree):
        anchor = bindings[row.name]
        require(row.arguments == anchor["arguments"]
                and all(type(row.arguments[key]) is type(value) for key, value in anchor["arguments"].items()),
                f"incorrect WinForms literal binding for {row.name}")
        anchor.update(toolRequestId=row.request["id"], params=row.request["params"])
    return bindings, (found, tree)


async def winforms_journey(wire, program, oracle_dir, decoy_dir, framework, side):
    require(framework == "winforms", "WinForms prompt witness requires SmokeTestApp")
    plan = winforms_anchors(await wire.call("prompts/get", DEBUG_GUI_PROMPT))
    launch = await call(wire, "start_debug", winforms_launch(program, oracle_dir))
    require(launch.error is None and launch.body.get("success") is True, "the installed fixture did not start")
    await wait_for_phase(Oracle(oracle_dir), "main", required=("main",))
    decoy = DecoyOracle(decoy_dir)
    witnesses = []
    digest = sha256(program)

    async def witness(label):
        sample = await decoy.bracket()
        raw = read_observation(oracle_dir)
        row = {"label": label, "frameCount": len(wire.frames), "observation": raw,
               "window": observe_window(raw), "programSha256": digest,
               "decoy": sample, "decoyWindow": observe_hwnd(sample[1]["handle"])}
        with (oracle_dir / "witnesses.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row) + "\n")
        witnesses.append(row)

    await witness("winforms-before-reads")
    for name, anchor in plan.items():
        await call(wire, name, anchor["arguments"])
    await witness("winforms-after-reads")
    bindings, calls = replay_winforms(wire.frames, witnesses, program, oracle_dir)
    recorder = Recorder(framework, side)
    for row in calls:
        anchor = bindings[row.name]
        recorder.record(f"tool:{row.name}", f"called {row.name} from {anchor['heading']} with the recorded arguments",
                        {"section": anchor["heading"], "sourceLiteral": anchor["sourceLiteral"],
                         "arguments": row.arguments}, [row])
    return recorder


INVOKE_SOURCE = SOURCE.with_name("PatternScene.cs")
INVOKE_HEADING = "## UI Interaction While Debugging"
INVOKE_PREFIX = "| Activate button (preferred) | "
INVOKE_LABELS = ("wpf-invoke-before", "wpf-invoke-after")


def invoke_anchor(exchange):
    lines, title = console_text(exchange, DEBUG_GUI_PROMPT, "# Debugging WPF / Avalonia / WinForms Apps")
    require(lines.count(INVOKE_HEADING) == 1 and lines.index(INVOKE_HEADING) > title,
            "missing UI Interaction While Debugging heading")
    start = lines.index(INVOKE_HEADING) + 1
    end = next((i for i in range(start, len(lines)) if lines[i].startswith("## ")), len(lines))
    preferred = [i for i in range(start, end) if lines[i].startswith(INVOKE_PREFIX)]
    require(len(preferred) == 1, "missing or duplicated preferred button row")
    index, = preferred
    rendered = lines[index]
    match = re.fullmatch(r'(ui_invoke\(automation_id="(btnSave)"\)) — uses InvokePattern, no mouse \|',
                         rendered[len(INVOKE_PREFIX):])
    if match is None:
        raise ValueError(f'expected literal ui_invoke(automation_id="btnSave"); got {rendered!r}')
    return {"promptRequestId": exchange["request"]["id"], "messageIndex": 0, "heading": INVOKE_HEADING,
            "line": index + 1, "column": len(INVOKE_PREFIX) + 1, "renderedLine": rendered,
            "sourceLiteral": match[1], "arguments": {"automation_id": match[2]}}


def invoke_launch(program, oracle):
    launch = winforms_launch(program, oracle)
    launch["env"].update(NATIVE_DISCOVERY_PATTERNS="1", NATIVE_DISCOVERY_PROMPT_INVOKE="1")
    return launch


def replay_wpf_invoke(frames, witnesses, program, source, oracle, *, require_stop=True):
    samples = [row for row in witnesses if row.get("label") in INVOKE_LABELS]
    require(tuple(row["label"] for row in samples) == INVOKE_LABELS, "missing WPF invoke brackets")
    before, after = samples
    raw = [json.loads(row["text"]) for row in frames]
    renders = [i for i, row in enumerate(raw) if frames[i]["direction"] == "sent" and row.get("method") == "prompts/get"]
    require(len(renders) == 1, "expected one original debug-gui render request")
    render, = renders
    replies = [i for i, row in enumerate(raw) if frames[i]["direction"] == "received" and row.get("id") == raw[render]["id"]]
    require(len(replies) == 1, "expected one original debug-gui render response")
    rendered, = replies
    anchor = invoke_anchor({"request": raw[render], "response": raw[rendered]})
    calls = []
    order = []
    for pair in original_tool_pairs(frames).values():
        req, reply = pair["request"], pair["response"]
        params = req["params"]
        calls.append(Call(params["name"], params["arguments"], req, reply))
        order.extend(raw.index(message) for message in (req, reply))
    expected = ("start_debug", "ui_invoke", "stop_debug") if require_stop else ("start_debug", "ui_invoke")
    require(tuple(row.name for row in calls) == expected, "missing or extra WPF invoke journey calls")
    launch, invoked = calls[:2]
    require(render < rendered < order[0] < order[1] < before["frameCount"] <= order[2] < order[3]
            < after["frameCount"] <= len(frames), "render, invoke and receiver samples are not in wire order")
    require(launch.arguments == invoke_launch(program, oracle) and launch.error is None
            and launch.body.get("success") is True, "installed peer did not launch the literal Save receiver")
    if require_stop:
        stopped = calls[2]
        require(after["frameCount"] <= order[4] < order[5] and stopped.arguments == {} and stopped.error is None
                and stopped.body.get("success") is True and stopped.envelope.get("state") == "idle",
                "the original stop did not retire the WPF session")
    require(invoked.arguments == anchor["arguments"], "WPF invoke changed the rendered selector")
    body = invoked.body
    require(invoked.error is None and body.get("automationId") == anchor["arguments"]["automation_id"]
            and body.get("name") == "Save" and body.get("controlType") == "Button"
            and body.get("invoked") is True and body.get("method") == "InvokePattern", "unconfirmed Save InvokePattern reply")

    initial, settled = (owned_window(sample["observation"], sample["window"]) for sample in samples)
    require(all(initial[key] == settled[key] for key in ("pid", "started", "windows"))
            and before["window"] == after["window"], "the owned WPF receiver changed lifetime")
    require(before["decoyWindow"] == after["decoyWindow"], "the decoy changed lifetime")
    require_fresh_pair(before["decoy"], after["decoy"], initial)
    old_decoy, new_decoy = before["decoy"][1], after["decoy"][1]
    require(old_decoy.keys() == new_decoy.keys() and all(old_decoy[key] == new_decoy[key] for key in old_decoy
            if key not in ("seq", "sampledSeq")), "the independent decoy changed during WPF invoke")
    digests = (sha256(program), sha256(source))
    controls = []
    for expected_seq, sample in enumerate(samples, 1):
        observed, foreign = sample["observation"], sample["decoy"][1]
        require((sample["programSha256"], sample["sourceSha256"]) == digests, "WPF fixture bytes changed")
        require(observed["seq"] == expected_seq and not observed["rejections"], "missing fresh WPF receiver sample")
        require_live_identity(sample["window"], initial["pid"], initial["windows"]["main"]["hwnd"], initial["started"])
        require_foreign_window(foreign, initial)
        require_live_identity(sample["decoyWindow"], foreign["pid"], foreign["handle"], foreign["processStartTicks"])
        require(foreign.get("exitRequested") is False, "the decoy was not live during invoke")
        for key, fields in (("events", {"activated", "focus", "key", "mouse", "invoke"}), ("childEvents", {"focus", "mouse"})):
            counts = foreign.get(key)
            require(isinstance(counts, dict) and set(counts) == fields
                    and all(type(value) is int and value >= 0 for value in counts.values()), "missing live decoy counters")
        value = observed.get("patternControls")
        require(isinstance(value, dict) and set(value) == FIELDS
                and all(type(value[key]) is int and value[key] >= 0 for key in FIELDS if key.endswith("Count")),
                "missing live WPF pattern counters")
        controls.append(value)
    require(controls[0]["invokeCount"] == controls[0]["buttonPointerCount"] == 0, "WPF receiver was already used")
    require_effect(controls[0], controls[1], "ui_invoke")
    anchor.update(toolRequestId=invoked.request["id"], params=invoked.request["params"])
    return anchor, invoked


async def wpf_invoke_journey(wire, program, oracle_dir, decoy_dir, framework, side):
    require(framework == "wpf", "the prompt invoke witness requires ProviderAttachFixture")
    anchor = invoke_anchor(await wire.call("prompts/get", DEBUG_GUI_PROMPT))
    launch = await call(wire, "start_debug", invoke_launch(program, oracle_dir))
    require(launch.error is None and launch.body.get("success") is True, "the installed WPF fixture did not start")
    oracle, decoy = PatternOracle(oracle_dir, framework), DecoyOracle(decoy_dir)
    await wait_for_phase(oracle, "main", required=("main",))
    bound = state(read_observation(oracle_dir), required=("main",))
    digests = {"programSha256": sha256(program), "sourceSha256": sha256(INVOKE_SOURCE)}
    witnesses = []

    async def witness(label):
        raw = await oracle.snapshot(bound, wire.next_id)
        foreign = await decoy.bracket()
        sample = {"label": label, "frameCount": len(wire.frames), "observation": raw, "window": observe_window(raw),
                  "decoy": foreign, "decoyWindow": observe_hwnd(foreign[1]["handle"]), **digests}
        with (oracle_dir / "witnesses.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(sample) + "\n")
        witnesses.append(sample)

    await witness(INVOKE_LABELS[0])
    await call(wire, "ui_invoke", anchor["arguments"])
    await witness(INVOKE_LABELS[1])
    binding, invoked = replay_wpf_invoke(wire.frames, witnesses, program, INVOKE_SOURCE, oracle_dir, require_stop=False)
    recorder = Recorder(framework, side)
    recorder.record("tool:ui_invoke", "one InvokePattern activation of the rendered Save button without pointer-down",
                    {"literal": binding["sourceLiteral"], "arguments": invoked.arguments, "method": invoked.body["method"]}, [invoked])
    return recorder


def require_invoke_cleanup(processes, terminal, final_observation):
    require(drained(processes), "WPF prompt processes did not exit naturally")
    settled = terminal["observation"]
    require(all(final_observation.get(key) == settled[key] for key in ("pid", "processStartTicks", "seq", "patternControls")),
            "the final WPF observation changed after the terminal sample")
    main, decoy = terminal["window"], terminal["decoyWindow"]
    require(processes["decoy"]["pid"] == decoy["pid"] != processes["peer"]["pid"] != main["pid"],
            "cleanup belonged to a different peer or decoy")
    for role, observed in (("peer", main), ("decoy", decoy)):
        require(any(item["pid"] == observed["pid"] and item["birth"] == observed["birth"]
                    for item in processes[role]["inventory"]), f"{role} cleanup missed the sampled lifetime")


def wpf_prompt_capture(case, tools, journey):
    env = os.environ
    require(env.get("PARITY_STATE_CASE") == case, "wrong hosted WPF prompt selection")
    run("NCD-043", tools, journey, profiles=("primary",), frameworks=("wpf",))
    scratch = Path(env["PARITY_SCRATCH"]).resolve(strict=True)
    output = scratch / "read-diagnostic"
    program = scratch / "ProviderAttachFixture/ProviderAttachFixture.dll"
    stamp = load(output / "identity.json")
    expected = {"card": "NCD-043", "scope": "owned-reads", "journey": case,
                "sourceSha": env["GITHUB_SHA"], "runId": int(env["GITHUB_RUN_ID"]),
                "attempt": int(env["GITHUB_RUN_ATTEMPT"]), "jobId": int(env["PARITY_JOB_ID"]),
                "requestedProfiles": ["primary"], "requestedReferenceFrameworks": ["wpf"],
                "fixtureDigests": {"wpf": sha256(program)}}
    require(all(stamp.get(key) == value for key, value in expected.items()), "WPF prompt evidence belongs to another run")
    for side in ("reference", "candidate"):
        label = f"wpf-{side}"
        frames = load(output / f"{label}-wire.json")
        with (output / f"{label}-fixture-witnesses.jsonl").open(encoding="utf-8") as journal:
            samples = [json.loads(line) for line in journal]
        oracle = scratch / "installed-read" / f"primary-wpf-{side}" / "fixture"
        yield side, output, stamp, frames, samples, program, oracle


def run_wpf_invoke():
    for side, output, stamp, frames, samples, program, oracle in wpf_prompt_capture(
        "prompt-wpf-invoke", ("ui_invoke",), wpf_invoke_journey,
    ):
        label = f"wpf-{side}"
        binding, _ = replay_wpf_invoke(frames, samples, program, INVOKE_SOURCE, oracle)
        terminal = next(sample for sample in samples if sample["label"] == INVOKE_LABELS[-1])
        require_invoke_cleanup(load(output / f"{label}-processes.json"), terminal,
                               load(output / f"{label}-observation.json"))
        save(output / f"{label}-prompt-invoke.json", {"identity": stamp, "binding": binding})


PROVIDER_CASE = "prompt-wpf-provider"
RANGE_HEADING = "### Worked example B: Set slider value with out-of-range handling"
PROVIDER_EXAMPLES = (
    ("toggle", "ui_toggle", 'ui_toggle(automation_id="chkEnabled")', "| Toggle checkbox | ",
     {"automation_id": TOGGLE}),
    ("expand", "ui_expand", 'ui_expand(automation_id="CharactersTreeRoot")', "| Expand tree node | ",
     {"automation_id": BRANCH}),
    ("collapse", "ui_collapse", 'ui_collapse(automation_id="CharactersTreeRoot")', "| Collapse tree node | ",
     {"automation_id": BRANCH}),
    ("select", "ui_select_items", 'ui_select_items(automation_id="grid", indices=[0,1,2])', "| Select rows | ",
     {"automation_id": LIST, "indices": [0, 1, 2]}),
    ("in-range", "ui_set_value", 'ui_set_value(automation_id="DurationSlider", value=75.0)', "result = ",
     {"automation_id": RANGE, "value": 3.5}),
    ("out-of-range", "ui_set_value", 'ui_set_value(automation_id="DurationSlider", value=200.0)', "result = ",
     {"automation_id": RANGE, "value": 11}),
)
PROVIDER_TOOLS = tuple(dict.fromkeys(tool for _, tool, *_ in PROVIDER_EXAMPLES))
PROVIDER_LABELS = ("wpf-provider-ready", "wpf-provider-qualified", *(
    f"wpf-provider-after-{action}" for action, *_ in PROVIDER_EXAMPLES
))
PROVIDER_PROBES = (
    *(({"automation_id": ident}, ident, control, pattern) for ident, control, pattern in (
        (TOGGLE, "CheckBox", "Toggle"), (BRANCH, "TreeItem", "ExpandCollapse"),
        (RANGE, "Slider", "RangeValue"),
    )),
    *(({"name": f"Pattern item {index}", "control_type": "ListItem", "root_id": LIST},
       item_automation_id("wpf", index), "ListItem", "SelectionItem") for index in range(3)),
)


def provider_anchors(exchange):
    lines, title = console_text(exchange, DEBUG_GUI_PROMPT, "# Debugging WPF / Avalonia / WinForms Apps")

    def locate(heading, prefix, literal):
        require(lines.count(heading) == 1 and lines.index(heading) > title, f"missing or duplicated {heading}")
        start = lines.index(heading) + 1
        end = next((i for i in range(start, len(lines)) if lines[i].startswith(("## ", "### "))), len(lines))
        expected = prefix + literal
        matches = [i for i in range(start, end) if lines[i] == expected or
                   (prefix.startswith("| ") and lines[i].startswith((expected + " |", expected + " — ")))]
        require(len(matches) == 1, f"missing, altered or duplicated {literal} in {heading}")
        index, = matches
        return {"promptRequestId": exchange["request"]["id"], "messageIndex": 0,
                "heading": heading, "line": index + 1, "column": len(prefix) + 1,
                "renderedLine": lines[index], "sourceLiteral": literal}

    bindings = {}
    for action, tool, literal, prefix, arguments in PROVIDER_EXAMPLES:
        heading = RANGE_HEADING if prefix == "result = " else INVOKE_HEADING
        anchors = [locate(heading, prefix, literal)]
        if action == "in-range":
            anchors.append(locate(INVOKE_HEADING, "| Set slider value | ", literal))
        bindings[action] = {"tool": tool, "arguments": arguments, "anchors": anchors}
    pending = [locate(INVOKE_HEADING, prefix, literal) for prefix, literal in (
        ("| Read clipboard | ", "ui_clipboard_read()"), ("| Write clipboard | ", 'ui_clipboard_write(text="hello")'),
    )]
    return bindings, pending


def provider_launch(program, oracle):
    launch = winforms_launch(program, oracle)
    launch["env"].update(NATIVE_DISCOVERY_PATTERNS="1", NATIVE_DISCOVERY_PATTERN_EDGES="1")
    return launch


def require_provider_probe(reply, expected):
    arguments, ident, control, pattern = expected
    body = reply.body
    require(reply.name == "ui_find_element" and reply.arguments == arguments and reply.error is None
            and body.get("found") is True and body.get("automationId") == ident and body.get("controlType") == control
            and ("name" not in arguments or body.get("name") == arguments["name"])
            and isinstance(body.get("patterns"), list) and pattern in body["patterns"],
            f"unqualified {ident}/{pattern}; refusing possible physical input")


def require_provider_controls(sample):
    controls = sample["observation"]["patternControls"]
    require(set(controls) == FIELDS | {"edges"}
            and all(type(controls[key]) is int and controls[key] >= 0 for key in FIELDS if key.endswith("Count"))
            and type(controls["checked"]) is bool and type(controls["expanded"]) is bool
            and type(controls["value"]) in (int, float) and isinstance(controls["selected"], list)
            and all(type(index) is int for index in controls["selected"]), "missing real provider receiver counters")
    edges = controls["edges"]
    require(isinstance(edges, dict) and all(type(edges.get(key)) is int and edges[key] == 0
                                          for key in ("pointerDown", "keyDown")), "physical input reached the fixture")
    return controls


def require_provider_baseline(controls):
    require(controls["checked"] is False and controls["expanded"] is False and controls["selected"] == []
            and controls["value"] == 0 and all(controls[key] == 0 for key in FIELDS if key.endswith("Count")),
            "the provider fixture was not in its unused initial state")


def provider_effect(action, binding, reply, before, after, side):
    tool, arguments = binding["tool"], binding["arguments"]
    require(reply.name == tool and reply.arguments == arguments
            and all(type(reply.arguments[key]) is type(value) for key, value in arguments.items())
            and reply.error is None, f"incorrect literal binding or failed {action}: {reply.envelope}")
    if action in ("toggle", "expand", "collapse"):
        require_effect(before, after, tool)
        if action == "toggle":
            return toggle_result(reply.body, after)
        result = {"expanded" if action == "expand" else "collapsed": True,
                  "automation_id": BRANCH, "was_already": False}
        require(reply.body.get("automation_id") == BRANCH and reply.body.get("was_already") is False
                and reply.body.get("expanded" if action == "expand" else "collapsed") is True,
                f"wrong {action} result: {reply.body}")
        return result
    if action == "select":
        require(all(type(index) is int for index in reply.arguments["indices"]), "non-integer prompt selection index")
        return primary_selection_observation(reply, before, after, arguments["indices"], "replace", side,
                                             legacy_winforms=False)
    accepted = action == "in-range"
    result = {"set": accepted, "automation_id": RANGE, "minimum": 0, "maximum": 10}
    result.update({"value": arguments["value"]} if accepted else {"reason": "value 11 out of range [0..10]"})
    require(reply.body == result and reply.body["set"] is accepted, f"wrong range result: {reply.body}")
    require_receiver(before, after, "value", "valueChangedCount", arguments["value"] if accepted else before["value"])
    return result


def require_provider_sample(sample, baseline, previous, sequence, digests):
    raw, live = sample["observation"], sample["window"]
    main = owned_window(raw, live)
    require(live == baseline["window"] and raw["processStartTicks"] == baseline["observation"]["processStartTicks"]
            and raw["seq"] == sequence and not raw["rejections"],
            "missing fresh sample of the original WPF lifetime")
    require_live_identity(live, main["pid"], main["windows"]["main"]["hwnd"], main["started"])
    require(all(sample.get(key) == digest for key, digest in digests.items()), "WPF fixture bytes changed")
    seq, foreign = sample["decoy"]
    require(seq == sequence and foreign["seq"] == foreign["sampledSeq"] == seq
            and foreign["exitRequested"] is False and sample["decoyWindow"] == baseline["decoyWindow"],
            "missing fresh sample of the original decoy lifetime")
    require_foreign_window(foreign, main)
    require_live_identity(sample["decoyWindow"], foreign["pid"], foreign["handle"], foreign["processStartTicks"])
    for key, fields in (("events", {"activated", "focus", "key", "mouse", "invoke"}), ("childEvents", {"focus", "mouse"})):
        counts = foreign.get(key)
        require(isinstance(counts, dict) and set(counts) == fields
                and all(type(value) is int and value >= 0 for value in counts.values()), "missing live decoy counters")
    if previous is not None:
        require_fresh_pair(previous["decoy"], sample["decoy"], main)
        old = previous["decoy"][1]
        require(old.keys() == foreign.keys() and all(old[key] == foreign[key] for key in old
                if key not in ("seq", "sampledSeq")), "the decoy changed during a provider action")
    return require_provider_controls(sample)


def replay_wpf_provider(frames, witnesses, program, source, oracle, side):
    samples = [row for row in witnesses if row.get("label") in PROVIDER_LABELS]
    require(tuple(row["label"] for row in samples) == PROVIDER_LABELS, "missing WPF provider action brackets")
    raw = [json.loads(row["text"]) for row in frames]

    def position(message, direction):
        index, = [i for i, row in enumerate(raw) if row == message and frames[i]["direction"] == direction]
        return index

    render, = [row for i, row in enumerate(raw) if frames[i]["direction"] == "sent" and row.get("method") == "prompts/get"]
    rendered, = [row for i, row in enumerate(raw) if frames[i]["direction"] == "received" and row.get("id") == render["id"]]
    bindings, pending = provider_anchors({"request": render, "response": rendered})
    calls = []
    positions = []
    for pair in original_tool_pairs(frames).values():
        request, response = pair["request"], pair["response"]
        params = request["params"]
        calls.append(Call(params["name"], params["arguments"], request, response))
        positions.append((position(request, "sent"), position(response, "received")))
    expected = ("start_debug", *("ui_find_element" for _ in PROVIDER_PROBES),
                *(binding["tool"] for binding in bindings.values()), "stop_debug")
    require(tuple(reply.name for reply in calls) == expected, "missing or extra WPF provider calls")
    counts = [sample["frameCount"] for sample in samples]
    require(position(render, "sent") < position(rendered, "received") < positions[0][0] < positions[0][1] < counts[0]
            and counts[-1] <= positions[-1][0] < positions[-1][1] < len(frames),
            "the render, launch and stop did not bracket the WPF provider journey")
    launch, stopped = calls[0], calls[-1]
    require(launch.arguments == provider_launch(program, oracle) and launch.error is None
            and launch.body.get("success") is True and stopped.arguments == {} and stopped.error is None
            and stopped.body.get("success") is True and stopped.envelope.get("state") == "idle",
            "the original launch/stop did not establish and retire the provider session")
    first_action = 1 + len(PROVIDER_PROBES)
    next_frame = counts[0]
    for i, expected_probe in enumerate(PROVIDER_PROBES, 1):
        sent, received = positions[i]
        require(next_frame <= sent < received < counts[1], "provider qualification was not complete before mutation")
        require_provider_probe(calls[i], expected_probe)
        next_frame = received + 1

    digests = {"programSha256": sha256(program), "sourceSha256": sha256(source)}
    controls = [require_provider_sample(sample, samples[0], samples[i - 1] if i else None, i + 1, digests)
                for i, sample in enumerate(samples)]
    require_provider_baseline(controls[0])
    require(controls[1] == controls[0], "provider probes affected the fixture")
    for i, (action, binding) in enumerate(bindings.items(), 1):
        offset = first_action + i - 1
        sent, received = positions[offset]
        require(counts[i] <= sent < received < counts[i + 1], f"missing receiver chronology for {action}")
        reply = calls[offset]
        before, after = controls[i:i + 2]
        facts = provider_effect(action, binding, reply, before, after, side)
        binding.update(toolRequestId=reply.request["id"], params=reply.request["params"],
                       beforeSeq=samples[i]["observation"]["seq"], afterSeq=samples[i + 1]["observation"]["seq"],
                       effect=facts)
    return {"actions": bindings, "pendingClipboard": pending,
            "qualificationRequestIds": [reply.request["id"] for reply in calls[1:first_action]]}, samples[-1]


async def wpf_provider_journey(wire, program, oracle_dir, decoy_dir, framework, side):
    require(framework == "wpf", "the prompt provider witness requires ProviderAttachFixture")
    plan, _ = provider_anchors(await wire.call("prompts/get", DEBUG_GUI_PROMPT))
    launch = await call(wire, "start_debug", provider_launch(program, oracle_dir))
    require(launch.error is None and launch.body.get("success") is True, "the installed WPF fixture did not start")
    oracle, decoy = PatternOracle(oracle_dir, framework, edges=True), DecoyOracle(decoy_dir)
    bound = await wait_for_phase(oracle, "main", required=("main",))
    digests = {"programSha256": sha256(program), "sourceSha256": sha256(INVOKE_SOURCE)}
    witnesses = []

    async def witness():
        raw = await oracle.snapshot(bound, wire.next_id)
        foreign = await decoy.bracket()
        index = len(witnesses)
        sample = {"label": PROVIDER_LABELS[index], "frameCount": len(wire.frames), "observation": raw,
                  "window": observe_window(raw), "decoy": foreign, "decoyWindow": observe_hwnd(foreign[1]["handle"]), **digests}
        with (oracle_dir / "witnesses.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(sample) + "\n")
        previous = witnesses[-1] if witnesses else None
        witnesses.append(sample)
        return require_provider_sample(sample, witnesses[0], previous, index + 1, digests)

    initial = await witness()
    require_provider_baseline(initial)
    probes = []
    for probe in PROVIDER_PROBES:
        reply = await call(wire, "ui_find_element", probe[0])
        require_provider_probe(reply, probe)
        probes.append(reply)
    current = await witness()
    require(current == initial, "provider probes affected the fixture")
    recorder = Recorder(framework, side)
    recorder.record("tool:ui_find_element", "the required provider capabilities were qualified before mutation",
                    {"capabilities": [{"automationId": ident, "controlType": control, "pattern": pattern}
                                      for _, ident, control, pattern in PROVIDER_PROBES]}, probes)
    results = {tool: [] for tool in PROVIDER_TOOLS}
    for action, binding in plan.items():
        reply = await call(wire, binding["tool"], binding["arguments"])
        observed = await witness()
        facts = provider_effect(action, binding, reply, current, observed, side)
        results[reply.name].append((reply, facts))
        current = observed
    for tool, rows in results.items():
        recorder.record(f"tool:{tool}", "rendered provider action confirmed by the owned WPF receiver",
                        {"effects": [facts for _, facts in rows]}, [reply for reply, _ in rows])
    return recorder


def run_wpf_provider():
    for side, output, stamp, frames, samples, program, oracle in wpf_prompt_capture(
        PROVIDER_CASE, (*PROVIDER_TOOLS, "ui_find_element"), wpf_provider_journey,
    ):
        label = f"wpf-{side}"
        proof, terminal = replay_wpf_provider(frames, samples, program, INVOKE_SOURCE, oracle, side)
        require_invoke_cleanup(load(output / f"{label}-processes.json"), terminal,
                               load(output / f"{label}-observation.json"))
        closed = load(output / f"{label}-decoy.json")
        decoy = terminal["decoy"][1]
        require(closed.get("exitRequested") is True and closed.get("visible") is False
                and all(closed.get(key) == decoy[key] for key in ("pid", "processStartTicks", "sampledSeq")),
                "the sampled decoy did not acknowledge normal retirement")
        save(output / f"{label}-prompt-provider.json", {"identity": stamp, **proof})


def main():
    parser = argparse.ArgumentParser()
    selections = parser.add_mutually_exclusive_group()
    selections.add_argument("--winforms-navigation", action="store_true")
    selections.add_argument("--wpf-invoke", action="store_true")
    selections.add_argument("--wpf-provider", action="store_true")
    args = parser.parse_args()
    if args.winforms_navigation:
        run("NCD-043", WINFORMS_TOOLS, winforms_journey, profiles=("primary",), frameworks=("winforms",))
    elif args.wpf_invoke:
        run_wpf_invoke()
    elif args.wpf_provider:
        run_wpf_provider()
    else:
        run("NCD-043", TOOLS, journey, profiles=("primary",), frameworks=("wpf",))


if __name__ == "__main__":
    main()
