import asyncio
import os
import sys
from subprocess import CompletedProcess

import pytest

from . import native_window_discovery_runner as runner
from .native_window_discovery_runner import (
    _confirm_windows_wait,
    fixture_runtime,
    managed,
    private_environment,
)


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
def test_exit_status_and_descendant_cleanup_come_from_the_process(tmp_path, exit_code):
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
    assert (env["FLAUI_BRIDGE_PATH"], env["USERPROFILE"]) == (
        str(bridge),
        str(tmp_path / "profile"),
    )
    assert "PYTHONPATH" not in env
