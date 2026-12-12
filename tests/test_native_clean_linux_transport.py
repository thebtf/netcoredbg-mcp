import io
import os
import tarfile
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from tests.native_assembled_candidate import installed_identity
from tests.native_clean_linux_transport import (
    CARD,
    GUEST_HOST,
    HOST_NAME,
    PACKAGE_FILE,
    SERVER_NAME,
    InterpreterAttemptError,
    admit_registered,
    digest,
    guest_admission,
    install,
    inventory_archive,
    kernel_exec_events,
    registered_receipt,
    require_kernel_controls,
    require_no_interpreters,
    verify_exec,
)

START = f'41 execve("{GUEST_HOST}", ["{GUEST_HOST}"], 0x10) = 0\n'
EXIT = '41 +++ exited with 0 +++\n'


class CleanLinuxTransportTests(TestCase):
    def test_wrong_original_upload_is_refused_before_installation(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            package = root / 'upload.zip'
            package.write_bytes(b'a different package')
            with self.assertRaisesRegex(ValueError, 'SHA-256 mismatch'):
                install(package, root)
            self.assertEqual(list(root.iterdir()), [package])

    def test_root_inventory_includes_an_interpreter_in_a_private_home(self):
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode='w') as tar:
            home = tarfile.TarInfo('home/app')
            home.type = tarfile.DIRTYPE
            home.mode = 0o700
            home.uid = 1654
            tar.addfile(home)
            interpreter = tarfile.TarInfo('home/app/python3.12')
            interpreter.mode = 0o700
            tar.addfile(interpreter)
            tar.addfile(tarfile.TarInfo('home/app/python-config.txt'))
        archive.seek(0)
        self.assertEqual(inventory_archive(archive)['pythonCandidates'], ['home/app/python3.12'])

    def test_native_exit_in_its_traced_process_is_accepted(self):
        verify_exec(START + EXIT, GUEST_HOST)

    def test_shell_or_descendant_zero_exit_does_not_replace_native_exit(self):
        trace = START + '42 +++ exited with 0 +++\n41 +++ killed by SIGTERM +++\n'
        with self.assertRaisesRegex(ValueError, 'exact installed executable'):
            verify_exec(trace, GUEST_HOST)

    def test_failed_interpreter_operation_is_still_detected(self):
        trace = (START + '42 execve("/usr/bin/python3", ["python3"], 0x11) = -1 ENOENT\n' + EXIT)
        with self.assertRaisesRegex(InterpreterAttemptError, 'ENOENT'):
            verify_exec(trace, GUEST_HOST)

    def test_descriptor_exec_does_not_hide_an_interpreter(self):
        trace = START + '42 execveat(3</opt/python3>, "", [], 0x11, AT_EMPTY_PATH) = 0\n' + EXIT
        with self.assertRaisesRegex(InterpreterAttemptError, '/opt/python3'):
            verify_exec(trace, GUEST_HOST)

    def test_unresolved_descriptor_cannot_pass_observation(self):
        trace = START + '42 execveat(3, "", [], 0x11, AT_EMPTY_PATH) = 0\n' + EXIT
        with self.assertRaisesRegex(ValueError, 'attribute an execveat descriptor'):
            verify_exec(trace, GUEST_HOST)


def elf_header(machine=62):
    header = bytearray(64)
    header[:4] = b'\x7fELF'
    header[4], header[5], header[6] = 2, 1, 1
    header[18:20] = machine.to_bytes(2, 'little')
    return bytes(header)


