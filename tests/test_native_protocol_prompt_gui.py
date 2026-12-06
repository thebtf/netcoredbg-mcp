import copy
import json

import pytest

from . import native_protocol_prompt_gui as gui
from .test_native_window_focus_consumer import observation

PROMPT = '''# Debugging Anti-Patterns

## 1. Setting breakpoints before GUI window loads

WRONG:
```
start_debug(program="App.dll", ...)
add_breakpoint(file="MainWindow.xaml.cs", line=10)
```

CORRECT:
```
start_debug(program="App.dll", ...)
ui_get_window_tree()   # wait for window
add_breakpoint(file="MainWindow.xaml.cs", line=10)
```

## 2. Unrelated

CORRECT:
```
ui_click_annotated(element_id=1)
```

## 10. Asking user to interact with paused app

WRONG:
```
"Please click the Save button in the app"
```

CORRECT:
```
get_debug_state()        # state=STOPPED
continue_execution()     # resume app
"Please click the Save button"
```
'''


def prompt_exchange(text=PROMPT):
    return {
        "request": {"jsonrpc": "2.0", "id": 1, "method": "prompts/get", "params": {"name": "debug-mistakes"}},
        "response": {"jsonrpc": "2.0", "id": 1, "result": {"messages": [
            {"role": "user", "content": {"type": "text", "text": text}},
        ]}},
    }


def test_original_correct_calls_ignore_unrelated_ui_and_user_prose():
    anchors = gui.anchors(prompt_exchange())
    assert [(key, PROMPT.splitlines()[anchor["line"] - 1]) for key, anchor in anchors.items()] == [
        ("start_debug", 'start_debug(program="App.dll", ...)'),
        ("ui_get_window_tree", 'ui_get_window_tree()   # wait for window'),
        ("add_breakpoint", 'add_breakpoint(file="MainWindow.xaml.cs", line=10)'),
        ("get_debug_state", 'get_debug_state()        # state=STOPPED'),
        ("continue_execution", 'continue_execution()     # resume app'),
    ]


@pytest.mark.parametrize("text", [
    PROMPT.replace('ui_get_window_tree()   # wait for window\n', '', 1),
    PROMPT.replace('"Please click the Save button"', 'ui_click(name="Save")'),
    PROMPT.replace('get_debug_state()        # state=STOPPED', 'get_debug_state()        # state=RUNNING'),
])
def test_altered_correct_example_is_not_executable_evidence(text):
    with pytest.raises(ValueError, match="altered CORRECT block"):
        gui.anchors(prompt_exchange(text))


def fixtures(tmp_path):
    oracle = tmp_path / "oracle"
    program = tmp_path / "ProviderAttachFixture.dll"
    program.write_bytes(b"owned fixture identity")
    source = tmp_path / "DiscoveryScene.cs"
    source.write_text(f"_mistakesCompleted = sequence; {gui.MARKER}\n", encoding="utf-8")
    point = gui.point_arguments(source)
    frames = []

    def append(exchange):
        frames.extend({"direction": direction, "text": json.dumps(exchange[kind]) + "\n"}
                      for direction, kind in (("sent", "request"), ("received", "response")))

    def tool(name, args, payload):
        ident = len(frames) // 2 + 1
        append({
            "request": {"jsonrpc": "2.0", "id": ident, "method": "tools/call", "params": {"name": name, "arguments": args}},
            "response": {"jsonrpc": "2.0", "id": ident, "result": {"content": [
                {"type": "text", "text": json.dumps(payload)},
            ]}},
        })

    base = observation()
    base["input"] = {"count": 0}
    main = base["windows"][0]
    thread = 50
    window = {"pid": base["pid"], "hwnd": main["handle"], "thread": thread, "birth": 1700000000, "visible": True}

    def witness(label, entered, completed, **extra):
        fact = copy.deepcopy(base)
        fact.update(seq=entered, mistakesDispatcher={"entered": entered, "completed": completed})
        return {"label": label, "observation": fact, "window": dict(window), "frameCount": len(frames), **extra}

    def decoy(seq):
        return seq, {"seq": seq, "sampledSeq": seq, "pid": base["pid"] + 1,
                     "handle": str(int(main["handle"]) + 1), "processStartTicks": "639000000000000000",
                     "visible": True, "title": "Discovery Decoy", "marker": {"text": "Decoy marker"}}

    append(prompt_exchange())
    tool("start_debug", gui.launch_arguments(program, oracle), {"data": {"success": True}})
    ready = witness("dispatcher-ready", 1, 1, programSha256=gui.sha256(program), sourceSha256=gui.sha256(source), decoy=decoy(1)[1])
    marker = dict(main["marker"])
    tool("ui_get_window_tree", {}, {"count": 1, "windows": [
        {"name": main["title"], "automationId": main["automationId"], "children": [marker],
         "rect": {"width": 520, "height": 320}},
    ]})
    tool("add_breakpoint", point, {"state": "running", "data": {**point, "verified": True}})
    enabled = witness("breakpoint-enabled", 1, 1)
    tool("get_debug_state", {}, {"state": "running"})
    tool("get_debug_state", {}, {"state": "stopped", "data": {
        "state": "stopped", "debuggeePid": base["pid"], "stopReason": "breakpoint", "currentThreadId": thread, "lastStopAt": 100,
    }})
    method = f"ProviderAttachFixture.DiscoveryScene.{gui.METHOD}()"
    tool("get_call_stack", {}, {"state": "stopped", "data": {"frames": [{"source": str(source), "line": point["line"], "name": method}]}})
    held = witness("dispatcher-held", 2, 1, heldNs=500_000_000, queuedCommand={"seq": 3, "action": gui.SAMPLE},
                   decoyBefore=decoy(2), decoyAfter=decoy(3))
    tool("continue_execution", {}, {"state": "stopped", "reason": "breakpoint", "thread_id": thread, "timed_out": False,
                                    "location": {**point, "function": method}})
    resumed = witness("dispatcher-resumed", 3, 2)
    tool("stop_debug", {}, {"state": "idle", "data": {"success": True}})
    return frames, [ready, enabled, held, resumed], program, source, oracle


