"""Run code navigation, build diagnostics and EnC on the one NCD-007 pair."""

import asyncio
from pathlib import Path

from . import native_debugger_qualification_linux_enc as linux_enc
from . import native_installed_pair as pair
from . import native_source_qualification as source
from .native_debugger_platforms import replay_platform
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
    posix = replay_platform(expected) != "windows-x64"
    stock_refusal = linux_enc.replay(output, expected) if posix else None
    peers = {side: source.success_rows(output, expected, side, posix_stock=posix) for side in source.SIDES}
    if stock_refusal is not None:
        peers = {
            side: (queries, diagnostics, stock_refusal[side])
            for side, (queries, diagnostics, _) in peers.items()
        }
    profiles = {}
    for anchor, (actual, reference) in source.profile_pairs(peers):
        tool = anchor.removeprefix("tool:").partition("/")[0]
        request = {"calls": [call["request"] for call in actual["calls"]]}
        observed = "Paired installed requests and independent source or fixture observations"
        if stock_refusal is not None and tool == "apply_code_change":
            observed = (
                "Both installed peers refused MCP live edit with the stock adapter "
                "and left the stopped fixture unchanged"
            )
            for side, profile in (("candidate", actual), ("reference", reference)):
                profile.update(
                    {
                        key: stock_refusal[side][key]
                        for key in ("frames", "observation", "journal", "source")
                    }
                )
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


async def _capture_phases(workspace, expected, output, adapter):
    await source.capture_phases(workspace, expected, output)
    if replay_platform(expected) != "windows-x64":
        await linux_enc.capture(workspace / "enc", output / "enc", expected, adapter)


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
    asyncio.run(_capture_phases(workspace, expected, output, prepared.adapter))
    return replay(output, expected)
