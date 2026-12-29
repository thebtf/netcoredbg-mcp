"""Check the NCD-010 receipt binds the exact uploaded package and its two traces."""

import io
import json
import tarfile
from pathlib import Path

import pytest

from tests import native_posix_qualification as qualification

SHA = "a" * 40
ARCHIVE_SHA = "sha256:" + "d" * 64
UPLOAD_SHA = "e" * 64


@pytest.mark.parametrize(('pid', 'ticks'), [(4647, 103278), (4194304, 99999999)])
def test_attach_retains_a_complete_linux_adapter_socket_name(tmp_path, monkeypatch, pid, ticks):
    from tests.native_lifecycle_launch import child_environment

    project = tmp_path / 'project'
    program = project / 'bin/Debug/net8.0/NativePauseApp.dll'
    program.parent.mkdir(parents=True)
    program.touch()
    evidence = tmp_path / 'evidence'
    evidence.mkdir()
    temporary = qualification.tempfile.TemporaryDirectory

    def private_dir(*, prefix, dir):
        assert dir == '/tmp'
        return temporary(prefix=prefix, dir=tmp_path)

    async def receiver(inputs):
        env = child_environment(inputs.root, inputs.entry, inputs.debugger, None)
        scratch = Path(env['TMPDIR']).relative_to(tmp_path)
        path = f'/tmp/{scratch.as_posix()}/netcoredbg-clr-{"a" * 32}/dotnet-diagnostic-{pid}-{ticks}-socket'
        assert len(path.encode()) <= 107, path
        (inputs.output / 'receiver.json').write_text(json.dumps(path), encoding='utf-8')
        return {'provenance': {'entrySha256': SHA, 'debuggerSha256': qualification.sha256(program)},
                'attach': {'route': 'attached'}, 'eof': {'exit_code': 0}}

    monkeypatch.setattr(qualification.tempfile, 'TemporaryDirectory', private_dir)
    monkeypatch.setattr(qualification, 'observe', receiver)
    receipt = {'host': str(program), 'hostSha256': SHA, 'sourceSha': SHA, 'project': str(project / 'App.csproj')}
    qualification.attach_evidence('linux-arm64', receipt, program, evidence)
    assert json.loads((evidence / 'attach/receiver.json').read_bytes()).endswith(f'-{pid}-{ticks}-socket')


def test_latest_metadata_uses_the_retained_api_response_without_a_second_request(tmp_path, monkeypatch):
    source = tmp_path / "api.json"
    original = b'{"tag_name":"3.2.0-1092","id":1,"draft":false,"prerelease":false,"assets":[]}\n'
    source.write_bytes(original)

    def rate_limited(*args, **kwargs):
        pytest.fail("The installed observer unexpectedly repeated the release query")

    monkeypatch.setattr(qualification.provision.urllib.request, "urlopen", rate_limited)
    release = qualification.provision.live_latest(tmp_path, source=source)

    assert release == {"tag_name": "3.2.0-1092", "id": 1, "assets": []}
    assert (tmp_path / "samsung-latest.json").read_bytes() == original


def member(name):
    return f"payload of {name}".encode()


def write_package(path: Path, label: str, *, names=None, prefix="./"):
    names = qualification.package_members(label) if names is None else names
    with tarfile.open(path, "w:gz") as archive:
        for name in ("NetCoreDbg.Mcp.Stateless", *names):
            info = tarfile.TarInfo(prefix + name)
            data = member(name)
            info.size, info.mode = len(data), 0o644
            archive.addfile(info, io.BytesIO(data))
    return path


def launch_actual():
    routes = {"emitted": {"launchMarkers": ["from-tool", "from-profile"], "remaining": []}}
    return {"ownedCleanup": True, "observed": "installed launch observed",
            "reference": {"routes": routes}, "actual": {"routes": routes}}


def attach_actual(**overrides):
    attach = {
        "route": "attached",
        "target": {"pid": 4242, "birth": 1.0},
        "before": {"pid": 4242, "startedUnixMs": 1000, "debuggerAttached": False},
        "duringAttach": {"pid": 4242, "startedUnixMs": 1000, "debuggerAttached": True},
        "afterPassiveStop": {"pid": 4242, "startedUnixMs": 1000, "debuggerAttached": False},
        "managedTransition": "observed-detached",
        "adapterExitedBeforeTarget": True,
        "targetExit": {"code": 0, "forcedByObserver": False},
        "eof": {"exit_code": 0, "remaining": 0},
    }
    attach.update(overrides)
    return attach


