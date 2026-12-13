"""Prepare the one exact installed Windows pair for the integrated NCD-006 qualification.

A coordinator calls :func:`prepared_pair` once per hosted run and keeps the resulting
:class:`PreparedPair` open for the whole desktop stage::

    with prepared_pair(source_sha, package, wheel, reference_bridge, fixtures) as pair:
        launch_primary(pair.primary.host, bridge=pair.primary.bridge)
        launch_fallback(pair.fallback.host)          # bridge-less: pair.fallback.bridge is None
        launch_reference(pair.wheel["entry"], bridge=pair.reference_bridge["path"])

Every path below is inside the admitted run scratch and is created once::

    pair.provenance                <scratch>/installed-ui-qualification/provenance.json
    pair.primary.root              <scratch>/installed-ui-qualification/primary
    pair.primary.bridge            .../primary/bridge/FlaUIBridge.exe
    pair.fallback.root             <scratch>/installed-ui-qualification/fallback
    pair.fallback.parked           <scratch>/installed-ui-qualification/parked-verified-bridge.exe
    pair.wheel["entry"]            .../released/env/Scripts/netcoredbg-mcp.exe
    pair.fixture_runtime           .../fixture-runtime/dotnet.exe

The primary and fallback profiles are two full extractions of the same candidate ZIP.
While the context is open the fallback bridge lives parked at ``pair.fallback.parked`` and
is renamed back into the fallback install on every exit, including a failing body. The
fallback profile therefore runs the same verified bytes without a bridge, which is the
profile the released wheel expects. The one released wheel is installed from its frozen
file into its own venv; it is never the candidate ZIP.

Identity is recomputed, never copied. :func:`package_identity` binds the full ZIP and its
apphost, managed assembly, coreclr and bridge members; :func:`attachment_identity` repeats
that check against an extracted profile, including a parked bridge. A coordinator can call
it again after a profile has been used. :func:`provenance_record` recomputes every named
byte and writes no acceptance status; it identifies the run and both profiles, and row
producers retain their own evidence later.

Everything this module creates lives under the admitted run scratch and it never removes
it: the hosted runner is disposable and the coordinator archives what it needs. The
context owns no processes, fixtures or sessions; the family drivers own those and their
own cleanup.
"""

from __future__ import annotations

import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from zipfile import ZipFile

from .installed_python_reference import DIGEST, install_reference, release_dependencies
from .installed_reference_consumer import require
from .native_installed_pair import (
    admission,
    dotnet_host,
    runner_temp,
    save,
    sha256,
    stream_sha256,
    unpack,
)
from .native_ui_assembly_admission import SCOPE, TITLE, require_assembly
from .native_window_discovery_runner import fixture_runtime

__all__ = [
    "ASSEMBLY",
    "BRIDGE",
    "CARD",
    "COMPOSED",
    "CONTRACT_GAPS",
    "CORECLR",
    "DOWNSTREAM",
    "HOST",
    "KEYBOARD_SELECTORS",
    "MEMBERS",
    "PLATFORM",
    "PROFILES",
    "Profile",
    "PreparedPair",
    "admitted_run",
    "attachment_identity",
    "extract_primary",
    "fallback_profile",
    "fixture_identity",
    "install_released_reference",
    "package_identity",
    "prepared_pair",
    "provenance_record",
    "reference_bridge_identity",
    "run_scratch",
    "staged_file",
]

