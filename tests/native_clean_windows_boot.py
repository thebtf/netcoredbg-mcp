from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import secrets
import shutil
import signal
import socket
import struct
import subprocess
import tempfile
import time
import traceback
import urllib.parse
import urllib.request
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

PUBLISHER = "https://www.microsoft.com/en-us/evalcenter/download-windows-server-2025"
DOWNLOAD = "https://go.microsoft.com/fwlink/?linkid=2345826&clcid=0x409&culture=en-us&country=us"
ALIAS = "https://aka.ms/WinServ2025vhd-enus"
IMAGE = (
    "https://software-static.download.prss.microsoft.com/dbazure/888969d5-f34g-4e03-ac9d-1f9786c66749/"
    "26100.1742.amd64fre.ge_release_svc_refresh.240906-0331_server_serverdatacentereval_en-us.vhdx"
)
ETAG = '"0x7DEF244A2066D9DCF7BD9ABDF684BC9A35AFA9DAC9DF8D9A041A41D907B19D4E"'
IMAGE_BYTES = 11_686_379_520
VHDX_PINS = (
    (0, 512, "cdb9656dd1e50f0dea8ac977502ab436315e5c6a06fb7c3954a1ebfaa0899cea"),
    (65536, 4096, "66e1eebfc35f06621f827ae280ea7652076c1354bbfc89f13f7f805f967e6933"),
    (131072, 4096, "bcf0c7f7a98e4ceba1334918763e7a729168c76d5aba6d55aaeb632a7f5898c3"),
)
GIB = 1024**3
OVERLAY_LIMIT = GIB
RESERVE = 2 * GIB
FRAME_TIMES = (0, 15, 45, 120, 210)
FIRMWARE = Path("/usr/share/OVMF")
KVM = Path("/dev/kvm")
PACKAGES = ("acl", "ovmf", "qemu-system-x86", "qemu-utils", "swtpm")
INTERACTIVE_PACKAGES = ("dosfstools", "mtools", "xorriso")
PUBLISHED_VHDX_SHA256 = "2d175924c8e647969a82e36f931b22397108bd94a030e0e947b7e66e47e0be9a"
INTERACTIVE_OVERLAY_LIMIT = 8 * GIB
INTERACTIVE_SECONDS = 14 * 60
RESULT_BYTES = 128 * 1024**2
PAYLOAD_LIMIT = GIB
GUEST_FILES = Path(__file__).resolve().parent / "fixtures" / "CleanWindowsGuest"
GUEST_SCRIPTS = (
    "GuestEvidence.ps1",
    "Register-GuestObserver.ps1",
    "Observe-Guest.ps1",
    "Invoke-GuestProbe.ps1",
    "Measure-MissingInterpreter.ps1",
)
PAYLOAD_FILES = (
    "candidate.zip",
    "candidate.sha256",
    "stock/netcoredbg.exe",
    "fixture/ProviderAttachFixture.exe",
    "client/CleanWindowsMcpProbe.exe",
)


@dataclass(frozen=True)
class GuestMedia:
    input_iso: Path
    results_disk: Path
    account: str


def utc_now():
    return datetime.now(UTC).isoformat()


class PublisherRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if (req.full_url, newurl) not in ((DOWNLOAD, ALIAS), (ALIAS, IMAGE)):
            host = urllib.parse.urlsplit(newurl).hostname
            raise ValueError(f"Unexpected publisher redirect from {req.full_url} to host {host}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def admit_response(response, records):
    keys = (
        "ETag",
        "Content-Length",
        "Content-Type",
        "Content-Range",
        "Content-Encoding",
        "Last-Modified",
        "Date",
    )
    records.append(
        {
            "url": response.url,
            "status": response.status,
            "headers": {key: response.headers.get(key) for key in keys},
        }
    )
    if (
        response.url != IMAGE
        or response.status != 200
        or response.headers.get("ETag") != ETAG
        or response.headers.get("Content-Length") != str(IMAGE_BYTES)
        or response.headers.get("Content-Range") is not None
        or response.headers.get("Content-Encoding", "identity") != "identity"
    ):
        raise ValueError("Publisher response does not match the pinned evaluation VHDX entity")


def vhdx_header(data, offset):
    signature, stored_crc, sequence = struct.unpack_from("<4sIQ", data)
    crc = 0xFFFFFFFF
    for byte in data[:4] + b"\0" * 4 + data[8:]:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0x82F63B78 if crc & 1 else 0)
    crc ^= 0xFFFFFFFF
    return {
        "offset": offset,
        "sequence": sequence,
        "stored_crc32c": f"{stored_crc:08x}",
        "computed_crc32c": f"{crc:08x}",
        "valid": signature == b"head" and stored_crc == crc,
        "version": struct.unpack_from("<H", data, 66)[0],
        "log_guid_hex": data[48:64].hex(),
    }


def verify_prefix(data, evidence):
    records = []
    evidence["header_ranges"] = records
    for offset, size, expected in VHDX_PINS:
        section = data[offset : offset + size]
        actual = hashlib.sha256(section).hexdigest()
        record = {"offset": offset, "size": len(section), "sha256": actual, "expected": expected}
        records.append(record)
        if len(section) != size or actual != expected:
            raise ValueError(
                f"VHDX header bytes differ from the pinned publisher range at {offset}"
            )
        if offset:
            record.update(vhdx_header(section, offset))
    active, other = sorted(records[1:], key=lambda item: item["sequence"], reverse=True)
    if (
        data[:8] != b"vhdxfile"
        or not (active["valid"] and other["valid"])
        or active["sequence"] == other["sequence"]
        or active["version"] != 1
        or active["log_guid_hex"] != "00" * 16
    ):
        raise ValueError("Pinned VHDX has no verified clean active format-1 header")
    evidence["active_header_offset"] = active["offset"]


def stage_image(destination, evidence):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), PublisherRedirect())
    request = urllib.request.Request(DOWNLOAD, headers={"Accept-Encoding": "identity"})
    limit_seconds = 30 * 60
    transfer: dict[str, int | float] = {"limit_seconds": limit_seconds}
    evidence["transfer"] = transfer
    started = time.monotonic()
    signal.alarm(limit_seconds)
    try:
        with opener.open(request, timeout=20) as response:
            admit_response(response, evidence["responses"])
            offset, size, _ = VHDX_PINS[-1]
            prefix = response.read(offset + size)
            verify_prefix(prefix, evidence)
            sha = hashlib.sha256(prefix)
            with destination.open("xb") as stream:
                stream.write(prefix)
                remaining = IMAGE_BYTES - len(prefix)
                while remaining:
                    chunk = response.read(min(4 * 1024**2, remaining))
                    if not chunk:
                        raise ValueError(f"Truncated VHDX transfer: {remaining} bytes missing")
                    stream.write(chunk)
                    sha.update(chunk)
                    remaining -= len(chunk)
        destination.chmod(0o400)
        evidence["local_sha256"] = sha.hexdigest()
    finally:
        signal.alarm(0)
        transfer["elapsed_seconds"] = round(time.monotonic() - started, 2)
        transfer["bytes_staged"] = destination.stat().st_size if destination.exists() else 0


def command(log, argv, timeout):
    with log.open("wb") as stream:
        subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=stream,
            stderr=subprocess.STDOUT,
            check=True,
            timeout=timeout,
        )


def allow_kvm(stack, output):
    try:
        with KVM.open("r+b"):
            return
    except PermissionError:
        with (output / "kvm-acl-before.txt").open("wb") as stream:
            subprocess.run(["getfacl", "-p", str(KVM)], stdout=stream, check=True, timeout=5)
        stack.callback(
            command,
            output / "kvm-acl-restore.log",
            ["sudo", "-n", "setfacl", f"--restore={output / 'kvm-acl-before.txt'}"],
            5,
        )
        command(
            output / "kvm-acl-grant.log",
            ["sudo", "-n", "setfacl", "-m", f"u:{os.getuid()}:rw", str(KVM)],
            5,
        )
        with KVM.open("r+b"):
            pass


