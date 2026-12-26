"""Stage the released mcp-mux engine and shape the two ordinary clients of one side.

Nothing here starts a process. The module fixes the facts a later capture needs
before it may start anything:

* the exact bytes of the released engine for the platform under test, pinned by
  release tag, digest and length, so a substituted binary cannot enter a run;
* one private daemon namespace per side, derived exactly as the pinned v0.33.3
  source derives it (`serverid.DaemonControlPath("", "mcp-mux")` with an empty
  base dir, and on Windows the machine-global pipe name
  `\\\\.\\pipe\\mcp-mux-<sha256(lower(path))[:16 bytes]>`), and refused before
  anything starts when the private directory cannot name a private endpoint;
* the two clients' launch shape: mux's own flags, then the released server's
  command line unaltered, then the server's project argument.

Both clients of a side share one daemon. They are launched with the same argv and
the same working directory, which is the tuple the shim hashes into a server id;
under the released declaration ``x-mux.sharing=isolated`` that one identity still
yields one owner per client. That is the shape in which "two owners, two
upstreams" separates isolation from a shared upstream. ``shared_identity=False``
keeps a per-client working directory instead and is recorded as the weaker shape
rather than reported as isolation evidence.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import urllib.request
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath

from . import native_installed_pair as pair
from .installed_reference_consumer import require
from .native_debugger_platforms import ADDITIONAL, extra_host

CARD = "NCD-043"
RELEASE = "v0.33.3"
BASE = f"https://github.com/thebtf/mcp-mux/releases/download/{RELEASE}/"
DOWNLOADS = {
    "windows-x64": (
        "mcp-mux-windows-amd64.exe",
        "fe5fc2eafb0995e93517ccc7669167dd44823234c55dcd59e03868d46996c78b",
        8280064,
    ),
    "linux-x64": (
        "mcp-mux-linux-amd64",
        "e61c9945a8e0e2292767cef6c447da0a990a55f058c6fd8ae93bcb86f59fc80e",
        8375467,
    ),
    "linux-arm64": (
        "mcp-mux-linux-arm64",
        "532b8dbe4dc522fe8e97bfe41f4d0f8e9fff024828ba7f2628faf1d84fdc531a",
        7978241,
    ),
    "macos-arm64": (
        "mcp-mux-darwin-arm64",
        "1bde4a32d0888bb000b78f618e0dd669517df0305155e995ae57ac96caa05c2f",
        8082050,
    ),
    "macos-x64": (
        "mcp-mux-darwin-amd64",
        "75fdb1bed68889e7a9b35b2ad7a668c1775e3b3903af5a588b2c05557537bee1",
        8457872,
    ),
}
ENGINE = "mcp-mux"
PIPE_PREFIX = "\\\\.\\pipe\\mcp-mux-"
TIMEOUT = 90
CLIENTS = {"a": "A", "b": "B"}
SIDES = {"reference": "r", "candidate": "c"}
# A legacy isolated owner id is "isolated-" plus the 16-hex context-key prefix.
OWNER_ID = f"isolated-{'0' * 16}"
# One daemon serves both clients of a side; each client reaches that daemon and,
# under the released isolated declaration, its own upstream.
OWNED_PER_SIDE = {"daemon": 1, "shims": len(CLIENTS), "upstreams": len(CLIENTS)}
SUN_PATH_MAX = 107


# ── pinned executable ────────────────────────────────────────────────────


def download(platform_key: str) -> tuple[str, str, int]:
    """The released asset, its digest and its length, for one supported platform."""
    require(platform_key in DOWNLOADS, f"{platform_key!r} has no released mux asset")
    return DOWNLOADS[platform_key]


def fetch(url: str, target: Path) -> None:
    with urllib.request.urlopen(url, timeout=TIMEOUT) as response:
        with target.open("xb") as stream:
            shutil.copyfileobj(response, stream)


def check(path: Path, expected: str, size: int) -> str:
    """Refuse a file that is not the released bytes this plan was admitted on."""
    observed = pair.sha256(path)
    require(observed == expected, f"the staged mux binary is not the pinned release: {observed}")
    require(path.stat().st_size == size, "the staged mux binary has an unexpected length")
    return observed


def stage(platform_key: str, work: Path, *, opener=fetch, pre_staged: Path | None = None) -> tuple[Path, dict]:
    """Require the released bytes whether supplied by the runner or downloaded here."""
    asset, expected, size = download(platform_key)
    if pre_staged is None:
        work = Path(work)
        work.mkdir(parents=True, exist_ok=True)
        staged = work / asset
        require(not staged.exists(), f"the staged mux binary already exists: {staged.name}")
        opener(BASE + asset, staged)
        require(staged.is_file(), f"the mux download produced no {asset}")
    else:
        staged = pre_staged
        require(staged.name == asset and staged.is_file() and staged.resolve(strict=True) == staged
                and os.access(staged, os.X_OK), "Wrong pre-staged mux executable")
    observed = check(staged, expected, size)
    if pre_staged is None and os.name != "nt":
        staged.chmod(0o755)
    return staged, {
        "release": RELEASE,
        "asset": asset,
        "url": BASE + asset,
        "sha256": observed,
        "bytes": size,
    }


# ── private namespace ────────────────────────────────────────────────────


def socket_length(path: PurePath) -> int:
    """The bytes a Unix socket address needs for this path, as the kernel counts them."""
    return len(os.fsencode(str(path)))


def target_path(platform_key: str, value) -> PurePath:
    """The path flavour of the platform whose endpoint is being derived."""
    download(platform_key)
    return (PureWindowsPath if platform_key == "windows-x64" else PurePosixPath)(value)


def attestable(platform_key: str) -> str:
    """Refuse a platform whose namespace this host cannot actually dial or observe."""
    download(platform_key)
    require(
        extra_host(platform_key) if platform_key in ADDITIONAL
        else (platform_key == "windows-x64") == (os.name == "nt"),
        f"a {platform_key} namespace can only be attested on that platform",
    )
    return platform_key


def ambient_temp(platform_key: str) -> PurePath:
    """The directory an unmodified environment derives `os.TempDir()` from."""
    if platform_key == "windows-x64":
        for name in ("TMP", "TEMP", "USERPROFILE"):
            value = os.environ.get(name, "").strip()
            if value:
                return PureWindowsPath(value)
        return PureWindowsPath(os.environ.get("SystemRoot") or r"C:\Windows")
    return PurePosixPath(os.environ.get("TMPDIR", "").strip() or "/tmp")


def namespace(platform_key: str, temp) -> dict:
    """The control endpoint, lock and debug log v0.33.3 derives from one temp directory.

    Every CLI call site in the pinned source passes an empty base directory, so
    `os.TempDir()` is the only knob: `TMPDIR` on Unix, the first non-empty of
    `%TMP%`, `%TEMP%`, `%USERPROFILE%` or the Windows directory on Windows.
    """
    temp = target_path(platform_key, temp)
    control = temp / f"{ENGINE}-muxd.ctl.sock"
    derived = {
        "temp": str(temp),
        "engine": ENGINE,
        "control": str(control),
        "lock": str(temp / f"{ENGINE}-muxd.lock"),
        "debugLog": str(temp / "mcp-muxd-debug.log"),
    }
    if platform_key == "windows-x64":
        # Windows maps the path above to a machine-global named pipe, so privacy
        # comes from this path being unique, never from an OS namespace.
        digest = hashlib.sha256(str(control).lower().encode("utf-8")).hexdigest()
        derived["pipe"] = PIPE_PREFIX + digest[:32]
    else:
        # The daemon also puts every owner endpoint in this directory, so the
        # longest of those must fit the kernel's socket address.
        for path in (control, temp / f"{ENGINE}-{OWNER_ID}.sock"):
            length = socket_length(path)
            limit = 103 if platform_key.startswith("macos-") else SUN_PATH_MAX
            require(length <= limit, f"{path.name} needs {length} AF_UNIX bytes")
    return derived


def private_namespace(platform_key: str, temp: Path, scratch: Path, ambient: Path) -> dict:
    """Refuse unless this private directory names a namespace nothing else can share."""
    attestable(platform_key)
    temp, scratch, ambient = Path(temp), Path(scratch), Path(ambient)
    require(temp.is_absolute(), "the private temporary directory is not absolute")
    require(
        temp.resolve().is_relative_to(scratch.resolve()),
        "the private directory is outside this run's scratch",
    )
    require(
        temp.resolve() != ambient.resolve(),
        "the private directory is the ambient temporary directory",
    )
    return namespace(platform_key, temp)


def endpoint(space: dict) -> str:
    """The address this platform actually dials: a pipe name or a socket path."""
    return space.get("pipe") or space["control"]


# ── ordinary clients ─────────────────────────────────────────────────────


def layout(scratch: Path, side: str) -> dict:
    """One private root per side; both clients of the side share its temp and home.

    Directory names stay short because a Unix owner endpoint has to fit the
    kernel's socket address inside this same directory.
    """
    require(side in SIDES, f"{side!r} is not one of the compared sides")
    root = Path(scratch) / SIDES[side]
    private = root / "p"
    return {
        "root": root,
        "private": private,
        "temp": private / "t",
        "home": private / "h",
        "evidence": private / "e",
        "shared": root / "s",
        "clients": {
            client: {"cwd": root / client, "project": root / client / "j"} for client in CLIENTS
        },
    }


def environment(where: dict, executable: Path, *, base: dict) -> dict:
    """The peer environment with every temporary and home path inside one private root."""
    env = dict(base)
    homes, temp = str(where["home"]), str(where["temp"])
    env.update(
        HOME=homes,
        USERPROFILE=homes,
        DOTNET_ADD_GLOBAL_TOOLS_TO_PATH="false",
        LOCALAPPDATA=homes,
        APPDATA=homes,
        TEMP=temp,
        TMP=temp,
        TMPDIR=temp,
        # The staged file is the engine: no launcher hop and no upgrade indirection.
        MCPMUX_ENGINE="1",
        MCPMUX_DISABLE_LAUNCHER="1",
    )
    path = [str(Path(executable).parent)]
    path.extend(part for part in env.get("PATH", "").split(os.pathsep) if part)
    env["PATH"] = os.pathsep.join(dict.fromkeys(path))
    return env


def argv(
    executable: Path, server: list[str], *, flags=(), project: Path | None = None
) -> list[str]:
    """`mcp-mux [flags] <command> [args...]`, the form the released shim documents.

    ``flags`` belong to mux and come before the command; ``server`` is the
    released server's own command line, unaltered, because mux stops parsing its
    flags at the first non-flag word.
    """
    require(bool(server), "a client needs one upstream command")
    line = [str(Path(executable)), *flags, *server]
    if project is not None:
        line.extend(("--project", str(Path(project))))
    return line


def derive_side(
    platform_key: str,
    executable: Path,
    scratch: Path,
    side: str,
    launch: dict,
    *,
    ambient: Path,
    shared_identity: bool = True,
) -> dict:
    """Give two clients one private daemon and the same installed registration."""
    attestable(platform_key)
    require(bool(launch.get("server")), f"{side} has no upstream command")
    where = layout(scratch, side)
    for name in ("private", "temp", "home", "evidence"):
        where[name].mkdir(parents=True)
    space = private_namespace(platform_key, where["temp"], scratch, ambient)
    env = environment(where, executable, base=launch["env"])
    if shared_identity:
        where["shared"].mkdir()
    clients = []
    for client, place in where["clients"].items():
        place["cwd"].mkdir(parents=True)
        project = where["shared"] if shared_identity else place["project"]
        if not shared_identity:
            place["project"].mkdir()
        clients.append(
            {
                "client": client,
                "cwd": str(where["shared"] if shared_identity else place["cwd"]),
                "project": str(project),
                "marker": str(project / f"{CLIENTS[client]}Marker.cs"),
                "argv": argv(executable, launch["server"], project=project),
                "env": dict(env, MCP_MUX_SHIM_LOG=str(where["evidence"] / f"shim-{client}.log")),
            }
        )
    identities = {(tuple(row["argv"][1:]), row["cwd"]) for row in clients}
    require(not shared_identity or len(identities) == 1,
            "the clients of one side differ where mux derives their server id")
    require(len({row["marker"] for row in clients}) == len(CLIENTS),
            "the clients of one side would share one breakpoint marker")
    return {
        "platform": platform_key,
        "private": str(where["private"]),
        "namespace": space,
        "endpoint": endpoint(space),
        "env": env,
        "projects": sorted({row["project"] for row in clients}),
        "clients": clients,
    }


def derive(
    platform_key: str,
    executable: Path,
    scratch: Path,
    sides: dict,
    *,
    ambient: Path,
    shared_identity: bool = True,
) -> dict:
    """Derive separate private namespaces for the two installed releases."""
    require(set(sides) == set(SIDES), "both compared sides are required")
    derived = {
        side: derive_side(platform_key, executable, scratch, side, launch,
                          ambient=ambient, shared_identity=shared_identity)
        for side, launch in sides.items()
    }
    require(len({side["endpoint"] for side in derived.values()}) == len(sides),
            "the two sides would share a daemon namespace")
    return {
        "card": CARD,
        "platform": platform_key,
        "sharedIdentity": shared_identity,
        "executable": str(executable),
        "ownedChildren": {
            "perSide": dict(OWNED_PER_SIDE),
            "declared": len(SIDES) * sum(OWNED_PER_SIDE.values()),
        },
        "sides": derived,
    }


def plan(
    platform_key: str,
    work: Path,
    scratch: Path,
    sides: dict,
    *,
    ambient: Path | None = None,
    shared_identity: bool = True,
    opener=fetch,
    pre_staged: Path | None = None,
) -> dict:
    """Stage the pinned engine once, then derive both sides from that verified file."""
    attestable(platform_key)
    executable, staged = stage(platform_key, work, opener=opener, pre_staged=pre_staged)
    derived = derive(
        platform_key,
        executable,
        scratch,
        sides,
        ambient=Path(ambient) if ambient is not None else Path(ambient_temp(platform_key)),
        shared_identity=shared_identity,
    )
    return {**derived, "staged": staged}
