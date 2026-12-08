"""Tests for stealth-mode bridge contracts."""

import asyncio
import base64
import contextlib
import hashlib
import io
import json
import shutil
import sys
import threading
from itertools import chain, repeat
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from tests import test_ui_foreground_reporting
from tests.test_ui_foreground_reporting import TARGET_HWND

foreground_case = test_ui_foreground_reporting.foreground_case

PROJECT_ROOT = Path(__file__).resolve().parents[1]

REQUIRES_WINDOWS_DOTNET = pytest.mark.skipif(
    sys.platform != "win32" or shutil.which("dotnet") is None,
    reason="Windows with dotnet is required to run the direct net8.0-windows bridge probe",
)


class ToolRegistry:
    def __init__(self) -> None:
        self.tools = {}

    def tool(self, annotations=None):
        def decorator(func):
            self.tools[func.__name__] = func
            return func

        return decorator


def _capture_metadata(method: str, width: int, height: int) -> dict[str, Any]:
    return {
        "method": method,
        "hwnd": 123,
        "client_rect": {"left": 0, "top": 0, "right": width, "bottom": height},
        "dpi": 96,
        "dpi_scale": 1.0,
        "physical_width": width,
        "physical_height": height,
        "logical_width": float(width),
        "logical_height": float(height),
    }


def _save_evidence_bundle(tmp_path, calls: list[tuple[str, str, str | None, int]]) -> Any:
    def save_screenshot_bundle(
        session_id: str,
        raw_data: bytes,
        raw_name: str,
        crop_data: bytes | None = None,
        crop_name: str | None = None,
    ):
        calls.append((session_id, raw_name, crop_name, threading.get_ident()))
        raw_path = tmp_path / raw_name
        raw_path.write_bytes(raw_data)
        if crop_data is None:
            assert crop_name is None
            return raw_path, None
        assert crop_name is not None
        crop_path = tmp_path / crop_name
        crop_path.write_bytes(crop_data)
        return raw_path, crop_path

    return save_screenshot_bundle


def test_bridge_registers_save_restore_foreground_commands() -> None:
    router = (PROJECT_ROOT / "bridge" / "JsonRpcHandler.cs").read_text(encoding="utf-8")

    assert '["save_foreground"] = StealthCommands.SaveForeground' in router
    assert '["restore_foreground"] = StealthCommands.RestoreForeground' in router


def test_bridge_registers_flash_focus_send_keys_command() -> None:
    router = (PROJECT_ROOT / "bridge" / "JsonRpcHandler.cs").read_text(encoding="utf-8")

    assert '["flash_focus_send_keys"] = StealthCommands.FlashFocusSendKeys' in router


def test_bridge_stealth_foreground_round_trip_contract() -> None:
    command = (PROJECT_ROOT / "bridge" / "Commands" / "StealthCommands.cs").read_text(
        encoding="utf-8"
    )

    assert "GetForegroundWindow()" in command
    assert '["hwnd"] = hwnd.ToInt64()' in command
    assert '@params?["hwnd"]?.GetValue<long>()' in command
    assert "SetForegroundWindow(hwnd)" in command
    assert '["restored"] = restored' in command


def test_bridge_flash_focus_send_keys_contract() -> None:
    command = (PROJECT_ROOT / "bridge" / "Commands" / "StealthCommands.cs").read_text(
        encoding="utf-8"
    )
    input_commands = (PROJECT_ROOT / "bridge" / "Commands" / "InputCommands.cs").read_text(
        encoding="utf-8"
    )

    assert "public static JsonNode FlashFocusSendKeys" in command
    assert "var savedForeground = GetForegroundWindow();" in command
    assert "SetForegroundWindow(targetHwnd)" in command
    assert "InputCommands.SendKeysWithoutForeground" in command
    assert "SetForegroundWindow(savedForeground)" in command
    assert '["sent"] = true' in command
    assert '["flash_ms"]' in command
    assert "internal static JsonObject SendKeysWithoutForeground" in input_commands


def test_bridge_send_keys_routes_to_flash_focus_only_in_stealth_mode() -> None:
    command = (PROJECT_ROOT / "bridge" / "Commands" / "InputCommands.cs").read_text(
        encoding="utf-8"
    )

    send_keys_start = command.index("public static JsonNode SendKeys(")
    batch_start = command.index("public static JsonNode SendKeysBatch(")
    send_keys_body = command[send_keys_start:batch_start]
    batch_body = command[batch_start : command.index("public static JsonNode SetValue(")]

    assert "if (JsonRpcHandler.Stealth)" in send_keys_body
    assert "return StealthCommands.FlashFocusSendKeys(@params, automation, mainWindow);" in (
        send_keys_body
    )
    assert "EnsureForeground(mainWindow);" in send_keys_body
    assert send_keys_body.index("if (JsonRpcHandler.Stealth)") < send_keys_body.index(
        "EnsureForeground(mainWindow);"
    )
    assert "if (JsonRpcHandler.Stealth)" in batch_body
    assert "return StealthCommands.FlashFocusSendKeysBatch(@params, automation, mainWindow);" in (
        batch_body
    )
    assert "ensureForegroundBeforeEach: false" in batch_body
    assert "internal static JsonObject SendKeysBatchWithoutForeground" in command


def test_bridge_click_routes_stealth_to_invoke_or_flash_focus_click() -> None:
    command = (PROJECT_ROOT / "bridge" / "Commands" / "ClickCommands.cs").read_text(
        encoding="utf-8"
    )

    click_start = command.index("public static JsonNode Click(")
    right_click_start = command.index("public static JsonNode RightClick(")
    click_body = command[click_start:right_click_start]
    automation_start = command.index("private static JsonNode ClickByAutomationId(")
    coordinates_start = command.index("private static (int x, int y) GetCoordinates(")
    automation_body = command[automation_start:coordinates_start]

    assert "if (JsonRpcHandler.Stealth)" in click_body
    assert "return FlashFocusClick(x.Value, y.Value, mainWindow);" in click_body
    assert "EnsureForeground(mainWindow);" in click_body
    assert "invokePattern.Invoke();" in automation_body
    assert '["method"] = "InvokePattern"' in automation_body
    expected_saved_foreground = (
        "var savedForeground = JsonRpcHandler.Stealth ? GetForegroundWindow() : IntPtr.Zero;"
    )
    assert expected_saved_foreground in automation_body
    assert "SetForegroundWindow(savedForeground);" in automation_body
    assert "if (JsonRpcHandler.Stealth)" in automation_body
    assert (
        "return FlashFocusClick(center.X, center.Y, mainWindow, automationId);" in automation_body
    )
    assert "private static JsonObject FlashFocusClick" in command
    assert "GetForegroundWindow() != targetHwnd" in command
    assert "flash-focus click could not activate the debuggee window safely" in command
    assert "SetForegroundWindow(savedForeground)" in command


def test_bridge_blocks_unsupported_stealth_coordinate_mouse_commands() -> None:
    command = (PROJECT_ROOT / "bridge" / "Commands" / "ClickCommands.cs").read_text(
        encoding="utf-8"
    )

    assert 'RejectStealthMouseInput("right_click");' in command
    assert 'RejectStealthMouseInput("double_click");' in command
    assert 'RejectStealthMouseInput("drag");' in command
    assert "Use ui_click with automationId or ui_bring_to_front first." in command


def test_bridge_coordinate_mouse_input_verifies_foreground_activation() -> None:
    command = (PROJECT_ROOT / "bridge" / "Commands" / "ClickCommands.cs").read_text(
        encoding="utf-8"
    )

    ensure_start = command.index("internal static void EnsureForeground(")
    ensure_body = command[ensure_start:]

    assert "AttachThreadInput(currentThread, threadId, true)" in ensure_body
    assert "BringWindowToTop(hwnd);" in ensure_body
    assert "WaitForForeground(hwnd)" in ensure_body
    assert "if (!WaitForForeground(hwnd))" in ensure_body
    assert "coordinate mouse input could not activate the debuggee window safely" in ensure_body


def test_bridge_screenshot_uses_printwindow_in_stealth_mode() -> None:
    command = (PROJECT_ROOT / "bridge" / "Commands" / "ScreenshotCommands.cs").read_text(
        encoding="utf-8"
    )
    transport = (PROJECT_ROOT / "bridge" / "Commands" / "ScreenshotCaptureTransport.cs").read_text(
        encoding="utf-8"
    )

    assert "private const uint PW_RENDERFULLCONTENT = 0x00000002;" in command
    assert "if (JsonRpcHandler.Stealth)" in command
    assert "PrintWindow(hwnd, hdc, PwRenderFullContent)" in transport
    assert '["base64"] = base64' in command
    assert "Capture.Rectangle(rect)" in command
    assert command.index("if (JsonRpcHandler.Stealth)") < command.index("Capture.Rectangle(rect)")


