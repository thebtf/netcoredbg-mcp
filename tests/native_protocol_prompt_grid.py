"""Replay one installed debug-gui example from original wire and receiver records.

ProviderAttachFixture's opt-in PromptGridScene uses a stock WPF DataGrid with
CueDataGrid and CueDataGrid_Row_150. Its dispatcher publishes the target item and
container identities with the corresponding pointer packets. The hosted capture
is separate from replay and is only for use after both native routes integrate.
"""

import json
import math
import re

from .native_physical_click_consumer import SIGNATURE
from .native_pointer_witness_check import delta
from .native_protocol_prompt_exception import console_text
from .native_provider_evidence import exact_json, original_tool_pairs
from .native_replacement_verify import require, sha256
from .native_window_discovery_consumer import Call, require_fresh_pair, state
from .native_window_read_pair import drained

PROMPT = {"name": "debug-gui"}
TITLE = "# Debugging WPF / Avalonia / WinForms Apps"
HEADING = "### Worked example A: Realize a virtualized row and click it"
GRID, ROW, INDEX = "CueDataGrid", "CueDataGrid_Row_150", 150
LABELS = ("before-realize", "before-click", "before-stop")
SYNCHRONIZED_INPUT_PATTERN_ID = 10021
LEGACY_ACCESSIBLE_PATTERN_ID = 10018
MSAA_STATIC_TEXT_ROLE = 0x29
MSAA_PASSIVE_TEXT_STATES = (0, 0x40)
PROFILE = {"NATIVE_DISCOVERY_VIRTUAL_GRID": "1", "NATIVE_DISCOVERY_POINTER": "1",
           "NATIVE_DISCOVERY_PROMPT_GRID": "1"}


def prompt_steps(exchange):
    lines, title = console_text(exchange, PROMPT, TITLE)
    require(lines.count(HEADING) == 1 and lines.index(HEADING) > title, "missing or duplicate grid example")
    start = lines.index(HEADING) + 1
    fences = []
    for index in range(start, len(lines)):
        if lines[index] == "```":
            fences.append(index)
        elif len(fences) % 2 == 0 and re.match(r"^#{1,3} ", lines[index]):
            break
    require(len(fences) == 2, "grid example is not in one fenced block")
    executable = [(i, lines[i]) for i in range(fences[0] + 1, fences[1])
                  if lines[i].strip() and not lines[i].lstrip().startswith("#")]
    source = "\n".join(line for _, line in executable)
    match = re.fullmatch(
        r'result = (ui_realize_virtualized_item\(\s*container_automation_id="(CueDataGrid)",\s*'
        r'prop_name="(AutomationId)",\s*value="(CueDataGrid_Row_150)"\s*\))\n'
        r'(ui_click\(automation_id="(CueDataGrid_Row_150)"\))', source)
    if match is None:
        raise ValueError("grid example changed its literal selectors or steps")
    realize, grid, prop, row, click, selector = match.groups()
    return [
        {"promptRequestId": exchange["request"]["id"], "messageIndex": 0, "heading": HEADING,
         "line": executable[index][0] + 1, "literal": literal, "params": {"name": name, "arguments": arguments}}
        for index, literal, name, arguments in (
            (0, realize, "ui_realize_virtualized_item", {"container_automation_id": grid, "prop_name": prop, "value": row}),
            (-1, click, "ui_click", {"automation_id": selector}),
        )
    ]


def _receiver(sample, identity):
    pid, birth, hwnd = identity
    pointer = sample["pointer"]
    require((pointer["pid"], pointer["processStartTicks"], pointer["hwnd"]) == (pid, birth, hwnd)
            and type(pointer["seq"]) is int and pointer["seq"] == sample["seq"],
            "pointer witness is not from the sampled receiver")
    return pointer


