"""Observe original targets from installed Linux launches on a hosted runner."""
from __future__ import annotations

# pyright: reportAttributeAccessIssue=false
import argparse
import array
import asyncio
import errno
import hashlib
import json
import os
import select
import shutil
import socket
import stat
import struct
import subprocess
import sys
import uuid
import zipfile
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from . import native_installed_pair as pair
from .installed_reference_consumer import require
from .native_lifecycle_driver import build_fixture
from .native_lifecycle_launch import (
    Owned,
    Peer,
    await_facts,
    await_idle,
    classify_case_memory,
    data_of,
    entry_stop,
    live,
    observe_case_memory,
    quiet,
    recover,
    refusal_of,
    resume_to_running,
    spawn,
    state_body,
)
from .native_linux_clr_attach import fifo_info, pin_child, pipe_names, private_dir, reap
from .native_linux_exec_launch import Wire, exited, group_members, identity, pidfd_matches, send_exec_recipe
from .stock_dap_client import StockDapClient

LABEL = "044-owned-rss"
ARGS = ("alpha", "two words", "", "plain\\", "space trail\\", "雪")
STOCK_TAIL = ["alpha", "two words", "plain\\", "雪"]
INHERITED = "NCD037_INHERITED_ENV"
MIB = 1024 ** 2
RSS_TOLERANCE = 2
PACK_ID = "stopped-memory"
SOURCE_ID = "original-rss"


def verify_helper(package: Path, install: Path, platform: str) -> dict:
    name = pair.LINUX_LAUNCH_HELPER
    with zipfile.ZipFile(package) as archive:
        member, = (member for member in archive.infolist() if member.filename == name)
        mode = member.external_attr >> 16
        require(mode == 0o100755, "The actual package must contain one regular executable helper")
        raw = archive.read(member)
    installed = install / name
    digest = hashlib.sha256(raw).hexdigest()
    require(installed.lstat().st_mode == mode and pair.sha256(installed) == digest,
            "Installed helper bytes or executable mode differ from the archive")
    require(raw[:7] == b"\x7fELF\x02\x01\x01", "The helper is not native ELF64 little endian")
    machine, = struct.unpack_from("<H", raw, 18)
    require(machine == {"linux-x64": 62, "linux-arm64": 183}[platform], "Wrong helper machine for the RID")
    program_headers, = struct.unpack_from("<Q", raw, 32)
    entry_size, count = struct.unpack_from("<HH", raw, 54)
    require(entry_size == 56 and count > 0 and 64 <= program_headers <= len(raw) - count * entry_size,
            "Invalid helper program header table")
    types = [struct.unpack_from("<I", raw, program_headers + entry_size * i)[0] for i in range(count)]
    require(1 in types and 2 not in types and 3 not in types,
            "The helper has a dynamic table or requires an ELF interpreter")
    return {"entry": name, "mode": oct(mode), "sha256": digest, "elfMachine": machine,
            "programHeaderTypes": types}


