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
from pathlib import Path, PureWindowsPath
from zipfile import BadZipFile, ZipFile

from tests import native_clean_windows_overlay as overlay_answer
from tests.native_clean_windows_payload import CANDIDATE_SHA256, LOOSE_PROFILE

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
KVM_MACHINE = "q35,accel=kvm,smm=on,dump-guest-core=off"
PACKAGES = ("acl", "ovmf", "qemu-system-x86", "qemu-utils", "swtpm")
INTERACTIVE_PACKAGES = ("dosfstools", "guestfish", "mtools", "python3-guestfs", "xorriso")
PUBLISHED_VHDX_SHA256 = "2d175924c8e647969a82e36f931b22397108bd94a030e0e947b7e66e47e0be9a"
ORIGINAL_APPHOST_SHA256 = "73f7f989fae34e185cbd7f83d74a44b9582f1c026e2fda80365efd1337efd86d"
INTERACTIVE_OVERLAY_LIMIT = 8 * GIB
INTERACTIVE_SECONDS = 20 * 60
RESULT_BYTES = 128 * 1024**2
PAYLOAD_LIMIT = GIB
STOCK_FIRST_SCOPE = "stock-first"
LOOSE_STOCK_SCOPE = "stock-first-loose"
STOCK_FIRST_SCOPES = (STOCK_FIRST_SCOPE, LOOSE_STOCK_SCOPE)
GUEST_PAIRED_SCOPE = "guest-paired"
ASSEMBLED_SCOPE = "candidate-windows"
GUEST_FIXTURE = "fixture/CleanWindowsReceiver.exe"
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
    answer: bytes = b""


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


def allow_kvm(stack, output, phase):
    try:
        with KVM.open("r+b"):
            return
    except PermissionError:
        baseline = output / f"{phase}-acl-before.txt"
        with baseline.open("wb") as stream:
            subprocess.run(["getfacl", "-p", str(KVM)], stdout=stream, check=True, timeout=5)
        stack.callback(command, output / f"{phase}-acl-restore.log",
                       ["sudo", "-n", "setfacl", f"--restore={baseline}"], 5)
        command(
            output / f"{phase}-acl-grant.log",
            ["sudo", "-n", "setfacl", "-m", f"u:{os.getuid()}:rw", str(KVM)],
            5,
        )
        with KVM.open("r+b"):
            pass


def prepare_appliance_host(scratch, kernel: Path, modules: Path):
    report = {"kernelPresent": kernel.is_file(), "modulesPresent": modules.is_dir(), "kernelReadable": False}
    if report["kernelPresent"]:
        report["kernelReadable"] = os.access(kernel, os.R_OK)
    if report["kernelPresent"] and report["modulesPresent"] and not report["kernelReadable"]:
        # Ubuntu may restrict vmlinuz to root. The rootless appliance reads only our copy.
        copy = scratch / kernel.name
        with copy.open("xb") as output:
            subprocess.run(["sudo", "-n", "cat", "--", str(kernel)], stdin=subprocess.DEVNULL,
                           stdout=output, check=True, timeout=15)
        size = kernel.stat().st_size
        if not size or copy.stat().st_size != size:
            raise ValueError("The runner's private appliance kernel copy is incomplete")
        report["kernelCopySha256"] = file_sha256(copy)
        os.environ["SUPERMIN_KERNEL"] = str(copy)
        os.environ["SUPERMIN_MODULES"] = str(modules)
    os.environ["LIBGUESTFS_CACHEDIR"] = str(scratch)
    return report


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


def stage_payload(source, destination, *, guest_paired=False):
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
    required = list(PAYLOAD_FILES)
    if guest_paired:
        required[3] = GUEST_FIXTURE
        required += ["fixture/CleanWindowsReceiver.dll", "fixture/CleanWindowsReceiver.runtimeconfig.json", "fixture/coreclr.dll"]
        require(PAYLOAD_FILES[3] not in files, "Paired guest inputs include the historical hosted-only fixture")
    if any(not files.get(name, {}).get("bytes") for name in required):
        raise ValueError("Missing a required candidate, stock adapter, fixture, or client input")
    checksum = destination / "candidate.sha256"
    if checksum.stat().st_size > 128:
        raise ValueError("Invalid candidate SHA-256 sidecar size")
    digest = checksum.read_text(encoding="utf-8-sig").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{64}", digest) or digest.lower() != files["candidate.zip"]["sha256"]:
        raise ValueError("Prepared candidate does not match the trusted host SHA-256 sidecar")
    return files


def installed_executable_hashes(archive, *, guest_paired=False):
    members = {"host": "NetCoreDbg.Mcp.Stateless.exe", "bridge": "bridge/FlaUIBridge.exe"}
    if guest_paired:
        members["server"] = "NetCoreDbg.Mcp.Stateless.dll"
    hashes = {}
    try:
        with ZipFile(archive) as package:
            for role, name in members.items():
                if package.namelist().count(name) != 1 or not 0 < package.getinfo(name).file_size <= PAYLOAD_LIMIT:
                    raise ValueError(f"Expected one nonempty installed executable: {name}")
                with package.open(name) as stream:
                    digest = hashlib.sha256()
                    while chunk := stream.read(1024 * 1024):
                        digest.update(chunk)
                    hashes[role] = digest.hexdigest()
    except BadZipFile as error:
        raise ValueError("Invalid installed package archive") from error
    if not guest_paired and hashes["host"] != ORIGINAL_APPHOST_SHA256:
        raise ValueError("Staged apphost does not match the original installed apphost SHA-256")
    return hashes


def retain_failed_boot_markers(scratch, output, evidence):
    """Retain fixed setup identifiers without altering the failure disposition."""
    overlay = Path(scratch) / "writes.qcow2"
    exit_code = evidence.get("cleanup", {}).get("qemu", {}).get("exit_code")
    partition = evidence.get("answer_overlay", {}).get("windows_partition")
    try:
        if type(exit_code) is not int or not overlay.is_file() or not partition:
            raise overlay_answer.OverlayError("No stopped owned QEMU with a staged Windows volume")
        subprocess.run(
            ["timeout", "--kill-after=5s", "100s", "/usr/bin/python3", overlay_answer.__file__,
             str(overlay), str(output), str(scratch), partition],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            check=True, timeout=110,
        )
        evidence["setup_markers"] = json.loads((Path(output) / overlay_answer.POSTMORTEM_FILE).read_bytes())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        evidence["setup_markers_failure"] = {"type": type(error).__name__, "status": "not-retained"}


def require_registered_package(record, identity, files, executables):
    observer = record['observer']
    require(record['card'] == observer['card'] == 'NCD-047'
            and record['platform'] == observer['platform'] == 'windows-x64'
            and observer['sourceSha'] == identity['GITHUB_SHA']
            and observer['runId'] == int(identity['GITHUB_RUN_ID'])
            and observer['attempt'] == int(identity['GITHUB_RUN_ATTEMPT'])
            and record['packageSha256'] == files['candidate.zip']['sha256']
            and record['hostSha256'] == executables['host']
            and record['packageMembers']['bridge/FlaUIBridge.exe'] == executables['bridge']
            and record['packageMembers']['NetCoreDbg.Mcp.Stateless.dll'] == executables['server'],
            'The registered Windows package differs from the guest input or observing job')
    if identity.get('BOOT_MODE') == 'qualification':
        require(all(record.get(key) == observer.get(key) for key in ('sourceSha', 'runId', 'attempt')),
                'Qualification may not substitute a prior registered package')


