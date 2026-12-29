"""Run two ordinary mux clients over one daemon this capture started and retains.

The plan this module receives already names a private temporary directory per
side, so every process here derives the same control endpoint and nothing else on
the machine can share it. What this module adds is the owned lifetime only:

    admission(side_plan, executable, *, environ=None) -> dict
    daemon_spec(admitted, out_dir), shim_spec(row, out_dir)   launch shapes
    announced(log, control)        the daemon's own bound-endpoint line
    spawn_line(log)                a shim's own last spawn outcome
    owner_binding(platform, temp, log)   where that shim's owner endpoint lives
    capture(side_plan, executable, journey, out_dir) -> dict  async entry point

`mcp-mux daemon` is the documented foreground form: it holds the control
endpoint and exits on its own once the last owner is gone, so the daemon here is
started before the shims and is never signalled through a service-wide command.
Shims are launched from the plan unchanged, so the identity the plan admitted is
the identity mux hashes; the launcher-ownership guard in their environment makes
a shim refuse a control endpoint this capture did not start instead of spawning
a daemon of its own.

A shim reaches its owner only after the client's first frame, so readiness here
stops at the shim's own spawn outcome and the journey keeps the handshake. The
spawn reply names an owner IPC endpoint, never the daemon control endpoint, and
owned identities are observed before EOF because the daemon's upstream children
are gone once it drains. Nothing enumerates processes this capture did not start:
identities are its own launched pids plus the retained daemon's descendants.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import psutil

from . import native_installed_pair as pair
from . import native_protocol_mux as mux
from .installed_reference_consumer import require
from .native_debugger_platforms import ADDITIONAL, debugger_qualification
from .native_replacement_probe import RecordingWire

CLIENTS = ("a", "b")
STREAM_LIMIT = 4 * 1024 * 1024
START_TIMEOUT = 90
EOF_TIMEOUT = 30
# The daemon's own idle auto-exit follows the last owner's eviction, and an
# isolated owner waits out the released 60s isolated idle before it is evicted.
DRAIN_TIMEOUT = 180
RESIDUE_WAIT = 5.0
OWNER_IDLE = "5s"
DAEMON_IDLE = "5s"
LAUNCHER_GUARD = "MCPMUX_LAUNCHER_OWNS_DAEMON"
DAEMON_STARTED = "daemon started, control socket:"
SPAWN = re.compile(r'step=daemon_spawn status=(\w+)((?: \w+=(?:"(?:[^"\\]|\\.)*"|\S+))*)')
FIELD = re.compile(r'(\w+)=("(?:[^"\\]|\\.)*"|\S+)')


# ── admission ────────────────────────────────────────────────────────────


def admission(side_plan: dict, executable, *, environ=None) -> dict:
    """Refuse unless this is a hosted side whose daemon only this capture can dial."""
    environ = os.environ if environ is None else environ
    require(
        {"platform", "namespace", "endpoint", "private", "clients", "env"} <= set(side_plan),
        "the transport takes one derived side, not a whole plan",
    )
    space = side_plan["namespace"]
    clients = list(side_plan["clients"])
    require(
        [row["client"] for row in clients] == list(CLIENTS),
        f"the transport drives clients {list(CLIENTS)}, not {[row['client'] for row in clients]}",
    )
    require(
        Path(space["control"]).is_relative_to(Path(side_plan["private"])),
        "the daemon namespace is not inside this side's private root",
    )
    key = side_plan["platform"]
    mux.attestable(key)
    qualification = debugger_qualification(key, environ)
    if key in ADDITIONAL:
        from .native_install_runner import PLATFORMS

        runner_os, arch, _, _ = PLATFORMS[key]
        sys_platform = "darwin" if runner_os == "macOS" else "linux"
        if not qualification:
            require((environ.get("GITHUB_JOB"), environ.get("CANDIDATE_SCOPE"), environ.get("INSTALL_PLATFORM"),
                     environ.get("RUNNER_ARCH")) == ("candidate-debugger", "candidate-debugger", key, arch),
                    "Expected the exact assembled debugger mux reservation")
    else:
        runner_os, sys_platform = pair.RUNNERS[key]
    require(("pipe" in space) == (key == "windows-x64")
            and side_plan["endpoint"] == mux.endpoint(space), "Expected the derived platform endpoint")
    require(
        environ.get("RUNNER_ENVIRONMENT") == "github-hosted",
        "the transport only runs on a disposable hosted runner",
    )
    require(environ.get("RUNNER_OS") == runner_os, f"the runner is not {runner_os}")
    require(sys.platform == sys_platform, f"this host cannot dial the {key} namespace")
    staged = Path(executable)
    require(
        staged.is_file() and staged.name == mux.download(key)[0],
        "the executable is not the mux release the plan staged",
    )
    return {
        "platform": key,
        "endpoint": side_plan["endpoint"],
        "control": space["control"],
        "temp": space["temp"],
        "debugLog": space["debugLog"],
        "private": side_plan["private"],
        "executable": str(staged),
        "env": dict(side_plan["env"]),
        "clients": [dict(row) for row in clients],
    }


# ── launch shapes ────────────────────────────────────────────────────────


def daemon_spec(admitted: dict, out_dir) -> dict:
    """The documented foreground daemon, on this side's private endpoint only."""
    env = dict(admitted["env"])
    # The daemon must not outlive the run: these two are the only lifetime knobs
    # the released `daemon` command reads.
    env["MCP_MUX_IDLE_TIMEOUT"] = DAEMON_IDLE
    env["MCP_MUX_OWNER_IDLE"] = OWNER_IDLE
    return {
        "role": "daemon",
        "argv": [admitted["executable"], "daemon"],
        "cwd": admitted["private"],
        "env": env,
        "stdin": "devnull",
        "stdout": Path(out_dir) / "daemon.stdout",
        "stderr": Path(out_dir) / "daemon.stderr",
    }


