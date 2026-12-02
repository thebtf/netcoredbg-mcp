"""Built-wheel MCP proof for bridge-owned typed BitBlt fallback recovery."""

from __future__ import annotations

import asyncio
import base64
import ctypes
import hashlib
import io
import json
import os
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import psutil
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import CallToolResult, ImageContent, TextContent
from PIL import Image

POLL_DEADLINE_SECONDS = 15.0
POLL_INTERVAL_SECONDS = 0.2
CALIBRATION_RGB = (18, 192, 222)
STRICT_FIELDS = frozenset({"expected_hwnd", "expected_physical_width", "expected_physical_height"})
EXPECTED_PROTOCOL_VERSION = "2025-11-25"
EXPECTED_TOOL_COUNT = 135


def _environment(name: str) -> str:
    value = os.environ.get(name)
    assert value, f"missing required environment variable: {name}"
    return value


def _select_cases(
    cases: tuple[tuple[Any, ...], ...],
) -> tuple[tuple[Any, ...], ...]:
    selection = os.environ.get("NETCOREDBG_TYPED_BITBLT_CASES")
    if selection is None:
        return cases

    requested = tuple(name.strip() for name in selection.split(","))
    assert requested and all(requested), (
        "NETCOREDBG_TYPED_BITBLT_CASES must select at least one named case"
    )
    assert len(set(requested)) == len(requested), (
        "NETCOREDBG_TYPED_BITBLT_CASES must not select a case more than once"
    )
    known = {case[0] for case in cases}
    unknown = set(requested) - known
    assert not unknown, (
        f"NETCOREDBG_TYPED_BITBLT_CASES contains unknown case names: {', '.join(sorted(unknown))}"
    )
    return tuple(case for case in cases if case[0] in requested)


def _payload(result: CallToolResult) -> dict[str, Any]:
    assert result.isError is False, f"tools/call isError must be explicit false: {result}"
    assert result.structuredContent is None, (
        f"tools/call must use text content without structuredContent: {result}"
    )
    texts = [content for content in result.content if isinstance(content, TextContent)]
    assert texts, f"tool call returned no text content: {result}"
    payload = json.loads(texts[-1].text)
    assert isinstance(payload, dict), f"tool call returned non-object JSON: {payload!r}"
    return payload