def test_bridge_resize_window_returns_unit_labelled_post_resize_geometry() -> None:
    command = (PROJECT_ROOT / "bridge" / "Commands" / "TransformCommands.cs").read_text(
        encoding="utf-8"
    )
    resize_start = command.index("public static JsonNode ResizeWindow")
    resize_body = command[resize_start:]

    required_fields = (
        '["request"]',
        '["geometry"]',
        '["target_comparability"]',
        '["uia_bounds"]',
        '["window_bounds"]',
        '["client_bounds"]',
        '["dpi"]',
        '["dpi_scale"]',
        '"MATCHED"',
        '"MISMATCH"',
        '"UNAVAILABLE"',
        '"physical_px"',
        '"dip"',
        '"uia_element_bounds"',
        '"UIA.TransformPattern.Resize"',
        '"UIA.BoundingRectangle"',
        '"GetWindowRect"',
        '"GetClientRect"',
        '"POST_RESIZE_GEOMETRY_UNAVAILABLE"',
    )
    assert all(field in resize_body for field in required_fields) and (
        resize_body.index("pattern.Resize(width, height);") < resize_body.index('["geometry"]')
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("comparability", ("MATCHED", "MISMATCH", "UNAVAILABLE"))
async def test_ui_resize_window_preserves_bridge_target_comparability(comparability: str) -> None:
    from netcoredbg_mcp.session.manager import DebugState
    from netcoredbg_mcp.tools.ui import register_ui_tools
    from netcoredbg_mcp.ui.flaui_client import FlaUIBackend

    backend = FlaUIBackend.__new__(FlaUIBackend)
    backend._process_id = 42
    backend._client = MagicMock()
    backend._client.call = AsyncMock(
        return_value={"resized": True, "target_comparability": {"status": comparability}}
    )
    session = SimpleNamespace(
        process_registry=None,
        state=SimpleNamespace(state=DebugState.RUNNING, process_id=42),
        stealth_mode=False,
    )
    registry = ToolRegistry()

    with patch("netcoredbg_mcp.ui.backend.create_backend", return_value=backend):
        register_ui_tools(registry, session, check_session_access=lambda _ctx: None)
        response = await registry.tools["ui_resize_window"](
            SimpleNamespace(), width=800, height=600
        )

    backend._client.call.assert_awaited_once_with("resize_window", {"width": 800, "height": 600})
    assert response["data"] == {"resized": True, "target_comparability": {"status": comparability}}


@pytest.mark.asyncio
async def test_public_resize_uia_readback_then_evidence_screenshot_at_150_dpi(tmp_path) -> None:
    from PIL import Image

    from netcoredbg_mcp.tools.ui import register_ui_tools
    from netcoredbg_mcp.ui.flaui_client import FlaUIBackend

    buffer = io.BytesIO()
    Image.new("RGB", (1536, 1080), (255, 255, 255)).save(buffer, format="PNG")
    raw_png = buffer.getvalue()
    backend = FlaUIBackend.__new__(FlaUIBackend)
    backend._process_id = 42
    backend._client = MagicMock()
    backend._client.call = AsyncMock(
        side_effect=[
            {
                "resized": True,
                "target_comparability": {"status": "MATCHED"},
                "geometry": {
                    "status": "available",
                    "uia_bounds": {
                        "physical_px": {"left": 0, "top": 0, "right": 1536, "bottom": 1080},
                        "dip": {"left": 0, "top": 0, "right": 1024, "bottom": 720},
                    },
                },
            },
            _bridge_lossless_screenshot(raw_png, width=1536, height=1080),
        ]
    )
    bundle_calls: list[tuple[str, str, str | None, int]] = []
    session = _stealth_evidence_session(tmp_path, bundle_calls)
    registry = ToolRegistry()

    with patch("netcoredbg_mcp.ui.backend.create_backend", return_value=backend):
        register_ui_tools(registry, session, check_session_access=lambda _ctx: None)
        resize = await registry.tools["ui_resize_window"](
            SimpleNamespace(), width=1536, height=1080
        )
        screenshot = await registry.tools["ui_take_screenshot"](
            SimpleNamespace(),
            evidence=True,
            max_width=640,
            expected_hwnd=777,
            expected_physical_width=1536,
            expected_physical_height=1080,
        )

    metadata = json.loads(screenshot[1].text)
    assert resize["data"]["target_comparability"]["status"] == "MATCHED"
    assert resize["data"]["geometry"]["uia_bounds"]["dip"]["right"] == 1024
    assert (
        metadata["target_comparability"]["status"],
        metadata["raw_width"],
        metadata["width"],
    ) == (
        "MATCHED",
        1536,
        640,
    )
    assert metadata["capture_metadata"]["dpi_scale"] == 1.5
    assert backend._client.call.await_args_list == [
        call("resize_window", {"width": 1536, "height": 1080}),
        call(
            "screenshot",
            {
                "evidence": True,
                "hwnd": 777,
                "typed_bitblt_fallback": True,
                "expected_hwnd": 777,
                "expected_physical_width": 1536,
                "expected_physical_height": 1080,
                "expected_process_id": 42,
            },
        ),
    ]


def test_bridge_stealth_screenshot_limits_provenance_to_evidence() -> None:
    command = (PROJECT_ROOT / "bridge" / "Commands" / "ScreenshotCommands.cs").read_text(
        encoding="utf-8"
    )

    screenshot_start = command.index("public static JsonNode Screenshot(")
    resolve_start = command.index("private static IntPtr ResolveTargetHwnd")
    preview_start = command.index("private static JsonObject CaptureWithPrintWindow")
    evidence_start = command.index("private static JsonObject CaptureEvidenceWithPrintWindow")
    evidence_end = command.index(
        "private static (int width, int height) GetWindowSize", evidence_start
    )
    screenshot = command[screenshot_start:resolve_start]
    preview_capture = command[preview_start:evidence_start]
    evidence_capture = command[evidence_start:evidence_end]

    assert (
        'var typedBitBltFallback = @params?["typed_bitblt_fallback"]?.GetValue<bool>() ?? false;'
        in screenshot
    )
    assert "StrictCaptureTarget" in screenshot
    assert (
        "CaptureEvidenceWithPrintWindow(hwnd, typedBitBltFallback, strictCaptureTarget)"
        in screenshot
    )
    assert "ReadCaptureSnapshot" not in preview_capture
    assert "GetDpiForWindow" not in preview_capture
    assert "CaptureWithFlashFocusBitBlt(hwnd, width, height)" in preview_capture
    assert "EnsureStrictExpectedHandle(expectedTarget);" in evidence_capture
    assert "var printWindowBefore = ReadCaptureSnapshot(hwnd);" in evidence_capture
    assert "CaptureSnapshot printWindowAfter;" in evidence_capture
    assert "printWindowAfter = ReadCaptureSnapshot(hwnd);" in evidence_capture
    assert "EnsureStableCaptureSnapshot(printWindowBefore, printWindowAfter);" in evidence_capture
    assert (
        "EnsureStrictCaptureProcess(printWindowAfter, strictAfter.ExpectedProcessId);"
        in evidence_capture
    )
    assert "IsProbablyBlackFrame(printWindowBitmap)" in evidence_capture
    assert "CaptureEvidenceWithVerifiedBitBltFallback" in evidence_capture
    assert "typedBitBltFallback" in evidence_capture


def test_bridge_screenshot_falls_back_to_flash_focus_bitblt_when_blank() -> None:
    command = (PROJECT_ROOT / "bridge" / "Commands" / "ScreenshotCommands.cs").read_text(
        encoding="utf-8"
    )

    assert "private const double BlankFrameVarianceThreshold = 0.01;" in command
    assert "private static bool IsBlankFrame(Bitmap bitmap)" in command
    assert "CaptureWithFlashFocusBitBlt(hwnd, width, height)" in command
    assert "GetForegroundWindow()" in command
    assert "SetForegroundWindow(hwnd)" in command
    assert "BitBlt(" in command
    assert 'result["fallback"] = "flash-focus";' in command
    assert "SetForegroundWindow(savedForeground)" in command


def test_bridge_typed_bitblt_fallback_requires_verified_transition_and_safe_restoration() -> None:
    command = (PROJECT_ROOT / "bridge" / "Commands" / "ScreenshotCommands.cs").read_text(
        encoding="utf-8"
    )
    transport = (PROJECT_ROOT / "bridge" / "Commands" / "ScreenshotCaptureTransport.cs").read_text(
        encoding="utf-8"
    )

    fallback_start = command.index(
        "private static JsonObject CaptureEvidenceWithVerifiedBitBltFallback"
    )
    fallback_end = command.index(
        "private static (int width, int height) GetWindowSize", fallback_start
    )
    fallback_capture = command[fallback_start:fallback_end]

    activation = fallback_capture.index(
        "activationTransition = CaptureTransport.ActivateForegroundVerified("
    )
    bitblt = fallback_capture.index("CaptureBitmapWithBitBlt")
    assert "CaptureTransport.SetForegroundWindow(hwnd)" not in fallback_capture
    assert (
        'activation["set_foreground_returned"] = activationTransition.SetForegroundReturned;'
        in fallback_capture
    )
    assert (
        activation
        < fallback_capture.index("if (!activationTransition.Verified || (guarded && !activationTransition.SetForegroundReturned))")
        < bitblt
    )

    restoration_guard = fallback_capture.rindex("CaptureTransport.GetForegroundWindow() != hwnd")
    restoration = fallback_capture.index(
        "var restorationTransition = CaptureTransport.ActivateForegroundVerified("
    )
    assert (
        restoration_guard
        < restoration
        < fallback_capture.index("if (!restorationTransition.Verified || (guarded && !restorationTransition.SetForegroundReturned))")
    )
    assert (
        "savedForegroundSnapshot is not CaptureSnapshot restoredForegroundIdentity"
        in fallback_capture
    )
    assert "restoredForegroundIdentity.ProcessId" in fallback_capture

    assert "ForegroundTransition ActivateForegroundVerified(" in transport
    assert "GetThreadDesktop" in transport
    assert "AttachThreadInput(currentThread, foregroundThread, true)" in transport
    assert "AttachThreadInput(currentThread, targetThread, true)" in transport
    assert "AttachThreadInput(currentThread, targetThread, false)" in transport
    assert "AttachThreadInput(currentThread, foregroundThread, false)" in transport
    assert "BringWindowToTop(hwnd);" in transport
    assert "NativeSetForegroundWindow(hwnd)" in transport
    assert "WaitForForeground(hwnd)" in transport
    assert 'result["method"] = "BitBlt";' in fallback_capture
    assert 'result["fallback"] = "flash-focus";' in fallback_capture
    assert 'result["fallback_reason"] = "probable_black_printwindow";' in fallback_capture
    assert 'result["authority"] = "foreground_window_gdi_raster";' in fallback_capture
    assert 'result["source_api"] = "GetWindowDC";' in fallback_capture
    assert 'result["rop"] = "SRCCOPY";' in fallback_capture
    assert 'result["evidence_grade"] = "typed_bitblt_fallback";' in fallback_capture
    assert 'result["capture_stability"]' in fallback_capture
    assert 'result["foreground"]' in fallback_capture


def test_native_screenshot_capture_transport_binds_renamed_foreground_exports() -> None:
    transport = (PROJECT_ROOT / "bridge" / "Commands" / "ScreenshotCaptureTransport.cs").read_text(
        encoding="utf-8"
    )

    assert (
        '[DllImport("user32.dll", EntryPoint = "GetForegroundWindow")]\n'
        "    private static extern IntPtr NativeGetForegroundWindow();"
    ) in transport
    assert (
        '[DllImport("user32.dll", EntryPoint = "SetForegroundWindow", SetLastError = true)]\n'
        "    private static extern bool NativeSetForegroundWindow(IntPtr hwnd);"
    ) in transport


def test_bridge_evidence_fallback_discards_black_printwindow_for_ordinary_and_strict_calls() -> (
    None
):
    command = (PROJECT_ROOT / "bridge" / "Commands" / "ScreenshotCommands.cs").read_text(
        encoding="utf-8"
    )

    evidence_start = command.index("private static JsonObject CaptureEvidenceWithPrintWindow")
    evidence_end = command.index(
        "private static (int width, int height) GetWindowSize", evidence_start
    )
    evidence_capture = command[evidence_start:evidence_end]
    fallback_start = command.index(
        "private static JsonObject CaptureEvidenceWithVerifiedBitBltFallback"
    )
    fallback_end = command.index(
        "private static (int width, int height) GetWindowSize", fallback_start
    )
    fallback_capture = command[fallback_start:fallback_end]

    assert "return assemble(EncodePng(printWindowBitmap), AddCaptureProvenance(" in evidence_capture
    assert "IsBlankFrame(printWindowBitmap)" not in evidence_capture
    assert "if (!IsProbablyBlackFrame(printWindowBitmap))" in evidence_capture
    assert "EnsureStrictExpectedHandle(expectedTarget);" in evidence_capture
    assert "var connectedProcessId = RequireConnectedProcessId();" in evidence_capture
    assert "EnsureStrictCaptureProcess(printWindowBefore, connectedProcessId);" in evidence_capture
    assert "EnsureStrictCaptureProcess(printWindowAfter, connectedProcessId);" in evidence_capture
    assert (
        "EnsureStrictCaptureProcess(printWindowBefore, strictBefore.ExpectedProcessId);"
        in evidence_capture
    )
    assert (
        "EnsureStrictCaptureProcess(printWindowAfter, strictAfter.ExpectedProcessId);"
        in evidence_capture
    )
    assert (
        "var fallbackTarget = strictCaptureTarget ?? new StrictCaptureTarget(" in evidence_capture
    )
    assert "hwnd.ToInt64(), connectedProcessId" in evidence_capture
    assert "CaptureEvidenceWithVerifiedBitBltFallback" in evidence_capture
    assert "var fallbackBefore = ReadCaptureSnapshot(hwnd);" in fallback_capture
    assert "EnsureStableCaptureSnapshot(printWindowAfter, fallbackBefore);" in fallback_capture
    assert "var fallbackAfter = ReadCaptureSnapshot(hwnd);" in fallback_capture
    assert "EnsureStableCaptureSnapshot(fallbackBefore, fallbackAfter);" in fallback_capture
    assert (
        "EnsureStrictCaptureProcess(fallbackAfter, strictCaptureTarget.ExpectedProcessId);"
        in fallback_capture
    )


@REQUIRES_WINDOWS_DOTNET
def test_bridge_probable_black_frame_scans_full_frame_with_lockbits(tmp_path) -> None:
    import subprocess

    command = (PROJECT_ROOT / "bridge" / "Commands" / "ScreenshotCommands.cs").read_text(
        encoding="utf-8"
    )
    helper_start = command.index("private static bool IsProbablyBlackFrame")
    helper_end = command.index("private static double NormalizedPixelVariance", helper_start)
    helper = command[helper_start:helper_end]

    probe_project = tmp_path / "BridgeBlackFrameClassifierProbe.csproj"
    probe_source = tmp_path / "Program.cs"
    bridge_project = PROJECT_ROOT / "bridge" / "FlaUIBridge.csproj"
    probe_project.write_text(
        """<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <OutputType>Exe</OutputType>
    <TargetFramework>net8.0-windows</TargetFramework>
    <UseWPF>true</UseWPF>
    <ImplicitUsings>enable</ImplicitUsings>
    <Nullable>enable</Nullable>
  </PropertyGroup>
  <ItemGroup>
    <ProjectReference Include="__BRIDGE_PROJECT__" AdditionalProperties="BridgeTestHost=true" />
  </ItemGroup>
</Project>
""".replace("__BRIDGE_PROJECT__", bridge_project.as_posix()),
        encoding="utf-8",
    )
    probe_source.write_text(
        """using System.Diagnostics;
using System.Drawing;
using System.Drawing.Imaging;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text.Json;
using FlaUIBridge.Commands;

var classifier = typeof(ScreenshotCommands).GetMethod(
    "IsProbablyBlackFrame",
    BindingFlags.NonPublic | BindingFlags.Static)
    ?? throw new InvalidOperationException("Black-frame classifier was not found.");

using var solid24 = CreateSolidFrame(64, 64, Color.Black, PixelFormat.Format24bppRgb);
using var nearBlack = CreateSolidFrame(64, 64, Color.FromArgb(3, 3, 3), PixelFormat.Format32bppArgb);
using var sparseArtifact = CreateSolidFrame(1_000, 1_000, Color.Black, PixelFormat.Format32bppArgb);
for (var index = 0; index < 51; index++)
    sparseArtifact.SetPixel(index * 19, index * 19, Color.White);

using var distributedBrightPixels = CreateDistributedBrightFrame();
using var fourKBlack = CreateSolidFrame(3_840, 2_160, Color.Black, PixelFormat.Format32bppArgb);
var warmup = Classify(classifier, fourKBlack);
var stopwatch = Stopwatch.StartNew();
var fourKResult = Classify(classifier, fourKBlack);
stopwatch.Stop();

Console.WriteLine(JsonSerializer.Serialize(new
{
    solid24 = Classify(classifier, solid24),
    nearBlack = Classify(classifier, nearBlack),
    sparseArtifact = Classify(classifier, sparseArtifact),
    distributedBrightPixels = Classify(classifier, distributedBrightPixels),
    fourKResult,
    warmup,
    elapsedMilliseconds = stopwatch.Elapsed.TotalMilliseconds,
}));

static bool Classify(MethodInfo classifier, Bitmap bitmap) =>
    classifier.Invoke(null, new object?[] { bitmap }) is true;

static Bitmap CreateSolidFrame(int width, int height, Color color, PixelFormat pixelFormat)
{
    var bitmap = new Bitmap(width, height, pixelFormat);
    using var graphics = Graphics.FromImage(bitmap);
    graphics.Clear(color);
    return bitmap;
}

static Bitmap CreateDistributedBrightFrame()
{
    const int width = 1_000;
    const int height = 1_000;
    const int spacing = 10;
    var bitmap = CreateSolidFrame(width, height, Color.Black, PixelFormat.Format32bppArgb);
    var data = bitmap.LockBits(
        new Rectangle(0, 0, width, height),
        ImageLockMode.ReadWrite,
        PixelFormat.Format32bppArgb);
    try
    {
        var pixels = new byte[checked(data.Stride * height)];
        for (var y = 0; y < height; y += spacing)
        {
            for (var x = 0; x < width; x += spacing)
            {
                var pixelOffset = checked((y * data.Stride) + (x * 4));
                pixels[pixelOffset] = 255;
                pixels[pixelOffset + 1] = 255;
                pixels[pixelOffset + 2] = 255;
                pixels[pixelOffset + 3] = 255;
            }
        }

        Marshal.Copy(pixels, 0, data.Scan0, pixels.Length);
    }
    finally
    {
        bitmap.UnlockBits(data);
    }

    return bitmap;
}
""",
        encoding="utf-8",
    )
    probe = subprocess.run(
        ["dotnet", "run", "--project", str(probe_project), "-c", "Release", "--nologo"],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert probe.returncode == 0, probe.stdout + probe.stderr
    result = json.loads(probe.stdout.strip().splitlines()[-1])

    assert result["solid24"] is True
    assert result["nearBlack"] is True
    assert result["sparseArtifact"] is True
    assert result["distributedBrightPixels"] is False
    assert result["warmup"] is True
    assert result["fourKResult"] is True
    assert result["elapsedMilliseconds"] < 2_000

    assert "classificationAxisLimit" not in helper
    assert ".GetPixel(" not in helper
    assert "LockBits(" in helper
    assert "ImageLockMode.ReadOnly" in helper
    assert "UnlockBits(" in helper
    assert "Marshal.Copy" in helper
    assert "PixelFormat.Format24bppRgb" in helper
    assert "PixelFormat.Format32bppArgb" in helper


@REQUIRES_WINDOWS_DOTNET
def test_bridge_ordinary_evidence_rejects_foreign_snapshot_before_raster_or_activation(
    tmp_path,
) -> None:
    import subprocess

    probe_project = tmp_path / "BridgeForeignEvidenceProbe.csproj"
    probe_source = tmp_path / "Program.cs"
    bridge_project = PROJECT_ROOT / "bridge" / "FlaUIBridge.csproj"
    probe_project.write_text(
        """<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <OutputType>Exe</OutputType>
    <AssemblyName>TypedBitBltFallbackBridgeHost</AssemblyName>
    <TargetFramework>net8.0-windows</TargetFramework>
    <UseWPF>true</UseWPF>
    <ImplicitUsings>enable</ImplicitUsings>
    <Nullable>enable</Nullable>
  </PropertyGroup>
  <ItemGroup>
    <ProjectReference Include="__BRIDGE_PROJECT__" AdditionalProperties="BridgeTestHost=true" />
  </ItemGroup>
</Project>
""".replace("__BRIDGE_PROJECT__", bridge_project.as_posix()),
        encoding="utf-8",
    )
    probe_source.write_text(
        """using System.Drawing;
using System.Reflection;
using System.Text.Json;
using FlaUIBridge;
using FlaUIBridge.Commands;

var strictTargetType = typeof(ScreenshotCommands).GetNestedType(
    "StrictCaptureTarget", BindingFlags.NonPublic)
    ?? throw new InvalidOperationException("Strict capture target type was not found.");
var capture = typeof(ScreenshotCommands).GetMethod(
    "CaptureEvidenceWithPrintWindow",
    BindingFlags.NonPublic | BindingFlags.Static,
    new[] { typeof(IntPtr), typeof(bool), typeof(Nullable<>).MakeGenericType(strictTargetType) })
    ?? throw new InvalidOperationException("Evidence capture method was not found.");

var transport = new ForeignProcessCaptureTransport();
JsonRpcHandler.ProcessId = 42;
try
{
    using (ScreenshotCommands.PushCaptureTransportForTesting(transport))
    {
        var rejected = false;
        try
        {
            _ = capture.Invoke(null, new object?[] { new IntPtr(777), false, null });
        }
        catch (TargetInvocationException exception)
            when (exception.InnerException is InvalidOperationException
                  {
                      Message: "Capture target does not belong to the active debuggee process."
                  })
        {
            rejected = true;
        }

        if (!rejected)
            throw new InvalidOperationException("Foreign evidence target was not rejected.");
        if (transport.PrintWindowCalls != 0 || transport.ActivationCalls != 0 || transport.BitBltCalls != 0)
            throw new InvalidOperationException("Foreign evidence target was rasterized or activated.");
    }
}
finally
{
    JsonRpcHandler.ProcessId = 0;
}

Console.WriteLine(JsonSerializer.Serialize(new
{
    printWindowCalls = transport.PrintWindowCalls,
    activationCalls = transport.ActivationCalls,
    bitBltCalls = transport.BitBltCalls,
}));

internal sealed class ForeignProcessCaptureTransport : IScreenshotCaptureTransport
{
    public int PrintWindowCalls { get; private set; }
    public int ActivationCalls { get; private set; }
    public int BitBltCalls { get; private set; }
    private IntPtr _foreground;

    public CaptureSnapshot ReadSnapshot(IntPtr hwnd) =>
        new(0, 0, 8, 8, 0, 0, 8, 8, 96, 43);

    public Bitmap? CapturePrintWindow(IntPtr hwnd, int width, int height)
    {
        PrintWindowCalls++;
        return new Bitmap(width, height);
    }

    public Bitmap CaptureBitBlt(IntPtr hwnd, int width, int height)
    {
        BitBltCalls++;
        return new Bitmap(width, height);
    }

    public IntPtr GetForegroundWindow() => _foreground;

    public bool RestoreWindow(IntPtr hwnd) => true;

    public ForegroundTransition ActivateForegroundVerified(
        IntPtr hwnd,
        uint expectedProcessId,
        IntPtr requiredForeground,
        uint requiredForegroundProcessId,
        ForegroundActivationPolicy policy)
    {
        ActivationCalls++;
        _foreground = hwnd;
        return new ForegroundTransition(true, true, true);
    }

    public bool SetForegroundWindow(IntPtr hwnd) => true;
}
""",
        encoding="utf-8",
    )
    probe = subprocess.run(
        ["dotnet", "run", "--project", str(probe_project), "-c", "Release", "--nologo"],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert probe.returncode == 0, probe.stdout + probe.stderr
    assert json.loads(probe.stdout.strip().splitlines()[-1]) == {
        "printWindowCalls": 0,
        "activationCalls": 0,
        "bitBltCalls": 0,
    }


@REQUIRES_WINDOWS_DOTNET
def test_bridge_strict_evidence_rejects_same_process_wrong_hwnd_before_raster_or_activation(
    tmp_path,
) -> None:
    import subprocess

    probe_project = tmp_path / "BridgeWrongHwndEvidenceProbe.csproj"
    probe_source = tmp_path / "Program.cs"
    bridge_project = PROJECT_ROOT / "bridge" / "FlaUIBridge.csproj"
    probe_project.write_text(
        """<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <OutputType>Exe</OutputType>
    <AssemblyName>TypedBitBltFallbackBridgeHost</AssemblyName>
    <TargetFramework>net8.0-windows</TargetFramework>
    <UseWPF>true</UseWPF>
    <ImplicitUsings>enable</ImplicitUsings>
    <Nullable>enable</Nullable>
  </PropertyGroup>
  <ItemGroup>
    <ProjectReference Include="__BRIDGE_PROJECT__" AdditionalProperties="BridgeTestHost=true" />
  </ItemGroup>
</Project>
""".replace("__BRIDGE_PROJECT__", bridge_project.as_posix()),
        encoding="utf-8",
    )
    probe_source.write_text(
        """using System.Drawing;
using System.Reflection;
using System.Text.Json;
using FlaUIBridge;
using FlaUIBridge.Commands;

var strictTargetType = typeof(ScreenshotCommands).GetNestedType(
    "StrictCaptureTarget", BindingFlags.NonPublic)
    ?? throw new InvalidOperationException("Strict capture target type was not found.");
var capture = typeof(ScreenshotCommands).GetMethod(
    "CaptureEvidenceWithPrintWindow",
    BindingFlags.NonPublic | BindingFlags.Static,
    new[] { typeof(IntPtr), typeof(bool), typeof(Nullable<>).MakeGenericType(strictTargetType) })
    ?? throw new InvalidOperationException("Evidence capture method was not found.");
var strictTarget = Activator.CreateInstance(
    strictTargetType,
    BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic,
    binder: null,
    args: new object[] { 777L, 42U },
    culture: null);
var transport = new SameProcessWrongHwndCaptureTransport();
JsonRpcHandler.ProcessId = 42;
try
{
    using (ScreenshotCommands.PushCaptureTransportForTesting(transport))
    {
        var rejected = false;
        try
        {
            _ = capture.Invoke(null, new object?[] { new IntPtr(778), true, strictTarget });
        }
        catch (TargetInvocationException exception)
            when (exception.InnerException is InvalidOperationException rejection &&
                  !string.IsNullOrWhiteSpace(rejection.Message))
        {
            rejected = true;
        }

        if (!rejected)
            throw new InvalidOperationException(
                "Same-process wrong-HWND evidence target was not rejected.");
        if (transport.PrintWindowCalls != 0 || transport.ActivationCalls != 0 ||
            transport.BitBltCalls != 0)
            throw new InvalidOperationException(
                "Wrong-HWND evidence target was rasterized or activated before refusal.");
    }
}
finally
{
    JsonRpcHandler.ProcessId = 0;
}

Console.WriteLine(JsonSerializer.Serialize(new
{
    printWindowCalls = transport.PrintWindowCalls,
    activationCalls = transport.ActivationCalls,
    bitBltCalls = transport.BitBltCalls,
}));

internal sealed class SameProcessWrongHwndCaptureTransport : IScreenshotCaptureTransport
{
    public int PrintWindowCalls { get; private set; }
    public int ActivationCalls { get; private set; }
    public int BitBltCalls { get; private set; }

    public CaptureSnapshot ReadSnapshot(IntPtr hwnd)
    {
        if (hwnd != new IntPtr(777) && hwnd != new IntPtr(778))
            throw new ArgumentException("Unexpected fake HWND.", nameof(hwnd));
        return new CaptureSnapshot(0, 0, 8, 8, 0, 0, 8, 8, 96, 42);
    }

    public Bitmap? CapturePrintWindow(IntPtr hwnd, int width, int height)
    {
        PrintWindowCalls++;
        var bitmap = new Bitmap(width, height);
        using var graphics = Graphics.FromImage(bitmap);
        graphics.Clear(Color.White);
        return bitmap;
    }

    public Bitmap CaptureBitBlt(IntPtr hwnd, int width, int height)
    {
        BitBltCalls++;
        return new Bitmap(width, height);
    }

    public IntPtr GetForegroundWindow() => IntPtr.Zero;

    public bool RestoreWindow(IntPtr hwnd)
    {
        ActivationCalls++;
        return true;
    }

    public ForegroundTransition ActivateForegroundVerified(
        IntPtr hwnd,
        uint expectedProcessId,
        IntPtr requiredForeground,
        uint requiredForegroundProcessId,
        ForegroundActivationPolicy policy)
    {
        ActivationCalls++;
        return new ForegroundTransition(true, true, true);
    }

    public bool SetForegroundWindow(IntPtr hwnd)
    {
        ActivationCalls++;
        return true;
    }
}
""",
        encoding="utf-8",
    )
    probe = subprocess.run(
        ["dotnet", "run", "--project", str(probe_project), "-c", "Release", "--nologo"],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert probe.returncode == 0, probe.stdout + probe.stderr
    assert json.loads(probe.stdout.strip().splitlines()[-1]) == {
        "printWindowCalls": 0,
        "activationCalls": 0,
        "bitBltCalls": 0,
    }


@pytest.fixture
def bridge_identity_probe_output():
    from tests import test_host_proxy

    # Executable launch paths must stay short even when pytest's basetemp is deep.
    scratch = test_host_proxy._primary_agent_root() / "tmp"
    scratch.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="identity-", dir=scratch) as directory:
        yield Path(directory)


@REQUIRES_WINDOWS_DOTNET
@pytest.mark.parametrize("limited_access", [False, True], ids=["ordinary", "limited-dacl"])
def test_bridge_closed_connection_rejects_replacement_process_identity(
    tmp_path, limited_access, bridge_identity_probe_output
) -> None:
    import subprocess

    from tests import test_host_proxy

    probe_project = tmp_path / "BridgeConnectedProcessProbe.csproj"
    probe_source = tmp_path / "Program.cs"
    bridge_project = PROJECT_ROOT / "bridge" / "FlaUIBridge.csproj"
    probe_project.write_text(
        """<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <OutputType>Exe</OutputType>
    <AssemblyName>TypedBitBltFallbackBridgeHost</AssemblyName>
    <TargetFramework>net8.0-windows</TargetFramework>
    <UseWPF>true</UseWPF>
    <ImplicitUsings>enable</ImplicitUsings>
    <Nullable>enable</Nullable>
    <ApplicationManifest>__MANIFEST__</ApplicationManifest>
  </PropertyGroup>
  <ItemGroup>
    <ProjectReference Include="__BRIDGE_PROJECT__" AdditionalProperties="BridgeTestHost=true" />
  </ItemGroup>
</Project>
""".replace("__BRIDGE_PROJECT__", bridge_project.as_posix()).replace(
            "__MANIFEST__", (PROJECT_ROOT / "bridge" / "app.manifest").as_posix()
        ),
        encoding="utf-8",
    )
    probe_source.write_text(
        """using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.ComponentModel;
using Microsoft.Win32.SafeHandles;
using System.Security.Cryptography;
using System.Text.Json.Nodes;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;
using System.Windows.Interop;
using System.Windows.Threading;
using FlaUI.Core.Conditions;
using FlaUIBridge;
using FlaUIBridge.Commands;

internal static class ConnectedProcessProbe
{
    [STAThread]
    private static int Main(string[] args)
    {
        try
        {
            return args.Length > 0 && args[0] == "--owned-window"
                ? RunOwnedWindow(args[1], args[2], args[3], args.Contains("--limited-access"))
                : RunProbe(args.Contains("--limited-access"));
        }
        catch (Exception exception)
        {
            Console.Error.WriteLine(exception);
            return 1;
        }
    }

    private static int RunProbe(bool limitedAccess)
    {
        var token = Guid.NewGuid().ToString("N");
        var originalId = "original_window_" + token;
        var replacementId = "replacement_window_" + token;
        var originalTextId = "original_text_" + token;
        var replacementTextId = "replacement_text_" + token;
        var foregroundBefore = GetForegroundWindow();
        Process? original = null;
        Process? replacement = null;
        var observations = new JsonArray();
        var report = new JsonObject
        {
            ["scope"] = "OWN_NONACTIVATING_PROCESS_INSTANCE_REGRESSION",
            ["fault_injection"] = "Only JsonRpcHandler._processId is replaced after the original exits; this models PID reuse, not an observed OS PID reuse.",
            ["bridge_dll_sha256"] = Convert.ToHexString(SHA256.HashData(
                File.ReadAllBytes(typeof(ElementCommands).Assembly.Location))).ToLowerInvariant(),
            ["observations"] = observations,
            ["runtime"] = Environment.Version.ToString(),
            ["limited_access"] = limitedAccess,
        };
        var allRefused = false;
        var restoreDebugPrivilege = false;
        try
        {
            original = StartControl(originalId, originalTextId, "ORIGINAL", limitedAccess);
            var originalReady = ReadReady(original);
            replacement = StartControl(replacementId, replacementTextId, "REPLACEMENT_MUST_NOT_BE_REACHED");
            var replacementReady = ReadReady(replacement);
            report["original_ready"] = originalReady;
            report["replacement_ready"] = replacementReady;
            report["original_birth_utc"] = original.StartTime.ToUniversalTime().ToString("O");
            report["replacement_birth_utc"] = replacement.StartTime.ToUniversalTime().ToString("O");
            if (limitedAccess)
            {
                using var currentProcess = Process.GetProcessById(Environment.ProcessId);
                var debugPrivilegeBefore = IsDebugPrivilegeEnabled();
                report["debug_privilege_enabled_before"] = debugPrivilegeBefore;
                // ProcessManager may enable this privilege; the DACL fixture must not bypass it.
                if (debugPrivilegeBefore)
                {
                    Process.LeaveDebugMode();
                    restoreDebugPrivilege = true;
                }
                var debugPrivilegeAfter = IsDebugPrivilegeEnabled();
                report["debug_privilege_enabled_during_dacl_probe"] = debugPrivilegeAfter;
                if (debugPrivilegeAfter)
                    throw new InvalidOperationException("The owned probe still has enabled SeDebugPrivilege.");
                using var allAccess = OpenProcess(0x001FFFFF, false, original.Id);
                var allAccessError = Marshal.GetLastWin32Error();
                using var limited = OpenProcess(0x00101000, false, original.Id);
                var limitedError = Marshal.GetLastWin32Error();
                var waitResult = WaitForSingleObject(limited, 0);
                var waitError = Marshal.GetLastWin32Error();
                var exitCodeSucceeded = GetExitCodeProcess(limited, out var exitCode);
                var exitCodeError = Marshal.GetLastWin32Error();
                report["limited_access_precondition"] = new JsonObject
                {
                    ["all_access_invalid"] = allAccess.IsInvalid,
                    ["all_access_error"] = allAccessError,
                    ["limited_access_invalid"] = limited.IsInvalid,
                    ["limited_access_error"] = limitedError,
                    ["wait_result"] = waitResult,
                    ["wait_error"] = waitError,
                    ["exit_code_succeeded"] = exitCodeSucceeded,
                    ["exit_code_error"] = exitCodeError,
                    ["exit_code"] = exitCode,
                };
                if (!allAccess.IsInvalid || allAccessError != 5 || limited.IsInvalid ||
                    waitResult != 258 || !exitCodeSucceeded || exitCode != 259)
                    throw new InvalidOperationException("The owned DACL did not enforce limited query/synchronize access.");
                report["all_access_denied"] = true;
                report["limited_query_and_wait_succeeded"] = true;
            }

            var connected = JsonRpcHandler.Handle("connect", new JsonObject
            {
                ["pid"] = original.Id,
                ["stealth"] = true,
            });
            if (connected["connected"]?.GetValue<bool>() != true ||
                JsonRpcHandler.MainWindow?.AutomationId != originalId ||
                JsonRpcHandler.ProcessId != original.Id)
                throw new InvalidOperationException("Actual Connect did not select the owned original window.");
            var selected = JsonRpcHandler.MainWindow;
            var originalFind = JsonRpcHandler.Handle("find_element", new JsonObject
            {
                ["automationId"] = originalTextId,
            });
            if (originalFind["found"]?.GetValue<bool>() != true)
                throw new InvalidOperationException("The live original connection baseline failed.");
            report["actual_connect_baseline"] = connected;
            report["original_guarded"] = ResolveGuarded(originalId, selected!);
            for (var index = 0; index < 128; index++)
                _ = JsonRpcHandler.RequireOriginalConnectedProcess();
            var allocatedBefore = GC.GetAllocatedBytesForCurrentThread();
            for (var index = 0; index < 1_024; index++)
                _ = JsonRpcHandler.RequireOriginalConnectedProcess();
            report["identity_check_allocated_bytes"] = GC.GetAllocatedBytesForCurrentThread() - allocatedBefore;
            var captured = RetainedHandle();
            try
            {
                _ = JsonRpcHandler.Handle("connect", new JsonObject
                {
                    ["pid"] = Environment.ProcessId,
                    ["stealth"] = false,
                });
                throw new InvalidOperationException("A console-only connect unexpectedly succeeded.");
            }
            catch (InvalidOperationException exception) when (exception.Message.StartsWith("No window found"))
            {
                if (!ReferenceEquals(captured, RetainedHandle()) || captured.IsClosed ||
                    JsonRpcHandler.ProcessId != original.Id || JsonRpcHandler.MainWindow != selected ||
                    !JsonRpcHandler.Stealth || JsonRpcHandler.RequireOriginalConnectedProcess() != original.Id)
                    throw new InvalidOperationException("Failed connect damaged the previous binding.");
                report["failed_connect_preserved_binding"] = true;
            }

            report["original_exit"] = CloseControl(original);
            if (!original.HasExited || replacement.HasExited)
                throw new InvalidOperationException("Original/replacement lifecycle precondition failed.");
            report["terminated_original"] = Observe("original_exit", () =>
                new JsonObject { ["pid"] = JsonRpcHandler.RequireOriginalConnectedProcess() });
            var replacementWindows = JsonRpcHandler.Automation.GetDesktop().FindAllChildren(
                new ConditionFactory(JsonRpcHandler.Automation.PropertyLibrary).ByProcessId(replacement.Id));
            if (replacementWindows.Length != 1 || replacementWindows[0].AutomationId != replacementId)
                throw new InvalidOperationException("The replacement must have exactly one actual live UIA window.");
            report["replacement_unique_window"] = replacementWindows[0].AutomationId;

            // Bypass only the numeric field: reconnecting would legitimately replace the captured instance.
            var numericPid = typeof(JsonRpcHandler).GetField("_processId", BindingFlags.NonPublic | BindingFlags.Static)
                ?? throw new InvalidOperationException("Existing numeric PID seam was not found.");
            numericPid.SetValue(null, replacement.Id);
            if (JsonRpcHandler.ProcessId != replacement.Id)
                throw new InvalidOperationException("The numeric PID fault injection was not applied.");

            observations.Add(Observe("ResolveSearchRoot", () =>
            {
                var root = ElementCommands.ResolveSearchRoot(selected!, null, JsonRpcHandler.Automation);
                return new JsonObject { ["automationId"] = root.AutomationId };
            }));
            observations.Add(Observe("find_element", () => JsonRpcHandler.Handle("find_element", new JsonObject
            {
                ["automationId"] = replacementTextId,
            })));
            observations.Add(Observe("ui_query", () => JsonRpcHandler.Handle("ui_query", new JsonObject
            {
                ["selector"] = new JsonObject { ["automationId"] = replacementTextId },
                ["fields"] = new JsonArray("value", "window"),
                ["maxResults"] = 1,
            })));
            report["guarded_child_replacement_root"] = ResolveGuarded(replacementId, replacementWindows[0]);
            if (replacement.HasExited)
                throw new InvalidOperationException("The replacement exited before the guard observations.");
            allRefused = observations.All(item => item!["rejected"]!.GetValue<bool>());
            report["all_original_instance_guards_refused"] = allRefused;

            var reconnected = JsonRpcHandler.Handle("connect", new JsonObject
            {
                ["pid"] = replacement.Id,
                ["stealth"] = true,
            });
            if (!captured.IsClosed)
                throw new InvalidOperationException("Reconnect did not close the original retained handle.");
            var replacementHandle = RetainedHandle();
            var reconnectedFind = JsonRpcHandler.Handle("find_element", new JsonObject
            {
                ["automationId"] = replacementTextId,
            });
            var reconnectedQuery = JsonRpcHandler.Handle("ui_query", new JsonObject
            {
                ["selector"] = new JsonObject { ["automationId"] = replacementTextId },
                ["fields"] = new JsonArray("value"),
                ["maxResults"] = 1,
            });
            report["legitimate_reconnect"] = reconnected;
            report["reconnected_find"] = reconnectedFind;
            report["reconnected_query"] = reconnectedQuery;
            if (reconnected["connected"]?.GetValue<bool>() != true ||
                reconnectedFind["found"]?.GetValue<bool>() != true ||
                reconnectedFind["automationId"]?.GetValue<string>() != replacementTextId ||
                reconnectedQuery["elements"]?[0]?["value"]?.GetValue<string>() != "REPLACEMENT_MUST_NOT_BE_REACHED")
                throw new InvalidOperationException("An explicit reconnect did not bind the live replacement process.");
            report["reconnected_guarded"] = ResolveGuarded(replacementId, JsonRpcHandler.MainWindow!);
            JsonRpcHandler.Dispose();
            if (!replacementHandle.IsClosed || JsonRpcHandler.ProcessId != 0 ||
                JsonRpcHandler.MainWindow is not null || JsonRpcHandler.Stealth)
                throw new InvalidOperationException("Bridge disposal did not release the replacement binding.");
            report["reconnect_and_dispose_closed_handles"] = true;
        }
        finally
        {
            JsonRpcHandler.Dispose();
            if (original is not null)
            {
                report["original_drain"] = CloseControl(original);
                original.Dispose();
            }
            if (replacement is not null)
            {
                report["replacement_drain"] = CloseControl(replacement);
                replacement.Dispose();
            }
            report["foreground_before"] = foregroundBefore.ToInt64();
            report["foreground_after"] = GetForegroundWindow().ToInt64();
            if (restoreDebugPrivilege)
            {
                Process.EnterDebugMode();
                report["debug_privilege_restored"] = IsDebugPrivilegeEnabled();
            }
            Console.WriteLine(report.ToJsonString());
        }
        if (GetForegroundWindow() != foregroundBefore)
            throw new InvalidOperationException("The no-activation foreground guard failed.");
        if (!allRefused)
            throw new InvalidOperationException("The original connected process exited, but the actual resolver accepted its replacement PID.");
        return 0;
    }

    private static JsonNode ResolveGuarded(string windowId, FlaUI.Core.AutomationElements.AutomationElement window) =>
        ElementCommands.ResolveGuardedChild(new JsonObject
        {
            ["parent"] = new JsonObject { ["automationId"] = windowId + "_parent" },
            ["predicate"] = new JsonObject { ["automationId"] = windowId + "_guard" },
            ["maximumNodes"] = 32,
        }, JsonRpcHandler.Automation, window);

    private static SafeHandle RetainedHandle()
    {
        var retained = typeof(JsonRpcHandler).GetField("_connectedProcess", BindingFlags.NonPublic | BindingFlags.Static)
            ?.GetValue(null);
        return retained switch
        {
            Process process => process.SafeHandle,
            SafeProcessHandle handle => handle,
            _ => throw new InvalidOperationException("No retained process handle."),
        };
    }

    private static JsonObject Observe(string operation, Func<JsonNode> action)
    {
        try
        {
            return new JsonObject { ["operation"] = operation, ["rejected"] = false, ["result"] = action() };
        }
        catch (InvalidOperationException exception) when (
            exception.Message.Contains("process", StringComparison.OrdinalIgnoreCase) &&
            new[] { "exited", "instance", "identity", "alive", "changed" }.Any(
                word => exception.Message.Contains(word, StringComparison.OrdinalIgnoreCase)))
        {
            return new JsonObject { ["operation"] = operation, ["rejected"] = true, ["error"] = exception.Message };
        }
    }

    private static Process StartControl(string windowId, string textId, string value, bool limitedAccess = false)
    {
        var executable = Environment.ProcessPath ?? throw new InvalidOperationException("Missing probe executable.");
        var start = new ProcessStartInfo(executable)
        {
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardInput = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
        };
        if (string.Equals(Path.GetFileNameWithoutExtension(executable), "dotnet", StringComparison.OrdinalIgnoreCase))
            start.ArgumentList.Add(typeof(ConnectedProcessProbe).Assembly.Location);
        foreach (var argument in new[] { "--owned-window", windowId, textId, value })
            start.ArgumentList.Add(argument);
        if (limitedAccess)
            start.ArgumentList.Add("--limited-access");
        return Process.Start(start) ?? throw new InvalidOperationException("Owned control launch failed.");
    }

    private static JsonObject ReadReady(Process process)
    {
        var line = process.StandardOutput.ReadLineAsync().WaitAsync(TimeSpan.FromSeconds(20)).GetAwaiter().GetResult();
        var ready = JsonNode.Parse(line ?? "null")?.AsObject();
        if (ready?["kind"]?.GetValue<string>() != "ready" || ready["pid"]?.GetValue<int>() != process.Id)
            throw new InvalidOperationException("Owned nonactivating control did not become ready.");
        return ready;
    }

    private static JsonObject CloseControl(Process process)
    {
        if (!process.HasExited)
        {
            process.StandardInput.WriteLine("close");
            process.StandardInput.Flush();
            process.StandardInput.Close();
        }
        if (!process.WaitForExit(10_000) || process.ExitCode != 0)
            throw new InvalidOperationException("Owned control did not exit naturally with code zero.");
        return new JsonObject { ["pid"] = process.Id, ["exit_code"] = process.ExitCode, ["forced"] = false };
    }

    private static int RunOwnedWindow(string windowId, string textId, string value, bool limitedAccess)
    {
        var application = new Application { ShutdownMode = ShutdownMode.OnMainWindowClose };
        var right = GetSystemMetrics(76) + GetSystemMetrics(78);
        var window = new Window
        {
            Title = windowId, ShowActivated = false, ShowInTaskbar = false, Focusable = false,
            WindowStartupLocation = WindowStartupLocation.Manual,
            Left = right + 10_000, Top = GetSystemMetrics(77) + 32, Width = 360, Height = 140,
        };
        AutomationProperties.SetAutomationId(window, windowId);
        AutomationProperties.SetName(window, windowId);
        var text = new TextBox { Text = value, IsReadOnly = true, Focusable = false };
        AutomationProperties.SetAutomationId(text, textId);
        var guarded = new Button { Content = "guarded", Focusable = false };
        AutomationProperties.SetAutomationId(guarded, windowId + "_guard");
        var parent = new GroupBox { Content = guarded, Focusable = false };
        AutomationProperties.SetAutomationId(parent, windowId + "_parent");
        var panel = new StackPanel();
        panel.Children.Add(text);
        panel.Children.Add(parent);
        window.Content = panel;
        var activations = 0;
        var placementValid = false;
        window.Activated += (_, _) =>
        {
            activations++;
            window.Dispatcher.BeginInvoke(new Action(window.Close));
        };
        window.ContentRendered += (_, _) =>
        {
            var hwnd = new WindowInteropHelper(window).Handle;
            placementValid = GetWindowRect(hwnd, out var rect) && rect.Left >= right;
            if (!placementValid)
            {
                window.Close();
                return;
            }
            if (limitedAccess)
                RestrictOwnedProcessAccess();
            Console.WriteLine(new JsonObject
            {
                ["kind"] = "ready", ["pid"] = Environment.ProcessId, ["hwnd"] = hwnd.ToInt64(),
                ["window_id"] = windowId, ["activations"] = activations,
            }.ToJsonString());
        };
        var close = System.Threading.Tasks.Task.Run(() => Console.In.ReadLine());
        var clock = Stopwatch.StartNew();
        var timer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(25) };
        timer.Tick += (_, _) =>
        {
            if (close.IsCompleted || clock.Elapsed.TotalSeconds >= 90)
                window.Close();
        };
        timer.Start();
        application.Run(window);
        timer.Stop();
        return placementValid && activations == 0 && close.IsCompleted ? 0 : 2;
    }

    private static bool IsDebugPrivilegeEnabled()
    {
        using var identity = System.Security.Principal.WindowsIdentity.GetCurrent();
        if (!LookupPrivilegeValue(null, "SeDebugPrivilege", out var debugLuid))
            throw new Win32Exception(Marshal.GetLastWin32Error());
        _ = GetTokenInformation(identity.AccessToken, 3, IntPtr.Zero, 0, out var length);
        if (length <= 0)
            throw new Win32Exception(Marshal.GetLastWin32Error());
        var buffer = Marshal.AllocHGlobal(length);
        try
        {
            if (!GetTokenInformation(identity.AccessToken, 3, buffer, length, out _))
                throw new Win32Exception(Marshal.GetLastWin32Error());
            var count = Marshal.ReadInt32(buffer);
            for (var index = 0; index < count; index++)
            {
                var offset = 4 + index * 12;
                if (Marshal.ReadInt64(buffer, offset) == debugLuid)
                    return (Marshal.ReadInt32(buffer, offset + 8) & 2) != 0;
            }
            return false;
        }
        finally
        {
            Marshal.FreeHGlobal(buffer);
        }
    }

    private static void RestrictOwnedProcessAccess()
    {
        if (!ConvertStringSecurityDescriptorToSecurityDescriptor(
                "D:(A;;0x00101000;;;WD)", 1, out var descriptor, out _))
            throw new Win32Exception(Marshal.GetLastWin32Error());
        try
        {
            if (!SetKernelObjectSecurity(GetCurrentProcess(), 4, descriptor))
                throw new Win32Exception(Marshal.GetLastWin32Error());
        }
        finally
        {
            _ = LocalFree(descriptor);
        }
    }

    [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool LookupPrivilegeValue(string? system, string name, out long luid);
    [DllImport("advapi32.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool GetTokenInformation(
        SafeAccessTokenHandle token, int informationClass, IntPtr buffer, int length, out int required);
    [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool ConvertStringSecurityDescriptorToSecurityDescriptor(
        string descriptor, uint revision, out IntPtr securityDescriptor, out uint size);
    [DllImport("advapi32.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool SetKernelObjectSecurity(IntPtr handle, uint information, IntPtr descriptor);
    [DllImport("kernel32.dll")]
    private static extern IntPtr GetCurrentProcess();
    [DllImport("kernel32.dll")]
    private static extern IntPtr LocalFree(IntPtr memory);
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern SafeProcessHandle OpenProcess(uint access, [MarshalAs(UnmanagedType.Bool)] bool inherit, int pid);
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern uint WaitForSingleObject(SafeProcessHandle process, uint milliseconds);
    [DllImport("kernel32.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool GetExitCodeProcess(SafeProcessHandle process, out uint exitCode);

    [DllImport("user32.dll")]
    private static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")]
    private static extern int GetSystemMetrics(int index);
    [DllImport("user32.dll")]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool GetWindowRect(IntPtr hwnd, out NativeRect rect);
    [StructLayout(LayoutKind.Sequential)]
    private struct NativeRect { public int Left, Top, Right, Bottom; }
}
""",
        encoding="utf-8",
    )
    command = [
        "dotnet",
        "run",
        "--project",
        str(probe_project),
        "-c",
        "Release",
        "--nologo",
        "--disable-build-servers",
        f"-p:ArtifactsPath={bridge_identity_probe_output / 'artifacts'}",
    ]
    if limited_access:
        command.extend(["--", "--limited-access"])
    source_paths = (
        bridge_project,
        PROJECT_ROOT / "bridge" / "JsonRpcHandler.cs",
        PROJECT_ROOT / "bridge" / "Commands" / "ElementCommands.cs",
        PROJECT_ROOT / "bridge" / "Commands" / "SnapshotCommands.cs",
    )
    before = {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in source_paths}
    with patch.object(
        test_host_proxy, "TEST_OUTPUT_ROOT", bridge_identity_probe_output / "child-env"
    ):
        child_env = test_host_proxy._test_child_env()
    probe = subprocess.run(
        command,
        cwd=PROJECT_ROOT,
        env=child_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=180,
        check=False,
    )
    after = {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in source_paths}
    (tmp_path / "process-instance-probe-result.json").write_text(
        json.dumps(
            {
                "command": command,
                "exit_code": probe.returncode,
                "stdout": probe.stdout,
                "stderr": probe.stderr,
                "source_sha256_before": before,
                "source_sha256_after": after,
                "source_unchanged": before == after,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    assert before == after, "Bridge sources changed during the identity probe"
    assert probe.returncode == 0, probe.stdout + probe.stderr
    result = json.loads(probe.stdout.strip().splitlines()[-1])
    assert result["all_original_instance_guards_refused"] is True
    assert result["foreground_before"] == result["foreground_after"]
    assert result["original_drain"]["exit_code"] == result["replacement_drain"]["exit_code"] == 0
    assert result["failed_connect_preserved_binding"] is True
    assert result["reconnect_and_dispose_closed_handles"] is True
    assert result["original_guarded"]["status"] == "ADMITTED"
    assert result["reconnected_guarded"]["status"] == "ADMITTED"
    assert result["terminated_original"]["rejected"] is True
    assert result["identity_check_allocated_bytes"] == 0
    assert result["guarded_child_replacement_root"] == {
        "status": "BLOCKED",
        "reason": "PROCESS_MISMATCH",
        "match_count": 0,
    }
    assert result["runtime"].startswith("8.")
    if limited_access:
        assert result["debug_privilege_enabled_during_dacl_probe"] is False
        if result["debug_privilege_enabled_before"]:
            assert result["debug_privilege_restored"] is True
        assert result["all_access_denied"] is True
        assert result["limited_query_and_wait_succeeded"] is True


def test_bridge_typed_bitblt_fallback_has_no_legacy_lossless_authority() -> None:
    command = (PROJECT_ROOT / "bridge" / "Commands" / "ScreenshotCommands.cs").read_text(
        encoding="utf-8"
    )

    fallback_start = command.index(
        "private static JsonObject CaptureEvidenceWithVerifiedBitBltFallback"
    )
    fallback_end = command.index(
        "private static (int width, int height) GetWindowSize", fallback_start
    )
    fallback_capture = command[fallback_start:fallback_end]

    assert 'result["method"] = "PrintWindow";' not in fallback_capture
    assert 'result["evidence_grade"] = "lossless_raster";' not in fallback_capture
    assert 'result["printwindow_analysis"]' in fallback_capture


def test_native_calibration_black_mode_paints_the_complete_bitblt_raster() -> None:
    main_window = (
        PROJECT_ROOT / "tests" / "fixtures" / "WpfSmokeApp" / "MainWindow.xaml.cs"
    ).read_text(encoding="utf-8")
    fixture = (
        PROJECT_ROOT / "tests" / "fixtures" / "WpfSmokeApp" / "NativeCalibrationWindow.cs"
    ).read_text(encoding="utf-8")

    assert (
        'Environment.GetEnvironmentVariable("NETCOREDBG_TEST_CAPTURE_CALIBRATION")' in main_window
    )
    assert "new NativeCalibrationWindow(" in main_window
    assert 'drawMarker: _captureCalibrationMode == "marker"' in main_window
    assert "private const uint WsPopup = 0x80000000;" in fixture
    assert "var style = _drawMarker ? WsOverlappedWindow : WsPopup;" in fixture
    assert "style | WsVisible" in fixture
    assert "GetClientRect(hwnd, out var clientRect)" in fixture
    assert "PatBlt(hdc, 0, 0, clientRect.Right - clientRect.Left" in fixture


def test_bridge_printwindow_rejects_mismatched_capture_snapshots() -> None:
    command = (PROJECT_ROOT / "bridge" / "Commands" / "ScreenshotCommands.cs").read_text(
        encoding="utf-8"
    )

    assert "var printWindowBefore = ReadCaptureSnapshot(hwnd);" in command
    assert "CaptureSnapshot printWindowAfter;" in command
    assert "printWindowAfter = ReadCaptureSnapshot(hwnd);" in command
    assert "EnsureStableCaptureSnapshot(printWindowBefore, printWindowAfter);" in command


def test_primary_printwindow_evidence_path_does_not_capture_bitblt() -> None:
    command = (PROJECT_ROOT / "bridge" / "Commands" / "ScreenshotCommands.cs").read_text(
        encoding="utf-8"
    )

    evidence_start = command.index("private static JsonObject CaptureEvidenceWithPrintWindow")
    evidence_end = command.index(
        "private static JsonObject CaptureEvidenceWithVerifiedBitBltFallback", evidence_start
    )
    primary_printwindow_capture = command[evidence_start:evidence_end]

    assert "CaptureEvidenceWithFlashFocusBitBlt" not in primary_printwindow_capture
    assert "CaptureBitmapWithBitBlt" not in primary_printwindow_capture


def test_bridge_window_ensure_foreground_skips_only_in_stealth_mode() -> None:
    command = (PROJECT_ROOT / "bridge" / "Commands" / "WindowCommands.cs").read_text(
        encoding="utf-8"
    )

    assert "if (JsonRpcHandler.Stealth)" in command
    assert 'Program.Log("stealth: skipping foreground");' in command
    assert "SetForegroundWindow(hwnd)" in command
    assert "ShowWindow(hwnd, showCmd)" in command


def test_bridge_foreground_helpers_all_check_stealth_before_set_foreground() -> None:
    for relative_path in [
        "bridge/Commands/InputCommands.cs",
        "bridge/Commands/FocusCommands.cs",
        "bridge/Commands/ClickCommands.cs",
    ]:
        command = (PROJECT_ROOT / relative_path).read_text(encoding="utf-8")
        guard_index = command.index("if (JsonRpcHandler.Stealth)")
        foreground_index = command.index("SetForegroundWindow(hwnd)")

        assert guard_index < foreground_index, relative_path
        assert 'Program.Log("stealth: skipping foreground");' in command


def test_session_manager_defaults_stealth_mode_false(mock_netcoredbg_path) -> None:
    from netcoredbg_mcp.session.manager import SessionManager

    session = SessionManager("/fake/netcoredbg")

    assert session.stealth_mode is False


def test_session_manager_launch_stores_stealth_mode_source_contract() -> None:
    manager = (PROJECT_ROOT / "src" / "netcoredbg_mcp" / "session" / "manager.py").read_text(
        encoding="utf-8"
    )

    assert "self._stealth_mode = False" in manager
    assert "def stealth_mode(self) -> bool:" in manager
    assert "stealth_mode: bool = False" in manager
    assert "self._stealth_mode = stealth_mode" in manager
    assert "saved_foreground_hwnd = get_foreground_window() if stealth_mode else None" in manager
    assert "_restore_foreground_after_stealth_launch(saved_foreground_hwnd)" in manager
    assert "asyncio.create_task(" in manager
    assert "if debuggee_pid is None:" in manager


@pytest.mark.asyncio
async def test_session_manager_stealth_launch_restores_while_safe(
    monkeypatch,
) -> None:
    from netcoredbg_mcp.session.manager import SessionManager

    manager = SessionManager.__new__(SessionManager)
    manager._state = SimpleNamespace(process_id=42)
    restored: list[int] = []

    foregrounds = iter([900, 900, 777])
    monkeypatch.setattr(
        "netcoredbg_mcp.session.manager.get_foreground_window",
        lambda: next(foregrounds),
    )
    monkeypatch.setattr(
        "netcoredbg_mcp.session.manager.get_window_process_id",
        lambda hwnd: 42 if hwnd == 900 else 100,
    )
    monkeypatch.setattr(
        "netcoredbg_mcp.session.manager.restore_foreground_window",
        lambda hwnd: restored.append(hwnd) is None or True,
    )
    sleep = AsyncMock()
    monkeypatch.setattr("netcoredbg_mcp.session.manager.asyncio.sleep", sleep)

    await manager._restore_foreground_after_stealth_launch(123)

    assert restored == [123, 123]
    assert sleep.await_count == 2


@pytest.mark.asyncio
async def test_session_manager_stealth_restore_keeps_event_loop_responsive(monkeypatch) -> None:
    from netcoredbg_mcp.session.manager import SessionManager

    manager = SessionManager.__new__(SessionManager)
    manager._state = SimpleNamespace(process_id=42)

    entered_restore = threading.Event()
    release_restore = threading.Event()

    def blocking_restore(_: int | None) -> bool:
        entered_restore.set()
        release_restore.wait(timeout=1)
        return False

    monkeypatch.setattr(manager, "_restore_foreground_if_safe", blocking_restore)
    heartbeat = asyncio.Event()

    async def signal_heartbeat() -> None:
        while not entered_restore.is_set():
            await asyncio.sleep(0)
        heartbeat.set()
        release_restore.set()

    restore_task = asyncio.create_task(manager._restore_foreground_after_stealth_launch(123))
    heartbeat_task = asyncio.create_task(signal_heartbeat())
    await asyncio.wait_for(heartbeat.wait(), timeout=0.1)
    await restore_task
    await heartbeat_task


def test_session_manager_stealth_restore_waits_for_process_id(monkeypatch) -> None:
    from netcoredbg_mcp.session.manager import SessionManager

    manager = SessionManager.__new__(SessionManager)
    manager._state = SimpleNamespace(process_id=None)

    restore = MagicMock(return_value=True)
    monkeypatch.setattr("netcoredbg_mcp.session.manager.restore_foreground_window", restore)

    assert manager._restore_foreground_if_safe(123) is True
    restore.assert_not_called()


def test_session_manager_stealth_restore_waits_for_known_foreground_owner(monkeypatch) -> None:
    from netcoredbg_mcp.session.manager import SessionManager

    manager = SessionManager.__new__(SessionManager)
    manager._state = SimpleNamespace(process_id=42)

    monkeypatch.setattr("netcoredbg_mcp.session.manager.get_foreground_window", lambda: 900)
    monkeypatch.setattr("netcoredbg_mcp.session.manager.get_window_process_id", lambda hwnd: None)
    restore = MagicMock(return_value=True)
    monkeypatch.setattr("netcoredbg_mcp.session.manager.restore_foreground_window", restore)

    assert manager._restore_foreground_if_safe(123) is True
    restore.assert_not_called()


@pytest.mark.asyncio
async def test_session_manager_waits_for_entire_active_stealth_restore_sequence_without_canceling_retries() -> (
    None
):
    from netcoredbg_mcp.session.manager import SessionManager

    manager = SessionManager.__new__(SessionManager)
    manager._state = SimpleNamespace(process_id=42)
    release_worker = asyncio.Event()
    release_outer = asyncio.Event()

    async def worker() -> bool:
        await release_worker.wait()
        return True

    async def restore_sequence() -> None:
        await release_outer.wait()

    outer = asyncio.create_task(restore_sequence())
    tracked_worker = asyncio.create_task(worker())
    manager._stealth_foreground_restore_task = outer
    manager._stealth_foreground_restore_worker = tracked_worker
    join = asyncio.create_task(manager.wait_for_pending_stealth_foreground_restore())

    await asyncio.sleep(0)
    assert not join.done()
    assert not outer.done()

    release_worker.set()
    await tracked_worker
    await asyncio.sleep(0)
    assert not join.done()
    assert not outer.done()

    release_outer.set()
    assert await join is True

    assert outer.done()
    assert manager._stealth_foreground_restore_task is None
    assert manager._stealth_foreground_restore_worker is None


@pytest.mark.asyncio
async def test_session_manager_observation_waits_for_stealth_restore_retry_delay(
    monkeypatch,
) -> None:
    from netcoredbg_mcp.session.manager import SessionManager

    manager = SessionManager.__new__(SessionManager)
    manager._state = SimpleNamespace(process_id=42)
    manager._stealth_foreground_restore_worker = None
    retry_delay_entered = asyncio.Event()
    release_retry = asyncio.Event()
    restore_attempts: list[int] = []
    yield_to_loop = asyncio.sleep

    async def controlled_sleep(delay_seconds: float) -> None:
        assert delay_seconds == 0.05
        retry_delay_entered.set()
        await release_retry.wait()

    async def immediate_to_thread(callback, *args, **kwargs):
        return callback(*args, **kwargs)

    def restore_foreground(_: int | None) -> bool:
        restore_attempts.append(len(restore_attempts) + 1)
        return len(restore_attempts) == 1

    monkeypatch.setattr("netcoredbg_mcp.session.manager.asyncio.sleep", controlled_sleep)
    monkeypatch.setattr("netcoredbg_mcp.session.manager.asyncio.to_thread", immediate_to_thread)
    monkeypatch.setattr(manager, "_restore_foreground_if_safe", restore_foreground)
    outer = asyncio.create_task(manager._restore_foreground_after_stealth_launch(123))
    manager._stealth_foreground_restore_task = outer
    outer.add_done_callback(manager._finish_stealth_foreground_restore_task)
    observation = None

    try:
        await asyncio.wait_for(retry_delay_entered.wait(), timeout=0.1)
        assert manager._stealth_foreground_restore_worker is None

        observation = asyncio.create_task(manager.wait_for_pending_stealth_foreground_restore())
        await yield_to_loop(0)

        assert not observation.done()
        assert restore_attempts == [1]

        release_retry.set()
        assert await observation is True
        assert restore_attempts == [1, 2]
    finally:
        release_retry.set()
        tasks = [outer]
        if observation is not None:
            tasks.append(observation)
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_session_manager_waits_for_active_stealth_restore_before_foreground_mutation(
    monkeypatch,
) -> None:
    from netcoredbg_mcp.session.manager import SessionManager

    manager = SessionManager.__new__(SessionManager)
    manager._state = SimpleNamespace(process_id=42)
    entered_restore = threading.Event()
    release_restore = threading.Event()
    restored: list[str] = []

    def blocking_restore(_: int | None) -> bool:
        entered_restore.set()
        release_restore.wait(timeout=1)
        restored.append("restore")
        return False

    monkeypatch.setattr(manager, "_restore_foreground_if_safe", blocking_restore)
    manager._stealth_foreground_restore_task = asyncio.create_task(
        manager._restore_foreground_after_stealth_launch(123)
    )
    await asyncio.wait_for(asyncio.to_thread(entered_restore.wait), timeout=0.1)

    cancellation = asyncio.create_task(manager.cancel_pending_stealth_foreground_restore())
    await asyncio.sleep(0)
    assert not cancellation.done()

    release_restore.set()
    await cancellation
    assert restored == ["restore"]
    assert manager._stealth_foreground_restore_task is None


@pytest.mark.asyncio
async def test_session_manager_keeps_restore_joined_across_concurrent_callers(
    monkeypatch,
) -> None:
    from netcoredbg_mcp.session.manager import SessionManager

    manager = SessionManager.__new__(SessionManager)
    manager._state = SimpleNamespace(process_id=42)
    entered_restore = threading.Event()
    release_restore = threading.Event()

    def blocking_restore(_: int | None) -> bool:
        entered_restore.set()
        release_restore.wait(timeout=1)
        return False

    monkeypatch.setattr(manager, "_restore_foreground_if_safe", blocking_restore)
    outer = asyncio.create_task(manager._restore_foreground_after_stealth_launch(123))
    manager._stealth_foreground_restore_task = outer
    outer.add_done_callback(manager._finish_stealth_foreground_restore_task)
    await asyncio.wait_for(asyncio.to_thread(entered_restore.wait), timeout=0.1)

    first = asyncio.create_task(manager.cancel_pending_stealth_foreground_restore())
    for _ in range(10):
        if outer.cancelling():
            break
        await asyncio.sleep(0)
    assert outer.cancelling()

    second = asyncio.create_task(manager.cancel_pending_stealth_foreground_restore())
    for _ in range(10):
        if outer.done():
            break
        await asyncio.sleep(0)

    third = asyncio.create_task(manager.cancel_pending_stealth_foreground_restore())
    await asyncio.sleep(0)
    assert not any(task.done() for task in (first, second, third))

    release_restore.set()
    await asyncio.gather(first, second, third)


@pytest.mark.asyncio
async def test_session_manager_joins_restore_worker_without_outer_task() -> None:
    from netcoredbg_mcp.session.manager import SessionManager

    manager = SessionManager.__new__(SessionManager)
    release_worker = asyncio.Event()

    async def worker() -> bool:
        await release_worker.wait()
        return False

    manager._stealth_foreground_restore_task = None
    tracked_worker = asyncio.create_task(worker())
    manager._stealth_foreground_restore_worker = tracked_worker
    join = asyncio.create_task(manager.cancel_pending_stealth_foreground_restore())
    await asyncio.sleep(0)
    assert not join.done()

    release_worker.set()
    assert await join is True
    assert tracked_worker.done()
    assert manager._stealth_foreground_restore_worker is None


@pytest.mark.asyncio
async def test_session_manager_reports_when_no_restore_work_is_pending() -> None:
    from netcoredbg_mcp.session.manager import SessionManager

    manager = SessionManager.__new__(SessionManager)
    manager._stealth_foreground_restore_task = None
    manager._stealth_foreground_restore_worker = None
    manager._stealth_foreground_restore_join_task = None

    assert await manager.wait_for_pending_stealth_foreground_restore() is False
    assert await manager.cancel_pending_stealth_foreground_restore() is False


@pytest.mark.asyncio
async def test_session_manager_reconciles_canceled_restore_worker() -> None:
    from netcoredbg_mcp.session.manager import SessionManager

    manager = SessionManager.__new__(SessionManager)
    worker = asyncio.create_task(asyncio.sleep(60))
    worker.cancel()
    try:
        await worker
    except asyncio.CancelledError:
        pass

    manager._stealth_foreground_restore_task = None
    manager._stealth_foreground_restore_worker = worker
    await manager.cancel_pending_stealth_foreground_restore()

    assert manager._stealth_foreground_restore_worker is None


@pytest.mark.asyncio
async def test_session_manager_preserves_joiner_cancellation_during_restore_cleanup() -> None:
    from netcoredbg_mcp.session.manager import SessionManager

    manager = SessionManager.__new__(SessionManager)
    restore_cancelling = asyncio.Event()
    release_restore = asyncio.Event()

    async def restore() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            restore_cancelling.set()
            await release_restore.wait()
            raise

    manager._stealth_foreground_restore_task = asyncio.create_task(restore())
    manager._stealth_foreground_restore_worker = None
    join = asyncio.create_task(manager.cancel_pending_stealth_foreground_restore())
    try:
        await restore_cancelling.wait()
        join.cancel()
        with pytest.raises(asyncio.CancelledError):
            await join
    finally:
        release_restore.set()
        with contextlib.suppress(asyncio.CancelledError):
            await manager._stealth_foreground_restore_task


@pytest.mark.asyncio
async def test_ui_tree_keeps_pending_stealth_restore_without_process_id() -> None:
    from netcoredbg_mcp.session.manager import DebugState
    from netcoredbg_mcp.tools.ui import register_ui_tools

    pending_restore = AsyncMock()
    session = SimpleNamespace(
        process_registry=None,
        state=SimpleNamespace(state=DebugState.RUNNING, process_id=None),
        stealth_mode=True,
        cancel_pending_stealth_foreground_restore=pending_restore,
    )
    registry = ToolRegistry()
    register_ui_tools(registry, session, check_session_access=lambda _ctx: None)

    response = await registry.tools["ui_get_window_tree"]()

    assert response["error"].startswith("Process ID not available")
    pending_restore.assert_not_awaited()


@pytest.mark.asyncio
async def test_ui_tree_waits_for_pending_restore_without_canceling_retry() -> None:
    from netcoredbg_mcp.session.manager import DebugState
    from netcoredbg_mcp.tools.ui import register_ui_tools

    wait_restore = AsyncMock()
    cancel_restore = AsyncMock()
    backend = SimpleNamespace(
        process_id=42,
        get_window_tree=AsyncMock(return_value={"windows": [], "count": 0}),
    )
    session = SimpleNamespace(
        process_registry=None,
        state=SimpleNamespace(state=DebugState.RUNNING, process_id=42),
        stealth_mode=True,
        wait_for_pending_stealth_foreground_restore=wait_restore,
        cancel_pending_stealth_foreground_restore=cancel_restore,
    )
    registry = ToolRegistry()

    with patch("netcoredbg_mcp.ui.backend.create_backend", return_value=backend):
        register_ui_tools(registry, session, check_session_access=lambda _ctx: None)
        response = await registry.tools["ui_get_window_tree"]()

    assert response["data"]["count"] == 0
    wait_restore.assert_awaited_once_with()
    cancel_restore.assert_not_awaited()


@pytest.mark.asyncio
async def test_ui_find_element_binds_after_pending_restore() -> None:
    from netcoredbg_mcp.session.manager import DebugState
    from netcoredbg_mcp.tools.ui import register_ui_tools

    target = {"name": "launch-window"}
    connection_targets: list[str] = []

    class Backend:
        process_id: int | None = None
        bound_target: str | None = None

        async def find_element(self, **_kwargs: Any) -> dict[str, Any]:
            return {
                "status": "PASS",
                "automationId": "Ready",
                "name": self.bound_target,
            }

    backend = Backend()

    async def wait_for_restore() -> bool:
        target["name"] = "main-window"
        return True

    async def connect_backend(backend_arg: Backend, process_id: int, **_kwargs: Any) -> None:
        backend_arg.process_id = process_id
        backend_arg.bound_target = target["name"]
        connection_targets.append(target["name"])

    session = SimpleNamespace(
        process_registry=None,
        state=SimpleNamespace(state=DebugState.RUNNING, process_id=42),
        stealth_mode=True,
        wait_for_pending_stealth_foreground_restore=AsyncMock(side_effect=wait_for_restore),
        cancel_pending_stealth_foreground_restore=AsyncMock(),
    )
    registry = ToolRegistry()
    with (
        patch("netcoredbg_mcp.ui.backend.create_backend", return_value=backend),
        patch("netcoredbg_mcp.ui.backend.connect_backend", side_effect=connect_backend),
    ):
        register_ui_tools(registry, session, check_session_access=lambda _ctx: None)
        response = await registry.tools["ui_find_element"](automation_id="Ready")

    assert response["data"]["name"] == "main-window"
    assert connection_targets[-1] == "main-window"
    session.cancel_pending_stealth_foreground_restore.assert_not_awaited()


@pytest.mark.asyncio
async def test_ui_annotated_screenshot_waits_for_pending_restore_without_canceling_retry(
    monkeypatch,
) -> None:
    from netcoredbg_mcp.session.manager import DebugState
    from netcoredbg_mcp.tools.ui import register_ui_tools

    wait_restore = AsyncMock()
    cancel_restore = AsyncMock()
    backend = SimpleNamespace(process_id=42)
    session = SimpleNamespace(
        process_registry=None,
        state=SimpleNamespace(state=DebugState.RUNNING, process_id=42),
        stealth_mode=True,
        wait_for_pending_stealth_foreground_restore=wait_restore,
        cancel_pending_stealth_foreground_restore=cancel_restore,
    )
    registry = ToolRegistry()

    monkeypatch.setattr("netcoredbg_mcp.ui.screenshot.get_hwnd_for_pid", lambda _pid: 123)
    monkeypatch.setattr("netcoredbg_mcp.ui.screenshot.capture_window", lambda _hwnd: (b"png", 1, 1))
    monkeypatch.setattr(
        "netcoredbg_mcp.ui.screenshot.analyze_screenshot_frame",
        lambda _png: {"probable_black": True},
    )
    with patch("netcoredbg_mcp.ui.backend.create_backend", return_value=backend):
        register_ui_tools(registry, session, check_session_access=lambda _ctx: None)
        response = await registry.tools["ui_take_annotated_screenshot"](SimpleNamespace())

    assert response["classification"] == "PROBABLE_BLACK_FRAME"
    wait_restore.assert_awaited_once_with()
    cancel_restore.assert_not_awaited()


@pytest.mark.asyncio
async def test_ui_annotated_screenshot_resolves_hwnd_after_pending_restore(monkeypatch) -> None:
    from netcoredbg_mcp.session.manager import DebugState
    from netcoredbg_mcp.tools.ui import register_ui_tools

    active_hwnd = {"value": 101}
    captured_hwnds: list[int] = []

    async def wait_for_restore() -> None:
        active_hwnd["value"] = 202

    session = SimpleNamespace(
        process_registry=None,
        state=SimpleNamespace(state=DebugState.RUNNING, process_id=42),
        stealth_mode=True,
        wait_for_pending_stealth_foreground_restore=AsyncMock(side_effect=wait_for_restore),
        cancel_pending_stealth_foreground_restore=AsyncMock(),
    )
    backend = SimpleNamespace(process_id=42)
    registry = ToolRegistry()

    monkeypatch.setattr(
        "netcoredbg_mcp.ui.screenshot.get_hwnd_for_pid",
        lambda _pid: active_hwnd["value"],
    )
    monkeypatch.setattr(
        "netcoredbg_mcp.ui.screenshot.capture_window",
        lambda hwnd: captured_hwnds.append(hwnd) or (b"png", 1, 1),
    )
    monkeypatch.setattr(
        "netcoredbg_mcp.ui.screenshot.analyze_screenshot_frame",
        lambda _png: {"probable_black": True},
    )
    with patch("netcoredbg_mcp.ui.backend.create_backend", return_value=backend):
        register_ui_tools(registry, session, check_session_access=lambda _ctx: None)
        response = await registry.tools["ui_take_annotated_screenshot"](SimpleNamespace())

    assert response["classification"] == "PROBABLE_BLACK_FRAME"
    assert captured_hwnds == [202]
    session.cancel_pending_stealth_foreground_restore.assert_not_awaited()


@pytest.mark.asyncio
async def test_ui_screenshot_waits_for_restore_before_bridge_capture(tmp_path) -> None:
    from PIL import Image

    from netcoredbg_mcp.tools.ui import register_ui_tools

    png = io.BytesIO()
    Image.new("RGB", (8, 8), (255, 255, 255)).save(png, format="PNG")
    backend = _typed_bitblt_backend(_typed_bitblt_bridge_screenshot(png.getvalue()))
    session = _stealth_evidence_session(tmp_path, [])
    cancel_restore = AsyncMock()
    session.cancel_pending_stealth_foreground_restore = cancel_restore

    async def capture_after_join(*args, **kwargs):
        assert cancel_restore.await_count == 1
        return _typed_bitblt_bridge_screenshot(png.getvalue())

    backend._client.call.side_effect = capture_after_join
    registry = ToolRegistry()
    with patch("netcoredbg_mcp.ui.backend.create_backend", return_value=backend):
        register_ui_tools(registry, session, check_session_access=lambda _ctx: None)
        await registry.tools["ui_take_screenshot"](
            SimpleNamespace(),
            evidence=True,
            format="png",
            expected_hwnd=777,
            expected_physical_width=8,
            expected_physical_height=8,
        )

    cancel_restore.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_ui_screenshot_rebinds_bridge_after_restore() -> None:
    from PIL import Image

    from netcoredbg_mcp.session.manager import DebugState
    from netcoredbg_mcp.tools.ui import register_ui_tools
    from netcoredbg_mcp.ui.flaui_client import FlaUIBackend

    png = io.BytesIO()
    Image.new("RGB", (8, 8), (255, 255, 255)).save(png, format="PNG")
    target = {"name": "launch-window"}
    bound_target = {"name": None}
    connection_targets: list[str] = []
    backend = FlaUIBackend.__new__(FlaUIBackend)
    backend._process_id = None
    backend._client = MagicMock()

    async def wait_for_restore() -> bool:
        target["name"] = "main-window"
        return True

    async def connect_backend(backend_arg: FlaUIBackend, process_id: int, **_kwargs: Any) -> None:
        backend_arg._process_id = process_id
        bound_target["name"] = target["name"]
        connection_targets.append(target["name"])

    async def bridge_screenshot(_method: str, _request: dict[str, Any]) -> dict[str, Any]:
        assert bound_target["name"] == "main-window"
        return {
            "base64": base64.b64encode(png.getvalue()).decode("ascii"),
            "width": 8,
            "height": 8,
            "method": "PrintWindow",
        }

    backend._client.call = AsyncMock(side_effect=bridge_screenshot)
    session = SimpleNamespace(
        process_registry=None,
        state=SimpleNamespace(state=DebugState.RUNNING, process_id=42),
        stealth_mode=True,
        session_id=None,
        cancel_pending_stealth_foreground_restore=AsyncMock(side_effect=wait_for_restore),
    )
    registry = ToolRegistry()
    with (
        patch("netcoredbg_mcp.ui.backend.create_backend", return_value=backend),
        patch("netcoredbg_mcp.ui.backend.connect_backend", side_effect=connect_backend),
    ):
        register_ui_tools(registry, session, check_session_access=lambda _ctx: None)
        content = await registry.tools["ui_take_screenshot"](SimpleNamespace(), format="png")

    assert isinstance(content, list), content
    assert connection_targets == ["launch-window", "main-window"]


@pytest.mark.asyncio
async def test_ui_take_screenshot_connect_failure_preserves_pending_restore() -> None:
    from netcoredbg_mcp.session.manager import DebugState
    from netcoredbg_mcp.tools.ui import register_ui_tools

    events: list[str] = []
    backend = SimpleNamespace(process_id=None)

    async def fail_connect(*_args, **_kwargs) -> None:
        events.append("connect")
        raise asyncio.TimeoutError("connect timeout")

    async def cancel_restore() -> None:
        events.append("cancel")

    session = SimpleNamespace(
        process_registry=None,
        state=SimpleNamespace(state=DebugState.RUNNING, process_id=42),
        stealth_mode=True,
        cancel_pending_stealth_foreground_restore=AsyncMock(side_effect=cancel_restore),
    )
    registry = ToolRegistry()

    with (
        patch("netcoredbg_mcp.ui.backend.create_backend", return_value=backend),
        patch(
            "netcoredbg_mcp.ui.backend.connect_backend",
            AsyncMock(side_effect=fail_connect),
        ),
    ):
        register_ui_tools(registry, session, check_session_access=lambda _ctx: None)
        response = await registry.tools["ui_take_screenshot"](SimpleNamespace())

    assert response["error"] == "connect timeout"
    assert events == ["connect"]
    session.cancel_pending_stealth_foreground_restore.assert_not_awaited()


@pytest.mark.asyncio
async def test_session_manager_stop_cancels_stealth_foreground_restore_task() -> None:
    from netcoredbg_mcp.session.manager import DebugState, SessionManager

    async def sleepy_restore() -> None:
        await asyncio.sleep(60)

    with patch("netcoredbg_mcp.session.manager.DAPClient"):
        manager = SessionManager()
    task = asyncio.create_task(sleepy_restore())
    manager._stealth_foreground_restore_task = task
    manager._client = SimpleNamespace(
        is_running=False,
        adapter_owner=None,
        adapter_cleanup_owner=None,
        adapter_pid=None,
        stop=AsyncMock(),
    )
    manager._process_registry = SimpleNamespace(cleanup_all=MagicMock())
    manager._session_id = None
    manager._state.state = DebugState.RUNNING
    manager._state_listeners = []
    manager._initialized_event = asyncio.Event()
    manager._execution_event = asyncio.Event()
    manager._runtime_smoke = SimpleNamespace(reset=MagicMock())
    manager._output_bytes = 1

    result = await manager.stop()

    assert result == {"success": True}
    assert task.cancelled()
    assert manager._stealth_foreground_restore_task is None
    manager._process_registry.cleanup_all.assert_not_called()
    manager._runtime_smoke.reset.assert_called_once_with()


@pytest.mark.asyncio
async def test_session_manager_stealth_launch_defers_foreground_restore_until_ui_ready(
    tmp_path,
    monkeypatch,
) -> None:
    """RED for #251: launch must not restore foreground before a UI readiness signal exists."""
    from netcoredbg_mcp.dap import DAPResponse
    from netcoredbg_mcp.session.manager import DebugState, SessionManager

    class FakeLaunchClient:
        is_running = True
        netcoredbg_path = str(tmp_path / "netcoredbg.exe")
        capabilities: dict[str, Any] = {}

        async def set_exception_breakpoints(
            self,
            filters: list[str] | None = None,
        ) -> DAPResponse:
            return DAPResponse(1, 1, True, "setExceptionBreakpoints")

        async def launch(self, **_kwargs: Any) -> DAPResponse:
            return DAPResponse(1, 1, True, "launch")

        async def configuration_done(self) -> DAPResponse:
            return DAPResponse(1, 1, True, "configurationDone")

    program = tmp_path / "WpfSmokeApp.dll"
    program.write_bytes(b"")

    with patch("netcoredbg_mcp.session.manager.DAPClient"):
        manager = SessionManager()
    manager._client = FakeLaunchClient()
    manager._state.state = DebugState.IDLE
    manager._initialized_event = asyncio.Event()
    manager._execution_event = asyncio.Event()
    manager._initialized_event.set()
    manager._breakpoints = SimpleNamespace(
        function_breakpoints=[],
        file_breakpoints={},
        hit_counts={},
    )
    manager._state_listeners = []
    manager._last_version_warning = None
    manager._stealth_mode = False
    manager._stealth_foreground_restore_task = None
    manager._last_launch_config = None
    manager._session_id = None
    manager._sync_all_breakpoints = AsyncMock()
    manager._enable_hot_reload_if_supported = AsyncMock()
    manager.check_dbgshim_compatibility = MagicMock(return_value=None)

    foregrounds = chain([111], repeat(222))
    restore_calls: list[int] = []
    monkeypatch.setattr(
        "netcoredbg_mcp.session.manager.get_foreground_window",
        lambda: next(foregrounds),
    )
    monkeypatch.setattr(
        "netcoredbg_mcp.session.manager.get_window_process_id",
        lambda hwnd: None,
    )
    monkeypatch.setattr(
        "netcoredbg_mcp.session.manager.restore_foreground_window",
        lambda hwnd: restore_calls.append(hwnd) is None or True,
    )

    result = None
    try:
        result = await manager.launch(
            program=str(program),
            pre_build=False,
            stealth_mode=True,
        )
    finally:
        task = getattr(manager, "_stealth_foreground_restore_task", None)
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    await asyncio.sleep(0)
    assert manager._stealth_foreground_restore_task is None

    assert result == {"success": True, "program": str(program)}
    assert restore_calls == []


def test_session_manager_stealth_launch_stops_after_user_moves_foreground(monkeypatch) -> None:
    from netcoredbg_mcp.session.manager import SessionManager

    manager = SessionManager.__new__(SessionManager)
    manager._state = SimpleNamespace(process_id=42)

    monkeypatch.setattr("netcoredbg_mcp.session.manager.get_foreground_window", lambda: 777)
    monkeypatch.setattr("netcoredbg_mcp.session.manager.get_window_process_id", lambda hwnd: 100)

    restore = MagicMock(return_value=True)
    monkeypatch.setattr("netcoredbg_mcp.session.manager.restore_foreground_window", restore)

    assert manager._restore_foreground_if_safe(123) is False
    restore.assert_not_called()


def test_session_manager_allows_explicit_stealth_exit_source_contract() -> None:
    manager = (PROJECT_ROOT / "src" / "netcoredbg_mcp" / "session" / "manager.py").read_text(
        encoding="utf-8"
    )

    assert "@stealth_mode.setter" in manager
    assert "self._stealth_mode = value" in manager


@pytest.mark.asyncio
async def test_ui_bring_to_front_bridge_failure_after_activation_reports_unknown_stealth(
    foreground_case,
) -> None:
    case = foreground_case
    case.backend._stealth_mode = True
    failed_connects = []

    async def fail_after_activation(method, params=None, **_kwargs):
        assert method == "connect"
        assert params == {"pid": 42}
        assert case.desktop.foreground_hwnd == TARGET_HWND
        failed_connects.append(TARGET_HWND)
        raise RuntimeError("Fake bridge connect failed after activation")

    case.backend.client.call.side_effect = fail_after_activation

    result = await case.invoke("public")

    assert failed_connects == [TARGET_HWND]
    assert result["activation_attempted"] is True
    assert result["activation_api_result"] is True
    assert result["foreground"] == {"hwnd": TARGET_HWND, "pid": 42}
    assert result["foreground_matches_target"] is True
    assert result["activated"] is False
    assert result["reconnect_error"]
    assert result["stealth_mode"] is None
    assert case.session.stealth_mode is True
    case.session.cancel_pending_stealth_foreground_restore.assert_awaited_once_with()
    case.desktop.user32.SetForegroundWindow.assert_called_once_with(TARGET_HWND)


@pytest.mark.asyncio
async def test_flaui_backend_bring_to_front_blocks_when_no_visible_window(monkeypatch) -> None:
    """#266 overlap guard: explicit stealth exit must be blocked without a real UI stand."""
    from netcoredbg_mcp.ui.flaui_client import FlaUIBackend

    backend = FlaUIBackend.__new__(FlaUIBackend)
    backend._process_id = 42
    monkeypatch.setattr("netcoredbg_mcp.ui.screenshot.get_hwnd_for_pid", lambda pid: None)

    with pytest.raises(RuntimeError, match="No visible window for process 42"):
        await backend.bring_to_front()


@pytest.mark.asyncio
async def test_ui_get_window_tree_reconnects_same_pid_after_bridge_disconnect(
    foreground_case,
) -> None:
    from netcoredbg_mcp.tools.ui import register_ui_tools
    from netcoredbg_mcp.ui.flaui_client import FlaUIBackend

    case = foreground_case
    backend = FlaUIBackend("never-launched-fake-bridge.exe")
    backend._process_id = 42
    backend._stealth_mode = True
    bridge = {"connected": False, "stealth": True}

    async def bridge_call(method, params=None, **_kwargs):
        if method == "connect":
            assert isinstance(params, dict)
            assert params["pid"] == 42
            bridge["connected"] = True
            bridge["stealth"] = params.get("stealth", False)
            return {"connected": True}
        assert method == "get_tree"
        if not bridge["connected"]:
            raise RuntimeError("FlaUI bridge error: Not connected. Call 'connect' first.")
        assert bridge["stealth"] is False
        return {"windows": [{"automationId": "MainWindow"}], "count": 1}

    backend._client = SimpleNamespace(
        is_running=True,
        ensure_alive=AsyncMock(return_value=True),
        call=AsyncMock(side_effect=bridge_call),
    )
    registry = ToolRegistry()
    register_ui_tools(
        registry,
        case.session,
        check_session_access=lambda _ctx: None,
        backend_holder={"instance": backend},
    )

    bring_response = await registry.tools["ui_bring_to_front"](SimpleNamespace())
    assert bring_response["data"]["activated"] is True
    assert bring_response["data"]["stealth_mode"] is False
    assert bridge == {"connected": True, "stealth": False}
    # Lose only the bridge-side binding: the cached backend still has the same PID.
    bridge["connected"] = False
    tree_response = await registry.tools["ui_get_window_tree"]()

    assert "error" not in tree_response
    assert tree_response["data"]["count"] == 1
    assert tree_response["data"]["windows"][0]["automationId"] == "MainWindow"
    assert bridge == {"connected": True, "stealth": False}
    case.desktop.user32.SetForegroundWindow.assert_called_once_with(TARGET_HWND)


@pytest.mark.asyncio
async def test_ui_get_window_tree_reconnects_same_pid_without_foreground_activation() -> None:
    from netcoredbg_mcp.session.manager import DebugState
    from netcoredbg_mcp.tools.ui import register_ui_tools
    from netcoredbg_mcp.ui.flaui_client import FlaUIBackend

    class PassiveDisconnectingBackend(FlaUIBackend):
        process_id = 42

        def __init__(self) -> None:
            self.connected = False
            self.connect = AsyncMock(side_effect=self._connect)
            self.bring_to_front = AsyncMock(return_value={"activated": True})

        async def _connect(self, pid: int, stealth: bool = False) -> None:
            self.connected = True

        async def get_window_tree(self, max_depth: int = 3, max_children: int = 50) -> dict:
            if not self.connected:
                raise RuntimeError(
                    "FlaUI bridge error: Internal error: Not connected. Call 'connect' first."
                )
            return {"windows": [{"automationId": "MainWindow"}], "count": 1}

    backend = PassiveDisconnectingBackend()
    session = SimpleNamespace(
        process_registry=None,
        state=SimpleNamespace(state=DebugState.RUNNING, process_id=42),
        stealth_mode=True,
    )
    registry = ToolRegistry()

    with patch("netcoredbg_mcp.ui.backend.create_backend", return_value=backend):
        register_ui_tools(
            registry,
            session,
            check_session_access=lambda ctx: None,
        )

        tree_response = await registry.tools["ui_get_window_tree"]()

    backend.connect.assert_awaited_once_with(42, stealth=True)
    backend.bring_to_front.assert_not_awaited()
    assert session.stealth_mode is True
    assert "error" not in tree_response
    assert tree_response["data"]["count"] == 1


@pytest.mark.asyncio
async def test_ui_find_element_reconnects_same_pid_after_bridge_stop() -> None:
    from netcoredbg_mcp.session.manager import DebugState
    from netcoredbg_mcp.tools.ui import register_ui_tools
    from netcoredbg_mcp.ui.flaui_client import FlaUIBackend

    backend = FlaUIBackend.__new__(FlaUIBackend)
    backend._client = SimpleNamespace(is_running=False)
    backend._process_id = 42
    backend._element_cache = {"stale": {"runtimeId": "old-bridge"}}

    async def connect(pid: int, stealth: bool = False) -> None:
        backend._client.is_running = True
        backend._process_id = pid

    async def find_element(**_: Any) -> dict[str, Any]:
        if not backend._client.is_running:
            raise RuntimeError(
                "FlaUI bridge error: Internal error: Not connected. Call 'connect' first."
            )
        return {"automationId": "btnInvoke", "name": "Invoke", "controlType": "Button"}

    backend.connect = AsyncMock(side_effect=connect)
    backend.find_element = AsyncMock(side_effect=find_element)

    session = SimpleNamespace(
        process_registry=None,
        state=SimpleNamespace(state=DebugState.RUNNING, process_id=42),
        stealth_mode=True,
    )
    registry = ToolRegistry()

    with patch("netcoredbg_mcp.ui.backend.create_backend", return_value=backend):
        register_ui_tools(
            registry,
            session,
            check_session_access=lambda ctx: None,
        )

        response = await registry.tools["ui_find_element"](automation_id="btnInvoke")

    backend.connect.assert_awaited_once_with(42, stealth=True)
    assert "error" not in response
    assert response["data"]["automationId"] == "btnInvoke"


@pytest.mark.asyncio
async def test_start_debug_passes_stealth_mode_to_session_launch(tmp_path) -> None:
    from netcoredbg_mcp.tools.debug import register_debug_tools

    registry = ToolRegistry()
    session = SimpleNamespace(
        project_path=str(tmp_path),
        state=SimpleNamespace(state="idle"),
        validate_program=MagicMock(side_effect=lambda program, must_exist=True: program),
        validate_path=MagicMock(side_effect=lambda path, must_exist=True: path),
        launch=AsyncMock(return_value={"success": True, "program": "app.dll"}),
    )

    async def notify_state_changed(ctx):
        return None

    async def resolve_project_root(ctx, session):
        session.project_path = str(tmp_path)

    register_debug_tools(
        registry,
        session,
        ownership=SimpleNamespace(release=MagicMock()),
        notify_state_changed=notify_state_changed,
        check_session_access=lambda ctx: None,
        execute_and_wait=AsyncMock(),
        resolve_project_root=resolve_project_root,
    )

    ctx = SimpleNamespace(
        report_progress=AsyncMock(),
        warning=AsyncMock(),
        info=AsyncMock(),
    )

    await registry.tools["start_debug"](
        ctx,
        program="app.dll",
        pre_build=False,
        stealth_mode=True,
    )
    assert session.launch.await_args.kwargs["stealth_mode"] is True

    session.launch.reset_mock()

    await registry.tools["start_debug"](
        ctx,
        program="app.dll",
        pre_build=False,
    )
    assert session.launch.await_args.kwargs["stealth_mode"] is False


@pytest.mark.asyncio
async def test_flaui_backend_connect_sends_stealth_flag_to_bridge() -> None:
    from netcoredbg_mcp.ui.flaui_client import CONNECT_CALL_TIMEOUT_SECONDS, FlaUIBackend

    backend = FlaUIBackend.__new__(FlaUIBackend)
    backend._client = MagicMock()
    backend._client.ensure_alive = AsyncMock(return_value=True)
    backend._client.call = AsyncMock(return_value={"connected": True, "title": "WPF Smoke"})
    backend._element_cache = {}
    backend._process_id = None

    await backend.connect(42, stealth=True)

    backend._client.call.assert_awaited_once_with(
        "connect",
        {"pid": 42, "stealth": True},
        timeout=CONNECT_CALL_TIMEOUT_SECONDS,
    )


@pytest.mark.asyncio
async def test_ui_tools_connect_flaui_backend_with_session_stealth_mode() -> None:
    from netcoredbg_mcp.session.manager import DebugState
    from netcoredbg_mcp.tools.ui import register_ui_tools
    from netcoredbg_mcp.ui.flaui_client import FlaUIBackend

    backend = FlaUIBackend.__new__(FlaUIBackend)
    backend._process_id = None
    backend.connect = AsyncMock()
    backend.get_window_tree = AsyncMock(return_value={"windows": [], "count": 0})

    session = SimpleNamespace(
        process_registry=None,
        state=SimpleNamespace(state=DebugState.RUNNING, process_id=42),
        stealth_mode=True,
    )
    registry = ToolRegistry()

    with patch("netcoredbg_mcp.ui.backend.create_backend", return_value=backend):
        register_ui_tools(
            registry,
            session,
            check_session_access=lambda ctx: None,
        )

        await registry.tools["ui_get_window_tree"]()

    backend.connect.assert_awaited_once_with(42, stealth=True)


@pytest.mark.asyncio
async def test_ui_get_window_tree_timeout_returns_structured_blocked(foreground_case) -> None:
    from netcoredbg_mcp.tools.ui import register_ui_tools

    async def slow_window_tree(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        await asyncio.Event().wait()
        return {"windows": [], "count": 0}

    backend = SimpleNamespace(
        process_id=42,
        get_window_tree=AsyncMock(side_effect=slow_window_tree),
    )
    session = foreground_case.session
    registry = ToolRegistry()

    with (
        patch("netcoredbg_mcp.ui.backend.create_backend", return_value=backend),
        patch("netcoredbg_mcp.tools.ui.UI_TREE_DISCOVERY_TIMEOUT_SECONDS", 0.001),
    ):
        register_ui_tools(
            registry,
            session,
            check_session_access=lambda ctx: None,
        )

        response = await registry.tools["ui_get_window_tree"](max_depth=1)
        followup = await registry.tools["ui_bring_to_front"](SimpleNamespace())

    assert "error" not in response
    assert response["data"]["status"] == "BLOCKED"
    assert response["data"]["reason"] == "ui tree discovery timed out"
    assert response["data"]["timeout_seconds"] == 0.001
    assert response["data"]["debuggee_process_id"] == 42
    assert response["data"]["ui_backend"] == "SimpleNamespace"
    assert response["data"]["error"] == "TimeoutError"
    assert "ui_wait_for" in response["data"]["next_step"]
    assert followup["data"]["activated"] is True


@pytest.mark.asyncio
async def test_ui_get_window_tree_connect_timeout_is_not_discovery_timeout() -> None:
    from netcoredbg_mcp.session.manager import DebugState
    from netcoredbg_mcp.tools.ui import register_ui_tools

    backend = SimpleNamespace(
        process_id=None,
        get_window_tree=AsyncMock(return_value={"windows": [], "count": 0}),
    )
    session = SimpleNamespace(
        process_registry=None,
        state=SimpleNamespace(state=DebugState.RUNNING, process_id=42),
        stealth_mode=True,
    )
    registry = ToolRegistry()

    with (
        patch("netcoredbg_mcp.ui.backend.create_backend", return_value=backend),
        patch(
            "netcoredbg_mcp.ui.backend.connect_backend",
            AsyncMock(side_effect=asyncio.TimeoutError("connect timeout")),
        ) as connect_backend,
    ):
        register_ui_tools(
            registry,
            session,
            check_session_access=lambda ctx: None,
        )

        response = await registry.tools["ui_get_window_tree"](max_depth=1)

    connect_backend.assert_awaited_once_with(backend, 42, stealth_mode=True)
    backend.get_window_tree.assert_not_awaited()
    assert response["error"] == "connect timeout"
    assert "data" not in response


@pytest.mark.asyncio
async def test_ui_bring_to_front_preparation_failure_preserves_pending_restore(
    foreground_case, monkeypatch
) -> None:
    from netcoredbg_mcp.tools.ui import register_ui_tools

    case = foreground_case
    registry = ToolRegistry()
    monkeypatch.setattr(
        "netcoredbg_mcp.ui.backend.create_backend",
        MagicMock(side_effect=RuntimeError("Fake backend preparation refused")),
    )
    register_ui_tools(
        registry,
        case.session,
        check_session_access=lambda _ctx: None,
        backend_holder={"instance": None},
    )

    response = await registry.tools["ui_bring_to_front"](SimpleNamespace())

    assert response.get("error")
    assert response.get("data", {}).get("activated") is not True
    assert case.session.stealth_mode is True
    case.session.cancel_pending_stealth_foreground_restore.assert_not_awaited()
    case.desktop.user32.ShowWindow.assert_not_called()
    case.desktop.user32.SetForegroundWindow.assert_not_called()
    case.backend.client.call.assert_not_awaited()


@pytest.mark.asyncio
async def test_ui_bring_to_front_disables_session_stealth_mode(foreground_case) -> None:
    case = foreground_case
    case.backend._stealth_mode = True
    pending_restore = {"pending": True}

    async def cancel_restore():
        pending_restore["pending"] = False
        return False

    def show_after_restore_cancelled(hwnd, _command):
        assert hwnd == TARGET_HWND
        assert pending_restore["pending"] is False
        return True

    case.session.cancel_pending_stealth_foreground_restore.side_effect = cancel_restore
    case.desktop.user32.ShowWindow.side_effect = show_after_restore_cancelled

    result = await case.invoke("public")

    case.session.cancel_pending_stealth_foreground_restore.assert_awaited_once_with()
    assert pending_restore["pending"] is False
    assert case.session.stealth_mode is False
    assert result["activated"] is True
    assert result["foreground"] == {"hwnd": TARGET_HWND, "pid": 42}
    assert result["foreground_matches_target"] is True
    assert result["stealth_mode"] is False
    case.desktop.user32.SetForegroundWindow.assert_called_once_with(TARGET_HWND)


@pytest.mark.asyncio
@pytest.mark.parametrize(('bridge_reply', 'mode'), [
    ({'clicked': True, 'method': 'InvokePattern'}, 'stealth'),
    ({'clicked': True, 'method': 'flash-focus', 'flash_ms': 12}, 'flash-focus'),
])
async def test_ui_click_stealth_response_includes_mode(
    bridge_reply: dict[str, object], mode: str,
) -> None:
    from netcoredbg_mcp.session.manager import DebugState
    from netcoredbg_mcp.tools.ui import register_ui_tools
    from netcoredbg_mcp.ui.flaui_client import FlaUIBackend

    backend = FlaUIBackend.__new__(FlaUIBackend)
    backend._process_id = 42
    backend._client = MagicMock()
    backend._client.call = AsyncMock(return_value=bridge_reply)
    backend._element_cache = {}
    session = SimpleNamespace(
        process_registry=None,
        state=SimpleNamespace(state=DebugState.RUNNING, process_id=42),
        stealth_mode=True,
    )
    registry = ToolRegistry()

    with patch("netcoredbg_mcp.ui.backend.create_backend", return_value=backend):
        register_ui_tools(
            registry,
            session,
            check_session_access=lambda ctx: None,
        )

        response = await registry.tools["ui_click"](SimpleNamespace(), automation_id="btnInvoke")

    backend.client.call.assert_awaited_once_with("click", {"automationId": "btnInvoke"})
    assert response["data"] == {**bridge_reply, "mode": mode}


@pytest.mark.asyncio
async def test_ui_send_keys_stealth_response_includes_flash_focus_mode() -> None:
    from netcoredbg_mcp.session.manager import DebugState
    from netcoredbg_mcp.tools.ui import register_ui_tools
    from netcoredbg_mcp.ui.flaui_client import FlaUIBackend

    backend = FlaUIBackend.__new__(FlaUIBackend)
    backend._process_id = 42
    backend._client = MagicMock()
    backend._client.call = AsyncMock(return_value={"sent": True, "flash_ms": 12})
    session = SimpleNamespace(
        process_registry=None,
        state=SimpleNamespace(state=DebugState.RUNNING, process_id=42),
        stealth_mode=True,
    )
    registry = ToolRegistry()

    with patch("netcoredbg_mcp.ui.backend.create_backend", return_value=backend):
        register_ui_tools(
            registry,
            session,
            check_session_access=lambda ctx: None,
        )

        response = await registry.tools["ui_send_keys"](SimpleNamespace(), keys="abc")

    backend.client.call.assert_awaited_once_with("send_keys", {"keys": "abc"})
    assert response["data"]["mode"] == "flash-focus"
    assert response["data"]["flash_ms"] == 12


@pytest.mark.asyncio
async def test_ui_take_screenshot_stealth_uses_bridge_screenshot_metadata() -> None:
    from PIL import Image

    from netcoredbg_mcp.session.manager import DebugState
    from netcoredbg_mcp.tools.ui import register_ui_tools
    from netcoredbg_mcp.ui.flaui_client import FlaUIBackend

    png = io.BytesIO()
    Image.new("RGB", (8, 8), (255, 255, 255)).save(png, format="PNG")
    backend = FlaUIBackend.__new__(FlaUIBackend)
    backend._process_id = 42
    backend._client = MagicMock()
    backend._client.call = AsyncMock(
        return_value={
            "base64": base64.b64encode(png.getvalue()).decode("ascii"),
            "width": 8,
            "height": 8,
            "method": "PrintWindow",
        }
    )
    session = SimpleNamespace(
        process_registry=None,
        state=SimpleNamespace(state=DebugState.RUNNING, process_id=42),
        stealth_mode=True,
        session_id=None,
    )
    registry = ToolRegistry()

    with patch("netcoredbg_mcp.ui.backend.create_backend", return_value=backend):
        register_ui_tools(
            registry,
            session,
            check_session_access=lambda ctx: None,
        )

        content = await registry.tools["ui_take_screenshot"](SimpleNamespace(), format="png")

    backend.client.call.assert_awaited_once_with("screenshot", {})
    metadata = json.loads(content[1].text)
    assert metadata["mode"] == "stealth"
    assert metadata["method"] == "PrintWindow"
    assert metadata["evidence_grade"] == "preview_only"


@pytest.mark.asyncio
async def test_ui_take_screenshot_evidence_persists_raw_png_with_hash(tmp_path) -> None:
    from PIL import Image

    from netcoredbg_mcp.session.manager import DebugState
    from netcoredbg_mcp.tools.ui import register_ui_tools

    buffer = io.BytesIO()
    Image.new("RGB", (8, 6), (255, 255, 255)).save(buffer, format="PNG")
    raw_png = buffer.getvalue()
    capture_metadata = {
        "method": "PrintWindow",
        "hwnd": 123,
        "client_rect": {"left": 0, "top": 0, "right": 8, "bottom": 6},
        "dpi": 96,
        "dpi_scale": 1.0,
        "physical_width": 8,
        "physical_height": 6,
        "logical_width": 8.0,
        "logical_height": 6.0,
    }

    bundle_calls: list[tuple[str, str, str | None, int]] = []
    save_screenshot_bundle = _save_evidence_bundle(tmp_path, bundle_calls)

    session = SimpleNamespace(
        process_registry=None,
        state=SimpleNamespace(state=DebugState.RUNNING, process_id=42),
        stealth_mode=False,
        session_id="evidence-session",
        temp_manager=SimpleNamespace(
            save_screenshot_bundle=save_screenshot_bundle,
            save_screenshot=lambda _sid, data, name: (tmp_path / name).write_bytes(data)
            and tmp_path / name,
        ),
    )
    registry = ToolRegistry()
    with (
        patch("netcoredbg_mcp.ui.screenshot.get_hwnd_for_pid", return_value=123),
        patch(
            "netcoredbg_mcp.ui.screenshot.capture_window_evidence",
            return_value=(raw_png, 8, 6, capture_metadata),
        ),
    ):
        register_ui_tools(registry, session, check_session_access=lambda ctx: None)
        content = await registry.tools["ui_take_screenshot"](SimpleNamespace(), evidence=True)
    assert isinstance(content, list), content
    metadata = json.loads(content[1].text)
    assert metadata["evidence_grade"] == "lossless_raster"
    assert metadata["target_comparability"] == {"status": "UNASSERTED"}
    assert metadata["retention"] == "stop_cleanup_or_stale_gc_after_4h"
    assert metadata["capture_metadata"] == capture_metadata
    assert metadata["raw_mime"] == "image/png"
    assert (metadata["raw_width"], metadata["raw_height"]) == (8, 6)
    assert Path(metadata["raw_path"]).read_bytes() == raw_png
    assert metadata["raw_sha256"] == hashlib.sha256(raw_png).hexdigest()
    assert Path(metadata["hd_path"]).exists()
    assert len(bundle_calls) == 1
    assert bundle_calls[0][0] == "evidence-session"
    assert bundle_calls[0][1].startswith("evidence_")
    assert bundle_calls[0][2] is None


@pytest.mark.asyncio
async def test_ui_take_screenshot_joins_restore_after_stealth_exit(tmp_path) -> None:
    from PIL import Image

    from netcoredbg_mcp.session.manager import DebugState
    from netcoredbg_mcp.tools.ui import register_ui_tools

    buffer = io.BytesIO()
    Image.new("RGB", (8, 6), (255, 255, 255)).save(buffer, format="PNG")
    session = SimpleNamespace(
        process_registry=None,
        state=SimpleNamespace(state=DebugState.RUNNING, process_id=42),
        stealth_mode=False,
        session_id="evidence-session",
        cancel_pending_stealth_foreground_restore=AsyncMock(),
        temp_manager=SimpleNamespace(
            save_screenshot_bundle=_save_evidence_bundle(tmp_path, []),
            save_screenshot=lambda _sid, data, name: (tmp_path / name).write_bytes(data)
            and tmp_path / name,
        ),
    )
    registry = ToolRegistry()
    capture_metadata = _capture_metadata("PrintWindow", 8, 6)
    with (
        patch("netcoredbg_mcp.ui.screenshot.get_hwnd_for_pid", return_value=123),
        patch(
            "netcoredbg_mcp.ui.screenshot.capture_window_evidence",
            return_value=(buffer.getvalue(), 8, 6, capture_metadata),
        ),
    ):
        register_ui_tools(registry, session, check_session_access=lambda _ctx: None)
        await registry.tools["ui_take_screenshot"](SimpleNamespace(), evidence=True)

    session.cancel_pending_stealth_foreground_restore.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_ui_screenshot_resolves_fallback_hwnd_after_restore() -> None:
    from PIL import Image

    from netcoredbg_mcp.session.manager import DebugState
    from netcoredbg_mcp.tools.ui import register_ui_tools

    png = io.BytesIO()
    Image.new("RGB", (8, 8), (255, 255, 255)).save(png, format="PNG")
    active_hwnd = {"value": 101}
    captured_hwnds: list[int] = []

    async def cancel_restore() -> None:
        active_hwnd["value"] = 202

    session = SimpleNamespace(
        process_registry=None,
        state=SimpleNamespace(state=DebugState.RUNNING, process_id=42),
        stealth_mode=False,
        session_id=None,
        cancel_pending_stealth_foreground_restore=AsyncMock(side_effect=cancel_restore),
    )
    registry = ToolRegistry()

    with (
        patch(
            "netcoredbg_mcp.ui.screenshot.get_hwnd_for_pid",
            side_effect=lambda _pid: active_hwnd["value"],
        ),
        patch(
            "netcoredbg_mcp.ui.screenshot.capture_window",
            side_effect=lambda hwnd: captured_hwnds.append(hwnd) or (png.getvalue(), 8, 8),
        ),
    ):
        register_ui_tools(registry, session, check_session_access=lambda _ctx: None)
        content = await registry.tools["ui_take_screenshot"](SimpleNamespace(), format="png")

    assert isinstance(content, list), content
    assert captured_hwnds == [202]


@pytest.mark.asyncio
async def test_ui_take_screenshot_evidence_persists_raw_derived_crop(tmp_path) -> None:
    from PIL import Image

    from netcoredbg_mcp.session.manager import DebugState
    from netcoredbg_mcp.tools.ui import register_ui_tools

    image = Image.new("RGB", (5, 4))
    image.putpixel((1, 1), (12, 34, 56))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    raw_png = buffer.getvalue()

    bundle_calls: list[tuple[str, str, str | None, int]] = []
    save_screenshot_bundle = _save_evidence_bundle(tmp_path, bundle_calls)

    session = SimpleNamespace(
        process_registry=None,
        state=SimpleNamespace(state=DebugState.RUNNING, process_id=42),
        stealth_mode=False,
        session_id="crop-session",
        temp_manager=SimpleNamespace(
            save_screenshot_bundle=save_screenshot_bundle,
            save_screenshot=lambda _sid, data, name: (tmp_path / name).write_bytes(data)
            and tmp_path / name,
        ),
    )
    registry = ToolRegistry()
    with (
        patch("netcoredbg_mcp.ui.screenshot.get_hwnd_for_pid", return_value=123),
        patch(
            "netcoredbg_mcp.ui.screenshot.capture_window_evidence",
            return_value=(raw_png, 5, 4, _capture_metadata("PrintWindow", 5, 4)),
        ),
    ):
        register_ui_tools(registry, session, check_session_access=lambda ctx: None)
        content = await registry.tools["ui_take_screenshot"](
            SimpleNamespace(),
            evidence=True,
            crop_x=1,
            crop_y=1,
            crop_width=3,
            crop_height=2,
        )
    assert isinstance(content, list), content
    metadata = json.loads(content[1].text)
    crop_path = Path(metadata["crop_path"])
    assert metadata["crop_rect"] == {"x": 1, "y": 1, "width": 3, "height": 2}
    assert (metadata["crop_width"], metadata["crop_height"]) == (3, 2)
    assert metadata["crop_sha256"] == hashlib.sha256(crop_path.read_bytes()).hexdigest()
    with Image.open(crop_path) as crop:
        assert crop.size == (3, 2)
        assert crop.getpixel((0, 0)) == (12, 34, 56)
    assert len(bundle_calls) == 1
    assert bundle_calls[0][0] == "crop-session"
    assert bundle_calls[0][1].startswith("evidence_")
    assert bundle_calls[0][2] is not None
    assert bundle_calls[0][2].startswith("evidence_crop_")


@pytest.mark.asyncio
async def test_ui_take_screenshot_rejects_incomplete_evidence_crop() -> None:
    from netcoredbg_mcp.session.manager import DebugState
    from netcoredbg_mcp.tools.ui import register_ui_tools

    session = SimpleNamespace(
        process_registry=None,
        state=SimpleNamespace(state=DebugState.RUNNING, process_id=42),
        stealth_mode=False,
        session_id="crop-session",
        temp_manager=SimpleNamespace(),
    )
    registry = ToolRegistry()
    register_ui_tools(registry, session, check_session_access=lambda ctx: None)

    response = await registry.tools["ui_take_screenshot"](
        SimpleNamespace(), evidence=True, crop_x=0, crop_y=0, crop_width=1
    )

    assert (
        response["error"] == "crop_x, crop_y, crop_width, and crop_height must be supplied together"
    )


@pytest.mark.asyncio
async def test_ui_take_screenshot_rejects_out_of_bounds_evidence_crop(tmp_path) -> None:
    from PIL import Image

    from netcoredbg_mcp.session.manager import DebugState
    from netcoredbg_mcp.tools.ui import register_ui_tools

    buffer = io.BytesIO()
    Image.new("RGB", (2, 2), (255, 255, 255)).save(buffer, format="PNG")
    session = SimpleNamespace(
        process_registry=None,
        state=SimpleNamespace(state=DebugState.RUNNING, process_id=42),
        stealth_mode=False,
        session_id="bounds-session",
        temp_manager=SimpleNamespace(
            save_screenshot=lambda _sid, data, name: (tmp_path / name).write_bytes(data)
            and tmp_path / name
        ),
    )
    registry = ToolRegistry()
    with (
        patch("netcoredbg_mcp.ui.screenshot.get_hwnd_for_pid", return_value=123),
        patch(
            "netcoredbg_mcp.ui.screenshot.capture_window_evidence",
            return_value=(buffer.getvalue(), 2, 2, _capture_metadata("PrintWindow", 2, 2)),
        ),
    ):
        register_ui_tools(registry, session, check_session_access=lambda ctx: None)
        response = await registry.tools["ui_take_screenshot"](
            SimpleNamespace(),
            evidence=True,
            crop_x=1,
            crop_y=0,
            crop_width=2,
            crop_height=1,
        )

    assert response["error"] == "Crop rectangle must be positive and within image bounds"
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_ui_take_screenshot_stealth_evidence_uses_bridge_capture_provenance_not_pid_window(
    tmp_path,
) -> None:
    from PIL import Image

    from netcoredbg_mcp.session.manager import DebugState
    from netcoredbg_mcp.tools.ui import register_ui_tools
    from netcoredbg_mcp.ui.flaui_client import FlaUIBackend

    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), (255, 255, 255)).save(buffer, format="PNG")
    raw_png = buffer.getvalue()
    backend = FlaUIBackend.__new__(FlaUIBackend)
    backend._process_id = 42
    backend._client = MagicMock()
    backend._client.call = AsyncMock(
        return_value={
            "base64": base64.b64encode(raw_png).decode("ascii"),
            "width": 8,
            "height": 8,
            "method": "PrintWindow",
            "hwnd": 777,
            "process_id": 42,
            "client_rect": {
                "left": 0,
                "top": 0,
                "right": 6,
                "bottom": 4,
                "unit": "physical_px",
                "coordinate_space": "client",
                "source_api": "GetClientRect",
            },
            "dpi": 144,
        }
    )

    bundle_calls: list[tuple[str, str, str | None, int]] = []
    save_screenshot_bundle = _save_evidence_bundle(tmp_path, bundle_calls)

    session = SimpleNamespace(
        process_registry=None,
        state=SimpleNamespace(state=DebugState.RUNNING, process_id=42),
        stealth_mode=True,
        session_id="stealth-evidence-session",
        temp_manager=SimpleNamespace(
            save_screenshot_bundle=save_screenshot_bundle,
            save_screenshot=lambda _sid, data, name: (tmp_path / name).write_bytes(data)
            and tmp_path / name,
        ),
    )
    registry = ToolRegistry()

    with (
        patch("netcoredbg_mcp.ui.backend.create_backend", return_value=backend),
        patch(
            "netcoredbg_mcp.ui.screenshot.get_hwnd_for_pid",
            side_effect=AssertionError("bridge evidence must not rediscover a PID window"),
        ),
    ):
        register_ui_tools(registry, session, check_session_access=lambda ctx: None)
        content = await registry.tools["ui_take_screenshot"](SimpleNamespace(), evidence=True)

    assert isinstance(content, list), content
    metadata = json.loads(content[1].text)
    backend._client.call.assert_awaited_once_with("screenshot", {"evidence": True})
    assert metadata["capture_metadata"] == {
        "method": "PrintWindow",
        "hwnd": 777,
        "client_rect": {
            "left": 0,
            "top": 0,
            "right": 6,
            "bottom": 4,
            "unit": "physical_px",
            "coordinate_space": "client",
            "source_api": "GetClientRect",
        },
        "dpi": 144,
        "dpi_scale": 1.5,
        "physical_width": 8,
        "physical_height": 8,
        "logical_width": 8 / 1.5,
        "logical_height": 8 / 1.5,
    }
    assert Path(metadata["raw_path"]).read_bytes() == raw_png
    assert len(bundle_calls) == 1
    assert bundle_calls[0][0] == "stealth-evidence-session"
    assert bundle_calls[0][2] is None


@pytest.mark.parametrize(
    ("missing_key", "provenance"),
    [
        pytest.param("hwnd", {}, id="missing-hwnd"),
        pytest.param(None, {"hwnd": True}, id="non-integer-hwnd"),
        pytest.param(
            None,
            {
                "client_rect": {
                    "left": 0,
                    "top": 0,
                    "right": 0,
                    "bottom": 4,
                    "unit": "physical_px",
                    "coordinate_space": "client",
                    "source_api": "GetClientRect",
                }
            },
            id="empty-client-rect",
        ),
        pytest.param(
            None,
            {
                "client_rect": {
                    "left": 0,
                    "top": 0,
                    "right": 6,
                    "bottom": 4,
                    "unit": "dip",
                    "coordinate_space": "client",
                    "source_api": "GetClientRect",
                }
            },
            id="client-rect-wrong-unit",
        ),
        pytest.param(
            None,
            {
                "client_rect": {
                    "left": 0,
                    "top": 0,
                    "right": 6,
                    "bottom": 4,
                    "unit": "physical_px",
                    "coordinate_space": "screen",
                    "source_api": "GetClientRect",
                }
            },
            id="client-rect-wrong-space",
        ),
        pytest.param(
            None,
            {
                "client_rect": {
                    "left": 0,
                    "top": 0,
                    "right": 6,
                    "bottom": 4,
                    "unit": "physical_px",
                    "coordinate_space": "client",
                    "source_api": "UIA.BoundingRectangle",
                }
            },
            id="client-rect-wrong-source",
        ),
        pytest.param(None, {"dpi": 0}, id="zero-dpi"),
    ],
)
@pytest.mark.asyncio
async def test_ui_take_screenshot_stealth_evidence_rejects_missing_or_invalid_bridge_provenance(
    tmp_path,
    missing_key: str | None,
    provenance: dict[str, object],
) -> None:
    from PIL import Image

    from netcoredbg_mcp.session.manager import DebugState
    from netcoredbg_mcp.tools.ui import register_ui_tools
    from netcoredbg_mcp.ui.flaui_client import FlaUIBackend

    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), (255, 255, 255)).save(buffer, format="PNG")
    bridge_result: dict[str, object] = {
        "base64": base64.b64encode(buffer.getvalue()).decode("ascii"),
        "width": 8,
        "height": 8,
        "method": "PrintWindow",
        "hwnd": 777,
        "client_rect": {
            "left": 0,
            "top": 0,
            "right": 6,
            "bottom": 4,
            "unit": "physical_px",
            "coordinate_space": "client",
            "source_api": "GetClientRect",
        },
        "dpi": 144,
    }
    if missing_key is not None:
        del bridge_result[missing_key]
    bridge_result.update(provenance)
    backend = FlaUIBackend.__new__(FlaUIBackend)
    backend._process_id = 42
    backend._client = MagicMock()
    backend._client.call = AsyncMock(return_value=bridge_result)
    session = SimpleNamespace(
        process_registry=None,
        state=SimpleNamespace(state=DebugState.RUNNING, process_id=42),
        stealth_mode=True,
        session_id="stealth-evidence-session",
        temp_manager=SimpleNamespace(save_screenshot=lambda *_args: tmp_path / "unexpected.png"),
    )
    registry = ToolRegistry()

    with (
        patch("netcoredbg_mcp.ui.backend.create_backend", return_value=backend),
        patch(
            "netcoredbg_mcp.ui.screenshot.get_hwnd_for_pid",
            side_effect=AssertionError("bridge evidence must not rediscover a PID window"),
        ),
    ):
        register_ui_tools(registry, session, check_session_access=lambda ctx: None)
        response = await registry.tools["ui_take_screenshot"](SimpleNamespace(), evidence=True)

    assert response["error"] == "Evidence capture requires valid bridge screenshot provenance"
    assert not (tmp_path / "unexpected.png").exists()


def _bridge_lossless_screenshot(
    png: bytes,
    *,
    width: int,
    height: int,
    hwnd: int = 777,
    process_id: int = 42,
    window_bounds: bool = True,
) -> dict[str, object]:
    result: dict[str, object] = {
        "base64": base64.b64encode(png).decode("ascii"),
        "width": width,
        "height": height,
        "method": "PrintWindow",
        "hwnd": hwnd,
        "process_id": process_id,
        "client_rect": {
            "left": 0,
            "top": 0,
            "right": width,
            "bottom": height,
            "unit": "physical_px",
            "coordinate_space": "client",
            "source_api": "GetClientRect",
        },
        "dpi": 144,
    }
    if window_bounds:
        result["window_bounds"] = {
            "left": 100,
            "top": 50,
            "right": 100 + width,
            "bottom": 50 + height,
            "unit": "physical_px",
            "coordinate_space": "screen",
            "source_api": "GetWindowRect",
        }
    return result


def _stealth_evidence_session(tmp_path, bundle_calls: list[tuple[str, str, str | None, int]]):
    from netcoredbg_mcp.session.manager import DebugState

    return SimpleNamespace(
        process_registry=None,
        state=SimpleNamespace(state=DebugState.RUNNING, process_id=42),
        stealth_mode=True,
        session_id="strict-physical-target",
        temp_manager=SimpleNamespace(
            save_screenshot_bundle=_save_evidence_bundle(tmp_path, bundle_calls),
            save_screenshot=lambda _sid, data, name: (tmp_path / name).write_bytes(data)
            and tmp_path / name,
        ),
    )


@pytest.mark.asyncio
async def test_ui_take_screenshot_strict_physical_target_persists_exact_raw_bridge_raster(
    tmp_path,
) -> None:
    from PIL import Image

    from netcoredbg_mcp.tools.ui import register_ui_tools
    from netcoredbg_mcp.ui.flaui_client import FlaUIBackend

    buffer = io.BytesIO()
    Image.new("RGB", (1536, 1080), (255, 255, 255)).save(buffer, format="PNG")
    raw_png = buffer.getvalue()
    backend = FlaUIBackend.__new__(FlaUIBackend)
    backend._process_id = 42
    backend._client = MagicMock()
    backend._client.call = AsyncMock(
        return_value=_bridge_lossless_screenshot(raw_png, width=1536, height=1080)
    )
    bundle_calls: list[tuple[str, str, str | None, int]] = []
    session = _stealth_evidence_session(tmp_path, bundle_calls)
    registry = ToolRegistry()

    with patch("netcoredbg_mcp.ui.backend.create_backend", return_value=backend):
        register_ui_tools(registry, session, check_session_access=lambda _ctx: None)
        content = await registry.tools["ui_take_screenshot"](
            SimpleNamespace(),
            evidence=True,
            max_width=640,
            expected_hwnd=777,
            expected_physical_width=1536,
            expected_physical_height=1080,
        )

    metadata = json.loads(content[1].text)
    assert (
        metadata["evidence_grade"],
        metadata["raw_width"],
        metadata["raw_height"],
        metadata["width"],
        metadata["preview_width"],
        metadata["target_comparability"]["status"],
        metadata["physical_target"],
        metadata["capture_metadata"]["raw_raster"]["raster_source"],
        Path(metadata["raw_path"]).read_bytes(),
        len(bundle_calls),
    ) == (
        "lossless_raster",
        1536,
        1080,
        640,
        640,
        "MATCHED",
        {
            "status": "matched",
            "expected": {
                "hwnd": 777,
                "width": 1536,
                "height": 1080,
                "unit": "physical_px",
                "coordinate_space": "raw_raster",
            },
            "actual": {
                "hwnd": 777,
                "width": 1536,
                "height": 1080,
                "unit": "physical_px",
                "coordinate_space": "window",
                "bounds_source": "GetWindowRect",
            },
            "mismatch_fields": [],
        },
        "PrintWindow",
        raw_png,
        1,
    )


@pytest.mark.asyncio
async def test_ui_take_screenshot_strict_target_mismatch_returns_preview_without_evidence(
    tmp_path,
) -> None:
    from PIL import Image

    from netcoredbg_mcp.tools.ui import register_ui_tools
    from netcoredbg_mcp.ui.flaui_client import FlaUIBackend

    buffer = io.BytesIO()
    Image.new("RGB", (1535, 1079), (255, 255, 255)).save(buffer, format="PNG")
    raw_png = buffer.getvalue()
    backend = FlaUIBackend.__new__(FlaUIBackend)
    backend._process_id = 42
    backend._client = MagicMock()
    backend._client.call = AsyncMock(
        return_value=_bridge_lossless_screenshot(raw_png, width=1535, height=1079)
    )
    bundle_calls: list[tuple[str, str, str | None, int]] = []
    session = _stealth_evidence_session(tmp_path, bundle_calls)
    registry = ToolRegistry()

    with patch("netcoredbg_mcp.ui.backend.create_backend", return_value=backend):
        register_ui_tools(registry, session, check_session_access=lambda _ctx: None)
        content = await registry.tools["ui_take_screenshot"](
            SimpleNamespace(),
            evidence=True,
            expected_hwnd=777,
            expected_physical_width=1536,
            expected_physical_height=1080,
        )

    metadata = json.loads(content[1].text)
    assert (
        metadata["evidence_grade"],
        metadata["target_comparability"]["status"],
        metadata["physical_target"],
        {key for key in ("retention", "raw_path", "raw_sha256", "crop_path") if key in metadata},
        bundle_calls,
    ) == (
        "preview_only",
        "MISMATCH",
        {
            "status": "mismatch",
            "code": "PHYSICAL_CAPTURE_MISMATCH",
            "expected": {
                "hwnd": 777,
                "width": 1536,
                "height": 1080,
                "unit": "physical_px",
                "coordinate_space": "raw_raster",
            },
            "actual": {
                "hwnd": 777,
                "width": 1535,
                "height": 1079,
                "unit": "physical_px",
                "coordinate_space": "window",
                "bounds_source": "GetWindowRect",
            },
            "mismatch_fields": ["width", "height"],
        },
        set(),
        [],
    )


@pytest.mark.asyncio
async def test_ui_take_screenshot_strict_wrong_hwnd_returns_no_pixels_or_persisted_evidence(
    tmp_path,
) -> None:
    from mcp.types import ImageContent
    from PIL import Image

    from netcoredbg_mcp.tools.ui import register_ui_tools
    from netcoredbg_mcp.ui.flaui_client import FlaUIBackend

    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), (255, 192, 64)).save(buffer, format="PNG")
    raw_png = buffer.getvalue()
    bridge_result = _bridge_lossless_screenshot(raw_png, width=8, height=8, hwnd=778, process_id=42)
    backend = FlaUIBackend.__new__(FlaUIBackend)
    backend._process_id = 42
    backend._client = MagicMock()
    backend._client.call = AsyncMock(return_value=bridge_result)
    bundle_calls: list[tuple[str, str, str | None, int]] = []
    session = _stealth_evidence_session(tmp_path, bundle_calls)
    session.temp_manager.save_screenshot_bundle = MagicMock(
        wraps=session.temp_manager.save_screenshot_bundle
    )
    session.temp_manager.save_screenshot = MagicMock(wraps=session.temp_manager.save_screenshot)
    registry = ToolRegistry()

    with patch("netcoredbg_mcp.ui.backend.create_backend", return_value=backend):
        register_ui_tools(registry, session, check_session_access=lambda _ctx: None)
        response = await registry.tools["ui_take_screenshot"](
            SimpleNamespace(),
            evidence=True,
            format="png",
            expected_hwnd=777,
            expected_physical_width=8,
            expected_physical_height=8,
        )

    pending = [response]
    while pending:
        item = pending.pop()
        assert not isinstance(item, ImageContent), "Wrong-HWND capture must not expose an image"
        if isinstance(item, dict):
            assert not {"base64", "raw_path", "crop_path", "hd_path"}.intersection(item)
            pending.extend(item.values())
        elif isinstance(item, (list, tuple)):
            pending.extend(item)
        elif isinstance(item, str):
            assert bridge_result["base64"] not in item
    assert isinstance(response, dict), response
    assert response["code"] == "PHYSICAL_CAPTURE_MISMATCH"
    assert response.get("error"), response
    session.temp_manager.save_screenshot_bundle.assert_not_called()
    session.temp_manager.save_screenshot.assert_not_called()
    assert bundle_calls == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_ui_take_screenshot_strict_physical_target_rejects_inconsistent_raw_bridge_provenance(
    tmp_path,
) -> None:
    from PIL import Image

    from netcoredbg_mcp.tools.ui import register_ui_tools
    from netcoredbg_mcp.ui.flaui_client import FlaUIBackend

    buffer = io.BytesIO()
    Image.new("RGB", (1535, 1079), (255, 255, 255)).save(buffer, format="PNG")
    backend = FlaUIBackend.__new__(FlaUIBackend)
    backend._process_id = 42
    backend._client = MagicMock()
    backend._client.call = AsyncMock(
        return_value=_bridge_lossless_screenshot(buffer.getvalue(), width=1536, height=1080)
    )
    bundle_calls: list[tuple[str, str, str | None, int]] = []
    session = _stealth_evidence_session(tmp_path, bundle_calls)
    registry = ToolRegistry()

    with patch("netcoredbg_mcp.ui.backend.create_backend", return_value=backend):
        register_ui_tools(registry, session, check_session_access=lambda _ctx: None)
        response = await registry.tools["ui_take_screenshot"](
            SimpleNamespace(),
            evidence=True,
            expected_hwnd=777,
            expected_physical_width=1536,
            expected_physical_height=1080,
        )

    assert (
        response["error"],
        response["code"],
        "data" in response,
        isinstance(response, list),
        bundle_calls,
    ) == (
        "Bridge screenshot dimensions do not match decoded PNG dimensions",
        "PHYSICAL_CAPTURE_PROVENANCE_UNAVAILABLE",
        False,
        False,
        [],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("strict_arguments", "expected_error"),
    [
        pytest.param(
            {"expected_hwnd": 777},
            (
                "expected_hwnd, expected_physical_width, and "
                "expected_physical_height must be supplied together"
            ),
            id="partial",
        ),
        pytest.param(
            {
                "expected_hwnd": 0,
                "expected_physical_width": 1536,
                "expected_physical_height": 1080,
            },
            "expected_hwnd must be non-zero",
            id="zero-hwnd",
        ),
        pytest.param(
            {
                "expected_hwnd": 777,
                "expected_physical_width": 0,
                "expected_physical_height": 1080,
            },
            "expected_physical_width must be positive, got 0",
            id="zero-width",
        ),
        pytest.param(
            {
                "expected_hwnd": 777,
                "expected_physical_width": 1536,
                "expected_physical_height": 0,
            },
            "expected_physical_height must be positive, got 0",
            id="zero-height",
        ),
    ],
)
async def test_ui_take_screenshot_strict_physical_target_rejects_malformed_assertions(
    tmp_path,
    strict_arguments: dict[str, int],
    expected_error: str,
) -> None:
    from netcoredbg_mcp.tools.ui import register_ui_tools

    bundle_calls: list[tuple[str, str, str | None, int]] = []
    session = _stealth_evidence_session(tmp_path, bundle_calls)
    registry = ToolRegistry()
    register_ui_tools(registry, session, check_session_access=lambda _ctx: None)

    response = await registry.tools["ui_take_screenshot"](
        SimpleNamespace(), evidence=True, **strict_arguments
    )

    assert (
        response["error"],
        "code" in response,
        "data" in response,
        bundle_calls,
    ) == (expected_error, False, False, [])


@pytest.mark.asyncio
async def test_ui_take_screenshot_evidence_uses_unique_filenames_and_executor(tmp_path) -> None:
    from PIL import Image

    from netcoredbg_mcp.session.manager import DebugState
    from netcoredbg_mcp.tools.ui import register_ui_tools

    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), (255, 255, 255)).save(buffer, format="PNG")
    raw_png = buffer.getvalue()
    saved: list[tuple[str, str, str | None, int]] = []
    main_thread = threading.get_ident()
    save_screenshot_bundle = _save_evidence_bundle(tmp_path, saved)

    session = SimpleNamespace(
        process_registry=None,
        state=SimpleNamespace(state=DebugState.RUNNING, process_id=42),
        stealth_mode=False,
        session_id="collision-session",
        temp_manager=SimpleNamespace(
            save_screenshot_bundle=save_screenshot_bundle,
            save_screenshot=lambda _sid, data, name: (tmp_path / name).write_bytes(data)
            and tmp_path / name,
        ),
    )
    registry = ToolRegistry()
    with (
        patch("netcoredbg_mcp.ui.screenshot.get_hwnd_for_pid", return_value=123),
        patch(
            "netcoredbg_mcp.ui.screenshot.capture_window_evidence",
            return_value=(raw_png, 8, 8, _capture_metadata("PrintWindow", 8, 8)),
        ),
        patch("time.time", return_value=1_000.0),
    ):
        register_ui_tools(registry, session, check_session_access=lambda ctx: None)
        first = await registry.tools["ui_take_screenshot"](
            SimpleNamespace(),
            evidence=True,
            crop_x=0,
            crop_y=0,
            crop_width=2,
            crop_height=2,
        )
        second = await registry.tools["ui_take_screenshot"](
            SimpleNamespace(),
            evidence=True,
            crop_x=0,
            crop_y=0,
            crop_width=2,
            crop_height=2,
        )

    first_metadata = json.loads(first[1].text)
    second_metadata = json.loads(second[1].text)
    assert first_metadata["raw_path"] != second_metadata["raw_path"]
    assert first_metadata["crop_path"] != second_metadata["crop_path"]
    assert len(saved) == 2
    assert len({raw_name for _sid, raw_name, _crop_name, _thread_id in saved}) == 2
    assert len({crop_name for _sid, _raw_name, crop_name, _thread_id in saved}) == 2
    assert all(crop_name is not None for _sid, _raw_name, crop_name, _thread_id in saved)
    assert all(thread_id != main_thread for _sid, _raw_name, _crop_name, thread_id in saved)


