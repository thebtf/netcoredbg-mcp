import json
from subprocess import check_output

import pytest

from . import native_debugger_platforms as platforms
from . import native_debugger_qualification_evidence as evidence
from . import native_expression_family as families
from . import native_protocol_mux as mux
from . import native_protocol_negotiation as negotiation
from .native_posix_provision_choice import HOSTS, recorded_release


@pytest.fixture(params=("windows-x64", "linux-x64", "linux-arm64", "macos-arm64", "macos-x64"))
def hosted_assembly(request, monkeypatch, tmp_path):
    from . import native_install_runner as installer
    from . import native_install_journey as journey

    label = request.param
    runner_os, arch, _, _ = installer.PLATFORMS[label]
    actual_os = "Darwin" if runner_os == "macOS" else runner_os
    source = check_output(["git", "rev-parse", "HEAD"], cwd=installer.REPO, text=True).strip()
    event = tmp_path / "event.json"
    payload = {"inputs": {"card": "NCD-047", "scope": "candidate-assembled", "mode": "qualification",
                          "install_platform": "all", "read_profile": "both", "ui_batch": "all", "candidate_run": ""}}
    event.write_text(json.dumps(payload), encoding="utf-8")
    env = {
        "GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_JOB": "candidate-debugger",
        "GITHUB_REPOSITORY": "thebtf/netcoredbg-mcp", "GITHUB_RUN_ID": "142", "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_SHA": source, "GITHUB_WORKFLOW_SHA": source, "GITHUB_REF": "refs/heads/task/NCD-047",
        "GITHUB_EVENT_PATH": str(event), "RUNNER_TEMP": str(tmp_path), "RUNNER_ENVIRONMENT": "github-hosted",
        "RUNNER_OS": runner_os, "RUNNER_ARCH": arch, "INSTALL_PLATFORM": label,
        "CANDIDATE_SCOPE": "candidate-assembled", "CANDIDATE_MODE": "qualification", "CANDIDATE_RUN": "",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(platforms.platform, "system", lambda: actual_os)
    monkeypatch.setattr(platforms.platform, "machine", lambda: "arm64" if arch == "ARM64" else "x86_64")
    monkeypatch.setattr(platforms.sys, "platform", {"Windows": "win32", "Darwin": "darwin", "Linux": "linux"}[actual_os])
    monkeypatch.setattr(platforms.os, "getuid", lambda: 1000, raising=False)
    monkeypatch.setattr(platforms.os, "geteuid", lambda: 1000, raising=False)
    monkeypatch.setattr(journey, "running_translated", lambda: False)
    return label, event, payload


def test_exact_assembly_dispatch_reserves_each_debugger_matrix_host(hosted_assembly, tmp_path):
    label, _, _ = hosted_assembly
    assert platforms.admit_assembled(label) == tmp_path.resolve() / "install-142-1"


@pytest.mark.parametrize(("key", "value"), [
    ("card", "NCD-007"), ("install_platform", "windows-x64"), ("read_profile", "primary"),
    ("ui_batch", "identity"), ("candidate_run", "132/1"),
])
def test_assembly_debugger_refuses_foreign_or_partial_dispatch(hosted_assembly, key, value):
    label, event, payload = hosted_assembly
    payload["inputs"][key] = value
    event.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError):
        platforms.admit_assembled(label)


def assembled_origin(platform):
    observer = {"card": "NCD-047", "platform": platform, "sourceSha": "b" * 40, "runId": 70, "attempt": 2}
    received = {**observer, "sourceSha": "a" * 40, "runId": 40, "attempt": 1,
                "host": "/owned/installed/NetCoreDbg.Mcp.Stateless",
                "jobId": 712, "hostSha256": "1" * 64, "packageSha256": "2" * 64,
                "packageMembers": {"YamlDotNet.dll": "3" * 64}, "observer": observer}
    return {**received, **observer, "card": "NCD-007", "scope": "qualification",
            "assembly": received, "candidateEntry": received["host"]}


@pytest.mark.parametrize("label", platforms.ASSEMBLED)
def test_fresh_observer_may_replay_the_pinned_archive_without_relabeling_it(label):
    origin = assembled_origin(label)
    assert platforms.replay_platform(origin) == label
    origin["sourceSha"] = origin["assembly"]["sourceSha"]
    with pytest.raises(ValueError, match="assembled debugger origin"):
        platforms.replay_platform(origin)


