"""Capture and replay the complete installed Windows NCD-034 evidence cell."""

import argparse
import asyncio
import json
import math
import os
import re
import secrets
import shutil
from functools import partial
from pathlib import Path, PureWindowsPath
from zipfile import ZipFile

from . import native_file_dialog_consumer as dialog
from . import native_grid_gesture_consumer as gesture
from . import native_grid_range_consumer as grid_range
from . import native_grid_reads_consumer as reads
from . import native_grid_row_actions_consumer as row_actions
from . import native_grid_stale_consumer as stale
from . import native_virtualized_item_consumer as realize
from .installed_python_reference import DIGEST, RELEASE, REFERENCE, compare, fetch_wheel, install_and_capture, release_dependencies
from .native_provider_evidence import original_tool_pairs
from .native_replacement_bootstrap import unpack
from .native_replacement_verify import check_equal, encoded, frozen, identity, load, require, save, sha256, stream_sha256
from .native_target_binding_consumer import require_runner
from .native_ui_qualification_pair import CARD as PAIRED_CARD
from .native_ui_qualification_pair import PLATFORM, PreparedPair, attachment_identity, staged_file
from .native_window_discovery_consumer import Call, DecoyOracle, Recorder, call, require_fresh_pair, wait_for_phase, witness_log
from .native_window_discovery_runner import capture_side, exited_cleanly, fixture_runtime
from .native_window_read_pair import drained

CARD = "NCD-034"
TOOLS = ("ui_grid", "ui_realize_virtualized_item", "ui_file_dialog")
CASES = ("AC-034-1", "AC-034-2")
HEADER = ("card", "sourceSha", "platform", "packageSha256")
CANDIDATE = ("realize", "reads", "options", "range", "rows", "leading", "reveal", "dialog", "stale")
PAIRED_RAW = "raw/grid-dialog"
REFERENCE_STAGES = tuple(stage for stage in CANDIDATE if stage != "stale") + ("closed",)
# IDs and archive hashes identify the released *side* of these immutable captures.
ORIGINALS = {
    "realize": ("15962919998", "43f70ed965d965a44e640968ca7fa17f94d20ddd0c9f6644fa678ca06782dbec", "owned-reads"),
    "reads": ("15952582413", "0b8c004f5ae5a57f0b6dd982d69b745e0f616259966ece6b4b7f155036e2935e", "grid-reads"),
    "range": ("15983690583", "cee9479eb54177b36980800099866c7952e90c10b8f7607ba60d0136bfaf26a9", "grid-selection"),
    "rows": ("15952033339", "a34f5b50118736973fee9ae2de9d7dbca285ff059e1a1586b099266b6b95e997", "grid-row-actions"),
    "leading": ("16098269518", "be5671029a1a4f30492569791d17bb33f5000d0dd10a97992f7de973f640e301", "grid-row-gestures"),
    "reveal": ("16102209010", "6ca90fdf21ec50df4393b09f34543159ce007b046bb4f35f3ede720f30f1ea75", "grid-row-gestures"),
    "dialog": ("15952909784", dialog.ORIGINALS["15952909784"], "file-dialogs"),
    "closed": ("15974176997", dialog.ORIGINALS["15974176997"], "file-dialog-closed-open"),
}

# Each entry identifies the original request IDs for one independently observable operation.
READ_GROUPS = {
    "action-catalog": (5,), "visible_rows": (6, 7), "snapshot": (8, 9, 10), "selected_rows": (11, 12, 13, 17),
    "get_state": (14, 15), "default-selector": (16,), "assert_range": (18, 19, 20), "combined-selector": (21,),
    "virtualized-read": (22,), "viewport": (23,),
}
GRID_PROFILES = {
    "automation_id": ("combined-selector", "The Grid ID and name must match the same target."),
    "column": ("right_click_row", "The original Note cell received the right-click and context menu."),
    "columns": ("snapshot", "Name and Note were projected, including the empty Note. The unknown column was omitted."),
    "control_type": ("snapshot-options", "DataGrid accepted the bound Grid and Button refused it without effect."),
    "end_index": ("select_range", "The receiver selected both endpoints of the requested inclusive range."),
    "ensure_visible": ("double_click_row", "Opt-in allowed reveal of the original data row before the first down."),
    "expect": ("viewport", "The observed compact viewport retained its existing selected row."),
    "identity": ("get_state", "Configured Label identity persisted in both the visible and selected projections."),
    "max_scrolls": ("ensure_visible", "The bounded scan reached original logical row 120."),
    "name": ("combined-selector", "A conflicting Grid name did not substitute for its automation ID."),
    "phase": ("viewport", "The compact snapshot returned the requested before phase."),
    "probe_name": ("viewport", "The compact snapshot returned the original owned_grid probe name."),
    "root_id": ("visible_rows", "The original scoped Grid reported its three rows under ScopedRoot."),
    "row_index": ("ensure_visible", "The offscreen target became visible as logical row 120."),
    "row_key": ("select_row", "The exact data key selected row 2 and a conflicting index/key was refused."),
    "rows": ("snapshot-options", "The released snapshots accept the rows object without filtering visible rows."),
    "scroll_settle_ms": ("ensure_visible", "The configured settle interval completed the observed reveal."),
    "start_index": ("select_range", "The original receiver selected rows 1 and 2, beginning at the requested index 1."),
    "xpath": ("default-selector", "The Grid selected its default DataGrid even with an unrelated XPath."),
}


def profile_ids():
    definitions = frozen("catalog")["catalog"]["tools"]
    return [key for tool in TOOLS for key in (
        f"tool:{tool}", *(f"tool:{tool}/{arg}" for arg in definitions[tool]["inputSchema"]["properties"])
    )]


def arguments(pair):
    return pair["request"]["params"]["arguments"]


def as_call(pair):
    params = pair["request"]["params"]
    return Call(params["name"], params["arguments"], pair["request"], pair["response"])


def journal(path):
    samples = gesture.journal(path)
    require(samples, f"no independent receiver observations in {path.name}")
    return samples


def from_original(root, stage, stamp):
    artifact, digest, scope = ORIGINALS[stage]
    relative = f"reference/{artifact}.zip"
    path = root / relative
    require(sha256(path) == digest, f"wrong released reference archive for {stage}")
    with ZipFile(path) as archive:
        require(archive.testzip() is None, f"corrupt released reference archive for {stage}")
        source = json.loads(archive.read("identity.json"))
        require(source["card"] == CARD and source["platform"] == "windows-x64" and source["scope"] == scope
                and source["requestedReferenceFrameworks"] == ["wpf"] and source["referenceCommit"] == RELEASE
                and source["wheelSha256"] == DIGEST and source["stockDebuggerSha256"] == stamp["stockDebuggerSha256"]
                and re.fullmatch(r"[a-f0-9]{64}", source["referenceBridgeSha256"]), f"wrong frozen dependencies for {stage}")
        prefix = "wpf-reference"
        files = {kind: prefix + suffix for kind, suffix in (
            ("wire", "-wire.json"), ("receiver", "-fixture-witnesses.jsonl"),
            ("decoy", "-decoy-witnesses.jsonl"), ("cleanup", "-processes.json"),
        )}
        if files["decoy"] not in archive.namelist() and stage in ("dialog", "closed"):
            # DialogOracle records both receivers in the fixture journal on the released side.
            files["decoy"] = files["receiver"]
        cleanup = json.loads(archive.read(files["cleanup"]))
        require(drained(cleanup), f"unclean released reference for {stage}")
        frames = json.loads(archive.read(files["wire"]))
        receiver = [json.loads(line) for line in archive.read(files["receiver"]).splitlines()]
        require(receiver and archive.read(files["decoy"]), f"missing released receiver witness for {stage}")
    if stage == "leading":
        gesture.replay_original_right(path)
    elif stage == "reveal":
        gesture.replay_original_reveal(path)
    elif stage in ("dialog", "closed"):
        dialog.replay_original(artifact, path)
    origin = {"archive": relative, "archiveSha256": digest, "files": files, "identity": source}
    if stage == "reads":
        origin["aliases"] = {key: facts for key, (facts, _) in reads.replay_aliases(frames, 5).items()}
    return original_tool_pairs(frames), receiver, origin