@pytest.mark.asyncio
async def test_wpf_fixture_stealth_foundation_read_only_ui_path() -> None:
    from netcoredbg_mcp.session.manager import DebugState
    from netcoredbg_mcp.tools.ui import register_ui_tools
    from netcoredbg_mcp.ui.flaui_client import FlaUIBackend

    fixture_root = PROJECT_ROOT / "tests" / "fixtures" / "WpfSmokeApp"
    xaml = (fixture_root / "MainWindow.xaml").read_text(encoding="utf-8")

    assert (fixture_root / "WpfSmokeApp.csproj").exists()
    assert 'AutomationProperties.AutomationId="mainWindow"' in xaml
    assert 'AutomationProperties.AutomationId="btnInvoke"' in xaml
    assert 'AutomationProperties.AutomationId="txtOutput"' in xaml

    backend = FlaUIBackend.__new__(FlaUIBackend)
    backend._process_id = None
    backend.connect = AsyncMock()
    backend.get_window_tree = AsyncMock(
        return_value={
            "windows": [
                {
                    "automationId": "mainWindow",
                    "name": "WPF Smoke Test",
                    "children": [
                        {"automationId": "btnInvoke"},
                        {"automationId": "txtOutput"},
                    ],
                }
            ],
            "count": 1,
        }
    )

    session = SimpleNamespace(
        process_registry=None,
        state=SimpleNamespace(state=DebugState.RUNNING, process_id=4242),
        stealth_mode=True,
    )
    registry = ToolRegistry()

    with patch("netcoredbg_mcp.ui.backend.create_backend", return_value=backend):
        register_ui_tools(
            registry,
            session,
            check_session_access=lambda ctx: None,
        )

        response = await registry.tools["ui_get_window_tree"]()

    backend.connect.assert_awaited_once_with(4242, stealth=True)
    backend.get_window_tree.assert_awaited_once_with(3, 50)
    assert response["data"]["windows"][0]["automationId"] == "mainWindow"


