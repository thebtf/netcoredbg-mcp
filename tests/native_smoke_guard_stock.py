"""Capture the original stock adapter log without touching either installed peer's DAP pipes."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path

import psutil

from . import native_installed_pair as pair
from . import native_output_parity as output
from .native_expression_consumer import Owned, same_path

LOG = "stock-engine.log"
PROOF = "stock-guard.json"
BOUNDARIES = ("before-validation", "before-run", "before-second-release", "second-checkpoint")
MAX_LOG_BYTES = 2 * 1024 * 1024
PREFIXES = {b"-> (C) ": "request", b"<- (R) ": "response", b"<- (E) ": "event"}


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


class Observer:
    def __init__(self, work: Path, adapter: Path, sha256: str, launcher: Path | None):
        self.adapter = adapter
        self.sha256 = sha256
        require(pair.sha256(adapter) == sha256, "stock adapter image changed before launch")
        self.owned: Owned | None = None
        self.process = None
        self.cuts = {}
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

    def identity(self, target):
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
        require(len(candidates) == 1, "expected one live stock image inside the original peer family")
        (birth, row, process), = candidates
        require(owned.rows.get(tuple(target), {}).get("parent") == birth and owned.live(tuple(target)) is not None,
                "same live fixture was not a child of the stock adapter")
        argv = process.cmdline()
        require(argv == [str(self.adapter), f"--engineLogging={self.log}", "--interpreter=vscode"],
                "stock child did not receive the original interpreter and private engine log")
        launcher_hash = None
        if os.name == "nt":
            parent = owned.live(row["parent"])
            if parent is None or not same_path(parent.exe(), self.launcher):
                raise ValueError("stock child did not come from the Windows launcher")
            launcher_hash = pair.sha256(Path(parent.exe()))
            pipes = None
        else:
            fds = Path("/proc") / str(birth[0]) / "fd"
            log_stat = self.log.stat()
            require(any(os.path.samestat(log_stat, (fds / str(item.fd)).stat())
                        for item in process.open_files() if item.path == str(self.log)),
                    "stock adapter did not hold the original log descriptor")
            pipes = [str((fds / str(port)).readlink()) for port in (0, 1, 2)]
            owner_fds = Path("/proc") / str(row["parent"][0]) / "fd"
            owner_pipes = set()
            for descriptor in owner_fds.iterdir():
                try:
                    owner_pipes.add(str(descriptor.readlink()))
                except FileNotFoundError:
                    continue
            require(all(pipe.startswith("pipe:[") and pipe.endswith("]") and pipe in owner_pipes for pipe in pipes[:2]),
                    "stock DAP stdin/stdout do not connect to the original owning parent")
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
        process = self.identity(target)
        require(self.process is None or process == self.process, "stock adapter birth or pipes changed across guard")
        self.process = process
        self.prefix = raw
        self.cuts[name] = {"bytes": len(raw), "entries": len(messages), "frames": len(frames),
                           "sha256": hashlib.sha256(raw).hexdigest(), "pid": process["pid"],
                           "create_time": process["create_time"]}

    def retain(self, evidence: Path):
        try:
            raw = self.read()
            if raw:
                with (evidence / LOG).open("xb") as retained:
                    retained.write(raw)
            pair.save(evidence / PROOF, {"process": self.process, "boundaries": self.cuts,
                                        "launcher": str(self.launcher), "log": str(self.log),
                                        "completeSha256": hashlib.sha256(raw).hexdigest()})
        finally:
            self.file.close()
