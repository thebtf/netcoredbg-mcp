using System.Drawing;
using System.Buffers;
using System.Drawing.Imaging;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text.Json.Nodes;
using FlaUI.Core.AutomationElements;
using FlaUI.Core.Capturing;
using FlaUI.UIA3;

namespace FlaUIBridge.Commands;

public static class ScreenshotCommands
{
    private static readonly IScreenshotCaptureTransport ProductionCaptureTransport =
        new NativeScreenshotCaptureTransport();
    private static readonly AsyncLocal<IScreenshotCaptureTransport?> ScopedCaptureTransport = new();
    private const uint PW_RENDERFULLCONTENT = 0x00000002;
    private const double BlankFrameVarianceThreshold = 0.01;
    private const int MaximumRasterBytes = 64 * 1024 * 1024;
    private const int MaximumRasterDimension = 8_192;

    private static IScreenshotCaptureTransport CaptureTransport =>
        ScopedCaptureTransport.Value ?? ProductionCaptureTransport;

    internal static IDisposable PushCaptureTransportForTesting(IScreenshotCaptureTransport transport)
    {
        ArgumentNullException.ThrowIfNull(transport);
        var previous = ScopedCaptureTransport.Value;
        ScopedCaptureTransport.Value = transport;
        return new CaptureTransportScope(previous);
    }

    private sealed class CaptureTransportScope(IScreenshotCaptureTransport? previous) : IDisposable
    {
        private bool _disposed;

        public void Dispose()
        {
            if (_disposed)
                return;

            ScopedCaptureTransport.Value = previous;
            _disposed = true;
        }
    }
    private readonly record struct StrictCaptureTarget(long ExpectedHwnd, uint ExpectedProcessId);

    internal readonly record struct WindowGeometry(
        long Hwnd,
        int WindowLeft,
        int WindowTop,
        int WindowRight,
        int WindowBottom,
        int ClientLeft,
        int ClientTop,
        int ClientRight,
        int ClientBottom,
        uint Dpi);

    internal sealed record LosslessPngCapture(
        byte[] Bytes,
        int Width,
        int Height,
        long Hwnd,
        int WindowLeft,
        int WindowTop,
        int WindowRight,
        int WindowBottom,
        int ClientLeft,
        int ClientTop,
        int ClientRight,
        int ClientBottom,
        int Dpi,
        double Variance);

    public static JsonNode Screenshot(JsonNode? @params, UIA3Automation automation, AutomationElement? mainWindow)
    {
        if (mainWindow is null)
            throw new InvalidOperationException("Not connected. Call 'connect' first.");

        var hwndValue = @params?["hwnd"]?.GetValue<long>();
        var evidence = @params?["evidence"]?.GetValue<bool>() ?? false;
        var typedBitBltFallback = @params?["typed_bitblt_fallback"]?.GetValue<bool>() ?? false;
        StrictCaptureTarget? strictCaptureTarget = null;
        if (typedBitBltFallback)
        {
            var expectedHwnd = @params?["expected_hwnd"]?.GetValue<long>();
            var expectedWidth = @params?["expected_physical_width"]?.GetValue<int>();
            var expectedHeight = @params?["expected_physical_height"]?.GetValue<int>();
            var expectedProcessId = @params?["expected_process_id"]?.GetValue<int>();
            if (expectedHwnd is null || expectedHwnd == 0 || expectedWidth is null or <= 0 ||
                expectedHeight is null or <= 0 || expectedProcessId is null or <= 0)
            {
                throw new ArgumentException(
                    "Typed BitBlt fallback requires an expected HWND, active process ID, and positive physical dimensions.");
            }
            strictCaptureTarget = new StrictCaptureTarget(
                expectedHwnd.Value, checked((uint)expectedProcessId.Value));
        }

        var compositorExpectedProcessId = ResolveCompositorFallbackTarget(
            @params,
            typedBitBltFallback,
            evidence);

        if (JsonRpcHandler.Stealth)
        {
            var hwnd = ResolveTargetHwnd(hwndValue, mainWindow);
            if (!evidence)
                return CaptureWithPrintWindow(hwnd);

            return compositorExpectedProcessId is uint stealthCompositorProcessId
                ? CaptureEvidenceWithCompositorFallback(hwnd, stealthCompositorProcessId)
                : CaptureEvidenceWithPrintWindow(hwnd, typedBitBltFallback, strictCaptureTarget);
        }

        if (evidence)
        {
            var hwnd = ResolveTargetHwnd(hwndValue, mainWindow);
            return compositorExpectedProcessId is uint compositorProcessId
                ? CaptureEvidenceWithCompositorFallback(hwnd, compositorProcessId)
                : CaptureEvidenceWithPrintWindow(hwnd, typedBitBltFallback, strictCaptureTarget);
        }

        CaptureImage capture;

        if (hwndValue is not null)
        {
            // Find window element by HWND and capture its bounding rectangle
            var hwnd = new IntPtr(hwndValue.Value);
            var windowElement = automation.FromHandle(hwnd);
            var rect = windowElement.BoundingRectangle;
            capture = Capture.Rectangle(rect);
        }
        else
        {
            var rect = mainWindow.BoundingRectangle;
            capture = Capture.Rectangle(rect);
        }

        using (capture)
        {
            return EncodeBitmap(capture.Bitmap);
        }
    }

