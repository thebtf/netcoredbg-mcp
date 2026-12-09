import io
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from tests.native_clean_linux_transport import (
    GUEST_HOST,
    InterpreterAttemptError,
    install,
    inventory_archive,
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
