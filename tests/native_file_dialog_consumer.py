"""Prove owned dialog input on the native package and replay the four immutable originals."""

import argparse
import hashlib
import zipfile
import asyncio
import json
import shutil
from functools import partial
from pathlib import Path, PureWindowsPath

from .native_grid_stale_consumer import bridge_pipe, runtime_id
from .native_replacement_verify import require, save
from .native_window_discovery_consumer import (
    Call, DecoyOracle, Oracle, Recorder, TITLES, call, decoy_observation, publish_fixture_command, require_fresh_pair,
    tree_facts, wait_for_phase, witness_log,
)
from .native_window_read_pair import drained, run

TOOL = "ui_file_dialog"
TITLE = "Discovery File Dialog"
PREFILLED = "not-the-requested-file.txt"
PROFILE = {"NATIVE_DISCOVERY_FILE_DIALOGS": "1"}
PENDING_ARMED = {"rejectedPath": None, "closePosted": False}
NATIVE_EDIT = "replace_selection(edit id=1001 within id=FileNameControlHost)"
FILES = {"open": ("dialog-open-input.txt", "markerRead", "ncd-034-open-input"),
         "save": ("dialog-save-output.txt", "markerWritten", "ncd-034-save-output")}


class DialogOracle:
    def __init__(self, directory, role, pid, owner):
        self.directory, self.role, self.pid, self.owner = directory, role, pid, owner
        self.basename = "file-dialog-decoy" if role == "decoy" else "file-dialog"
        self.sequence = 0
        self.birth = None
        self.phase = None

    async def command(self, wire, action, phase, label, *, retain_receiver_error=False):
        self.sequence += 1
        staged = self.directory / (self.basename + "-command.tmp")
        staged.write_bytes(json.dumps({"seq": self.sequence, "action": action}).encode("utf-8"))
        publish_fixture_command(staged, self.directory / (self.basename + "-command.json"))
        phases = (phase,) if isinstance(phase, str) else phase
        async with asyncio.timeout(20):
            while True:
                try:
                    raw = json.loads((self.directory / (self.basename + "-observation.json")).read_text(encoding="utf-8"))
                except (FileNotFoundError, PermissionError, ValueError):
                    raw = None
                if isinstance(raw, dict) and raw.get("seq") == self.sequence:
                    owner = self.owner
                    if action == "open-file-dialog-under-alternate-owner":
                        owner = raw.get("ownerHandle")
                        require(raw.get("originalOwnerHandle") == self.owner and isinstance(owner, str)
                                and owner.isdecimal() and int(owner) > 0 and owner != self.owner,
                                "fixture did not create a distinct alternate owner")
                    require(raw.get("schemaVersion") == 1 and raw.get("pid") == self.pid and raw.get("role") == self.role
                            and raw.get("ownerHandle") == owner and raw.get("title") == TITLE,
                            "dialog receiver did not match its own bound process and owner")
                    birth = raw.get("processStartTicks")
                    require(isinstance(birth, str) and birth.isdigit() and self.birth in (None, birth), "receiver lifetime changed")
                    self.birth = birth
                    observed_phase = raw.get("phase")
                    if observed_phase in phases or raw.get("commandError") or raw.get("error"):
                        witness_log(self.directory, label, raw, next_request=wire.next_id)
                        if observed_phase == "closed" and raw.get("dialogDestroyed") is True and raw.get("dialogVisible") is False:
                            self.phase = observed_phase
                        require(not raw.get("commandError") and (retain_receiver_error or not raw.get("error")),
                                f"fixture {label}: {raw}")
                        if observed_phase == "open":
                            require(raw.get("dialogVisible") is True and isinstance(raw.get("dialogHandle"), str)
                                    and raw["dialogHandle"].isdigit() and raw["dialogHandle"] != owner,
                                    "fixture did not prove an owned live dialog")
                        self.owner = owner
                        self.phase = observed_phase
                        return raw
                await asyncio.sleep(0.08)


DIALOG_IDENTITY = ("pid", "processStartTicks", "ownerHandle", "dialogHandle", "generation", "openSeq", "title", "role")
ORIGINALS = {
    "15952909784": "5d1f5067eb6cd5b48f8e69857e34ae13b266d70d7053318da2e154c8f1cc7010",
    "15984085118": "9978e4f049ee1150e5a22b4563dc42c9766a15387c0e2565ce81b25ba81b9460",
    "15984195933": "b21376d45624338a6d325094a47db82b9e58a07f46a541a24741259f14bc5f58",
    "15974176997": "c36449a85c3ff986406192faabe91680542109acecd2fd892c389df0e2bc75aa"
}


def require_accepted(kind, path, initial, final):
    _, marker_key, marker = FILES[kind]
    require(initial.get("kind") == final.get("kind") == kind and initial.get("expectedPath") == final.get("expectedPath") == path,
            "the dialog prepared a different file request")
    require(all(initial.get(field) == final.get(field) for field in DIALOG_IDENTITY)
            and final.get("seq", 0) > initial.get("seq", 0), "another dialog reported the result")
    require(final.get("phase") == "closed" and final.get("dialogDestroyed") is True and final.get("dialogResult") is True
            and final.get("outcome") == "accepted" and final.get("fileOkCount") == 1,
            "the original dialog did not acknowledge exactly one acceptance")
    require(final.get("acceptedPath") == final.get("returnedPath") == path and final.get(marker_key) == marker, "the application did not consume the exact path")


