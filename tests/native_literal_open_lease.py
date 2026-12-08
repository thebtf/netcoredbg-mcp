"""Hold the literal Open fixture handles in the hosted runner, outside the debug session."""

import ctypes
import time
from ctypes import wintypes

READ_ATTRIBUTES = 0x80
TRAVERSE = 0x20
DELETE = 0x10000
SYNCHRONIZE = 0x100000
SHARE_READ = 1
SHARE_WRITE = 2
DIRECTORY = 0x10
REPARSE_POINT = 0x400
FILE_CREATE = 2
DIRECTORY_FILE = 1
NON_DIRECTORY_FILE = 0x40
SYNCHRONOUS_NONALERT = 0x20
DELETE_ON_CLOSE = 0x1000
OPEN_REPARSE_POINT = 0x200000


class _UnicodeString(ctypes.Structure):
    _fields_ = [("length", wintypes.USHORT), ("maximum", wintypes.USHORT), ("buffer", ctypes.c_void_p)]


class _ObjectAttributes(ctypes.Structure):
    _fields_ = [("length", wintypes.ULONG), ("root", wintypes.HANDLE), ("name", ctypes.POINTER(_UnicodeString)),
                ("attributes", wintypes.ULONG), ("security", ctypes.c_void_p), ("quality", ctypes.c_void_p)]


class _IoStatus(ctypes.Structure):
    _fields_ = [("status", ctypes.c_void_p), ("information", ctypes.c_size_t)]


class _FileInformation(ctypes.Structure):
    _fields_ = [("attributes", wintypes.DWORD), ("created", wintypes.FILETIME), ("accessed", wintypes.FILETIME),
                ("written", wintypes.FILETIME), ("volume", wintypes.DWORD), ("size_high", wintypes.DWORD),
                ("size_low", wintypes.DWORD), ("links", wintypes.DWORD), ("index_high", wintypes.DWORD),
                ("index_low", wintypes.DWORD)]


def _bind(library, name, result, *arguments):
    function = getattr(library, name)
    function.argtypes = arguments
    function.restype = result
    return function


class LiteralOpenLease:
    def __init__(self, path):
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        nt = ctypes.WinDLL("ntdll")
        handle, dword, pointer = wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p
        self._open = _bind(kernel, "CreateFileW", handle, wintypes.LPCWSTR, dword, dword, pointer, dword, dword, handle)
        self._create = _bind(nt, "NtCreateFile", wintypes.LONG, ctypes.POINTER(handle), dword,
                             ctypes.POINTER(_ObjectAttributes), ctypes.POINTER(_IoStatus), pointer,
                             dword, dword, dword, dword, pointer, dword)
        self._information = _bind(kernel, "GetFileInformationByHandle", wintypes.BOOL, handle,
                                  ctypes.POINTER(_FileInformation))
        self._write = _bind(kernel, "WriteFile", wintypes.BOOL, handle, ctypes.c_char_p, dword,
                            ctypes.POINTER(dword), pointer)
        self._flush = _bind(kernel, "FlushFileBuffers", wintypes.BOOL, handle)
        self._close = _bind(kernel, "CloseHandle", wintypes.BOOL, handle)
        self.path = path
        self.parent = None
        self.file = None

    def _create_relative(self, root, name, access, kind):
        buffer = ctypes.create_unicode_buffer(name)
        size = ctypes.sizeof(buffer)
        filename = _UnicodeString(size - ctypes.sizeof(ctypes.c_wchar), size, ctypes.addressof(buffer))
        attributes = _ObjectAttributes(ctypes.sizeof(_ObjectAttributes), root, ctypes.pointer(filename), 0x40)
        handle = wintypes.HANDLE()
        status = self._create(ctypes.byref(handle), access | SYNCHRONIZE | DELETE, ctypes.byref(attributes),
                              ctypes.byref(_IoStatus()), None, 0, SHARE_READ, FILE_CREATE,
                              kind | SYNCHRONOUS_NONALERT | OPEN_REPARSE_POINT | DELETE_ON_CLOSE, None, 0)
        if status != 0:
            raise OSError(f"cannot exclusively create literal Open {name}: NTSTATUS 0x{status & 0xffffffff:08x}")
        return handle.value

    def _identity(self, handle, *, directory):
        info = _FileInformation()
        if not self._information(handle, ctypes.byref(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        if (bool(info.attributes & DIRECTORY) != directory or info.attributes & REPARSE_POINT
                or not (info.index_high or info.index_low) or (not directory and info.links != 1)):
            raise OSError("literal Open lease did not acquire an ordinary filesystem object")
        return f"{info.volume:08x}:{info.index_high:08x}{info.index_low:08x}"

    def _close_handle(self, handle):
        if not self._close(handle):
            raise ctypes.WinError(ctypes.get_last_error())

    def provision(self, marker, receipt):
        root = self._open(str(self.path.parent.parent), READ_ATTRIBUTES | TRAVERSE, SHARE_READ | SHARE_WRITE,
                          None, 3, 0x02000000 | OPEN_REPARSE_POINT, None)
        if root in (None, ctypes.c_void_p(-1).value):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            self._identity(root, directory=True)
            self.parent = self._create_relative(root, self.path.parent.name, READ_ATTRIBUTES | TRAVERSE, DIRECTORY_FILE)
            receipt["parentIdentity"] = self._identity(self.parent, directory=True)
            self.file = self._create_relative(self.parent, self.path.name, 0xc0000000, NON_DIRECTORY_FILE)
            receipt["fileIdentity"] = self._identity(self.file, directory=False)
            written = wintypes.DWORD()
            if not self._write(self.file, marker, len(marker), ctypes.byref(written), None):
                raise ctypes.WinError(ctypes.get_last_error())
            if written.value != len(marker):
                raise OSError("literal Open lease wrote only part of its marker")
            if not self._flush(self.file):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            self._close_handle(root)

    def retire(self, status, receipt):
        deadline = time.monotonic() + 3
        order, errors = [], []

        def observe_close(kind, handle, path):
            try:
                self._close_handle(handle)
                order.append(kind)
                observed = status(path)
                while observed is not None and time.monotonic() < deadline:
                    time.sleep(0.05)
                    observed = status(path)
                receipt[kind + "After"] = observed
                if observed is not None:
                    errors.append(f"{kind} still exists after closing the original lease handle")
            except OSError as error:
                errors.append(f"{kind}: {error}")

        # The original parent stays pinned without delete sharing during child readback.
        # Once released, never inspect a descendant through its former name.
        if self.file is not None:
            observe_close("file", self.file, self.path)
        observe_close("parent", self.parent, self.path.parent)
        receipt["closeOrder"] = order
        if errors:
            receipt["readbackError"] = "; ".join(errors)