def test_replay_binds_only_executed_literals_to_original_request_ids(tmp_path):
    anchors, _ = gui.replay(*fixtures(tmp_path))
    assert {tool: row["toolRequestId"] for tool, row in anchors.items()} == {
        "start_debug": 2, "ui_get_window_tree": 3, "add_breakpoint": 4, "get_debug_state": 6, "continue_execution": 8,
    }


def test_readiness_replays_even_when_the_following_resume_evidence_is_missing(tmp_path):
    frames, witnesses, *paths = fixtures(tmp_path)
    frames.pop()
    bindings, _ = gui.replay(frames, witnesses[:2], *paths, section_one_only=True)
    assert {tool: row["toolRequestId"] for tool, row in bindings.items()} == {
        "start_debug": 2, "ui_get_window_tree": 3, "add_breakpoint": 4,
    }


@pytest.mark.parametrize("bad", [
    "late-tree", "foreign-window", "early-completion", "stale-after", "wrong-source",
    "no-marker", "no-verified-breakpoint", "different-thread", "stale-decoy",
])
def test_replay_rejects_evidence_without_required_gui_effect(tmp_path, bad):
    frames, witnesses, *paths = fixtures(tmp_path)
    ready, _, held, resumed = witnesses

    def payload(index, update):
        reply = json.loads(frames[index]["text"])
        content, = reply["result"]["content"]
        data = json.loads(content["text"])
        update(data)
        content["text"] = json.dumps(data)
        frames[index]["text"] = json.dumps(reply) + "\n"

    if bad == "late-tree":
        frames[4:8] = [*frames[6:8], *frames[4:6]]
    elif bad == "foreign-window":
        ready["window"]["pid"] += 1
    elif bad == "early-completion":
        held["observation"]["mistakesDispatcher"]["completed"] = 2
    elif bad == "stale-after":
        resumed["observation"] = held["observation"]
    elif bad == "wrong-source":
        payload(13, lambda data: data["data"]["frames"][0].update(source="DifferentScene.cs"))
    elif bad == "no-marker":
        payload(5, lambda data: data["windows"][0].update(children=[]))
    elif bad == "no-verified-breakpoint":
        payload(7, lambda data: data["data"].update(verified=False))
    elif bad == "different-thread":
        payload(15, lambda data: data.update(thread_id=51))
    elif bad == "stale-decoy":
        held["decoyAfter"] = held["decoyBefore"]
    with pytest.raises(ValueError):
        gui.replay(frames, witnesses, *paths)


WINFORMS_PROMPT = '''# Debugging WPF / Avalonia / WinForms Apps

## WinForms Differences

When element search fails by automationId, try:
1. ui_find_element(name="Save") — by visible text/AccessibleName
2. ui_get_window_tree(max_depth=3) — inspect what's actually in the tree
3. ui_take_annotated_screenshot() — see elements visually with IDs

## Debugging Intelligence Tools
'''


