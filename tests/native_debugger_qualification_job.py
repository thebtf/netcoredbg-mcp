"""Run and index the formal NCD-007 installed Windows or Linux qualification."""

import argparse
import json
import os
from pathlib import Path

from . import native_debugger_qualification_evidence as evidence
from . import native_installed_pair as pair
from .native_debugger_qualification_pair import LABEL, PLATFORMS, admit, prepare
from .native_qualification_evidence import link_upload
from .native_replacement_verify import load, require

RECEIPT = "qualification.json"
CONTROLLED_ORIGINALS = (
    "controlled-restart/identity.json",
    "controlled-restart/result.json",
    "controlled-restart/wires.json",
    "controlled-restart/controlled-dap.jsonl",
    "controlled-restart/timeline.json",
)


def controlled_originals(output: Path) -> dict:
    originals = {}
    for name in CONTROLLED_ORIGINALS:
        path = output / name
        require(path.is_file() and path.resolve() == path, f"Missing or linked original: {name}")
        require(path.stat().st_size > 0, f"Empty controlled original: {name}")
        originals[name] = pair.sha256(path)
    return originals


def protocol_profiles(protocol):
    rows = []
    for anchor, sides in protocol["renders"].items():
        semantic = (
            protocol["protocol"].get(anchor)
            if anchor.startswith("resource:")
            else protocol["runtimePrompts"].get(anchor)
        )
        if anchor.startswith("resource:"):
            require(semantic is not None, f"Missing active resource replay for {anchor}")
        request = {
            side: [sample["request"] for sample in exchanges.values()]
            for side, exchanges in sides.items()
        }
        observations = {
            side: {"renders": exchanges, "originals": protocol["renderOriginals"]}
            for side, exchanges in sides.items()
        }
        if semantic is not None:
            observations["reference"]["runtime"] = semantic["reference"]
            observations["candidate"]["runtime"] = semantic["actual"]
        rows.append(
            {
                "id": anchor,
                "status": "PRODUCT_WORKS",
                "observed": "Paired installed MCP result and applicable runtime observations",
                "request": request,
                "reference": observations["reference"],
                "actual": observations["candidate"],
            }
        )
    return rows


def build_groups(tool_phases, protocol, race, originals):
    groups = {}
    for phase in tool_phases:
        for tool, rows in phase.items():
            require(tool not in groups, f"Two observers claimed the same tool: {tool}")
            require(
                all(
                    row["id"] == f"tool:{tool}" or row["id"].startswith(f"tool:{tool}/")
                    for row in rows
                ),
                f"An observer claimed a profile outside {tool}",
            )
            groups[tool] = [{"status": "PRODUCT_WORKS", **row} for row in rows]
    tools = sorted(groups)
    groups["mcp"] = protocol_profiles(protocol)
    negotiation = protocol["protocol"]["negotiation"]
    stock = protocol["stockOwnership"]
    groups["acceptance"] = [
        {
            "id": evidence.CASES[0],
            "status": "PRODUCT_WORKS",
            "observed": "The exact installed peers completed the debugger and MCP contract",
            "request": {"tools": tools, "negotiation": negotiation["request"]},
            "reference": {"negotiation": negotiation["reference"], "profiles": "profiles.json"},
            "actual": {
                "negotiation": negotiation["actual"],
                "profiles": "profiles.json",
                "sourceEffects": "source-edit/enc/summary.json",
            },
        },
        {
            "id": evidence.CASES[1],
            "status": "PRODUCT_WORKS",
            "observed": (
                "A’s evaluation reached DAP once. B stayed responsive and both generations retired."
            ),
            "request": {
                "stock": stock["request"],
                "heldEvaluation": race["evaluation"]["requestId"],
                "restart": race["restart"]["requestId"],
                "stop": race["stop"]["requestId"],
                "stateSubscription": race["subscriptionId"],
            },
            "reference": {
                "stock": stock["reference"],
                "originals": stock["originals"],
                "ownershipComparison": "lifecycle/scopes",
            },
            "actual": {
                "stock": stock["actual"],
                "originals": stock["originals"],
                "evaluation": race["evaluation"]["kind"],
                "stop": race["stop"]["kind"],
                "sequences": race["sequences"],
                "controlledOriginals": originals,
            },
        },
    ]
    return groups


def capture(platform: str, checkout: Path) -> None:
    prepared = prepare(platform, checkout)
    groups = capture_groups(prepared, checkout)
    result = evidence.receipt(prepared.evidence, prepared.origin, groups, owned_cleanup=True)
    pair.save(prepared.scratch / RECEIPT, result)