def prepare_guest_media(payload, scratch, output, evidence, *, scope="preflight"):
    input_tree = scratch / "input"
    account = "ncd051" + secrets.token_hex(5)
    guest_paired = scope in (GUEST_PAIRED_SCOPE, ASSEMBLED_SCOPE)
    files = stage_payload(payload, input_tree / "payload", guest_paired=guest_paired)
    if not guest_paired and files["candidate.zip"]["sha256"] != CANDIDATE_SHA256:
        raise ValueError("Staged archive does not match the authenticated historical package")
    if scope == LOOSE_STOCK_SCOPE:
        require(all(files.get(f"fixture/{name}", {}).get("sha256") == digest for name, digest in LOOSE_PROFILE.items())
                and files[PAYLOAD_FILES[2]]["sha256"] == "23fc802866a03c5aa02484937d61ecbccf0ca731718d1840b0871f153340a823",
                "The staged loose profile or original Samsung stock adapter differs from the authenticated files")
    if scope == ASSEMBLED_SCOPE:
        require(all(files.get(name, {}).get("bytes") for name in ("client/CleanWindowsMcpProbe.dll", "client/coreclr.dll")),
                "The assembled guest requires the self-contained SDK probe and private CLR on its input ISO")
    if guest_paired:
        require(files[PAYLOAD_FILES[2]]["sha256"] == "23fc802866a03c5aa02484937d61ecbccf0ca731718d1840b0871f153340a823",
                "Paired guest input is not the authenticated Samsung stock adapter")
        runtime = read_observation(input_tree / "payload/fixture/CleanWindowsReceiver.runtimeconfig.json").get("runtimeOptions")
        require(isinstance(runtime, dict) and runtime.get("includedFrameworks") == [
                    {"name": name, "version": "8.0.34"} for name in ("Microsoft.NETCore.App", "Microsoft.WindowsDesktop.App")]
                and "framework" not in runtime and "frameworks" not in runtime,
                "Paired guest fixture is not the intended self-contained Windows Desktop runtime")
    executables = installed_executable_hashes(input_tree / "payload" / "candidate.zip", guest_paired=guest_paired)
    if scope == ASSEMBLED_SCOPE:
        record = read_observation(payload.parent / "ncd-051-host-inputs/candidate.json")
        require_registered_package(record, evidence["identity"], files, executables)
        evidence["candidate"] = record
    scripts = input_tree / "guest"
    scripts.mkdir()
    if scope in STOCK_FIRST_SCOPES:
        (scripts / STOCK_FIRST_SCOPE).touch()
    if guest_paired:
        (scripts / GUEST_PAIRED_SCOPE).touch()
    if scope == ASSEMBLED_SCOPE:
        (scripts / "guest-product").touch()
    for name in GUEST_SCRIPTS:
        shutil.copyfile(GUEST_FILES / name, scripts / name)
    answer = render_answer(
        account, "N1!" + secrets.token_hex(24), "N1!" + secrets.token_hex(24)
    ).encode("utf-8")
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
        "setup": (
            "generated answer staged at implicit search order 2 "
            "(%WINDIR%\\Panther\\Unattend\\Unattend.xml) inside the private overlay; "
            "payload delivered on a read-only optical ISO"
        ),
        "account": account,
        "input_volume": "NCD051IN",
        "input_iso_sha256": file_sha256(input_iso),
        "answer_template_sha256": file_sha256(GUEST_FILES / "Autounattend.xml"),
        "answer_location": overlay_answer.LOCATION,
        "answer_bytes": len(answer),
        "answer_sha256": hashlib.sha256(answer).hexdigest(),
        "results_volume": "NCD051OUT",
        "payload_files": files,
        "installed_executables": executables,
        "guest_script_sha256": {name: file_sha256(GUEST_FILES / name) for name in GUEST_SCRIPTS},
    }
    if guest_paired:
        evidence["media"]["fixture_profile"] = GUEST_PAIRED_SCOPE
    if scope == LOOSE_STOCK_SCOPE:
        evidence["media"]["fixture_profile"] = "self-contained-multi-file-apphost"
    return GuestMedia(input_iso, results_disk, account, answer)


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
        if all((receipts / name).is_file() for name in ("windows.json", "interactive-session.json")):
            try:
                observe_guest_desktop(receipts, evidence, media.account)
            except (OSError, ValueError, RuntimeError) as error:
                evidence["desktop_observation_failure"] = str(error)


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def positive_int(value):
    return type(value) is int and value > 0


def zero_exit(value):
    return type(value) is int and value == 0


def observed_path(value):
    path = PureWindowsPath(value)
    require(path.is_absolute() and len(path.drive) == 2 and ".." not in path.parts,
            "Guest did not record an absolute local Windows path")
    return path


def within_windows(path, root):
    path, root = PureWindowsPath(path), PureWindowsPath(root)
    return (path.is_absolute() and root.is_absolute() and ".." not in path.parts
            and ".." not in root.parts and path.is_relative_to(root))


def observe_guest_desktop(receipts, evidence, account):
    guest = evidence.get("guest_completion", {})
    windows = read_observation(receipts / "windows.json")
    session = read_observation(receipts / "interactive-session.json")
    session_id = guest.get("consoleSessionId")
    licenses = windows.get("licenses")
    require(
        guest.get("account") == account and positive_int(guest.get("explorerPid")) and positive_int(session_id)
        and windows.get("installationType") == "Server" and windows.get("is64Bit") is True
        and str(windows.get("editionId", "")).endswith("DatacenterEval")
        and isinstance(licenses, list) and len(licenses) == 1 and isinstance(licenses[0], dict)
        and (licenses[0].get("LicenseStatus") == 1 or (
            licenses[0].get("LicenseStatus") == 2 and positive_int(licenses[0].get("GracePeriodRemaining"))))
        and str(session.get("user", "")).partition("\\")[2].casefold() == account
        and isinstance(session.get("userSid"), str) and re.fullmatch(r"S-1-5-21-(?:[0-9]+-){3}[0-9]+", session["userSid"])
        and session["userSid"] == guest.get("userSid") and isinstance(session.get("groupSids"), list)
        and "S-1-5-32-545" in session["groupSids"] and "S-1-5-32-544" not in session["groupSids"]
        and positive_int(session.get("pid")) and session.get("sessionId") == session_id
        and session.get("consoleSessionId") == session_id and session.get("desktop") == "Default"
        and session.get("windowStation") == "WinSta0" and session.get("userInteractive") is True,
        "Guest observations do not establish the interactive Desktop Experience session",
    )
    evidence["desktop_experience"] = "observed-in-standard-user-console-session"
    return session


