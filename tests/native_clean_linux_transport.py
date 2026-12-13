"""Run one installed MCP stdio session in a Python-free Linux guest."""

from __future__ import annotations

import argparse
import asyncio
import ast
import hashlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import NamedTuple
from zipfile import ZipFile

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

if sys.version_info < (3, 11):
    from exceptiongroup import BaseExceptionGroup
else:
    from builtins import BaseExceptionGroup

UPLOAD_SHA = "386e92ef1339e3c2c6ad0781d3d5b0d9fc990aa92cae96698a88eb61ff26f2bc"
PACKAGE_SHA = "2fab0b7671af913fc9aacc857a3341abdfb18c1316abfed61839be91553f8430"
HOST_SHA = "daa07271d94ed98d704866fad0ba7179d3629e462aac1e93aac9cfd07183976d"
HOST_NAME = "NetCoreDbg.Mcp.Stateless"
GUEST_HOST = f"/opt/installed/{HOST_NAME}"
PYTHON_CONTROL = "/usr/bin/python3"
INTERPRETER = re.compile(r"(?:pythonw?|pypy)(?:[0-9]+(?:\.[0-9]+)*t?)?", re.I)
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


class ExecAttempt(NamedTuple):
    pid: int
    syscall: str
    path: str
    result: str
    descriptor: bool
    line: str
    argv: tuple[str, ...]


class ExecTrace(NamedTuple):
    root: int
    execs: list[ExecAttempt]
    parents: dict[int, int]
    exits: dict[int, int | str]
    ptrace_denials: list[tuple[int, int, str, str]]
    thread_groups: dict[int, int]


SPAWN = ('clone', 'clone3', 'fork', 'vfork')
TRACE_CALLS = ('execve', 'execveat', *SPAWN, 'ptrace')
ATTACH_TRACE_CALLS = (
    'pidfd_open', 'pidfd_send_signal', 'ppoll', '?poll', 'openat', 'openat2', 'close', 'read',
    'statx', 'fstatfs', 'statfs', 'mkdirat', '?mkdir', 'linkat', 'unlinkat', '?unlink', '?rmdir',
    'faccessat', 'faccessat2', '?access', 'fchmodat', 'fchmod', '?chmod', 'kill', 'tgkill',
)
ATTACH_TRACE_LIMIT = 4 * 1024 * 1024
QUOTED_PATH = r'"(?:[^"\\]|\\(?:[abfnrtv"\\]|[0-7]{1,3}|x[0-9a-fA-F]{2}))*"'
DIRFD = r'(?:AT_FDCWD|-?\d+(?:</[^>\n]+>)?)'
DESCRIPTOR = re.compile(r'\d+<(/[^\\<>\n]+)>')
FD_ALIAS = re.compile(r'(?:^|/)(?:proc/[^/]+/(?:task/[^/]+/)?fd|dev/fd)/')


def exec_attempt(pid, syscall, args, result, line):
    prefix = rf'(?P<fd>{DIRFD}),\s*' if syscall == 'execveat' else ''
    match = re.match(prefix + rf'(?P<path>{QUOTED_PATH}),\s*\[(?P<argv>(?:{QUOTED_PATH}(?:,\s*{QUOTED_PATH})*)?)\],', args)
    if match is None or re.fullmatch(r'0|-1 [A-Z][A-Z0-9]+(?: \(.*\))?', result) is None:
        raise ValueError(f'Cannot attribute an exec operation: {line}')
    path = os.fsdecode(ast.literal_eval('b' + match['path']))
    argv = tuple(os.fsdecode(ast.literal_eval('b' + item)) for item in re.findall(QUOTED_PATH, match['argv']))
    descriptor = False
    if syscall == 'execveat' and not path.startswith('/'):
        fd = match['fd']
        if not path or fd != 'AT_FDCWD':
            target = DESCRIPTOR.fullmatch(fd)
            if target is None or target[1].endswith(' (deleted)') or (
                    not path and 'AT_EMPTY_PATH' not in args.rsplit(',', 1)[-1].strip().split('|')):
                raise ValueError(f'Cannot attribute an execveat descriptor: {line}')
            descriptor = not path
            path = str(PurePosixPath(target[1]) / path)
    if path and FD_ALIAS.search(str(PurePosixPath(path))):
        raise ValueError(f'Cannot attribute an exec descriptor alias: {line}')
    return ExecAttempt(pid, syscall, path, result.split()[1] if result.startswith('-1 ') else result,
                       descriptor, line, argv)


