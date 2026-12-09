"""Rebuild output acceptance from installed MCP exchanges and hosted controlled cases."""

from __future__ import annotations

import json
import os
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path, PurePosixPath, PureWindowsPath

from .installed_python_reference import DIGEST
from .native_inspection_wire_replay import bind_calls
from .native_install_runner import admit, archive_member, sha256
from .native_output_parity import (
    AFTER,
    BEFORE,
    data,
    require_bound_status,
    require_full_clear,
    require_limited_search,
    require_retired_checkpoint,
)
from .native_replacement_verify import frozen, load, require, save

CARD = "NCD-042"
SIDES = ("candidate", "reference")
PROFILES = {
    "get_output": ("filtered-clear", "filtered-readback", "whole-clear", "empty-after-clear"),
    "get_output_tail": ("tail-50", "tail-0", "tail--2", "tail--1000"),
    "search_output": ("unicode-search", "invalid-expression"),
    "output_checkpoint": ("mark-middle",),
    "output_assert_since": (
        "before-forbidden",
        "after-required",
        "after-forbidden",
        "assertion-cap",
        "retired-range-empty-assertion",
        "stale-after-clear",
    ),
}
CONTROL_CASES = {
    "AC-042-1": (
        "LegacyCompat_OutputEvidence_SearchUsesCaseInsensitivePatternCategoryAndContext",
        "LegacyCompat_OutputReadsAreShared_OnlyOwnerCanConsumeWholeBuffer",
    ),
    "AC-042-2": (
        "LegacyCompat_OutputEvidence_PreStartCheckpointAssertionsAndStopReset",
        "LegacyCompat_OutputEvidence_AnchorsBothSidesOfOneCheckpoint",
        "LegacyCompat_OutputEvidence_ClearedOrTrimmedRangeCannotPass",
        "LegacyRuntimeSmoke_OutputSinceUsesOwnedCheckpointAndPreservesAssertionResults",
    ),
}


def controls(path: Path) -> dict[str, list[str]]:
    tree = ET.parse(path)
    results = [
        (row.get("testName", ""), row.get("outcome"))
        for row in tree.iterfind(".//{*}UnitTestResult")
    ]
    require(
        bool(results) and all(state == "Passed" for _, state in results),
        "A scoped managed case did not pass",
    )
    observed = {}
    for key, names in CONTROL_CASES.items():

        def defined_name(method):
            owner = (
                "RegistryShutdownContractTests"
                if method.startswith("LegacyRuntimeSmoke_")
                else "ModernProtocolContractTests"
            )
            return f"NetCoreDbg.Mcp.Stateless.Tests.ModernMcp.{owner}.{method}"

        expected = set(map(defined_name, names))
        rows = [test for test, _ in results if test.partition("(")[0] in expected]
        require(
            {test.partition("(")[0] for test in rows} == expected,
            f"Missing managed evidence for {key}",
        )
        observed[key] = rows
    return observed


def arguments(call):
    return call.request["params"]["arguments"]


