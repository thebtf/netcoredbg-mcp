"""Reuse the console lifecycle scenarios on the single NCD-007 installed pair."""

from dataclasses import dataclass
from pathlib import Path

from . import native_installed_pair as pair
from . import native_lifecycle_driver as lifecycle
from .installed_python_reference import RELEASE, WHEEL
from .native_debugger_platforms import replay_platform
from .native_debugger_qualification_pair import CARD, PreparedDebuggerPair
from .native_install_runner import PLATFORMS as HOSTS
from .native_lifecycle_acceptance_launch import prove_launch
from .native_lifecycle_acceptance_ownership import replay_ownership
from .native_lifecycle_port_custody import verify_port_custody
from .native_lifecycle_qualification import profile_records
from .native_replacement_verify import load, require


@dataclass(frozen=True)
class InstalledLifecycle:
    observations: dict
    program: Path
    controlled_adapter: Path
    controlled_adapter_digest: str


def _archive_profiles(output: Path, platform: str) -> dict:
    profiles = profile_records(output, platform, include_stealth=False)
    for rows in profiles.values():
        for row in rows:
            for side in ("reference", "actual"):
                for cell in row[side].values():
                    cell["wire"] = (Path(output.name) / cell["wire"]).as_posix()
    return profiles


def replay(output: Path, identity: dict) -> dict:
    require(identity["card"] == CARD, "Expected the NCD-007 installed lifecycle origin")
    summary = load(output / "summary.json")
    require(
        summary["identity"] == identity and summary["complete"] is True,
        "Incomplete lifecycle capture on this install",
    )
    launch = prove_launch(output, identity)
    ownership = replay_ownership(output, identity)
    gaps = [*launch["gaps"], *ownership["gaps"]]
    require(not gaps, f"Incomplete installed lifecycle replay: {gaps}")
    ports = verify_port_custody(output, identity)
    ownership["request"]["portCustodyScopes"] = list(ports["candidate"])
    ownership["actual"]["portCustody"] = ports["candidate"]
    ownership["reference"]["portCustody"] = ports["reference"]
    return {
        "launch": launch,
        "ownership": ownership,
        "profiles": _archive_profiles(output, identity["platform"]),
    }


def capture(prepared: PreparedDebuggerPair, checkout: Path) -> InstalledLifecycle:
    output = prepared.evidence / "lifecycle"
    output.mkdir()
    work = prepared.scratch / "lifecycle"
    program, sources = lifecycle.build_fixture(checkout, work / "fixture")
    platform = replay_platform(prepared.origin)
    stamp = {
        **prepared.origin,
        "ownedChildren": len(lifecycle.compound_scopes(platform)) * len(lifecycle.SIDES),
    }
    hashes = {
        "journey": lifecycle.COMPOUND,
        "package": prepared.package.name,
        "hostName": prepared.candidate.name,
        "rid": HOSTS[platform][2],
        "wheelName": WHEEL,
        "releaseCommit": RELEASE,
        "fixtureSources": sources,
        "fixtureAssembly": lifecycle.ASSEMBLY,
        "fixtureAssemblySha256": pair.sha256(program),
        "fixtureTarget": lifecycle.DOTNET_TARGET,
    }
    entries = {"candidate": prepared.candidate, "reference": prepared.reference.executable}
    summary = lifecycle.run_compound(
        entries,
        program,
        checkout,
        work,
        output,
        stamp,
        hashes,
        staged_stock=(prepared.adapter, prepared.stock_archive),
        console_only=True,
    )
    pair.save(output / "summary.json", summary)
    identity = summary["identity"]
    observations = replay(output, identity)
    controlled = work / "controlled-adapter" / identity["controlledAdapter"]
    digest = identity["controlledAdapterSha256"]
    require(pair.sha256(controlled) == digest, "Controlled adapter changed after capture")
    return InstalledLifecycle(observations, program, controlled, digest)
