"""Data-only checks for the shared installed-pair setup.

Nothing here builds the candidate, downloads the stock adapter or starts a peer. Each
case feeds a recorded shape to one helper, or points a helper at a temporary file, so the
packaging, admission and environment rules are exercised without an installed run.
"""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
import zipfile
from pathlib import Path

import pytest

from tests import native_installed_pair as pair


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ── owned paths ──────────────────────────────────────────────────────────


def test_owned_paths_are_distinct_and_named_for_this_run(monkeypatch, tmp_path):
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    scratch = pair.owned_scratch("037-lifecycle", "linux-x64", 7, 2)
    archive = pair.owned_evidence("037-lifecycle", "linux-x64", 7, 2)
    assert scratch != archive
    assert scratch.name == "ncd-037-lifecycle-linux-x64-7-2"
    assert archive.name == "ncd-037-lifecycle-evidence-linux-x64-7-2"
    assert scratch.parent == archive.parent == tmp_path.resolve()


def test_a_runner_without_a_temporary_directory_is_refused(monkeypatch):
    monkeypatch.delenv("RUNNER_TEMP", raising=False)
    with pytest.raises(ValueError, match="no temporary directory"):
        pair.owned_scratch("037-lifecycle", "linux-x64", 1, 1)


# ── admission ────────────────────────────────────────────────────────────


HOSTED = {
    "GITHUB_ACTIONS": "true",
    "GITHUB_RUN_ID": "77",
    "GITHUB_RUN_ATTEMPT": "2",
    "GITHUB_REPOSITORY": "thebtf/netcoredbg-mcp",
    "RUNNER_ENVIRONMENT": "github-hosted",
    "RUNNER_OS": "Linux",
    "RUNNER_ARCH": "X64",
    "ImageOS": "ubuntu24",
    "ImageVersion": "20261203.1",
}


def admitted(monkeypatch, tmp_path, **overrides):
    for key in list(HOSTED):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(pair.os, "environ", {**HOSTED, **overrides})
    monkeypatch.setattr(pair.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(pair.sys, "platform", "linux")
    monkeypatch.setattr(pair.subprocess, "check_output", lambda *a, **k: "a" * 40 + "\n")
    return pair.admission(
        "NCD-037",
        "linux-x64",
        tmp_path,
        "a" * 40,
        run_id=77,
        attempt=2,
        owned_children=2,
    )


def test_fixture_child_receives_only_the_authenticated_windows_markers(monkeypatch):
    monkeypatch.setattr(pair.sys, "platform", "win32")
    monkeypatch.setattr(pair.os, "environ", {**HOSTED, "GITHUB_TOKEN": "must-not-cross"})
    private = {"PATH": "private"}
    markers = {key: HOSTED[key] for key in ("GITHUB_ACTIONS", "RUNNER_ENVIRONMENT", "GITHUB_REPOSITORY")}

    assert pair.hosted_windows_fixture_environment(private) == {**private, **markers}
    assert private == {"PATH": "private"}

    monkeypatch.setitem(pair.os.environ, "RUNNER_ENVIRONMENT", "self-hosted")
    with pytest.raises(ValueError, match="isolated hosted Windows"):
        pair.hosted_windows_fixture_environment({**private, **markers})


def test_admission_accepts_the_native_arm64_runner(monkeypatch, tmp_path):
    monkeypatch.setattr(pair.os, "environ", {**HOSTED, "RUNNER_ARCH": "ARM64"})
    monkeypatch.setattr(pair.platform, "machine", lambda: "aarch64")
    monkeypatch.setattr(pair.sys, "platform", "linux")
    monkeypatch.setattr(pair.subprocess, "check_output", lambda *a, **k: "a" * 40 + "\n")
    stamp = pair.admission("NCD-044", "linux-arm64", tmp_path, "a" * 40,
                           run_id=77, attempt=2, owned_children=3)
    assert stamp["platform"] == "linux-arm64" and stamp["runnerArch"] == "ARM64"


def test_admission_accepts_the_matching_hosted_run(monkeypatch, tmp_path):
    stamp = admitted(monkeypatch, tmp_path)
    assert stamp["sourceSha"] == "a" * 40
    assert stamp["runnerImage"] == "ubuntu24:20261203.1"
    assert stamp["ownedChildren"] == 2
    assert stamp["card"] == "NCD-037"


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"RUNNER_ENVIRONMENT": "self-hosted"}, "isolated GitHub-hosted runner"),
        ({"GITHUB_REPOSITORY": "other/netcoredbg-mcp"}, "does not belong"),
        ({"RUNNER_OS": "Windows"}, "the runner is not Linux"),
        ({"RUNNER_ARCH": "ARM64"}, "the runner is not x64"),
        ({"GITHUB_RUN_ID": "78"}, "run id is not this hosted run"),
        ({"GITHUB_RUN_ATTEMPT": "3"}, "attempt is not this hosted attempt"),
        ({"ImageOS": "", "ImageVersion": ""}, "image is not reported"),
    ],
)
def test_admission_refuses_a_mismatched_run(monkeypatch, tmp_path, overrides, message):
    with pytest.raises(ValueError, match=message):
        admitted(monkeypatch, tmp_path, **overrides)