def start_owned(stack, output, scratch, cleanup, name, argv):
    log = stack.enter_context((output / f"{name}.log").open("wb"))
    process = subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=subprocess.STDOUT,
        cwd=scratch,
        env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": str(scratch)},
    )

    def stop():
        prior = process.poll()
        method = "already-exited"
        if prior is None:
            method = "terminate"
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                method = "kill"
                process.kill()
                process.wait(timeout=5)
        cleanup[name] = {
            "pid": process.pid,
            "prior_exit": prior,
            "method": method,
            "exit_code": process.returncode,
        }

    stack.callback(stop)
    return process


def connect_owned(path, process):
    deadline = time.monotonic() + 25
    with ExitStack() as stack:
        connection = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError(f"QEMU exited before QMP: {process.returncode}; see qemu.log")
            try:
                connection.connect(str(path))
            except (FileNotFoundError, ConnectionRefusedError):
                time.sleep(0.1)
            else:
                stack.pop_all()
                return connection
        raise TimeoutError("QEMU did not open its private QMP socket")


class Monitor:
    def __init__(self, connection, trace):
        self.connection = connection
        self.trace = trace
        self.pending = b""
        self.request_id = 0
        self.failure_event = None

    def record(self, direction, message):
        print(
            json.dumps({"utc": utc_now(), "direction": direction, "message": message}),
            file=self.trace,
            flush=True,
        )

    def receive(self, deadline):
        while b"\n" not in self.pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("QMP observation deadline")
            self.connection.settimeout(remaining)
            chunk = self.connection.recv(65536)
            if not chunk:
                raise EOFError("QMP closed its connection")
            self.pending += chunk
        line, self.pending = self.pending.split(b"\n", 1)
        message = json.loads(line)
        self.record("receive", message)
        if message.get("event") in {"BLOCK_IO_ERROR", "GUEST_PANICKED", "SHUTDOWN"}:
            self.failure_event = message
        return message

    def execute(self, name, **arguments):
        self.request_id += 1
        message = {"execute": name, "id": self.request_id, "arguments": arguments}
        self.record("send", message)
        self.connection.settimeout(10)
        self.connection.sendall(json.dumps(message).encode() + b"\r\n")
        deadline = time.monotonic() + 10
        while True:
            reply = self.receive(deadline)
            if reply.get("id") == self.request_id:
                if "error" in reply:
                    raise RuntimeError(f"QMP {name}: {reply['error']}")
                return reply["return"]


def render_answer(account, user_password, admin_password):
    template = (GUEST_FILES / "Autounattend.xml").read_text(encoding="utf-8")
    return (
        template.replace("@ACCOUNT@", account)
        .replace("@USER_PASSWORD@", user_password)
        .replace("@ADMIN_PASSWORD@", admin_password)
    )


def file_sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def stage_payload(source, destination):
    if not source.is_dir() or source.is_symlink():
        raise ValueError("Expected the prepared regular payload directory")
    files = {}
    total = 0
    for child in sorted(source.rglob("*")):
        relative = child.relative_to(source).as_posix()
        if child.is_symlink() or relative.split("/")[0] not in {
            "candidate.zip",
            "candidate.sha256",
            "stock",
            "fixture",
            "client",
        }:
            raise ValueError(f"Unexpected path in the prepared payload: {relative}")
        if child.is_dir():
            continue
        if not child.is_file():
            raise ValueError(f"Expected a regular payload file: {relative}")
        size = child.stat().st_size
        total += size
        if total > PAYLOAD_LIMIT:
            raise ValueError("Prepared guest payload exceeds its media bound")
        staged = destination / relative
        staged.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(child, staged)
        files[relative] = {"bytes": size, "sha256": file_sha256(staged)}
    if any(not files.get(name, {}).get("bytes") for name in PAYLOAD_FILES):
        raise ValueError("Missing a required candidate, stock adapter, fixture, or client input")
    checksum = destination / "candidate.sha256"
    if checksum.stat().st_size > 128:
        raise ValueError("Invalid candidate SHA-256 sidecar size")
    digest = checksum.read_text(encoding="utf-8-sig").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{64}", digest) or digest.lower() != files["candidate.zip"]["sha256"]:
        raise ValueError("Prepared candidate does not match the trusted host SHA-256 sidecar")
    return files