def require_acknowledged(kind, path, reply):
    require(reply.get("completed") is True and reply.get("path") == path
            and reply.get("input_status") == "acknowledged" and reply.get("application_outcome") == "unconfirmed"
            and reply.get("readback_confirmed") is True and reply.get("submit_invocation_returned") is True,
            "the MCP reply did not acknowledge only filename readback and Invoke")
    require_candidate_methods(kind, reply)
    require(reply.get("buttonMethod") == "invoke(id=1)", "the candidate did not use the standard submit control")


def require_released_refusal(answer):
    error = (answer.error or "").lower()
    require(error and "automatically retry" not in error and "unknown" not in error
            and "timeout" not in error and "timed out" not in error
            and answer.body.get("input_status") in (None, "not_dispatched")
            and "completed" not in answer.body and "path" not in answer.body,
            "the released reply did not explicitly refuse the request")


def released_submission(kind, answer, before, after, foreign_before, foreign_after):
    path = answer.arguments["path"]
    require(answer.name == TOOL and PureWindowsPath(path).name == FILES[kind][0]
            and answer.arguments == {"path": path, **({"accept_button": "Save"} if kind == "save" else {})},
            "wrong released dialog request")
    require(before["kind"] == kind and before["expectedPath"] == path
            and before["phase"] == "open" and before["dialogVisible"] is True
            and before["fileOkCount"] == 0 and before["role"] == "main"
            and foreign_before["role"] == "decoy" and before["title"] == foreign_before["title"] == TITLE
            and all(before[key] != foreign_before[key] for key in ("pid", "ownerHandle", "dialogHandle"))
            and foreign_before["phase"] == foreign_after["phase"] == "open"
            and foreign_before["dialogVisible"] is True and foreign_before["fileOkCount"] == 0,
            "missing distinct live owned and foreign released pickers")
    unchanged_dialog(foreign_before, foreign_after)
    if answer.error:
        require_released_refusal(answer)
        unchanged_refusal_receivers(before, after, foreign_before, foreign_after)
        return "refused-without-effect"
    require(answer.body.get("completed") is True and answer.body.get("path") == path,
            "the released result did not acknowledge its original request")
    if after.get("outcome") == "accepted":
        require_accepted(kind, path, before, after)
        return "preserved"
    require(all(before[key] == after[key] for key in DIALOG_IDENTITY)
            and after["expectedPath"] == path and after["kind"] == kind and after["seq"] > before["seq"]
            and after["phase"] == "closed" and after["dialogDestroyed"] is True and after["dialogVisible"] is False
            and after["outcome"] == "rejected" and after["dialogResult"] is True and after["fileOkCount"] == 1
            and after["returnedPath"] == str(PureWindowsPath(path).with_name(PREFILLED))
            and all(key in after and after[key] is None for key in ("acceptedPath", "markerRead", "markerWritten")),
            "the released receiver did not prove the known wrong-prefilled-path difference")
    return "wrong-prefilled-path"


def released_closed(answer, opened, closed, terminal, foreign_before, foreign_after):
    path = answer.arguments["path"]
    require(answer.name == TOOL and answer.arguments == {"path": path} and opened["expectedPath"] == path
            and PureWindowsPath(path).name == FILES["open"][0] and opened["role"] == "main"
            and foreign_before["role"] == "decoy" and opened["title"] == foreign_before["title"] == TITLE
            and all(opened[key] != foreign_before[key] for key in ("pid", "ownerHandle", "dialogHandle"))
            and foreign_before["phase"] == foreign_after["phase"] == "open"
            and foreign_before["dialogVisible"] is True and foreign_before["fileOkCount"] == 0,
            "wrong or unobserved released closed-dialog recipient")
    require_unaccepted_close(opened, closed)
    require({**closed, "seq": terminal["seq"]} == terminal and closed["seq"] < terminal["seq"],
            "the original closed picker changed during the released request")
    unchanged_dialog(foreign_before, foreign_after)
    if answer.error:
        require_released_refusal(answer)
        return "refused-without-effect"
    require(answer.body.get("completed") is True and answer.body.get("path") == path,
            "invalid released closed-dialog acknowledgment")
    return "completion-without-effect"


def require_unknown(answer):
    require("completed" not in answer.body and "path" not in answer.body
            and answer.body.get("input_status") == "unknown" and answer.body.get("application_outcome") == "unconfirmed"
            and answer.error and "do not automatically retry" in answer.error,
            "the lost reply did not retain the possible dispatch without an input receipt")


def require_refused(answer):
    error = (answer.error or "").lower()
    require(error and "do not automatically retry" not in error and "outcome is unknown" not in error
            and "completed" not in answer.body and "path" not in answer.body
            and answer.body.get("input_status") == "not_dispatched" and answer.body.get("application_outcome") == "not_attempted",
            "the original target was not refused before dispatch")