    internal static LosslessPngCapture CaptureLosslessPng(IntPtr hwnd, bool rejectProbablyBlack = false,
        (uint ProcessId, int Width, int Height)? admittedRaster = null)
    {
        if (hwnd == IntPtr.Zero)
            throw new ArgumentException("Target HWND must be non-zero.", nameof(hwnd));

        var before = ReadCaptureSnapshot(hwnd);
        if (admittedRaster is { } admitted &&
            (before.ProcessId != admitted.ProcessId || before.RasterWidth != admitted.Width || before.RasterHeight != admitted.Height))
            throw new InvalidOperationException("Observed raster changed before capture.");
        var bitmap = CaptureBitmapWithPrintWindow(hwnd, before.RasterWidth, before.RasterHeight)
            ?? throw new InvalidOperationException("Evidence capture requires a PrintWindow raster");
        using (bitmap)
        {
            var after = ReadCaptureSnapshot(hwnd);
            EnsureStableCaptureSnapshot(before, after);
            if (rejectProbablyBlack && IsProbablyBlackFrame(bitmap))
                throw new InvalidOperationException("The observed PrintWindow raster is probably black.");
            return new LosslessPngCapture(
                EncodePng(bitmap),
                bitmap.Width,
                bitmap.Height,
                hwnd.ToInt64(),
                after.WindowLeft,
                after.WindowTop,
                after.WindowRight,
                after.WindowBottom,
                after.ClientLeft,
                after.ClientTop,
                after.ClientRight,
                after.ClientBottom,
                checked((int)after.Dpi),
                NormalizedPixelVariance(bitmap));
        }
    }

    internal static void ValidateCaptureDimensions(int width, int height)
    {
        if (width <= 0 || width > MaximumRasterDimension)
        {
            throw new ArgumentOutOfRangeException(nameof(width));
        }

        if (height <= 0 || height > MaximumRasterDimension || (long)width * height * sizeof(int) > MaximumRasterBytes)
        {
            throw new ArgumentOutOfRangeException(nameof(height));
        }
    }

    /// <summary>
    /// Composes the internal compositor-fallback opt-in. Omission of the flag keeps every
    /// existing route, including typed BitBlt and legacy PrintWindow. The flag is only
    /// accepted together with evidence=true and a positive expected process ID, and never
    /// together with typed BitBlt.
    /// </summary>
    internal static uint? ResolveCompositorFallbackTarget(
        JsonNode? @params,
        bool typedBitBltFallback,
        bool evidence)
    {
        if (!(@params?["compositor_fallback"]?.GetValue<bool>() ?? false))
            return null;

        if (typedBitBltFallback)
        {
            throw new ArgumentException(
                "Compositor fallback and typed BitBlt fallback are mutually exclusive.");
        }

        if (!evidence)
            throw new ArgumentException("Compositor fallback requires evidence=true.");

        var expectedProcessId = @params?["expected_process_id"]?.GetValue<int>();
        if (expectedProcessId is null or <= 0)
        {
            throw new ArgumentException(
                "Compositor fallback requires a positive expected process ID.");
        }

        return checked((uint)expectedProcessId.Value);
    }

    private static IntPtr ResolveTargetHwnd(long? hwndValue, AutomationElement mainWindow)
    {
        if (hwndValue is not null)
            return new IntPtr(hwndValue.Value);

        var hwnd = mainWindow.Properties.NativeWindowHandle.ValueOrDefault;
        if (hwnd == IntPtr.Zero)
            throw new InvalidOperationException("Connected window has no native HWND");

        return hwnd;
    }

    private static JsonObject CaptureWithPrintWindow(IntPtr hwnd)
    {
        if (hwnd == IntPtr.Zero)
            throw new ArgumentException("Target HWND must be non-zero.", nameof(hwnd));

        var (width, height) = GetWindowSize(hwnd);
        double? printWindowVariance = null;
        var printWindowBitmap = CaptureBitmapWithPrintWindow(hwnd, width, height);
        if (printWindowBitmap is not null)
        {
            using (printWindowBitmap)
            {
                printWindowVariance = NormalizedPixelVariance(printWindowBitmap);
                if (!IsBlankFrame(printWindowBitmap))
                {
                    var printWindowResult = EncodeBitmap(printWindowBitmap);
                    printWindowResult["method"] = "PrintWindow";
                    printWindowResult["flags"] = (int)PW_RENDERFULLCONTENT;
                    printWindowResult["variance"] = printWindowVariance.Value;
                    return printWindowResult;
                }
            }
        }

        using var fallbackBitmap = CaptureWithFlashFocusBitBlt(hwnd, width, height);
        var result = EncodeBitmap(fallbackBitmap);
        result["method"] = "BitBlt";
        result["fallback"] = "flash-focus";
        if (printWindowVariance is not null)
        {
            result["printwindow_variance"] = printWindowVariance.Value;
        }
        return result;
    }

    private static JsonObject CaptureEvidenceWithPrintWindow(
        IntPtr hwnd,
        bool typedBitBltFallback,
        StrictCaptureTarget? strictCaptureTarget)
    {
        var connectedProcessId = RequireConnectedProcessId();
        return CaptureEvidenceWithPrintWindow(hwnd, connectedProcessId, typedBitBltFallback, strictCaptureTarget,
            static (png, receipt) =>
            {
                receipt["base64"] = Convert.ToBase64String(png);
                return receipt;
            });
    }

