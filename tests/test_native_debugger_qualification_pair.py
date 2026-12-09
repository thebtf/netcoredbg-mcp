from pathlib import Path
from subprocess import check_output
from zipfile import ZipFile, ZipInfo

import pytest

from . import native_debugger_qualification_pair as proof
from . import native_installed_pair as pair


@pytest.fixture
def hosted_job(monkeypatch, tmp_path):
    checkout = Path(__file__).resolve().parents[1]
    source = check_output(["git", "rev-parse", "HEAD"], cwd=checkout, text=True).strip()
    env = {
        "GITHUB_ACTIONS": "true",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REPOSITORY": "thebtf/netcoredbg-mcp",
        "GITHUB_JOB": proof.JOB,
        "GITHUB_SHA": source,
        "GITHUB_RUN_ID": "42",
        "GITHUB_RUN_ATTEMPT": "2",
        "RUNNER_ENVIRONMENT": "github-hosted",
        "RUNNER_OS": "Windows",
        "RUNNER_ARCH": "X64",
        "ImageOS": "win25",
        "ImageVersion": "test",
        "RUNNER_TEMP": str(tmp_path),
        "NCD007_CARD": proof.CARD,
        "NCD007_SCOPE": "qualification",
        "NCD007_MODE": "qualification",
        "NCD007_INSTALL_PLATFORM": "all",
        "NCD007_PLATFORM": "windows-x64",
        "NCD007_JOB_ID": "7",
    }
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(pair.sys, "platform", "win32")
    monkeypatch.setattr(pair.platform, "machine", lambda: "AMD64")
    return checkout, source


def test_admission_binds_exact_checkout_and_registered_identity(hosted_job):
    checkout, source = hosted_job
    actual = proof.admit("windows-x64", checkout)
    assert (actual["card"], actual["platform"], actual["sourceSha"]) == (
        proof.CARD,
        "windows-x64",
        source,
    )
    assert (actual["runId"], actual["attempt"], actual["jobId"]) == (42, 2, 7)


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("GITHUB_ACTIONS", "false", "formal hosted"),
        ("GITHUB_EVENT_NAME", "push", "formal hosted"),
        ("GITHUB_JOB", "mcp-qualification", "formal hosted"),
        ("NCD007_SCOPE", "owned-reads", "formal hosted"),
        ("NCD007_MODE", "diagnostic", "formal hosted"),
        ("NCD007_INSTALL_PLATFORM", "windows-x64", "formal hosted"),
        ("NCD007_PLATFORM", "linux-x64", "formal hosted"),
        ("NCD007_JOB_ID", "0", "positive"),
        ("NCD007_JOB_ID", " 7", "positive"),
        ("GITHUB_SHA", "e" * 40, "checkout"),
        ("RUNNER_ENVIRONMENT", "self-hosted", "GitHub-hosted"),
    ],
)
def test_formal_setup_refuses_foreign_identity_before_preparing(
    hosted_job, monkeypatch, name, value, message
):
    checkout, _ = hosted_job
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=message):
        proof.prepare("windows-x64", checkout)
    assert not pair.owned_scratch(proof.LABEL, "windows-x64", 42, 2).exists()


def test_formal_setup_does_not_reuse_an_earlier_evidence_directory(hosted_job):
    checkout, _ = hosted_job
    evidence = pair.owned_evidence(proof.LABEL, "windows-x64", 42, 2)
    evidence.mkdir()
    kept = evidence / "origin.json"
    kept.write_text("previous attempt diagnostics", encoding="utf-8")
    with pytest.raises(ValueError, match="evidence location already exists"):
        proof.prepare("windows-x64", checkout)
    assert kept.read_text(encoding="utf-8") == "previous attempt diagnostics"
    assert not pair.owned_scratch(proof.LABEL, "windows-x64", 42, 2).exists()


@pytest.fixture
def candidate_install(tmp_path):
    platform = "windows-x64"
    host = pair.HOSTS[platform]
    members = {
        host: b"native apphost",
        "NetCoreDbg.Mcp.Stateless.dll": b"managed host",
        "YamlDotNet.dll": b"YAML dependency",
        "coreclr.dll": b"bundled runtime",
    }
    package = tmp_path / f"netcoredbg-mcp-native-{platform}.zip"
    with ZipFile(package, "w") as archive:
        for name, value in members.items():
            info = ZipInfo(name)
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, value)
    executable = pair.unpack(package, tmp_path / "install", host)
    return package, executable


def test_package_identity_binds_the_real_archive_to_the_installed_apphost_and_dependencies(
    candidate_install,
):
    package, executable = candidate_install
    stamp = proof.candidate_identity(package, executable, "windows-x64")
    assert stamp == {
        "packageSha256": pair.sha256(package),
        "hostSha256": pair.sha256(executable),
        "packageMembers": {
            name: pair.sha256(executable.with_name(name))
            for name in ("NetCoreDbg.Mcp.Stateless.dll", "YamlDotNet.dll", "coreclr.dll")
        },
    }


@pytest.mark.parametrize("component", ["NetCoreDbg.Mcp.Stateless.exe", "coreclr.dll"])
def test_package_identity_refuses_replaced_installed_bytes(candidate_install, component):
    package, executable = candidate_install
    executable.with_name(component).write_bytes(b"different installed bytes")
    with pytest.raises(ValueError, match="differs from"):
        proof.candidate_identity(package, executable, "windows-x64")