def prepare_guest_media(payload, scratch, output, evidence):
    input_tree = scratch / "input"
    account = "ncd051" + secrets.token_hex(5)
    files = stage_payload(payload, input_tree / "payload")
    scripts = input_tree / "guest"
    scripts.mkdir()
    for name in GUEST_SCRIPTS:
        shutil.copyfile(GUEST_FILES / name, scripts / name)
    answer = render_answer(account, "N1!" + secrets.token_hex(24), "N1!" + secrets.token_hex(24))
    (input_tree / "Autounattend.xml").write_text(answer, encoding="utf-8")
    input_iso = scratch / "input.iso"
    command(
        output / "input-media.log",
        ["xorriso", "-as", "mkisofs", "-J", "-R", "-V", "NCD051IN", "-o", str(input_iso), str(input_tree)],
        60,
    )
    input_iso.chmod(0o400)
    shutil.rmtree(input_tree)
    results_disk = scratch / "results.img"
    with results_disk.open("xb") as stream:
        stream.truncate(RESULT_BYTES)
    command(output / "results-format.log", ["mkfs.fat", "-F", "32", "-n", "NCD051OUT", str(results_disk)], 10)
    command(output / "results-init.log", ["mmd", "-i", str(results_disk), "::/evidence"], 10)
    evidence["media"] = {
        "setup": "implicit removable read-only Autounattend.xml (specialize, oobeSystem)",
        "account": account,
        "input_volume": "NCD051IN",
        "input_iso_sha256": file_sha256(input_iso),
        "answer_template_sha256": file_sha256(GUEST_FILES / "Autounattend.xml"),
        "results_volume": "NCD051OUT",
        "payload_files": files,
        "guest_script_sha256": {name: file_sha256(GUEST_FILES / name) for name in GUEST_SCRIPTS},
    }
    return GuestMedia(input_iso, results_disk, account)


def read_observation(path):
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError(f"Expected a guest observation object in {path.name}")
    return value


def export_guest_results(media, output, evidence):
    if not isinstance(evidence["cleanup"].get("qemu", {}).get("exit_code"), int):
        raise RuntimeError("Cannot export guest evidence without an observed QEMU exit")
    export = output / "guest"
    export.mkdir()
    command(
        output / "results-export.log",
        ["mcopy", "-i", str(media.results_disk), "-s", "::/evidence", str(export)],
        30,
    )
    receipts = export / "evidence"
    record = receipts / "guest-completion.json"
    if record.exists():
        evidence["guest_completion"] = read_observation(record)


