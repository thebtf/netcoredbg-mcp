"""Platform-specific installed effects for the NCD-043 prompt receipt."""

import asyncio
import base64
import hashlib
import json
import subprocess
from argparse import Namespace
from functools import partial

from . import native_installed_pair as pair
from . import native_protocol_content_runner as runner
from . import native_protocol_negotiation as negotiation
from . import native_protocol_prompt_grid as grid
from . import native_protocol_prompt_open as literal_open
from . import native_protocol_qualification as qualification
from .native_lifecycle_launch import payload, refusal_of
from .native_protocol_prompt_examples import ordered_exchanges
from .native_protocol_replay import target_path
from .native_provider_evidence import original_tool_pairs
from .native_replacement_verify import load, require
from .native_window_discovery_consumer import Call
from .native_window_read_pair import drained

GUI = "prompt:debug-gui"
VISUAL = "prompt:debug-visual"
LINUX = "negotiated-ui-absence-or-refusal"
RECEIVER = "raw/windows-receiver.json"
RECEIVER_LIMIT = 4 * 1024 * 1024
GRID = "grid"
OPEN = "file-picker"
DRAG = "drag"
ANNOTATED = "annotated-click"
MODIFIERS = "persistent-modifiers"
DRAG_LITERAL = 'ui_drag(from_automation_id="src", to_automation_id="dst", speed_ms=200)'
ANNOTATE_LITERAL = "ui_take_annotated_screenshot(max_depth=3, interactive_only=True)"
MARK_LITERAL = "ui_click_annotated(element_id=1)"
WINDOWS_PROBES = {
    "ui_realize_virtualized_item": {"container_automation_id": "CueDataGrid", "prop_name": "AutomationId", "value": "CueDataGrid_Row_150"},
    "ui_file_dialog": {"path": literal_open.LITERAL_PATH},
    "ui_hold_modifiers": {"modifiers": ["ctrl"]},
    "ui_take_annotated_screenshot": {"max_depth": 3, "interactive_only": True},
    "ui_drag": {"from_automation_id": "src", "to_automation_id": "dst", "speed_ms": 200},
}


def child_count(platform):
    if platform == "linux-x64":
        return len(runner.SIDES)
    # Each cell owns a peer and a decoy. Four cells also execute native setup.
    return 3 * len(qualification.GUI) - 1


def wire_member(cell):
    return f"raw/windows/{cell}-wire.json"


def receiver_member(cell):
    return f"raw/windows/{cell}-receiver.json"


def window_wire(directory, label):
    entry = load(directory / f"{label}-setup.json")["mcpServers"]["netcoredbg"]
    return {"command": [entry["command"], *entry["args"]], "frames": load(directory / f"{label}-wire.json"),
            "exchanges": []}


def locate(render, literal, prefix="", *, after_heading=None):
    lines = render["response"]["result"]["messages"][0]["content"]["text"].splitlines()
    start = lines.index(after_heading) + 1 if after_heading else 0
    end = next((i for i in range(start, len(lines)) if lines[i].startswith("#")), len(lines)) if after_heading else len(lines)
    positions = [i + 1 for i in range(start, end) if literal in lines[i] and lines[i].startswith(prefix)]
    require(len(positions) == 1, f"Missing or ambiguous rendered occurrence: {literal}")
    return {"promptRequestId": render["request"]["id"], "messageIndex": 0, "line": positions[0], "literal": literal}


def journal(path):
    return [json.loads(line) for line in path.read_bytes().splitlines()]


async def linux_probe(wire, _markers):
    await wire.request("initialize", {"protocolVersion": runner.PROTOCOL,
                                      "clientInfo": {"name": "qualification-platform", "version": "1"}, "capabilities": {}})
    await wire.send(method="notifications/initialized", params={})
    await wire.call("prompts/get", {"name": "debug-gui"})
    await wire.call("prompts/get", {"name": "debug-visual"})
    tools, _, _ = await wire.catalog("tools/list", "tools", "name")
    await wire.call("tools/call", {"name": "get_debug_state", "arguments": {}})
    for name, arguments in WINDOWS_PROBES.items():
        if name in tools:
            await wire.call("tools/call", {"name": name, "arguments": arguments})
    await wire.call("tools/call", {"name": "get_debug_state", "arguments": {}})


def retain_linux_connection(record, side, connections):
    record(f"raw/linux-ui-{side}.json", connections["legacy"])


