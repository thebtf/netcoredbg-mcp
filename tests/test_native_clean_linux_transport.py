import io
import json
import os
import tarfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from anyio import create_memory_object_stream, create_task_group
from mcp.shared.message import SessionMessage
from mcp.types import JSONRPCMessage

from tests import native_clean_linux_transport as linux
from tests.native_assembled_candidate import installed_identity
from tests.native_clean_linux_transport import (
    CARD,
    GUEST_HOST,
    GUEST_OWNER,
    GUEST_FIXTURE,
    GROUP_PROXY,
    LINUX_HELPER,
    STDOUT_HELPER,
    HOST_NAME,
    PACKAGE_FILE,
    SERVER_NAME,
    InterpreterAttemptError,
    admit_registered,
    collect_after,
    digest,
    guest_admission,
    guest_journeys,
    install,
    inventory_archive,
    ptrace_conflict,
    read_exec_trace,
    registered_receipt,
    require_debug_stage_mount,
    require_descriptor,
    require_failed_python,
    verify_debug_family,
    verify_exec,
)

START = f'41 execve("{GUEST_HOST}", ["{GUEST_HOST}"], 0x10) = 0\n'
EXIT = '41 +++ exited with 0 +++\n'


class CleanLinuxAttachEvidenceTests(TestCase):
    def test_stock_debugger_requires_executable_private_tmpfs_not_host_storage(self):
        mount = 'tmpfs /tmp tmpfs rw,nosuid,nodev,relatime,mode=1777 0 0'
        self.assertEqual(require_debug_stage_mount('overlay / overlay ro 0 0\n' + mount), mount)
        for invalid in (mount.replace('relatime', 'noexec'), mount.replace('rw', 'ro'),
                        mount.replace('nosuid,', ''), mount.replace('nodev,', ''),
                        mount.replace('tmpfs', 'ext4'), mount.replace('/tmp', '/tmp/other'), mount + '\n' + mount):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, 'passive debugger'):
                require_debug_stage_mount(invalid)

    def test_isolated_debug_disposition_does_not_schedule_file_effects(self):
        self.assertEqual(guest_journeys('debug-only', registered=True), ('debug',))
        self.assertEqual(guest_journeys('full', registered=True), ('transport', 'debug', 'files'))
        with self.assertRaisesRegex(ValueError, 'Unsupported clean Linux disposition'):
            guest_journeys('debug-only', registered=False)


class CleanLinuxDebugCatalogTests(IsolatedAsyncioTestCase):
    async def capture(self, output, names, cursor=None):
        @asynccontextmanager
        async def replay_stdio(*_args, **_kwargs):
            client_tx, server_rx = create_memory_object_stream(1)
            server_tx, client_rx = create_memory_object_stream(1)

            async def reply():
                async with server_rx, server_tx:
                    async for item in server_rx:
                        request = item.message.model_dump(by_alias=True, exclude_none=True)
                        method = request['method']
                        if method == 'initialize':
                            result = {'protocolVersion': request['params']['protocolVersion'],
                                      'capabilities': {'tools': {}},
                                      'serverInfo': {'name': 'netcoredbg-mcp-stateless', 'version': '1'}}
                        elif method == 'tools/list':
                            result = {'tools': [{'name': name, 'inputSchema': {'type': 'object'}} for name in names]}
                            if cursor is not None:
                                result['nextCursor'] = cursor
                        elif method == 'tools/call':
                            result = {'content': [{'type': 'text', 'text': '{"data":{"success":false}}'}]}
                        else:
                            continue
                        await server_tx.send(SessionMessage(JSONRPCMessage.model_validate({
                            'jsonrpc': '2.0', 'id': request['id'], 'result': result,
                        })))

            async with create_task_group() as tasks:
                tasks.start_soon(reply)
                async with client_rx, client_tx:
                    yield client_rx, client_tx

        with patch.object(linux, 'stdio_client', replay_stdio), patch.object(
                linux, 'owned_original', new=AsyncMock(return_value={'pid': 12})):
            with self.assertRaises(Exception) as failed:
                await linux.debug_session('guest', output, {'adapter': '/opt/stock/netcoredbg',
                                          'stock': {'adapterSha256': 'digest'}}, {}, {}, '/tmp/work', [])
        path = output / 'stdio.jsonl'
        messages = [json.loads(row) for row in path.read_text(encoding='utf-8').splitlines()]
        return linux.describe_failure(failed.exception), messages

    async def test_sdk_records_one_catalog_before_the_first_debug_call(self):
        names = ('start_debug', 'get_output_tail', 'stop_debug', 'attach_debug')
        with TemporaryDirectory() as folder:
            error, messages = await self.capture(Path(folder), names)
        self.assertIn('did not start a launch', error)
        self.assertEqual([row['message']['method'] for row in messages if row['direction'] == 'client'],
                         ['initialize', 'notifications/initialized', 'tools/list', 'tools/call'])
        self.assertEqual([tool['name'] for tool in messages[4]['message']['result']['tools']], list(names))

    async def test_incomplete_or_ambiguous_catalog_stops_before_debug_call(self):
        names = ('start_debug', 'get_output_tail', 'stop_debug', 'attach_debug')
        for listed, cursor in ((names[:-1], None), (names + ('start_debug',), None), (names, 'next-page')):
            with self.subTest(listed=listed, cursor=cursor), TemporaryDirectory() as folder:
                error, messages = await self.capture(Path(folder), listed, cursor)
                self.assertIn('debugger catalog', error)
                self.assertNotIn('tools/call', [row['message'].get('method') for row in messages])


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