async def _call(session: ClientSession, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return _payload(await session.call_tool(name, arguments))


async def _stop_then_force_cleanup(session: ClientSession, launched: bool) -> dict[str, Any]:
    try:
        if launched:
            await _call(session, "stop_debug", {})
    finally:
        cleanup = _data(await _call(session, "cleanup_processes", {"force": True}))
    return cleanup


async def _prove_post_cleanup_liveness(
    cleanup: dict[str, Any], processes: list[dict[str, int | str]]
) -> dict[str, Any]:
    deadline = time.monotonic() + POLL_DEADLINE_SECONDS
    while True:
        liveness: list[dict[str, int | str | bool]] = []
        for process in processes:
            role = process["role"]
            pid = process["pid"]
            assert isinstance(role, str), process
            assert type(pid) is int and pid > 0, process
            liveness.append({"role": role, "pid": pid, "alive": psutil.pid_exists(pid)})
        alive = [process for process in liveness if process["alive"]]
        if not alive:
            return {
                "terminated": cleanup.get("terminated"),
                "post_cleanup_liveness": liveness,
            }
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AssertionError(f"post-cleanup liveness remains true: {alive}")
        await asyncio.sleep(min(POLL_INTERVAL_SECONDS, remaining))


def _data(payload: dict[str, Any]) -> dict[str, Any]:
    assert "error" not in payload, payload
    data = payload.get("data")
    assert isinstance(data, dict), payload
    return data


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
    hwnd = int(ctypes.WinDLL("user32", use_last_error=True).GetForegroundWindow())
    assert hwnd != 0, f"GetForegroundWindow failed: {ctypes.get_last_error()}"
    return hwnd


async def _wait_for_ui(session: ClientSession, *, compact: bool = False) -> dict[str, Any]:
    deadline = asyncio.get_running_loop().time() + POLL_DEADLINE_SECONDS
    last: dict[str, Any] | None = None
    while True:
        if compact:
            last = _core_payload(
                await session.call_tool("ui_get_window_tree", {"max_depth": 1, "max_children": 5}),
                "ui_get_window_tree",
            )
        else:
            last = await _call(session, "ui_get_window_tree", {"max_depth": 1, "max_children": 5})
        data = last.get("data")
        if isinstance(data, dict) and data.get("count", 0) > 0:
            return data
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise AssertionError(
                "fixture discovery deadline" if compact else f"fixture discovery deadline: {last}"
            )
        await asyncio.sleep(min(POLL_INTERVAL_SECONDS, remaining))


async def _activate_capture_fixture(
    session: ClientSession, target: psutil.Process, hwnd: int, title: str | None
) -> None:
    activation = _data(await _call(session, "ui_bring_to_front", {}))
    for _ in range(3):
        if activation.get("activated") is True:
            break
        foreground_hwnd = activation.get("foreground", {}).get("hwnd")
        if foreground_hwnd is not None and activation.get("foreground_matches_target") is not True:
            break
        await asyncio.sleep(0.25)
        census = _data(await _call(session, "cleanup_processes", {"force": False}))
        live_debuggees = [
            entry.get("pid") for entry in census.get("processes", [])
            if entry.get("role") == "debuggee" and entry.get("alive") is True
        ]
        assert live_debuggees == [target.pid] and target.is_running(), census
        current_hwnd, _, _ = _physical_window_for_process(target.pid, title)
        assert current_hwnd == hwnd, (hwnd, current_hwnd)
        activation = _data(await _call(session, "ui_bring_to_front", {}))
    assert activation.get("activated") is True, activation
    assert activation.get("stealth_mode") is False, activation


def _bridge_processes(processes: Iterable[object]) -> list[dict[str, Any]]:
    return [
        process
        for process in processes
        if isinstance(process, dict)
        and process.get("role") == "flaui_bridge"
        and process.get("alive") is True
    ]


def _assert_no_persistence(case_root: Path, response: dict[str, Any]) -> None:
    assert not {"raw_path", "crop_path", "hd_path"}.intersection(response), response
    assert list(case_root.glob("mcp-netcoredbg-*")) == [], list(case_root.iterdir())


def _trace(trace_path: Path) -> list[str]:
    if not trace_path.exists():
        return []
    return [line for line in trace_path.read_text(encoding="utf-8").splitlines() if line]


def _assert_bridge_artifact_identity(
    identity: object,
    expected_path: Path,
    expected_sha256: str,
    *,
    response: dict[str, Any],
) -> dict[str, Any]:
    assert isinstance(identity, dict), response
    actual_path = Path(str(identity.get("path"))).resolve()
    assert actual_path == expected_path.resolve(), (actual_path, expected_path, response)
    assert identity.get("sha256") == expected_sha256, response
    return {"path": str(actual_path), "sha256": expected_sha256}


def _assert_host_identity(
    trace_path: Path,
    *,
    source_identity: str,
    host_library: Path,
    host_library_sha256: str,
    bridge_library: Path,
    bridge_library_sha256: str,
) -> dict[str, Any]:
    identity_path = Path(f"{trace_path}.identity.json")
    identity = json.loads(identity_path.read_text(encoding="utf-8"))
    assert isinstance(identity, dict), identity
    assert identity.get("source_identity") == source_identity, identity
    return {
        "source_identity": source_identity,
        "host_assembly": _assert_bridge_artifact_identity(
            identity.get("host_assembly"),
            host_library,
            host_library_sha256,
            response=identity,
        ),
        "bridge_assembly": _assert_bridge_artifact_identity(
            identity.get("bridge_assembly"),
            bridge_library,
            bridge_library_sha256,
            response=identity,
        ),
    }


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


async def _exercise_compositor(
    session: ClientSession,
    *,
    case: str,
    hwnd: int,
    process_id: int,
    window_size: tuple[int, int],
    case_root: Path,
) -> dict[str, Any]:
    arguments: dict[str, Any] = {"evidence": True, "format": "png", "compositor_fallback": True}
    if case == "compositor_size_mismatch":
        arguments.update(
            expected_hwnd=hwnd,
            expected_physical_width=1,
            expected_physical_height=1,
        )
    if case != "compositor_decorated":
        result = await session.call_tool("ui_take_screenshot", arguments)
        response = _payload(result)
        _assert_no_persistence(case_root, response)
        images = [part for part in result.content if isinstance(part, ImageContent)]
        if case == "compositor_size_mismatch":
            assert response.get("target_comparability", {}).get("status") == "MISMATCH", response
            assert len(images) == 1, response
        else:
            assert "error" in response and not images, response
        return {"code": response.get("code"), "preview": bool(images)}

    frames = []
    raw_paths = []
    for state, expected_color in enumerate((CALIBRATION_RGB, (222, 18, 192))):
        marker = _repaint_compositor_marker(hwnd, process_id, state)
        result = await session.call_tool("ui_take_screenshot", arguments)
        response = _payload(result)
        assert response.get("method") == "WindowsGraphicsCapture", response
        assert response.get("evidence_grade") == "compositor_window_raster", response
        assert response.get("hwnd") == hwnd and response.get("process_id") == process_id, response
        assert response.get("alternate_attempts") == 1, response
        raw_path = Path(response["raw_path"]).resolve()
        assert raw_path.is_relative_to(case_root.resolve()), raw_path
        raw_paths.append(raw_path)
        raw = raw_path.read_bytes()
        images = [part for part in result.content if isinstance(part, ImageContent)]
        assert len(images) == 1
        inline = base64.b64decode(images[0].data, validate=True)
        with Image.open(io.BytesIO(raw)) as raster, Image.open(io.BytesIO(inline)) as preview:
            assert raster.size != window_size, (raster.size, window_size)
            assert raster.convert("RGB").getpixel(marker) == expected_color, (raster.size, marker)
            preview_point = (
                marker[0] * preview.width // raster.width,
                marker[1] * preview.height // raster.height,
            )
            preview_color = preview.convert("RGB").getpixel(preview_point)
            assert isinstance(preview_color, tuple)
            assert all(
                abs(actual - expected) <= 12
                for actual, expected in zip(preview_color, expected_color, strict=True)
            ), (preview_point, preview_color, expected_color)
            frames.append(
                {
                    "raster": raster.size,
                    "marker": marker,
                    "frame_time_ticks": response["compositor"]["frame_time_ticks"],
                    "process_identity": response["compositor"]["process_identity"],
                    "sha256": hashlib.sha256(raw).hexdigest(),
                }
            )
    assert frames[0]["sha256"] != frames[1]["sha256"]
    assert frames[0]["process_identity"] == frames[1]["process_identity"]
    assert 0 < frames[0]["frame_time_ticks"] < frames[1]["frame_time_ticks"]
    return {"window_size": window_size, "frames": frames, "raw_paths": raw_paths}


async def _run_case(
    *,
    name: str,
    consumer_cli: str,
    fixture_root: Path,
    fixture_program: Path,
    bridge_path: Path,
    bridge_sha256: str,
    bridge_identity_path: Path,
    bridge_identity_sha256: str,
    host_library: Path,
    host_library_sha256: str,
    source_identity: str,
    case_root: Path,
    trace_path: Path | None,
    fixture_env: dict[str, str],
    expected: str,
) -> dict[str, Any]:
    server_env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("NETCOREDBG_TEST_", "NETCOREDBG_TYPED_BITBLT_"))
    }
    server_env.update(
        {
            "FLAUI_BRIDGE_PATH": str(bridge_path),
            "NETCOREDBG_TYPED_BITBLT_SOURCE_SHA256": source_identity,
            "TMPDIR": str(case_root),
            "TEMP": str(case_root),
            "TMP": str(case_root),
        }
    )
    if trace_path is not None:
        server_env["NETCOREDBG_TYPED_BITBLT_TRACE_FILE"] = str(trace_path)
    server_env.update(fixture_env)
    params = StdioServerParameters(
        command=consumer_cli,
        args=["--project-from-cwd"],
        cwd=str(fixture_root),
        env=server_env,
    )
    evidence: dict[str, Any] = {"case": name}
    launched = False
    raw_path: Path | None = None
    spawned_processes: list[dict[str, int | str]] = []

    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            try:
                initialized = await session.initialize()
                assert initialized.protocolVersion == EXPECTED_PROTOCOL_VERSION, initialized
                assert initialized.serverInfo.name == "netcoredbg-mcp", initialized
                assert initialized.capabilities.tools is not None, initialized
                assert initialized.capabilities.tools.listChanged is not True, initialized

                tools = await session.list_tools()
                assert len(tools.tools) == EXPECTED_TOOL_COUNT, tools
                screenshot_tool = next(
                    (tool for tool in tools.tools if tool.name == "ui_take_screenshot"), None
                )
                assert screenshot_tool is not None, "installed server omitted ui_take_screenshot"
                assert screenshot_tool.inputSchema.get("type") == "object", (
                    screenshot_tool.inputSchema
                )
                properties = screenshot_tool.inputSchema.get("properties", {})
                assert STRICT_FIELDS.issubset(properties), screenshot_tool.inputSchema
                assert all(
                    {entry.get("type") for entry in properties[field].get("anyOf", [])}
                    == {"integer", "null"}
                    for field in STRICT_FIELDS
                ), screenshot_tool.inputSchema

                launch = _data(
                    await _call(
                        session,
                        "start_debug",
                        {
                            "program": str(fixture_program),
                            "cwd": str(fixture_root),
                            "env": fixture_env,
                            "pre_build": False,
                            "stealth_mode": True,
                        },
                    )
                )
                assert launch.get("success") is True, launch
                launched = True
                status = _data(await _call(session, "cleanup_processes", {"force": False}))
                debuggees = [
                    process
                    for process in status.get("processes", [])
                    if isinstance(process, dict)
                    and process.get("role") == "debuggee"
                    and process.get("alive") is True
                ]
                assert len(debuggees) == 1, status
                process_id = debuggees[0].get("pid")
                assert type(process_id) is int and process_id > 0, status
                owned_fixture = psutil.Process(process_id)
                spawned_processes = [{"role": "debuggee", "pid": process_id}]
                await _wait_for_ui(session)
                calibration_title = "WPF Smoke Capture Calibration"
                if fixture_env.get("NETCOREDBG_TEST_CAPTURE_CALIBRATION"):
                    switched = _data(
                        await _call(session, "ui_switch_window", {"name": calibration_title})
                    )
                    assert switched.get("switched") is True, switched
                target_title = (
                    calibration_title
                    if fixture_env.get("NETCOREDBG_TEST_CAPTURE_CALIBRATION")
                    else None
                )
                hwnd, width, height = _physical_window_for_process(process_id, target_title)
                if expected in {"ordinary_fallback", "ordinary_final_black"}:
                    await _activate_capture_fixture(session, owned_fixture, hwnd, target_title)
                compositor_case = expected.startswith("compositor_")
                foreground_before = None if compositor_case else _foreground_hwnd()
                expected_hwnd = hwnd
                selected_width, selected_height = width, height
                if expected == "target_mismatch":
                    expected_hwnd, selected_width, selected_height = _physical_window_for_process(
                        process_id, "WPF Smoke Test", visible=False
                    )
                    assert expected_hwnd != hwnd, (expected_hwnd, hwnd)
                    assert (selected_width, selected_height) != (width, height)
                expected_width = width - 1 if expected == "dimension_mismatch" else width
                expected_height = height
                screenshot_arguments: dict[str, Any] = {
                    "evidence": True,
                    "format": "png",
                }
                if expected not in {"ordinary_fallback", "ordinary_final_black"}:
                    screenshot_arguments.update(
                        {
                            "expected_hwnd": expected_hwnd,
                            "expected_physical_width": expected_width,
                            "expected_physical_height": expected_height,
                        }
                    )
                if compositor_case:
                    evidence["compositor_result"] = await _exercise_compositor(
                        session,
                        case=expected,
                        hwnd=hwnd,
                        process_id=process_id,
                        window_size=(width, height),
                        case_root=case_root,
                    )
                    response = {}
                else:
                    response = await _call(session, "ui_take_screenshot", screenshot_arguments)

                if expected in {"control", "fallback", "ordinary_fallback"}:
                    _assert_bridge_artifact_identity(
                        response.get("bridge_assembly"),
                        bridge_identity_path,
                        bridge_identity_sha256,
                        response=response,
                    )
                if expected == "control":
                    metadata = response
                    assert metadata.get("evidence_grade") == "lossless_raster", metadata
                    assert metadata.get("method") == "PrintWindow", metadata
                    assert metadata.get("physical_target", {}).get("status") == "matched", metadata
                    raw_path = Path(str(metadata["raw_path"]))
                    with Image.open(raw_path) as image:
                        assert CALIBRATION_RGB in set(image.convert("RGB").getdata()), metadata
                elif expected in {"fallback", "ordinary_fallback"}:
                    metadata = response
                    assert metadata.get("evidence_grade") == "typed_bitblt_fallback", metadata
                    assert metadata.get("method") == "BitBlt", metadata
                    assert metadata.get("fallback_reason") == "probable_black_printwindow", metadata
                    assert metadata.get("alternate_attempts") == 1, metadata
                    assert metadata.get("hwnd") == hwnd, metadata
                    assert metadata.get("process_id") == process_id, metadata
                    assert type(metadata.get("dpi")) is int and metadata["dpi"] > 0, metadata
                    assert metadata.get("client_rect", {}).get("right") > metadata.get(
                        "client_rect", {}
                    ).get("left", 0), metadata
                    assert (
                        metadata.get("window_bounds", {}).get("right")
                        - metadata.get("window_bounds", {}).get("left", 0)
                        == width
                    ), metadata
                    assert metadata.get("capture_stability", {}).get("before") == metadata.get(
                        "capture_stability", {}
                    ).get("after"), metadata
                    foreground = metadata.get("foreground", {})
                    assert foreground.get("activation", {}).get("verified") is True, foreground
                    assert foreground.get("restoration", {}).get("verified") is True, foreground
                    assert foreground.get("restoration", {}).get("process_id") > 0, foreground
                    assert (
                        foreground.get("restoration", {}).get("foreground_hwnd")
                        == foreground_before
                    )
                    assert _foreground_hwnd() == foreground_before, foreground
                    if expected == "ordinary_fallback":
                        assert metadata.get("target_comparability") == {"status": "UNASSERTED"}, (
                            metadata
                        )
                    else:
                        assert (
                            metadata.get("target_comparability", {}).get("status") == "MATCHED"
                        ), metadata
                    raw_path = Path(str(metadata["raw_path"]))
                    raw = raw_path.read_bytes()
                    assert hashlib.sha256(raw).hexdigest() == metadata.get("raw_sha256"), metadata
                    with Image.open(raw_path) as image:
                        assert CALIBRATION_RGB in set(image.convert("RGB").getdata()), metadata
                elif expected in {"target_mismatch", "dimension_mismatch"}:
                    expected_mismatch_fields = [
                        field
                        for field, requested, selected in (
                            ("width", expected_width, selected_width),
                            ("height", expected_height, selected_height),
                        )
                        if requested != selected
                    ]
                    actual = response.get("target_comparability", {}).get("actual", {})
                    assert (actual.get("hwnd"), actual.get("width"), actual.get("height")) == (
                        expected_hwnd,
                        selected_width,
                        selected_height,
                    ), response
                    assert response.get("target_comparability", {}).get("status") == "MISMATCH", (
                        response
                    )
                    assert response.get("target_comparability", {}).get("code") == (
                        "PHYSICAL_CAPTURE_MISMATCH"
                    ), response
                    assert response.get("target_comparability", {}).get("mismatch_fields") == (
                        expected_mismatch_fields
                    ), response
                    assert response.get("physical_target", {}).get("status") == "mismatch", response
                    _assert_no_persistence(case_root, response)
                elif expected in {"final_black", "ordinary_final_black"}:
                    assert response.get("classification") == "PROBABLE_BLACK_FRAME", response
                    _assert_no_persistence(case_root, response)
                    if expected == "ordinary_final_black":
                        diagnostics = response.get("data", {}).get("capture_diagnostics", {})
                        assert diagnostics.get("producer") == "flaui_bridge", response
                        assert diagnostics.get("capture_method") == "BitBlt", response
                        assert diagnostics.get("hwnd") == hwnd, response
                        assert diagnostics.get("process_id") == process_id, response
                        assert type(diagnostics.get("dpi")) is int and diagnostics["dpi"] > 0, (
                            response
                        )
                        assert diagnostics.get("primary_analysis", {}).get("classification") == (
                            "PROBABLE_BLACK_FRAME"
                        ), response
                        assert (
                            diagnostics.get("fallback_analysis", {}).get("probable_black") is True
                        ), response
                        assert (
                            diagnostics.get("foreground", {}).get("restoration", {}).get("verified")
                            is True
                        ), response
                elif not compositor_case:
                    assert response.get("code") == "PHYSICAL_CAPTURE_PROVENANCE_UNAVAILABLE", (
                        response
                    )
                    _assert_no_persistence(case_root, response)

                status = _data(await _call(session, "cleanup_processes", {"force": False}))
                bridges = _bridge_processes(status.get("processes", []))
                assert len(bridges) == 1, status
                bridge_pid = bridges[0].get("pid")
                assert type(bridge_pid) is int and bridge_pid > 0, status
                spawned_processes.append({"role": "flaui_bridge", "pid": bridge_pid})
                actual_bridge = Path(psutil.Process(bridge_pid).exe()).resolve()
                assert actual_bridge == bridge_path.resolve(), (actual_bridge, bridge_path)
                assert hashlib.sha256(actual_bridge.read_bytes()).hexdigest() == bridge_sha256
                evidence.update(
                    {
                        "target": {
                            "pid": process_id,
                            "hwnd": hwnd,
                            "width": width,
                            "height": height,
                            "expected_hwnd": expected_hwnd,
                            "expected_width": expected_width,
                            "expected_height": expected_height,
                        },
                        "bridge_sha256": bridge_sha256,
                        "response_kind": expected,
                    }
                )
                if trace_path is not None:
                    evidence["host_identity"] = _assert_host_identity(
                        trace_path,
                        source_identity=source_identity,
                        host_library=host_library,
                        host_library_sha256=host_library_sha256,
                        bridge_library=bridge_identity_path,
                        bridge_library_sha256=bridge_identity_sha256,
                    )
            finally:
                cleanup = await _stop_then_force_cleanup(session, launched)
                evidence["cleanup"] = await _prove_post_cleanup_liveness(
                    cleanup, spawned_processes if launched else []
                )

    if raw_path is not None:
        assert not raw_path.exists(), f"session cleanup retained raw evidence: {raw_path}"
    if expected.startswith("compositor_"):
        for image_path in evidence["compositor_result"].pop("raw_paths", []):
            assert not image_path.exists(), f"session cleanup retained WGC evidence: {image_path}"
    if trace_path is not None:
        evidence["trace"] = _trace(trace_path)
    return evidence