def require_candidate_methods(kind, reply):
    edits = ("set_value(id=1148)", "set_value(edit within id=1148)", NATIVE_EDIT)
    require(reply.get("editMethod") in edits, "native dialog did not use the bounded filename edit")
    require(reply.get("buttonMethod") in ("invoke(id=1)", f"invoke(name={kind.title()})"),
            "native dialog did not invoke the bound accept button")


def unchanged_dialog(before, after):
    fields = (*DIALOG_IDENTITY, "dialogVisible", "expectedPath", "editStateHash", "fileOkCount")
    require(isinstance(before.get("editStateHash"), str) and len(before["editStateHash"]) == 64 and
            all(before[field] == after[field] for field in fields) and after.get("acceptedPath") is None and
            after.get("dialogResult") is None, "the refused call changed or accepted a live dialog")


def require_unaccepted_close(opened, closed):
    identity = ("pid", "processStartTicks", "ownerHandle", "dialogHandle", "generation", "openSeq", "title", "role")
    require(all(opened[field] == closed[field] for field in identity)
            and opened["kind"] == closed["kind"] == "open" and opened["openSeq"] == opened["seq"]
            and closed["closeSeq"] == closed["seq"] == opened["seq"] + 1
            and closed["phase"] == "closed" and closed["dialogDestroyed"] is True and closed["dialogVisible"] is False
            and closed["outcome"] == "closed" and closed["dialogResult"] is False and closed["fileOkCount"] == 0
            and all(closed.get(field) is None for field in ("acceptedPath", "returnedPath", "markerRead", "markerWritten")),
            "the original Open dialog was not destroyed without acceptance")


def require_veto_effect(path, opened, closed, decoy_before, decoy_after):
    identity = ("pid", "processStartTicks", "ownerHandle", "dialogHandle", "generation", "openSeq", "title", "role")
    cancellation = closed.get("pendingCancel")
    require(all(opened[field] == closed[field] for field in identity)
            and opened["kind"] == closed["kind"] == "open" and opened["role"] == "main"
            and isinstance(path, str) and path == opened["expectedPath"] == closed["expectedPath"]
            and opened["phase"] == "open" and opened["dialogVisible"] is True and opened["fileOkCount"] == 0
            and opened["openSeq"] == opened["seq"] and closed["seq"] == opened["seq"] + 1
            and opened.get("pendingCancel") == PENDING_ARMED
            and closed["phase"] == "closed" and closed["dialogDestroyed"] is True and closed["dialogVisible"] is False
            and closed["outcome"] == "closed" and closed["dialogResult"] is False and closed["fileOkCount"] == 1
            and isinstance(cancellation, dict) and cancellation.get("closePosted") is True
            and cancellation.get("rejectedPath") == path
            and all(field in closed and closed[field] is None for field in
                    ("closeSeq", "acceptedPath", "returnedPath", "markerRead", "markerWritten")),
            "the original Open dialog did not prove FileOk cancellation without a file effect")
    require(decoy_before["role"] == "decoy" and decoy_before["title"] == opened["title"] == TITLE
            and all(decoy_before[field] != opened[field] for field in ("pid", "ownerHandle", "dialogHandle"))
            and decoy_before["phase"] == "open" and decoy_before["dialogVisible"] is True
            and decoy_before["kind"] == "open" and decoy_before["fileOkCount"] == 0
            and decoy_before.get("pendingCancel") is None and decoy_before["dialogResult"] is None
            and decoy_before["acceptedPath"] is None
            and isinstance(decoy_before.get("editStateHash"), str) and len(decoy_before["editStateHash"]) == 64
            and {**decoy_before, "seq": decoy_before["seq"] + 1} == decoy_after,
            "the same-title decoy was not independently observed live and untouched")


async def switch(wire, title):
    answer = await call(wire, "ui_switch_window", {"name": title})
    require(not answer.error and answer.body.get("switched") is True and answer.body.get("title") == title,
            f"could not select the live window {title}: {answer.error}")
    return answer


def unchanged_refusal_receivers(before, after, foreign_before, foreign_after):
    require(before["role"] == "main" and foreign_before["role"] == "decoy"
            and before["title"] == foreign_before["title"] == TITLE
            and all(before[field] != foreign_before[field] for field in ("pid", "ownerHandle", "dialogHandle"))
            and all(sample["phase"] == "open" and sample["dialogVisible"] is True
                    for sample in (before, after, foreign_before, foreign_after)),
            "refusal lacks independent live owned and foreign pickers")
    unchanged_dialog(before, after)
    unchanged_dialog(foreign_before, foreign_after)


async def unchanged_on_refusal(wire, own, decoy, args, label, *, before=None):
    if before is None:
        before = await own.command(wire, "sample-file-dialog", "open", label + ":before")
    foreign_before = await decoy.command(wire, "sample-file-dialog", "open", label + ":decoy-before")
    answer = await call(wire, TOOL, args)
    after = await own.command(wire, "sample-file-dialog", ("open", "closed"), label + ":after",
                              retain_receiver_error=True)
    foreign_after = await decoy.command(wire, "sample-file-dialog", ("open", "closed"), label + ":decoy-after",
                                       retain_receiver_error=True)
    require_refused(answer)
    unchanged_refusal_receivers(before, after, foreign_before, foreign_after)
    return answer, after


