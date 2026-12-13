"""Drive an admitted clean native Mac from a separate controller over stock SSH."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import stat
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from uuid import uuid4

from .native_macos_guest_session import (
    ConsolePaths,
    GuestProject,
    LifecycleHooks,
    _Cleanup,
    _drain_connector,
    _kill_connector,
    _timeout,
    run_session,
)

_ARCH = {"macos-arm64": "arm64", "macos-x64": "x86_64"}
_MANAGED = (".netcoredbg-mcp", "netcoredbg", "netcoredbg", "netcoredbg")
_COMPANION = "intel-net8-debugger-3.1.3-1062"
_RUNTIME = "8.0.34"
_MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
_STAGE = re.compile(r"/private/tmp/\.native-passive-stage-[0-9a-f]{32}/netcoredbg")
_PRIVATE_TMP = re.compile(rb"/private/tmp/n47\.[a-zA-Z0-9]{8}\n")
SSH = (
    "/usr/bin/ssh",
    "-T",
    "-a",
    "-x",
    "-e",
    "none",
    "-oBatchMode=yes",
    "-oStrictHostKeyChecking=yes",
    "-oUpdateHostKeys=no",
    "-oClearAllForwardings=yes",
    "-oPermitLocalCommand=no",
    "-oProxyCommand=none",
    "-oProxyJump=none",
    "-oControlPath=none",
    "-oRemoteCommand=none",
    "-oConnectTimeout=5",
    "-oServerAliveInterval=5",
    "-oServerAliveCountMax=2",
)


@dataclass(frozen=True)
class MacGuest:
    """Already admitted non-root guest and exact, preprovisioned file paths.

    Intel needs the repo's managed stock layout and stock receipt in a guest-private
    home beside the shared project. The installed package supplies its launch companion.
    The controller must establish cleanliness, native guest isolation and package identity.
    """

    ssh_alias: str
    architecture: str
    project: GuestProject
    candidate: PurePosixPath
    debugger: PurePosixPath
    dotnet: PurePosixPath
    program: PurePosixPath


def _check(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _path(path: PurePosixPath) -> bool:
    return (
        path.root == "/"
        and len(path.parts) > 1
        and all(
            item not in (".", "..") and re.fullmatch(r"[A-Za-z0-9_.-]+", item)
            for item in path.parts[1:]
        )
    )


def _layout(guest: MacGuest, evidence: Path) -> tuple[PurePosixPath | None, PurePosixPath]:
    _check(
        re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,62}", guest.ssh_alias) is not None,
        "Invalid provisioned SSH alias",
    )
    _check(guest.architecture in _ARCH, "Invalid native Mac architecture")
    outside, inside = guest.project.outside, guest.project.inside
    _check(
        outside.is_absolute() and outside.is_dir() and outside.resolve() == outside,
        "The controller project must be a canonical dedicated directory",
    )
    _check(
        evidence.is_absolute()
        and evidence.parent.resolve(strict=True) == evidence.parent
        and not evidence.is_relative_to(outside)
        and not outside.is_relative_to(evidence),
        "Evidence must be a fresh controller directory outside the shared project",
    )
    _check(
        all(map(_path, (inside, guest.candidate, guest.debugger, guest.dotnet, guest.program)))
        and (guest.candidate.name, guest.debugger.name, guest.dotnet.name, guest.program.name)
        == ("NetCoreDbg.Mcp.Stateless", "netcoredbg", "dotnet", "NativePauseApp.dll"),
        "Unexpected guest input paths",
    )
    if guest.architecture == "macos-arm64":
        return None, guest.debugger
    _check(
        len(guest.debugger.parts) > 5 and guest.debugger.parts[-4:] == _MANAGED,
        "Intel stock must use the repo managed layout",
    )
    home = guest.debugger.parents[3]
    _check(
        len(inside.parent.parts) > 1 and home.parent == inside.parent and home != inside,
        "Intel stock must use a private sibling managed home",
    )
    return home, guest.candidate.parent / _COMPANION / "netcoredbg"


def _command(alias: str, script: str, *args: PurePosixPath | str | int) -> tuple[str, ...]:
    remote = (
        "/usr/bin/env",
        "-i",
        "PATH=/usr/bin:/bin:/usr/sbin",
        "LC_ALL=C",
        "TZ=UTC0",
        "/bin/sh",
        "-eu",
        "-c",
        script,
        "n47",
        *map(str, args),
    )
    return (*SSH, "--", alias, shlex.join(remote))


def _save(path: Path, raw: bytes) -> None:
    with path.open("xb") as output:
        output.write(raw)


def _json(value: dict) -> bytes:
    return (json.dumps(value, sort_keys=True) + "\n").encode()


async def _start(
    alias,
    script,
    *args,
    stdin=asyncio.subprocess.DEVNULL,
    stdout=asyncio.subprocess.PIPE,
    stderr=asyncio.subprocess.PIPE,
):
    return await asyncio.create_subprocess_exec(
        *_command(alias, script, *args),
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        limit=4 * 1024 * 1024,
    )


_SHARE = r"""
[ "$(cd -P "$1" && /bin/pwd -P)" = "$1" ]
[ "$(cd -P "$2" && /bin/pwd -P)" = "$2" ]
/bin/cat "$2/controller.challenge"
(set -C; printf '%s\n' "$3" > "$2/guest.challenge")
"""

# Validate only admitted input paths. The actual clean-image admission is external.
_PREFLIGHT = r"""
[ "$(/usr/bin/id -u)" -ne 0 ]
/usr/bin/id -u
/usr/bin/uname -sm
translated=$(/usr/sbin/sysctl -in sysctl.proc_translated)
printf 'translated=%s\n' "$translated"
runtime=$1
expected=$2
shift 2
( set -- "$runtime"/*; [ "$#" -eq 1 ] && [ -d "$1" ] && [ "$1" = "$runtime/$expected" ] )
for path do
    parent=$(cd -P "$(/usr/bin/dirname "$path")" && /bin/pwd -P)
    [ "$parent/$(/usr/bin/basename "$path")" = "$path" ]
    [ -f "$path" ] && [ ! -L "$path" ]
    /usr/bin/file -b "$path"
    /usr/bin/openssl dgst -sha256 -r "$path"
done
"""

# The remote shell owns only its one child and reports the status from wait.
# Retain a copy of SSH stdin because an asynchronous POSIX command defaults to /dev/null.
_SUPERVISE = r"""
cd -P "$1"
base=$2
shift 2
umask 077
set -C
exec 3<&0
"$@" <&3 3<&- &
child=$!
exec 3<&-
printf '%s %s\n' "$child" "$$" > "$base.pid.tmp"
/bin/mv -n "$base.pid.tmp" "$base.pid"
status=0
wait "$child" || status=$?
printf '%s %s\n' "$child" "$status" > "$base.exit.tmp"
/bin/mv -n "$base.exit.tmp" "$base.exit"
exit "$status"
"""

_PS = 'exec /bin/ps -ww -p "$1" -o pid= -o ppid= -o stat= -o lstart= -o command='
_CHILDREN = 'exec /usr/bin/pgrep -P "$1" .'
_HASH = 'exec /usr/bin/openssl dgst -sha256 -r "$1"'
_IMAGES = 'exec /usr/sbin/lsof -nP -a -p "$1" -d txt -Fn'


@dataclass(frozen=True)
class _Process:
    pid: int
    parent: int
    birth_ms: int
    status: str
    argv: tuple[str, ...]


def _process(raw: bytes, pid: int) -> _Process:
    row = raw.decode("ascii").split()
    _check(
        len(row) >= 9 and raw.count(b"\n") == 1 and row[0] == str(pid) and row[1].isdigit(),
        "Unscoped or malformed Darwin process observation",
    )
    _, month, day, time, year = row[3:8]
    hour, minute, second = map(int, time.split(":"))
    born = datetime(
        int(year), _MONTHS.index(month) + 1, int(day), hour, minute, second, tzinfo=timezone.utc
    )
    return _Process(pid, int(row[1]), int(born.timestamp()) * 1000, row[2], tuple(row[8:]))


def _digest(raw: str, path: PurePosixPath) -> str:
    match = re.fullmatch(r"([a-f0-9]{64}) [* ]?" + re.escape(str(path)), raw)
    if match is None:
        raise ValueError("File digest is missing or names a different guest path")
    return match[1]


def _row(raw: bytes, first: int | None = None) -> tuple[int, int]:
    match = re.fullmatch(rb"([1-9][0-9]*) (0|[1-9][0-9]*)\n", raw)
    if match is None:
        raise ValueError("Missing or malformed owned shell observation")
    left, right = map(int, match.groups())
    _check(left > 1 and (first is None or left == first), "Shell observed a different guest PID")
    return left, right


_OBSERVATION_LIMIT = 4096
_PINNED_OPEN = os.open in os.supports_dir_fd


async def _observe(control: Path, name: str) -> bytes:
    """Read one guest observation from the descriptor that was validated.

    The control directory is pinned once on platforms that support it and the
    file is opened relative to it without following links. Type, size and the
    read all use that one descriptor, so a replacement of the name in the
    shared folder cannot substitute bytes that never passed the check.
    """
    _check(
        isinstance(name, str) and name not in ("", ".", "..") and "/" not in name,
        "Unexpected guest observation name",
    )
    _check(
        control.is_dir() and not control.is_symlink() and control.resolve(strict=True) == control,
        "Guest observations must come from the dedicated control directory",
    )
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(
        os, "O_CLOEXEC", 0
    )
    directory = os.open(control, flags | getattr(os, "O_DIRECTORY", 0)) if _PINNED_OPEN else None
    try:
        while True:
            try:
                if directory is None:
                    handle = os.open(control / name, flags)
                else:
                    handle = os.open(name, flags, dir_fd=directory)
                break
            except FileNotFoundError:
                await asyncio.sleep(0.05)
            except OSError as error:
                raise ValueError(f"Unexpected guest observation file: {name}") from error
        try:
            opened = os.fstat(handle)
            if not hasattr(os, "O_NOFOLLOW"):
                named = os.stat(
                    name if directory is not None else control / name, follow_symlinks=False
                )
                _check(
                    os.path.samestat(opened, named),
                    f"Unexpected guest observation file: {name}",
                )
            _check(
                stat.S_ISREG(opened.st_mode) and opened.st_size <= _OBSERVATION_LIMIT,
                f"Unexpected guest observation file: {name}",
            )
            raw = b""
            while len(raw) <= _OBSERVATION_LIMIT:
                chunk = os.read(handle, _OBSERVATION_LIMIT + 1 - len(raw))
                if not chunk:
                    break
                raw += chunk
        finally:
            os.close(handle)
    finally:
        if directory is not None:
            os.close(directory)
    _check(len(raw) <= _OBSERVATION_LIMIT, f"Unexpected guest observation file: {name}")
    return raw


class _Observer:
    def __init__(self, guest: MacGuest, audit: Path, control: Path, home, launch_debugger):
        self.guest, self.audit, self.control = guest, audit, control
        self.home, self.launch_debugger = home, launch_debugger
        self.inside = guest.project.inside / control.name
        self.number = 0
        self.peer = self.target = self.launch_family = self.attach_adapter = None
        self.target_birth = None

    async def command(self, label, script, *args, allowed=(0,)) -> bytes:
        self.number += 1
        stem = f"{self.number:03d}-{label}"
        with (
            (self.audit / (stem + ".stdout")).open("xb") as stdout,
            (self.audit / (stem + ".stderr")).open("xb") as stderr,
        ):
            process = await _start(
                self.guest.ssh_alias, script, *args, stdout=stdout, stderr=stderr
            )
            try:
                async with _timeout(12):
                    code = await process.wait()
            except BaseException as failure:
                cleanup = _Cleanup()
                code = await _kill_connector(process, cleanup, f"Guest {label} SSH connector")
                if code is not None:
                    with cleanup.step(f"Guest {label} SSH exit could not be retained"):
                        _save(self.audit / (stem + ".exit"), f"{code}\n".encode())
                cleanup.finish(failure)
                raise
        _save(self.audit / (stem + ".exit"), f"{code}\n".encode())
        _check(code in allowed, f"Guest {label} failed; see {stem}.stderr")
        raw = (self.audit / (stem + ".stdout")).read_bytes()
        if 1 in allowed:
            _check(
                (code == 0) == bool(raw) and not (self.audit / (stem + ".stderr")).stat().st_size,
                f"Guest {label} returned ambiguous absence",
            )
        return raw

    async def prepare(self, expected_host_sha256):
        token, ack = uuid4().hex, uuid4().hex
        _save(self.control / "controller.challenge", (token + "\n").encode())
        observed = await self.command("share", _SHARE, self.guest.project.inside, self.inside, ack)
        _check(
            observed == (token + "\n").encode()
            and await self.file("guest.challenge") == (ack + "\n").encode(),
            "The shared project does not carry the same fresh files on both sides",
        )
        guest = self.guest
        native = tuple(
            dict.fromkeys((guest.candidate, guest.debugger, guest.dotnet, self.launch_debugger))
        )
        runtime = guest.dotnet.parent / "shared/Microsoft.NETCore.App"
        self.coreclr = runtime / _RUNTIME / "libcoreclr.dylib"
        paths = (
            *native,
            guest.program,
            guest.program.with_suffix(".runtimeconfig.json"),
            self.coreclr,
        )
        if self.home is not None:
            paths += (self.home.joinpath(*_MANAGED[:2], ".native-debugger-manifest.json"),)
        lines = (
            (await self.command("admitted-files", _PREFLIGHT, runtime, _RUNTIME, *paths))
            .decode("ascii")
            .splitlines()
        )
        _check(
            len(lines) == 3 + 2 * len(paths)
            and lines[0].isdigit()
            and int(lines[0]) > 0
            and lines[1] == f"Darwin {_ARCH[guest.architecture]}"
            and lines[2] in ("translated=", "translated=0"),
            "Guest shell is not the admitted native Darwin architecture and non-root account",
        )
        digests = {}
        for path, description, raw in zip(paths, lines[3::2], lines[4::2], strict=True):
            if path in native:
                _check(
                    description.split()[:4]
                    == ["Mach-O", "64-bit", "executable", _ARCH[guest.architecture]],
                    f"Wrong native architecture for {path.name}",
                )
            digests[path] = _digest(raw, path)
        _check(digests[guest.candidate] == expected_host_sha256, "Foreign guest apphost")
        self.stock_digest = digests[guest.debugger]
        raw = await self.command(
            "private-temp", "umask 077; exec /usr/bin/mktemp -d /private/tmp/n47.XXXXXXXX"
        )
        _check(
            _PRIVATE_TMP.fullmatch(raw) is not None,
            "Guest did not create an isolated native temp directory",
        )
        temp = PurePosixPath(raw.decode().strip())
        self.environment = (
            "/usr/bin/env",
            "-i",
            f"HOME={self.home or temp}",
            f"TMPDIR={temp}",
            f"TMP={temp}",
            f"TEMP={temp}",
            f"PATH={guest.dotnet.parent}:/usr/bin:/bin",
            f"DOTNET_ROOT={guest.dotnet.parent}",
            f"DOTNET_HOST_PATH={guest.dotnet}",
            "DOTNET_CLI_TELEMETRY_OPTOUT=1",
            f"NETCOREDBG_PATH={guest.debugger}",
        )

    async def file(self, name):
        async with _timeout(8):
            raw = await _observe(self.control, name)
        _save(self.audit / name, raw)
        return raw

    async def process(self, pid) -> _Process | None:
        raw = await self.command(f"ps-{pid}", _PS, pid, allowed=(0, 1))
        return _process(raw, pid) if raw else None

    async def children(self, pid):
        raw = await self.command(f"children-{pid}", _CHILDREN, pid, allowed=(0, 1))
        _check(
            not raw or re.fullmatch(rb"(?:[1-9][0-9]*\n)+", raw) is not None,
            "Malformed direct-child observation",
        )
        return list(map(int, raw.splitlines()))

    async def bind(self, role, argv):
        pid, parent = _row(await self.file(role + ".pid"))
        _check(parent > 1 and parent != pid, "Invalid shell parent for owned child")
        async with _timeout(8):
            while True:
                entry = await self.process(pid)
                if entry is not None and entry.argv == argv:
                    _check(
                        entry.parent == parent and not entry.status.startswith("Z"),
                        "Owned child has a different lifetime",
                    )
                    return entry
                await asyncio.sleep(0.05)

    async def images(self, entry, *paths):
        raw = await self.command(f"images-{entry.pid}", _IMAGES, entry.pid)
        records = raw.decode("ascii").splitlines()
        _check(
            [record for record in records if record.startswith("p")] == [f"p{entry.pid}"]
            and all(f"n{path}" in records for path in paths),
            "The live guest process does not map the admitted executable/runtime images",
        )
        await self.same(entry)

    async def same(self, entry):
        current = await self.process(entry.pid)
        _check(
            current is not None
            and not current.status.startswith("Z")
            and (current.pid, current.parent, current.birth_ms, current.argv)
            == (entry.pid, entry.parent, entry.birth_ms, entry.argv),
            "Known guest lifetime disappeared or changed",
        )

    async def retired(self, *entries):
        pending = list(entries)
        async with _timeout(8):
            while pending:
                pending = [entry for entry in pending if await self.process(entry.pid) is not None]
                if pending:
                    await asyncio.sleep(0.1)

    async def launch(self, pid: int, live: bool) -> bytes:
        await self.same(self.peer)
        if live:
            target = await self.process(pid)
            _check(
                target is not None
                and not target.status.startswith("Z")
                and target.argv
                in (
                    ("dotnet", str(self.guest.program)),
                    (str(self.guest.dotnet), str(self.guest.program)),
                ),
                "MCP launch PID did not run the exact guest console",
            )
            adapter = await self.process(target.parent)
            _check(
                adapter is not None
                and not adapter.status.startswith("Z")
                and adapter.argv == (str(self.launch_debugger), "--interpreter=vscode"),
                "Console is not owned by the admitted native launch adapter",
            )
            proxy = await self.process(adapter.parent)
            _check(
                proxy is not None
                and not proxy.status.startswith("Z")
                and proxy.parent == self.peer.pid
                and proxy.argv[:3]
                == (
                    str(self.guest.candidate),
                    "--unix-process-group-proxy",
                    str(self.launch_debugger),
                ),
                "Native launch adapter is not owned by the exact installed peer",
            )
            await self.images(target, self.guest.dotnet, self.coreclr)
            await self.images(adapter, self.launch_debugger)
            self.launch_family = target, adapter, proxy
        else:
            target, adapter, _ = self.launch_family
            _check(target.pid == pid, "Stop observation does not name the original launch")
            await self.retired(*self.launch_family)
        target, adapter, proxy = self.launch_family
        return _json(
            {
                "pid": pid,
                "startedUnixMs": target.birth_ms,
                "birthResolutionMs": 1000,
                "alive": live,
                "adapterPid": adapter.pid,
                "adapterStartedUnixMs": adapter.birth_ms,
                "adapterAlive": live,
                "proxyPid": proxy.pid,
                "serverPid": self.peer.pid,
            }
        )

    async def attach(self, sequence: int) -> bytes:
        await self.same(self.peer)
        await self.same(self.target)
        if sequence == 2:
            pids = await self.children(self.peer.pid)
            _check(len(pids) == 1, "Passive attach did not leave exactly one peer-owned adapter")
            adapter = await self.process(pids[0])
            _check(
                adapter is not None
                and adapter.parent == self.peer.pid
                and not adapter.status.startswith("Z")
                and len(adapter.argv) == 2
                and _STAGE.fullmatch(adapter.argv[0]) is not None
                and adapter.argv[1] == "--interpreter=vscode",
                "Passive adapter is not a staged guest stock executable",
            )
            path = PurePosixPath(adapter.argv[0])
            raw = await self.command("staged-stock", _HASH, path)
            _check(
                _digest(raw.decode().strip(), path) == self.stock_digest,
                "Staged stock executable changed bytes",
            )
            await self.images(adapter, path)
            self.attach_adapter = adapter
        else:
            if sequence == 3:
                await self.retired(self.attach_adapter)
            _check(
                not await self.children(self.peer.pid),
                "Unexpected child of the installed peer outside attach",
            )
        _save(self.control / f"sample-{sequence}.request", b"")
        raw = await self.file(f"sample-{sequence}.json")
        row = json.loads(raw)
        birth = row["startedUnixMs"]
        _check(
            type(row["pid"]) is int
            and row["pid"] == self.target.pid
            and type(birth) is int
            and birth // 1000 * 1000 == self.target.birth_ms
            and (self.target_birth is None or birth == self.target_birth),
            "CLR sample does not identify the live owned target",
        )
        self.target_birth = birth
        if sequence == 1:
            await self.images(self.target, self.guest.dotnet, self.coreclr)
        if sequence == 2:
            await self.same(self.attach_adapter)
        await self.same(self.target)
        return raw

    async def target_exit(self, pid: int) -> bytes:
        _check(pid == self.target.pid, "Refused fixture exit for a different PID")
        await self.same(self.target)
        _save(self.control / "finish", b"")
        _, code = _row(await self.file("target.exit"), pid)
        await self.retired(self.target)
        return _json(
            {"pid": pid, "startedUnixMs": self.target_birth, "code": code, "forced": False}
        )

    async def peer_exit(self) -> bytes:
        pid, code = _row(await self.file("peer.exit"), self.peer.pid)
        await self.retired(self.peer, self.target, *self.launch_family, self.attach_adapter)
        return _json({"pid": pid, "code": code, "forced": False, "remaining": []})


async def run_guest(*, guest: MacGuest, evidence: Path, expected_host_sha256: str) -> dict:
    """Run one SDK consumer. Keep SDK files in session/ and stock observations in observer/."""
    home, launch_debugger = _layout(guest, evidence)
    evidence.mkdir()
    audit = evidence / "observer"
    audit.mkdir()
    control = guest.project.outside / (".n47-" + uuid4().hex)
    control.mkdir(mode=0o700)
    observer = _Observer(guest, audit, control, home, launch_debugger)
    await observer.prepare(expected_host_sha256)
    _save(
        audit / "inputs.json",
        _json(
            {
                "architecture": guest.architecture,
                "project": str(guest.project.inside),
                "control": str(observer.inside),
                "candidate": str(guest.candidate),
                "debugger": str(guest.debugger),
                "launchDebugger": str(launch_debugger),
                "dotnet": str(guest.dotnet),
                "program": str(guest.program),
            }
        ),
    )
    target_argv = tuple(map(str, (guest.dotnet, "exec", "--fx-version", _RUNTIME, guest.program)))
    peer_argv = (str(guest.candidate), "--legacy-compat")
    target = peer = None
    failure = None
    with (
        (audit / "target.stdout").open("xb") as target_out,
        (audit / "target.stderr").open("xb") as target_err,
        (audit / "peer.stderr").open("xb") as peer_err,
    ):
        try:
            target = await _start(
                guest.ssh_alias,
                _SUPERVISE,
                guest.project.inside,
                observer.inside / "target",
                *observer.environment,
                f"NCD037_ATTACH_ORACLE_DIR={observer.inside}",
                *target_argv,
                stdout=target_out,
                stderr=target_err,
            )
            observer.target = await observer.bind("target", target_argv)
            peer = await _start(
                guest.ssh_alias,
                _SUPERVISE,
                guest.project.inside,
                observer.inside / "peer",
                *observer.environment,
                *peer_argv,
                stdin=asyncio.subprocess.PIPE,
                stderr=peer_err,
            )
            observer.peer = await observer.bind("peer", peer_argv)
            await observer.images(observer.peer, guest.candidate)
            hooks = LifecycleHooks(
                observer.launch, observer.attach, observer.target_exit, observer.peer_exit
            )
            result = await run_session(
                project=guest.project,
                console=ConsolePaths(guest.program, guest.project.inside),
                evidence=evidence / "session",
                hooks=hooks,
                launch_marker="NATIVE_PAUSE_READY",
                streams=(peer.stdout, peer.stdin),
            )
        except BaseException as error:
            failure = error
            raise
        finally:
            # Never signal a guest or repeat a product mutation. On a failed journey, the fixture's
            # own fresh control and closure of the peer's input are the only retirement requests.
            cleanup = _Cleanup()
            with cleanup.step("Target finish request failed"):
                if target is not None and not (control / "finish").exists():
                    _save(control / "finish", b"")
            with cleanup.step("Peer stdin close failed"):
                if peer is not None:
                    peer.stdin.close()
            for role, process in (("target", target), ("peer", peer)):
                if process is None:
                    continue
                code = None
                with cleanup.step(f"{role} SSH supervisor exit could not be confirmed"):
                    async with _timeout(12):
                        if process.stdout is not None:
                            await _drain_connector(process.stdout)
                        code = await process.wait()
                if code is None:
                    code = await _kill_connector(process, cleanup, f"{role} SSH supervisor")
                if code is not None:
                    with cleanup.step(f"{role} SSH exit could not be retained"):
                        _save(audit / f"{role}.ssh-exit", f"{code}\n".encode())
                    with cleanup.step(f"{role} SSH supervisor reported a failed exit"):
                        _check(code == 0, f"{role} SSH supervisor failed")
            cleanup.finish(failure)
    return result