def read_exec_trace(trace, executable, *, family=False, attach_boundary=False):
    """Rejoin split syscalls and require a closed, single-root family for new observations."""
    calls = {*TRACE_CALLS, *(name.lstrip('?') for name in ATTACH_TRACE_CALLS)} if attach_boundary else TRACE_CALLS
    prefix = r'\s*([1-9]\d*)\s+'
    if attach_boundary:
        prefix += r'\d+\.\d{6}\s+'
    pending, parents, exits, images = {}, {}, {}, {}
    execs, ptrace_denials = [], []
    seen, threads = set(), set()
    root = None
    for line in trace.splitlines():
        row = re.fullmatch(prefix + r'(.*)', line)
        if row is None:
            raise ValueError(f'Unexpected strace output: {line}')
        pid, text = int(row[1]), row[2]
        if pid in exits:
            raise ValueError(f'Trace data after process retirement: {line}')
        if root is None:
            root = pid
            if not text.startswith('execve('):
                raise ValueError(f'Trace is missing the exact entry exec: {line}')
        seen.add(pid)
        if ended := re.fullmatch(r'\+\+\+ (?:exited with (\d+)|killed by (SIG\w+)(?: \(core dumped\))?) \+\+\+', text):
            interrupted = pending.pop(pid, None)
            if interrupted not in (None, '???(') and not (
                    attach_boundary and ended[2] and interrupted.partition('(')[0] not in TRACE_CALLS):
                raise ValueError(f'Trace ended with an incomplete syscall: {line}')
            exits[pid] = int(ended[1]) if ended[1] else ended[2]
            continue
        if text == '???( <unfinished ...>' and pid not in pending:
            # strace can lose the syscall number when the task enters its terminal stop.
            pending[pid] = '???('
            continue
        if re.fullmatch(r'--- (?:SIG\w+ .*|stopped by SIG\w+) ---', text):
            continue
        if text.endswith(' <unfinished ...>'):
            syscall = text.partition('(')[0]
            if pid in pending or syscall not in calls:
                raise ValueError(f'Unexpected unfinished syscall: {line}')
            pending[pid] = text.removesuffix(' <unfinished ...>')
            continue
        if resumed := re.fullmatch(r'<\.\.\. (\w+) resumed>(.*)', text):
            entry = pending.pop(pid, '')
            if not entry.startswith(resumed[1] + '('):
                raise ValueError(f'Unmatched resumed syscall: {line}')
            text = entry + resumed[2]
        elif pid in pending:
            raise ValueError(f'Trace contains an incomplete syscall: {line}')
        call = re.fullmatch(r'(\w+)\((.*)\)\s+=\s+(.*)', text)
        if call is None or call[1] not in calls:
            raise ValueError(f'Unexpected strace record: {line}')
        syscall, args, result = call.groups()
        if syscall in ('execve', 'execveat'):
            event = exec_attempt(pid, syscall, args, result, f'{pid} {text}')
            execs.append(event)
            if event.result == '0':
                images[pid] = event.path
        elif syscall in SPAWN:
            if result.isdecimal() and int(result) > 0:
                child = int(result)
                if child == root or child in parents:
                    raise ValueError(f'Duplicate traced child: {line}')
                parents[child] = pid
                if syscall in ('clone', 'clone3') and (flags := re.search(r'\bflags=([^,}]*)', args)):
                    options = flags[1].split('|')
                    if 'CLONE_THREAD' in options:
                        threads.add(child)
                    elif 'CLONE_PARENT' in options:
                        raise ValueError(f'Trace contains a clone outside its parent lineage: {line}')
                if pid in images:
                    images.setdefault(child, images[pid])
            elif not re.fullmatch(r'-1 [A-Z][A-Z0-9]+(?: \(.*\))?', result):
                raise ValueError(f'Cannot attribute a traced child: {line}')
        elif syscall == 'ptrace' and re.fullmatch(r'-1 EPERM(?: (.*))?', result):
            attempt = re.match(r'PTRACE_(ATTACH|SEIZE|TRACEME)(?:,\s*(\d+),|$)', args)
            if attempt:
                target = pid if attempt[1] == 'TRACEME' else int(attempt[2])
                if pid in images and target in seen and target not in exits:
                    ptrace_denials.append((pid, target, images[pid], f'{pid} {text}'))
    if pending:
        raise ValueError(f'Trace ended with an incomplete syscall for {sorted(pending)}')
    if not execs or (execs[0].pid, execs[0].path, execs[0].result) != (root, executable, '0'):
        raise ValueError('Trace is missing the exact entry exec')
    if not family and any(event.path == executable and event.result == '0' for event in execs[1:]):
        raise ValueError('The unclassified entry image started more than once')
    groups = {root: root}
    if family:
        owned = {root}
        while descendants := {child for child, parent in parents.items() if parent in owned and child not in owned}:
            owned.update(descendants)
        if owned != seen or len(owned) != len(parents) + 1:
            raise ValueError('Trace contains an unattributed process or missing child')
        if exits.keys() != owned:
            raise ValueError('Trace lacks retirement of the exact process family')
        for pid in parents:
            chain = []
            task = pid
            while task not in groups:
                chain.append(task)
                task = parents[task]
            for task in reversed(chain):
                groups[task] = groups[parents[task]] if task in threads else task
        if any(event.pid in threads for event in execs):
            raise ValueError('Trace contains an exec from a non-leader thread')
    return ExecTrace(root, execs, parents, exits, ptrace_denials, groups)


def require_no_interpreters(observed):
    for event in observed.execs:
        if INTERPRETER.fullmatch(PurePosixPath(event.path).name):
            raise InterpreterAttemptError(event.line)


def verify_exec(trace: str, executable: str, *, family=False, argv=None, record=None, attach_boundary=False):
    observed = read_exec_trace(trace, executable, family=family, attach_boundary=attach_boundary)
    if record is not None:
        record.update(traceRoot=observed.root, trace=exec_receipt(observed))
    require_no_interpreters(observed)
    if argv is not None and observed.execs[0].argv != tuple(argv):
        raise ValueError('Trace did not execute the exact entry command')
    if observed.exits.get(observed.root) != 0:
        raise ValueError('The exact installed executable did not show a natural zero exit')
    return observed


def exec_receipt(observed):
    return {'root': observed.root, 'execs': [event._asdict() for event in observed.execs],
            'parentTasks': observed.parents, 'threadGroups': observed.thread_groups,
            'exits': observed.exits, 'ptraceDenials': observed.ptrace_denials}


def require_execs(observed, expected):
    if observed.execs != expected or any(event.result != '0' for event in expected):
        raise ValueError('Trace contains unexpected or failed exec operations')


def describe_failure(error):
    if isinstance(error, BaseExceptionGroup):
        return '; '.join(describe_failure(cause) for cause in error.exceptions)
    return f'{type(error).__name__}: {error}'


def _add_error_note(error, note):
    add_note = getattr(error, 'add_note', None)
    if add_note is not None:
        add_note(note)
    else:
        error.__notes__ = [*getattr(error, '__notes__', ()), note]


@contextmanager
def collect_after(record, phase):
    first = sys.exc_info()[1]
    try:
        yield
    except Exception as error:
        if first is None:
            raise
        failure = describe_failure(error)
        record.setdefault('secondaryErrors', {})[phase] = failure
        _add_error_note(first, f'{phase}: {failure}')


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


def traced(executable, file, *args, family=False, attach_boundary=False):
    syscalls = TRACE_CALLS if family else ('execve', 'execveat')
    options = []
    if attach_boundary:
        syscalls = (*syscalls, 'pidfd_open', 'linkat', 'unlinkat', '?access', 'faccessat', 'faccessat2', '?chmod', 'fchmod')
        options = ['-ttt']
    return ['strace', '-f', '-yy', '-s', '4096', *options, '-e', 'trace=' + ','.join(syscalls), '-o', file,
            '--', executable, *args]


