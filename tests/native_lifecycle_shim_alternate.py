"""Windows-only alternate DbgShim fixture and exact-lifetime loader witness."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import platform
import re
import shutil
import stat
import struct
import sys
import time
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from . import native_installed_pair as pair

if TYPE_CHECKING:
    from collections.abc import Callable

    from .native_lifecycle_launch import Inputs, Owned, Peer

PLATFORM = "windows-x64"
PACKAGE = "microsoft.diagnostics.dbgshim.win-x64"
VERSION = "8.0.547301"
CATALOG = f"https://api.nuget.org/v3/catalog0/data/2024.09.24.19.22.47/{PACKAGE}.{VERSION}.json"
PACKAGE_URL = f"https://api.nuget.org/v3-flatcontainer/{PACKAGE}/{VERSION}/{PACKAGE}.{VERSION}.nupkg"
PACKAGE_SHA512 = (
    "2qLxcDquDnctdRsMUoMPfCbUXCQo78ZttNxM7DCGMgXjV79fogncvd0ZGT4txHYmwjpV3FUn/VDpKnIXoPWhUg=="
)
PACKAGE_SIZE = 104466
MEMBER = "runtimes/win-x64/native/dbgshim.dll"
MEMBER_SIZE = 143904
STOCK_ARCHIVE_SIZE = 3524161
MAX_ENTRIES = 4096
MAX_FILE = 128 * 1024 * 1024
MAX_SHIM = 32 * 1024 * 1024
MAX_TOTAL = 256 * 1024 * 1024
MAX_JSON = 2 * 1024 * 1024
EXE = "netcoredbg/netcoredbg.exe"
SHIM = "netcoredbg/dbgshim.dll"
MANIFEST = ".native-debugger-manifest.json"
STAGE_PREFIX = ".native-shim-stage-"

require = pair.require


def _windows() -> None:
    require(sys.platform == "win32" and struct.calcsize("P") == 8 and
            platform.machine().lower() in pair.MACHINES,
            "The alternate shim scope requires a Windows x64 observer")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _pinned_member(data: bytes) -> bytes:
    verified = hashlib.sha512(data).digest() == base64.b64decode(PACKAGE_SHA512)
    require(len(data) == PACKAGE_SIZE and verified,
            "The Microsoft alternate package does not match the NuGet catalog")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        matches = [entry for entry in archive.infolist() if entry.filename == MEMBER]
        require(len(matches) == 1 and matches[0].file_size == MEMBER_SIZE,
                "The pinned package lacks the exact x64 DbgShim member")
        with archive.open(matches[0]) as member:
            shim = member.read(MEMBER_SIZE + 1)
    require(len(shim) == MEMBER_SIZE and len(shim) >= 64 and shim[:2] == b"MZ",
            "The pinned DbgShim member is not a Windows PE")
    offset = struct.unpack_from("<I", shim, 60)[0]
    require(64 <= offset <= len(shim) - 26 and shim[offset:offset + 6] == b"PE\0\0\x64\x86" and
            shim[offset + 24:offset + 26] == b"\x0b\x02",
            "The pinned DbgShim member is not x64 PE32+")
    return shim


def fetch_alternate_package(destination: Path) -> Path:
    """Fetch once on the already admitted hosted runner. Never replace an existing file."""
    _windows()
    require(os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted" and
            os.environ.get("GITHUB_REPOSITORY") == "thebtf/netcoredbg-mcp" and
            os.environ.get("RUNNER_OS") == "Windows" and os.environ.get("RUNNER_ARCH") == "X64",
            "Fetching the alternate shim requires the isolated Windows x64 runner")
    require(destination.is_absolute() and not os.path.lexists(destination) and
            destination.resolve().is_relative_to(pair.runner_temp()),
            "The alternate package needs a fresh hosted scratch path")
    opener = urllib.request.build_opener(_NoRedirect())
    with opener.open(PACKAGE_URL, timeout=20) as response:
        data = response.read(PACKAGE_SIZE + 1)
    _pinned_member(data)
    with destination.open("xb") as stream:
        stream.write(data)
    return destination


def verified_member_sha256(package: Path) -> str:
    _local_file(package, PACKAGE_SIZE)
    return hashlib.sha256(_pinned_member(package.read_bytes())).hexdigest()


@dataclass(frozen=True)
class File:
    path: str
    size: int
    sha256: str

    def receipt(self) -> dict:
        return {"path": self.path, "size": self.size, "sha256": self.sha256}


def _no_reparse(path: Path) -> os.stat_result:
    result = path.lstat()
    require(not stat.S_ISLNK(result.st_mode) and
            not getattr(result, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT,
            f"Unexpected link or reparse point: {path}")
    return result


def _local_file(path: Path, maximum: int) -> os.stat_result:
    result = _no_reparse(path)
    require(stat.S_ISREG(result.st_mode) and result.st_size <= maximum,
            f"Expected a bounded regular file: {path}")
    return result


def _archive_files(path: Path) -> tuple[File, ...]:
    asset, trusted_hash, _ = pair.STOCK[PLATFORM]
    require(path.name == asset and
            _local_file(path, STOCK_ARCHIVE_SIZE).st_size == STOCK_ARCHIVE_SIZE,
            "Expected the original pinned Samsung stock ZIP")
    files = []
    seen = set()
    total = 0
    with path.open("rb") as stream:
        require(hashlib.file_digest(stream, "sha256").hexdigest() == trusted_hash,
                "The Samsung stock ZIP does not match the pinned release")
        with zipfile.ZipFile(stream) as archive:
            for entry in archive.infolist():
                name = entry.filename
                while name.startswith("./"):
                    name = name[2:]
                if entry.is_dir():
                    name = name.rstrip("/")
                parts = name.split("/")
                folded = name.casefold()
                safe_parts = all(part and not part.endswith((".", " ")) and
                                 not re.search(r'[\x00-\x1f<>:"\\|?*]', part) for part in parts)
                require(len(name) <= 1024 and safe_parts and parts[0].casefold() != MANIFEST and
                        folded not in seen and len(seen) < MAX_ENTRIES,
                        f"Unsafe or duplicate stock ZIP member: {entry.filename}")
                seen.add(folded)
                if entry.is_dir():
                    continue
                total += entry.file_size
                maximum = MAX_SHIM if folded == SHIM else MAX_FILE
                require(entry.file_size <= maximum and total <= MAX_TOTAL and
                        stat.S_IFMT(entry.external_attr >> 16) in (0, stat.S_IFREG),
                        f"Excessive or nonregular stock ZIP member: {entry.filename}")
                digest = hashlib.sha256()
                size = 0
                with archive.open(entry) as member:
                    for block in iter(lambda: member.read(65536), b""):
                        size += len(block)
                        require(size <= entry.file_size, f"Oversized stock ZIP member: {name}")
                        digest.update(block)
                require(size == entry.file_size, f"Stock member is truncated: {name}")
                files.append(File(name, size, digest.hexdigest()))
    require({EXE, SHIM} <= {row.path for row in files},
            "The pinned stock ZIP lacks the native managed layout")
    return tuple(sorted(files, key=lambda row: row.path))


def _require_tree(root: Path, files: tuple[File, ...]) -> None:
    expected = {item.path: item for item in files}
    parents = {parent.as_posix() for name in expected for parent in Path(name).parents}
    stack = [root]
    while stack:
        directory = stack.pop()
        require(stat.S_ISDIR(_no_reparse(directory).st_mode),
                f"Expected stock directory: {directory}")
        for path in directory.iterdir():
            mode = _no_reparse(path).st_mode
            name = path.relative_to(root).as_posix()
            if stat.S_ISDIR(mode):
                require(name in parents, f"Unexpected stock directory: {path}")
                stack.append(path)
                continue
            item = expected.pop(name, None)
            require(item is not None and _local_file(path, item.size).st_size == item.size and
                    pair.sha256(path) == item.sha256,
                    f"Stock tree bytes differ from the verified files: {path}")
    require(not expected, f"The stock tree is missing verified files: {sorted(expected)}")


@dataclass(frozen=True)
class Fixture:
    peer: str
    managed: Path
    install: Path
    debugger: Path
    cache: Path
    stock: Path
    stock_archive: Path
    archive_hash: str
    files: tuple[File, ...]
    native_files: tuple[File, ...]
    adapter_hash: str
    stock_shim_hash: str
    alternate_hash: str

    @property
    def native(self) -> bool:
        return self.peer == "native"


def prepare(inputs: Inputs, env: dict[str, str], *, stock_archive: Path, alternate_package: Path,
            trusted_adapter_sha256: str) -> Fixture:
    """Stage private copies under the observer's existing per-peer home, before spawn."""
    _windows()
    require(inputs.platform == PLATFORM and inputs.peer in ("native", "python"),
            "Unsupported alternate-shim peer")
    root = inputs.root.resolve(strict=True)
    home = root / "home"
    for parent in (home, *home.parents):
        require(stat.S_ISDIR(_no_reparse(parent).st_mode),
                f"Expected a real private home ancestor: {parent}")
    require(all(env.get(key) == str(home) for key in ("HOME", "USERPROFILE")) and
            env.get("NETCOREDBG_PATH") == str(inputs.debugger),
            "The peer has no matching private child environment")
    stock = inputs.debugger.parent.parent.resolve(strict=True)
    require(inputs.debugger == stock / EXE and
            not stock.is_relative_to(root) and not root.is_relative_to(stock),
            "Expected a separate immutable stock source in the exact Samsung layout")
    managed = home / ".netcoredbg-mcp"
    require(not os.path.lexists(managed),
            "The managed fixture home must be fresh and private to this peer")
    files = _archive_files(stock_archive)
    _require_tree(stock, files)
    by_name = {item.path: item for item in files}
    require(by_name[EXE].sha256 == trusted_adapter_sha256,
            "The verified stock adapter does not match the original lifecycle witness")
    _local_file(alternate_package, PACKAGE_SIZE)
    with alternate_package.open("rb") as stream:
        shim = _pinned_member(stream.read(PACKAGE_SIZE + 1))
    alternate_hash = hashlib.sha256(shim).hexdigest()
    stock_shim_hash = by_name[SHIM].sha256
    require(alternate_hash != stock_shim_hash, "The official alternate is byte-identical to stock")
    archive_hash = pair.STOCK[PLATFORM][1]
    manifest = json.dumps({
        "schema": "netcoredbg-mcp.native-debugger-install/1",
        "asset": stock_archive.name,
        "archiveSha256": archive_hash,
        "files": [item.receipt() for item in files],
    }, sort_keys=True).encode("utf-8")
    files_size = sum(item.size for item in files)
    require(len(manifest) <= MAX_JSON and
            files_size + len(manifest) + max(0, len(shim) - by_name[SHIM].size) <= MAX_TOTAL,
            "The archive-derived fixture would exceed native staging limits")
    managed.mkdir()
    install = managed / "netcoredbg" if inputs.peer == "native" else managed / "reference-adapter"
    shutil.copytree(stock, install)
    native_files = (*files, File(MANIFEST, len(manifest), hashlib.sha256(manifest).hexdigest()))
    if inputs.peer == "native":
        with (install / MANIFEST).open("xb") as stream:
            stream.write(manifest)
    _require_tree(install, native_files if inputs.peer == "native" else files)
    cache = managed / "dbgshim" / VERSION / "dbgshim.dll"
    cache.parent.mkdir(parents=True)
    with cache.open("xb") as stream:
        stream.write(shim)
    debugger = install / EXE
    env["NETCOREDBG_PATH"] = str(debugger)
    return Fixture(inputs.peer, managed, install, debugger, cache, stock, stock_archive,
                   archive_hash, files, native_files, trusted_adapter_sha256,
                   stock_shim_hash, alternate_hash)