def require_payload_receipts(receipts, staged, control, client, *, arm="client"):
    directory = receipts / arm
    inputs = read_observation(directory / "inputs.json")
    positive = read_observation(directory / "package-digest.json")
    negative = read_observation(receipts / "digest-control/package-digest.json")
    reject = read_observation(receipts / "digest-control/failure.json")
    wrapper = read_observation(receipts / "digest-control.json")
    files = staged["payload_files"]
    digest = files["candidate.zip"]["sha256"]
    client_image = observed_path(client["imagePath"])
    media = client_image.parent.parent
    candidate = media / "candidate.zip"
    require(client_image == PureWindowsPath(media.anchor) / "payload" / PAYLOAD_FILES[4]
            and observed_path(positive["path"]) == observed_path(negative["path"]) == candidate,
            "Digest receipts do not name the candidate on the admitted client input media")
    require(positive.get("accepted") is True and positive.get("actual") == positive.get("expected") == digest
            and inputs.get("packageSha256") == digest,
            "The successful package receipt does not match the staged candidate")
    wrong_digest = ("1" if digest.startswith("0") else "0") + digest[1:]
    require(negative.get("accepted") is False and negative.get("actual") == digest and negative.get("expected") == wrong_digest
            and positive_int(wrapper.get("pid")) and type(wrapper.get("exitCode")) is int and wrapper["exitCode"] == 1
            and wrapper.get("workspaceEmpty") is True
            and "Candidate archive SHA-256 mismatch. No payload was extracted or started." in reject["error"],
            "Missing the separate wrong-digest admission rejection and empty workspace receipt")
    scratch = observed_path(control["workingDirectory"])
    require(scratch.name == "NCD051Probe" and observed_path(control["executable"]) == scratch / "python.exe",
            "The interpreter control did not target the known-absent executable in the probe scratch directory")
    refusal = observed_path(wrapper.get("workspace"))
    require(refusal.parent == scratch and refusal.name == "digest-control",
            "The wrong-digest control did not refuse in its own probe scratch workspace")
    workspace = scratch / arm
    guest_paired = staged.get("fixture_profile") == GUEST_PAIRED_SCOPE
    fixture = GUEST_FIXTURE if guest_paired else PAYLOAD_FILES[3]
    identities = {
        "host": (workspace / "installed/NetCoreDbg.Mcp.Stateless.exe", staged["installed_executables"]["host"]),
        "bridge": (workspace / "installed/bridge/FlaUIBridge.exe", staged["installed_executables"]["bridge"]),
        "stock": (workspace / PAYLOAD_FILES[2], files[PAYLOAD_FILES[2]]["sha256"]),
        "fixture": (workspace / fixture, files[fixture]["sha256"]),
    }
    if guest_paired:
        server = read_observation(directory / "installed-server.json")
        require(observed_path(server["path"]) == workspace / "installed/NetCoreDbg.Mcp.Stateless.dll"
                and server["sha256"] == staged["installed_executables"]["server"],
                "Guest server identity does not match the admitted consumer bundle")
    for role, (path, sha) in identities.items():
        identity = inputs[role]
        require(observed_path(identity["path"]) == path and identity["sha256"] == sha,
                f"Guest {role} identity does not match the staged executable")
    for role in ("stock", "fixture"):
        actual = inputs[role + "Files"]
        expected_files = {PureWindowsPath(name.split("/", 1)[1]): entry["sha256"]
                          for name, entry in files.items() if name.startswith(role + "/")}
        actual_files = {PureWindowsPath(entry["relativePath"]): entry["sha256"] for entry in actual}
        require(len(actual) == len(actual_files) and actual_files == expected_files,
                f"Guest {role} file set does not match the staged input tree")
    paths = {role: path for role, (path, _) in identities.items()}
    paths["workspace"] = workspace
    paths["client"] = client_image
    paths["refusal"] = refusal
    return paths, wrapper["pid"]


def require_setup(receipts, paths):
    setup = read_observation(receipts / "client/setup.stdout.json")["mcpServers"]["netcoredbg"]
    require(observed_path(setup["command"]) == paths["host"] and setup["args"] == ["--legacy-compat", "--project-from-cwd"]
            and {name: observed_path(value) for name, value in setup["env"].items()} == {
                "NETCOREDBG_PATH": paths["stock"], "FLAUI_BRIDGE_PATH": paths["bridge"]},
            "Public setup did not name the admitted apphost, adapter, and bridge")


def read_sdk_wire(path):
    raw = path.read_bytes()
    require(raw.endswith(b"\n"), f"Empty or incomplete original SDK stream: {path.name}")
    frames = [json.loads(line.decode("utf-8")) for line in raw[:-1].split(b"\n")]
    require(all(isinstance(frame, dict) and frame.get("jsonrpc") == "2.0" for frame in frames),
            f"Invalid JSON-RPC frame: {path.name}")
    return frames


def content_envelope(result):
    content = result["content"]
    require(result.get("isError") in (None, False) and len(content) == 1 and content[0]["type"] == "text",
            "Original SDK tool reply is not a successful text envelope")
    return json.loads(content[0]["text"])


def receiver_environment_matches(environment, paths, oracle):
    guest_paired = paths["fixture"].name == PureWindowsPath(GUEST_FIXTURE).name
    if guest_paired:
        require(environment.keys() == {"NCD051_RECEIVER_ORACLE_DIR"}, "Unexpected guest receiver launch environment")
        return observed_path(environment["NCD051_RECEIVER_ORACLE_DIR"]) == oracle
    return (environment["NATIVE_DISCOVERY_PATTERNS"] == "1"
            and observed_path(environment["NATIVE_DISCOVERY_ORACLE_DIR"]) == oracle)


def require_sdk_journey(receipts, paths, *, wire=None, completed=True):
    if wire is None:
        outgoing = read_sdk_wire(receipts / "client/stdio.client-to-server.jsonl")
        incoming = read_sdk_wire(receipts / "client/stdio.server-to-client.jsonl")
    else:
        outgoing, incoming = wire
    require([frame.get("method") for frame in outgoing] == [
        "initialize", "notifications/initialized", "tools/list", *["tools/call"] * (3 if completed else 2)],
        "Expected the original SDK initialization and scoped tool calls")
    initialize, initialized, catalog, launch, invoke, *stop = outgoing
    require("id" not in initialized and initialize["params"]["protocolVersion"] == "2025-11-25"
            and initialize["params"]["clientInfo"]["name"] == "CleanWindowsMcpProbe",
            "Original SDK initialization does not identify the expected client and protocol")
    tool_names = ("start_debug", "ui_invoke", "stop_debug")
    launch_params, invoke_params, *stop_params = (frame["params"] for frame in (launch, invoke, *stop))
    require(tuple(params.get("name") for params in (launch_params, invoke_params, *stop_params)) ==
            (tool_names if completed else tool_names[:2]) and invoke_params["arguments"] == {"automation_id": "PatternInvoke"}
            and all(params.get("arguments") in (None, {}) for params in stop_params),
            "Missing the one exact original PatternInvoke request")
    arguments = launch_params["arguments"]
    require(observed_path(arguments["program"]) == paths["fixture"] and observed_path(arguments["cwd"]) == paths["fixture"].parent
            and arguments.get("pre_build") is False and arguments.get("stop_at_entry") is False
            and receiver_environment_matches(arguments["env"], paths, paths["workspace"] / "oracle"),
            "Original SDK launch does not target the admitted receiver and private oracle")
    request_ids = [frame["id"] for frame in (initialize, catalog, launch, invoke, *stop)]
    require(all(type(cid) in (int, str) for cid in request_ids) and len(set(request_ids)) == len(request_ids),
            "Original SDK requests do not have distinct correlation IDs")
    replies = []
    for frame in incoming:
        if "id" not in frame and str(frame.get("method", "")).startswith("notifications/"):
            continue
        require("method" not in frame and "error" not in frame and "result" in frame,
                "Original SDK stream contains an unexpected server request or error")
        replies.append(frame)
    seen_ids = [frame["id"] for frame in replies]
    require(all(type(cid) in (int, str) for cid in seen_ids) and seen_ids == request_ids,
            "Original SDK replies do not match the request correlation IDs")
    ready, tools, launched, invoked, *stopped = (frame["result"] for frame in replies)
    catalog_names = [tool["name"] for tool in tools["tools"]]
    require(ready["protocolVersion"] == "2025-11-25" and tools.get("nextCursor") is None
            and all(catalog_names.count(name) == 1 for name in tool_names),
            "Original SDK initialize and tools/list replies do not admit the journey")
    start = content_envelope(launched)["data"]
    result = content_envelope(invoked)["data"]
    require(start["success"] is True and observed_path(start["program"]) == paths["fixture"],
            "Original SDK start_debug reply does not identify the receiver")
    require(result.get("invoked") is True and result.get("automationId") == "PatternInvoke"
            and result.get("name") == "Pattern action" and result.get("controlType") == "Button"
            and result.get("method") == "InvokePattern", "Original SDK Invoke reply does not confirm the scoped button")
    if completed:
        end = content_envelope(stopped[0])
        require(end.get("state") == "idle" and end["data"].get("success") is True,
                "Original SDK stop_debug reply did not confirm a clean stop")


