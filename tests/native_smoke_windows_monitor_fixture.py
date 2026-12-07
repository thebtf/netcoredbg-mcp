"""Windows-only witnesses for the hosted named-input diagnostic."""

from __future__ import annotations

import asyncio
import ctypes
import os
import subprocess
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, asynccontextmanager, contextmanager
from ctypes import wintypes as w
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import psutil

from .installed_reference_consumer import require

UOI_NAME = 2
UOI_IO = 6
DESKTOP_READOBJECTS = 0x0001
DESKTOP_CREATEWINDOW = 0x0002
FILE_CHANGES = 0x01 | 0x08 | 0x10  # File name, size and last write. Metadata opens are allowed.
WAIT_TIMEOUT = 258
INVALID_HANDLE = ctypes.c_void_p(-1).value


STARTF_USESTDHANDLES = 0x100
EXTENDED_STARTUPINFO_PRESENT = 0x00080000
CREATE_UNICODE_ENVIRONMENT = 0x00000400
PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002


class StartupInfo(ctypes.Structure):
    _fields_ = [
        ("cb", w.DWORD), ("lpReserved", w.LPWSTR), ("lpDesktop", w.LPWSTR), ("lpTitle", w.LPWSTR),
        ("dwX", w.DWORD), ("dwY", w.DWORD), ("dwXSize", w.DWORD), ("dwYSize", w.DWORD),
        ("dwXCountChars", w.DWORD), ("dwYCountChars", w.DWORD), ("dwFillAttribute", w.DWORD),
        ("dwFlags", w.DWORD), ("wShowWindow", w.WORD), ("cbReserved2", w.WORD), ("lpReserved2", w.LPVOID),
        ("hStdInput", w.HANDLE), ("hStdOutput", w.HANDLE), ("hStdError", w.HANDLE),
    ]


class StartupInfoEx(ctypes.Structure):
    _fields_ = [("startup", StartupInfo), ("attributes", w.LPVOID)]


class ProcessInformation(ctypes.Structure):
    _fields_ = [("process", w.HANDLE), ("thread", w.HANDLE), ("pid", w.DWORD), ("tid", w.DWORD)]


@dataclass(frozen=True)
class PrivateDesktop:
    expected: dict
    inspect: Callable[[PrivatePeer], dict]


def private_inspector_admitted(observer: dict, expected: dict) -> bool:
    return (observer.get("attached") is True and observer.get("station", "").casefold() == "winsta0"
            and type(observer.get("tid")) is int and observer["tid"] > 0
            and type(observer.get("outsideTid")) is int and observer["outsideTid"] > 0
            and observer["tid"] != observer["outsideTid"]
            and expected.get("receivesInput") is False and observer.get("desktop") == expected)