def registered_fixture(root, *, machine=62, replay=True):
    installed = root / 'installed'
    installed.mkdir()
    host = installed / HOST_NAME
    host.write_bytes(elf_header(machine))
    host.chmod(0o755)
    (installed / SERVER_NAME).write_bytes(b'server bytes')
    (installed / 'libcoreclr.so').write_bytes(b'runtime bytes')
    (installed / 'netcoredbg-mcp-linux-launch').write_bytes(b'launcher bytes')
    (installed / 'netcoredbg-adapter-stdout').write_bytes(b'helper')
    (installed / 'YamlDotNet.dll').write_bytes(b'yaml')
    package = root / PACKAGE_FILE
    package.write_bytes(b'registered package')
    paths = {entry.relative_to(installed).as_posix(): digest(entry)
             for entry in sorted(installed.rglob('*')) if entry.is_file()}
    producer = {'card': CARD, 'platform': 'linux-x64', 'sourceSha': 'a' * 40, 'runId': 111,
                'attempt': 2, 'packageArtifact': 'package-NCD-047-linux-x64-111-2',
                'packageFile': PACKAGE_FILE}
    observer = {**producer, 'runId': 112, 'attempt': 1} if replay else dict(producer)
    return {**producer, 'host': str(host), 'server': str(installed / SERVER_NAME),
            'package': str(package), 'rid': 'linux-x64', 'runtimeLibrary': 'libcoreclr.so',
            'hostSha256': paths[HOST_NAME], 'serverSha256': paths[SERVER_NAME],
            'packageSha256': digest(package), 'producerJobId': 512, 'packageArtifactId': 710,
            'packageArchiveSha256': 'f' * 64,
            'runtimeSha256': paths['libcoreclr.so'],
            **installed_identity('linux-x64', installed),
            'observer': observer, 'jobId': 987}


class RegisteredLinuxAdmissionTests(TestCase):
    """The registered path reuses the verified extraction and refuses a swapped package or guest."""

    def test_admission_reuses_the_prepared_extraction_root(self):
        with TemporaryDirectory() as folder:
            inputs = registered_fixture(Path(folder))
            self.assertEqual(admit_registered(inputs), Path(inputs['host']).parent)

    def test_admission_refuses_a_swapped_mounted_package(self):
        with TemporaryDirectory() as folder:
            inputs = registered_fixture(Path(folder))
            Path(inputs['package']).write_bytes(b'a different package')
            with self.assertRaisesRegex(ValueError, 'candidate package changed'):
                admit_registered(inputs)

    def test_admission_refuses_an_extra_file_in_the_installed_root(self):
        with TemporaryDirectory() as folder:
            inputs = registered_fixture(Path(folder))
            Path(inputs['host']).parent.joinpath('extra.so').write_bytes(b'unregistered payload')
            with self.assertRaisesRegex(ValueError, 'installed bytes'):
                admit_registered(inputs)

    def test_admission_refuses_an_arm64_apphost_on_x64(self):
        with TemporaryDirectory() as folder:
            inputs = registered_fixture(Path(folder), machine=183)
            with self.assertRaisesRegex(ValueError, 'not x86_64'):
                admit_registered(inputs)

    def test_admission_refuses_a_non_elf_apphost(self):
        with TemporaryDirectory() as folder:
            inputs = registered_fixture(Path(folder))
            host = Path(inputs['host'])
            host.write_bytes(b'#!/bin/sh\n')
            inputs.update(installed_identity('linux-x64', host.parent))
            with self.assertRaisesRegex(ValueError, 'not an ELF image'):
                admit_registered(inputs)

    @unittest.skipIf(os.name == 'nt', 'creating a symlink needs a privilege this test does not hold')
    def test_admission_refuses_a_link_in_the_installed_root(self):
        with TemporaryDirectory() as folder:
            inputs = registered_fixture(Path(folder))
            installed = Path(inputs['host']).parent
            (installed / 'alias.dll').symlink_to(installed / SERVER_NAME)
            with self.assertRaisesRegex(ValueError, 'unexpected installed link'):
                admit_registered(inputs)

    def test_guest_admission_refuses_an_emulated_or_foreign_machine(self):
        image = 'sha256:' + 'a' * 64
        admitted = guest_admission('linux-arm64', image, 'linux/arm64', 'aarch64')
        self.assertEqual(admitted, {'machine': 'aarch64', 'platform': 'linux/arm64', 'image': image})
        with self.assertRaisesRegex(ValueError, 'guest machine'):
            guest_admission('linux-arm64', image, 'linux/arm64', 'x86_64')
        with self.assertRaisesRegex(ValueError, 'not linux/arm64'):
            guest_admission('linux-arm64', image, 'linux/amd64', 'aarch64')

    def test_receipt_keeps_the_replay_and_producer_registrations_distinct(self):
        with TemporaryDirectory() as folder:
            inputs = registered_fixture(Path(folder))
            receipt = registered_receipt(inputs)
            self.assertTrue(receipt['replay'])
            self.assertFalse(receipt['qualification'])
            self.assertEqual(receipt['scope'], 'installed-transport')
            self.assertNotEqual(receipt['producer']['runId'], receipt['observer']['runId'])
            self.assertEqual(receipt['observerJobId'], inputs['jobId'])
            direct = Path(folder) / 'direct'
            direct.mkdir()
            same = registered_receipt(registered_fixture(direct, replay=False))
            self.assertFalse(same['replay'])
            self.assertEqual(same['producer'], same['observer'])

    def test_receipt_refuses_an_observer_from_another_platform(self):
        with TemporaryDirectory() as folder:
            inputs = registered_fixture(Path(folder))
            inputs['observer'] = {**inputs['observer'], 'platform': 'linux-arm64'}
            with self.assertRaisesRegex(ValueError, 'different platforms'):
                registered_receipt(inputs)