def replay_stale(trace):
    require(trace.get("scope") == "internal-packaged-action-transport" and "error" not in trace,
            "wrong or failed stale Grid trace")
    owned, decoys, pipes = (trace[key] for key in ("owned", "decoy", "pipes"))

    def exchange(pipe, stage):
        sent, received = [row for row in gesture.pipe_messages(pipes[pipe]) if row[0] == stage]
        require(sent[1] == "sent" and received[1] == "received", f"misordered stale exchange: {pipe}/{stage}")
        return sent[2]["request"], received[2]["response"]

    for prepare, replacement, before, after, settled in (
        ("stale", "replacement", "beforeCommit", "afterCommit", "settled"),
        ("realize-stale", "realize-replacement", "beforeRealizeCommit", "afterRealizeCommit", "realizeSettled"),
    ):
        old_id = stale.prepared_id(exchange(prepare, "prepare")[1])
        new_id = stale.prepared_id(exchange(replacement, "prepare")[1])
        request, reply = exchange(prepare, "commit")
        samples = [stale.ready_grid(owned[label]["observation"]) for label in (before, after, settled)]
        stale.verify_commit(old_id, new_id, request, reply, *samples)
        baseline = realize.grid_sample(decoys["before"]["observation"])
        require(all(realize.grid_sample(decoys[label]["observation"]) == baseline for label in (after, settled)),
                "the foreign Grid changed during a stale action")
    old_prepare, prepared = exchange("later-row-old", "prepare")
    new_prepare, current = exchange("later-row-current", "prepare")
    old_id, new_id = stale.prepared_id(prepared), stale.prepared_id(current)
    request, reply = exchange("later-row-old", "commit")
    later = trace["laterRowReplacement"]["owned"]
    original = stale.ready_grid(later["beforePrepare"]["observation"])
    frozen = stale.ready_grid(later["afterPrepare"]["observation"])
    replacement = later["replaced"]["observation"]
    replaced = stale.ready_grid(replacement, replaced_later=True)
    change = replacement["virtualGridLaterRowReplacement"]
    before, after, settled = (stale.ready_grid(later[label]["observation"], replaced_later=True)
                              for label in ("beforeCommit", "afterCommit", "settled"))
    require(original == frozen and before == replaced == after == settled and
            change["seq"] == replacement["seq"] and change["before"] == frozen and change["after"] == replaced and
            all(change.get(key) is True for key in ("firstItemUnchanged", "laterItemRemoved", "replacementAtSameIndex")),
            "the later row replacement did not leave the receiver unchanged across the old commit")
    require(old_prepare == new_prepare and old_prepare.get("action") == "grid_select_range" and
            old_prepare.get("selector") == stale.RANGE and request == {"operation": "action", "elementRuntimeId": old_id},
            "the later-row commit did not use its original range permit")
    stale.verify_later_row_identity(frozen, before, old_id, new_id)
    stale.verify_no_mutation(reply, before, after)
    require(trace["ordinaryMcpSelected"] is True, "missing fresh public selection")


def replay_range(calls, receiver):
    def sample(label, next_request):
        original, = (row for row in receiver if row["label"] == f"range:{label}")
        require(original["nextRequest"] == next_request, "range observation does not bracket the original call")
        return realize.grid_sample(original["observation"])

    replay_range_effect(calls, *(sample(label, request) for label, request in
                                 (("before", 5), ("after", 6), ("out-of-viewport", 7))))


def replay_range_effect(calls, before, after, settled):
    result = reads.action_body(as_call(calls[5]), "select_range", "select_range")
    names = ["Virtual row 1", "Virtual row 2"]
    require(before["gridInstance"] == after["gridInstance"] and before["selectedRowNames"] == [] and
            after["selectedRowNames"] == names and result.get("confirmed_selection") is True and
            result.get("observed_selected_indices") == [1, 2] and
            [row["cells"].get("Name") for row in result["selected_rows"]] == names,
            "the original reply and receiver did not confirm the exact selected range")
    denial = reads.action_body(as_call(calls[6]), "select_range", "select_range", "AMBIGUOUS")
    require(denial.get("selection_mutated") is False and settled == after,
            "out-of-viewport range caused a receiver effect")


def require_process(process, pid, image, *, birth_ticks=None, parents=None):
    matches = [row for row in process["inventory"]
               if row["pid"] == pid and PureWindowsPath(row["imagePath"]) == PureWindowsPath(image)]
    if birth_ticks is not None:
        ticks = int(birth_ticks) - 621355968000000000
        matches = [row for row in matches
                   if abs(round(row["birth"] * 10_000_000) - ticks) <= math.ceil(2 * math.ulp(row["birth"]) * 10_000_000)]
    require(len(matches) == 1 and (parents is None or matches[0]["parent"] in parents),
            "wrong installed process image, parent or receiver lifetime")


