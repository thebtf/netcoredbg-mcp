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


INVOKE_PROMPT = '''# Debugging WPF / Avalonia / WinForms Apps

## UI Interaction While Debugging

| Action | Tool |
|--------|------|
| Activate button (preferred) | ui_invoke(automation_id="btnSave") — uses InvokePattern, no mouse |
| Click button (coordinate) | ui_click(automation_id="btnSave") — mouse click, needs visible element |

## WinForms Differences
'''


def invoke_evidence(tmp_path):
    program = tmp_path / "ProviderAttachFixture.dll"
    program.write_bytes(b"owned WPF fixture")
    source = tmp_path / "PatternScene.cs"
    source.write_bytes(b"owned WPF fixture source")
    oracle = tmp_path / "fixture"
    fixture = observation()
    fixture["input"] = {"count": 0}
    fixture["rejections"] = []
    root, = fixture["windows"]
    main = {"pid": fixture["pid"], "hwnd": root["handle"], "thread": 10, "birth": 1664403200.0, "visible": True}
    foreign = {"pid": 4243, "hwnd": "70003", "thread": 11, "birth": 1664403201.0, "visible": True}
    decoy = {"pid": 4243, "handle": "70003", "processStartTicks": "638000000010000000",
             "title": "Discovery Decoy", "visible": True, "exitRequested": False, "marker": {"text": "Decoy marker"},
             "events": {"activated": 1, "focus": 1, "key": 0, "mouse": 0, "invoke": 0},
             "childEvents": {"focus": 1, "mouse": 0}}
    exchange = prompt_exchange(INVOKE_PROMPT)
    exchange["request"]["params"]["name"] = "debug-gui"
    frames = []

    def append(request, response):
        frames.extend({"direction": direction, "text": json.dumps(message)}
                      for direction, message in (("sent", request), ("received", response)))

    def tool(name, args, result):
        ident = len(frames) // 2 + 1
        append({"jsonrpc": "2.0", "id": ident, "method": "tools/call", "params": {"name": name, "arguments": args}},
               {"jsonrpc": "2.0", "id": ident, "result": {"content": [{"type": "text", "text": json.dumps(result)}]}})

    def sample(label, seq, count):
        controls = {"checked": False, "expanded": False, "checkedCount": 0, "uncheckedCount": 0,
                    "expandedCount": 0, "collapsedCount": 0, "value": 0, "valueChangedCount": 0,
                    "selected": [], "selectionChangedCount": 0, "invokeCount": count, "buttonPointerCount": 0,
                    "replacementInvokeCount": 0}
        observed = {**copy.deepcopy(fixture), "seq": seq, "patternControls": controls}
        return {"label": label, "observation": observed, "window": dict(main), "frameCount": len(frames),
                "sourceSha256": gui.sha256(source), "programSha256": gui.sha256(program), "decoyWindow": dict(foreign),
                "decoy": [seq, {**copy.deepcopy(decoy), "seq": seq, "sampledSeq": seq}]}

    append(exchange["request"], exchange["response"])
    tool("start_debug", {"program": str(program), "cwd": str(tmp_path), "pre_build": False, "stop_at_entry": False,
                         "env": {"NATIVE_DISCOVERY_ORACLE_DIR": str(oracle), "NATIVE_DISCOVERY_PATTERNS": "1",
                                 "NATIVE_DISCOVERY_PROMPT_INVOKE": "1"}}, {"data": {"success": True}})
    before = sample("wpf-invoke-before", 1, 0)
    tool("ui_invoke", {"automation_id": "btnSave"}, {"automationId": "btnSave", "name": "Save", "controlType": "Button",
                                                    "invoked": True, "method": "InvokePattern"})
    after = sample("wpf-invoke-after", 2, 1)
    tool("stop_debug", {}, {"state": "idle", "data": {"success": True}})
    return frames, [before, after], program, source, oracle


def test_wpf_invoke_binds_the_rendered_preferred_selector_to_the_original_call(tmp_path):
    frames, witnesses, *paths = invoke_evidence(tmp_path)
    binding, invoked = gui.replay_wpf_invoke(frames, witnesses, *paths)
    text = json.loads(frames[1]["text"])["result"]["messages"][0]["content"]["text"]
    assert binding["renderedLine"] == text.splitlines()[binding["line"] - 1]
    assert binding["promptRequestId"] == 1 and invoked.request["id"] == binding["toolRequestId"] == 3
    assert invoked.request["params"] == {"name": "ui_invoke", "arguments": {"automation_id": "btnSave"}}


@pytest.mark.parametrize("damage", ["render-selector", "wire-selector", "extra-pointer", "missing-call", "no-activation",
                                    "double-activation", "pointer-down", "decoy-invoke", "decoy-pointer", "missing-counters",
                                    "stale-source", "no-stop"])
