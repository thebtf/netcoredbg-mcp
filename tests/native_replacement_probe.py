"""Observe installed executables over their public stdio/CLI boundaries on an owned fixture."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import time
from pathlib import Path

import psutil

from .installed_reference_consumer import PROTOCOL, Wire, require

MARKER = "ParityMarker"
SOURCE = f"public class {MARKER} {{}}\n".encode()
PROFILE = {"tool": "ui_get_window_tree", "field": "max_depth", "invalid": {}}
LISTS = (
    ("tools/list", "tools", "name"),
    ("prompts/list", "prompts", "name"),
    ("resources/list", "resources", "uri"),
    ("resources/templates/list", "resourceTemplates", "uriTemplate"),
)


class RecordingWire(Wire):
    def __init__(self, process, *, response_timeout=15):
        super().__init__(process, frames=[], response_timeout=response_timeout)
        self.exchanges = []
        self._abandoned = {}

    async def abandon(self, request_id, reason):
        """Cancel our in-flight request. MCP clients ignore its optional late response."""
        self._abandoned[request_id] = False
        await self.send(method="notifications/cancelled", params={"requestId": request_id, "reason": reason})
        self.frames[-1]["monotonicNs"] = time.monotonic_ns()

    async def receive(self):
        while True:
            message = await super().receive()  # Keeps the actual bytes, including late replies.
            if not self._abandoned:
                return message
            self.frames[-1]["monotonicNs"] = time.monotonic_ns()
            if not self._accept_abandoned(message):
                return message

    def _accept_abandoned(self, message):
        key = message.get("id")
        if type(key) is not int or key not in self._abandoned or "method" in message:
            return False
        require(message.get("jsonrpc") == "2.0" and (("result" in message) != ("error" in message)),
                "invalid abandoned response")
        require(not self._abandoned[key], f"duplicate reply to abandoned request {key}")
        self._abandoned[key] = True
        return True

    def accept_tail(self, tail):
        for line in tail.splitlines(keepends=True):
            require(line.endswith(b"\n"), "incomplete EOF message")
            text = line.decode("utf-8")
            message = json.loads(text)
            require(isinstance(message, dict) and self._accept_abandoned(message), "unrelated EOF message")
            self.frames.append({"direction": "received", "text": text, "monotonicNs": time.monotonic_ns()})

    async def call(self, method, params):
        key = await self.begin(method, params)
        record = {
            "request": {"jsonrpc": "2.0", "id": key, "method": method, "params": params},
            "response": await self.response(key),
        }
        self.exchanges.append(record)
        return record

    async def request(self, method, params):
        response = (await self.call(method, params))["response"]
        require("result" in response, f"{method} failed: {response.get('error')}")
        return response["result"]


def environment(workspace, executable, debugger):
    env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
    env.update(
        dict.fromkeys(
            ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "TEMP", "TMP"), str(workspace)
        )
    )
    env.update(
        PATH=str(executable.parent) + os.pathsep + str(Path(env["SystemRoot"]) / "System32"),
        NETCOREDBG_PATH=str(debugger),
        DOTNET_ADD_GLOBAL_TOOLS_TO_PATH="false",
        PYTHONUTF8="1",
        PYTHONNOUSERSITE="1",
    )
    return env


def cli(executable, arguments, cwd, env):
    result = subprocess.run(
        [executable, *arguments],
        env=env,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=20,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    return {
        "arguments": arguments,
        "code": result.returncode,
        "stdout": result.stdout.decode("utf-8"),
        "stderr": result.stderr.decode("utf-8"),
    }


async def capture(executable: Path, arguments: list[str], debugger: Path, workspace: Path) -> dict:
    executable = executable.resolve(strict=True)
    workspace.mkdir()
    project = workspace / "project"
    project.mkdir()
    marker = project / "Marker.cs"
    marker.write_bytes(SOURCE)
    env = environment(workspace, executable, debugger.resolve(strict=True))
    options = {
        k: await asyncio.to_thread(cli, executable, [*arguments, "--" + k], workspace, env)
        for k in ("help", "version")
    }
    if arguments:
        options["defaultRoute"] = {
            k: await asyncio.to_thread(cli, executable, ["--" + k], workspace, env)
            for k in ("help", "version")
        }
    command = [str(executable), *arguments, "--project", str(project)]
    with (workspace / "stderr").open("wb") as diagnostics:
        proc = await asyncio.create_subprocess_exec(
            *command,
            cwd=workspace,
            env=env,
            stdin=-1,
            stdout=-1,
            stderr=diagnostics,
            limit=4194304,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        owner = psutil.Process(proc.pid)
        seen = {owner}
        try:
            async with asyncio.timeout(90):
                wire = RecordingWire(proc)
                init = await wire.request(
                    "initialize",
                    {
                        "protocolVersion": PROTOCOL,
                        "clientInfo": {"name": "replacement-probe", "version": "1"},
                        "capabilities": {},
                    },
                )
                require(init["protocolVersion"] == PROTOCOL, "wrong negotiated protocol")
                await wire.send(method="notifications/initialized", params={})
                catalog = {"initialize": init, "order": {}, "pages": {}}
                for method, field, key in LISTS:
                    (
                        catalog[field],
                        catalog["order"][field],
                        catalog["pages"][field],
                    ) = await wire.catalog(method, field, key)
                calls = {}
                for label, name, params in (
                    ("state", "get_debug_state", {}),
                    ("symbol", "find_code_symbol", {"name": MARKER}),
                    ("profile", PROFILE["tool"], {PROFILE["field"]: PROFILE["invalid"]}),
                    ("unknown", "replacement_probe_unknown", {}),
                ):
                    calls[label] = await wire.call(
                        "tools/call", {"name": name, "arguments": params}
                    )
                seen.update(owner.children(recursive=True))
                if proc.stdin is None or proc.stdout is None:
                    raise RuntimeError("missing stdio pipes")
                proc.stdin.close()
                await proc.stdin.wait_closed()
                tail = await asyncio.wait_for(proc.stdout.read(), 10)
                code = await asyncio.wait_for(proc.wait(), 10)
                _, alive = await asyncio.to_thread(psutil.wait_procs, seen, timeout=5)
                require(
                    not tail.strip() and code == 0 and not alive, "unclean EOF for installed peer"
                )
        finally:
            if owner.is_running():
                seen.update(owner.children(recursive=True))
            for process in seen:
                try:
                    if process.is_running():
                        process.kill()
                except psutil.NoSuchProcess:
                    pass
            await asyncio.wait_for(proc.wait(), 10)
    require(marker.read_bytes() == SOURCE, "owned source changed during lookup")
    return {
        "catalog": catalog,
        "wire": wire.exchanges,
        "frames": wire.frames,
        "calls": calls,
        "cli": options,
        "command": command,
        "fixture": {
            "file": marker.name,
            "symbol": MARKER,
            "sourceSha256": hashlib.sha256(SOURCE).hexdigest(),
        },
        "cleanup": {"exit_code": code, "remaining_observed_processes": len(alive), "forced": False},
    }