CARD = "NCD-006"
PLATFORM = "windows-x64"
DOWNSTREAM = "ui-downstream"
COMPOSED = "ui-composed"
CONTRACT_GAPS = "ui-contract-gaps"
KEYBOARD_SELECTORS = "ui-keyboard-selectors"
_RUN_TITLES = {
    ("qualification", "qualification"): "Native replacement / NCD-006",
    (DOWNSTREAM, "diagnostic"): "Native diagnostic / NCD-006 / ui-downstream",
    (COMPOSED, "diagnostic"): "Native diagnostic / NCD-006 / ui-composed",
    (CONTRACT_GAPS, "diagnostic"): "Native diagnostic / NCD-006 / ui-contract-gaps",
    (KEYBOARD_SELECTORS, "diagnostic"): "Native diagnostic / NCD-006 / ui-keyboard-selectors",
}
HOST = "NetCoreDbg.Mcp.Stateless.exe"
ASSEMBLY = "NetCoreDbg.Mcp.Stateless.dll"
CORECLR = "coreclr.dll"
BRIDGE = "bridge/FlaUIBridge.exe"
MEMBERS = (HOST, ASSEMBLY, CORECLR, BRIDGE)
PROFILES = ("primary", "fallback")
WORK_NAME = "installed-ui-qualification"
PARKED_NAME = "parked-verified-bridge.exe"
RELEASED = "released"


@dataclass(frozen=True)
class Profile:
    """One installed profile of the exact candidate ZIP."""

    name: str
    root: Path
    host: Path
    bridge: Path | None
    parked: Path | None


@dataclass(frozen=True)
class PreparedPair:
    """The admitted run and both installed peers, valid while the context is open."""

    scratch: Path
    work: Path
    boundary: dict
    package: Path
    identity: dict
    wheel: dict
    reference_bridge: dict
    fixture_runtime: Path
    fixtures: dict
    primary: Profile
    fallback: Profile
    provenance: Path
    record: dict


# ── boundary ─────────────────────────────────────────────────────────────


def run_scratch(run_id: int, attempt: int) -> Path:
    """The one scratch directory the hosted workflow creates for this run and attempt."""
    return runner_temp() / f"native-replacement-{run_id}-{attempt}"


def _numeric(value: str | None, label: str) -> int:
    try:
        number = int(value or "")
    except ValueError:
        raise ValueError(f"missing {label}") from None
    require(number > 0 and value == str(number), f"missing {label}")
    return number


def admitted_run(source_sha: str) -> dict:
    """Refuse unless this is the exact hosted Windows dispatch at the exact source."""
    env = os.environ
    require(env.get("GITHUB_ACTIONS") == "true", "the runner is not a GitHub Actions run")
    require(
        env.get("GITHUB_EVENT_NAME") == "workflow_dispatch",
        "an explicit hosted dispatch is required",
    )
    require(
        env.get("GITHUB_JOB") == "parity",
        "the qualification must run in the formal parity job",
    )
    require(env.get("GITHUB_SHA") == source_sha, "the checkout is not the registered run source")
    purpose = env.get("PARITY_MODE", "")
    scope = env.get("CANDIDATE_SCOPE")
    registered = scope in (SCOPE, "candidate-ui", KEYBOARD_SELECTORS)
    if scope == SCOPE:
        require_assembly(env)
        title = TITLE
    elif registered:
        expected = "qualification" if scope == "candidate-ui" else KEYBOARD_SELECTORS
        require(purpose == expected and env.get("CANDIDATE_MODE") == "diagnostic"
                and env.get("PARITY_DISPATCH_MODE") == "diagnostic" and env.get("CANDIDATE_RUN"),
                "invalid registered UI consumer")
        title = f"Candidate diagnostic / {scope} / windows-x64"
    else:
        require(not scope, "unexpected candidate scope for the standalone Windows UI job")
        title = _RUN_TITLES.get((purpose, env.get("PARITY_DISPATCH_MODE", "")))
    require(
        env.get("PARITY_CARD") == CARD
        and env.get("PARITY_INSTALL_PLATFORM") == PLATFORM
        and env.get("PARITY_READ_PROFILE") == "both"
        and title is not None
        and env.get("PARITY_RUN_TITLE") == title,
        "the dispatch is not the integrated Windows qualification or registered downstream diagnostic",
    )
    require(
        env.get("ImageOS") in ("win25", "win25-vs2026") and bool(env.get("ImageVersion")),
        "the installed pair needs a known Windows 2025 runner image and its version",
    )
    run_id = _numeric(env.get("GITHUB_RUN_ID"), "run identity")
    attempt = _numeric(env.get("GITHUB_RUN_ATTEMPT"), "run identity")
    require(attempt == 1, "the installed pair requires the first hosted attempt")
    job_id = _numeric(env.get("PARITY_JOB_ID"), "running job identity")
    stamp = admission(
        CARD,
        PLATFORM,
        Path(__file__).resolve().parents[1],
        source_sha,
        run_id=run_id,
        attempt=attempt,
        owned_children=0,
    )
    owned = run_scratch(run_id, attempt)
    configured = env.get("PARITY_SCRATCH") or ""
    require(bool(configured), "the run reports no qualification scratch")
    scratch = Path(configured)
    require(scratch.is_dir(), "the run's qualification scratch is missing")
    require(scratch.resolve() == owned, "unowned qualification scratch")
    boundary = {**stamp, "jobId": job_id, "scratch": owned, "purpose": purpose}
    if registered:
        boundary["registered"] = True
    return boundary


