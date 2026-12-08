"""Capture the original stock adapter log without touching either installed peer's DAP pipes."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from pathlib import Path, PurePosixPath

import psutil

from . import native_installed_pair as pair
from . import native_output_parity as output
from .native_expression_consumer import Owned, same_path

LOG = "stock-engine.log"
PROOF = "stock-guard.json"
BOUNDARIES = ("before-validation", "before-run", "before-second-release", "second-checkpoint")
MAX_LOG_BYTES = 2 * 1024 * 1024
PREFIXES = {b"-> (C) ": "request", b"<- (R) ": "response", b"<- (E) ": "event"}
LINUX_O_PATH = 0o10000000
LINUX_O_ACCMODE = 0o3


def require(condition, message):
    if not condition:
        raise ValueError(message)


def stock_messages(raw: bytes):
    require(0 < len(raw) <= MAX_LOG_BYTES and raw.endswith(b"\n"), "missing, oversized or truncated stock engine log")
    messages = []
    for line in raw.split(b"\n")[:-1]:
        require(line[:7] in PREFIXES, "unexpected stock engine log prefix")
        message = json.loads(line[7:])
        require(isinstance(message, dict) and message.get("type") == PREFIXES[line[:7]],
                "unexpected stock engine log entry")
        messages.append(message)
    return messages


def breakpoint_requests(messages):
    requests = [(index, message) for index, message in enumerate(messages)
                if message.get("type") == "request" and message.get("command") == "setBreakpoints"]
    require(all(type(request.get("seq")) is int for _, request in requests)
            and len({request["seq"] for _, request in requests}) == len(requests),
            "stock breakpoint requests lack unique sequence numbers")
    return requests


def birth_of(row):
    return row["pid"], row["create_time"]


def require_linux_custody(witness, rows, peer, stock, pipes, launcher, entry, side):
    def bind(sample, row):
        require(birth_of(sample) == birth_of(row) and tuple(sample["parent"]) == tuple(row["parent"])
                and sample["image"] == row["executable"], "Linux DAP pipe custody changed process birth, parent or image")

    owner, adapter, guardian = (witness[key] for key in ("owner", "adapter", "guardian"))
    bind(owner, peer)
    bind(adapter, stock)
    require(len(pipes) == 3 and pipes[0] != pipes[1]
            and all(re.fullmatch(r"pipe:\[\d+\]", pipe) for pipe in pipes[:2]),
            "stock Linux stdin and stdout must be distinct DAP pipes")
    require(adapter["fds"].get("0") == [pipes[0], os.O_RDONLY]
            and adapter["fds"].get("1") == [pipes[1], os.O_WRONLY]
            and adapter["fds"].get("2", [None])[0] == pipes[2], "stock Linux stdio differs from the observed DAP ends")
    require([pipes[0], os.O_WRONLY] in owner["fds"].values() and [pipes[1], os.O_RDONLY] in owner["fds"].values(),
            "stock Linux DAP ends were not held in opposite directions by the original MCP owner")

    if guardian is None:
        require(side == "reference" and tuple(stock["parent"]) == birth_of(peer),
                "stock Linux adapter has no original guardian or direct wheel owner")
        return
    parent = tuple(stock["parent"])
    require(parent in rows and birth_of(guardian) == parent and tuple(guardian["parent"]) == birth_of(peer),
            "stock Linux guardian is not the original MCP owner's direct child and the adapter's parent")
    bind(guardian, rows[parent])
    args = guardian["argv"]
    if side == "candidate":
        expected_guardian = (len(args) == 5 and args[:3] == [peer["executable"], "--unix-process-group-proxy", launcher]
                             and all(arg.isdecimal() and int(arg) > 2 for arg in args[-2:]))
    else:
        script = PurePosixPath(args[2]) if len(args) == 5 else PurePosixPath()
        expected_guardian = (len(args) == 5 and args[1] == "-I" and args[3] == "--guardian"
                             and args[4].isdecimal() and int(args[4]) > 2
                             and script.parts[-3:] == ("site-packages", "netcoredbg_mcp", "posix_process_owner.py")
                             and script.is_relative_to(PurePosixPath(entry).parent.parent / "lib") and ".." not in script.parts)
    require(guardian["image"] == owner["image"] and expected_guardian, "unexpected Linux DAP guardian image or arguments")
    require(all(link != pipes[1] for link, _ in guardian["fds"].values()),
            "Linux DAP guardian did not close its stock stdout copy")


def pipe_descriptor(proc, fd, *, links=None):
    descriptor = proc / "fd" / fd
    try:
        link = str(descriptor.readlink())
        if links is not None and link not in links:
            return None
        flags, = (int(line.split()[1], 8) for line in (proc / "fdinfo" / fd).read_text().splitlines()
                  if line.startswith("flags:"))
        require(str(descriptor.readlink()) == link, "Linux DAP descriptor changed during observation")
        access = None if flags & LINUX_O_PATH else flags & LINUX_O_ACCMODE
        return [link, access]
    except FileNotFoundError:
        return None


def related_pipes(proc, links, evidence):
    with os.scandir(proc / "fd") as entries:
        for index, descriptor in enumerate(entries):
            require(index < 4096, "Linux DAP descriptor scan exceeded its bound")
            pipe = pipe_descriptor(proc, descriptor.name, links=links)
            if pipe is not None:
                require(len(evidence) < 32, "Linux DAP pipe matches exceeded their bound")
                evidence[descriptor.name] = pipe


def live_linux_row(owned, birth, sample):
    process = owned.live(birth)
    require(process is not None, "Linux DAP custody process is no longer live at its observed birth")
    parent = tuple(owned.rows[birth]["parent"])
    sample.update(pid=birth[0], create_time=birth[1], parent=list(parent), image=process.exe())
    require(process.ppid() == parent[0], "Linux DAP custody process was reparented")
    return process


class Observer:
    def __init__(self, work: Path, adapter: Path, sha256: str, launcher: Path | None, *, side: str):
        self.side = side
        self.adapter = adapter
        self.sha256 = sha256
        require(pair.sha256(adapter) == sha256, "stock adapter image changed before launch")
        self.owned: Owned | None = None
        self.process = None
        self.cuts = {}
        self.linux_custody = {}
        self.prefix = b""
        self.log = work / LOG
        if os.name == "nt":
            require(launcher is not None and launcher.is_file(), "missing test-only Windows stock launcher")
            with self.log.open("xb"):
                pass
            self.launcher = launcher
        else:
            self.launcher = output.stock_phase_launcher(work, adapter)
        self.file = self.log.open("rb", buffering=0)
        require(self.file.read(1) == b"", "stock log was not fresh at launch")

    def environment(self):
        env = {"NETCOREDBG_PATH": str(self.launcher)}
        if os.name == "nt":
            env.update(NCD044_GUARD_STOCK=str(self.adapter), NCD044_GUARD_ENGINE_LOG=str(self.log))
        return env

    def read(self):
        original = os.fstat(self.file.fileno())
        require(os.path.samestat(original, self.log.stat()) and not self.log.is_symlink(),
                "original stock engine log was replaced")
        self.file.seek(0)
        raw = self.file.read(MAX_LOG_BYTES + 1)
        require(len(raw) <= MAX_LOG_BYTES and raw.startswith(self.prefix), "stock engine log was modified or truncated")
        return raw

    def linux_pipes(self, owned, birth, row, sample):
        peers = [candidate for candidate in owned.rows.values()
                 if candidate["role"] == "server" and tuple(candidate["parent"]) == owned.client]
        require(len(peers) == 1, "expected one original spawned Linux MCP owner")
        peer, = peers
        owner_birth = birth_of(peer)
        parent = tuple(row["parent"])
        stock = sample["adapter"] = {"fds": {}}
        owner = sample["owner"] = {"fds": {}}
        guardian = sample["guardian"] = None
        live_linux_row(owned, owner_birth, owner)
        if parent != owner_birth:
            guardian = sample["guardian"] = {"fds": {}}
            process = live_linux_row(owned, parent, guardian)
            require(tuple(guardian["parent"]) == owner_birth, "Linux DAP guardian is outside the original MCP owner")
            argv = process.cmdline()
            require(len(argv) <= 5 and all(len(arg) <= 4096 for arg in argv), "oversized Linux DAP guardian arguments")
            guardian["argv"] = argv
        live_linux_row(owned, birth, stock)
        proc = Path("/proc")
        for fd in ("0", "1", "2"):
            stock["fds"][fd] = pipe_descriptor(proc / str(birth[0]), fd)
        require(all(stock["fds"].values()), "missing stock Linux stdio descriptor")
        pipes = [stock["fds"][fd][0] for fd in ("0", "1", "2")]
        links = set(pipes[:2])
        related_pipes(proc / str(owner_birth[0]), links, owner["fds"])
        if guardian is not None:
            related_pipes(proc / str(parent[0]), links, guardian["fds"])
        for original in (stock, owner, guardian):
            if original is not None:
                final = {}
                live_linux_row(owned, birth_of(original), final)
                require(all(original[key] == value for key, value in final.items()),
                        "Linux DAP custody process changed during descriptor observation")
        require_linux_custody(sample, owned.rows, peer, {**row, "executable": stock["image"]}, pipes,
                              str(self.launcher), str(owned.executable), self.side)
        return pipes

    def identity(self, target, sample):
        owned = self.owned
        if owned is None:
            raise ValueError("stock guard observer was not bound to the installed peer")
        owned.capture()
        candidates = []
        for birth, row in owned.rows.items():
            process = owned.live(birth)
            try:
                if process is not None and same_path(process.exe(), self.adapter):
                    candidates.append((birth, row, process))
            except psutil.NoSuchProcess:
                continue
        if sample is not None:
            sample["candidates"] = [{"pid": birth[0], "create_time": birth[1], "parent": list(row["parent"])}
                                    for birth, row, _ in candidates]
        require(len(candidates) == 1, "expected one live stock image inside the original peer family")
        (birth, row, process), = candidates
        target_birth = tuple(target)
        fixture = owned.live(target_birth)
        require(owned.rows.get(target_birth, {}).get("parent") == birth and fixture is not None
                and fixture.ppid() == birth[0],
                "same live fixture was not a child of the stock adapter")
        argv = process.cmdline()
        require(argv == [str(self.adapter), f"--engineLogging={self.log}", "--interpreter=vscode"],
                "stock child did not receive the original interpreter and private engine log")
        launcher_hash = None
        if os.name == "nt":
            parent = owned.live(row["parent"])
            if self.launcher is None or parent is None or not same_path(parent.exe(), self.launcher):
                raise ValueError("stock child did not come from the Windows launcher")
            launcher_hash = pair.sha256(Path(parent.exe()))
            pipes = None
        else:
            pipes = self.linux_pipes(owned, birth, row, sample)
            fds = Path("/proc") / str(birth[0]) / "fd"
            log_stat = self.log.stat()
            require(any(os.path.samestat(log_stat, (fds / str(item.fd)).stat())
                        for item in process.open_files() if item.path == str(self.log)),
                    "stock adapter did not hold the original log descriptor")
            # This PID can have been inventoried just before the launcher exec'd it.
            row.update(role="debugger", executable=process.exe())
        require(pair.sha256(Path(process.exe())) == self.sha256, "live adapter differs from the published stock image")
        return {"pid": birth[0], "create_time": birth[1], "parent": list(row["parent"]),
                "image": process.exe(), "imageSha256": self.sha256, "argv": argv, "pipes": pipes,
                "launcherSha256": launcher_hash}

    async def mark(self, name, frames, target, *, updates=None):
        # Stock writes the stdout response before flushing its corresponding engine line.
        async with asyncio.timeout(2):
            while True:
                raw = self.read()
                if raw.endswith(b"\n"):
                    messages = stock_messages(raw)
                    requests = breakpoint_requests(messages)
                    seqs = {message.get("request_seq") for message in messages if message.get("type") == "response"}
                    added = [request for index, request in requests
                             if index >= self.cuts.get("before-run", {}).get("entries", 0)]
                    if (updates is None or len(added) >= updates) and all(request["seq"] in seqs for _, request in requests):
                        break
                await asyncio.sleep(0.015)
        sample = None if os.name == "nt" else self.linux_custody.setdefault(name, {})
        process = self.identity(target, sample)
        require(self.process is None or process == self.process, "stock adapter birth or pipes changed across guard")
        self.process = process
        self.prefix = raw
        self.cuts[name] = {"bytes": len(raw), "entries": len(messages), "frames": len(frames),
                           "sha256": hashlib.sha256(raw).hexdigest(), "pid": process["pid"],
                           "create_time": process["create_time"]}

    def retain(self, evidence: Path):
        proof = {"process": self.process, "boundaries": self.cuts, "launcher": str(self.launcher),
                 "log": str(self.log), "completeSha256": None}
        if self.linux_custody:
            proof["linuxCustody"] = self.linux_custody
        try:
            raw = self.read()
            if raw:
                with (evidence / LOG).open("xb") as retained:
                    retained.write(raw)
            proof["completeSha256"] = hashlib.sha256(raw).hexdigest()
        finally:
            self.file.close()
            pair.save(evidence / PROOF, proof)
