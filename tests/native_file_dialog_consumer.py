"""Observe installed Open and Save behavior on owned file dialogs."""

import argparse
import asyncio
import json
import os
from functools import partial
from pathlib import Path

from .native_replacement_verify import require
from .native_window_discovery_consumer import (
    DecoyOracle, Oracle, Recorder, call, decoy_observation, publish_fixture_command, require_fresh_pair, wait_for_phase, witness_log,
)
from .native_window_read_pair import run

TOOL = "ui_file_dialog"
TITLE = "Discovery File Dialog"
PREFILLED = "not-the-requested-file.txt"
PROFILE = {"NATIVE_DISCOVERY_FILE_DIALOGS": "1"}
PENDING_CANCEL = {"NATIVE_DISCOVERY_CANCEL_PENDING_OPEN": "1"}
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


def require_accepted(kind, path, initial, final, reply):
    _, marker_key, marker = FILES[kind]
    require(initial.get("kind") == final.get("kind") == kind and initial.get("expectedPath") == path,
            "the dialog prepared a different file request")
    require(final.get("generation") == initial.get("generation") and final.get("openSeq") == initial.get("openSeq")
            and final.get("dialogHandle") == initial.get("dialogHandle"), "another dialog reported the result")
    require(final.get("phase") == "closed" and final.get("dialogDestroyed") is True and final.get("dialogResult") is True
            and final.get("outcome") == "accepted" and final.get("fileOkCount") == 1,
            "the original dialog did not acknowledge exactly one acceptance")
    require(final.get("acceptedPath") == path and final.get(marker_key) == marker, "the application did not consume the exact path")
    require(reply.get("completed") is True and reply.get("path") == path and
            isinstance(reply.get("editMethod"), str) and isinstance(reply.get("buttonMethod"), str),
            "the ordinary client did not receive the completed dialog result")


def require_candidate_methods(kind, reply, *, probe=False):
    edits = (NATIVE_EDIT,) if probe else ("set_value(id=1148)", "set_value(edit within id=1148)", NATIVE_EDIT)
    require(reply.get("editMethod") in edits, "native dialog did not use the bounded filename edit")
    require(reply.get("buttonMethod") in ("invoke(id=1)", f"invoke(name={kind.title()})"),
            "native dialog did not invoke the bound accept button")


def unchanged_dialog(before, after):
    fields = ("generation", "dialogHandle", "openSeq", "dialogVisible", "expectedPath", "editStateHash", "fileOkCount")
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


def closed_open_facts(answer, before, after):
    completed = answer.body.get("completed") is True
    require(completed or answer.error is not None, "Open reply neither refused nor claimed success")
    effects = {field: {"before": before[field], "after": after[field]} for field in before.keys() - {"seq"}
               if before[field] != after[field]}
    return {"originalAccepted": False, "reply": "claimed-success" if completed else "refused", "decoyChanges": effects}


async def closed_open(wire, own, decoy_dir, recorder):
    opened = await own.command(wire, "open-file-dialog", "open", "closed-open:original-live")
    original = await own.command(wire, "close-file-dialog", "closed", "closed-open:original-closed")
    require_unaccepted_close(opened, original)
    path = str(own.directory / "file-dialog-data" / FILES["open"][0])
    require(opened["expectedPath"] == path, "the original Open path is not the disposable input")

    foreign = await decoy_observation(decoy_dir)
    require(foreign["pid"] != own.pid and foreign["handle"] != own.owner, "the decoy is not a separate owner")
    decoy = DialogOracle(decoy_dir, "decoy", foreign["pid"], foreign["handle"])
    decoy.birth = foreign["processStartTicks"]
    await decoy.command(wire, "open-file-dialog", "open", "closed-open:decoy-live")
    before = await decoy.command(wire, "sample-file-dialog", "open", "closed-open:decoy-before")
    require(before["dialogHandle"] != original["dialogHandle"] and before["kind"] == "open"
            and before["fileOkCount"] == 0 and isinstance(before["editStateHash"], str)
            and len(before["editStateHash"]) == 64, "no untouched same-title decoy was established")
    owner = DecoyOracle(decoy_dir)
    _, owner_before = await owner.bracket()
    witness_log(decoy_dir, "closed-open:owner-before", owner_before, next_request=wire.next_id)
    answer = await call(wire, TOOL, {"path": path})
    after = await decoy.command(wire, "sample-file-dialog", ("open", "closed"), "closed-open:decoy-after",
                                retain_receiver_error=True)
    _, owner_after = await owner.bracket()
    witness_log(decoy_dir, "closed-open:owner-after", owner_after, next_request=wire.next_id)
    if after["phase"] == "open":
        await decoy.command(wire, "close-file-dialog", "closed", "closed-open:decoy-cleanup")

    for sample in (owner_before, owner_after):
        require((sample["pid"], sample["processStartTicks"], sample["handle"]) == (decoy.pid, decoy.birth, decoy.owner),
                "the owner observations did not belong to the decoy")
    require(all(after[field] == before[field] for field in ("dialogHandle", "generation", "openSeq", "kind")),
            "the decoy observation did not belong to the same Open dialog")
    facts = closed_open_facts(answer, before, after)
    facts["decoyOwnerChanges"] = {field: {"before": owner_before[field], "after": owner_after[field]}
                                 for field in ("events", "childEvents", "marker") if owner_before[field] != owner_after[field]}
    recorder.record(f"tool:{TOOL}", "Open after the original dialog closed", facts, [answer])