def staged_file(path: Path, scratch: Path, label: str) -> Path:
    """Resolve one staged input and refuse it unless it is a file in this run's scratch."""
    candidate = Path(path)
    require(candidate.is_file(), f"missing {label}: {candidate.name}")
    resolved = candidate.resolve()
    require(resolved.is_relative_to(Path(scratch).resolve()), f"{label} outside the run scratch")
    return resolved


# ── package identity and extraction ──────────────────────────────────────


def package_identity(package: Path) -> dict:
    """Bind the full candidate ZIP to the four members both profiles must carry."""
    require(package.is_file(), f"missing candidate ZIP: {package.name}")
    with ZipFile(package) as archive:
        names = archive.namelist()
        require(
            len(set(name.casefold() for name in names)) == len(names),
            "duplicate native package member",
        )
        members = {}
        for name in MEMBERS:
            require(names.count(name) == 1, f"the package must carry one {name}")
            with archive.open(name) as stream:
                members[name] = stream_sha256(stream)
    return {"packageSha256": sha256(package), "members": members}


def attachment_identity(
    root: Path, members: Mapping[str, str], *, parked_bridge: Path | None = None
) -> dict:
    """Recompute one attached profile from its files and refuse any drift from the ZIP."""
    root = Path(root)
    expected = {name: members[name] for name in (HOST, ASSEMBLY, CORECLR)}
    for name in expected:
        path = root / name
        require(path.is_file() and not path.is_symlink(), f"installed profile is missing {name}")
    observed = {name: sha256(root / name) for name in expected}
    require(observed == expected, "installed profile members differ from the exact ZIP")
    installed = root / BRIDGE
    if parked_bridge is None:
        require(
            installed.is_file() and not installed.is_symlink(),
            "the attached profile has no verified bridge",
        )
        require(
            sha256(installed) == members[BRIDGE],
            "installed bridge bytes differ from the exact ZIP",
        )
        bridge, parked = installed, None
    else:
        require(not installed.exists(), "the fallback profile still carries its bridge")
        parked = Path(parked_bridge)
        require(parked.is_file() and not parked.is_symlink(), "the parked bridge is missing")
        require(
            sha256(parked) == members[BRIDGE],
            "parked bridge bytes differ from the exact ZIP",
        )
        bridge = None
    return {
        "root": str(root),
        "host": str(root / HOST),
        "hostSha256": observed[HOST],
        "members": observed,
        "bridge": str(bridge) if bridge is not None else None,
        "parkedBridge": str(parked) if parked is not None else None,
        "bridgeSha256": members[BRIDGE],
    }