class KernelExecTraceTests(TestCase):
    def test_failed_interpreter_and_descriptor_control_are_observable(self):
        trace = (
            'READY\nenter\t10\t1\texecve\tp\t/usr/bin/python3\nreturn\t10\t1\t-2\n'
            'enter\t11\t2\texecveat\t3\t\nreturn\t11\t2\t0\n'
            '@entries: 2\n@returns: 2\n'
        )
        events = kernel_exec_events(trace)
        require_kernel_controls(events, '/usr/bin/python3')
        with self.assertRaisesRegex(InterpreterAttemptError, '/usr/bin/python3'):
            require_no_interpreters(events)

    def test_relative_path_and_failed_file_descriptor_are_distinct(self):
        trace = (
            'READY\nenter\t6\t12\texecveat\t-100\tbin/python3\nreturn\t6\t12\t-2\n'
            '@entries: 1\n@returns: 1\n'
        )
        events = kernel_exec_events(trace)
        self.assertEqual(events, [('execveat', 'p', 'bin/python3', -2)])
        with self.assertRaisesRegex(InterpreterAttemptError, 'bin/python3'):
            require_no_interpreters(events)

    def test_descriptor_exec_cannot_hide_a_failed_interpreter(self):
        trace = (
            'READY\nenter\t6\t12\texecveat\t9\t\nreturn\t6\t12\t-13\n'
            '@entries: 1\n@returns: 1\n'
        )
        with self.assertRaisesRegex(ValueError, 'descriptor'):
            require_no_interpreters(kernel_exec_events(trace))

    def test_any_descriptor_launch_in_product_phase_blocks_acceptance(self):
        for status in (0, -2, -13):
            with self.assertRaisesRegex(ValueError, 'descriptor'):
                require_no_interpreters([('execveat', 'f', '7', status)])

    def test_incomplete_or_unattributed_kernel_events_are_refused(self):
        for entry, result, totals in (
            ('3\t', '', '@entries: 1\n@returns: 1\n'),
            ('-1\t', 'return\t6\t12\t0\n', '@entries: 1\n@returns: 1\n'),
            ('-100\t' + 'x' * 127, 'return\t6\t12\t0\n', '@entries: 1\n@returns: 1\n'),
            ('3\t', 'return\t6\t12\t0\n', '@entries: 2\n@returns: 1\n'),
        ):
            with self.subTest(entry=entry[:12], result=result, totals=totals):
                trace = 'READY\nenter\t6\t12\texecveat\t' + entry + '\n' + result + totals
                with self.assertRaises(ValueError):
                    kernel_exec_events(trace)

    def test_control_selector_requires_a_missing_interpreter_and_real_fd_exec(self):
        trace = (
            'READY\nenter\t10\t1\texecve\tp\t/usr/bin/python3\nreturn\t10\t1\t-13\n'
            'enter\t11\t2\texecveat\t3\t\nreturn\t11\t2\t0\n'
            '@entries: 2\n@returns: 2\n'
        )
        with self.assertRaisesRegex(ValueError, 'ENOENT'):
            require_kernel_controls(kernel_exec_events(trace), '/usr/bin/python3')