def require_receiver(directory, fixture, hwnd, *, direct=False, product=False, attach=False):
    require(positive_int(hwnd), "Terminal receipt did not identify a live receiver HWND")
    counters = None
    prefix = "direct-" if direct else ""
    steps = [("ready", None)]
    if attach:
        steps += [("attached", "pattern-sample"), ("detached", "pattern-sample")]
    elif not direct:
        steps += [("before", "pattern-sample"), ("after", "pattern-sample")]
    if product:
        steps += [("effect-armed", "smoke-arm"), ("effect-settled", "pattern-sample")]
    steps.append(("exit", "exit"))
    for seq, (name, action) in enumerate(steps):
        original = read_observation(directory / f"{prefix}receiver-{name}.json")
        require(original["pid"] == fixture["pid"] and original["processStartTicks"] == fixture["startTicks"]
                and original["schemaVersion"] == 1 and original["seq"] == seq and original["rejections"] == [],
                f"Raw receiver {name} does not match the owned fixture PID, lifetime and sequence")
        if seq:
            command = read_observation(directory / f"{prefix}receiver-command-{seq}.json")
            require(command == {"seq": seq, "action": action},
                    f"Raw receiver {name} is not paired to the original command")
        if name == "exit":
            require(original["phase"] == "exited" and original["exitRequested"] is True and original["windows"] == []
                    and original["cleanup"] == "closed-all", "Original receiver did not close its window voluntarily")
        else:
            windows = original["windows"]
            require(original["phase"] == "main" and original["exitRequested"] is False and len(windows) == 1,
                    f"Raw receiver {name} does not show one live window")
            window = windows[0]
            require(window["handle"] == str(hwnd) and window["role"] == "main" and window["title"] == "Discovery Main"
                    and window["visible"] is True and window["identityKind"] == "hwnd"
                    and window["root"]["automationId"] == "ScopedRoot", f"Raw receiver {name} HWND or root changed")
        controls = original["patternControls"]
        invoke_count = int(not direct and not attach and seq >= 2)
        require(all(type(controls[key]) is int and controls[key] == expected for key, expected in (
            ("invokeCount", invoke_count), ("buttonPointerCount", 0), ("replacementInvokeCount", 0))),
            f"Raw receiver {name} does not show one original Invoke and zero pointer presses")
        if counters is None:
            counters = controls
        require(controls == {**counters, "invokeCount": invoke_count}, f"Raw receiver {name} changed another control")


def require_process_audit(
    receipts, guest, session, consumer, processes, rejected_pid, paths, staged, *, direct=None, later_client=None
):
    audit = read_observation(receipts / "process-audit.json")
    starts = json.loads((receipts / "process-starts.json").read_text(encoding="utf-8-sig"))
    start_id, end_id = guest["auditStartRecordId"], audit["endRecordId"]
    require(audit["successEventId"] == 4688 and audit["firstRecordId"] == start_id
            and audit["clientImageSha256"] == staged["payload_files"][PAYLOAD_FILES[4]]["sha256"]
            and observed_path(audit["clientImagePath"]) == paths["client"] and audit["eventCount"] == len(starts)
            and isinstance(starts, list) and 0 < len(starts) < 10000 and positive_int(start_id) and positive_int(end_id),
            "Missing bounded successful-process audit for the staged SDK client")
    binding = audit.get("inputDevice")
    user_binding = consumer.get("inputDevice")
    alias = None
    if "inputDevice" in audit or "inputDevice" in consumer:
        require(isinstance(binding, dict) and isinstance(user_binding, dict)
                and binding == user_binding and type(binding.get("driveType")) is int and binding["driveType"] == 5
                and type(user_binding.get("driveType")) is int and binding.get("drive") == paths["client"].drive
                and binding.get("volume") == staged.get("input_volume") == "NCD051IN"
                and isinstance(binding.get("device"), str) and re.fullmatch(r"\\Device\\CdRom[0-9]+", binding["device"], re.IGNORECASE),
                "Process audit did not bind the mounted input device to the admitted client drive")
        alias = (binding["device"] + str(paths["client"])[2:]).casefold()

    def audit_path(raw):
        if alias is not None and raw.casefold() == alias:
            return paths["client"]
        return PureWindowsPath(raw)

    by_pid = {}
    event_ids = set()
    for event in starts:
        record_id = event["recordId"]
        require(type(record_id) is int and start_id < record_id <= end_id and record_id not in event_ids
                and positive_int(event["pid"]), "Invalid or duplicated Windows process start record")
        event_ids.add(record_id)
        by_pid.setdefault(event["pid"], []).append(event)
        require(not re.fullmatch(r"(?:python[0-9.]*w?|pyw?|pypy[0-9.]*|ipy|micropython|graalpy)\.(exe|com|cmd|bat)",
                                 PureWindowsPath(event["image"]).name, re.IGNORECASE),
                "Windows Event 4688 recorded a successful interpreter start")

    sid = session["userSid"]

    def matches(event, image):
        actor = event["targetSid"]
        return (audit_path(event["image"]) == image and event["integritySid"] == "S-1-16-8192"
                and (actor if actor not in (None, "", "S-1-0-0") else event["creatorSid"]) == sid)

    def known(pid, image, ticks=None):
        candidates = [event for event in by_pid.get(pid, []) if matches(event, image)]
        if ticks is not None:
            born = int(ticks)
            candidates = [event for event in candidates if abs(windows_ticks(event["createdUtc"]) - born) <= 20_000_000]
        require(len(candidates) == 1, f"Missing unique successful start for PID {pid} ({image.name})")
        return candidates[0]

    def child_of(event, parent):
        return (event["parentPid"] == parent["pid"] and audit_path(event["parentImage"]) == audit_path(parent["image"])
                and parent["recordId"] < event["recordId"]
                and not any(parent["recordId"] < other["recordId"] < event["recordId"] for other in by_pid[parent["pid"]]))

    powershell = observed_path(audit["powershellImagePath"])
    require(powershell == PureWindowsPath(powershell.anchor) / r"Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
            "Audit did not identify the guest Windows PowerShell executable")
    wrapper = known(session["pid"], powershell)
    launcher = known(consumer["launcherPid"], powershell)
    rejected = known(rejected_pid, paths["client"])
    client = known(processes["client"]["pid"], paths["client"], processes["client"]["startTicks"])
    require(all(child_of(child, wrapper) for child in (launcher, rejected, client))
            and launcher["recordId"] < rejected["recordId"] < client["recordId"],
            "Windows process audit did not bind the controls and the original client")
    product_images = {paths[role] for role in ("host", "fixture", "stock", "bridge")}
    require(not any(PureWindowsPath(event["image"]) in product_images and child_of(event, rejected) for event in starts),
            "The wrong-digest process started a product child")
    require(not any(within_windows(event["image"], paths["refusal"]) for event in starts),
            "The audited launch came from the wrong-digest refusal workspace")

    if direct is not None:
        roles = {paths[role].name.casefold(): role
                 for role in ("host", "stock", "fixture", "bridge")}
        images = {role: [] for role in roles.values()}
        cutoff = end_id + 1
        if later_client is not None:
            later = known(later_client["pid"], paths["client"], later_client["startTicks"])
            require(child_of(later, wrapper) and client["recordId"] < later["recordId"]
                    and windows_ticks(direct["endedUtc"]) <= windows_ticks(later["createdUtc"]),
                    "Ordinary client started before early control retirement")
            cutoff = later["recordId"]
        for event in starts:
            if role := roles.get(PureWindowsPath(event["image"]).name.casefold()):
                if event["recordId"] < cutoff:
                    images[role].append(event)
                else:
                    require(not within_windows(event["image"], paths["workspace"]),
                            "Direct control workspace was reused after ordinary MCP began")
        require(not images["host"] and not images["bridge"],
                "Stock-first audit recorded an ordinary MCP or bridge launch")
        adapter = direct["adapter"]
        roots = [event for event in images["stock"] if child_of(event, client)]
        require(len(roots) == 1, "Stock-first audit did not establish one client-parented stock root")
        stock = roots[0]
        require(matches(stock, paths["stock"]) and stock["pid"] == adapter["pid"]
                and abs(windows_ticks(stock["createdUtc"]) - int(adapter["startTicks"])) <= 20_000_000,
                "Stock-first audit did not bind the original stock root lifetime")
        latest = {}
        rooted = {stock["recordId"]}
        for event in sorted(starts, key=lambda start: start["recordId"]):
            pid, parent_pid = event["pid"], event["parentPid"]
            parent = latest.get(parent_pid)
            if (pid != parent_pid and parent and parent["recordId"] in rooted
                    and PureWindowsPath(event["parentImage"] or "") == PureWindowsPath(parent["image"])):
                rooted.add(event["recordId"])
            latest[pid] = event
        auxiliary = sorted((event for event in images["stock"] if event is not stock),
                           key=lambda event: event["recordId"])
        require(all(event["recordId"] in rooted and matches(event, paths["stock"]) for event in auxiliary),
                "Stock-first audit recorded a foreign or unattributed stock start")
        fixtures = images["fixture"]
        require(len(fixtures) <= 1 and all(matches(event, paths["fixture"]) and child_of(event, stock)
                                           for event in fixtures),
                "Stock-first audit recorded a foreign or unattributed fixture start")
        if target := direct["target"]:
            fixture_start = known(target["pid"], paths["fixture"], target["startTicks"])
            require(fixtures == [fixture_start], "Stock-first receiver differs from audited fixture")
        if reported_exit := direct["dapCapture"].get("postConfigurationTargetExit"):
            fixture_start = known(reported_exit["pid"], paths["fixture"])
            require(fixtures == [fixture_start], "Direct reported target exit differs from the audited fixture")
        return [{"recordId": event["recordId"], "pid": event["pid"], "exitStatus": "unobserved"}
                for event in auxiliary]

    peer = known(processes["peer"]["pid"], paths["host"], processes["peer"]["startTicks"])
    fixture_process = processes["fixture"]
    fixture = known(fixture_process["pid"], paths["fixture"], fixture_process["startTicks"])
    setup = read_observation(receipts / "client/setup-process.json")
    require(observed_path(setup["imagePath"]) == paths["host"] and zero_exit(setup["exitCode"]),
            "The setup process did not exit successfully from the admitted apphost")
    setup_start = known(setup["pid"], paths["host"])
    require(child_of(setup_start, client) and child_of(peer, client)
            and setup_start["recordId"] < peer["recordId"],
            "Windows process audit did not bind setup and the MCP peer to the original client")
    adapters = [event for event in starts if matches(event, paths["stock"]) and child_of(event, peer) and child_of(fixture, event)]
    require(len(adapters) == 1, "Windows process audit did not join the MCP peer, stock adapter and owned fixture")
    require(any(matches(event, paths["bridge"]) and child_of(event, peer) and fixture["recordId"] < event["recordId"]
                for event in starts), "Windows process audit did not bind the admitted FlaUI bridge to the installed peer")