@pytest.mark.parametrize("label", ("linux-arm64", "macos-arm64", "macos-x64"))
def test_added_platform_cannot_issue_standalone_receipt(tmp_path, label):
    origin = assembled_origin(label)
    origin.pop("assembly")
    with pytest.raises(ValueError, match="assembled debugger origin"):
        platforms.replay_platform(origin)
    with pytest.raises(ValueError, match="Wrong installed debugger qualification"):
        evidence.receipt(tmp_path, origin, {}, owned_cleanup=True)


@pytest.mark.parametrize(("label", "tag", "asset"), (
    ("linux-arm64", "3.2.0-1092", "netcoredbg-linux-arm64.tar.gz"),
    ("macos-arm64", "3.2.0-1092", "netcoredbg-osx-arm64.zip"),
    ("macos-x64", "3.1.3-1062", "netcoredbg-osx-amd64.tar.gz"),
))
def test_supported_explicit_stock_asset_has_an_original_samsung_pin(label, tag, asset):
    _, actual_tag, actual_asset, _ = HOSTS[label]
    published, = (item for item in recorded_release(actual_tag)["assets"] if item["name"] == actual_asset)
    assert (actual_tag, published["name"]) == (tag, asset)


def test_a_cross_arch_mux_cannot_attest_a_namespace(monkeypatch):
    monkeypatch.setattr(platforms.platform, "system", lambda: "Linux")
    monkeypatch.setattr(platforms.platform, "machine", lambda: "x86_64")
    with pytest.raises(ValueError, match="only be attested"):
        mux.attestable("linux-arm64")


def test_darwin_namespace_rejects_an_address_that_only_fits_linux():
    root = "/tmp/" + "a" * 62
    assert mux.namespace("linux-arm64", root)["control"].endswith(".ctl.sock")
    with pytest.raises(ValueError, match="AF_UNIX bytes"):
        mux.namespace("macos-arm64", root)


def test_wrong_prestaged_mux_bytes_are_refused_without_download(tmp_path):
    binary = tmp_path.resolve() / "mcp-mux-darwin-amd64"
    binary.write_bytes(b"not the published mux")
    binary.chmod(0o755)

    def no_download(*_):
        pytest.fail("must not substitute the pre-staged mux")

    with pytest.raises(ValueError, match="not the pinned release"):
        mux.stage("macos-x64", tmp_path / "unused", opener=no_download, pre_staged=binary)


@pytest.mark.parametrize("change", ({"pid": 81}, {"birth": 20.0}, {"adjacentToAdapter": False}, {"uuid": "no uuid"}))
def test_darwin_shim_observation_requires_the_original_owned_adapter(change):
    shim = {"pid": 80, "birth": 19.0, "image": "libdbgshim.dylib", "adjacentToAdapter": True,
            "uuid": "a12bd431-bf43-4732-9b51-af3c4a26cd79"}
    trace = {"source": "owned-peer-loader-file", "adapterLifetimeCount": 1, "loaded": {"libdbgshim.dylib": shim}}
    platforms.darwin_adjacent_shim(trace, (80, 19.0), "macos-arm64")
    shim.update(change)
    with pytest.raises(ValueError, match="adjacent stock shim"):
        platforms.darwin_adjacent_shim(trace, (80, 19.0), "macos-arm64")


@pytest.mark.parametrize("remaining", ([82], []))
def test_darwin_cleanup_cannot_borrow_a_drained_group_or_a_different_birth(remaining):
    lineage = {"complete": True, "windowComplete": True, "remaining": [], "unidentifiedPids": [],
               "observed": [{"pid": 80, "birth": 19.0}]}
    family = {"kind": "darwin-session-and-lineage", "observerPid": 79, "group": 80, "birth": 19.0,
              "groupGone": True, "lineage": lineage}
    record = {"peerPid": 80, "peerBirth": 19.0, "groupAtBirth": 80, "sessionAtBirth": 80,
              "processFamily": family}
    negotiation.require_owned_lifetime(record, "candidate negotiation", "macos-arm64")
    if remaining:
        lineage["remaining"] = remaining
    else:
        record["peerBirth"] = 19.1
    with pytest.raises(ValueError, match="original owned lifetime"):
        negotiation.require_owned_lifetime(record, "candidate negotiation", "macos-arm64")


def test_linux_arm_needs_the_same_kernel_retirement_as_linux_x64():
    witness = {"kind": "child-subreaper", "observerPid": 1, "waitStatus": "ECHILD"}
    assert families.family_empty("linux-arm64", witness)
    witness["waitStatus"] = "child-live"
    assert not families.family_empty("linux-arm64", witness)