async def session(container, output, *, registered=False):
    project = ('--project', '/opt/project') if registered else ('--project-from-cwd',)
    cmd = StdioServerParameters(command="docker", args=[
        "exec", "-i", container,
        *traced(GUEST_HOST, "/tmp/installed.exec", "--legacy-compat", *project, family=registered),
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


def evidence(container, remote, local, *, limit=None):
    reader = ('cat',) if limit is None else ('head', '-c', str(limit + 1))
    result = docker("exec", container, *reader, remote, check=False)
    local.write_text(result.stdout + result.stderr, encoding="utf-8")
    result.check_returncode()
    if limit is not None and len(result.stdout.encode('utf-8')) > limit:
        raise ValueError(f'Trace exceeded its {limit}-byte evidence limit: {remote}')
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


GUEST_RUNTIME = '/opt/debug-runtime'
GUEST_FIXTURE = '/opt/debug-fixture/NativePauseApp.dll'
GUEST_OWNER = '/opt/debug-control/guest-owner'
RUNTIME_VERSION = '8.0.34'
STAGED_ADAPTER = re.compile(r'/tmp/\.native-passive-stage-[0-9a-f]{32}/netcoredbg')
LINUX_HELPER = 'netcoredbg-mcp-linux-launch'
STDOUT_HELPER = 'netcoredbg-adapter-stdout'
GROUP_PROXY = '--unix-process-group-proxy'

# Opt in only this original fixture to its own session supervisor and that supervisor's descendants.
# Neither Yama nor the guest's capability and seccomp configuration is changed.
GUEST_OWNER_SOURCE = r'''
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/prctl.h>
#include <unistd.h>

int main(int argc, char **argv)
{
    if (argc == 2) {
        int fd = open(argv[1], O_PATH | O_CLOEXEC);
        if (fd >= 0)
            execveat(fd, "", argv + 1, environ, AT_EMPTY_PATH);
        perror("descriptor control");
        return 126;
    }
    char *end;
    long owner = argc > 2 ? strtol(argv[1], &end, 10) : 0;
    if (owner <= 1 || *end != '\0')
        return 125;
    if (prctl(PR_SET_PTRACER, (unsigned long)owner, 0UL, 0UL, 0UL) != 0) {
        perror("PR_SET_PTRACER");
        return 125;
    }
    execv(argv[2], argv + 2);
    perror("original fixture exec");
    return errno == ENOENT ? 127 : 126;
}
'''

DEBUG_PEER = r'''
work=$2
mkdir -m 700 "$work" "$work/s" "$work/o" || exit 125
export TMPDIR="$work/s" TMP="$work/s" TEMP="$work/s"
export DOTNET_ROOT=/opt/debug-runtime PATH=/opt/debug-runtime:/usr/bin:/bin
export NETCOREDBG_PATH="$1"
supervisor=$$
shift 2
(
    NCD037_ATTACH_ORACLE_DIR="$work/o" /opt/debug-control/guest-owner "$supervisor" \
        /opt/debug-runtime/dotnet exec --fx-version 8.0.34 /opt/debug-fixture/NativePauseApp.dll
    printf '%s\n' "$?" >"$work/original.exit"
) </dev/null >"$work/original.stdout" 2>"$work/original.stderr" &
original=$!
trap ': >"$work/o/finish"; wait "$original"' EXIT
"$@"
peer=$?
printf '%s\n' "$peer" >"$work/debug-peer.exit"
exit "$peer"
'''


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2) + '\n', encoding='utf-8')


def prepared_debug(inputs, scratch, output):
    from .native_posix_provision_choice import HOSTS, recorded_release

    label = inputs['platform']
    _, tag, archive_name, _ = HOSTS[label]
    release = recorded_release(tag)
    asset, = (row for row in release['assets'] if row['name'] == archive_name)
    archive, runtime, fixture = (Path(os.environ[name]).resolve(strict=True) for name in (
        'NCD047_LINUX_STOCK', 'NCD047_LINUX_RUNTIME', 'NCD047_LINUX_FIXTURE',
    ))
    if archive.stat().st_size != asset['size'] or not asset['digest'].startswith('sha256:'):
        raise ValueError('The prepared Samsung archive differs from the recorded asset')
    verify_digest(archive, asset['digest'].removeprefix('sha256:'))
    stock = scratch / 'stock'
    with tarfile.open(archive, 'r:gz') as package:
        package.extractall(stock, filter='data')
    adapter, = (path for path in stock.rglob('netcoredbg') if path.is_file() and not path.is_symlink())
    shared = runtime / 'shared/Microsoft.NETCore.App'
    if sorted(path.name for path in shared.iterdir()) != [RUNTIME_VERSION] or not all(
        (shared / RUNTIME_VERSION / name).is_file()
        for name in ('libcoreclr.so', 'libmscordbi.so', 'libmscordaccore.so')
    ):
        raise ValueError('The prepared CLR must be the one pinned for the POSIX stock attach')
    for suffix in ('dll', 'deps.json', 'runtimeconfig.json', 'pdb'):
        if not (fixture / f'NativePauseApp.{suffix}').is_file():
            raise ValueError(f'The prepared NativePauseApp fixture is missing {suffix}')
    control = scratch / 'control'
    control.mkdir()
    launcher = control / 'guest-owner'
    (output / 'guest-owner.c').write_text(GUEST_OWNER_SOURCE, encoding='utf-8')
    compiled = subprocess.run(['cc', '-O2', '-Wall', '-Wextra', '-Werror', '-x', 'c', '-', '-o', str(launcher)],
                              input=GUEST_OWNER_SOURCE, capture_output=True, text=True, timeout=30)
    (output / 'guest-owner-build.stderr').write_text(compiled.stderr, encoding='utf-8')
    compiled.check_returncode()
    for image in (runtime / 'dotnet', adapter, launcher):
        if ELF_MACHINES.get(apphost_machine(image)) != MACHINES[label] or not os.access(image, os.X_OK):
            raise ValueError(f'Prepared input is not a native executable: {image}')
    mounts = {stock: '/opt/debug-stock', runtime: GUEST_RUNTIME, fixture: '/opt/debug-fixture',
              control: '/opt/debug-control'}
    return {'mounts': mounts, 'adapter': f"/opt/debug-stock/{adapter.relative_to(stock).as_posix()}",
            'stock': {'releaseId': release['id'], 'tag': tag, 'asset': asset, 'adapterSha256': digest(adapter)}}


def installer_user(installed):
    info = (installed / LINUX_HELPER).stat(follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode):
        raise ValueError('The installed launch helper is not a regular file')
    if info.st_uid == 0:
        return '65532:65532'
    if info.st_gid == 0:
        raise ValueError('The installed non-root helper owner has a root group')
    return f'{info.st_uid}:{info.st_gid}'