def compare_closed_open(reference, candidate, tools):
    key = f"tool:{TOOL}"
    require(tuple(tools) == (TOOL,) and set(reference.rows) == set(candidate.rows) == {key},
            "the closed Open comparison requires exactly one observation per side")
    left, right = reference.rows[key], candidate.rows[key]
    facts = right["facts"]
    require(len(left["raw"]) == len(right["raw"]) == 1 and facts["reply"] == "refused"
            and not facts["decoyChanges"] and not facts["decoyOwnerChanges"],
            "the candidate did not refuse Open once with the decoy untouched")
    return {key: {"reference": left["facts"], "candidate": facts,
                  "referenceCalls": left["raw"], "candidateCalls": right["raw"]}}


def pending_open_facts(answer, opened, closed, decoy_before, decoy_after):
    identity = ("pid", "processStartTicks", "ownerHandle", "dialogHandle", "generation", "openSeq", "title", "role")
    path = answer.arguments.get("path")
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
    completed = answer.body.get("completed") is True
    error = answer.error
    require(completed != (error is not None), "pending Open reply did not report an unambiguous outcome")
    reply = "claimed-success" if completed else "unconfirmed" if (
        isinstance(error, str) and "not confirmed" in error and "do not automatically retry" in error
    ) else "other-error"
    return {"originalAccepted": False, "reply": reply, "decoyUntouched": True}


def require_pending_open_uncertainty(facts):
    require(facts["reply"] != "claimed-success", "native Open claimed success after FileOk rejected the requested path")
    require(facts["reply"] == "unconfirmed", "native Open did not preserve uncertainty after dispatch")


async def pending_open(wire, own, bound, decoy_dir, recorder):
    foreign = await decoy_observation(decoy_dir)
    require(foreign["pid"] != own.pid and foreign["handle"] != own.owner, "the decoy is not a separate owner")
    decoy = DialogOracle(decoy_dir, "decoy", foreign["pid"], foreign["handle"])
    decoy.birth = foreign["processStartTicks"]
    await decoy.command(wire, "open-file-dialog", "open", "pending-open:decoy-live")
    opened = await own.command(wire, "open-file-dialog", "open", "pending-open:original-live")
    path = str(own.directory / "file-dialog-data" / FILES["open"][0])
    require(opened["expectedPath"] == path and opened.get("pendingCancel") == PENDING_ARMED,
            "the original did not arm cancellation for the disposable Open input")
    before = await decoy.command(wire, "sample-file-dialog", "open", "pending-open:decoy-before")
    owner = DecoyOracle(decoy_dir)
    owner_before = await owner.bracket()
    witness_log(decoy_dir, "pending-open:owner-before", owner_before[1], next_request=wire.next_id)
    answer = await call(wire, TOOL, {"path": path})
    closed = await own.command(wire, "sample-file-dialog", "closed", "pending-open:original-after",
                               retain_receiver_error=True)
    after = await decoy.command(wire, "sample-file-dialog", ("open", "closed"), "pending-open:decoy-after",
                                retain_receiver_error=True)
    owner_after = await owner.bracket()
    witness_log(decoy_dir, "pending-open:owner-after", owner_after[1], next_request=wire.next_id)
    if after["phase"] == "open":
        await decoy.command(wire, "close-file-dialog", "closed", "pending-open:decoy-cleanup")
    sampled = require_fresh_pair(owner_before, owner_after, bound)
    require((sampled["pid"], sampled["processStartTicks"], sampled["handle"]) == (decoy.pid, decoy.birth, decoy.owner),
            "the owner samples did not belong to the same-title decoy")
    facts = pending_open_facts(answer, opened, closed, before, after)
    recorder.record(f"tool:{TOOL}", "The original receiver closed after its FileOk handler vetoed Open", facts, [answer])


