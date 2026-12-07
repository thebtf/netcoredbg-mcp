"""Bind the installed debug-gui Open example to its independently sampled receiver."""

import json
import re
from zipfile import ZipFile

from .native_protocol_prompt_exception import console_text
from .native_protocol_prompt_grid import PROMPT, TITLE
from .native_provider_evidence import original_tool_pairs, require_single_lifetime
from .native_replacement_verify import require, sha256
from .native_target_binding_consumer import require_runner
from .native_window_discovery_consumer import Call, TITLES, call, state, tree_facts
from .native_window_read_pair import drained

TOOL = "ui_file_dialog"
DIALOG_TITLE = "Discovery File Dialog"
LITERAL_PATH = "C:/data/test.txt"
OPEN_MARKER = "ncd-034-open-input"
ORIGINAL_SHA256 = "1153107f04cb1f615b20cc8183aade1593da916e31c19cf013809b93abf8b565"


def prompt_step(exchange):
    lines, title = console_text(exchange, PROMPT, TITLE)
    candidates = [(index, line) for index, line in enumerate(lines) if line.startswith("| Complete file dialog |")]
    require(len(candidates) == 1, "missing or duplicate file dialog example")
    index, line = candidates[0]
    match = re.fullmatch(r'\| Complete file dialog \| (ui_file_dialog\(path="([^"\n]+)"\)) — enters path and clicks Open \|', line)
    if index <= title or match is None or match[2] != LITERAL_PATH:
        raise ValueError("file dialog example changed its literal Open")
    return {"promptRequestId": exchange["request"]["id"], "messageIndex": 0, "line": index + 1,
            "literal": match[1], "params": {"name": TOOL, "arguments": {"path": match[2]}}}


def require_owned_open(before, fixture, path):
    bound = state(fixture, required=("main",))
    require((before.get("pid"), before.get("processStartTicks"), before.get("ownerHandle")) ==
            (bound["pid"], bound["started"], bound["windows"]["main"]["hwnd"])
            and before.get("schemaVersion") == 1 and before.get("role") == "main"
            and before.get("title") == DIALOG_TITLE and before.get("kind") == "open"
            and isinstance(before.get("dialogHandle"), str) and before["dialogHandle"].isdigit()
            and int(before["dialogHandle"]) > 0 and before["dialogHandle"] != before["ownerHandle"]
            and all(type(before.get(field)) is int and before[field] > 0 for field in ("generation", "openSeq", "seq"))
            and before.get("phase") == "open" and before.get("dialogVisible") is True
            and before.get("fileOkCount") == 0 and before.get("dialogResult") is None
            and before.get("markerRead") is None and not before.get("error") and not before.get("commandError"),
            "the Open picker is not untouched and owned by the original fixture")
    require(before.get("expectedPath") == path.replace("/", "\\"), "the original fixture staged a different file path")


def replay_effect(answer, before, after, fixture):
    path = answer.arguments.get("path")
    require(isinstance(path, str) and answer.arguments == {"path": path}, "Open changed its exact tool arguments")
    request_id = answer.request["id"]
    require(before.get("nextRequest") == request_id and after.get("nextRequest") == request_id + 1,
            "the receiver samples did not bracket the original Open request")
    opened, closed = before["observation"], after["observation"]
    require_owned_open(opened, fixture, path)
    payload = answer.body
    require(answer.error is None and payload.get("completed") is True and payload.get("path") == path
            and payload.get("input_status") == "acknowledged" and payload.get("application_outcome") == "unconfirmed"
            and payload.get("editMethod") in ("set_value(id=1148)", "set_value(edit within id=1148)",
                                               "replace_selection(edit id=1001 within id=FileNameControlHost)")
            and payload.get("buttonMethod") == "invoke(id=1)", "MCP did not acknowledge only the requested Open input")
    identity = ("pid", "processStartTicks", "ownerHandle", "dialogHandle", "generation", "openSeq", "title", "role")
    require(all(closed.get(field) == opened.get(field) for field in identity)
            and closed["seq"] > opened["seq"] and closed.get("kind") == "open"
            and closed.get("phase") == "closed" and closed.get("dialogDestroyed") is True
            and closed.get("dialogVisible") is False and closed.get("dialogResult") is True
            and closed.get("outcome") == "accepted" and closed.get("fileOkCount") == 1
            and not closed.get("error") and not closed.get("commandError"),
            "the original Open receiver did not acknowledge exactly one acceptance")
    expected = path.replace("/", "\\")
    require(all(closed.get(key) == expected for key in ("expectedPath", "acceptedPath", "returnedPath"))
            and closed.get("markerRead") == OPEN_MARKER and closed.get("markerWritten") is None,
            "the application did not read the independent marker from the requested path")
    return {"toolRequestId": request_id, "receiverPath": expected, "markerRead": closed["markerRead"],
            "inputStatus": payload["input_status"], "applicationOutcome": payload["application_outcome"]}


def require_original_main(answer):
    require(answer.error is None and [root["title"] for root in tree_facts(answer.body)["roots"]] == [TITLES["main"]],
            "the installed peer did not observe the original main window before opening the picker")


