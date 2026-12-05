"""NCD-037 hosted stock attach transport diagnostic, not product qualification."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import signal
import stat
import sys
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import psutil

from . import native_installed_pair as pair
from .installed_reference_consumer import require
from .native_lifecycle_driver import build_fixture
from .native_lifecycle_launch import sample_sibling
from .stock_dap_client import StockDapClient

PLATFORM = "linux-x64"
RUNTIME = "8.0.34"
JOURNEY = "linux-clr-transport"
EXIT_TIMEOUT = 8


def proc_birth(text: str, pid: int) -> tuple[int, int]:
    head, delimiter, tail = text.rpartition(") ")
    fields = tail.split()
    require(bool(delimiter) and head.startswith(f"{pid} (") and len(fields) >= 20,
            f"Invalid /proc/{pid}/stat record")
    require(fields[0] not in ("Z", "X", "x") and int(fields[19]) > 0,
            f"PID {pid} has no live kernel birth")
    return int(fields[1]), int(fields[19])


def child_identity(process: asyncio.subprocess.Process) -> dict:
    pid = process.pid
    proc = Path(f"/proc/{pid}")
    require(process.returncode is None, f"Owned PID {pid} already exited")
    parent, ticks = proc_birth((proc / "stat").read_text(), pid)
    uid_row = next(row.split()[1:] for row in (proc / "status").read_text().splitlines()
                   if row.startswith("Uid:"))
    uid = os.geteuid()
    require(parent == os.getpid() and uid_row == [str(uid)] * 4,
            f"PID {pid} is not the same-UID direct child of this driver")
    require(proc_birth((proc / "stat").read_text(), pid) == (parent, ticks),
            f"PID {pid} changed while checking its UID")
    return {"pid": pid, "parent": parent, "uid": uid, "startTicks": ticks}


def pin_child(process: asyncio.subprocess.Process) -> tuple[dict, int]:
    identity = child_identity(process)
    # This descriptor is for owned cleanup only. Stock DAP still receives the numeric PID.
    fd = os.pidfd_open(process.pid)
    try:
        require(child_identity(process) == identity, "Child birth changed while obtaining its cleanup handle")
    except BaseException:
        os.close(fd)
        raise
    return identity, fd


def pipe_names(target: dict) -> tuple[str, str]:
    prefix = f"clr-debug-pipe-{target['pid']}-{target['startTicks']}"
    return f"{prefix}-in", f"{prefix}-out"


@contextmanager
def private_dir(path: Path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        require(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700,
                f"Not an owned private directory: {path}")
        yield fd
    finally:
        os.close(fd)


def fifo_info(info: os.stat_result, name: str, device: int) -> dict:
    require(stat.S_ISFIFO(info.st_mode), f"Expected a FIFO at exact name {name}")
    require(info.st_uid == os.geteuid() and info.st_dev == device and info.st_ino > 0,
            f"Wrong UID/device/inode at exact FIFO name {name}")
    return {"type": "fifo", "uid": info.st_uid, "device": info.st_dev,
            "inode": info.st_ino, "mode": oct(stat.S_IMODE(info.st_mode))}


def observe_pair(directory: int, names: tuple[str, str], result: dict) -> None:
    device = os.fstat(directory).st_dev
    for name in names:
        result[name] = fifo_info(os.lstat(name, dir_fd=directory), name, device)
    require(result[names[0]]["inode"] != result[names[1]]["inode"],
            "Both exact CLR names resolve to the same FIFO")


def link_original_pair(source: Path, dest: Path, names: tuple[str, str], original: dict, links: dict) -> None:
    with private_dir(source) as source_fd, private_dir(dest) as dest_fd:
        require(not os.listdir(dest_fd), "The adapter TMPDIR was not empty before linking")
        require(os.fstat(source_fd).st_dev == os.fstat(dest_fd).st_dev,
                "Target and adapter TMPDIR do not share a filesystem")
        current: dict = {}
        observe_pair(source_fd, names, current)
        require(current == original, "The target FIFO identities changed before linking")
        for name in names:
            os.link(name, name, src_dir_fd=source_fd, dst_dir_fd=dest_fd, follow_symlinks=False)
        verify_linked_pair(source_fd, dest_fd, names, original, links)


def verify_linked_pair(source: int, dest: int, names: tuple[str, str], original: dict, links: dict) -> None:
    require(set(os.listdir(dest)) == set(names), "Adapter TMPDIR contains more than the two original names")
    current: dict = {}
    observe_pair(source, names, current)
    observe_pair(dest, names, links)
    require(current == links == original, "Linked or target FIFO no longer has its original identity")


def runtime_prerequisites(dotnet: Path, target: dict, temp: Path, record: dict) -> None:
    runtime = dotnet.parent / "shared" / "Microsoft.NETCore.App" / RUNTIME
    coreclr = runtime / "libcoreclr.so"
    with Path(f"/proc/{target['pid']}/maps").open() as maps:
        loaded = set()
        for line in maps:
            fields = line.rstrip().split(maxsplit=5)
            if len(fields) == 6 and Path(fields[5]).name == coreclr.name:
                loaded.add(fields[5])
    record["mappedCoreCLR"] = sorted(loaded)
    require(loaded == {str(coreclr)}, f"The fixture did not load exactly {coreclr}")
    record["runtimeFiles"] = {name: (runtime / name).is_file() for name in
                              ("libcoreclr.so", "libmscordbi.so", "libmscordaccore.so")}
    socket = temp / f"dotnet-diagnostic-{target['pid']}-{target['startTicks']}-socket"
    record["diagnosticsSocket"] = {"name": socket.name, "linked": False}
    try:
        info = socket.lstat()
    except FileNotFoundError:
        record["diagnosticsSocket"]["present"] = False
    else:
        record["diagnosticsSocket"].update(present=True, isSocket=stat.S_ISSOCK(info.st_mode),
                                           uid=info.st_uid, device=info.st_dev, inode=info.st_ino)


def open_original_fifos(adapter: dict, original: dict) -> dict:
    matches: dict = {}
    directory = Path(f"/proc/{adapter['pid']}/fd")
    for fd in directory.iterdir():
        try:
            info = fd.stat()
        except FileNotFoundError:
            continue
        if not stat.S_ISFIFO(info.st_mode):
            continue
        for name, endpoint in original.items():
            if (info.st_uid, info.st_dev, info.st_ino) == (endpoint["uid"], endpoint["device"], endpoint["inode"]):
                matches.setdefault(name, []).append(int(fd.name))
    return {name: sorted(fds) for name, fds in matches.items()}


async def dap_call(client: StockDapClient, trace: dict, command: str, arguments: dict) -> dict:
    seq = len(trace["requests"]) + 1
    request = {"seq": seq, "type": "request", "command": command, "arguments": arguments}
    trace["requests"].append(request)
    try:
        async with asyncio.timeout(18 if command == "configurationDone" else 8):
            await client.send(request)
            while len(trace["frames"]) < 128:
                frame = await client.read_frame()
                trace["frames"].append(frame)
                if frame.get("type") == "event":
                    continue
                require(frame.get("type") == "response" and frame.get("request_seq") == seq
                        and frame.get("command") == command and type(frame.get("success")) is bool,
                        f"Unexpected DAP frame while waiting for {command} request {seq}")
                return frame
    except TimeoutError as error:
        raise ValueError(f"Timed out waiting for DAP {command} request {seq}") from error
    raise ValueError(f"DAP {command} request {seq} exceeded its frame bound")


async def reap(process: asyncio.subprocess.Process, pidfd: int | None, result: dict, drain=None) -> None:
    result["forced"] = False

    async def settle():
        if drain is not None:
            await drain()
        await process.wait()

    try:
        await asyncio.wait_for(settle(), EXIT_TIMEOUT)
    except TimeoutError:
        if process.returncode is None:
            require(pidfd is not None, "Exit is unconfirmed and no original child cleanup handle was retained")
            try:
                signal.pidfd_send_signal(pidfd, signal.SIGKILL)
                result["forced"] = True
            except ProcessLookupError:
                pass
        await asyncio.wait_for(settle(), EXIT_TIMEOUT)
    finally:
        result["exitCode"] = process.returncode
        if pidfd is not None:
            os.close(pidfd)


def failure(record: dict, error: Exception) -> None:
    record.setdefault("firstFailure", {"phase": record["phase"], "type": type(error).__name__,
                                       "message": str(error)})


async def run_adapter(adapter, dotnet, cwd, temp, output, record, before_attach, sample,
                      original, *, control):
    output.mkdir()
    env = pair.environment(cwd, dotnet, adapter)
    env.update(TMPDIR=str(temp), TMP=str(temp), TEMP=str(temp))
    record.update(phase="adapter-spawn", tmpdir=str(temp), argv=[str(adapter), "--interpreter=vscode"],
                  requests=[], frames=[], cleanup={})
    with (output / "stderr.log").open("xb") as stderr, (output / "sent.dap").open("xb") as sent, \
            (output / "received.dap").open("xb") as received:
        process = await asyncio.create_subprocess_exec(
            *record["argv"], env=env, cwd=cwd, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=stderr)
        client = StockDapClient(process, sent=sent, received=received)

        async def drain():
            while chunk := await client.source.read(65536):
                remaining = 16 * 1024 * 1024 - received.tell()
                if remaining > 0:
                    received.write(chunk[:remaining])
                if len(chunk) > remaining:
                    record["cleanup"]["wireTruncated"] = True

        pidfd = None
        try:
            record["adapter"], pidfd = pin_child(process)
            record["phase"] = "initialize"
            initialized = await dap_call(client, record, "initialize", {
                "adapterID": "coreclr", "linesStartAt1": True, "columnsStartAt1": True, "pathFormat": "path",
            })
            require(initialized["success"], f"Stock initialize refused: {initialized}")
            record["phase"] = "before-attach"
            target = before_attach()
            record["attachTarget"] = target
            record["phase"] = "attach"
            reply = await dap_call(client, record, "attach", {"processId": target["pid"]})
            if reply["success"]:
                record["phase"] = "configurationDone"
                reply = await dap_call(client, record, "configurationDone", {})
            if not reply["success"]:
                record["attachRefusal"] = reply
                if not control:
                    failure(record, ValueError(f"Stock {reply['command']} refused: {reply}"))
                return
            record["phase"] = "managed-attach-sample"
            for _ in range(5):
                record["duringAttach"] = await sample()
                require(not control, "Empty TMPDIR unexpectedly received successful stock attach/configuration replies")
                if record["duringAttach"]["debuggerAttached"] is True:
                    break
            else:
                raise ValueError("Stock DAP acknowledged attach but the original fixture kept reporting Debugger.IsAttached=false")
            record["phase"] = "adapter-open-fifos"
            require(child_identity(process) == record["adapter"], "Adapter birth changed before checking its FIFO descriptors")
            record["openOriginalFifos"] = open_original_fifos(record["adapter"], original)
            require(child_identity(process) == record["adapter"], "Adapter birth changed while checking its FIFO descriptors")
            require(set(record["openOriginalFifos"]) == set(original),
                    "Stock adapter did not hold both original FIFO inodes in its descriptors")
        except Exception as error:
            failure(record, error)
        finally:
            try:
                if process.returncode is None and record.get("duringAttach", {}).get("debuggerAttached") is True:
                    record["phase"] = "disconnect"
                    stopped = await dap_call(client, record, "disconnect", {"terminateDebuggee": False})
                    require(stopped["success"], f"Stock passive disconnect refused: {stopped}")
            except Exception as error:
                failure(record, error)
            finally:
                record["phase"] = "adapter-eof"
                client.sink.close()
                try:
                    await reap(process, pidfd, record["cleanup"], drain)
                    require(record["cleanup"] == {"forced": False, "exitCode": 0},
                            f"Stock adapter did not exit naturally with complete wire: {record['cleanup']}")
                except Exception as error:
                    failure(record, error)


async def check_passive_detach(sample, attached: dict, result: list[dict]) -> None:
    # The caller has drained the adapter; every sample is a new exchange with the same target.
    previous = attached
    for _ in range(5):
        current = await sample()
        result.append(current)
        require(current["pid"] == attached["pid"] and current["startedUnixMs"] == attached["startedUnixMs"] and
                current["sequence"] == previous["sequence"] + 1,
                "Passive stop did not observe a fresh response from the original fixture")
        if current["debuggerAttached"] is False:
            return
        previous = current
    raise ValueError("Stock disconnect and adapter exit did not clear Debugger.IsAttached on the original fixture")


async def probe(dotnet: Path, program: Path, adapter: Path, root: Path, archive: Path, record: dict,
                *, check_detach: bool = False):
    target_tmp, oracle, empty, linked = (root / name for name in ("t", "o", "c", "d"))
    for path in (target_tmp, oracle, linked) if check_detach else (target_tmp, oracle, empty, linked):
        path.mkdir(mode=0o700)
    longest_socket = target_tmp / "dotnet-diagnostic-2147483647-18446744073709551615-socket"
    require(len(os.fsencode(longest_socket)) < 108, "Private TMPDIR exceeds the Linux CLR socket path budget")
    env = pair.environment(root, dotnet, adapter)
    env.update(TMPDIR=str(target_tmp), TMP=str(target_tmp), TEMP=str(target_tmp),
               NCD037_ATTACH_ORACLE_DIR=str(oracle))
    argv = [str(dotnet), "exec", "--fx-version", RUNTIME, str(program)]
    record.update(phase="fixture-spawn", targetArgv=argv, targetTmpdir=str(target_tmp), samples=[],
                  originalFifos={}, fixtureCleanup={})
    with (archive / "fixture.stdout").open("xb") as stdout, (archive / "fixture.stderr").open("xb") as stderr:
        target = await asyncio.create_subprocess_exec(*argv, cwd=root, env=env, stdin=asyncio.subprocess.DEVNULL,
                                                      stdout=stdout, stderr=stderr)
        pidfd = None
        try:
            record["phase"] = "fixture-identity"
            identity, pidfd = pin_child(target)
            incarnation = (target.pid, psutil.Process(target.pid).create_time())
            record["target"] = {**identity, "startedUnixSeconds": incarnation[1]}

            def same_child():
                require(child_identity(target) == identity, "The exact fixture PID/kernel birth changed")
                return identity

            next_sample = 0

            async def sample():
                nonlocal next_sample
                same_child()
                next_sample += 1
                data = await sample_sibling(oracle, next_sample, incarnation)
                same_child()
                record["samples"].append(data)
                require(type(data.get("debuggerAttached")) is bool, "Malformed fixture managed state")
                return data

            record["phase"] = "fixture-unattached"
            require((await sample())["debuggerAttached"] is False, "The owned fixture began attached")
            record["phase"] = "target-runtime-prerequisites"
            runtime_prerequisites(dotnet, identity, target_tmp, record)
            names = pipe_names(identity)
            record["expectedFifoNames"] = list(names)
            record["phase"] = "target-original-fifos"
            original = record["originalFifos"]
            with private_dir(target_tmp) as source:
                observe_pair(source, names, original)

            if not check_detach:
                record["phase"] = "empty-control"
                control: dict = {}
                record["control"] = control

                def before_control():
                    with private_dir(empty) as dest, private_dir(target_tmp) as source:
                        control["entriesBeforeAttach"] = sorted(os.listdir(dest))
                        require(not control["entriesBeforeAttach"], "Control TMPDIR is not empty")
                        current: dict = {}
                        observe_pair(source, names, current)
                        require(current == original, "Target FIFO identities changed before empty control")
                    return same_child()

                await run_adapter(adapter, dotnet, root, empty, archive / "empty", control,
                                  before_control, sample, original, control=True)
                if "firstFailure" in control:
                    record["firstFailure"] = {"leg": "empty-control", **control["firstFailure"]}
                    return
                require("attachRefusal" in control,
                        "Empty control did not produce a correlated stock attach/configuration refusal")
                control["afterAdapterExit"] = await sample()
                require(control["afterAdapterExit"]["debuggerAttached"] is False,
                        "The same fixture did not remain unattached after the empty control")

            record["phase"] = "link-original-fifos"
            transport: dict = {"linkedFifos": {}}
            record["linked"] = transport
            link_original_pair(target_tmp, linked, names, original, transport["linkedFifos"])

            def before_linked():
                with private_dir(target_tmp) as source, private_dir(linked) as dest:
                    rechecked: dict = {}
                    verify_linked_pair(source, dest, names, original, rechecked)
                    transport["recheckedBeforeAttach"] = rechecked
                return same_child()

            record["phase"] = "linked-attach"
            await run_adapter(adapter, dotnet, root, linked, archive / "linked", transport,
                              before_linked, sample, original, control=False)
            if "firstFailure" in transport:
                record["firstFailure"] = {"leg": "linked-attach", **transport["firstFailure"]}
                return
            require(transport.get("duringAttach", {}).get("debuggerAttached") is True,
                    "Linked attach did not prove Debugger.IsAttached on the original fixture")
            if check_detach:
                record["phase"] = "managed-detach-sample"
                transport["afterAdapterExit"] = []
                await check_passive_detach(sample, transport["duringAttach"], transport["afterAdapterExit"])
        except Exception as error:
            failure(record, error)
        finally:
            record["phase"] = "fixture-finish"
            try:
                (oracle / "finish").touch(exist_ok=False)
            finally:
                try:
                    await reap(target, pidfd, record["fixtureCleanup"])
                    require(record["fixtureCleanup"] == {"forced": False, "exitCode": 0},
                            f"Original fixture did not exit normally: {record['fixtureCleanup']}")
                finally:
                    shutil.copytree(oracle, archive / "fixture-witness")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--journey", required=True, choices=(JOURNEY, "linux-clr-detach"))
    parser.add_argument("--platform", required=True, choices=(PLATFORM,))
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--run-id", required=True, type=int)
    parser.add_argument("--attempt", required=True, type=int)
    args = parser.parse_args()
    checkout = Path(__file__).resolve().parent.parent
    stamp = pair.admission("NCD-037", args.platform, checkout, args.source_sha,
                           run_id=args.run_id, attempt=args.attempt, owned_children=1)
    require(os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch", "Explicit hosted dispatch is required")
    require(os.getuid() == os.geteuid() != 0, "This diagnostic requires an unprivileged Linux runner")
    archive = pair.owned_evidence("037-clr", args.platform, args.run_id, args.attempt)
    archive.mkdir(mode=0o700)
    check_detach = args.journey == "linux-clr-detach"
    claim = "stock-passive-detach-only" if check_detach else "stock-transport-choice-only"
    record = {**stamp, "journey": args.journey, "claim": claim, "phase": "scratch",
              "stockRelease": pair.STOCK_RELEASE, "stockArchiveSha256": pair.STOCK[PLATFORM][1],
              "runtimeVersion": RUNTIME}
    try:
        with TemporaryDirectory(prefix="n7-", dir=pair.runner_temp()) as scratch:
            root = Path(scratch)
            record["phase"] = "stock-adapter-provision"
            adapter = pair.stock_adapter(PLATFORM, root)
            record["stockAdapterSha256"] = pair.sha256(adapter)
            shim = adapter.with_name("libdbgshim.so")
            record["adjacentDbgShim"] = {"path": str(shim), "present": shim.is_file()}
            if shim.is_file():
                record["adjacentDbgShim"]["sha256"] = pair.sha256(shim)
            dotnet = pair.dotnet_host()
            require(dotnet is not None, "The pinned SDK host was not found")
            record["phase"] = "fixture-build"
            program, sources = build_fixture(checkout, root / "f")
            record.update(fixtureSources=sources, fixtureAssemblySha256=pair.sha256(program))
            asyncio.run(probe(dotnet, program, adapter, root, archive, record, check_detach=check_detach))
        record["scratchRemoved"] = not root.exists()
        require(record["scratchRemoved"], "The probe scratch directory still exists after cleanup")
    except Exception as error:
        failure(record, error)
    finally:
        record["complete"] = "firstFailure" not in record and record.get("scratchRemoved") is True
        pair.save(archive / "summary.json", record)
    if not record["complete"]:
        print(json.dumps(record["firstFailure"]), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