async def stale_prepared_dialog(wire, own, decoy, paths, output):
    target = {"processId": own.pid, "processIdentity": f"process_{own.pid}_start_{own.birth}", "hwnd": int(own.owner)}
    ledger = {}
    pipe = partial(bridge_pipe, paths, own.directory.parent, output, ledger, target=target)
    try:
        async with pipe("file-dialog-owner", observe=True) as exchange:
            root = await exchange("observe", {**target, "operation": "get_window_tree", "maxDepth": 0, "maxChildren": 1})
            owner = root.get("window", {})
            require(root.get("kind") == "ui_window_tree" and owner.get("hwnd") == own.owner
                    and runtime_id(owner.get("runtimeId")), "the packaged observer did not bind the original owner")
        request = {**target, "operation": "prepare_action", "action": "file_dialog",
                   "selector": {"path": str(own.directory / "file-dialog-data" / FILES["open"][0]), "accept_button": "Open"},
                   "expectedTarget": {"processIdentity": target["processIdentity"], "hwnd": own.owner,
                                      "rootRuntimeId": owner["runtimeId"]}}
        foreign = await decoy.command(wire, "sample-file-dialog", "open", "prepare-stale:foreign-before")
        await own.command(wire, "open-file-dialog", "open", "prepare-stale:original")
        original = await own.command(wire, "sample-file-dialog", "open", "prepare-stale:before")
        async with pipe("file-dialog-replacement") as exchange:
            prepared = await exchange("prepare", request)
            prepared_id = prepared.get("elementRuntimeId")
            require(prepared.get("status") == "ready" and runtime_id(prepared_id), f"did not prepare original: {prepared}")
            unchanged_dialog(original, await own.command(wire, "sample-file-dialog", "open", "prepare-stale:prepared"))
            closed = await own.command(wire, "close-file-dialog", "closed", "prepare-stale:original-closed")
            require(closed["dialogHandle"] == original["dialogHandle"] and closed["generation"] == original["generation"]
                    and closed["dialogDestroyed"] is True and closed["fileOkCount"] == 0,
                    "the prepared dialog was not naturally closed without submission")
            replacement = await own.command(wire, "open-file-dialog", "open", "prepare-stale:replacement")
            require(replacement["generation"] != original["generation"] and replacement["dialogHandle"] != original["dialogHandle"],
                    "the fixture did not expose a different same-title dialog")
            before = await own.command(wire, "sample-file-dialog", "open", "prepare-stale:replacement-before")
            reply = await exchange("commit", {"operation": "action", "elementRuntimeId": prepared_id})
            after = await own.command(wire, "sample-file-dialog", "open", "prepare-stale:replacement-after")
            require(reply.get("status") == "refused" and reply.get("code") == "UI_ACTION_TARGET_CHANGED", f"stale commit: {reply}")
            unchanged_dialog(before, after)
        unchanged_dialog(foreign, await decoy.command(wire, "sample-file-dialog", "open", "prepare-stale:foreign-after"))
        await own.command(wire, "close-file-dialog", "closed", "prepare-stale:replacement-closed")
    finally:
        save(output / "wpf-candidate-file-dialog-pipe.json", ledger)


async def refuse_after_original_owner_closes(wire, fixture, directory, decoy, recorder):
    directory.mkdir()
    launched = await call(wire, "start_debug", {"program": str(fixture), "cwd": str(fixture.parent),
        "env": {**PROFILE, "NATIVE_DISCOVERY_ORACLE_DIR": str(directory)},
        "pre_build": False, "stop_at_entry": False})
    require(not launched.error and launched.body.get("success") is True, "the owner-change fixture did not start")
    bound = await wait_for_phase(Oracle(directory), "main", required=("main",), next_request=wire.next_id)
    debug = await call(wire, "get_debug_state")
    require(not debug.error and debug.body.get("debuggeePid") == bound["pid"], "wrong owner-change receiver")
    tree = await call(wire, "ui_get_window_tree", {"max_depth": 0})
    require(not tree.error and [root["title"] for root in tree_facts(tree.body)["roots"]] == [TITLES["main"]],
            "initial discovery did not observe the solitary original owner A")
    original = bound["windows"]["main"]["hwnd"]
    own = DialogOracle(directory, "main", bound["pid"], original)
    own.birth = bound["started"]
    alternate = await own.command(wire, "open-file-dialog-under-alternate-owner", "open", "owner-change:picker")
    require(alternate["originalOwnerDestroyed"] is False, "original owner A was not live before picker selection")
    selected = await switch(wire, TITLE)
    closed = await own.command(wire, "close-file-dialog-original-owner", "open", "owner-change:original-closed")
    before = await own.command(wire, "sample-file-dialog", "open", "owner-change:before")
    require(all(row["originalOwnerHandle"] == original and row["originalOwnerDestroyed"] is True
                and row["processMainHandle"] == alternate["ownerHandle"] for row in (closed, before))
            and all(alternate[field] == before[field] for field in DIALOG_IDENTITY)
            and before["fileOkCount"] == 0, "the exact B picker was not live after original owner A died")
    answer, after = await unchanged_on_refusal(wire, own, decoy, {"path": before["expectedPath"]}, "owner-change",
                                               before=before)
    require(answer.error == TARGET_REFUSAL, "the first dialog call did not report the lost original target")
    require(after["originalOwnerDestroyed"] is True and after["processMainHandle"] == alternate["ownerHandle"],
            "alternate owner did not remain the OS main window")
    cleaned = await own.command(wire, "close-file-dialog", "closed", "owner-change:cleanup")
    require(cleaned["dialogDestroyed"] is True and cleaned["fileOkCount"] == 0, "alternate picker was not closed unsubmitted")
    stopped = await call(wire, "stop_debug")
    require(not stopped.error, "the first fixture session did not stop")
    recorder.record(f"{TOOL}/original-owner-closed", "refused before the first filename write",
                    {"originalOwnerDestroyed": True, "alternateBecameMain": True,
                     "inputStatus": answer.body["input_status"], "fileOkCount": after["fileOkCount"]},
                    [debug, tree, selected, answer, stopped])