    internal static JsonObject CaptureEvidenceWithPrintWindow(IntPtr hwnd, CaptureSnapshot admitted,
        Action requireAuthority, Func<bool> originalOwnerAlive, Func<byte[], JsonObject, JsonObject> assemble)
    {
        void RequireAdmittedWindow() => EnsureCaptureAuthority(hwnd, admitted, 0, admitted.ProcessId, requireAuthority);

        var result = CaptureEvidenceWithPrintWindow(hwnd, admitted.ProcessId, true,
            new StrictCaptureTarget(hwnd.ToInt64(), admitted.ProcessId), assemble, RequireAdmittedWindow, originalOwnerAlive);
        RequireAdmittedWindow();
        return result;
    }

    private static JsonObject CaptureEvidenceWithPrintWindow(IntPtr hwnd, uint connectedProcessId,
        bool typedBitBltFallback, StrictCaptureTarget? strictCaptureTarget, Func<byte[], JsonObject, JsonObject> assemble,
        Action? requireAdmittedWindow = null, Func<bool>? originalOwnerAlive = null)
    {
        if (typedBitBltFallback && strictCaptureTarget is StrictCaptureTarget expectedTarget)
        {
            if (hwnd.ToInt64() != expectedTarget.ExpectedHwnd)
                throw new InvalidOperationException("Capture HWND does not match the expected capture target.");
            EnsureStrictExpectedHandle(expectedTarget);
        }

        var printWindowBefore = ReadCaptureSnapshot(hwnd);
        EnsureStrictCaptureProcess(printWindowBefore, connectedProcessId);
        if (typedBitBltFallback && strictCaptureTarget is StrictCaptureTarget strictBefore)
            EnsureStrictCaptureProcess(printWindowBefore, strictBefore.ExpectedProcessId);
        requireAdmittedWindow?.Invoke();
        var printWindowBitmap = CaptureBitmapWithPrintWindow(
            hwnd, printWindowBefore.RasterWidth, printWindowBefore.RasterHeight)
            ?? throw new InvalidOperationException("Evidence capture requires a PrintWindow raster");
        if (printWindowBitmap.Width != printWindowBefore.RasterWidth ||
            printWindowBitmap.Height != printWindowBefore.RasterHeight)
        {
            printWindowBitmap.Dispose();
            throw new InvalidOperationException("PrintWindow raster dimensions do not match the capture target.");
        }

        CaptureSnapshot printWindowAfter;
        double printWindowVariance;
        using (printWindowBitmap)
        {
            printWindowAfter = ReadCaptureSnapshot(hwnd);
            EnsureStableCaptureSnapshot(printWindowBefore, printWindowAfter);
            EnsureStrictCaptureProcess(printWindowAfter, connectedProcessId);
            if (typedBitBltFallback && strictCaptureTarget is StrictCaptureTarget strictAfter)
                EnsureStrictCaptureProcess(printWindowAfter, strictAfter.ExpectedProcessId);
            requireAdmittedWindow?.Invoke();
            printWindowVariance = NormalizedPixelVariance(printWindowBitmap);
            if (!IsProbablyBlackFrame(printWindowBitmap))
            {
                var printWindowResult = new JsonObject
                {
                    ["method"] = "PrintWindow", ["flags"] = (int)PW_RENDERFULLCONTENT,
                    ["variance"] = printWindowVariance,
                    ["width"] = printWindowBitmap.Width, ["height"] = printWindowBitmap.Height,
                };
                if (requireAdmittedWindow is not null)
                {
                    AddCapturePolicy(printWindowResult, 0);
                    AddCaptureStability(printWindowResult, hwnd, printWindowBefore, printWindowAfter);
                }
                return assemble(EncodePng(printWindowBitmap), AddCaptureProvenance(printWindowResult, hwnd, printWindowAfter));
            }
        }

        var fallbackTarget = strictCaptureTarget ?? new StrictCaptureTarget(
            hwnd.ToInt64(), connectedProcessId);
        return CaptureEvidenceWithVerifiedBitBltFallback(
            hwnd, fallbackTarget, printWindowAfter, printWindowVariance, assemble, requireAdmittedWindow, originalOwnerAlive);
    }

    private static JsonObject CaptureEvidenceWithCompositorFallback(
        IntPtr hwnd,
        uint expectedProcessId)
    {
        void RequireConnectedOwner()
        {
            if (checked((uint)JsonRpcHandler.RequireOriginalConnectedProcess()) != expectedProcessId)
                throw new InvalidOperationException("Capture target does not belong to the active debuggee process.");
        }

        return CaptureEvidenceWithCompositorFallback(hwnd, expectedProcessId, RequireConnectedOwner,
            "retained_connected_process", static (png, receipt) =>
            {
                receipt["base64"] = Convert.ToBase64String(png);
                return receipt;
            });
    }

