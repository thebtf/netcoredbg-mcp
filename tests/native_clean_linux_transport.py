"""Run one installed MCP stdio session in a Python-free Linux guest."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import platform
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


CARD = "NCD-047"
PACKAGE_FILE = "candidate.tar.gz"
SERVER_NAME = "NetCoreDbg.Mcp.Stateless.dll"
GUEST_SERVER = f"/opt/installed/{SERVER_NAME}"
BASE_IMAGE = "mcr.microsoft.com/dotnet/runtime-deps@sha256:b1a0b1e8116082810ca5962a25a5fbbbc5c1254562305454f6747122dbf25545"
MACHINES = {"linux-x64": "x86_64", "linux-arm64": "aarch64"}
DOCKER_ARCH = {"linux-x64": "amd64", "linux-arm64": "arm64"}
STAMP = ("card", "platform", "sourceSha", "runId", "attempt", "packageArtifact", "packageFile")
ELF_MACHINES = {62: "x86_64", 183: "aarch64"}
PROJECT_MARKER = "InstalledTransportMarker"
SOURCE_FILE = "InstalledTransportMarker.cs"
SOURCE_TEXT = f"namespace InstalledTransport {{ internal sealed class {PROJECT_MARKER} {{ }} }}\n"


def apphost_machine(path):
    """Read the ELF machine of the prepared entry point without executing it."""
    with Path(path).open("rb") as image:
        header = image.read(64)
    if len(header) < 64 or header[:4] != b"\x7fELF":
        raise ValueError("The prepared entry point is not an ELF image")
    if header[4] != 2 or header[5] != 1:
        raise ValueError("The prepared entry point is not a little-endian 64-bit ELF image")
    return int.from_bytes(header[18:20], "little")

def admit_registered(inputs):
    from .native_assembled_candidate import verify_install

    label = inputs['platform']
    if label not in MACHINES or inputs['rid'] != label or inputs['packageFile'] != PACKAGE_FILE:
        raise ValueError('Expected a registered Linux package matching the requested RID')
    verify_install(inputs)
    host = Path(inputs['host'])
    if ELF_MACHINES.get(apphost_machine(host)) != MACHINES[label]:
        raise ValueError(f'Installed apphost is not {MACHINES[label]}')
    return host.parent


def guest_admission(label, image, observed_platform, observed_machine):
    """Refuse a guest that is not the native machine for this packaged architecture."""
    if label not in MACHINES:
        raise ValueError("A registered Linux package is required")
    expected = MACHINES[label]
    if observed_machine != expected:
        raise ValueError(f"The guest machine is {observed_machine}, not {expected}")
    wanted = f"linux/{DOCKER_ARCH[label]}"
    if observed_platform != wanted:
        raise ValueError(f"The guest image {image} is not {wanted}")
    return {"machine": expected, "platform": wanted, "image": image}


def image_platform(image):
    return docker("image", "inspect", "--format", "{{.Os}}/{{.Architecture}}", image).stdout.strip()


def require_guest_cleanup(container):
    """The installed guest process must not outlive the client session."""
    listing = docker("top", container, check=False)
    if listing.returncode != 0:
        raise ValueError("Cannot observe the guest process table")
    if GUEST_HOST in listing.stdout:
        raise ValueError("The installed guest process survived the client session")


def transport_project(scratch):
    project = scratch / "project"
    project.mkdir()
    (project / SOURCE_FILE).write_text(SOURCE_TEXT, encoding="utf-8")
    return project

def registered_receipt(inputs):
    producer = {name: inputs[name] for name in STAMP}
    observer = inputs['observer']
    if producer['card'] != CARD or any(producer[k] != observer[k] for k in ('platform', 'card', 'packageFile')):
        raise ValueError('The producer and observer name different platforms or packages')
    return dict(scope='installed-transport', qualification=False, replay=producer != observer,
                producer=producer, observer=observer, observerJobId=inputs['jobId'],
                producerJobId=inputs['producerJobId'], packageArtifactId=inputs['packageArtifactId'],
                packageArchiveSha256=inputs['packageArchiveSha256'], packageSha256=inputs['packageSha256'],
                hostSha256=inputs['hostSha256'], serverSha256=inputs['serverSha256'],
                payloadSha256=inputs['payloadSha256'], packageMembers=inputs['packageMembers'])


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


async def session(container, output, *, registered=False):
    project = ('--project', '/opt/project') if registered else ('--project-from-cwd',)
    cmd = StdioServerParameters(command="docker", args=[
        "exec", "-i", container,
        *traced(GUEST_HOST, "/tmp/installed.exec", "--legacy-compat", *project),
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
                if registered:
                    reply = await asyncio.wait_for(peer.call_tool('search_source', {'pattern': PROJECT_MARKER}), 30)
                    if reply.isError:
                        raise ValueError('The installed host refused the mounted project')
                    body = reply.structuredContent or json.loads(reply.content[0].text)
                    data = body.get('result', body).get('data', {})
                    expected = {'file': SOURCE_FILE, 'line': 1, 'context': SOURCE_TEXT.rstrip()}
                    if data.get('count') != 1 or data.get('results') != [expected]:
                        raise ValueError(f'The installed host did not find its unique mounted source: {data}')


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


def run_installed(inputs, image, base_image, output):
    if base_image != BASE_IMAGE or not re.fullmatch(r'sha256:[0-9a-f]{64}', image):
        raise ValueError('Expected the pinned Linux base and an exact local image')
    if platform.machine().lower() != MACHINES[inputs['platform']]:
        raise ValueError('The runner is not native to the supplied package')
    run(Path(inputs['package']), image, base_image, output, registered=inputs)


def run(archive, image, base_image, output, *, registered=None):
    output.mkdir(parents=True, exist_ok=True)
    card = 'ncd-047' if registered else 'ncd-050'
    label = f"netcoredbg-mcp.{card}.run={os.environ.get('GITHUB_RUN_ID', uuid.uuid4().hex)}"
    with tempfile.TemporaryDirectory(prefix="ncd-050-") as folder:
        try:
            verify_digest(archive, "0" * 64)
        except ValueError as error:
            (output / "wrong-digest.txt").write_text(str(error) + "\n", encoding="utf-8")
        else:
            raise ValueError("Wrong-digest control was accepted")
        installed = admit_registered(registered) if registered else install(archive, Path(folder))
        extra = []
        if registered:
            project = transport_project(Path(folder))
            extra = ['--mount', f'type=bind,source={project},target=/opt/project,readonly']
        container = docker(
            "create", "--label", label, "--network", "none", "--read-only", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--user", "65532:65532", "--env", "HOME=/tmp",
            "--tmpfs", "/tmp:rw,nosuid,nodev", "--workdir", "/tmp",
            "--mount", f"type=bind,source={installed},target=/opt/installed,readonly",
            *extra, image, "/bin/sleep", "infinity",
        ).stdout.strip()
        try:
            docker("start", container)
            observed_guest = docker("inspect", "--format",
                                    '{{.Image}} {{.HostConfig.NetworkMode}} {{.Config.User}}',
                                    container).stdout.strip()
            if observed_guest != f"{image} none 65532:65532":
                raise ValueError(f"Unexpected guest identity: {observed_guest}")
            apphost_hash = docker("exec", container, "sha256sum", GUEST_HOST).stdout.split()[0]
            expected_host = registered['hostSha256'] if registered else HOST_SHA
            if apphost_hash != expected_host:
                raise ValueError('Mounted guest apphost does not match the accepted package')
            if registered:
                guest = guest_admission(registered['platform'], image, image_platform(image),
                                        docker('exec', container, 'uname', '-m').stdout.strip())
                mounted = docker('exec', container, 'sha256sum', GUEST_SERVER).stdout.split()[0]
                if mounted != registered['serverSha256']:
                    raise ValueError('Mounted guest server differs from the registered package')
                identity = {**registered_receipt(registered), 'guest': guest, 'image': observed_guest,
                            'baseImage': base_image, 'mountedServerSha256': mounted, 'mountedHostSha256': apphost_hash}
            else:
                identity = dict(sourceSha=os.environ.get('GITHUB_SHA'), runId=os.environ.get('GITHUB_RUN_ID'),
                                attempt=os.environ.get('GITHUB_RUN_ATTEMPT'), image=observed_guest,
                                baseImage=base_image, outerSHA256=UPLOAD_SHA, packageSHA256=PACKAGE_SHA,
                                hostSHA256=HOST_SHA)
            (output / 'identity.json').write_text(json.dumps(identity, indent=2), encoding='utf-8')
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
                asyncio.run(session(container, output, registered=registered is not None))
            finally:
                trace = evidence(container, "/tmp/installed.exec", output / "installed.exec")
            verify_exec(trace, GUEST_HOST)
            if registered:
                require_guest_cleanup(container)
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