async def release_decoy(wire, decoy, primary_error):
    """Close the decoy only while its own last observation is open, keeping any earlier failure primary."""
    if decoy.phase != "open":
        return
    try:
        await decoy.command(wire, "close-file-dialog", "closed", "decoy:cleanup")
    except Exception as cleanup_error:
        if primary_error is None:
            raise
        primary_error.add_note(f"Decoy cleanup failed: {cleanup_error}")


async def journey(wire, fixture, oracle_dir, decoy_dir, framework, side, *, paths, output):
    require(side == "candidate" and framework == "wpf", "this diagnostic runs only the installed native WPF receiver")
    recorder = Recorder(framework, side)
    foreign = await decoy_observation(decoy_dir)
    decoy = DialogOracle(decoy_dir, "decoy", foreign["pid"], foreign["handle"])
    decoy.birth = foreign["processStartTicks"]
    await decoy.command(wire, "open-file-dialog", "open", "decoy:live")
    decoy_owner = DecoyOracle(decoy_dir)
    primary_error = None
    try:
        owner_change = oracle_dir / "owner-change"
        try:
            await refuse_after_original_owner_closes(wire, fixture, owner_change, decoy, recorder)
        finally:
            witnesses = owner_change / "witnesses.jsonl"
            if witnesses.is_file():
                shutil.copyfile(witnesses, output / "wpf-candidate-file-dialog-owner-change-witnesses.jsonl")
        environment = {**PROFILE, "NATIVE_DISCOVERY_ORACLE_DIR": str(oracle_dir)}
        launched = await call(wire, "start_debug", {"program": str(fixture), "cwd": str(fixture.parent),
            "env": environment, "pre_build": False, "stop_at_entry": False})
        require(not launched.error and launched.body.get("success") is True, "the primary fixture did not start")
        bound = await wait_for_phase(Oracle(oracle_dir), "main", required=("main",))
        debug = await call(wire, "get_debug_state")
        require(not debug.error and debug.body.get("debuggeePid") == bound["pid"], "the MCP session names a different receiver")
        tree = await call(wire, "ui_get_window_tree", {"max_depth": 0})
        require(not tree.error, "the initial owner was not observed")
        own = DialogOracle(oracle_dir, "main", bound["pid"], bound["windows"]["main"]["hwnd"])
        own.birth = bound["started"]
        require(decoy.pid != own.pid and decoy.owner != own.owner, "the same-title decoy is not a separate owner")
        for case, kind, command in (
            ("open", "open", "open-file-dialog"), ("save", "save", "save-file-dialog"),
            ("veto", "open", "veto-open-file-dialog"),
        ):
            if case == "save":
                await switch(wire, TITLES["main"])
                await refuse_auxiliary(wire, own, decoy)
                sibling = await own.command(wire, "open-file-dialog-modeless-sibling", "closed", "save:modeless-sibling")
                sibling_handle = sibling.get("modelessSiblingHandle")
                require(isinstance(sibling_handle, str) and sibling_handle.isdecimal() and sibling_handle != own.owner,
                        "Save requires a live modeless sibling owned by the original main window")
            opened = await own.command(wire, command, "open", case + ":before")
            path = str(oracle_dir / "file-dialog-data" / FILES[kind][0])
            require(opened["expectedPath"] == path and opened["fileOkCount"] == 0, "wrong or touched receiver")
            args = {"path": path} if kind == "open" else {"path": path, "accept_button": "Save"}
            before = await decoy.command(wire, "sample-file-dialog", "open", case + ":decoy-before")
            owner_before = await decoy_owner.bracket()
            witness_log(decoy_dir, case + ":owner-before", owner_before[1], next_request=wire.next_id)
            if case == "open":
                await switch(wire, TITLE)
                await unchanged_on_refusal(wire, own, decoy, {**args, "accept_button": "Save"}, "open:selected-wrong-mode")
            if case == "save":
                require(opened.get("modelessSiblingHandle") == sibling_handle, "modeless sibling was absent during Save")
                await switch(wire, TITLES["popup"])
                await unchanged_on_refusal(wire, own, decoy, args, "save:selected-sibling")
                await switch(wire, TITLES["main"])
            answer = await call(wire, TOOL, args)
            closed = await own.command(wire, "sample-file-dialog", "closed", case + ":after",
                                       retain_receiver_error=True)
            after = await decoy.command(wire, "sample-file-dialog", ("open", "closed"), case + ":decoy-after",
                                        retain_receiver_error=True)
            owner_after = await decoy_owner.bracket()
            witness_log(decoy_dir, case + ":owner-after", owner_after[1], next_request=wire.next_id)
            require_fresh_pair(owner_before, owner_after, bound)
            unchanged_dialog(before, after)
            require(not answer.error, "normal Invoke did not return an input acknowledgment")
            if case == "veto":
                require_acknowledged(kind, path, answer.body)
                require_veto_effect(path, opened, closed, before, after)
            else:
                require_acknowledged(kind, path, answer.body)
                require_accepted(kind, path, opened, closed)
                if kind == "save":
                    require(Path(path).read_bytes() == FILES[kind][2].encode(), "the requested Save file lacks its actual marker")
                    require(closed.get("modelessSiblingHandle") == sibling_handle, "Save changed the modeless sibling")
            key = f"tool:{TOOL}" if case == "open" else f"{TOOL}/{case}"
            recorder.record(key, case, {"inputStatus": answer.body["input_status"],
                            "applicationOutcome": answer.body["application_outcome"],
                            "receiverAccepted": case != "veto", "fileOkCount": closed["fileOkCount"],
                            "marker": closed[FILES[kind][1]]}, [answer])
        await refusal_controls(wire, own, decoy, recorder)
        await stale_prepared_dialog(wire, own, decoy, paths, output)
    except BaseException as error:
        primary_error = error
        raise
    finally:
        await release_decoy(wire, decoy, primary_error)
    return recorder