def require_guest_completion(media, output, evidence):
    guest = evidence.get("guest_completion", {})
    receipts = output / "guest" / "evidence"
    required = (
        "specialize.json",
        "observer-start.json",
        "windows.json",
        "interactive-session.json",
        "interpreter-machine.json",
        "interpreter-user.json",
        "interpreter-launch-control.json",
        "process-starts.json",
        "user-completion.json",
        "client/inputs.json",
        "client/setup-process.json",
        "client/stdio.client-to-server.jsonl",
        "client/stdio.server-to-client.jsonl",
        "client/receiver-before.json",
        "client/receiver-after.json",
        "client/receiver-exit.json",
        "client/terminal.json",
    )
    if guest.get("status") != "completed" or guest.get("account") != media.account:
        raise RuntimeError(f"Guest did not complete the admitted journey: {guest.get('phase', 'no receipt')}")
    missing = [name for name in required if not (receipts / name).is_file()]
    if missing:
        raise RuntimeError(f"Guest completion is missing original evidence: {', '.join(missing)}")
    windows = read_observation(receipts / "windows.json")
    session = read_observation(receipts / "interactive-session.json")
    consumer = read_observation(receipts / "user-completion.json")
    control = read_observation(receipts / "interpreter-launch-control.json")
    terminal = read_observation(receipts / "client" / "terminal.json")
    session_id = guest.get("consoleSessionId")
    if (
        windows.get("installationType") != "Server"
        or not isinstance(session_id, int)
        or session_id <= 0
        or session.get("sessionId") != session_id
        or session.get("consoleSessionId") != session_id
        or session.get("desktop") != "Default"
        or session.get("windowStation") != "WinSta0"
        or session.get("userInteractive") is not True
    ):
        raise RuntimeError("Guest observations do not establish the interactive Desktop Experience session")
    evidence["desktop_experience"] = "observed-in-standard-user-console-session"
    if (
        control.get("createdProcess") is not False
        or control.get("nativeErrorCode") != 2
        or control.get("sessionId") != session_id
        or not control.get("launcherPid")
        or control.get("launcherPid") != consumer.get("launcherPid")
    ):
        raise RuntimeError("Missing attributed Windows interpreter launch failure")
    if (
        terminal.get("stdinClosed") is not True
        or terminal.get("stdoutEof") is not True
        or terminal.get("forcedCleanup") is not False
        or terminal.get("peerExitCode") != 0
        or terminal.get("fixtureExitCode") != 0
    ):
        raise RuntimeError("Original consumer evidence does not establish natural EOF and fixture retirement")


def wait_for_guest_shutdown(monitor, process, output, evidence):
    started = time.monotonic()
    monitor.execute("cont")
    for seconds in (240, INTERACTIVE_SECONDS):
        while monitor.failure_event is None and time.monotonic() < started + seconds:
            try:
                monitor.receive(started + seconds)
            except TimeoutError:
                break
        event = monitor.failure_event
        if event is not None:
            status = monitor.execute("query-status")
            evidence["guest_stop"] = {"event": event, "status": status}
            if (
                event.get("event") != "SHUTDOWN"
                or event.get("data", {}).get("guest") is not True
                or event.get("data", {}).get("reason") != "guest-shutdown"
                or status.get("status") != "shutdown"
                or status.get("running") is not False
            ):
                raise RuntimeError("Guest stopped without an orderly Windows shutdown")
            monitor.execute("quit")
            if process.wait(timeout=10) != 0:
                raise RuntimeError("QEMU did not exit successfully after guest shutdown")
            return
        frame = output / f"frame-{seconds:03d}.png"
        monitor.execute("screendump", filename=str(frame), format="png")
        evidence["frames"].append({"file": frame.name, "sha256": file_sha256(frame)})
    raise TimeoutError("No guest shutdown within the bounded interactive setup and observation window")


