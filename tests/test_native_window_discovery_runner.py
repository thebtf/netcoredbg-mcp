import asyncio
import os
import sys
from contextlib import asynccontextmanager
from subprocess import CompletedProcess
from unittest.mock import Mock

import pytest

from . import native_window_discovery_runner as runner
from .native_replacement_verify import load
from .native_window_discovery_runner import (
    _confirm_windows_wait,
    fixture_runtime,
    managed,
    private_environment,
)


def test_prepared_discovery_reparks_real_bridge_after_a_failed_restored_cell(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from . import native_ui_qualification_pair as pair
    from . import native_window_fallback_consumer as fallback
    from .test_native_ui_qualification_pair import qualification_inputs

    frozen_profiles = runner.profiles()
    scratch, package, wheel, ref_bridge, fixtures, _ = qualification_inputs(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "profiles", lambda: frozen_profiles)
    for framework in runner.FRAMEWORKS - fixtures.keys():
        dll = scratch / f"{framework}.dll"
        dll.write_bytes(b"owned fixture")
        dll.with_suffix(".exe").write_bytes(b"owned apphost")
        fixtures[framework] = dll
    debugger = scratch / "netcoredbg.exe"
    debugger.write_bytes(b"owned adapter")
    seen = set()
    monkeypatch.setattr(runner, "require_runner", lambda _: None)
    monkeypatch.setattr(fallback, "compare", lambda *_args, **_kwargs: {})

    with pair.prepared_pair("a" * 40, package, wheel, ref_bridge, fixtures) as prepared:
        bridge = prepared.fallback.root / pair.BRIDGE
        parked = prepared.fallback.parked
        primary_bridge = prepared.primary.bridge
        assert parked is not None and primary_bridge is not None
        expected = primary_bridge.read_bytes()

        async def observe(side, framework, paths, _work, _raw, _cleanup, cell):
            _, host, supplied, _, _ = paths
            assert os.environ["PARITY_CARD"] == "NCD-006"
            seen.add((side, framework, cell))
            if side == "reference":
                assert str(host) == prepared.wheel["entry"]
                assert supplied == (ref_bridge if cell == "primary" else None)
            elif cell == "primary":
                assert host == prepared.primary.host and supplied == prepared.primary.bridge
            elif cell == "fallback":
                assert host == prepared.fallback.host and supplied is None and not bridge.exists()
            else:
                assert host == prepared.fallback.host and supplied == bridge
                assert bridge.read_bytes() == expected and not parked.exists()
                raise ValueError("controlled failure while bridge was restored")
            return SimpleNamespace(framework=framework, merge=lambda *_: {})

        monkeypatch.setattr(runner, "capture_side", observe)
        with pytest.raises(ValueError, match="controlled failure while bridge was restored"):
            runner.capture_prepared_discovery(prepared, debugger, scratch / "discovery-evidence")
        origin = load(scratch / "discovery-evidence/raw/identity.json")
        assert (origin["card"], origin["sourceSha"], origin["jobId"]) == (
            "NCD-006", prepared.boundary["sourceSha"], prepared.boundary["jobId"]
        )
        assert len(seen) == 2 * len(runner.FRAMEWORKS) * 2 + 1
        assert not bridge.exists() and parked.read_bytes() == expected
    assert bridge.read_bytes() == expected and not parked.exists()


@pytest.mark.parametrize("major, selected", [(8, "8.0.34"), (10, "10.0.14")])
def test_fixture_runtime_copies_the_requested_release(tmp_path, monkeypatch, major, selected):
    installed = tmp_path / "installed"
    installed.mkdir()
    dotnet = installed / "dotnet.exe"
    dotnet.write_bytes(b"CLI")
    (installed / "sdk").mkdir()
    packs = ("host/fxr", "shared/Microsoft.NETCore.App", "shared/Microsoft.WindowsDesktop.App")
    for component in packs:
        for version in ("8.0.9", "8.0.34", "10.0.3", "10.0.14", "10.0.99-preview"):
            path = installed / component / version
            path.mkdir(parents=True)
            (path / "version").write_text(version, encoding="ascii")
    monkeypatch.setattr(
        runner.subprocess, "run", lambda *args, **kwargs: CompletedProcess(args, 0, stdout=b"")
    )

    runtime = fixture_runtime(dotnet, tmp_path / "isolated", major=major).parent

    actual = {
        file.relative_to(runtime).as_posix(): file.read_text(encoding="ascii")
        for file in runtime.rglob("version")
    }
    assert actual == {f"{pack}/{selected}/version": selected for pack in packs}
    assert not (runtime / "sdk").exists()



@pytest.mark.skipif(os.name != "nt", reason="Windows hosted process manager")
@pytest.mark.parametrize("exit_code", [0, 7])
def test_exit_status_and_descendant_cleanup_come_from_the_process(tmp_path, exit_code, monkeypatch):
    def denied(processes, **_kwargs):
        raise runner.psutil.AccessDenied(processes[0].pid)

    monkeypatch.setattr(runner.psutil, "wait_procs", denied)
    async def run():
        proof = {}
        with (tmp_path / "stderr").open("wb") as stream:
            command = [
                sys.executable,
                "-I",
                "-c",
                f"import sys; sys.stdin.buffer.read(); sys.exit({exit_code})",
            ]

            async def observe():
                async with managed(command, tmp_path, dict(os.environ), stream, proof) as (
                    proc,
                    seen,
                ):
                    owner, = [p for p in seen if p.pid == proc.pid]
                    observed = {owner: {"pid": owner.pid, "birth": owner.create_time()}}
                    alive, snapshot = _confirm_windows_wait([owner], observed)
                    assert alive == [owner] and snapshot[0]["state"] == "running"

            if exit_code:
                with pytest.raises(ValueError, match="did not exit cleanly"):
                    await observe()
            else:
                await observe()
        # A stale PID-based wait result cannot turn a dead original into a leak.
        import psutil
        inventory = {psutil.Process(): {"pid": os.getpid(), "birth": psutil.Process().create_time() - 1}}
        alive, snapshot = _confirm_windows_wait(list(inventory), inventory)
        assert alive == [] and snapshot[0]["state"] == "pid_reused"
        assert (proof["exit_code"], proof["forced"], proof["remaining_observed_processes"]) == (
            exit_code,
            False,
            0,
        )

    asyncio.run(run())


@pytest.mark.skipif(os.name != "nt", reason="Windows process rights")
def test_inaccessible_original_process_stays_unconfirmed(monkeypatch):
    import _winapi

    process = runner.psutil.Process()
    inventory = {process: {"pid": process.pid, "birth": process.create_time()}}

    def denied(*_args):
        raise runner.psutil.AccessDenied(process.pid)

    monkeypatch.setattr(_winapi, "OpenProcess", denied)
    remaining, evidence = asyncio.run(runner.wait_windows_processes([process], inventory, timeout=0))
    assert remaining == [process]
    assert evidence == [{**inventory[process], "state": "unknown", "error": "AccessDenied"}]


@pytest.mark.parametrize("failed_journey", [False, True])
def test_retirement_uses_original_child_when_pid_lookup_changes(monkeypatch, tmp_path, failed_journey):
    from unittest.mock import AsyncMock, call

    owner, child = Mock(pid=21), Mock(pid=22)
    owner.children.return_value = [child]
    for process in (owner, child):
        process.exe.return_value = "peer.exe" if process is owner else "bridge.exe"
        process.create_time.return_value = process.pid * 10
        process.ppid.return_value = 1 if process is owner else owner.pid
    peer = Mock(pid=owner.pid, returncode=None)
    api = Mock(WAIT_OBJECT_0=0, WAIT_TIMEOUT=258)
    api.WaitForSingleObject.return_value = 0
    api.GetExitCodeProcess.side_effect = {101: 0, 102: 7}.__getitem__

    def open_process(access, inherit, pid):
        if pid == child.pid and peer.returncode is not None:
            raise PermissionError(5, "late access denied")
        return 101 if pid == owner.pid else 102

    lookup = {owner.pid: owner, child.pid: child}

    async def communicate():
        peer.returncode = 0
        lookup[child.pid] = Mock(pid=child.pid)
        lookup[child.pid].create_time.return_value = 999
        return b"", b""

    peer.communicate = communicate
    api.OpenProcess.side_effect = open_process
    proof = {}

    async def run():
        with monkeypatch.context() as patch:
            patch.setitem(sys.modules, "_winapi", api)
            patch.setattr(runner.subprocess, "CREATE_NO_WINDOW", 0, raising=False)
            patch.setattr(runner.asyncio, "create_subprocess_exec", AsyncMock(return_value=peer))
            patch.setattr(runner.psutil, "Process", lookup.__getitem__)
            async with managed(["peer.exe"], tmp_path, {}, None, proof):
                if failed_journey:
                    raise ValueError("journey failed")

    if failed_journey:
        with pytest.raises(ValueError, match="journey failed"):
            asyncio.run(run())
    else:
        asyncio.run(run())
    rows = proof["wait_outcomes"]["beforeForcedCleanup"]
    bridge, = [row for row in rows if row["pid"] == child.pid]
    assert (bridge["state"], bridge["birth"], bridge["exit_code"]) == ("exited", 220, 7)
    assert runner.exited_cleanly(proof)
    assert api.CloseHandle.call_args_list.count(call(102)) == 1
    api.TerminateProcess.assert_not_called()


def test_cleanup_rejects_reused_child_pid_and_closes_handle(monkeypatch):
    api = Mock(WAIT_TIMEOUT=258)
    api.OpenProcess.return_value = 102
    api.WaitForSingleObject.return_value = 258
    replacement = Mock(pid=22)
    replacement.create_time.return_value = 999
    monkeypatch.setitem(sys.modules, "_winapi", api)
    monkeypatch.setattr(runner.psutil, "Process", lambda pid: replacement)
    assert not runner._terminate_child(Mock(pid=22), 220)
    api.TerminateProcess.assert_not_called()
    api.CloseHandle.assert_called_once_with(102)


@pytest.mark.parametrize("lifetime", ["original", "missing", "replacement"])
def test_capture_keeps_results_after_stop_only_for_the_original_live_fixture(tmp_path, monkeypatch, lifetime):
    from .native_window_discovery_consumer import Recorder

    fixture_pid, decoy_pid = 41, 42
    original_birth = 1_796_662_505.9253037
    target = Mock(pid=fixture_pid)
    target.create_time.return_value = original_birth + int(lifetime == "replacement")
    target.is_running.return_value = lifetime != "missing"
    peer = Mock(pid=43)
    peer.children.return_value = [] if lifetime == "missing" else [target]
    decoy = Mock(pid=decoy_pid)
    stops = []
    monkeypatch.setenv("PARITY_CARD", "NCD-006")
    monkeypatch.setenv("PARITY_MODE", "qualification")
    monkeypatch.setenv("PARITY_STATE_CASE", "foreground-denial")

    def lookup(pid):
        if pid == peer.pid:
            return peer
        assert pid == fixture_pid
        if not target.is_running():
            raise runner.psutil.NoSuchProcess(pid)
        return target

    @asynccontextmanager
    async def managed_process(*args, decoy_dir=None, **kwargs):
        proof = args[4]
        assert "NATIVE_DISCOVERY_FOREGROUND_GUARD" not in args[2]
        assert "NETCOREDBG_MCP_WINDOW_TRACE" not in args[2]
        process = decoy if decoy_dir is not None else peer
        try:
            yield process, {process}
        finally:
            proof.update(pid=process.pid, exit_code=0, forced=False, remaining_observed_processes=0,
                         images=[str(debugger)] if process == peer else [])

    class Wire:
        frames = []

        async def request(self, method, params):
            if method == "initialize":
                return {"protocolVersion": runner.PROTOCOL}
            assert params == {"name": "stop_debug", "arguments": {}}
            stops.append(params["name"])
            target.is_running.return_value = False
            return {"structuredContent": {"success": True}}

        async def send(self, **kwargs):
            pass

        async def catalog(self, *_):
            return {"ui_hover": {}}, None, None

    result = Recorder("wpf", "candidate", "primary")

    async def journey(wire, fixture, oracle, decoy_dir, framework, side):
        runner.save(oracle / "observation.json", {"pid": fixture_pid, "processStartTicks": "639322593059253035"})
        runner.save(decoy_dir / "decoy.json", {"pid": decoy_pid})
        return result

    monkeypatch.setattr(runner.psutil, "Process", lookup)
    monkeypatch.setattr(runner, "managed", managed_process)
    monkeypatch.setattr(runner, "private_environment", lambda *_: {"PATH": ""})
    monkeypatch.setattr(runner.shutil, "which", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(runner, "installed_entry", lambda host, env, *_: ([host], env))
    monkeypatch.setattr(runner, "RecordingWire", lambda _, *, response_timeout: Wire())
    fixture, host, debugger, dotnet = [tmp_path / f"{name}.exe" for name in ("fixture", "host", "debugger", "dotnet")]
    paths = fixture, host, None, debugger, dotnet
    proof = {}
    captured = runner.capture_side("candidate", "wpf", paths, tmp_path / "workspace", tmp_path, proof,
                                   journey=journey, tools=("ui_hover",))
    if lifetime == "original":
        assert asyncio.run(captured) is result
        assert not target.is_running()
        assert stops == ["stop_debug"]
        assert all(runner.exited_cleanly(row) for row in proof.values()) and set(proof) == {"candidate", "candidateDecoy"}
    else:
        with pytest.raises(ValueError, match="original fixture lifetime"):
            asyncio.run(captured)
        assert stops == []
        assert proof == {}


def test_exhausted_write_never_reads_the_old_observation(tmp_path):
    from .native_window_discovery_runner import published_observation

    path = tmp_path / "observation.json"
    path.write_text('{"seq": 5}', encoding="utf-8")
    marker = path.with_name(path.name + ".failed.json")
    marker.write_text('{"pendingObservation": {"seq": 6}}', encoding="utf-8")
    with pytest.raises(ValueError, match="unpublished observation"):
        published_observation(path)
    path.write_text('{"seq": 6}', encoding="utf-8")
    marker.unlink()
    assert published_observation(path) == {"seq": 6}


def test_candidate_environment_does_not_inherit_reference_path_or_profile(tmp_path, monkeypatch):
    monkeypatch.setenv("SystemRoot", str(tmp_path / "windows"))
    monkeypatch.setenv("PATH", str(tmp_path / "reference-python"))
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "checkout"))
    monkeypatch.setenv("FLAUI_BRIDGE_PATH", str(tmp_path / "reference-bridge"))
    host = tmp_path / "native" / "host.exe"
    bridge = host.parent / "bridge" / "FlaUIBridge.exe"
    env = private_environment(
        tmp_path / "profile",
        host,
        tmp_path / "debugger.exe",
        bridge,
        tmp_path / "sdk" / "dotnet.exe",
    )
    assert env["PATH"].split(os.pathsep) == [
        str(host.parent),
        str(tmp_path / "windows" / "System32"),
        str(tmp_path / "sdk"),
    ]
    assert env["DOTNET_ADD_GLOBAL_TOOLS_TO_PATH"] == "false"
    assert (env["FLAUI_BRIDGE_PATH"], env["USERPROFILE"]) == (
        str(bridge),
        str(tmp_path / "profile"),
    )
    assert "PYTHONPATH" not in env