async def released_journey(wire, fixture, oracle_dir, decoy_dir, framework, side, *, closed=False):
    require((framework, side) == ("wpf", "reference"), "wrong released dialog receiver")
    foreign = await decoy_observation(decoy_dir)
    decoy = DialogOracle(decoy_dir, "decoy", foreign["pid"], foreign["handle"])
    decoy.birth = foreign["processStartTicks"]
    await decoy.command(wire, "open-file-dialog", "open", "decoy:live")
    primary_error = None
    try:
        started = await call(wire, "start_debug", {"program": str(fixture), "cwd": str(fixture.parent),
            "env": {**PROFILE, "NATIVE_DISCOVERY_ORACLE_DIR": str(oracle_dir)},
            "pre_build": False, "stop_at_entry": False})
        require(not started.error and started.body.get("success") is True, "the released fixture did not start")
        bound = await wait_for_phase(Oracle(oracle_dir), "main", required=("main",))
        debug = await call(wire, "get_debug_state")
        require(not debug.error and debug.body.get("debuggeePid") == bound["pid"], "wrong released debuggee")
        tree = await call(wire, "ui_get_window_tree", {"max_depth": 0})
        require(not tree.error, "the released peer did not observe its initial owner")
        own = DialogOracle(oracle_dir, "main", bound["pid"], bound["windows"]["main"]["hwnd"])
        own.birth = bound["started"]
        if closed:
            opened = await own.command(wire, "open-file-dialog", "open", "closed:opened")
            path = str(oracle_dir / "file-dialog-data" / FILES["open"][0])
            require(opened["expectedPath"] == path, "closed released picker must use its disposable path")
            retired = await own.command(wire, "close-file-dialog", "closed", "closed:retired")
            require_unaccepted_close(opened, retired)
            decoy_before = await decoy.command(wire, "sample-file-dialog", "open", "closed:decoy-before")
            answer = await call(wire, TOOL, {"path": opened["expectedPath"]})
            decoy_state = await decoy.command(wire, "sample-file-dialog", ("open", "closed"), "closed:decoy-after",
                                              retain_receiver_error=True)
            require(not decoy_state.get("error"), f"released call affected the decoy picker: {decoy_state}")
            terminal = await own.command(wire, "sample-file-dialog", "closed", "closed:after")
            released_closed(answer, opened, retired, terminal, decoy_before, decoy_state)
        else:
            for kind in ("open", "save"):
                await own.command(wire, f"{kind}-file-dialog", "open", kind + ":opened")
                before = await own.command(wire, "sample-file-dialog", "open", kind + ":before")
                path = str(oracle_dir / "file-dialog-data" / FILES[kind][0])
                require(before["expectedPath"] == path, "released picker must use its disposable path")
                decoy_before = await decoy.command(wire, "sample-file-dialog", "open", kind + ":decoy-before")
                answer = await call(wire, TOOL, {"path": path, **({"accept_button": "Save"} if kind == "save" else {})})
                decoy_state = await decoy.command(wire, "sample-file-dialog", ("open", "closed"), kind + ":decoy-after",
                                                  retain_receiver_error=True)
                require(not decoy_state.get("error"), f"released call affected the decoy picker: {decoy_state}")
                after = await own.command(wire, "sample-file-dialog", ("open", "closed"), kind + ":after",
                                          retain_receiver_error=True)
                outcome = released_submission(kind, answer, before, after, decoy_before, decoy_state)
                if outcome == "refused-without-effect":
                    terminal = await own.command(wire, "close-file-dialog", "closed", kind + ":cleanup")
                    require(terminal["dialogDestroyed"] is True and terminal["fileOkCount"] == 0,
                            "the refused released picker did not close unsubmitted")
                if kind == "save":
                    require(Path(path).is_file() == (outcome == "preserved"), "unexpected released Save file effect")
                    if outcome == "preserved":
                        require(Path(path).read_bytes() == FILES[kind][2].encode(), "wrong released Save marker")
    except BaseException as error:
        primary_error = error
        raise
    finally:
        await release_decoy(wire, decoy, primary_error)
    return Recorder(framework, side)