def require_prepared_cell(base, prefix, stamp, side, calls, cleanup, receiver, decoy):
    peer, foreign = cleanup["peer"], cleanup["decoy"]
    host, bridge = ((stamp["installedHost"], stamp["installedBridge"]) if side == "candidate" else
                    (stamp["referenceEntry"], stamp["referenceBridge"]))
    require_process(peer, peer["pid"], host)
    images = {PureWindowsPath(path) for path in peer["images"]}
    require({PureWindowsPath(bridge), PureWindowsPath(stamp["stockDebugger"])} <= images,
            "the installed peer did not execute its exact bridge and stock debugger")
    if side == "candidate":
        require(not any(path.name.lower().startswith(("python", "pypy")) for path in images),
                "the native Grid peer executed Python")
        setup = load(base / f"{prefix}-setup.json")["mcpServers"]["netcoredbg"]
        require(setup["env"]["NETCOREDBG_PATH"] == stamp["stockDebugger"], "native Grid setup used another debugger")
    final = load(base / f"{prefix}-observation.json")
    foreign_final = load(base / f"{prefix}-decoy.json")
    debugger_pids = {row["pid"] for row in peer["inventory"]
                     if PureWindowsPath(row["imagePath"]) == PureWindowsPath(stamp["stockDebugger"])}
    require(foreign_final["pid"] == foreign["pid"] and final["pid"] != foreign["pid"],
            "Grid receiver and decoy do not have distinct owned lifetimes")
    observed = [(row["pid"], row["processStartTicks"]) for row in (final, *(sample["observation"] for sample in receiver))]
    for pid, birth in set(observed):
        require_process(peer, pid, stamp["fixtureRuntime"], birth_ticks=birth, parents=debugger_pids)
    for sample in (foreign_final, *(row["observation"] for row in decoy)):
        require(sample["pid"] == foreign["pid"], "Grid decoy witness belongs to another process")
        require_process(foreign, sample["pid"], stamp["fixtureApphost"], birth_ticks=sample["processStartTicks"])
    lifetimes = []
    for ident, pair in calls.items():
        name = pair["request"]["params"]["name"]
        if name == "start_debug":
            start = as_call(pair)
            require(not start.error and start.body.get("success") is True
                    and start.arguments["program"] == stamp["fixture"]
                    and start.arguments["cwd"] == str(PureWindowsPath(stamp["fixture"]).parent)
                    and start.arguments["pre_build"] is False and (not lifetimes or lifetimes[-1][2] is not None),
                    "Grid launch did not select the exact prepared fixture")
            lifetimes.append([ident, None, None])
        elif name == "get_debug_state":
            answer = as_call(pair)
            pid = answer.body.get("debuggeePid")
            require(lifetimes and not answer.error and type(pid) is int and lifetimes[-1][2] is None
                    and lifetimes[-1][1] in (None, pid), "Grid debug state did not attest the original receiver")
            lifetimes[-1][1] = pid
        elif name == "stop_debug":
            stop = as_call(pair)
            require(lifetimes and lifetimes[-1][1] is not None and lifetimes[-1][2] is None
                    and not stop.error and stop.body.get("success") is True, "original Grid receiver did not stop")
            lifetimes[-1][2] = ident
    require(len(lifetimes) == len(set(observed)) and {pid for _, pid, _ in lifetimes} == {pid for pid, _ in observed}
            and all(stop is not None for _, _, stop in lifetimes), "missing original Grid receiver lifetime")
    for sample in receiver:
        ident = sample.get("nextRequest")
        if ident is not None:
            require(any(start < ident <= stop and pid == sample["observation"]["pid"] for start, pid, stop in lifetimes),
                    "Grid witness was not recorded in its original receiver lifetime")


def require_prepared_pipes(pipes, bridge):
    require(pipes, "no original packaged helper cleanup")
    for name, pipe in pipes.items():
        process = pipe["process"]
        require(exited_cleanly(process) and process["pid"] == pipe["pipeServerPid"] == pipe["launchedPid"],
                f"{name}: packaged helper cleanup or origin was not confirmed")
        require_process(process, process["pid"], bridge)


def install_cell(root, stamp, stage, side, *, prepared=False):
    base = root / (PAIRED_RAW if prepared else "raw") / stage
    prefix = f"wpf-{side}"
    files = {kind: base / (prefix + suffix) for kind, suffix in (
        ("wire", "-wire.json"), ("receiver", "-fixture-witnesses.jsonl"),
        ("decoy", "-decoy-witnesses.jsonl"), ("cleanup", "-processes.json"),
    )}
    check_equal(load(base / "identity.json"), stamp, f"{stage} installation identity")
    cleanup = load(files["cleanup"])
    require(drained(cleanup), f"{stage}/{side} owned peer or decoy did not drain")
    if side == "candidate":
        setup = base / f"{prefix}-setup.json"
        entry = load(setup)["mcpServers"]["netcoredbg"]
        require(entry["command"] == stamp["installedHost"] and entry["env"]["FLAUI_BRIDGE_PATH"] == stamp["installedBridge"]
                and {stamp["installedHost"], stamp["installedBridge"]} <= set(cleanup["peer"]["images"]),
                f"{stage} did not execute the exact installed host and bridge")
        files["setup"] = setup
    frames = load(files["wire"])
    if stage == "stale":
        ledger = base / "stale-range-evidence.json"
        files.update(receiver=ledger, decoy=ledger)
        trace = load(ledger)
        replay_stale(trace)
        if prepared:
            require_prepared_pipes(trace["pipes"], stamp["installedBridge"])
        receiver, decoy = [], []
        if prepared:
            receiver = [*trace["owned"].values(), *trace["laterRowReplacement"]["owned"].values()]
            decoy = list(trace["decoy"].values())
    else:
        receiver, decoy = journal(files["receiver"]), journal(files["decoy"])
    if stage == "dialog" and side == "candidate":
        owner_change = base / f"{prefix}-file-dialog-owner-change-witnesses.jsonl"
        files["ownerChange"] = owner_change
        receiver += [row for row in journal(owner_change) if row["label"] != "main"]
        if prepared:
            files["dialogPipe"] = base / f"{prefix}-file-dialog-pipe.json"
            require_prepared_pipes(load(files["dialogPipe"]), stamp["installedBridge"])
    facts = {}
    if stage in ("leading", "reveal"):
        gesture_trace = base / f"{prefix}-grid-gestures.json"
        trace = load(gesture_trace)
        remaining = stage == "reveal" and side == "candidate"
        schema = ("grid-row-gestures/reveal-v2" if remaining else
                  "grid-row-gestures/leading-v1" if stage == "leading" else "grid-row-gestures/v2")
        require(trace["side"] == side and trace["schema"] == schema, "wrong exact Grid gesture slice")
        gesture.replay_public(frames, receiver, trace, decoy=decoy, remaining=remaining)
        if remaining:
            gesture.replay_controls(frames, receiver, trace, decoy=decoy, remaining=True)
        gesture.replay_decoy(receiver, decoy, trace["nonce"])
        if prepared:
            files["gesture"] = gesture_trace
            if remaining:
                require_prepared_pipes(trace["pipes"], stamp["installedBridge"])
            elif side == "reference":
                facts["outcomes"] = released_gestures(stage, frames, receiver, trace)
        if remaining:
            cancelled = trace["cancelRequestId"]
            frames = [frame for frame in frames if json.loads(frame["text"]).get("id") != cancelled]
    if stage == "reads":
        reads.replay_aliases(frames, 5)
    calls = original_tool_pairs(frames)
    if stage == "range" and side == "candidate" and not prepared:
        replay_range(calls, receiver)
    if prepared:
        files.update(identity=base / "identity.json", receiverProcess=base / f"{prefix}-observation.json",
                     decoyProcess=base / f"{prefix}-decoy.json")
        require_prepared_cell(base, prefix, stamp, side, calls, cleanup, receiver, decoy)
        if stage in ("realize", "reads", "options", "range", "rows"):
            replay_grid_effects(stage, calls, receiver, decoy)
    if stage in ("dialog", "closed"):
        receiver += decoy
    return calls, receiver, {"files": {kind: file.relative_to(root).as_posix() for kind, file in files.items()}, **facts}


