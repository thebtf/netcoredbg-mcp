import base64
import hashlib
import io
import json
import shutil
import struct
import zipfile
from types import SimpleNamespace

import pytest

from . import native_lifecycle_launch as witness
from . import native_lifecycle_shim_alternate as alternate


def test_stop_may_keep_only_cold_peer_incarnations():
    peer = {"pid": 1480, "birth": 1000.1, "role": "peer"}
    host = {"pid": 2132, "birth": 1000.2, "role": "descendant"}
    alternate.require_original_peer_only([peer, host], [peer, host], (1480, 1000.1))
    for extra in ({**host, "birth": 1000.3}, {**host, "pid": 4356, "role": "adapter"}):
        with pytest.raises(ValueError, match="outside the original peer tree"):
            alternate.require_original_peer_only([peer, host], [peer, extra], (1480, 1000.1))


def archive_bytes(entries):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return stream.getvalue()


def pin_package(monkeypatch, package):
    digest = base64.b64encode(hashlib.sha512(package).digest()).decode("ascii")
    monkeypatch.setattr(alternate, "PACKAGE_SIZE", len(package))
    monkeypatch.setattr(alternate, "PACKAGE_SHA512", digest)


@pytest.fixture
def prerequisites(tmp_path, monkeypatch):
    stock_bytes = {alternate.EXE: b"stock-adapter", alternate.SHIM: b"stock-shim",
                   "netcoredbg/dependency.dll": b"stock dependency"}
    stock_zip = tmp_path / alternate.pair.STOCK[alternate.PLATFORM][0]
    stock_zip.write_bytes(archive_bytes(stock_bytes))
    monkeypatch.setattr(alternate, "STOCK_ARCHIVE_SIZE", stock_zip.stat().st_size)
    monkeypatch.setitem(alternate.pair.STOCK, alternate.PLATFORM,
                        (stock_zip.name, alternate.pair.sha256(stock_zip), "netcoredbg.exe"))
    stock = tmp_path / "stock"
    for name, data in stock_bytes.items():
        target = stock / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    shim = bytearray(alternate.MEMBER_SIZE)
    shim[:2] = b"MZ"
    struct.pack_into("<I", shim, 60, 64)
    shim[64:70] = b"PE\0\0\x64\x86"
    shim[88:90] = b"\x0b\x02"
    package = tmp_path / "shim.nupkg"
    package.write_bytes(archive_bytes({alternate.MEMBER: shim}))
    pin_package(monkeypatch, package.read_bytes())
    monkeypatch.setattr(alternate, "_windows", lambda: None)
    return stock, stock_zip, package, stock_bytes, bytes(shim)


def peer_inputs(tmp_path, prerequisites, side):
    stock, stock_zip, package, _, _ = prerequisites
    root = tmp_path / side
    home = root / "home"
    home.mkdir(parents=True, exist_ok=True)
    inputs = witness.Inputs(side, alternate.PLATFORM, root / "peer.exe", [], stock / alternate.EXE,
                            root / "fixture.dll", root, root / "output", "source")
    env = {"HOME": str(home), "USERPROFILE": str(home), "NETCOREDBG_PATH": str(inputs.debugger)}
    kwargs = {"stock_archive": stock_zip, "alternate_package": package,
              "trusted_adapter_sha256": alternate.pair.sha256(stock / alternate.EXE)}
    return inputs, env, kwargs


def setup_peer(tmp_path, prerequisites, side):
    inputs, env, kwargs = peer_inputs(tmp_path, prerequisites, side)
    return alternate.prepare(inputs, env, **kwargs)