def require_selected_open(answer):
    require(answer.error is None and answer.body.get("switched") is True and answer.body.get("title") == DIALOG_TITLE,
            "the installed peer did not select the owned Open picker")


async def open_from_prompt(wire, own, fixture, source_sha):
    require_runner(source_sha)
    step = prompt_step(await wire.call("prompts/get", PROMPT))
    debug = await call(wire, "get_debug_state")
    require(debug.error is None and debug.body.get("debuggeePid") == fixture["pid"],
            "the installed peer names a different receiver")
    require_original_main(await call(wire, "ui_get_window_tree", {"max_depth": 0}))
    opened = await own.command(wire, "open-file-dialog", "open", "prompt-open:picker")
    require_owned_open(opened, fixture, LITERAL_PATH)
    require_selected_open(await call(wire, "ui_switch_window", {"name": DIALOG_TITLE}))
    before = await own.command(wire, "sample-file-dialog", "open", "prompt-open:before")
    next_before = wire.next_id
    require_owned_open(before, fixture, LITERAL_PATH)
    require(all(before[key] == opened[key] for key in ("dialogHandle", "generation", "openSeq")),
            "the original Open picker changed before dispatch")
    answer = await call(wire, **step["params"])
    after = await own.command(wire, "sample-file-dialog", "closed", "prompt-open:after", retain_receiver_error=True)
    return {**step, **replay_effect(answer, {"observation": before, "nextRequest": next_before},
                                   {"observation": after, "nextRequest": wire.next_id}, fixture)}


def replay(frames, before, after, fixture):
    messages = [(frame["direction"], json.loads(frame["text"])) for frame in frames]
    prompts = [message for direction, message in messages if direction == "sent" and message.get("method") == "prompts/get"]
    require(len(prompts) == 1, "missing or duplicate original prompt request")
    render = prompts[0]
    replies = [message for direction, message in messages if direction == "received" and message.get("id") == render["id"]]
    require(len(replies) == 1 and render.get("jsonrpc") == replies[0].get("jsonrpc") == "2.0"
            and "method" not in replies[0], "invalid original prompt reply")
    step = prompt_step({"request": render, "response": replies[0]})
    pairs = original_tool_pairs(frames)
    opens = [pair for pair in pairs.values() if pair["request"]["params"].get("name") == TOOL]
    require(len(opens) == 1 and opens[0]["request"]["params"] == step["params"],
            "original Open request did not follow the exact rendered path")
    request, response = opens[0]["request"], opens[0]["response"]
    require(messages.index(("sent", render)) < messages.index(("received", replies[0]))
            < messages.index(("sent", request)) < messages.index(("received", response)),
            "Open did not follow the original prompt on the same wire")
    lifetime = require_single_lifetime(pairs, {TOOL: {"firstRequest": request["id"], "nextStageRequest": after["nextRequest"]}})
    controls = [("get_debug_state", {}), ("ui_get_window_tree", {"max_depth": 0}),
                ("ui_switch_window", {"name": DIALOG_TITLE})]
    active = [pair for ident, pair in pairs.items() if lifetime["start_debug"] < ident < request["id"]]
    require([pair["request"]["params"] for pair in active] ==
            [{"name": name, "arguments": arguments} for name, arguments in controls],
            "missing original debugger receiver binding")
    positions = [messages.index((direction, pair[key])) for pair in [*active, opens[0]]
                 for direction, key in (("sent", "request"), ("received", "response"))]
    require(positions == sorted(positions), "the Open owner was not observed before dispatch")
    debug, tree, select = [Call(name, arguments, pair["request"], pair["response"])
                           for (name, arguments), pair in zip(controls, active, strict=True)]
    require(debug.error is None and debug.body.get("debuggeePid") == fixture["pid"],
            "the installed peer names a different receiver")
    require_original_main(tree)
    require_selected_open(select)
    return {**step, **replay_effect(Call(TOOL, step["params"]["arguments"], request, response), before, after, fixture)}


def replay_original(path):
    """Reuse NCD-034 47936472842/1 original 16110688848, without crediting a prompt use."""
    require(sha256(path) == ORIGINAL_SHA256, "wrong original NCD-034 dialog ZIP")
    with ZipFile(path) as archive:
        require(archive.testzip() is None, "corrupt original NCD-034 dialog ZIP")
        prefix = "wpf-candidate-"
        require(drained(json.loads(archive.read(prefix + "processes.json"))), "original package did not drain naturally")
        originals = original_tool_pairs(json.loads(archive.read(prefix + "wire.json")))
        pair = originals[14]
        params = pair["request"]["params"]
        require(params["name"] == TOOL, "wrong original NCD-034 Open request")
        rows = [json.loads(line) for line in archive.read(prefix + "fixture-witnesses.jsonl").splitlines()]
        before, after = (next(row for row in rows if row["label"] == label)
                         for label in ("open:selected-wrong-mode:after", "open:after"))
        fixture = next(row["observation"] for row in rows if row["label"] == "main")
        return replay_effect(Call(TOOL, params["arguments"], pair["request"], pair["response"]), before, after, fixture)