def boot(stack, scratch, output, evidence, cleanup, media=None):
    base = scratch / "evaluation.vhdx"
    overlay = scratch / "writes.qcow2"
    command(
        output / "overlay-create.log",
        ["qemu-img", "create", "-f", "qcow2", "-F", "vhdx", "-b", str(base), str(overlay)],
        20,
    )
    variables = scratch / "ovmf-vars.fd"
    shutil.copyfile(FIRMWARE / "OVMF_VARS_4M.ms.fd", variables)
    tpm = scratch / "tpm"
    tpm.mkdir()
    tpm_socket = scratch / "tpm.sock"
    swtpm = start_owned(
        stack,
        output,
        scratch,
        cleanup,
        "swtpm",
        [
            "swtpm",
            "socket",
            "--tpm2",
            "--tpmstate",
            f"dir={tpm}",
            "--ctrl",
            f"type=unixio,path={tpm_socket}",
        ],
    )
    deadline = time.monotonic() + 5
    while not tpm_socket.is_socket():
        if swtpm.poll() is not None or time.monotonic() >= deadline:
            raise RuntimeError(f"swtpm did not open its private socket; exit={swtpm.poll()}")
        time.sleep(0.1)
    qmp_socket = scratch / "qmp.sock"
    limit = OVERLAY_LIMIT if media is None else INTERACTIVE_OVERLAY_LIMIT
    argv = [
        "prlimit",
        f"--fsize={limit}:{limit}",
        "--",
        "qemu-system-x86_64",
        "-machine",
        "q35,accel=kvm,smm=on,dump-guest-core=off",
        "-cpu",
        "host",
        "-smp",
        "2",
        "-m",
        "4096",
        "-no-user-config",
        "-nodefaults",
        "-global",
        "driver=cfi.pflash01,property=secure,value=on",
        "-drive",
        f"if=pflash,format=raw,readonly=on,file={FIRMWARE / 'OVMF_CODE_4M.ms.fd'}",
        "-drive",
        f"if=pflash,format=raw,file={variables}",
        "-chardev",
        f"socket,id=tpm,path={tpm_socket}",
        "-tpmdev",
        "emulator,id=tpm,chardev=tpm",
        "-device",
        "tpm-tis,tpmdev=tpm",
        "-device",
        "VGA",
        "-display",
        "none",
        "-nic",
        "none",
        "-drive",
        f"if=none,id=os,format=qcow2,file={overlay},rerror=stop,werror=stop",
        "-device",
        "ide-hd,drive=os,bus=ide.0,bootindex=1",
        "-qmp",
        f"unix:{qmp_socket},server=on,wait=off",
        "-S",
        "-no-shutdown",
    ]
    if media is not None:
        argv.extend(
            [
                "-drive",
                f"if=none,id=inputs,format=raw,media=cdrom,readonly=on,file={media.input_iso}",
                "-device",
                "ide-cd,drive=inputs,bus=ide.1",
                "-device",
                "qemu-xhci,id=xhci",
                "-drive",
                f"if=none,id=results,format=raw,file={media.results_disk},rerror=stop,werror=stop",
                "-device",
                "usb-storage,bus=xhci.0,drive=results,removable=on",
            ]
        )
    evidence["qemu_command"] = argv
    process = start_owned(stack, output, scratch, cleanup, "qemu", argv)
    with (
        connect_owned(qmp_socket, process) as connection,
        (output / "qmp.jsonl").open("w", encoding="utf-8") as trace,
    ):
        monitor = Monitor(connection, trace)
        if "QMP" not in monitor.receive(time.monotonic() + 10):
            raise RuntimeError("Missing QMP greeting")
        monitor.execute("qmp_capabilities")
        evidence["kvm"] = monitor.execute("query-kvm")
        if not evidence["kvm"]["enabled"]:
            raise RuntimeError("QEMU did not enable KVM")
        blocks = monitor.execute("query-block")
        if media is not None:
            inserted = {node["inserted"]["file"]: node["inserted"]["ro"] for node in blocks if "inserted" in node}
            if inserted.get(str(media.input_iso)) is not True or inserted.get(str(media.results_disk)) is not False:
                raise RuntimeError("QMP did not confirm read-only input and read-write results media")
            wait_for_guest_shutdown(monitor, process, output, evidence)
            return
        start = time.monotonic()
        monitor.execute("cont")
        for seconds in FRAME_TIMES:
            while time.monotonic() < start + seconds and monitor.failure_event is None:
                try:
                    monitor.receive(start + seconds)
                except TimeoutError:
                    break
            status = monitor.execute("query-status")
            frame = output / f"frame-{seconds:03d}.png"
            monitor.execute("screendump", filename=str(frame), format="png")
            with frame.open("rb") as stream:
                frame_sha = hashlib.file_digest(stream, "sha256").hexdigest()
            evidence["frames"].append(
                {
                    "file": frame.name,
                    "elapsed_seconds": round(time.monotonic() - start, 2),
                    "qemu_status": status,
                    "sha256": frame_sha,
                }
            )
            if monitor.failure_event is not None or not status["running"]:
                raise RuntimeError(f"QEMU stopped: {status}; event={monitor.failure_event}")


