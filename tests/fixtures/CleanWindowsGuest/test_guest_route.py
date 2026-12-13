import base64
import hashlib
import json
import os
import shutil
import struct
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path, PureWindowsPath
from typing import Any
from unittest.mock import Mock, patch
from zipfile import ZipFile

from tests import native_clean_windows_boot as boot

ACCOUNT = "ncd0510123456789"
NS = {"u": "urn:schemas-microsoft-com:unattend"}


def prepared_payload(path):
    for name in boot.PAYLOAD_FILES:
        member = path / name
        member.parent.mkdir(parents=True, exist_ok=True)
        member.write_bytes(name.encode())
    with ZipFile(path / "candidate.zip", "w") as archive:
        archive.writestr("NetCoreDbg.Mcp.Stateless.exe", b"fixture apphost")
        archive.writestr("bridge/FlaUIBridge.exe", b"fixture bridge")
    (path / "candidate.sha256").write_text(
        hashlib.sha256((path / "candidate.zip").read_bytes()).hexdigest() + "\n", encoding="utf-8"
    )
    return path


def write_receipt(root, name, value):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def write_wire(root, name, records):
    (root / "client" / f"stdio.{name}.jsonl").write_bytes(
        b"".join(json.dumps(record).encode() + b"\n" for record in records)
    )


def completed_receipts(output, *, guest_paired=False):
    receipts = output / "guest" / "evidence"
    scratch = r"C:\Users\ncd0510123456789\AppData\Local\NCD051Probe"
    workspace = scratch + r"\client"
    apphost = workspace + r"\installed\NetCoreDbg.Mcp.Stateless.exe"
    bridge = workspace + r"\installed\bridge\FlaUIBridge.exe"
    stock = workspace + r"\stock\netcoredbg.exe"
    fixture_name = PureWindowsPath(boot.GUEST_FIXTURE).name if guest_paired else "ProviderAttachFixture.exe"
    fixture_image = str(PureWindowsPath(workspace) / "fixture" / fixture_name)
    client_image = r"D:\payload\client\CleanWindowsMcpProbe.exe"
    package = r"D:\payload\candidate.zip"
    sid = "S-1-5-21-1-2-3-1001"
    ticks = 639324576000000000
    client = dict(pid=14, sessionId=1, imagePath=client_image, startTicks=str(ticks + 40_000_000))
    peer = dict(pid=16, sessionId=1, imagePath=apphost, startTicks=str(ticks + 60_000_000))
    fixture = dict(pid=18, sessionId=1, imagePath=fixture_image, startTicks=str(ticks + 80_000_000))
    powershell = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
    scheduler = r"C:\Windows\System32\svchost.exe"
    images = {
        3: scheduler, 11: powershell, 12: powershell, 13: client_image, 14: client_image,
        15: apphost, 16: apphost, 17: stock, 18: fixture_image, 19: bridge,
    }
    starts = [dict(recordId=100 + i, createdUtc=f"2026-12-10T00:00:{i:02d}.0000000Z", pid=pid, parentPid=parent,
                   image=images[pid], parentImage=images[parent], creatorSid=sid if i > 1 else "S-1-5-18",
                   targetSid="S-1-0-0" if i > 1 else sid, integritySid="S-1-16-8192")
              for i, (pid, parent) in enumerate(((11, 3), (12, 11), (13, 11), (14, 11), (15, 14), (16, 14),
                                                 (17, 16), (18, 17), (19, 16)), 1)]
    digest = "a" * 64
    host_sha = "b" * 64
    bridge_sha = "c" * 64
    fixture_sha = "d" * 64
    stock_sha = "e" * 64
    client_sha = "f" * 64
    guest = dict(status="completed", account=ACCOUNT, consoleSessionId=1, explorerPid=10, userSid=sid,
                 auditStartRecordId=100, taskLogonType="Interactive", taskRunLevel="Limited", lastTaskResult=0)
    identities = dict(packageSha256=digest, host=dict(path=apphost, sha256=host_sha),
                      bridge=dict(path=bridge, sha256=bridge_sha), stock=dict(path=stock, sha256=stock_sha),
                      fixture=dict(path=fixture_image, sha256=fixture_sha),
                      stockFiles=[dict(relativePath="netcoredbg.exe", sha256=stock_sha)],
                      fixtureFiles=[dict(relativePath=fixture_name, sha256=fixture_sha)])
    server_sha = "1" * 64
    if guest_paired:
        guest["status"] = "guest-pair-observed"
        write_receipt(receipts, "client/installed-server.json", dict(path=str(PureWindowsPath(apphost).with_suffix(".dll")), sha256=server_sha))
    inventory = dict(account=ACCOUNT, accountSid=sid, systemDrive="C:", path=r"C:\Windows\System32",
                     patterns=["python*.exe", "py.exe", "pyw.exe", "pypy*.exe", "ipy.exe", "micropython.exe",
                               "graalpy.exe", "python*.dll", "python*.cmd", "python*.bat"],
                     volumeMatches=[], volumeListingExitCode=None, pathMatches=[], pathSearchExitCode=1,
                     pathListingExitCode=None, registryMatches=[], appInstallerPackage=None,
                     appInstallerRedirects=[], appInstallerRedirectRefusals=[], interpreterCandidates=[])
    records = {
        "specialize.json": dict(account=ACCOUNT, observer="LocalSystem", inputVolume="NCD051IN", outputVolume="NCD051OUT"),
        "observer-start.json": dict(observerPid=9),
        "windows.json": dict(installationType="Server", editionId="ServerDatacenterEval", is64Bit=True,
                             licenses=[dict(LicenseStatus=2, GracePeriodRemaining=100)]),
        "interactive-session.json": dict(user="GUEST\\" + ACCOUNT, userSid=sid, groupSids=["S-1-5-32-545"], pid=11,
                                         sessionId=1, consoleSessionId=1, desktop="Default", windowStation="WinSta0", userInteractive=True),
        "interpreter-machine.json": dict(inventory, volumeSearchExitCode=1, observerSid="S-1-5-18", observerPid=9),
        "interpreter-user.json": dict(inventory, volumeSearchExitCode=None, observerSid=sid, observerPid=11),
        "interpreter-launch-control.json": dict(createdProcess=False, nativeErrorCode=2, sessionId=1, launcherPid=12,
                                                executable=scratch + r"\python.exe", workingDirectory=scratch,
                                                method="Process.Start (UseShellExecute=false)"),
        "process-starts.json": starts,
        "process-audit.json": dict(clientImageSha256=client_sha, clientImagePath=client_image, successEventId=4688,
                                   firstRecordId=100, endRecordId=109, eventCount=len(starts), powershellImagePath=powershell),
        "user-completion.json": dict(status="completed", sessionId=1, wrapperPid=11, launcherPid=12, clientPid=14, clientExitCode=0),
        "digest-control.json": dict(pid=13, exitCode=1, workspaceEmpty=True,
                                    workspace=scratch + r"\digest-control"),
        "digest-control/package-digest.json": dict(path=package, expected="0" + digest[1:], actual=digest, accepted=False),
        "digest-control/failure.json": dict(error="System.IO.InvalidDataException: Candidate archive SHA-256 mismatch. No payload was extracted or started."),
        "client/package-digest.json": dict(path=package, expected=digest, actual=digest, accepted=True),
        "client/inputs.json": identities,
        "client/setup-process.json": dict(pid=15, imagePath=apphost, exitCode=0),
        "client/setup.stdout.json": dict(mcpServers=dict(netcoredbg=dict(command=apphost, args=["--legacy-compat", "--project-from-cwd"],
                                                                       env=dict(NETCOREDBG_PATH=stock, FLAUI_BRIDGE_PATH=bridge)))),
        "client/client-process.json": client,
        "client/peer-process.json": peer,
        "client/fixture-process.json": fixture,
        "client/terminal.json": dict(client=client.copy(), peer=peer.copy(), fixture=fixture.copy(), receiverHwnd=500,
                                     stdinClosed=True, stdoutEof=True, forcedCleanup=False, peerExitCode=0, fixtureExitCode=0),
    }
    if guest_paired:
        records["user-completion.json"]["status"] = "guest-pair-observed"
    for seq, name in enumerate(("ready", "before", "after", "exit")):
        records[f"client/receiver-{name}.json"] = dict(
            schemaVersion=1, seq=seq, pid=18, processStartTicks=fixture["startTicks"], rejections=[],
            phase="exited" if seq == 3 else "main", exitRequested=seq == 3, cleanup="closed-all" if seq == 3 else "none",
            windows=[] if seq == 3 else [dict(role="main", title="Discovery Main", identityKind="hwnd", handle="500", visible=True,
                                              root=dict(automationId="ScopedRoot"))],
            patternControls=dict(invokeCount=int(seq >= 2), buttonPointerCount=0, replacementInvokeCount=0),
        )
        if seq:
            records[f"client/receiver-command-{seq}.json"] = dict(seq=seq, action="exit" if seq == 3 else "pattern-sample")
    for name, value in records.items():
        write_receipt(receipts, name, value)
    names = ("start_debug", "ui_invoke", "stop_debug")
    params = [dict(name="start_debug", arguments=dict(program=fixture_image, cwd=workspace + r"\fixture",
                   pre_build=False, stop_at_entry=False, env=dict(NATIVE_DISCOVERY_ORACLE_DIR=workspace + r"\oracle", NATIVE_DISCOVERY_PATTERNS="1"))),
              dict(name="ui_invoke", arguments=dict(automation_id="PatternInvoke")), dict(name="stop_debug")]
    requests = [dict(jsonrpc="2.0", id=1, method="initialize", params={"protocolVersion": "2025-11-25",
                     "clientInfo": {"name": "CleanWindowsMcpProbe", "version": "1.0.0"}}),
                dict(jsonrpc="2.0", method="notifications/initialized"), dict(jsonrpc="2.0", id=2, method="tools/list")]
    requests.extend(dict(jsonrpc="2.0", id=i, method="tools/call", params=value) for i, value in enumerate(params, 3))
    invoke = dict(invoked=True, automationId="PatternInvoke", method="InvokePattern", name="Pattern action", controlType="Button")
    replies = [dict(protocolVersion="2025-11-25"), dict(tools=[dict(name=name) for name in names])]
    replies.extend(dict(content=[dict(type="text", text=json.dumps(envelope))]) for envelope in (
        dict(data=dict(success=True, program=fixture_image)), dict(data=invoke), dict(state="idle", data=dict(success=True)),
    ))
    if guest_paired:
        params[0]["arguments"]["env"] = {"NCD051_RECEIVER_ORACLE_DIR": str(PureWindowsPath(workspace) / "oracle")}
    write_wire(receipts, "client-to-server", requests)
    write_wire(receipts, "server-to-client", [dict(jsonrpc="2.0", id=i, result=reply) for i, reply in enumerate(replies, 1)])
    sha_map = dict(zip(("candidate.zip", "stock/netcoredbg.exe", f"fixture/{fixture_name}", "client/CleanWindowsMcpProbe.exe"),
                       (digest, stock_sha, fixture_sha, client_sha), strict=True))
    evidence: dict[str, Any] = dict(guest_completion=guest, desktop_experience="not-assessed", media={
        "payload_files": {name: {"sha256": sha} for name, sha in sha_map.items()},
        "installed_executables": {"host": host_sha, "bridge": bridge_sha},
    })
    if guest_paired:
        evidence["media"]["fixture_profile"] = boot.GUEST_PAIRED_SCOPE
        evidence["media"]["installed_executables"]["server"] = server_sha
    return boot.GuestMedia(Path("input.iso"), Path("result.img"), ACCOUNT), evidence, receipts, requests, replies


ANSWER = boot.render_answer(ACCOUNT, "UserPass1!", "AdminPass1!").encode("utf-8")