def trace(case, *, package_sha, actual):
    return {"card": "NCD-010", "sourceSha": SHA, "platform": "linux-arm64", "packageSha256": package_sha,
            "records": [{"id": case, "observed": f"{case} observed",
                         "request": {"install": "package"}, "reference": {"route": "native"},
                         "actual": actual}]}


def actual_for(case):
    if case == "AC-010-1":
        return {"launch": launch_actual(), "attach": attach_actual()}
    return {"frozen-cold": "selected-latest-asset", "frozen-path": "selected-pinned-path",
            "native-path": "selected-pinned-path"}


@pytest.fixture
def capture_root(tmp_path, monkeypatch):
    root = tmp_path / "install-7-1"
    evidence = root / "evidence"
    (evidence / "traces").mkdir(parents=True)
    package = write_package(root / "candidate.tar.gz", "linux-arm64")
    host = root / "NetCoreDbg.Mcp.Stateless"
    host.write_bytes(member("apphost"))
    digest = qualification.sha256(package)
    (evidence / "inputs.json").write_text(json.dumps({
        "platform": "linux-arm64", "sourceSha": SHA, "package": str(package),
        "packageSha256": digest, "host": str(host), "hostSha256": qualification.sha256(host)}),
        encoding="utf-8")
    (evidence / "qualification.json").write_text(json.dumps({"ownedCleanup": True,
        "platform": "linux-arm64", "sourceSha": SHA, "packageSha256": digest, "card": "NCD-010",
        "runId": 7, "attempt": 1, "packageMembers": qualification.member_digests(package, "linux-arm64")}),
        encoding="utf-8")
    for case in qualification.CASES:
        (evidence / "traces" / f"{case}.json").write_text(
            json.dumps(trace(case, package_sha=digest, actual=actual_for(case))), encoding="utf-8")
    monkeypatch.setattr(qualification, "admit", lambda label: root)
    monkeypatch.setenv("GITHUB_SHA", SHA)
    monkeypatch.setenv("GITHUB_RUN_ID", "7")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    return root, digest


def rewrite_case(root: Path, case: str, payload: dict) -> None:
    (Path(root) / "evidence/traces" / f"{case}.json").write_text(json.dumps(payload), encoding="utf-8")


@pytest.mark.parametrize("platform", qualification.PLATFORMS)
def test_package_members_match_the_assembled_package_contract(platform):
    members = qualification.package_members(platform)
    assert "NetCoreDbg.Mcp.Stateless" not in members
    assert {"NetCoreDbg.Mcp.Stateless.dll", "YamlDotNet.dll"} <= set(members)
    if platform.startswith("linux-"):
        assert {"libcoreclr.so", *qualification.LINUX_HELPERS} <= set(members)
        assert "libcoreclr.dylib" not in members
    else:
        assert "libcoreclr.dylib" in members and "libcoreclr.so" not in members
    companion = [name for name in members if name.startswith(qualification.INTEL_COMPANION + "/")]
    expected = [f"{qualification.INTEL_COMPANION}/netcoredbg",
                f"{qualification.INTEL_COMPANION}/libdbgshim.dylib"]
    assert companion == (expected if platform == "macos-x64" else [])


def test_member_digests_read_each_member_from_the_received_archive(tmp_path):
    package = write_package(tmp_path / "candidate.tar.gz", "macos-x64")
    digests = qualification.member_digests(package, "macos-x64")
    assert set(digests) == set(qualification.package_members("macos-x64"))
    assert all(len(value) == 64 for value in digests.values())


def test_member_digests_refuse_a_missing_or_duplicated_member(tmp_path):
    required = qualification.package_members("linux-arm64")
    missing = write_package(tmp_path / "missing.tar.gz", "linux-arm64", names=required[:-1])
    with pytest.raises(ValueError, match="entries named"):
        qualification.member_digests(missing, "linux-arm64")


def test_receipt_names_the_exact_package_and_its_two_traces(capture_root):
    root, digest = capture_root
    receipt = qualification.receipt("linux-arm64", 913, ARCHIVE_SHA, digest)
    artifact = "NCD-010-linux-arm64-7-1"
    assert receipt["packageArtifact"] == f"package-{artifact}"
    assert receipt["packageFile"] == "candidate.tar.gz"
    assert receipt["packageArchiveSha256"] == digest
    assert receipt["archiveSha256"] == ARCHIVE_SHA.removeprefix("sha256:")
    assert receipt["artifact"] == artifact
    assert set(receipt["packageMembers"]) == set(qualification.package_members("linux-arm64"))
    assert [case["id"] for case in receipt["cases"]] == list(qualification.CASES)
    assert [case["source"] for case in receipt["cases"]] == ["traces/AC-010-1.json", "traces/AC-010-2.json"]
    assert all(case["status"] == "PRODUCT_WORKS" for case in receipt["cases"])