@pytest.mark.asyncio
async def test_ui_take_screenshot_evidence_requests_strict_bridge_provenance(tmp_path) -> None:
    from PIL import Image

    from netcoredbg_mcp.session.manager import DebugState
    from netcoredbg_mcp.tools.ui import register_ui_tools
    from netcoredbg_mcp.ui.flaui_client import FlaUIBackend

    png = io.BytesIO()
    Image.new("RGB", (8, 8), (255, 255, 255)).save(png, format="PNG")
    backend = FlaUIBackend.__new__(FlaUIBackend)
    backend._process_id = 42
    backend._client = MagicMock()
    backend._client.call = AsyncMock(
        return_value={
            "base64": base64.b64encode(png.getvalue()).decode("ascii"),
            "width": 8,
            "height": 8,
            "method": "PrintWindow",
            "hwnd": 123,
            "client_rect": {"left": 0, "top": 0, "right": 8, "bottom": 8},
        }
    )
    session = SimpleNamespace(
        process_registry=None,
        state=SimpleNamespace(state=DebugState.RUNNING, process_id=42),
        stealth_mode=True,
        session_id="evidence-session",
        temp_manager=SimpleNamespace(
            save_screenshot=lambda _sid, _data, name: tmp_path / name,
        ),
    )
    registry = ToolRegistry()

    with patch("netcoredbg_mcp.ui.backend.create_backend", return_value=backend):
        register_ui_tools(registry, session, check_session_access=lambda ctx: None)
        response = await registry.tools["ui_take_screenshot"](SimpleNamespace(), evidence=True)

    backend._client.call.assert_awaited_once_with("screenshot", {"evidence": True})
    assert response["error"] == "Evidence capture requires valid bridge screenshot provenance"