def verify_guest_helpers(container, installed, members, user, output):
    metadata = {}
    for name in (LINUX_HELPER, STDOUT_HELPER):
        host = (installed / name).stat(follow_symlinks=False)
        remote = f'/opt/installed/{name}'
        line = docker('exec', container, 'stat', '-c', '%u %g %a %f', '--', remote).stdout.split()
        uid, gid, mode, kind = (int(value, base) for value, base in zip(line, (10, 10, 8, 16), strict=True))
        sha = docker('exec', container, 'sha256sum', '--', remote).stdout.split()[0]
        executable = docker('exec', container, 'test', '-x', remote, check=False).returncode
        metadata[name] = {'uid': uid, 'gid': gid, 'mode': oct(mode), 'sha256': sha, 'executableStatus': executable,
                          'installUid': host.st_uid, 'installGid': host.st_gid, 'installMode': oct(stat.S_IMODE(host.st_mode))}
        write_json(output / 'installed-helpers.json', metadata)
        if (not stat.S_ISREG(kind) or not stat.S_ISREG(host.st_mode)
                or (uid, gid, mode) != (host.st_uid, host.st_gid, stat.S_IMODE(host.st_mode))
                or uid not in (0, int(user.split(':')[0])) or mode & 0o6022 or executable != 0
                or sha != members[name]):
            raise ValueError(f'Installed helper identity, owner or execute mode differs: {name}')


def debug_mount_hashes(container, debug, output):
    files = {}
    for directory, guest in debug['mounts'].items():
        for file in sorted(directory.rglob('*')):
            if file.is_symlink() or not (file.is_dir() or file.is_file()):
                raise ValueError(f'Unstable debug mount input: {file}')
            if file.is_file():
                relative = file.relative_to(directory)
                if any(INTERPRETER.fullmatch(part) or re.fullmatch(r'libpython.*\.so(?:\..*)?', part, re.I)
                       for part in relative.parts):
                    raise ValueError(f'Interpreter candidate in prepared input: {file}')
                remote = f'{guest}/{relative.as_posix()}'
                files[remote] = digest(file)
    write_json(output / 'prepared.json', {'files': files, 'stock': debug['stock']})
    seen = {}
    raw = output / 'mounted.sha256'
    with raw.open('x', encoding='utf-8') as stream:
        names = list(files)
        for first in range(0, len(names), 100):
            observed = docker('exec', container, 'sha256sum', *names[first:first + 100]).stdout
            stream.write(observed)
            for line in observed.splitlines():
                sha, _, path = line.partition('  ')
                if path in seen:
                    raise ValueError(f'Duplicate guest member hash: {path}')
                seen[path] = sha
    if seen != files or files[debug['adapter']] != debug['stock']['adapterSha256']:
        raise ValueError('The mounted debug inputs do not match the prepared files')
    return files

def require_failed_python(raw, *, family=True):
    observed = read_exec_trace(raw, '/bin/sh', family=family)
    attempts = [event for event in observed.execs if event.path == PYTHON_CONTROL]
    pids = {observed.root, *observed.parents}
    if (len(pids) != (2 if family else 1) or {event.pid for event in attempts} != pids
            or len(observed.execs) != len(pids) + 1 or len(attempts) != len(pids)
            or any((event.syscall, event.result) != ('execve', 'ENOENT') for event in attempts)
            or any(observed.exits.get(pid) != 127 for pid in pids)):
        raise ValueError('Failed interpreter control did not witness ENOENT from the expected root and descendant')
    try:
        require_no_interpreters(observed)
    except InterpreterAttemptError:
        return
    raise ValueError('Failed interpreter exec was accepted')


def require_descriptor(raw, target):
    observed = verify_exec(raw, GUEST_OWNER, family=True)
    witnesses = [(event.pid, event.syscall, event.path, event.result, event.descriptor)
                 for event in observed.execs[1:]]
    if witnesses != [(observed.root, 'execveat', target, '0', True)]:
        raise ValueError('Descriptor control did not show one successful AT_EMPTY_PATH execution of the witness')


def ptrace_conflict(observed, adapter, *, staged=False):
    for caller, target, image, line in observed.ptrace_denials:
        if (STAGED_ADAPTER.fullmatch(image) if staged else image == adapter):
            return {'caller': caller, 'target': target, 'syscall': line}
    return None


def guest_process(container, pid):
    if type(pid) is not int or pid <= 1:
        raise ValueError(f'Invalid guest process identity: {pid!r}')
    root = f'/proc/{pid}'
    result = docker('exec', container, 'cat', root + '/stat', check=False)
    if result.returncode != 0:
        if 'No such file or directory' in result.stderr:
            return None
        result.check_returncode()
    name, separator, state = result.stdout.rpartition(') ')
    fields = state.split()
    if not separator or not name.startswith(f'{pid} (') or len(fields) < 20:
        raise ValueError(f'Cannot bind guest process {pid}: {result.stdout}')
    return {'pid': pid, 'startTicks': int(fields[19]), 'ppid': int(fields[1]), 'state': fields[0]}


def assert_live_fixture(container, pid):
    before = guest_process(container, pid)
    if before is None or before['state'] == 'Z':
        raise ValueError(f'The witnessed guest fixture is not live: {pid}')
    root = f'/proc/{pid}'
    exe = docker('exec', container, 'readlink', root + '/exe').stdout.strip()
    maps = docker('exec', container, 'cat', root + '/maps').stdout
    clr = sorted({line.split()[-1] for line in maps.splitlines() if line.endswith('/libcoreclr.so')})
    cmdline = docker('exec', container, 'cat', root + '/cmdline').stdout.split('\0')[:-1]
    status = docker('exec', container, 'cat', root + '/status').stdout
    tracer, = re.findall(r'^TracerPid:\s+(\d+)$', status, re.M)
    after = guest_process(container, pid)
    if exe != GUEST_RUNTIME + '/dotnet' or GUEST_FIXTURE not in cmdline or clr != [
        f'{GUEST_RUNTIME}/shared/Microsoft.NETCore.App/{RUNTIME_VERSION}/libcoreclr.so',
    ] or after is None or after['startTicks'] != before['startTicks'] or after['state'] == 'Z':
        raise ValueError(f'The original fixture/runtime identity changed: {exe}, {cmdline}, {clr}')
    return {**after, 'exe': exe, 'argv': cmdline, 'coreclr': clr[0], 'tracerPid': int(tracer)}