def replay_grid_effects(stage, calls, receiver, decoy):
    def check_decoy(expected):
        require(tuple((row["label"], row["nextRequest"]) for row in decoy) == expected,
                "independent decoy Grid request brackets are missing or out of order")
        foreign = [row["observation"] for row in decoy]
        require(all(type(row.get("seq")) is int and row["seq"] > 0 and type(row.get("sampledSeq")) is int
                    and row["sampledSeq"] == row["seq"] for row in foreign),
                "the independent decoy did not acknowledge its Grid sample")
        decoy_grid = realize.grid_sample(foreign[0])
        require(all(a["seq"] < b["seq"] for a, b in zip(foreign, foreign[1:]))
                and all(realize.grid_sample(row) == decoy_grid for row in foreign), "the independent decoy Grid changed")

    if stage != "reads":
        check_decoy({
            "realize": (("before-realization", 5), ("after-realization", 6), ("after-boundaries", 10)),
            "options": (("options:before", 5), ("options:after", 9)),
            "range": (("range:foreign-before", 5), ("range:foreign-after", 6), ("range:foreign-terminal", 7)),
            "rows": (("rows:foreign-before", 5), ("rows:foreign-after", 9)),
        }[stage])

    seq = 0

    def sample(label, request, project=realize.grid_sample):
        nonlocal seq
        matches = [row for row in receiver if row["label"] == label]
        require(len(matches) == 1 and matches[0]["nextRequest"] == request,
                f"{label}: missing original Grid request bracket")
        observation = matches[0]["observation"]
        require(type(observation["seq"]) is int and observation["seq"] > seq,
                f"{label}: Grid request bracket was not freshly observed")
        seq = observation["seq"]
        return project(observation)

    if stage == "realize":
        before = sample("before-realization", 5)
        after = sample("after-realization", 6)
        first, lookup, repeat, missing, unsupported = (as_call(calls[i]) for i in range(5, 10))
        realize.require_realization(before, after, first.body, realize.find_facts(lookup))
        require(not first.error and not repeat.error and repeat.body.get("realized") is True
                and repeat.body.get("element_id") == first.body["element_id"] and repeat.arguments == first.arguments
                and sample("after-repeat", 8) == after, "repeat changed the realized receiver")
        for label, reply, reason in (("missing", missing, "item not found"),
                                     ("unsupported", unsupported, "container does not support ItemContainerPattern")):
            require(not reply.error and reply.body == {"realized": False, "reason": reason}
                    and sample("after-" + label, reply.request["id"] + 1) == after,
                    "a realization refusal changed the owned receiver")
    elif stage == "reads":
        last_read = max(ident for ident, pair in calls.items() if pair["request"]["params"]["name"] == reads.TOOL)
        check_decoy((("before-grid-reads", 5), ("after-grid-reads", last_read + 1)))
        before = sample("before-grid-reads", 5, reads.read_witness)
        after = sample("after-grid-reads", last_read, reads.read_witness)
        terminal = sample("after-final-selection", last_read + 1, reads.read_witness)
        require(before == after == terminal and before[0]["target"]["containerId"] is None,
                "Grid reads changed selection or realization")
        last = as_call(calls[last_read])
        require(last.arguments == {"action": "selected_rows", **reads.SELECTOR, "columns": ["Label"]},
                "the last Grid request changed the preselected receiver or input")
        last_rows = reads.selected_row(reads.action_body(last, "selected_rows", "selected_rows"))
        first_rows = reads.selected_row(reads.action_body(as_call(calls[11]), "selected_rows", "selected_rows"))
        check_equal(last_rows, first_rows, "the original Grid selection after the read journey")
    elif stage == "options":
        require(sample("options:before", 5) == sample("options:after", 9), "snapshot options moved the owned Grid")
    elif stage == "range":
        replay_range_effect(calls, sample("range:before", 5), sample("range:after", 6),
                            sample("range:out-of-viewport", 7))
    elif stage == "rows":
        before, picked, shown, refused, final = (sample(label, ident) for label, ident in (
            ("rows:before", 5), ("select-key:after", 6), ("ensure-visible:after", 7),
            ("select-conflict:after", 8), ("select-offscreen:after", 9),
        ))
        row_actions.witnessed(2, picked, reads.action_body(as_call(calls[5]), "select_row", "select_row"), select=True)
        row_actions.witnessed(120, shown, reads.action_body(as_call(calls[6]), "ensure_visible", "ensure_visible"), select=False)
        row_actions.require_conflicting_row_refusal(shown, refused,
            reads.action_body(as_call(calls[7]), "select_row", "select_row", "BLOCKED"),
            {"row_index": 0, "row_key": "Virtual row 120"})
        selected = reads.action_body(as_call(calls[8]), "select_row", "select_row")
        row_actions.witnessed(0, final, selected, select=True)
        row_actions.witnessed(0, final, selected["ensure_visible_result"], select=False)
        require(not before["selectedRowNames"] and before["target"]["containerId"] is None
                and shown["target"]["visibleInViewport"] and shown["anchor"]["containerId"] is None
                and shown["selectedRowNames"] == picked["selectedRowNames"]
                and shown["selectionChanges"] == picked["selectionChanges"]
                and final["anchor"]["visibleInViewport"] and final["selectionChanges"] == refused["selectionChanges"] + 1,
                "the real receiver did not realize and select the requested rows in order")


def released_gestures(stage, frames, receiver, trace):
    outcomes = {}
    nonce = trace["nonce"]
    for action, result in trace["public"].items():
        if result["delivery"] and result["reportedSuccess"] and result["resultIssue"] is None:
            outcomes[action] = "preserved"
            continue
        require(action == "click_row" and stage == "leading",
                f"no recognized released recipient difference for {action}")
        ident = result["requestId"]
        reply = gesture.original_gesture(frames, ident)
        before, after = gesture.bracket(receiver, action, ident)
        if reply.error:
            dialog.require_released_refusal(reply)
            gesture.require_no_effect(before, after, nonce)
            outcomes[action] = "refused-without-effect"
            continue
        packets = gesture.pointer_effects(before, after, nonce)
        downs = [event["detail"] for event in gesture.events(before, after) if event["kind"] == "down"]
        target = gesture.row(before, 2)
        require(result["reportedSuccess"] and result["resultIssue"] is None
                and [packet["kind"] for packet in packets] == ["left-down", "left-up"]
                and all(packet["signature"] == gesture.SIGNATURE
                        and (packet["screenX"], packet["screenY"]) == (reply.body.get("x"), reply.body.get("y"))
                        for packet in packets)
                and len(downs) == 1 and downs[0]["row"] == target and downs[0]["cell"] is None
                and downs[0]["button"] == "Left" and downs[0]["clickCount"] == 1,
                "the released click did not prove the known row-only hit without a cell")
        gesture.require_reply(reply, {"point": [packets[0]["screenX"], packets[0]["screenY"]],
                                      "column": None}, native=False)
        gesture.require_selection_same(before, after)
        outcomes[action] = "row-only-hit-without-selection"
    return outcomes


def require_control_options(reply, baseline):
    data = reads.action_body(reply, "snapshot", "snapshot")
    require(reply.arguments["control_type"] == "DataGrid" and reply.arguments["rows"] == {"start_index": 1, "end_index": 1}
            and reads.named_cell_facts(data) == reads.named_cell_facts(baseline),
            "released rows object or control type changed the bounded snapshot")


def require_unsupported_property(reply):
    require(reply.name == realize.TOOL and reply.arguments["prop_name"] == "MissingProperty" and
            reply.error == "prop_name must be one of: AutomationId, ClassName, Name. Got: 'MissingProperty'" and
            "realized" not in reply.body, "the unsupported property did not receive the released refusal")