def extract_primary(package: Path, root: Path, members: Mapping[str, str]) -> Profile:
    """Extract the full candidate ZIP with its verified bridge for the primary profile."""
    host = unpack(package, root, HOST)
    attached = attachment_identity(root, members)
    return Profile("primary", root, host, Path(attached["bridge"]), None)


@contextmanager
def fallback_profile(
    package: Path, root: Path, members: Mapping[str, str]
) -> Iterator[Profile]:
    """Extract a second full install, park its bridge for the body, restore it on exit."""
    host = unpack(package, root, HOST)
    attached = attachment_identity(root, members)
    bridge = Path(attached["bridge"])
    parked = root.parent / PARKED_NAME
    require(not parked.exists(), "the parked fallback bridge already exists")
    bridge.rename(parked)
    profile = Profile("fallback", root, host, None, parked)
    try:
        attachment_identity(root, members, parked_bridge=parked)
        yield profile
    finally:
        require(not bridge.exists() and not bridge.is_symlink(), "a replacement blocks fallback bridge restoration")
        require(parked.is_file() and not parked.is_symlink(), 'the parked bridge is missing')
        require(sha256(parked) == members[BRIDGE], 'parked bridge bytes differ from the exact ZIP')
        parked.rename(bridge)
        require(sha256(bridge) == members[BRIDGE], "the verified bridge was not restored at profile exit")


# ── released reference, fixtures and provenance ──────────────────────────


def reference_bridge_identity(reference_bridge: Path, identity: Mapping) -> dict:
    """Record the separately built released bridge and refuse the candidate's own bytes."""
    reference_bridge = Path(reference_bridge)
    require(reference_bridge.is_file(), "the reference bridge is missing")
    digest = sha256(reference_bridge)
    require(
        digest != identity["members"][BRIDGE],
        "the reference bridge is the candidate bridge",
    )
    return {"path": str(reference_bridge), "sha256": digest}


def install_released_reference(work: Path, wheel: Path, scratch: Path) -> dict:
    """Install the frozen released wheel into its own venv and record its console entry."""
    wheel = Path(wheel)
    require(
        sha256(wheel) == DIGEST,
        "the released wheel is not the frozen 0.23.17 file",
    )
    requirements = release_dependencies(scratch)
    python, entry = install_reference(Path(work) / RELEASED, wheel, requirements)
    require(python.is_file(), "the released venv has no interpreter")
    require(entry.is_file(), "the released distribution has no console entry")
    return {
        "path": str(wheel),
        "sha256": DIGEST,
        "python": str(python),
        "entry": str(entry),
        "entrySha256": sha256(entry),
    }


def fixture_identity(fixtures: Mapping[str, Path], scratch: Path) -> dict:
    """Record each staged fixture DLL with the apphost that must launch it."""
    require(bool(fixtures), "missing fixture inputs")
    record = {}
    for framework in sorted(fixtures):
        dll = staged_file(fixtures[framework], scratch, f"{framework} fixture")
        exe = staged_file(dll.with_suffix(".exe"), scratch, f"{framework} fixture host")
        record[framework] = {
            "dll": str(dll),
            "dllSha256": sha256(dll),
            "exe": str(exe),
            "exeSha256": sha256(exe),
        }
    return record


