"""Data-only checks for the prepared installed NCD-006 pair.

Nothing here builds the candidate, installs the released wheel, provisions a .NET
runtime or starts a peer. Each case feeds real bytes on disk to one boundary helper:
a synthetic archive with the four required members, an extracted profile, a parked
bridge, or a staged input. Identity drift, the parked fallback profile and the
runner/scratch refusal are exercised without launching or installing anything.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from . import native_installed_pair as hosted
from . import native_ui_qualification_pair as pair


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def member_bytes() -> dict[str, bytes]:
    return {name: f"{name} bytes".encode() for name in pair.MEMBERS}


def candidate_zip(path: Path, *, members=None, extra=()) -> Path:
    with pair.ZipFile(path, "x") as archive:
        for name, data in (members if members is not None else member_bytes()).items():
            archive.writestr(name, data)
        for name, data in extra:
            archive.writestr(name, data)
    return path


def workdir(tmp_path: Path) -> Path:
    root = tmp_path / "installed-ui-qualification"
    root.mkdir()
    return root


# ── package identity ─────────────────────────────────────────────────────


def test_package_identity_binds_the_whole_zip_to_its_members(tmp_path):
    package = candidate_zip(tmp_path / "native.zip")
    identity = pair.package_identity(package)
    assert identity["packageSha256"] == sha256(package.read_bytes())
    assert identity["members"] == {
        name: sha256(data) for name, data in member_bytes().items()
    }


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ("host", "one NetCoreDbg.Mcp.Stateless.exe"),
        ("bridge", "one bridge/FlaUIBridge.exe"),
        ("duplicate", "duplicate native package member"),
    ],
)
def test_package_identity_refuses_a_broken_member_set(tmp_path, mutation, message):
    members = member_bytes()
    extra = ()
    if mutation == "duplicate":
        extra = ((pair.CORECLR, b"second copy"),)
    else:
        members.pop(pair.HOST if mutation == "host" else pair.BRIDGE)
    package = candidate_zip(tmp_path / "native.zip", members=members, extra=extra)
    with pytest.raises(ValueError, match=message):
        pair.package_identity(package)


def test_package_identity_refuses_a_missing_zip(tmp_path):
    with pytest.raises(ValueError, match="missing candidate ZIP"):
        pair.package_identity(tmp_path / "absent.zip")


# ── attachment identity ──────────────────────────────────────────────────


def test_primary_extraction_is_the_same_bytes_as_the_zip(tmp_path):
    package = candidate_zip(tmp_path / "native.zip")
    identity = pair.package_identity(package)
    profile = pair.extract_primary(package, tmp_path / "install", identity["members"])
    assert profile.name == "primary"
    assert profile.parked is None
    assert profile.host == tmp_path / "install" / pair.HOST
    assert profile.bridge == tmp_path / "install" / pair.BRIDGE
    assert (tmp_path / "install" / pair.BRIDGE).read_bytes() == member_bytes()[pair.BRIDGE]
    attached = pair.attachment_identity(profile.root, identity["members"])
    assert attached["root"] == str(tmp_path / "install")
    assert attached["bridge"] == str(profile.bridge)
    assert attached["parkedBridge"] is None
    assert attached["bridgeSha256"] == identity["members"][pair.BRIDGE]
    assert attached["members"] == {
        name: identity["members"][name] for name in (pair.HOST, pair.ASSEMBLY, pair.CORECLR)
    }


@pytest.mark.parametrize("member", (pair.ASSEMBLY, pair.CORECLR))
def test_attachment_identity_refuses_a_changed_profile_member(tmp_path, member):
    package = candidate_zip(tmp_path / "native.zip")
    identity = pair.package_identity(package)
    profile = pair.extract_primary(package, tmp_path / "install", identity["members"])
    (profile.root / member).write_bytes(b"tampered bytes")
    with pytest.raises(ValueError, match="differ from the exact ZIP"):
        pair.attachment_identity(profile.root, identity["members"])


def test_attachment_identity_refuses_a_changed_bridge(tmp_path):
    package = candidate_zip(tmp_path / "native.zip")
    identity = pair.package_identity(package)
    profile = pair.extract_primary(package, tmp_path / "install", identity["members"])
    assert profile.bridge is not None
    profile.bridge.write_bytes(b"tampered bridge")
    with pytest.raises(ValueError, match="bridge bytes differ"):
        pair.attachment_identity(profile.root, identity["members"])


def test_attachment_identity_refuses_a_missing_member(tmp_path):
    package = candidate_zip(tmp_path / "native.zip")
    identity = pair.package_identity(package)
    profile = pair.extract_primary(package, tmp_path / "install", identity["members"])
    (profile.root / pair.CORECLR).unlink()
    with pytest.raises(ValueError, match="missing coreclr.dll"):
        pair.attachment_identity(profile.root, identity["members"])


# ── the parked fallback profile ──────────────────────────────────────────


def test_fallback_profile_parks_the_bridge_and_restores_it_on_exit(tmp_path):
    package = candidate_zip(tmp_path / "native.zip")
    identity = pair.package_identity(package)
    work = workdir(tmp_path)
    root = work / "fallback"
    with pair.fallback_profile(package, root, identity["members"]) as profile:
        assert profile.name == "fallback" and profile.bridge is None
        assert not (root / pair.BRIDGE).exists()
        assert profile.parked is not None and profile.parked.is_file()
        assert profile.parked == work / pair.PARKED_NAME
        attached = pair.attachment_identity(
            root, identity["members"], parked_bridge=profile.parked
        )
        assert attached["bridge"] is None
        assert attached["parkedBridge"] == str(profile.parked)
        assert attached["bridgeSha256"] == identity["members"][pair.BRIDGE]
    assert not (work / pair.PARKED_NAME).exists()
    assert (root / pair.BRIDGE).read_bytes() == member_bytes()[pair.BRIDGE]


def test_fallback_profile_restores_the_bridge_after_a_failure(tmp_path):
    package = candidate_zip(tmp_path / "native.zip")
    identity = pair.package_identity(package)
    root = workdir(tmp_path) / "fallback"
    with pytest.raises(RuntimeError, match="desktop step failed"):
        with pair.fallback_profile(package, root, identity["members"]):
            raise RuntimeError("desktop step failed")
    assert (root / pair.BRIDGE).read_bytes() == member_bytes()[pair.BRIDGE]


def test_failed_fallback_reports_blocked_bridge_restoration_without_overwrite(tmp_path):
    package = candidate_zip(tmp_path / "native.zip")
    identity = pair.package_identity(package)
    root = tmp_path / "fallback"
    with pytest.raises(ValueError, match="blocks fallback bridge restoration") as refused:
        with pair.fallback_profile(package, root, identity["members"]):
            (root / pair.BRIDGE).write_bytes(b"unexpected bridge")
            raise RuntimeError("the scenario failed")
    assert isinstance(refused.value.__context__, RuntimeError)
    assert (root / pair.BRIDGE).read_bytes() == b"unexpected bridge"
    assert (tmp_path / pair.PARKED_NAME).read_bytes() == member_bytes()[pair.BRIDGE]


def test_fallback_never_returns_changed_bridge_bytes_to_the_profile(tmp_path):
    package = candidate_zip(tmp_path / "native.zip")
    identity = pair.package_identity(package)
    root = tmp_path / "fallback"
    with pytest.raises(ValueError):
        with pair.fallback_profile(package, root, identity["members"]) as profile:
            profile.parked.write_bytes(b"changed during capture")
    assert not (root / pair.BRIDGE).exists()
    assert profile.parked.read_bytes() == b"changed during capture"


def test_fallback_attachment_refuses_a_profile_that_still_carries_its_bridge(tmp_path):
    package = candidate_zip(tmp_path / "native.zip")
    identity = pair.package_identity(package)
    profile = pair.extract_primary(package, tmp_path / "install", identity["members"])
    with pytest.raises(ValueError, match="still carries its bridge"):
        pair.attachment_identity(
            profile.root, identity["members"], parked_bridge=tmp_path / "parked.exe"
        )


def test_fallback_attachment_refuses_a_bridge_parked_with_other_bytes(tmp_path):
    package = candidate_zip(tmp_path / "native.zip")
    identity = pair.package_identity(package)
    root = tmp_path / "install"
    pair.extract_primary(package, root, identity["members"])
    parked = tmp_path / "parked.exe"
    parked.write_bytes(b"unrelated bytes")
    (root / pair.BRIDGE).unlink()
    with pytest.raises(ValueError, match="parked bridge bytes differ"):
        pair.attachment_identity(root, identity["members"], parked_bridge=parked)


def test_fallback_profile_refuses_an_install_that_already_exists(tmp_path):
    package = candidate_zip(tmp_path / "native.zip")
    identity = pair.package_identity(package)
    root = tmp_path / "fallback"
    root.mkdir()
    with pytest.raises(ValueError, match="already exists"):
        with pair.fallback_profile(package, root, identity["members"]):
            raise AssertionError("never extracted")
    assert list(root.iterdir()) == []
    assert not (tmp_path / pair.PARKED_NAME).exists()


# ── reference bridge, wheel and fixtures ─────────────────────────────────


def test_reference_bridge_must_be_a_distinct_verified_file(tmp_path):
    package = candidate_zip(tmp_path / "native.zip")
    identity = pair.package_identity(package)
    same = tmp_path / "same.exe"
    same.write_bytes(member_bytes()[pair.BRIDGE])
    with pytest.raises(ValueError, match="is the candidate bridge"):
        pair.reference_bridge_identity(same, identity)
    reference = tmp_path / "reference.exe"
    reference.write_bytes(b"released bridge")
    record = pair.reference_bridge_identity(reference, identity)
    assert record == {"path": str(reference.resolve()), "sha256": sha256(b"released bridge")}
    assert record["sha256"] != identity["members"][pair.BRIDGE]


def test_released_reference_refuses_an_unfrozen_wheel_before_installing(tmp_path):
    wheel = tmp_path / "netcoredbg_mcp-0.0.0-py3-none-any.whl"
    wheel.write_bytes(b"not the released wheel")
    work = tmp_path / "work"
    with pytest.raises(ValueError, match="not the frozen 0.23.17 file"):
        pair.install_released_reference(work, wheel, tmp_path)
    assert not work.exists()


def test_fixture_identity_binds_the_dll_with_its_apphost(tmp_path):
    scratch = tmp_path / "run"
    scratch.mkdir()
    for framework in ("wpf", "winforms"):
        (scratch / f"{framework}.dll").write_bytes(framework.encode())
        (scratch / f"{framework}.exe").write_bytes(framework.encode() + b"-host")
    record = pair.fixture_identity(
        {"winforms": scratch / "winforms.dll", "wpf": scratch / "wpf.dll"}, scratch
    )
    assert list(record) == ["winforms", "wpf"]
    assert record["wpf"] == {
        "dll": str((scratch / "wpf.dll").resolve()),
        "dllSha256": sha256(b"wpf"),
        "exe": str((scratch / "wpf.exe").resolve()),
        "exeSha256": sha256(b"wpf-host"),
    }


def test_fixture_identity_refuses_a_dll_without_its_apphost(tmp_path):
    scratch = tmp_path / "run"
    scratch.mkdir()
    (scratch / "wpf.dll").write_bytes(b"wpf")
    with pytest.raises(ValueError, match="missing wpf fixture host"):
        pair.fixture_identity({"wpf": scratch / "wpf.dll"}, scratch)


def test_staged_file_refuses_an_input_outside_the_run_scratch(tmp_path):
    scratch = tmp_path / "run"
    scratch.mkdir()
    outside = tmp_path / "outside.zip"
    outside.write_bytes(b"bytes")
    with pytest.raises(ValueError, match="candidate ZIP outside the run scratch"):
        pair.staged_file(outside, scratch, "candidate ZIP")
    inside = scratch / "inside.zip"
    inside.write_bytes(b"bytes")
    assert pair.staged_file(inside, scratch, "candidate ZIP") == inside.resolve()


# ── runner admission ─────────────────────────────────────────────────────


HOSTED = {
    "GITHUB_ACTIONS": "true",
    "GITHUB_EVENT_NAME": "workflow_dispatch",
    "GITHUB_JOB": "parity",
    "GITHUB_RUN_ID": "77",
    "GITHUB_RUN_ATTEMPT": "1",
    "PARITY_RUN_TITLE": "Native replacement / NCD-006",
    "GITHUB_REPOSITORY": "thebtf/netcoredbg-mcp",
    "RUNNER_ENVIRONMENT": "github-hosted",
    "RUNNER_OS": "Windows",
    "RUNNER_ARCH": "X64",
    "ImageOS": "win25-vs2026",
    "ImageVersion": "20261207.335.1",
    "PARITY_JOB_ID": "9123",
    "GITHUB_SHA": "a" * 40,
    "PARITY_CARD": "NCD-006",
    "PARITY_MODE": "qualification",
    "PARITY_DISPATCH_MODE": "qualification",
    "PARITY_INSTALL_PLATFORM": "windows-x64",
    "PARITY_READ_PROFILE": "both",
}


def hosted_run(monkeypatch, tmp_path, **overrides):
    for key in (*HOSTED, "PARITY_SCRATCH", "RUNNER_TEMP", "CANDIDATE_SCOPE",
                "CANDIDATE_MODE", "CANDIDATE_RUN", "CANDIDATE_UI_BATCH"):
        monkeypatch.delenv(key, raising=False)
    configured_scratch = overrides.pop("PARITY_SCRATCH", None)
    environment = HOSTED | overrides
    owned = tmp_path / f"native-replacement-{environment['GITHUB_RUN_ID']}-{environment['GITHUB_RUN_ATTEMPT']}"
    for key, value in environment.items():
        if value is not None:
            monkeypatch.setenv(key, value)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("PARITY_SCRATCH", configured_scratch if configured_scratch is not None else str(owned))
    owned.mkdir()
    (tmp_path / "elsewhere").mkdir(exist_ok=True)
    monkeypatch.setattr(hosted.subprocess, "check_output", lambda *args, **kwargs: "a" * 40 + "\n")
    monkeypatch.setattr(hosted.sys, "platform", "win32")
    monkeypatch.setattr(hosted.platform, "machine", lambda: "AMD64")
    return pair.admitted_run("a" * 40)


ASSEMBLED = {
    "CANDIDATE_SCOPE": "candidate-assembled",
    "CANDIDATE_MODE": "qualification",
    "CANDIDATE_RUN": "",
    "CANDIDATE_UI_BATCH": "all",
    "PARITY_RUN_TITLE": "Native replacement / NCD-047",
    "GITHUB_REF": "refs/heads/task/NCD-047",
    "GITHUB_WORKFLOW_REF": (
        "thebtf/netcoredbg-mcp/.github/workflows/native-replacement.yml@refs/heads/task/NCD-047"
    ),
    "GITHUB_WORKFLOW_SHA": HOSTED["GITHUB_SHA"],
}
ASSEMBLED_INPUTS = {
    "card": "NCD-047", "scope": "candidate-assembled", "mode": "qualification", "candidate_run": "",
    "install_platform": "all", "read_profile": "both", "ui_batch": "all",
}


def assembly_inputs(tmp_path):
    scratch = tmp_path / "native-replacement-77-1"
    scratch.mkdir()
    event = tmp_path / "dispatch.json"
    event.write_text(json.dumps({"inputs": ASSEMBLED_INPUTS}), encoding="utf-8")
    package = scratch / "candidate.zip"
    package.write_bytes(b"registered-package")
    stamp = dict(
        card="NCD-047", platform="windows-x64", sourceSha=HOSTED["GITHUB_SHA"], runId=77, attempt=1,
        packageArtifact="package-NCD-047-windows-x64-77-1", packageFile="candidate.zip",
    )
    receipt = {
        **stamp, "observer": stamp, "jobId": 9123, "producerJobId": 9001, "packageArtifactId": 52,
        "runnerImage": f'{HOSTED["ImageOS"]}:{HOSTED["ImageVersion"]}',
        "package": str(package), "packageSha256": sha256(package.read_bytes()),
    }
    (scratch / "received.json").write_text(json.dumps(receipt), encoding="utf-8")
    return {**HOSTED, **ASSEMBLED, "GITHUB_EVENT_PATH": str(event), "RUNNER_TEMP": str(tmp_path),
            "PARITY_SCRATCH": str(scratch), "PARITY_PACKAGE": str(package)}


def test_assembly_admits_only_the_current_full_qualification(monkeypatch, tmp_path):
    environment = assembly_inputs(tmp_path)
    for key, value in environment.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(hosted.subprocess, "check_output", lambda *a, **k: HOSTED["GITHUB_SHA"])
    monkeypatch.setattr(hosted.sys, "platform", "win32")
    monkeypatch.setattr(hosted.platform, "machine", lambda: "AMD64")
    boundary = pair.admitted_run(HOSTED["GITHUB_SHA"])
    assert boundary["registered"] is True
    assert (boundary["purpose"], boundary["runId"], boundary["attempt"], boundary["jobId"]) == (
        "qualification", 77, 1, 9123,
    )
    mutations = {
        "GITHUB_REF": "refs/heads/main", "GITHUB_WORKFLOW_REF": "another/workflow",
        "GITHUB_WORKFLOW_SHA": "b" * 40, "GITHUB_RUN_ATTEMPT": "2", "PARITY_JOB_ID": "9124",
        "PARITY_RUN_TITLE": HOSTED["PARITY_RUN_TITLE"], "CANDIDATE_RUN": "77/1",
        "CANDIDATE_MODE": "diagnostic", "CANDIDATE_SCOPE": "candidate-ui",
        "CANDIDATE_UI_BATCH": "clipboard", "PARITY_DISPATCH_MODE": "diagnostic",
        "PARITY_INSTALL_PLATFORM": "all",
        "RUNNER_ENVIRONMENT": "self-hosted",
    }
    for key, value in mutations.items():
        with monkeypatch.context() as override:
            override.setenv(key, value)
            with pytest.raises(ValueError):
                pair.admitted_run(HOSTED["GITHUB_SHA"])
    dispatch = Path(environment["GITHUB_EVENT_PATH"])
    forged = {"card": "NCD-006", "install_platform": "windows-x64", "ui_batch": "display"}
    for key, value in forged.items():
        payload = {"inputs": {**ASSEMBLED_INPUTS, key: value}}
        dispatch.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(ValueError):
            pair.admitted_run(HOSTED["GITHUB_SHA"])
    dispatch.write_text(json.dumps({"inputs": ASSEMBLED_INPUTS}), encoding="utf-8")
    received = Path(environment["PARITY_SCRATCH"]) / "received.json"
    receipt = json.loads(received.read_bytes())
    forged = {"runId": 76, "observer": {**receipt["observer"], "attempt": 2}, "sourceSha": "f" * 40,
              "producerJobId": receipt["jobId"], "runnerImage": "win25:previous"}
    for key, value in forged.items():
        received.write_text(json.dumps({**receipt, key: value}), encoding="utf-8")
        with pytest.raises(ValueError):
            pair.admitted_run(HOSTED["GITHUB_SHA"])


def test_registered_keyboard_pair_cannot_run_other_ui_families(monkeypatch, tmp_path):
    boundary = hosted_run(monkeypatch, tmp_path, CANDIDATE_SCOPE=pair.KEYBOARD_SELECTORS,
                          CANDIDATE_MODE="diagnostic", CANDIDATE_RUN="123/1",
                          PARITY_MODE=pair.KEYBOARD_SELECTORS, PARITY_DISPATCH_MODE="diagnostic",
                          PARITY_RUN_TITLE="Candidate diagnostic / ui-keyboard-selectors / windows-x64")
    assert boundary["purpose"] == pair.KEYBOARD_SELECTORS and boundary["registered"]
    monkeypatch.setenv("PARITY_MODE", "qualification")
    with pytest.raises(ValueError, match="registered UI consumer"):
        pair.admitted_run("a" * 40)


def test_complete_registered_consumer_requires_the_matching_observer_run(monkeypatch, tmp_path):
    boundary = hosted_run(monkeypatch, tmp_path, CANDIDATE_SCOPE="candidate-ui", CANDIDATE_MODE="diagnostic",
                          CANDIDATE_RUN="220/1", PARITY_DISPATCH_MODE="diagnostic",
                          PARITY_RUN_TITLE="Candidate diagnostic / candidate-ui / windows-x64")
    assert boundary["registered"] is True
    assert boundary["runId"] == 77 and boundary["jobId"] == 9123
    for name, value in (("PARITY_RUN_TITLE", "Native replacement / NCD-006"),
                        ("CANDIDATE_RUN", ""), ("PARITY_DISPATCH_MODE", "qualification")):
        with monkeypatch.context() as env:
            env.setenv(name, value)
            with pytest.raises(ValueError):
                pair.admitted_run("a" * 40)


def test_admitted_run_accepts_the_legacy_hosted_image(monkeypatch, tmp_path):
    boundary = hosted_run(monkeypatch, tmp_path, ImageOS="win25", ImageVersion="20261203.1")
    assert boundary["runnerImage"] == "win25:20261203.1"
    assert boundary["card"] == "NCD-006"
    assert boundary["platform"] == "windows-x64"
    assert boundary["sourceSha"] == "a" * 40
    assert boundary["runId"] == 77 and boundary["attempt"] == 1
    assert boundary["jobId"] == 9123
    assert boundary["purpose"] == "qualification"
    assert boundary["scratch"] == (tmp_path / "native-replacement-77-1").resolve()


DOWNSTREAM = {
    "PARITY_MODE": "ui-downstream",
    "PARITY_DISPATCH_MODE": "diagnostic",
    "PARITY_RUN_TITLE": "Native diagnostic / NCD-006 / ui-downstream",
}

COMPOSED = {
    "PARITY_MODE": "ui-composed",
    "PARITY_DISPATCH_MODE": "diagnostic",
    "PARITY_RUN_TITLE": "Native diagnostic / NCD-006 / ui-composed",
}


CONTRACT_GAPS = {
    "PARITY_MODE": "ui-contract-gaps",
    "PARITY_DISPATCH_MODE": "diagnostic",
    "PARITY_RUN_TITLE": "Native diagnostic / NCD-006 / ui-contract-gaps",
}


KEYBOARD_SELECTORS = {
    "PARITY_MODE": "ui-keyboard-selectors",
    "PARITY_DISPATCH_MODE": "diagnostic",
    "PARITY_RUN_TITLE": "Native diagnostic / NCD-006 / ui-keyboard-selectors",
}


@pytest.mark.parametrize("mode", [{}, DOWNSTREAM, COMPOSED, CONTRACT_GAPS, KEYBOARD_SELECTORS],
                         ids=["qualification", "downstream", "composed", "contract-gaps", "keyboard-selectors"])
def test_admitted_run_records_the_observed_hosted_image(monkeypatch, tmp_path, mode):
    boundary = hosted_run(monkeypatch, tmp_path, **mode)
    assert boundary["runnerImage"] == "win25-vs2026:20261207.335.1"
    assert (boundary["purpose"], boundary["runId"], boundary["attempt"], boundary["jobId"]) == (
        mode.get("PARITY_MODE", "qualification"), 77, 1, 9123,
    )


@pytest.mark.parametrize("diagnostic", [DOWNSTREAM, COMPOSED, CONTRACT_GAPS, KEYBOARD_SELECTORS],
                         ids=["downstream", "composed", "contract-gaps", "keyboard-selectors"])
@pytest.mark.parametrize("override", [
    {"PARITY_MODE": "qualification"},
    {"PARITY_DISPATCH_MODE": "qualification"},
    {"PARITY_RUN_TITLE": HOSTED["PARITY_RUN_TITLE"]},
    {"PARITY_MODE": "qualification", "PARITY_DISPATCH_MODE": "qualification"},
    {"PARITY_INSTALL_PLATFORM": "all"},
    {"PARITY_READ_PROFILE": "primary"},
    {"ImageOS": "win22"},
    {"ImageOS": "Win25"},
    {"ImageOS": "win25-vs2026-preview"},
    {"ImageOS": "win25,win25-vs2026"},
    {"ImageVersion": ""},
    {"PARITY_JOB_ID": "09123"},
])
def test_downstream_refuses_relabels_and_foreign_hosted_cells(monkeypatch, tmp_path, diagnostic, override):
    with pytest.raises(ValueError):
        hosted_run(monkeypatch, tmp_path, **(diagnostic | override))


@pytest.mark.parametrize(("mode", "title"), [
    ("ui-downstream", COMPOSED["PARITY_RUN_TITLE"]),
    ("ui-composed", DOWNSTREAM["PARITY_RUN_TITLE"]),
    ("ui-contract-gaps", COMPOSED["PARITY_RUN_TITLE"]),
    ("ui-composed", CONTRACT_GAPS["PARITY_RUN_TITLE"]),
    ("ui-keyboard-selectors", CONTRACT_GAPS["PARITY_RUN_TITLE"]),
])
def test_each_diagnostic_refuses_the_other_registered_title(monkeypatch, tmp_path, mode, title):
    with pytest.raises(ValueError, match="not the integrated Windows qualification"):
        hosted_run(monkeypatch, tmp_path, PARITY_MODE=mode, PARITY_DISPATCH_MODE="diagnostic",
                   PARITY_RUN_TITLE=title)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"GITHUB_EVENT_NAME": "push"}, "explicit hosted dispatch"),
        ({"GITHUB_JOB": "lifecycle"}, "formal parity job"),
        ({"GITHUB_SHA": "b" * 40}, "not the registered run source"),
        ({"PARITY_CARD": "NCD-032"}, "not the integrated Windows qualification"),
        ({"PARITY_MODE": "owned-reads"}, "not the integrated Windows qualification"),
        ({"PARITY_DISPATCH_MODE": "preflight"}, "not the integrated Windows qualification"),
        ({"PARITY_INSTALL_PLATFORM": "all"}, "not the integrated Windows qualification"),
        ({"PARITY_READ_PROFILE": "primary"}, "not the integrated Windows qualification"),
        ({"PARITY_JOB_ID": None}, "missing running job identity"),
        ({"RUNNER_ENVIRONMENT": "self-hosted"}, "isolated GitHub-hosted runner"),
        ({"RUNNER_OS": "Linux"}, "the runner is not Windows"),
    ],
)
def test_admitted_run_refuses_another_dispatch(monkeypatch, tmp_path, overrides, message):
    with pytest.raises(ValueError, match=message):
        hosted_run(monkeypatch, tmp_path, **overrides)


@pytest.mark.parametrize("mode", [{}, DOWNSTREAM, COMPOSED, CONTRACT_GAPS, KEYBOARD_SELECTORS])
def test_admitted_run_refuses_a_retry_with_scratch_owned_by_that_attempt(monkeypatch, tmp_path, mode):
    with pytest.raises(ValueError, match="the installed pair requires the first hosted attempt"):
        hosted_run(monkeypatch, tmp_path, GITHUB_RUN_ID="78", GITHUB_RUN_ATTEMPT="2", **mode)


def test_admitted_run_refuses_a_scratch_another_run_created(monkeypatch, tmp_path):
    with pytest.raises(ValueError, match="unowned qualification scratch"):
        hosted_run(monkeypatch, tmp_path, PARITY_SCRATCH=str(tmp_path / "elsewhere"))


# ── one provenance record ────────────────────────────────────────────────


BOUNDARY = {
    "card": "NCD-006",
    "platform": "windows-x64",
    "sourceSha": "a" * 40,
    "runnerImage": "win25:20261203.1",
    "runId": 77,
    "attempt": 1,
    "jobId": 9123,
    "purpose": "qualification",
}


def released_files(tmp_path: Path) -> dict:
    venv = tmp_path / "work" / "released" / "env" / "Scripts"
    venv.mkdir(parents=True)
    (venv / "python.exe").write_bytes(b"python")
    entry = venv / "netcoredbg-mcp.exe"
    entry.write_bytes(b"entry")
    wheel = tmp_path / "frozen.whl"
    wheel.write_bytes(b"frozen wheel")
    return {
        "path": str(wheel),
        "sha256": sha256(b"frozen wheel"),
        "python": str(venv / "python.exe"),
        "entry": str(entry),
        "entrySha256": sha256(b"entry"),
    }


def staged_fixture(tmp_path: Path) -> Path:
    scratch = tmp_path / "run"
    scratch.mkdir()
    (scratch / "wpf.dll").write_bytes(b"wpf")
    (scratch / "wpf.exe").write_bytes(b"wpf-host")
    return scratch


def provenance_inputs(tmp_path):
    package = candidate_zip(tmp_path / "native.zip")
    identity = pair.package_identity(package)
    work = workdir(tmp_path)
    primary = pair.extract_primary(package, work / "primary", identity["members"])
    runtime = work / "fixture-runtime" / "dotnet.exe"
    runtime.parent.mkdir()
    runtime.write_bytes(b"dotnet")
    reference = tmp_path / "reference.exe"
    reference.write_bytes(b"released bridge")
    fixtures = pair.fixture_identity(
        {"wpf": (staged_fixture(tmp_path) / "wpf.dll")}, tmp_path / "run"
    )
    return {
        "package": package,
        "identity": identity,
        "work": work,
        "primary": primary,
        "runtime": runtime,
        "reference": reference,
        "released": released_files(tmp_path),
        "fixtures": fixtures,
    }


def test_provenance_record_names_both_profiles_and_no_acceptance_status(tmp_path):
    inputs = provenance_inputs(tmp_path)
    with pair.fallback_profile(
        inputs["package"], inputs["work"] / "fallback", inputs["identity"]["members"]
    ) as fallback:
        record = pair.provenance_record(
            BOUNDARY,
            inputs["package"],
            inputs["identity"],
            inputs["released"],
            inputs["reference"],
            inputs["runtime"],
            inputs["fixtures"],
            inputs["primary"],
            fallback,
        )
    assert set(record) == {
        "card",
        "platform",
        "sourceSha",
        "runnerImage",
        "runId",
        "attempt",
        "jobId",
        "purpose",
        "package",
        "wheel",
        "referenceBridge",
        "fixtureRuntime",
        "fixtures",
        "profiles",
    }
    assert record["card"] == "NCD-006" and record["jobId"] == 9123
    assert record["package"] == {
        "path": str(inputs["package"].resolve()),
        "sha256": inputs["identity"]["packageSha256"],
        "members": inputs["identity"]["members"],
    }
    assert record["wheel"] == inputs["released"]
    assert record["referenceBridge"] == {
        "path": str(inputs["reference"].resolve()),
        "sha256": sha256(b"released bridge"),
    }
    assert record["fixtureRuntime"] == {
        "path": str(inputs["runtime"].resolve()),
        "sha256": sha256(b"dotnet"),
    }
    assert record["fixtures"] == inputs["fixtures"]
    assert set(record["profiles"]) == set(pair.PROFILES)
    assert record["profiles"]["primary"]["bridge"] == str(inputs["primary"].bridge)
    assert record["profiles"]["fallback"]["bridge"] is None
    assert record["profiles"]["fallback"]["parkedBridge"] == str(fallback.parked)
    statuses = {"status", "verdict", "accepted", "PRODUCT_WORKS"}
    assert not statuses & set(record)


def test_provenance_record_refuses_a_replaced_candidate_zip(tmp_path):
    inputs = provenance_inputs(tmp_path)
    with pair.fallback_profile(
        inputs["package"], inputs["work"] / "fallback", inputs["identity"]["members"]
    ) as fallback:
        inputs["package"].write_bytes(b"replaced archive")
        with pytest.raises(ValueError, match="candidate ZIP bytes changed"):
            pair.provenance_record(
                BOUNDARY,
                inputs["package"],
                inputs["identity"],
                inputs["released"],
                inputs["reference"],
                inputs["runtime"],
                inputs["fixtures"],
                inputs["primary"],
                fallback,
            )


def test_provenance_record_refuses_a_reused_candidate_bridge(tmp_path):
    inputs = provenance_inputs(tmp_path)
    inputs["reference"].write_bytes(member_bytes()[pair.BRIDGE])
    with pytest.raises(ValueError, match="reference bridge is the candidate bridge"):
        with pair.fallback_profile(
            inputs["package"], inputs["work"] / "fallback", inputs["identity"]["members"]
        ) as fallback:
            pair.provenance_record(
                BOUNDARY,
                inputs["package"],
                inputs["identity"],
                inputs["released"],
                inputs["reference"],
                inputs["runtime"],
                inputs["fixtures"],
                inputs["primary"],
                fallback,
            )


def test_provenance_record_refuses_changed_fixture_bytes(tmp_path):
    inputs = provenance_inputs(tmp_path)
    staged = Path(inputs["fixtures"]["wpf"]["dll"])
    staged.write_bytes(b"replaced fixture")
    with pytest.raises(ValueError, match="wpf fixture changed"):
        with pair.fallback_profile(
            inputs["package"], inputs["work"] / "fallback", inputs["identity"]["members"]
        ) as fallback:
            pair.provenance_record(
                BOUNDARY,
                inputs["package"],
                inputs["identity"],
                inputs["released"],
                inputs["reference"],
                inputs["runtime"],
                inputs["fixtures"],
                inputs["primary"],
                fallback,
            )


# ── the whole prepared pair ──────────────────────────────────────────────


def qualification_inputs(monkeypatch, tmp_path, **dispatch):
    boundary = hosted_run(monkeypatch, tmp_path, **dispatch)
    scratch = boundary["scratch"]
    package = candidate_zip(scratch / "native.zip")
    wheel = scratch / "frozen.whl"
    wheel.write_bytes(b"frozen wheel")
    (scratch / "wpf.dll").write_bytes(b"wpf")
    (scratch / "wpf.exe").write_bytes(b"wpf-host")
    reference = scratch / "reference" / "FlaUIBridge.exe"
    reference.parent.mkdir()
    reference.write_bytes(b"released bridge")
    dotnet = scratch / "dotnet" / "dotnet.exe"
    dotnet.parent.mkdir()
    dotnet.write_bytes(b"dotnet-cli")

    def fake_install(work, installed_wheel, requirements):
        assert Path(installed_wheel) == wheel
        assert Path(requirements) == scratch / "deps.txt"
        assert Path(work) == scratch / pair.WORK_NAME / pair.RELEASED
        scripts = Path(work) / "env" / "Scripts"
        scripts.mkdir(parents=True)
        (scripts / "python.exe").write_bytes(b"python")
        entry = scripts / "netcoredbg-mcp.exe"
        entry.write_bytes(b"entry")
        return scripts / "python.exe", entry

    def fake_runtime(installed, directory, **kwargs):
        assert Path(installed) == dotnet
        assert directory == scratch / pair.WORK_NAME / "fixture-runtime"
        directory.mkdir()
        cli = directory / "dotnet.exe"
        cli.write_bytes(b"fixture-runtime")
        return cli

    monkeypatch.setattr(pair, "DIGEST", sha256(b"frozen wheel"))
    monkeypatch.setattr(pair, "install_reference", fake_install)
    monkeypatch.setattr(pair, "release_dependencies", lambda tapped: tapped / "deps.txt")
    monkeypatch.setattr(pair, "dotnet_host", lambda: dotnet)
    monkeypatch.setattr(pair, "fixture_runtime", fake_runtime)
    return scratch, package, wheel, reference, {"wpf": scratch / "wpf.dll"}, boundary


def test_prepared_pair_binds_both_profiles_and_restores_the_parked_bridge(
    monkeypatch, tmp_path
):
    monkeypatch.chdir(tmp_path)
    scratch, package, wheel, reference, fixtures, boundary = qualification_inputs(
        monkeypatch, tmp_path
    )
    with pair.prepared_pair("a" * 40, package, wheel, reference, fixtures) as prepared:
        assert prepared.scratch == scratch == prepared.boundary["scratch"]
        assert prepared.boundary["jobId"] == boundary["jobId"]
        assert prepared.primary.bridge == prepared.work / "primary" / pair.BRIDGE
        assert prepared.fallback.bridge is None
        assert not (prepared.fallback.root / pair.BRIDGE).exists()
        assert prepared.fallback.parked is not None and prepared.fallback.parked.is_file()
        assert prepared.reference_bridge["sha256"] == sha256(b"released bridge")
        assert prepared.wheel["entry"].endswith("netcoredbg-mcp.exe")
        assert prepared.fixture_runtime.read_bytes() == b"fixture-runtime"
        assert prepared.record == json.loads(prepared.provenance.read_text(encoding="utf-8"))
        assert set(prepared.record["profiles"]) == set(pair.PROFILES)
    assert (prepared.work / "fallback" / pair.BRIDGE).read_bytes() == member_bytes()[pair.BRIDGE]


def test_prepared_pair_refuses_a_second_preparation_in_the_same_run(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    scratch, package, wheel, reference, fixtures, _ = qualification_inputs(monkeypatch, tmp_path)
    (scratch / pair.WORK_NAME).mkdir()
    with pytest.raises(ValueError, match="already exists"):
        with pair.prepared_pair("a" * 40, package, wheel, reference, fixtures):
            raise AssertionError("never prepared")