def test_admission_refuses_a_checkout_that_is_not_the_run_source(monkeypatch, tmp_path):
    monkeypatch.setattr(pair.os, "environ", dict(HOSTED))
    monkeypatch.setattr(pair.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(pair.sys, "platform", "linux")
    monkeypatch.setattr(pair.subprocess, "check_output", lambda *a, **k: "b" * 40 + "\n")
    with pytest.raises(ValueError, match="not the run source"):
        pair.admission(
            "NCD-037",
            "linux-x64",
            tmp_path,
            "a" * 40,
            run_id=77,
            attempt=2,
            owned_children=2,
        )


def test_admission_refuses_an_unsupported_platform(monkeypatch, tmp_path):
    monkeypatch.setattr(pair.os, "environ", dict(HOSTED))
    with pytest.raises(ValueError, match="unsupported native platform"):
        pair.admission(
            "NCD-037",
            "macos-arm64",
            tmp_path,
            "a" * 40,
            run_id=77,
            attempt=2,
            owned_children=2,
        )


def test_admission_refuses_a_missing_run_identity(monkeypatch, tmp_path):
    monkeypatch.setattr(pair.os, "environ", dict(HOSTED))
    with pytest.raises(ValueError, match="missing run identity"):
        pair.admission(
            "NCD-037",
            "linux-x64",
            tmp_path,
            "a" * 40,
            run_id=0,
            attempt=2,
            owned_children=2,
        )


# ── artifacts ────────────────────────────────────────────────────────────


def test_save_refuses_to_overwrite_an_existing_artifact(tmp_path):
    target = tmp_path / "summary.json"
    pair.save(target, {"first": 1})
    with pytest.raises(FileExistsError):
        pair.save(target, {"second": 2})
    assert json.loads(target.read_text(encoding="utf-8")) == {"first": 1}


def test_save_refuses_an_artifact_beyond_the_size_bound(monkeypatch, tmp_path):
    monkeypatch.setattr(pair, "MAX_ARTIFACT_BYTES", 16)
    with pytest.raises(ValueError, match="exceeds the artifact size bound"):
        pair.save(tmp_path / "big.json", {"padding": "x" * 64})


def test_tail_text_reports_the_end_and_the_size(tmp_path):
    stream = tmp_path / "peer.stderr"
    stream.write_bytes(b"x" * 32 + b"tail")
    found = pair.tail_text(stream, limit=4)
    assert found == {"bytes": 36, "tail": "tail"}


def test_tail_text_refuses_a_missing_stream(tmp_path):
    with pytest.raises(ValueError, match="missing diagnostic stream"):
        pair.tail_text(tmp_path / "absent.stderr")


# ── candidate package ────────────────────────────────────────────────────


@pytest.mark.parametrize("platform_key", ("linux-x64", "linux-arm64"))
def test_linux_package_preserves_published_executables(monkeypatch, tmp_path, platform_key):
    from types import SimpleNamespace

    scratch = tmp_path / "work"
    scratch.mkdir()
    host = pair.HOSTS["linux-x64"]
    modes = {host: 0o100755, "native-helper": 0o104750, "coreclr.dll": 0o100640}
    stat_path = Path.stat

    def published_stat(path, **kwargs):
        if path.parent == scratch / "bundle" and path.name in modes:
            return SimpleNamespace(st_mode=modes[path.name])
        return stat_path(path, **kwargs)

    def fake_command(argv, cwd, timeout):
        assert argv[0] == "dotnet"
        target = Path(argv[argv.index("-o") + 1])
        target.mkdir(parents=True)
        for name in modes:
            (target / name).write_bytes(name.encode())

    monkeypatch.setattr(Path, "stat", published_stat)
    monkeypatch.setattr(pair, "command", fake_command)
    package = pair.build(platform_key, tmp_path, scratch)
    with zipfile.ZipFile(package) as archive:
        assert {entry.filename: (entry.create_system, entry.external_attr >> 16)
                for entry in archive.infolist()} == {
                    host: (3, 0o100755), "native-helper": (3, 0o100750), "coreclr.dll": (3, 0o100644),
                }
    installed = pair.unpack(package, tmp_path / "install", host)
    assert (installed.parent / "native-helper").read_bytes() == b"native-helper"
    if pair.os.name != "nt":
        assert (installed.parent / "native-helper").stat().st_mode & 0o777 == 0o750
        assert (installed.parent / "coreclr.dll").stat().st_mode & 0o111 == 0


def test_build_refuses_a_build_output_that_already_exists(monkeypatch, tmp_path):
    scratch = tmp_path / "work"
    scratch.mkdir()
    (scratch / "bundle").mkdir()
    with pytest.raises(ValueError, match="already exists"):
        pair.build("linux-x64", tmp_path, scratch)


def test_build_refuses_a_build_without_the_candidate_host(monkeypatch, tmp_path):
    scratch = tmp_path / "work"
    scratch.mkdir()
    monkeypatch.setattr(pair, "command", lambda argv, cwd, timeout: None)
    with pytest.raises(ValueError, match="produced no"):
        pair.build("linux-x64", tmp_path, scratch)


def test_unpack_refuses_a_member_that_escapes_the_install(tmp_path):
    package = tmp_path / "native.zip"
    with zipfile.ZipFile(package, "x") as archive:
        archive.writestr("../escape.txt", b"outside")
    with pytest.raises(ValueError, match="invalid native package path"):
        pair.unpack(package, tmp_path / "install", pair.HOSTS["linux-x64"])
    assert not (tmp_path / "escape.txt").exists()


def test_unpack_refuses_a_symbolic_link_member(tmp_path):
    package = tmp_path / "native.zip"
    with zipfile.ZipFile(package, "x") as archive:
        info = zipfile.ZipInfo("NetCoreDbg.Mcp.Stateless")
        info.external_attr = 0o120777 << 16
        archive.writestr(info, b"/etc/passwd")
    with pytest.raises(ValueError, match="unexpected link"):
        pair.unpack(package, tmp_path / "install", pair.HOSTS["linux-x64"])


def test_unpack_refuses_a_nonexecutable_launch_helper(tmp_path):
    package = tmp_path / "native.zip"
    with zipfile.ZipFile(package, "x") as archive:
        archive.writestr(pair.HOSTS["linux-x64"], b"host")
        info = zipfile.ZipInfo(pair.LINUX_LAUNCH_HELPER)
        info.external_attr = 0o100644 << 16
        archive.writestr(info, b"helper")
    root = tmp_path / "install"
    with pytest.raises(ValueError, match="regular mode-755 member"):
        pair.unpack(package, root, pair.HOSTS["linux-x64"])
    assert not (root / pair.LINUX_LAUNCH_HELPER).exists()


@pytest.mark.parametrize("bad_name", (None, "duplicate", "unexecutable", "nested"))
def test_qualification_install_requires_both_exact_linux_helper_entries(tmp_path, bad_name):
    if bad_name is None and pair.os.name == "nt":
        pytest.skip("POSIX executable permissions require a POSIX filesystem")
    host = pair.HOSTS["linux-x64"]
    launch, stdout = pair.LINUX_HELPERS
    package = tmp_path / "native.zip"
    with zipfile.ZipFile(package, "x") as archive:
        members = [(host, 0o100755), (launch, 0o100755)]
        if bad_name is None:
            members.append((stdout, 0o100755))
        elif bad_name == "duplicate":
            members += [(stdout, 0o100755), ("./" + stdout, 0o100755)]
        elif bad_name == "unexecutable":
            members.append((stdout, 0o100644))
        elif bad_name == "nested":
            members.append(("sub/" + stdout, 0o100755))
        for name, mode in members:
            entry = zipfile.ZipInfo(name)
            entry.create_system = 3
            entry.external_attr = mode << 16
            archive.writestr(entry, name.encode())
    install = tmp_path / "installed"
    if bad_name is None:
        pair.unpack(package, install, host, require_linux_helpers=True)
        assert {name: (install / name).stat().st_mode & 0o7777 for name in pair.LINUX_HELPERS} == {
            launch: 0o755, stdout: 0o755,
        }
    else:
        with pytest.raises(ValueError, match="regular mode-755 member"):
            pair.unpack(package, install, host, require_linux_helpers=True)
        assert not (install / stdout).exists()


@pytest.mark.parametrize("mutation", (None, "missing", "ambiguous", "changed"))
def test_qualification_member_hashes_bind_the_exact_install(tmp_path, mutation):
    names = ("NetCoreDbg.Mcp.Stateless.dll", "YamlDotNet.dll", "coreclr.dll")
    package, install = tmp_path / "native.zip", tmp_path / "installed"
    install.mkdir()
    with zipfile.ZipFile(package, "x") as archive:
        members = names[:-1] if mutation == "missing" else names
        if mutation == "ambiguous":
            members += ("sub/coreclr.dll",)
        for name in members:
            entry = zipfile.ZipInfo(name)
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, name.encode())
        for name in names:
            (install / name).write_bytes(name.encode())
    if mutation == "changed":
        (install / "YamlDotNet.dll").write_bytes(b"different installed bytes")
    if mutation is None:
        assert pair.qualification_package_members(package, install, "windows-x64") == {
            name: sha256(name.encode()) for name in names
        }
    else:
        with pytest.raises(ValueError, match="qualification ZIP"):
            pair.qualification_package_members(package, install, "windows-x64")


