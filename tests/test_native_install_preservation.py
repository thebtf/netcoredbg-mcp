"""Pure checks for the AC-046-2 observer: byte snapshots, child environment, stage artifact."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from tests.native_install_preservation import (
    PROBE_SCENARIOS,
    PROBE_STAGE,
    RUNTIME_ASSEMBLY,
    Endpoint,
    Recorder,
    compare,
    environment,
    excluded_secrets,
    interrupt_temp,
    proxy_variables,
    profile_state,
    seed_profiles,
    read_probe,
    require,
    sha256,
    snapshot,
    supplied_entries,
)


def test_interruption_can_keep_a_complete_runtime_socket_name_under_a_long_runner_path(tmp_path: Path) -> None:
    import os
    import socket

    root = tmp_path / ("qualification-" * 8)
    root.mkdir()
    with interrupt_temp(root) as directory:
        temp = Path(directory)
        if os.name == "nt":
            assert temp.parent == root
        else:
            name = "dotnet-diagnostic-2147483647-18446744073709551615-socket"
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
                channel.bind(str(temp / name))
                assert (temp / name).is_socket() and temp.stat().st_mode & 0o777 == 0o700
    assert not temp.exists()


def test_snapshot_compares_bytes_not_reported_state(tmp_path: Path) -> None:
    store = tmp_path / "store"
    (store / "managed").mkdir(parents=True)
    (store / "managed/keep.txt").write_bytes(b"one")
    before = snapshot(store)

    (store / "managed/keep.txt").write_bytes(b"two")
    (store / "managed/new.txt").write_bytes(b"three")
    difference = compare(before, snapshot(store))

    assert difference["changed"] == ["managed/keep.txt"]
    assert difference["added"] == ["managed/new.txt"]
    assert difference["removed"] == []


def test_snapshot_records_removal_of_a_working_install(tmp_path: Path) -> None:
    store = tmp_path / "store"
    executable = store / "netcoredbg/netcoredbg.exe"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"working-debugger")
    before = snapshot(store)

    executable.unlink()

    assert compare(before, snapshot(store))["removed"] == ["netcoredbg/netcoredbg.exe"]


@pytest.mark.parametrize(("windows", "edited"), [(False, ".zprofile"), (True, "Documents/PowerShell/profile.ps1")])
def test_profile_evidence_detects_a_changed_login_path_outside_the_managed_store(tmp_path, windows, edited):
    home = tmp_path / "home"
    seed_profiles(home, windows)
    before = profile_state(home, windows)
    assert all(before.values())
    (home / edited).write_text("changed PATH\n", encoding="utf-8")
    assert compare(before, profile_state(home, windows)) == {"added": [], "removed": [], "changed": [edited]}
    (home / edited).unlink()
    assert profile_state(home, windows)[edited] is None


def test_child_environment_owns_the_home_and_drops_credentials(tmp_path: Path) -> None:
    store = tmp_path / "store"
    base = {
        "PATH": str(tmp_path),
        "HOME": "/operator/home",
        "USERPROFILE": "/operator/home",
        "TMPDIR": "/operator/tmp",
        "GITHUB_TOKEN": "workflow-secret",
        "GH_TOKEN": "ambient-secret",
        "LANG": "C.UTF-8",
    }

    child = environment(store, "linux-x64", base=base)

    assert child["HOME"] == str(store / "home")
    assert child["USERPROFILE"] == str(store / "home")
    assert child["TMPDIR"] == str(store / "tmp")
    assert child["PATH"] == str(tmp_path)
    assert "GITHUB_TOKEN" not in child and "GH_TOKEN" not in child
    assert excluded_secrets(base) == ["GH_TOKEN", "GITHUB_TOKEN"]
    assert (store / "home").is_dir() and (store / "tmp").is_dir()


def test_child_environment_never_points_into_the_owned_store(tmp_path: Path) -> None:
    store = tmp_path / "store"
    (store / "bin").mkdir(parents=True)
    base = {"PATH": str(store / "bin"), "HOME": "/operator/home"}

    child = environment(store, "linux-x64", base=base)

    assert child["PATH"] == ""


def test_proxy_variables_clear_inherited_bypasses() -> None:
    values = proxy_variables("http://127.0.0.1:1234")

    assert values["HTTPS_PROXY"] == values["https_proxy"] == "http://127.0.0.1:1234"
    assert values["NO_PROXY"] == "" and values["no_proxy"] == ""
    assert "api.github.com" not in json.dumps(values)


def stage_artifact(tmp_path: Path, platform: str = "linux-x64") -> tuple[Path, Path]:
    host = tmp_path / "installed/NetCoreDbg.Mcp.Stateless"
    host.parent.mkdir(parents=True)
    host.write_bytes(b"apphost")
    assembly = host.parent / RUNTIME_ASSEMBLY
    assembly.write_bytes(b"received-server-assembly")
    size = 3_510_717
    mid_body = ("wrong-content", "cancel-after-write")
    rows = []
    for scenario in PROBE_SCENARIOS:
        rows.append({
            "scenario": scenario,
            "failure": "IOException" if scenario == "occupied-target" else "InvalidDataException",
            "Message": f"{scenario} refused",
            "metadataRequests": 0,
            "originalDigest": "sha256:" + "c" * 64 if scenario == "changed-manifest" else None,
            "suppliedDigest": "sha256:" + "0" * 64 if scenario == "changed-manifest" else None,
            "archiveRequests": 1 if scenario in mid_body else 0,
            "bytesRead": size if scenario == "wrong-content" else (
                4096 if scenario == "cancel-after-write" else 0),
            "stageObserved": scenario == "cancel-after-write",
            "remaining": ["netcoredbg"] if scenario == "occupied-target" else [],
            "occupiedBefore": "a" * 64 if scenario == "occupied-target" else None,
            "occupiedAfter": "a" * 64 if scenario == "occupied-target" else None,
            "clientBefore": "b" * 64,
            "clientAfter": "b" * 64,
        })
    output = tmp_path / "raw"
    output.mkdir()
    (output / "installer-api.json").write_text(json.dumps({
        "stage": PROBE_STAGE,
        "platform": platform,
        "serverAssembly": str(assembly),
        "serverAssemblySha256": sha256(assembly),
        "tag": "3.2.0-1092",
        "asset": "netcoredbg-linux-amd64.tar.gz",
        "pinnedSize": size,
        "pinnedSha256": "c" * 64,
        "localChannel": {"connected": True, "privateDirectories": 2, "remainingDirectories": 0},
        "observations": rows,
    }), encoding="utf-8")
    return host, output


def test_stage_artifact_binds_the_received_assembly(tmp_path: Path) -> None:
    host, output = stage_artifact(tmp_path)

    stage = read_probe(output, "linux-x64", host)

    assert stage["serverAssemblySha256"] == sha256(host.parent / RUNTIME_ASSEMBLY)
    assert stage["serverAssemblySha256Observed"] == stage["serverAssemblySha256"]
    assert sorted(stage["outcomes"]) == sorted(PROBE_SCENARIOS)
    assert stage["inputMapping"]


def test_stage_artifact_refuses_live_socket_directory(tmp_path: Path) -> None:
    host, output = stage_artifact(tmp_path)
    evidence = json.loads((output / "installer-api.json").read_bytes())
    evidence["localChannel"]["remainingDirectories"] = 1
    (output / "installer-api.json").write_text(json.dumps(evidence), encoding="utf-8")
    with pytest.raises(ValueError, match="Unix channel"):
        read_probe(output, "linux-x64", host)


def test_stage_artifact_from_another_platform_is_refused(tmp_path: Path) -> None:
    host, output = stage_artifact(tmp_path)

    with pytest.raises(ValueError, match="stage platform"):
        read_probe(output, "windows-x64", host)


def test_stage_artifact_must_use_the_received_assembly(tmp_path: Path) -> None:
    host, output = stage_artifact(tmp_path)
    other = tmp_path / "elsewhere/NetCoreDbg.Mcp.Stateless.dll"
    other.parent.mkdir()
    other.write_bytes(b"another build")
    evidence = json.loads((output / "installer-api.json").read_text(encoding="utf-8"))
    evidence["serverAssembly"] = str(other)
    evidence["serverAssemblySha256"] = sha256(other)
    (output / "installer-api.json").write_text(json.dumps(evidence), encoding="utf-8")

    with pytest.raises(ValueError, match="received"):
        read_probe(output, "linux-x64", host)


def test_stage_artifact_rejects_a_tampered_hash(tmp_path: Path) -> None:
    host, output = stage_artifact(tmp_path)
    evidence = json.loads((output / "installer-api.json").read_text(encoding="utf-8"))
    evidence["serverAssemblySha256"] = "d" * 64
    (output / "installer-api.json").write_text(json.dumps(evidence), encoding="utf-8")

    with pytest.raises(ValueError, match="stage hash"):
        read_probe(output, "linux-x64", host)


def test_stage_artifact_rejects_leftover_staged_bytes(tmp_path: Path) -> None:
    host, output = stage_artifact(tmp_path)
    evidence = json.loads((output / "installer-api.json").read_text(encoding="utf-8"))
    evidence["observations"][1]["remaining"] = [".netcoredbg-stage-abc"]
    (output / "installer-api.json").write_text(json.dumps(evidence), encoding="utf-8")

    with pytest.raises(ValueError, match="staged bytes survived"):
        read_probe(output, "linux-x64", host)


def test_stage_artifact_rejects_a_client_file_that_changed(tmp_path: Path) -> None:
    host, output = stage_artifact(tmp_path)
    evidence = json.loads((output / "installer-api.json").read_text(encoding="utf-8"))
    evidence["observations"][0]["clientAfter"] = "f" * 64
    (output / "installer-api.json").write_text(json.dumps(evidence), encoding="utf-8")

    with pytest.raises(ValueError, match="unrelated client file changed"):
        read_probe(output, "linux-x64", host)


def test_stage_artifact_rejects_a_missing_scenario(tmp_path: Path) -> None:
    host, output = stage_artifact(tmp_path)
    evidence = json.loads((output / "installer-api.json").read_text(encoding="utf-8"))
    evidence["observations"] = evidence["observations"][:-1]
    (output / "installer-api.json").write_text(json.dumps(evidence), encoding="utf-8")

    with pytest.raises(ValueError, match="stage scenarios"):
        read_probe(output, "linux-x64", host)


def test_require_names_what_failed() -> None:
    with pytest.raises(ValueError, match="store changed"):
        require(False, "store changed: {'added': ['x']}")


def test_supplied_output_directory_accepts_only_the_stage_artifact(tmp_path: Path) -> None:
    output = tmp_path / "raw"
    output.mkdir()
    (output / "installer-api.json").write_text("{}", encoding="utf-8")

    assert supplied_entries(output) == ["installer-api.json"]

    (output / "leftover.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="only the supplied"):
        supplied_entries(output)


def test_transcript_under_the_owned_output_is_not_a_case(tmp_path: Path) -> None:
    rec = Recorder(tmp_path)
    streamed = rec.stream("contract-help", {"code": 0, "stdout": "usage\n",
                                            "stderr": "", "argv": ["x", "--help"]})

    assert streamed["code"] == 0 and streamed["message"] == "usage"
    assert (tmp_path / "contract-help.stdout.txt").read_text(encoding="utf-8") == "usage\n"
    with pytest.raises(ValueError, match="no observation"):
        rec.record("empty", observed="  ", request={"a": 1}, reference={"b": 2}, actual={"c": 3})
    assert not (tmp_path / "empty.json").exists()


def port_of(endpoint: Endpoint) -> int:
    return int(endpoint.url.rsplit(":", 1)[1])


def test_refuse_endpoint_closes_every_connection_at_once() -> None:
    async def scenario() -> tuple[int, bytes, dict]:
        async with Endpoint() as endpoint:
            reader, writer = await asyncio.open_connection("127.0.0.1", port_of(endpoint))
            data = await asyncio.wait_for(reader.read(), 5)
            writer.close()
            await writer.wait_closed()
            return endpoint.connections, data, endpoint.variables()

    connections, data, variables = asyncio.run(scenario())

    assert connections == 1
    assert data == b""
    assert variables["HTTPS_PROXY"].startswith("http://127.0.0.1:")
    assert variables["NO_PROXY"] == ""
    assert "github.com" not in json.dumps(variables)


def test_hold_endpoint_keeps_the_connection_open_until_shutdown() -> None:
    async def scenario() -> dict:
        async with Endpoint("hold") as endpoint:
            reader, writer = await asyncio.open_connection("127.0.0.1", port_of(endpoint))
            await asyncio.wait_for(endpoint.connected.wait(), 5)
            held = False
            try:
                await asyncio.wait_for(reader.read(1), 0.3)
            except (TimeoutError, asyncio.TimeoutError):
                held = True
            writer.close()
            await writer.wait_closed()
            return {"held": held, "connections": endpoint.connections}

    observed = asyncio.run(scenario())

    assert observed == {"held": True, "connections": 1}


def test_endpoint_refuses_a_forwards_or_unknown_mode() -> None:
    for mode in ("forward", "tunnel", "mitm", ""):
        with pytest.raises(ValueError, match="unknown endpoint mode"):
            Endpoint(mode)
