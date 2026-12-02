import asyncio
import os
import sys

import pytest

from .native_window_discovery_runner import managed, private_environment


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
                    assert any(p.pid == proc.pid for p in seen)

            if exit_code:
                with pytest.raises(ValueError, match="did not exit cleanly"):
                    await observe()
            else:
                await observe()
        assert (proof["exit_code"], proof["forced"], proof["remaining_observed_processes"]) == (
            exit_code,
            False,
            0,
        )

    asyncio.run(run())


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