    internal static JsonObject CaptureEvidenceWithCompositorFallback(
        IntPtr hwnd, uint connectedProcessId, Action requireAuthority, string processOwner,
        Func<byte[], JsonObject, JsonObject> assemble)
    {
        requireAuthority();
        var before = ReadCaptureSnapshot(hwnd);
        EnsureSelectedProcess(before, connectedProcessId);
        // Policy and identity are established before any raster attempt, so an
        // unauthorized or unknown-affinity window never reaches PrintWindow or the
        // compositor and never produces a persisted raster.
        var affinity = CaptureTransport.ReadCaptureAffinity(hwnd);
        if (affinity != 0)
            throw new InvalidOperationException("Capture policy forbids this window.");

        double? printWindowVariance = null;
        var printWindowBitmap = CaptureBitmapWithPrintWindow(hwnd, before.RasterWidth, before.RasterHeight);
        CaptureSnapshot printWindowAfter;
        using (printWindowBitmap)
        {
            printWindowAfter = ReadCaptureSnapshot(hwnd);
            EnsureStableCaptureSnapshot(before, printWindowAfter);
            EnsureSelectedProcess(printWindowAfter, connectedProcessId);
            EnsureStableCapturePolicy(hwnd, affinity);
            requireAuthority();
            if (printWindowBitmap is not null)
            {
                if (printWindowBitmap.Width != before.RasterWidth ||
                    printWindowBitmap.Height != before.RasterHeight)
                {
                    throw new InvalidOperationException(
                        "PrintWindow raster dimensions do not match the capture target.");
                }

                printWindowVariance = NormalizedPixelVariance(printWindowBitmap);
                if (!IsProbablyBlackFrame(printWindowBitmap))
                {
                    var png = EncodePng(printWindowBitmap);
                    var printWindowResult = new JsonObject
                    {
                        ["method"] = "PrintWindow", ["flags"] = (int)PW_RENDERFULLCONTENT,
                        ["variance"] = printWindowVariance.Value,
                        ["width"] = printWindowBitmap.Width, ["height"] = printWindowBitmap.Height,
                    };
                    AddCapturePolicy(printWindowResult, affinity);
                    AddCaptureStability(printWindowResult, hwnd, before, printWindowAfter);
                    var printWindowAssembled = assemble(png, AddCaptureProvenance(printWindowResult, hwnd, printWindowAfter));
                    EnsureCaptureAuthority(hwnd, printWindowAfter, affinity, connectedProcessId, requireAuthority);
                    return printWindowAssembled;
                }
            }
        }

        // Only a null or probable-black PrintWindow raster reaches this point.
        using var compositor = CaptureTransport.CaptureCompositorWindow(
            hwnd, printWindowAfter, CancellationToken.None);
        var compositorAfter = ReadCaptureSnapshot(hwnd);
        EnsureStableCaptureSnapshot(printWindowAfter, compositorAfter);
        EnsureSelectedProcess(compositorAfter, connectedProcessId);
        EnsureStableCapturePolicy(hwnd, affinity);
        requireAuthority();
        if (compositor.WindowClosed)
            throw new InvalidOperationException("Capture target closed during compositor capture.");
        if (compositor.FrameTimeTicks <= 0)
            throw new InvalidOperationException("Compositor frame has no positive native timestamp.");
        if (compositor.FrameWidth != compositor.ItemWidth || compositor.FrameHeight != compositor.ItemHeight)
        {
            throw new InvalidOperationException(
                "Compositor frame content size differs from the capture item size.");
        }

        // Guard the decoded raster against the frame content pair as well. An injected
        // transport bypasses the native CopyBitmap checks, so the encoded PNG dimensions
        // must not be allowed to disagree with the geometry the metadata reports.
        if (compositor.Bitmap.Width != compositor.FrameWidth ||
            compositor.Bitmap.Height != compositor.FrameHeight)
        {
            throw new InvalidOperationException(
                "Compositor raster dimensions differ from the frame content size.");
        }

        // The compositor raster covers the window's rendered content. It is accepted on
        // its own dimensions, never rescaled to window_bounds, and the physical bounds
        // stay recorded separately.
        var compositorPng = EncodePng(compositor.Bitmap);
        var result = new JsonObject
        {
            ["method"] = "WindowsGraphicsCapture",
            ["width"] = compositor.FrameWidth, ["height"] = compositor.FrameHeight,
        };
        result["evidence_grade"] = "compositor_window_raster";
        result["capture_authority"] = "hwnd_compositor_frame";
        result["source_api"] = "GraphicsCaptureItem.CreateForWindow";
        result["alternate_attempts"] = 1;
        result["fallback_reason"] = printWindowVariance is null
            ? "printwindow_failed"
            : "probable_black_printwindow";
        if (printWindowVariance is not null)
        {
            result["printwindow_variance"] = printWindowVariance.Value;
            result["printwindow_classification"] = "probable_black_discarded";
            result["printwindow_analysis"] = new JsonObject
            {
                ["classification"] = "PROBABLE_BLACK_FRAME",
                ["variance"] = printWindowVariance.Value,
            };
        }

        result["compositor"] = new JsonObject
        {
            ["item_size"] = new JsonObject
            {
                ["width"] = compositor.ItemWidth,
                ["height"] = compositor.ItemHeight,
            },
            ["frame_content_size"] = new JsonObject
            {
                ["width"] = compositor.FrameWidth,
                ["height"] = compositor.FrameHeight,
            },
            ["frame_time_ticks"] = compositor.FrameTimeTicks,
            ["window_closed"] = compositor.WindowClosed,
            ["policy"] = new JsonObject
            {
                ["status"] = "ALLOWED",
                ["affinity"] = affinity,
                ["source_api"] = "GetWindowDisplayAffinity",
            },
            ["process_identity"] = new JsonObject
            {
                ["process_id"] = checked((int)compositorAfter.ProcessId),
                ["connected_process_id"] = checked((int)connectedProcessId),
                ["owner"] = processOwner,
            },
        };
        AddCapturePolicy(result, affinity);
        AddCaptureStability(result, hwnd, printWindowAfter, compositorAfter);
        var assembled = assemble(compositorPng, AddCaptureProvenance(result, hwnd, compositorAfter));
        EnsureCaptureAuthority(hwnd, compositorAfter, affinity, connectedProcessId, requireAuthority);
        return assembled;
    }

