from __future__ import annotations

import asyncio
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path, PurePosixPath

import pytest

from . import native_macos_guest_adapter as mac
from . import native_macos_guest_session as session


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


def test_observation_reads_one_bounded_regular_file(tmp_path):
    control = tmp_path / "control"
    control.mkdir()
    raw = b"4" * 4096
    (control / "target.pid").write_bytes(raw)

    assert asyncio.run(mac._observe(control, "target.pid")) == raw

    (control / "oversize.pid").write_bytes(raw + b"5")
    with pytest.raises(ValueError, match="Unexpected guest observation file"):
        asyncio.run(mac._observe(control, "oversize.pid"))

    (control / "directory.pid").mkdir()
    with pytest.raises(ValueError, match="Unexpected guest observation file"):
        asyncio.run(mac._observe(control, "directory.pid"))


def test_observation_refuses_a_link_or_nested_name(tmp_path):
    control = tmp_path / "control"
    control.mkdir()
    (control / "real.pid").write_bytes(b"4031 4030\n")
    try:
        (control / "link.pid").symlink_to(control / "real.pid")
    except (OSError, NotImplementedError):
        pytest.skip("requires local symbolic link creation")
    with pytest.raises(ValueError, match="Unexpected guest observation file"):
        asyncio.run(mac._observe(control, "link.pid"))
    for name in ("", ".", "..", "../real.pid", "nested/real.pid"):
        with pytest.raises(ValueError, match="Unexpected guest observation name"):
            asyncio.run(mac._observe(control, name))


@pytest.mark.parametrize("mode", ["timeout", "cancel", "spawn-error"])
def test_interrupted_observation_retires_its_local_ssh(tmp_path, monkeypatch, mode):
    g = guest(tmp_path)
    observer = mac._Observer(g, tmp_path, tmp_path / "control", None, g.debugger)
    real = mac._timeout
    failure = OSError("could not start the connector")

    async def drive():
        waiting = asyncio.get_running_loop().create_future()

        class Connector:
            returncode = None
            stdout = None

            def kill(self):
                self.returncode = -1

            async def wait(self):
                if self.returncode is None:
                    waiting.set_result(None)
                    await asyncio.Event().wait()
                return self.returncode

        connector = Connector()

        async def spawn(*args, **kwargs):
            if mode == "spawn-error":
                raise failure
            return connector

        monkeypatch.setattr(mac, "_start", spawn)
        monkeypatch.setattr(mac, "_timeout", lambda seconds: real(
            0 if mode == "timeout" and seconds == 12 else seconds))
        pending = asyncio.create_task(observer.command("admitted-files", mac._PREFLIGHT))
        expected = {"timeout": TimeoutError, "cancel": asyncio.CancelledError, "spawn-error": OSError}
        async with real(1):
            if mode != "timeout":
                done, _ = await asyncio.wait((waiting, pending), return_when=asyncio.FIRST_COMPLETED)
                if pending not in done:
                    pending.cancel()
            await asyncio.wait((pending,))
        with pytest.raises(expected[mode]) as captured:
            pending.result()
        if mode == "spawn-error":
            assert captured.value is failure
        else:
            assert connector.returncode == -1
            assert (tmp_path / "001-admitted-files.exit").read_bytes() == b"-1\n"

    asyncio.run(drive())


@pytest.mark.parametrize(("fault", "journey_fails"), [
    ("finish", True), ("target.ssh-exit", True), ("target.ssh-exit", False), ("target-timeout", True),
])
def test_supervisor_cleanup_continues_after_target_error(tmp_path, monkeypatch, fault, journey_fails):
    g, evidence = guest(tmp_path), tmp_path / "evidence"
    primary = ValueError("original journey failed")
    save = mac._save
    real = mac._timeout

    async def prepare(observer, expected):
        observer.environment = ()

    async def bind(observer, role, argv):
        return role

    async def images(*args):
        pass

    async def drive():
        class Process:
            returncode = 0
            closed = False
            killed = False
            stdout = None

            def close(self):
                self.closed = True

            def kill(self):
                self.killed = True

            async def wait(self):
                if self.returncode is None:
                    await asyncio.Event().wait()
                return self.returncode

        def shrink(seconds):
            return real(0 if seconds in (5, 12) else seconds)

        target, peer = Process(), Process()
        if fault == "target-timeout":
            target.returncode = None
            monkeypatch.setattr(mac, "_timeout", shrink)
            monkeypatch.setattr(session, "_timeout", shrink)
        peer.stdout = asyncio.StreamReader()
        peer.stdout.feed_eof()
        peer.stdin = peer

        async def start(*args, **kwargs):
            return peer if kwargs.get("stdin") == asyncio.subprocess.PIPE else target

        async def exercise(**kwargs):
            if journey_fails:
                raise primary
            return {}

        def save_with_error(path, raw):
            if path.name == fault:
                raise OSError(f"unwritable {fault}")
            save(path, raw)

        monkeypatch.setattr(mac, "_start", start)
        monkeypatch.setattr(mac._Observer, "prepare", prepare)
        monkeypatch.setattr(mac._Observer, "bind", bind)
        monkeypatch.setattr(mac._Observer, "images", images)
        monkeypatch.setattr(mac, "run_session", exercise)
        monkeypatch.setattr(mac, "_save", save_with_error)
        with pytest.raises(ValueError if journey_fails else OSError) as captured:
            await mac.run_guest(guest=g, evidence=evidence, expected_host_sha256="a" * 64)
        if journey_fails:
            assert captured.value is primary
            if fault == "target-timeout":
                assert target.killed
                assert any("target SSH supervisor exit" in note and "TimeoutError" in note for note in primary.__notes__)
                assert any("after kill" in note and "TimeoutError" in note for note in primary.__notes__)
            else:
                assert any(f"unwritable {fault}" in note for note in primary.__notes__)
        assert peer.closed
        assert (evidence / "observer" / "peer.ssh-exit").read_bytes() == b"0\n"

    asyncio.run(drive())