def test_unpack_refuses_an_install_that_already_exists(tmp_path):
    root = tmp_path / "install"
    root.mkdir()
    with pytest.raises(ValueError, match="already exists"):
        pair.unpack(tmp_path / "native.zip", root, pair.HOSTS["linux-x64"])


def test_unpack_returns_the_extracted_host(tmp_path):
    host = pair.HOSTS["linux-x64"]
    package = tmp_path / "native.zip"
    with zipfile.ZipFile(package, "x") as archive:
        archive.writestr(host, b"host-bytes")
    installed = pair.unpack(package, tmp_path / "install", host)
    assert installed.read_bytes() == b"host-bytes"
    assert pair.packaged_host_sha(package, host) == sha256(b"host-bytes")
    assert pair.sha256(installed) == pair.packaged_host_sha(package, host)


# ── stock adapter ───────────────────────────────────────────────────────


def stock_bytes(platform_key: str, payload: bytes) -> bytes:
    stream = io.BytesIO()
    if platform_key.startswith("linux-"):
        with tarfile.open(fileobj=stream, mode="w:gz") as archive:
            info = tarfile.TarInfo(pair.STOCK[platform_key][2])
            info.size = len(payload)
            info.mode = 0o755
            archive.addfile(info, io.BytesIO(payload))
    else:
        with zipfile.ZipFile(stream, "w") as archive:
            archive.writestr(pair.STOCK[platform_key][2], payload)
    return stream.getvalue()