    private static void AddCapturePolicy(JsonObject result, uint affinity)
    {
        result["capture_policy"] = new JsonObject
        {
            ["status"] = "ALLOWED",
            ["affinity"] = affinity,
            ["source_api"] = "GetWindowDisplayAffinity",
        };
    }

    private static void AddCaptureStability(
        JsonObject result,
        IntPtr hwnd,
        CaptureSnapshot before,
        CaptureSnapshot after)
    {
        result["capture_stability"] = new JsonObject
        {
            ["before"] = CaptureSnapshotJson(hwnd, before),
            ["after"] = CaptureSnapshotJson(hwnd, after),
        };
        result["foreground"] = new JsonObject { ["mutation_attempted"] = false };
    }

    private static void EnsureSelectedProcess(CaptureSnapshot snapshot, uint expectedProcessId)
    {
        if (snapshot.ProcessId != expectedProcessId)
            throw new InvalidOperationException("Capture target does not belong to the active debuggee process.");
    }

    /// <summary>
    /// Verifies the retained owner, physical geometry and capture policy at guarded raster boundaries.
    /// </summary>
    private static void EnsureCaptureAuthority(
        IntPtr hwnd,
        CaptureSnapshot expected,
        uint expectedAffinity,
        uint connectedProcessId,
        Action requireAuthority)
    {
        requireAuthority();
        if (CaptureTransport.ReadSnapshot(hwnd) != expected)
            throw new InvalidOperationException("Capture target geometry changed during guarded raster capture.");
        EnsureSelectedProcess(expected, connectedProcessId);
        EnsureStableCapturePolicy(hwnd, expectedAffinity);
        requireAuthority();
    }

    private static void EnsureStableCapturePolicy(IntPtr hwnd, uint expected)
    {
        if (CaptureTransport.ReadCaptureAffinity(hwnd) != expected)
            throw new InvalidOperationException("Capture policy changed during raster capture.");
    }