class WindowsWitness:
    def __init__(self):
        user = ctypes.WinDLL("user32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)

        def api(dll, name, result, *arguments):
            function = getattr(dll, name)
            function.argtypes, function.restype = arguments, result
            return function

        self.window_station = api(user, "GetProcessWindowStation", w.HANDLE)
        self.thread_desktop = api(user, "GetThreadDesktop", w.HANDLE, w.DWORD)
        self.set_thread_desktop = api(user, "SetThreadDesktop", w.BOOL, w.HANDLE)
        self.input_desktop = api(user, "OpenInputDesktop", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
        self.information = api(user, "GetUserObjectInformationW", w.BOOL, w.HANDLE, ctypes.c_int,
                               w.LPVOID, w.DWORD, ctypes.POINTER(w.DWORD))
        self.create_desktop = api(user, "CreateDesktopW", w.HANDLE, w.LPCWSTR, w.LPCWSTR, w.LPVOID,
                                  w.DWORD, w.DWORD, w.LPVOID)
        self.close_desktop = api(user, "CloseDesktop", w.BOOL, w.HANDLE)
        self.get_system_directory = api(kernel, "GetSystemDirectoryW", w.UINT, w.LPWSTR, w.UINT)
        self.init_attributes = api(kernel, "InitializeProcThreadAttributeList", w.BOOL, w.LPVOID, w.DWORD,
                                   w.DWORD, ctypes.POINTER(ctypes.c_size_t))
        self.update_attributes = api(kernel, "UpdateProcThreadAttribute", w.BOOL, w.LPVOID, w.DWORD,
                                     ctypes.c_size_t, w.LPVOID, ctypes.c_size_t, w.LPVOID, w.LPVOID)
        self.delete_attributes = api(kernel, "DeleteProcThreadAttributeList", None, w.LPVOID)
        self.create_process = api(kernel, "CreateProcessW", w.BOOL, w.LPCWSTR, w.LPWSTR, w.LPVOID, w.LPVOID,
                                  w.BOOL, w.DWORD, w.LPVOID, w.LPCWSTR, ctypes.POINTER(StartupInfoEx),
                                  ctypes.POINTER(ProcessInformation))
        self.get_exit_code = api(kernel, "GetExitCodeProcess", w.BOOL, w.HANDLE, ctypes.POINTER(w.DWORD))
        self.watch = api(kernel, "FindFirstChangeNotificationW", w.HANDLE, w.LPCWSTR, w.BOOL, w.DWORD)
        self.wait = api(kernel, "WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)
        self.close_watch = api(kernel, "FindCloseChangeNotification", w.BOOL, w.HANDLE)

    def _information(self, handle, index, value):
        if not handle or not self.information(handle, index, ctypes.byref(value), ctypes.sizeof(value),
                                              ctypes.byref(w.DWORD())):
            raise ctypes.WinError(ctypes.get_last_error())
        return value.value

    def _name(self, handle) -> str:
        return self._information(handle, UOI_NAME, ctypes.create_unicode_buffer(256))

    def desktop(self, handle) -> dict:
        return {"name": self._name(handle), "receivesInput": bool(self._information(handle, UOI_IO, w.BOOL()))}

    def input_state(self) -> dict:
        handle = self.input_desktop(0, False, DESKTOP_READOBJECTS)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return {"station": self._name(self.window_station()), "input": self.desktop(handle),
                    "observer": self.desktop(self.thread_desktop(threading.get_native_id()))}
        finally:
            if not self.close_desktop(handle):
                raise ctypes.WinError(ctypes.get_last_error())

    def system_directory(self) -> str:
        directory = ctypes.create_unicode_buffer(32768)
        length = self.get_system_directory(directory, len(directory))
        if not 0 < length < len(directory):
            raise ctypes.WinError(ctypes.get_last_error())
        return directory.value

    def _launch(self, command, cwd, env, desktop, handles):
        size = ctypes.c_size_t()
        self.init_attributes(None, 1, 0, ctypes.byref(size))
        storage = ctypes.create_string_buffer(size.value)
        if not self.init_attributes(storage, 1, 0, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not self.update_attributes(storage, 0, PROC_THREAD_ATTRIBUTE_HANDLE_LIST, handles,
                                          ctypes.sizeof(handles), None, None):
                raise ctypes.WinError(ctypes.get_last_error())
            startup = StartupInfoEx()
            startup.startup.cb = ctypes.sizeof(startup)
            startup.startup.lpDesktop = desktop
            startup.startup.dwFlags = STARTF_USESTDHANDLES
            startup.startup.hStdInput, startup.startup.hStdOutput, startup.startup.hStdError = handles
            startup.attributes = ctypes.cast(storage, w.LPVOID)
            cmdline = ctypes.create_unicode_buffer(subprocess.list2cmdline(command))
            environment = ctypes.create_unicode_buffer("".join(f"{key}={env[key]}\0" for key in sorted(env, key=str.upper)) + "\0")
            process = ProcessInformation()
            # The observer's existing private job is inherited. No breakaway or desktop switch.
            flags = subprocess.CREATE_NO_WINDOW | EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT
            if not self.create_process(command[0], cmdline, None, None, True, flags, environment,
                                       str(cwd), ctypes.byref(startup), ctypes.byref(process)):
                raise ctypes.WinError(ctypes.get_last_error())
            return process
        finally:
            self.delete_attributes(storage)

    @asynccontextmanager
    async def start_private_peer(self, command, cwd, env, stderr, desktop):
        from asyncio.windows_utils import PipeHandle, pipe
        from msvcrt import get_osfhandle

        loop = asyncio.get_running_loop()
        with ExitStack() as resources:
            with ExitStack() as child_ends:
                child_in, parent_in = pipe(duplex=True, overlapped=(False, True))
                input_pipe = resources.enter_context(PipeHandle(parent_in))
                child_ends.enter_context(PipeHandle(child_in))
                parent_out, child_out = pipe(overlapped=(True, False))
                output_pipe = resources.enter_context(PipeHandle(parent_out))
                child_ends.enter_context(PipeHandle(child_out))
                error_fd = os.dup(stderr.fileno())
                child_ends.callback(os.close, error_fd)
                handles = (w.HANDLE * 3)(child_in, child_out, get_osfhandle(error_fd))
                for handle in handles:
                    os.set_handle_inheritable(handle, True)
                process = self._launch(command, cwd, env, desktop, handles)
                resources.enter_context(PipeHandle(process.process))
                child_ends.enter_context(PipeHandle(process.thread))
            reader = asyncio.StreamReader(limit=4 * 1024 * 1024)
            output, _ = await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), output_pipe)
            resources.callback(output.close)
            writer, protocol = await loop.connect_write_pipe(asyncio.streams.FlowControlMixin, input_pipe)
            resources.callback(writer.close)
            yield PrivatePeer(self, process, asyncio.StreamWriter(writer, protocol, None, loop), reader)

    @contextmanager
    def private_desktop(self, evidence: dict):
        name = f"ncd044-{uuid4().hex}"

        def create():
            handle = self.create_desktop(name, None, None, 0, DESKTOP_READOBJECTS | DESKTOP_CREATEWINDOW, None)
            if not handle:
                raise ctypes.WinError(ctypes.get_last_error())
            return handle

        # CreateDesktop may associate the creating thread. Let it exit before owning the handle here.
        with ThreadPoolExecutor(max_workers=1) as executor:
            handle = executor.submit(create).result()
        try:
            evidence["created"] = self.desktop(handle)
            require(evidence["created"] == {"name": name, "receivesInput": False},
                    "the owned desktop is not a distinct non-input desktop")
            outside_tid = threading.get_native_id()

            def attach():
                observer = {"tid": threading.get_native_id(), "outsideTid": outside_tid}
                try:
                    observer["station"] = self._name(self.window_station())
                    if observer["station"].casefold() == "winsta0":
                        observer["attached"] = bool(self.set_thread_desktop(handle))
                        if not observer["attached"]:
                            observer["attachWinError"] = ctypes.get_last_error()
                except OSError as error:
                    observer["stationWinError"] = getattr(error, "winerror", None)
                return observer

            def inspect(peer: PrivatePeer):
                observer = dict(evidence["inspector"])
                snapshot = {"observer": observer, "pid": peer.pid}
                if observer.get("attached") is True:
                    try:
                        observer["desktop"] = self.desktop(self.thread_desktop(threading.get_native_id()))
                    except OSError as error:
                        observer["desktopWinError"] = getattr(error, "winerror", None)
                if not private_inspector_admitted(observer, evidence["created"]):
                    return snapshot
                try:
                    snapshot["liveBefore"] = peer.returncode is None
                    if snapshot["liveBefore"]:
                        self._sample_peer_desktops(peer.pid, snapshot)
                        snapshot["createTimeAfter"] = psutil.Process(peer.pid).create_time()
                    snapshot["liveAfter"] = peer.returncode is None
                except (OSError, psutil.Error) as error:
                    snapshot["targetQueryError"] = {"type": type(error).__name__, "detail": str(error)}
                return snapshot

            # Only the fresh executor thread attaches. Its shutdown releases the thread before CloseDesktop.
            try:
                with ThreadPoolExecutor(max_workers=1) as executor:
                    evidence["inspector"] = executor.submit(attach).result()
                    yield PrivateDesktop(evidence["created"], lambda peer: executor.submit(inspect, peer).result())
            finally:
                evidence["inspectorJoined"] = True
        finally:
            evidence["closed"] = bool(self.close_desktop(handle))
            if not evidence["closed"]:
                raise ctypes.WinError(ctypes.get_last_error())

    def peer_desktops(self, pid: int) -> dict:
        snapshot = {"pid": pid}
        self._sample_peer_desktops(pid, snapshot)
        return snapshot

    def _sample_peer_desktops(self, pid: int, snapshot: dict) -> None:
        process = psutil.Process(pid)
        snapshot["createTime"] = process.create_time()
        available, unavailable = {}, {}
        snapshot.update(threads=available, unavailableThreads=unavailable)
        for thread in process.threads():
            handle = self.thread_desktop(thread.id)
            if not handle:
                unavailable[str(thread.id)] = ctypes.get_last_error()
                continue
            available[str(thread.id)] = self.desktop(handle)

    @contextmanager
    def watch_canary(self, path: Path):
        handle = self.watch(str(path.parent), False, FILE_CHANGES)
        if handle == INVALID_HANDLE:
            raise ctypes.WinError(ctypes.get_last_error())

        def snapshot(timeout_ms=0):
            state = self.wait(handle, timeout_ms)
            if state not in (0, WAIT_TIMEOUT):
                raise ctypes.WinError(ctypes.get_last_error())
            stat = path.stat()
            return {"path": str(path), "bytesHex": path.read_bytes().hex(), "fileId": [stat.st_dev, stat.st_ino],
                    "lastWriteNs": stat.st_mtime_ns, "notified": state == 0}

        try:
            yield snapshot
        finally:
            if not self.close_watch(handle):
                raise ctypes.WinError(ctypes.get_last_error())


class PrivatePeer:
    def __init__(self, windows: WindowsWitness, process: ProcessInformation, stdin: asyncio.StreamWriter,
                 stdout: asyncio.StreamReader):
        self._windows = windows
        self._handle = process.process
        self.pid = process.pid
        self.stdin = stdin
        self.stdout = stdout

    @property
    def returncode(self) -> int | None:
        state = self._windows.wait(self._handle, 0)
        if state == WAIT_TIMEOUT:
            return None
        code = w.DWORD()
        if state != 0 or not self._windows.get_exit_code(self._handle, ctypes.byref(code)):
            raise ctypes.WinError(ctypes.get_last_error())
        return code.value

    async def wait(self) -> int:
        while (code := self.returncode) is None:
            await asyncio.sleep(0.02)
        return code
