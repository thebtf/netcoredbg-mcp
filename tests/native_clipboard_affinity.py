"""Hosted-only window-station affinity probe. No clipboard or window operations."""

import ctypes as c
from ctypes import wintypes as w
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid


HANDLE = w.HANDLE
PVOID = w.LPVOID
DWORD = w.DWORD
BOOL = w.BOOL
PDWORD = c.POINTER(DWORD)
PHANDLE = c.POINTER(HANDLE)
SCRIPT = Path(__file__).resolve()
READ_CONTROL = 0x20000
STATION_ACCESS = READ_CONTROL | 0x000B  # Enumerate desks, read attributes, create desk.
DESKTOP_ACCESS = READ_CONTROL | 0x0083  # Read/write objects and create (required by CreateDesktop).
CREATE_NO_WINDOW = 0x08000000


class SecurityAttributes(c.Structure):
    _fields_ = [('size', DWORD), ('descriptor', PVOID), ('inheritable', BOOL)]


class UserObjectFlags(c.Structure):
    _fields_ = [('inheritable', BOOL), ('reserved', BOOL), ('flags', DWORD)]


class LogonGroup(c.Structure):
    _fields_ = [('sid', PVOID), ('attributes', DWORD)]


class LogonGroups(c.Structure):
    _fields_ = [('count', DWORD), ('first', LogonGroup)]


class StartupInfo(c.Structure):
    _fields_ = [('size', DWORD), ('reserved', w.LPWSTR), ('desktop', w.LPWSTR),
                ('title', w.LPWSTR), ('x', DWORD), ('y', DWORD), ('width', DWORD),
                ('height', DWORD), ('cols', DWORD), ('rows', DWORD), ('fill', DWORD),
                ('flags', DWORD), ('show', w.WORD), ('reserved_size', w.WORD),
                ('reserved_bytes', PVOID), ('stdin', HANDLE), ('stdout', HANDLE), ('stderr', HANDLE)]


class ProcessInfo(c.Structure):
    _fields_ = [('process', HANDLE), ('thread', HANDLE), ('pid', DWORD), ('tid', DWORD)]


def require(claim, message):
    if not claim:
        raise ValueError(message)


def admitted_root():
    env = os.environ
    require(os.name == 'nt' and env.get('GITHUB_ACTIONS') == 'true'
            and env.get('RUNNER_OS') == 'Windows' and env.get('RUNNER_ARCH') == 'X64'
            and env.get('RUNNER_ENVIRONMENT') == 'github-hosted'
            and env.get('GITHUB_REPOSITORY') == 'thebtf/netcoredbg-mcp'
            and env.get('PARITY_CARD') == 'NCD-033' and env.get('PARITY_MODE') == 'clipboard-affinity',
            'private affinity diagnostic requires the dedicated hosted Windows x64 job')
    require(re.fullmatch(r'[0-9a-f]{40}', env.get('GITHUB_SHA', '')) is not None, 'missing exact source identity')
    run, attempt = (env.get(key, '') for key in ('GITHUB_RUN_ID', 'GITHUB_RUN_ATTEMPT'))
    require(all(re.fullmatch(r'[1-9][0-9]*', value) for value in (run, attempt)), 'invalid hosted run identity')
    temp = Path(env['RUNNER_TEMP']).resolve(strict=True)
    path = temp / f'clipboard-affinity-{run}-{attempt}'
    require(Path(env['PARITY_SCRATCH']).resolve(strict=True) == path and path.is_dir()
            and not path.is_symlink() and not path.is_junction(), 'invalid run-owned scratch')
    return path


def bind(library, name, result, *arguments):
    call = getattr(library, name)
    call.restype = result
    call.argtypes = arguments
    return call


