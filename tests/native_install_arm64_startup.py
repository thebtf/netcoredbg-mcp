"""Compare one archived native launch with one direct stock launch on hosted Linux arm64."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import tarfile
import time
import urllib.request
import uuid
import zipfile
from contextlib import ExitStack
from itertools import islice
from pathlib import Path

import psutil

from .native_install_journey import ENTRY_RECEIPT, PROFILE, private_env
from .native_install_runner import REPO, admit, archive_member, require, run, save, sha256
from .native_lifecycle_driver import build_fixture
from .native_lifecycle_launch import Peer, data_of, recover, refusal_of, spawn
from .native_linux_clr_attach import pin_child, pipe_names, proc_birth, reap
from .native_linux_exec_launch import Wire, exited, pidfd_matches
from .native_linux_owned_memory import stock_configuration_outcome
from .stock_dap_client import StockDapClient

PLATFORM = "linux-arm64"
SCOPE = "linux-arm64-startup-pair"
SOURCE = "a0ef4a1c730f587505548f3119264e54f380af80"
ORIGINAL = {
    "runId": 48802702815,
    "attempt": 1,
    "jobId": 150044729536,
    "sourceSha": SOURCE,
    "packageArtifactId": 16529374972,
    "packageArchiveSha256": "24d0c49f6e547c1406d81716d5ae704bee315207c7211f6b8bf7e8f5eb0f595d",
    "failureArtifactId": 16531237270,
    "failureArchiveSha256": "1b3613fb0935a13ea30e890b3042faca52e2e911bb95683fda9557955773d20a",
}
HOST = "NetCoreDbg.Mcp.Stateless"
CORECLR = "libcoreclr.so"
IMAGES = {"libdbgshim.so", "libmscordbi.so", CORECLR}
HELPER = "netcoredbg-mcp-linux-launch"
STOCK_ID = 457716392
PIN = Path("host/NetCoreDbg.Mcp.Stateless/DebuggerReleases/3.2.0-1092.json")
FIXTURE = Path("tests/fixtures/NativePauseApp")
ENVIRONMENT = (
    "PATH",
    "TMPDIR",
    "LD_LIBRARY_PATH",
    "DOTNET_ROOT",
    "DOTNET_HOST_PATH",
    "DOTNET_ROLL_FORWARD",
    "DOTNET_EnableDiagnostics",
    "DOTNET_EnableDiagnostics_IPC",
    "DOTNET_EnableDiagnostics_Debugger",
    "COMPlus_EnableDiagnostics",
    PROFILE,
    ENTRY_RECEIPT,
)
PROC = Path("/proc")
STARTUP_REFUSAL = re.compile(
    r"^Debugger startup failed \(phase: configuration-done; category: dap-refused; "
    r"error: InvalidDataException; HRESULT: 0x80004005; "
    r"configuration round trip: (?P<wait>\d+(?:\.\d+)?) ms; DAP process event observed: no; "
    r"launch reply before configuration send / at refusal: (?:not decoded|accepted) / accepted; "
    r"Linux launch: ExecChannelClosed\)\.$",
    re.MULTILINE,
)


def require_dispatch(env, event):
    require(
        env.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
        and env.get("GITHUB_JOB") == SCOPE
        and env.get("GITHUB_RUN_ATTEMPT") == "1",
        "requires this first explicit hosted job",
    )
    inputs = event.get("inputs", {})
    require(
        all(
            inputs.get(key) == value
            for key, value in {
                "card": "NCD-010",
                "scope": SCOPE,
                "mode": "diagnostic",
                "install_platform": PLATFORM,
            }.items()
        ),
        "wrong startup diagnostic dispatch inputs",
    )


def unpack_original(package_zip, failure_zip, root, record):
    require(
        sha256(package_zip) == ORIGINAL["packageArchiveSha256"],
        "wrong GitHub package artifact bytes",
    )
    require(
        sha256(failure_zip) == ORIGINAL["failureArchiveSha256"],
        "wrong GitHub failure artifact bytes",
    )
    with zipfile.ZipFile(failure_zip) as artifact:
        inputs = json.loads(artifact.read("inputs.json"))
    require(
        (inputs["sourceSha"], inputs["platform"], inputs["rid"], inputs["runtimeLibrary"])
        == (SOURCE, PLATFORM, PLATFORM, CORECLR),
        "wrong original failure inputs",
    )
    package = root / "candidate.tar.gz"
    with zipfile.ZipFile(package_zip) as artifact, package.open("xb") as copy:
        members = [member for member in artifact.infolist() if member.filename == package.name]
        require(len(members) == 1, "ambiguous candidate package")
        with artifact.open(members[0]) as member:
            shutil.copyfileobj(member, copy)
    record["packageSha256"] = sha256(package)
    require(record["packageSha256"] == inputs["packageSha256"], "wrong original package contents")
    installed = root / "installed"
    with tarfile.open(package, "r:gz") as archive:
        archive.extractall(installed, filter="data")
    for name, key in (
        (HOST, "hostSha256"),
        (HOST + ".dll", "serverSha256"),
        (CORECLR, "runtimeSha256"),
    ):
        actual = sha256(installed / name)
        require(actual == archive_member(package, name) == inputs[key], f"wrong installed {name}")
        record[key] = actual
    require(os.access(installed / HOST, os.X_OK), "archived apphost is not executable")
    return installed / HOST


def stock(root, record):
    metadata = json.loads((REPO / PIN).read_bytes())
    (asset,) = (item for item in metadata["assets"] if item["id"] == STOCK_ID)
    archive = root / asset["name"]
    with (
        urllib.request.urlopen(asset["browser_download_url"], timeout=30) as response,
        archive.open("xb") as output,
    ):
        output.write(response.read(asset["size"] + 1))
    digest = sha256(archive)
    require(
        archive.stat().st_size == asset["size"] and f"sha256:{digest}" == asset["digest"],
        "wrong Samsung archive",
    )
    destination = root / "stock"
    with tarfile.open(archive, "r:gz") as source:
        source.extractall(destination, filter="data")
    (adapter,) = (
        path for path in destination.rglob("netcoredbg") if path.is_file() and not path.is_symlink()
    )
    members = {}
    for name in (adapter.name, "libdbgshim.so", "ManagedPart.dll"):
        path = adapter.with_name(name)
        members[name] = sha256(path)
        require(
            members[name] == archive_member(archive, path.relative_to(destination).as_posix()),
            f"wrong installed Samsung member {name}",
        )
    require(os.access(adapter, os.X_OK), "archived Samsung adapter is not executable")
    record.update(
        assetId=asset["id"],
        release=metadata["tag_name"],
        archiveSha256=digest,
        memberSha256=members,
    )
    return adapter


def endpoint_paths(pid, ticks, temporary):
    shm = Path("/dev/shm")
    pair = pipe_names({"pid": pid, "startTicks": ticks})
    return {
        "startup": shm / f"sem.clrst{pid:08x}{ticks:016x}",
        "continue": shm / f"sem.clrco{pid:08x}{ticks:016x}",
        **{
            role: temporary / name if temporary is not None else None
            for role, name in zip(("in", "out"), pair, strict=True)
        },
    }


def parse_maps(raw):
    mapped = set()
    for line in raw.splitlines():
        fields = line.split(maxsplit=5)
        if len(fields) != 6 or not fields[5].startswith("/") or fields[4] == "0":
            continue
        path = fields[5]
        if Path(path.removesuffix(" (deleted)")).name in IMAGES or path.startswith("/dev/shm/sem."):
            major, minor = (int(value, 16) for value in fields[3].split(":"))
            mapped.add((path, major, minor, int(fields[4])))
    return mapped


def inode(info):
    return os.major(info.st_dev), os.minor(info.st_dev), info.st_ino


def read_bounded(path, limit):
    try:
        with path.open("rb") as stream:
            data = stream.read(limit + 1)
    except OSError:
        return None
    return data if len(data) <= limit else None


def kernel_birth(pid):
    try:
        return proc_birth((PROC / str(pid) / "stat").read_text(), pid)
    except (OSError, ValueError):
        return None


def process_image(pid):
    try:
        return str((PROC / str(pid) / "exe").readlink())
    except OSError:
        return None


def children(pid):
    result = set()
    try:
        for task in islice((PROC / str(pid) / "task").iterdir(), 96):
            raw = read_bounded(task / "children", 1024)
            if raw is not None:
                result.update(int(child) for child in raw.split() if child.isdigit())
    except OSError:
        pass
    return sorted(result)[:16]


def argv_of(proc):
    raw = read_bounded(proc / "cmdline", 4096)
    if raw is None:
        return None
    return [os.fsdecode(arg) for arg in raw.removesuffix(b"\0").split(b"\0")] if raw else []


def parse_environment(raw):
    if raw is None:
        return None
    result = {}
    for item in raw.split(b"\0"):
        key, separator, value = item.partition(b"=")
        name = os.fsdecode(key)
        if separator and name in ENVIRONMENT:
            result[name] = os.fsdecode(value)
    return result


def observe_endpoints(paths, mapped, adapter_mapped):
    result = {}
    for role, path in paths.items():
        result[role] = None
        if path is None:
            continue
        try:
            info = path.lstat()
        except FileNotFoundError:
            result[role] = False
            continue
        except OSError:
            continue
        is_kind = stat.S_ISFIFO if role in ("in", "out") else stat.S_ISREG
        if is_kind(info.st_mode) and info.st_uid == os.geteuid():
            key = inode(info)
            result[role] = {"path": str(path), "id": key}
            for field, maps in (("targetMapped", mapped), ("adapterMapped", adapter_mapped)):
                result[role][field] = None if maps is None else any(row[1:] == key for row in maps)
    return result


Birth = tuple[int, int]
Pin = tuple[int, Birth, int]


class Window:
    def __init__(self, adapter, program, helper, temporary, resources, record):
        self.adapter_path, self.program = str(adapter), str(program)
        self.helper, self.temporary = str(helper), temporary
        self.resources, self.record = resources, record
        self.adapter: Pin | None = None
        self.target: Pin | None = None
        self.opened = 0.0
        self.root: Pin | None = None
        self.samples = record["samples"] = []

    def pin(self, pid, birth):
        try:
            fd = os.pidfd_open(pid)
            if not pidfd_matches(fd, pid) or kernel_birth(pid) != birth:
                os.close(fd)
                return None
        except ProcessLookupError:
            return None
        self.resources.callback(os.close, fd)
        return pid, birth, fd

    def find_adapter(self):
        assert self.root is not None
        root_pid, root_birth, root_fd = self.root
        lineage: list[tuple[tuple[int, Birth], ...]] = [((root_pid, root_birth),)]
        for branch in islice(lineage, 32):
            pid, birth = branch[-1]
            if kernel_birth(pid) != birth or exited(root_fd):
                continue
            if process_image(pid) == self.adapter_path:
                if all(kernel_birth(owner) == start for owner, start in branch):
                    return self.pin(pid, birth)
            elif len(branch) < 5:
                for child in children(pid):
                    current = kernel_birth(child)
                    if current is not None and current[0] == pid:
                        lineage.append((*branch, (child, current)))
        return None

    def find_target(self, adapter_pid):
        matches = []
        for pid in children(adapter_pid):
            birth = kernel_birth(pid)
            if birth is None or birth[0] != adapter_pid:
                continue
            if (
                process_image(pid) == self.helper
                or self.program in (argv_of(PROC / str(pid)) or [])[1:]
            ):
                matches.append((pid, birth))
        if len(matches) == 1:
            return self.pin(*matches[0])
        if matches:
            self.record["ambiguousTargets"] = True
        return None

    def sample(self, pinned, *, target=False, adapter_mapped=None):
        pid, birth, fd = pinned
        if exited(fd) or kernel_birth(pid) != birth:
            return None
        proc = PROC / str(pid)
        image = process_image(pid)
        args = None if image == self.helper else argv_of(proc)
        try:
            cwd = str((proc / "cwd").readlink())
        except OSError:
            cwd = None
        env = parse_environment(read_bounded(proc / "environ", 32768))
        raw = read_bounded(proc / "maps", 524288)
        mapped = None if raw is None else parse_maps(os.fsdecode(raw))
        libraries = None
        if mapped is not None:
            libraries = {}
            for path, major, minor, number in sorted(mapped):
                name = Path(path.removesuffix(" (deleted)")).name
                if name in IMAGES:
                    libraries.setdefault(name, []).append(
                        {"path": path, "id": (major, minor, number)}
                    )
        snapshot = {
            "pid": pid,
            "parent": birth[0],
            "startTicks": birth[1],
            "image": image,
            "argv": args,
            "cwd": cwd,
            "environment": env,
            "maps": libraries,
        }
        if target:
            tmp = env.get("TMPDIR") if env is not None else None
            directory = self.temporary if tmp == str(self.temporary) else None
            paths = endpoint_paths(pid, birth[1], directory)
            snapshot["endpoints"] = observe_endpoints(paths, mapped, adapter_mapped)
        if exited(fd) or kernel_birth(pid) != birth or process_image(pid) != image:
            return None
        return snapshot, mapped

    def observe(self, pending):
        if pending and self.target is not None and exited(self.target[2]):
            self.record.setdefault(
                "targetExitMs", round(1000 * (time.monotonic() - self.opened), 1)
            )
        if self.adapter is None:
            self.adapter = self.find_adapter()
        if self.adapter is None:
            return
        sampled = self.sample(self.adapter)
        if sampled is None:
            return
        adapter, mapped = sampled
        if adapter["image"] != self.adapter_path:
            return
        if self.target is None:
            self.target = self.find_target(self.adapter[0])
        target = (
            self.sample(self.target, target=True, adapter_mapped=mapped) if self.target else None
        )
        if exited(self.adapter[2]):
            return
        observed = {"pending": pending, "adapter": adapter, "target": target[0] if target else None}
        if len(self.samples) < 24 and (
            not self.samples or self.samples[-1]["processes"] != observed
        ):
            self.samples.append(
                {"ms": round(1000 * (time.monotonic() - self.opened), 1), "processes": observed}
            )

    def entry(self, cwd, token):
        raw = read_bounded(cwd / f".ncd-entry-{token}.json", 512)
        if raw is None or self.target is None:
            return None
        pid, birth, fd = self.target
        if not pidfd_matches(fd, pid) or kernel_birth(pid) != birth:
            return None
        try:
            row = json.loads(raw)
            started = row["writerStartUnixTicks"]
            if (
                row["token"] == token
                and row["pid"] == pid
                and type(started) is int
                and 0 < started <= row["utcUnixMs"] * 10_000
                and abs(started / 10_000 - psutil.Process(pid).create_time() * 1000) <= 1000
                and pidfd_matches(fd, pid)
            ):
                return row
        except (ValueError, KeyError, TypeError, psutil.Error):
            pass
        return None


async def exchange(window, request, cwd, nonce):
    opened = window.opened = time.monotonic()
    async with asyncio.timeout(10):
        pending = asyncio.create_task(request)
        try:
            await asyncio.sleep(0)
            for _ in range(240):
                if pending.done():
                    break
                window.observe(True)
                await asyncio.wait((pending,), timeout=0.025)
            answer = await pending
        finally:
            if not pending.done():
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
    window.record["requestMs"] = round(1000 * (time.monotonic() - opened), 1)
    window.record["accepted"] = answer
    if answer:
        for _ in range(20):
            window.observe(False)
            if row := window.entry(cwd, nonce):
                window.record["entry"] = row
                break
            await asyncio.sleep(0.025)
    else:
        window.record["entry"] = window.entry(cwd, nonce)


async def capture_arm(native, host, adapter, program, env, record):
    cwd, temporary = program.parents[3], Path(env["TMPDIR"])
    nonce = uuid.uuid4().hex
    launch_env = {PROFILE: "from-tool", ENTRY_RECEIPT: nonce}
    common = {"program": str(program), "cwd": str(cwd), "args": [], "env": launch_env}
    record.update(
        fixture={
            "dllSha256": sha256(program),
            "runtimeconfigSha256": sha256(program.with_suffix(".runtimeconfig.json")),
        },
        entry=None,
        accepted=None,
    )
    if native:
        entry, arguments = host, ["--legacy-compat", "--project-from-cwd"]
        request = {
            **common,
            "pre_build": False,
            "stop_at_entry": False,
            "launch_profile": "install",
        }
    else:
        entry, arguments = adapter, ["--interpreter=vscode"]
        request = {**common, "stopAtEntry": False}
    record["request"] = request
    process = await spawn(entry, arguments, cwd, env)
    assert process.stdin is not None and process.stdout is not None
    stdin, stdout = process.stdin, process.stdout
    stderr = asyncio.create_task(recover(process))
    cleanup = record["cleanup"] = {}
    with ExitStack() as resources:
        window = Window(adapter, program, host.with_name(HELPER), temporary, resources, record)
        wire_state = {"requests": [], "frames": []}
        reader, root_fd = None, None

        async def launch_native(peer):
            failed, body = await peer.call("start_debug", request)
            refusal = refusal_of(failed, body)
            success = data_of(body).get("success")
            record["reply"] = {"refusal": refusal[:256] if refusal else None, "success": success}
            return False if refusal else success if type(success) is bool else None

        async def response(wire, command, **arguments):
            sent = await wire.send(command, **arguments)
            answer = await wire.wait(
                lambda frame: frame.get("type") == "response"
                and frame.get("request_seq") == sent["seq"]
            )
            require(
                answer.get("command") == command and type(answer.get("success")) is bool,
                f"Malformed stock {command} response",
            )
            return answer

        async def launch_stock(wire):
            launch = await response(wire, "launch", **request)
            record["launchAccepted"] = launch["success"]
            if not launch["success"]:
                record["launchRefusal"] = str(launch.get("message", ""))[:256]
                return False
            began = time.monotonic()
            answer = await response(wire, "configurationDone")
            record["configuration"] = stock_configuration_outcome(answer)
            record["configuration"]["ms"] = round(1000 * (time.monotonic() - began), 1)
            earlier = wire.frames[: wire.frames.index(answer)]
            record["configuration"]["processEventBeforeReply"] = any(
                frame.get("event") == "process" for frame in earlier
            )
            return record["configuration"]["accepted"]

        async def drain():
            if reader is not None:
                await asyncio.shield(reader)
                cleanup["stdoutEof"] = wire_state.get("dapEof") is True
            else:
                cleanup["stdoutEof"] = not await stdout.read()

        try:
            identity, root_fd = pin_child(process)
            record["owner"] = identity
            window.root = process.pid, (identity["parent"], identity["startTicks"]), root_fd
            if native:
                peer = Peer(process, [])
                async with asyncio.timeout(8):
                    await peer.initialize()
                await exchange(window, launch_native(peer), cwd, nonce)
                if record["accepted"] is True:
                    failed, reply = await peer.call("stop_debug", {}, timeout=5)
                    cleanup["stopAccepted"] = (
                        refusal_of(failed, reply) is None and data_of(reply).get("success") is True
                    )
            else:
                wire = Wire(StockDapClient(process), wire_state)
                reader = asyncio.create_task(wire.collect())
                async with asyncio.timeout(8):
                    await wire.call(
                        "initialize",
                        adapterID="coreclr",
                        linesStartAt1=True,
                        columnsStartAt1=True,
                        pathFormat="path",
                        supportsRunInTerminalRequest=False,
                    )
                    await wire.event("initialized")
                await exchange(window, launch_stock(wire), cwd, nonce)
                if record["accepted"] is True:
                    async with asyncio.timeout(5):
                        await wire.call("disconnect", terminateDebuggee=True)
                    cleanup["stopAccepted"] = True
        except (TimeoutError, OSError, ValueError) as error:
            record["observationError"] = type(error).__name__
        finally:
            stdin.close()
            try:
                await reap(process, root_fd, cleanup, drain)
            except (TimeoutError, OSError, ValueError) as error:
                cleanup["reapError"] = type(error).__name__
            finally:
                forced = cleanup["forcedChildren"] = []
                pins = [
                    (name, pin[2])
                    for name, pin in (("target", window.target), ("adapter", window.adapter))
                    if pin is not None
                ]
                for name, fd in pins:
                    if not exited(fd):
                        try:
                            signal.pidfd_send_signal(fd, signal.SIGKILL)
                            forced.append(name)
                        except ProcessLookupError:
                            pass
                if forced:
                    for _ in range(10):
                        if all(exited(fd) for _, fd in pins):
                            break
                        await asyncio.sleep(0.025)
                if reader is not None and not reader.done():
                    reader.cancel()
                diagnostics = await stderr
                if reader is not None:
                    await asyncio.gather(reader, return_exceptions=True)
                if native:
                    match = STARTUP_REFUSAL.search(diagnostics)
                    record["reproduced"] = record["accepted"] is False and match is not None
                    record["configurationDiagnostic"] = match[0] if match is not None else None
                    record["configurationWaitMs"] = (
                        float(match["wait"]) if match is not None else None
                    )
                else:
                    record["processEvents"] = [
                        {"pid": body.get("systemProcessId"), "startMethod": body.get("startMethod")}
                        for frame in wire_state["frames"]
                        if frame.get("event") == "process"
                        and isinstance(body := frame.get("body"), dict)
                    ]
                for name, pin in (("adapter", window.adapter), ("target", window.target)):
                    cleanup[f"{name}Exited"] = exited(pin[2]) if pin is not None else None
                cleanup["confirmed"] = (
                    cleanup.get("exitCode") == 0
                    and not cleanup.get("forced")
                    and not forced
                    and "reapError" not in cleanup
                    and cleanup.get("stdoutEof") is True
                    and "observationError" not in record
                    and cleanup["adapterExited"] is True
                    and cleanup["targetExited"] is True
                    and (not record["accepted"] or cleanup.get("stopAccepted") is True)
                )
    bind_image_digests(window.samples)


def bind_image_digests(samples):
    # Hash after the request so disk I/O cannot change the measured startup window.
    digests = {}
    for row in samples:
        for snapshot in (
            value for value in (row["processes"]["target"], row["processes"]["adapter"]) if value
        ):
            for images in (snapshot["maps"] or {}).values():
                for image in images:
                    key = image["path"], image["id"]
                    if key not in digests:
                        digests[key] = None
                        try:
                            with Path(image["path"]).open("rb") as stream:
                                if inode(os.fstat(stream.fileno())) == image["id"]:
                                    digests[key] = hashlib.file_digest(stream, "sha256").hexdigest()
                        except OSError:
                            pass
                    image["sha256"] = digests[key]


def runtime_bound(target):
    images = (target["maps"] or {}).get(CORECLR, [])
    if len(images) != 1 or not images[0]["sha256"]:
        return None, set()
    endpoints = target["endpoints"]
    roles = {
        role
        for role in ("startup", "continue")
        if isinstance(endpoint := endpoints.get(role), dict) and endpoint["targetMapped"] is True
    }
    if all(isinstance(endpoints.get(role), dict) for role in ("in", "out")):
        roles.add("pipe-pair")
    return images[0]["sha256"], roles


def classify(native, stock):
    if (
        not native.get("reproduced")
        or stock.get("accepted") is None
        or not all(arm.get("cleanup", {}).get("confirmed") for arm in (native, stock))
    ):
        return "inconclusive"
    if native.get("fixture") != stock.get("fixture") or any(
        arm.get("ambiguousTargets") for arm in (native, stock)
    ):
        return "inconclusive"
    targets = [
        [
            target
            for row in arm["samples"]
            if row["processes"]["pending"]
            and (target := row["processes"]["target"])
            and target["image"]
            and Path(target["image"]).name != HELPER
        ]
        for arm in (native, stock)
    ]
    if not all(targets):
        return "inconclusive"
    native_target, stock_target = (side[-1] for side in targets)
    stock_runtime = [runtime_bound(target) for target in targets[1]]
    native_runtime = [runtime_bound(target) for target in targets[0]]
    if any(
        left and left == right and left_roles & right_roles
        for left, left_roles in native_runtime
        for right, right_roles in stock_runtime
    ):
        return "inspect-attachment"
    for key in ("image", "argv", "cwd", "environment"):
        left, right = native_target[key], stock_target[key]
        if key == "environment" and left is not None and right is not None:
            left, right = (
                {k: v for k, v in env.items() if k != ENTRY_RECEIPT} for env in (left, right)
            )
        if left is not None and right is not None and left != right:
            return "inspect-launch-input-or-early-exit"
    native_ids, stock_ids = (
        {digest for digest, _ in side if digest} for side in (native_runtime, stock_runtime)
    )
    # The configuration round trip starts after the MCP request. An exit at or
    # after this lower bound may be cleanup following the stock refusal.
    exit_ms, wait_ms = native.get("targetExitMs"), native.get("configurationWaitMs")
    early_exit = exit_ms is not None and wait_ms is not None and exit_ms < wait_ms
    if stock_ids and (
        (native_ids and native_ids.isdisjoint(stock_ids))
        or (
            early_exit
            and not native_ids
            and any(target["maps"] is not None for target in targets[0])
        )
    ):
        return "inspect-launch-input-or-early-exit"
    return "inconclusive"


async def capture(package, failure):
    root = admit(PLATFORM)
    require_dispatch(os.environ, json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes()))
    require(os.getuid() == os.geteuid() != 0, "requires an unprivileged observer")
    run("git", "diff", "--quiet", SOURCE, "--", str(FIXTURE), str(PIN))
    root.mkdir(mode=0o700)
    evidence = root / "evidence"
    evidence.mkdir()
    record = {
        "diagnostic": True,
        "productStatus": "NOT_QUALIFIED",
        "verdict": "inconclusive",
        "platform": PLATFORM,
        "original": ORIGINAL,
        "runId": int(os.environ["GITHUB_RUN_ID"]),
        "attempt": 1,
        "sourceSha": os.environ["GITHUB_SHA"],
    }
    try:
        host = unpack_original(package, failure, root, record.setdefault("installed", {}))
        adapter = stock(root, record.setdefault("stock", {}))
        sdk_path = shutil.which("dotnet")
        if sdk_path is None:
            raise ValueError("missing dotnet SDK")
        sdk = Path(sdk_path).resolve(strict=True)
        program, sources = build_fixture(REPO, root / "fixture")
        record["fixtureSources"] = sources
        save(
            program.parents[3] / ".netcoredbg-mcp.launch.json",
            {
                "defaultProfile": "install",
                "profiles": {"install": {"env": {PROFILE: "from-profile"}}},
            },
        )
        env = private_env(root, PLATFORM, sdk, host, True)
        env["NETCOREDBG_PATH"] = str(adapter)
        native, direct = {}, {}
        record.update(native=native, directStock=direct)
        await capture_arm(True, host, adapter, program, env, native)
        if native["cleanup"].get("exitCode") is not None and all(
            native["cleanup"][key] is not False for key in ("adapterExited", "targetExited")
        ):
            await capture_arm(False, host, adapter, program, env, direct)
        record["verdict"] = classify(native, direct)
    finally:
        save(evidence / "observation.json", record)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("package_archive", type=Path)
    parser.add_argument("failure_archive", type=Path)
    args = parser.parse_args()
    asyncio.run(capture(args.package_archive, args.failure_archive))
