"""Qualify one installed POSIX candidate package for both NCD-010 acceptance cases.

One run per OS/CPU installs the exact ``candidate.tar.gz`` from
:mod:`tests.native_install_runner` and records what the installed host and the pinned
stock adapter actually did:

* ``AC-010-1`` drives the accepted lifecycle observer's ``attach`` journey against that
  installed host, so the same package must attach to an independently started original
  CLR, leave it attached through the debugger, passively detach, and retire every owned
  process. The oracle fixture reports its own managed state, so a successful reply alone
  is never enough.
* ``AC-010-2`` observes frozen cold setup, then both explicit selections, and requires
  each of them to resolve the checksum-pinned stock image.

Raw wires, samples and setup output stay under ``evidence/raw`` so the retained archive
is self-contained; downloaded stock archives and scratch live outside it.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import shutil
import tempfile
from pathlib import Path

from . import native_install_journey as journey
from . import native_darwin_handoff as handoff
from . import native_posix_provision_choice as provision
from .native_install_runner import admit, archive_member, prepare, require, save, sha256
from .native_lifecycle_launch import Inputs, observe


CARD = "NCD-010"
CASES = ("AC-010-1", "AC-010-2")
PACKAGE_FILE = "candidate.tar.gz"
PLATFORMS = ("linux-x64", "linux-arm64", "macos-x64", "macos-arm64")
PROVEN = "PRODUCT_WORKS"
COMMON = ("NetCoreDbg.Mcp.Stateless.dll", "YamlDotNet.dll")
LINUX_HELPERS = ("netcoredbg-mcp-linux-launch", "netcoredbg-adapter-stdout")
INTEL_COMPANION = "intel-net8-debugger-3.1.3-1062"
PINNED = "selected-pinned-path"
# The lifecycle observer publishes exactly this route string for a real attach.
ATTACH_ROUTE = "attached"
# The frozen selector searches `osx-amd64` on either Mac, so a cold Mac run may correctly
# report that no current asset matches. That documented limitation is a real observation.
COLD = {"selected-latest-asset", "no-matching-latest-asset", "selected-other-architecture"}
FROZEN_ATTACH = {
    "linux-x64": (47563572100, 15950804007, "9de49646419e78dc3c2340fd63e03b9b7a71a0b5ee3e0033b75eee5e14471914"),
    "linux-arm64": (47599875093, 15966476266, "7167644564339d8b62a893253ee346b34bb14c1e7b3b6a9fa44b071dd7f91568"),
    "macos-x64": (47599875093, 15966955557, "20501a79a2362268b47431fa14ff0bbc004ea2e03df3a7e5b9c351dcc78ab3a4"),
    "macos-arm64": (47599875093, 15966199900, "61f1ddb99b590b9db10b7f6267a2c53eb592a92a99ba976799067108bd44750e"),
}


def package_members(label: str) -> tuple[str, ...]:
    """The digest-bound members the exact candidate package carries, without the apphost."""
    members = [*COMMON, "libcoreclr.dylib" if label.startswith("macos-") else "libcoreclr.so"]
    if label.startswith("linux-"):
        members += list(LINUX_HELPERS)
    if label == "macos-x64":
        members += [f"{INTEL_COMPANION}/netcoredbg", f"{INTEL_COMPANION}/libdbgshim.dylib"]
    return tuple(members)


def member_digests(package: Path, label: str) -> dict[str, str]:
    """Read each required member out of the received TAR without extracting it."""
    return {name: archive_member(package, name) for name in package_members(label)}


def normalized_digest(value: str, what: str) -> str:
    digest = value.removeprefix("sha256:")
    require(len(digest) == 64 and all(c in "0123456789abcdef" for c in digest),
            f"invalid {what} upload digest")
    return digest


def trace_identity(inputs: dict) -> dict:
    return {"card": CARD, **{key: inputs[key] for key in ("sourceSha", "platform", "packageSha256")}}


def attach_evidence(label: str, inputs: dict, debugger: Path, evidence: Path) -> dict:
    """Drive the accepted observer's attach journey against the installed host.

    The observer's own root is a short private directory: a CLR diagnostic endpoint or
    adapter lease name must not be truncated by a deep retained-evidence path. Its raw
    output is copied into the archive afterwards, so the retained evidence stays
    self-contained without lengthening the names the run uses.
    """
    with tempfile.TemporaryDirectory(prefix="n10-", dir="/tmp") as temp:
        work = Path(temp).resolve()
        root, output = work / "r", work / "o"
        root.mkdir()
        output.mkdir()
        entry = Path(inputs["host"])
        args = Inputs("native", label, entry, ["--legacy-compat"], debugger, fixture_program(inputs),
                      root, output, inputs["sourceSha"], "attach")
        try:
            outcome = asyncio.run(observe(args))
        finally:
            shutil.copytree(output, evidence / "attach")
    provenance = outcome["provenance"]
    require(provenance["entrySha256"] == inputs["hostSha256"] and provenance["debuggerSha256"] == sha256(debugger),
            "the attach witness used different installed bytes")
    return {**outcome["attach"], "eof": outcome["eof"], "raw": "raw/attach"}


def darwin_handoff(inputs: dict, debugger: Path, evidence: Path) -> dict:
    output = evidence / "handoff"
    output.mkdir()
    record = {"verdict": "not-proven", "raw": "raw/handoff"}
    try:
        with tempfile.TemporaryDirectory(prefix="n10-", dir="/private/tmp") as scratch:
            asyncio.run(handoff.observe(inputs, debugger, Path(scratch), output, record))
        record["verdict"] = handoff.WITNESSED
    finally:
        save(output / "observation.json", record)
    return record


def launch_evidence(label: str, inputs: dict, work: Path, evidence: Path) -> dict:
    """One installed launch, fresh fixture output and stop through the released entries."""
    work.mkdir()
    evidence.mkdir()
    paths = tuple(Path(inputs[key]) for key in ("host", "reference", "wheel", "project", "buildSdk"))
    facts = asyncio.run(journey.capture(work, evidence, label, *paths))
    require(facts.get("ownedCleanup") is True, "the installed launch journey did not prove owned cleanup")
    return {**facts, "raw": "raw/launch"}


def provision_evidence(label: str, inputs: dict, scratch: Path, evidence: Path) -> tuple[Path, dict]:
    """Frozen cold setup plus both explicit selections against the same installed pair."""
    evidence.mkdir()
    scratch.mkdir()
    latest = provision.live_latest(evidence, source=Path(os.environ["POSIX_LATEST_METADATA"]))
    stock_record: dict = {}
    adapter = provision.stock_adapter(label, scratch, evidence, stock_record)
    routes = {}
    for name in ("frozen-cold", "native-path", "frozen-path"):
        entry = Path(inputs["host"]) if name == "native-path" else Path(inputs["reference"])
        canonical = adapter if name != "frozen-cold" else None
        routes[name] = provision.observe_route(label, entry, scratch, evidence, name, latest, canonical,
                                               stock_record if canonical else None)
    provision_assert(routes)
    return adapter, {"routes": routes, "latestTag": latest["tag_name"], "stock": stock_record,
                     "raw": "raw/provision"}


def provision_assert(routes: dict) -> None:
    require(routes.get("native-path") == PINNED, f"native PATH selection was {routes.get('native-path')!r}")
    require(routes.get("frozen-path") == PINNED, f"frozen PATH selection was {routes.get('frozen-path')!r}")
    require(routes.get("frozen-cold") in COLD, f"frozen cold setup was {routes.get('frozen-cold')!r}")


def records(label: str, inputs: dict, launch: dict, attach: dict, provisioned: dict,
            host: dict, custody: dict | None) -> tuple[dict, dict]:
    identity = trace_identity(inputs)
    run, artifact, digest = FROZEN_ATTACH[label]
    actual = {"launch": launch, "attach": attach, "host": host}
    if custody is not None:
        actual["handoff"] = custody
    first = {**identity, "records": [{
        "id": "AC-010-1",
        "observed": (f"{label}: installed host launched the owned fixture, printed fresh output and stopped with "
                     f"owned cleanup, and its stock adapter attached to an original CLR that reported attached then "
                     f"passively detached"),
        "request": {"install": inputs["package"], "hostSha256": inputs["hostSha256"],
                    "packageFile": PACKAGE_FILE, "stock": attach["adapter"]},
        "reference": {"launch": launch["reference"],
                      "attach": {"runId": run, "attempt": 1, "artifactId": artifact, "archiveSha256": digest}},
        "actual": actual}]}
    second = {**identity, "records": [{
        "id": "AC-010-2",
        "observed": (f"{label}: frozen cold setup reported {provisioned['routes']['frozen-cold']}, and both explicit "
                     f"entries selected the checksum-pinned stock image"),
        "request": {"install": inputs["package"],
                    "adapterExecution": "setup selection and static image inspection only"},
        "reference": {"latestTag": provisioned["latestTag"], "stock": provisioned["stock"]},
        "actual": provisioned["routes"]}]}
    return first, second


def fixture_program(inputs: dict) -> Path:
    project = Path(inputs["project"]).parent / "bin/Debug/net8.0/NativePauseApp.dll"
    require(project.is_file(), "the prepared fixture produced no NativePauseApp.dll")
    return project


def capture(label: str) -> None:
    """Install one candidate and record both acceptance observations for it."""
    root, inputs = prepare(label)
    capture_installed(root, inputs, root / "evidence")


def capture_installed(root: Path, inputs: dict, evidence: Path) -> None:
    label = inputs["platform"]
    raw = evidence / "raw"
    raw.mkdir()
    (evidence / "traces").mkdir()
    require(Path(inputs["package"]).name == PACKAGE_FILE, "the candidate is not the POSIX TAR package")
    package = Path(inputs["package"])
    scratch = root / "scratch"
    scratch.mkdir()
    try:
        debugger, provisioned = provision_evidence(label, inputs, scratch / "provision", raw / "provision")
        translated = journey.running_translated() if label.startswith("macos-") else False
        host = {"machine": platform.machine(), "system": platform.system(), "osRelease": platform.release(),
                "translated": translated, "rid": inputs["rid"], "runnerImage": inputs["runnerImage"],
                "runtimeLibrary": inputs["runtimeLibrary"], "runtimeSha256": inputs["runtimeSha256"]}
        image = provision.inspect_image(Path(inputs["host"]), {}, raw, {})
        require(translated is False and image["architecture"] == provision.HOSTS[label][3],
                "the installed apphost is not the native architecture of this runner")
        host["image"] = image
        launch = launch_evidence(label, inputs, scratch / "launch", raw / "launch")
        attach = attach_evidence(label, inputs, debugger, raw)
        custody = darwin_handoff(inputs, debugger, raw) if label.startswith("macos-") else None
        first, second = records(label, inputs, launch, attach, provisioned, host, custody)
        require_attach_actual(label, first["records"][0]["actual"])
        save(evidence / "traces/AC-010-1.json", first)
        save(evidence / "traces/AC-010-2.json", second)
        save(evidence / "qualification.json", {
            **trace_identity(inputs), "packageMembers": member_digests(package, label),
            "runId": int(os.environ["GITHUB_RUN_ID"]), "attempt": int(os.environ["GITHUB_RUN_ATTEMPT"]),
            "ownedCleanup": True, "stock": provisioned["stock"]})
    except BaseException as error:
        save(evidence / "capture-failure.json", {"platform": label,
                                                 "error": f"{type(error).__name__}: {error}"})
        raise


def case_record(trace: dict, case: str) -> dict:
    """One trace holds exactly one observation."""
    require(trace.get("card") == CARD, f"{case}: trace names another card")
    records = trace.get("records") or []
    require(len(records) == 1, f"{case}: expected one trace record")
    record = records[0]
    require(record.get("id") == case, f"{case}: trace carries another case")
    observed = record.get("observed")
    require(isinstance(observed, str) and bool(observed.strip()), f"{case}: no observation")
    for key in ("request", "reference", "actual"):
        require(isinstance(record.get(key), dict) and bool(record[key]), f"{case}: missing {key}")
    return {"id": case, "observed": observed, "request": record["request"],
            "reference": record["reference"], "actual": record["actual"]}


def require_attach_actual(label: str, actual: dict) -> None:
    """A pass needs the observed original lifetime, not a reply or a stored locator."""
    attach = actual.get("attach") or {}
    require(attach.get("route") == ATTACH_ROUTE, "the evidence does not record a successful attach")
    require(attach.get("managedTransition") == "observed-detached",
            "the original CLR did not report attaching and passively detaching")
    before, during, after = (attach.get(key) or {} for key in ("before", "duringAttach", "afterPassiveStop"))
    require(before.get("debuggerAttached") is False and during.get("debuggerAttached") is True
            and after.get("debuggerAttached") is False,
            "the original CLR samples do not show detached, attached, detached")
    identity = (attach.get("target") or {}).get("pid")
    birth = before.get("startedUnixMs")
    require(type(identity) is int and identity > 0 and type(birth) is int and birth > 0 and
            all(sample.get("pid") == identity and sample.get("startedUnixMs") == birth for sample in (before, during, after)),
            "the samples do not belong to one original lifetime")
    require(attach.get("adapterExitedBeforeTarget") is True and attach.get("targetExit") == {"code": 0, "forcedByObserver": False}
            and attach.get("eof") == {"exit_code": 0, "remaining": 0},
            "the adapter, original fixture or installed host did not retire naturally")
    launch = actual.get("launch") or {}
    require(launch.get("ownedCleanup") is True, "the installed launch did not prove owned cleanup")
    for side in ("reference", "actual"):
        emitted = (((launch.get(side) or {}).get("routes") or {}).get("emitted") or {})
        require(emitted.get("launchMarkers") == ["from-tool", "from-profile"] and emitted.get("remaining") == [],
                f"the {side} host did not show fresh fixture output and complete cleanup")
    if label.startswith("macos-"):
        require((actual.get("handoff") or {}).get("verdict") == handoff.WITNESSED,
                "the installed Mac server did not prove refusal after the original target exit")


def receipt(label: str, job: int, archive_digest: str, package_digest: str) -> dict:
    """Name the exact package this candidate installed and the two traces that observed it."""
    root = admit(label)
    evidence = root / "evidence"
    inputs = json.loads((evidence / "inputs.json").read_bytes())
    require(inputs["platform"] == label and inputs["sourceSha"] == os.environ["GITHUB_SHA"],
            "wrong candidate receipt")
    package = Path(inputs["package"])
    require(package.name == PACKAGE_FILE and sha256(package) == inputs["packageSha256"]
            and sha256(Path(inputs["host"])) == inputs["hostSha256"],
            "candidate package or apphost no longer matches the capture")
    qualification = json.loads((evidence / "qualification.json").read_bytes())
    require(qualification.get("ownedCleanup") is True, "owned cleanup is unconfirmed")
    require(job > 0, "the exact job id is required")
    identity = trace_identity(inputs)
    run_id, attempt = int(os.environ["GITHUB_RUN_ID"]), int(os.environ["GITHUB_RUN_ATTEMPT"])
    require(all(qualification.get(key) == value for key, value in
                {**identity, "runId": run_id, "attempt": attempt}.items()), "qualification provenance differs")
    members = member_digests(package, label)
    require(qualification.get("packageMembers") == members,
            "staged member digests differ from the installed candidate package")
    cases = []
    for case in CASES:
        source = f"traces/{case}.json"
        trace = json.loads((evidence / source).read_bytes())
        require(all(trace.get(key) == value for key, value in identity.items()),
                f"{case}: trace provenance differs")
        record = case_record(trace, case)
        if case == "AC-010-1":
            require_attach_actual(label, record["actual"])
        else:
            provision_assert(record["actual"])
        cases.append({"id": case, "observed": record["observed"], "source": source, "status": PROVEN})
    artifact = f"{CARD}-{label}-{run_id}-{attempt}"
    return {**identity, "hostSha256": inputs["hostSha256"], "packageSha256": inputs["packageSha256"],
            "packageMembers": members, "packageFile": PACKAGE_FILE,
            "packageArtifact": f"package-{artifact}",
            "packageArchiveSha256": normalized_digest(package_digest, "candidate package"),
            "runId": run_id, "attempt": attempt, "jobId": job,
            "artifact": artifact, "archiveSha256": normalized_digest(archive_digest, "evidence archive"),
            "ownedCleanup": True, "coverage": {"tools": [], "resources": [], "prompts": []},
            "cases": cases}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    observe_command = commands.add_parser("capture")
    observe_command.add_argument("platform", choices=PLATFORMS)
    report = commands.add_parser("receipt")
    report.add_argument("platform", choices=PLATFORMS)
    report.add_argument("--job", type=int, required=True)
    report.add_argument("--archive-digest", required=True)
    report.add_argument("--package-digest", required=True)
    args = parser.parse_args()
    if args.command == "capture":
        require(os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
                and getattr(os, "getuid")() == getattr(os, "geteuid")() != 0,
                "An unprivileged explicit hosted dispatch is required")
        capture(args.platform)
        return 0
    print("NATIVE_REPLACEMENT_EVIDENCE", json.dumps(
        receipt(args.platform, args.job, args.archive_digest, args.package_digest),
        separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