def capture_groups(prepared, checkout: Path) -> dict:
    from . import native_debugger_qualification_inspection as inspection
    from . import native_debugger_qualification_instrumentation as instrumentation
    from . import native_debugger_qualification_lifecycle as lifecycle
    from . import native_debugger_qualification_output as output
    from . import native_debugger_qualification_protocol as protocol
    from . import native_debugger_qualification_race as controlled
    from . import native_debugger_qualification_source as source
    from . import native_protocol_mux as mux
    from . import native_protocol_mux_active as mux_active
    from . import native_value_qualification as values

    platform = prepared.origin["platform"]
    from .native_debugger_platforms import ADDITIONAL

    mux_input = None
    if platform in ADDITIONAL:
        directory = prepared.scratch / "mux-input"
        reserved = directory / mux.download(platform)[0]
        mux_input, mux_record = mux.stage(platform, directory, pre_staged=reserved if reserved.exists() else None)
        pair.save(prepared.evidence / "mux-input.json", mux_record)
    lifecycle_result = lifecycle.capture(prepared, checkout)
    protocol_result = protocol.capture(prepared, checkout, mux_input=mux_input)
    mux_engine = mux_input or prepared.scratch / mux_active.JOURNEY / "mux-bin" / mux.download(platform)[0]
    race_result = controlled.capture(prepared, lifecycle_result, mux_engine)
    phases = (
        lifecycle_result.observations,
        inspection.capture(
            prepared, checkout, controlled_adapter=lifecycle_result.controlled_adapter,
            controlled_adapter_digest=lifecycle_result.controlled_adapter_digest,
        ),
        instrumentation.capture(prepared, checkout),
        values.capture(prepared, checkout, controlled_adapter=lifecycle_result.controlled_adapter),
        source.capture(prepared),
        output.capture(prepared, checkout),
    )
    groups = build_groups(
        (phase["profiles"] for phase in phases), protocol_result, race_result,
        controlled_originals(prepared.evidence),
    )
    return groups


def run_installed(inputs, root, checkout):
    from .native_assembled_candidate import verify_install
    from .native_debugger_qualification_pair import prepare_installed

    prepared = prepare_installed(inputs, root, root / "evidence", checkout)
    if os.environ.get("CANDIDATE_SCOPE") == "candidate-exception":
        from . import native_protocol_qualification_prompts as prompts

        require(os.environ["CANDIDATE_MODE"] == "diagnostic" and inputs["platform"] == "macos-arm64",
                "The exception-only observation is diagnostic")
        output = prepared.evidence
        (output / "raw").mkdir()
        originals = {}

        def retain(name, original):
            path = output / name
            path.parent.mkdir(exist_ok=True)
            pair.save(path, original)
            originals[name] = original

        prompts.capture_console_prompts(checkout, root, prepared.candidate, prepared.reference.executable,
                                        prepared.adapter, output, retain, journeys=(prompts.EXCEPTION,))
        left, right = (originals[prompts.member(side, prompts.EXCEPTION)] for side in ("reference", "candidate"))
        _, reference, actual = prompts.replay_console_prompt(left, right, journey=prompts.EXCEPTION,
                                                             profile="debug-exception")
        prompts.exception.require_pair({"reference": reference, "candidate": actual})
        verify_install(inputs)
        pair.save(output / "exception-inputs.json", inputs)
        return
    if os.environ.get("CANDIDATE_SCOPE") == "candidate-lifecycle":
        from . import native_debugger_qualification_lifecycle as lifecycle

        require(os.environ["CANDIDATE_MODE"] == "diagnostic", "Partial lifecycle evidence is diagnostic only")
        lifecycle.capture(prepared, checkout)
        verify_install(inputs)
        pair.save(prepared.evidence / "lifecycle-inputs.json", inputs)
        return
    groups = capture_groups(prepared, checkout)
    verify_install(inputs)
    header = {**inputs["observer"], "packageSha256": inputs["packageSha256"], "jobId": inputs["jobId"]}
    cases = evidence.write_index(prepared.evidence, header, groups,
                                 profiles=evidence.required_profiles(), cases=evidence.CASES)
    evidence._structured_budget(prepared.evidence)
    pair.save(prepared.evidence / "candidate.json", {**inputs, "cases": cases, "ownedCleanup": True})


def emit(platform: str, checkout: Path) -> None:
    stamp = admit(platform, checkout)
    scratch = pair.owned_scratch(LABEL, platform, stamp["runId"], stamp["attempt"])
    pending = load(scratch / RECEIPT)
    require(
        all(
            pending.get(key) == stamp[key]
            for key in ("card", "sourceSha", "platform", "runId", "attempt", "jobId")
        ),
        "The qualification receipt belongs to a different job",
    )
    result = link_upload(
        pending,
        os.environ.get("NCD007_EVIDENCE_DIGEST", "").removeprefix("sha256:"),
        os.environ.get("NCD007_PACKAGE_DIGEST", "").removeprefix("sha256:"),
    )
    print("NATIVE_REPLACEMENT_EVIDENCE " + json.dumps(result, separators=(",", ":")))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("platform", choices=PLATFORMS)
    parser.add_argument("--receipt", action="store_true")
    args = parser.parse_args()
    checkout = Path(__file__).resolve().parents[1]
    (emit if args.receipt else capture)(args.platform, checkout)


if __name__ == "__main__":
    main()