def exercise_helper(helper: Path, root: Path) -> dict:
    """Observe admitted images, refused packets and commit outcomes on the installed helper."""
    path = root / "protocol"
    receipts = {}
    denied = root / "non-executable-image"
    shutil.copyfile("/usr/bin/touch", denied)
    denied.chmod(0o600)
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
        listener.settimeout(4)
        listener.bind(str(path))
        listener.listen(1)
        for case in ("wrong-server", "no-manifest", "truncated-manifest", "missing-rights", "extra-rights",
                     "truncated-rights", "no-commit", "permission-denied", "lost-reply", "descriptor-identity"):
            marker = root / case
            identity_case = case == "descriptor-identity"
            executable = "/usr/bin/cat" if identity_case else "/usr/bin/touch"
            argv0 = str(root / "descriptor-only-argv0") if identity_case else executable
            pid = os.getpid() + (1 if case == "wrong-server" else 0)
            tail = [] if identity_case else [str(marker)]
            with subprocess.Popen([str(helper), f"{pid}:{path}", *tail],
                                  stdin=subprocess.PIPE if identity_case else subprocess.DEVNULL,
                                  stdout=subprocess.PIPE if identity_case else subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL) as child:
                try:
                    peer, _ = listener.accept()
                    with peer, ExitStack() as resources:
                        peer.settimeout(4)
                        payload, rights, flags, _ = peer.recvmsg(2, socket.CMSG_SPACE(4), socket.MSG_CMSG_CLOEXEC)
                        descriptors = array.array("i")
                        for level, kind, data in rights:
                            if (level, kind) == (socket.SOL_SOCKET, socket.SCM_RIGHTS):
                                descriptors.frombytes(data[:len(data) - len(data) % descriptors.itemsize])
                        for fd in descriptors:
                            resources.callback(os.close, fd)
                        if case == "wrong-server":
                            require(payload == b"" and not descriptors, "The helper accepted a mismatched server PID")
                        else:
                            fd, = descriptors
                            require(payload == b"P1" and not flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC) and
                                    pidfd_matches(fd, child.pid) and not os.get_inheritable(fd), "Invalid live helper pin")
                            if case == "truncated-manifest":
                                peer.sendall(b"M")
                            elif case != "no-manifest":
                                image = os.open(denied if case == "permission-denied" else executable,
                                                os.O_RDONLY | os.O_CLOEXEC)
                                resources.callback(os.close, image)
                                rights_count = {"missing-rights": 0, "extra-rights": 2, "truncated-rights": 3}.get(case, 1)
                                send_exec_recipe(peer, argv0, *((image,) * rights_count))
                                if rights_count != 1:
                                    require(peer.recv(2) == b"", "The helper accepted malformed executable rights")
                                else:
                                    require(peer.recv(2) == b"R", "The helper did not prepare the complete recipe")
                                    require(not marker.exists(), "A prepared helper executed before commit")
                                    if case in ("permission-denied", "lost-reply", "descriptor-identity"):
                                        peer.sendall(b"C")
                                    if case == "permission-denied":
                                        require(peer.recv(6) == b"E" + struct.pack("<I", errno.EACCES),
                                                "The kernel did not refuse an image without execute permission")
                                    if identity_case:
                                        require(peer.recv(5) == b"", "The descriptor launch did not exec")
                                        assert child.stdin is not None and child.stdout is not None
                                        message = b"descriptor fixture\n"
                                        child.stdin.write(message)
                                        child.stdin.flush()
                                        ready, _, _ = select.select([child.stdout], [], [], 4)
                                        require(bool(ready) and os.read(child.stdout.fileno(), len(message)) == message,
                                                "The retained executable did not echo its benign input")
                                        proc = Path(f"/proc/{child.pid}")
                                        original_image = os.fstat(image)
                                        require(os.path.samestat((proc / "exe").stat(), original_image)
                                                and (proc / "cmdline").read_bytes() == os.fsencode(argv0) + b"\0"
                                                and pidfd_matches(fd, child.pid),
                                                "The original PID did not exec the passed image with the exact argv[0]")
                                        require(not any(os.path.samestat(entry.stat(), original_image)
                                                        for entry in (proc / "fd").iterdir()),
                                                "The executed image inherited the launch descriptor")
                    if identity_case:
                        child.communicate(timeout=4)
                    code = child.wait(timeout=4)
                    executed = identity_case or marker.is_file()
                    require((code == 0 and executed) if case in ("lost-reply", "descriptor-identity") else
                            (code != 0 and not executed), f"Unexpected exec effect in {case}")
                    receipts[case] = {"exit": code, "executed": executed}
                finally:
                    if child.poll() is None:
                        child.kill()
                        child.wait(timeout=4)
    path.unlink()
    denied.unlink()
    return receipts


def rendezvous_entries() -> set[Path]:
    return {path for path in Path("/tmp").glob("ncdl-*") if path.lstat().st_uid == os.geteuid()}


def exact_pipe_census(directory: int, names: tuple[str, ...]) -> dict:
    result = {}
    for name in names:
        try:
            result[name] = fifo_info(os.lstat(name, dir_fd=directory), name, os.fstat(directory).st_dev)
        except FileNotFoundError:
            continue
    return result