def capture(checkout, work, output, candidate, reference, adapter, record):
    if candidate.job.platform == "linux-x64":
        for side, entry in (("reference", reference.executable), ("candidate", candidate.executable)):
            home = work / f"linux-ui-{side}"
            argv = ["--legacy-compat"] if side == "candidate" else []
            negotiation.capture_installed(negotiation.PLATFORM_REFUSAL, entry, argv, home, adapter,
                                          partial(retain_linux_connection, record, side))
        return

    from . import native_held_modifier_consumer as modifiers
    from . import native_owned_drag_consumer as drag
    from . import native_wpf_journey_consumer as wpf
    from .native_protocol_prompt_grid_capture import capture_grid
    from .native_window_discovery_runner import capture_side, fixture_runtime, private_environment

    stage = work / "ui"
    stage.mkdir()
    dotnet = pair.dotnet_host()
    require(dotnet is not None, "The Windows fixture requires dotnet")
    runtime = fixture_runtime(dotnet, stage / "runtime")
    fixture_name = "ProviderAttachFixture"
    project = checkout / "tests/fixtures" / fixture_name / f"{fixture_name}.csproj"
    fixture = stage / "binary" / f"{fixture_name}.dll"
    subprocess.run([dotnet, "build", project, "-c", "Debug", "-o", fixture.parent, "--disable-build-servers"],
                   cwd=checkout, timeout=120, check=True)
    host = candidate.executable
    bridge = host.parent / "bridge/FlaUIBridge.exe"
    paths = fixture, host, bridge, adapter, runtime
    with fixture.open("rb") as stream:
        dll = stream.read(RECEIVER_LIMIT + 1)
    require(0 < len(dll) <= RECEIVER_LIMIT, "Invalid shared Windows receiver size")
    fixture_sha = hashlib.sha256(dll).hexdigest()
    record(RECEIVER, {"program": str(fixture), "dllBase64": base64.b64encode(dll).decode("ascii")})

    base = output / "windows"
    base.mkdir()
    dest = base / "grid"
    dest.mkdir()
    workspace = stage / "grid"
    asyncio.run(capture_grid(candidate.job.source, paths, workspace, dest, {}))
    label = "literal-prompt-grid-wpf-candidate"
    record(wire_member(GRID), window_wire(dest, label))
    record(receiver_member(GRID), {
        "program": str(fixture), "oracle": str(workspace / "fixture"),
        "samples": [load(dest / f"{label}-{mark}.json") for mark in grid.LABELS],
        "processes": load(dest / f"{label}-processes.json"), "retirement": load(dest / f"{label}-retirement.json"),
    })

    dest = base / "open"
    dest.mkdir()
    stamp = {**candidate.header, "scope": "qualification", "requestedProfiles": ["primary"],
             "requestedReferenceFrameworks": [], "fixtureSha256": fixture_sha}
    pair.save(dest / "identity.json", stamp)
    asyncio.run(literal_open.capture_open(candidate.job.source, paths, stage / "open", dest, {}))
    label = "wpf-candidate"
    record(wire_member(OPEN), window_wire(dest, label))
    record(receiver_member(OPEN), {
        "stamp": stamp, "images": {key: str(value) for key, value in (
            ("host", host), ("bridge", bridge), ("debugger", adapter), ("runtime", runtime))},
        "samples": [json.loads(line) for line in (dest / f"{label}-fixture-witnesses.jsonl").read_bytes().splitlines()],
        "processes": load(dest / f"{label}-processes.json"), "cleanup": load(dest / "literal-open-cleanup.json"),
    })


    for cell, journey, tools, decoy in (
        (DRAG, partial(drag.journey, prompt_linked=True), (drag.TOOL,),
         {"NATIVE_DISCOVERY_POINTER": "1", "NATIVE_DISCOVERY_OWNED_DRAG": "1", "NATIVE_DISCOVERY_PROMPT_DRAG": "1",
          "NATIVE_DISCOVERY_PHYSICAL_CLICK_WITNESS": "1"}),
        (MODIFIERS, partial(modifiers.journey, prompt_linked=True),
         (modifiers.HOLD, modifiers.GET, modifiers.SELECTOR_CLICK, modifiers.RELEASE), modifiers.PROFILE),
    ):
        dest = base / cell
        dest.mkdir()
        asyncio.run(capture_side("candidate", "wpf", paths, stage / cell, dest, {}, journey=journey, tools=tools,
                                 decoy_environment=decoy, configured_bridge=True))
        record(wire_member(cell), window_wire(dest, label))
        record(receiver_member(cell), {"fixture": journal(dest / f"{label}-fixture-witnesses.jsonl"),
                                      "decoy": journal(dest / f"{label}-decoy-witnesses.jsonl"),
                                      "processes": load(dest / f"{label}-processes.json")})

    dest, workspace = base / ANNOTATED, stage / ANNOTATED
    env = private_environment(workspace, host, adapter, bridge, runtime)
    pair.require_no_python(env)
    options = Namespace(sha=candidate.job.source, host=host, bridge=bridge, debugger=adapter, fixture=fixture,
                        root=workspace, evidence=dest, launch_env=env, raster_annotated_click=True,
                        raster_annotations=False, raster_geometry=False, raster_admission=False, raster_evidence=False,
                        raster_compositor=None, raster_bitblt_diagnostic=False)
    cleanup = asyncio.run(wpf.qualify(options, prompt_linked=True))
    record(wire_member(ANNOTATED), {"command": [str(host), "--legacy-compat"],
                                   "frames": load(dest / "frames.json"), "exchanges": []})
    record(receiver_member(ANNOTATED), {"samples": load(dest / "captures.json"), "cleanup": cleanup,
                                       "hdPng": base64.b64encode((dest / "button-index-hd.png").read_bytes()).decode("ascii")})
    require(pair.sha256(fixture) == fixture_sha,
            "The shared Windows receiver changed after capture")