def windows_ticks(timestamp):
    elapsed = datetime.fromisoformat(timestamp) - datetime(1, 1, 1, tzinfo=UTC)
    return (elapsed.days * 86400 + elapsed.seconds) * 10_000_000 + elapsed.microseconds * 10


def require_interpreter_inventory(receipts, account, session, observer_pid, drive):
    family = "Microsoft.DesktopAppInstaller_8wekyb3d8bbwe"
    publisher = "CN=Microsoft Corporation, O=Microsoft Corporation, L=Redmond, S=Washington, C=US"
    aliases = ["python.exe", "python3.exe"]
    executable = "AppInstallerPythonRedirector.exe"
    patterns = ["python*.exe", "py.exe", "pyw.exe", "pypy*.exe", "ipy.exe", "micropython.exe",
                "graalpy.exe", "python*.dll", "python*.cmd", "python*.bat"]
    root = rf"{drive}\Users\{account}\AppData\Local\Microsoft\WindowsApps"
    allowed = {f"{directory}\\{alias}".lower() for directory in (root, f"{root}\\{family}")
               for alias in aliases}
    inventories = {}
    for scope, sid, pid in (("machine", "S-1-5-18", observer_pid), ("user", session["userSid"], session["pid"])):
        inventory = read_observation(receipts / f"interpreter-{scope}.json")
        require(inventory["account"] == account and inventory["accountSid"] == session["userSid"]
                and inventory["observerSid"] == sid and positive_int(inventory["observerPid"])
                and inventory["observerPid"] == pid and inventory["systemDrive"].upper() == drive.upper()
                and inventory["patterns"] == patterns and isinstance(inventory["path"], str),
                f"The {scope} interpreter inventory is not bound to the admitted guest account and observer")
        raw = {}
        for search in ("path", "volume"):
            matches = inventory[f"{search}Matches"]
            search_exit = inventory[f"{search}SearchExitCode"]
            listing_exit = inventory[f"{search}ListingExitCode"]
            if search == "volume" and scope == "user":
                complete = matches == [] and search_exit is None and listing_exit is None
            elif matches:
                complete = zero_exit(search_exit) and zero_exit(listing_exit)
            else:
                complete = type(search_exit) is int and search_exit == 1 and listing_exit is None
            require(complete and isinstance(matches, list)
                    and all(isinstance(path, str) and path.isascii() for path in matches),
                    f"The {scope} {search} interpreter search is incomplete")
            raw[search] = {path.lower() for path in matches}
        hits = raw["path"] | raw["volume"]
        package = inventory["appInstallerPackage"]
        redirects = inventory["appInstallerRedirects"]
        require(inventory["registryMatches"] == inventory["interpreterCandidates"]
                == inventory["appInstallerRedirectRefusals"] == [] and hits <= allowed
                and isinstance(redirects, list) and len(redirects) == len(hits),
                f"The {scope} interpreter inventory has unaccounted matches or registrations")
        inventories[scope] = (raw, package)
        if not hits:
            require(package is None, f"Unexpected App Installer package evidence in the {scope} inventory")
            continue
        require(isinstance(package, dict) and package["family"] == family and package["publisher"] == publisher
                and package["signatureKind"] in ("Store", "System") and package["developmentMode"] is False
                and package["status"] == "Ok" and package["applicationId"] == "PythonRedirector"
                and package["executable"] == executable and package["entryPoint"] == "Windows.FullTrustApplication"
                and package["aliases"] == aliases
                and re.fullmatch(r"Microsoft\.DesktopAppInstaller_[0-9]{1,5}(?:\.[0-9]{1,5}){3}_x64__8wekyb3d8bbwe",
                                 package["fullName"]), f"The {scope} App Installer package is not proven")
        target = rf"{drive}\Program Files\WindowsApps\{package['fullName']}\{executable}"
        proved = set()
        for link in redirects:
            require(link["path"].lower() in hits and link["path"].isascii() and link["reparseTag"] == "0x8000001b"
                    and type(link["reparseVersion"]) is int and link["reparseVersion"] == 3
                    and link["packageFamily"] == family and link["aumid"] == f"{family}!PythonRedirector"
                    and link["applicationType"] == "0" and link["target"].isascii()
                    and link["target"].lower() == target.lower(),
                    f"The {scope} inventory does not prove an App Installer redirector")
            proved.add(link["path"].lower())
        require(proved == hits, f"The {scope} inventory lacks a distinct witness for each redirector")
    machine, machine_package = inventories["machine"]
    user, user_package = inventories["user"]
    require((machine["path"] | user["path"]) <= machine["volume"]
            and (user_package is None or user_package == machine_package),
            "The PATH and machine volume inventories do not corroborate the same App Installer redirects")