def test_private_manifest_and_caches_are_independent(tmp_path, prerequisites):
    stock, stock_zip, _, stock_bytes, shim = prerequisites
    inputs, env, kwargs = peer_inputs(tmp_path, prerequisites, "native")
    native = alternate.prepare(inputs, env, **kwargs)
    reference = setup_peer(tmp_path, prerequisites, "python")

    manifest = json.loads((native.install / alternate.MANIFEST).read_bytes())
    assert manifest == {
        "schema": "netcoredbg-mcp.native-debugger-install/1",
        "asset": stock_zip.name,
        "archiveSha256": alternate.pair.sha256(stock_zip),
        "files": [{"path": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
                  for name, data in sorted(stock_bytes.items())],
    }
    assert env["NETCOREDBG_PATH"] == str(native.debugger)
    assert native.cache != reference.cache
    assert native.cache.read_bytes() == reference.cache.read_bytes() == shim
    assert not (reference.install / alternate.MANIFEST).exists()
    reference.debugger.with_name("dbgshim.dll").write_bytes(shim)
    assert (stock / alternate.SHIM).read_bytes() == stock_bytes[alternate.SHIM]
    assert (native.install / alternate.SHIM).read_bytes() == stock_bytes[alternate.SHIM]


@pytest.mark.parametrize("failure,reason", [
    ("tampered-package", "does not match the NuGet catalog"),
    ("wrong-member", "lacks the exact x64 DbgShim member"),
    ("tampered-stock-archive", "does not match the pinned release"),
    ("tampered-stock-tree", "Stock tree bytes differ"),
    ("untrusted-adapter", "does not match the original lifecycle witness"),
    ("reused-home", "managed fixture home must be fresh"),
])
def test_prepare_refuses_untrusted_inputs_before_copy(
    tmp_path, monkeypatch, prerequisites, failure, reason,
):
    stock, stock_zip, package, stock_bytes, shim = prerequisites
    inputs, env, kwargs = peer_inputs(tmp_path, prerequisites, "native")
    managed = inputs.root / "home" / ".netcoredbg-mcp"
    if failure == "tampered-package":
        data = package.read_bytes()
        package.write_bytes(bytes([data[0] ^ 1]) + data[1:])
    elif failure == "wrong-member":
        data = archive_bytes({"other/dbgshim.dll": shim})
        package.write_bytes(data)
        pin_package(monkeypatch, data)
    elif failure == "tampered-stock-archive":
        data = stock_zip.read_bytes()
        stock_zip.write_bytes(bytes([data[0] ^ 1]) + data[1:])
    elif failure == "tampered-stock-tree":
        (stock / alternate.SHIM).write_bytes(b"x" * len(stock_bytes[alternate.SHIM]))
    elif failure == "untrusted-adapter":
        kwargs["trusted_adapter_sha256"] = "0" * 64
    elif failure == "reused-home":
        managed.mkdir()
    with pytest.raises(ValueError, match=reason):
        alternate.prepare(inputs, env, **kwargs)
    assert env["NETCOREDBG_PATH"] == str(inputs.debugger)
    assert sorted(managed.iterdir()) == [] if failure == "reused-home" else not managed.exists()


def test_unhosted_download_refuses_before_network(tmp_path, monkeypatch):
    monkeypatch.setattr(alternate, "_windows", lambda: None)
    monkeypatch.delenv("RUNNER_ENVIRONMENT", raising=False)
    with pytest.raises(ValueError, match="requires the isolated Windows"):
        alternate.fetch_alternate_package(tmp_path / "shim.nupkg")


@pytest.fixture
def receiver(tmp_path, monkeypatch, prerequisites):
    def start(side="native"):
        fixture = setup_peer(tmp_path, prerequisites, side)
        tree = fixture.install
        if fixture.native:
            tree = fixture.managed / (alternate.STAGE_PREFIX + "a" * 32)
            shutil.copytree(fixture.install, tree)
        (tree / alternate.SHIM).write_bytes(prerequisites[-1])
        adapter_id = (123, 5.0)
        target_id = (456, 6.0)
        image = tree / alternate.EXE
        module = tree / alternate.SHIM
        runtime = tmp_path / "dotnet/shared/Microsoft.NETCore.App/8.0.21/coreclr.dll"
        adapter = {"pid": adapter_id[0], "birth": adapter_id[1],
                   "image": str(image), "role": "descendant"}
        launch = {"pid": target_id[0], "birth": target_id[1], "generation": "issued",
                  "osProcess": {"parent": adapter_id}}
        owned = SimpleNamespace(known={adapter_id: adapter}, generations={"issued": target_id},
                                ancestry=lambda current: current == adapter_id)
        live = {adapter_id: SimpleNamespace(exe=lambda: str(image)),
                target_id: SimpleNamespace(ppid=lambda: adapter_id[0])}
        monkeypatch.setattr(witness, "live", lambda pid, birth: live.get((pid, birth)))
        monkeypatch.setattr(witness, "windows_shim_modules",
                            lambda pid: [module] if pid == adapter_id[0] else [])
        return fixture, owned, launch, live, module, runtime

    return start


@pytest.mark.parametrize("peer,selection", [("native", "native-private-stage"),
                                           ("python", "reference-disposable-adjacent")])
def test_selection_requires_the_actual_peer_specific_module(receiver, peer, selection):
    fixture, owned, launch, _, module, runtime = receiver(peer)
    result = alternate.observe_selection(
        fixture, owned, launch,
        runtime_modules=lambda pid: [runtime] if pid == launch["pid"] else [],
    )
    assert (result["selection"], result["module"]["path"], result["runtimeModule"]["version"]) == (
        selection, str(module), "8.0.21")


@pytest.mark.parametrize("failure,reason", [
    ("wrong-module-path", "did not load its one expected adjacent shim"),
    ("multiple-modules", "did not load its one expected adjacent shim"),
    ("stock-shim", "must match the trusted executable and official alternate bytes"),
    ("wrong-adapter", "must match the trusted executable and official alternate bytes"),
    ("wrong-runtime", "did not load Microsoft.NETCore.App 8 CoreCLR"),
    ("replaced-adapter", "lineage changed during module sampling"),
    ("wrong-generation", "not the retained launch generation"),
])
def test_selection_refuses_substitute_evidence(receiver, monkeypatch, failure, reason):
    fixture, owned, launch, live, module, runtime = receiver()
    if failure == "wrong-module-path":
        monkeypatch.setattr(witness, "windows_shim_modules", lambda _pid: [fixture.cache])
    elif failure == "multiple-modules":
        monkeypatch.setattr(witness, "windows_shim_modules", lambda _pid: [fixture.cache, module])
    elif failure == "wrong-adapter":
        module.with_name("netcoredbg.exe").write_bytes(b"foreign-adapter")
    elif failure == "stock-shim":
        shutil.copyfile(fixture.install / alternate.SHIM, module)
    elif failure == "wrong-runtime":
        runtime = runtime.parent.parent / "9.0.1" / runtime.name
    elif failure == "replaced-adapter":
        def replace(_pid):
            del live[tuple(launch["osProcess"]["parent"])]
            return [module]
        monkeypatch.setattr(witness, "windows_shim_modules", replace)
    elif failure == "wrong-generation":
        launch["generation"] = "another"
    with pytest.raises(ValueError, match=reason):
        alternate.observe_selection(fixture, owned, launch, runtime_modules=lambda _pid: [runtime])


EOF = {"exit_code": 0, "escalated": False, "stdout_eof": True, "residual_stdout": ""}


@pytest.mark.parametrize("failure,reason", [
    ("missing-stop", "did not establish the real stop"),
    ("forced-eof", "did not exit naturally at EOF"),
    ("retained-owner", "survived peer EOF"),
    ("retained-stage", "survived peer EOF"),
    ("shared-stock-changed", "Stock tree bytes differ"),
    ("native-install-changed", "Stock tree bytes differ"),
])
def test_teardown_refuses_unproven_cleanup(tmp_path, prerequisites, failure, reason):
    fixture = setup_peer(tmp_path, prerequisites, "native")
    selection = {"stockAfterStop": {}}
    spoken = EOF.copy()
    remaining = []
    if failure == "missing-stop":
        selection.clear()
    elif failure == "forced-eof":
        spoken["escalated"] = True
    elif failure == "retained-owner":
        remaining.append({"pid": 42, "birth": 3.0})
    elif failure == "retained-stage":
        (fixture.managed / (alternate.STAGE_PREFIX + "a" * 32)).mkdir()
    elif failure == "shared-stock-changed":
        (fixture.stock / alternate.SHIM).write_bytes(b"changed")
    elif failure == "native-install-changed":
        (fixture.install / alternate.SHIM).write_bytes(b"changed")
    with pytest.raises(ValueError, match=reason):
        alternate.require_teardown(fixture, selection, spoken, remaining)
    assert "teardown" not in selection


def test_reference_cleanup_preserves_only_its_disposable_replacement(receiver):
    fixture, _, _, _, _, _ = receiver("python")
    selection = {"stockAfterStop": {}}
    alternate.require_teardown(fixture, selection, EOF, [])
    assert selection["stockAfterEof"]["privateInstallShimSha256"] == fixture.alternate_hash