async def added_options(wire, fixture, oracle_dir, decoy_dir, framework, side):
    own, other = realize.GridOracle(oracle_dir), DecoyOracle(decoy_dir)
    start = await call(wire, "start_debug", {"program": str(fixture), "cwd": str(fixture.parent),
        "env": {**realize.PROFILE, "NATIVE_DISCOVERY_ORACLE_DIR": str(oracle_dir)}, "pre_build": False, "stop_at_entry": False})
    require(not start.error and start.body.get("success") is True, "missing owned Grid for the uncovered options")
    bound = await wait_for_phase(own, "main", required=("main",))
    status = await call(wire, "get_debug_state")
    require(status.body.get("debuggeePid") == bound["pid"] and not status.error, "wrong Grid receiver for options")
    decoy = await other.bracket()
    witness_log(decoy_dir, "options:before", decoy[1], next_request=wire.next_id)
    before = await own.sample(bound, wire, "options:before")
    args = {"action": "snapshot", "automation_id": realize.GRID, "columns": ["Name", "Note", reads.MISSING_COLUMN]}
    baseline = await call(wire, "ui_grid", args)
    reply = await call(wire, "ui_grid", {**args, "control_type": "DataGrid", "rows": {"start_index": 1, "end_index": 1}})
    require_control_options(reply, reads.action_body(baseline, "snapshot", "snapshot"))
    refused = await call(wire, "ui_grid", {**args, "control_type": "Button"})
    require(refused.error == "FlaUI bridge error: Internal error: DataGrid target not found.",
            "the nonmatching control type did not constrain Grid lookup")
    unsupported = await call(wire, realize.TOOL, {"container_automation_id": realize.GRID,
                                                    "prop_name": "MissingProperty", "value": realize.NAME})
    require_unsupported_property(unsupported)
    require(await own.sample(bound, wire, "options:after") == before, "snapshot options changed the owned Grid")
    after = await other.bracket()
    witness_log(decoy_dir, "options:after", after[1], next_request=wire.next_id)
    require_fresh_pair(decoy, after, bound)
    require(realize.grid_sample(decoy[1]) == realize.grid_sample(after[1]), "snapshot options changed the other Grid")
    return Recorder(framework, side)


def paired(stage, native, baseline, native_ids, baseline_ids=None, *, result="preserved"):
    actual = [native[0][i] for i in native_ids]
    reference = [baseline[0][i] for i in (baseline_ids or native_ids)]
    require(len(actual) == len(reference), f"incomplete paired requests for {stage}")
    for actual_call, reference_call in zip(actual, reference, strict=True):
        a, r = as_call(actual_call), as_call(reference_call)
        args = a.arguments
        if a.name == "ui_file_dialog":
            require(PureWindowsPath(args["path"]).name == PureWindowsPath(r.arguments["path"]).name,
                    f"wrong disposable path for {stage}")
            args = {**args, "path": r.arguments["path"]}
        check_equal((a.name, args), (r.name, r.arguments), f"paired input for {stage}")
    return {"step": stage, "requests": [row["request"] for row in actual],
            "actual": {**native[2], "calls": actual},
            "reference": {**baseline[2], "calls": reference, "outcome": result}}


def index_record(key, observed, proofs):
    require(proofs and all(proof["requests"] for proof in proofs), f"no original qualified calls for {key}")
    tool, _, arg = key.removeprefix("tool:").partition("/")
    if key.startswith("tool:"):
        for side in ("actual", "reference"):
            require(any((params := pair["request"]["params"])["name"] == tool and
                        (not arg or arg in params["arguments"] and params["arguments"][arg] is not None)
                        for proof in proofs for pair in proof[side]["calls"]), f"no {side} call for {key}")
    return {"id": key, "observed": observed,
            "request": {item["step"]: item["requests"] for item in proofs},
            "actual": {item["step"]: item["actual"] for item in proofs},
            "reference": {item["step"]: item["reference"] for item in proofs}}


DIALOG_REFUSALS = ("owner-change", "open:selected-wrong-mode", "auxiliary", "save:selected-sibling",
                   "invalid-path", "wrong-button", "stale-selection")


def dialog_ids(cell):
    labels = {"open:after", "save:after", "veto:after", "foreign:owned-after",
              *(label + ":after" for label in DIALOG_REFUSALS)}
    ids = {row["label"]: row["nextRequest"] - 1 for row in cell[1] if row["label"] in labels}
    require(ids.keys() == labels and len(set(ids.values())) == len(labels), "missing or reused dialog request brackets")
    return ids


def require_dialog_refusal(samples, label, ident, answer):
    require(answer.name == dialog.TOOL and answer.request["id"] == ident, "wrong public dialog refusal request")
    dialog.require_refused(answer)
    before, after = dialog.samples(samples, label + ":before", label + ":after", ident)
    foreign_before, foreign_after = dialog.samples(samples, label + ":decoy-before", label + ":decoy-after", ident)
    dialog.unchanged_refusal_receivers(before, after, foreign_before, foreign_after)


def dialog_proof(native, baseline, closed, *, prepared=False):
    ids = dialog_ids(native)
    samples = {sample["label"]: sample for sample in native[1]}
    require(len(samples) == len(native[1]), "ambiguous native dialog witnesses")
    for case, kind in (("open", "open"), ("save", "save"), ("veto", "open")):
        ident = ids[case + ":after"]
        answer = as_call(native[0][ident])
        path = answer.arguments["path"]
        require(answer.name == dialog.TOOL, f"wrong public request for {case}")
        dialog.require_acknowledged(kind, path, answer.body)
        before, after = (samples[case + suffix]["observation"] for suffix in (":before", ":after"))
        d_before, d_after = (samples[case + suffix]["observation"] for suffix in (":decoy-before", ":decoy-after"))
        require(samples[case + ":before"]["nextRequest"] <= ident
                and samples[case + ":decoy-before"]["nextRequest"] <= ident < samples[case + ":decoy-after"]["nextRequest"]
                and d_before["pid"] != before["pid"] and d_before["title"] == before["title"],
                f"the original and foreign pickers did not bracket {case}")
        dialog.unchanged_dialog(d_before, d_after)
        if case == "veto":
            dialog.require_veto_effect(path, before, after, d_before, d_after)
        else:
            dialog.require_accepted(kind, path, before, after)
    for label in DIALOG_REFUSALS:
        ident = ids[label + ":after"]
        require_dialog_refusal(samples, label, ident, as_call(native[0][ident]))
    malformed = as_call(native[0][ids["invalid-path:after"]])
    require(malformed.error == dialog.PATH_REFUSAL and PureWindowsPath(malformed.arguments["path"]).name == "*.txt",
            "missing malformed disposable path refusal")
    closed_id = ids["foreign:owned-after"]
    other = as_call(native[0][closed_id])
    dialog.require_refused(other)
    retired, terminal = dialog.samples(samples, "foreign:owned-before", "foreign:owned-after", closed_id)
    dialog.unchanged_dialog(*dialog.samples(samples, "foreign:before", "foreign:after", closed_id))
    require({**retired, "seq": terminal["seq"]} == terminal and terminal["dialogDestroyed"] is True
            and terminal["fileOkCount"] == 0 and terminal["acceptedPath"] is None, "missing unchanged closed picker")
    if prepared:
        def releases(cell, labels):
            samples = {row["label"]: row for row in cell[1]}
            require(len(samples) == len(cell[1]), "ambiguous released dialog witnesses")
            ids = {samples[label]["nextRequest"] - 1 for label in labels}
            originals = {ident for ident, pair in cell[0].items() if as_call(pair).name == dialog.TOOL}
            require(len(ids) == len(labels) and ids == originals, "released picker call was missing, reused or repeated")
            return samples

        require({ident for ident, pair in native[0].items() if as_call(pair).name == dialog.TOOL} == set(ids.values()),
                "native picker call was missing or repeated")
        counterparts = []
        released = releases(baseline, ("open:after", "save:after"))
        for case in ("open", "save"):
            ref_id = released[case + ":after"]["nextRequest"] - 1
            reply = as_call(baseline[0][ref_id])
            before, after = dialog.samples(released, case + ":before", case + ":after", ref_id)
            other_before, other_after = dialog.samples(released, case + ":decoy-before", case + ":decoy-after", ref_id)
            outcome = dialog.released_submission(case, reply, before, after, other_before, other_after)
            counterparts.append(paired(case, native, baseline, (ids[case + ":after"],), (ref_id,), result=outcome))
        released = releases(closed, ("closed:after",))
        ref_id = released["closed:after"]["nextRequest"] - 1
        opened, retired = dialog.samples(released, "closed:opened", "closed:retired", ref_id, both_before=True)
        other_before, other_after = dialog.samples(released, "closed:decoy-before", "closed:decoy-after", ref_id)
        outcome = dialog.released_closed(as_call(closed[0][ref_id]), opened, retired,
                                         released["closed:after"]["observation"], other_before, other_after)
        return (*counterparts, paired("closed-dialog", native, closed, (closed_id,), (ref_id,), result=outcome))
    return (
        paired("open", native, baseline, (ids["open:after"],), (6,), result="wrong-prefilled-path"),
        paired("save", native, baseline, (ids["save:after"],), (7,), result="wrong-prefilled-path"),
        paired("closed-dialog", native, closed, (closed_id,), (6,), result="completion-without-effect"),
    )