def _stages(fixture: Fixture) -> list[str]:
    _no_reparse(fixture.managed)
    return sorted(str(path) for path in fixture.managed.iterdir()
                  if path.name.casefold().startswith(STAGE_PREFIX))


def _runtime_config(program: Path) -> dict:
    path = program.with_suffix(".runtimeconfig.json")
    _local_file(path, MAX_JSON)
    options = json.loads(path.read_bytes())["runtimeOptions"]
    frameworks = [options["framework"]] if "framework" in options else options.get("frameworks", [])
    versions = [row["version"] for row in frameworks if row.get("name") == "Microsoft.NETCore.App"]
    require(len(versions) == 1 and re.fullmatch(r"8\.[0-9]+\.[0-9]+", versions[0]) is not None,
            "The alternate shim requires a framework-dependent Microsoft.NETCore.App 8 target")
    return {"path": str(path), "sha256": pair.sha256(path), "requestedVersion": versions[0]}


def observe_selection(fixture: Fixture, owned: Owned, launch: dict, *,
                      runtime_modules: Callable[[int], list[Path]]) -> dict:
    """Sample the sole shim in the actual launched target's original live adapter."""
    from . import native_lifecycle_launch as witness

    target_id = (launch["pid"], launch["birth"])
    require(owned.generations.get(launch["generation"]) == target_id,
            "The target is not the retained launch generation")
    adapter_id = tuple(launch["osProcess"]["parent"])
    adapter = witness.need(owned.known.get(adapter_id[0]), "The target parent was never observed")
    require((adapter["pid"], adapter["birth"]) == adapter_id,
            "The target parent is not an observed adapter incarnation")
    image = Path(adapter["image"])
    require(image.is_absolute(), "The adapter image must have an absolute loader path")
    stage = None
    if fixture.native:
        stage = image.parent.parent
        require(re.fullmatch(re.escape(STAGE_PREFIX) + r"[0-9a-f]{32}", stage.name) is not None and
                witness.same_path(stage.parent, fixture.managed) and
                witness.same_path(image, stage / EXE) and
                len(_stages(fixture)) == 1,
                "The native adapter did not run from its one private stage")
        _no_reparse(stage)
        _no_reparse(image.parent)
    else:
        require(witness.same_path(image, fixture.debugger) and not _stages(fixture),
                "The reference adapter did not run from its own disposable adjacent tree")

    def require_same_processes() -> None:
        target = witness.live(*target_id)
        process = witness.live(*adapter_id)
        require(target is not None and process is not None and target.ppid() == adapter_id[0] and
                owned.ancestry(adapter_id) and witness.same_path(process.exe(), image),
                "The original target, adapter, or peer lineage changed during module sampling")

    require_same_processes()
    modules = witness.windows_shim_modules(adapter_id[0])
    expected = image.with_name("dbgshim.dll")
    require(len(modules) == 1 and modules[0].is_absolute() and
            witness.same_path(modules[0], expected),
            f"The adapter did not load its one expected adjacent shim: {modules}")
    _local_file(image, MAX_FILE)
    _local_file(modules[0], MAX_SHIM)
    image_hash = pair.sha256(image)
    module_hash = pair.sha256(modules[0])
    require(image_hash == fixture.adapter_hash and module_hash == fixture.alternate_hash,
            "The adapter and shim must match the trusted executable and official alternate bytes")
    runtime = runtime_modules(target_id[0])
    require(len(runtime) == 1 and runtime[0].is_absolute() and
            runtime[0].name.casefold() == "coreclr.dll" and
            runtime[0].parent.parent.name.casefold() == "microsoft.netcore.app" and
            re.fullmatch(r"8\.[0-9]+\.[0-9]+", runtime[0].parent.name) is not None,
            f"The same target did not load Microsoft.NETCore.App 8 CoreCLR: {runtime}")
    require_same_processes()
    return {
        "source": "windows-toolhelp-modules",
        "selection": "native-private-stage" if fixture.native else "reference-disposable-adjacent",
        "adapter": {**adapter, "role": "adapter", "sha256": image_hash},
        "target": {"pid": target_id[0], "birth": target_id[1]},
        "module": {"path": str(modules[0]), "sha256": module_hash},
        "runtimeModule": {"path": str(runtime[0]), "version": runtime[0].parent.name},
        "stage": None if stage is None else str(stage),
    }


