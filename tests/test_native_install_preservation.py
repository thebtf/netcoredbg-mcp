"""Pure checks for the AC-046-2 observer: byte snapshots, child environment, stage artifact."""

from __future__ import annotations

import asyncio
import hashlib
import json
import signal
import time
from pathlib import Path

import pytest

from tests.native_install_preservation import (
    CANCELLATION_FAILURES,
    ENC_CONFIG_KEYS,
    PRIVATE_EXIT_CODE,
    PROBE_SCENARIOS,
    PROBE_STAGE,
    RUNTIME_ASSEMBLY,
    Endpoint,
    Recorder,
    _interrupt_held_setup,
    attribute_stop,
    config_delta,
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
    stop_on_connection,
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
    failures = {"occupied-target": "IOException", "cancel-after-write": "TaskCanceledException"}
    rows = []
    for scenario in PROBE_SCENARIOS:
        rows.append({
            "scenario": scenario,
            "failure": failures.get(scenario, "InvalidDataException"),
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
        "localChannel": {"connected": True, "privateDirectories": 2,
                         "directoryModes": ["700", "700"], "distinctDirectories": True,
                         "remainingDirectories": 0},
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


@pytest.mark.parametrize(('remaining', 'expected'), [([], True), ([12], False)])
def test_failed_install_keeps_its_own_result_before_observing_the_reference(tmp_path, remaining, expected):
    from tests.native_install_journey import failed_peer_drained

    trace = tmp_path / 'candidate-emitted-sdk.jsonl'
    host = tmp_path / 'installed-host'
    assert not failed_peer_drained(trace, host)
    record = {'remaining': remaining, 'observed': [{'pid': 12, 'image': str(host)}]}
    trace.write_text(json.dumps({'cleanup': record}) + '\n', encoding='utf-8')
    assert failed_peer_drained(trace, host) is expected
    assert not failed_peer_drained(trace, tmp_path / 'other-host')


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


def test_stage_artifact_rejects_a_repeated_scenario_row(tmp_path: Path) -> None:
    host, output = stage_artifact(tmp_path)
    evidence = json.loads((output / "installer-api.json").read_text(encoding="utf-8"))
    # The first row reports leftover staging; the second is clean and would hide it.
    hidden = dict(evidence["observations"][1], remaining=[".netcoredbg-stage-abc"])
    evidence["observations"].append(hidden)
    (output / "installer-api.json").write_text(json.dumps(evidence), encoding="utf-8")

    with pytest.raises(ValueError, match="repeats a scenario"):
        read_probe(output, "linux-x64", host)


def test_stage_artifact_rejects_a_non_cancellation_in_the_cancel_scenario(tmp_path: Path) -> None:
    host, output = stage_artifact(tmp_path)
    evidence = json.loads((output / "installer-api.json").read_text(encoding="utf-8"))
    cancel, = [row for row in evidence["observations"] if row["scenario"] == "cancel-after-write"]
    cancel["failure"] = "InvalidDataException"
    (output / "installer-api.json").write_text(json.dumps(evidence), encoding="utf-8")

    with pytest.raises(ValueError, match="is not a cancellation"):
        read_probe(output, "linux-x64", host)


def test_stage_artifact_accepts_every_producer_cancellation_type(tmp_path: Path) -> None:
    for name in CANCELLATION_FAILURES:
        host, output = stage_artifact(tmp_path / name)
        evidence = json.loads((output / "installer-api.json").read_text(encoding="utf-8"))
        cancel, = [row for row in evidence["observations"]
                   if row["scenario"] == "cancel-after-write"]
        cancel["failure"] = name
        (output / "installer-api.json").write_text(json.dumps(evidence), encoding="utf-8")

        assert read_probe(output, "linux-x64", host)["outcomes"]["cancel-after-write"] == name


def test_stage_artifact_requires_one_archive_request_for_cancel_after_write(tmp_path: Path) -> None:
    host, output = stage_artifact(tmp_path)
    evidence = json.loads((output / "installer-api.json").read_text(encoding="utf-8"))
    cancel, = [row for row in evidence["observations"] if row["scenario"] == "cancel-after-write"]
    cancel["archiveRequests"] = 0
    (output / "installer-api.json").write_text(json.dumps(evidence), encoding="utf-8")

    # Zero downloads is not partial-download evidence even with a cancellation and bytes.
    with pytest.raises(ValueError, match="0 archive requests"):
        read_probe(output, "linux-x64", host)


def test_stage_artifact_accepts_the_cancel_scenario_with_one_request(tmp_path: Path) -> None:
    host, output = stage_artifact(tmp_path)
    evidence = json.loads((output / "installer-api.json").read_text(encoding="utf-8"))
    cancel, = [row for row in evidence["observations"] if row["scenario"] == "cancel-after-write"]
    assert cancel["archiveRequests"] == 1

    assert read_probe(output, "linux-x64", host)["outcomes"]["cancel-after-write"] == \
        "TaskCanceledException"


def test_stage_artifact_binds_each_scenario_to_its_failure_class(tmp_path: Path) -> None:
    host, output = stage_artifact(tmp_path)
    evidence = json.loads((output / "installer-api.json").read_text(encoding="utf-8"))
    for row in evidence["observations"]:
        if row["scenario"] == "wrong-content":
            row["failure"] = "IOException"
    (output / "installer-api.json").write_text(json.dumps(evidence), encoding="utf-8")

    with pytest.raises(ValueError, match="stage wrong-content"):
        read_probe(output, "linux-x64", host)


def test_config_delta_reports_only_relocated_leaves() -> None:
    before = {"netcoredbg": {"custom": {"keep": 1}}, "other": {"keep": True}}
    after = {"netcoredbg": {"custom": {"keep": 1}, "version": "3.1.3-1062-enc.2",
                            "path": "/home/x/netcoredbg.exe", "source": "thebtf/netcoredbg"},
             "other": {"keep": True}}

    assert config_delta(before, after) == list(ENC_CONFIG_KEYS)
    assert config_delta(after, after) == []


def test_config_delta_notices_a_key_outside_the_released_three() -> None:
    before = {"netcoredbg": {"custom": {"keep": 1}}, "other": {"keep": True}}
    after = {"netcoredbg": {"custom": {"keep": 1}, "version": "3.1.3-1062-enc.2",
                            "path": "/home/x/netcoredbg.exe", "source": "thebtf/netcoredbg",
                            "installRoot": "/home/x"},
             "other": {"keep": True, "extra": 1}}

    changed = config_delta(before, after)

    assert sorted(changed) == sorted([*ENC_CONFIG_KEYS, "/netcoredbg/installRoot", "/other/extra"])
    assert sorted(ENC_CONFIG_KEYS) != changed


@pytest.mark.parametrize(("before", "after", "pointer"), [
    ({}, {"other": None}, "/other"),
    ({"extra": {}}, {}, "/extra"),
    ({"allowed.path": 1}, {"allowed.path": 2}, "/allowed.path"),
    ({"~extra/key": [True]}, {"~extra/key": [1]}, "/~0extra~1key"),
])
def test_config_delta_preserves_unrelated_json_members(before, after, pointer):
    assert config_delta(before, after) == [pointer]


def _package(tmp_path: Path, kind: str, members: dict) -> Path:
    import io
    import tarfile
    import zipfile

    archive = tmp_path / ("candidate.zip" if kind == "zip" else "candidate.tar.gz")
    if kind == "zip":
        with zipfile.ZipFile(archive, "w") as target:
            for name, payload in members.items():
                target.writestr(name, payload)
        return archive
    with tarfile.open(archive, "w:gz") as target:
        for name, payload in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            target.addfile(info, io.BytesIO(payload))
    return archive


@pytest.mark.parametrize("kind", ["zip", "tar"])
def test_archive_member_hashes_the_package_bytes(tmp_path: Path, kind: str) -> None:
    from tests.native_install_runner import archive_member

    payload = b"server-assembly-bytes"
    archive = _package(tmp_path, kind,
                       {"NetCoreDbg.Mcp.Stateless.dll": payload, "host": b"apphost"})

    assert archive_member(archive, "NetCoreDbg.Mcp.Stateless.dll") == \
        hashlib.sha256(payload).hexdigest()


def _tar_with_duplicate(tmp_path: Path, second_kind: str) -> Path:
    import io
    import tarfile

    archive = tmp_path / "candidate.tar.gz"
    with tarfile.open(archive, "w:gz") as target:
        info = tarfile.TarInfo("./NetCoreDbg.Mcp.Stateless.dll")
        payload = b"server-assembly-bytes"
        info.size = len(payload)
        target.addfile(info, io.BytesIO(payload))
        duplicate = tarfile.TarInfo("NetCoreDbg.Mcp.Stateless.dll")
        if second_kind == "symlink":
            duplicate.type = tarfile.SYMTYPE
            duplicate.linkname = "./NetCoreDbg.Mcp.Stateless.dll"
            target.addfile(duplicate)
        elif second_kind == "directory":
            duplicate.type = tarfile.DIRTYPE
            target.addfile(duplicate)
        else:
            duplicate.size = 1
            target.addfile(duplicate, io.BytesIO(b"x"))
    return archive


@pytest.mark.parametrize("second_kind", ["symlink", "directory", "regular"])
def test_archive_member_counts_every_matching_tar_entry_before_its_kind(
        tmp_path: Path, second_kind: str) -> None:
    from tests.native_install_runner import archive_member

    archive = _tar_with_duplicate(tmp_path, second_kind)

    # Two normalised names collide whatever the second entry is; the check must say so
    # rather than hash the regular file and hide the ambiguity behind a kind filter.
    with pytest.raises(ValueError, match="2 entries named NetCoreDbg.Mcp.Stateless.dll"):
        archive_member(archive, "NetCoreDbg.Mcp.Stateless.dll")


def test_archive_member_requires_the_single_tar_member_to_be_a_regular_file(tmp_path: Path) -> None:
    import tarfile

    from tests.native_install_runner import archive_member

    archive = tmp_path / "candidate.tar.gz"
    with tarfile.open(archive, "w:gz") as target:
        link = tarfile.TarInfo("NetCoreDbg.Mcp.Stateless.dll")
        link.type = tarfile.SYMTYPE
        link.linkname = "elsewhere"
        target.addfile(link)

    with pytest.raises(ValueError, match="is not a regular file"):
        archive_member(archive, "NetCoreDbg.Mcp.Stateless.dll")


def test_archive_member_accepts_a_single_prefixed_tar_member(tmp_path: Path) -> None:
    import io
    import tarfile

    from tests.native_install_runner import archive_member

    archive = tmp_path / "candidate.tar.gz"
    payload = b"server-assembly-bytes"
    with tarfile.open(archive, "w:gz") as target:
        info = tarfile.TarInfo("./NetCoreDbg.Mcp.Stateless.dll")
        info.size = len(payload)
        target.addfile(info, io.BytesIO(payload))

    assert archive_member(archive, "NetCoreDbg.Mcp.Stateless.dll") == \
        hashlib.sha256(payload).hexdigest()


def test_attribute_stop_credits_the_signal_that_explains_the_exit_not_the_last_call() -> None:
    import signal as signal_module

    # The child died from SIGTERM after the grace window but before kill() ran, so the kill
    # call recorded a dead child. The exit is explained by the terminate request, and the
    # reported delay must be that request's, not the no-op kill's.
    attempts = [
        {"signal": "terminate", "wasRunning": True, "secondsFromConnect": 0.4},
        {"signal": "kill", "wasRunning": False, "secondsFromConnect": 10.4},
    ]
    attributed = attribute_stop(attempts, -signal_module.SIGTERM)

    assert attributed["credit"] == "terminate" and attributed["attributed"] is True
    assert attributed["secondsFromConnect"] == 0.4


def test_attribute_stop_leaves_an_unexplained_exit_unattributed() -> None:
    import signal as signal_module

    # No recorded request matches the observed exit, so nothing may be credited.
    attributed = attribute_stop(
        [{"signal": "terminate", "wasRunning": True, "secondsFromConnect": 0.4}], 0)

    assert attributed["credit"] is None and attributed["attributed"] is False


def test_attribute_stop_credits_the_matching_live_request() -> None:
    import signal as signal_module

    terminated = attribute_stop(
        [{"signal": "terminate", "wasRunning": True, "secondsFromConnect": 0.25}],
        -signal_module.SIGTERM)
    killed = attribute_stop(
        [{"signal": "terminate", "wasRunning": True, "secondsFromConnect": 0.1},
         {"signal": "kill", "wasRunning": True, "secondsFromConnect": 10.1}],
        -getattr(signal_module, "SIGKILL", 9))

    assert terminated == {"credit": "terminate", "expectedExit": -signal_module.SIGTERM,
                          "secondsFromConnect": 0.25, "attributed": True}
    assert killed["credit"] == "kill" and killed["secondsFromConnect"] == 10.1
    assert killed["attributed"] is True


def test_attribute_stop_reports_an_already_exited_child_as_unattributed() -> None:
    killed = attribute_stop(
        [{"signal": "kill", "wasRunning": False, "secondsFromConnect": 10.2}], -9)

    assert killed["credit"] is None and killed["attributed"] is False


class InertChild:
    """A child stand-in: an exit is already known, and no signal may reach it."""

    def __init__(self, exit_code: int | None, *, kill_raises: bool = False,
                 terminate_raises: bool = False) -> None:
        self._exit = exit_code
        self.kill_raises = kill_raises
        self.terminate_raises = terminate_raises
        self.calls: list[str] = []
        self.pid = 4242

    @property
    def returncode(self) -> int | None:
        return self._exit

    def terminate(self) -> None:
        self.calls.append("terminate")
        if self.terminate_raises:
            raise ProcessLookupError("no such process")

    def kill(self) -> None:
        self.calls.append("kill")
        if self.kill_raises:
            raise ProcessLookupError("no such process")

    async def wait(self) -> int:
        if self._exit is None:
            self._exit = 1
        return self._exit


class ReadyEndpoint(Endpoint):
    """An endpoint already holding one connection, without a socket or a real child."""

    def __init__(self, at: float | None = None) -> None:
        super().__init__("refuse")
        self.connected_at = at
        self.connections = 1

    def ready(self) -> "ReadyEndpoint":
        self.connected.set()
        return self


def test_stop_on_connection_never_signals_a_known_exited_child() -> None:
    async def scenario() -> tuple[dict, InertChild]:
        child = InertChild(0)
        endpoint = ReadyEndpoint(at=time.monotonic() - 0.5).ready()
        detail = await stop_on_connection(child, Path("netcoredbg"), endpoint,
                                          windows=False, grace=0.2)
        return detail, child

    detail, child = asyncio.run(scenario())

    assert child.calls == []
    assert detail["attempts"] == [{
        "signal": "terminate", "wasRunning": False, "requested": False, "reported": "exited",
        "note": "not-requested: the child was already reported exited",
        "secondsFromConnect": detail["secondsFromConnect"]}]
    assert detail["attributed"] is False and detail["signal"] is None
    assert detail["observedExit"] == 0


def test_stop_on_connection_tolerates_an_exit_that_raced_the_request() -> None:
    class Raced(InertChild):
        # The liveness check still saw a running child; the request then found it gone.
        def terminate(self) -> None:
            self.calls.append("terminate")
            self._exit = 0
            raise ProcessLookupError("no such process")

    async def scenario() -> tuple[dict, InertChild]:
        child = Raced(None)
        endpoint = ReadyEndpoint(at=time.monotonic() - 0.5).ready()
        detail = await stop_on_connection(child, Path("netcoredbg"), endpoint,
                                          windows=False, grace=0.2)
        return detail, child

    detail, child = asyncio.run(scenario())

    assert child.calls == ["terminate"]
    assert detail["attributed"] is False and detail["signal"] is None
    assert detail["observedExit"] == 0


def test_stop_on_connection_credits_a_live_sigterm_exit() -> None:
    class Terminated(InertChild):
        def terminate(self) -> None:
            self.calls.append("terminate")
            self._exit = -signal.SIGTERM

    async def scenario() -> tuple[dict, InertChild]:
        child = Terminated(None)
        endpoint = ReadyEndpoint(at=time.monotonic() - 0.25).ready()
        detail = await stop_on_connection(child, Path("netcoredbg"), endpoint,
                                          windows=False, grace=0.2)
        return detail, child

    detail, child = asyncio.run(scenario())

    assert child.calls == ["terminate"]
    assert detail["attributed"] is True and detail["signal"] == "terminate"
    assert detail["observedExit"] == -signal.SIGTERM


def test_stop_on_connection_windows_path_never_forces_a_known_exited_child() -> None:
    forced: list[str] = []

    async def scenario() -> tuple[dict, InertChild]:
        child = InertChild(0)
        endpoint = ReadyEndpoint(at=time.monotonic() - 0.4).ready()
        detail = await stop_on_connection(child, Path("netcoredbg"), endpoint, windows=True,
                                          grace=0.2,
                                          force=lambda process, executable: forced.append("force"))
        return detail, child

    detail, child = asyncio.run(scenario())

    assert forced == [] and child.calls == []
    assert detail["forced"] is False and detail["attributed"] is False
    assert detail["observedExit"] == 0


@pytest.mark.parametrize("code,initial,after,exception", [
    (0, 0, 0, ProcessLookupError),
    (259, 0, 0, ProcessLookupError),  # A signalled handle can itself have exited with 259.
    (259, 258, 0, ProcessLookupError),
    (259, 258, 258, PermissionError),
])
def test_retained_handle_distinguishes_exit_from_genuine_denial(code, initial, after, exception):
    class Api:
        WAIT_OBJECT_0 = 0
        waits = iter((initial, after))
        attempts = []

        @classmethod
        def WaitForSingleObject(cls, handle, timeout):
            assert (handle, timeout) == (11, 0)
            return next(cls.waits)

        @staticmethod
        def GetExitCodeProcess(handle):
            assert handle == 11
            return code

        @classmethod
        def TerminateProcess(cls, handle, value):
            cls.attempts.append((handle, value))
            error = PermissionError("access denied")
            error.winerror = 5
            raise error

    with pytest.raises(exception):
        _interrupt_held_setup(Api, 11)
    assert Api.attempts == ([(11, PRIVATE_EXIT_CODE)] if initial == 258 else [])


def test_private_exit_without_a_force_is_not_credited():
    async def scenario():
        return await stop_on_connection(InertChild(PRIVATE_EXIT_CODE), Path("setup"),
                                        ReadyEndpoint().ready(), windows=True)

    detail = asyncio.run(scenario())
    assert detail["observedExit"] == PRIVATE_EXIT_CODE
    assert not detail["forced"] and not detail["attributed"] and detail["signal"] is None


def test_stop_on_connection_windows_path_credits_only_its_private_exit_code() -> None:
    async def scenario(exit_code: int) -> dict:
        child = InertChild(None)

        def force(process, executable):
            process._exit = exit_code  # type: ignore[attr-defined]
            return {"wasRunning": 259, "image": "netcoredbg"}

        endpoint = ReadyEndpoint(at=time.monotonic() - 0.3).ready()
        return await stop_on_connection(child, Path("netcoredbg"), endpoint, windows=True,
                                        grace=0.2, force=force)

    credited = asyncio.run(scenario(PRIVATE_EXIT_CODE))
    ambiguous = asyncio.run(scenario(1))

    assert credited["attributed"] is True and credited["signal"] == "terminate"
    assert credited["forced"] is True
    assert ambiguous["attributed"] is False and ambiguous["signal"] is None


def test_stop_on_connection_reports_only_what_it_observed() -> None:
    async def definite() -> dict:
        # A clean SIGTERM exit with the request recorded against a live child: the receipt
        # may attribute that request, but it still reports it as a request, not proof.
        return await stop_on_connection(TerminatedSigterm(None), Path("netcoredbg"),
                                        ReadyEndpoint(at=time.monotonic() - 0.2).ready(),
                                        windows=False, grace=0.2)

    evidence = asyncio.run(definite())["evidence"]

    assert evidence["requested"] == ["terminate"]
    assert evidence["reportedLiveness"] == ["running"]
    assert evidence["possibleNoOp"] is False
    assert evidence["observedExit"] == -signal.SIGTERM
    assert evidence["attributedSignal"] == "terminate"


def test_stop_on_connection_names_a_noop_request_as_possible_not_as_cause() -> None:
    class Raced(InertChild):
        def terminate(self) -> None:
            self.calls.append("terminate")
            self._exit = 0
            raise ProcessLookupError("no such process")

    async def scenario() -> dict:
        return await stop_on_connection(Raced(None), Path("netcoredbg"),
                                        ReadyEndpoint(at=time.monotonic() - 0.3).ready(),
                                        windows=False, grace=0.2)

    detail = asyncio.run(scenario())

    # The request was issued, but it cannot be credited: the recorded liveness was the
    # asyncio view at that instant, and a clean exit is not a signalled one.
    assert detail["attempts"][0]["requested"] is True
    assert detail["attempts"][0]["note"] == "no-op: the child exited as the request was made"
    assert detail["evidence"]["possibleNoOp"] is True
    assert detail["evidence"]["attributedSignal"] is None
    assert detail["observedExit"] == 0


class TerminatedSigterm(InertChild):
    def terminate(self) -> None:
        self.calls.append("terminate")
        self._exit = -signal.SIGTERM


def test_endpoint_records_its_first_connection_instant() -> None:
    async def scenario() -> dict:
        async with Endpoint("hold") as endpoint:
            assert endpoint.connected_at is None
            first, writer = await asyncio.open_connection("127.0.0.1", port_of(endpoint))
            await asyncio.wait_for(endpoint.connected.wait(), 5)
            recorded = endpoint.connected_at
            assert recorded is not None
            await asyncio.sleep(0.2)
            second, second_writer = await asyncio.open_connection("127.0.0.1", port_of(endpoint))
            await asyncio.sleep(0.2)
            # A later connection must not move the instant: the delay that is reported is
            # measured from the first observed exchange.
            assert endpoint.connected_at == recorded
            assert endpoint.connections == 2
            for stream in (first, second):
                stream.feed_eof()
            for handle in (writer, second_writer):
                handle.close()
                await handle.wait_closed()
            return {"age": time.monotonic() - recorded}

    observed = asyncio.run(scenario())

    assert observed["age"] >= 0.4


@pytest.mark.parametrize("kind", ["zip", "tar"])
def test_archive_member_never_substitutes_another_file(tmp_path: Path, kind: str) -> None:
    from tests.native_install_runner import archive_member

    archive = _package(tmp_path, kind,
                       {"NetCoreDbg.Mcp.Stateless.dll": b"real", "decoy.dll": b"other"})

    assert archive_member(archive, "NetCoreDbg.Mcp.Stateless.dll") != \
        hashlib.sha256(b"other").hexdigest()
    with pytest.raises(ValueError, match="entries named absent.dll"):
        archive_member(archive, "absent.dll")


def test_archive_member_refuses_a_repeated_member(tmp_path: Path) -> None:
    import zipfile

    from tests.native_install_runner import archive_member

    archive = tmp_path / "candidate.zip"
    with zipfile.ZipFile(archive, "w") as target:
        target.writestr("NetCoreDbg.Mcp.Stateless.dll", b"first")
        target.writestr("NetCoreDbg.Mcp.Stateless.dll", b"second")

    with pytest.raises(ValueError, match="2 entries named"):
        archive_member(archive, "NetCoreDbg.Mcp.Stateless.dll")


def test_stage_binding_rejects_observations_of_another_server_dll(tmp_path: Path) -> None:
    from tests.native_install_runner import require_stage_binding

    payload = b"server-assembly-bytes"
    archive = _package(tmp_path, "zip", {"NetCoreDbg.Mcp.Stateless.dll": payload})
    digest = hashlib.sha256(payload).hexdigest()
    inputs = {"package": str(archive), "packageSha256": sha256(archive), "serverSha256": digest}
    record = {
        "reference": {"stage": {"serverAssemblySha256": digest,
                                "serverAssemblySha256Observed": digest}},
        "actual": {"cases": [{"case": "working-after-rejection",
                              "actual": {"serverAssemblySha256": digest}}]},
    }

    require_stage_binding(record, inputs, digest)

    other = dict(record, reference={"stage": {"serverAssemblySha256": "e" * 64,
                                              "serverAssemblySha256Observed": digest}})
    with pytest.raises(ValueError, match="not the one this run prepared"):
        require_stage_binding(other, inputs, digest)
    with pytest.raises(ValueError, match="different server DLL"):
        swapped = {"cases": [{"case": "working-after-rejection",
                              "actual": {"serverAssemblySha256": "f" * 64}}]}
        require_stage_binding(dict(record, actual=swapped), inputs, digest)


def test_stage_binding_rejects_a_package_whose_member_differs(tmp_path: Path) -> None:
    from tests.native_install_runner import require_stage_binding

    payload = b"server-assembly-bytes"
    archive = _package(tmp_path, "zip", {"NetCoreDbg.Mcp.Stateless.dll": payload})
    digest = hashlib.sha256(payload).hexdigest()
    inputs = {"package": str(archive), "packageSha256": sha256(archive),
              # The receipt claims another assembly than the one the package carries.
              "serverSha256": "9" * 64}
    record = {
        "reference": {"stage": {"serverAssemblySha256": "9" * 64,
                                "serverAssemblySha256Observed": "9" * 64}},
        "actual": {"cases": [{"case": "working-after-rejection",
                              "actual": {"serverAssemblySha256": "9" * 64}}]},
    }

    with pytest.raises(ValueError, match="differs from the observed one"):
        require_stage_binding(record, inputs, digest)