def replay_side(path, inputs, side, *, observer_root=None):
    observation = load(path / "observation.json")
    cleanup, fixture = (observation[k] for k in ("cleanup", "fixture"))
    require(
        observation["side"] == side
        and observation["failure"] is None
        and observation["exit"] == 0
        and observation["eof"] is True
        and observation["forced"] is False
        and cleanup["complete"] is True
        and cleanup["windowComplete"] is True
        and not cleanup["remaining"]
        and not cleanup["unidentifiedPids"],
        f"{side}: complete, natural peer shutdown was not observed",
    )
    host = inputs["host" if side == "candidate" else "reference"]
    require(observation["command"][0] == host, f"{side}: wrong installed peer")
    rows = cleanup["observed"]
    path_type = PureWindowsPath if inputs["platform"] == "windows-x64" else PurePosixPath
    images = [path_type(row["image"]) for row in rows if row["image"]]
    python = any(image.stem.lower().startswith(("python", "pypy")) for image in images)
    require(
        path_type(host) in images and not python if side == "candidate" else python,
        f"{side}: wrong observed installed runtime",
    )
    debugger = observation["adapter"]
    stock_root = path_type(inputs["host"]).parent.parent if observer_root is None else path_type(observer_root)
    expected_adapter = stock_root / side / "stock" / (
        "netcoredbg.exe" if inputs["platform"] == "windows-x64" else "netcoredbg"
    )
    require(
        path_type(debugger["path"]) == expected_adapter
        and debugger["sha256"] == inputs["stockSha256"]
        and [path for path in images if path.stem.lower() == "netcoredbg"] == [expected_adapter],
        f"{side}: observed adapter was not the verified stock copy",
    )
    nonce = fixture["nonce"]
    require(re.fullmatch(r"[0-9a-f]{32}", nonce), "Invalid fixture nonce")
    pid, ticks = (path / f"{nonce}.identity").read_text(encoding="utf-8-sig").split()
    require(
        int(pid) == fixture["pid"]
        and int(ticks) == fixture["fixtureTicks"]
        and abs(int(ticks) / 10_000_000 - fixture["birth"]) < 1
        and [(r["pid"], r["birth"]) for r in rows if r["target"]] == [(int(pid), fixture["birth"])]
        and fixture["liveBeforeStop"] == [int(pid), fixture["birth"]],
        "Fixture process identity differs from its independent file",
    )
    calls = bind_calls(load(path / "frames.json"), observation["calls"])
    names = (
        "start_debug",
        *(label for group in PROFILES.values() for label in group),
        "stop_debug",
    )
    named = {}
    for label in names:
        (named[label],) = [call for key, call in calls.items() if key.split(":", 1)[1] == label]
    launch = named["start_debug"]
    require(
        arguments(launch)["env"]["NCD042_OUTPUT_NONCE"] == nonce
        and data(launch.body)["success"] is True
        and data(named["stop_debug"].body)["success"] is True,
        "Launch or owned stop not independently linked",
    )
    for tool, labels in PROFILES.items():
        require(
            all(named[label].request["params"]["name"] == tool for label in labels),
            f"Wrong tool for {tool}",
        )
    stdout = [
        BEFORE,
        "NCD042 before barrier",
        BEFORE,
        *(f"NCD042 sample-{i:02} Σ" for i in range(1, 53)),
        "NCD042 after barrier",
    ]
    stderr = ["NCD042 before stderr", AFTER, "NCD042 final stderr"]
    for n, selection in ((50, stdout[-50:]), (0, stdout), (-2, stdout[2:]), (-1000, [])):
        call = named[f"tail-{n}"]
        require(
            arguments(call)
            == ({"category": "stdout"} if n == 50 else {"category": "stdout", "lines": n})
            and data(call.body)
            == {
                "total_lines": len(stdout),
                "returned_lines": len(selection),
                "output": "\n".join(selection),
            },
            "Wrong tail profile or result",
        )
    verify_observed_arguments(named)
    require_limited_search(data(named["unicode-search"].body), stdout)
    invalid = named["invalid-expression"].body
    require(
        "regex" in invalid.get("error", "").lower() and not invalid.get("data"),
        "Invalid expression passed",
    )
    for key in ("mark-middle", "before-forbidden", "after-required", "assertion-cap"):
        require_bound_status(named[key].body, "PASS")
    require_bound_status(named["after-forbidden"].body, "FAIL", BEFORE)
    require_bound_status(named["stale-after-clear"].body, "FAIL")
    require_retired_checkpoint(named["retired-range-empty-assertion"].body, side)
    for key in PROFILES["output_assert_since"]:
        require(
            arguments(named[key])["checkpoint"] == arguments(named["mark-middle"])["name"],
            "Assertion was not bound to the marked checkpoint",
        )
    before, after = (named[k] for k in ("before-forbidden", "after-forbidden"))
    require(
        arguments(before) == arguments(after)
        and before.received < named["tail-50"].sent < after.sent,
        "Negative control did not move the same marker across the observation boundary",
    )
    cap = named["assertion-cap"]
    require(
        arguments(cap)["max_matches"] == 1
        and [r["text"] for r in data(cap.body)["matches"]] == ["NCD042 sample-01 Σ"],
        "Wrong evidence cap or first matching line",
    )
    for key in ("filtered-clear", "filtered-readback"):
        require(
            data(named[key].body)["output"].splitlines() == stderr,
            "Filtered clear consumed diagnostic output",
        )
    require_full_clear(
        data(named["whole-clear"].body)["output"],
        data(named["empty-after-clear"].body)["output"],
        stdout,
        stderr,
    )
    require(
        named["whole-clear"].received
        < named["retired-range-empty-assertion"].sent
        < named["stale-after-clear"].sent,
        "Checkpoint requests did not follow whole-buffer clear",
    )
    return named, {
        "identityFile": f"{side}/{nonce}.identity",
        "fixture": fixture,
        "cleanup": cleanup,
    }


def verify_observed_arguments(named):
    expected = {
        "unicode-search": {"pattern": r"sample-\d+ σ$", "category": "stdout", "context_lines": 0},
        "invalid-expression": {"pattern": "["},
        "filtered-clear": {"category": "stderr", "clear": True},
        "filtered-readback": {"category": "stderr"},
        "whole-clear": {"category": None, "clear": True},
        "empty-after-clear": {"category": None},
        "mark-middle": {"name": "middle"},
        "before-forbidden": {"checkpoint": "middle", "forbidden": [BEFORE], "regex": False},
        "after-forbidden": {"checkpoint": "middle", "forbidden": [BEFORE], "regex": False},
        "after-required": {"checkpoint": "middle", "required": [re.escape(AFTER)]},
        "retired-range-empty-assertion": {"checkpoint": "middle"},
        "stale-after-clear": {"checkpoint": "middle", "required": [re.escape(AFTER)]},
        "assertion-cap": {
            "checkpoint": "middle",
            "required": ["NCD042 sample-"],
            "regex": False,
            "max_matches": 1,
        },
    }
    for label, params in expected.items():
        require(arguments(named[label]) == params, f"Wrong observed arguments for {label}")