def _unchanged(fixture: Fixture) -> dict:
    _require_tree(fixture.stock, fixture.files)
    require(pair.sha256(fixture.stock_archive) == fixture.archive_hash,
            "The shared stock ZIP changed")
    _local_file(fixture.cache, MEMBER_SIZE)
    require(pair.sha256(fixture.cache) == fixture.alternate_hash, "The private shim cache changed")
    if fixture.native:
        _require_tree(fixture.install, fixture.native_files)
    else:
        replaced = File(SHIM, MEMBER_SIZE, fixture.alternate_hash)
        _require_tree(fixture.install, tuple(replaced if item.path == SHIM else item
                                             for item in fixture.files))
    return {
        "archiveSha256": fixture.archive_hash,
        "adapterSha256": fixture.adapter_hash,
        "adjacentShimSha256": fixture.stock_shim_hash,
        "stockFileCount": len(fixture.files),
        "privateInstallShimSha256": (fixture.stock_shim_hash if fixture.native
                                     else fixture.alternate_hash),
    }


def require_original_peer_only(
    original: list[dict], remaining: list[dict], anchor: tuple[int, float],
) -> None:
    ids = {(row["pid"], row["birth"]) for row in original}
    retained = {(row["pid"], row["birth"]) for row in remaining}
    require(anchor in retained and retained <= ids,
            f"A process outside the original peer tree remains after stop_debug: {remaining}")