def test_wpf_invoke_rejects_unbound_actions_and_receiver_effects(tmp_path, damage):
    frames, witnesses, *paths = invoke_evidence(tmp_path)
    before, after = witnesses
    if damage == "render-selector":
        frames[1]["text"] = frames[1]["text"].replace("btnSave", "PatternInvoke")
    elif damage == "wire-selector":
        frames[4]["text"] = frames[4]["text"].replace("btnSave", "PatternInvoke")
    elif damage == "extra-pointer":
        click = json.loads(frames[4]["text"])
        click.update(id=9, params={"name": "ui_click", "arguments": {"automation_id": "btnSave"}})
        frames[6:6] = [{"direction": "sent", "text": json.dumps(click)},
                       {"direction": "received", "text": json.dumps({"jsonrpc": "2.0", "id": 9, "result": {}})}]
        after["frameCount"] += 2
    elif damage == "missing-call":
        del frames[4:6]
        after["frameCount"] -= 2
    elif damage in ("no-activation", "double-activation"):
        after["observation"]["patternControls"]["invokeCount"] = 2 if damage == "double-activation" else 0
    elif damage == "pointer-down":
        after["observation"]["patternControls"]["buttonPointerCount"] = 1
    elif damage in ("decoy-invoke", "decoy-pointer"):
        after["decoy"][1]["events"]["invoke" if damage == "decoy-invoke" else "mouse"] += 1
    elif damage == "missing-counters":
        for sample in (before, after):
            del sample["decoy"][1]["events"]
    elif damage == "stale-source":
        paths[1].write_bytes(b"different source")
    elif damage == "no-stop":
        del frames[-2:]
    with pytest.raises(ValueError):
        gui.replay_wpf_invoke(frames, witnesses, *paths)


@pytest.mark.parametrize("damage", [None, "forced", "survivor", "reused-target", "other-decoy", "late-invoke"])
def test_wpf_invoke_cleanup_must_retire_the_original_sampled_processes(tmp_path, damage):
    _, witnesses, *_ = invoke_evidence(tmp_path)
    terminal = witnesses[-1]
    main, decoy = terminal["window"], terminal["decoyWindow"]

    def exited(pid, observed):
        return {"pid": pid, "exit_code": 0, "forced": False, "remaining_observed_processes": 0,
                "inventory": [{"pid": observed["pid"], "birth": observed["birth"]}]}

    processes = {"peer": exited(4200, main), "decoy": exited(decoy["pid"], decoy)}
    final_observation = copy.deepcopy(terminal["observation"])
    if damage is None:
        gui.require_invoke_cleanup(processes, terminal, final_observation)
        return
    if damage == "forced":
        processes["decoy"]["forced"] = True
    elif damage == "survivor":
        processes["peer"]["remaining_observed_processes"] = 1
    elif damage == "reused-target":
        processes["peer"]["inventory"][0]["birth"] += 1
    elif damage == "other-decoy":
        processes["decoy"]["pid"] += 1
    elif damage == "late-invoke":
        final_observation["patternControls"]["invokeCount"] += 1
    with pytest.raises(ValueError):
        gui.require_invoke_cleanup(processes, terminal, final_observation)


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


@pytest.fixture(params=["host/NetCoreDbg.Mcp.Host/NativePromptsContent.cs", "src/netcoredbg_mcp/prompts.py"])
def provider_evidence(tmp_path, request):
    frames, [seed, _], program, source, oracle = invoke_evidence(tmp_path)
    prompt = (gui.SOURCE.parents[3] / request.param).read_text(encoding="utf-8")
    title = "# Debugging WPF / Avalonia / WinForms Apps"
    prompt = prompt[prompt.index(title):].split('"""', 1)[0]
    exchange = prompt_exchange(prompt)
    exchange["request"]["params"]["name"] = "debug-gui"
    frames[1]["text"] = json.dumps(exchange["response"])
    frames = frames[:2]
    samples = []
    controls = seed["observation"]["patternControls"]
    controls["edges"] = {"pointerDown": 0, "keyDown": 0}

    def tool(name, arguments, data, *, state="running"):
        ident = len(frames) // 2 + 1
        request = {"jsonrpc": "2.0", "id": ident, "method": "tools/call",
                   "params": {"name": name, "arguments": arguments}}
        response = {"jsonrpc": "2.0", "id": ident, "result": {"structuredContent": {"state": state, "data": data}}}
        frames.extend({"direction": direction, "text": json.dumps(message)}
                      for direction, message in (("sent", request), ("received", response)))

    def sample(label, **changes):
        controls.update(changes)
        row = copy.deepcopy(seed)
        seq = len(samples) + 1
        row.update(label=f"wpf-provider-{label}", frameCount=len(frames))
        row["observation"].update(seq=seq, exitRequested=False, patternControls=copy.deepcopy(controls))
        row["decoy"][0] = seq
        row["decoy"][1].update(seq=seq, sampledSeq=seq)
        samples.append(row)

    tool("start_debug", gui.provider_launch(program, oracle), {"success": True})
    sample("ready")
    for args, ident, control, pattern in gui.PROVIDER_PROBES:
        tool("ui_find_element", args, {"found": True, "automationId": ident, "controlType": control,
                                       "name": args.get("name"), "patterns": [pattern]})
    sample("qualified")
    tool("ui_toggle", {"automation_id": "PatternToggle"}, {"toggled": True, "newState": "On",
         "automationId": "PatternToggle", "name": "Pattern option", "controlType": "CheckBox"})
    sample("after-toggle", checked=True, checkedCount=1)
    tool("ui_expand", {"automation_id": "PatternBranch"},
         {"expanded": True, "automation_id": "PatternBranch", "was_already": False})
    sample("after-expand", expanded=True, expandedCount=1)
    tool("ui_collapse", {"automation_id": "PatternBranch"},
         {"collapsed": True, "automation_id": "PatternBranch", "was_already": False})
    sample("after-collapse", expanded=False, collapsedCount=1)
    tool("ui_select_items", {"automation_id": "PatternList", "indices": [0, 1, 2]},
         {"selected": 3, "selected_count": 3, "automationId": "PatternList", "indices": [0, 1, 2],
          "mode": "replace", "method": "SelectionItemPattern"})
    sample("after-select", selected=[0, 1, 2], selectionChangedCount=3)
    bounds = {"minimum": 0, "maximum": 10, "automation_id": "PatternRange"}
    tool("ui_set_value", {"automation_id": "PatternRange", "value": 3.5}, {**bounds, "set": True, "value": 3.5})
    sample("after-in-range", value=3.5, valueChangedCount=1)
    tool("ui_set_value", {"automation_id": "PatternRange", "value": 11},
         {**bounds, "set": False, "reason": "value 11 out of range [0..10]"})
    sample("after-out-of-range")
    tool("stop_debug", {}, {"success": True}, state="idle")
    return frames, samples, program, source, oracle, "reference"