def winforms_evidence(tmp_path, *, with_notice=False):
    from .native_protocol_content import NOTICE

    program = tmp_path / "SmokeTestApp.dll"
    program.write_bytes(b"owned WinForms fixture")
    oracle = tmp_path / "fixture"
    fixture = observation()
    fixture["input"] = {"count": 0}
    root, = fixture["windows"]
    marker = root["marker"]
    main = {"pid": fixture["pid"], "hwnd": root["handle"], "thread": 10, "birth": 1664403200.0, "visible": True}
    foreign = {"pid": 4243, "hwnd": "70003", "thread": 11, "birth": 1664403201.0, "visible": True}
    decoy = {"pid": 4243, "handle": "70003", "processStartTicks": "638000000010000000",
             "title": "Discovery Decoy", "visible": True, "exitRequested": False, "marker": {"text": "Decoy marker"}}
    exchange = prompt_exchange((NOTICE if with_notice else "") + WINFORMS_PROMPT)
    exchange["request"]["params"]["name"] = "debug-gui"
    frames = []

    def append(request, response):
        frames.extend({"direction": direction, "text": json.dumps(message)}
                      for direction, message in (("sent", request), ("received", response)))

    def tool(name, args, result):
        ident = len(frames) // 2 + 1
        append({"jsonrpc": "2.0", "id": ident, "method": "tools/call", "params": {"name": name, "arguments": args}},
               {"jsonrpc": "2.0", "id": ident, "result": {"content": [{"type": "text", "text": json.dumps(result)}]}})

    def sample(label, seq):
        return {"label": label, "observation": copy.deepcopy(fixture), "window": dict(main), "frameCount": len(frames),
                "programSha256": gui.sha256(program), "decoyWindow": dict(foreign),
                "decoy": [seq, {**decoy, "seq": seq, "sampledSeq": seq}]}

    append(exchange["request"], exchange["response"])
    tool("start_debug", {"program": str(program), "cwd": str(tmp_path), "pre_build": False, "stop_at_entry": False,
                         "env": {"NATIVE_DISCOVERY_ORACLE_DIR": str(oracle)}}, {"data": {"success": True}})
    before = sample("winforms-before-reads", 1)
    tool("ui_find_element", {"name": "Main marker"}, {"found": True, **marker})
    tool("ui_get_window_tree", {"max_depth": 3}, {"count": 1, "windows": [
        {"name": root["title"], "automationId": root["automationId"], "children": [marker],
         "rect": {"width": 520, "height": 320}},
    ]})
    after = sample("winforms-after-reads", 2)
    tool("stop_debug", {}, {"state": "idle", "data": {"success": True}})
    return frames, [before, after], program, oracle


@pytest.mark.parametrize("with_notice", [False, True])
def test_winforms_navigation_binds_only_the_first_two_rendered_operations(tmp_path, with_notice):
    frames, witnesses, *paths = winforms_evidence(tmp_path, with_notice=with_notice)
    bindings, calls = gui.replay_winforms(frames, witnesses, *paths)
    rendered = json.loads(frames[1]["text"])["result"]["messages"][0]["content"]["text"].splitlines()
    assert [(anchor["promptRequestId"], anchor["toolRequestId"], anchor["params"]["arguments"],
             anchor["sourceLiteral"]) for anchor in bindings.values()] == [
        (1, 3, {"name": "Main marker"}, 'ui_find_element(name="Save")'),
        (1, 4, {"max_depth": 3}, "ui_get_window_tree(max_depth=3)"),
    ]
    assert [call.request["id"] for call in calls] == [3, 4]
    assert all(anchor["sourceLiteral"] == rendered[anchor["line"] - 1][anchor["column"] - 1:].split(" — ")[0]
               for anchor in bindings.values())


def test_winforms_birth_samples_allow_subsecond_precision_difference(tmp_path):
    frames, witnesses, *paths = winforms_evidence(tmp_path)
    for witness in witnesses:
        witness["window"]["birth"] += 0.25
        witness["decoyWindow"]["birth"] -= 0.25
    gui.replay_winforms(frames, witnesses, *paths)


@pytest.mark.parametrize("bad", ["other-prompt", "stale-render", "changed-literal", "late-find", "wrong-request",
                                 "fractional-depth", "screenshot", "foreign-find", "foreign-tree", "stale-decoy", "reused-main"])
def test_winforms_navigation_rejects_unbound_render_or_receiver(tmp_path, bad):
    frames, witnesses, *paths = winforms_evidence(tmp_path)

    def change(index, patch):
        message = json.loads(frames[index]["text"])
        patch(message)
        frames[index]["text"] = json.dumps(message)

    def change_payload(index, patch):
        def update(message):
            content, = message["result"]["content"]
            payload = json.loads(content["text"])
            patch(payload)
            content["text"] = json.dumps(payload)

        change(index, update)

    if bad == "other-prompt":
        change(0, lambda message: message["params"].update(name="debug-mistakes"))
    elif bad == "stale-render":
        change(1, lambda message: message.update(id=99))
    elif bad == "changed-literal":
        change(1, lambda message: message["result"]["messages"][0]["content"].update(
            text=WINFORMS_PROMPT.replace("max_depth=3", "max_depth=4")))
    elif bad == "late-find":
        frames[5], frames[6] = frames[6], frames[5]
    elif bad == "wrong-request":
        change(4, lambda message: message["params"]["arguments"].update(name="Save"))
    elif bad == "fractional-depth":
        change(6, lambda message: message["params"]["arguments"].update(max_depth=3.0))
    elif bad == "screenshot":
        change(8, lambda message: message["params"].update(name="ui_take_annotated_screenshot"))
    elif bad == "foreign-find":
        change_payload(5, lambda payload: payload.update(name="Decoy marker"))
    elif bad == "foreign-tree":
        change_payload(7, lambda payload: payload["windows"][0]["children"][0].update(name="Decoy marker"))
    elif bad == "stale-decoy":
        witnesses[1]["decoy"] = witnesses[0]["decoy"]
    elif bad == "reused-main":
        for witness in witnesses:
            witness["window"]["birth"] += 2
    with pytest.raises(ValueError):
        gui.replay_winforms(frames, witnesses, *paths)