@pytest.mark.parametrize("platform_key", sorted(pair.STOCK))
def test_stock_adapter_verifies_the_archive_digest(monkeypatch, tmp_path, platform_key):
    payload = stock_bytes(platform_key, b"adapter")
    name, _, executable = pair.STOCK[platform_key]
    monkeypatch.setitem(pair.STOCK, platform_key, (name, sha256(payload), executable))
    monkeypatch.setattr(pair.urllib.request, "urlopen", lambda url, timeout: io.BytesIO(payload))
    work = tmp_path / "work"
    work.mkdir()
    adapter = pair.stock_adapter(platform_key, work)
    assert adapter.read_bytes() == b"adapter"
    assert adapter.name == executable


def test_stock_adapter_refuses_an_unrecognized_archive(monkeypatch, tmp_path):
    payload = stock_bytes("windows-x64", b"adapter")
    monkeypatch.setattr(pair.urllib.request, "urlopen", lambda url, timeout: io.BytesIO(payload))
    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises(ValueError, match="archive digest differs"):
        pair.stock_adapter("windows-x64", work)


# ── peer environment ────────────────────────────────────────────────────


def test_the_peer_environment_carries_no_shared_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path / "shared"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "shared" / "appdata"))
    executable = tmp_path / "install" / pair.HOSTS["windows-x64"]
    executable.parent.mkdir()
    executable.write_bytes(b"")
    env = pair.environment(tmp_path / "workspace", executable, tmp_path / "debugger")
    for name in ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "TEMP", "TMP"):
        assert env[name] == str(tmp_path / "workspace"), f"{name} leaked a shared location"
    assert env["PATH"].split(pair.os.pathsep)[0] == str(executable.parent)
    assert env["NETCOREDBG_PATH"] == str(tmp_path / "debugger")
    assert env["DOTNET_ADD_GLOBAL_TOOLS_TO_PATH"] == "false"


