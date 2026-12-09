"""Build one installed pair and qualify its original MCP observations on a hosted runner."""

import argparse
import os
import shutil
import subprocess

from . import native_installed_pair as pair
from . import native_protocol_content_runner as runner
from . import native_protocol_qualification as qualification
from . import native_protocol_qualification_prompts as prompts
from .installed_python_reference import TESTS, WHEEL
from .native_expression_family import consumer_family
from .native_replacement_verify import require

JOB = "mcp-qualification"
ROUTE = {
    "GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "workflow_dispatch",
    "GITHUB_REPOSITORY": "thebtf/netcoredbg-mcp", "GITHUB_JOB": JOB,
    "RUNNER_ENVIRONMENT": "github-hosted", "RUNNER_ARCH": "X64",
    "NCD043_CARD": "NCD-043", "NCD043_SCOPE": "qualification",
}


def hosted(platform):
    require(platform in ("windows-x64", "linux-x64"), "Unexpected qualification platform")
    require(all(os.environ.get(key) == value for key, value in ROUTE.items())
            and os.environ.get("NCD043_PLATFORM") == platform, "Expected the exact formal NCD-043 workflow job")
    return qualification.HostedJob(os.environ["GITHUB_SHA"], platform, int(os.environ["GITHUB_RUN_ID"]),
                                   int(os.environ["GITHUB_RUN_ATTEMPT"]), int(os.environ["NCD043_JOB_ID"]))


def download(artifact_id, digest, path):
    require(type(artifact_id) is int and artifact_id > 0 and qualification.sha(digest), "Invalid upload identity")
    with path.open("xb") as stream:
        subprocess.run(["gh", "api", f"repos/{ROUTE['GITHUB_REPOSITORY']}/actions/artifacts/{artifact_id}/zip"],
                       stdout=stream, check=True, timeout=90)


def run(platform, uploads=None):
    job = hosted(platform)
    checkout = TESTS.parent
    scratch = runner.scratch_root(platform, job.run, job.attempt)
    work = scratch / "work"
    output = pair.owned_evidence("043-qualification", platform, job.run, job.attempt)
    diagnostics = pair.owned_evidence("043-qualification-diagnostic", platform, job.run, job.attempt)
    host = pair.HOSTS[platform]
    package = work / f"netcoredbg-mcp-native-{platform}.zip"
    executable = work / "install" / host
    wheel = work / WHEEL
    script = "Scripts/netcoredbg-mcp.exe" if platform == "windows-x64" else "bin/netcoredbg-mcp"
    reference = qualification.ReleasedWheel(wheel, work / "reference/env" / script)
    pair.admission(qualification.CARD, platform, checkout, job.source, run_id=job.run, attempt=job.attempt,
                   owned_children=qualification.console_child_count() + prompts.child_count(platform))
    if uploads is None:
        work.mkdir(parents=True)
        require(pair.build(platform, checkout, work) == package, "Unexpected candidate package")
        require(pair.unpack(package, work / "install", host, require_linux_helpers=platform == "linux-x64") == executable,
                "Unexpected installed candidate")
        require(runner.fetch_wheel(work) == wheel, "Unexpected reference wheel")
        _, installed = runner.install_reference(work / "reference", wheel, runner.release_dependencies(work))
        require(installed == reference.executable, "Unexpected reference entry")
    candidate = qualification.CandidateInstall.observe(job, package, executable)
    observers = prompts.observers(platform)
    if uploads is None:
        adapter = pair.stock_adapter(platform, work)
        with consumer_family() as observe_family:
            qualification.capture_console(output, candidate, reference, expected_source=job.source, adapter=adapter,
                                          additional_children=prompts.child_count(platform), diagnostics=diagnostics,
                                          observe_family=observe_family)
            prompts.capture(checkout, work, output, candidate, reference, adapter, diagnostics, observe_family)
        qualification.prepare_receipt(output, candidate, reference, observers, store=True)
        return None
    evidence_id, evidence_digest, package_id, package_digest = uploads
    evidence = work / "uploaded-evidence.zip"
    package_archive = work / "uploaded-package.zip"
    download(evidence_id, evidence_digest, evidence)
    download(package_id, package_digest, package_archive)
    result = qualification.uploaded_receipt(output, candidate, reference, observers, evidence=evidence,
                                           evidence_sha=evidence_digest, package=package_archive, package_sha=package_digest)
    shutil.rmtree(scratch)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("platform", choices=("windows-x64", "linux-x64"))
    parser.add_argument("--receipt", action="store_true")
    args = parser.parse_args()
    uploads = None
    if args.receipt:
        uploads = (int(os.environ["NCD043_EVIDENCE_ID"]), os.environ["NCD043_EVIDENCE_DIGEST"],
                   int(os.environ["NCD043_PACKAGE_ID"]), os.environ["NCD043_PACKAGE_DIGEST"])
    receipt = run(args.platform, uploads)
    if receipt is not None:
        print(receipt)


if __name__ == "__main__":
    main()
