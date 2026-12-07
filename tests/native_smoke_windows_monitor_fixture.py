"""Windows-only witnesses for the hosted named-input diagnostic."""

from __future__ import annotations

import ctypes
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from ctypes import wintypes as w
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


class SecurityAttributes(ctypes.Structure):
    _fields_ = [("length", w.DWORD), ("descriptor", w.LPVOID), ("inherit", w.BOOL)]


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
        self.input_desktop = api(user, "OpenInputDesktop", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
        self.information = api(user, "GetUserObjectInformationW", w.BOOL, w.HANDLE, ctypes.c_int,
                               w.LPVOID, w.DWORD, ctypes.POINTER(w.DWORD))
        self.create_desktop = api(user, "CreateDesktopW", w.HANDLE, w.LPCWSTR, w.LPCWSTR, w.LPVOID,
                                  w.DWORD, w.DWORD, ctypes.POINTER(SecurityAttributes))
        self.close_desktop = api(user, "CloseDesktop", w.BOOL, w.HANDLE)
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

    @contextmanager
    def private_desktop(self, evidence: dict):
        name = f"ncd044-{uuid4().hex}"
        attributes = SecurityAttributes(ctypes.sizeof(SecurityAttributes), None, True)

        def create():
            handle = self.create_desktop(name, None, None, 0, DESKTOP_READOBJECTS | DESKTOP_CREATEWINDOW,
                                         ctypes.byref(attributes))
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
            # Windows selects the only inherited desktop handle when the installed apphost connects.
            yield subprocess.STARTUPINFO(lpAttributeList={"handle_list": [handle]})
        finally:
            evidence["closed"] = bool(self.close_desktop(handle))
            if not evidence["closed"]:
                raise ctypes.WinError(ctypes.get_last_error())

    def peer_desktops(self, pid: int) -> dict:
        process = psutil.Process(pid)
        available, unavailable = {}, {}
        for thread in process.threads():
            handle = self.thread_desktop(thread.id)
            if not handle:
                unavailable[str(thread.id)] = ctypes.get_last_error()
                continue
            available[str(thread.id)] = self.desktop(handle)
        return {"pid": pid, "createTime": process.create_time(), "threads": available,
                "unavailableThreads": unavailable}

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
