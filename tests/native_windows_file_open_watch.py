"""One-shot Windows oplock witness for an existing, private smoke fixture file."""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes
from enum import Enum, auto
from pathlib import Path

_GENERIC_READ = 0x80000000
_FILE_SHARE_READ = 0x1
_FILE_SHARE_WRITE = 0x2
_FILE_SHARE_DELETE = 0x4
_OPEN_EXISTING = 3
_FILE_FLAG_OVERLAPPED = 0x40000000
_INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
# winioctl.h: CTL_CODE(FILE_DEVICE_FILE_SYSTEM, 0, METHOD_BUFFERED, FILE_ANY_ACCESS).
_FSCTL_REQUEST_OPLOCK_LEVEL_1 = 0x00090000
_ERROR_OPERATION_ABORTED = 995
_ERROR_IO_INCOMPLETE = 996
_ERROR_IO_PENDING = 997
_ERROR_NOT_FOUND = 1168

_DWORD = ctypes.c_uint32
_BOOL = ctypes.c_int32


class _SecurityAttributes(ctypes.Structure):
    _fields_ = [("nLength", _DWORD), ("lpSecurityDescriptor", wintypes.LPVOID),
                ("bInheritHandle", _BOOL)]


class _Offsets(ctypes.Structure):
    _fields_ = [("Offset", _DWORD), ("OffsetHigh", _DWORD)]


class _OffsetOrPointer(ctypes.Union):
    _fields_ = [("offsets", _Offsets), ("Pointer", wintypes.LPVOID)]


class _Overlapped(ctypes.Structure):
    _fields_ = [("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t),
                ("position", _OffsetOrPointer), ("hEvent", wintypes.HANDLE)]


class _Phase(Enum):
    NEW = auto()
    IDLE = auto()
    PENDING = auto()
    CLOSED = auto()
    BROKEN = auto()


def _bind_kernel32() -> ctypes.WinDLL:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    security = ctypes.POINTER(_SecurityAttributes)
    overlapped = ctypes.POINTER(_Overlapped)
    dword_pointer = ctypes.POINTER(_DWORD)
    kernel.CreateFileW.argtypes = (
        wintypes.LPCWSTR, _DWORD, _DWORD, security, _DWORD, _DWORD, wintypes.HANDLE,
    )
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CreateEventW.argtypes = (security, _BOOL, _BOOL, wintypes.LPCWSTR)
    kernel.CreateEventW.restype = wintypes.HANDLE
    kernel.DeviceIoControl.argtypes = (
        wintypes.HANDLE, _DWORD, wintypes.LPVOID, _DWORD, wintypes.LPVOID, _DWORD,
        dword_pointer, overlapped,
    )
    kernel.DeviceIoControl.restype = _BOOL
    kernel.GetOverlappedResult.argtypes = (wintypes.HANDLE, overlapped, dword_pointer, _BOOL)
    kernel.GetOverlappedResult.restype = _BOOL
    kernel.CancelIoEx.argtypes = (wintypes.HANDLE, overlapped)
    kernel.CancelIoEx.restype = _BOOL
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = _BOOL
    return kernel


class FileOpenWatch:
    """Watch a local fixture from one thread. A break does not identify the opener."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._phase = _Phase.NEW
        self._file: int | None = None
        self._overlapped = _Overlapped()

    def __enter__(self) -> FileOpenWatch:
        if self._phase is not _Phase.NEW:
            raise OSError("FileOpenWatch is single-use")
        if os.name != "nt":
            raise OSError("FileOpenWatch requires Windows")
        path = self._path
        if (not path.is_absolute() or len(path.drive) != 2 or not path.name
                or any(part == ".." or ":" in part or "\0" in part for part in path.parts[1:])):
            raise OSError(f"FileOpenWatch requires a full local file path: {path}")

        self._kernel = _bind_kernel32()
        self._phase = _Phase.IDLE
        try:
            event = self._kernel.CreateEventW(None, True, False, None)
            if not event:
                raise self._error("CreateEventW", ctypes.get_last_error())
            self._overlapped.hEvent = event
            handle = self._kernel.CreateFileW(
                f"\\\\?\\{path}", _GENERIC_READ,
                _FILE_SHARE_READ | _FILE_SHARE_WRITE | _FILE_SHARE_DELETE,
                None, _OPEN_EXISTING, _FILE_FLAG_OVERLAPPED, None,
            )
            if handle == _INVALID_HANDLE_VALUE:
                raise self._error("CreateFileW", ctypes.get_last_error())
            self._file = handle
            self._phase = _Phase.PENDING
            complete = self._kernel.DeviceIoControl(
                handle, _FSCTL_REQUEST_OPLOCK_LEVEL_1, None, 0, None, 0, None,
                ctypes.byref(self._overlapped),
            )
            if complete:
                self._phase = _Phase.IDLE
                raise OSError(f"Level 1 oplock completed without a pending grant: {path}")
            error = ctypes.get_last_error()
            if error != _ERROR_IO_PENDING:
                self._phase = _Phase.IDLE
                raise self._error("FSCTL_REQUEST_OPLOCK_LEVEL_1", error)
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def broken(self) -> bool:
        """Poll without waiting. Close the file before reporting a confirmed break."""
        if self._phase is _Phase.BROKEN:
            return True
        if self._phase is not _Phase.PENDING:
            raise OSError(f"No armed file-open observation: {self._path}")
        error = self._result(wait=False)
        if error == _ERROR_IO_INCOMPLETE:
            return False
        self._phase = _Phase.IDLE
        if error is not None:
            raise self._error("GetOverlappedResult", error)
        self.close()
        self._phase = _Phase.BROKEN
        return True

    def close(self) -> None:
        if self._phase in (_Phase.CLOSED, _Phase.BROKEN):
            return
        if self._phase is _Phase.NEW:
            self._phase = _Phase.CLOSED
            return

        cancel_error = None
        result_error = None
        if self._phase is _Phase.PENDING:
            if not self._kernel.CancelIoEx(self._file, ctypes.byref(self._overlapped)):
                cancel_error = ctypes.get_last_error()
            # CancelIoEx does not wait. NOT_FOUND can race the real completion.
            result_error = self._result(wait=True)
            self._phase = _Phase.IDLE

        try:
            if self._file is not None:
                if not self._kernel.CloseHandle(self._file):
                    raise self._error("CloseHandle(file)", ctypes.get_last_error())
                self._file = None
        finally:
            if self._overlapped.hEvent:
                if not self._kernel.CloseHandle(self._overlapped.hEvent):
                    raise self._error("CloseHandle(event)", ctypes.get_last_error())
                self._overlapped.hEvent = None
        self._phase = _Phase.CLOSED
        if result_error not in (None, _ERROR_OPERATION_ABORTED):
            raise self._error("GetOverlappedResult(drain)", result_error)
        if cancel_error not in (None, _ERROR_NOT_FOUND):
            raise self._error("CancelIoEx", cancel_error)

    def _result(self, *, wait: bool) -> int | None:
        transferred = _DWORD()
        if self._kernel.GetOverlappedResult(
            self._file, ctypes.byref(self._overlapped), ctypes.byref(transferred), wait,
        ):
            return None
        return ctypes.get_last_error()

    def _error(self, operation: str, code: int) -> OSError:
        message = ctypes.FormatError(code).strip()
        return ctypes.WinError(code, f"{operation} for {self._path}: {message}")
