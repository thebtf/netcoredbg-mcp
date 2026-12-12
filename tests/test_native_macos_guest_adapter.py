from __future__ import annotations

import asyncio
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path, PurePosixPath

import pytest

from . import native_macos_guest_adapter as mac


def guest(tmp_path):
    root = PurePosixPath("/private/var/ncd047")
    outside = tmp_path / "share"
    outside.mkdir()
    return mac.MacGuest(
        ssh_alias="admitted-mac-arm",
        architecture="macos-arm64",
        project=mac.GuestProject(outside, root / "project"),
        candidate=root / "installed/NetCoreDbg.Mcp.Stateless",
        debugger=root / "stock/netcoredbg",
        dotnet=root / "runtime/dotnet",
        program=root / "fixtures/NativePauseApp.dll",
    )


def test_invalid_alias_refuses_before_creating_evidence(tmp_path):
    evidence = tmp_path / "evidence"
    with pytest.raises(ValueError, match="provisioned SSH alias"):
        asyncio.run(
            mac.run_guest(
                guest=replace(guest(tmp_path), ssh_alias="-oProxyCommand=anything"),
                expected_host_sha256="a" * 64,
                evidence=evidence,
            )
        )
    assert not evidence.exists()


def test_intel_launch_requires_managed_stock_and_uses_package_companion(tmp_path):
    intel = replace(guest(tmp_path), architecture="macos-x64")
    with pytest.raises(ValueError, match="repo managed layout"):
        mac._layout(intel, tmp_path / "evidence")

    home = intel.project.inside.parent / "home"
    managed = replace(intel, debugger=home / ".netcoredbg-mcp/netcoredbg/netcoredbg/netcoredbg")
    assert mac._layout(managed, tmp_path / "evidence") == (
        home,
        managed.candidate.parent / "intel-net8-debugger-3.1.3-1062/netcoredbg",
    )


def test_no_match_is_not_inferred_from_failed_or_empty_ps(tmp_path, monkeypatch):
    g = guest(tmp_path)
    audit = tmp_path / "evidence"
    audit.mkdir()
    observer = mac._Observer(g, audit, tmp_path / "control", None, g.debugger)

    class Denied:
        async def wait(self):
            return 1

    async def denied(alias, script, pid, **files):
        assert pid == 8433
        files["stderr"].write(b"ps: operation not permitted\n")
        return Denied()

    monkeypatch.setattr(mac, "_start", denied)
    with pytest.raises(ValueError, match="ambiguous absence"):
        asyncio.run(observer.process(8433))
    assert (audit / "001-ps-8433.stderr").read_bytes() == b"ps: operation not permitted\n"


def test_ps_start_is_utc_second_resolution_and_pid_scoped():
    row = b" 8433  8431 S+    Sun Dec 13 02:56:04 2026 /private/var/ncd047/runtime/dotnet\n"
    process = mac._process(row, 8433)
    assert (process.pid, process.parent, process.birth_ms, process.status) == (
        8433,
        8431,
        1797130564000,
        "S+",
    )
    with pytest.raises(ValueError, match="Unscoped"):
        mac._process(row, 8434)


def test_launch_refuses_a_debugger_under_a_different_peer(tmp_path, monkeypatch):
    g = guest(tmp_path)
    observer = mac._Observer(g, tmp_path, tmp_path / "control", None, g.debugger)
    observer.peer = mac._Process(
        401, 400, 1797130500000, "S", (str(g.candidate), "--legacy-compat")
    )
    records = {
        510: mac._Process(510, 509, 1797130502000, "S", ("dotnet", str(g.program))),
        509: mac._Process(509, 508, 1797130501000, "S", (str(g.debugger), "--interpreter=vscode")),
        508: mac._Process(
            508,
            402,
            1797130501000,
            "S",
            (str(g.candidate), "--unix-process-group-proxy", str(g.debugger), "9"),
        ),
        401: observer.peer,
    }

    async def other_peer(pid):
        return records[pid]

    monkeypatch.setattr(observer, "process", other_peer)
    with pytest.raises(ValueError, match="not owned by the exact installed peer"):
        asyncio.run(observer.launch(510, True))


def test_attach_refuses_staged_adapter_with_different_bytes(tmp_path, monkeypatch):
    g = guest(tmp_path)
    control = g.project.outside / "control"
    control.mkdir()
    observer = mac._Observer(g, tmp_path, control, None, g.debugger)
    stage = "/private/tmp/.native-passive-stage-" + "a" * 32 + "/netcoredbg"
    observer.stock_digest = "f" * 64
    observer.peer = mac._Process(
        401, 400, 1797130500000, "S", (str(g.candidate), "--legacy-compat")
    )
    observer.target = mac._Process(
        510, 501, 1797130501000, "S", (str(g.dotnet), "exec", str(g.program))
    )
    records = {
        401: observer.peer,
        510: observer.target,
        523: mac._Process(523, 401, 1797130502000, "S", (stage, "--interpreter=vscode")),
    }

    async def process(pid):
        return records[pid]

    async def children(pid):
        assert pid == observer.peer.pid
        return [523]

    async def digest(label, script, path):
        assert str(path) == stage
        return ("b" * 64 + " *" + stage + "\n").encode()

    monkeypatch.setattr(observer, "process", process)
    monkeypatch.setattr(observer, "children", children)
    monkeypatch.setattr(observer, "command", digest)
    with pytest.raises(ValueError, match="changed bytes"):
        asyncio.run(observer.attach(2))
    assert not (control / "sample-2.request").exists()


def test_target_finish_is_never_written_for_another_pid(tmp_path):
    g = guest(tmp_path)
    control = g.project.outside / "control"
    control.mkdir()
    observer = mac._Observer(g, tmp_path, control, None, g.debugger)
    observer.target = mac._Process(
        510, 501, 1797130502000, "S", (str(g.dotnet), "exec", str(g.program))
    )
    with pytest.raises(ValueError, match="different PID"):
        asyncio.run(observer.target_exit(511))
    assert not (control / "finish").exists()


def test_owned_shell_forwards_stdin_and_preserves_a_nonzero_child_exit(tmp_path):
    shell = Path("/bin/sh")
    if not shell.is_file() or shutil.which("mv") is None:
        pytest.skip("requires a local POSIX shell")
    base = tmp_path / "owned"
    observed = subprocess.run(
        [
            shell,
            "-eu",
            "-c",
            mac._SUPERVISE,
            "n47",
            str(tmp_path),
            str(base),
            str(shell),
            "-c",
            "/bin/cat; exit 7",
        ],
        input=b"fixture request\n",
        capture_output=True,
        timeout=5,
        check=False,
    )
    pid, parent = mac._row(base.with_suffix(".pid").read_bytes())
    assert parent > 1 and pid != parent
    assert observed.stdout == b"fixture request\n"
    assert observed.returncode == mac._row(base.with_suffix(".exit").read_bytes(), pid)[1] == 7