async def refuse_auxiliary(wire, own, decoy):
    opened = await own.command(wire, "save-file-dialog", "open", "auxiliary:save-picker")
    await switch(wire, TITLE)
    folder_id = "{E44616AD-6DF1-4B94-85A4-E465AE8A19DB}"
    found = await call(wire, "ui_find_element", {"automation_id": folder_id, "name": "New folder", "control_type": "Button"})
    require(not found.error and found.body.get("found") is True and found.body.get("automationId") == folder_id
            and found.body.get("name") == "New folder" and found.body.get("controlType") == "Button"
            and "Invoke" in found.body.get("patterns", []),
            f"the Save picker did not expose its invokable New folder command: {found.body}")
    await switch(wire, TITLES["main"])
    directory = Path(opened["expectedPath"]).parent
    contents = set(directory.iterdir())
    await unchanged_on_refusal(wire, own, decoy, {"path": opened["expectedPath"], "accept_button": "New folder"}, "auxiliary")
    require(set(directory.iterdir()) == contents, "refusal created an entry in the Save directory")
    closed = await own.command(wire, "close-file-dialog", "closed", "auxiliary:cleanup")
    require(closed["dialogDestroyed"] is True and closed["fileOkCount"] == 0, "auxiliary case submitted the Save dialog")


async def refusal_controls(wire, own, decoy, recorder):
    opened = await own.command(wire, "open-file-dialog", "open", "refusals:opened")
    for name, args in (
        ("invalid-path", {"path": str(own.directory / "*.txt")}),
        ("wrong-button", {"path": opened["expectedPath"], "accept_button": "Save"}),
    ):
        refused, after = await unchanged_on_refusal(wire, own, decoy, args, name)
        if name == "invalid-path":
            require(refused.error == PATH_REFUSAL, "the malformed path did not receive the path-specific refusal")
        recorder.record(f"{TOOL}/{name}", "The original picker stayed live and unchanged after refusal",
                        {"reason": refused.error, "fileOkCount": after["fileOkCount"]}, [refused])
    await switch(wire, TITLE)
    closed = await own.command(wire, "close-file-dialog", "closed", "closed:before")
    require(closed["dialogDestroyed"] and closed["fileOkCount"] == 0, "refused original dialog did not close unchanged")
    replacement = await own.command(wire, "open-file-dialog", "open", "stale-selection:replacement")
    require(replacement["dialogHandle"] != opened["dialogHandle"] and replacement["generation"] != opened["generation"],
            "replacement did not have a new identity")
    await unchanged_on_refusal(wire, own, decoy, {"path": opened["expectedPath"]}, "stale-selection")
    await own.command(wire, "close-file-dialog", "closed", "stale-selection:cleanup")
    await switch(wire, TITLES["main"])
    retired = await own.command(wire, "sample-file-dialog", "closed", "foreign:owned-before")
    foreign = await decoy.command(wire, "sample-file-dialog", "open", "foreign:before")
    refused = await call(wire, TOOL, {"path": opened["expectedPath"]})
    after = await decoy.command(wire, "sample-file-dialog", "open", "foreign:after")
    terminal = await own.command(wire, "sample-file-dialog", "closed", "foreign:owned-after")
    require_refused(refused)
    unchanged_dialog(foreign, after)
    require({**retired, "seq": terminal["seq"]} == terminal and terminal["dialogDestroyed"] is True
            and terminal["fileOkCount"] == 0 and terminal["acceptedPath"] is None,
            "the closed owned picker or its recorded result changed")
    recorder.record(f"{TOOL}/closed-and-foreign", "The closed original was not acknowledged and the live foreign picker stayed untouched",
                    {"reason": refused.error, "ownedFileOkCount": terminal["fileOkCount"],
                     "foreignFileOkCount": after["fileOkCount"]}, [refused])


TARGET_REFUSAL = "The session, process, main window, or the element resolved for this action changed before dispatch."
PATH_REFUSAL = "path must be a full Windows file path, not a device or directory"


def original_side(archive, side):
    prefix = "wpf-" + side
    wire = [(frame["direction"], json.loads(frame["text"])) for frame in json.loads(archive.read(prefix + "-wire.json"))]
    calls = {}
    for direction, request in wire:
        params = request.get("params", {})
        if direction != "sent" or request.get("method") != "tools/call" or params.get("name") != TOOL:
            continue
        replies = [reply for direction, reply in wire if direction == "received" and reply.get("id") == request["id"]]
        require(len(replies) == 1 and request["id"] not in calls, "original request or reply was duplicated")
        calls[request["id"]] = Call(TOOL, params["arguments"], request, replies[0])
    witnesses = {}
    for suffix in ("-fixture-witnesses.jsonl", "-decoy-witnesses.jsonl"):
        if prefix + suffix not in archive.namelist():
            continue
        for line in archive.read(prefix + suffix).splitlines():
            row = json.loads(line)
            require(row["label"] not in witnesses, "original witness labels were duplicated")
            witnesses[row["label"]] = row
    require(drained(json.loads(archive.read(prefix + "-processes.json"))), "original processes did not retire cleanly")
    return calls, witnesses


