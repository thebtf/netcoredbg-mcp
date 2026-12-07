"""Prove owned dialog input on the native package and replay the four immutable originals."""

import argparse
import hashlib
import zipfile
import asyncio
import json
import os
from pathlib import Path, PureWindowsPath

from .native_replacement_verify import require
from .native_window_discovery_consumer import (
    Call, DecoyOracle, Oracle, Recorder, call, decoy_observation, publish_fixture_command, require_fresh_pair, wait_for_phase, witness_log,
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
                    require(raw.get("schemaVersion") == 1 and raw.get("pid") == self.pid and raw.get("role") == self.role
                            and raw.get("ownerHandle") == self.owner and raw.get("title") == TITLE,
                            "dialog receiver did not match its own bound process and owner")
                    birth = raw.get("processStartTicks")
                    require(isinstance(birth, str) and birth.isdigit() and self.birth in (None, birth), "receiver lifetime changed")
                    self.birth = birth
                    if raw.get("phase") in phases or raw.get("commandError") or raw.get("error"):
                        witness_log(self.directory, label, raw, next_request=wire.next_id)
                        require(not raw.get("commandError") and (retain_receiver_error or not raw.get("error")),
                                f"fixture {label}: {raw}")
                        if raw.get("phase") == "open":
                            require(raw.get("dialogVisible") is True and isinstance(raw.get("dialogHandle"), str)
                                    and raw["dialogHandle"].isdigit() and raw["dialogHandle"] != self.owner,
                                    "fixture did not prove an owned live dialog")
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
            and reply.get("input_status") == "acknowledged" and reply.get("application_outcome") == "unconfirmed",
            "the MCP reply did not acknowledge only filename readback and Invoke")
    require_candidate_methods(kind, reply)


def require_unknown(answer):
    require("completed" not in answer.body and "path" not in answer.body
            and answer.body.get("input_status") == "unknown" and answer.body.get("application_outcome") == "unconfirmed"
            and answer.error and "do not automatically retry" in answer.error,
            "the lost reply did not retain the possible dispatch without an input receipt")