def _core_payload(result: CallToolResult, name: str) -> dict[str, Any]:
    # Keep invalid wire responses out of stdout: ImageContent may contain megabytes.
    try:
        payload = _payload(result)
    except (AssertionError, ValueError):
        raise AssertionError(f"{name}: invalid installed tools/call response") from None
    assert "error" not in payload, f"{name}: {str(payload.get('error'))[:400]}"
    return payload


def _core_screenshot(result: CallToolResult, case_root: Path) -> dict[str, Any]:
    metadata = _core_payload(result, "ui_take_screenshot")
    images = [part for part in result.content if isinstance(part, ImageContent)]
    assert len(images) == 1, "ui_take_screenshot must return exactly one image"
    assert images[0].mimeType == "image/webp", "screenshot preview must be WebP"
    image_bytes = base64.b64decode(images[0].data, validate=True)
    with Image.open(io.BytesIO(image_bytes)) as image:
        image.load()
        width, height = image.size
        assert image.format == "WEBP" and width > 0 and height > 0, "invalid screenshot image"
    assert metadata.get("preview_width") == width, "screenshot width disagrees with metadata"
    assert metadata.get("width", 0) > 0 and metadata.get("height", 0) > 0, "missing HD dimensions"
    image_path = case_root / "capture.webp"
    image_path.write_bytes(image_bytes)
    return {
        "path": str(image_path),
        "sha256": hashlib.sha256(image_bytes).hexdigest(),
        "width": width,
        "height": height,
        "session_hd_path": metadata.get("hd_path"),
    }


