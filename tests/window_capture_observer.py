"""Physical window and repaint observers for owned Windows capture fixtures."""

from __future__ import annotations

import ctypes

CALIBRATION_RGB = (18, 192, 222)


def _enable_per_monitor_dpi_coordinates() -> None:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    set_context = user32.SetThreadDpiAwarenessContext
    set_context.argtypes = [ctypes.c_void_p]
    set_context.restype = ctypes.c_void_p
    previous = set_context(ctypes.c_void_p(-4))
    assert previous, f"SetThreadDpiAwarenessContext failed: {ctypes.get_last_error()}"


def _physical_window_for_process(
    process_id: int, title: str | None = None, *, visible: bool = True
) -> tuple[int, int, int]:
    user32 = ctypes.WinDLL("user32", use_last_error=True)

    class Rect(ctypes.Structure):
        _fields_ = [
            ("left", ctypes.c_long),
            ("top", ctypes.c_long),
            ("right", ctypes.c_long),
            ("bottom", ctypes.c_long),
        ]

    enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    enum_windows = user32.EnumWindows
    enum_windows.argtypes = [enum_proc, ctypes.c_void_p]
    enum_windows.restype = ctypes.c_bool
    get_pid = user32.GetWindowThreadProcessId
    get_pid.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    get_pid.restype = ctypes.c_ulong
    get_rect = user32.GetWindowRect
    get_rect.argtypes = [ctypes.c_void_p, ctypes.POINTER(Rect)]
    get_rect.restype = ctypes.c_bool
    is_visible = user32.IsWindowVisible
    is_visible.argtypes = [ctypes.c_void_p]
    is_visible.restype = ctypes.c_bool
    get_text_length = user32.GetWindowTextLengthW
    get_text_length.argtypes = [ctypes.c_void_p]
    get_text_length.restype = ctypes.c_int
    get_text = user32.GetWindowTextW
    get_text.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
    get_text.restype = ctypes.c_int

    candidates: list[tuple[int, int, int, int]] = []

    @enum_proc
    def collect(hwnd: int, _lparam: int) -> bool:
        owner = ctypes.c_ulong()
        get_pid(hwnd, ctypes.byref(owner))
        if owner.value != process_id or (visible and not is_visible(hwnd)):
            return True
        if title is not None:
            length = get_text_length(hwnd)
            buffer = ctypes.create_unicode_buffer(length + 1)
            get_text(hwnd, buffer, len(buffer))
            if buffer.value != title:
                return True
        rect = Rect()
        if not get_rect(hwnd, ctypes.byref(rect)):
            return True
        width = rect.right - rect.left
        height = rect.bottom - rect.top
        if width > 0 and height > 0:
            candidates.append((width * height, int(hwnd), width, height))
        return True

    assert enum_windows(collect, None), f"EnumWindows failed: {ctypes.get_last_error()}"
    assert candidates, f"no visible top-level HWND for PID {process_id}"
    _, hwnd, width, height = max(candidates)
    return hwnd, width, height


def _foreground_hwnd() -> int:
    read = ctypes.WinDLL("user32", use_last_error=True).GetForegroundWindow
    read.argtypes = []
    read.restype = ctypes.c_void_p
    hwnd = read()
    assert hwnd, f"GetForegroundWindow failed: {ctypes.get_last_error()}"
    return int(hwnd)


def _repaint_compositor_marker(hwnd: int, process_id: int, state: int) -> tuple[int, int]:
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    owner = wintypes.DWORD()
    assert user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(owner))
    assert owner.value == process_id, "calibration HWND no longer belongs to the owned fixture"
    send = user32.SendMessageTimeoutW
    send.argtypes = (
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_size_t),
    )
    send.restype = wintypes.LPARAM
    acknowledgement = ctypes.c_size_t()
    assert send(hwnd, 0x802A, state, 0, 3, 1000, ctypes.byref(acknowledgement))
    assert acknowledgement.value == 1, "fixture did not repaint its calibration marker"
    client_point = wintypes.POINT(35, 35)
    assert user32.ClientToScreen(wintypes.HWND(hwnd), ctypes.byref(client_point))
    bounds = wintypes.RECT()
    dwm = ctypes.WinDLL("dwmapi")
    assert (
        dwm.DwmGetWindowAttribute(
            wintypes.HWND(hwnd), 9, ctypes.byref(bounds), ctypes.sizeof(bounds)
        )
        == 0
    )
    assert bounds.right > bounds.left and bounds.bottom > bounds.top
    return client_point.x - bounds.left, client_point.y - bounds.top