def _grid(sample, *, realized):
    grid = sample["virtualGrid"]
    row = grid["target"]
    require(grid["automationId"] == GRID and type(grid["rowCount"]) is int and grid["rowCount"] > INDEX
            and type(grid["gridInstance"]) is int and grid["gridInstance"] > 0
            and type(row["rowIndex"]) is int and row["rowIndex"] == INDEX and row["name"] == "Virtual row 150"
            and type(row["itemId"]) is int and row["itemId"] > 0, "wrong grid or original row data")
    require(row["containerMatchesItem"] is realized and row["visibleInViewport"] is realized
            and (type(row["containerId"]) is int and row["containerId"] > 0 and row["automationId"] == ROW
                 if realized else row["containerId"] is None and row["automationId"] is None),
            "wrong realization of the original WPF row")
    return grid


def _in_inventory(process, identity):
    pid, ticks, _ = identity
    birth = (int(ticks) - 621355968000000000) / 10_000_000
    return any(item["pid"] == pid and math.isclose(item["birth"], birth, abs_tol=0.01, rel_tol=0)
               for item in process["inventory"])


def replay(frames, samples, processes, retirement, program, oracle_dir):
    """Validate original artifacts only. This observer never starts a product or sends input."""
    raw = [(frame["direction"], json.loads(frame["text"])) for frame in frames]
    render, = [message for direction, message in raw if direction == "sent" and message.get("method") == "prompts/get"]
    rendered, = [message for direction, message in raw if direction == "received" and message.get("id") == render["id"]]
    require(all(frame.get("jsonrpc") == "2.0" for frame in (render, rendered)) and "method" not in rendered,
            "invalid original prompt exchange")
    bindings = prompt_steps({"request": render, "response": rendered})
    pairs = original_tool_pairs(frames)
    launch_params = {"name": "start_debug", "arguments": {
        "program": str(program), "cwd": str(program.parent), "pre_build": False, "stop_at_entry": False,
        "env": {**PROFILE, "NATIVE_DISCOVERY_ORACLE_DIR": str(oracle_dir)}}}
    expected = [launch_params, *(step["params"] for step in bindings), {"name": "stop_debug", "arguments": {}}]
    require(list(pairs) == sorted(pairs) and render["id"] < min(pairs),
            "wrong original request order or reused prompt ID")
    require(exact_json([pair["request"]["params"] for pair in pairs.values()], expected),
            "original tool arguments do not match the literal grid journey")
    calls, positions = [], []
    for pair in pairs.values():
        request, response = pair["request"], pair["response"]
        calls.append(Call(**request["params"], request=request, response=response))
        positions.extend((raw.index(("sent", request)), raw.index(("received", response))))
    require([sample["label"] for sample in samples] == list(LABELS), "missing original receiver brackets")
    order = [raw.index(("sent", render)), raw.index(("received", rendered)), *positions[:2]]
    for sample, (sent, received) in zip(samples, zip(positions[2::2], positions[3::2], strict=True), strict=True):
        mark = sample["frameCount"]
        require(type(mark) is int and order[-1] < mark <= sent, "receiver sample is outside its original request bracket")
        order.extend((sent, received))
    require(order == sorted(set(order)), "original request and response frames are out of order")
    launch, realized, clicked, stop = calls
    for call in calls:
        require(call.error is None, f"original {call.name} failed")
    require(launch.body.get("success") is True and stop.body.get("success") is True
            and stop.envelope.get("state") == "idle", "the original launch or stop was not successful")
    bounds = realized.body.get("bounding_rect")
    require(realized.body.get("realized") is True and realized.body.get("element_id") == ROW
            and isinstance(bounds, dict) and all(type(bounds.get(key)) is int for key in ("x", "y", "width", "height"))
            and bounds["width"] > 0 and bounds["height"] > 0, "public realization did not reach the literal row")
    require(clicked.body.get("clicked") is True and clicked.body.get("method") == "MouseClick"
            and clicked.body.get("automationId") == ROW,
            "public click did not succeed outside InvokePattern for the literal row")

    own = [sample["observation"] for sample in samples]
    bound = state(own[0], required=("main",))
    identity = bound["pid"], bound["started"], bound["windows"]["main"]["hwnd"]
    digest = sha256(program)
    for sample, observation in zip(samples, own, strict=True):
        current = state(observation, required=("main",))
        require(all(current[key] == bound[key] for key in ("pid", "started", "windows")) and identity[1].isdigit()
                and observation["rejections"] == [] and sample["programSha256"] == digest,
                "the original WPF receiver, its sampled command, or its bytes changed")
    foreign = [sample["decoy"] for sample in samples]
    for before, after in zip(foreign, foreign[1:]):
        require_fresh_pair((before["seq"], before), (after["seq"], after), bound)
    decoy = foreign[0]["pid"], foreign[0]["processStartTicks"], foreign[0]["handle"]
    foreign_grid = _grid(foreign[0], realized=False)
    require(foreign_grid["selectedRowNames"] == [] and foreign_grid["selectedItemId"] is None
            and foreign_grid["targetPointerDown"] is None
            and all(exact_json(_grid(sample, realized=False), foreign_grid) for sample in foreign[1:]),
            "the independent decoy grid received an action")
    remote = [_receiver(sample, decoy) for sample in foreign]
    require(all(packet["kind"] == "move" and packet["signature"] != SIGNATURE
                for packet in delta(remote[0], remote[1]) + delta(remote[1], remote[2])),
            "the independent decoy received a signed or button packet")

    before, mid, after = [_grid(sample, realized=i != 0) for i, sample in enumerate(own)]
    row = mid["target"]
    require(before["gridInstance"] == mid["gridInstance"] == after["gridInstance"]
            and before["target"]["itemId"] == row["itemId"] and exact_json(row, after["target"]),
            "the realized container did not stay bound to the original row item")
    require(all(grid["selectedRowNames"] == [] and grid["selectedItemId"] is None and grid["targetPointerDown"] is None
                for grid in (before, mid)) and before["selectionChanges"] == mid["selectionChanges"]
            and after["selectedRowNames"] == [row["name"]] and after["selectedItemId"] == row["itemId"]
            and after["selectionChanges"] == mid["selectionChanges"] + 1,
            "only the click must select the original row once")
    first, middle, last = [_receiver(sample, identity) for sample in own]
    require(all(packet["kind"] == "move" for packet in delta(first, middle)), "realize emitted button input")
    packets = [packet for packet in delta(middle, last) if packet["kind"] != "move"]
    require([packet["kind"] for packet in packets] == ["left-down", "left-up"], "missing physical click packet pair")
    down, up = packets
    point = (down["screenX"], down["screenY"], down["clientX"], down["clientY"])
    sampled_point = own[1].get("promptGridPoint")
    observed_hit = _point_hit(sampled_point, identity, clicked.body, point[:2])
    actual_down = after["targetPointerDown"]
    require(isinstance(actual_down, dict) and (observed_hit == "exact-row"
            or exact_json(actual_down.get("column"), sampled_point["providerColumn"])),
            "signed button input did not reach the sampled cell")
    receiver_down = {"packetSeq": down["seq"], "itemId": row["itemId"],
                     "containerId": row["containerId"], "column": actual_down.get("column")}
    require(all(packet["signature"] == SIGNATURE and packet["mapped"] is True and packet["right"] is False
                and packet["dpi"] == middle["dpi"] == last["dpi"] > 0 for packet in packets)
            and down["left"] is True and up["left"] is False
            and point == (up["screenX"], up["screenY"], up["clientX"], up["clientY"])
            and exact_json(after["targetPointerDown"], receiver_down),
            "signed button input did not reach the original row container and sampled cell")
    require(type(retirement["frameCount"]) is int and positions[-1] < retirement["frameCount"] <= len(frames)
            and exact_json(retirement["target"], {"pid": identity[0], "processStartTicks": identity[1],
                                                   "hwnd": identity[2]})
            and retirement["peerOpen"] is True and retirement["targetAlive"] is False,
            "original stop did not retire the target before MCP EOF")
    require(drained(processes) and len({identity[0], decoy[0], processes["peer"]["pid"]}) == 3
            and processes["decoy"]["pid"] == decoy[0] and _in_inventory(processes["peer"], identity)
            and _in_inventory(processes["decoy"], decoy), "cleanup did not drain the original lifetimes naturally")
    return {"bindings": [{**step, "toolRequestId": call.request["id"]}
                         for step, call in zip(bindings, (realized, clicked), strict=True)],
            "row": row, "observedHit": observed_hit, "signedPackets": packets, "stopRequestId": stop.request["id"]}