    private static JsonObject CaptureEvidenceWithVerifiedBitBltFallback(
        IntPtr hwnd,
        StrictCaptureTarget strictCaptureTarget,
        CaptureSnapshot printWindowAfter,
        double printWindowVariance,
        Func<byte[], JsonObject, JsonObject> assemble,
        Action? requireAdmittedWindow,
        Func<bool>? originalOwnerAlive)
    {
        var guarded = requireAdmittedWindow is not null;
        var activationPolicy = guarded ? ForegroundActivationPolicy.GuardedNative : ForegroundActivationPolicy.LegacyBridge;
        var savedForeground = CaptureTransport.GetForegroundWindow();
        if (guarded && savedForeground == IntPtr.Zero)
            throw new InvalidOperationException("Typed BitBlt fallback has no restorable foreground window.");
        CaptureSnapshot? savedForegroundSnapshot = savedForeground == IntPtr.Zero
            ? null
            : ReadCaptureSnapshot(savedForeground);
        var activation = new JsonObject
        {
            ["attempted"] = true,
            ["set_foreground_returned"] = false,
            ["foreground_hwnd"] = hwnd.ToInt64(),
            ["verified"] = false,
        };
        var restoration = new JsonObject
        {
            ["required"] = savedForeground != IntPtr.Zero,
            ["attempted"] = false,
            ["set_foreground_returned"] = false,
            ["foreground_hwnd"] = savedForeground.ToInt64(),
            ["verified"] = false,
        };
        using var savedOwner = guarded && savedForegroundSnapshot is { } savedIdentity
            ? JsonRpcHandler.CaptureConnectedProcess(checked((int)savedIdentity.ProcessId)) : null;
        if (savedForegroundSnapshot is CaptureSnapshot savedForegroundIdentity)
            restoration["process_id"] = checked((int)savedForegroundIdentity.ProcessId);

        requireAdmittedWindow?.Invoke();
        if (savedOwner is not null && JsonRpcHandler.HasProcessExited(savedOwner))
            throw new InvalidOperationException("Typed BitBlt fallback lost the original foreground owner.");
        ForegroundTransition activationTransition = default;
        try
        {
            activationTransition = CaptureTransport.ActivateForegroundVerified(
                hwnd,
                strictCaptureTarget.ExpectedProcessId,
                guarded ? savedForeground : IntPtr.Zero,
                guarded ? savedForegroundSnapshot?.ProcessId ?? 0 : 0,
                activationPolicy);
            activation["set_foreground_returned"] = activationTransition.SetForegroundReturned;
            if (!activationTransition.Verified || (guarded && !activationTransition.SetForegroundReturned))
                throw new InvalidOperationException("Typed BitBlt fallback could not activate the capture target safely.");
            activation["verified"] = true;

            var fallbackBefore = ReadCaptureSnapshot(hwnd);
            EnsureStableCaptureSnapshot(printWindowAfter, fallbackBefore);
            EnsureStrictCaptureProcess(fallbackBefore, strictCaptureTarget.ExpectedProcessId);
            requireAdmittedWindow?.Invoke();
            if (CaptureTransport.GetForegroundWindow() != hwnd)
                throw new InvalidOperationException("Typed BitBlt fallback lost foreground before raster capture.");
            using var fallbackBitmap = CaptureBitmapWithBitBlt(
                hwnd, fallbackBefore.RasterWidth, fallbackBefore.RasterHeight);
            if (CaptureTransport.GetForegroundWindow() != hwnd)
                throw new InvalidOperationException("Typed BitBlt fallback lost foreground during raster capture.");
            var fallbackAfter = ReadCaptureSnapshot(hwnd);
            EnsureStableCaptureSnapshot(fallbackBefore, fallbackAfter);
            EnsureStrictCaptureProcess(fallbackAfter, strictCaptureTarget.ExpectedProcessId);

            requireAdmittedWindow?.Invoke();
            if (guarded && (fallbackBitmap.Width != fallbackBefore.RasterWidth ||
                fallbackBitmap.Height != fallbackBefore.RasterHeight || IsProbablyBlackFrame(fallbackBitmap)))
                throw new InvalidOperationException("Typed BitBlt fallback did not produce a trustworthy window raster.");

            var result = new JsonObject { ["width"] = fallbackBitmap.Width, ["height"] = fallbackBitmap.Height };
            result["method"] = "BitBlt";
            result["fallback"] = "flash-focus";
            result["fallback_reason"] = "probable_black_printwindow";
            result["authority"] = "foreground_window_gdi_raster";
            result["capture_authority"] = "foreground_window_gdi_raster";
            result["source_api"] = "GetWindowDC";
            result["rop"] = "SRCCOPY";
            result["evidence_grade"] = "typed_bitblt_fallback";
            result["alternate_attempts"] = 1;
            result["printwindow_classification"] = "probable_black_discarded";
            result["printwindow_variance"] = printWindowVariance;
            result["printwindow_analysis"] = new JsonObject
            {
                ["classification"] = "PROBABLE_BLACK_FRAME",
                ["variance"] = printWindowVariance,
            };
            result["process_id"] = checked((int)fallbackAfter.ProcessId);
            result["capture_stability"] = new JsonObject
            {
                ["before"] = CaptureSnapshotJson(hwnd, fallbackBefore),
                ["after"] = CaptureSnapshotJson(hwnd, fallbackAfter),
            };
            result["foreground"] = new JsonObject
            {
                ["activation"] = activation,
                ["restoration"] = restoration,
            };
            if (guarded) AddCapturePolicy(result, 0);
            return assemble(EncodePng(fallbackBitmap), AddCaptureProvenance(result, hwnd, fallbackAfter));
        }
        finally
        {
            if (savedForeground == IntPtr.Zero)
            {
                restoration["verified"] = true;
            }
            else if (!guarded || activationTransition.Verified ||
                (activationTransition.Attempted && savedForeground != hwnd && CaptureTransport.GetForegroundWindow() == hwnd))
            {
                if (savedForegroundSnapshot is not CaptureSnapshot restoredForegroundIdentity ||
                    originalOwnerAlive?.Invoke() == false ||
                    (savedOwner is not null && JsonRpcHandler.HasProcessExited(savedOwner)) ||
                    CaptureTransport.GetForegroundWindow() != hwnd ||
                    ReadCaptureSnapshot(savedForeground).ProcessId != restoredForegroundIdentity.ProcessId)
                {
                    throw new InvalidOperationException("Typed BitBlt fallback could not restore foreground safely.");
                }

                restoration["attempted"] = true;
                var restorationTransition = CaptureTransport.ActivateForegroundVerified(
                    savedForeground,
                    restoredForegroundIdentity.ProcessId,
                    hwnd,
                    printWindowAfter.ProcessId,
                    activationPolicy);
                restoration["set_foreground_returned"] = restorationTransition.SetForegroundReturned;
                if (!restorationTransition.Verified || (guarded && !restorationTransition.SetForegroundReturned))
                    throw new InvalidOperationException("Typed BitBlt fallback could not restore foreground safely.");
                if (guarded && (CaptureTransport.GetForegroundWindow() != savedForeground ||
                    (savedOwner is not null && JsonRpcHandler.HasProcessExited(savedOwner))))
                    throw new InvalidOperationException("Typed BitBlt fallback could not verify the restored foreground owner.");
                restoration["verified"] = true;
            }
        }
    }