class Win32:
    def __init__(self):
        user = c.WinDLL('user32', use_last_error=True)
        adv = c.WinDLL('advapi32', use_last_error=True)
        kernel = c.WinDLL('kernel32', use_last_error=True)
        shell = c.WinDLL('shell32', use_last_error=True)
        self.system_metrics = bind(user, 'GetSystemMetrics', c.c_int, c.c_int)
        self.station = bind(user, 'GetProcessWindowStation', HANDLE)
        self.set_station = bind(user, 'SetProcessWindowStation', BOOL, HANDLE)
        self.thread_id = bind(kernel, 'GetCurrentThreadId', DWORD)
        self.desktop = bind(user, 'GetThreadDesktop', HANDLE, DWORD)
        self.set_desktop = bind(user, 'SetThreadDesktop', BOOL, HANDLE)
        self.info = bind(user, 'GetUserObjectInformationW', BOOL, HANDLE, c.c_int, PVOID, DWORD, PDWORD)
        self.new_station = bind(user, 'CreateWindowStationW', HANDLE, w.LPCWSTR, DWORD, DWORD, c.POINTER(SecurityAttributes))
        self.new_desktop = bind(user, 'CreateDesktopW', HANDLE, w.LPCWSTR, w.LPCWSTR, PVOID, DWORD, DWORD, c.POINTER(SecurityAttributes))
        self.close_station = bind(user, 'CloseWindowStation', BOOL, HANDLE)
        self.close_desktop = bind(user, 'CloseDesktop', BOOL, HANDLE)
        self.current_process = bind(kernel, 'GetCurrentProcess', HANDLE)
        self.close_handle = bind(kernel, 'CloseHandle', BOOL, HANDLE)
        self.local_free = bind(kernel, 'LocalFree', PVOID, PVOID)
        self.process_times = bind(kernel, 'GetProcessTimes', BOOL, HANDLE, *([c.POINTER(w.FILETIME)] * 4))
        self.session = bind(kernel, 'ProcessIdToSessionId', BOOL, DWORD, PDWORD)
        self.open_token = bind(adv, 'OpenProcessToken', BOOL, HANDLE, DWORD, PHANDLE)
        self.token_info = bind(adv, 'GetTokenInformation', BOOL, HANDLE, c.c_int, PVOID, DWORD, PDWORD)
        self.string_sid = bind(adv, 'ConvertSidToStringSidW', BOOL, PVOID, c.POINTER(w.LPWSTR))
        self.parse_descriptor = bind(adv, 'ConvertStringSecurityDescriptorToSecurityDescriptorW', BOOL, w.LPCWSTR, DWORD, c.POINTER(PVOID), PDWORD)
        self.format_descriptor = bind(adv, 'ConvertSecurityDescriptorToStringSecurityDescriptorW', BOOL, PVOID, DWORD, DWORD, c.POINTER(w.LPWSTR), PDWORD)
        self.object_security = bind(user, 'GetUserObjectSecurity', BOOL, HANDLE, PDWORD, PVOID, DWORD, PDWORD)
        self.admin = bind(shell, 'IsUserAnAdmin', BOOL)
        self.create = bind(kernel, 'CreateProcessW', BOOL, w.LPCWSTR, w.LPWSTR, PVOID, PVOID,
                           BOOL, DWORD, PVOID, w.LPCWSTR, c.POINTER(StartupInfo), c.POINTER(ProcessInfo))

    @staticmethod
    def checked(value, step):
        if not value:
            raise OSError(c.get_last_error(), step)
        return value

    def identity(self, handle, index):
        require(handle is not None, 'missing station or desktop handle')
        name = c.create_unicode_buffer(256)
        self.checked(self.info(handle, index, name, c.sizeof(name), c.byref(DWORD())), 'GetUserObjectInformationW')
        return name.value

    def flags(self, handle):
        flags = UserObjectFlags()
        require(handle is not None, 'missing station handle')
        self.checked(self.info(handle, 1, c.byref(flags), c.sizeof(flags), c.byref(DWORD())), 'read station flags')
        return flags

    def birth(self, handle):
        times = [w.FILETIME() for _ in range(4)]
        self.checked(self.process_times(handle, *(c.byref(t) for t in times)), 'GetProcessTimes')
        return times[0].dwHighDateTime << 32 | times[0].dwLowDateTime

    def session_id(self, pid):
        session_id = DWORD()
        self.checked(self.session(pid, c.byref(session_id)), 'ProcessIdToSessionId')
        return session_id.value

    def logon_sid(self):
        token, size = HANDLE(), DWORD()
        self.checked(self.open_token(self.current_process(), 8, c.byref(token)), 'OpenProcessToken')  # TOKEN_QUERY
        sid = w.LPWSTR()
        try:
            require(not self.token_info(token, 28, None, 0, c.byref(size))
                    and c.get_last_error() == 122 and c.sizeof(LogonGroups) <= size.value <= 4096,
                    'cannot size the logon SID record')
            record = c.create_string_buffer(size.value)
            self.checked(self.token_info(token, 28, record, size.value, c.byref(size)), 'TokenLogonSid')
            groups = LogonGroups.from_buffer(record)
            require(groups.count == 1 and (groups.first.attributes & 0xC0000000) == 0xC0000000, 'unattested logon group')
            self.checked(self.string_sid(groups.first.sid, c.byref(sid)), 'ConvertSidToStringSidW')
            value = sid.value
            require(re.fullmatch(r'S-1-5-5-[0-9]+-[0-9]+', value or '') is not None, 'unexpected logon SID')
            return value
        finally:
            if sid:
                self.local_free(sid)
            self.close_handle(token)

    def security(self, sid, access):
        sd = PVOID()
        self.checked(self.parse_descriptor(f'D:P(A;;0x{access:x};;;{sid})', 1, c.byref(sd), None), 'private creation DACL')
        return SecurityAttributes(c.sizeof(SecurityAttributes), sd, False)

    def require_private_dacl(self, handle, sid):
        requested, size = DWORD(4), DWORD()  # DACL_SECURITY_INFORMATION
        require(not self.object_security(handle, c.byref(requested), None, 0, c.byref(size))
                and c.get_last_error() == 122 and 20 <= size.value <= 4096, 'cannot size the actual object DACL')
        descriptor, text = c.create_string_buffer(size.value), w.LPWSTR()
        self.checked(self.object_security(handle, c.byref(requested), descriptor, size.value, c.byref(size)), 'GetUserObjectSecurity')
        self.checked(self.format_descriptor(descriptor, 1, requested, c.byref(text), None), 'format actual DACL')
        try:
            expected = rf'D:P\(A;;(?:0x[0-9a-fA-F]+|[A-Z]+);;;{re.escape(sid)}\)'
            require(re.fullmatch(expected, text.value or '') is not None, 'unexpected object DACL or principal')
        finally:
            self.local_free(text)