def assemble(output, *, store, run, attempt, job):
    inputs = load(output / "inputs.json")
    identity = load(output / "identity.json")
    require(
        inputs["wheelSha256"] == DIGEST
        and all(identity.get(k) == v for k, v in inputs.items())
        and sha256(output / "Program.cs") == identity["sourceSha256"],
        "Wrong packaged inputs or fixture source",
    )
    header = {"card": CARD, **{k: inputs[k] for k in ("sourceSha", "platform", "packageSha256")}}
    peers = {side: replay_side(output / side, identity, side) for side in SIDES}
    exercised = controls(output / "managed" / "output.trx")

    def retain(relative, value):
        destination = output / relative
        if store:
            save(destination, value)
        else:
            require(
                load(destination) == value,
                f"Archived observation differs from raw evidence: {relative}",
            )

    def emit(key, labels, *, case=False):
        located = f"traces/{key.replace(':', '-').replace('/', '-')}.json"
        observed = f"{inputs['platform']}: " + ", ".join(labels)
        evidence = {}
        for side, (calls, witness) in peers.items():
            evidence[side] = {
                label: {"request": calls[label].request, "response": calls[label].response}
                for label in labels
            }
            if case:
                evidence[side]["ownedWitness"] = witness
        if case:
            evidence["candidate"]["controlledDap"] = {
                "path": "managed/output.trx",
                "cases": exercised[key],
            }
        record = {
            "id": key,
            "observed": observed,
            "request": {label: evidence["candidate"][label]["request"] for label in labels},
            "actual": evidence["candidate"],
            "reference": evidence["reference"],
        }
        retain(located, {**header, "records": [record]})
        return {"id": key, "observed": observed, "source": located, "status": "PRODUCT_WORKS"}

    if store:
        (output / "traces").mkdir()
    catalog = frozen("catalog")["catalog"]["tools"]
    profiles = []
    for tool, labels in PROFILES.items():
        profiles.append(emit(f"tool:{tool}", labels))
        for field in catalog[tool]["inputSchema"]["properties"]:
            selected = tuple(
                label
                for label in labels
                if all(field in arguments(calls[label]) for calls, _ in peers.values())
            )
            require(bool(selected), f"Missing installed input {tool}/{field}")
            profiles.append(emit(f"tool:{tool}/{field}", selected))
    retain("profiles.json", {**header, "rows": profiles})
    cases = [
        emit(
            "AC-042-1",
            (
                "start_debug",
                *PROFILES["get_output"],
                *PROFILES["get_output_tail"],
                "unicode-search",
                "after-required",
                "after-forbidden",
                "assertion-cap",
                "stop_debug",
            ),
            case=True,
        ),
        emit(
            "AC-042-2",
            (
                "mark-middle",
                "before-forbidden",
                "after-forbidden",
                "invalid-expression",
                "tail--1000",
                "empty-after-clear",
                "retired-range-empty-assertion",
                "stale-after-clear",
                "stop_debug",
            ),
            case=True,
        ),
    ]
    receipt = {
        **header,
        "coverage": {"tools": list(PROFILES), "prompts": [], "resources": []},
        "ownedCleanup": True,
        "runId": run,
        "attempt": attempt,
        "jobId": job,
        "hostSha256": inputs["hostSha256"],
        "artifact": f"{CARD}-{inputs['platform']}-{run}-{attempt}",
        "cases": cases,
    }
    retain("qualification.json", receipt)
    return receipt


def main():
    mode, platform, raw_job = sys.argv[1:]
    require(mode in ("capture", "receipt"), "Unknown receipt operation")
    output = admit(platform) / "evidence"
    inputs = load(output / "inputs.json")
    job = int(raw_job)
    require(
        job > 0
        and inputs["sourceSha"] == os.environ["GITHUB_SHA"]
        and inputs["platform"] == platform
        and all(
            sha256(Path(inputs[key])) == inputs[key + "Sha256"]
            for key in ("host", "package", "server", "wheel")
        )
        and archive_member(Path(inputs["package"]), "NetCoreDbg.Mcp.Stateless.dll")
        == inputs["serverSha256"],
        "Installed bytes do not match hosted evidence",
    )
    result = assemble(
        output,
        store=mode == "capture",
        run=int(os.environ["GITHUB_RUN_ID"]),
        attempt=int(os.environ["GITHUB_RUN_ATTEMPT"]),
        job=job,
    )
    if mode == "receipt":
        digest = os.environ["OUTPUT_ARCHIVE_DIGEST"]
        require(re.fullmatch(r"[0-9a-f]{64}", digest), "Missing exact archived evidence digest")
        print(
            "NATIVE_REPLACEMENT_EVIDENCE "
            + json.dumps({**result, "archiveSha256": digest}, separators=(",", ":"))
        )


if __name__ == "__main__":
    main()