def host_admission(env, system, machine, interactive):
    required = {
        "GITHUB_ACTIONS": "true",
        "GITHUB_REPOSITORY": "thebtf/netcoredbg-mcp",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_JOB": "clean-windows-interactive" if interactive else "clean-windows-boot",
        "GITHUB_RUN_ATTEMPT": "1",
        "BOOT_CARD": "NCD-051",
        "BOOT_SCOPE": "preflight",
        "BOOT_MODE": "preflight" if interactive else "diagnostic",
        "BOOT_PLATFORM": "windows-x64",
    }
    if interactive:
        required.update(
            RUNNER_OS="Linux",
            RUNNER_ARCH="X64",
            RUNNER_ENVIRONMENT="github-hosted",
            ImageOS="ubuntu24",
        )
        ref = env.get("GITHUB_REF", "")
        workflow = f"thebtf/netcoredbg-mcp/.github/workflows/native-replacement.yml@{ref}"
        if (
            not re.fullmatch(r"[1-9][0-9]*", env.get("GITHUB_RUN_ID", ""))
            or not ref.startswith("refs/heads/")
            or env.get("GITHUB_WORKFLOW_REF") != workflow
            or not re.fullmatch(r"[0-9a-f]{40}", env.get("GITHUB_SHA", ""))
        ):
            raise SystemExit("Missing exact branch dispatch identity for the NCD-051 interactive job")
    if system != "Linux" or machine != "x86_64" or any(env.get(key) != value for key, value in required.items()):
        raise SystemExit("This probe runs only on the first exact NCD-051 hosted dispatch for its selected mode")
    return required


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--interactive", type=Path, metavar="PAYLOAD_DIRECTORY")
    payload = parser.parse_args().interactive
    interactive = payload is not None
    required = host_admission(os.environ, platform.system(), platform.machine(), interactive)

    def interrupted(signum, _frame):
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        raise InterruptedError(signal.Signals(signum).name)

    def transfer_deadline(_signum, _frame):
        raise TimeoutError("Publisher transfer exceeded its deadline")

    signal.signal(signal.SIGINT, interrupted)
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGALRM, transfer_deadline)
    runner_temp = Path(os.environ["RUNNER_TEMP"])
    output = runner_temp / ("ncd-051-interactive-evidence" if interactive else "ncd-051-boot-evidence")
    output.mkdir(mode=0o700)
    identity = {
        key: os.environ.get(key)
        for key in (
            *required,
            "GITHUB_RUN_ID",
            "GITHUB_SHA",
            "GITHUB_WORKFLOW_SHA",
            "GITHUB_WORKFLOW_REF",
            "ImageOS",
            "ImageVersion",
        )
    }
    image = {
        "publisher": PUBLISHER,
        "download": DOWNLOAD,
        "expected_url": IMAGE,
        "expected_size": IMAGE_BYTES,
        "expected_etag": ETAG,
        "responses": [],
    }
    evidence = {
        "identity": identity,
        "image": image,
        "frames": [],
        "cleanup": {},
        "started_utc": utc_now(),
        "desktop_experience": "not-assessed",
    }
    if interactive:
        identity["GITHUB_REF"] = os.environ["GITHUB_REF"]
        image["expected_sha256"] = PUBLISHED_VHDX_SHA256
    overlay_limit = INTERACTIVE_OVERLAY_LIMIT if interactive else OVERLAY_LIMIT
    packages = PACKAGES + INTERACTIVE_PACKAGES if interactive else PACKAGES
    stage = "checkout"
    scratch = None
    try:
        sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True, timeout=5).strip()
        identity["checked_out_sha"] = sha
        if sha != identity["GITHUB_SHA"] or sha != identity["GITHUB_WORKFLOW_SHA"]:
            raise RuntimeError("The checked-out SHA does not match the dispatched workflow SHA")
        with ExitStack() as stack:
            scratch = Path(
                stack.enter_context(tempfile.TemporaryDirectory(prefix="ncd051-", dir=runner_temp))
            )
            stage = "host-admission"
            free = shutil.disk_usage(scratch).free
            evidence["host"] = {
                "kernel": platform.release(),
                "kvm_device_present": KVM.exists(),
                "free_bytes_before_provision": free,
                "reserved_bytes": RESERVE,
                "overlay_file_limit_bytes": overlay_limit,
            }
            if not KVM.exists():
                raise RuntimeError("The hosted runner has no /dev/kvm")
            command(output / "apt-update.log", ["sudo", "-n", "apt-get", "update"], 75)
            command(
                output / "apt-install.log",
                ["sudo", "-n", "apt-get", "install", "-y", "--no-install-recommends", *packages],
                120,
            )
            command(output / "host-packages.log", ["dpkg-query", "-W", *packages], 10)
            allow_kvm(stack, output)
            free = shutil.disk_usage(scratch).free
            evidence["host"]["free_bytes_before_transfer"] = free
            needed = IMAGE_BYTES + RESERVE
            if payload is not None:
                needed += overlay_limit + 2 * PAYLOAD_LIMIT + RESULT_BYTES
            if free < needed:
                raise RuntimeError(f"Free scratch {free} bytes is below image and reserves {needed}")
            media = None
            if payload is not None:
                stage = "guest-media"
                if payload != runner_temp / "ncd-051-payload" or payload.resolve() != payload:
                    raise ValueError("Interactive inputs must be at the owned runner temp payload path")
                media = prepare_guest_media(payload, scratch, output, evidence)
            stage = "publisher-image"
            stage_image(scratch / "evaluation.vhdx", image)
            if media is not None and image.get("local_sha256") != PUBLISHED_VHDX_SHA256:
                raise ValueError("Complete VHDX SHA-256 differs from the admitted original boot observation")
            stage = "guest-observation"
            if media is None:
                boot(stack, scratch, output, evidence, evidence["cleanup"])
            else:
                try:
                    with ExitStack() as guest_stack:
                        boot(guest_stack, scratch, output, evidence, evidence["cleanup"], media)
                finally:
                    if "qemu" in evidence["cleanup"]:
                        try:
                            export_guest_results(media, output, evidence)
                        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                            evidence["results_export_failure"] = str(error)
                stage = "guest-evidence"
                require_guest_completion(media, output, evidence)
            stage = "cleanup"
        evidence["outcome"] = "interactive-transport-observed" if interactive else "observation-window-ended"
        return 0
    except (OSError, EOFError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        evidence["outcome"] = "interactive-incomplete" if interactive else "diagnostic-stopped"
        evidence["failure"] = {"stage": stage, "type": type(error).__name__, "message": str(error)}
        trace = traceback.format_exc()
        (output / "failure.log").write_text(trace, encoding="utf-8")
        print(trace, flush=True)
        return 1
    finally:
        evidence["cleanup"]["scratch_removed"] = scratch is None or not scratch.exists()
        evidence["cleanup"]["free_bytes_after"] = shutil.disk_usage(runner_temp).free
        evidence["ended_utc"] = utc_now()
        (output / "observation.json").write_text(
            json.dumps(evidence, indent=2) + "\n", encoding="utf-8"
        )


if __name__ == "__main__":
    raise SystemExit(main())
