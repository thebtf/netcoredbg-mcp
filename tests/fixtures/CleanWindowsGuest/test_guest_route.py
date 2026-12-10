import hashlib
import json
import os
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import Mock, patch

from tests import native_clean_windows_boot as boot


ACCOUNT = "ncd0510123456789"
NS = {"u": "urn:schemas-microsoft-com:unattend"}


def prepared_payload(path):
    for name in boot.PAYLOAD_FILES:
        member = path / name
        member.parent.mkdir(parents=True, exist_ok=True)
        member.write_bytes(name.encode())
    (path / "candidate.sha256").write_text(
        hashlib.sha256((path / "candidate.zip").read_bytes()).hexdigest() + "\n", encoding="utf-8"
    )
    return path


class GuestRouteTests(unittest.TestCase):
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
        for name in ("HideEULAPage", "SkipMachineOOBE", "SkipUserOOBE", "FirstLogonCommands", "AcceptEula"):
            self.assertIsNone(answer.find(f".//u:{name}", NS))
        command = answer.findtext("./u:settings[@pass='specialize']//u:Path", namespaces=NS) or ""
        self.assertLessEqual(len(command), 259)
        self.assertIn(
            f"\\guest\\Register-GuestObserver.ps1') '{ACCOUNT}'", command
        )
        self.assertNotIn("-ExecutionPolicy", command)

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
                    self.assertTrue((tree / "Autounattend.xml").is_file())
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
                patch.object(boot.secrets, "token_hex", side_effect=["0123456789", "ab" * 24, "cd" * 24]),
            ):
                media = boot.prepare_guest_media(source, scratch, output, evidence)
            serialized = json.dumps(evidence)
            self.assertNotIn("ab" * 24, serialized)
            self.assertNotIn("cd" * 24, serialized)
            self.assertEqual(media.account, ACCOUNT)
            self.assertEqual(builder.call_count, 3)
            self.assertFalse((scratch / "input").exists())
            self.assertEqual(media.results_disk.stat().st_size, boot.RESULT_BYTES)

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
        subprocess.run([*command, "-Command", parse_script], cwd=boot.GUEST_FILES, check=True, timeout=15)
        with tempfile.TemporaryDirectory(prefix="ncd051-test-", dir=Path.cwd()) as root:
            evidence = Path(root) / "launcher.json"
            executable = Path(root) / "python.exe"
            launcher = subprocess.Popen(
                [*command, "-File", str(boot.GUEST_FILES / "Measure-MissingInterpreter.ps1"), str(executable), str(evidence)],
            )
            with launcher:
                self.assertEqual(launcher.wait(timeout=15), 0)
                observation = json.loads(evidence.read_text(encoding="utf-8"))
                self.assertEqual(observation["launcherPid"], launcher.pid)
            self.assertEqual(Path(observation["executable"]), executable)
            self.assertEqual(observation["nativeErrorCode"], 2)
            self.assertIs(observation["createdProcess"], False)


if __name__ == "__main__":
    unittest.main()
