from __future__ import annotations

import hashlib
import json
import os
import platform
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


def boot(stack, scratch, output, evidence, cleanup):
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
    argv = [
        "prlimit",
        f"--fsize={OVERLAY_LIMIT}:{OVERLAY_LIMIT}",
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
        monitor.execute("query-block")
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


def main():
    required = {
        "GITHUB_ACTIONS": "true",
        "GITHUB_REPOSITORY": "thebtf/netcoredbg-mcp",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_JOB": "clean-windows-boot",
        "GITHUB_RUN_ATTEMPT": "1",
        "BOOT_CARD": "NCD-051",
        "BOOT_SCOPE": "preflight",
        "BOOT_MODE": "diagnostic",
        "BOOT_PLATFORM": "windows-x64",
    }
    if (
        platform.system() != "Linux"
        or platform.machine() != "x86_64"
        or any(os.environ.get(key) != value for key, value in required.items())
    ):
        raise SystemExit("This probe runs only on the first exact NCD-051 hosted boot dispatch")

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
    output = runner_temp / "ncd-051-boot-evidence"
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
                "overlay_file_limit_bytes": OVERLAY_LIMIT,
            }
            if not KVM.exists():
                raise RuntimeError("The hosted runner has no /dev/kvm")
            command(output / "apt-update.log", ["sudo", "-n", "apt-get", "update"], 75)
            command(
                output / "apt-install.log",
                ["sudo", "-n", "apt-get", "install", "-y", "--no-install-recommends", *PACKAGES],
                120,
            )
            command(output / "host-packages.log", ["dpkg-query", "-W", *PACKAGES], 10)
            allow_kvm(stack, output)
            free = shutil.disk_usage(scratch).free
            evidence["host"]["free_bytes_before_transfer"] = free
            if free < IMAGE_BYTES + RESERVE:
                raise RuntimeError(
                    f"Free scratch {free} bytes is below image plus reserve {IMAGE_BYTES + RESERVE}"
                )
            stage = "publisher-image"
            stage_image(scratch / "evaluation.vhdx", image)
            stage = "guest-observation"
            boot(stack, scratch, output, evidence, evidence["cleanup"])
            stage = "cleanup"
        evidence["outcome"] = "observation-window-ended"
        return 0
    except (OSError, EOFError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        evidence["outcome"] = "diagnostic-stopped"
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