def observation(api, station, desktop):
    api.system_metrics(0x1000)  # SM_REMOTESESSION triggers USER32 connection without touching windows or input.
    actual_station = api.station()
    station_name = api.identity(actual_station, 2)
    require(api.identity(actual_station, 3) == 'WindowStation', 'unexpected station object type')
    actual_desktop = api.desktop(api.thread_id())
    require(api.identity(actual_desktop, 3) == 'Desktop', 'unexpected desktop object type')
    return {'pid': os.getpid(), 'birth': api.birth(api.current_process()), 'session': api.session_id(os.getpid()),
            'onPrivateStation': station_name == station,
            'onPrivateDesktop': api.identity(actual_desktop, 2) == desktop,
            'visibleStation': bool(api.flags(actual_station).flags & 1)}


def match_observation(row, pid, birth, session):
    require((row['pid'], row['birth'], row['session']) == (pid, birth, session), 'reporter did not come from the retained process')
    return row['onPrivateStation'] and row['onPrivateDesktop'] and not row['visibleStation']


def publish(root, name, result):
    path = root / name
    with path.open('x', encoding='utf-8') as stream:
        json.dump(result, stream, sort_keys=True)


def await_process(handle, timeout):
    import _winapi

    result = _winapi.WaitForSingleObject(handle, timeout)
    if result != _winapi.WAIT_OBJECT_0:
        _winapi.TerminateProcess(handle, 1)  # Only the retained probe process, never by PID.
        require(_winapi.WaitForSingleObject(handle, 5000) == _winapi.WAIT_OBJECT_0, 'probe teardown unconfirmed')
        raise RuntimeError('probe required forced teardown; no affinity result')
    exit_code = _winapi.GetExitCodeProcess(handle)
    require(exit_code == 0, f'probe process exited with status {exit_code}')


