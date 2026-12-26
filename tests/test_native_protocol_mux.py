"""Offline checks for the mux staging and client-shape plan.

No process, no download, no product import: the release asset is replaced by a
writer the test supplies, and every endpoint is derived from a path the test
owns. What is checked is the pinned derivation and the refusals, never a live
daemon.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from . import native_protocol_mux as mux

SIDES = {
    "reference": {"server": ["python", "-m", "netcoredbg_mcp", "--legacy-compat"], "env": {}},
    "candidate": {"server": ["host.exe", "--legacy-compat"], "env": {}},
}


def writer(payload: bytes):
    def write(url: str, target: Path) -> None:
        assert url.startswith(mux.BASE)
        target.write_bytes(payload)

    return write


def derive(tmp_path, **options):
    """A plan for this host's platform; only a host can attest its own namespace."""
    platform_key = "windows-x64" if os.name == "nt" else "linux-x64"
    return mux.derive(
        platform_key,
        tmp_path / "bin" / "mcp-mux",
        tmp_path / "scratch",
        SIDES,
        ambient=tmp_path,
        **options,
    )


# ── pinned executable ────────────────────────────────────────────────────


def test_both_supported_platforms_carry_the_release_identity_they_are_admitted_on():
    for platform_key, name in (
        ("windows-x64", "mcp-mux-windows-amd64.exe"),
        ("linux-x64", "mcp-mux-linux-amd64"),
    ):
        asset, expected, size = mux.download(platform_key)
        assert asset == name
        assert mux.BASE.endswith(f"{mux.RELEASE}/")
        assert len(expected) == 64 and int(expected, 16) > 0
        assert size > 0


def test_an_unsupported_platform_an_unpinned_file_or_a_second_stage_is_refused(tmp_path):
    with pytest.raises(ValueError, match="released mux asset"):
        mux.download("darwin-arm64")
    with pytest.raises(ValueError, match="not the pinned release"):
        mux.stage("windows-x64", tmp_path, opener=writer(b"not the released engine"))
    already = tmp_path / mux.download("linux-x64")[0]
    already.write_bytes(b"x")
    with pytest.raises(ValueError, match="already exists"):
        mux.stage("linux-x64", tmp_path, opener=writer(b""))


def test_a_file_matching_the_digest_but_not_the_length_is_still_refused(tmp_path):
    """The digest and the length are two separate pins, so neither alone admits a file."""
    target = tmp_path / "engine"
    target.write_bytes(b"abc")
    digest = hashlib.sha256(b"abc").hexdigest()
    assert mux.check(target, digest, 3) == digest
    with pytest.raises(ValueError, match="unexpected length"):
        mux.check(target, digest, 4)


# ── private namespace ────────────────────────────────────────────────────


def test_windows_endpoint_is_the_pinned_pipe_name_of_the_control_path():
    space = mux.namespace("windows-x64", r"C:\ncd-043-private\temp")
    assert space["control"] == r"C:\ncd-043-private\temp\mcp-mux-muxd.ctl.sock"
    assert space["lock"].endswith("mcp-mux-muxd.lock")
    assert space["debugLog"].endswith("mcp-muxd-debug.log")
    assert space["pipe"] == r"\\.\pipe\mcp-mux-b2c1726a90abc4015601a8aa1148e73c"
    assert mux.endpoint(space) == space["pipe"]


def test_the_windows_pipe_depends_only_on_the_lowercased_control_path():
    upper = mux.namespace("windows-x64", r"C:\NCD-043-Private\Temp")
    lower = mux.namespace("windows-x64", r"c:\ncd-043-private\temp")
    other = mux.namespace("windows-x64", r"C:\ncd-043-private\temp2")
    assert upper["pipe"] == lower["pipe"] != other["pipe"]


def test_unix_uses_the_socket_path_and_refuses_one_too_long_for_the_kernel():
    space = mux.namespace("linux-x64", "/tmp/ncd-043-private")
    assert "pipe" not in space
    assert mux.endpoint(space) == "/tmp/ncd-043-private/mcp-mux-muxd.ctl.sock"
    assert mux.socket_length(space["control"]) == 42
    with pytest.raises(ValueError, match="AF_UNIX"):
        mux.namespace("linux-x64", "/tmp/" + "d" * 120)


def test_a_private_directory_must_be_inside_the_scratch_and_not_the_ambient_one(tmp_path):
    scratch, ambient = tmp_path / "scratch", tmp_path / "scratch" / "ambient"
    temp = scratch / "p" / "t"
    for path in (ambient, temp):
        path.mkdir(parents=True)
    platform_key = "windows-x64" if os.name == "nt" else "linux-x64"
    assert mux.private_namespace(platform_key, temp, scratch, ambient)["temp"] == str(temp)
    with pytest.raises(ValueError, match="not absolute"):
        mux.private_namespace(platform_key, Path("relative/temp"), scratch, ambient)
    with pytest.raises(ValueError, match="outside this run's scratch"):
        mux.private_namespace(platform_key, tmp_path / "elsewhere", scratch, ambient)
    with pytest.raises(ValueError, match="ambient"):
        mux.private_namespace(platform_key, ambient, scratch, ambient)


def test_a_namespace_is_only_attested_on_the_platform_that_would_dial_it(tmp_path):
    other = "linux-x64" if os.name == "nt" else "windows-x64"
    with pytest.raises(ValueError, match="only be attested"):
        mux.private_namespace(other, tmp_path, tmp_path, tmp_path / "x")
    with pytest.raises(ValueError, match="only be attested"):
        mux.plan(other, tmp_path / "work", tmp_path / "scratch", SIDES, ambient=tmp_path)
    assert not (tmp_path / "work").exists()


