"""Observe a frozen Avalonia fallback selector without invoking or moving input."""

import ctypes
import json
import os
import re
import sys
from ctypes import wintypes
from importlib import import_module
from importlib.metadata import version
from pathlib import Path
from runpy import run_path
from site import addsitedir


SELECTORS = (
    {"automation_id": "PatternInvoke"},
    {"name": "Pattern action"},
    {"name": "Pattern action", "control_type": "Button", "root_id": "PatternGroup"},
)
DATE_TIME_FILE_TIME_OFFSET = 504_911_232_000_000_000


def require(condition, message):
    if not condition:
        raise ValueError(message)


def require_reference_site(path):
    env = os.environ
    require(sys.flags.isolated and sys.flags.no_site and sys.platform == "win32" and env.get("GITHUB_ACTIONS") == "true" and
            env.get("RUNNER_ENVIRONMENT") == "github-hosted" and env.get("RUNNER_OS") == "Windows" and
            env.get("RUNNER_ARCH") == "X64" and env.get("GITHUB_REPOSITORY") == "thebtf/netcoredbg-mcp" and
            re.fullmatch(r"[0-9a-f]{40}", env.get("GITHUB_SHA", "")), "isolated hosted Windows required")
    run, attempt = (int(env[key]) for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"))
    require(run > 0 and attempt > 0, "invalid hosted run identity")
    scratch = Path(env["RUNNER_TEMP"]).resolve(strict=True) / f"native-replacement-{run}-{attempt}"
    match env.get("PARITY_CARD"):
        case "NCD-030":
            install = "installed-read"
        case "NCD-006" if env.get("CANDIDATE_SCOPE") == "candidate-assembled":
            admission = run_path(str(Path(__file__).with_name("native_ui_assembly_admission.py")))
            admission["require_assembly"](env)
            install = "installed-ui-qualification"
        case "NCD-006" if env.get("PARITY_MODE") == "qualification" and (
            (not env.get("CANDIDATE_SCOPE") and env.get("PARITY_DISPATCH_MODE") == "qualification"
             and env.get("PARITY_RUN_TITLE") == "Native replacement / NCD-006") or (
                env.get("PARITY_DISPATCH_MODE") == env.get("CANDIDATE_MODE") == "diagnostic"
                and env.get("CANDIDATE_SCOPE") == "candidate-ui" and attempt == 1
                and env.get("PARITY_RUN_TITLE") == "Candidate diagnostic / candidate-ui / windows-x64"
                and re.fullmatch(r"[1-9][0-9]*/[1-9][0-9]*", env.get("CANDIDATE_RUN", ""))
            )
        ):
            install = "installed-ui-qualification"
        case _:
            raise ValueError("not an admitted provider witness route")
    site = Path(path).resolve(strict=True)
    require(Path(env["PARITY_SCRATCH"]).resolve(strict=True) == scratch and
            site == scratch / install / "released/env/Lib/site-packages" and site.is_dir(),
            "not the hash-locked reference installation of this run")
    return site


def require_birth(kernel, process, started):
    creation, exit_time, kernel_time, user_time = (wintypes.FILETIME() for _ in range(4))
    require(kernel.WaitForSingleObject(process, 0) == 258 and
            kernel.GetProcessTimes(process, *(ctypes.byref(t) for t in (creation, exit_time, kernel_time, user_time))),
            "the original fixture is not live")
    ticks = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
    require(str(ticks + DATE_TIME_FILE_TIME_OFFSET) == started, "the original fixture birth changed")


def resolve(app, selector, pid, hwnd, ButtonWrapper):
    def runtime(element):
        return list(element.element_info.element.GetRuntimeId())

    def owned(wrapper):
        require(wrapper.element_info.process_id == pid, "foreign provider element")
        return wrapper

    top = app.top_window()
    window = owned(top.wrapper_object())
    require(window.handle == hwnd and window.window_text() == "Discovery Main", "reference did not resolve the original window")
    root_id = runtime(window)
    scope_id = None
    if "root_id" in selector:
        top = top.child_window(auto_id=selector["root_id"])
        scope_id = runtime(owned(top.wrapper_object()))
    fields = {"automation_id": "auto_id", "name": "title", "control_type": "control_type"}
    criteria = {fields[key]: value for key, value in selector.items() if key in fields}
    # WindowSpecification resolves to exactly one matching control or raises. Use the
    # same resolver as the frozen reference, including its actual wrapper selection.
    button = owned(top.child_window(**criteria).wrapper_object())
    info = button.element_info
    require(type(button) is ButtonWrapper and info.control_type == "Button" and
            info.automation_id == "PatternInvoke" and info.name == "Pattern action" and
            button.is_enabled() and button.iface_invoke is not None, "reference did not resolve the enabled provider-only button")
    identity = runtime(button)
    require(root_id and identity and (scope_id or "root_id" not in selector), "missing UIA runtime identity")
    return {"rootRuntimeId": root_id, "scopeRuntimeId": scope_id, "matchCount": 1,
            "receiver": {"pid": pid, "automationId": info.automation_id, "name": info.name,
                         "controlType": info.control_type, "wrapper": type(button).__name__,
                         "runtimeId": identity, "enabled": True, "hasPattern": True}}


def main():
    path, pid, started, hwnd, arguments = sys.argv[1:]
    site = require_reference_site(path)
    pid, hwnd = int(pid), int(hwnd)
    selector = json.loads(arguments)
    require(pid > 0 and hwnd > 0 and re.fullmatch(r"[0-9]{1,19}", started) and selector in SELECTORS,
            "not an admitted exact fallback selector")
    addsitedir(str(site))
    setattr(sys, "coinit_flags", 0)
    pywinauto = import_module("pywinauto")
    controls = import_module("pywinauto.controls.uia_controls")
    installed = version("pywinauto")
    require(installed == "0.6.9" and version("pywin32") == "311", "unexpected installed UIA reference versions")
    for module in (pywinauto, import_module("win32api")):
        origin = module.__file__
        require(isinstance(origin, str) and Path(origin).resolve().is_relative_to(site),
                "UIA reference dependency loaded outside the hash-locked site")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    kernel.GetProcessTimes.restype = wintypes.BOOL
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    process = kernel.OpenProcess(0x00101000, False, pid)  # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
    require(process, "cannot retain the fixture process identity")
    try:
        require_birth(kernel, process, started)
        app = pywinauto.Application(backend="uia").connect(process=pid, timeout=3)
        result = resolve(app, selector, pid, hwnd, controls.ButtonWrapper)
        require(result == resolve(app, selector, pid, hwnd, controls.ButtonWrapper), "the original root or button identity changed")
        require_birth(kernel, process, started)
    finally:
        kernel.CloseHandle(process)
    print(json.dumps({"pid": pid, "started": started, "hwnd": str(hwnd), "readerPid": os.getpid(),
                      "pywinauto": installed, "selector": selector, **result}))


if __name__ == "__main__":
    main()