def test_python_on_the_candidate_path_is_refused(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    executable = tmp_path / "install" / "host"
    executable.parent.mkdir()
    executable.write_bytes(b"")
    python = executable.parent / ("python.exe" if pair.os.name == "nt" else "python")
    python.write_bytes(b"")
    env = pair.environment(tmp_path / "workspace", executable, tmp_path / "debugger")
    with pytest.raises(ValueError, match="exposes Python"):
        pair.require_no_python(env)


def test_a_clean_candidate_path_is_accepted(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    executable = tmp_path / "install" / "host"
    executable.parent.mkdir()
    executable.write_bytes(b"")
    env = pair.environment(tmp_path / "workspace", executable, tmp_path / "debugger")
    directories = pair.require_no_python(env)
    assert str(executable.parent) in directories


# ── the caller interface ────────────────────────────────────────────────


def test_the_shared_module_publishes_the_agreed_caller_interface():
    """A driver cutting over calls these names; a rename here is a breaking change."""
    for name in pair.__all__:
        assert hasattr(pair, name), f"{name} is advertised but absent"
    for name in (
        "admission",
        "build",
        "command",
        "environment",
        "owned_evidence",
        "owned_scratch",
        "packaged_host_sha",
        "require_no_python",
        "runner_temp",
        "save",
        "sha256",
        "stock_adapter",
        "tail_text",
        "unpack",
    ):
        assert callable(getattr(pair, name)), f"{name} is advertised but not callable"


def test_the_two_diagnostics_name_their_own_paths_from_one_helper(monkeypatch, tmp_path):
    """The label, not the module, decides which card owns a run's scratch and archive."""
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    ours = pair.owned_scratch("037-lifecycle", "linux-x64", 5, 1)
    theirs = pair.owned_scratch("043-content", "linux-x64", 5, 1)
    assert ours != theirs
    assert {ours.name, theirs.name} == {
        "ncd-037-lifecycle-linux-x64-5-1",
        "ncd-043-content-linux-x64-5-1",
    }