def read_direct_frames(path, *, requests=False):
    frame_limit, header_limit, payload_limit = 128, 1024, 65536
    with path.open("rb") as capture:
        size = os.fstat(capture.fileno()).st_size
        require(size <= frame_limit * (header_limit + payload_limit), f"Oversized direct DAP capture: {path.name}")
        raw = capture.read(size + 1)
    require(len(raw) == size, f"Direct DAP capture changed while reading: {path.name}")
    frames = []
    offset = 0
    while offset < len(raw):
        end = raw.find(b"\r\n\r\n", offset, offset + header_limit)
        if end == -1:
            require(not requests and len(raw) - offset < header_limit, f"Invalid direct DAP header: {path.name}")
            return frames, "header"
        lengths = [line.partition(b":")[2].strip() for line in raw[offset:end].split(b"\r\n")
                   if line.lower().startswith(b"content-length:")]
        require(len(lengths) == 1 and lengths[0].isdigit() and 0 < int(lengths[0]) <= payload_limit,
                f"Invalid direct DAP Content-Length: {path.name}")
        start = end + 4
        offset = start + int(lengths[0])
        if offset > len(raw):
            # Outbound capture records each successful write, with separate writes for header and body.
            require(not requests or start == len(raw), "Direct DAP request body was only partially recorded")
            return frames, "payload"
        frame = json.loads(raw[start:offset].decode("utf-8"))
        require(isinstance(frame, dict) and isinstance(frame.get("type"), str), f"Invalid direct DAP frame: {path.name}")
        frames.append(frame)
        require(len(frames) < frame_limit, f"Too many direct DAP frames: {path.name}")
    return frames, None


def require_direct_wire(directory, direct, paths):
    outgoing, outbound_tail = read_direct_frames(directory / "direct-dap-to-stock.bin", requests=True)
    incoming, inbound_tail = read_direct_frames(directory / "direct-dap-from-stock.bin")
    commands = ("initialize", "launch", "configurationDone", "disconnect")
    writes = len(outgoing)
    require(writes <= len(commands) and all(frame["type"] == "request" and type(frame.get("seq")) is int
            and frame["seq"] == seq and frame.get("command") == commands[seq - 1]
            for seq, frame in enumerate(outgoing, 1)), "Direct DAP requests are not the original ordered sequence")
    if writes >= 2:
        launch = outgoing[1]["arguments"]
        require(observed_path(launch["program"]) == paths["fixture"]
                and observed_path(launch["cwd"]) == paths["fixture"].parent and launch["stopAtEntry"] is False
                and receiver_environment_matches(launch["env"], paths, paths["workspace"] / "direct-oracle"),
                "Direct DAP launch does not target the original staged fixture and oracle")
    if writes == 4:
        require(outgoing[3]["arguments"]["terminateDebuggee"] is False, "Direct DAP disconnect is not passive")

    replies = dict.fromkeys(commands)
    configured_adapter = initialized = False
    target_pid = reported_exit = None
    for frame in incoming:
        if frame["type"] == "response":
            seq = frame.get("request_seq")
            require(type(seq) is int and 1 <= seq <= writes and frame.get("command") == commands[seq - 1]
                    and type(frame.get("success")) is bool and replies[commands[seq - 1]] is None,
                    "Direct DAP response does not match a unique original request")
            replies[commands[seq - 1]] = frame["success"]
            if seq == 1 and frame["success"]:
                configured_adapter = isinstance(frame.get("body"), dict) and frame["body"].get(
                    "supportsConfigurationDoneRequest") is True
        elif frame["type"] == "event":
            kind, body = frame.get("event"), frame.get("body")
            if kind == "initialized":
                initialized = True
            elif isinstance(body, dict):
                image, pid = body.get("name"), body.get("systemProcessId")
                if (kind == "process" and isinstance(image, str) and image.casefold() == str(paths["fixture"]).casefold()
                        and body.get("isLocalProcess") is True and body.get("startMethod") == "launch" and positive_int(pid)):
                    require(target_pid is None, "Duplicate direct DAP launch process event")
                    target_pid = pid
                elif (kind == "exited" and target_pid is not None and replies["launch"] is True
                        and replies["configurationDone"] is True and type(body.get("exitCode")) is int):
                    require(reported_exit is None, "Duplicate direct DAP exit event")
                    reported_exit = {"pid": target_pid, "exitCode": body["exitCode"]}
    require(replies == direct["replies"], "Direct DAP replies disagree with the original pipe")
    require(direct["configurationWritten"] == (writes >= 3), "Direct configuration write disagrees with the original pipe")

    phase = direct["phase"]
    write_ranges = {"initialize": (0, 1), "launch-configuration": (1, 3), "receiver-ready": (3, 3),
                    "receiver-exit": (3, 3), "disconnect": (3, 4), "done": (3, 4)}
    require(phase in write_ranges, "Stock-first evidence has an unknown terminal phase")
    minimum, maximum = write_ranges[phase]
    require(minimum <= writes <= maximum and (outbound_tail is None or writes < maximum)
            and (phase == "initialize" or (configured_adapter and initialized))
            and (phase in ("initialize", "launch-configuration")
                 or (replies["configurationDone"] is True and replies["launch"] is True))
            and (phase != "done" or (outbound_tail is None and (replies["disconnect"] is True
                 or (writes == 3 and direct["adapterExitedBeforeCleanup"])))),
            "Direct DAP progress disagrees with the original pipe")

    failure = direct["failure"]
    require((phase == "done" and failure is None) or (phase != "done" and isinstance(failure, str) and failure),
            "Direct DAP failure disagrees with the terminal phase")
    failure_kind = failure.partition(":")[0] if failure else None
    require(direct["timedOut"] == (failure_kind in ("OperationCanceledException", "TaskCanceledException")),
            "Direct DAP timeout disagrees with the terminal failure")
    receiver_ready = phase in ("receiver-exit", "disconnect", "done")
    outcome = "receiver-ready" if receiver_ready else "inconclusive"
    if phase == "launch-configuration" and direct["configurationWritten"] and failure_kind == "EndOfStreamException":
        require(direct["stdoutEofBeforeCleanup"] and (replies["configurationDone"] is None
                or (replies["configurationDone"] is True and replies["launch"] is None)),
                "Direct startup EOF disagrees with the original replies or cleanup boundary")
        outcome = "launch-configuration-eof"
    capture = {"outboundTail": outbound_tail, "inboundTail": inbound_tail}
    if phase == "receiver-ready" and reported_exit is not None:
        require(not (directory / "direct-receiver-ready.json").exists(),
                "Direct target-exit evidence also contains a receiver-ready observation")
        capture["postConfigurationTargetExit"] = reported_exit
    if direct.get("targetExit") is not None:
        claimed = direct["targetExit"]
        require(phase == "receiver-ready" and isinstance(claimed, dict) and positive_int(claimed.get("pid"))
                and type(claimed.get("exitCode")) is int and claimed == reported_exit
                and failure_kind == "InvalidDataException", "Direct target-exit receipt disagrees with the original pipe")
        outcome = "target-exited-before-ready"
    elif phase == "receiver-ready" and failure_kind == "EndOfStreamException":
        require(direct["stdoutEofBeforeCleanup"], "Direct readiness EOF was not observed before cleanup")
        outcome = "adapter-eof-before-ready"
    target_exit = direct["targetExitCode"]
    require(direct["outcome"] == outcome and direct["receiverReady"] is receiver_ready
            and (direct["target"] is not None) == receiver_ready
            and (target_exit is None or (receiver_ready and type(target_exit) is int))
            and (phase not in ("disconnect", "done") or type(target_exit) is int)
            and direct["receiverExited"] == (phase in ("disconnect", "done") and zero_exit(target_exit)),
            "Direct DAP outcome disagrees with observed progress")
    return capture


