"""Install one native candidate and one released reference for the NCD-007 phases."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from . import native_installed_pair as pair
from .installed_python_reference import (
    DIGEST,
    RELEASE,
    fetch_wheel,
    install_reference,
    release_dependencies,
)
from .installed_reference_consumer import require
from .native_protocol_qualification import ReleasedWheel

from .native_debugger_platforms import ADDITIONAL, ASSEMBLED, STANDALONE, admit_assembled, replay_platform

CARD = "NCD-007"
JOB = "debugger-qualification"
LABEL = "007-qual"
PLATFORMS = STANDALONE


@dataclass(frozen=True)
class PreparedDebuggerPair:
    scratch: Path
    evidence: Path
    package: Path
    candidate: Path
    reference: ReleasedWheel
    adapter: Path
    origin: dict
    stock_archive: Path


def admit(platform: str, checkout: Path) -> dict:
    env = os.environ
    expected = {
        "GITHUB_ACTIONS": "true",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_JOB": JOB,
        "NCD007_CARD": CARD,
        "NCD007_SCOPE": "qualification",
        "NCD007_MODE": "qualification",
        "NCD007_INSTALL_PLATFORM": "all",
        "NCD007_PLATFORM": platform,
    }
    require(
        platform in PLATFORMS and all(env.get(key) == value for key, value in expected.items()),
        "Expected the formal hosted NCD-007 platform job",
    )
    keys = ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "NCD007_JOB_ID")
    raw_ids = tuple(env.get(key, "") for key in keys)
    require(
        all(value.isascii() and value.isdigit() and not value.startswith("0") for value in raw_ids),
        "Expected exact positive run, attempt and job IDs",
    )
    run, attempt, job = map(int, raw_ids)
    stamp = pair.admission(
        CARD,
        platform,
        checkout,
        env.get("GITHUB_SHA", ""),
        run_id=run,
        attempt=attempt,
        owned_children=0,
    )
    return {**stamp, "jobId": job}


def candidate_identity(package: Path, executable: Path, platform: str) -> dict:
    host = pair.HOSTS[platform]
    require(
        executable.name == host and executable.is_file() and executable.resolve() == executable,
        "Expected an unlinked installed candidate apphost",
    )
    host_digest = pair.sha256(executable)
    require(
        host_digest == pair.packaged_host_sha(package, host),
        "The installed apphost differs from the candidate ZIP",
    )
    return {
        "hostSha256": host_digest,
        "packageSha256": pair.sha256(package),
        "packageMembers": pair.qualification_package_members(package, executable.parent, platform),
    }


def prepare(platform: str, checkout: Path) -> PreparedDebuggerPair:
    stamp = admit(platform, checkout)
    run, attempt = stamp["runId"], stamp["attempt"]
    scratch = pair.owned_scratch(LABEL, platform, run, attempt)
    evidence = pair.owned_evidence(LABEL, platform, run, attempt)
    require(not evidence.exists(), "The qualification evidence location already exists")
    scratch.mkdir()
    evidence.mkdir()
    package = pair.build(platform, checkout, scratch)
    candidate = pair.unpack(
        package,
        scratch / "install",
        pair.HOSTS[platform],
        require_linux_helpers=platform == "linux-x64",
    )
    stamp = {**stamp, **candidate_identity(package, candidate, platform)}
    return install_reference_pair(scratch, evidence, package, candidate, stamp)


def prepare_installed(inputs, scratch, evidence, checkout):
    from .native_assembled_candidate import Origin, require_consumer, verify_install

    from .native_install_runner import PLATFORMS as HOSTS, REPO

    platform = inputs["platform"]
    require(platform in ASSEMBLED and checkout.resolve() == REPO,
            "Expected the registered debugger consumer checkout")
    reserved = admit_assembled(platform)
    os_label, arch, _, _ = HOSTS[platform]
    run, attempt = (int(os.environ[name]) for name in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"))
    image = f"{os.environ['ImageOS']}:{os.environ['ImageVersion']}"
    require(run > 0 and attempt > 0 and inputs["runnerImage"] == image, "Wrong debugger consumer identity")
    current = {"card": "NCD-047", "platform": platform, "sourceSha": os.environ["GITHUB_SHA"],
               "runId": run, "attempt": attempt, "runnerImage": image, "runnerOs": os_label,
               "runnerArch": arch, "ownedChildren": 0}
    mode = os.environ["CANDIDATE_MODE"]
    require_consumer(inputs, {**inputs, **current}, mode)
    if mode == "qualification":
        from .native_assembled_profiles import check_registration, positive, same_keys

        expected = Origin(platform, current["sourceSha"], run, attempt).stamp()
        check_registration(inputs)
        require(same_keys(inputs["observer"], expected, expected) and positive(inputs["jobId"])
                and inputs["jobId"] != inputs["producerJobId"]
                and Path(inputs["package"]) == reserved / expected["packageFile"],
                "Wrong assembled debugger producer or observer")
    candidate = Path(inputs["host"])
    require(scratch == reserved and scratch.resolve(strict=True) == scratch
            and candidate.parent == scratch / "installed" and evidence == scratch / "evidence"
            and Path(inputs["package"]).parent == scratch and not evidence.exists(),
            "Expected a fresh debugger reservation")
    verify_install(inputs)
    evidence.mkdir()
    if platform in ADDITIONAL:
        from .native_posix_provision_choice import HOSTS as STOCK_HOSTS, inspect_image

        raw = evidence / "host-image"
        raw.mkdir()
        image = inspect_image(candidate, {}, raw, {})
        require(image["executable"] and image["architecture"] == STOCK_HOSTS[platform][3]
                and image["sha256"] == inputs["hostSha256"], "Wrong native architecture or bytes for the installed apphost")
        pair.save(raw / "image.json", image)
    # The family readers retain their own schema; the outer job owns the assembly verdict.
    stamp = {**current, "card": CARD, "jobId": inputs["jobId"], "assembly": inputs,
             "hostSha256": inputs["hostSha256"], "packageSha256": inputs["packageSha256"],
             "packageMembers": inputs["packageMembers"]}
    return install_reference_pair(scratch, evidence, Path(inputs["package"]), candidate, stamp)


def install_reference_pair(scratch, evidence, package, candidate, stamp):
    platform = stamp["platform"]
    wheel = fetch_wheel(scratch)
    _, executable = install_reference(scratch / "reference", wheel, release_dependencies(scratch))
    reference = ReleasedWheel(wheel, executable)
    reference.verify()
    stock = {}
    if platform in ADDITIONAL:
        from .native_posix_provision_choice import stock_adapter

        adapter = stock_adapter(platform, scratch, evidence, stock)
        asset = stock["asset"]
        archive = scratch / f"{asset['tag']}-{asset['name']}"
        pair.save(evidence / "stock.json", stock)
    else:
        adapter = pair.stock_adapter(platform, scratch)
        archive = scratch / pair.STOCK[platform][0]
    origin = {
        **stamp,
        "scope": "qualification",
        "candidateEntry": str(candidate),
        "referenceEntry": str(executable),
        "referenceEntrySha256": reference.entry_digest(),
        "referenceCommit": RELEASE,
        "wheelSha256": DIGEST,
        "referenceFiles": reference.package_files(platform),
        "stockAdapter": {"path": str(adapter), "sha256": pair.sha256(adapter)},
    }
    if stock:
        origin["stockAsset"] = stock["asset"]
    replay_platform(origin)
    pair.save(evidence / "origin.json", origin)
    return PreparedDebuggerPair(scratch, evidence, package, candidate, reference, adapter, origin, archive)