def shim_spec(row: dict, out_dir) -> dict:
    """One ordinary client, launched from the plan exactly as it was admitted."""
    env = dict(row["env"])
    # A shim may not spawn or adopt a daemon this capture did not start.
    env[LAUNCHER_GUARD] = "1"
    return {
        "role": f"shim-{row['client']}",
        "argv": list(row["argv"]),
        "cwd": row["cwd"],
        "env": env,
        "stdin": "pipe",
        "stdout": "pipe",
        "stderr": Path(out_dir) / f"shim-{row['client']}.stderr",
    }


# ── what the processes say about themselves ──────────────────────────────


def text(path) -> str:
    """A log a process may not have created yet reads as empty, never as absent."""
    try:
        return Path(path).read_text("utf-8", errors="replace")
    except OSError:
        return ""


def announced(log: str, control) -> bool:
    """Whether the daemon log says it bound exactly this control endpoint."""
    wanted = os.path.normcase(os.fspath(control))
    for line in log.splitlines():
        if DAEMON_STARTED not in line:
            continue
        value = line.split(DAEMON_STARTED, 1)[1].strip().split(" (", 1)[0]
        if os.path.normcase(value) == wanted:
            return True
    return False


def spawn_line(log: str) -> dict | None:
    """The last spawn outcome a shim logged, with its own key=value fields decoded."""
    found = None
    for match in SPAWN.finditer(log):
        fields = {
            key: json.loads(value) if value.startswith('"') else value
            for key, value in FIELD.findall(match.group(2))
        }
        found = {"status": match.group(1), **fields}
    return found


def owner_binding(platform: str, temp, log: str) -> dict:
    """Where one shim's owner endpoint lives, and whether it is this side's alone.

    The spawn reply carries an owner IPC endpoint, never the daemon control
    endpoint: v0.33.3 derives it from the same temporary directory, so it must
    land in this side's private one. On POSIX that is a socket file; on Windows
    the identical path is hashed into a machine-global pipe name, which this
    capture does not dial, so only the path itself is attested here.
    """
    outcome = spawn_line(log)
    if outcome is None:
        return {
            "status": None,
            "endpoint": None,
            "attested": None,
            "dial": None,
            "reason": "the shim logged no spawn outcome",
        }
    endpoint = outcome.get("ipc")
    return {
        "status": outcome["status"],
        "endpoint": endpoint,
        "attested": None if not endpoint else Path(endpoint).parent == Path(temp),
        "dial": "pipe" if platform == "windows-x64" else "unix",
        "reason": "the owner endpoint must sit in the private temporary directory",
    }


# ── owned lifetime ───────────────────────────────────────────────────────


def _sink(value, opened: list) -> Any:
    if value == "pipe":
        return asyncio.subprocess.PIPE
    if isinstance(value, Path):
        stream = value.open("wb")
        opened.append(stream)
        return stream
    return asyncio.subprocess.DEVNULL