def stock_configuration_outcome(reply: dict) -> dict:
    require(reply.get("command") == "configurationDone" and type(reply.get("success")) is bool,
            "Malformed stock configuration response")
    result = {"accepted": reply["success"]}
    prefix = "Failed command 'configurationDone' : 0x"
    message = reply.get("message")
    if not reply["success"] and isinstance(message, str) and message.startswith(prefix):
        code = message.removeprefix(prefix)
        if len(code) == 8 and all(digit in "0123456789abcdefABCDEF" for digit in code):
            result["hresult"] = "0x" + code.upper()
    return result


async def observe_stock(adapter: Path, cwd: Path, environment: dict, request: dict, record: dict):
    environment = environment.copy()
    environment.pop(INHERITED)
    process = await spawn(adapter, ["--interpreter=vscode"], cwd, environment)
    raw = {"requests": [], "frames": []}
    client = StockDapClient(process)
    wire = Wire(client, raw)
    reader = asyncio.create_task(wire.collect())
    stderr = asyncio.create_task(recover(process))
    adapter_fd = None
    cleanup = record["cleanup"] = {}
    try:
        _, adapter_fd = pin_child(process)
        async with asyncio.timeout(10):
            await wire.call("initialize", adapterID="coreclr", linesStartAt1=True,
                            columnsStartAt1=True, pathFormat="path",
                            supportsRunInTerminalRequest=False)
            await wire.event("initialized")
            launch_env = {key: value for key, value in request["env"].items() if value is not None}
            await wire.call("launch", program=request["program"], cwd=request["cwd"],
                            args=request["args"], env=launch_env,
                            stopAtEntry=request["stop_at_entry"])
            config = await wire.send("configurationDone")
            reply = await wire.wait(lambda frame: frame.get("type") == "response" and
                                    frame.get("request_seq") == config["seq"])
            record["configuration"] = stock_configuration_outcome(reply)
            if reply["success"]:
                event = (await wire.event("process"))["body"]
                stopped = (await wire.event("stopped"))["body"]
                require(event.get("startMethod") == "launch" and stopped.get("reason") == "entry",
                        "The directly launched fixture did not stop at entry")
                await wire.call("disconnect", terminateDebuggee=True)
    finally:
        client.sink.close()
        try:
            await reap(process, adapter_fd, cleanup, lambda: asyncio.shield(reader))
        finally:
            if not reader.done():
                reader.cancel()
            await asyncio.gather(reader, stderr, return_exceptions=True)
        record["processEvent"] = any(frame.get("event") == "process" for frame in raw["frames"])
        require(cleanup == {"forced": False, "exitCode": 0} and raw.get("dapEof") is True and
                not group_members(process.pid), "Direct stock launch did not drain naturally")


def launch_request(program: Path, cwd: Path, allocation: Path, nonce: str) -> dict:
    return {"program": str(program), "cwd": str(cwd), "pre_build": False, "stop_at_entry": True,
            "args": list(ARGS), "env": {
                "NCD037_FACTS": nonce, "NCD_INSTALL_ENTRY_RECEIPT": nonce,
                "NCD037_ATTACH_ORACLE_DIR": str(allocation), "NCD037_ENV_A": "custom",
                "NCD037_ENV_B": "spaced value", "NCD037_ENV_C": "", INHERITED: None,
            }}


