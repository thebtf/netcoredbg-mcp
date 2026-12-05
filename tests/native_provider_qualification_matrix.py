"""Qualify one installed NCD-030 package from its paired receiver traces."""

import json
import os
import re
import sys
from pathlib import Path

from .native_provider_argument_probe import replay_idle_contract
from .native_provider_coverage import definitions
from .native_provider_evidence import original_tool_pairs, replay_winforms10_replacement, review_capture
from .native_replacement_verify import identity, load, require, save
from .native_target_binding_consumer import require_runner

CARD = "NCD-030"
PLATFORM = "windows-x64"
FRAMEWORKS = ("wpf", "winforms", "avalonia")
PROFILES = ("primary", "fallback")
SIDES = ("reference", "candidate")
RETIRED = ["ui_read_text", "ui_get_selected_item"]


def label(cell, side):
    framework, profile = cell.split("/")
    return ("fallback-" if profile == "fallback" else "") + framework + "-" + side


def assembled_report(output, stamp):
    require(stamp.get("card") == CARD and stamp.get("platform") == PLATFORM
            and stamp.get("scope") == "qualification" and stamp.get("journey") == "assembled-provider-matrix"
            and stamp.get("requestedReferenceFrameworks") == list(FRAMEWORKS)
            and stamp.get("requestedProfiles") == list(PROFILES) and set(stamp.get("fixtureDigests", {})) == set(FRAMEWORKS)
            and re.fullmatch(r"[0-9a-f]{64}", stamp.get("winforms10FixtureSha256", "")),
            "not a complete provider qualification capture")
    report = review_capture(output, stamp["sourceSha"])
    idle = load(output / "idle-contract.json")
    require(set(idle) == set(SIDES), "missing initial installed protocol exchange")
    for side in SIDES:
        frames = load(output / f"wpf-{side}-wire.json")
        require(idle[side] == replay_idle_contract(frames, definitions(), side),
                f"{side}: idle contract differs from the original MCP replies")
    for cell, entry in report["cells"].items():
        require(not entry["differences"], f"{cell}: unresolved paired differences {entry['differences']}")
        for side, facts in entry["sides"].items():
            problem = facts.get("replayError") or facts.get("runnerError") or "incomplete or unclean receiver trace"
            require(facts["status"] == "REPLAYED" and facts["cleanup"] and facts["runnerError"] is None,
                    f"{cell}/{side}: {problem}")
            if cell.startswith("wpf/"):
                require(facts.get("retiredReads") == RETIRED, f"{cell}/{side}: missing retired target observation")
        require(set(entry["sides"]["candidate"].get("foreignInvokes", {})) == {"foreign", "wrong-root"},
                f"{cell}: missing independently replayed owned-scope refusals")
        keys = {"candidate-safety/foreign-invoke", "candidate-safety/wrong-root-invoke"}
        if not cell.startswith("wpf/"):
            keys.add("candidate-safety/stale-pin")
        if cell == "winforms/primary":
            keys.add("candidate-safety/hidden-root")
        if cell == "wpf/fallback":
            require(all(entry["sides"][side].get("fallbackIdless", {}).get("activations") == 1 for side in SIDES)
                    and entry["sides"]["candidate"].get("fallbackIdlessStale", {}).get("replacementActivations") == 0,
                    "missing independently replayed fallback named action or stale refusal")
            keys.add("candidate-safety/fallback-idless-stale")
        if cell == "wpf/primary":
            require(entry["sides"]["candidate"].get("heldInvoke", {}).get("activations") == 1,
                    "missing independently replayed held invoke effect")
            keys.update("candidate-safety/" + case for case in ("idless-invoke", "held-invoke", "tool:ui_toggle",
                       "tool:ui_expand", "tool:ui_collapse", "tool:ui_set_value", "tool:ui_select_items", "unreadable-selector"))
        require(set(load(output / f"{label(cell, 'candidate')}-provider-safety.json")) == keys,
                f"{cell}: incomplete provider safety observations")
    return report


def cell_locators(cells, anchors):
    require(set(cells) == {f"{framework}/{profile}" for framework in FRAMEWORKS for profile in PROFILES},
            "qualification does not cover all six provider cells")
    result = {}
    for cell, entry in cells.items():
        selected = {**entry["verifiedDifferenceLocators"], **entry["matchedLocators"]}
        require(set(selected) == anchors, f"{cell}: unproved provider anchors: {sorted(anchors - selected.keys())}")
        result[cell] = selected
    return result


