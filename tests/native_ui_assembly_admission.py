"""Bind an assembly UI caller to the current hosted dispatch and received package."""

import json
import os
import re
import sys
from pathlib import Path

SCOPE = "candidate-assembled"
TITLE = "Native replacement / NCD-047"
REPOSITORY = "thebtf/netcoredbg-mcp"
REF = "refs/heads/task/NCD-047"


def require_assembly(env):
    sha = env.get("GITHUB_SHA", "")
    dispatch = {
        "GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_JOB": "parity",
        "GITHUB_REPOSITORY": REPOSITORY, "GITHUB_REF": REF,
        "GITHUB_WORKFLOW_REF": f"{REPOSITORY}/.github/workflows/native-replacement.yml@{REF}",
        "GITHUB_WORKFLOW_SHA": sha, "GITHUB_RUN_ATTEMPT": "1",
        "RUNNER_OS": "Windows", "RUNNER_ARCH": "X64", "RUNNER_ENVIRONMENT": "github-hosted",
        "CANDIDATE_SCOPE": SCOPE, "CANDIDATE_MODE": "qualification", "CANDIDATE_UI_BATCH": "all",
        "PARITY_RUN_TITLE": TITLE, "PARITY_CARD": "NCD-006", "PARITY_MODE": "qualification",
        "PARITY_DISPATCH_MODE": "qualification", "PARITY_INSTALL_PLATFORM": "windows-x64",
        "PARITY_READ_PROFILE": "both",
    }
    run, job = (env.get(key, "") for key in ("GITHUB_RUN_ID", "PARITY_JOB_ID"))
    if (sys.platform != "win32" or any(env.get(key) != value for key, value in dispatch.items())
            or env.get("CANDIDATE_RUN") or not re.fullmatch(r"[a-f0-9]{40}", sha)
            or not all(re.fullmatch(r"[1-9][0-9]*", value) for value in (run, job))
            or env.get("ImageOS") not in ("win25", "win25-vs2026") or not env.get("ImageVersion")):
        raise ValueError("not the first hosted assembled Windows UI qualification")
    event_path = Path(env.get("GITHUB_EVENT_PATH", ""))
    if not event_path.is_absolute() or not event_path.is_file():
        raise ValueError("missing hosted assembly dispatch payload")
    event = json.loads(event_path.read_bytes())
    inputs = event.get("inputs") if isinstance(event, dict) else None
    if not isinstance(inputs, dict) or any(inputs.get(key) != value for key, value in {
        "card": "NCD-047", "scope": SCOPE, "mode": "qualification", "install_platform": "all",
        "read_profile": "both", "ui_batch": "all",
    }.items()) or inputs.get("candidate_run", "") != "":
        raise ValueError("dispatch payload does not authorize full Windows UI qualification")

    runner_temp = Path(env.get("RUNNER_TEMP", ""))
    scratch = runner_temp.resolve() / f"native-replacement-{run}-1"
    owned = Path(env.get("PARITY_SCRATCH", ""))
    package = scratch / "candidate.zip"
    receipt = scratch / "received.json"
    if (not runner_temp.is_absolute() or not owned.is_absolute() or owned.resolve() != scratch
            or scratch.resolve() != scratch or not receipt.is_file() or receipt.is_symlink()
            or not package.is_file() or package.is_symlink()
            or Path(env.get("PARITY_PACKAGE", "")) != package):
        raise ValueError("missing candidate package or receipt in the exact runner scratch")
    stamp = dict(
        card="NCD-047", platform="windows-x64", sourceSha=sha, runId=int(run), attempt=1,
        packageArtifact=f"package-NCD-047-windows-x64-{run}-1", packageFile="candidate.zip",
    )
    data = json.loads(receipt.read_bytes())
    image = f'{env["ImageOS"]}:{env["ImageVersion"]}'
    if (not isinstance(data, dict) or data.get("observer") != stamp or data.get("jobId") != int(job)
            or any(data.get(key) != value for key, value in stamp.items())
            or type(data.get("producerJobId")) is not int or data["producerJobId"] <= 0
            or data["producerJobId"] == int(job)
            or type(data.get("packageArtifactId")) is not int or data["packageArtifactId"] <= 0
            or data.get("runnerImage") != image or data.get("package") != str(package)):
        raise ValueError("received candidate package is not registered to this Windows UI job")


if __name__ == "__main__":
    try:
        require_assembly(os.environ)
    except (OSError, ValueError) as error:
        sys.exit(str(error))
    print("ADMITTED")