async def journey(wire, fixture, oracle_dir, decoy_dir, framework, side, *, probe=False, closed_open_only=False,
                  pending_open_only=False):
    recorder = Recorder(framework, side)
    environment = {**PROFILE, "NATIVE_DISCOVERY_ORACLE_DIR": str(oracle_dir)}
    if pending_open_only:
        require(side == "candidate", "pending Open requires the native installed candidate")
        environment.update(PENDING_CANCEL)
    launched = await call(wire, "start_debug", {"program": str(fixture), "cwd": str(fixture.parent),
        "env": environment, "pre_build": False, "stop_at_entry": False})
    require(not launched.error and launched.body.get("success") is True, f"{side} did not start the dialog receiver")
    bound = await wait_for_phase(Oracle(oracle_dir), "main", required=("main",))
    target = await call(wire, "get_debug_state")
    require(not target.error and target.body.get("debuggeePid") == bound["pid"], "installed peer reported a different target")
    tree = await call(wire, "ui_get_window_tree", {"max_depth": 0})
    require(not tree.error, "the main window could not be observed before showing a modal")
    own = DialogOracle(oracle_dir, "main", bound["pid"], bound["windows"]["main"]["hwnd"])

    if pending_open_only:
        own.birth = bound["started"]
        await pending_open(wire, own, bound, decoy_dir, recorder)
        return recorder

    if closed_open_only:
        own.birth = bound["started"]
        await closed_open(wire, own, decoy_dir, recorder)
        return recorder

    if probe:
        require(side == "candidate", "Save probe requires the native installed candidate")
        await refusal_controls(wire, own, decoy_dir, kind="save")

    for kind in (("save",) if probe else FILES):
        filename, _, _ = FILES[kind]
        opened = await own.command(wire, f"{kind}-file-dialog", "open", f"{kind}:before")
        path = str(oracle_dir / "file-dialog-data" / filename)
        if probe:
            opened = await own.command(wire, "sample-file-dialog", "open", "save:native-edit-before")
            native_before = opened.get("editStateHash")
            require(isinstance(native_before, str) and len(native_before) == 64, "Save probe has no native edit baseline")
            controls = await call(wire, "ui_get_window_tree", {"max_depth": 16, "max_children": 50})
            witness_log(oracle_dir, "save:provider-control-query", {"call": controls.pair(),
                        "ownerHandle": opened["ownerHandle"], "dialogHandle": opened["dialogHandle"]}, next_request=wire.next_id)
        args = {"path": path} if kind == "open" else {"path": path, "accept_button": "Save"}
        answer = await call(wire, TOOL, args)
        phase = "closed" if not answer.error else ("open", "closed")
        closed = await own.command(wire, "sample-file-dialog", phase, f"{kind}:after",
                                   retain_receiver_error=probe or side == "reference")
        require(not answer.error, f"{side} refused {kind}: {answer.error}")
        key = f"tool:{TOOL}" if probe or kind == "open" else f"{TOOL}/save"
        if side == "reference" and closed.get("outcome") == "rejected":
            require(closed.get("dialogResult") is True and closed.get("dialogDestroyed") is True and
                    closed.get("fileOkCount") == 1 and opened["generation"] == closed["generation"] and
                    opened["dialogHandle"] == closed["dialogHandle"] and closed.get("acceptedPath") is None and
                    closed.get("returnedPath") == str(oracle_dir / "file-dialog-data" / PREFILLED) and
                    closed.get("markerRead") is None and closed.get("markerWritten") is None and
                    answer.body.get("completed") is True and answer.body.get("path") == path,
                    "the frozen returned-path failure is not the independently confirmed prefilled-file case")
            recorder.record(key, f"Frozen {kind} accepted the wrong filename instead of the requested path",
                            {"kind": kind, "accepted": False, "retainedDifference": "prefilled-file"}, [answer])
            continue
        require_accepted(kind, path, opened, closed, answer.body)
        if side == "candidate":
            require_candidate_methods(kind, answer.body, probe=probe)
        recorder.record(key, f"The real dialog accepted the exact {kind} path",
                        {"kind": kind, "accepted": True, "observedMarker": closed[FILES[kind][1]]}, [answer])

    if side == "candidate" and not probe:
        await refusal_controls(wire, own, decoy_dir, kind="open")
    return recorder