async def observe_startup(host: Path, adapter: Path, program: Path, root: Path,
                          evidence: Path, record: dict):
    project = program.parents[3]
    cwd, allocation = project / "launch cwd", root / "allocation"
    stock_temp, host_temp = root / "s", root / "t"
    for path in (cwd, allocation, stock_temp, host_temp):
        path.mkdir(mode=0o700)
    request = launch_request(program, cwd, allocation, uuid.uuid4().hex)
    env = pair.environment(root, host, adapter)
    env.update(TMPDIR=str(stock_temp), **{INHERITED: "must not reach the fixture"})
    pair.require_no_python(env)
    await observe_stock(adapter, cwd, env, request, record.setdefault("directStock", {}))

    previous = rendezvous_entries()
    env["TMPDIR"] = str(host_temp)
    process = await spawn(host, ["--legacy-compat", "--project", str(project)], cwd, env)
    frames = []
    peer = Peer(process, frames)
    try:
        owned = Owned.anchor_at(process.pid, host, adapter, program)
        await peer.initialize()
        failed, reply = await peer.call("start_debug", request)
        refusal = refusal_of(failed, reply)
        record["installedAccepted"] = refusal is None
        require(refusal is None, f"Installed startup refused: {refusal}")
        entry = record["entry"] = await entry_stop(peer, owned, program)
        state = data_of(await state_body(peer))
        record["installedProcessEvent"] = {"pid": state["debuggeePid"], "name": state["processName"]}
        require(record["installedProcessEvent"] == {"pid": entry["pid"], "name": "dotnet"},
                "The public process event did not identify the entry-stopped target")
        record["ownedRendezvous"] = len(rendezvous_entries() - previous) == 1
        require(record["ownedRendezvous"], "No unique owned launch rendezvous was observed")
        failed, stack = await peer.call("get_call_stack", {"thread_id": entry["state"]["threadId"], "levels": 1})
        top, = data_of(stack)["frames"]
        require(not failed and top["name"].startswith("NativePauseApp.Program.Main("),
                "The installed debugger did not stop at original managed Main")
        record["entryTopFrame"] = top
        failed, stopped = await peer.call("stop_debug", {})
        require(refusal_of(failed, stopped) is None and data_of(stopped)["success"] is True,
                "Public stop did not clean the diagnostic launch")
        record["idle"] = await await_idle(peer)
    finally:
        eof = record["eof"] = await quiet(peer)
        stderr = await recover(process)
        (evidence / "peer.stderr").write_text(stderr, encoding="utf-8")
        pair.save(evidence / "mcp-frames.json", frames)
        if record.get("installedAccepted") is False:
            require(any(line.startswith("Debugger startup failed (") and "; Linux launch: " in line
                        for line in stderr.splitlines()), "No bounded Linux refusal trace captured")
        require(eof["stdout_eof"] and not eof["escalated"] and eof["exit_code"] == 0 and
                not eof["residual_stdout"].strip() and rendezvous_entries() == previous,
                "The installed diagnostic did not reach natural EOF with its rendezvous retired")


def nested_metric_plan(pid: int) -> dict:
    pack = {"kind": "oracle_pack", "phase": "both", "schema": "netcoredbg.runtime_smoke.diagnostics.v1",
            "id": PACK_ID, "status": "PASS", "checks": [],
            "limits": {"max_text_length": 240, "max_list_items": 8, "max_json_bytes": 32768},
            "sources": [{"id": SOURCE_ID, "probe": {"kind": "process.metric", "pid": pid}}]}
    return {"schema": "netcoredbg.runtime_smoke.v2", "cases": [{"id": PACK_ID, "transitions": [
        {"id": "held-entry", "action": {"kind": "noop"}, "probes": [pack]}
    ]}]}


def contains_metric(node: object) -> bool:
    if isinstance(node, dict):
        return node.get("kind") == "process.metric" or any(contains_metric(value) for value in node.values())
    if isinstance(node, list):
        return any(contains_metric(value) for value in node)
    return False


def require_metric_wire(frames: list[dict], record: dict, *, nested_pid: int | None = None) -> None:
    for tool, key in (("runtime_smoke_validate_plan", "validationRequestId"), ("run_runtime_smoke", "runRequestId")):
        request, = [frame for frame in frames if frame.get("id") == record[key] and frame["direction"] == "sent"]
        reply, = [frame for frame in frames if frame.get("id") == record[key] and frame["direction"] == "received"]
        require(request["method"] == "tools/call" and request["params"]["name"] == tool and "result" in reply,
                f"Missing original MCP request and reply for {tool}")
        plan = request["params"]["arguments"]["plan"]
        if nested_pid is None:
            require(not contains_metric(plan), "The threshold-only request contained an explicit process.metric")
            require(plan["metrics_thresholds"] == {"working_set_delta_mb": {"max": 16}},
                    "The threshold-only request did not carry the 16 MiB maximum")
        else:
            require(plan == nested_metric_plan(nested_pid), "Wrong nested metric plan or original target PID")
        require(plan == record["plan"], f"The recorded plan differs from the original {tool} request")


