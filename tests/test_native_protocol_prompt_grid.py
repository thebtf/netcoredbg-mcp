import asyncio
import base64
import json
from copy import deepcopy

import pytest

from .native_protocol_prompt_grid import replay as replay_grid
from .native_protocol_prompt_grid_capture import GridOracle
from .native_replacement_verify import sha256
from .native_window_discovery_consumer import MARKER_ID, MARKER_TYPE, MARKERS, ROOT_ID, TITLES

PROMPT_TEXT = '''# Debugging WPF / Avalonia / WinForms Apps

### Worked example A: Realize a virtualized row and click it

```
# Row 150 does not have an AutomationElement until realized.
result = ui_realize_virtualized_item(
    container_automation_id="CueDataGrid",
    prop_name="AutomationId",
    value="CueDataGrid_Row_150"
)
# Now click it normally:
ui_click(automation_id="CueDataGrid_Row_150")
```
'''
EPOCH = 621355968000000000


def replay(frames, samples, processes, retirement, program, oracle):
    return replay_grid(frames, samples, processes, retirement, program, oracle,
                       program_sha=sha256(program))


@pytest.fixture
def recorded_grid(tmp_path):
    program = tmp_path / "ProviderAttachFixture.dll"
    program.write_bytes(b"staged fixture data for offline replay")
    oracle = tmp_path / "receiver"
    frames = []

    def exchange(request_id, method, params, result):
        for direction, payload in (("sent", {"method": method, "params": params}),
                                   ("received", {"result": result})):
            frames.append({"direction": direction,
                           "text": json.dumps({"jsonrpc": "2.0", "id": request_id, **payload})})

    def tool(request_id, name, arguments, data, state="running"):
        exchange(request_id, "tools/call", {"name": name, "arguments": arguments},
                 {"structuredContent": {"state": state, "data": data}})

    def window(pid, seconds, handle, seq, *, target_visible=False, clicked=False):
        ticks = str(EPOCH + seconds * 10_000_000)
        row = {"rowIndex": 150, "name": "Virtual row 150", "itemId": 151,
               "automationId": "CueDataGrid_Row_150" if target_visible else None,
               "containerId": 7 if target_visible else None,
               "containerMatchesItem": target_visible, "visibleInViewport": target_visible}
        grid = {"automationId": "CueDataGrid", "rowCount": 160, "gridInstance": 1, "target": row,
                "selectionChanges": int(clicked), "selectedItemId": 151 if clicked else None,
                "selectedRowNames": ["Virtual row 150"] if clicked else [],
                "targetPointerDown": ({"itemId": 151, "containerId": 7, "packetSeq": 1, "column": 0}
                                      if clicked else None)}
        packets = [{"seq": i, "kind": kind, "signature": 0x4E434442, "mapped": True, "right": False,
                    "left": i == 1, "screenX": 200, "screenY": 300, "clientX": 90, "clientY": 96, "dpi": 96}
                   for i, kind in enumerate(("left-down", "left-up"), 1)] if clicked else []
        pointer = {"pid": pid, "processStartTicks": ticks, "hwnd": handle, "seq": seq,
                   "lastSequence": len(packets), "dropped": 0, "packets": packets, "dpi": 96}
        return {"pid": pid, "processStartTicks": ticks, "handle": handle, "seq": seq, "exitRequested": False,
                "visible": True, "virtualGrid": grid, "pointer": pointer}

    marker = {"automationId": MARKER_ID, "name": MARKERS["main"], "controlType": MARKER_TYPE}
    root = {"automationId": ROOT_ID}
    main = {"role": "main", "title": TITLES["main"], "visible": True, "identityKind": "hwnd", "handle": "1001",
            "automationId": "owned-main", "root": root, "marker": marker}

    samples = []

    def sample(label, seq, **effects):
        owned = {**window(21, 200, "1001", seq, **effects), "schemaVersion": 1, "phase": "main", "rejections": [],
                 "markerNames": MARKERS, "markerAutomationId": MARKER_ID, "rootAutomationId": ROOT_ID,
                 "windows": [main], "markers": [{**marker, "windowRole": "main"}]}
        if effects.get("target_visible"):
            rect = {"x": 180, "y": 290, "width": 120, "height": 20}
            root, grid, row, cell = ({"runtimeId": [4, i], "bounds": rect} for i in range(1, 5))
            cell.update(kind="Custom", framework="WPF", **{"class": "DataGridCell"})
            owned["promptGridPoint"] = {"status": "observed", "source": "provider", "point": {"x": 200, "y": 300},
                                        "nativeReceiver": {"hwnd": 1001, "pid": 21}, "root": root, "grid": grid,
                                        "row": row, "rawHitAncestry": [cell, row, grid, root], "rowParent": [4, 2],
                                        "selectionContainer": [4, 2], "containingGrid": [4, 2], "providerRow": 150,
                                        "providerColumn": 0, "gridRows": 160, "gridColumns": 1}
        foreign = {**window(31, 100, "1002", seq), "sampledSeq": seq,
                   "events": {"activated": 0, "focus": 0, "key": 0, "mouse": 0, "invoke": 0},
                   "childEvents": {"focus": 0, "mouse": 0}}
        samples.append({"label": label, "frameCount": len(frames), "programSha256": sha256(program),
                        "observation": owned, "decoy": foreign})

    exchange(2, "prompts/get", {"name": "debug-gui"},
             {"messages": [{"role": "user", "content": {"type": "text", "text": PROMPT_TEXT}}]})
    tool(3, "start_debug", {"program": str(program), "cwd": str(program.parent), "pre_build": False,
                            "stop_at_entry": False, "env": {"NATIVE_DISCOVERY_ORACLE_DIR": str(oracle),
                            "NATIVE_DISCOVERY_VIRTUAL_GRID": "1", "NATIVE_DISCOVERY_POINTER": "1",
                            "NATIVE_DISCOVERY_PROMPT_GRID": "1"}}, {"success": True})
    sample("before-realize", 1)
    tool(4, "ui_realize_virtualized_item", {"container_automation_id": "CueDataGrid", "prop_name": "AutomationId",
                                           "value": "CueDataGrid_Row_150"}, {"realized": True,
         "element_id": "CueDataGrid_Row_150", "bounding_rect": {"x": 180, "y": 290, "width": 120, "height": 20}})
    sample("before-click", 2, target_visible=True)
    tool(5, "ui_click", {"automation_id": "CueDataGrid_Row_150"},
         {"clicked": True, "automationId": "CueDataGrid_Row_150", "method": "MouseClick",
          "x": 200, "y": 300})
    sample("before-stop", 3, target_visible=True, clicked=True)
    tool(6, "stop_debug", {}, {"success": True}, state="idle")
    clean = {"exit_code": 0, "forced": False, "remaining_observed_processes": 0}
    processes = {"peer": {**clean, "pid": 11, "inventory": [{"pid": 21, "birth": 200.0}]},
                 "decoy": {**clean, "pid": 31, "inventory": [{"pid": 31, "birth": 100.0}]}}
    retirement = {"frameCount": len(frames), "target": {"pid": 21, "hwnd": "1001",
                   "processStartTicks": samples[-1]["observation"]["processStartTicks"]},
                  "peerOpen": True, "targetAlive": False}
    return frames, samples, processes, retirement, program, oracle


