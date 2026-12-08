"""NCD-044 hosted stock launch discriminator. Never produces a qualification receipt."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import select
import signal
import socket
import stat
import struct
import sys
import uuid
from array import array
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

import psutil

from . import native_installed_pair as pair
from .installed_reference_consumer import require
from .native_lifecycle_driver import build_fixture
from .native_linux_clr_attach import RUNTIME, fifo_info, pipe_names, private_dir, proc_birth
from .stock_dap_client import StockDapClient

PLATFORM = "linux-x64"
LABEL = "044-exec"
RENDEZVOUS = "NCD044_EXEC_SOCKET"
ARGS = ("ncd037-arg-alpha", "ncd037 arg beta")
FACTS = {"NCD037_ENV_A": "exec-launch", "NCD037_ENV_B": "value with spaces", "NCD037_ENV_C": ""}
READY = "NATIVE_PAUSE_READY"
FACTS_PREFIX = "NCD037_FACTS "


def identity(pid: int) -> dict:
    proc = Path(f"/proc/{pid}")
    parent, ticks = proc_birth((proc / "stat").read_text(), pid)
    image = str((proc / "exe").readlink())
    require(proc_birth((proc / "stat").read_text(), pid) == (parent, ticks),
            "Process birth changed during the image observation")
    return {"pid": pid, "parent": parent, "startTicks": ticks, "image": image}


def pidfd_matches(fd: int, pid: int) -> bool:
    link = Path(f"/proc/self/fd/{fd}").readlink()
    info = Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines()
    return str(link) == "anon_inode:[pidfd]" and f"Pid:\t{pid}" in info and not exited(fd)


def exited(fd: int) -> bool:
    poll = select.poll()
    poll.register(fd, select.POLLIN)
    return any(flags & select.POLLIN for _, flags in poll.poll(0))


def same_birth(before: dict, after: dict) -> bool:
    return all(before[key] == after[key] for key in ("pid", "parent", "startTicks"))


def group_members(group: int) -> list[int]:
    members = []
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            fields = stat.read_text(errors="replace").rpartition(") ")[2].split()
            if len(fields) >= 3 and int(fields[2]) == group:
                members.append(int(stat.parent.name))
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
    return sorted(members)


async def until(observe):
    while not (value := observe()):
        await asyncio.sleep(0.01)
    return value


async def take_pidfd(listener: socket.socket, bootstrap: Path, adapter: dict, record: dict) -> int:
    loop = asyncio.get_running_loop()
    peer, _ = await loop.sock_accept(listener)
    with peer, ExitStack() as received:
        peer.setblocking(False)
        credentials = peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        pid, uid, gid = struct.unpack("3i", credentials)
        record["peer"] = {"pid": pid, "uid": uid, "gid": gid}
        payload, rights, flags, _ = await until_recvmsg(peer)
        descriptors = []
        for level, kind, data in rights:
            if (level, kind) == (socket.SOL_SOCKET, socket.SCM_RIGHTS):
                fds = array("i")
                fds.frombytes(data[:len(data) - len(data) % fds.itemsize])
                for fd in fds:
                    received.callback(os.close, fd)
                    descriptors.append(fd)
        require(payload == b"P" and not flags & (socket.MSG_CTRUNC | socket.MSG_TRUNC)
                and len(rights) == len(descriptors) == 1, "Invalid one-descriptor handoff")
        fd, = descriptors
        before = identity(pid)
        record["beforeExec"] = before
        require(uid == os.geteuid() and gid == os.getegid() and before["parent"] == adapter["pid"]
                and identity(adapter["pid"]) == adapter and before["image"] == str(bootstrap)
                and pidfd_matches(fd, pid), "Peer and pidfd do not identify the owned bootstrap")
        await loop.sock_sendall(peer, b"A")
        received.pop_all()
        record["handoffAcknowledged"] = True
        return fd


async def until_recvmsg(peer: socket.socket):
    while True:
        try:
            return peer.recvmsg(1, socket.CMSG_SPACE(array("i").itemsize), socket.MSG_CMSG_CLOEXEC)
        except BlockingIOError:
            await asyncio.sleep(0.01)


def send_exec_recipe(peer: socket.socket, argv0: str, *descriptors: int) -> None:
    packet = b"M2" + os.fsencode(argv0)
    rights = [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array("i", descriptors))] if descriptors else []
    require(peer.sendmsg([packet], rights) == len(packet), "Incomplete executable recipe")


class Wire:
    def __init__(self, client: StockDapClient, record: dict):
        self.client = client
        self.record = record
        self.frames = record["frames"]

    async def collect(self):
        try:
            while len(self.frames) < 256:
                frame = await self.client.read_frame()
                require(isinstance(frame, dict), "Stock DAP frame is not an envelope")
                self.frames.append(frame)
            self.record["wireError"] = "Stock DAP exceeded the frame bound"
        except asyncio.IncompleteReadError as error:
            self.record["dapEof"] = not error.partial and error.expected is None
            if not self.record["dapEof"]:
                self.record["wireError"] = "DAP closed in a frame"
        except (ValueError, OSError, asyncio.LimitOverrunError) as error:
            self.record["wireError"] = f"{type(error).__name__}: {error}"

    async def send(self, command: str, **arguments) -> dict:
        seq = len(self.record["requests"]) + 1
        request = {"seq": seq, "type": "request", "command": command, "arguments": arguments}
        self.record["requests"].append(request)
        await self.client.send(request)
        return request

    async def wait(self, predicate):
        def observe():
            result = next((frame for frame in self.frames if predicate(frame)), None)
            if result is None:
                require(not self.record.get("dapEof") and "wireError" not in self.record,
                        "DAP stream ended before the required frame")
            return result
        return await until(observe)

    async def response(self, request: dict) -> dict:
        reply = await self.wait(lambda f: f.get("type") == "response" and f.get("request_seq") == request["seq"])
        require(reply.get("command") == request["command"] and reply.get("success") is True,
                f"Stock {request['command']} did not succeed: {reply}")
        return reply

    async def call(self, command: str, **arguments) -> dict:
        return await self.response(await self.send(command, **arguments))

    async def event(self, name: str) -> dict:
        return await self.wait(lambda f: f.get("type") == "event" and f.get("event") == name)


def stdout(frames: list[dict]) -> str:
    return "".join(body["output"] for f in frames if f.get("type") == "event" and f.get("event") == "output"
                   if isinstance(body := f.get("body"), dict) and body.get("category") == "stdout"
                   and isinstance(body.get("output"), str))


def fixture_facts(text: str) -> dict | None:
    lines = [line for line in text.splitlines(keepends=True)
             if line.startswith(FACTS_PREFIX) and line.endswith("\n")]
    require(len(lines) <= 1, "Fixture emitted multiple facts records")
    return json.loads(lines[0][len(FACTS_PREFIX):]) if lines else None


def validate_effect(facts: dict, receipt: dict, nonce: str, pid: int, cwd: Path, program: Path) -> None:
    require(facts["generation"] == receipt["token"] == nonce and facts["pid"] == receipt["pid"] == pid,
            "The fixture output and entry file do not identify the original launch")
    require(facts["cwd"] == str(cwd) and facts["argv"] == [str(program), *ARGS]
            and facts["env"] == FACTS and facts["inheritedEnvironmentAbsent"] is True,
            "The original fixture did not observe the expected cwd, arguments and environment")
    require(facts["startedUnixMs"] > 0 and receipt["writerStartUnixTicks"] // 10_000 == facts["startedUnixMs"],
            "The entry file and fixture output disagree on birth")


def observe_image(pid: int, image: Path) -> dict | None:
    try:
        actual = identity(pid)
        return actual if actual["image"] == str(image) else None
    except (FileNotFoundError, ProcessLookupError):
        return None


def retire_proxy_fifos(temp: Path, directory: int, original: dict, cleanup: dict) -> None:
    scratch = os.fstat(directory)
    require(os.path.samestat(scratch, temp.lstat()) and scratch.st_uid == os.geteuid()
            and scratch.st_mode == stat.S_IFDIR | 0o700, "The original private TMPDIR changed")
    entries = cleanup["tempEntriesBeforeProxyFifoCleanup"] = sorted(os.listdir(directory))
    if not entries:
        return
    names = pipe_names(original)
    require(set(entries) == set(names), "Private TMPDIR contains more or less than the exact proxy FIFO pair")
    evidence = cleanup["proxyFifos"] = {}
    for name in names:
        info = os.lstat(name, dir_fd=directory)
        evidence[name] = fifo_info(info, name, scratch.st_dev) | {"links": info.st_nlink}
        require(stat.S_IMODE(info.st_mode) in (0o600, 0o700) and info.st_nlink == 1,
                f"Not a private single-link FIFO: {name}")
    require(evidence[names[0]]["inode"] != evidence[names[1]]["inode"],
            "The two proxy FIFO names do not have independent identities")
    removed = cleanup["removedProxyFifos"] = []
    for name in names:
        os.unlink(name, dir_fd=directory)
        removed.append(name)


async def close_arm(process, control: int, wire: Wire, reader: asyncio.Task, proxy_fd, target_fd, adapter_fd,
                    temp: Path, directory: int, record: dict) -> None:
    cleanup: dict = {"forced": False}
    record["cleanup"] = cleanup
    try:
        async with asyncio.timeout(8):
            await wire.call("disconnect", terminateDebuggee=True)
            wire.client.sink.close()
            require(target_fd is not None and adapter_fd is not None and proxy_fd is not None
                    and "proxy" in record and ("atEntry" in record or record.get("sameProcessExec") is True),
                    "Cannot confirm the original processes before proxy control")
            await until(lambda: exited(target_fd) and exited(adapter_fd) and group_members(process.pid) == [process.pid])
            require(pidfd_matches(proxy_fd, process.pid), "The original proxy exited before control")
            require(not reader.done(), "Stock DAP ended before normal proxy control")
            cleanup.update(targetExitedBeforeProxyControl=True, adapterExitedBeforeProxyControl=True,
                           groupBeforeProxyControl=[process.pid])
            # The proxy holds DAP stdout until the normal byte makes it SIGKILL its group.
            require(os.write(control, b"\x01") == 1, "The proxy did not receive the complete control byte")
            await process.wait()
            require(process.returncode == -signal.SIGKILL and exited(proxy_fd), "The original proxy did not exit on control")
            await asyncio.shield(reader)
            require(record.get("dapEof") is True and "wireError" not in record,
                    "Stock DAP did not end on a complete frame boundary")
    except Exception as error:
        cleanup["error"] = describe(error)
        cleanup["forced"] = True
        wire.client.sink.close()
        try:
            if target_fd is not None and not exited(target_fd):
                signal.pidfd_send_signal(target_fd, signal.SIGKILL)
        except ProcessLookupError:
            pass
    finally:
        os.close(control)
        try:
            async with asyncio.timeout(8):
                await process.wait()
                await asyncio.shield(reader)
                await until(lambda: not group_members(process.pid))
        except TimeoutError:
            cleanup["forced"] = True
            cleanup.setdefault("error", "Owned proxy or DAP stream did not drain after closing control")
            try:
                if proxy_fd is not None and not exited(proxy_fd):
                    if os.getpgid(process.pid) == process.pid and not exited(proxy_fd):
                        os.killpg(process.pid, signal.SIGKILL)
                    else:
                        signal.pidfd_send_signal(proxy_fd, signal.SIGKILL)
                if adapter_fd is not None and not exited(adapter_fd):
                    signal.pidfd_send_signal(adapter_fd, signal.SIGKILL)
            except ProcessLookupError:
                pass
            if not reader.done():
                reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
            try:
                await asyncio.wait_for(process.wait(), 2)
            except TimeoutError:
                cleanup["proxyStillLive"] = True
        cleanup.update(proxyExit=process.returncode, remaining=group_members(process.pid),
                       targetExited=target_fd is not None and exited(target_fd),
                       adapterExited=adapter_fd is not None and exited(adapter_fd))
        try:
            if not cleanup["forced"] and not cleanup["remaining"]:
                # SIGKILL cannot run the original proxy's CLR shutdown handlers.
                retire_proxy_fifos(temp, directory, record["proxy"], cleanup)
        except Exception as error:
            cleanup["error"] = describe(error)
            raise
        finally:
            cleanup["tempEntries"] = sorted(os.listdir(directory))
        require(not cleanup["forced"] and not cleanup["remaining"] and not cleanup["tempEntries"],
                "Non-natural teardown or residual CLR/rendezvous endpoints")


def describe(error: Exception) -> str:
    return f"{type(error).__name__}: {error}".rstrip(": ")


async def arm(name: str, proxy: Path, adapter: Path, dotnet: Path, program: Path,
              bootstrap: Path, cwd: Path, temp: Path, archive: Path, nonce: str, *, safe=True) -> dict:
    output = archive / name
    output.mkdir()
    record = {"frames": [], "requests": []}
    socket_path = temp / "h"
    receipt = cwd / f".ncd-entry-{nonce}.json"
    environment = pair.environment(cwd, proxy, adapter)
    # The default EventPipe socket can outlive a killed process. Neither arm uses
    # that service; the independent CLR debugger transport stays enabled.
    environment.update(TMPDIR=str(temp), TMP=str(temp), TEMP=str(temp),
                       DOTNET_EnableDiagnostics="1", DOTNET_EnableDiagnostics_IPC="0")
    launch_env = {**FACTS, "NCD037_FACTS": nonce, "NCD_INSTALL_ENTRY_RECEIPT": nonce}
    target_argv = [str(dotnet), "exec", "--fx-version", RUNTIME, str(program), *ARGS]
    is_bootstrap = name == "bootstrap"
    stage = "arm-prerequisites"
    with ExitStack() as resources:
        stderr, sent, received = (resources.enter_context((output / file).open("xb"))
                                  for file in ("stderr.log", "sent.dap", "received.dap"))
        try:
            require(safe, "The preceding arm did not leave safe private scratch")
            directory = resources.enter_context(private_dir(temp))
            require(not os.listdir(directory) and not receipt.exists(), "The preceding arm left launch residue")
            if is_bootstrap:
                listener = resources.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET))
                listener.setblocking(False)
                listener.bind(str(socket_path))
                listener.listen(1)
                launch_env[RENDEZVOUS] = str(socket_path)
            stage = "proxy-start"
            control_read, control_write = os.pipe()
            try:
                process = await asyncio.create_subprocess_exec(
                    str(proxy), "--unix-process-group-proxy", str(adapter), str(control_read),
                    pass_fds=(control_read,), cwd=cwd, env=environment,
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=stderr)
            except BaseException:
                os.close(control_write)
                raise
            finally:
                os.close(control_read)
            wire = Wire(StockDapClient(process, sent=sent, received=received), record)
            reader = asyncio.create_task(wire.collect())
            proxy_fd = target_fd = adapter_fd = None
            try:
                proxy_fd = os.pidfd_open(process.pid)
                resources.callback(os.close, proxy_fd)
                require(pidfd_matches(proxy_fd, process.pid), "The proxy exited before ownership was established")
                async with asyncio.timeout(10):
                    def adapter_child():
                        require(process.returncode is None, "Proxy exited during startup")
                        return next((child for p in psutil.Process(process.pid).children()
                                     if (child := observe_image(p.pid, adapter)) is not None), None)

                    owned_adapter = await until(adapter_child)
                    adapter_fd = os.pidfd_open(owned_adapter["pid"])
                    resources.callback(os.close, adapter_fd)
                    require(pidfd_matches(adapter_fd, owned_adapter["pid"])
                            and identity(owned_adapter["pid"]) == owned_adapter and os.getpgid(process.pid) == process.pid,
                            "Stock adapter and proxy ownership was not established")
                    owned_proxy = identity(process.pid)
                    require(owned_proxy["parent"] == os.getpid() and owned_proxy["image"] == str(proxy)
                            and pidfd_matches(proxy_fd, process.pid), "Original proxy ownership was not established")
                    record.update(adapter=owned_adapter, proxy=owned_proxy)
                    stage = "configure"
                    await wire.call("initialize", adapterID="coreclr", linesStartAt1=True, columnsStartAt1=True,
                                    pathFormat="path")
                    await wire.event("initialized")
                    await wire.call("launch", program=str(bootstrap) if is_bootstrap else str(dotnet),
                                    args=[] if is_bootstrap else target_argv[1:], cwd=str(cwd),
                                    env=launch_env, stopAtEntry=True)
                    configured = await wire.send("configurationDone")
                    if is_bootstrap:
                        # Samsung waits for CLR startup inside configurationDone, before sending process.
                        stage = "pidfd-handoff"
                        target_fd = await take_pidfd(listener, bootstrap, owned_adapter, record)
                        resources.callback(os.close, target_fd)
                        listener.close()
                        socket_path.unlink()
                        stage = "same-process-exec"
                        before = record["beforeExec"]
                        target = await until(lambda: observe_image(before["pid"], dotnet))
                        record["afterExec"] = target
                        require(same_birth(before, target) and pidfd_matches(target_fd, target["pid"]),
                                "Exec did not preserve the owned PID, birth, parent and live pidfd")
                        record["sameProcessExec"] = True
                    stage = "managed-startup"
                    await wire.response(configured)
                    event = (await wire.event("process"))["body"]
                    record["processEvent"] = event
                    pid = event["systemProcessId"]
                    require(type(pid) is int and pid > 0 and event.get("startMethod") == "launch", "No launch PID")
                    if not is_bootstrap:
                        target = identity(pid)
                        require(target["parent"] == owned_adapter["pid"] and target["image"] == str(dotnet),
                                "Direct launch did not identify the original owned .NET fixture host")
                        target_fd = os.pidfd_open(pid)
                        resources.callback(os.close, target_fd)
                    stage = "entry-stop"
                    stopped = (await wire.event("stopped"))["body"]
                    thread = stopped["threadId"]
                    stack = (await wire.call("stackTrace", threadId=thread, startFrame=0, levels=1))["body"]
                    first = stack["stackFrames"][0]
                    source = program.parents[3] / "Program.cs"
                    require(stopped["reason"] == "entry" and type(thread) is int and thread > 0
                            and "NativePauseApp.Program.Main" in first["name"]
                            and Path(first["source"]["path"]) == source and first["line"] > 0,
                            "The first stop was not the original fixture's managed Main entry")
                    current = identity(pid)
                    require(current == target and pidfd_matches(target_fd, pid), "DAP did not stop the original birth")
                    record["atEntry"] = current
                    record["beforeContinue"] = {"ready": READY in stdout(wire.frames), "receipt": receipt.exists()}
                    require(not any(record["beforeContinue"].values()), "The fixture ran its first effect before continue")
                    stage = "runtime-identity"
                    proc = Path(f"/proc/{pid}")
                    coreclr = dotnet.parent / "shared" / "Microsoft.NETCore.App" / RUNTIME / "libcoreclr.so"
                    mapped = {parts[5] for line in (proc / "maps").read_text().splitlines()
                              if len(parts := line.split(maxsplit=5)) == 6 and parts[5].endswith("/libcoreclr.so")}
                    record["mappedCoreClr"] = sorted(mapped)
                    require(mapped == {str(coreclr)}, "The original fixture did not load the pinned CoreCLR")
                    stage = "launch-inputs"
                    argv = [os.fsdecode(item) for item in (proc / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")]
                    target_cwd = str((proc / "cwd").readlink())
                    names = [item.partition(b"=")[0] for item in (proc / "environ").read_bytes().split(b"\0")]
                    record["kernelInputs"] = {"argv": argv, "cwd": target_cwd, "rendezvousPresent": os.fsencode(RENDEZVOUS) in names}
                    require(argv == target_argv and target_cwd == str(cwd) and not record["kernelInputs"]["rendezvousPresent"],
                            "The original image observes different launch inputs")
                stage = "continued-fixture-effect"
                async with asyncio.timeout(8):
                    await wire.call("continue", threadId=thread)
                    facts = await until(lambda: fixture_facts(stdout(wire.frames)))
                    require(READY in stdout(wire.frames).splitlines(), "One continue did not produce the real ready marker")
                    observed = json.loads(receipt.read_bytes())
                    record["fixtureFacts"] = facts
                    validate_effect(facts, observed, nonce, pid, cwd, program)
            except Exception as error:
                record["firstFailure"] = {"stage": stage, "error": describe(error)}
            finally:
                if is_bootstrap:
                    listener.close()
                    socket_path.unlink(missing_ok=True)
                try:
                    await close_arm(process, control_write, wire, reader, proxy_fd, target_fd, adapter_fd,
                                    temp, directory, record)
                except Exception as error:
                    record.setdefault("firstFailure", {"stage": "cleanup", "error": describe(error)})
        except Exception as error:
            record.setdefault("firstFailure", {"stage": stage, "error": describe(error)})
        finally:
            if receipt.exists():
                (output / "entry-receipt.json").write_bytes(receipt.read_bytes())
                receipt.unlink()
    (output / "stdout.log").write_text(stdout(record["frames"]), encoding="utf-8")
    pair.save(output / "observation.json", record)
    return record


def verdict(direct: dict, bootstrap: dict) -> str:
    if "firstFailure" in direct:
        return "INCONCLUSIVE_DIRECT_CONTROL"
    if (bootstrap.get("sameProcessExec") is not True
            or bootstrap.get("firstFailure", {}).get("stage") == "runtime-identity"):
        return "INCONCLUSIVE_BOOTSTRAP_PREREQUISITE"
    if "firstFailure" in bootstrap:
        return "BOOTSTRAP_DIVERGED"
    return "PRESERVED_FOR_OWNED_FIXTURE"


async def compare(proxy, adapter, dotnet, program, bootstrap, cwd, temp, archive, summary):
    nonce = uuid.uuid4().hex
    direct = await arm("direct", proxy, adapter, dotnet, program, bootstrap, cwd, temp, archive, nonce)
    cleanup = direct.get("cleanup", {})
    safe = (cleanup.get("forced") is False and not cleanup.get("error")
            and cleanup.get("tempEntries") == [] and not cleanup.get("remaining"))
    result = await arm("bootstrap", proxy, adapter, dotnet, program, bootstrap, cwd, temp, archive, nonce, safe=safe)
    summary["verdict"] = verdict(direct, result)
    summary["firstFailures"] = {"direct": direct.get("firstFailure"), "bootstrap": result.get("firstFailure")}
    summary["observedProcessNames"] = {"direct": direct.get("processEvent", {}).get("name"),
                                       "bootstrap": result.get("processEvent", {}).get("name")}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--run-id", required=True, type=int)
    parser.add_argument("--attempt", required=True, type=int)
    args = parser.parse_args()
    checkout = Path(__file__).resolve().parent.parent
    summary = pair.admission("NCD-044", PLATFORM, checkout, args.source_sha,
                             run_id=args.run_id, attempt=args.attempt, owned_children=3)
    require(os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch", "Explicit hosted dispatch is required")
    require(os.getuid() == os.geteuid() != 0, "An unprivileged Linux runner is required")
    archive = pair.owned_evidence(LABEL, PLATFORM, args.run_id, args.attempt)
    archive.mkdir(mode=0o700)
    summary.update(verdict="INCONCLUSIVE_SETUP", qualification="NOT_QUALIFIED", stockRelease=pair.STOCK_RELEASE,
                   stockArchiveSha256=pair.STOCK[PLATFORM][1], runtime=RUNTIME)
    stage = "pidfd-support"
    try:
        fd = os.pidfd_open(os.getpid())
        try:
            require(pidfd_matches(fd, os.getpid()), "Linux pidfd identity/support was not confirmed")
        finally:
            os.close(fd)
        with TemporaryDirectory(prefix="nx-", dir=pair.runner_temp()) as scratch:
            root = Path(scratch)
            cwd = root / "launch cwd"
            temp = root / "t"
            cwd.mkdir(mode=0o700)
            temp.mkdir(mode=0o700)
            stage = "runtime-and-bundle"
            limit = temp / "dotnet-diagnostic-2147483647-18446744073709551615-socket"
            require(len(os.fsencode(limit)) < 108, "Private TMPDIR exceeds the Linux CLR socket bound")
            dotnet = pair.dotnet_host()
            require(dotnet is not None, "Pinned .NET SDK host unavailable")
            coreclr = dotnet.parent / "shared" / "Microsoft.NETCore.App" / RUNTIME / "libcoreclr.so"
            require(coreclr.is_file(), "Pinned fixture runtime unavailable")
            adapter = pair.stock_adapter(PLATFORM, root)
            package = pair.build(PLATFORM, checkout, root)
            proxy = pair.unpack(package, root / "install", pair.HOSTS[PLATFORM])
            require(pair.sha256(proxy) == pair.packaged_host_sha(package, proxy.name),
                    "Proxy apphost differs from the built package")
            stage = "fixture-and-bootstrap-build"
            program, sources = build_fixture(checkout, root / "f")
            bootstrap = root / "bootstrap"
            source = checkout / "tests" / "fixtures" / "NativePauseApp" / "linux_exec_bootstrap.c"
            definitions = dict(SOCKET=temp / "h", DOTNET=dotnet, RUNTIME=RUNTIME, FIXTURE=program,
                               ARG_A=ARGS[0], ARG_B=ARGS[1])
            pair.command(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror", str(source), "-o", str(bootstrap),
                          *(f"-DFIXED_{key}={json.dumps(str(value))}" for key, value in definitions.items())], root, 10)
            summary.update(fixtureSources=sources, sha256={key: pair.sha256(value) for key, value in
                           dict(proxy=proxy, adapter=adapter, program=program, bootstrap=bootstrap, source=source,
                                coreclr=coreclr, dotnet=dotnet, package=package).items()})
            stage = "paired-launch"
            asyncio.run(compare(proxy, adapter, dotnet, program, bootstrap, cwd, temp, archive, summary))
        summary["scratchRemoved"] = not root.exists()
    except Exception as error:
        summary["verdict"] = "INCONCLUSIVE_SETUP"
        summary["setupFailure"] = {"stage": stage, "error": describe(error)}
    finally:
        summary["artifacts"] = {str(path.relative_to(archive)): pair.sha256(path)
                                for path in sorted(archive.rglob("*")) if path.is_file()}
        pair.save(archive / "summary.json", summary)
        print(summary["verdict"])
    return 0 if summary["verdict"] == "PRESERVED_FOR_OWNED_FIXTURE" and summary.get("scratchRemoved") else 1


if __name__ == "__main__":
    sys.exit(main())