class ProcessFamilyTraceTests(TestCase):
    SH = '10 execve("/bin/sh", ["/bin/sh"], 0x10) = 0\n'
    HOST = START + '41 clone(child_stack=NULL, flags=SIGCHLD <unfinished ...>\n'
    CHILD = '42 execve("/opt/stock/netcoredbg", [], 0x11) = 0\n'
    CLONE = '41 <... clone resumed>) = 42\n'
    CHILD_EXIT = '42 +++ exited with 0 +++\n'

    def test_interleaved_child_is_attributed_to_exact_candidate_family(self):
        trace = read_exec_trace(self.HOST + self.CHILD + self.CLONE + self.CHILD_EXIT + EXIT, GUEST_HOST,
                                family=True)
        self.assertEqual(trace.parents, {42: 41})

    def test_foreign_child_cannot_supply_an_adapter_exec(self):
        with self.assertRaisesRegex(ValueError, 'unattributed process'):
            read_exec_trace(START + self.CHILD + self.CHILD_EXIT + EXIT, GUEST_HOST, family=True)

    def test_attach_trace_keeps_procfs_denial_and_checks_exact_family_exit(self):
        def timestamp(row):
            pid, text = row.split(maxsplit=1)
            return f'{pid} 1797101240.959000 {text}\n'

        preflight = (
            '41 pidfd_open(170, 0) = 9<pid:170>\n'
            '41 openat(AT_FDCWD, "/proc", O_PATH|O_CLOEXEC) = 10</proc>\n'
            '41 openat(10</proc>, "170/root", O_PATH <unfinished ...>\n'
            '41 <... openat resumed>) = -1 EACCES (Permission denied)\n'
        )
        raw = ''.join(map(timestamp, (START + preflight + EXIT).splitlines()))
        observed = verify_exec(raw, GUEST_HOST, family=True, attach_boundary=True)
        self.assertEqual(observed.exits, {41: 0})
        self.assertEqual(observed.ptrace_denials, [])
        with self.assertRaisesRegex(ValueError, 'unattributed process'):
            foreign = raw.replace('41 1797101240.959000 openat(AT_FDCWD', '42 1797101240.959000 openat(AT_FDCWD')
            verify_exec(foreign, GUEST_HOST, family=True, attach_boundary=True)
        with self.assertRaisesRegex(ValueError, 'retirement'):
            verify_exec(raw.removesuffix(timestamp(EXIT.strip())), GUEST_HOST, family=True, attach_boundary=True)

    def test_attach_trace_signal_death_can_interrupt_metadata_but_not_exec(self):
        base = self.HOST + self.CLONE + self.CHILD
        killed = '42 +++ killed by SIGKILL +++\n'

        def observe(body):
            lines = (base + body + killed + EXIT).splitlines()
            raw = ''.join(f'{pid} 1797101240.959000 {text}\n'
                          for pid, text in (row.split(maxsplit=1) for row in lines))
            return verify_exec(raw, GUEST_HOST, family=True, attach_boundary=True)

        self.assertEqual(observe('42 read(0x9, 0x7ffc0000, 0x1000 <unfinished ...>\n').exits[42], 'SIGKILL')
        with self.assertRaisesRegex(ValueError, 'incomplete syscall'):
            observe('42 execve("/usr/bin/python3", [], 0x11 <unfinished ...>\n')

    def test_attach_trace_still_rejects_failed_python_exec(self):
        trace = (START + '41 read(0x9, 0x7ffc0000, 0x1000) = 0xff\n'
                 + '41 execve("/usr/bin/python3", [], 0x11) = -1 ENOENT\n' + EXIT)
        raw = ''.join(row.replace('41 ', '41 1797101240.959000 ', 1) + '\n' for row in trace.splitlines())
        with self.assertRaises(InterpreterAttemptError):
            verify_exec(raw, GUEST_HOST, family=True, attach_boundary=True)

    def test_unfinished_exec_is_refused_even_when_parent_reports_zero(self):
        raw = self.HOST + '42 execve("/usr/bin/python3", [], 0x11 <unfinished ...>\n'
        with self.assertRaisesRegex(ValueError, 'incomplete syscall'):
            read_exec_trace(raw + self.CLONE + self.CHILD_EXIT + EXIT, GUEST_HOST, family=True)

    def test_split_failed_interpreter_attempt_never_passes_product(self):
        raw = self.HOST + '42 execve("/usr/bin/python3", [], 0x11 <unfinished ...>\n'
        raw += self.CLONE + '42 <... execve resumed>) = -1 ENOENT (No such file or directory)\n'
        with self.assertRaisesRegex(InterpreterAttemptError, '/usr/bin/python3'):
            verify_exec(raw + self.CHILD_EXIT + EXIT, GUEST_HOST, family=True)

    def test_control_requires_both_root_and_descendant_failed_attempts(self):
        failed = 'execve("/usr/bin/python3", [], 0x11) = -1 ENOENT (No such file or directory)\n'
        parent = '10 ' + failed + '10 +++ exited with 127 +++\n'
        child = '11 ' + failed + '11 +++ exited with 127 +++\n'
        require_failed_python(self.SH + '10 clone(flags=SIGCHLD) = 11\n' + child + parent)
        with self.assertRaisesRegex(ValueError, 'root and descendant'):
            require_failed_python(self.SH + parent)

    def test_descriptor_control_requires_successful_exec_of_the_witness_file(self):
        start = f'10 execve("{GUEST_OWNER}", [], 0x11) = 0\n'
        fd = '10 execveat(3</usr/bin/true>, "", [], 0x11, AT_EMPTY_PATH) = 0\n'
        raw = start + fd + '10 +++ exited with 0 +++\n'
        require_descriptor(raw, '/usr/bin/true')
        with self.assertRaisesRegex(ValueError, 'Descriptor control'):
            require_descriptor(raw.replace('/usr/bin/true', '/usr/bin/false'), '/usr/bin/true')

    def test_relative_fd_exec_requires_an_attributable_directory(self):
        raw = START + '41 execveat(3, "tool", [], 0x11, 0) = -1 ENOENT\n' + EXIT
        with self.assertRaisesRegex(ValueError, 'execveat descriptor'):
            verify_exec(raw, GUEST_HOST, family=True)

    def test_unresolved_proc_fd_alias_never_passes_product(self):
        with self.assertRaisesRegex(ValueError, 'descriptor alias'):
            verify_exec(START + '41 execve("/proc/self/fd/7", [], 0x11) = 0\n' + EXIT, GUEST_HOST, family=True)

    def test_debug_family_binds_launch_proxy_direct_attach_and_original(self):
        import json

        def image(pid, path, *args, descriptor=False):
            argv = json.dumps(args)
            if descriptor:
                return f'{pid} execveat(6<{path}>, "", {argv}, 0x11, AT_EMPTY_PATH) = 0\n'
            return f'{pid} execve("{path}", {argv}, 0x11) = 0\n'

        def stock(proxy, adapter, path):
            wrapper = f'/opt/installed/{STDOUT_HELPER}'
            return (f'41 vfork() = {proxy}\n'
                    + image(proxy, wrapper, wrapper, GUEST_HOST, GROUP_PROXY, path, '151', '')
                    + image(proxy, GUEST_HOST, GUEST_HOST, GROUP_PROXY, path, '151', '3')
                    + f'{proxy} vfork() = {adapter}\n' + image(adapter, path, path, '--interpreter=vscode'))

        launch = '/opt/stock/netcoredbg'
        attach = '/tmp/.native-passive-stage-' + 'c' * 32 + '/netcoredbg'
        helper = f'/opt/installed/{LINUX_HELPER}'
        runtime = '/opt/runtime/dotnet'
        rendezvous = '41:/tmp/ncdl-' + 'a' * 32 + '/s'
        trace = (START + stock(42, 43, launch) + '43 vfork() = 44\n'
                 + image(44, helper, helper, rendezvous, GUEST_FIXTURE)
                 + image(44, runtime, 'dotnet', GUEST_FIXTURE, descriptor=True)
                 + '44 +++ killed by SIGKILL +++\n43 +++ exited with 0 +++\n42 +++ killed by SIGKILL +++\n'
                 + '41 vfork() = 46\n' + image(46, attach, attach, '--interpreter=vscode')
                 + '46 +++ exited with 0 +++\n' + EXIT)
        observed = verify_exec(trace, GUEST_HOST, family=True)
        record = {
            'original': {'pid': 12, 'ppid': 11},
            'launchAdapter': {'pid': 43, 'ppid': 42, 'image': launch},
            'launchTarget': {'pid': 44, 'ppid': 43, 'exe': runtime, 'argv': ['dotnet', GUEST_FIXTURE]},
            'attachAdapter': {'pid': 46, 'ppid': 41, 'image': attach},
        }
        self.assertEqual(verify_debug_family(observed, record)['launchProxy'], 42)
        with self.assertRaisesRegex(ValueError, 'independently held original'):
            verify_debug_family(observed, {**record, 'original': {'pid': 44, 'ppid': 43}})
        with self.assertRaisesRegex(ValueError, 'exact live attachAdapter'):
            verify_debug_family(observed, {**record, 'attachAdapter': {**record['attachAdapter'], 'pid': 43}})
        wrong_proxy = verify_exec(trace.replace('"151", "3"', '"151", "1"'), GUEST_HOST, family=True)
        with self.assertRaisesRegex(ValueError, 'exact group proxy command'):
            verify_debug_family(wrong_proxy, record)

    def test_lost_cleanup_evidence_cannot_replace_the_first_failure(self):
        record = {}
        original = ValueError('original request')
        original.__notes__ = ['earlier evidence']
        error = linux.BaseExceptionGroup('SDK task group', [OSError('capture unavailable'), ValueError('bad trace')])
        with self.assertRaisesRegex(ValueError, 'original request') as failed:
            try:
                raise original
            finally:
                with collect_after(record, 'trace'):
                    raise error
        note = 'OSError: capture unavailable; ValueError: bad trace'
        self.assertIs(failed.exception, original)
        self.assertEqual(record['secondaryErrors'], {'trace': note})
        self.assertEqual(original.__notes__, ['earlier evidence', 'trace: ' + note])

    def test_ptrace_control_requires_denial_from_stock_for_an_active_traced_target(self):
        tail = '43 +++ killed by SIGKILL +++\n' + self.CHILD_EXIT + EXIT
        stock = '42 clone(flags=SIGCHLD) = 43\n43 --- SIGSTOP {si_signo=SIGSTOP} ---\n'
        denied = '42 ptrace(PTRACE_ATTACH, 43, NULL, NULL) = -1 EPERM (Operation not permitted)\n'
        for attempt, expected in ((denied, True), (denied.replace(', 43,', ', 999,'), False),
                                  (denied.replace('EPERM', 'ESRCH'), False),
                                  (denied.replace('42 ptrace', '41 ptrace'), False)):
            with self.subTest(attempt=attempt):
                trace = verify_exec(self.HOST + self.CHILD + self.CLONE + stock + attempt + tail,
                                    GUEST_HOST, family=True)
                self.assertIs(bool(ptrace_conflict(trace, '/opt/stock/netcoredbg')), expected)