def test_exact_grid_example_binds_wire_row_packets_and_cleanup(recorded_grid):
    result = replay(*recorded_grid)
    assert [(step["promptRequestId"], step["toolRequestId"]) for step in result["bindings"]] == [(2, 4), (2, 5)]
    assert result["row"]["automationId"] == "CueDataGrid_Row_150"
    assert result["row"]["itemId"] == 151
    assert result["observedHit"] == "direct-provider-cell"
    assert [packet["kind"] for packet in result["signedPackets"]] == ["left-down", "left-up"]
    assert result["stopRequestId"] == 6


@pytest.fixture
def recorded_text_leaf(recorded_grid):
    sample = recorded_grid[1][1]["observation"]["promptGridPoint"]
    cell = sample["rawHitAncestry"][0]
    sample["rawHitAncestry"].insert(0, {"runtimeId": [4, 5], "bounds": cell["bounds"],
                                      "kind": "Text", "class": "TextBlock", "framework": "WPF",
                                      "keyboardFocusable": False, "patterns": [10021],
                                      "hasRawChild": False})
    sample["cell"] = {**cell, "readOnly": True, "invoke": False, "selectionItem": False}
    return recorded_grid


def test_accepts_direct_passive_text_of_the_clicked_cell(recorded_text_leaf):
    assert replay(*recorded_text_leaf)["observedHit"] == "direct-provider-cell-text"