class FakeHandle:
    """Minimal libguestfs stand-in: only the calls the overlay module makes."""

    def __init__(self, pointer=None, competing=(), directories=(), sync_error=None):
        self.files = {"/Windows/System32/config/SYSTEM": b"hive", "/Windows/Panther/Unattend.xml": b"cached"}
        self.directories = {"/": True, "/Windows": True, "/Windows/System32": True,
                            "/Windows/System32/config": True, "/Windows/Panther": True}
        self.directories.update({path: True for path in directories})
        self.pointer = pointer
        self.competing = list(competing)
        self.sync_error = sync_error
        self.files.update(
            {f"{boot.overlay_answer.ANSWER_DIR}/{name}": b"existing answer" for name in competing}
        )
        self.writes = []
        self.mounted = []
        self.flushes = 0
        self.hive_open = False

    def set_network(self, _value):
        return None

    def set_backend(self, _value):
        return None

    def set_autosync(self, _value):
        return None

    def add_drive_opts(self, path, **_kwargs):
        self.drive = path

    def launch(self):
        return None

    def shutdown(self):
        return None

    def close(self):
        return None

    def sync(self):
        self.flushes += 1
        if self.sync_error is not None:
            raise self.sync_error

    def umount_all(self):
        return None

    def ls(self, path):
        prefix = path.rstrip("/") + "/"
        names = {
            entry[len(prefix):].split("/", 1)[0]
            for entry in (*self.files, *self.directories)
            if entry.startswith(prefix) and entry != path.rstrip("/")
        }
        return sorted(name for name in names if name not in ("", ".", ".."))

    def lowercased(self):
        """Rebuild this overlay the way an all-lowercase NTFS directory tree looks."""
        rewritten = type(self)(pointer=self.pointer, sync_error=self.sync_error)
        rewritten.competing = list(self.competing)
        rewritten.files = {path.casefold(): data for path, data in self.files.items()}
        rewritten.directories = {path.casefold(): present for path, present in self.directories.items()}
        return rewritten

    def list_filesystems(self) -> dict[str, str] | list[tuple[str, str]]:
        return {"/dev/sda1": "fat32", "/dev/sda2": "ntfs"}

    def mount_ro(self, device, mountpoint):
        if device == "/dev/sda2":
            self.mounted.append(("ro", device, mountpoint))

    def mount(self, device, mountpoint):
        self.mounted.append(("rw", device, mountpoint))

    def umount(self, _mountpoint):
        return None

    def is_file(self, path):
        return path in self.files

    def is_dir(self, path):
        return self.directories.get(path, path == boot.overlay_answer.ANSWER_DIR)

    def exists(self, path):
        return self.is_file(path) or self.is_dir(path)

    def filesize(self, path):
        return len(self.files[path])

    def checksum(self, _kind, path):
        return hashlib.sha256(self.files[path]).hexdigest().encode()

    def mkdir_p(self, path):
        parent = path.rsplit('/', 1)[0] or '/'
        if not self.is_dir(parent):
            self.mkdir_p(parent)
        self.directories[path] = True

    def write(self, path, data):
        self.writes.append(path)
        self.files[path] = data

    def download(self, path, local):
        Path(local).write_bytes(self.files[path])

    def download_offset(self, path, local, offset, length):
        Path(local).write_bytes(self.files[path][offset:offset + length])

    def hivex_open(self, path):
        assert path.casefold() == boot.overlay_answer.SYSTEM_HIVE.casefold(), path
        self.hive_open = True

    def hivex_close(self):
        self.hive_open = False

    def hivex_root(self):
        return 1

    def hivex_node_name(self, node):
        return {1: "SYSTEM", 2: "Setup", 3: "Other"}[node].encode()

    def hivex_node_children(self, node):
        return [{"hivex_node_h": child} for child in ([2, 3] if node == 1 else [])]

    def hivex_node_values(self, node):
        return [{"hivex_value_h": 4}] if node == 2 and self.pointer else []

    def hivex_value_key(self, _value):
        return b"UnattendFile"

    def hivex_value_type(self, _value):
        return 1

    def hivex_node_get_child(self, *_args):
        raise AssertionError("Staging must enumerate keys, not probe absent names")

    def hivex_node_get_value(self, *_args):
        raise AssertionError("Staging must enumerate values, not probe absent names")


class OverlayStagingTests(unittest.TestCase):
    def stage(self, handle, answer=ANSWER):
        with tempfile.TemporaryDirectory(prefix="ncd051-overlay-", dir=Path.cwd()) as scratch:
            with patch.object(boot.overlay_answer, "guestfs_session", return_value=handle):
                overlay = Path(scratch, "writes.qcow2")
                overlay.write_bytes(b"qcow2")
                return boot.overlay_answer.stage_overlay_answer(overlay, answer, scratch)

    def test_stages_exact_answer_at_the_higher_precedence_location(self):
        handle = FakeHandle()
        record = self.stage(handle)
        self.assertEqual(record["location"], r"%WINDIR%\Panther\Unattend\Unattend.xml")
        self.assertEqual(record["implicit_search_order"], 2)
        self.assertEqual(record["bytes"], len(ANSWER))
        self.assertEqual(record["sha256"], hashlib.sha256(ANSWER).hexdigest())
        self.assertEqual(record["readback"], "byte-identical")
        self.assertEqual(record["cached_panther_answer_present"], True)
        self.assertIs(record["registry_pointer_present"], False)
        self.assertEqual(handle.writes, ["/Windows/Panther/Unattend/Unattend.xml"])
        self.assertEqual(handle.files[handle.writes[0]], ANSWER)
        self.assertEqual(handle.mounted, [("ro", "/dev/sda2", "/"), ("rw", "/dev/sda2", "/")])
        self.assertFalse(handle.hive_open)

    def test_stages_answer_when_the_vendor_image_has_no_panther_directory(self):
        handle = FakeHandle().lowercased()
        del handle.directories["/windows/panther"]
        del handle.files["/windows/panther/unattend.xml"]

        record = self.stage(handle)

        target = "/windows/Panther/Unattend/Unattend.xml"
        self.assertEqual(handle.writes, [target])
        self.assertEqual(handle.files[target], ANSWER)
        self.assertEqual(record["location"], r"%WINDIR%\Panther\Unattend\Unattend.xml")
        self.assertEqual(record["readback"], "byte-identical")
        self.assertFalse(record["cached_panther_answer_present"])

    def test_does_not_replace_a_file_named_panther(self):
        handle = FakeHandle().lowercased()
        del handle.directories["/windows/panther"]
        del handle.files["/windows/panther/unattend.xml"]
        handle.files["/windows/panther"] = b"vendor file"

        with self.assertRaisesRegex(boot.overlay_answer.OverlayError, "to be a directory"):
            self.stage(handle)

        self.assertEqual(handle.files["/windows/panther"], b"vendor file")
        self.assertEqual(handle.writes, [])

    def test_refuses_a_higher_precedence_registry_pointer(self):
        handle = FakeHandle(pointer=True)
        with self.assertRaisesRegex(boot.overlay_answer.OverlayError, "HKLM.SYSTEM.Setup.UnattendFile"):
            self.stage(handle)
        self.assertEqual(handle.writes, [])

    def test_refuses_a_preexisting_higher_precedence_answer(self):
        for name in ("Unattend.xml", "Autounattend.xml"):
            with self.subTest(name=name):
                handle = FakeHandle(competing=[name])
                with self.assertRaisesRegex(boot.overlay_answer.OverlayError, name):
                    self.stage(handle)
                self.assertEqual(handle.writes, [])

    def test_refuses_a_case_equivalent_answer_already_in_the_directory(self):
        for name in ("unattend.xml", "UNATTEND.XML", "autounattend.xml"):
            with self.subTest(name=name):
                handle = FakeHandle(competing=[name])
                with self.assertRaises(boot.overlay_answer.OverlayError):
                    self.stage(handle)
                self.assertEqual(handle.writes, [])
                self.assertNotIn("/Windows/Panther/Unattend/Unattend.xml", handle.files)

    def test_stages_into_the_case_folded_directory_the_guest_already_has(self):
        handle = FakeHandle().lowercased()
        record = self.stage(handle)
        self.assertEqual(handle.writes, ["/windows/panther/Unattend/Unattend.xml"])
        self.assertEqual(record["location"], r"%WINDIR%\panther\Unattend\Unattend.xml")
        self.assertEqual(record["sha256"], hashlib.sha256(ANSWER).hexdigest())
        self.assertIs(record["cached_panther_answer_present"], True)

    def test_reuses_an_existing_case_folded_answer_directory(self):
        handle = FakeHandle().lowercased()
        handle.directories["/windows/panther/unattend"] = True
        record = self.stage(handle)
        self.assertEqual(handle.writes, ["/windows/panther/unattend/Unattend.xml"])
        self.assertEqual(record["location"], r"%WINDIR%\panther\unattend\Unattend.xml")

    def test_refuses_ambiguous_case_aliases_in_the_answer_directory(self):
        handle = FakeHandle()
        handle.directories["/Windows/Panther/Unattend"] = True
        handle.directories["/Windows/Panther/unattend"] = True
        with self.assertRaisesRegex(boot.overlay_answer.OverlayError, "case-aliased"):
            self.stage(handle)
        self.assertEqual(handle.writes, [])

    def test_refuses_when_the_answer_cannot_be_flushed(self):
        handle = FakeHandle(sync_error=OSError("appliance sync failed"))
        with self.assertRaisesRegex(OSError, "appliance sync failed"):
            self.stage(handle)
        self.assertGreaterEqual(handle.flushes, 1)

    def test_flushes_before_reporting_staging_as_committed(self):
        handle = FakeHandle()
        record = self.stage(handle)
        self.assertEqual(record["readback"], "byte-identical")
        self.assertGreaterEqual(handle.flushes, 1)

    def test_refuses_empty_or_oversized_answer_bytes(self):
        for answer in (b"", b"x" * (boot.overlay_answer.ANSWER_LIMIT + 1), "not bytes"):  # type: ignore[var-annotated]
            with self.subTest(kind=type(answer).__name__), self.assertRaises(
                boot.overlay_answer.OverlayError
            ):
                self.stage(FakeHandle(), answer)  # type: ignore[arg-type]

    def test_accepts_either_binding_shape_for_the_filesystem_listing(self):
        handle = FakeHandle()
        handle.list_filesystems = lambda: [("/dev/sda1", "fat32"), ("/dev/sda2", "ntfs")]
        record = self.stage(handle)
        self.assertEqual(record["location"], r"%WINDIR%\Panther\Unattend\Unattend.xml")
        self.assertEqual(handle.writes, ["/Windows/Panther/Unattend/Unattend.xml"])

    def test_refuses_anything_but_the_private_overlay(self):
        with tempfile.TemporaryDirectory(prefix="ncd051-overlay-", dir=Path.cwd()) as scratch:
            for name in ("writes.vhdx", "writes.img", "evaluation.vhdx"):
                path = Path(scratch, name)
                path.write_bytes(b"not the overlay")
                with self.subTest(name=name), self.assertRaises(boot.overlay_answer.OverlayError):
                    boot.overlay_answer.stage_overlay_answer(path, ANSWER, scratch)

    def test_failed_marker_extraction_leaves_the_failure_disposition(self):
        evidence = {"cleanup": {"qemu": {"exit_code": 1}}, "answer_overlay": {"windows_partition": "/dev/sda2"}}
        with tempfile.TemporaryDirectory(prefix="ncd051-markers-", dir=Path.cwd()) as scratch:
            (Path(scratch) / "writes.qcow2").write_bytes(b"qcow2")
            with patch.object(boot.subprocess, "run", side_effect=OSError("no appliance")) as collect:
                boot.retain_failed_boot_markers(scratch, scratch, evidence)
            argv, = collect.call_args.args
            self.assertEqual(argv[-1], "/dev/sda2")
            self.assertEqual(collect.call_args.kwargs["stderr"], subprocess.DEVNULL)
            self.assertEqual(collect.call_args.kwargs["timeout"], 110)
            self.assertEqual(
                evidence["setup_markers_failure"], {"type": "OSError", "status": "not-retained"}
            )
            self.assertNotIn("no appliance", json.dumps(evidence))
            self.assertNotIn("setup_markers", evidence)
            self.assertEqual(evidence["cleanup"]["qemu"]["exit_code"], 1)
            self.assertFalse((Path(scratch) / "setup-markers.json").exists())

    def test_failed_boot_without_a_stopped_owned_qemu_skips_extraction(self):
        evidence = {"cleanup": {}, "answer_overlay": {"windows_partition": "/dev/sda2"}}
        with tempfile.TemporaryDirectory(prefix="ncd051-markers-", dir=Path.cwd()) as scratch:
            (Path(scratch) / "writes.qcow2").write_bytes(b"qcow2")
            with patch.object(boot.subprocess, "run") as collect:
                boot.retain_failed_boot_markers(scratch, scratch, evidence)
            collect.assert_not_called()
            self.assertEqual(
                evidence["setup_markers_failure"],
                {"type": "OverlayError", "status": "not-retained"},
            )

    def test_setup_marker_scan_reports_fixed_identifiers_and_counts_only(self):
        log = "\n".join([
            "2026-12-10 05:00:00, Info    [0x0600b8] Windows Setup searched for answer files",
            "2026-12-10 05:00:01, Error   [0x0601a4] Setup could not use the answer file",
            "2026-12-10 05:00:02, Info    Running specialize pass",
            "2026-12-10 05:00:03, Info    Register-GuestObserver.ps1 launched",
            "2026-12-10 05:00:04, Info    unrelated chatter about telemetry",
            r"2026-12-10 05:00:05, Info    Selected answer file C:\Windows\Panther\Unattend\Unattend.xml",
            r"2026-12-10 05:00:06, Info    Cached answer file C:\Windows\Panther\Unattend.xml",
            "<Password><Value>UserPass1!</Value></Password>",
            "2026-12-10 05:00:05, Info    answer file held UserPass1! \x07 bell",
        ]) + "\n"
        with tempfile.TemporaryDirectory(prefix="ncd051-logs-", dir=Path.cwd()) as scratch:
            path = Path(scratch, "setupact.log")
            path.write_bytes(log.encode("utf-16"))
            facts = boot.overlay_answer.log_facts(path)
        export = json.dumps(facts)
        self.assertNotIn("UserPass1!", export)
        self.assertNotIn("<Value>", export)
        self.assertNotIn("unrelated chatter", export)
        self.assertNotIn("\\u0007", export)
        self.assertEqual(facts, {
            "lines": 9, "bounded": False,
            "topics": {"answer-source": 5, "selection-error": 1, "observer": 1},
            "passes": {"specialize": 1},
            "answerPathMentions": {"staged": 1, "cached": 1},
            "error_codes": {"setup-message:0x0601a4": 1},
            "first_log_time": "2026-12-10 05:00:00",
            "last_log_time": "2026-12-10 05:00:05",
        })

    def test_log_facts_bound_the_scan_without_retaining_text(self):
        log = "".join(f"Info answer file line {index}\n" for index in range(10))
        with tempfile.TemporaryDirectory(prefix="ncd051-logs-", dir=Path.cwd()) as scratch:
            path = Path(scratch, "setupact.log")
            path.write_text(log, encoding="utf-8")
            with patch.object(boot.overlay_answer, "MAX_LOG_LINES", 3):
                facts = boot.overlay_answer.log_facts(path)
        self.assertEqual(facts["lines"], 3)
        self.assertIs(facts["bounded"], True)
        self.assertEqual(facts["topics"]["answer-source"], 3)

    def test_large_utf16_log_keeps_recent_setup_phase_without_retaining_text(self):
        handle = FakeHandle()
        path = "/Windows/Panther/setupact.log"
        handle.files[path] = (("2026-12-11 20:01:00, Info specialize " + "old " * 160 + "\n")
                              + "2026-12-11 22:12:34, Info oobeSystem Password=DoNotRetain!\n").encode("utf-16")
        with tempfile.TemporaryDirectory(prefix="ncd051-tail-") as temp:
            with patch.object(boot.overlay_answer, "LOG_LIMIT", 200):
                row = boot.overlay_answer.log_source(handle, ("Windows", "Panther"), "setupact.log", Path(temp) / "log")
        self.assertIs(row["bounded"], True)
        self.assertEqual(row["passes"], {"oobeSystem": 1})
        self.assertEqual(row["last_log_time"], "2026-12-11 22:12:34")
        self.assertNotIn("DoNotRetain!", json.dumps(row))

    def test_postmortem_keeps_other_phases_when_an_optional_source_fails(self):
        handle = FakeHandle()
        secret = "commandLine=PrivatePassword! 0xfeedface"
        setup = "/Windows/Panther/UnattendGC"
        servicing = "/Windows/Logs/CBS"
        tasks = "/Windows/System32/Tasks"
        for path in (setup, servicing, tasks):
            handle.mkdir_p(path)
        handle.files[f"{setup}/setupact.log"] = (
            f"2026-12-11 22:12:34, Info specialize RunSynchronous {secret}\n"
        ).encode()
        handle.files[f"{servicing}/CBS.log"] = (
            f"2026-12-11 22:18:00, Error CBS Failed to execute [HRESULT = 0x800f081f - CBS_E_SOURCE_MISSING] {secret}\n"
        ).encode()
        handle.files[f"{tasks}/NCD051GuestObserver"] = secret.encode()
        handle.hivex_open = Mock(side_effect=RuntimeError(secret))
        with tempfile.TemporaryDirectory(prefix="ncd051-postmortem-") as temp:
            scratch = Path(temp)
            overlay = scratch / "writes.qcow2"
            overlay.write_bytes(b"qcow2")
            with patch.object(boot.overlay_answer, "guestfs_session", return_value=handle) as session:
                boot.overlay_answer.retain_setup_markers(overlay, scratch, scratch, "/dev/sda2")
            written = (scratch / "setup-markers.json").read_text(encoding="utf-8")
            session.assert_called_once_with(overlay, writable=False)
        record = json.loads(written)
        self.assertNotIn("PrivatePassword", written)
        self.assertNotIn("feedface", written)
        self.assertEqual(record["registry_pointer"], {"status": "unreadable"})
        self.assertEqual(record["startup"], {"observer_task": True, "interactive_task": False})
        sources = {source["file"]: source for source in record["sources"]}
        panther = sources[r"%WINDIR%\Panther\UnattendGC\setupact.log"]
        self.assertEqual(panther["passes"], {"specialize": 1})
        self.assertEqual(panther["last_log_time"], "2026-12-11 22:12:34")
        cbs = sources[r"%WINDIR%\Logs\CBS\CBS.log"]
        self.assertEqual(cbs["error_codes"], {"hresult:0x800f081f": 1})
        self.assertEqual(cbs["last_log_time"], "2026-12-11 22:18:00")

    def test_marker_export_retains_only_digests_not_answer_content(self):
        handle = FakeHandle()
        handle.files["/Windows/Panther/setupact.log"] = (
            b"Info Windows Setup searched for answer files\n"
            b"Error Setup could not use the answer file\n"
        )
        handle.files["/Windows/Panther/setuperr.log"] = b"Error specialize RunSynchronous command failed\n"
        handle.files["/Windows/Panther/Unattend/Unattend.xml"] = ANSWER
        with tempfile.TemporaryDirectory(prefix="ncd051-markers-", dir=Path.cwd()) as scratch:
            output = Path(scratch, "output")
            output.mkdir()
            overlay = Path(scratch, "writes.qcow2")
            overlay.write_bytes(b"qcow2")
            with patch.object(boot.overlay_answer, "guestfs_session", return_value=handle):
                record = boot.overlay_answer.retain_setup_markers(overlay, output, scratch, "/dev/sda2")
            written = (output / "setup-markers.json").read_text(encoding="utf-8")
            self.assertNotIn("UserPass1!", written)
            self.assertNotIn("AdminPass1!", written)
            self.assertNotIn("<Value>", written)
            self.assertNotIn("could not use the answer file", written)
            self.assertNotIn("RunSynchronous", written)
            self.assertEqual(
                record["answers"]["staged"],
                {"location": r"%WINDIR%\Panther\Unattend\Unattend.xml", "present": True,
                 "bytes": len(ANSWER), "sha256": hashlib.sha256(ANSWER).hexdigest()},
            )
            self.assertEqual(record["answers"]["cached"]["present"], True)
            self.assertIsNone(record["registry_pointer"])
            self.assertEqual([source["file"] for source in record["sources"] if source["present"]], [
                r"%WINDIR%\Panther\setupact.log", r"%WINDIR%\Panther\setuperr.log",
            ])
            cbs, = [source for source in record["sources"] if source["file"].endswith("CBS.log")]
            self.assertIs(cbs["present"], False)
            self.assertEqual(record["sources"][0]["topics"], {
                "answer-source": 2, "selection-error": 1, "observer": 0,
            })
            self.assertEqual(record["sources"][1]["passes"], {"specialize": 1})
            self.assertNotIn("markers", record)
            self.assertEqual(record["support_limit"], boot.overlay_answer.SUPPORT_LIMIT)