def require_direct_observation(receipts, session, paths, client, *, arm="client"):
    directory = receipts / arm
    ordinary = ("setup", "stdio.", "peer-", "ordinary-", "receiver-", "terminal")
    require(not any(path.name.startswith(ordinary) for path in directory.iterdir()),
            "Stock-first evidence includes an ordinary MCP attempt")
    direct = read_observation(directory / "direct-comparison.json")
    require(direct["client"] == client and observed_path(direct["stock"]) == paths["stock"]
            and observed_path(direct["fixture"]) == paths["fixture"]
            and observed_path(direct["oracle"]) == paths["workspace"] / "direct-oracle",
            "Stock-first evidence does not bind the original client and staged inputs")
    for role, process in (("stock", direct["adapter"]), ("fixture", direct["target"])):
        if role == "fixture" and process is None:
            continue
        require(positive_int(process["pid"]) and process["sessionId"] == session["sessionId"]
                and re.fullmatch(r"[1-9][0-9]{17}", process["startTicks"])
                and observed_path(process["imagePath"]) == paths[role],
                f"Stock-first evidence does not establish the original {role} lifetime")
    require(direct["retired"] is True and direct["stdoutEof"] is True
            and type(direct["forced"]) is bool
            and type(direct["adapterExitCode"]) is int and direct["cleanupFailure"] is None,
            "Stock-first evidence does not establish an owned terminal result")
    flags = ("configurationWritten", "timedOut", "stdoutEofBeforeCleanup",
             "adapterExitedBeforeCleanup", "receiverReady", "receiverExited")
    require(all(type(direct[key]) is bool for key in flags)
            and all(value is None or type(value) is bool for value in direct["replies"].values()),
            "Stock-first evidence does not distinguish original replies, EOF and timeout")
    require((directory / "direct-stock.stderr.log").is_file(), "Missing original direct stock stderr")
    capture = require_direct_wire(directory, direct, paths)
    events = read_observation(directory / "launch-application-events.json")
    require(events.keys() == {"direct"} and events["direct"]["providers"].keys() == {
        "Application Error", ".NET Runtime", "Windows Error Reporting"},
        "Missing bounded direct Application event observation for the owned launch")
    return {**direct, "dapCapture": capture, "applicationEventObservation": events["direct"]}


def require_guest_completion(media, output, evidence, *, stock_first=False, guest_paired=False):
    receipts = output / "guest" / "evidence"
    try:
        session = observe_guest_desktop(receipts, evidence, media.account)
        guest = evidence["guest_completion"]
        expected = "guest-pair-observed" if guest_paired else "stock-first-observed" if stock_first else "completed"
        require(not (guest_paired and stock_first)
                and guest_paired == (evidence["media"].get("fixture_profile") == GUEST_PAIRED_SCOPE),
                "Guest completion cannot substitute another fixture profile")
        if (guest.get("status") != expected and evidence.get("identity", {}).get("BOOT_SCOPE") == ASSEMBLED_SCOPE
                and (receipts / "client/failed-terminal.json").is_file()
                and not (receipts / "client/attach").is_dir()):
            from tests.native_clean_windows_product import inspect_failed_effect

            try:
                evidence["windows_effect_failure"] = inspect_failed_effect(receipts / "client")
            except (OSError, RuntimeError, ValueError, KeyError, TypeError, IndexError, AttributeError) as error:
                evidence["windows_effect_failure"] = {"status": "unverified", "error": str(error)}
        require(guest.get("status") == expected and guest.get("taskLogonType") == "Interactive"
                and guest.get("taskRunLevel") == "Limited" and zero_exit(guest.get("lastTaskResult")),
                f"Guest did not complete the admitted journey: {guest.get('phase', 'no receipt')}")
        specialize = read_observation(receipts / "specialize.json")
        observer_pid = read_observation(receipts / "observer-start.json")["observerPid"]
        require(specialize["account"] == media.account and specialize["observer"] == "LocalSystem"
                and specialize["inputVolume"] == "NCD051IN" and specialize["outputVolume"] == "NCD051OUT"
                and positive_int(observer_pid),
                "Missing the original LocalSystem setup and observer receipts")
        consumer = read_observation(receipts / "user-completion.json")
        control = read_observation(receipts / "interpreter-launch-control.json")
        require(consumer["status"] == expected and consumer["wrapperPid"] == session["pid"]
                and consumer["sessionId"] == session["sessionId"] and zero_exit(consumer["clientExitCode"]),
                "Standard-user wrapper did not finish on the observed desktop")
        require(control["createdProcess"] is False and control["nativeErrorCode"] == 2
                and control["sessionId"] == session["sessionId"] and positive_int(control["launcherPid"])
                and control["launcherPid"] == consumer["launcherPid"] and control["method"] == "Process.Start (UseShellExecute=false)",
                "Missing attributed Windows interpreter launch failure")
        require_interpreter_inventory(receipts, media.account, session, observer_pid,
                                      observed_path(control["workingDirectory"]).drive)
        client = read_observation(receipts / "client/client-process.json")
        paths, rejected_pid = require_payload_receipts(receipts, evidence["media"], control, client)
        require(consumer["clientPid"] == client["pid"], "Wrapper did not start the original client")
        if stock_first:
            require(positive_int(client["pid"]) and client["sessionId"] == session["sessionId"]
                    and re.fullmatch(r"[1-9][0-9]{17}", client["startTicks"]),
                    "Missing original stock-first client lifetime")
            direct = require_direct_observation(receipts, session, paths, client)
            auxiliary = require_process_audit(receipts, guest, session, consumer, {"client": client}, rejected_pid,
                                              paths, evidence["media"], direct=direct)
            return {**direct, "retirementScope": "root-and-owned-job", "auxiliaryStockStarts": auxiliary}
        direct = None
        if guest_paired:
            direct_arm = "direct-control"
            direct_client = read_observation(receipts / direct_arm / "client-process.json")
            direct_paths, _ = require_payload_receipts(receipts, evidence["media"], control, direct_client, arm=direct_arm)
            status = consumer["directClient"]
            require(status["status"] == "exited" and zero_exit(status["exitCode"])
                    and positive_int(direct_client["pid"]) and status["pid"] == direct_client["pid"]
                    and direct_client["sessionId"] == session["sessionId"]
                    and re.fullmatch(r"[1-9][0-9]{17}", direct_client["startTicks"]),
                    "Paired evidence did not establish the completed original direct client")
            direct = require_direct_observation(receipts, session, direct_paths, direct_client, arm=direct_arm)
            require(direct["phase"] == "done" and direct["receiverReady"] is True and direct["receiverExited"] is True
                    and direct["forced"] is False and zero_exit(direct["adapterExitCode"]),
                    "Direct control did not reach readiness and retire naturally before the ordinary arm")
            ready = read_observation(receipts / direct_arm / "direct-receiver-ready.json")
            require_receiver(receipts / direct_arm, direct["target"], int(ready["windows"][0]["handle"]), direct=True)
            auxiliary = require_process_audit(receipts, guest, session, consumer, {"client": direct_client}, rejected_pid,
                                              direct_paths, evidence["media"], direct=direct, later_client=client)
            direct = {**direct, "retirementScope": "root-and-owned-job", "auxiliaryStockStarts": auxiliary}
        terminal = read_observation(receipts / "client/terminal.json")
        processes = {"client": client, **{role: read_observation(receipts / f"client/{role}-process.json")
                                         for role in ("peer", "fixture")}}
        require_setup(receipts, paths)
        for role, process in processes.items():
            require(process == terminal[role] and positive_int(process["pid"]) and process["sessionId"] == session["sessionId"]
                    and re.fullmatch(r"[1-9][0-9]{17}", process["startTicks"])
                    and observed_path(process["imagePath"]) == paths["host" if role == "peer" else role],
                    f"Original {role} lifetime is not bound to the terminal receipt and admitted image")
        assembled = evidence.get("identity", {}).get("BOOT_SCOPE") == ASSEMBLED_SCOPE
        if not assembled:
            require_sdk_journey(receipts, paths)
        require_receiver(receipts / "client", processes["fixture"], terminal["receiverHwnd"], product=assembled)
        require_process_audit(receipts, guest, session, consumer, processes, rejected_pid, paths, evidence["media"])
        require(terminal["stdinClosed"] is True and terminal["stdoutEof"] is True and terminal["forcedCleanup"] is False
                and zero_exit(terminal["peerExitCode"]) and zero_exit(terminal["fixtureExitCode"]),
                "Original consumer evidence does not establish natural EOF and fixture retirement")
        if assembled:
            from tests.native_clean_windows_product import require_product_journey

            require_product_journey(receipts, paths, processes, evidence)
        if direct is not None:
            return {"directControl": direct, "ordinaryReceiver": processes["fixture"], "receiverHwnd": terminal["receiverHwnd"]}
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError) as error:
        raise RuntimeError(f"Missing or malformed original guest evidence: {error}") from error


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