async def _spawn(spec: dict):
    opened: list = []
    try:
        return await asyncio.create_subprocess_exec(
            *spec["argv"],
            cwd=spec["cwd"],
            env=spec["env"],
            stdin=(
                asyncio.subprocess.PIPE if spec["stdin"] == "pipe" else asyncio.subprocess.DEVNULL
            ),
            stdout=_sink(spec["stdout"], opened),
            stderr=_sink(spec["stderr"], opened),
            limit=STREAM_LIMIT,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    finally:
        for stream in opened:
            stream.close()


async def _started(process, ready, *, timeout: float = START_TIMEOUT) -> Any:
    """Wait for a launched process's own log; never for a client handshake."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        verdict = ready()
        if verdict is not None:
            return verdict
        if process.returncode is not None:
            raise ValueError(f"{process.pid} exited with {process.returncode} before it was ready")
        if loop.time() > deadline:
            raise ValueError(f"{process.pid} was not ready within {timeout:g}s")
        await asyncio.sleep(0.05)


async def _finish(process, timeout: float):
    try:
        return await asyncio.wait_for(process.wait(), timeout)
    except TimeoutError:
        return None


def identity(role: str, pid: int, *, handle: Callable[[int], Any] = psutil.Process) -> dict:
    """One witnessed identity: the role it plays here, its pid and its birth."""
    row: dict = {"role": role, "pid": pid, "birth": None, "name": None}
    try:
        probe = handle(pid)
        row.update(birth=probe.create_time(), name=probe.name())
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
        pass
    return row


def observe(daemon, shims: dict, *, handle: Callable[[int], Any] = psutil.Process) -> list[dict]:
    """The processes this capture started, in the order their roles were assumed."""
    rows: list[dict] = []
    seen: set[int] = set()
    if daemon is not None:
        rows.append(identity("daemon", daemon.pid, handle=handle))
        seen.add(daemon.pid)
        try:
            for child in handle(daemon.pid).children(recursive=True):
                if child.pid in seen:
                    continue
                seen.add(child.pid)
                rows.append(identity("upstream", child.pid, handle=handle))
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            pass
    for client in CLIENTS:
        process = shims.get(client)
        if process is None or process.pid in seen:
            continue
        seen.add(process.pid)
        rows.append(identity(f"shim-{client}", process.pid, handle=handle))
    return rows


async def residue(
    pids,
    *,
    handle: Callable[[int], Any] = psutil.Process,
    wait: float = RESIDUE_WAIT,
) -> dict:
    """What is still there of these pids once the exit has settled.

    A process that already exited and one that cannot be read are different
    answers, so both are kept apart from "gone"; nothing here is assumed.
    """
    remaining = set(pids)
    deadline = wait
    while True:
        gone = set()
        for pid in remaining:
            try:
                probe = handle(pid)
                if not probe.is_running() or probe.status() == psutil.STATUS_ZOMBIE:
                    gone.add(pid)
            except (psutil.NoSuchProcess, psutil.ZombieProcess):
                gone.add(pid)
            except psutil.AccessDenied:
                pass
        remaining -= gone
        deadline -= 0.1
        if not remaining or deadline <= 0:
            break
        await asyncio.sleep(0.1)
    alive, unknown = [], []
    for pid in sorted(remaining):
        try:
            if handle(pid).is_running():
                alive.append(pid)
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            pass
        except psutil.AccessDenied:
            unknown.append(pid)
    return {"alive": alive, "unknown": unknown}


async def drain(
    daemon,
    shims: dict,
    pids,
    *,
    timeout: float = DRAIN_TIMEOUT,
    handle: Callable[[int], Any] = psutil.Process,
    residue_wait: float = RESIDUE_WAIT,
) -> dict:
    """End the owned lifetime: EOF both clients, then let the daemon exit alone."""
    eof = []
    for client, process in shims.items():
        stream = process.stdin
        if stream is None:
            continue
        try:
            stream.close()
            eof.append(client)
        except (BrokenPipeError, OSError):
            pass
    exits = {}
    for client, process in shims.items():
        code = await _finish(process, EOF_TIMEOUT)
        exits[client] = {"exit_code": code, "natural": code is not None, "eof": client in eof}
    outcome: dict = {
        "shims": exits,
        "daemon": {"exit_code": None, "natural": False},
        "forced": [],
        "alive": [],
        "unknown": [],
    }
    if daemon is not None:
        code = await _finish(daemon, timeout)
        if code is None:
            # Bounded cleanup of the one daemon this capture retained. Its
            # upstream children are not signalled: they stay in the residue.
            daemon.kill()
            outcome["forced"].append(daemon.pid)
            code = await _finish(daemon, EOF_TIMEOUT)
            await asyncio.sleep(0.5)
        outcome["daemon"] = {"exit_code": code, "natural": code == 0}
    outcome.update(await residue(pids, handle=handle, wait=residue_wait))
    outcome["confirmed"] = (
        not outcome["forced"]
        and not outcome["alive"]
        and not outcome["unknown"]
        and outcome["daemon"]["natural"]
        and all(row["natural"] for row in exits.values())
    )
    return outcome


def markers(rows: list[dict]) -> dict:
    """The caller's marker files; a missing one is the caller's to create."""
    found = {}
    for row in rows:
        marker = Path(row["marker"])
        require(marker.is_file(), f"the marker for {row['client']} is missing")
        found[row["client"]] = marker
    return found


class MuxWire(RecordingWire):
    """Retain out-of-order outcomes until the caller consumes their request IDs."""

    def __init__(self, process):
        super().__init__(process)
        self.pending: set[int] = set()
        self.replies: dict[int, dict] = {}
        self.roots: tuple[dict, ...] | None = None
        self.reader = asyncio.Lock()

    async def begin(self, method, params):
        self.pending.add(self.next_id)
        return await super().begin(method, params)

    async def _correlate(self, message):
        ident = message.get("id")
        if "method" in message:
            require(isinstance(message["method"], str) and not {"result", "error"} & message.keys(),
                    "Malformed mux notification or callback")
            if "id" in message:
                require(message["method"] == "roots/list" and self.roots is not None
                        and type(ident) in (int, str), "Unexpected mux callback")
                await self.send(id=ident, result={"roots": self.roots})
            return
        require(type(ident) is int and ident in self.pending and ident not in self.replies
                and (("result" in message) != ("error" in message)),
                f"Unexpected or duplicate mux reply: {ident}")
        self.replies[ident] = message

    async def response(self, request_id):
        async with self.reader, asyncio.timeout(self.response_timeout):
            require(request_id in self.pending, f"No original mux request: {request_id}")
            while request_id not in self.replies:
                await self._correlate(await self.receive())
            self.pending.remove(request_id)
            return self.replies.pop(request_id)

    async def through_eof(self, on_message=None):
        """Drain one receiving stream and account for requests without a terminal reply."""
        stdout = cast(asyncio.StreamReader, self.process.stdout)
        frames = cast(list[dict], self.frames)
        async with self.reader, asyncio.timeout(EOF_TIMEOUT):
            while line := await stdout.readline():
                text = line.decode("utf-8")
                frames.append({"direction": "received", "text": text})
                message = json.loads(text)
                require(line.endswith(b"\n") and isinstance(message, dict)
                        and message.get("jsonrpc") == "2.0", "Invalid mux frame before EOF")
                if on_message is not None:
                    on_message(message)
                await self._correlate(message)
            result = {"replied": self.replies, "unknown": sorted(self.pending - self.replies.keys())}
            self.replies = {}
            self.pending.clear()
            return result


def wires(processes: dict) -> dict:
    """One recording wire per launched client, connected and still uninitialised."""
    return {client: MuxWire(processes[client]) for client in CLIENTS}


async def record_receiver_eof(wire) -> None:
    def notification_only(message):
        require("method" in message and "id" not in message, "unexpected frame after the final ping")

    tail = await wire.through_eof(notification_only)
    require(not tail["unknown"] and not tail["replied"], "unresolved request at the final mux ping")


def evidence(out_dir, carried: dict, endpoint) -> None:
    """Store both original wires frame by frame, with the bytes each frame was.

    The digest is of the UTF-8 encoding of the recorded line, so a reader can
    tell whether the text it reads here re-encodes to the bytes the wire carried.
    """
    stored = {}
    for client, wire in carried.items():
        frames = []
        for frame in wire.frames:
            body = frame["text"].encode("utf-8")
            frames.append(
                {
                    **frame,
                    "bytes": len(body),
                    "sha256": hashlib.sha256(body).hexdigest(),
                }
            )
        stored[client] = frames
    pair.save(Path(out_dir) / "wires.json", {"endpoint": endpoint, "clients": stored})


def streams(out_dir, admitted: dict) -> dict:
    """The bounded end of every stream this side owns; a stream with no file says so."""
    candidates = (
        ("daemon.stdout", Path(out_dir) / "daemon.stdout"),
        ("daemon.stderr", Path(out_dir) / "daemon.stderr"),
        ("debugLog", Path(admitted["debugLog"])),
        ("shim-a", Path(out_dir) / "shim-a.stderr"),
        ("shim-b", Path(out_dir) / "shim-b.stderr"),
    )
    found = {}
    for name, path in candidates:
        found[name] = pair.tail_text(path) if Path(path).is_file() else {"absent": True}
    return found


async def drive(
    admitted: dict,
    journey,
    out_dir,
    *,
    spawn=_spawn,
    handle: Callable[[int], Any] = psutil.Process,
    timeout: float = DRAIN_TIMEOUT,
    residue_wait: float = RESIDUE_WAIT,
    with_daemon: bool = False,
    record_commands: bool = False,
) -> dict:
    """Start the owned lifetime, hand two open wires to ``journey``, then drain it."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    found = markers(admitted["clients"])
    daemon = None
    shims: dict = {}
    live: dict = {}
    outcome = None
    processes: list[dict] = []
    started: list[dict] = []
    owners: dict = {}
    cleanup: dict = {"confirmed": False, "forced": [], "alive": [], "unknown": []}
    failure = None
    try:
        daemon = await spawn(daemon_spec(admitted, out_dir))
        await _started(
            daemon,
            lambda: True if announced(text(admitted["debugLog"]), admitted["control"]) else None,
        )
        for row in admitted["clients"]:
            client = row["client"]
            process = await spawn(shim_spec(row, out_dir))
            started.append({"role": f"shim-{client}", "pid": process.pid})
            require(
                process.returncode is None,
                f"{client} exited with {process.returncode} before it could connect",
            )
            shims[client] = process
        # The owner handshake begins with the client's first frame, so the wires
        # are handed over before any shim log is expected to name an owner.
        live = wires(shims)
        if with_daemon:
            outcome = await journey(live, found, handle(daemon.pid))
        else:
            outcome = await journey(live, found)
    except BaseException as error:
        failure = error
        raise
    finally:
        # Identities and owner bindings are read while everything is still
        # running: the daemon's upstream children do not survive its drain.
        processes = observe(daemon, shims, handle=handle)
        if record_commands:
            for row in processes:
                if row["role"] != "upstream" or row["birth"] is None:
                    continue
                try:
                    process = handle(row["pid"])
                    if process.create_time() == row["birth"]:
                        row["command"] = process.cmdline()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
        shim_logs = {row["client"]: text(row["env"].get("MCP_MUX_SHIM_LOG", "")) for row in admitted["clients"]}
        owners = {client: owner_binding(admitted["platform"], admitted["temp"], log)
                  for client, log in shim_logs.items()}
        if record_commands:
            original_logs = {"control": admitted["control"], "temp": admitted["temp"],
                             "daemon": text(admitted["debugLog"]), "shims": shim_logs}
        receiver_eof = (asyncio.gather(*(record_receiver_eof(wire) for wire in live.values()),
                                       return_exceptions=True)
                        if with_daemon and outcome is not None else None)
        cleanup = await drain(
            daemon,
            shims,
            sorted({row["pid"] for row in processes} | {row["pid"] for row in started}),
            timeout=timeout,
            handle=handle,
            residue_wait=residue_wait,
        )
        if receiver_eof is not None:
            cleanup["receiverEof"] = {client: None if result is None else f"{type(result).__name__}: {result}"
                                      for client, result in zip(live, await receiver_eof)}
        if live:
            evidence(out_dir, live, admitted["endpoint"])
        if failure is not None:
            pair.save(
                out_dir / "failure.json",
                {
                    "error": f"{type(failure).__name__}: {failure}",
                    "processes": processes,
                    "launched": started,
                    "owners": owners,
                    "cleanup": cleanup,
                    "streams": streams(out_dir, admitted),
                },
            )
    return {
        "platform": admitted["platform"],
        "endpoint": admitted["endpoint"],
        "journey": outcome,
        "processes": processes,
        "launched": started,
        "owners": owners,
        "cleanup": cleanup,
        **({"originalLogs": original_logs} if record_commands else {}),
    }


async def capture(side_plan: dict, executable, journey, out_dir, *, with_daemon=False, record_commands=False) -> dict:
    """Admit this side; active journeys also receive the retained daemon process."""
    return await drive(admission(side_plan, executable), journey, Path(out_dir),
                       with_daemon=with_daemon, record_commands=record_commands)