def stock_process(container, path, digest, *, staged):
    listing = docker('exec', container, '/bin/sh', '-c', r'''
        for p in /proc/[0-9]*/exe; do
            image=$(readlink "$p") || continue
            case "$image" in
                "$1"|/tmp/.native-passive-stage-*/netcoredbg)
                    pid=$(basename "$(dirname "$p")")
                    printf '%s\t%s\n' "$pid" "$image" ;;
            esac
        done
    ''', 'stock-process', path).stdout.splitlines()
    if len(listing) != 1:
        raise ValueError(f'Expected exactly one live stock adapter: {listing}')
    raw_pid, image = listing[0].split('\t')
    if (STAGED_ADAPTER.fullmatch(image) is None
            if staged else image != path):
        raise ValueError(f'The stock adapter used an unexpected executable: {image}')
    pid = int(raw_pid)
    before = guest_process(container, pid)
    active = docker('exec', container, 'sha256sum', f'/proc/{pid}/exe').stdout.split()[0]
    after = guest_process(container, pid)
    if active != digest or before is None or after is None or after['startTicks'] != before['startTicks']:
        raise ValueError('The running stock adapter differs from the prepared executable')
    return {**after, 'image': image, 'sha256': active}


def attach_stage(container, adapter, original, files):
    stock = PurePosixPath(original).parent
    stage = str(PurePosixPath(adapter['image']).parent)
    members = (
        'netcoredbg', 'libdbgshim.so', 'ManagedPart.dll', 'Microsoft.CodeAnalysis.dll',
        'Microsoft.CodeAnalysis.CSharp.dll', 'Microsoft.CodeAnalysis.Scripting.dll',
        'Microsoft.CodeAnalysis.CSharp.Scripting.dll',
    )
    listing = docker('exec', container, 'ls', '-1A', stage).stdout.splitlines()
    if sorted(listing) != sorted(members):
        raise ValueError(f'The passive stage did not carry the full stock component set: {listing}')
    mounted = docker('exec', container, 'sha256sum', *(f'{stage}/{name}' for name in members)).stdout
    expected = ''.join(f'{files[str(stock / name)]}  {stage}/{name}\n' for name in members)
    if mounted != expected:
        raise ValueError(f'The passive stage does not match the mounted stock package: {mounted}')
    return {'directory': stage, 'sha256': mounted}


async def await_guest(test, what, timeout=12):
    deadline = time.monotonic() + timeout
    while True:
        result = test()
        if result is not None:
            return result
        if time.monotonic() >= deadline:
            raise ValueError(f'The guest did not reach {what}')
        await asyncio.sleep(0.1)


def guest_quiet(container, output):
    result = docker('top', container, '-eo', 'pid,ppid,args', check=False)
    (output / 'guest-processes.final').write_text(result.stdout + result.stderr, encoding='utf-8')
    result.check_returncode()
    rows = result.stdout.splitlines()
    if len(rows) == 2 and rows[1].split(maxsplit=2)[-1] == '/bin/sleep infinity':
        return True
    return None


def guest_file(container, path):
    result = docker('exec', container, '/bin/sh', '-c', 'test -f "$1" && cat "$1"', 'guest-file', path,
                    check=False)
    if result.returncode == 1 and not result.stderr:
        return None
    result.check_returncode()
    return result.stdout


async def owned_original(container, work, number, attached, record):
    name = f'{work}/o/sample-{number}'
    docker('exec', container, 'touch', name + '.request')
    raw = await await_guest(lambda: guest_file(container, name + '.json'), f'original CLR sample {number}')
    sample = json.loads(raw)
    record['originalSamples'].append(sample)
    if sample['sequence'] != number or sample['debuggerAttached'] is not attached or (
            type(sample['startedUnixMs']) is not int or sample['startedUnixMs'] <= 0):
        raise ValueError(f'Original CLR did not report the expected managed state: {sample}')
    live = assert_live_fixture(container, sample['pid'])
    if live['argv'] != [GUEST_RUNTIME + '/dotnet', 'exec', '--fx-version', RUNTIME_VERSION, GUEST_FIXTURE]:
        raise ValueError(f'The original fixture command changed: {live["argv"]}')
    if not attached and live['tracerPid'] != 0:
        raise ValueError('The independently held target has an unexpected native tracer')
    record.setdefault('originalProcessSamples', []).append(live)
    if 'original' in record and (any(live[key] != record['original'][key] for key in ('pid', 'startTicks')) or
                                  sample['startedUnixMs'] != record['originalSamples'][0]['startedUnixMs']):
        raise ValueError('Managed attach samples came from different original fixture lifetimes')
    return live


async def require_retired(container, *owned):
    def exited():
        return True if all(guest_process(container, row['pid']) is None for row in owned) else None

    await await_guest(exited, f'process retirement {[row["pid"] for row in owned]}')