def observe_kvm(monitor):
    if "QMP" not in monitor.receive(time.monotonic() + 10):
        raise RuntimeError("Missing QMP greeting")
    monitor.execute("qmp_capabilities")
    kvm = monitor.execute("query-kvm")
    if kvm.get("present") is not True or kvm.get("enabled") is not True:
        raise RuntimeError("QEMU did not enable KVM")
    return kvm


def admit_qemu_kvm(scratch, output, cleanup):
    qmp_socket = scratch / "kvm-admission.sock"
    with ExitStack() as probe:
        allow_kvm(probe, output, "kvm-admission")
        process = start_owned(probe, output, scratch, cleanup, "qemu-kvm-admission", [
            "qemu-system-x86_64", "-machine", KVM_MACHINE, "-cpu", "host", "-smp", "2", "-m", "4096",
            "-no-user-config", "-nodefaults", "-display", "none", "-nic", "none", "-S",
            "-qmp", f"unix:{qmp_socket},server=on,wait=off",
        ])
        with (
            connect_owned(qmp_socket, process) as connection,
            (output / "qmp-kvm-admission.jsonl").open("w", encoding="utf-8") as trace,
        ):
            monitor = Monitor(connection, trace)
            kvm = observe_kvm(monitor)
            monitor.execute("quit")
        if process.wait(timeout=10) != 0:
            raise RuntimeError("QEMU KVM admission did not exit naturally")
        return kvm


def boot(stack, scratch, output, evidence, cleanup, media=None):
    base = scratch / "evaluation.vhdx"
    overlay = scratch / "writes.qcow2"
    command(
        output / "overlay-create.log",
        ["qemu-img", "create", "-f", "qcow2", "-F", "vhdx", "-b", str(base), str(overlay)],
        20,
    )
    if media is not None:
        staging = scratch / "overlay-staging"
        staging.mkdir()
        evidence["answer_overlay"] = overlay_answer.stage_overlay_answer(
            overlay, media.answer, staging
        )
    evidence["overlay_sha256_before_boot"] = file_sha256(overlay)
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
        KVM_MACHINE,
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
    allow_kvm(stack, output, "kvm-guest")
    process = start_owned(stack, output, scratch, cleanup, "qemu", argv)
    with (
        connect_owned(qmp_socket, process) as connection,
        (output / "qmp.jsonl").open("w", encoding="utf-8") as trace,
    ):
        monitor = Monitor(connection, trace)
        evidence["kvm"] = observe_kvm(monitor)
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
    scope = env.get("BOOT_SCOPE", "")
    stock_first = interactive and scope in STOCK_FIRST_SCOPES
    paired = interactive and scope == GUEST_PAIRED_SCOPE
    registered = interactive and scope == ASSEMBLED_SCOPE
    mode = "diagnostic"
    if interactive and not (stock_first or paired or registered):
        mode = "preflight"
    elif (paired or registered) and env.get("BOOT_MODE") == "qualification":
        mode = "qualification"
    required = {
        "GITHUB_ACTIONS": "true",
        "GITHUB_REPOSITORY": "thebtf/netcoredbg-mcp",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_JOB": "clean-windows-interactive" if interactive else "clean-windows-boot",
        "GITHUB_RUN_ATTEMPT": "1",
        "BOOT_CARD": "NCD-047" if registered else "NCD-051",
        "BOOT_SCOPE": scope if stock_first or paired or registered else "preflight",
        "BOOT_MODE": mode,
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
    scope = required["BOOT_SCOPE"]
    stock_first = scope in STOCK_FIRST_SCOPES
    guest_paired = scope in (GUEST_PAIRED_SCOPE, ASSEMBLED_SCOPE)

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
    if stock_first:
        evidence["acceptance_eligible"] = False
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
            stage = "qemu-kvm-admission"
            evidence["host"]["kvm_admission"] = admit_qemu_kvm(scratch, output, evidence["cleanup"])
            if interactive:
                stage = "guestfs-appliance"
                kernel = platform.release()
                evidence["host"]["appliance"] = prepare_appliance_host(
                    scratch, Path("/boot") / f"vmlinuz-{kernel}", Path("/lib/modules") / kernel
                )
                probe = scratch / "appliance-probe.qcow2"
                command(output / "guestfs-disk.log", ["qemu-img", "create", "-f", "qcow2", str(probe), "1M"], 10)
                command(
                    output / "guestfs-appliance.log",
                    ["/usr/bin/python3", "-c",
                     "import os,sys; os.environ['LIBGUESTFS_DEBUG']='1'; import guestfs; from pathlib import Path; "
                     "from tests.native_clean_windows_overlay import guestfs_session; "
                     "print(guestfs.__file__, flush=True); "
                     "handle=guestfs_session(Path(sys.argv[1]), writable=False); handle.shutdown(); handle.close()",
                     str(probe)],
                    90,
                )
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
                media = prepare_guest_media(payload, scratch, output, evidence, scope=scope)
            stage = "publisher-image"
            stage_image(scratch / "evaluation.vhdx", image)
            if media is not None and image.get("local_sha256") != PUBLISHED_VHDX_SHA256:
                raise ValueError("Complete VHDX SHA-256 differs from the admitted original boot observation")
            stage = "guest-observation"
            if media is None:
                boot(stack, scratch, output, evidence, evidence["cleanup"])
            else:
                try:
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
                    result = require_guest_completion(media, output, evidence, stock_first=stock_first, guest_paired=guest_paired)
                    if stock_first:
                        evidence["stock_first_observation"] = result
                    if guest_paired:
                        evidence["guest_pair_observation"] = result
                except (OSError, EOFError, ValueError, RuntimeError, subprocess.SubprocessError):
                    retain_failed_boot_markers(scratch, output, evidence)
                    raise
            stage = "cleanup"
        evidence["outcome"] = ("guest-pair-observed" if guest_paired else "stock-first-observed" if stock_first else
                               "interactive-transport-observed" if interactive else "observation-window-ended")
        return 0
    except (OSError, EOFError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        evidence["outcome"] = ("guest-pair-incomplete" if guest_paired else "stock-first-incomplete" if stock_first else
                               "interactive-incomplete" if interactive else "diagnostic-stopped")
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
