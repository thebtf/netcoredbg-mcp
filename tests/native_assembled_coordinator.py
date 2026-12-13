"""Join only authenticated Actions uploads from the current five-platform dispatch."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from . import native_assembled_candidate as candidate
from . import native_assembled_contract as contract
from . import native_assembled_profiles as profiles
from .native_install_runner import require


JOBS = {
    "debugger": "Installed debugger",
    "smoke": "Installed smoke",
    "ui": "Installed UI",
    "posix": "Installed behavior",
    "install": "Installed client",
    "linux": "Installed Linux guest",
    "guest": "Installed Windows guest",
    "macos": "Installed macOS guest",
}


GUEST_ROLE = {
    "windows-x64": "guest",
    "linux-x64": "linux",
    "linux-arm64": "linux",
    "macos-x64": "macos",
    "macos-arm64": "macos",
}


def selected_families(platform):
    return set(contract.FAMILIES[platform]) | {"install", GUEST_ROLE[platform]}


def observation_name(origin, family):
    role = "behavior" if family == "posix" else family
    return f"profiles-{role}-{origin.artifact.removeprefix('package-')}"


def authenticate(origin, family, job, artifact, log, path):
    name = observation_name(origin, family)
    run = artifact["workflow_run"]
    digest = artifact["digest"].removeprefix("sha256:")
    require(job["name"] == f"{JOBS[family]} / {origin.platform}" and job["status"] == "completed"
            and job["conclusion"] == "success" and job["run_attempt"] == origin.attempt == 1
            and job["run_id"] == run["id"] == origin.run and job["head_sha"] == run["head_sha"] == origin.source,
            f"foreign or incomplete {family} observation")
    require(artifact["name"] == name and artifact["expired"] is False and profiles.positive(artifact["id"])
            and artifact["digest"] == f"sha256:{digest}" and profiles.hex_digest(digest)
            and 0 < artifact["size_in_bytes"] <= profiles.ARCHIVE_LIMIT, f"invalid {family} upload")
    finalized = re.findall(r"^(?:\d{4}-\d\d-\d\dT\S+\s+)?Artifact " + re.escape(name)
                           + r" successfully finalized\. Artifact ID (\d+)\r?$", log, re.MULTILINE)
    require(finalized == [str(artifact["id"])], f"{family} upload not attributable to the selected observer")
    return profiles.FamilyUpload(family, path, artifact["id"], name, digest, job)


def fetch(origin, family, folder):
    job = candidate.hosted_job(origin, f"{JOBS[family]} / {origin.platform}")
    name = observation_name(origin, family)
    reply = json.loads(subprocess.check_output(candidate.api(f"runs/{origin.run}/artifacts?name={name}")))
    require(reply["total_count"] == len(reply["artifacts"]) == 1, f"ambiguous or missing {name}")
    artifact = reply["artifacts"][0]
    with candidate.binary_response(f"jobs/{job['id']}/logs") as source:
        log = source.read().decode("utf-8-sig", errors="replace")
    upload = authenticate(origin, family, job, artifact, log, folder / f"{family}.zip")
    with candidate.binary_response(f"artifacts/{upload.artifact_id}/zip") as source, upload.archive.open("xb") as out:
        shutil.copyfileobj(source, out)
    require(upload.archive.stat().st_size == artifact["size_in_bytes"], "incomplete artifact transfer")
    return upload


def bound_receipt(*, root, upload):
    path = root / 'ncd-051-host-inputs' if upload.family == 'guest' else root
    receipt = json.loads((path / 'candidate.json').read_bytes())
    require(profiles.positive(receipt['jobId']) and receipt['jobId'] == upload.job['id'],
            'recorded observer did not upload this original')
    return receipt


def unpack_original(upload, folder):
    root = folder / upload.family
    with profiles.verified_archive(upload) as archive:
        require(sum(row.file_size for row in archive.entries.values()) <= 4 * profiles.ARCHIVE_LIMIT,
                "unbounded observer archive")
        root.mkdir()
        for name, entry in archive.entries.items():
            output = root / name
            output.parent.mkdir(parents=True, exist_ok=True)
            with archive.zip.open(entry) as source, output.open("xb") as sink:
                shutil.copyfileobj(source, sink)
    bound_receipt(root=root, upload=upload)
    return root


def source_records(registration, uploads):
    require(set(uploads) == selected_families(registration["platform"]), "missing or unexpected observer")
    jobs = {registration["producerJobId"]}
    artifacts = {registration["packageArtifactId"]}
    sources = {}
    for family, upload in uploads.items():
        job = upload.job["id"]
        require(family == upload.family and job not in jobs and upload.artifact_id not in artifacts,
                "one job or original was reused for different claims")
        jobs.add(job)
        artifacts.add(upload.artifact_id)
        sources[family] = dict(jobId=job, artifactId=upload.artifact_id, artifact=upload.artifact_name,
                               archiveSha256=upload.archive_sha256)
    return sources


def collect(origin, root, observer):
    from . import native_assembled_guests as guests
    from . import native_assembled_setup as setup

    product = candidate.download_registered(root, origin)
    registration = {key: product[key] for key in profiles.REGISTRATION}
    profiles.check_registration(registration)
    uploads = {family: fetch(origin, family, root) for family in sorted(selected_families(origin.platform))}
    sources = source_records(registration, uploads)
    install = setup.verify(registration, unpack_original(uploads["install"], root))
    families = [uploads[family] for family in sorted(contract.FAMILIES[origin.platform])]
    windows_ui = None
    if origin.platform != 'windows-x64':
        # A Windows-only effect is admissible only from this run's independent Windows observer.
        windows = candidate.Origin('windows-x64', origin.source, origin.run, origin.attempt)
        relay = root / 'windows-ui'
        relay.mkdir()
        installed = candidate.download_registered(relay, windows)
        windows_ui = ({key: installed[key] for key in profiles.REGISTRATION}, fetch(windows, 'ui', relay))
    documents = asyncio.run(contract.require_current_profiles(
        registration, families, current=origin.stamp(), windows_ui=windows_ui))
    guest_role = GUEST_ROLE[origin.platform]
    clean = guests.verify(registration, unpack_original(uploads[guest_role], root))
    require(install and clean, "missing observed installation or guest effects")
    candidate.verify_install(product)
    rows = [
        dict(id="AC-047-1", status="PRODUCT_WORKS", observed="Paired every frozen profile on the installed package and verified client configuration and recovery.",
             request=origin.stamp(), reference={"wheel": profiles.WHEEL_SHA, "profiles": "profiles.json"},
             actual={"setup": install, "uploads": sources}),
        dict(id="AC-047-2", status="PRODUCT_WORKS", observed="The registered product completed the clean guest session and retired its owned processes.",
             request=origin.stamp(), reference={"package": origin.artifact},
             actual={"guest": clean, "upload": sources[guest_role]}),
    ]
    trace = "traces/assembled.json"
    documents[trace] = {**registration, "records": rows}
    evidence = root / "evidence"
    (evidence / "traces").mkdir(parents=True)
    for name, data in documents.items():
        require(profiles.safe_name(name) and (name == "profiles.json" or name.startswith("traces/")),
                "unexpected normalized document")
        payload = profiles.json_bytes(data)
        require(len(payload) <= profiles.MEMBER_LIMIT, f"oversized normalized document {name}")
        (evidence / name).write_bytes(payload)
    receipt = platform_receipt(origin, registration, observer["id"], trace, rows)
    (root / "pending.json").write_bytes(profiles.json_bytes(receipt))


def platform_receipt(origin, registration, job_id, trace, rows):
    # NCD-047 owns the two assembly cases. The full contract is graded from profiles.json.
    return {
        **registration,
        "jobId": job_id,
        "artifact": origin.artifact.removeprefix("package-"),
        "coverage": {"tools": [], "prompts": [], "resources": []},
        "cases": [{"source": trace, **{k: row[k] for k in ("id", "observed", "status")}} for row in rows],
        "ownedCleanup": True,
    }


def main():
    env = os.environ
    candidate.require_assembly_dispatch(env)
    platform = env["INSTALL_PLATFORM"]
    origin = candidate.Origin(platform, env["GITHUB_SHA"], int(env["GITHUB_RUN_ID"]), int(env["GITHUB_RUN_ATTEMPT"]))
    require(env["GITHUB_JOB"] == "candidate-verify" and platform in profiles.PLATFORMS, "unreserved verifier")
    job = candidate.hosted_job(origin, f"NCD-047 / {platform}")
    require(job["status"] == "in_progress", "platform coordinator is not running")
    root = Path(env["RUNNER_TEMP"]) / f"accept-{origin.run}-{origin.attempt}"
    if sys.argv[1:] == ["collect"]:
        root.mkdir()
        collect(origin, root, job)
    elif sys.argv[1:] == ["emit"]:
        receipt = json.loads((root / "pending.json").read_bytes())
        profiles.check_header(receipt, {**origin.stamp(), "jobId": job["id"]}, "coordinator")
        digest = env["EVIDENCE_DIGEST"].removeprefix("sha256:")
        require(profiles.hex_digest(digest), "missing uploaded evidence digest")
        print("NATIVE_REPLACEMENT_EVIDENCE " + json.dumps({**receipt, "archiveSha256": digest}, separators=(",", ":")))
    else:
        raise ValueError("expected collect or emit")


if __name__ == "__main__":
    main()