def _point_hit(sample, identity, clicked, point):
    require(isinstance(sample, dict) and sample.get("status") == "observed"
            and sample.get("source") in ("provider", "bounds-center")
            and exact_json(sample.get("point"), {"x": point[0], "y": point[1]})
            and exact_json(sample.get("nativeReceiver"), {"hwnd": int(identity[2]), "pid": identity[0]})
            and (clicked.get("x"), clicked.get("y")) == point,
            "independent UIA observation does not match the signed click point and original receiver")
    ancestry = sample["rawHitAncestry"]
    row, grid, root = (sample[key] for key in ("row", "grid", "root"))
    require(1 <= len(ancestry) <= 16 and all(node["runtimeId"] for node in [row, grid, root, *ancestry])
            and ancestry[-1]["runtimeId"] == root["runtimeId"], "UIA hit ancestry does not reach the original root")
    hit = ancestry[0]
    if hit["runtimeId"] == row["runtimeId"]:
        return "exact-row"

    def contains(node):
        rect = node["bounds"]
        return (rect["x"] <= point[0] < rect["x"] + rect["width"]
                and rect["y"] <= point[1] < rect["y"] + rect["height"])

    def kind(node):
        return node["kind"], node["class"], node["framework"]

    text_hit = kind(hit) == ("Text", "TextBlock", "WPF")
    cell_depth = int(text_hit)
    require(len(ancestry) >= 4 + cell_depth,
            "UIA hit is not a direct provider cell of the original row")
    cell, raw_row, raw_grid = ancestry[cell_depth:cell_depth + 3]
    require(raw_row["runtimeId"] == row["runtimeId"] and raw_grid["runtimeId"] == grid["runtimeId"]
            and sample["rowParent"] == sample.get("selectionContainer")
            == sample.get("containingGrid") == grid["runtimeId"]
            and kind(cell) == ("Custom", "DataGridCell", "WPF")
            and sample.get("providerRow") == INDEX < sample["gridRows"]
            and type(sample.get("providerColumn")) is int and 0 <= sample["providerColumn"] < sample["gridColumns"]
            and all(contains(node) for node in (row, grid, cell)),
            "UIA hit is not a direct provider cell of the original row")
    if not text_hit:
        return "direct-provider-cell"

    observed_cell = sample.get("cell")
    patterns = hit.get("patterns")
    legacy = hit.get("legacyIAccessible")
    require(sample["source"] == "provider" and isinstance(observed_cell, dict)
            and all(exact_json(observed_cell.get(key), cell[key]) for key in cell)
            and observed_cell.get("readOnly") is True and observed_cell.get("invoke") is False
            and observed_cell.get("selectionItem") is False
            and all(hit["runtimeId"] != node["runtimeId"] for node in ancestry[1:])
            and contains(hit)
            and hit.get("keyboardFocusable") is False and hit.get("hasRawChild") is False
            and isinstance(patterns, list)
            and all(type(pattern) is int
                    and pattern in (SYNCHRONIZED_INPUT_PATTERN_ID, LEGACY_ACCESSIBLE_PATTERN_ID)
                    for pattern in patterns),
            "UIA hit is not a direct provider cell or passive text of the original row")
    if LEGACY_ACCESSIBLE_PATTERN_ID in patterns:
        require(isinstance(legacy, dict) and exact_json(legacy.get("role"), MSAA_STATIC_TEXT_ROLE)
                and legacy.get("hasDefaultAction") is False
                and type(legacy.get("state")) is int
                and legacy["state"] in MSAA_PASSIVE_TEXT_STATES,
                "UIA hit is not a direct provider cell or verified passive Legacy text")
    else:
        require("legacyIAccessible" not in hit,
                "UIA hit is not a direct provider cell with consistent Legacy evidence")
    return "direct-provider-cell-text"
