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
import shutil
import tempfile
from pathlib import Path

from . import native_install_journey as journey
from . import native_installed_pair as pair
from . import native_posix_provision_choice as provision
from .native_install_runner import admit, archive_member, prepare, require, save, sha256
from .native_lifecycle_launch import Inputs, observe
from .native_posix_reference_attach import stock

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
COLD = {"selected-latest-asset", "no-matching-latest-asset"}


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


def stock_adapter(label: str, work: Path, evidence: Path, record: dict) -> tuple[Path, dict]:
    """The checksum-pinned stock executable for this platform, from the accepted suppliers."""
    if label.startswith("macos-"):
        adapter = stock(label, work, evidence, record)
        observed = {key: record["stock"][key]
                    for key in ("release", "name", "digest", "sha256", "architecture")}
        return adapter, observed
    adapter = pair.stock_adapter(label, work)
    return adapter, {"release": pair.STOCK_RELEASE, "name": pair.STOCK[label][0],
                     "sha256": sha256(adapter), "pin": pair.STOCK[label][1]}


def attach_evidence(label: str, inputs: dict, debugger: Path, work: Path, evidence: Path,
                    fixture: Path) -> dict:
    """Drive the accepted observer's attach journey against the installed host.

    The observer's own root is a short private directory: a CLR diagnostic endpoint or
    adapter lease name must not be truncated by a deep retained-evidence path. Its raw
    output is copied into the archive afterwards, so the retained evidence stays
    self-contained without lengthening the names the run uses.
    """
    work.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix="n10-", dir="/tmp" if label.startswith("macos-") else None))
    require(len(str(base)) < 40, f"the attach scratch path is too long: {base}")
    root, output = base / "r", base / "o"
    for directory in (root, output):
        directory.mkdir()
        require(not any(directory.iterdir()), f"the attach {directory.name} is not fresh")
    inputs_object = Inputs(peer="native", platform=label, entry=Path(inputs["host"]),
                           arguments=["--legacy-compat"], debugger=debugger, program=fixture,
                           root=root, output=output, sha=inputs["sourceSha"], journey="attach")
    try:
        outcome = asyncio.run(observe(inputs_object))
    finally:
        evidence.mkdir(parents=True)
        shutil.copytree(output, evidence / "observer", dirs_exist_ok=True)
        shutil.rmtree(base, ignore_errors=True)
    attach = outcome["attach"]
    require(attach["route"] == ATTACH_ROUTE, f"the installed host did not attach: {attach.get('attachReply')}")
    require(attach["managedTransition"] == "observed-detached",
            "the original CLR did not report attaching and passively detaching on one lifetime")
    require(attach["adapterExitedBeforeTarget"] is True, "the stock adapter outlived the target")
    require(outcome["eof"] == {"exit_code": 0, "remaining": 0}, "the installed host did not drain cleanly")
    return {"route": attach["route"], "target": attach["target"], "adapter": attach["adapter"],
            "before": attach["before"], "duringAttach": attach["duringAttach"],
            "afterPassiveStop": attach["afterPassiveStop"], "stopReply": attach["stopReply"],
            "managedTransition": attach["managedTransition"],
            "adapterExitedBeforeTarget": attach["adapterExitedBeforeTarget"],
            "eof": outcome["eof"], "raw": str(evidence / "observer")}


def launch_evidence(label: str, inputs: dict, work: Path, evidence: Path) -> dict:
    """One installed launch, fresh fixture output and stop through the released entries."""
    root, output = work / "root", work / "output"
    for directory in (root, output):
        directory.mkdir()
    paths = tuple(Path(inputs[key]) for key in ("host", "reference", "wheel", "project", "buildSdk"))
    facts = asyncio.run(journey.capture(root, output, label, *paths))
    require(facts.get("ownedCleanup") is True, "the installed launch journey did not prove owned cleanup")
    return {**facts, "raw": str(evidence)}


def provision_evidence(label: str, inputs: dict, scratch: Path, evidence: Path) -> dict:
    """Frozen cold setup plus both explicit selections against the same installed pair."""
    evidence.mkdir(parents=True)
    latest = provision.live_latest(evidence)
    stock_record: dict = {}
    adapter = provision.stock_adapter(label, scratch, evidence, stock_record)
    routes = {}
    for name in ("frozen-cold", "native-path", "frozen-path"):
        work = scratch / name
        work.mkdir()
        entry = Path(inputs["host"]) if name == "native-path" else Path(inputs["reference"])
        canonical = adapter if name != "frozen-cold" else None
        routes[name] = provision.observe_route(label, entry, work, evidence, name, latest, canonical,
                                               stock_record if canonical else None)
    return {"routes": routes, "latestTag": latest["tag_name"],
            "stock": {"asset": stock_record.get("asset"),
                      "sha256": stock_record.get("adapter", {}).get("sha256")},
            "raw": str(evidence)}