def require_threshold_result(record: dict) -> None:
    require(classify_case_memory(record, released=False, linux=True) == "NATIVE_THRESHOLD_ENFORCED",
            "The implicit threshold did not enforce the original target RSS")
    case, = data_of(record["reply"])["cases"]
    fields = case["metrics"]["field_status"]
    require(case["reason"] == "metric threshold exceeded" and case["cleanup"]["status"] == "PASS" and
            fields["working_set_delta_mb"]["status"] == "PASS" and
            fields["private_bytes_delta_mb"]["status"] == "BLOCKED",
            "The case did not fail only on its measured RSS threshold with successful cleanup")


def require_nested_result(record: dict) -> None:
    result = data_of(record["reply"])
    case, = result["cases"]
    transition, = case["transitions"]
    require(result["status"] == case["status"] == transition["status"] == "PASS" and result["action_count"] == 1 and
            result["cleanup"]["status"] == case["cleanup"]["status"] == "PASS",
            "The nested memory scenario or its cleanup failed")
    samples = []
    for phase in ("before", "after"):
        observed, = transition["probes"][phase]
        pack = observed["value"]
        require(observed["kind"] == "oracle_pack" and observed["status"] == pack["status"] == "PASS" and
                observed["evidence_ref"] == f"diagnostic:oracle_pack:{PACK_ID}" and
                pack["id"] == PACK_ID and pack["source_count"] == 1, f"Wrong {phase} oracle pack")
        source, = pack["sources"]
        proof, = pack["manifest"]["sources"]
        require(source["id"] == proof["id"] == SOURCE_ID and source["kind"] == proof["kind"] == "process.metric" and
                source["status"] == proof["status"] == "PASS" and proof["classification"] == "ORACLE_SOURCE_PASS" and
                isinstance(source["value"], dict), f"Wrong {phase} nested source or manifest")
        samples.append(source["value"])
    before, after = samples
    baseline, delta = before["working_set_mb"], after["working_set_delta_mb"]
    low = record["rssBeforeBytes"] / MIB
    high = record["rssAfterBytes"] / MIB
    require(low > 0 and high > 0 and abs(high - low) <= RSS_TOLERANCE and
            type(baseline) in (int, float) and baseline > 0 and abs(baseline - low) <= RSS_TOLERANCE and
            type(delta) in (int, float) and abs(delta - (high - low)) <= RSS_TOLERANCE and
            abs(baseline + delta - high) <= RSS_TOLERANCE and
            before["private_bytes_mb"] is None and after["private_bytes_delta_mb"] is None,
            "The nested original-target baseline or delta did not match independent stopped RSS")


async def observe_nested_memory(peer: Peer, owned: Owned, program: Path, entry: dict, top: dict, target: dict,
                                receipt: Path, allocation: Path, record: dict) -> None:
    pid = entry["pid"]
    plan = record["plan"] = nested_metric_plan(pid)
    record["validationRequestId"] = peer.next_id
    failed, validation = await peer.call("runtime_smoke_validate_plan", {"plan": plan})
    record["validation"] = validation
    require(not failed and data_of(validation).get("can_run") is True, "The nested memory case did not validate")

    async def verify_entry(phase: str) -> None:
        stopped = await entry_stop(peer, owned, program)
        failed, stack = await peer.call("get_call_stack", {"thread_id": stopped["state"]["threadId"], "levels": 1})
        require(not failed and data_of(stack)["frames"] == [top] and stopped == entry and identity(pid) == target and
                not receipt.exists() and not any(allocation.iterdir()),
                f"The original managed Main entry or untouched fixture changed {phase} the nested run")
        record[f"entry{phase.title()}"] = {"stop": stopped, "frame": top, "birth": target, "receiptAbsent": True}

    def rss() -> int:
        process = live(pid, entry["birth"])
        require(process is not None and identity(pid) == target, "The original stopped target changed before RSS sampling")
        sample = process.memory_info().rss
        require(sample > 0 and identity(pid) == target, "No independent RSS sample for the original kernel birth")
        return sample

    await verify_entry("before")
    record["runRequestId"] = peer.next_id
    record["rssBeforeBytes"] = rss()
    failed, reply = await peer.call("run_runtime_smoke", {"plan": plan})
    record["rssAfterBytes"] = rss()
    record["reply"] = reply
    require(not failed, "The MCP peer refused the nested memory run")
    await verify_entry("after")
    require_nested_result(record)