def records(root, stamp, *, prepared=False):
    actual = {stage: install_cell(root, stamp, stage, "candidate", prepared=prepared) for stage in CANDIDATE}
    if prepared:
        prior = {stage: install_cell(root, stamp, stage, "reference", prepared=True) for stage in REFERENCE_STAGES}
        aliases = reads.replay_aliases(load(root / prior["reads"][2]["files"]["wire"]), 5)
        reference_aliases = {key: facts for key, (facts, _) in aliases.items()}
    else:
        prior = {stage: from_original(root, stage, stamp) for stage in ORIGINALS}
        prior["options"] = install_cell(root, stamp, "options", "reference")
        reference_aliases = prior["reads"][2]["aliases"]
    candidate_aliases = reads.replay_aliases(load(root / actual["reads"][2]["files"]["wire"]), 5)
    check_equal({key: facts for key, (facts, _) in candidate_aliases.items()}, reference_aliases,
                "Grid read and alias projections")
    native_reads, released_reads = actual["reads"], prior["reads"]
    grid = {name: paired(name, native_reads, released_reads, ids)
            for name, ids in READ_GROUPS.items() if name != "selected_rows"}

    def final_selection(cell):
        sample, = (row for row in cell[1] if row["label"] == "after-grid-reads")
        return (*READ_GROUPS["selected_rows"], sample["nextRequest"])

    grid["selected_rows"] = paired("selected_rows", native_reads, released_reads,
                                   final_selection(native_reads), final_selection(released_reads))
    for stage, cases in (("range", {"select_range": (5, 6)}), ("rows", {"select_row": (5, 7, 8), "ensure_visible": (6,)}),
                         ("leading", {"click_row": (5,), "right_click_row": (6,)}), ("reveal", {"double_click_row": (5,)})):
        for name, ids in cases.items():
            outcome = prior[stage][2].get("outcomes", {}).get(name, "preserved")
            grid[name] = paired(name, actual[stage], prior[stage], ids, (6,) if stage == "reveal" else None, result=outcome)
    for side in (actual["options"], prior["options"]):
        require_control_options(as_call(side[0][6]), reads.action_body(as_call(side[0][5]), "snapshot", "snapshot"))
        rejected = as_call(side[0][7])
        require(rejected.arguments["control_type"] == "Button" and
                rejected.error == "FlaUI bridge error: Internal error: DataGrid target not found.",
                "the wrong ControlType did not receive the released refusal")
    grid["snapshot-options"] = paired("snapshot-options", actual["options"], prior["options"], (5, 6, 7))
    for cell in (actual["options"], prior["options"]):
        require_unsupported_property(as_call(cell[0][8]))
    property_refusal = paired("unsupported-property", actual["options"], prior["options"], (8,))
    realization = paired("realize-and-find", actual["realize"], prior["realize"], (5, 6, 7, 8, 9))
    for cell in (actual["realize"], prior["realize"]):
        witness = {row["label"]: row["observation"] for row in cell[1]}
        realize.require_realization(realize.grid_sample(witness["before-realization"]), realize.grid_sample(witness["after-realization"]),
            as_call(cell[0][5]).body, realize.find_facts(as_call(cell[0][6])))
    positive = dialog_proof(actual["dialog"], prior["dialog"], prior["closed"], prepared=prepared)
    grid_proofs = list(grid.values())
    report = {
        CASES[0]: index_record(CASES[0], "The installed native package realized and found row 120, exercised all released Grid operations and aliases, and the original Open and Save receivers committed their exact requested paths.",
            [realization, *grid_proofs, *positive[:2]]),
        CASES[1]: index_record(CASES[1], "The original native receivers refused stale Grid/realization bindings and File Dialog requests without changing the live decoys. The veto produced no file effect.", [property_refusal, positive[2]]),
    }
    ids = dialog_ids(actual["dialog"])
    refusals = [actual["dialog"][0][ids[label]] for label in
                ("veto:after", *(case + ":after" for case in DIALOG_REFUSALS), "foreign:owned-after")]
    report[CASES[1]]["request"]["dialog-refusals"] = [pair["request"] for pair in refusals]
    report[CASES[1]]["actual"].update({
        "stale-receiver": {"trace": "raw/stale/stale-range-evidence.json", **actual["stale"][2]},
        "gesture-refusals": {"trace": "raw/reveal/wpf-candidate-grid-gestures.json", **actual["reveal"][2]},
        "dialog-refusals": {**actual["dialog"][2], "calls": refusals},
    })
    stale_trace = load(root / actual["stale"][2]["files"]["receiver"])
    require(stale_trace.get("internalTransportRefused") is True and stale_trace.get("ordinaryMcpSelected") is True
            and stale_trace["realizeReplacement"]["status"] == "passed" and "error" not in stale_trace,
            "stale controls did not complete")
    for key in profile_ids():
        tool, _, arg = key.removeprefix("tool:").partition("/")
        if tool == "ui_grid":
            if arg in ("", "action"):
                observed = "All twelve canonical Grid actions reached their scoped receivers. The six aliases and invalid action reproduced the released projections."
                proofs = grid_proofs
            else:
                step, observed = GRID_PROFILES[arg]
                proofs = [grid[step]]
        elif tool == "ui_realize_virtualized_item":
            observed = {
                "": "Realized row 120, found it by ordinary MCP lookup and observed the no-op repeat.",
                "container_automation_id": "DiscoveryVirtualGrid realized its exact row. ScopedMarker refused without a container pattern.",
                "prop_name": "Name identified the requested offscreen row. An unsupported property left both grids unchanged.",
                "value": "Virtual row 120 appeared in the original Grid. No such virtual row did not create a container.",
            }[arg]
            proofs = [realization, property_refusal] if arg in ("", "prop_name") else [realization]
        else:
            observed = ("Explicit Save invoked the original picker and its fixture wrote the requested file. The released peer returned the wrong path."
                        if arg == "accept_button" else
                        "The owned fixture recorded the exact path via default Open and explicit Save. Frozen requests instead returned the prefilled path.")
            proofs = [positive[1]] if arg == "accept_button" else list(positive[:2])
            if prepared:
                observed = ("The original native receiver used explicit Save and wrote the exact file."
                            if arg == "accept_button" else "The original native Open and Save receivers consumed the exact requested paths.")
                if not arg:
                    proofs.append(positive[2])
        report[key] = index_record(key, observed, proofs)
    if prepared:
        for key in ("tool:ui_grid", "tool:ui_realize_virtualized_item"):
            report[key]["actual"]["stale-receiver"] = actual["stale"][2]
        report["tool:ui_file_dialog"]["actual"]["dialog-refusals"] = {**actual["dialog"][2], "calls": refusals}
        return {key: report[key] for key in profile_ids()}
    return report