async def observe(fixture: Fixture, peer: Peer, owned: Owned, program: Path, cwd: Path, nonce: str,
                  stages: dict, *, runtime_modules: Callable[[int], list[Path]]) -> dict:
    """Run one public launch/stop; record the selection before stopping that lifetime."""
    from . import native_lifecycle_launch as witness

    config = _runtime_config(program)
    cold = await witness.await_idle(peer)
    witness.observations.require_not_live(cold)
    owned.sample()
    cold_processes = any(row["role"] in ("adapter", "fixture") for row in owned.known.values())
    require(not _stages(fixture) and not cold_processes,
            "The alternate scope requires a cold peer and no existing stage")
    original = owned.remaining()
    generation = f"{nonce}-alternate"
    start_id = peer.next_id
    reply = await witness.start_session(peer, program, cwd, generation, stop_at_entry=True)
    at_entry = stages["entry"] = await witness.entry_stop(peer, owned, program)
    stages["resume"] = await witness.resume_to_running(peer, program, at_entry)
    collected = await witness.collect_lifetime(peer, owned, program, generation, at_entry)
    launched = await witness.finish_launch(peer, owned, program, cwd, generation, collected, reply)
    stages["launches"].append(launched)
    selection = stages["shimSelection"] = {
        "startRequestId": start_id,
        **observe_selection(fixture, owned, launched, runtime_modules=runtime_modules),
        "runtimeConfig": config,
        "stock": {"archive": fixture.stock_archive.name, "release": pair.STOCK_RELEASE,
                  "archiveSha256": fixture.archive_hash, "adapterSha256": fixture.adapter_hash,
                  "adjacentShimSha256": fixture.stock_shim_hash},
        "privateManifest": ({"origin": "test-fixture-derived-from-verified-samsung-zip",
                             "sha256": fixture.native_files[-1].sha256}
                            if fixture.native else None),
        "alternate": {"catalog": CATALOG, "package": PACKAGE, "version": VERSION,
                      "packageSha512": PACKAGE_SHA512, "member": MEMBER,
                      "memberSha256": fixture.alternate_hash, "cachePath": str(fixture.cache)},
    }
    stop_id = peer.next_id
    stop = await witness.stop_and_confirm(peer, owned, generation)
    stages["stops"].append(stop)
    witness.observations.require_not_live(stop["idleState"])
    adapter = selection["adapter"]
    deadline = time.monotonic() + witness.EXIT_TIMEOUT
    while witness.live(adapter["pid"], adapter["birth"]) is not None or _stages(fixture):
        require(time.monotonic() < deadline,
                "The original adapter or private stage survived stop_debug")
        await asyncio.sleep(0.1)
    owned.sample()
    remaining = owned.remaining()
    require_original_peer_only(original, remaining, owned.anchor)
    selection["stop"] = {"requestId": stop_id, "generation": generation,
                         "originalPeerTree": original, "remainingOwned": remaining,
                         "retainedStagePaths": _stages(fixture)}
    selection["stockAfterStop"] = _unchanged(fixture)
    return selection


def require_teardown(
    fixture: Fixture, selection: dict, spoken: dict, remaining: list[dict],
) -> None:
    """Complete the witness only after natural peer EOF and no remaining owner or stage."""
    require("stockAfterStop" in selection, "The alternate scope did not establish the real stop")
    require(spoken["exit_code"] == 0 and spoken["escalated"] is False and
            spoken["stdout_eof"] is True and not spoken["residual_stdout"].strip(),
            "The alternate-shim peer did not exit naturally at EOF")
    require(not remaining and not _stages(fixture), "An owned process or stage survived peer EOF")
    selection["stockAfterEof"] = _unchanged(fixture)
    selection["teardown"] = {"exitCode": 0, "remainingOwned": [], "retainedStagePaths": []}