@pytest.mark.parametrize("replaced", (False, True))
def test_qualification_grid_replays_shared_original_without_runner_dll(
    recorded_text_leaf, replaced,
):
    from . import native_protocol_qualification_desktop as desktop

    frames, samples, processes, retirement, program, oracle = recorded_text_leaf
    retained = program.read_bytes()
    fixture = {"program": str(program),
               "dllBase64": base64.b64encode(b"other" if replaced else retained).decode("ascii")}
    witness = {"program": str(program), "oracle": str(oracle), "samples": samples,
               "processes": processes, "retirement": retirement}
    names, observe = desktop.observers("windows-x64")[f"debug-gui/{desktop.GRID}"]
    captures = {
        desktop.wire_member(desktop.GRID): {"frames": frames},
        desktop.receiver_member(desktop.GRID): witness,
        "raw/windows-receiver.json": fixture,
    }
    if replaced:
        with pytest.raises(ValueError, match="receiver.*bytes changed"):
            observe(*(captures[name] for name in names))
    else:
        program.unlink()
        _, _, actual = observe(*(captures[name] for name in names))
        assert actual["receiver"]["observedHit"] == "direct-provider-cell-text"


@pytest.fixture
def recorded_legacy_text_leaf(recorded_text_leaf):
    hit = recorded_text_leaf[1][1]["observation"]["promptGridPoint"]["rawHitAncestry"][0]
    hit.update(patterns=[10018, 10021],
               legacyIAccessible={"role": 0x29, "hasDefaultAction": False, "state": 0})
    return recorded_text_leaf


def test_accepts_static_legacy_reporter_of_the_clicked_cell(recorded_legacy_text_leaf):
    assert replay(*recorded_legacy_text_leaf)["observedHit"] == "direct-provider-cell-text"


@pytest.mark.parametrize("change", [
    lambda hit: hit.pop("legacyIAccessible"),
    lambda hit: hit["legacyIAccessible"].pop("role"),
    lambda hit: hit["legacyIAccessible"].pop("hasDefaultAction"),
    lambda hit: hit["legacyIAccessible"].pop("state"),
    lambda hit: hit["legacyIAccessible"].update(role=0x2B),
    lambda hit: hit["legacyIAccessible"].update(hasDefaultAction=True),
    lambda hit: hit["legacyIAccessible"].update(state=0x100000),
    lambda hit: hit["legacyIAccessible"].update(state=0x200000),
    lambda hit: hit["legacyIAccessible"].update(state=False),
    lambda hit: hit["patterns"].append(10000),
    lambda hit: hit["patterns"].remove(10018),
])
def test_rejects_active_or_unverified_legacy_reporter(recorded_legacy_text_leaf, change):
    hit = recorded_legacy_text_leaf[1][1]["observation"]["promptGridPoint"]["rawHitAncestry"][0]
    change(hit)
    with pytest.raises(ValueError, match="not a direct provider cell"):
        replay(*recorded_legacy_text_leaf)


@pytest.mark.parametrize("change", [
    lambda sample: sample["rawHitAncestry"][0].update(keyboardFocusable=True),
    lambda sample: sample["rawHitAncestry"][0].update(keyboardFocusable=None),
    lambda sample: sample["rawHitAncestry"][0]["patterns"].append(10000),
    lambda sample: sample["rawHitAncestry"][0].update(hasRawChild=True),
    lambda sample: sample["rawHitAncestry"][0].update(kind="Edit", **{"class": "TextBox"}),
    lambda sample: sample["rawHitAncestry"].insert(
        1, {**sample["rawHitAncestry"][0], "runtimeId": [4, 6]}),
    lambda sample: sample["rawHitAncestry"][0].update(runtimeId=sample["cell"]["runtimeId"]),
    lambda sample: sample["cell"].update(runtimeId=[4, 6]),
    lambda sample: sample["cell"].update(readOnly=None),
    lambda sample: sample["cell"].update(readOnly=False),
    lambda sample: sample["cell"].update(invoke=True),
    lambda sample: sample["cell"].update(selectionItem=True),
])
def test_rejects_independent_or_unverified_text_hit(recorded_text_leaf, change):
    sample = recorded_text_leaf[1][1]["observation"]["promptGridPoint"]
    change(sample)
    with pytest.raises(ValueError, match="not a direct provider cell"):
        replay(*recorded_text_leaf)


def test_grid_oracle_writes_only_read_command_and_keeps_receiver_sample(tmp_path, recorded_grid):
    observation = recorded_grid[1][0]["observation"]
    (tmp_path / "observation.json").write_text(json.dumps(observation), encoding="utf-8")

    result = asyncio.run(GridOracle(tmp_path).sample())

    assert result == observation
    assert json.loads((tmp_path / "command.json").read_bytes()) == {"seq": 1, "action": "virtual-grid-sample"}


