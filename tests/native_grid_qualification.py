"""Capture and replay the complete installed Windows NCD-034 evidence cell."""

import argparse
import asyncio
import json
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
from .native_window_discovery_consumer import Call, DecoyOracle, Recorder, call, require_fresh_pair, wait_for_phase, witness_log
from .native_window_discovery_runner import capture_side, fixture_runtime
from .native_window_read_pair import drained

CARD = "NCD-034"
TOOLS = ("ui_grid", "ui_realize_virtualized_item", "ui_file_dialog")
CASES = ("AC-034-1", "AC-034-2")
HEADER = ("card", "sourceSha", "platform", "packageSha256")
CANDIDATE = ("realize", "reads", "options", "range", "rows", "leading", "reveal", "dialog", "stale")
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

    before, after, settled = (sample(label, request) for label, request in
                              (("before", 5), ("after", 6), ("out-of-viewport", 7)))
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


def install_cell(root, stamp, stage, side):
    base = root / "raw" / stage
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
        replay_stale(load(ledger))
        receiver, decoy = [], []
    else:
        receiver, decoy = journal(files["receiver"]), journal(files["decoy"])
    if stage == "dialog":
        owner_change = base / f"{prefix}-file-dialog-owner-change-witnesses.jsonl"
        files["ownerChange"] = owner_change
        receiver += [row for row in journal(owner_change) if row["label"] != "main"] + decoy
    if stage in ("leading", "reveal"):
        trace = load(base / f"{prefix}-grid-gestures.json")
        remaining = stage == "reveal"
        schema = "grid-row-gestures/reveal-v2" if remaining else "grid-row-gestures/leading-v1"
        require(trace["side"] == side and trace["schema"] == schema, "wrong exact Grid gesture slice")
        gesture.replay_public(frames, receiver, trace, decoy=decoy, remaining=remaining)
        if remaining:
            gesture.replay_controls(frames, receiver, trace, decoy=decoy, remaining=True)
        gesture.replay_decoy(receiver, decoy, trace["nonce"])
        if remaining:
            cancelled = trace["cancelRequestId"]
            frames = [frame for frame in frames if json.loads(frame["text"]).get("id") != cancelled]
    if stage == "reads":
        reads.replay_aliases(frames, 5)
    calls = original_tool_pairs(frames)
    if stage == "range" and side == "candidate":
        replay_range(calls, receiver)
    return calls, receiver, {"files": {kind: file.relative_to(root).as_posix() for kind, file in files.items()}}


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


def dialog_proof(native, baseline, closed):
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
    return (
        paired("open", native, baseline, (ids["open:after"],), (6,), result="wrong-prefilled-path"),
        paired("save", native, baseline, (ids["save:after"],), (7,), result="wrong-prefilled-path"),
        paired("closed-dialog", native, closed, (closed_id,), (6,), result="completion-without-effect"),
    )


def records(root, stamp):
    actual = {stage: install_cell(root, stamp, stage, "candidate") for stage in CANDIDATE}
    prior = {stage: from_original(root, stage, stamp) for stage in ORIGINALS}
    prior["options"] = install_cell(root, stamp, "options", "reference")
    candidate_aliases = reads.replay_aliases(load(root / "raw/reads/wpf-candidate-wire.json"), 5)
    check_equal({key: facts for key, (facts, _) in candidate_aliases.items()},
                prior["reads"][2]["aliases"], "Grid read and alias projections")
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
            grid[name] = paired(name, actual[stage], prior[stage], ids, (6,) if stage == "reveal" else None)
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
    positive = dialog_proof(actual["dialog"], prior["dialog"], prior["closed"])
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
    stale_trace = load(root / "raw/stale/stale-range-evidence.json")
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
        report[key] = index_record(key, observed, proofs)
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


async def capture(root, workspace, stamp, paths, reference_paths):
    for stage in (*CANDIDATE,):
        output = root / "raw" / stage
        output.mkdir(parents=True)
        save(output / "identity.json", stamp)
        decoy = realize.PROFILE
        trace = None
        if stage in ("leading", "reveal"):
            nonce = secrets.token_hex(16)
            decoy = {**gesture.SCENE, gesture.NONCE: nonce}
            journey = partial(gesture.journey, paths=paths, output=output, nonce=nonce, leading=stage == "leading", remaining=stage == "reveal")
        elif stage == "dialog":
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
            peers = (("reference", reference_paths), ("candidate", paths)) if stage == "options" else (("candidate", paths),)
            for side, cell in peers:
                await capture_side(side, "wpf", cell, workspace / f"{stage}-{side}", output, {}, journey=journey,
                                   tools=TOOLS, decoy_environment=decoy)
                require(drained(load(output / f"wpf-{side}-processes.json")), f"{stage}/{side}: unclean retirement")
        finally:
            if trace is not None:
                save(output / "stale-range-evidence.json", trace)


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