def _typed_bitblt_bridge_screenshot(
    png: bytes,
    *,
    width: int = 8,
    height: int = 8,
    hwnd: int = 777,
    process_id: int = 42,
) -> dict[str, object]:
    client_rect = {
        "left": 0,
        "top": 0,
        "right": width,
        "bottom": height,
        "unit": "physical_px",
        "coordinate_space": "client",
        "source_api": "GetClientRect",
    }
    window_bounds = {
        "left": 100,
        "top": 50,
        "right": 100 + width,
        "bottom": 50 + height,
        "unit": "physical_px",
        "coordinate_space": "screen",
        "source_api": "GetWindowRect",
    }

    def snapshot() -> dict[str, object]:
        return {
            "hwnd": hwnd,
            "process_id": process_id,
            "client_rect": dict(client_rect),
            "window_bounds": dict(window_bounds),
            "dpi": 144,
        }

    return {
        "base64": base64.b64encode(png).decode("ascii"),
        "width": width,
        "height": height,
        "method": "BitBlt",
        "fallback": "flash-focus",
        "fallback_reason": "probable_black_printwindow",
        "authority": "foreground_window_gdi_raster",
        "capture_authority": "foreground_window_gdi_raster",
        "source_api": "GetWindowDC",
        "rop": "SRCCOPY",
        "evidence_grade": "typed_bitblt_fallback",
        "printwindow_classification": "probable_black_discarded",
        "printwindow_variance": 0.0,
        "printwindow_analysis": {"classification": "PROBABLE_BLACK_FRAME", "variance": 0.0},
        "bridge_assembly": {
            "path": "C:/bridge/FlaUIBridge.dll",
            "sha256": "0" * 64,
        },
        "alternate_attempts": 1,
        "hwnd": hwnd,
        "process_id": process_id,
        "client_rect": client_rect,
        "window_bounds": window_bounds,
        "dpi": 144,
        "capture_stability": {"before": snapshot(), "after": snapshot()},
        "foreground": {
            "activation": {
                "attempted": True,
                "set_foreground_returned": True,
                "foreground_hwnd": hwnd,
                "verified": True,
            },
            "restoration": {
                "required": True,
                "attempted": True,
                "set_foreground_returned": True,
                "foreground_hwnd": 778,
                "verified": True,
                "process_id": 99,
            },
        },
    }


