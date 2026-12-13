"""Collect and replay the console MCP observations on the NCD-007 installed pair."""

import asyncio
from pathlib import Path

from . import native_debugger_qualification_foreign as foreign
from . import native_installed_pair as pair
from . import native_protocol_content as content
from . import native_protocol_content_runner as runner
from . import native_protocol_qualification as protocol
from . import native_protocol_qualification_prompts as prompts
from .native_debugger_qualification_pair import CARD, PreparedDebuggerPair
from .native_replacement_verify import require

RENDER_ORIGINALS = ("raw/reference.json", "raw/candidate.json")


def originals(evidence: Path, origin: dict) -> protocol.Originals:
    require(
        origin.get("card") == CARD and origin.get("scope") == "qualification",
        "Expected the NCD-007 qualification origin",
    )
    return protocol.Originals(evidence, origin)


def replay_foreign(reference, candidate):
    def recheck(record):
        return asyncio.run(foreign.replay(record["wires"]["clients"], record["report"]["journey"]))

    calls = candidate["report"]["journey"]["calls"]["b"]
    requests = {
        label: calls[label]["request"]
        for label in ("foreign-scopes", "foreign-output", "foreign-delta")
    }
    return requests, recheck(reference), recheck(candidate)


def replay(archive: protocol.Originals) -> dict:
    protocol_report = protocol.replay_console(archive)
    require(
        not protocol_report["gaps"],
        f"Incomplete original console replay: {protocol_report['gaps']}",
    )
    left, right = (archive.read(name) for name in RENDER_ORIGINALS)
    _, profiles = protocol.profile_catalog()
    entries = {side: archive.origin[f"{side}Entry"] for side in runner.SIDES}
    renders, released_unresolved = protocol.renders(left, right, entries, profiles)
    catalog = content.catalog_of(right["capture"])
    runtime_prompts = {}
    for key, observer in prompts.console_prompt_observers().items():
        result = archive.replay(*observer)
        if "promptUses" in result["actual"]:
            result["actual"]["promptUses"] = protocol.bind_prompt_uses(
                archive, key, renders[key]["candidate"], result, catalog
            )
        runtime_prompts[key] = result
    protocol.require_stale_uses(runtime_prompts["prompt:debug-mistakes"]["actual"]["promptUses"])
    mux_members, _ = protocol.console_observers()["mux-receivers"]
    stock_ownership = archive.paired_protocol(mux_members, replay_foreign)
    return {
        "protocol": protocol_report["observations"],
        "stockOwnership": stock_ownership,
        "renders": renders,
        "runtimePrompts": runtime_prompts,
        "releasedUnresolved": released_unresolved,
        "renderOriginals": {name: archive.members[name] for name in RENDER_ORIGINALS},
    }


def capture(prepared: PreparedDebuggerPair, checkout: Path, *, mux_input: Path | None = None) -> dict:
    archive = originals(prepared.evidence, prepared.origin)
    work = prepared.scratch
    output = prepared.evidence
    diagnostics = output / "protocol-diagnostics"
    (diagnostics / "raw").mkdir(parents=True)
    sides = {
        "reference": (prepared.reference.executable, [], work / "run/reference"),
        "candidate": (prepared.candidate, ["--legacy-compat"], work / "run/candidate"),
    }

    def keep(name, observation):
        protocol.retain_original(output, name, prepared.origin, observation)

    runner.capture_console_observers(
        prepared.origin["platform"],
        sides,
        prepared.adapter,
        checkout,
        work,
        diagnostics,
        keep,
        owner_observer=foreign.observe,
        mux_input=mux_input,
    )
    prompts.capture_console_prompts(
        checkout,
        work,
        prepared.candidate,
        prepared.reference.executable,
        prepared.adapter,
        diagnostics,
        keep,
    )
    report = replay(archive)
    pair.save(output / "protocol-replay.json", report)
    return report