def evidence(root, stamp, *, write):
    header = {key: stamp[key] for key in HEADER}
    reconstructed = records(root, stamp)
    rows, total = {}, 0
    if write:
        (root / "traces").mkdir()
    for key, record in reconstructed.items():
        source = f"traces/{key.replace(':', '-').replace('/', '-')}.json"
        expected = {**header, "records": [record]}
        size = len(encoded(expected))
        total += size
        require(size <= 4 * 1024**2 and total <= 64 * 1024**2, "oversized Grid trace index")
        rows[key] = {"id": key, "status": "PRODUCT_WORKS", "observed": record["observed"], "source": source}
        if write:
            save(root / source, expected)
        else:
            check_equal(load(root / source), expected, f"original Grid trace for {key}")
    profiles = {**header, "rows": [rows[key] for key in profile_ids()]}
    receipt = {**header, **{key: stamp[key] for key in ("runId", "attempt", "jobId", "hostSha256")},
               "artifact": f"{CARD}-windows-x64-{stamp['runId']}-{stamp['attempt']}",
               "ownedCleanup": True, "coverage": {"tools": list(TOOLS), "prompts": [], "resources": []},
               "cases": [rows[key] for key in CASES]}
    for name, expected in (("profiles.json", profiles), ("summary.json", receipt)):
        if write:
            save(root / name, expected)
        else:
            check_equal(load(root / name), expected, name)
    return receipt


async def capture(root, workspace, stamp, paths, reference_paths, *, prepared=False):
    stages = (*CANDIDATE, "closed") if prepared else CANDIDATE
    for stage in stages:
        output = root / (PAIRED_RAW if prepared else "raw") / stage
        output.mkdir(parents=True)
        save(output / "identity.json", stamp)
        decoy = realize.PROFILE
        trace = None
        if stage in ("leading", "reveal"):
            nonce = secrets.token_hex(16)
            decoy = {**gesture.SCENE, gesture.NONCE: nonce}
            journey = partial(gesture.journey, paths=paths, output=output, nonce=nonce, leading=stage == "leading", remaining=stage == "reveal")
        elif stage in ("dialog", "closed"):
            decoy = dialog.PROFILE
            journey = partial(dialog.journey, paths=paths, output=output)
        elif stage == "stale":
            trace = {"scope": "internal-packaged-action-transport", "pipes": {}, "owned": {}, "decoy": {},
                     "internalTransportRefused": False, "ordinaryMcpSelected": False,
                     "realizeReplacement": {"status": "incomplete", "scope": "internal-packaged-action-transport"},
                     "laterRowReplacement": {"status": "incomplete", "owned": {}}}
            journey = partial(stale.journey, paths=paths, output=output, trace=trace, positive=True,
                              scope_replacement=False, visibility_review=False)
        else:
            journey = {"realize": realize.journey, "reads": partial(reads.journey, include_viewport=True),
                       "options": added_options, "range": grid_range.journey, "rows": row_actions.journey}[stage]
        try:
            peers = []
            if stage == "options" or (prepared and stage in REFERENCE_STAGES):
                peers.append(("reference", reference_paths))
            if stage in CANDIDATE:
                peers.append(("candidate", paths))
            for side, cell in peers:
                handler = journey
                if prepared and side == "reference":
                    if stage in ("leading", "reveal"):
                        handler = partial(gesture.journey, paths=cell, output=output, nonce=nonce,
                                          leading=stage == "leading", remaining=False)
                    elif stage in ("dialog", "closed"):
                        handler = partial(dialog.released_journey, closed=stage == "closed")
                cleanup = output / f"wpf-{side}-processes.json"
                message = f"{stage}/{side}: cleanup unconfirmed; no further fixture may start"
                try:
                    await capture_side(side, "wpf", cell, workspace / f"{stage}-{side}", output, {}, journey=handler,
                                       tools=TOOLS, decoy_environment=decoy)
                except BaseException as error:
                    try:
                        require(cleanup.is_file() and drained(load(cleanup)), message)
                    except (ValueError, OSError, KeyError, TypeError) as failure:
                        error.add_note(f"{message}: {failure}")
                    raise
                require(cleanup.is_file() and drained(load(cleanup)), message)
        finally:
            if trace is not None:
                save(output / "stale-range-evidence.json", trace)