def provenance_record(
    boundary: dict,
    package: Path,
    identity: Mapping,
    released: dict,
    reference_bridge: Path,
    runtime: Path,
    fixtures: Mapping,
    primary: Profile,
    fallback: Profile,
) -> dict:
    """Build the single record of exact package, wheel, entry, bridge and profile bytes."""
    package = Path(package)
    require(
        sha256(package) == identity["packageSha256"],
        "the candidate ZIP bytes changed",
    )
    wheel, entry, python = Path(released["path"]), Path(released["entry"]), Path(
        released["python"]
    )
    require(wheel.is_file() and sha256(wheel) == released["sha256"], "the released wheel changed")
    require(
        entry.is_file() and sha256(entry) == released["entrySha256"],
        "the released entry changed",
    )
    require(python.is_file(), "the released interpreter is missing")
    reference_bridge = Path(reference_bridge)
    reference_sha = sha256(reference_bridge)
    require(
        reference_sha != identity["members"][BRIDGE],
        "the reference bridge is the candidate bridge",
    )
    runtime = Path(runtime)
    require(runtime.is_file(), "the fixture runtime is missing")
    staged = {}
    for framework, record in fixtures.items():
        dll, exe = Path(record["dll"]), Path(record["exe"])
        require(
            dll.is_file() and sha256(dll) == record["dllSha256"],
            f"{framework} fixture changed",
        )
        require(
            exe.is_file() and sha256(exe) == record["exeSha256"],
            f"{framework} fixture host changed",
        )
        staged[framework] = dict(record)
    profiles = {
        "primary": attachment_identity(primary.root, identity["members"]),
        "fallback": attachment_identity(
            fallback.root, identity["members"], parked_bridge=fallback.parked
        ),
    }
    return {
        "card": boundary["card"],
        "platform": boundary["platform"],
        "sourceSha": boundary["sourceSha"],
        "runnerImage": boundary["runnerImage"],
        "runId": boundary["runId"],
        "attempt": boundary["attempt"],
        "jobId": boundary["jobId"],
        "purpose": boundary["purpose"],
        "package": {
            "path": str(package),
            "sha256": identity["packageSha256"],
            "members": dict(identity["members"]),
        },
        "wheel": {
            "path": str(wheel),
            "sha256": released["sha256"],
            "python": str(python),
            "entry": str(entry),
            "entrySha256": released["entrySha256"],
        },
        "referenceBridge": {"path": str(reference_bridge), "sha256": reference_sha},
        "fixtureRuntime": {"path": str(runtime), "sha256": sha256(runtime)},
        "fixtures": staged,
        "profiles": profiles,
    }


# ── the whole preparation ────────────────────────────────────────────────


@contextmanager
def prepared_pair(
    source_sha: str,
    package: Path,
    wheel: Path,
    reference_bridge: Path,
    fixtures: Mapping[str, Path],
) -> Iterator[PreparedPair]:
    """Admit the run, install both exact peers, and keep the fallback bridge parked."""
    boundary = admitted_run(source_sha)
    scratch = boundary["scratch"]
    package = staged_file(package, scratch, "candidate ZIP")
    wheel = staged_file(wheel, scratch, "frozen wheel")
    reference_bridge = staged_file(reference_bridge, scratch, "reference bridge")
    identity = package_identity(package)
    require(
        identity["packageSha256"] != DIGEST,
        "the frozen released wheel is not independent of the candidate ZIP",
    )
    reference = reference_bridge_identity(reference_bridge, identity)
    work = scratch / WORK_NAME
    require(not work.exists(), "the installed qualification pair already exists")
    work.mkdir()
    primary = extract_primary(package, work / "primary", identity["members"])
    dotnet = dotnet_host()
    require(dotnet is not None, "the hosted .NET runtime is missing")
    runtime = fixture_runtime(dotnet, work / "fixture-runtime")
    released = install_released_reference(work, wheel, scratch)
    staged = fixture_identity(fixtures, scratch)
    with fallback_profile(package, work / "fallback", identity["members"]) as fallback:
        record = provenance_record(
            boundary,
            package,
            identity,
            released,
            reference_bridge,
            runtime,
            staged,
            primary,
            fallback,
        )
        provenance = work / "provenance.json"
        save(provenance, record)
        yield PreparedPair(
            scratch=scratch,
            work=work,
            boundary=boundary,
            package=package,
            identity=identity,
            wheel=released,
            reference_bridge=reference,
            fixture_runtime=runtime,
            fixtures=staged,
            primary=primary,
            fallback=fallback,
            provenance=provenance,
            record=record,
        )