def test_receipt_refuses_evidence_without_an_observed_original_lifetime(capture_root):
    root, digest = capture_root
    broken = trace("AC-010-1", package_sha=digest,
                   actual={"launch": launch_actual(), "attach": attach_actual(
                       before={"pid": 4242, "debuggerAttached": True})})
    rewrite_case(root, "AC-010-1", broken)
    with pytest.raises(ValueError, match="detached, attached, detached"):
        qualification.receipt("linux-arm64", 913, ARCHIVE_SHA, digest)


def test_receipt_refuses_an_attach_that_never_survived_the_adapter(capture_root):
    root, digest = capture_root
    broken = trace("AC-010-1", package_sha=digest,
                   actual={"launch": launch_actual(), "attach": attach_actual(adapterExitedBeforeTarget=False)})
    rewrite_case(root, "AC-010-1", broken)
    with pytest.raises(ValueError, match="did not retire"):
        qualification.receipt("linux-arm64", 913, ARCHIVE_SHA, digest)


def test_receipt_refuses_same_pid_at_a_different_birth(capture_root):
    root, digest = capture_root
    case = "AC-010-1"
    attach = attach_actual(afterPassiveStop={"pid": 4242, "startedUnixMs": 2000, "debuggerAttached": False})
    rewrite_case(root, case, trace(case, package_sha=digest, actual={"launch": launch_actual(), "attach": attach}))
    with pytest.raises(ValueError, match="one original lifetime"):
        qualification.receipt("linux-arm64", 913, ARCHIVE_SHA, digest)


def test_mac_attach_requires_the_same_package_handoff_observation():
    actual = {"launch": launch_actual(), "attach": attach_actual()}
    with pytest.raises(ValueError, match="original target exit"):
        qualification.require_attach_actual("macos-arm64", actual)
    actual["handoff"] = {"verdict": qualification.handoff.WITNESSED}
    qualification.require_attach_actual("macos-arm64", actual)


def test_receipt_refuses_an_explicit_setup_route_that_was_not_run(capture_root):
    root, digest = capture_root
    case = "AC-010-2"
    routes = {**actual_for(case), "frozen-path": "not-run-stock-unavailable"}
    rewrite_case(root, case, trace(case, package_sha=digest, actual=routes))
    with pytest.raises(ValueError, match="frozen PATH selection"):
        qualification.receipt("linux-arm64", 913, ARCHIVE_SHA, digest)


def test_receipt_refuses_a_package_that_changed_after_the_capture(capture_root):
    root, digest = capture_root
    package = Path(json.loads((root / "evidence/inputs.json").read_bytes())["package"])
    write_package(package, "linux-arm64", names=qualification.package_members("linux-arm64")[:-1])
    with pytest.raises(ValueError, match="no longer matches the capture"):
        qualification.receipt("linux-arm64", 913, ARCHIVE_SHA, digest)


def test_receipt_refuses_a_substituted_member_digest(capture_root):
    root, digest = capture_root
    path = root / "evidence/qualification.json"
    record = json.loads(path.read_bytes())
    record["packageMembers"]["NetCoreDbg.Mcp.Stateless.dll"] = "0" * 64
    path.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(ValueError, match="member digests differ"):
        qualification.receipt("linux-arm64", 913, ARCHIVE_SHA, digest)


def test_receipt_refuses_an_unconfirmed_cleanup(capture_root):
    root, digest = capture_root
    (root / "evidence/qualification.json").write_text(json.dumps({"ownedCleanup": False}), encoding="utf-8")
    with pytest.raises(ValueError, match="owned cleanup"):
        qualification.receipt("linux-arm64", 913, ARCHIVE_SHA, digest)


@pytest.mark.parametrize("routes", [
    {"native-path": "selected-pinned-path", "frozen-path": "not-run-stock-unavailable",
     "frozen-cold": "no-matching-latest-asset"},
    {"native-path": "selected-pinned-path", "frozen-path": "selected-pinned-path",
     "frozen-cold": "inconclusive"},
    {"native-path": "unexpected-selection", "frozen-path": "selected-pinned-path",
     "frozen-cold": "selected-latest-asset"},
])
def test_provision_requires_every_route_and_a_real_cold_verdict(routes):
    with pytest.raises(ValueError):
        qualification.provision_assert(routes)


def test_provision_accepts_both_selections_and_a_documented_cold_result():
    qualification.provision_assert({"native-path": "selected-pinned-path",
                                    "frozen-path": "selected-pinned-path",
                                    "frozen-cold": "no-matching-latest-asset"})
