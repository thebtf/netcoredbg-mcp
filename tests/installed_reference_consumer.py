"""Capture the released Python CLI over stdio; never import the server as the client."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.metadata as md
import json
import os
import platform
import subprocess
import sys
import sysconfig
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import psutil

CLIENT = {"name": "installed-reference", "version": "1"}
PROTOCOL = "2025-11-25"


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def provenance(wheel: Path) -> dict:
    site = Path(sysconfig.get_path("purelib")).resolve()
    require(sys.prefix != sys.base_prefix and site.is_relative_to(Path(sys.prefix)), "not a venv")
    dist = md.distribution("netcoredbg-mcp")
    require(Path(dist.locate_file("")).resolve() == site, "not the isolated distribution")
    direct = json.loads(dist.read_text("direct_url.json") or "{}")
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    require(direct.get("url") == wheel.resolve().as_uri(), "not installed from the captured file")
    with zipfile.ZipFile(wheel) as archive:
        members = [
            n for n in archive.namelist() if n.startswith("netcoredbg_mcp/") and not n.endswith("/")
        ]
        require("netcoredbg_mcp/__main__.py" in members, "missing released server entry point")
        for name in members:
            require(
                (site / name).read_bytes() == archive.read(name), f"installed file differs: {name}"
            )
    return {
        "wheel": wheel.name,
        "sha256": digest,
        "version": dist.version,
        "python": platform.python_version(),
        "platform": sys.platform,
        "architecture": platform.machine(),
        "client": CLIENT,
        "mcp_sdk": md.version("mcp"),
        "dependencies": dict(sorted((d.metadata["Name"], d.version) for d in md.distributions())),
    }


class Wire:
    def __init__(self, process: asyncio.subprocess.Process, *, frames: list[dict] | None = None, response_timeout=15):
        self.process = process
        self.response_timeout = response_timeout
        self.next_id = 1
        self.frames = frames
        self.response_timeout = 15

    async def send(self, **fields: Any) -> None:
        payload = json.dumps({"jsonrpc": "2.0", **fields}, ensure_ascii=True) + "\n"
        self.process.stdin.write(payload.encode("utf-8"))
        await self.process.stdin.drain()
        if self.frames is not None:
            self.frames.append({"direction": "sent", "text": payload})

    async def receive(self) -> dict:
        line = await asyncio.wait_for(self.process.stdout.readline(), self.response_timeout)
        require(bool(line), "unexpected server EOF")
        if self.frames is not None:
            self.frames.append({"direction": "received", "text": line.decode("utf-8")})
        msg = json.loads(line)
        require(msg.get("jsonrpc") == "2.0", "non-protocol stdout")
        return msg

    async def begin(self, method: str, params: dict) -> int:
        request_id = self.next_id
        self.next_id += 1
        await self.send(id=request_id, method=method, params=params)
        return request_id

    async def response(self, request_id: int) -> dict:
        msg = await self.receive()
        require(
            type(msg.get("id")) is int and msg["id"] == request_id and "method" not in msg,
            f"unexpected response to {request_id}: {msg.keys()}",
        )
        require(("result" in msg) != ("error" in msg), "response must have exactly one outcome")
        return msg

    async def request(self, method: str, params: dict) -> dict:
        msg = await self.response(await self.begin(method, params))
        require("result" in msg, f"{method} failed: {msg.get('error')}")
        return msg["result"]

    async def catalog(self, method: str, field: str, key: str) -> tuple[dict, list, list]:
        params: dict = {}
        entries: dict = {}
        cursors: set[str] = set()
        pages = []
        while True:
            result = await self.request(method, params)
            batch = result[field]
            require(isinstance(batch, list), f"missing list in {method}")
            pages.append(len(batch))
            for item in batch:
                identity = item[key]
                require(
                    isinstance(identity, str) and identity not in entries,
                    f"invalid or duplicate {field} identity",
                )
                entries[identity] = item
            cursor = result.get("nextCursor")
            if cursor is None:
                return entries, list(entries), pages
            require(
                isinstance(cursor, str) and cursor not in cursors and len(pages) < 1000,
                "invalid cursor chain",
            )
            cursors.add(cursor)
            params = {"cursor": cursor}

    async def roots_request(self) -> dict:
        msg = await self.receive()
        require(msg.get("method") == "roots/list" and "id" in msg, "server did not request roots")
        return msg


async def exchange(wire: Wire, project: Path) -> tuple[dict, dict]:
    init = await wire.request(
        "initialize",
        {
            "protocolVersion": PROTOCOL,
            "clientInfo": CLIENT,
            "capabilities": {"roots": {}},
        },
    )
    require(init.get("protocolVersion") == PROTOCOL, "protocol negotiation failed")
    await wire.send(method="notifications/initialized", params={})
    catalog = {"initialize": init, "order": {}, "pages": {}}
    for method, field, key in (
        ("tools/list", "tools", "name"),
        ("prompts/list", "prompts", "name"),
        ("resources/list", "resources", "uri"),
        ("resources/templates/list", "resourceTemplates", "uriTemplate"),
    ):
        catalog[field], catalog["order"][field], catalog["pages"][field] = await wire.catalog(
            method, field, key
        )

    state = await wire.request("resources/read", {"uri": "debug://state"})
    (item,) = state["contents"]
    require(
        item["uri"] == "debug://state" and json.loads(item["text"])["state"] == "idle",
        "missing idle state",
    )
    prompt = await wire.request("prompts/get", {"name": "debug"})
    messages = prompt["messages"]
    require(
        bool(messages) and all(m["content"].get("text") for m in messages), "empty debug prompt"
    )
    error = await wire.request("tools/call", {"name": "reference_unknown_tool", "arguments": {}})
    require(
        error.get("isError") is True and "reference_unknown_tool" in error["content"][0]["text"],
        "wrong missing-tool response",
    )

    call = {"name": "find_code_symbol", "arguments": {"name": "ReferenceMarker"}}
    pending = await wire.begin("tools/call", call)
    abandoned = await wire.roots_request()
    await wire.send(
        method="notifications/cancelled", params={"requestId": pending, "reason": "reference check"}
    )
    cancelled = await wire.response(pending)
    reason = cancelled.get("error", {})
    require(
        reason.get("code") == 0 and reason.get("message") == "Request cancelled",
        "server did not acknowledge the in-flight cancellation",
    )
    roots = {"roots": [{"uri": project.as_uri(), "name": "reference fixture"}]}
    recovery = await wire.begin("tools/call", call)
    callback = await wire.roots_request()
    require(callback["id"] != abandoned["id"], "stale callback cannot establish recovery")
    await wire.send(id=callback["id"], result=roots)
    replied = (await wire.response(recovery))["result"]
    require(replied.get("isError") is not True, "post-cancellation call failed")
    content = json.loads(replied["content"][0]["text"])
    data = content.get("result", content)["data"]
    require(Path(data["project_root"]).resolve() == project, "server ignored client roots")
    (match,) = data["results"]
    require(
        match["name"] == "ReferenceMarker" and match["file"] == "Marker.cs", "wrong fixture result"
    )
    return catalog, {
        "initialize": init["protocolVersion"],
        "catalog_pages": catalog["pages"],
        "read_resource": {"uri": item["uri"], "mimeType": item.get("mimeType"), "state": "idle"},
        "debug_prompt": {
            "roles": [m["role"] for m in messages],
            "text_sha256": [
                hashlib.sha256(m["content"]["text"].encode()).hexdigest() for m in messages
            ],
        },
        "unknown_tool": {"isError": error["isError"], "text": error["content"][0]["text"]},
        "cancellation": {"while_waiting_for": "roots/list", "correlated_error": reason},
        "roots_and_recovery": {"tool": call["name"], "returned_client_root": True, "match": match},
    }


@contextmanager
def diagnostic_log(path: Path):
    with path.open("w+b") as stream:
        try:
            yield stream
        except Exception:
            size = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, size - 4096))
            tail = stream.read(4096).decode("utf-8", errors="replace")
            print("Installed CLI stderr (local tail):", json.dumps(tail), file=sys.stderr)
            raise


async def capture(wheel: Path, output: Path, debugger: Path) -> None:
    source = provenance(wheel)
    home = Path.cwd().resolve()
    project = home / "fixture"
    cwd = home / "empty"
    project.mkdir()
    cwd.mkdir()
    (project / "Marker.cs").write_text("public class ReferenceMarker {}\n", encoding="utf-8")
    exe = Path(sysconfig.get_path("scripts")) / "netcoredbg-mcp.exe"
    env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
    env.update(
        {
            "PATH": str(exe.parent) + os.pathsep + str(Path(os.environ["SystemRoot"]) / "System32"),
            "HOME": str(home),
            "USERPROFILE": str(home),
            "LOCALAPPDATA": str(home),
            "APPDATA": str(home),
            "TEMP": str(home),
            "TMP": str(home),
            "PYTHONNOUSERSITE": "1",
            "PYTHONUTF8": "1",
            "NETCOREDBG_PATH": str(debugger),
        }
    )
    with diagnostic_log(home / "server.stderr") as err:
        proc = await asyncio.create_subprocess_exec(
            str(exe),
            cwd=cwd,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=err,
            limit=4 * 1024 * 1024,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        owner = psutil.Process(proc.pid)
        observed = [owner]
        try:
            async with asyncio.timeout(90):
                catalog, behavior = await exchange(Wire(proc), project)
                require(proc.returncode is None and owner.is_running(), "server exited before EOF")
                observed += owner.children(recursive=True)
                proc.stdin.close()
                await proc.stdin.wait_closed()
                tail = await asyncio.wait_for(proc.stdout.read(), 10)
                code = await asyncio.wait_for(proc.wait(), 10)
                _, alive = await asyncio.to_thread(psutil.wait_procs, observed, timeout=5)
                require(not tail.strip() and code == 0 and not alive, "unclean natural EOF")
                behavior["eof"] = {
                    "exit_code": code,
                    "remaining_observed_processes": len(alive),
                    "forced": False,
                }
        finally:
            if proc.returncode is None and owner.is_running():
                observed += owner.children(recursive=True)
            for child in reversed(observed):
                if child.is_running():
                    try:
                        child.kill()
                    except psutil.NoSuchProcess:
                        pass
            await asyncio.wait_for(proc.wait(), 5)
    output.mkdir()
    for name, result in (("catalog", catalog), ("observations", behavior)):
        (output / f"{name}.json").write_text(
            json.dumps(
                {"source": source, name: result}, ensure_ascii=False, sort_keys=True, indent=2
            )
            + "\n",
            encoding="utf-8",
        )


if __name__ == "__main__":
    asyncio.run(capture(*(Path(arg).resolve() for arg in sys.argv[1:])))
