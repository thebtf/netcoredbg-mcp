"""Replay the completed NCD-036 core and install its exact candidate for the remaining routes."""

import json
import shutil
import subprocess
from zipfile import ZipFile

from . import native_installed_pair as pair
from .installed_reference_consumer import require

SOURCE = "4a5d73526c1a633c198bf6509973a4610f67f7cf"
RUN = 48206071455
ATTEMPT = 1
JOB = 147970189671
ORIGINAL = "core-original.zip"
REPO = "thebtf/netcoredbg-mcp"
PACKAGE = "netcoredbg-mcp-native-windows-x64.zip"
ORIGINAL_INPUTS = {
    "core": (16237632945, 316674, "dd1aed2bbaeaf920469a4161ef874fbed47f6e53467573bd9f5fb49658819531"),
    "package": (16237757817, 149297041, "36b45caa2839021fd1c2680871325ec8956d0402ba4ae1386f418c05007e7d14"),
}
HARNESS_PATHS = {
    ".github/workflows/native-replacement.yml",
    "tests/native_raster_continuation.py",
    "tests/native_raster_qualification.py",
    "tests/native_raster_receipt.py",
    "tests/test_native_raster_receipt.py",
}


def verify_harness(checkout, head):
    if head != SOURCE:
        require(subprocess.run(["git", "merge-base", "--is-ancestor", SOURCE, head], cwd=checkout).returncode == 0,
                "the original native product is not an ancestor of this test harness")
    changed = subprocess.check_output(["git", "diff", "--no-renames", "--name-only", SOURCE, head],
                                      cwd=checkout, text=True, encoding="utf-8").splitlines()
    require(set(changed) <= HARNESS_PATHS, "continuation changed an input of the original installed product")


def original_artifact(path, role):
    _, length, digest = ORIGINAL_INPUTS[role]
    require(path.is_file() and path.stat().st_size == length and pair.sha256(path) == digest,
            f"retained {role} upload differs from the exact original GitHub artifact")
    return path


def fetch_original(path, role):
    artifact, _, _ = ORIGINAL_INPUTS[role]
    with path.open("xb") as output:
        subprocess.run(["gh", "api", "--hostname", "github.com", f"repos/{REPO}/actions/artifacts/{artifact}/zip"],
                       stdout=output, check=True, timeout=180)
    return original_artifact(path, role)


def original_stamp(archive):
    stamp = json.loads(archive.read("evidence/identity.json"))
    prepared = json.loads(archive.read("work/prepared.json"))
    job = dict(card="NCD-036", platform="windows-x64", sourceSha=SOURCE, runId=RUN, attempt=ATTEMPT, jobId=JOB)
    require(prepared["job"] == job and stamp == {
        **job, **{f"{key}Sha256": prepared["sha256"][key] for key in ("package", "host", "bridge", "wheel")},
    }, "original package preparation and core observations have different identities")
    return stamp


def transfer_original_package(source, core, output):
    with ZipFile(original_artifact(core, "core")) as observations:
        stamp = original_stamp(observations)
    with ZipFile(original_artifact(source, "package")) as upload:
        require(upload.namelist() == [PACKAGE] and upload.getinfo(PACKAGE).file_size <= ORIGINAL_INPUTS["package"][1],
                "unexpected original package upload layout")
        with upload.open(PACKAGE) as raw, output.open("xb") as package:
            shutil.copyfileobj(raw, package)
    require(pair.sha256(output) == stamp["packageSha256"], "candidate differs from the package that ran the core")
    return stamp


def original_source():
    return {"sourceSha": SOURCE, "runId": RUN, "attempt": ATTEMPT, "jobId": JOB,
            "artifacts": {role: {"id": id, "sha256": digest} for role, (id, _, digest) in ORIGINAL_INPUTS.items()}}