def _typed_bitblt_backend(result: dict[str, object]):
    from netcoredbg_mcp.ui.flaui_client import FlaUIBackend

    backend = FlaUIBackend.__new__(FlaUIBackend)
    backend._process_id = 42
    backend._client = MagicMock()
    backend._client.call = AsyncMock(return_value=result)
    return backend


def _prepare_fake_screenshot_activation(foreground_case, backend):
    """Keep the screenshot consumers' HWND 777 and all activation calls fake."""
    desktop = foreground_case.desktop
    desktop.windows.add(777)
    desktop.owners[777] = 42

    def activate(hwnd):
        assert hwnd == 777
        desktop.foreground_hwnd = hwnd
        return True

    desktop.user32.SetForegroundWindow.side_effect = activate
    screenshot_result = backend._client.call.return_value
    bridge = {"connected": False}

    async def bridge_call(method, params=None, **_kwargs):
        if method == "connect":
            assert params == {"pid": 42}
            bridge["connected"] = True
            return {"connected": True}
        assert method == "screenshot"
        assert bridge["connected"] is True
        return screenshot_result

    backend._element_cache = {}
    backend._client.is_running = True
    backend._client.ensure_alive = AsyncMock(return_value=True)
    backend._client.call.side_effect = bridge_call
    return bridge