async def debug_session(container, output, debug, files, record, work, argv):
    from .native_install_journey import payload

    adapter = debug['adapter']
    stock_hash = debug['stock']['adapterSha256']
    cmd = StdioServerParameters(command='docker', args=argv)
    with ((output / 'stdio.jsonl').open('x', encoding='utf-8') as wire,
          (output / 'stdio.stderr').open('x', encoding='utf-8') as err):
        async with stdio_client(cmd, errlog=err) as (rx, tx):
            async with ClientSession(ObservedStream(rx, 'server', wire),
                                     ObservedStream(tx, 'client', wire)) as peer:
                await asyncio.wait_for(peer.initialize(), 10)
                record['phase'] = 'debugger-catalog'
                # Explicit discovery primes the SDK schema cache before its first tool call.
                catalog = await asyncio.wait_for(peer.list_tools(), 10)
                names = {tool.name for tool in catalog.tools}
                required = {'start_debug', 'get_output_tail', 'stop_debug', 'attach_debug'}
                if catalog.nextCursor or len(names) != len(catalog.tools) or not required <= names:
                    raise ValueError('The installed debugger catalog is incomplete or ambiguous')

                async def call(tool, **args):
                    result = await asyncio.wait_for(peer.call_tool(tool, args), 50)
                    return payload(result, tool)

                record['phase'] = 'original-unattached'
                record['originalSamples'] = []
                record['original'] = await owned_original(container, work, 1, False, record)
                record['phase'] = 'stock-launch'
                nonce = uuid.uuid4().hex
                record['launchNonce'] = nonce
                started = await call('start_debug', program=GUEST_FIXTURE, cwd='/tmp',
                                     stop_at_entry=False, pre_build=False, env={'NCD037_FACTS': nonce})
                if started.get('success') is not True:
                    raise ValueError(f'The installed host did not start a launch: {started}')
                deadline = time.monotonic() + 15
                while True:
                    lines = (await call('get_output_tail', lines=30)).get('output', '').splitlines()
                    facts = [json.loads(line.removeprefix('NCD037_FACTS ')) for line in lines
                             if line.startswith('NCD037_FACTS ')]
                    if 'NATIVE_PAUSE_READY' in lines and len(facts) == 1 and facts[0]['generation'] == nonce:
                        break
                    if time.monotonic() >= deadline:
                        raise ValueError('The installed launch did not return the fresh fixture output')
                    await asyncio.sleep(0.2)
                record['launchFacts'] = facts[0]
                record['launchTarget'] = assert_live_fixture(container, facts[0]['pid'])
                if record['launchTarget']['pid'] == record['original']['pid'] or facts[0]['startedUnixMs'] <= 0:
                    raise ValueError('Launch output was not generated by a distinct owned fixture')
                record['launchAdapter'] = stock_process(container, adapter, stock_hash, staged=False)
                if (await call('stop_debug')).get('success') is not True:
                    raise ValueError('The installed host did not stop the owned launch')
                await require_retired(container, record['launchTarget'], record['launchAdapter'])
                record['launchRetired'] = True

                record['phase'] = 'stock-attach'
                original = record['original']
                current = assert_live_fixture(container, original['pid'])
                if current['startTicks'] != original['startTicks'] or current['tracerPid'] != 0:
                    raise ValueError('The independently launched target changed before attach')
                temp = f'{work}/s'
                fifo = f'{temp}/clr-debug-pipe-{original["pid"]}-{original["startTicks"]}'
                # ls records owner/mode, ACL markers and link counts without opening the FIFOs.
                listing = docker('exec', container, 'ls', '-ldin', '--', '/', '/tmp', work, temp,
                                 fifo + '-in', fifo + '-out', check=False)
                boundary = record['attachBoundary'] = {
                    'targetPid': original['pid'], 'kernelStartTicks': original['startTicks'],
                    'targetTemp': temp, 'targetTempBytes': len(temp.encode('utf-8')),
                    'paths': listing.stdout, 'pathErrors': listing.stderr, 'pathExit': listing.returncode,
                    'requestStartedUnixNs': time.time_ns(),
                }
                try:
                    attached = await call('attach_debug', process_id=original['pid'])
                finally:
                    boundary['requestEndedUnixNs'] = time.time_ns()
                if attached != {'success': True, 'processId': original['pid']}:
                    raise ValueError(f'The public attach did not identify the original fixture: {attached}')
                await owned_original(container, work, 2, True, record)
                record['attachAdapter'] = stock_process(container, adapter, stock_hash, staged=True)
                record['staged'] = attach_stage(container, record['attachAdapter'], adapter, files)
                record['phase'] = 'passive-detach'
                if (await call('stop_debug')).get('success') is not True:
                    raise ValueError('The installed host did not complete passive stop')
                await require_retired(container, record['attachAdapter'])
                docker('exec', container, 'test', '!', '-e', record['staged']['directory'])
                await owned_original(container, work, 3, False, record)
                record['adapterExitedBeforeTarget'] = True
                docker('exec', container, 'touch', work + '/o/finish')
                code = await await_guest(lambda: guest_file(container, work + '/original.exit'), 'natural original exit')
                if code.strip() != '0':
                    raise ValueError(f'The original fixture did not exit naturally: {code}')
                await require_retired(container, original)
                record['targetExit'] = {'code': 0, 'forcedByObserver': False}
    record['phase'] = 'client-eof'
    code = await await_guest(lambda: guest_file(container, work + '/debug-peer.exit'), 'natural peer exit after EOF')
    if code.strip() != '0':
        raise ValueError(f'The installed peer did not exit cleanly after EOF: {code}')
    record['peerExit'] = 0


def verify_stock_proxy(observed, path):
    adapters = [event for event in observed.execs if event.path == path]
    if len(adapters) != 1 or adapters[0].argv != (path, '--interpreter=vscode') or adapters[0].result != '0':
        raise ValueError(f'Trace did not show one exact stock adapter command: {path}')
    adapter, = adapters
    proxy_pid = observed.thread_groups.get(observed.parents.get(adapter.pid))
    events = [event for event in observed.execs if event.pid == proxy_pid]
    helper_path = f'/opt/installed/{STDOUT_HELPER}'
    if len(events) != 2 or [event.path for event in events] != [helper_path, GUEST_HOST]:
        raise ValueError('Trace did not show the inherited stdout helper re-exec as candidate proxy')
    helper, proxy = events
    if (observed.thread_groups.get(observed.parents.get(proxy.pid)) != observed.root
            or len(proxy.argv) != 5 or proxy.argv[:3] != (GUEST_HOST, GROUP_PROXY, path)
            or not all(fd.isascii() and fd.isdecimal() and int(fd) > 2 for fd in proxy.argv[3:])
            or helper.argv != (helper_path, *proxy.argv[:-1], '')
            or helper.result != '0' or proxy.result != '0'):
        raise ValueError('Trace did not bind the exact group proxy command to the original installed host')
    return helper, proxy, adapter