async def observe(host: Path, adapter: Path, program: Path, root: Path, evidence: Path, record: dict,
                  *, profile: Literal["explicit", "threshold-only", "nested-oracle"] = "explicit",
                  attest_stdout: bool = False) -> None:
    project = program.parents[3]
    cwd = project / ("launch cwd" if profile == "explicit" else profile)
    allocation, temp = root / "allocation", root / "t"
    for path in (cwd, allocation, temp):
        path.mkdir(mode=0o700)
    nonce = uuid.uuid4().hex
    receipt = cwd / f".ncd-entry-{nonce}.json"
    if profile != "explicit":
        record.update(launchCwd=str(cwd), allocationDirectory=str(allocation), launchNonce=nonce)
    env = pair.environment(root, host, adapter)
    env.update({"TMPDIR": str(temp), INHERITED: "must not reach the fixture"})
    pair.require_no_python(env)
    previous = rendezvous_entries()
    sleeper = await asyncio.create_subprocess_exec("/usr/bin/sleep", "120", start_new_session=True)
    frames = []
    try:
        with ExitStack() as resources:
            sibling = os.pidfd_open(sleeper.pid)
            resources.callback(os.close, sibling)
            process = await spawn(host, ["--legacy-compat", "--project", str(project)], cwd, env)
            peer = Peer(process, frames)
            owned = Owned.anchor_at(process.pid, host, adapter, program)
            try:
                await peer.initialize()
                request = launch_request(program, cwd, allocation, nonce)
                failed, reply = await peer.call("start_debug", request)
                require(refusal_of(failed, reply) is None, f"Public start refused: {reply}")
                entry = record["entry"] = await entry_stop(peer, owned, program)
                pid = entry["pid"]
                record["publicProcessName"] = data_of(await state_body(peer))["processName"]
                require(record["publicProcessName"] == "dotnet" and not receipt.exists(),
                        "The public name or the held original entry was not preserved")
                target = identity(pid)
                adapter_birth = identity(target["parent"])
                guardian = identity(adapter_birth["parent"])
                require(Path(adapter_birth["image"]).samefile(adapter) and guardian["parent"] == process.pid and
                        os.getpgid(pid) == os.getpgid(adapter_birth["pid"]) == guardian["pid"],
                        "The original entry is not in the verified adapter and guardian tree")
                pins = {}
                for key, row in (("target", target), ("adapter", adapter_birth), ("guardian", guardian)):
                    pins[key] = os.pidfd_open(row["pid"])
                    resources.callback(os.close, pins[key])
                require(identity(pid) == target and identity(adapter_birth["pid"]) == adapter_birth and
                        identity(guardian["pid"]) == guardian, "Owned birth changed before verification")
                record["births"] = {"target": target, "adapter": adapter_birth, "guardian": guardian}
                if attest_stdout:
                    from .native_protocol_stock_guardian import descriptor_links, require_handoff

                    owners = {"target": target}
                    for role, owner in (("adapter", adapter_birth), ("guardian", guardian)):
                        owner_pid = owner["pid"]
                        argv = Path(f"/proc/{owner_pid}/cmdline").read_bytes().rstrip(b"\0").split(b"\0")
                        owners[role] = {**owner, "argv": [os.fsdecode(arg) for arg in argv],
                                        "fds": descriptor_links(owner_pid)}
                        require(identity(owner_pid) == owner, f"The original {role} birth changed during stdout observation")
                    handoff = {"hostPid": process.pid, "owners": owners, "hostFds": descriptor_links(process.pid)}
                    require_handoff(handoff, adapter)
                    record["stdoutHandoff"] = handoff
                record["births"]["peer"] = identity(process.pid)
                active = rendezvous_entries() - previous
                require(len(active) == 1, "No unique owned one-use rendezvous was observed during launch")
                rendezvous, = active
                require(stat.S_ISSOCK((rendezvous / "s").lstat().st_mode), "The owned rendezvous entry is not a socket")
                record["rendezvous"] = str(rendezvous)
                failed, stack = await peer.call("get_call_stack", {"thread_id": entry["state"]["threadId"], "levels": 1})
                top, = data_of(stack)["frames"]
                require(not failed and top["name"].startswith("NativePauseApp.Program.Main("),
                        "The installed debugger did not stop at original managed Main")
                record["entryTopFrame"] = top
                if profile != "nested-oracle":
                    await resume_to_running(peer, program, entry)
                    facts, _ = await await_facts(peer, nonce)
                    require(facts["pid"] == pid and facts["cwd"] == str(cwd) and facts["argv"] == [str(program), *STOCK_TAIL] and
                            facts["env"] == {"NCD037_ENV_A": "custom", "NCD037_ENV_B": "spaced value", "NCD037_ENV_C": ""} and
                            facts["inheritedEnvironmentAbsent"] is True and identity(pid) == target,
                            "The original entry did not inherit the expected stock argv, cwd and environment")
                    entered = json.loads(receipt.read_bytes())
                    require(entered["token"] == nonce and entered["pid"] == pid and
                            abs(entered["writerStartUnixTicks"] / 10_000 - facts["startedUnixMs"]) <= 1,
                            "The original entry receipt did not bind to the observed birth")
                    record.update(entryReceipt=entered, facts=facts)
                with private_dir(temp) as temp_fd:
                    names = pipe_names(target)
                    fifos = exact_pipe_census(temp_fd, names)
                    memory = record.setdefault("memory", {})
                    if profile == "nested-oracle":
                        await observe_nested_memory(peer, owned, program, entry, top, target, receipt, allocation, memory)
                        require_metric_wire(frames, memory, nested_pid=pid)
                    else:
                        await observe_case_memory(peer, (pid, entry["birth"]), cwd, allocation, memory,
                                                  released=False, explicit_probe=profile == "explicit")
                        require(memory["kernelBirth"] == target["startTicks"] and identity(pid) == target,
                                "The public memory plan did not retain the entry's kernel birth")
                        if profile == "threshold-only":
                            require_metric_wire(frames, memory)
                            require_threshold_result(memory)
                    if profile != "explicit":
                        record["stopRequestId"] = peer.next_id
                    failed, stopped = await peer.call("stop_debug", {})
                    require(refusal_of(failed, stopped) is None and data_of(stopped)["success"] is True,
                            "Public stop did not report owner cleanup")
                    if profile != "explicit":
                        record["stopReply"] = stopped
                    record["idle"] = await await_idle(peer)
                    require(all(exited(fd) for fd in pins.values()) and not rendezvous.exists(),
                            "The original target, adapter, guardian or rendezvous survived stop")
                    async with asyncio.timeout(4):
                        while group_members(guardian["pid"]):
                            await asyncio.sleep(.025)
                    remaining = exact_pipe_census(temp_fd, names)
                    for name, info in remaining.items():
                        require(fifos.get(name) == info, "An unknown CLR FIFO appeared after stop")
                        os.unlink(name, dir_fd=temp_fd)
                    record["cleanup"] = {"pidfdExit": sorted(pins), "groupEmpty": True,
                                         "rendezvousAbsent": True, "knownClrFifosRemoved": remaining}
            finally:
                record["eof"] = await quiet(peer)
                (evidence / "peer.stderr").write_text(await recover(process), encoding="utf-8")
            eof = record["eof"]
            require(eof["stdout_eof"] and not eof["escalated"] and eof["exit_code"] == 0 and
                    not eof["residual_stdout"].strip() and not exited(sibling) and live(*owned.anchor) is None,
                    "The installed peer did not reach natural EOF or touched the unrelated sibling")
            record["cleanup"]["unrelatedSiblingSurvived"] = True
    finally:
        pair.save(evidence / "mcp-frames.json", frames)
        if sleeper.returncode is None:
            sleeper.terminate()
        await sleeper.wait()