    internal static JsonObject CaptureSnapshotJson(IntPtr hwnd, CaptureSnapshot snapshot)
    {
        return new JsonObject
        {
            ["hwnd"] = hwnd.ToInt64(),
            ["process_id"] = checked((int)snapshot.ProcessId),
            ["client_rect"] = new JsonObject
            {
                ["left"] = snapshot.ClientLeft,
                ["top"] = snapshot.ClientTop,
                ["right"] = snapshot.ClientRight,
                ["bottom"] = snapshot.ClientBottom,
                ["unit"] = "physical_px",
                ["coordinate_space"] = "client",
                ["source_api"] = "GetClientRect",
            },
            ["window_bounds"] = new JsonObject
            {
                ["left"] = snapshot.WindowLeft,
                ["top"] = snapshot.WindowTop,
                ["right"] = snapshot.WindowRight,
                ["bottom"] = snapshot.WindowBottom,
                ["unit"] = "physical_px",
                ["coordinate_space"] = "screen",
                ["source_api"] = "GetWindowRect",
            },
            ["dpi"] = checked((int)snapshot.Dpi),
        };
    }

    private static void EnsureStrictExpectedHandle(StrictCaptureTarget strictCaptureTarget)
    {
        var expectedSnapshot = ReadCaptureSnapshot(new IntPtr(strictCaptureTarget.ExpectedHwnd));
        EnsureStrictCaptureProcess(expectedSnapshot, strictCaptureTarget.ExpectedProcessId);
    }

    private static uint RequireConnectedProcessId()
    {
        var processId = JsonRpcHandler.ProcessId;
        if (processId <= 0)
            throw new InvalidOperationException("Evidence capture requires a positive connected process ID.");

        return checked((uint)processId);
    }

    private static void EnsureStrictCaptureProcess(CaptureSnapshot snapshot, uint expectedProcessId)
    {
        if (snapshot.ProcessId != expectedProcessId)
            throw new InvalidOperationException("Capture target does not belong to the active debuggee process.");
    }

    private static (int width, int height) GetWindowSize(IntPtr hwnd)
    {
        var snapshot = ReadCaptureSnapshot(hwnd);
        return (snapshot.RasterWidth, snapshot.RasterHeight);
    }

    internal static WindowGeometry ReadWindowGeometry(IntPtr hwnd)
    {
        var snapshot = ReadCaptureSnapshot(hwnd);
        return new WindowGeometry(
            hwnd.ToInt64(),
            snapshot.WindowLeft,
            snapshot.WindowTop,
            snapshot.WindowRight,
            snapshot.WindowBottom,
            snapshot.ClientLeft,
            snapshot.ClientTop,
            snapshot.ClientRight,
            snapshot.ClientBottom,
            snapshot.Dpi);
    }

    internal static CaptureSnapshot ReadCaptureSnapshot(IntPtr hwnd) =>
        CaptureTransport.ReadSnapshot(hwnd);

    internal static uint ReadCaptureAffinity(IntPtr hwnd) => CaptureTransport.ReadCaptureAffinity(hwnd);

    private static void EnsureStableCaptureSnapshot(CaptureSnapshot before, CaptureSnapshot after)
    {
        if (before != after)
            throw new InvalidOperationException("Capture target changed during raster capture.");
    }

    private static JsonObject AddCaptureProvenance(JsonObject result, IntPtr hwnd, CaptureSnapshot snapshot)
    {
        result["hwnd"] = hwnd.ToInt64();
        result["process_id"] = checked((int)snapshot.ProcessId);
        result["client_rect"] = new JsonObject
        {
            ["left"] = snapshot.ClientLeft,
            ["top"] = snapshot.ClientTop,
            ["right"] = snapshot.ClientRight,
            ["bottom"] = snapshot.ClientBottom,
            ["unit"] = "physical_px",
            ["coordinate_space"] = "client",
            ["source_api"] = "GetClientRect",
        };
        result["window_bounds"] = new JsonObject
        {
            ["left"] = snapshot.WindowLeft,
            ["top"] = snapshot.WindowTop,
            ["right"] = snapshot.WindowRight,
            ["bottom"] = snapshot.WindowBottom,
            ["unit"] = "physical_px",
            ["coordinate_space"] = "screen",
            ["source_api"] = "GetWindowRect",
        };
        result["dpi"] = (int)snapshot.Dpi;
        result["bridge_assembly"] = GetManagedAssemblyIdentity();
        return result;
    }

    private static JsonObject GetManagedAssemblyIdentity()
    {
        var path = typeof(ScreenshotCommands).Assembly.Location;
        if (string.IsNullOrWhiteSpace(path) || !File.Exists(path))
            path = Environment.ProcessPath ?? string.Empty;
        if (!File.Exists(path))
            throw new InvalidOperationException("Evidence capture requires a readable managed bridge artifact path.");

        using var stream = File.OpenRead(path);
        return new JsonObject
        {
            ["path"] = path,
            ["sha256"] = Convert.ToHexString(SHA256.HashData(stream)).ToLowerInvariant(),
        };
    }

    private static Bitmap? CaptureBitmapWithPrintWindow(IntPtr hwnd, int width, int height) =>
        CaptureTransport.CapturePrintWindow(hwnd, width, height);

    private static Bitmap CaptureWithFlashFocusBitBlt(IntPtr hwnd, int width, int height)
    {
        var savedForeground = CaptureTransport.GetForegroundWindow();
        try
        {
            CaptureTransport.RestoreWindow(hwnd);
            CaptureTransport.SetForegroundWindow(hwnd);
            return CaptureBitmapWithBitBlt(hwnd, width, height);
        }
        finally
        {
            if (savedForeground != IntPtr.Zero)
                CaptureTransport.SetForegroundWindow(savedForeground);
        }
    }