def require_refused(answer):
    require(answer.error and "completed" not in answer.body and "path" not in answer.body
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


async def held_open(wire, own, path, opened):
    hold = own.directory / "file-dialog-held.json"
    release = own.directory / "file-dialog-release"
    require(not hold.exists() and not release.exists(), "held Open witness is not fresh")
    request_id = wire.next_id
    pending = asyncio.create_task(call(wire, TOOL, {"path": path}))
    try:
        async with asyncio.timeout(13):
            while not hold.exists():
                require(not pending.done(), "the provider replied before the original FileOk was held")
                await asyncio.sleep(.02)
        effect = json.loads(hold.read_text(encoding="utf-8"))
        witness_log(own.directory, "held-open:file-ok", effect, next_request=request_id)
        require(not pending.done() and effect == {
            **{key: opened[key] for key in DIALOG_IDENTITY[:-2]}, "path": path, "fileOkCount": 1,
        }, "the exact original FileOk was not held before its reply")
        answer = await pending
    finally:
        release.touch(exist_ok=False)
        if not pending.done():
            pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
    return answer


async def journey(wire, fixture, oracle_dir, decoy_dir, framework, side):
    require(side == "candidate" and framework == "wpf", "this diagnostic runs only the installed native WPF receiver")
    recorder = Recorder(framework, side)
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
    foreign = await decoy_observation(decoy_dir)
    require(foreign["pid"] != own.pid and foreign["handle"] != own.owner, "the same-title decoy is not a separate owner")
    decoy = DialogOracle(decoy_dir, "decoy", foreign["pid"], foreign["handle"])
    decoy.birth = foreign["processStartTicks"]
    await decoy.command(wire, "open-file-dialog", "open", "decoy:live")
    decoy_owner = DecoyOracle(decoy_dir)
    try:
        for case, kind, command in (
            ("open", "open", "open-file-dialog"), ("save", "save", "save-file-dialog"),
            ("veto", "open", "veto-open-file-dialog"), ("lost", "open", "hold-open-file-dialog"),
        ):
            opened = await own.command(wire, command, "open", case + ":before")
            path = str(oracle_dir / "file-dialog-data" / FILES[kind][0])
            require(opened["expectedPath"] == path and opened["fileOkCount"] == 0, "wrong or touched receiver")
            args = {"path": path} if kind == "open" else {"path": path, "accept_button": "Save"}
            before = await decoy.command(wire, "sample-file-dialog", "open", case + ":decoy-before")
            owner_before = await decoy_owner.bracket()
            witness_log(decoy_dir, case + ":owner-before", owner_before[1], next_request=wire.next_id)
            answer = await held_open(wire, own, path, opened) if case == "lost" else await call(wire, TOOL, args)
            closed = await own.command(wire, "sample-file-dialog", "closed", case + ":after",
                                       retain_receiver_error=True)
            after = await decoy.command(wire, "sample-file-dialog", ("open", "closed"), case + ":decoy-after",
                                        retain_receiver_error=True)
            owner_after = await decoy_owner.bracket()
            witness_log(decoy_dir, case + ":owner-after", owner_after[1], next_request=wire.next_id)
            require_fresh_pair(owner_before, owner_after, bound)
            unchanged_dialog(before, after)
            if case != "lost":
                require(not answer.error, "normal Invoke did not return an input acknowledgment")
            if case == "lost":
                require_unknown(answer)
                require_accepted(kind, path, opened, closed)
            elif case == "veto":
                require_acknowledged(kind, path, answer.body)
                require_veto_effect(path, opened, closed, before, after)
            else:
                require_acknowledged(kind, path, answer.body)
                require_accepted(kind, path, opened, closed)
                if kind == "save":
                    require(Path(path).read_bytes() == FILES[kind][2].encode(), "the requested Save file lacks its actual marker")
            key = f"tool:{TOOL}" if case == "open" else f"{TOOL}/{case}"
            recorder.record(key, case, {"inputStatus": answer.body["input_status"],
                            "applicationOutcome": answer.body["application_outcome"],
                            "receiverAccepted": case != "veto", "fileOkCount": closed["fileOkCount"],
                            "marker": closed[FILES[kind][1]]}, [answer])
        await refusal_controls(wire, own, decoy)
    finally:
        await decoy.command(wire, "close-file-dialog", "closed", "decoy:cleanup")
    return recorder


async def refusal_controls(wire, own, decoy):
    await own.command(wire, "open-file-dialog", "open", "refusals:opened")
    before = await own.command(wire, "sample-file-dialog", "open", "refusals:before")
    for name, args in (
        ("invalid-path", {"path": str(own.directory / "*.txt")}),
        ("wrong-button", {"path": before["expectedPath"], "accept_button": "Save"}),
    ):
        refused = await call(wire, TOOL, args)
        after = await own.command(wire, "sample-file-dialog", "open", name + ":after")
        require_refused(refused)
        unchanged_dialog(before, after)
    await own.command(wire, "close-file-dialog", "closed", "closed:before")
    foreign = await decoy.command(wire, "sample-file-dialog", "open", "foreign:before")
    refused = await call(wire, TOOL, {"path": before["expectedPath"]})
    after = await decoy.command(wire, "sample-file-dialog", "open", "foreign:after")
    require_refused(refused)
    unchanged_dialog(foreign, after)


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
    before, after = witnesses[first], witnesses[last]
    require(before["nextRequest"] == request_id and after["nextRequest"] == request_id + (not both_before),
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
            return "two native marker effects; two retained frozen wrong-path failures; three native refusals"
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
    parser.add_argument("--originals", required=True, type=Path, help="directory containing each original as ARTIFACT_ID.zip")
    parser.add_argument("--replay-only", action="store_true")
    options = parser.parse_args()
    evidence = {key: replay_original(key, options.originals / (key + ".zip")) for key in ORIGINALS}
    print(json.dumps(evidence, indent=2))
    if not options.replay_only:
        run("NCD-034", (TOOL,), journey, profiles=("primary",), reference_frameworks=(),
            scope="owned-file-dialog", decoy_environment=PROFILE)


if __name__ == "__main__":
    main()