async def observe_remaining(host: Path, adapter: Path, program: Path, root: Path, evidence: Path,
                            record: dict) -> None:
    first = record["thresholdOnly"] = {}
    second = record["nestedOracle"] = {}
    for profile, lifetime in (("threshold-only", first), ("nested-oracle", second)):
        scratch = root / profile
        archive = evidence / profile
        scratch.mkdir(mode=0o700)
        archive.mkdir(mode=0o700)
        await observe(host, adapter, program, scratch, archive, lifetime, profile=profile)
    for role in ("peer", "target", "guardian", "adapter"):
        before, after = (lifetime["births"][role] for lifetime in (first, second))
        require((before["pid"], before["startTicks"]) != (after["pid"], after["startTicks"]),
                f"The metric journeys reused the same {role} birth")
    require(all(first[key] != second[key] for key in ("launchCwd", "allocationDirectory", "launchNonce")),
            "The two lifetimes did not have distinct fixture inputs")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform", choices=("linux-x64", "linux-arm64"), required=True)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--attempt", type=int, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--startup-only", action="store_true")
    mode.add_argument("--remaining-only", action="store_true")
    args = parser.parse_args()
    if (args.startup_only or args.remaining_only) and args.platform != "linux-x64":
        parser.error("--startup-only and --remaining-only require linux-x64")
    checkout = Path(__file__).resolve().parent.parent
    record = pair.admission("NCD-044", args.platform, checkout, args.source_sha,
                            run_id=args.run_id, attempt=args.attempt, owned_children=3)
    require(os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch" and os.getuid() == os.geteuid() != 0,
            "An explicitly dispatched, unprivileged runner is required")
    evidence = pair.owned_evidence(LABEL, args.platform, args.run_id, args.attempt)
    evidence.mkdir(mode=0o700)
    try:
        with TemporaryDirectory(prefix="ncdl-", dir=pair.runner_temp()) as scratch:
            root = Path(scratch)
            package = pair.build(args.platform, checkout, root)
            if not args.startup_only:
                retained = evidence / package.name
                package.rename(retained)
                package = retained
            host = pair.unpack(package, root / "installed", pair.HOSTS[args.platform])
            host_sha = pair.sha256(host)
            require(host_sha == pair.packaged_host_sha(package, host.name),
                    "Wrong installed host bytes")
            record["package"] = {"name": package.name, "sha256": pair.sha256(package),
                                 "hostSha256": host_sha,
                                 "helper": verify_helper(package, host.parent, args.platform)}
            if not args.startup_only and not args.remaining_only:
                record["helperProtocol"] = exercise_helper(host.parent / pair.LINUX_LAUNCH_HELPER,
                                                           root)
            adapter = pair.stock_adapter(args.platform, root)
            program, sources = build_fixture(checkout, root / "fixture")
            record.update(adapterSha256=pair.sha256(adapter), fixtureSha256=pair.sha256(program),
                          fixtureSources=sources)
            if args.startup_only:
                asyncio.run(observe_startup(host, adapter, program, root, evidence, record))
                record["verdict"] = "OBSERVED_ORIGINAL_LAUNCH_STARTUP"
                return 0
            if args.remaining_only:
                asyncio.run(observe_remaining(host, adapter, program, root, evidence, record))
            else:
                asyncio.run(observe(host, adapter, program, root, evidence, record))
        record["verdict"] = ("OBSERVED_IMPLICIT_THRESHOLD_AND_NESTED_ORIGINAL_RSS" if args.remaining_only
                             else "OBSERVED_ORIGINAL_LAUNCH_RSS")
    except Exception as error:
        record.update(verdict="FAILED", error=f"{type(error).__name__}: {error}")
        raise
    finally:
        pair.save(evidence / "summary.json", record)
    return 0


if __name__ == "__main__":
    sys.exit(main())