def verify_debug_family(observed, record):
    pending = {'original', 'launchAdapter', 'launchTarget', 'attachAdapter'} - record.keys()
    if pending:
        raise ValueError(f'Stock journey is missing live evidence: {sorted(pending)}')
    original = record['original']
    if {original['pid'], original['ppid']} & observed.thread_groups.keys():
        raise ValueError('The independently held original appeared in the product trace family')
    if observed.exits[observed.root] != 0:
        raise ValueError('The traced installed debugger peer did not exit naturally')
    launched = record['launchAdapter']
    launch = verify_stock_proxy(observed, launched['image'])
    proxy, adapter = launch[1:]
    if (adapter.pid, proxy.pid) != (launched['pid'], launched['ppid']):
        raise ValueError('Trace did not bind the exact live launchAdapter')
    attached = record['attachAdapter']
    attached_path = attached['image']
    attach = [event for event in observed.execs if event.path == attached_path]
    if (not STAGED_ADAPTER.fullmatch(attached_path) or len(attach) != 1 or attach[0].pid != attached['pid']
            or attach[0].argv != (attached_path, '--interpreter=vscode') or attached['ppid'] != observed.root
            or observed.thread_groups.get(observed.parents.get(attached['pid'])) != observed.root):
        raise ValueError('Trace did not bind the exact live attachAdapter as a direct child of the host')
    target = record['launchTarget']
    launcher = launch[-1].pid
    images = [event for event in observed.execs if event.pid == target['pid']]
    helper_path = f'/opt/installed/{LINUX_HELPER}'
    if (len(images) != 2 or images[0].path != helper_path or images[1].path != target['exe']
            or len(images[0].argv) != 3 or images[0].argv[0] != helper_path
            or not re.fullmatch(rf'{observed.root}:/tmp/ncdl-[0-9a-f]{{32}}/s', images[0].argv[1])
            or images[0].argv[2] != GUEST_FIXTURE or images[1].argv != tuple(target['argv'])
            or not images[1].descriptor or target['ppid'] != launcher
            or observed.thread_groups.get(observed.parents.get(target['pid'])) != launcher):
        raise ValueError('Trace did not bind the launch helper handoff to the exact live CLR under stock')
    require_execs(observed, [observed.execs[0], *launch, *images, *attach])
    processes = {observed.root, proxy.pid, launcher, target['pid'], attached['pid']}
    if set(observed.thread_groups.values()) != processes:
        raise ValueError('Trace contains an unexplained debugger child process')
    # Group shutdown intentionally kills the proxy. The externally owned CLR is checked separately.
    for pid, status in observed.exits.items():
        group = observed.thread_groups[pid]
        expected = {'SIGKILL'} if group == proxy.pid else {0}
        if group == target['pid']:
            expected = {0, 'SIGKILL', 'SIGTERM'}
        if pid != group:
            expected = expected | {0}
        if status not in expected:
            raise ValueError(f'Unexpected debugger family exit: task {pid}, process {group}, status {status}')
    return {'launchProxy': proxy.pid, 'launchAdapter': launcher, 'launchTarget': target['pid'],
            'attachAdapter': attached['pid']}


def run_debug_session(container, debug, files, output, record):
    work = '/tmp/n47d'
    command = (GUEST_HOST, '--legacy-compat', '--project', '/opt/project')
    peer = traced(command[0], work + '/installed.exec', *command[1:], family=True, attach_boundary=True)
    argv = ['exec', '-i', container, '/bin/sh', '-c', DEBUG_PEER, 'debug-peer', debug['adapter'], work, *peer]
    record.update(command=['docker', *argv], work=work)
    (output / 'peer.sh').write_text(DEBUG_PEER, encoding='utf-8')
    try:
        asyncio.run(debug_session(container, output, debug, files, record, work, argv))
    finally:
        for name in ('original.stdout', 'original.stderr', 'original.exit', 'debug-peer.exit'):
            with collect_after(record, name):
                evidence(container, work + '/' + name, output / name)
        with collect_after(record, 'installed.exec'):
            raw = evidence(container, work + '/installed.exec', output / 'installed.exec', limit=ATTACH_TRACE_LIMIT)
            observed = verify_exec(raw, GUEST_HOST, family=True, argv=command, record=record, attach_boundary=True)
            if conflict := (ptrace_conflict(observed, debug['adapter']) or
                            ptrace_conflict(observed, debug['adapter'], staged=True)):
                record['interference'] = conflict
            if any(event.path == debug['adapter'] for event in observed.execs):
                record['launchProxy'] = verify_stock_proxy(observed, debug['adapter'])[1].pid
    if 'interference' in record:
        raise ValueError(f'The trace interfered with the stock debugger: {record["interference"]}')
    record['roles'] = verify_debug_family(observed, record)


def require_debug_stage_mount(mounts):
    rows = [line for line in mounts.splitlines() if line.split()[1:2] == ['/tmp']]
    if len(rows) == 1:
        _, _, filesystem, options, *_ = rows[0].split()
        flags = set(options.split(','))
        if filesystem == 'tmpfs' and {'rw', 'nosuid', 'nodev'} <= flags and 'noexec' not in flags:
            return rows[0]
    raise ValueError('The passive debugger requires an executable, isolated /tmp tmpfs with nosuid and nodev')


def observe_debug(container, debug, output, label, user):
    info = json.loads(docker('inspect', container).stdout)[0]
    host = info['HostConfig']
    mounts = {mount['Destination']: mount for mount in info['Mounts']}
    mounts_text = docker('exec', container, 'cat', '/proc/self/mounts').stdout
    write_json(output / 'isolation.json', {
        'stageMount': require_debug_stage_mount(mounts_text),
        'privileged': host['Privileged'], 'readonlyRootfs': host['ReadonlyRootfs'],
        'capDrop': host['CapDrop'], 'capAdd': host['CapAdd'], 'securityOpt': host['SecurityOpt'],
        'pidMode': host['PidMode'], 'network': host['NetworkMode'], 'user': info['Config']['User'],
        'mounts': {path: mount['RW'] for path, mount in mounts.items()}, 'labels': info['Config']['Labels'],
    })
    expected_ro = {*debug['mounts'].values(), '/opt/project', '/opt/installed'}
    label_name, _, label_value = label.partition('=')
    if (host['Privileged'] or not host['ReadonlyRootfs'] or host['CapAdd'] or host['CapDrop'] != ['ALL']
            or set(host['SecurityOpt']) != {'no-new-privileges'} or host['PidMode'] or host['NetworkMode'] != 'none'
            or info['Config']['User'] != user or info['Config']['Labels'].get(label_name) != label_value
            or not expected_ro <= mounts.keys()
            or any(mounts[path]['RW'] for path in expected_ro)):
        raise ValueError('The clean debugger guest did not retain its non-privileged isolation')
    files = debug_mount_hashes(container, debug, output)
    controls = output / 'controls'
    controls.mkdir()
    target = '/usr/bin/true'
    descriptor = docker('exec', container,
                        *traced(GUEST_OWNER, '/tmp/descriptor.exec', target, family=True), check=False)
    (controls / 'descriptor.stderr').write_text(descriptor.stderr, encoding='utf-8')
    write_json(controls / 'exit.json', {'descriptor': descriptor.returncode})
    raw = evidence(container, '/tmp/descriptor.exec', controls / 'descriptor.exec')
    descriptor.check_returncode()
    require_descriptor(raw, target)
    record = {'qualification': False, 'mode': 'observed', 'phase': 'startup', 'completed': False}
    try:
        try:
            run_debug_session(container, debug, files, output, record)
        finally:
            with collect_after(record, 'guest process retirement'):
                asyncio.run(await_guest(lambda: guest_quiet(container, output), 'complete guest process cleanup'))
                record['guestIdle'] = True
        record.update(phase='observed', completed=True)
    except Exception as error:
        record['error'] = describe_failure(error)
        raise
    finally:
        with collect_after(record, 'observation.json'):
            write_json(output / 'observation.json', record)


