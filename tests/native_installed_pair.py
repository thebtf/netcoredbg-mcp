"""Shared installed-pair setup for the hosted native diagnostics.

One hosted x64 run needs the same five things before it can observe a peer: an admitted
disposable runner, a self-contained candidate package built from this checkout, the
hash-pinned stock adapter, the frozen released wheel, and a private environment for the
peer that it starts. This module owns exactly those steps, so the NCD-037 lifecycle
diagnostic and the NCD-043 content diagnostic do not each carry a copy of them.

The interface a driver uses, unchanged by which card owns it::

    HOSTS, RIDS                                 platform tables of the candidate host
    owned_scratch(label, platform, run_id, attempt) -> Path
    owned_evidence(label, platform, run_id, attempt) -> Path
    admission(card, platform, checkout, source_sha, *, run_id, attempt,
              owned_children) -> dict
    build(platform, checkout, scratch) -> Path  one hashed ZIP of the candidate bundle
    unpack(package, root, host) -> Path         a fresh private install of those bytes
    packaged_host_sha(package, host) -> str
    stock_adapter(platform, work) -> Path      the verified 3.2.0-1092 executable
    environment(workspace, executable, adapter) -> dict
    require_no_python(env) -> list[str]
    save(path, value), sha256(path), tail_text(path), command(argv, cwd, timeout)

Nothing here launches a peer, builds a fixture or judges an observation; a driver keeps
its own card, archive layout and claim. The bounds below are the archive and stream
limits that already apply to the hosted diagnostics.

A driver moving onto this module changes exactly three things: it passes its card and run
identity to :func:`admission` (which now refuses a run/attempt that is not the hosted one,
so a caller no longer repeats those environment checks itself), it chooses its own
``label`` for :func:`owned_scratch` and :func:`owned_evidence` (which build
``ncd-<label>-<platform>-<run>-<attempt>`` and ``ncd-<label>-evidence-...``), and any
workflow path it hardcodes follows that name. The remaining helpers keep the signatures
the hosted diagnostics already call.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

from .installed_reference_consumer import require

__all__ = [
    "HOSTS",
    "RIDS",
    "RUNNERS",
    "STOCK",
    "STOCK_RELEASE",
    "admission",
    "build",
    "command",
    "dotnet_host",
    "environment",
    "owned_evidence",
    "owned_scratch",
    "packaged_host_sha",
    "require_no_python",
    "runner_temp",
    "save",
    "sha256",
    "stock_adapter",
    "tail_text",
    "unpack",
]

HOSTS = {"windows-x64": "NetCoreDbg.Mcp.Stateless.exe", "linux-x64": "NetCoreDbg.Mcp.Stateless",
         "linux-arm64": "NetCoreDbg.Mcp.Stateless"}
RIDS = {"windows-x64": "win-x64", "linux-x64": "linux-x64", "linux-arm64": "linux-arm64"}
RUNNERS = {"windows-x64": ("Windows", "win32"), "linux-x64": ("Linux", "linux"), "linux-arm64": ("Linux", "linux")}
MACHINES = frozenset({"amd64", "x86_64"})
ARM64_MACHINES = frozenset({"arm64", "aarch64"})
LINUX_LAUNCH_HELPER = "netcoredbg-mcp-linux-launch"
LINUX_HELPERS = (LINUX_LAUNCH_HELPER, "netcoredbg-adapter-stdout")
SHA_PATTERN = re.compile("[0-9a-f]{40}")

STOCK_RELEASE = "3.2.0-1092"
STOCK = {
    "windows-x64": (
        "netcoredbg-win64.zip",
        "3c410a45fa502415203a94fcb88654af65bf8e3dac158a5527a722e7a6b9274a",
        "netcoredbg.exe",
    ),
    "linux-x64": (
        "netcoredbg-linux-amd64.tar.gz",
        "080eb3b2d2152465f599d3b33d1ee6e747794e11cc0a3773ec689f5e5f2c5afa",
        "netcoredbg",
    ),
    "linux-arm64": (
        "netcoredbg-linux-arm64.tar.gz",
        "065ff49badec8a695dbea2de6ab6a330c774a191e426a217ab8cc05250627ccb",
        "netcoredbg",
    ),
}

BUILD_TIMEOUT = 2400
TAIL_BYTES = 4096
MAX_ARTIFACT_BYTES = 64 * 1024 * 1024
PYTHON_NAMES = frozenset({"python", "python3", "python.exe", "python3.exe"})


# ── small shared helpers ─────────────────────────────────────────────────


def stream_sha256(stream) -> str:
    digest = hashlib.sha256()
    buffer = memoryview(bytearray(256 * 1024))
    while size := stream.readinto(buffer):
        digest.update(buffer[:size])
    return digest.hexdigest()


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return stream_sha256(stream)


def save(path: Path, value) -> None:
    data = json.dumps(
        value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode("utf-8")
    require(len(data) <= MAX_ARTIFACT_BYTES, f"{path.name} exceeds the artifact size bound")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as stream:
        stream.write(data + b"\n")


def tail_text(path: Path, limit: int = TAIL_BYTES) -> dict:
    """The bounded end of one captured stream, plus the size it had."""
    require(path.is_file(), f"missing diagnostic stream {path.name}")
    size = path.stat().st_size
    with path.open("rb") as stream:
        stream.seek(max(0, size - limit))
        data = stream.read(limit)
    return {"bytes": size, "tail": data.decode("utf-8", errors="replace")}


def command(argv: list[str], cwd: Path, timeout: int) -> None:
    result = subprocess.run(argv, cwd=cwd, timeout=timeout, capture_output=True)
    if result.returncode != 0:
        output = (result.stdout + result.stderr).decode("utf-8", errors="replace")
        raise ValueError(f"{argv[:2]} failed with {result.returncode}:\n{output[-4000:]}")


# ── owned scratch and archive ────────────────────────────────────────────


def runner_temp() -> Path:
    temp = os.environ.get("RUNNER_TEMP") or ""
    require(bool(temp) and Path(temp).is_dir(), "the runner reports no temporary directory")
    return Path(temp).resolve()


def owned_scratch(label: str, platform_key: str, run_id: int, attempt: int) -> Path:
    """The one scratch directory this run may create and remove."""
    return runner_temp() / f"ncd-{label}-{platform_key}-{run_id}-{attempt}"


def owned_evidence(label: str, platform_key: str, run_id: int, attempt: int) -> Path:
    """The archive this run writes; it outlives the scratch so it can be uploaded."""
    return runner_temp() / f"ncd-{label}-evidence-{platform_key}-{run_id}-{attempt}"


# ── admission ────────────────────────────────────────────────────────────


def admission(
    card: str,
    platform_key: str,
    checkout: Path,
    source_sha: str,
    *,
    run_id: int,
    attempt: int,
    owned_children: int,
) -> dict:
    """Refuse unless this is the disposable hosted run at the exact source it claims."""
    require(
        platform_key in RUNNERS,
        f"unsupported native platform {platform_key!r}",
    )
    require(run_id > 0 and attempt > 0, "missing run identity")
    require(
        os.environ.get("GITHUB_RUN_ID") == str(run_id),
        "the run id is not this hosted run",
    )
    require(
        os.environ.get("GITHUB_RUN_ATTEMPT") == str(attempt),
        "the attempt is not this hosted attempt",
    )
    runner_os, sys_platform = RUNNERS[platform_key]
    require(
        os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted",
        "an isolated GitHub-hosted runner is required",
    )
    require(
        os.environ.get("GITHUB_REPOSITORY") == "thebtf/netcoredbg-mcp",
        "the runner does not belong to this repository",
    )
    require(os.environ.get("RUNNER_OS") == runner_os, f"the runner is not {runner_os}")
    arch = "ARM64" if platform_key == "linux-arm64" else "X64"
    require(os.environ.get("RUNNER_ARCH", "").upper() == arch, f"the runner is not {arch.lower()}")
    require(sys.platform == sys_platform, f"this platform is not {platform_key}")
    machines = ARM64_MACHINES if arch == "ARM64" else MACHINES
    require(platform.machine().lower() in machines, f"the machine is not {arch}")
    head = subprocess.check_output(
        ["git", "rev-parse", "--verify", "HEAD"], cwd=checkout, text=True, encoding="utf-8"
    ).strip()
    require(
        SHA_PATTERN.fullmatch(source_sha) is not None and head == source_sha,
        "the checkout is not the run source",
    )
    image = ":".join(
        filter(None, (os.environ.get("ImageOS", ""), os.environ.get("ImageVersion", "")))
    )
    require(bool(image), "the runner image is not reported")
    return {
        "card": card,
        "platform": platform_key,
        "sourceSha": source_sha,
        "runnerImage": image,
        "runnerOs": runner_os,
        "runnerArch": os.environ["RUNNER_ARCH"],
        "runId": run_id,
        "attempt": attempt,
        "ownedChildren": owned_children,
    }


# ── candidate package ────────────────────────────────────────────────────


def build(platform_key: str, checkout: Path, scratch: Path) -> Path:
    """Build the self-contained candidate and package it as one hashed ZIP."""
    target = scratch / "bundle"
    require(not target.exists(), "the candidate build output already exists")
    if platform_key == "windows-x64":
        command(
            [
                "dotnet",
                "msbuild",
                "tools/native-bundle/NativeBundle.proj",
                "-restore",
                "-target:Publish",
                "-p:Configuration=Release",
                f"-p:NativeBundleOutput={target}",
                "-nr:false",
            ],
            checkout,
            BUILD_TIMEOUT,
        )
    else:
        command(
            [
                "dotnet",
                "publish",
                "host/NetCoreDbg.Mcp.Stateless/NetCoreDbg.Mcp.Stateless.csproj",
                "-c",
                "Release",
                "-r",
                RIDS[platform_key],
                "--self-contained",
                "true",
                "-p:NativeBundleRuntime=true",
                "-o",
                str(target),
            ],
            checkout,
            BUILD_TIMEOUT,
        )
    host = target / HOSTS[platform_key]
    require(host.is_file(), f"the candidate build produced no {HOSTS[platform_key]}")
    package = scratch / f"netcoredbg-mcp-native-{platform_key}.zip"
    with zipfile.ZipFile(package, "x") as archive:
        for path in sorted(target.rglob("*")):
            if path.is_dir():
                continue
            name = path.relative_to(target).as_posix()
            require("\\" not in name, "the candidate build produced a non-portable member name")
            info = zipfile.ZipInfo(name)
            info.create_system = 3
            info.compress_type = zipfile.ZIP_DEFLATED
            published_mode = path.stat().st_mode if platform_key.startswith("linux-") else (0o755 if path == host else 0o644)
            if platform_key.startswith("linux-") and PurePosixPath(name).name in LINUX_HELPERS:
                require(name in LINUX_HELPERS and path.lstat().st_mode == 0o100755,
                        f"the published Linux helper {name} must be one regular mode-755 member")
            mode = published_mode & 0o755 if published_mode & 0o111 else 0o644
            info.external_attr = (0o100000 | mode) << 16
            with path.open("rb") as source, archive.open(info, "w") as member:
                shutil.copyfileobj(source, member)
    return package


def stock_adapter(platform_key: str, work: Path) -> Path:
    """Download the pinned stock adapter release and return its unique executable."""
    archive_name, expected, executable = STOCK[platform_key]
    download = work / archive_name
    url = f"https://github.com/Samsung/netcoredbg/releases/download/{STOCK_RELEASE}/"
    with (
        urllib.request.urlopen(url + archive_name, timeout=90) as response,
        download.open("xb") as target,
    ):
        shutil.copyfileobj(response, target)
    require(sha256(download) == expected, "stock debugger archive digest differs")
    root = work / "stock"
    root.mkdir()
    if platform_key == "windows-x64":
        with zipfile.ZipFile(download) as archive:
            archive.extractall(root)
    else:
        with tarfile.open(download, "r:gz") as archive:
            archive.extractall(root, filter="data")
    found = [path for path in root.rglob(executable) if path.is_file() and os.access(path, os.X_OK)]
    require(len(found) == 1, "the stock archive has no unique executable")
    return found[0]


def unpack(package: Path, root: Path, host: str, *, require_linux_helpers: bool = False) -> Path:
    """Extract the hashed package into a fresh install and return its executable."""
    require(not root.exists(), f"the private install already exists: {root}")
    root.mkdir()
    with zipfile.ZipFile(package) as archive:
        for member in archive.infolist():
            path = PurePosixPath(member.filename)
            require(
                not path.is_absolute() and ".." not in path.parts and "\\" not in member.filename,
                "invalid native package path",
            )
            require(
                (member.external_attr >> 16) & 0o170000 != 0o120000,
                "unexpected link in the native package",
            )
        has_linux_helpers = False
        for name in LINUX_HELPERS:
            helpers = [member for member in archive.infolist()
                       if PurePosixPath(member.filename).name.casefold() == name.casefold()]
            if helpers or require_linux_helpers:
                require(len(helpers) == 1 and helpers[0].filename == name and helpers[0].create_system == 3
                        and helpers[0].external_attr >> 16 == 0o100755,
                        f"the archived Linux helper {name} must be one regular mode-755 member")
                has_linux_helpers = True
        require(not has_linux_helpers or os.name != "nt", "Linux helpers require a POSIX install")
        archive.extractall(root)
        if os.name != "nt":
            for member in archive.infolist():
                mode = (member.external_attr >> 16) & 0o755
                if member.create_system == 3 and not member.is_dir() and mode & 0o111:
                    (root / member.filename).chmod(mode)
    executable = root / host
    require(executable.is_file(), f"the extracted install has no {host}")
    return executable


def qualification_package_members(package: Path, installed: Path, platform_key: str) -> dict[str, str]:
    names = ("NetCoreDbg.Mcp.Stateless.dll", "YamlDotNet.dll")
    names += ("libcoreclr.so", *LINUX_HELPERS) if platform_key.startswith("linux-") else ("coreclr.dll",)
    result = {}
    with zipfile.ZipFile(package) as archive:
        for name in names:
            members = [entry for entry in archive.infolist()
                       if PurePosixPath(entry.filename).name.casefold() == name.casefold()]
            require(len(members) == 1 and members[0].filename == name and members[0].create_system == 3
                    and (members[0].external_attr >> 16) & 0o170000 == 0o100000,
                    f"the qualification ZIP must carry one regular root member named {name}")
            with archive.open(members[0]) as member:
                archived = stream_sha256(member)
            path = installed / name
            require(path.is_file() and not path.is_symlink() and sha256(path) == archived,
                    f"the installed {name} differs from the qualification ZIP")
            if name in LINUX_HELPERS:
                require(path.stat().st_mode & 0o7777 == 0o755,
                        f"the installed Linux helper {name} is not mode 755")
            result[name] = archived
    return result


def packaged_host_sha(package: Path, host: str) -> str:
    with zipfile.ZipFile(package) as archive:
        with archive.open(host) as member:
            return stream_sha256(member)


# ── peer environment ─────────────────────────────────────────────────────


def environment(workspace: Path, executable: Path, adapter: Path) -> dict:
    """Private homes and a PATH drawn only from the install, the .NET host and the system."""
    env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR") if key in os.environ}
    env.update(
        dict.fromkeys(
            ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "TEMP", "TMP", "TMPDIR"),
            str(workspace),
        )
    )
    path = [str(executable.parent)]
    host = dotnet_host()
    if host is not None:
        path.append(str(host.parent))
    if os.name == "nt":
        path.append(str(Path(env["SystemRoot"]) / "System32"))
    env.update(
        PATH=os.pathsep.join(path),
        NETCOREDBG_PATH=str(adapter),
        DOTNET_ADD_GLOBAL_TOOLS_TO_PATH="false",
        PYTHONUTF8="1",
        PYTHONNOUSERSITE="1",
    )
    for name in ("DOTNET_ROOT", "DOTNET_ROOT_X64"):
        if name in os.environ:
            env[name] = os.environ[name]
    return env


def hosted_windows_fixture_environment(private: dict[str, str]) -> dict[str, str]:
    """Pass only the execution markers required by the fixture's own hosted guard."""
    markers = {key: os.environ.get(key) for key in (
        "GITHUB_ACTIONS", "RUNNER_ENVIRONMENT", "GITHUB_REPOSITORY",
    )}
    require(sys.platform == "win32" and tuple(markers.values()) == (
        "true", "github-hosted", "thebtf/netcoredbg-mcp",
    ), "Windows fixtures require the isolated hosted Windows executor")
    return {**private, **markers}


def dotnet_host() -> Path | None:
    """The .NET host this runner installed, so a framework-dependent target can launch."""
    found = shutil.which("dotnet")
    return Path(found).resolve() if found else None


def require_no_python(env: dict) -> list[str]:
    """Refuse a candidate PATH that would expose an interpreter to the native host."""
    directories = [
        directory for directory in env["PATH"].split(os.pathsep) if Path(directory).is_dir()
    ]
    found = sorted(
        str(Path(directory) / entry)
        for directory in directories
        for entry in os.listdir(directory)
        if entry.casefold() in PYTHON_NAMES
    )
    require(not found, f"the candidate PATH exposes Python: {found}")
    return directories