def tool_refusal(reply):
    if "error" in reply:
        return reply["error"]["message"]
    result = reply["result"]
    try:
        return refusal_of(*payload(result))
    except json.JSONDecodeError:
        blocks = result.get("content", [])
        require(result.get("isError") is True and len(blocks) == 1 and blocks[0].get("type") == "text",
                "The original tool response does not have a valid refusal")
        return blocks[0]["text"]


def platform_refusal(connection):
    negotiation.require_owned_lifetime(connection, "Linux UI observation", "linux-x64")
    negotiation.require_clean_pagination_eof(connection)
    rows = list(ordered_exchanges(connection["frames"]))
    require(rows[0]["response"]["result"]["protocolVersion"] == runner.PROTOCOL,
            "The platform observation did not negotiate released stdio")
    tools = {}
    pages = [row for row in rows if row["request"]["method"] == "tools/list"]
    require(bool(pages), "Missing negotiated UI inventory")
    for index, row in enumerate(pages):
        cursor = row["response"]["result"].get("nextCursor")
        result = row["response"]["result"]["tools"]
        names = [entry["name"] for entry in result]
        require(len(set(names)) == len(names) and not set(names) & tools.keys(), "Ambiguous UI inventory")
        tools.update({entry["name"]: row["request"]["id"] for entry in result})
        if index + 1 == len(pages):
            require(not cursor, "Incomplete Linux UI inventory")
        else:
            require(bool(cursor) and pages[index + 1]["request"]["params"]["cursor"] == cursor,
                    "Wrong Linux UI inventory continuation")
    start, *actions, stop = (row for row in rows if row["request"]["method"] == "tools/call")
    state = {"name": "get_debug_state", "arguments": {}}
    require(start["request"]["params"] == stop["request"]["params"] == state,
            "The UI checks lack an original before and after state")
    states = []
    for row in (start, stop):
        reply = row["response"]
        require(isinstance(reply.get("result"), dict), "UI platform checks lack a successful state reply")
        is_error, body = payload(reply["result"])
        data = body.get("data")
        require(refusal_of(is_error, body) is None and body.get("state") == "idle"
                and isinstance(data, dict) and refusal_of(False, data) is None
                and all(data.get(key) is None and body.get(key) is None for key in ("debuggeePid", "processId")),
                "UI platform checks require successful idle state without a target")
        states.append(data)
    require(states[0] == states[1], "UI platform checks changed the receiver")
    sent = iter(actions)
    dispositions = {}
    for name, arguments in WINDOWS_PROBES.items():
        if name not in tools:
            dispositions[name] = {"outcome": "not-advertised"}
            continue
        row = next(sent, None)
        require(row is not None and row["request"]["params"] == {"name": name, "arguments": arguments},
                f"Missing exact Linux UI refusal for {name}")
        reason = tool_refusal(row["response"])
        message = reason.lower() if isinstance(reason, str) else ""
        require(any(text in message for text in ("no active debug session", "no debug session is active",
                                                 "no ui backend available", "windows-only", "requires windows"))
                or message == "an owned local launch is required."
                or (name == "ui_take_annotated_screenshot" and message == "no debug process.")
                or (name == "ui_drag" and message == "element 'src' not in cache. call ui_get_window_tree first."),
                f"Linux accepted or did not explicitly refuse {name} for the expected no-target/platform reason")
        dispositions[name] = {"outcome": "refused-without-target", "requestId": row["request"]["id"], "reason": reason}
    require(next(sent, None) is None, "Unexpected Linux UI action")
    return {"dispositions": dispositions, "stateBefore": start, "stateAfter": stop, "eof": connection["afterClose"]}