@pytest.mark.asyncio
async def test_ui_take_screenshot_ordinary_evidence_uses_connected_flaui_typed_bitblt_fallback(
    tmp_path,
    foreground_case,
) -> None:
    from PIL import Image

    from netcoredbg_mcp.session.manager import DebugState
    from netcoredbg_mcp.tools.ui import register_ui_tools

    fallback_png = io.BytesIO()
    Image.new("RGB", (8, 8), (255, 255, 255)).save(fallback_png, format="PNG")
    backend = _typed_bitblt_backend(_typed_bitblt_bridge_screenshot(fallback_png.getvalue()))
    backend._process_id = None
    bridge = _prepare_fake_screenshot_activation(foreground_case, backend)
    bundle_calls: list[tuple[str, str, str | None, int]] = []
    session = SimpleNamespace(
        process_registry=None,
        state=SimpleNamespace(state=DebugState.RUNNING, process_id=42, activity_epoch=object()),
        stealth_mode=False,
        session_id="ordinary-typed-bitblt",
        temp_manager=SimpleNamespace(
            save_screenshot_bundle=_save_evidence_bundle(tmp_path, bundle_calls),
            save_screenshot=lambda _sid, data, name: (tmp_path / name).write_bytes(data)
            and tmp_path / name,
        ),
    )
    registry = ToolRegistry()

    with (
        patch("netcoredbg_mcp.ui.backend.create_backend", return_value=backend),
        patch("netcoredbg_mcp.ui.screenshot.get_hwnd_for_pid", return_value=777),
        patch(
            "netcoredbg_mcp.ui.screenshot.capture_window_evidence",
            side_effect=AssertionError("connected FlaUI evidence must use the bridge"),
        ),
    ):
        register_ui_tools(registry, session, check_session_access=lambda _ctx: None)
        activation = await registry.tools["ui_bring_to_front"](SimpleNamespace())
        assert activation["data"]["activated"] is True, activation
        content = await registry.tools["ui_take_screenshot"](
            SimpleNamespace(), evidence=True, format="png"
        )

    assert isinstance(content, list), content
    assert bridge["connected"] is True
    assert backend.process_id == 42
    backend._client.call.assert_any_await("screenshot", {"evidence": True})
    metadata = json.loads(content[1].text)
    assert metadata["evidence_grade"] == "typed_bitblt_fallback"
    assert metadata["target_comparability"] == {"status": "UNASSERTED"}
    assert metadata["method"] == "BitBlt"
    assert metadata["hwnd"] == 777
    assert metadata["process_id"] == 42
    assert metadata["dpi"] == 144
    assert metadata["client_rect"]["right"] == 8
    assert metadata["window_bounds"]["right"] - metadata["window_bounds"]["left"] == 8
    assert metadata["capture_stability"]["before"] == metadata["capture_stability"]["after"]
    assert metadata["foreground"]["activation"]["verified"] is True
    assert metadata["foreground"]["restoration"]["verified"] is True
    assert metadata["printwindow_analysis"]["classification"] == "PROBABLE_BLACK_FRAME"
    assert metadata["alternate_attempts"] == 1
    assert metadata["capture_metadata"]["dpi"] == 144
    assert metadata["capture_metadata"]["physical_width"] == 8
    raw_path = Path(metadata["raw_path"])
    assert raw_path.read_bytes() == fallback_png.getvalue()
    assert metadata["raw_sha256"] == hashlib.sha256(fallback_png.getvalue()).hexdigest()
    assert len(bundle_calls) == 1