def test_grid_oracle_refuses_unpublished_receiver_sample(tmp_path, recorded_grid):
    observation = recorded_grid[1][0]["observation"]
    (tmp_path / "observation.json").write_text(json.dumps(observation), encoding="utf-8")
    (tmp_path / "observation.json.failed.json").write_text("{}", encoding="utf-8")

    with pytest.raises(ValueError, match="unpublished observation"):
        asyncio.run(GridOracle(tmp_path).sample())


@pytest.mark.parametrize(("path", "value", "message"), [
    ((1, 0, "observation", "virtualGrid", "target", "containerId"), 7, "wrong realization"),
    ((1, 1, "observation", "virtualGrid", "target", "name"), "Different row", "wrong grid or original row data"),
    ((1, 2, "observation", "virtualGrid", "selectedItemId"), 152, "select the original row once"),
    ((1, 2, "observation", "virtualGrid", "targetPointerDown", "packetSeq"), 2, "did not reach the original row"),
    ((1, 2, "observation", "virtualGrid", "targetPointerDown", "column"), 1,
     "did not reach the sampled cell"),
    ((1, 2, "observation", "pointer", "packets", 0, "signature"), 0, "did not reach the original row"),
    ((1, 2, "observation", "pointer", "packets", 0, "kind"), "move", "missing physical click packet pair"),
    ((1, 2, "decoy", "virtualGrid", "selectionChanges"), 1, "decoy grid received an action"),
    ((1, 1, "observation", "promptGridPoint", "point", "x"), 201, "does not match the signed click point"),
    ((1, 1, "observation", "promptGridPoint", "nativeReceiver", "hwnd"), 1002, "does not match the signed click point"),
    ((1, 1, "observation", "promptGridPoint", "containingGrid"), [4, 5], "not a direct provider cell"),
    ((1, 1, "observation", "promptGridPoint", "providerRow"), 149, "not a direct provider cell"),
    ((1, 1, "observation", "promptGridPoint", "rawHitAncestry", 0, "class"), "TextBlock", "not a direct provider cell"),
    ((1, 1, "frameCount"), 3, "outside its original request bracket"),
    ((2, "peer", "inventory", 0, "birth"), 201.0, "did not drain the original lifetimes"),
    ((3, "targetAlive"), True, "did not retire the target before MCP EOF"),
])
def test_rejects_evidence_for_the_wrong_effect(recorded_grid, path, value, message):
    evidence = deepcopy(recorded_grid)
    target = evidence
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    with pytest.raises(ValueError, match=message):
        replay(*evidence)


def test_rejects_signed_motion_on_the_decoy(recorded_grid):
    last_sample = recorded_grid[1][-1]
    click_packet = last_sample["observation"]["pointer"]["packets"][0]
    last_sample["decoy"]["pointer"].update(
        lastSequence=1, packets=[{**click_packet, "kind": "move", "left": False}]
    )

    with pytest.raises(ValueError, match="decoy received a signed or button packet"):
        replay(*recorded_grid)


def test_rejects_a_consistently_clicked_replacement_at_the_original_index(recorded_grid):
    samples = recorded_grid[1]
    for sample in samples[1:]:
        sample["observation"]["virtualGrid"]["target"]["itemId"] = 152
    clicked = samples[-1]["observation"]["virtualGrid"]
    clicked["selectedItemId"] = 152
    clicked["targetPointerDown"]["itemId"] = 152
    with pytest.raises(ValueError, match="stay bound to the original row item"):
        replay(*recorded_grid)


@pytest.mark.parametrize(("index", "change", "message"), [
    (1, lambda body: body["result"]["messages"][0]["content"].update(text=PROMPT_TEXT.replace("AutomationId", "Name")),
     "changed its literal selectors"),
    (4, lambda body: body["params"]["arguments"].update(value="CueDataGrid_Row_149"), "arguments do not match"),
    (6, lambda body: body["params"]["arguments"].update(automation_id="CueDataGrid_Row_149"), "arguments do not match"),
    (7, lambda body: body["result"]["structuredContent"]["data"].update(method="InvokePattern"), "outside InvokePattern"),
    (9, lambda body: body["result"]["structuredContent"].update(state="running"), "original launch or stop"),
])
def test_rejects_wire_that_did_not_follow_the_prompt(recorded_grid, index, change, message):
    frames = recorded_grid[0]
    body = json.loads(frames[index]["text"])
    change(body)
    frames[index]["text"] = json.dumps(body)
    with pytest.raises(ValueError, match=message):
        replay(*recorded_grid)