def capture_prepared_grid_dialog(prepared: PreparedPair, debugger: Path, output: Path) -> dict:
    """Capture and replay NCD-006 Grid, row realization and dialog tool groups on the prepared pair."""
    stamp = {key: prepared.boundary[key] for key in
             ("card", "sourceSha", "platform", "runnerImage", "runId", "attempt", "jobId")}
    require((stamp["card"], stamp["platform"]) == (PAIRED_CARD, PLATFORM), "wrong prepared Grid qualification")
    output = output.resolve()
    require(output.is_relative_to(prepared.scratch) and output != prepared.scratch, "Grid evidence outside the run scratch")
    primary = prepared.primary
    attached = attachment_identity(primary.root, prepared.identity["members"])
    require(primary.bridge is not None and attached["host"] == str(primary.host)
            and attached["bridge"] == str(primary.bridge), "Grid candidate differs from the prepared primary")
    wheel = staged_file(Path(prepared.wheel["path"]), prepared.scratch, "frozen wheel")
    entry = staged_file(Path(prepared.wheel["entry"]), prepared.scratch, "released entry")
    bridge = staged_file(Path(prepared.reference_bridge["path"]), prepared.scratch, "released bridge")
    require(sha256(wheel) == prepared.wheel["sha256"] == DIGEST
            and sha256(entry) == prepared.wheel["entrySha256"]
            and sha256(bridge) == prepared.reference_bridge["sha256"], "released Grid inputs changed")
    runtime = staged_file(prepared.fixture_runtime, prepared.scratch, "fixture runtime")
    require(sha256(runtime) == prepared.record["fixtureRuntime"]["sha256"], "Grid fixture runtime changed")
    fixture_info = prepared.fixtures["wpf"]
    fixture = staged_file(Path(fixture_info["dll"]), prepared.scratch, "WPF fixture")
    apphost = staged_file(fixture.with_suffix(".exe"), prepared.scratch, "WPF fixture apphost")
    require(fixture.name == "ProviderAttachFixture.dll" and str(apphost) == fixture_info["exe"]
            and sha256(fixture) == fixture_info["dllSha256"] and sha256(apphost) == fixture_info["exeSha256"],
            "the prepared WPF Grid receiver changed")
    debugger = staged_file(debugger, prepared.scratch, "stock debugger")
    stamp.update(packageSha256=prepared.identity["packageSha256"], hostSha256=attached["hostSha256"],
                 packageMembers=prepared.identity["members"], installedHost=str(primary.host), installedBridge=str(primary.bridge),
                 referenceCommit=RELEASE, wheelSha256=DIGEST, referenceEntry=str(entry),
                 referenceEntrySha256=prepared.wheel["entrySha256"], referenceBridge=str(bridge),
                 referenceBridgeSha256=prepared.reference_bridge["sha256"], fixture=str(fixture), fixtureSha256=fixture_info["dllSha256"],
                 fixtureApphost=str(apphost), fixtureApphostSha256=fixture_info["exeSha256"], fixtureRuntime=str(runtime),
                 fixtureRuntimeSha256=prepared.record["fixtureRuntime"]["sha256"], stockDebugger=str(debugger),
                 stockDebuggerSha256=sha256(debugger))
    native = (fixture, primary.host, primary.bridge, debugger, runtime)
    released = (fixture, entry, bridge, debugger, runtime)
    asyncio.run(capture(output, prepared.work / "grid-dialog", stamp, native, released, prepared=True))
    groups = {name: [] for name in TOOLS}
    for key, record in records(output, stamp, prepared=True).items():
        tool_name = key.removeprefix("tool:").partition("/")[0]
        groups[tool_name].append({**record, "status": "PRODUCT_WORKS"})
    return groups


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("originals", "capture", "replay", "receipt"))
    parser.add_argument("--output", type=Path)
    parser.add_argument("--source-sha")
    parser.add_argument("--package", type=Path)
    args = parser.parse_args()
    if args.action == "originals":
        print(*(entry[0] for entry in ORIGINALS.values()), sep="\n")
        return
    if args.action == "replay":
        if args.output is None or args.source_sha is None or args.package is None:
            parser.error("replay requires --output, --source-sha and --package")
        stamp = load(args.output / "raw/realize/identity.json")
        require(stamp["card"] == CARD and stamp["platform"] == "windows-x64" and
                stamp["sourceSha"] == args.source_sha and stamp["packageSha256"] == sha256(args.package),
                "replay source or package does not identify the installed candidate")
        print(json.dumps(evidence(args.output, stamp, write=False), indent=2))
        return
    env = os.environ
    sha = env["GITHUB_SHA"]
    require_runner(sha)
    require(env["PARITY_CARD"] == CARD and env["PARITY_MODE"] == "qualification" and env["PROVIDER_SLICE"] == "all",
            "wrong assembled Grid dispatch")
    run_id, attempt, job_id = (int(env[key]) for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "PARITY_JOB_ID"))
    scratch = Path(env["PARITY_SCRATCH"]).resolve(strict=True)
    require(scratch == Path(env["RUNNER_TEMP"]).resolve(strict=True) / f"native-replacement-{run_id}-{attempt}", "unowned scratch")

    def staged(path):
        resolved = Path(path).resolve(strict=True)
        require(resolved.is_file() and resolved.is_relative_to(scratch), f"unowned staged file: {resolved.name}")
        return resolved

    package, adapter = staged(env["PARITY_PACKAGE"]), staged(env["PARITY_DEBUGGER"])
    fixture = staged(scratch / "ProviderAttachFixture/ProviderAttachFixture.dll")
    reference_bridge = staged(scratch / "reference-bridge/FlaUIBridge.exe")
    stamp = {**identity(package, sha, env["PARITY_RUNNER_IMAGE"], run_id, attempt, job_id), "card": CARD,
             "stockDebuggerSha256": sha256(adapter), "fixtureSha256": sha256(fixture),
             "referenceBridgeSha256": sha256(reference_bridge)}
    package_members = ("bridge/FlaUIBridge.exe", "NetCoreDbg.Mcp.Stateless.dll", "coreclr.dll")
    with ZipFile(package) as archive:
        for member in package_members:
            with archive.open(member) as stream:
                stamp.setdefault("packageMembers", {})[member] = stream_sha256(stream)
    root = scratch / "evidence"
    workspace = scratch / "installed-grid-qualification"
    install = workspace / "candidate"
    stamp.update(installedHost=str(install / "NetCoreDbg.Mcp.Stateless.exe"),
                 installedBridge=str(install / "bridge/FlaUIBridge.exe"))
    if args.action == "capture":
        root.mkdir()
        (root / "reference").mkdir()
        for stage, (artifact, _, _) in ORIGINALS.items():
            path = staged(scratch / "grid-originals" / (artifact + ".zip"))
            shutil.copyfile(path, root / "reference" / path.name)
            from_original(root, stage, stamp)
        workspace.mkdir()
        host = unpack(package, install)
        bridge = staged(host.parent / "bridge/FlaUIBridge.exe")
        require(sha256(host) == stamp["hostSha256"] and all(
            sha256(staged(host.parent / item)) == digest for item, digest in stamp["packageMembers"].items()
        ), "wrong installed native package members")
        wheel = fetch_wheel(workspace)
        requirements = release_dependencies(workspace)
        compare(REFERENCE, install_and_capture(workspace / "released", wheel, requirements, adapter))
        reference = staged(workspace / "released/env/Scripts/netcoredbg-mcp.exe")
        dotnet = shutil.which("dotnet")
        require(dotnet is not None, "no hosted WPF fixture runtime")
        runtime = fixture_runtime(Path(dotnet).resolve(strict=True), workspace / "fixture-runtime")
        asyncio.run(capture(root, workspace, stamp, (fixture, host, bridge, adapter, runtime),
                            (fixture, reference, reference_bridge, adapter, runtime)))
        evidence(root, stamp, write=True)
    else:
        digests = {field: env[key].removeprefix("sha256:") for field, key in (
            ("archiveSha256", "PARITY_ARCHIVE_DIGEST"), ("packageArchiveSha256", "PARITY_PACKAGE_ARCHIVE_DIGEST"),
        )}
        require(all(re.fullmatch(r"[a-f0-9]{64}", digest) for digest in digests.values()), "invalid uploaded Grid archive digest")
        result = evidence(root, stamp, write=False)
        result.update(**digests, packageArtifact=f"package-{result['artifact']}", packageFile=package.name,
                      packageMembers=stamp["packageMembers"])
        print("NATIVE_REPLACEMENT_EVIDENCE " + json.dumps(result, separators=(",", ":")))


if __name__ == "__main__":
    main()
