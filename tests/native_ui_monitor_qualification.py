"""Observe and replay the normal NCD-035 profile on the prepared NCD-006 pair."""

from __future__ import annotations

import asyncio
from functools import partial
from pathlib import Path

from .installed_python_reference import DIGEST, RELEASE
from .native_monitor_lifetime import Lifetime
from .native_monitor_receipt import CELLS, SIDES, TOOLS, Capture, replay_groups, verify_runtime
from .native_replacement_verify import load, require, save, sha256
from .native_snapshot_consumer import after_stop, journey
from .native_ui_qualification_pair import (
    BRIDGE,
    CARD,
    PLATFORM,
    PreparedPair,
    attachment_identity,
    staged_file,
)
from .native_window_discovery_runner import capture_side
from .native_window_read_pair import compare_pair, drained


async def _capture(
    prepared, output, stamp, fixture, debugger, runtime, reference, reference_bridge,
):
    profiles = {"primary": prepared.primary, "fallback": prepared.fallback}
    workspace = prepared.work / "monitors"
    workspace.mkdir()
    for cell in CELLS:
        profile = profiles[cell]
        entry = {"reference": reference, "candidate": profile.host}
        bridges = {
            "reference": reference_bridge if cell == "primary" else None,
            "candidate": profile.bridge,
        }
        observed = {}
        for side in SIDES:
            paths = (fixture, entry[side], bridges[side], debugger, runtime)
            lifetime = (Lifetime(side, paths, workspace / f"lifetime-{side}", output)
                        if cell == "primary" else None)
            try:
                observed[side] = await capture_side(
                    side, "wpf", paths, workspace / f"{cell}-{side}", output, {}, cell,
                    journey=partial(journey, fallback=cell == "fallback"), tools=TOOLS,
                    after_stop=after_stop, reopen=lifetime.reopen if lifetime is not None else None,
                )
            finally:
                if lifetime is not None:
                    save(output / f"lifetime-{side}.json", lifetime.trace)
            prefix = "fallback-" if cell == "fallback" else ""
            cleanup = output / f"{prefix}wpf-{side}-processes.json"
            require(drained(load(cleanup)), f"{cell}/{side}: monitor cleanup unconfirmed")
        save(output / f"{cell}-comparison.json",
             compare_pair(observed["reference"], observed["candidate"], TOOLS))
    save(output / "summary.json", {**stamp, "errors": {}, "comparedProfiles": list(CELLS)})


def capture_prepared_monitor(prepared: PreparedPair, debugger: Path, output: Path) -> dict:
    """Return replayed tool groups with receiver locators relative to output.

    Both routes use the staged WPF ProviderAttachFixture and its prepared .NET 8
    runtime. The normal profile needs no configured prior bridge.
    """
    stamp = {key: prepared.boundary[key] for key in (
        "card", "platform", "sourceSha", "runnerImage", "runId", "attempt", "jobId",
    )}
    require((stamp["card"], stamp["platform"]) == (CARD, PLATFORM), "wrong monitor qualification")
    scratch = prepared.scratch
    output = output.resolve()
    require(
        output != scratch and output.is_relative_to(scratch),
        "monitor evidence outside run scratch",
    )

    def checked(path, digest, label):
        path = staged_file(Path(path), scratch, label)
        require(sha256(path) == digest, f"prepared {label} changed")
        return path

    members = prepared.identity["members"]
    require(prepared.primary.bridge is not None and prepared.primary.parked is None
            and prepared.fallback.bridge is None and prepared.fallback.parked is not None,
            "wrong prepared monitor profiles")
    for profile in (prepared.primary, prepared.fallback):
        installed = attachment_identity(profile.root, members, parked_bridge=profile.parked)
        bridge_path = str(profile.bridge) if profile.bridge is not None else None
        require(installed["host"] == str(profile.host) and installed["bridge"] == bridge_path,
                f"prepared {profile.name} monitor entry changed")
    wheel = prepared.wheel
    require(wheel["sha256"] == DIGEST, "wrong published monitor wheel")
    checked(wheel["path"], DIGEST, "released wheel")
    reference = checked(wheel["entry"], wheel["entrySha256"], "released entry")
    bridge = prepared.reference_bridge
    require(bridge["sha256"] != members[BRIDGE], "monitor reference bridge is the candidate bridge")
    reference_bridge = checked(bridge["path"], bridge["sha256"], "released bridge")
    runtime_record = prepared.record["fixtureRuntime"]
    runtime = checked(prepared.fixture_runtime, runtime_record["sha256"], "fixture runtime")
    receiver = prepared.fixtures["wpf"]
    fixture = checked(receiver["dll"], receiver["dllSha256"], "WPF fixture")
    apphost = checked(receiver["exe"], receiver["exeSha256"], "WPF fixture apphost")
    require(fixture.name == "ProviderAttachFixture.dll" and apphost == fixture.with_suffix(".exe"),
            "wrong prepared monitor fixture")
    debugger = staged_file(debugger, scratch, "stock debugger")
    stamp.update(
        scope="qualification", journey="monitor-snapshots",
        packageSha256=prepared.identity["packageSha256"],
        packageMembers=members, referenceCommit=RELEASE, referenceWheelSha256=DIGEST,
        referenceEntry=str(reference), referenceEntrySha256=wheel["entrySha256"],
        referenceBridge=str(reference_bridge), referenceBridgeSha256=bridge["sha256"],
        fixture=receiver, fixtureRuntime=runtime_record,
        stockDebugger=str(debugger), stockDebuggerSha256=sha256(debugger),
    )
    output.mkdir(parents=True)
    save(output / "identity.json", stamp)
    asyncio.run(_capture(
        prepared, output, stamp, fixture, debugger, runtime, reference, reference_bridge,
    ))
    capture = Capture(output, stamp, expected_card=CARD)
    groups = replay_groups(capture)
    verify_runtime(capture)
    return groups