def test_the_ambient_temp_is_read_the_way_the_engine_reads_it(monkeypatch):
    if os.name == "nt":
        monkeypatch.setenv("TMP", r"C:\first")
        monkeypatch.setenv("TEMP", r"C:\second")
        monkeypatch.setenv("USERPROFILE", r"C:\third")
        assert str(mux.ambient_temp("windows-x64")) == r"C:\first"
        monkeypatch.setenv("TMP", "")
        monkeypatch.setenv("TEMP", "")
        assert str(mux.ambient_temp("windows-x64")) == r"C:\third"
        monkeypatch.setenv("USERPROFILE", "")
        assert mux.ambient_temp("windows-x64").is_absolute()
    else:
        monkeypatch.setenv("TMPDIR", "/first")
        assert str(mux.ambient_temp("linux-x64")) == "/first"
        monkeypatch.setenv("TMPDIR", "")
        assert str(mux.ambient_temp("linux-x64")) == "/tmp"


# ── ordinary clients ─────────────────────────────────────────────────────


def test_both_clients_of_a_side_share_every_hashed_identity_field_but_not_their_marker(tmp_path):
    clients = derive(tmp_path)["sides"]["reference"]["clients"]
    assert [row["client"] for row in clients] == ["a", "b"]
    assert len({(tuple(row["argv"][1:]), row["cwd"]) for row in clients}) == 1
    assert len({row["project"] for row in clients}) == 1
    assert {Path(row["marker"]).name for row in clients} == {"AMarker.cs", "BMarker.cs"}
    for row in clients:
        assert row["argv"][-2:] == ["--project", row["project"]]
        assert row["argv"][1:] == SIDES["reference"]["server"] + ["--project", row["project"]]


def test_each_side_gets_its_own_daemon_namespace_and_its_own_private_temporaries(tmp_path):
    plan = derive(tmp_path)
    reference, candidate = plan["sides"]["reference"], plan["sides"]["candidate"]
    assert reference["endpoint"] != candidate["endpoint"]
    assert reference["namespace"]["temp"] != candidate["namespace"]["temp"]
    for side in (reference, candidate):
        private = Path(side["namespace"]["temp"]).parent
        assert private.is_relative_to(tmp_path / "scratch")
        for name in ("TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA"):
            assert Path(side["env"][name]).resolve().is_relative_to(private.resolve())


def test_the_private_environment_forces_the_staged_engine_and_keeps_it_first_on_path(tmp_path):
    plan = derive(tmp_path)
    env = plan["sides"]["candidate"]["env"]
    assert env["MCPMUX_ENGINE"] == "1" and env["MCPMUX_DISABLE_LAUNCHER"] == "1"
    assert env["DOTNET_ADD_GLOBAL_TOOLS_TO_PATH"] == "false"
    engine = str(tmp_path / "bin")
    assert env["PATH"].split(os.pathsep)[0] == engine
    assert env["PATH"].count(engine) == 1
    logs = [row["env"]["MCP_MUX_SHIM_LOG"] for row in plan["sides"]["candidate"]["clients"]]
    assert [Path(row).name for row in logs] == ["shim-a.log", "shim-b.log"]


def test_the_declared_owned_children_are_one_daemon_two_shims_and_two_upstreams_per_side(tmp_path):
    plan = derive(tmp_path)
    assert plan["ownedChildren"]["perSide"] == {"daemon": 1, "shims": 2, "upstreams": 2}
    assert plan["ownedChildren"]["declared"] == 10
    assert plan["sharedIdentity"] is True


def test_a_per_client_cwd_is_recorded_as_the_weaker_shape(tmp_path):
    plan = derive(tmp_path, shared_identity=False)
    clients = plan["sides"]["reference"]["clients"]
    assert plan["sharedIdentity"] is False
    assert len({row["cwd"] for row in clients}) == 2
    assert len({row["project"] for row in clients}) == 2
    assert clients[0]["argv"][-1] != clients[1]["argv"][-1]


def test_a_client_shape_needs_one_upstream_command_and_both_compared_sides(tmp_path):
    with pytest.raises(ValueError, match="one upstream command"):
        mux.argv(tmp_path / "mcp-mux", [])
    platform_key = "windows-x64" if os.name == "nt" else "linux-x64"
    with pytest.raises(ValueError, match="both compared sides"):
        mux.derive(
            platform_key,
            tmp_path / "mcp-mux",
            tmp_path / "scratch",
            {"reference": SIDES["reference"]},
            ambient=tmp_path,
        )


def test_a_staged_plan_carries_the_release_identity_it_was_admitted_on(tmp_path, monkeypatch):
    platform_key = "windows-x64" if os.name == "nt" else "linux-x64"
    asset = mux.download(platform_key)[0]
    payload = b"\0" * 128
    digest = hashlib.sha256(payload).hexdigest()
    monkeypatch.setitem(mux.DOWNLOADS, platform_key, (asset, digest, len(payload)))
    plan = mux.plan(
        platform_key,
        tmp_path / "work",
        tmp_path / "scratch",
        SIDES,
        ambient=tmp_path,
        opener=writer(payload),
    )
    assert plan["staged"] == {
        "release": mux.RELEASE,
        "asset": asset,
        "url": mux.BASE + asset,
        "sha256": digest,
        "bytes": len(payload),
    }
    staged = tmp_path / "work" / asset
    assert plan["executable"] == str(staged)
    assert staged.read_bytes() == payload
