"""Run code navigation, build diagnostics and EnC on the one NCD-007 pair."""

import asyncio
from pathlib import Path

from . import native_installed_pair as pair
from . import native_source_qualification as source
from .native_debugger_qualification_pair import CARD, PreparedDebuggerPair
from .native_replacement_verify import load, require


def replay(output: Path, expected: dict) -> dict:
    require(expected["card"] == CARD, "Expected the NCD-007 source and EnC inputs")
    require(
        load(output / "inputs.json") == expected, "Source or EnC capture used a different install"
    )
    require(
        load(output / "enc" / "summary.json")["card"] == CARD,
        "EnC capture belongs to a different qualification",
    )
    peers = {side: source.success_rows(output, expected, side) for side in source.SIDES}
    profiles = {}
    for anchor, (actual, reference) in source.profile_pairs(peers):
        tool = anchor.removeprefix("tool:").partition("/")[0]
        if "calls" in actual:
            request = {"calls": [call["request"] for call in actual["calls"]]}
            observed = "Paired installed requests and independent source or fixture observations"
        else:
            request = {"setupCommand": actual["platformQualification"]["argv"]}
            observed = "The installed Linux host explicitly refused EnC setup without a live target"
        profiles.setdefault(tool, []).append(
            {
                "id": anchor,
                "status": "PRODUCT_WORKS",
                "observed": observed,
                "request": request,
                "reference": reference,
                "actual": actual,
            }
        )
    return {
        "profiles": profiles,
        "witness": {
            side: {"queries": queries, "diagnostics": diagnostics, "enc": enc}
            for side, (queries, diagnostics, enc) in peers.items()
        },
    }


def capture(prepared: PreparedDebuggerPair) -> dict:
    sdk = pair.dotnet_host()
    require(sdk is not None, "Source qualification needs the hosted .NET SDK")
    output = prepared.evidence / "source-edit"
    workspace = prepared.scratch / "source-edit"
    workspace.mkdir()
    expected = {
        **prepared.origin,
        "buildSdk": str(sdk),
        "host": str(prepared.candidate),
        "reference": str(prepared.reference.executable),
        "wheel": str(prepared.reference.wheel),
    }
    pair.save(output / "inputs.json", expected)
    asyncio.run(source.capture_phases(workspace, expected, output))
    return replay(output, expected)