def _verify_core_bridge() -> tuple[Path, str]:
    bridge = Path(_environment("NETCOREDBG_TYPED_BITBLT_PRODUCTION_BRIDGE_PATH"))
    digest = _environment("NETCOREDBG_TYPED_BITBLT_PRODUCTION_BRIDGE_SHA256")
    assert hashlib.sha256(bridge.read_bytes()).hexdigest() == digest, (
        "production bridge digest changed"
    )
    return bridge, digest


async def _run_core_case(
    *,
    framework: str,
    consumer_cli: str,
    fixture_program: Path,
    bridge_path: Path,
    bridge_sha256: str,
    case_root: Path,
    evidence: dict[str, Any],
) -> None:
    fixture_name = "WpfSmokeApp" if framework == "WPF" else "AvaloniaSmokeApp"
    fixture_root = Path(__file__).resolve().parent / "fixtures" / fixture_name
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("NETCOREDBG_TEST_", "NETCOREDBG_TYPED_BITBLT_"))
    }
    environment.update(
        {"FLAUI_BRIDGE_PATH": str(bridge_path), "TEMP": str(case_root), "TMP": str(case_root)}
    )
    params = StdioServerParameters(
        command=consumer_cli,
        args=["--project-from-cwd"],
        cwd=str(fixture_root),
        env=environment,
    )
    launched = False
    spawned: list[dict[str, int | str]] = []
    application: dict[str, Any] = {"framework": framework, "launches": 0, "terminated": False}
    evidence["application"] = application
    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:

            async def call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
                return _data(_core_payload(await session.call_tool(name, arguments), name))

            try:
                initialized = await session.initialize()
                assert initialized.protocolVersion == EXPECTED_PROTOCOL_VERSION, (
                    "unexpected MCP protocol"
                )
                assert initialized.serverInfo.name == "netcoredbg-mcp", (
                    "unexpected installed server"
                )
                tools = await session.list_tools()
                required = {
                    "start_debug",
                    "stop_debug",
                    "cleanup_processes",
                    "ui_get_window_tree",
                    "ui_read_text",
                    "ui_invoke",
                    "ui_take_screenshot",
                }
                assert len(tools.tools) == EXPECTED_TOOL_COUNT and required <= {
                    tool.name for tool in tools.tools
                }, "installed core tool inventory changed"
                launch = await call(
                    "start_debug",
                    {
                        "program": str(fixture_program),
                        "cwd": str(fixture_root),
                        "pre_build": False,
                        "stealth_mode": True,
                    },
                )
                assert launch.get("success") is True, "public start did not succeed"
                launched = True
                application["launches"] = 1
                status = await call("cleanup_processes", {"force": False})
                spawned = [
                    {"role": row["role"], "pid": row["pid"]}
                    for row in status.get("processes", [])
                    if row.get("alive") is True and row.get("role") in {"debuggee", "netcoredbg"}
                ]
                assert sorted(row["role"] for row in spawned) == ["debuggee", "netcoredbg"], (
                    "start must own one app and one debugger"
                )
                process_id = next(row["pid"] for row in spawned if row["role"] == "debuggee")
                assert type(process_id) is int and process_id > 0, "invalid debuggee PID"
                birth = psutil.Process(process_id).create_time()
                application.update({"pid": process_id, "birth": birth})
                windows = await _wait_for_ui(session, compact=True)
                assert windows.get("count", 0) > 0, "public discovery returned no target window"
                before = await call("ui_read_text", {"automation_id": "txtOutput"})
                before_text = before.get("text")
                assert isinstance(before_text, str) and before_text, (
                    "public read returned no initial text"
                )
                invoked = await call("ui_invoke", {"automation_id": "btnInvoke"})
                assert (
                    invoked.get("invoked") is True and invoked.get("method") == "InvokePattern"
                ), "public UIA invoke failed or used physical input"
                after = await call("ui_read_text", {"automation_id": "txtOutput"})
                assert after.get("text") == "Invoked 1x" and after["text"] != before_text, (
                    "invoke did not change fixture state exactly once"
                )
                evidence.update({"read": before_text, "invoke_state": after["text"]})
                evidence["screenshot"] = _core_screenshot(
                    await session.call_tool("ui_take_screenshot", {}), case_root
                )
                status = await call("cleanup_processes", {"force": False})
                bridges = _bridge_processes(status.get("processes", []))
                assert len(bridges) == 1, "core journey must use one real FlaUI bridge"
                bridge_pid = bridges[0]["pid"]
                assert type(bridge_pid) is int and bridge_pid > 0, "invalid bridge PID"
                actual_bridge = Path(psutil.Process(bridge_pid).exe()).resolve()
                assert (
                    actual_bridge == bridge_path.resolve()
                    and hashlib.sha256(actual_bridge.read_bytes()).hexdigest() == bridge_sha256
                ), "wrong production bridge bytes"
                spawned.append({"role": "flaui_bridge", "pid": bridge_pid})
                target = psutil.Process(process_id)
                assert target.is_running() and target.create_time() == birth, (
                    "original app exited or changed before stop"
                )
            finally:
                try:
                    if launched:
                        await call("stop_debug", {})
                finally:
                    cleanup = await call("cleanup_processes", {"force": True})
                    evidence["cleanup"] = await _prove_post_cleanup_liveness(cleanup, spawned)
                    application["terminated"] = any(
                        row["role"] == "debuggee" and not row["alive"]
                        for row in evidence["cleanup"]["post_cleanup_liveness"]
                    )
    hd_path = evidence["screenshot"]["session_hd_path"]
    assert hd_path is None or not Path(hd_path).exists(), (
        "session cleanup retained screenshot output"
    )
    evidence["status"] = "PASS"


