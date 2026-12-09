from pathlib import Path

import pytest

from . import native_install_runner as install


@pytest.mark.parametrize(("platform", "rid"), [("macos-x64", "osx-x64"), ("macos-arm64", "osx-arm64")])
def test_native_mac_package_carries_the_selected_server_and_runtime(monkeypatch, tmp_path, platform, rid):
    monkeypatch.setenv("GITHUB_SHA", "a" * 40)
    monkeypatch.setenv("ImageOS", "macos15")
    monkeypatch.setenv("ImageVersion", "fixture")
    monkeypatch.setattr(install.shutil, "which", lambda _: "/sdk/dotnet")

    def publish(_sdk, *args):
        target = Path(args[args.index("-o") + 1])
        target.mkdir()
        host = target / "NetCoreDbg.Mcp.Stateless"
        host.write_bytes(b"apphost")
        host.chmod(0o755)
        (target / "NetCoreDbg.Mcp.Stateless.dll").write_bytes(b"server")
        (target / "libcoreclr.dylib").write_bytes(args[args.index("-r") + 1].encode())

    monkeypatch.setattr(install, "run", publish)
    receipt = install.prepare_native_package(platform, tmp_path)

    host = Path(receipt["host"])
    assert (host.parent / "libcoreclr.dylib").read_bytes() == rid.encode()
    assert receipt["serverSha256"] == install.archive_member(Path(receipt["package"]), host.name + ".dll")
    assert not (tmp_path / "oracle").exists()