@pytest.mark.asyncio
async def test_ui_take_screenshot_ordinary_evidence_with_disconnected_flaui_uses_direct_capture(
    tmp_path,
    foreground_case,
) -> None:
    from PIL import Image

    from netcoredbg_mcp.session.manager import DebugState
    from netcoredbg_mcp.tools.ui import register_ui_tools

    black_png = io.BytesIO()
    Image.new("RGB", (8, 8), (0, 0, 0)).save(black_png, format="PNG")
    backend = _typed_bitblt_backend(_typed_bitblt_bridge_screenshot(black_png.getvalue()))
    backend._process_id = None
    bridge = _prepare_fake_screenshot_activation(foreground_case, backend)
    capture_metadata = _capture_metadata("PrintWindow", 8, 8)
    capture_metadata["hwnd"] = 777
    capture = MagicMock(return_value=(black_png.getvalue(), 8, 8, capture_metadata))
    bundle_calls: list[tuple[str, str, str | None, int]] = []
    session = SimpleNamespace(
        process_registry=None,
        state=SimpleNamespace(state=DebugState.RUNNING, process_id=42, activity_epoch=object()),
        stealth_mode=False,
        session_id="ordinary-final-black",
        temp_manager=SimpleNamespace(
            save_screenshot_bundle=_save_evidence_bundle(tmp_path, bundle_calls),
            save_screenshot=lambda _sid, data, name: (tmp_path / name).write_bytes(data)
            and tmp_path / name,
        ),
    )
    registry = ToolRegistry()

    with (
        patch("netcoredbg_mcp.ui.backend.create_backend", return_value=backend),
        patch(
            "netcoredbg_mcp.ui.backend.connect_backend",
            AsyncMock(
                side_effect=AssertionError("Disconnected ordinary evidence must not reconnect")
            ),
        ) as reconnect,
        patch("netcoredbg_mcp.ui.screenshot.get_hwnd_for_pid", return_value=777),
        patch("netcoredbg_mcp.ui.screenshot.capture_window_evidence", capture),
    ):
        register_ui_tools(registry, session, check_session_access=lambda _ctx: None)
        activation = await registry.tools["ui_bring_to_front"](SimpleNamespace())
        assert activation["data"]["activated"] is True, activation
        assert bridge["connected"] is True
        backend._process_id = None
        bridge["connected"] = False
        backend._client.call.reset_mock()
        response = await registry.tools["ui_take_screenshot"](
            SimpleNamespace(), evidence=True, format="png"
        )

    reconnect.assert_not_awaited()
    backend._client.call.assert_not_awaited()
    capture.assert_called_once_with(777)
    assert response["classification"] == "PROBABLE_BLACK_FRAME"
    assert response["data"]["frame_analysis"]["probable_black"] is True
    assert response["data"]["foreground_mutation_attempted"] is False
    diagnostics = response["data"]["capture_diagnostics"]
    assert diagnostics["producer"] == "python_win32"
    assert diagnostics["capture_method"] == "PrintWindow"
    assert diagnostics["hwnd"] == 777
    assert diagnostics["raster_analysis"]["probable_black"] is True
    assert bundle_calls == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_ui_take_screenshot_strict_black_printwindow_uses_typed_bitblt_fallback(
    tmp_path,
) -> None:
    from PIL import Image

    from netcoredbg_mcp.tools.ui import register_ui_tools

    fallback_png = io.BytesIO()
    Image.new("RGB", (8, 8), (255, 255, 255)).save(fallback_png, format="PNG")
    backend = _typed_bitblt_backend(_typed_bitblt_bridge_screenshot(fallback_png.getvalue()))
    bundle_calls: list[tuple[str, str, str | None, int]] = []
    session = _stealth_evidence_session(tmp_path, bundle_calls)
    cancel_restore = AsyncMock()
    session.cancel_pending_stealth_foreground_restore = cancel_restore

    async def capture_after_restore_cancel(*args, **kwargs):
        assert cancel_restore.await_count == 1
        return _typed_bitblt_bridge_screenshot(fallback_png.getvalue())

    backend._client.call.side_effect = capture_after_restore_cancel
    registry = ToolRegistry()

    with patch("netcoredbg_mcp.ui.backend.create_backend", return_value=backend):
        register_ui_tools(registry, session, check_session_access=lambda _ctx: None)
        content = await registry.tools["ui_take_screenshot"](
            SimpleNamespace(),
            evidence=True,
            format="png",
            expected_hwnd=777,
            expected_physical_width=8,
            expected_physical_height=8,
        )

    assert isinstance(content, list), content
    metadata = json.loads(content[1].text)
    backend._client.call.assert_awaited_once_with(
        "screenshot",
        {
            "evidence": True,
            "hwnd": 777,
            "typed_bitblt_fallback": True,
            "expected_hwnd": 777,
            "expected_physical_width": 8,
            "expected_physical_height": 8,
            "expected_process_id": 42,
        },
    )
    assert metadata["evidence_grade"] == "typed_bitblt_fallback"
    assert metadata["method"] == "BitBlt"
    assert metadata["fallback"] == "flash-focus"
    assert metadata["fallback_reason"] == "probable_black_printwindow"
    assert metadata["authority"] == "foreground_window_gdi_raster"
    assert metadata["source_api"] == "GetWindowDC"
    assert metadata["rop"] == "SRCCOPY"
    assert metadata["printwindow_analysis"]["classification"] == "PROBABLE_BLACK_FRAME"
    assert metadata["alternate_attempts"] == 1
    assert metadata["process_id"] == 42
    assert metadata["capture_stability"]["before"] == metadata["capture_stability"]["after"]
    assert metadata["foreground"]["restoration"]["verified"] is True
    assert metadata["capture_metadata"]["alternate_attempts"] == 1
    assert metadata["capture_metadata"]["process_id"] == 42
    assert metadata["capture_metadata"]["capture_stability"] == metadata["capture_stability"]
    assert metadata["capture_metadata"]["foreground"] == metadata["foreground"]
    assert metadata["target_comparability"]["status"] == "MATCHED"
    assert metadata["capture_metadata"]["method"] == "BitBlt"
    assert Path(metadata["raw_path"]).read_bytes() == fallback_png.getvalue()
    assert metadata["raw_sha256"] == hashlib.sha256(fallback_png.getvalue()).hexdigest()
    assert len(bundle_calls) == 1


@pytest.mark.asyncio
async def test_ui_take_screenshot_strict_typed_bitblt_rejects_black_fallback_before_persistence(
    tmp_path,
) -> None:
    from PIL import Image

    from netcoredbg_mcp.tools.ui import register_ui_tools

    fallback_png = io.BytesIO()
    Image.new("RGB", (8, 8), (0, 0, 0)).save(fallback_png, format="PNG")
    backend = _typed_bitblt_backend(_typed_bitblt_bridge_screenshot(fallback_png.getvalue()))
    bundle_calls: list[tuple[str, str, str | None, int]] = []
    session = _stealth_evidence_session(tmp_path, bundle_calls)
    registry = ToolRegistry()

    with patch("netcoredbg_mcp.ui.backend.create_backend", return_value=backend):
        register_ui_tools(registry, session, check_session_access=lambda _ctx: None)
        response = await registry.tools["ui_take_screenshot"](
            SimpleNamespace(),
            evidence=True,
            expected_hwnd=777,
            expected_physical_width=8,
            expected_physical_height=8,
        )

    assert response["classification"] == "PROBABLE_BLACK_FRAME"
    assert bundle_calls == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_ui_take_screenshot_evidence_rejects_invalid_base64_raw_png_before_persistence(
    tmp_path,
) -> None:
    from netcoredbg_mcp.tools.ui import register_ui_tools

    bridge_result = _typed_bitblt_bridge_screenshot(b"placeholder")
    bridge_result["base64"] = "not valid base64!"
    backend = _typed_bitblt_backend(bridge_result)
    bundle_calls: list[tuple[str, str, str | None, int]] = []
    session = _stealth_evidence_session(tmp_path, bundle_calls)
    registry = ToolRegistry()

    with patch("netcoredbg_mcp.ui.backend.create_backend", return_value=backend):
        register_ui_tools(registry, session, check_session_access=lambda _ctx: None)
        response = await registry.tools["ui_take_screenshot"](
            SimpleNamespace(),
            evidence=True,
            expected_hwnd=777,
            expected_physical_width=8,
            expected_physical_height=8,
        )

    assert response["error"] == "Bridge screenshot raw PNG is invalid"
    assert "raw_path" not in response
    assert "crop_path" not in response
    assert "hd_path" not in response
    assert bundle_calls == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_ui_take_screenshot_evidence_rejects_non_png_raw_png_before_persistence(
    tmp_path,
) -> None:
    from netcoredbg_mcp.tools.ui import register_ui_tools

    non_png_bytes = b"valid base64 payload but not a PNG"
    bridge_result = _typed_bitblt_bridge_screenshot(non_png_bytes)
    assert base64.b64decode(bridge_result["base64"], validate=True) == non_png_bytes
    backend = _typed_bitblt_backend(bridge_result)
    bundle_calls: list[tuple[str, str, str | None, int]] = []
    session = _stealth_evidence_session(tmp_path, bundle_calls)
    registry = ToolRegistry()

    with patch("netcoredbg_mcp.ui.backend.create_backend", return_value=backend):
        register_ui_tools(registry, session, check_session_access=lambda _ctx: None)
        response = await registry.tools["ui_take_screenshot"](
            SimpleNamespace(),
            evidence=True,
            expected_hwnd=777,
            expected_physical_width=8,
            expected_physical_height=8,
        )

    assert response["error"] == "Bridge screenshot raw PNG is invalid"
    assert "raw_path" not in response
    assert "crop_path" not in response
    assert "hd_path" not in response
    assert bundle_calls == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "mutation",
    (
        lambda result: result.__setitem__("process_id", 43),
        lambda result: result["capture_stability"]["after"].__setitem__("dpi", 96),
        lambda result: result["capture_stability"]["after"]["client_rect"].__setitem__("right", 7),
        lambda result: result["capture_stability"]["after"]["window_bounds"].__setitem__(
            "right", 107
        ),
        lambda result: result["foreground"]["activation"].__setitem__("verified", False),
        lambda result: result["foreground"]["restoration"].__setitem__("verified", False),
    ),
    ids=("process", "dpi", "client-geometry", "window-geometry", "activation", "restoration"),
)
@pytest.mark.asyncio
async def test_ui_take_screenshot_strict_typed_bitblt_rejects_unverified_provenance(
    tmp_path, mutation
) -> None:
    from PIL import Image

    from netcoredbg_mcp.tools.ui import register_ui_tools

    fallback_png = io.BytesIO()
    Image.new("RGB", (8, 8), (255, 255, 255)).save(fallback_png, format="PNG")
    bridge_result = _typed_bitblt_bridge_screenshot(fallback_png.getvalue())
    mutation(bridge_result)
    backend = _typed_bitblt_backend(bridge_result)
    bundle_calls: list[tuple[str, str, str | None, int]] = []
    session = _stealth_evidence_session(tmp_path, bundle_calls)
    registry = ToolRegistry()

    with patch("netcoredbg_mcp.ui.backend.create_backend", return_value=backend):
        register_ui_tools(registry, session, check_session_access=lambda _ctx: None)
        response = await registry.tools["ui_take_screenshot"](
            SimpleNamespace(),
            evidence=True,
            expected_hwnd=777,
            expected_physical_width=8,
            expected_physical_height=8,
        )

    assert response["code"] == "PHYSICAL_CAPTURE_PROVENANCE_UNAVAILABLE"
    assert bundle_calls == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_ui_take_screenshot_strict_black_typed_bitblt_rejects_target_mismatch_before_persistence(
    tmp_path,
) -> None:
    from PIL import Image

    from netcoredbg_mcp.tools.ui import register_ui_tools

    fallback_png = io.BytesIO()
    Image.new("RGB", (7, 8), (0, 0, 0)).save(fallback_png, format="PNG")
    backend = _typed_bitblt_backend(
        _typed_bitblt_bridge_screenshot(fallback_png.getvalue(), width=7, height=8)
    )
    bundle_calls: list[tuple[str, str, str | None, int]] = []
    session = _stealth_evidence_session(tmp_path, bundle_calls)
    registry = ToolRegistry()

    with patch("netcoredbg_mcp.ui.backend.create_backend", return_value=backend):
        register_ui_tools(registry, session, check_session_access=lambda _ctx: None)
        response = await registry.tools["ui_take_screenshot"](
            SimpleNamespace(),
            evidence=True,
            expected_hwnd=777,
            expected_physical_width=8,
            expected_physical_height=8,
        )

    assert isinstance(response, dict), response
    assert response["classification"] == "PROBABLE_BLACK_FRAME"
    assert "raw_path" not in response
    assert "raw_sha256" not in response
    assert bundle_calls == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("nonfinite", (float("nan"), float("inf")), ids=("nan", "infinity"))
@pytest.mark.asyncio
async def test_ui_take_screenshot_strict_typed_bitblt_rejects_nonfinite_provenance(
    tmp_path, nonfinite: float
) -> None:
    from PIL import Image

    from netcoredbg_mcp.tools.ui import register_ui_tools

    fallback_png = io.BytesIO()
    Image.new("RGB", (8, 8), (255, 255, 255)).save(fallback_png, format="PNG")
    bridge_result = _typed_bitblt_bridge_screenshot(fallback_png.getvalue())
    bridge_result["printwindow_variance"] = nonfinite
    bridge_result["printwindow_analysis"] = {
        "classification": "PROBABLE_BLACK_FRAME",
        "variance": nonfinite,
    }
    backend = _typed_bitblt_backend(bridge_result)
    bundle_calls: list[tuple[str, str, str | None, int]] = []
    session = _stealth_evidence_session(tmp_path, bundle_calls)
    registry = ToolRegistry()

    with patch("netcoredbg_mcp.ui.backend.create_backend", return_value=backend):
        register_ui_tools(registry, session, check_session_access=lambda _ctx: None)
        response = await registry.tools["ui_take_screenshot"](
            SimpleNamespace(),
            evidence=True,
            expected_hwnd=777,
            expected_physical_width=8,
            expected_physical_height=8,
        )

    assert isinstance(response, dict), response
    assert response["code"] == "PHYSICAL_CAPTURE_PROVENANCE_UNAVAILABLE"
    assert bundle_calls == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_ui_take_screenshot_ordinary_printwindow_rejects_foreign_process_before_persistence(
    tmp_path,
    foreground_case,
) -> None:
    from PIL import Image

    from netcoredbg_mcp.tools.ui import register_ui_tools

    png = io.BytesIO()
    Image.new("RGB", (8, 8), (255, 255, 255)).save(png, format="PNG")
    backend = _typed_bitblt_backend(
        _bridge_lossless_screenshot(png.getvalue(), width=8, height=8, process_id=43)
    )
    _prepare_fake_screenshot_activation(foreground_case, backend)
    bundle_calls: list[tuple[str, str, str | None, int]] = []
    session = _stealth_evidence_session(tmp_path, bundle_calls)
    session.stealth_mode = False
    session.state.activity_epoch = object()
    registry = ToolRegistry()

    with (
        patch("netcoredbg_mcp.ui.backend.create_backend", return_value=backend),
        patch("netcoredbg_mcp.ui.screenshot.get_hwnd_for_pid", return_value=777),
    ):
        register_ui_tools(registry, session, check_session_access=lambda _ctx: None)
        activation = await registry.tools["ui_bring_to_front"](SimpleNamespace())
        assert activation["data"]["activated"] is True, activation
        response = await registry.tools["ui_take_screenshot"](
            SimpleNamespace(), evidence=True, format="png"
        )

    assert isinstance(response, dict), response
    assert response["error"] == "Evidence capture requires valid bridge screenshot provenance"
    assert bundle_calls == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_ui_take_screenshot_strict_printwindow_rejects_foreign_process_before_persistence(
    tmp_path,
) -> None:
    from PIL import Image

    from netcoredbg_mcp.tools.ui import register_ui_tools

    png = io.BytesIO()
    Image.new("RGB", (8, 8), (255, 255, 255)).save(png, format="PNG")
    bridge_result = _typed_bitblt_bridge_screenshot(png.getvalue())
    bridge_result["method"] = "PrintWindow"
    bridge_result["flags"] = 2
    bridge_result["process_id"] = 43
    backend = _typed_bitblt_backend(bridge_result)
    bundle_calls: list[tuple[str, str, str | None, int]] = []
    session = _stealth_evidence_session(tmp_path, bundle_calls)
    registry = ToolRegistry()

    with patch("netcoredbg_mcp.ui.backend.create_backend", return_value=backend):
        register_ui_tools(registry, session, check_session_access=lambda _ctx: None)
        response = await registry.tools["ui_take_screenshot"](
            SimpleNamespace(),
            evidence=True,
            expected_hwnd=777,
            expected_physical_width=8,
            expected_physical_height=8,
        )

    assert isinstance(response, dict), response
    assert response["code"] == "PHYSICAL_CAPTURE_PROVENANCE_UNAVAILABLE"
    assert bundle_calls == []
    assert list(tmp_path.iterdir()) == []