async def _run_core_verification() -> None:
    consumer_cli = _environment("NETCOREDBG_MCP_CONSUMER_CLI")
    root = Path(_environment("NETCOREDBG_TYPED_BITBLT_TEMP_ROOT"))
    root.mkdir(parents=True, exist_ok=True)
    bridge, digest = _verify_core_bridge()
    cases: list[dict[str, Any]] = []
    status = "FAIL"
    try:
        for framework, variable in (
            ("WPF", "NETCOREDBG_MCP_WPF_PROGRAM"),
            ("Avalonia", "NETCOREDBG_GUI_AVALONIA_PROGRAM"),
        ):
            case_root = root / framework.lower()
            case_root.mkdir()
            case = {"framework": framework, "case": "installed-core", "status": "FAIL"}
            cases.append(case)
            try:
                await _run_core_case(
                    framework=framework,
                    consumer_cli=consumer_cli,
                    fixture_program=Path(_environment(variable)),
                    bridge_path=bridge,
                    bridge_sha256=digest,
                    case_root=case_root,
                    evidence=case,
                )
            except Exception as error:
                case["error"] = str(error)[:600]
                raise
        status = "PASS"
    finally:
        result = {
            "mode": "core",
            "status": status,
            "gui": {"cases": cases},
            "applications": [case["application"] for case in cases if "application" in case],
        }
        print(f"Two-application GUI evidence: {json.dumps(result, sort_keys=True)}")