    private static Bitmap CaptureBitmapWithBitBlt(IntPtr hwnd, int width, int height) =>
        CaptureTransport.CaptureBitBlt(hwnd, width, height);

    private static bool IsBlankFrame(Bitmap bitmap)
    {
        return NormalizedPixelVariance(bitmap) < BlankFrameVarianceThreshold;
    }

    private static bool IsProbablyBlackFrame(Bitmap bitmap)
    {
        const double maxMeanLuminance = 8.0;
        const int darkLuminanceThreshold = 16;
        const double minimumDarkPixelFraction = 0.995;

        if (SupportsDirectPixelScanning(bitmap.PixelFormat))
        {
            return ClassifyFullFrame(
                bitmap,
                maxMeanLuminance,
                darkLuminanceThreshold,
                minimumDarkPixelFraction);
        }

        using var classificationBitmap = ConvertToClassificationBitmap(bitmap);
        return ClassifyFullFrame(
            classificationBitmap,
            maxMeanLuminance,
            darkLuminanceThreshold,
            minimumDarkPixelFraction);
    }

    private static bool SupportsDirectPixelScanning(PixelFormat pixelFormat) =>
        pixelFormat is PixelFormat.Format24bppRgb
            or PixelFormat.Format32bppRgb
            or PixelFormat.Format32bppArgb
            or PixelFormat.Format32bppPArgb;

    private static Bitmap ConvertToClassificationBitmap(Bitmap bitmap)
    {
        var converted = new Bitmap(bitmap.Width, bitmap.Height, PixelFormat.Format32bppArgb);
        try
        {
            using var graphics = Graphics.FromImage(converted);
            graphics.DrawImageUnscaled(bitmap, 0, 0);
            return converted;
        }
        catch
        {
            converted.Dispose();
            throw;
        }
    }

    private static bool ClassifyFullFrame(
        Bitmap bitmap,
        double maxMeanLuminance,
        int darkLuminanceThreshold,
        double minimumDarkPixelFraction)
    {
        var pixelFormat = bitmap.PixelFormat;
        var bytesPerPixel = Image.GetPixelFormatSize(pixelFormat) / 8;
        var pixelCount = checked((long)bitmap.Width * bitmap.Height);
        var darkLuminanceThresholdMilli = darkLuminanceThreshold * 1_000;
        var bitmapData = bitmap.LockBits(
            new Rectangle(0, 0, bitmap.Width, bitmap.Height),
            ImageLockMode.ReadOnly,
            pixelFormat);
        try
        {
            var stride = Math.Abs(bitmapData.Stride);
            var row = ArrayPool<byte>.Shared.Rent(stride);
            try
            {
                long luminanceSumMilli = 0;
                long darkPixelCount = 0;
                for (var y = 0; y < bitmap.Height; y++)
                {
                    var rowStart = IntPtr.Add(bitmapData.Scan0, checked(y * bitmapData.Stride));
                    Marshal.Copy(rowStart, row, 0, stride);
                    for (var x = 0; x < bitmap.Width; x++)
                    {
                        var pixelOffset = x * bytesPerPixel;
                        var luminanceMilli = (299 * row[pixelOffset + 2])
                            + (587 * row[pixelOffset + 1])
                            + (114 * row[pixelOffset]);
                        luminanceSumMilli += luminanceMilli;
                        if (luminanceMilli <= darkLuminanceThresholdMilli)
                            darkPixelCount++;
                    }
                }

                return (double)luminanceSumMilli / (pixelCount * 1_000) <= maxMeanLuminance
                    && (double)darkPixelCount / pixelCount >= minimumDarkPixelFraction;
            }
            finally
            {
                ArrayPool<byte>.Shared.Return(row);
            }
        }
        finally
        {
            bitmap.UnlockBits(bitmapData);
        }
    }

    private static double NormalizedPixelVariance(Bitmap bitmap)
    {
        var xStep = Math.Max(1, bitmap.Width / 100);
        var yStep = Math.Max(1, bitmap.Height / 100);
        double count = 0;
        double sum = 0;
        double sumSquares = 0;

        for (var y = 0; y < bitmap.Height; y += yStep)
        {
            for (var x = 0; x < bitmap.Width; x += xStep)
            {
                var color = bitmap.GetPixel(x, y);
                var luminance = ((0.2126 * color.R) + (0.7152 * color.G) + (0.0722 * color.B)) / 255.0;
                count++;
                sum += luminance;
                sumSquares += luminance * luminance;
            }
        }

        if (count == 0)
            return 0;

        var mean = sum / count;
        return Math.Max(0, (sumSquares / count) - (mean * mean));
    }

    private static JsonObject EncodeBitmap(Bitmap bitmap)
    {
        var bytes = EncodePng(bitmap);
        var base64 = Convert.ToBase64String(bytes);
        return new JsonObject
        {
            ["base64"] = base64,
            ["width"] = bitmap.Width,
            ["height"] = bitmap.Height
        };
    }

    private static byte[] EncodePng(Bitmap bitmap)
    {
        using var ms = new MemoryStream();
        bitmap.Save(ms, ImageFormat.Png);
        return ms.ToArray();
    }
}