def reporter(api, root, station, desktop, shape):
    import _winapi

    handles = []
    process = thread = None
    try:
        pairs = []
        for _ in range(3):
            pair = _winapi.CreatePipe(None, 0)
            handles.extend(pair)
            pairs.append(pair)
        stdio = [pairs[0][0], pairs[1][1], pairs[2][1]]
        for handle in stdio:
            os.set_handle_inheritable(handle, True)
        startup = subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESTDHANDLES,
                                         hStdInput=stdio[0], hStdOutput=stdio[1], hStdError=stdio[2],
                                         lpAttributeList={'handle_list': stdio})
        args = [sys.executable, '-I', str(SCRIPT), 'reporter', station, desktop, shape]
        # Both routes specify precisely the three pipe handles and no desktop. The native job-list
        # attribute owns the real helper lifetime; it is not part of Windows station selection.
        flags = 4 | (CREATE_NO_WINDOW if shape == 'native-shape' else 0x00000400)
        env = None if shape == 'native-shape' else dict(os.environ)
        process, thread, pid, _ = _winapi.CreateProcess(sys.executable, subprocess.list2cmdline(args), None, None,
                                                       True, flags, env, str(root), startup)
        born = api.birth(process)
        resume = bind(c.WinDLL('kernel32', use_last_error=True), 'ResumeThread', DWORD, HANDLE)
        require(resume(thread) == 1, 'could not resume the retained reporter exactly once')
        await_process(process, 5000)
        result = json.loads((root / f'{shape}.json').read_text(encoding='utf-8'))
        return {'observed': result, 'matched': match_observation(result, pid, born, api.session_id(os.getpid())),
                'naturalExit': True}
    finally:
        if process is not None:
            if _winapi.WaitForSingleObject(process, 0) != _winapi.WAIT_OBJECT_0:
                _winapi.TerminateProcess(process, 1)
                require(_winapi.WaitForSingleObject(process, 5000) == _winapi.WAIT_OBJECT_0, 'reporter cleanup unconfirmed')
            _winapi.CloseHandle(process)
        if thread is not None:
            _winapi.CloseHandle(thread)
        for handle in handles:
            _winapi.CloseHandle(handle)


