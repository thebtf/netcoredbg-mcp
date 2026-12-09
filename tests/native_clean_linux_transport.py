"""Run one installed MCP stdio session in a Python-free Linux guest."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import uuid
from pathlib import Path, PurePosixPath
from zipfile import ZipFile

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

UPLOAD_SHA = "386e92ef1339e3c2c6ad0781d3d5b0d9fc990aa92cae96698a88eb61ff26f2bc"
PACKAGE_SHA = "2fab0b7671af913fc9aacc857a3341abdfb18c1316abfed61839be91553f8430"
HOST_SHA = "daa07271d94ed98d704866fad0ba7179d3629e462aac1e93aac9cfd07183976d"
HOST_NAME = "NetCoreDbg.Mcp.Stateless"
GUEST_HOST = f"/opt/installed/{HOST_NAME}"
PYTHON_CONTROL = "/usr/bin/python3"
INTERPRETER = re.compile(r"(?:pythonw?|pypy)(?:[0-9]+(?:\.[0-9]+)*t?)?", re.I)
EXEC = re.compile(
    r'^\s*(?P<pid>\d+)\s+execve(?P<at>at)?\((?:(?P<fd>[^,"]+),\s*)?'
    r'(?P<path>"(?:[^"\\]|\\.)*")'
)
INVENTORY = r'''
set -eu
for tool in python python2 python3 python3.12 pypy pypy3; do
    if command -v "$tool"; then exit 1; fi
done
packages=$(dpkg-query -W -f='${db:Status-Status}\t${binary:Package}\n')
printf '%s\n' "$packages"
if printf '%s\n' "$packages" | grep -E '^installed[[:space:]]+(python[0-9]|libpython|pypy)'; then
    exit 1
fi
paths=$(find /opt/installed /tmp -xdev \( -type f -o -type l \) \
    \( -name python -o -name 'python[0-9]*' -o -name 'libpython*.so*' -o -name 'pypy*' \) -print)
if test -n "$paths"; then printf '%s\n' "$paths"; exit 1; fi
printf '\nNo Python on PATH, in the package database, or in the guest mounts.\n'
'''


class InterpreterAttemptError(ValueError):
    """The observed family tried to execute Python, even if exec failed."""


def digest(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def verify_digest(path: Path, expected: str) -> None:
    if digest(path) != expected:
        raise ValueError(f"SHA-256 mismatch: {path.name}")


def install(archive: Path, scratch: Path) -> Path:
    verify_digest(archive, UPLOAD_SHA)
    package = scratch / "candidate.tar.gz"
    with ZipFile(archive) as wrapper:
        members = wrapper.infolist()
        if len(members) != 1 or not members[0].filename.endswith(".tar.gz"):
            raise ValueError("Expected one candidate tarball in the original artifact")
        with wrapper.open(members[0]) as source, package.open("xb") as dest:
            shutil.copyfileobj(source, dest)
    verify_digest(package, PACKAGE_SHA)
    installed = scratch / "installed"
    installed.mkdir()
    with tarfile.open(package, "r:gz") as tar:
        tar.extractall(installed, filter="data")
    verify_digest(installed / HOST_NAME, HOST_SHA)
    return installed


def verify_exec(trace: str, executable: str) -> None:
    matched_pid = None
    zero_exits = set()
    for line in trace.splitlines():
        if match := EXEC.match(line):
            path = json.loads(match["path"])
            if not path and match["at"]:
                resolved = re.fullmatch(r"\d+<(/[^>]+)>", match["fd"] or "")
                if not resolved:
                    raise ValueError("Cannot attribute an execveat descriptor")
                path = resolved[1]
            if INTERPRETER.fullmatch(PurePosixPath(path).name):
                raise InterpreterAttemptError(line)
            if path == executable and re.search(r"= 0$", line):
                if matched_pid is not None:
                    raise ValueError("The candidate was started more than once")
                matched_pid = match["pid"]
        elif re.match(r"^\s*\d+\s+execve(?:at)?\(", line):
            raise ValueError("Cannot attribute an exec operation")
        elif ended := re.fullmatch(r"\s*(\d+)\s+\+\+\+ exited with 0 \+\+\+\s*", line):
            zero_exits.add(ended[1])
    if matched_pid not in zero_exits:
        raise ValueError("The exact installed executable did not show a natural zero exit")


class ObservedStream:
    def __init__(self, stream, direction, log):
        self.stream, self.direction, self.log = stream, direction, log

    def record(self, item):
        if isinstance(item, Exception):
            raise item
        record = item.message.model_dump(mode="json", by_alias=True, exclude_none=True)
        self.log.write(json.dumps({"direction": self.direction, "message": record}) + "\n")
        self.log.flush()

    async def __aenter__(self):
        await self.stream.__aenter__()
        return self

    async def __aexit__(self, *exc):
        return await self.stream.__aexit__(*exc)

    async def __aiter__(self):
        async for item in self.stream:
            self.record(item)
            yield item

    async def send(self, item):
        self.record(item)
        await self.stream.send(item)


def docker(*args, check=True):
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, encoding="utf-8", check=check, timeout=30
    )


def traced(executable, file, *args):
    return ["strace", "-f", "-yy", "-s", "4096", "-e", "trace=execve,execveat", "-o", file,
            "--", executable, *args]


async def session(container, output):
    cmd = StdioServerParameters(command="docker", args=[
        "exec", "-i", container,
        *traced(GUEST_HOST, "/tmp/installed.exec", "--legacy-compat", "--project-from-cwd"),
    ])
    with ((output / "stdio.jsonl").open("w", encoding="utf-8") as wire,
          (output / "stdio.stderr").open("w", encoding="utf-8") as err):
        async with stdio_client(cmd, errlog=err) as (rx, tx):
            async with ClientSession(ObservedStream(rx, "server", wire),
                                     ObservedStream(tx, "client", wire)) as peer:
                await asyncio.wait_for(peer.initialize(), 10)
                catalog = await asyncio.wait_for(peer.list_tools(), 10)
                if "attach_debug" not in {tool.name for tool in catalog.tools}:
                    raise ValueError("The installed catalog did not return attach_debug")


def evidence(container, remote, local):
    result = docker("exec", container, "cat", remote, check=False)
    local.write_text(result.stdout + result.stderr, encoding="utf-8")
    result.check_returncode()
    return result.stdout


def inventory_archive(source):
    entries = 0
    candidates = []
    with tarfile.open(fileobj=source, mode="r|", bufsize=65536) as filesystem:
        for entry in filesystem:
            entries += 1
            if not (entry.isfile() or entry.issym() or entry.islnk()):
                continue
            name = PurePosixPath(entry.name).name
            if INTERPRETER.fullmatch(name) or re.fullmatch(r"libpython.*\.so(?:\..*)?", name):
                candidates.append(entry.name)
    if not entries:
        raise ValueError("Guest filesystem export was empty")
    return {"entries": entries, "pythonCandidates": candidates}


def inventory_filesystem(container, output):
    # The daemon can enumerate private home directories without changing the guest user's rights.
    # Docker excludes mounted content here; the running guest scans its mounts separately.
    with subprocess.Popen(["docker", "export", container], stdout=subprocess.PIPE) as export:
        try:
            with export.stdout as source:
                found = inventory_archive(source)
                while source.read(65536):
                    pass  # Drain tar padding before checking the export process status.
            if export.wait(timeout=15) != 0:
                raise ValueError("Guest filesystem export failed")
        finally:
            if export.poll() is None:
                export.kill()
    (output / "rootfs-inventory.json").write_text(json.dumps(found, indent=2), encoding="utf-8")
    if found["pythonCandidates"]:
        raise ValueError("The guest root filesystem contains a Python candidate")


def run(archive, image, base_image, output):
    output.mkdir(parents=True, exist_ok=True)
    label = f"netcoredbg-mcp.ncd-050.run={os.environ.get('GITHUB_RUN_ID', uuid.uuid4().hex)}"
    with tempfile.TemporaryDirectory(prefix="ncd-050-") as folder:
        try:
            verify_digest(archive, "0" * 64)
        except ValueError as error:
            (output / "wrong-digest.txt").write_text(str(error) + "\n", encoding="utf-8")
        else:
            raise ValueError("Wrong-digest control was accepted")
        installed = install(archive, Path(folder))
        container = docker(
            "create", "--label", label, "--network", "none", "--read-only", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--user", "65532:65532", "--env", "HOME=/tmp",
            "--tmpfs", "/tmp:rw,nosuid,nodev", "--workdir", "/tmp",
            "--mount", f"type=bind,source={installed},target=/opt/installed,readonly",
            image, "/bin/sleep", "infinity",
        ).stdout.strip()
        try:
            docker("start", container)
            observed_guest = docker("inspect", "--format",
                                    '{{.Image}} {{.HostConfig.NetworkMode}} {{.Config.User}}',
                                    container).stdout.strip()
            if observed_guest != f"{image} none 65532:65532":
                raise ValueError(f"Unexpected guest identity: {observed_guest}")
            apphost_hash = docker("exec", container, "sha256sum", GUEST_HOST).stdout.split()[0]
            if apphost_hash != HOST_SHA:
                raise ValueError("Mounted guest apphost does not match the accepted package")
            identity = dict(
                sourceSha=os.environ.get("GITHUB_SHA"), runId=os.environ.get("GITHUB_RUN_ID"),
                attempt=os.environ.get("GITHUB_RUN_ATTEMPT"), image=observed_guest,
                baseImage=base_image, outerSHA256=UPLOAD_SHA, packageSHA256=PACKAGE_SHA,
                hostSHA256=HOST_SHA,
            )
            (output / "identity.json").write_text(json.dumps(identity, indent=2), encoding="utf-8")
            inventory = docker("exec", container, "/bin/sh", "-c", INVENTORY, check=False)
            (output / "inventory.txt").write_text(
                inventory.stdout + inventory.stderr, encoding="utf-8",
            )
            inventory.check_returncode()
            inventory_filesystem(container, output)
            control = docker("exec", container, *traced(
                "/bin/sh", "/tmp/python.exec", "-c", 'exec "$1" --version',
                "control", PYTHON_CONTROL,
            ), check=False)
            (output / "python-control.stderr").write_text(control.stderr, encoding="utf-8")
            trace = evidence(container, "/tmp/python.exec", output / "python-control.exec")
            try:
                verify_exec(trace, PYTHON_CONTROL)
            except InterpreterAttemptError as error:
                if control.returncode == 0 or "ENOENT" not in str(error):
                    raise ValueError("Interpreter control did not fail with ENOENT") from error
            else:
                raise ValueError("Failed interpreter exec was accepted")
            try:
                asyncio.run(session(container, output))
            finally:
                trace = evidence(container, "/tmp/installed.exec", output / "installed.exec")
            verify_exec(trace, GUEST_HOST)
        finally:
            docker("rm", "-f", container)
    print("CLEAN_LINUX_TRANSPORT_OK: external MCP session, native EOF, and both controls")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--base-image", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", args.image):
        parser.error("--image must be an exact local image ID")
    run(args.archive, args.image, args.base_image, args.output)


if __name__ == "__main__":
    main()
