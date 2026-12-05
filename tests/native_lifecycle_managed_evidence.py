"""Bind the original managed retry result files to their actual hosted job."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from . import native_installed_pair as pair

STAMP = "identity.json"
KEYS = ("sourceSha", "platform", "runId", "attempt", "jobId")


def file_names(platform: str) -> tuple[str, ...]:
    pair.require(platform in pair.RUNNERS, f"Unexpected managed lifecycle platform: {platform}")
    return ("attach.trx", "cleanup.trx") if platform == "windows-x64" else ("attach.trx",)


def payload(directory: Path, identity: dict) -> dict:
    digests = {}
    for name in file_names(identity["platform"]):
        path = directory / name
        pair.require(path.is_file() and path.stat().st_size > 0, f"Missing managed result: {name}")
        digests[name] = pair.sha256(path)
    return {**{key: identity[key] for key in KEYS}, "files": digests}


def verify(directory: Path, identity: dict) -> None:
    actual = json.loads((directory / STAMP).read_bytes())
    pair.require(actual == payload(directory, identity),
                 "Managed retry results do not match the current job and original TRX bytes")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("platform", choices=tuple(pair.RUNNERS))
    parser.add_argument("job_id", type=int)
    args = parser.parse_args()
    sha = os.environ["GITHUB_SHA"]
    run, attempt = (int(os.environ[key]) for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"))
    identity = pair.admission("NCD-037", args.platform, Path(__file__).resolve().parent.parent,
                              sha, run_id=run, attempt=attempt, owned_children=0)
    pair.require(os.environ.get("GITHUB_JOB") == "lifecycle" and args.job_id > 0,
                 "The managed evidence belongs to the active lifecycle job only")
    directory = pair.runner_temp() / "ncd-037-managed"
    pair.save(directory / STAMP, payload(directory, {**identity, "jobId": args.job_id}))


if __name__ == "__main__":
    main()