def supervise(api, root):
    require(api.admin(), 'CLIPBOARD_AFFINITY_UNAVAILABLE: effective administrator membership was not present')
    sid = api.logon_sid()
    station = 'NetCoreDbgProof-' + uuid.uuid4().hex
    desktop = 'Probe-' + uuid.uuid4().hex
    api.system_metrics(0x1000)
    initial_station, initial_desktop = api.station(), api.desktop(api.thread_id())
    require(initial_station and initial_desktop, 'cannot retain initial process/thread objects')
    station_security = api.security(sid, STATION_ACCESS)
    desk_security = station_handle = desktop_handle = None
    try:
        station_handle = api.checked(api.new_station(station, 1, STATION_ACCESS, c.byref(station_security)), 'create-only private station')
        require(api.identity(station_handle, 2) == station and api.identity(station_handle, 3) == 'WindowStation', 'wrong created station')
        flags = api.flags(station_handle)
        require(not flags.inheritable and not flags.flags & 1, 'station is visible or inheritable')
        api.require_private_dacl(station_handle, sid)
        api.checked(api.set_station(station_handle), 'attach disposable supervisor to its own station')
        desk_security = api.security(sid, DESKTOP_ACCESS)
        desktop_handle = api.checked(api.new_desktop(desktop, None, None, 0, DESKTOP_ACCESS, c.byref(desk_security)), 'create desktop in fresh station')
        require(api.identity(desktop_handle, 2) == desktop and api.identity(desktop_handle, 3) == 'Desktop'
                and not api.flags(desktop_handle).inheritable, 'wrong created desktop')
        api.require_private_dacl(desktop_handle, sid)
        bootstrap = r"""
import runpy, sys, traceback
with open('worker-started.txt', 'x', encoding='utf-8') as receipt:
    receipt.write('Python entered in the explicitly selected new desktop. No Win32 API used yet.\n')
sys.argv = sys.argv[1:]
try:
    runpy.run_path(sys.argv[0], run_name='__main__')
except Exception:
    with open('worker-bootstrap-failed.txt', 'x', encoding='utf-8') as receipt:
        traceback.print_exc(file=receipt)
    raise
"""
        args = [sys.executable, '-I', '-c', bootstrap, str(SCRIPT), 'worker', station, desktop]
        startup, process = StartupInfo(), ProcessInfo()
        startup.size = c.sizeof(startup)
        startup.desktop = f'{station}\\{desktop}'
        api.checked(api.create(sys.executable, c.create_unicode_buffer(subprocess.list2cmdline(args)), None, None, False,
                               CREATE_NO_WINDOW, None, str(root), c.byref(startup), c.byref(process)), 'launch explicit station worker')
        try:
            born = api.birth(process.process)
            await_process(process.process, 25000)
            report = json.loads((root / 'worker.json').read_text(encoding='utf-8'))
            require(match_observation(report['worker'], process.pid, born, api.session_id(os.getpid())), 'worker lacked explicit station affinity')
        finally:
            api.close_handle(process.thread)
            api.close_handle(process.process)
    finally:
        try:
            if station_handle:
                api.checked(api.set_station(initial_station), 'restore supervisor station')
            if desktop_handle:
                api.checked(api.set_desktop(initial_desktop), 'restore supervisor desktop')
        finally:
            closed_desktop = not desktop_handle or api.close_desktop(desktop_handle)
            closed_station = not station_handle or api.close_station(station_handle)
            if desk_security is not None:
                api.local_free(desk_security.descriptor)
            api.local_free(station_security.descriptor)
            require(closed_desktop and closed_station, 'private object teardown unconfirmed')
    result = {'sourceSha': os.environ['GITHUB_SHA'], 'worker': report['worker'], 'children': report['children'],
              'privateObjectsClosed': True, 'clipboardOpened': False, 'installedHelpersTested': False}
    publish(root, 'affinity.json', result)
    require(all(child['matched'] for child in report['children'].values()), 'CLIPBOARD_AFFINITY_REFUTED: a pipe-only child did not remain in the private station')


def main():
    root = admitted_root()
    api = Win32()
    if len(sys.argv) == 1:
        supervise(api, root)
        return
    mode, station, desktop, *shape = sys.argv[1:]
    require(re.fullmatch(r'NetCoreDbgProof-[0-9a-f]{32}', station) is not None
            and re.fullmatch(r'Probe-[0-9a-f]{32}', desktop) is not None, 'invalid private object identities')
    allowed_shapes = ('native-shape', 'wheel-shape')
    if mode == 'worker' and not shape:
        role = 'worker'
    elif mode == 'reporter' and len(shape) == 1 and shape[0] in allowed_shapes:
        role = shape[0]
    else:
        raise ValueError('invalid diagnostic child mode')
    try:
        actual = observation(api, station, desktop)
        if role == 'worker':
            publish(root, 'worker-station.json', actual)
            require(actual['onPrivateStation'] and actual['onPrivateDesktop'] and not actual['visibleStation'],
                    'child with explicit lpDesktop does not have private affinity')
            children = {name: reporter(api, root, station, desktop, name) for name in allowed_shapes}
            publish(root, 'worker.json', {'worker': actual, 'children': children})
        else:
            publish(root, f'{role}.json', actual)
    except Exception as error:
        publish(root, f'{role}-failed.json', {'type': type(error).__name__, 'error': str(error), 'clipboardOpened': False})
        raise


if __name__ == '__main__':
    main()