class ApplianceHostTests(unittest.TestCase):
    def test_scoped_kvm_access_restores_each_phase_baseline(self):
        acl = b"initial owner and group"
        granted = b"temporary runner permission"

        def open_kvm(mode):
            if acl != granted:
                raise PermissionError("runner cannot open KVM")
            return boot.ExitStack()

        def read_baseline(args, *, stdout, **kwargs):
            stdout.write(acl)

        def update_acl(log, args, timeout):
            nonlocal acl
            acl = Path(args[-1].removeprefix("--restore=")).read_bytes() if args[-1].startswith("--restore=") else granted

        device = Mock()
        device.open.side_effect = open_kvm
        with (
            tempfile.TemporaryDirectory(dir=Path.cwd()) as temp,
            patch.object(boot, "KVM", device),
            patch.object(boot.os, "getuid", return_value=1001, create=True),
            patch.object(boot.subprocess, "run", side_effect=read_baseline),
            patch.object(boot, "command", side_effect=update_acl),
        ):
            with boot.ExitStack() as admission:
                boot.allow_kvm(admission, Path(temp), "kvm-admission")
                self.assertEqual(acl, granted)
            self.assertEqual(acl, b"initial owner and group")
            acl = b"new baseline after appliance"
            with boot.ExitStack() as guest:
                boot.allow_kvm(guest, Path(temp), "kvm-guest")
                self.assertEqual(acl, granted)
            self.assertEqual(acl, b"new baseline after appliance")

    def test_qemu_without_enabled_kvm_is_not_admitted(self):
        for response in ({"present": True, "enabled": False}, {"present": True}, {"present": True, "enabled": 1}):
            with self.subTest(response=response):
                monitor = Mock()
                monitor.receive.return_value = {"QMP": {}}
                monitor.execute.side_effect = [{}, response]
                with self.assertRaisesRegex(RuntimeError, "QEMU did not enable KVM"):
                    boot.observe_kvm(monitor)

    def test_root_only_runner_kernel_is_read_from_an_owned_copy(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as temp, patch.dict(os.environ):
            root = Path(temp)
            kernel, modules, scratch = root / "vmlinuz-host", root / "modules", root / "private"
            modules.mkdir()
            scratch.mkdir()
            original = b"kernel bytes from the admitted host"
            kernel.write_bytes(original)

            def privileged_read(args, *, stdout, **kwargs):
                stdout.write(Path(args[-1]).read_bytes())

            with patch.object(boot.os, "access", return_value=False), patch.object(
                boot.subprocess, "run", side_effect=privileged_read
            ):
                report = boot.prepare_appliance_host(scratch, kernel, modules)
            published = Path(os.environ["SUPERMIN_KERNEL"])
            self.assertEqual(published.parent, scratch)
            self.assertEqual(published.read_bytes(), original)
            self.assertEqual(kernel.read_bytes(), original)
            self.assertEqual(report["kernelCopySha256"], hashlib.sha256(original).hexdigest())

    def test_incomplete_privileged_read_does_not_admit_a_kernel(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as temp, patch.dict(os.environ):
            root = Path(temp)
            kernel, modules, scratch = root / "vmlinuz-host", root / "modules", root / "private"
            modules.mkdir()
            scratch.mkdir()
            kernel.write_bytes(b"complete kernel image")
            before = os.environ.get("SUPERMIN_KERNEL")
            with patch.object(boot.os, "access", return_value=False), patch.object(boot.subprocess, "run"):
                with self.assertRaisesRegex(ValueError, "kernel copy is incomplete"):
                    boot.prepare_appliance_host(scratch, kernel, modules)
            self.assertEqual(os.environ.get("SUPERMIN_KERNEL"), before)


class GuestRouteTests(unittest.TestCase):
    def alias_route(self, output):
        media, evidence, receipts, _, _ = completed_receipts(output)
        machine = boot.read_observation(receipts / "interpreter-machine.json")
        user = boot.read_observation(receipts / "interpreter-user.json")
        family = "Microsoft.DesktopAppInstaller_8wekyb3d8bbwe"
        full_name = "Microsoft.DesktopAppInstaller_1.30.320.0_x64__8wekyb3d8bbwe"
        root = rf"C:\Users\{ACCOUNT}\AppData\Local\Microsoft\WindowsApps"
        # Original 48790927031/1 where results, with the synthetic session's account.
        paths = [root + suffix for suffix in (r"\python.exe", r"\python3.exe",
                 rf"\{family}\python.exe", rf"\{family}\python3.exe")]
        package = dict(fullName=full_name, family=family, signatureKind="Store", status="Ok", developmentMode=False,
                       publisher="CN=Microsoft Corporation, O=Microsoft Corporation, L=Redmond, S=Washington, C=US",
                       applicationId="PythonRedirector", executable="AppInstallerPythonRedirector.exe",
                       entryPoint="Windows.FullTrustApplication", aliases=["python.exe", "python3.exe"])
        target = rf"C:\Program Files\WindowsApps\{full_name}\AppInstallerPythonRedirector.exe"
        redirects = [dict(path=path, reparseTag="0x8000001b", reparseVersion=3, packageFamily=family,
                          aumid=family + "!PythonRedirector", applicationType="0", target=target) for path in paths]
        machine.update(volumeMatches=paths, volumeSearchExitCode=0, volumeListingExitCode=0,
                       appInstallerPackage=package, appInstallerRedirects=redirects)
        user.update(pathMatches=paths[:2], pathSearchExitCode=0, pathListingExitCode=0,
                    appInstallerPackage=package, appInstallerRedirects=redirects[:2])
        write_receipt(receipts, "interpreter-machine.json", machine)
        write_receipt(receipts, "interpreter-user.json", user)
        return media, evidence, receipts, machine, user

    def test_original_four_where_matches_only_admit_proven_app_installer_redirects(self):
        with tempfile.TemporaryDirectory(prefix="ncd051-test-", dir=Path.cwd()) as root:
            output = Path(root)
            media, evidence, _, _, _ = self.alias_route(output)
            boot.require_guest_completion(media, output, evidence)

    def test_missing_foreign_or_inconsistent_alias_evidence_refuses_guest(self):
        mutations = (
            ("unaccounted root alias", "machine", lambda row: row["appInstallerRedirects"].pop(0)),
            ("plain executable at alias path", "machine", lambda row: row["appInstallerRedirects"][0].update(reparseTag=None)),
            ("wrong target", "machine", lambda row: row["appInstallerRedirects"][0].update(target=r"C:\tools\python.exe")),
            ("wrong activation", "user", lambda row: row["appInstallerRedirects"][0].update(aumid="Foreign!PythonRedirector")),
            ("foreign signature policy", "machine", lambda row: row["appInstallerPackage"].update(signatureKind="Developer")),
            ("missing OS package", "user", lambda row: row.pop("appInstallerPackage")),
            ("native access denied", "machine", lambda row: row["appInstallerRedirectRefusals"].append(
                {"path": row["volumeMatches"][0], "reason": "open-win32-5"})),
            ("missing manifest alias", "user", lambda row: row["appInstallerPackage"]["aliases"].pop()),
            ("foreign observer", "machine", lambda row: row.update(observerSid="S-1-5-21-1-2-3-1001")),
            ("foreign account", "user", lambda row: row.update(accountSid="S-1-5-21-1-2-3-1002")),
            ("replayed PID", "user", lambda row: row.update(observerPid=9)),
            ("wrong search status", "user", lambda row: row.update(pathSearchExitCode=1)),
            ("listing failed", "machine", lambda row: row.update(volumeListingExitCode=2)),
            ("volume not scanned", "machine", lambda row: row.update(volumeSearchExitCode=None)),
            ("true interpreter", "user", lambda row: row["pathMatches"].append(r"C:\tools\python.exe")),
            ("Python registration", "user", lambda row: row["registryMatches"].append("PythonCore")),
            ("duplicate evidence", "machine", lambda row: row["appInstallerRedirects"].append(row["appInstallerRedirects"][0])),
        )
        with tempfile.TemporaryDirectory(prefix="ncd051-test-", dir=Path.cwd()) as root:
            for label, scope, mutate in mutations:
                with self.subTest(label=label):
                    output = Path(root) / label
                    media, evidence, receipts, machine, user = self.alias_route(output)
                    inventory = machine if scope == "machine" else user
                    mutate(inventory)
                    write_receipt(receipts, f"interpreter-{scope}.json", inventory)
                    with self.assertRaises(RuntimeError):
                        boot.require_guest_completion(media, output, evidence)

    def audited_launch(self, output, image):
        media, evidence, receipts, _, _ = completed_receipts(output)
        starts = json.loads((receipts / "process-starts.json").read_text(encoding="utf-8"))
        audit = boot.read_observation(receipts / "process-audit.json")
        starts.append({**starts[2], "recordId": 110, "pid": 20, "image": image,
                       "createdUtc": "2026-12-10T00:00:10.0000000Z",
                       "parentPid": 13, "parentImage": starts[2]["image"]})
        audit["endRecordId"] = 110
        audit["eventCount"] = len(starts)
        write_receipt(receipts, "process-starts.json", starts)
        write_receipt(receipts, "process-audit.json", audit)
        return media, evidence

    def test_process_audit_refuses_a_product_launch_from_the_digest_control_workspace(self):
        with tempfile.TemporaryDirectory(prefix="ncd051-test-", dir=Path.cwd()) as root:
            control = r"c:/USERS/ncd0510123456789/appdata/LOCAL/ncd051probe/Digest-Control"
            for mutation, image in (
                ("installed product", control + r"\installed\NetCoreDbg.Mcp.Stateless.exe"),
                ("case-aliased product", control + r"/installed/netcoredbg.mcp.stateless.EXE"),
            ):
                with self.subTest(mutation=mutation):
                    output = Path(root) / mutation.replace(" ", "-")
                    media, evidence = self.audited_launch(output, image)
                    with self.assertRaisesRegex(RuntimeError, "wrong-digest refusal workspace"):
                        boot.require_guest_completion(media, output, evidence)

    def test_process_audit_admits_launches_from_adjacent_workspaces(self):
        with tempfile.TemporaryDirectory(prefix="ncd051-test-", dir=Path.cwd()) as root:
            adjacent = r"c:/USERS/ncd0510123456789/appdata/LOCAL/ncd051probe/Digest-Control-Cache"
            for mutation, image in (
                ("adjacent cache", adjacent + r"\installed\NetCoreDbg.Mcp.Stateless.exe"),
                ("adjacent sidecar",
                 r"C:\Users\ncd0510123456789\AppData\Local\NCD051Probe\digest-control.sha256"),
            ):
                with self.subTest(mutation=mutation):
                    output = Path(root) / mutation.replace(" ", "-")
                    media, evidence = self.audited_launch(output, image)
                    boot.require_guest_completion(media, output, evidence)

    def test_missing_or_substituted_originals_cannot_pass_a_completed_guest(self):
        with tempfile.TemporaryDirectory(prefix="ncd051-test-", dir=Path.cwd()) as root:
            for mutation in ("empty wire", "missing digest", "missing ready", "duplicate Invoke",
                             "unbound reply CID", "receiver PID mismatch", "wrong apphost hash",
                             "control workspace drift"):
                with self.subTest(mutation=mutation):
                    output = Path(root) / mutation
                    media, evidence, receipts, requests, replies = completed_receipts(output)
                    if mutation == "empty wire":
                        write_wire(receipts, "client-to-server", [])
                    elif mutation == "missing digest":
                        (receipts / "digest-control/package-digest.json").unlink()
                    elif mutation == "missing ready":
                        (receipts / "client/receiver-ready.json").unlink()
                    elif mutation == "duplicate Invoke":
                        write_wire(receipts, "client-to-server", [*requests[:5], {**requests[4], "id": 99}, requests[5]])
                    elif mutation == "unbound reply CID":
                        frames = [dict(jsonrpc="2.0", id=i, result=reply) for i, reply in enumerate(replies, 1)]
                        frames[3]["id"] = "4"
                        write_wire(receipts, "server-to-client", frames)
                    elif mutation == "receiver PID mismatch":
                        receiver = boot.read_observation(receipts / "client/receiver-after.json")
                        write_receipt(receipts, "client/receiver-after.json", {**receiver, "pid": 99})
                    elif mutation == "control workspace drift":
                        wrapper = boot.read_observation(receipts / "digest-control.json")
                        drifted = (PureWindowsPath(wrapper["workspace"])
                                   .with_name("digest-control-cache"))
                        write_receipt(receipts, "digest-control.json",
                                      {**wrapper, "workspace": str(drifted)})
                    else:
                        inputs = boot.read_observation(receipts / "client/inputs.json")
                        inputs["host"]["sha256"] = "0" * 64
                        write_receipt(receipts, "client/inputs.json", inputs)
                    with self.assertRaises(RuntimeError):
                        boot.require_guest_completion(media, output, evidence)
                    self.assertEqual(evidence["desktop_experience"], "observed-in-standard-user-console-session")

    def test_process_audit_must_join_the_original_product_children(self):
        with tempfile.TemporaryDirectory(prefix="ncd051-test-", dir=Path.cwd()) as root:
            for mutation in ("wrong fixture parent", "missing bridge", "wrong peer lifetime",
                             "successful interpreter start", "negative launched product"):
                with self.subTest(mutation=mutation):
                    output = Path(root) / mutation
                    media, evidence, receipts, _, _ = completed_receipts(output)
                    starts = json.loads((receipts / "process-starts.json").read_text(encoding="utf-8"))
                    audit = boot.read_observation(receipts / "process-audit.json")
                    if mutation == "wrong fixture parent":
                        starts[7].update(parentPid=16, parentImage=starts[5]["image"])
                    elif mutation == "missing bridge":
                        starts.pop()
                    elif mutation == "wrong peer lifetime":
                        starts[5]["createdUtc"] = "2026-12-10T00:05:00Z"
                    else:
                        event = {**starts[4], "recordId": 110, "pid": 20, "parentPid": 13,
                                 "parentImage": starts[2]["image"]}
                        if mutation == "successful interpreter start":
                            event["image"] = r"C:\tools\python3.exe"
                        starts.append(event)
                        audit["endRecordId"] = 110
                    audit["eventCount"] = len(starts)
                    write_receipt(receipts, "process-starts.json", starts)
                    write_receipt(receipts, "process-audit.json", audit)
                    with self.assertRaises(RuntimeError):
                        boot.require_guest_completion(media, output, evidence)

    def test_complete_originals_describe_the_admitted_journey(self):
        with tempfile.TemporaryDirectory(prefix="ncd051-test-", dir=Path.cwd()) as root:
            output = Path(root)
            media, evidence, _, _, _ = completed_receipts(output)
            boot.require_guest_completion(media, output, evidence)
            self.assertEqual(evidence["desktop_experience"], "observed-in-standard-user-console-session")

    def stock_first_receipts(self, output):
        media, evidence, receipts, _, _ = completed_receipts(output)
        client = boot.read_observation(receipts / "client/client-process.json")
        inputs = boot.read_observation(receipts / "client/inputs.json")
        adapter = dict(pid=17, sessionId=1, imagePath=inputs["stock"]["path"],
                       startTicks="639324576070000000")
        fixture = PureWindowsPath(inputs["fixture"]["path"])
        oracle = fixture.parents[1] / "direct-oracle"
        direct: dict[str, Any] = dict(
            client=client, adapter=adapter, target=None, stock=adapter["imagePath"],
            fixture=str(fixture), oracle=str(oracle), outcome="launch-configuration-eof",
            phase="launch-configuration", failure="EndOfStreamException: Direct stock stdout ended",
            startedUtc="2026-12-10T00:00:06Z", endedUtc="2026-12-10T00:00:19Z",
            configurationWritten=True, timedOut=False, stdoutEof=True,
            stdoutEofBeforeCleanup=True, adapterExitedBeforeCleanup=True,
            adapterExitCode=1, targetExitCode=None, retired=True, forced=False,
            receiverReady=False, receiverExited=False, cleanupFailure=None,
            replies=dict(initialize=True, launch=None, configurationDone=None, disconnect=None),
        )
        evidence["guest_completion"]["status"] = "stock-first-observed"
        consumer = boot.read_observation(receipts / "user-completion.json")
        write_receipt(receipts, "user-completion.json", {**consumer, "status": "stock-first-observed"})
        starts = json.loads((receipts / "process-starts.json").read_text(encoding="utf-8"))
        setup, peer = starts[4:6]
        starts = [*starts[:4], {**starts[6], "parentPid": client["pid"], "parentImage": client["imagePath"],
                               "recordId": 587}]
        self.write_stock_audit(receipts, starts)
        write_receipt(receipts, "client/direct-comparison.json", direct)
        providers = {name: {"status": "unobserved", "reason": "no-attributable-record"}
                     for name in ("Application Error", ".NET Runtime", "Windows Error Reporting")}
        write_receipt(receipts, "client/launch-application-events.json",
                      {"direct": {"status": "unobserved", "providers": providers}})
        ordinary = ("setup", "stdio", "peer", "fixture", "receiver", "terminal")
        for original in (receipts / "client").iterdir():
            if original.name.startswith(ordinary):
                original.unlink()
        requests: list[dict[str, Any]] = [
            dict(type="request", seq=seq, command=command)
            for seq, command in enumerate(("initialize", "launch", "configurationDone"), 1)
        ]
        requests[1]["arguments"] = dict(program=str(fixture), cwd=str(fixture.parent), stopAtEntry=False,
                                        env={"NATIVE_DISCOVERY_ORACLE_DIR": str(oracle), "NATIVE_DISCOVERY_PATTERNS": "1"})
        replies = [dict(type="response", request_seq=1, command="initialize", success=True,
                        body={"supportsConfigurationDoneRequest": True}), dict(type="event", event="initialized")]
        self.write_stock_wire(receipts, "to", requests)
        self.write_stock_wire(receipts, "from", replies)
        (receipts / "client/direct-stock.stderr.log").touch()
        return media, evidence, receipts, direct, starts, (setup, peer), requests, replies

    @staticmethod
    def write_stock_audit(receipts, starts):
        audit = boot.read_observation(receipts / "process-audit.json")
        write_receipt(receipts, "process-audit.json", {**audit, "eventCount": len(starts),
                      "endRecordId": max(event["recordId"] for event in starts)})
        write_receipt(receipts, "process-starts.json", starts)

    @staticmethod
    def write_stock_wire(receipts, direction, frames, tail=b"", *, arm="client"):
        wire = bytearray()
        for frame in frames:
            payload = json.dumps(frame).encode()
            wire.extend(f"Content-Length: {len(payload)}\r\n\r\n".encode() + payload)
        (receipts / arm / f"direct-dap-{direction}-stock.bin").write_bytes(wire + tail)

    def test_guest_pair_media_accepts_only_the_named_loose_receiver_and_fresh_server(self):
        with tempfile.TemporaryDirectory(prefix="ncd051-paired-media-", dir=Path.cwd()) as temp:
            root = Path(temp)
            media = prepared_payload(root / "input")
            with ZipFile(media / "candidate.zip", "a") as archive:
                archive.writestr("NetCoreDbg.Mcp.Stateless.dll", b"exact-head server")
            digest = hashlib.sha256((media / "candidate.zip").read_bytes()).hexdigest()
            (media / "candidate.sha256").write_text(digest + "\n", encoding="ascii")
            with self.assertRaisesRegex(RuntimeError, "historical hosted-only fixture"):
                boot.stage_payload(media, root / "bad-receiver", guest_paired=True)
            (media / boot.PAYLOAD_FILES[3]).rename(media / boot.GUEST_FIXTURE)
            for name in ("CleanWindowsReceiver.dll", "CleanWindowsReceiver.runtimeconfig.json", "coreclr.dll"):
                (media / "fixture" / name).write_bytes(name.encode())
            paths = boot.stage_payload(media, root / "paired", guest_paired=True)
            self.assertEqual(paths["candidate.zip"]["sha256"], digest)
            candidate = root / "paired/candidate.zip"
            self.assertEqual(boot.installed_executable_hashes(candidate, guest_paired=True)["server"],
                             hashlib.sha256(b"exact-head server").hexdigest())
            with self.assertRaisesRegex(ValueError, "original installed apphost"):
                boot.installed_executable_hashes(candidate)

    def test_guest_pair_requires_a_retired_direct_control_before_a_fresh_ordinary_invoke(self):
        with tempfile.TemporaryDirectory(prefix="ncd051-paired-", dir=Path.cwd()) as temp:
            output = Path(temp)
            media, evidence, receipts, _, _ = completed_receipts(output, guest_paired=True)
            consumer = boot.read_observation(receipts / "user-completion.json")
            ordinary = boot.read_observation(receipts / "client/client-process.json")
            direct_dir = receipts / "direct-control"
            ordinary_inputs = boot.read_observation(receipts / "client/inputs.json")
            workspace = PureWindowsPath(ordinary_inputs["fixture"]["path"]).parents[1]
            control_workspace = workspace.parent / "direct-control"
            direct_inputs = {**ordinary_inputs, **{
                role: {**ordinary_inputs[role], "path": str(control_workspace / PureWindowsPath(ordinary_inputs[role]["path"]).relative_to(workspace))}
                for role in ("host", "bridge", "stock", "fixture")}}
            write_receipt(direct_dir, "inputs.json", direct_inputs)
            server = boot.read_observation(receipts / "client/installed-server.json")
            server["path"] = str(control_workspace / PureWindowsPath(server["path"]).relative_to(workspace))
            write_receipt(direct_dir, "installed-server.json", server)
            write_receipt(direct_dir, "package-digest.json", boot.read_observation(receipts / "client/package-digest.json"))
            client = {**ordinary, "pid": 30, "startTicks": "639324576031000000"}
            adapter = {**client, "pid": 31, "startTicks": "639324576032000000", "imagePath": direct_inputs["stock"]["path"]}
            target = {**client, "pid": 32, "startTicks": "639324576033000000", "imagePath": direct_inputs["fixture"]["path"]}
            consumer["directClient"] = dict(status="exited", exitCode=0, pid=client["pid"])
            write_receipt(receipts, "user-completion.json", consumer)
            write_receipt(direct_dir, "client-process.json", client)
            starts = json.loads((receipts / "process-starts.json").read_text(encoding="utf-8"))
            current_starts = starts[:3] + [
                {**starts[3], "recordId": 104 + i, "createdUtc": f"2026-12-10T00:00:03.{i+1}000000Z",
                 "pid": child["pid"], "image": child["imagePath"], "parentPid": parent["pid"], "parentImage": parent["imagePath"]}
                for i, (child, parent) in enumerate(((client, {"pid": 11, "imagePath": starts[0]["image"]}),
                                                     (adapter, client), (target, adapter)))
            ] + [{**event, "recordId": event["recordId"] + 3} for event in starts[3:]]
            self.write_stock_audit(receipts, current_starts)
            fixture = PureWindowsPath(target["imagePath"])
            oracle = fixture.parents[1] / "direct-oracle"
            direct = dict(client=client, adapter=adapter, target=target, stock=adapter["imagePath"], fixture=str(fixture),
                          oracle=str(oracle), outcome="receiver-ready", phase="done", failure=None, cleanupFailure=None,
                          startedUtc="2026-12-10T00:00:03.2000000Z", endedUtc="2026-12-10T00:00:03.8000000Z",
                          configurationWritten=True, timedOut=False, stdoutEof=True, stdoutEofBeforeCleanup=False,
                          adapterExitedBeforeCleanup=False, adapterExitCode=0, targetExitCode=0, retired=True, forced=False,
                          receiverReady=True, receiverExited=True,
                          replies=dict(initialize=True, launch=True, configurationDone=True, disconnect=True))
            write_receipt(direct_dir, "direct-comparison.json", direct)
            providers = {name: {"status": "unobserved", "reason": "no-attributable-record"}
                         for name in ("Application Error", ".NET Runtime", "Windows Error Reporting")}
            write_receipt(direct_dir, "launch-application-events.json", {"direct": {"status": "unobserved", "providers": providers}})
            requests = [dict(type="request", seq=seq, command=name) for seq, name in enumerate(direct["replies"], 1)]
            requests[1]["arguments"] = dict(program=str(fixture), cwd=str(fixture.parent), stopAtEntry=False,
                                           env={"NCD051_RECEIVER_ORACLE_DIR": str(oracle)})
            requests[3]["arguments"] = {"terminateDebuggee": False}
            replies = [dict(type="response", request_seq=seq, command=name, success=True)
                       for seq, name in enumerate(direct["replies"], 1)]
            replies[0]["body"] = {"supportsConfigurationDoneRequest": True}
            replies.insert(1, dict(type="event", event="initialized"))
            self.write_stock_wire(receipts, "to", requests, arm="direct-control")
            self.write_stock_wire(receipts, "from", replies, arm="direct-control")
            (direct_dir / "direct-stock.stderr.log").touch()
            ready = boot.read_observation(receipts / "client/receiver-ready.json")
            ready.update(pid=target["pid"], processStartTicks=target["startTicks"])
            write_receipt(direct_dir, "direct-receiver-ready.json", ready)
            write_receipt(direct_dir, "direct-receiver-exit.json", {**ready, "seq": 1, "phase": "exited",
                          "exitRequested": True, "cleanup": "closed-all", "windows": []})
            write_receipt(direct_dir, "direct-receiver-command-1.json", {"seq": 1, "action": "exit"})

            observed = boot.require_guest_completion(media, output, evidence, guest_paired=True)
            self.assertEqual(observed["directControl"]["target"]["pid"], 32)
            self.assertEqual(observed["ordinaryReceiver"]["pid"], 18)
            for tampered in ({"forced": True}, {"endedUtc": "2026-12-10T00:00:04.1000000Z"}):
                write_receipt(direct_dir, "direct-comparison.json", {**direct, **tampered})
                with self.assertRaises(RuntimeError):
                    boot.require_guest_completion(media, output, evidence, guest_paired=True)
            write_receipt(direct_dir, "direct-comparison.json", direct)
            (direct_dir / "direct-receiver-ready.json").unlink()
            with self.assertRaises(RuntimeError):
                boot.require_guest_completion(media, output, evidence, guest_paired=True)

    def test_stock_first_binds_cdrom_audit_aliases_only_to_the_admitted_client(self):
        with tempfile.TemporaryDirectory(prefix="ncd051-test-", dir=Path.cwd()) as root:
            output = Path(root)
            media, evidence, receipts, _, starts, _, _, _ = self.stock_first_receipts(output)
            evidence["media"]["input_volume"] = "NCD051IN"
            wrapper, launcher, refusal, client, adapter = starts
            alias = r"\Device\CdRom0\payload\client\CleanWindowsMcpProbe.exe"
            refusal = {**refusal, "recordId": 565, "pid": 2192, "image": alias}
            client = {**client, "recordId": 571, "image": alias}
            adapter = {**adapter, "recordId": 580, "parentImage": alias}
            self.write_stock_audit(receipts, [wrapper, launcher, refusal, client, adapter])
            digest = boot.read_observation(receipts / "digest-control.json")
            write_receipt(receipts, "digest-control.json", {**digest, "pid": 2192})
            with self.assertRaisesRegex(RuntimeError, "Missing unique successful start for PID 2192"):
                boot.require_guest_completion(media, output, evidence, stock_first=True)

            audit = boot.read_observation(receipts / "process-audit.json")
            consumer = boot.read_observation(receipts / "user-completion.json")
            binding = dict(drive="D:", volume="NCD051IN", driveType=5, device=r"\Device\CdRom0")
            write_receipt(receipts, "process-audit.json", {**audit, "inputDevice": binding})
            write_receipt(receipts, "user-completion.json", {**consumer, "inputDevice": binding})
            observed = boot.require_guest_completion(media, output, evidence, stock_first=True)
            self.assertEqual(observed["outcome"], "launch-configuration-eof")
            self.assertEqual(boot.read_observation(receipts / "process-audit.json")["inputDevice"], binding)
            raw = json.loads((receipts / "process-starts.json").read_text(encoding="utf-8"))
            self.assertEqual(next(event["image"] for event in raw if event["recordId"] == 565), alias)

            for foreign in (r"\Device\CdRom01\payload\client\CleanWindowsMcpProbe.exe",
                            r"\Device\CdRom0\foreign\payload\client\CleanWindowsMcpProbe.exe",
                            r"\Device\CdRom0\payload\client\.\CleanWindowsMcpProbe.exe"):
                with self.subTest(foreign=foreign):
                    self.write_stock_audit(receipts, [wrapper, launcher, {**refusal, "image": foreign}, client, adapter])
                    with self.assertRaisesRegex(RuntimeError, "Missing unique successful start for PID 2192"):
                        boot.require_guest_completion(media, output, evidence, stock_first=True)
            self.write_stock_audit(receipts, [wrapper, launcher, {**refusal, "creatorSid": "S-1-5-18"}, client, adapter])
            with self.assertRaisesRegex(RuntimeError, "Missing unique successful start for PID 2192"):
                boot.require_guest_completion(media, output, evidence, stock_first=True)
            self.write_stock_audit(receipts, [wrapper, launcher, refusal, client, adapter])
            for field, value in (("drive", "E:"), ("driveType", 2), ("volume", "NCD051OUT"), ("device", r"\Device\CdRom1")):
                with self.subTest(binding=field):
                    wrong = {**binding, field: value}
                    for (name, original) in (("process-audit.json", audit), ("user-completion.json", consumer)):
                        write_receipt(receipts, name, {**original, "inputDevice": wrong})
                    with self.assertRaises(RuntimeError):
                        boot.require_guest_completion(media, output, evidence, stock_first=True)

    def test_stock_first_observes_failure_with_a_same_image_descendant(self):
        with tempfile.TemporaryDirectory(prefix="ncd051-test-", dir=Path.cwd()) as root:
            output = Path(root)
            media, evidence, receipts, direct, starts, ordinary, _, _ = self.stock_first_receipts(output)
            adapter = starts[-1]
            helper = {**adapter, "recordId": 594, "pid": 6384, "parentPid": adapter["pid"],
                      "parentImage": adapter["image"], "createdUtc": "2026-12-10T00:00:11.0000000Z",
                      "creatorSid": "S-1-5-18", "targetSid": adapter["creatorSid"]}
            wer = {**helper, "recordId": 596, "pid": 2872, "image": r"C:\Windows\System32\WerFault.exe"}
            self.write_stock_audit(receipts, [wer, helper, *reversed(starts)])
            observed = boot.require_guest_completion(media, output, evidence, stock_first=True)
            self.assertEqual(observed["outcome"], "launch-configuration-eof")
            self.assertTrue(observed["retired"])
            self.assertEqual(observed["retirementScope"], "root-and-owned-job")
            self.assertEqual(observed["adapterExitCode"], direct["adapterExitCode"])
            self.assertEqual(observed["auxiliaryStockStarts"], [
                {"recordId": 594, "pid": 6384, "exitStatus": "unobserved"},
            ])
            with self.assertRaisesRegex(RuntimeError, "did not complete the admitted journey"):
                boot.require_guest_completion(media, output, evidence)
            reuse = {**wer, "recordId": 593, "pid": adapter["pid"]}
            for extra in (
                [{**helper, "image": r"C:\foreign\netcoredbg.exe"}],
                [{**helper, "parentPid": 999}],
                [{**helper, "parentPid": adapter["parentPid"], "parentImage": adapter["parentImage"]}],
                [{**helper, "targetSid": "S-1-5-18"}],
                [{**helper, "integritySid": "S-1-16-12288"}],
                [reuse, helper],
                [{**helper, "image": r"C:\foreign\ProviderAttachFixture.exe"}],
                [{**helper, "image": r"C:\foreign\FlaUIBridge.exe"}],
                [{**helper, "image": r"C:\tools\python.exe"}],
                *([event] for event in ordinary),
            ):
                with self.subTest(extra=extra):
                    self.write_stock_audit(receipts, [*starts, *extra])
                    with self.assertRaises(RuntimeError):
                        boot.require_guest_completion(media, output, evidence, stock_first=True)

    def test_stock_first_refuses_a_reported_reply_absent_from_the_raw_pipe(self):
        with tempfile.TemporaryDirectory(prefix="ncd051-test-", dir=Path.cwd()) as root:
            output = Path(root)
            media, evidence, receipts, direct, _, _, _, replies = self.stock_first_receipts(output)
            result = {**direct, "outcome": "inconclusive", "failure": "InvalidDataException: Direct stock refused configurationDone.",
                      "replies": {**direct["replies"], "configurationDone": False}}
            write_receipt(receipts, "client/direct-comparison.json", result)
            with self.assertRaises(RuntimeError):
                boot.require_guest_completion(media, output, evidence, stock_first=True)
            self.write_stock_wire(receipts, "from", [*replies, dict(type="response", request_seq=3,
                                                                  command="configurationDone", success=False)])
            observed = boot.require_guest_completion(media, output, evidence, stock_first=True)
            self.assertIs(observed["replies"]["configurationDone"], False)

    def test_stock_first_distinguishes_short_frames_and_timeout_from_replies(self):
        with tempfile.TemporaryDirectory(prefix="ncd051-test-", dir=Path.cwd()) as root:
            output = Path(root)
            media, evidence, receipts, direct, _, _, requests, replies = self.stock_first_receipts(output)
            for kind, tail in (
                ("header", b"Content-Len"),
                ("payload", b'Content-Length: 120\r\n\r\n{"type":"response","request_seq":3'),
            ):
                with self.subTest(kind=kind):
                    self.write_stock_wire(receipts, "from", replies, tail)
                    observed = boot.require_guest_completion(media, output, evidence, stock_first=True)
                    self.assertEqual(observed["outcome"], "launch-configuration-eof")
                    self.assertEqual(observed["dapCapture"]["inboundTail"], kind)
                    self.assertIsNone(observed["replies"]["configurationDone"])
            timeout = {**direct, "configurationWritten": False, "outcome": "inconclusive", "timedOut": True,
                       "failure": "TaskCanceledException: A task was canceled.", "forced": True,
                       "stdoutEofBeforeCleanup": False, "adapterExitedBeforeCleanup": False}
            write_receipt(receipts, "client/direct-comparison.json", timeout)
            self.write_stock_wire(receipts, "to", requests[:2], b"Content-Length: 56\r\n\r\n")
            observed = boot.require_guest_completion(media, output, evidence, stock_first=True)
            self.assertEqual(observed["outcome"], "inconclusive")
            self.assertTrue(observed["timedOut"] and observed["forced"])
            self.assertTrue(observed["retired"])
            self.assertEqual(observed["dapCapture"], {"outboundTail": "payload", "inboundTail": "payload"})
            self.assertIsNone(observed["replies"]["configurationDone"])

    def test_stock_first_reconciles_reversed_replies_and_rejects_replay_or_forged_progress(self):
        with tempfile.TemporaryDirectory(prefix="ncd051-test-", dir=Path.cwd()) as root:
            output = Path(root)
            media, evidence, receipts, direct, _, _, requests, replies = self.stock_first_receipts(output)
            launch = dict(type="response", request_seq=2, command="launch", success=True)
            configured = dict(type="response", request_seq=3, command="configurationDone", success=True)
            result = {**direct, "phase": "receiver-ready", "outcome": "inconclusive", "timedOut": True,
                      "failure": "TaskCanceledException: A task was canceled.", "stdoutEofBeforeCleanup": False,
                      "adapterExitedBeforeCleanup": False,
                      "replies": {**direct["replies"], "launch": True, "configurationDone": True}}
            write_receipt(receipts, "client/direct-comparison.json", result)
            self.write_stock_wire(receipts, "from", [*replies, configured, launch])
            observed = boot.require_guest_completion(media, output, evidence, stock_first=True)
            self.assertEqual(observed["phase"], "receiver-ready")
            self.assertEqual(observed["replies"], result["replies"])
            for inbound in (
                [*replies, configured, configured, launch],
                [*replies, {**configured, "command": "launch"}, launch],
                [*replies, {**configured, "request_seq": 4}, launch],
                [*replies, configured],
            ):
                with self.subTest(inbound=inbound), self.assertRaises(RuntimeError):
                    self.write_stock_wire(receipts, "from", inbound)
                    boot.require_guest_completion(media, output, evidence, stock_first=True)
            self.write_stock_wire(receipts, "from", [*replies, configured, launch])
            self.write_stock_wire(receipts, "to", [*requests, requests[1]])
            with self.assertRaises(RuntimeError):
                boot.require_guest_completion(media, output, evidence, stock_first=True)
            self.write_stock_wire(receipts, "to", requests)
            for mutation in ({"configurationWritten": False}, {"timedOut": False},
                             {"phase": "launch-configuration", "outcome": "launch-configuration-eof",
                              "timedOut": False, "failure": "EndOfStreamException: Direct stock stdout ended"}):
                with self.subTest(mutation=mutation), self.assertRaises(RuntimeError):
                    write_receipt(receipts, "client/direct-comparison.json", {**result, **mutation})
                    boot.require_guest_completion(media, output, evidence, stock_first=True)

    def test_stock_first_binds_post_configuration_target_exit_to_wire_and_audit(self):
        with tempfile.TemporaryDirectory(prefix="ncd051-test-", dir=Path.cwd()) as root:
            output = Path(root)
            media, evidence, receipts, direct, starts, _, _, replies = self.stock_first_receipts(output)
            adapter = starts[-1]
            fixture = {**adapter, "recordId": 588, "pid": 4528, "image": direct["fixture"],
                       "parentPid": adapter["pid"], "parentImage": adapter["image"],
                       "createdUtc": "2026-12-10T00:00:08.0000000Z"}
            self.write_stock_audit(receipts, [*starts, fixture])
            target_exit = {"pid": 4528, "exitCode": 2}
            result = {**direct, "phase": "receiver-ready", "outcome": "target-exited-before-ready",
                      "failure": "InvalidDataException: DAP reported a target exit.", "adapterExitCode": 0,
                      "adapterExitedBeforeCleanup": False, "stdoutEofBeforeCleanup": False,
                      "targetExit": target_exit, "replies": {**direct["replies"], "launch": True, "configurationDone": True}}
            write_receipt(receipts, "client/direct-comparison.json", result)
            process = dict(type="event", event="process", body=dict(name=direct["fixture"], systemProcessId=4528,
                           isLocalProcess=True, startMethod="launch"))
            launch = dict(type="response", request_seq=2, command="launch", success=True)
            configured = dict(type="response", request_seq=3, command="configurationDone", success=True)
            exited = dict(type="event", event="exited", body=dict(exitCode=2))
            self.write_stock_wire(receipts, "from", [*replies, launch, process, configured, exited])
            observed = boot.require_guest_completion(media, output, evidence, stock_first=True)
            self.assertEqual(observed["outcome"], "target-exited-before-ready")
            self.assertEqual(observed["dapCapture"]["postConfigurationTargetExit"], target_exit)
            self.assertIsNone(observed["targetExitCode"])
            for frames in ([launch, process, exited, configured], [launch, configured, exited],
                           [launch, process, configured, {**exited, "body": {"exitCode": 3}}]):
                self.write_stock_wire(receipts, "from", [*replies, *frames])
                with self.assertRaises(RuntimeError):
                    boot.require_guest_completion(media, output, evidence, stock_first=True)
            self.write_stock_wire(receipts, "from", [*replies, launch, process, configured, exited])
            self.write_stock_audit(receipts, [*starts, {**fixture, "pid": 4529}])
            with self.assertRaises(RuntimeError):
                boot.require_guest_completion(media, output, evidence, stock_first=True)

    def test_stock_first_does_not_require_disconnect_from_an_adapter_that_already_exited(self):
        with tempfile.TemporaryDirectory(prefix="ncd051-test-", dir=Path.cwd()) as root:
            output = Path(root)
            media, evidence, receipts, direct, starts, _, _, replies = self.stock_first_receipts(output)
            fixture = dict(pid=18, sessionId=1, imagePath=direct["fixture"], startTicks="639324576080000000")
            adapter = starts[-1]
            self.write_stock_audit(receipts, [*starts, {**adapter, "recordId": 588, "pid": fixture["pid"],
                "image": fixture["imagePath"], "parentPid": adapter["pid"], "parentImage": adapter["image"],
                "createdUtc": "2026-12-10T00:00:08.0000000Z"}])
            self.write_stock_wire(receipts, "from", [*replies,
                dict(type="response", request_seq=2, command="launch", success=True),
                dict(type="response", request_seq=3, command="configurationDone", success=True)])
            done = {**direct, "outcome": "receiver-ready", "phase": "done", "failure": None, "target": fixture,
                    "receiverReady": True, "receiverExited": True, "targetExitCode": 0,
                    "replies": {**direct["replies"], "launch": True, "configurationDone": True}}
            write_receipt(receipts, "client/direct-comparison.json", done)
            observed = boot.require_guest_completion(media, output, evidence, stock_first=True)
            self.assertEqual(observed["phase"], "done")
            self.assertEqual(observed["targetExitCode"], 0)
            self.assertIsNone(observed["replies"]["disconnect"])
            write_receipt(receipts, "client/direct-comparison.json", {**done, "adapterExitedBeforeCleanup": False})
            with self.assertRaises(RuntimeError):
                boot.require_guest_completion(media, output, evidence, stock_first=True)

    def test_stock_first_rejects_unproved_terminal_results(self):
        with tempfile.TemporaryDirectory(prefix="ncd051-test-", dir=Path.cwd()) as root:
            output = Path(root)
            media, evidence, receipts, direct, _, _, _, _ = self.stock_first_receipts(output)
            for mutation in ({"retired": False}, {"cleanupFailure": "IOError"}, {"phase": "receiver-identity"}):
                write_receipt(receipts, "client/direct-comparison.json", {**direct, **mutation})
                with self.assertRaisesRegex(RuntimeError, "terminal"):
                    boot.require_guest_completion(media, output, evidence, stock_first=True)

    def test_late_journey_failure_preserves_desktop_observation(self):
        with tempfile.TemporaryDirectory(prefix="ncd051-test-", dir=Path.cwd()) as root:
            output = Path(root)
            media, evidence, receipts, _, _ = completed_receipts(output)
            evidence["guest_completion"].update(status="incomplete", phase="interactive-task")
            (receipts / "client/terminal.json").unlink()
            with self.assertRaises(RuntimeError):
                boot.require_guest_completion(media, output, evidence)
            self.assertEqual(evidence["desktop_experience"], "observed-in-standard-user-console-session")
    def test_registered_package_must_bind_the_actual_guest_executables(self):
        identity = dict(GITHUB_SHA='e' * 40, GITHUB_RUN_ID='400', GITHUB_RUN_ATTEMPT='1')
        record = dict(card='NCD-047', platform='windows-x64', packageSha256='a' * 64, hostSha256='b' * 64,
                      observer=dict(card='NCD-047', platform='windows-x64', sourceSha='e' * 40, runId=400, attempt=1),
                      packageMembers={'bridge/FlaUIBridge.exe': 'c' * 64, 'NetCoreDbg.Mcp.Stateless.dll': 'd' * 64})
        files = {'candidate.zip': {'sha256': 'a' * 64}}
        actual = dict(host='b' * 64, bridge='c' * 64, server='d' * 64)
        boot.require_registered_package(record, identity, files, actual)
        qualification = {**identity, 'BOOT_MODE': 'qualification'}
        current = {**record, 'sourceSha': 'e' * 40, 'runId': 400, 'attempt': 1}
        boot.require_registered_package(current, qualification, files, actual)
        for changed in ({'runId': 399}, {'attempt': 2}, {'sourceSha': 'a' * 40}):
            with self.subTest(changed=changed), self.assertRaisesRegex(RuntimeError, 'prior registered package'):
                boot.require_registered_package({**current, **changed}, qualification, files, actual)
        for member in actual:
            with self.subTest(member=member), self.assertRaisesRegex(RuntimeError, 'registered Windows package'):
                boot.require_registered_package(record, identity, files, {**actual, member: '0' * 64})
        for changed in ({**record, 'packageSha256': '0' * 64},
                        {**record, 'observer': {**record['observer'], 'runId': 399}}):
            with self.assertRaisesRegex(RuntimeError, 'registered Windows package'):
                boot.require_registered_package(changed, identity, files, actual)

    def test_wrong_attempt_or_job_cannot_enter_kvm_route(self):
        env = {
            "GITHUB_ACTIONS": "true",
            "GITHUB_REPOSITORY": "thebtf/netcoredbg-mcp",
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_JOB": "clean-windows-interactive",
            "GITHUB_RUN_ATTEMPT": "1",
            "BOOT_CARD": "NCD-051",
            "BOOT_SCOPE": "preflight",
            "BOOT_MODE": "preflight",
            "BOOT_PLATFORM": "windows-x64",
            "RUNNER_OS": "Linux",
            "RUNNER_ARCH": "X64",
            "RUNNER_ENVIRONMENT": "github-hosted",
            "ImageOS": "ubuntu24",
            "GITHUB_RUN_ID": "1",
            "GITHUB_SHA": "a" * 40,
            "GITHUB_REF": "refs/heads/task/NCD-051",
            "GITHUB_WORKFLOW_REF": "thebtf/netcoredbg-mcp/.github/workflows/native-replacement.yml@refs/heads/task/NCD-051",
        }
        boot.host_admission(env, "Linux", "x86_64", True)
        stock_first = {**env, "BOOT_SCOPE": "stock-first", "BOOT_MODE": "diagnostic"}
        boot.host_admission(stock_first, "Linux", "x86_64", True)
        loose = {**stock_first, "BOOT_SCOPE": "stock-first-loose"}
        self.assertEqual(boot.host_admission(loose, "Linux", "x86_64", True)["BOOT_SCOPE"], "stock-first-loose")
        paired = {**stock_first, "BOOT_SCOPE": boot.GUEST_PAIRED_SCOPE}
        self.assertEqual(boot.host_admission(paired, "Linux", "x86_64", True)["BOOT_SCOPE"], boot.GUEST_PAIRED_SCOPE)
        qualification = {**paired, "BOOT_MODE": "qualification"}
        self.assertEqual(boot.host_admission(qualification, "Linux", "x86_64", True)["BOOT_MODE"], "qualification")
        registered = {**stock_first, "BOOT_CARD": "NCD-047", "BOOT_SCOPE": "candidate-windows"}
        self.assertEqual(boot.host_admission(registered, "Linux", "x86_64", True)["BOOT_CARD"], "NCD-047")
        candidate = {**registered, "BOOT_MODE": "qualification"}
        self.assertEqual(boot.host_admission(candidate, "Linux", "x86_64", True)["BOOT_MODE"], "qualification")
        for wrong in ({**registered, "BOOT_CARD": "NCD-051"}, {**candidate, "BOOT_MODE": "preflight"},
                      {**registered, "GITHUB_JOB": "candidate-install"}, {**paired, "BOOT_CARD": "NCD-047"},
                      {**paired, "BOOT_MODE": "preflight"},
                      {**qualification, "GITHUB_RUN_ATTEMPT": "2"},
                      {**qualification, "BOOT_SCOPE": "stock-first"},
                      {**stock_first, "BOOT_MODE": "preflight"},
                      {**stock_first, "GITHUB_RUN_ATTEMPT": "2"},
                      {**loose, "BOOT_MODE": "qualification"},
                      {**loose, "BOOT_MODE": "preflight"},
                      {**loose, "BOOT_PLATFORM": "linux-x64"}):
            with self.assertRaises(SystemExit):
                boot.host_admission(wrong, "Linux", "x86_64", True)
        with self.assertRaises(SystemExit):
            boot.host_admission(
                {**stock_first, "GITHUB_JOB": "clean-windows-boot"}, "Linux", "x86_64", False,
            )
        for key, value in (
            ("GITHUB_RUN_ATTEMPT", "2"),
            ("GITHUB_JOB", "clean-windows-boot"),
            ("BOOT_MODE", "diagnostic"),
            ("RUNNER_ENVIRONMENT", "self-hosted"),
            ("GITHUB_WORKFLOW_REF", env["GITHUB_WORKFLOW_REF"].replace("NCD-051", "unrelated")),
        ):
            with self.subTest(key=key), self.assertRaises(SystemExit):
                boot.host_admission({**env, key: value}, "Linux", "x86_64", True)
        with self.assertRaises(SystemExit):
            boot.host_admission(env, "Windows", "AMD64", True)
        boot.host_admission(
            {**env, "GITHUB_JOB": "clean-windows-boot", "BOOT_MODE": "diagnostic"},
            "Linux", "x86_64", False,
        )

    def test_answer_uses_a_standard_account_and_leaves_license_policy_in_place(self):
        answer = ET.fromstring(boot.render_answer(ACCOUNT, "UserPass1!", "AdminPass1!"))
        oobe = answer.find("./u:settings[@pass='oobeSystem']", NS)
        assert oobe is not None
        self.assertEqual(oobe.findtext(".//u:LocalAccount/u:Name", namespaces=NS), ACCOUNT)
        self.assertEqual(oobe.findtext(".//u:LocalAccount/u:Group", namespaces=NS), "Users")
        self.assertEqual(oobe.findtext(".//u:AutoLogon/u:Username", namespaces=NS), ACCOUNT)
        self.assertEqual(oobe.findtext(".//u:AutoLogon/u:Password/u:Value", namespaces=NS), "UserPass1!")
        self.assertEqual(oobe.findtext(".//u:AdministratorPassword/u:Value", namespaces=NS), "AdminPass1!")
        for name in ("SkipMachineOOBE", "SkipUserOOBE", "FirstLogonCommands", "AcceptEula"):
            self.assertIsNone(answer.find(f".//u:{name}", NS))
        documented = {
            "HideEULAPage": "true",
            "HideOEMRegistrationScreen": "true",
            "HideOnlineAccountScreens": "true",
            "HideWirelessSetupInOOBE": "true",
            "HideLocalAccountScreen": "true",
            "ProtectYourPC": "1",
        }
        for name, expected in documented.items():
            self.assertEqual(oobe.findtext(f".//u:OOBE/u:{name}", namespaces=NS), expected, name)
        for pass_name in ("specialize", "oobeSystem"):
            self.assertIsNotNone(answer.find(f"./u:settings[@pass='{pass_name}']", NS))
            self.assertIsNone(
                answer.find("./u:settings[@pass='windowsPE']", NS),
                "WinPE passes would search answers from Windows PE instead of the installed system",
            )
        command = answer.findtext("./u:settings[@pass='specialize']//u:Path", namespaces=NS) or ""
        self.assertLessEqual(len(command), 259)
        self.assertIn(
            f"\\guest\\Register-GuestObserver.ps1') '{ACCOUNT}'", command
        )
        self.assertNotIn("-ExecutionPolicy", command)

    def test_answer_contains_no_unsubstituted_placeholders(self):
        rendered = boot.render_answer(ACCOUNT, "UserPass1!", "AdminPass1!")
        for token in ("@ACCOUNT@", "@USER_PASSWORD@", "@ADMIN_PASSWORD@"):
            self.assertNotIn(token, rendered)
        self.assertIn(f"<Name>{ACCOUNT}</Name>", rendered)

    def test_media_preparation_keeps_setup_credentials_out_of_diagnostics(self):
        with tempfile.TemporaryDirectory(prefix="ncd051-test-", dir=Path.cwd()) as root:
            scratch = Path(root)
            source = prepared_payload(scratch / "source")
            output = scratch / "evidence"
            output.mkdir()
            evidence = {}

            def command(_log, argv, _timeout):
                if argv[0] == "xorriso":
                    tree = Path(argv[-1])
                    self.assertEqual(argv[argv.index("-V") + 1], "NCD051IN")
                    self.assertFalse(
                        (tree / "Autounattend.xml").exists(),
                        "The answer must not ride on the read-only optical media",
                    )
                    for name in boot.GUEST_SCRIPTS:
                        self.assertTrue((tree / "guest" / name).is_file())
                    for name in boot.PAYLOAD_FILES:
                        self.assertEqual((tree / "payload" / name).read_bytes(), (source / name).read_bytes())
                    Path(argv[argv.index("-o") + 1]).write_bytes(b"recording ISO command fixture")
                elif argv[0] == "mkfs.fat":
                    self.assertEqual(argv[argv.index("-n") + 1], "NCD051OUT")
                else:
                    self.assertEqual(argv[-1], "::/evidence")

            with (
                patch.object(boot, "command", side_effect=command) as builder,
                patch.object(boot, "CANDIDATE_SHA256", (source / "candidate.sha256").read_text(encoding="utf-8").strip()),
                patch.object(boot, "ORIGINAL_APPHOST_SHA256", hashlib.sha256(b"fixture apphost").hexdigest()),
                patch.object(boot.secrets, "token_hex", side_effect=["0123456789", "ab" * 24, "cd" * 24]),
            ):
                media = boot.prepare_guest_media(source, scratch, output, evidence)
            serialized = json.dumps(evidence)
            self.assertNotIn("ab" * 24, serialized)
            self.assertNotIn("cd" * 24, serialized)
            self.assertNotIn("UserPass", serialized)
            self.assertNotIn("<Value>", serialized)
            self.assertEqual(media.account, ACCOUNT)
            self.assertEqual(builder.call_count, 3)
            self.assertFalse((scratch / "input").exists())
            self.assertEqual(media.results_disk.stat().st_size, boot.RESULT_BYTES)
            self.assertEqual(
                media.answer,
                boot.render_answer(ACCOUNT, "N1!" + "ab" * 24, "N1!" + "cd" * 24).encode("utf-8"),
            )
            self.assertEqual(evidence["media"]["answer_bytes"], len(media.answer))
            self.assertEqual(
                evidence["media"]["answer_sha256"], hashlib.sha256(media.answer).hexdigest()
            )
            self.assertEqual(evidence["media"]["answer_location"], boot.overlay_answer.LOCATION)

    def test_stock_first_marker_is_on_read_only_guest_input_media(self):
        with tempfile.TemporaryDirectory(prefix="ncd051-test-", dir=Path.cwd()) as root:
            scratch = Path(root)
            source = prepared_payload(scratch / "source")

            def capture_iso(_log, argv, _timeout):
                if argv[0] == "xorriso":
                    self.assertTrue((Path(argv[-1]) / "guest/stock-first").is_file())
                    Path(argv[argv.index("-o") + 1]).write_bytes(b"recording ISO command fixture")

            candidate = boot.file_sha256(source / "candidate.zip")
            apphost = hashlib.sha256(b"fixture apphost").hexdigest()
            with (
                patch.object(boot, "command", side_effect=capture_iso),
                patch.object(boot, "CANDIDATE_SHA256", candidate),
                patch.object(boot, "ORIGINAL_APPHOST_SHA256", apphost),
            ):
                boot.prepare_guest_media(source, scratch, scratch, {}, scope="stock-first")

    def test_mismatched_trusted_sidecar_stops_before_media_creation(self):
        with tempfile.TemporaryDirectory(prefix="ncd051-test-", dir=Path.cwd()) as root:
            scratch = Path(root)
            source = prepared_payload(scratch / "source")
            (source / "candidate.zip").write_bytes(b"substituted package")
            with patch.object(boot, "command") as command:
                with self.assertRaisesRegex(ValueError, "does not match the trusted host"):
                    boot.prepare_guest_media(source, scratch, scratch, {})
                command.assert_not_called()

    def test_export_requires_observed_process_exit(self):
        media = boot.GuestMedia(Path("input.iso"), Path("result.img"), ACCOUNT)
        with patch.object(boot, "command") as command:
            with self.assertRaisesRegex(RuntimeError, "without an observed QEMU exit"):
                boot.export_guest_results(media, Path("evidence"), {"cleanup": {}})
            command.assert_not_called()

    def test_host_shutdown_does_not_admit_a_guest(self):
        transport = Mock()
        transport.failure_event = {"event": "SHUTDOWN", "data": {"guest": False, "reason": "host-qmp-quit"}}
        transport.execute.return_value = {"running": False, "status": "shutdown"}
        process = Mock()
        with self.assertRaisesRegex(RuntimeError, "without an orderly Windows shutdown"):
            boot.wait_for_guest_shutdown(transport, process, Path("evidence"), {})
        process.wait.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows PowerShell headless check")
    def test_native_metadata_distinguishes_the_store_redirector_from_an_executable(self):
        family = "Microsoft.DesktopAppInstaller_8wekyb3d8bbwe"
        app_id = family + "!PythonRedirector"
        target = (r"C:\Program Files\WindowsApps\Microsoft.DesktopAppInstaller_1.30.320.0_x64__8wekyb3d8bbwe"
                  r"\AppInstallerPythonRedirector.exe")

        def payload(*, fields=(family, app_id, target, "0"), tag=0x8000001B, version=3, terminated=True):
            strings = ("\0".join(fields) + ("\0" if terminated else "")).encode("utf-16-le")
            buffer = struct.pack("<IHHI", tag, len(strings) + 4, 0, version) + strings
            return base64.b64encode(buffer).decode("ascii")

        cases = (
            (payload(), ""),
            (payload(fields=(family, app_id, r"C:\tools\python.exe", "0")), "redirector-mismatch"),
            (payload(fields=(family, app_id, target, "1")), "redirector-mismatch"),
            (payload(tag=0xA000000C), "unsupported-reparse"),
            (payload(version=4), "unsupported-reparse"),
            (payload(terminated=False), "malformed-reparse"),
        )
        checks = "\n".join(
            f"$bytes = [Convert]::FromBase64String('{encoded}'); "
            f"if ([string][GuestAppExecLink]::Validate($bytes, $bytes.Length, $family, $id, $target) -cne '{expected}') "
            f"{{ throw 'AppExecLink fixture {index} misclassified' }}"
            for index, (encoded, expected) in enumerate(cases)
        )
        system = Path(os.environ["SystemRoot"]) / "System32"
        powershell = system / "WindowsPowerShell/v1.0/powershell.exe"
        with tempfile.TemporaryDirectory(prefix="ncd051-test-", dir=Path.cwd()) as root:
            plain = Path(root) / "python.exe"
            shutil.copyfile(system / "where.exe", plain)
            quoted_plain = str(plain).replace("'", "''")
            command = (
                "$ErrorActionPreference='Stop'; . .\\GuestEvidence.ps1; Import-DesktopObservation\n"
                f"$family = '{family}'; $id = '{app_id}'; $target = '{target}'\n{checks}\n"
                f"$reason = [GuestAppExecLink]::Inspect('{quoted_plain}', $family, $id, $target)\n"
                "if ($reason -cne 'reparse-win32-4390') { throw 'A regular executable was not rejected by Win32' }"
            )
            subprocess.run([str(powershell), "-NoProfile", "-NonInteractive", "-Command", command],
                           cwd=boot.GUEST_FILES, check=True, timeout=15)

    @unittest.skipUnless(os.name == "nt", "Windows PowerShell headless check")
    def test_launch_discriminator_binds_retirement_and_faults(self):
        system32 = Path(os.environ["SystemRoot"]) / "System32"
        powershell = system32 / "WindowsPowerShell/v1.0/powershell.exe"
        script = boot.GUEST_FILES / "Test-LaunchCorrelation.ps1"
        result = subprocess.run(
            [str(powershell), "-NoProfile", "-NonInteractive", "-File", str(script)],
            cwd=boot.GUEST_FILES,
            creationflags=subprocess.CREATE_NO_WINDOW,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        observed = json.loads(result.stdout)
        self.assertEqual(observed["retired"]["status"], "retired")
        self.assertEqual([p["pid"] for p in observed["retired"]["processes"]], [90, 92, 94, 96, 97])
        self.assertEqual(observed["afterInvoke"], "unobserved")
        for name in ("missingWerExit", "wrongImage", "reused"):
            self.assertEqual(observed[name], "pending", name)
        self.assertEqual(observed["fault"]["pid"], 92)
        self.assertEqual(observed["fault"]["moduleName"], "dbgshim.dll")
        self.assertEqual(observed["fault"]["exceptionCode"], "c0000005")
        self.assertEqual(observed["boundWer"]["pid"], 92)
        for name in ("late", "reusedFault", "unboundWer", "runtime"):
            self.assertIs(observed[name], True, name)

    @unittest.skipUnless(os.name == "nt", "Windows PowerShell headless check")
    def test_guest_launch_selects_the_product_session_without_changing_the_other_modes(self):
        mode = r"""
$ErrorActionPreference='Stop'
$script = [Management.Automation.Language.Parser]::ParseFile((Resolve-Path 'Invoke-GuestProbe.ps1'),[ref]$null,[ref]$null)
$fn = $script.Find({param($item) $item -is [Management.Automation.Language.FunctionDefinitionAst] -and
    $item.Name -eq 'Get-ProbeArguments'}, $false)
. ([scriptblock]::Create($fn.Extent.Text))
foreach ($variant in 0..7) {
    try { Get-ProbeArguments 'E:payload' 'C:work area' 'C:out' ([bool]($variant -band 1)) ([bool]($variant -band 2)) ([bool]($variant -band 4)) }
    catch { if ($_.Exception.Message -notmatch 'Conflicting') { throw }; 'refused' }
}
"""
        result = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', mode],
                                cwd=boot.GUEST_FILES, capture_output=True, text=True, timeout=10,
                                creationflags=subprocess.CREATE_NO_WINDOW, check=True)
        base = r'"E:payload" "C:work area" "C:out"'
        self.assertEqual(result.stdout.splitlines(), [base, base + ' --stock-first', base + ' --guest-ordinary',
                                                     'refused', 'refused', 'refused', base + ' --guest-product', 'refused'])

    @unittest.skipUnless(os.name == "nt", "Windows PowerShell headless check")
    def test_windows_powershell_parses_the_guest_files_and_observes_a_native_launch_failure(self):
        powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        command = [str(powershell), "-NoProfile", "-NonInteractive"]
        answer = ET.fromstring(boot.render_answer(ACCOUNT, "UserPass1!", "AdminPass1!"))
        run = answer.findtext(".//u:Path", namespaces=NS) or ""
        inline = run.split(' -C "', 1)[1][:-1]
        parse_script = (
            "$ErrorActionPreference='Stop'; $errors=$null; "
            "Get-ChildItem -File -Filter *.ps1 | ForEach-Object { "
            "[void][System.Management.Automation.Language.Parser]::ParseFile($_.FullName,[ref]$null,[ref]$errors); "
            "if ($errors) {throw ($errors | Out-String)} }; "
            "[void][System.Management.Automation.Language.Parser]::ParseInput(@'\n"
            f"{inline}\n'@\n,[ref]$null,[ref]$errors); if ($errors) {{throw ($errors | Out-String)}}"
        )
        subprocess.run(
            [*command, "-Command", parse_script],
            cwd=boot.GUEST_FILES,
            creationflags=subprocess.CREATE_NO_WINDOW,
            check=True,
            timeout=15,
        )
        with tempfile.TemporaryDirectory(prefix="ncd051-test-", dir=Path.cwd()) as root:
            scratch = Path(root)
            evidence = scratch / "launcher.json"
            executable = scratch / "python.exe"
            nonzero = scratch / "nonzero.ps1"
            nonzero.write_text(
                "$bytes = [byte[]]::new(131073); $bytes[0] = 255; $bytes[-1] = 128; "
                "[Console]::OpenStandardOutput().Write($bytes, 0, $bytes.Length); $bytes[0] = 254; "
                "[Console]::OpenStandardError().Write($bytes, 0, $bytes.Length); exit 37\n",
                encoding="ascii",
            )
            (scratch / "blocked.ps1").write_text(
                "$deadline = [Diagnostics.Stopwatch]::StartNew(); "
                "while (-not (Test-Path -LiteralPath 'release')) { "
                "if ($deadline.ElapsedMilliseconds -ge 5000) { exit 1 }; Start-Sleep -Milliseconds 20 }; exit 19\n",
                encoding="ascii",
            )
            launch = r'''
$ErrorActionPreference = 'Stop'
. .\GuestEvidence.ps1
$exe = Join-Path $PSHOME 'powershell.exe'
$scratch = $env:NCD051_TEST_SCRATCH
$measure = Join-Path (Get-Location) 'Measure-MissingInterpreter.ps1'
$missing = Join-Path $scratch 'python.exe'
$receipt = Join-Path $scratch 'launcher.json'
$controlArgs = '-NoProfile -NonInteractive -File "{0}" "{1}" "{2}"' -f $measure, $missing, $receipt
$nonzeroArgs = '-NoProfile -NonInteractive -File "{0}"' -f (Join-Path $scratch 'nonzero.ps1')
$results = foreach ($case in @(@('control', $controlArgs), @('nonzero', $nonzeroArgs))) {
    $name, $arguments = $case
    Invoke-GuestProcess $exe $arguments $scratch (Join-Path $scratch $name) 15000
}
$blockedArgs = '-NoProfile -NonInteractive -File "{0}"' -f (Join-Path $scratch 'blocked.ps1')
$blocked = Invoke-GuestProcess $exe $blockedArgs $scratch (Join-Path $scratch 'blocked') 50
$child = [Diagnostics.Process]::GetProcessById($blocked.pid)
try {
    [void]$child.Handle
    [IO.File]::WriteAllText((Join-Path $scratch 'release'), '')
    if (-not $child.WaitForExit(6000)) { throw 'The timed-out child did not exit after release' }
    $blockedExit = $child.ExitCode
} finally {
    $child.Dispose()
}
[ordered]@{
    version = $PSVersionTable.PSVersion.ToString()
    parentSession = [Diagnostics.Process]::GetCurrentProcess().SessionId
    control = $results[0]
    nonzero = $results[1]
    blocked = $blocked
    blockedExit = $blockedExit
} | ConvertTo-Json -Compress
'''
            result = subprocess.run(
                [*command, "-Command", launch],
                cwd=boot.GUEST_FILES,
                env={**os.environ, "NCD051_TEST_SCRATCH": str(scratch)},
                creationflags=subprocess.CREATE_NO_WINDOW,
                capture_output=True,
                text=True,
                check=True,
                timeout=20,
            )
            observed = json.loads(result.stdout)
            observation = json.loads(evidence.read_text(encoding="utf-8"))
            self.assertEqual(observation["launcherPid"], observed["control"]["pid"])
            self.assertEqual(observation["sessionId"], observed["parentSession"])
            self.assertEqual(observation["executable"], str(executable))
            self.assertEqual(observation["nativeErrorCode"], 2)
            self.assertIs(observation["createdProcess"], False)
            self.assertEqual(
                (observed["control"]["exitCode"], observed["nonzero"]["exitCode"]), (0, 37), result.stdout
            )
            self.assertEqual((observed["control"]["status"], observed["nonzero"]["status"]), ("exited", "exited"))
            self.assertEqual(observed["blocked"]["status"], "timeout")
            self.assertIsNone(observed["blocked"]["exitCode"])
            self.assertEqual(observed["blockedExit"], 19)
            payload = bytes(131071) + b"\x80"
            self.assertEqual((scratch / "nonzero.stdout.log").read_bytes(), b"\xff" + payload)
            self.assertEqual((scratch / "nonzero.stderr.log").read_bytes(), b"\xfe" + payload)


if __name__ == "__main__":
    unittest.main()