def launch_assert(launch: dict) -> None:
    require(launch.get("ownedCleanup") is True, "the installed launch did not prove owned cleanup")
    for side in ("reference", "actual"):
        routes = (launch.get(side) or {}).get("routes") or {}
        require(set(routes) == {"emitted", "cwd", "explicit", "mcp-env", "server-env"},
                f"the {side} entry did not complete every project-root route")


def provision_assert(routes: dict) -> None:
    require(routes.get("native-path") == PINNED, f"native PATH selection was {routes.get('native-path')!r}")
    require(routes.get("frozen-path") == PINNED, f"frozen PATH selection was {routes.get('frozen-path')!r}")
    require(routes.get("frozen-cold") in COLD, f"frozen cold setup was {routes.get('frozen-cold')!r}")


def records(label: str, inputs: dict, launch: dict, attach: dict, provisioned: dict) -> tuple[dict, dict]:
    identity = trace_identity(inputs)
    first = {**identity, "records": [{
        "id": "AC-010-1",
        "observed": (f"{label}: installed host launched the owned fixture, printed fresh output and stopped with "
                     f"owned cleanup, and its stock adapter attached to an original CLR that reported attached then "
                     f"passively detached"),
        "request": {"install": inputs["package"], "hostSha256": inputs["hostSha256"],
                    "packageFile": PACKAGE_FILE, "stock": attach["adapter"]},
        "reference": {"launch": {"observed": launch.get("observed"),
                                 "source": launch.get("raw")}},
        "actual": {"launch": launch, "attach": attach}}]}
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
    evidence = root / "evidence"
    raw = evidence / "raw"
    raw.mkdir(parents=True)
    require(Path(inputs["package"]).name == PACKAGE_FILE, "the candidate is not the POSIX TAR package")
    package = Path(inputs["package"])
    scratch = root / "scratch"
    scratch.mkdir()
    try:
        launch = launch_evidence(label, inputs, raw / "journey", raw / "journey-evidence")
        launch_assert(launch)
        debugger, stock_record = stock_adapter(label, scratch / "stock", raw / "stock", {})
        attach = attach_evidence(label, inputs, debugger, raw / "attach-work", raw / "attach",
                                 fixture_program(inputs))
        provisioned = provision_evidence(label, inputs, scratch / "provision", raw / "provision")
        provision_assert(provisioned["routes"])
        first, second = records(label, inputs, launch, attach, provisioned)
        save(evidence / "traces/AC-010-1.json", first)
        save(evidence / "traces/AC-010-2.json", second)
        save(evidence / "qualification.json", {
            "card": CARD, "platform": label, "sourceSha": inputs["sourceSha"],
            "packageSha256": inputs["packageSha256"], "packageMembers": member_digests(package, label),
            "runId": int(os.environ["GITHUB_RUN_ID"]), "attempt": int(os.environ["GITHUB_RUN_ATTEMPT"]),
            "ownedCleanup": True, "stock": stock_record})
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


def require_attach_actual(actual: dict) -> None:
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
    require(identity is not None and before.get("pid") == during.get("pid") == after.get("pid") == identity,
            "the samples do not belong to one original lifetime")
    require(attach.get("adapterExitedBeforeTarget") is True and (attach.get("eof") or {}).get("exit_code") == 0,
            "the adapter or the installed host did not retire")
    require_launch_actual(actual.get("launch") or {})


def require_launch_actual(launch: dict) -> None:
    require(launch.get("ownedCleanup") is True, "the installed launch did not prove owned cleanup")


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
    cases = []
    for case in CASES:
        source = f"traces/{case}.json"
        trace = json.loads((evidence / source).read_bytes())
        require(all(trace.get(key) == value for key, value in identity.items()),
                f"{case}: trace provenance differs")
        record = case_record(trace, case)
        if case == "AC-010-1":
            require_attach_actual(record["actual"])
        cases.append({**record, "source": source, "status": PROVEN})
    run_id, attempt = int(os.environ["GITHUB_RUN_ID"]), int(os.environ["GITHUB_RUN_ATTEMPT"])
    artifact = f"{CARD}-{label}-{run_id}-{attempt}"
    return {**identity, "hostSha256": inputs["hostSha256"], "packageSha256": inputs["packageSha256"],
            "packageMembers": member_digests(package, label), "packageFile": PACKAGE_FILE,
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