def linux_replay(reference, candidate, *, profile):
    left, right = map(platform_refusal, (reference, candidate))
    rows = ordered_exchanges(candidate["frames"])
    name = profile.split(":", 1)[1]
    render, = [row for row in rows if row["request"].get("params") == {"name": name}]
    use = []
    if name == "debug-gui":
        literal = "get_debug_state()"
        message = render["response"]["result"]["messages"][0]["content"]["text"]
        line = next(number for number, text in enumerate(message.splitlines(), 1) if literal in text)
        use.append({"member": "raw/linux-ui-candidate.json", "renderId": render["request"]["id"],
                    "callId": right["stateBefore"]["request"]["id"], "literal": literal, "messageIndex": 0, "line": line})
    return {"prompt": name, "toolNames": list(WINDOWS_PROBES)}, left, {
        **right, "promptProfile": profile, "promptUses": use, "platformOnly": not use,
    }


def receiver_digest(original, program):
    require(original["program"] == program and target_path(program).is_absolute(),
            "The Windows replay launched a different receiver fixture")
    encoded = original["dllBase64"]
    require(isinstance(encoded, str) and len(encoded) <= 4 * ((RECEIVER_LIMIT + 2) // 3),
            "Oversized shared Windows receiver original")
    dll = base64.b64decode(encoded, validate=True)
    require(0 < len(dll) <= RECEIVER_LIMIT, "Invalid shared Windows receiver original size")
    return hashlib.sha256(dll).hexdigest()


def replay_grid(wire, witness, fixture):
    program = witness["program"]
    request, expected, actual = qualification.replay_grid(
        wire, witness["samples"], witness["processes"], witness["retirement"],
        program=target_path(program), oracle_dir=target_path(witness["oracle"]),
        program_sha=receiver_digest(fixture, program), wire_member=wire_member(GRID),
    )
    return request, expected, {**actual, "promptProfile": GUI}


def replay_open(wire, witness, fixture):
    from .native_protocol_qualification_job import ROUTE

    frames, images = wire["frames"], witness["images"]
    pairs = original_tool_pairs(frames)
    launch, = [row["request"]["params"]["arguments"] for row in pairs.values()
               if row["request"]["params"]["name"] == "start_debug"]
    result = literal_open.replay_capture(
        frames, witness["samples"], witness["processes"], witness["cleanup"], launch, witness["stamp"],
        receiver_digest(fixture, launch["program"]), **images,
        route={**ROUTE, "NCD043_PLATFORM": "windows-x64"},
    )
    from .native_protocol_qualification_prompts import binding

    exchange = pairs[result["toolRequestId"]]
    return exchange["request"], {"leasedFile": witness["cleanup"]["fileIdentity"]}, {
        "reply": exchange["response"], "receiver": result, "retirement": witness["cleanup"],
        "promptProfile": GUI, "promptUses": [binding(wire_member(OPEN), result)],
    }


def one_render(frames, profile):
    render, = [row for row in ordered_exchanges(frames) if row["request"].get("params") == {"name": profile}]
    return render


def tool_call(exchange):
    return Call(**exchange["request"]["params"], request=exchange["request"], response=exchange["response"])


def replay_drag(wire, witness):
    from .native_owned_drag_consumer import require_drag, require_drag_response, require_no_input
    from .native_protocol_qualification_prompts import binding
    from .native_provider_evidence import require_single_lifetime

    frames = wire["frames"]
    render = one_render(frames, "debug-gui")
    pairs = original_tool_pairs(frames)
    exchange, = [row for row in pairs.values() if row["request"]["params"]["name"] == "ui_drag"]
    drag = tool_call(exchange)
    require(drag.arguments == WINDOWS_PROBES["ui_drag"], "Wrong rendered drag arguments")
    target = {row["label"]: row for row in witness["fixture"]}
    foreign = {row["label"]: row for row in witness["decoy"]}
    key = "literal-drag/"
    before, after = target[key + "before"], target[key + "after"]
    other, untouched = foreign[key + "before"], foreign[key + "after"]
    desktop = target[key + "desktop"]["observation"]
    request_id = drag.request["id"]
    require(before["nextRequest"] == other["nextRequest"] == request_id
            and after["nextRequest"] == untouched["nextRequest"] == target[key + "desktop"]["nextRequest"] == request_id + 1,
            "Drag witnesses did not bracket the original call")
    lifetime = require_single_lifetime(pairs, {"drag": {"firstRequest": request_id, "nextStageRequest": request_id + 1}})
    tree, = [tool_call(row) for ident, row in pairs.items() if lifetime["start_debug"] < ident < request_id
             and row["request"]["params"]["name"] == "ui_get_window_tree"]
    require(not tree.error and tree.arguments == {"max_depth": 6}, "Drag lacks the original selector tree")
    before, after, other, untouched = (row["observation"] for row in (before, after, other, untouched))
    require((before["pid"], before["processStartTicks"], before["hwnd"]) ==
            (after["pid"], after["processStartTicks"], after["hwnd"])
            and other["pid"] != before["pid"] and untouched["pid"] == other["pid"]
            and untouched["sampledSeq"] == other["sampledSeq"] + 1
            and all(other["events"][key] == untouched["events"][key] for key in ("key", "mouse", "invoke"))
            and desktop["released"] is True and drained(witness["processes"]), "Drag receiver, decoy or retirement changed")
    require_no_input(other["pointer"], untouched["pointer"])
    points = {tuple(row["point"][key] for key in ("x", "y")): (tuple(row["client"]), row["dpi"]) for row in desktop["points"]}
    require_drag_response(drag, before["drag"]["start"], before["drag"]["end"])
    effect = require_drag(before, after, control=False, route=drag.body["path_points"],
                          local=lambda point: points[(point["x"], point["y"])])
    anchor = locate(render, DRAG_LITERAL, "| Drag (threshold-safe) |")
    return exchange["request"], {"decoyBefore": other["events"], "decoyAfter": untouched["events"]}, {
        "reply": exchange["response"], "receiver": effect, "retirement": witness["processes"], "promptProfile": GUI,
        "promptUses": [binding(wire_member(DRAG), {**anchor, "toolRequestId": request_id})],
    }


def modifier_literals():
    from .native_held_modifier_consumer import PROMPT_ROWS

    return {"hold": 'ui_hold_modifiers(modifiers=["ctrl"])',
            **{f"click-{row}": f'ui_click(automation_id="{row}")' for row in PROMPT_ROWS},
            "release-all": 'ui_release_modifiers(modifiers="all")'}


def replay_modifiers(wire, witness):
    from . import native_held_modifier_consumer as modifiers
    from .native_protocol_qualification_prompts import binding

    frames = wire["frames"]
    render = one_render(frames, "debug-gui")
    effect = modifiers.replay(frames, witness["fixture"], witness["decoy"], witness["processes"], prompt_linked=True)
    pairs = original_tool_pairs(frames)
    anchors = []
    for label, literal in modifier_literals().items():
        anchor = locate(render, literal, after_heading="### Ctrl+click multi-select workflow")
        anchors.append({**anchor, "toolRequestId": effect["requests"][label]["firstRequest"]})
    replies = [pairs[row["toolRequestId"]] for row in anchors]
    return {"calls": [row["request"] for row in replies]}, {"selectionBefore": []}, {
        "replies": [row["response"] for row in replies], "receiver": effect, "retirement": witness["processes"],
        "promptProfile": GUI, "promptUses": [binding(wire_member(MODIFIERS), anchor) for anchor in anchors],
    }


def replay_annotated(wire, witness):
    from .native_physical_click_consumer import require_delivery, require_no_delivery
    from .native_protocol_qualification_prompts import binding
    from .native_target_binding_consumer import ACTION

    render = one_render(wire["frames"], "debug-visual")
    pairs = original_tool_pairs(wire["frames"])
    _initial, snapshot, click, stop = witness["samples"]
    require([row["stage"] for row in (snapshot, click, stop)] == ["button-index", "click-published-mark", "stop"],
            "Wrong rendered annotation stages")
    capture, action, retired = (pairs[row["requestId"]] for row in (snapshot, click, stop))
    capture_id, action_id = (row["request"]["id"] for row in (capture, action))
    require(render["request"]["id"] < capture_id < action_id < stop["requestId"]
            and capture["request"]["params"] == {"name": "ui_take_annotated_screenshot", "arguments": {
                    "max_depth": 3, "interactive_only": True, "compact": False, "format": "png"}},
            "Original capture does not implement the prompt options")
    blocks = capture["response"]["result"]["content"]
    _, meta = qualification.prompt_tool_payload(capture["response"]["result"])
    hd = base64.b64decode(witness["hdPng"], validate=True)
    require(meta == snapshot["metadata"] and hashlib.sha256(hd).hexdigest() == meta["sha256"]
            and hashlib.sha256(base64.b64decode(blocks[0]["data"], validate=True)).hexdigest() == meta["preview_sha256"],
            "Original annotation bytes or index changed")
    index, = [i for i, row in enumerate(meta["elements"]) if row["automationId"] == ACTION]
    mark = meta["elements"][index]
    reply = tool_call(action)
    before, after, decoy_before, decoy_after = (click[key] for key in ("before", "after", "foreignBefore", "foreignAfter"))
    require(not reply.error and reply.name == "ui_click_annotated" and reply.arguments == {"element_id": mark["id"]}
            and reply.body == {"clicked": True, "element": mark["name"], "position": click["point"]}
            and before["pid"] == after["pid"] == meta["process_id"] == snapshot["window"]["pid"]
            and int(before["hwnd"]) == int(after["hwnd"]) == meta["hwnd"]
            and before["invokeCount"] + 1 == after["invokeCount"] and click["buttonReleased"] is True,
            "The published mark did not activate the original receiver exactly once")
    packet_pair = require_delivery(before["pointer"], after["pointer"], click["point"], client=tuple(click["client"]), dpi=click["dpi"])
    require_no_delivery(decoy_before["pointer"], decoy_after["pointer"])
    stopped = tool_call(retired)
    cleanup = witness["cleanup"]
    require(stopped.name == "stop_debug" and not stopped.error and stopped.envelope["state"] == "idle"
            and stopped.body.get("success") is True, "Stop did not successfully retire the annotated receiver")
    require(cleanup["clean"] is True and cleanup["natural_eof"] is True and cleanup["stop_removed_hd_files"] is True
            and cleanup["exitCode"] == cleanup["stdoutBytesAfterClose"] == 0 and cleanup["remainingPids"] == []
            and {cleanup["hostPid"], before["pid"]} <= set(cleanup["observedPids"]),
            "The annotated receiver or images did not retire")
    captures = [binding(wire_member(ANNOTATED), {**locate(render, ANNOTATE_LITERAL), "toolRequestId": capture_id}),
                binding(wire_member(ANNOTATED), {**locate(render, MARK_LITERAL), "toolRequestId": action_id},
                        operandSources={"element_id": {"replyId": capture_id, "path": ["content", 1, "text", "elements", index, "id"]}})]
    return {"capture": capture["request"], "click": action["request"]}, {"decoyPid": decoy_before["pid"]}, {
        "metadata": meta, "receiver": packet_pair, "retirement": cleanup, "promptProfile": VISUAL, "promptUses": captures,
    }


def observers(platform):
    if platform == "linux-x64":
        members = "raw/linux-ui-reference.json", "raw/linux-ui-candidate.json"
        return {key: (members, partial(linux_replay, profile=profile)) for key, profile in (
            (GUI, GUI), (VISUAL, VISUAL), (f"debug-gui/{LINUX}", GUI),
        )}
    effects = {GRID: replay_grid, OPEN: replay_open, DRAG: replay_drag, MODIFIERS: replay_modifiers, ANNOTATED: replay_annotated}
    cells = {}
    for cell, observer in effects.items():
        names = (wire_member(cell), receiver_member(cell))
        cells[cell] = ((*names, RECEIVER) if cell in (GRID, OPEN) else names, observer)
    return {GUI: cells[GRID], VISUAL: cells[ANNOTATED], **{f"debug-gui/{cell}": value for cell, value in cells.items()}}