def test_wpf_provider_replays_one_batch_and_one_in_range_call(provider_evidence):
    proof, _ = gui.replay_wpf_provider(*provider_evidence)
    actions = proof["actions"]
    lines = json.loads(provider_evidence[0][1]["text"])["result"]["messages"][0]["content"]["text"].splitlines()
    for action in actions.values():
        for anchor in action["anchors"]:
            assert anchor["promptRequestId"] == 1 and anchor["messageIndex"] == 0
            assert lines[anchor["line"] - 1][anchor["column"] - 1:].startswith(anchor["sourceLiteral"])
    assert actions["select"]["params"]["arguments"] == {"automation_id": "PatternList", "indices": [0, 1, 2]}
    assert actions["select"]["effect"]["selected"] == [0, 1, 2]
    slider = actions["in-range"]
    assert [anchor["heading"] for anchor in slider["anchors"]] == [gui.RANGE_HEADING, gui.INVOKE_HEADING]
    assert {anchor["sourceLiteral"] for anchor in slider["anchors"]} == {'ui_set_value(automation_id="DurationSlider", value=75.0)'}
    assert slider["toolRequestId"] != actions["out-of-range"]["toolRequestId"]
    assert [row["sourceLiteral"] for row in proof["pendingClipboard"]] == ["ui_clipboard_read()", 'ui_clipboard_write(text="hello")']


@pytest.mark.parametrize("damage", ["row-id", "row-pattern", "explicit-mode", "partial-selection", "range-write",
                                    "pointer", "key", "decoy", "wrong-window", "missing-stop", "missing-range-alias"])
def test_wpf_provider_rejects_unqualified_or_unobserved_actions(provider_evidence, damage):
    frames, samples, *_ = provider_evidence
    if damage in ("row-id", "row-pattern"):
        row = json.loads(frames[15]["text"])
        body = row["result"]["structuredContent"]["data"]
        body.update({"automationId": "PatternItem1"} if damage == "row-id" else {"patterns": []})
        frames[15]["text"] = json.dumps(row)
    elif damage == "explicit-mode":
        request = json.loads(frames[22]["text"])
        request["params"]["arguments"]["mode"] = "replace"
        frames[22]["text"] = json.dumps(request)
    elif damage == "partial-selection":
        samples[5]["observation"]["patternControls"]["selected"] = [0, 1]
    elif damage == "range-write":
        samples[-1]["observation"]["patternControls"]["valueChangedCount"] += 1
    elif damage in ("pointer", "key"):
        samples[5]["observation"]["patternControls"]["edges"][f"{damage}Down"] = 1
    elif damage == "decoy":
        samples[5]["decoy"][1]["events"]["key"] += 1
    elif damage == "wrong-window":
        samples[5]["window"]["birth"] += 5
    elif damage == "missing-stop":
        del frames[-2:]
    elif damage == "missing-range-alias":
        frames[1]["text"] = frames[1]["text"].replace("| Set slider value |", "| Removed example |")
    with pytest.raises(ValueError):
        gui.replay_wpf_provider(*provider_evidence)