def guest_journeys(disposition, *, registered):
    if disposition == 'full':
        return ('transport', 'debug', 'files') if registered else ('transport',)
    if disposition == 'debug-only' and registered:
        return ('debug',)
    raise ValueError(f'Unsupported clean Linux disposition: {disposition}')


def run_installed(inputs, image, base_image, output, *, disposition='full'):
    if base_image != BASE_IMAGE or not re.fullmatch(r'sha256:[0-9a-f]{64}', image):
        raise ValueError('Expected the pinned Linux base and an exact local image')
    if platform.machine().lower() != MACHINES[inputs['platform']]:
        raise ValueError('The runner is not native to the supplied package')
    run(Path(inputs['package']), image, base_image, output, registered=inputs, disposition=disposition)


def run(archive, image, base_image, output, *, registered=None, disposition='full'):
    journeys = guest_journeys(disposition, registered=registered is not None)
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
        user = '65532:65532'
        if registered:
            user = installer_user(installed)
            project = transport_project(Path(folder))
            extra = ['--mount', f'type=bind,source={project},target=/opt/project,readonly']
            debug_output = output / 'debug'
            debug_output.mkdir()
            debug = prepared_debug(registered, Path(folder), debug_output)
            for source, guest in debug['mounts'].items():
                extra.extend(('--mount', f'type=bind,source={source},target={guest},readonly'))
        container = docker(
            "create", "--label", label, "--network", "none", "--read-only", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--user", user, "--env", "HOME=/tmp",
            "--tmpfs", "/tmp:rw,nosuid,nodev,exec,mode=1777" if registered else "/tmp:rw,nosuid,nodev,noexec",
            "--workdir", "/tmp",
            "--mount", f"type=bind,source={installed},target=/opt/installed,readonly",
            *extra, image, "/bin/sleep", "infinity",
        ).stdout.strip()
        try:
            docker("start", container)
            observed_guest = docker("inspect", "--format",
                                    '{{.Image}} {{.HostConfig.NetworkMode}} {{.Config.User}}',
                                    container).stdout.strip()
            if observed_guest != f"{image} none {user}":
                raise ValueError(f"Unexpected guest identity: {observed_guest}")
            apphost_hash = docker("exec", container, "sha256sum", GUEST_HOST).stdout.split()[0]
            expected_host = registered['hostSha256'] if registered else HOST_SHA
            if apphost_hash != expected_host:
                raise ValueError('Mounted guest apphost does not match the accepted package')
            if registered:
                uid, gid = (int(value) for value in user.split(':'))
                actual_ids = [int(docker('exec', container, 'id', flag).stdout) for flag in ('-u', '-g')]
                if uid == 0 or gid == 0 or actual_ids != [uid, gid]:
                    raise ValueError('The guest did not run as the expected non-root installer identity')
                verify_guest_helpers(container, installed, registered['packageMembers'], user, debug_output)
                guest = guest_admission(registered['platform'], image, image_platform(image),
                                        docker('exec', container, 'uname', '-m').stdout.strip())
                mounted = docker('exec', container, 'sha256sum', GUEST_SERVER).stdout.split()[0]
                if mounted != registered['serverSha256']:
                    raise ValueError('Mounted guest server differs from the registered package')
                identity = {**registered_receipt(registered), 'guest': guest, 'image': observed_guest,
                            'baseImage': base_image, 'mountedServerSha256': mounted, 'mountedHostSha256': apphost_hash,
                            'disposition': disposition, 'journeys': journeys}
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
            python_probe = 'exec "$1" --version'
            if registered:
                python_probe = '(exec "$1" --version) & wait "$!"; [ "$?" -eq 127 ] || exit 125; ' + python_probe
            control = docker("exec", container, *traced(
                "/bin/sh", "/tmp/python.exec", "-c", python_probe, "control", PYTHON_CONTROL,
                family=registered is not None,
            ), check=False)
            (output / "python-control.stderr").write_text(control.stderr, encoding="utf-8")
            trace = evidence(container, "/tmp/python.exec", output / "python-control.exec")
            require_failed_python(trace, family=registered is not None)
            if control.returncode != 127:
                raise ValueError("Interpreter control did not fail with exit 127")
            if 'transport' in journeys:
                transport = {'qualification': False, 'completed': False}
                project = ('--project', '/opt/project') if registered else ('--project-from-cwd',)
                entry = (GUEST_HOST, '--legacy-compat', *project)
                try:
                    try:
                        asyncio.run(session(container, output, registered=registered is not None))
                    finally:
                        with collect_after(transport, 'installed.exec'):
                            trace = evidence(container, "/tmp/installed.exec", output / "installed.exec")
                            observed = verify_exec(trace, GUEST_HOST, family=registered is not None, argv=entry,
                                                   record=transport)
                            if registered:
                                require_execs(observed, observed.execs[:1])
                                if (set(observed.thread_groups.values()) != {observed.root}
                                        or any(status != 0 for status in observed.exits.values())):
                                    raise ValueError('The catalog journey did not retire its single host process naturally')
                    transport['completed'] = True
                except Exception as error:
                    transport['error'] = describe_failure(error)
                    raise
                finally:
                    if registered:
                        with collect_after(transport, 'transport-observation.json'):
                            write_json(output / 'transport-observation.json', transport)
            if registered:
                require_guest_cleanup(container)
                failures = []
                try:
                    observe_debug(container, debug, debug_output, label, user)
                except Exception as error:
                    failures.append(error)
                if 'files' in journeys:
                    from .native_linux_guest_plans import observe as observe_plans

                    try:
                        require_guest_cleanup(container)
                        smoke = output / 'smoke'
                        smoke.mkdir()
                        observe_plans(container, smoke)
                    except Exception as error:
                        failures.append(error)
                if failures:
                    for error in failures[1:]:
                        _add_error_note(failures[0], 'File-plan journey: ' + describe_failure(error))
                    raise failures[0]
        finally:
            removal = {'container': container}
            try:
                with collect_after(removal, 'guest removal'):
                    removed = docker("rm", "-f", container, check=False)
                    removal.update(code=removed.returncode, stdout=removed.stdout, stderr=removed.stderr)
                    removed.check_returncode()
            finally:
                if registered:
                    with collect_after(removal, 'guest-removal.json'):
                        write_json(output / 'guest-removal.json', removal)
    if disposition == 'debug-only':
        print('CLEAN_LINUX_DEBUG_OK: diagnostic stock launch and passive attach lifecycle')
    else:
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