async def main() -> None:
    if os.environ.get("NETCOREDBG_GUI_SCOPE") == "core":
        await _run_core_verification()
        return
    _enable_per_monitor_dpi_coordinates()
    consumer_cli = _environment("NETCOREDBG_MCP_CONSUMER_CLI")
    fixture_root = Path(_environment("NETCOREDBG_MCP_WPF_ROOT"))
    fixture_program = Path(_environment("NETCOREDBG_MCP_WPF_PROGRAM"))
    assert fixture_program.is_file(), f"missing built WPF fixture: {fixture_program}"
    production_bridge = Path(_environment("NETCOREDBG_TYPED_BITBLT_PRODUCTION_BRIDGE_PATH"))
    production_hash = _environment("NETCOREDBG_TYPED_BITBLT_PRODUCTION_BRIDGE_SHA256")
    production_identity = Path(_environment("NETCOREDBG_TYPED_BITBLT_PRODUCTION_IDENTITY_PATH"))
    production_identity_hash = _environment("NETCOREDBG_TYPED_BITBLT_PRODUCTION_IDENTITY_SHA256")
    test_bridge = Path(_environment("NETCOREDBG_TYPED_BITBLT_TEST_BRIDGE_PATH"))
    test_hash = _environment("NETCOREDBG_TYPED_BITBLT_TEST_BRIDGE_SHA256")
    host_managed_library = Path(_environment("NETCOREDBG_TYPED_BITBLT_TEST_HOST_LIBRARY_PATH"))
    host_managed_library_hash = _environment("NETCOREDBG_TYPED_BITBLT_TEST_HOST_LIBRARY_SHA256")
    host_bridge_library = Path(_environment("NETCOREDBG_TYPED_BITBLT_TEST_LIBRARY_PATH"))
    host_bridge_library_hash = _environment("NETCOREDBG_TYPED_BITBLT_TEST_LIBRARY_SHA256")
    source_identity = _environment("NETCOREDBG_TYPED_BITBLT_SOURCE_SHA256")
    root = Path(_environment("NETCOREDBG_TYPED_BITBLT_TEMP_ROOT"))
    assert hashlib.sha256(production_bridge.read_bytes()).hexdigest() == production_hash
    assert hashlib.sha256(production_identity.read_bytes()).hexdigest() == production_identity_hash
    assert hashlib.sha256(test_bridge.read_bytes()).hexdigest() == test_hash
    assert (
        hashlib.sha256(host_managed_library.read_bytes()).hexdigest() == host_managed_library_hash
    )
    assert hashlib.sha256(host_bridge_library.read_bytes()).hexdigest() == host_bridge_library_hash
    root.mkdir(parents=True, exist_ok=True)

    cases = (
        (
            "control",
            production_bridge,
            production_hash,
            production_identity,
            production_identity_hash,
            {"NETCOREDBG_TEST_CAPTURE_CALIBRATION": "marker"},
            "control",
            None,
        ),
        (
            "fallback",
            test_bridge,
            test_hash,
            host_bridge_library,
            host_bridge_library_hash,
            {"NETCOREDBG_TEST_CAPTURE_CALIBRATION": "marker"},
            "fallback",
            root / "fallback.trace",
        ),
        (
            "primary_malformed",
            test_bridge,
            test_hash,
            host_bridge_library,
            host_bridge_library_hash,
            {
                "NETCOREDBG_TEST_CAPTURE_CALIBRATION": "marker",
                "NETCOREDBG_TYPED_BITBLT_PRIMARY_SHAPE": "short",
            },
            "reject",
            root / "primary-malformed.trace",
        ),
        (
            "target_mismatch",
            test_bridge,
            test_hash,
            host_bridge_library,
            host_bridge_library_hash,
            {"NETCOREDBG_TEST_CAPTURE_CALIBRATION": "marker"},
            "target_mismatch",
            root / "target-mismatch.trace",
        ),
        (
            "dimension_mismatch",
            test_bridge,
            test_hash,
            host_bridge_library,
            host_bridge_library_hash,
            {"NETCOREDBG_TEST_CAPTURE_CALIBRATION": "marker"},
            "dimension_mismatch",
            root / "dimension-mismatch.trace",
        ),
        (
            "foreign_target",
            test_bridge,
            test_hash,
            host_bridge_library,
            host_bridge_library_hash,
            {
                "NETCOREDBG_TEST_CAPTURE_CALIBRATION": "marker",
                "NETCOREDBG_TYPED_BITBLT_SNAPSHOT_PROCESS": "foreign",
            },
            "foreign_reject",
            root / "foreign-target.trace",
        ),
        (
            "final_black",
            test_bridge,
            test_hash,
            host_bridge_library,
            host_bridge_library_hash,
            {"NETCOREDBG_TEST_CAPTURE_CALIBRATION": "black"},
            "final_black",
            root / "final-black.trace",
        ),
        (
            "ordinary_fallback",
            test_bridge,
            test_hash,
            host_bridge_library,
            host_bridge_library_hash,
            {"NETCOREDBG_TEST_CAPTURE_CALIBRATION": "marker"},
            "ordinary_fallback",
            root / "ordinary-fallback.trace",
        ),
        (
            "ordinary_final_black",
            test_bridge,
            test_hash,
            host_bridge_library,
            host_bridge_library_hash,
            {"NETCOREDBG_TEST_CAPTURE_CALIBRATION": "black"},
            "ordinary_final_black",
            root / "ordinary-final-black.trace",
        ),
    )
    if os.environ.get("NETCOREDBG_GUI_SCOPE") == "compositor":
        cases = tuple(
            (
                f"compositor_{name}",
                test_bridge,
                test_hash,
                host_bridge_library,
                host_bridge_library_hash,
                {
                    "NETCOREDBG_TEST_CAPTURE_CALIBRATION": fixture_mode,
                    "NETCOREDBG_TEST_COMPOSITOR_MODE": mode,
                },
                f"compositor_{name}",
                root / f"compositor-{name}.trace",
            )
            for name, fixture_mode, mode in (
                ("decorated", "compositor-marker", "real"),
                ("size_mismatch", "compositor-marker", "real"),
                ("protected", "compositor-protected", "real"),
                ("unknown", "compositor-marker", "unknown"),
                ("closed", "compositor-marker", "close"),
            )
        )
    else:
        cases = _select_cases(cases)
    evidence = []
    try:
        for (
            name,
            bridge,
            bridge_hash,
            bridge_identity_path,
            bridge_identity_sha256,
            fixture_env,
            expected,
            trace_path,
        ) in cases:
            case_root = root / name
            case_root.mkdir()
            result = await _run_case(
                name=name,
                consumer_cli=consumer_cli,
                fixture_root=fixture_root,
                fixture_program=fixture_program,
                bridge_path=bridge,
                bridge_sha256=bridge_hash,
                bridge_identity_path=bridge_identity_path,
                bridge_identity_sha256=bridge_identity_sha256,
                host_library=host_managed_library,
                host_library_sha256=host_managed_library_hash,
                source_identity=source_identity,
                case_root=case_root,
                trace_path=trace_path,
                fixture_env=fixture_env,
                expected=expected,
            )
            if trace_path is None:
                assert "trace" not in result, result
            elif expected in {
                "fallback",
                "ordinary_fallback",
                "final_black",
                "ordinary_final_black",
                "target_mismatch",
                "dimension_mismatch",
            }:
                assert result["trace"] == ["primary", "alternate"], result
            elif expected == "reject":
                assert result["trace"] == ["primary"], result
            elif expected.startswith("compositor_"):
                required_trace = {
                    "compositor_decorated": ["primary", "compositor"] * 2,
                    "compositor_size_mismatch": ["primary", "compositor"],
                    "compositor_protected": ["policy-protected"],
                    "compositor_unknown": ["policy-unknown"],
                    "compositor_closed": ["primary", "compositor", "closed-observed"],
                }
                assert result["trace"] == required_trace[expected], result
            else:
                assert result["trace"] == [], result
            evidence.append(result)
    finally:
        print(f"Typed BitBlt installed consumer evidence: {json.dumps(evidence, sort_keys=True)}")


if __name__ == "__main__":
    asyncio.run(main())