def write_evidence(output, stamp, report, *, store=True):
    winforms10_root = output / "winforms10"
    expected_variant = {**stamp, "journey": "selection-removal", "requestedProfiles": ["primary"],
                        "requestedReferenceFrameworks": ["winforms"],
                        "fixtureDigests": {"winforms": stamp["winforms10FixtureSha256"]}}
    require(load(winforms10_root / "identity.json") == expected_variant, "WinForms ten run or product identity differs")
    winforms10 = replay_winforms10_replacement(winforms10_root)
    header = {key: stamp[key] for key in ("card", "platform", "sourceSha", "packageSha256", "hostSha256")}
    tools = definitions()
    anchors = {"tool:" + name + ("/" + field if field else "") for name, fields in tools.items() for field in ("", *fields)}
    profiles, observations = [], []
    traces = output / "traces"
    if store:
        traces.mkdir()

    def retain(path, obj):
        if store:
            save(output / path, obj)
        else:
            require(load(output / path) == obj, f"{path}: qualification index is not derived from the raw trace")

    locators = cell_locators(report["cells"], anchors)
    wires = {(cell, side): original_tool_pairs(load(output / f"{label(cell, side)}-wire.json"))
             for cell in locators for side in SIDES}
    for anchor in sorted(anchors):
        requests, reference_replies, candidate_replies = {}, {}, {}
        for cell, locations in locators.items():
            location = locations[anchor]
            released = wires[cell, "reference"][location["referenceRequestId"]]
            actual = wires[cell, "candidate"][location["candidateRequestId"]]
            require(released["request"]["params"] == actual["request"]["params"],
                    f"{cell}/{anchor}: different observed requests")
            requests[cell] = {"request": actual["request"], "stage": location["stage"], "basis": location["basis"]}
            reference_replies[cell] = released["response"]
            candidate_replies[cell] = actual["response"]
        observed = "Six cell-specific request and receiver observations"
        profiles.append({"id": anchor, "status": "PRODUCT_WORKS", "observed": observed, "source": "traces/options.json"})
        observations.append({"id": anchor, "observed": observed, "request": requests,
                             "reference": reference_replies, "actual": candidate_replies})
    retain("traces/options.json", {**header, "records": observations})
    retain("profiles.json", {**header, "rows": profiles})

    cells = report["cells"]
    safety = {cell: load(output / f"{label(cell, 'candidate')}-provider-safety.json") for cell in cells}
    retired = {side: {cell: load(output / f"{label(cell, side)}-retired-reads.json") for cell in cells if cell.startswith("wpf/")}
               for side in SIDES}
    cases_observed = []
    for number, observed, request, reference, actual in (
        (1, "Six installed provider cells reached the owned receivers; WinForms ten replaced existing rows",
         {"cells": list(cells), "replacement": [call["request"] for call in winforms10["candidate"]["calls"]],
          "firstMatchRequestIds": cells["wpf/primary"]["sides"]["candidate"]["providerBoundaries"]["provider-boundaries/first-match"]},
         {"replacement": winforms10["reference"], "cells": {cell: row["sides"]["reference"] for cell, row in cells.items()}},
         {"replacement": winforms10["candidate"], "cells": {cell: row["sides"]["candidate"] for cell, row in cells.items()}}),
        (2, "Owned boundary, held reply and retired-target checks reached the receivers without a retry or foreign effect",
         {"cells": list(cells), "safetyCases": {cell: sorted(rows) for cell, rows in safety.items()},
          "invalidModeRequestIds": cells["wpf/primary"]["sides"]["candidate"]["providerBoundaries"]["provider-boundaries/invalid-mode"]},
         {"retired": retired["reference"], "boundedDifferences": {cell: row["verifiedBoundaries"] for cell, row in cells.items()}},
         {"retired": retired["candidate"], "safety": safety,
          "winforms8Disposition": "Explicit refusal only when the stock .NET 8 ListBox must remove a previous row",
          "verifiedCorrections": {cell: row["verifiedCorrections"] for cell, row in cells.items()}}),
    ):
        case = f"AC-030-{number}"
        path = f"traces/case-{number}.json"
        retain(path, {**header, "records": [{"id": case, "observed": observed, "request": request, "reference": reference, "actual": actual}]})
        cases_observed.append({"id": case, "source": path, "observed": observed, "status": "PRODUCT_WORKS"})
    return {**header, "runId": stamp["runId"], "attempt": stamp["attempt"], "jobId": stamp["jobId"],
            "artifact": f"{CARD}-{PLATFORM}-{stamp['runId']}-{stamp['attempt']}", "ownedCleanup": True,
            "coverage": {"tools": sorted(tools), "prompts": [], "resources": []}, "cases": cases_observed}


def main():
    require(sys.argv[1:] == ["receipt"], "expected a provider qualification receipt request")
    env = os.environ
    sha = env["GITHUB_SHA"]
    require_runner(sha)
    run, attempt, job = (int(env[key]) for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "PARITY_JOB_ID"))
    root = Path(env["PARITY_SCRATCH"]).resolve(strict=True)
    require(env["GITHUB_JOB"] == "parity" and env["PARITY_CARD"] == CARD and env["PARITY_MODE"] == "qualification"
            and root == Path(env["RUNNER_TEMP"]).resolve(strict=True) / f"native-replacement-{run}-{attempt}",
            "wrong hosted qualification scope")
    package = Path(env["PARITY_PACKAGE"]).resolve(strict=True)
    require(package.is_relative_to(root), "native package outside runner scratch")
    output = root / "evidence"
    stamp = load(output / "identity.json")
    expected = identity(package, sha, env["PARITY_RUNNER_IMAGE"], run, attempt, job)
    require(all(stamp.get(key) == value for key, value in expected.items() if key != "card"), "wrong exact source or package")
    result = write_evidence(output, stamp, assembled_report(output, stamp), store=False)
    digest = env["PARITY_ARCHIVE_DIGEST"].removeprefix("sha256:")
    require(re.fullmatch(r"[a-f0-9]{64}", digest), "missing archived evidence digest")
    print("NATIVE_REPLACEMENT_EVIDENCE " + json.dumps({**result, "archiveSha256": digest}, separators=(",", ":")))


if __name__ == "__main__":
    main()