async def refusal_controls(wire, own, decoy_dir, *, kind):
    action = f"{kind}-file-dialog"
    await own.command(wire, action, "open", "refusals:opened")
    before = await own.command(wire, "sample-file-dialog", "open", "refusals:before")
    for name, args in (
        ("invalid-path", {"path": str(own.directory / "*.txt")}),
        ("wrong-button", {"path": before["expectedPath"], "accept_button": "Open" if kind == "save" else "Save"}),
    ):
        refused = await call(wire, TOOL, args)
        after = await own.command(wire, "sample-file-dialog", "open", f"{name}:after")
        require(refused.error is not None, f"{name} was not refused")
        unchanged_dialog(before, after)
    closed = await own.command(wire, "close-file-dialog", "closed", "closed:before")
    require(closed.get("outcome") == "closed" and closed.get("acceptedPath") is None, "fixture did not close the original dialog")

    foreign = await decoy_observation(decoy_dir)
    require(foreign["pid"] != own.pid, "foreign dialog control needs a separate process")
    decoy = DialogOracle(decoy_dir, "decoy", foreign["pid"], foreign["handle"])
    await decoy.command(wire, action, "open", "foreign:opened")
    foreign_before = await decoy.command(wire, "sample-file-dialog", "open", "foreign:before")
    args = {"path": before["expectedPath"]}
    if kind == "save":
        args["accept_button"] = "Save"
    refused = await call(wire, TOOL, args)
    foreign_after = await decoy.command(wire, "sample-file-dialog", "open", "foreign:after")
    require(refused.error is not None, "closed owned dialog was replaced by a foreign recipient")
    unchanged_dialog(foreign_before, foreign_after)
    await decoy.command(wire, "close-file-dialog", "closed", "foreign:closed")


def compare_dialogs(reference, candidate, tools):
    require(tuple(tools) == (TOOL,), "unexpected dialog evidence contract")
    keys = (f"tool:{TOOL}", f"{TOOL}/save")
    require(set(reference.rows) == set(candidate.rows) == set(keys), "missing installed dialog observations")
    paired = {}
    for key in keys:
        left, right = reference.rows[key], candidate.rows[key]
        require(right["facts"]["accepted"] is True and left["facts"]["kind"] == right["facts"]["kind"],
                "native acceptance is missing or belongs to another dialog kind")
        require(left["facts"] == right["facts"] or left["facts"].get("retainedDifference") == "prefilled-file",
                "unexplained dialog acceptance difference")
        paired[key] = {"reference": left["facts"], "candidate": right["facts"],
                       "referenceCalls": left["raw"], "candidateCalls": right["raw"]}
    return paired


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--probe", action="store_true", help="probe the candidate native Save edit without a reference peer")
    mode.add_argument("--closed-open", action="store_true", help="compare one Open call after the owned dialog closes")
    mode.add_argument("--pending-open", action="store_true", help="reject Open in the original modal's FileOk handler")
    args = parser.parse_args()
    if args.pending_open and os.environ.get("PARITY_STATE_CASE") != "file-dialog-pending-open":
        parser.error("--pending-open requires the opt-in installed pending Open diagnostic")
    scope = "file-dialog-closed-open" if args.closed_open or args.pending_open else "file-dialog-probe" if args.probe else "file-dialogs"
    run("NCD-034", (TOOL,), partial(journey, probe=args.probe, closed_open_only=args.closed_open,
                                   pending_open_only=args.pending_open), profiles=("primary",),
        reference_frameworks=() if args.probe or args.pending_open else None,
        compare_observations=compare_closed_open if args.closed_open else compare_dialogs,
        scope=scope, decoy_environment=PROFILE)
    if args.pending_open:
        receipt = Path(os.environ["PARITY_SCRATCH"]) / "read-diagnostic" / "primary-candidate.json"
        facts = json.loads(receipt.read_text(encoding="utf-8"))[f"tool:{TOOL}"]["facts"]
        require_pending_open_uncertainty(facts)