def samples(witnesses, first, last, request_id, *, both_before=False):
    before, after = witnesses.get(first), witnesses.get(last)
    require(before is not None and after is not None and before["nextRequest"] == request_id
            and after["nextRequest"] == request_id + (not both_before)
            and before["observation"]["seq"] < after["observation"]["seq"],
            "original fixture samples did not bracket the matching MCP call")
    return before["observation"], after["observation"]


def replay_original(artifact_id, path):
    require(hashlib.sha256(path.read_bytes()).hexdigest() == ORIGINALS[artifact_id], "original archive digest mismatch")
    with zipfile.ZipFile(path) as archive:
        require(archive.testzip() is None, "corrupt original ZIP member")
        calls, own = original_side(archive, "candidate")
        if artifact_id == "15952909784":
            reference, frozen = original_side(archive, "reference")
            require(set(calls) == {6, 7, 8, 9, 10} and set(reference) == {6, 7}, "wrong original dialog call set")
            for index, kind in ((6, "open"), (7, "save")):
                first, last = kind + ":before", kind + ":after"
                observed, terminal = samples(own, first, last, index)
                expected = calls[index].arguments["path"]
                require_accepted(kind, expected, observed, terminal)
                require(calls[index].body.get("completed") is True and calls[index].body.get("path") == expected,
                        "historical native did not acknowledge the requested path")
                require_candidate_methods(kind, calls[index].body)
                prior, wrong = samples(frozen, first, last, index)
                frozen_path = reference[index].arguments["path"]
                require(all(prior[k] == wrong[k] for k in DIALOG_IDENTITY) and prior["expectedPath"] == frozen_path
                        and wrong["dialogResult"] is True and wrong["fileOkCount"] == 1
                        and wrong["returnedPath"] == str(PureWindowsPath(frozen_path).with_name(PREFILLED))
                        and all(wrong[k] is None for k in ("acceptedPath", "markerRead", "markerWritten"))
                        and reference[index].body.get("completed") is True and reference[index].body.get("path") == frozen_path,
                        "frozen original did not preserve its wrong-prefilled-path failure")
            for index, error, before, after in (
                (8, PATH_REFUSAL, "refusals:before", "invalid-path:after"),
                (9, TARGET_REFUSAL, "invalid-path:after", "wrong-button:after"),
                (10, TARGET_REFUSAL, "foreign:before", "foreign:after"),
            ):
                require(calls[index].error == error and "completed" not in calls[index].body, "historical refusal changed")
                unchanged_dialog(*samples(own, before, after, index))
            return ("two native marker effects; two retained frozen wrong-path failures; three historical native refusals; "
                    "no independent decoy brackets retained for the malformed-path or wrong-button refusal")
        require(set(calls) == {6}, "the original attempt replayed the action")
        if artifact_id == "15974176997":
            reference, frozen = original_side(archive, "reference")
            require(set(reference) == {6} and reference[6].body.get("completed") is True
                    and calls[6].error == TARGET_REFUSAL and "completed" not in calls[6].body,
                    "closed-open reply facts changed")
            for observations, call_ in ((own, calls[6]), (frozen, reference[6])):
                opened, closed = samples(observations, "closed-open:original-live", "closed-open:original-closed", 6,
                                         both_before=True)
                require(opened["expectedPath"] == call_.arguments["path"], "wrong closed-dialog request path")
                require_unaccepted_close(opened, closed)
                unchanged_dialog(*samples(observations, "closed-open:decoy-before", "closed-open:decoy-after", 6))
            return "original native pre-dispatch refusal; frozen completion claim without original effect"
        opened, closed = samples(own, "pending-open:original-live", "pending-open:original-after", 6)
        before, after = samples(own, "pending-open:decoy-before", "pending-open:decoy-after", 6)
        require_veto_effect(calls[6].arguments["path"], opened, closed, before, after)
        if artifact_id == "15984085118":
            require(calls[6].body.get("completed") is True, "historical closure-as-success was not retained")
            return "historical false completion claim after one veto"
        require("completed" not in calls[6].body and calls[6].error and "do not automatically retry" in calls[6].error,
                "historical veto did not retain the uncertain result")
        return "historical single veto with uncertainty and no file effect"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--originals", type=Path, help="directory containing each original as ARTIFACT_ID.zip")
    parser.add_argument("--replay-only", action="store_true")
    options = parser.parse_args()
    if options.replay_only != (options.originals is not None):
        parser.error("--originals and --replay-only must be used together")
    if options.replay_only:
        evidence = {key: replay_original(key, options.originals / (key + ".zip")) for key in ORIGINALS}
        print(json.dumps(evidence, indent=2))
    else:
        run("NCD-034", (TOOL,), journey, profiles=("primary",), reference_frameworks=(),
            scope="file-dialog-bindings", decoy_environment=PROFILE)


if __name__ == "__main__":
    main()
