#if WINDOWS_SCREENSHOT_CODEC
using SkiaSharp;
#endif

using System.Globalization;

namespace NetCoreDbg.Mcp.Stateless.NativeScene;

internal enum ScreenshotEncoding { Webp, Png, Jpeg }
internal enum ScreenshotRoute { PrintWindow, CompositorFallback }

internal readonly record struct ScreenshotCrop(int X, int Y, int Width, int Height)
{
    internal bool Fits(int width, int height) => X <= width - Width && Y <= height - Height;
}

internal readonly record struct ScreenshotPhysicalTarget(long Hwnd, long Width, long Height);

internal readonly record struct ScreenshotTargetComparison(ScreenshotPhysicalTarget Expected, ScreenshotPhysicalTarget Actual)
{
    internal bool WidthDiffers => Expected.Width != Actual.Width;
    internal bool HeightDiffers => Expected.Height != Actual.Height;
    internal bool Matches => !WidthDiffers && !HeightDiffers;
}

internal readonly record struct ScreenshotOptions(int MaxWidth, ScreenshotEncoding Encoding, bool Evidence,
    ScreenshotCrop? Crop, ScreenshotPhysicalTarget? Target, ScreenshotRoute Route)
{
    internal ScreenshotAnnotationOptions? Annotation { get; init; }

    internal string Format => Encoding switch
    {
        ScreenshotEncoding.Png => "png",
        ScreenshotEncoding.Jpeg => "jpeg",
        _ => "webp",
    };
}

internal sealed class ObservedCompositorRefusalException(string message) : Exception(message) { }

internal sealed class ObservedBitBltOutcomeUnknownException() : Exception(
    "The capture result or foreground restoration could not be confirmed. Do not retry automatically.") { }

internal readonly record struct ScreenshotAnnotationOptions(int MaxDepth, bool InteractiveOnly, bool Compact);

internal readonly record struct PhysicalAnnotationBounds(double Left, double Top, double Right, double Bottom);

internal sealed record WindowAnnotationMark(int[] RuntimeId, PhysicalAnnotationBounds PhysicalBounds,
    string Name, string Type, string AutomationId);

internal sealed record WindowAnnotation(NativeSceneTargetIdentity Target, long Hwnd, int[] RootRuntimeId,
    PhysicalAnnotationBounds WindowBounds, int Dpi, WindowAnnotationMark[] Marks);

internal readonly record struct ObservedWindowPng(byte[] Bytes, int Width, int Height)
{
    internal WindowAnnotation? Annotation { get; init; }
}

internal sealed record FormattedWindowScreenshot(
    byte[] Preview, byte[]? Hd, int Width, int Height, byte[]? Crop);

internal sealed record RetainedWindowScreenshot(
    byte[] Preview, string Format, int Width, int Height, System.Text.Json.Nodes.JsonObject Provenance,
    NativeSceneArtifactStaging? HdFile, NativeSceneArtifactStaging? RawFile, NativeSceneArtifactStaging? CropFile,
    ScreenshotTargetComparison? Comparison, Func<bool> IsCurrent)
{
    internal WindowAnnotation? Annotation { get; init; }

    internal async Task DiscardAsync()
    {
        if (HdFile is not null) await HdFile.DiscardRasterAsync().ConfigureAwait(false);
        if (RawFile is not null) await RawFile.DiscardRasterAsync().ConfigureAwait(false);
        if (CropFile is not null) await CropFile.DiscardRasterAsync().ConfigureAwait(false);
    }
}

internal static class ObservedWindowScreenshot
{
    internal const int DefaultWidth = 1568;
    internal const int MaximumWidth = 4096;

    private const int PreviewQuality = 80;
    private const int DefaultHdQuality = 80;

    internal static int ConfiguredQuality { get; } = ReadQuality(Environment.GetEnvironmentVariable("NETCOREDBG_SCREENSHOT_QUALITY"));
    internal static string InputSchema { get; } = $$"""
        {"type":"object","properties":{
          "format":{"type":"string","default":"webp"},
          "max_width":{"type":"integer","minimum":1,"default":{{DefaultWidth}},"description":"Preview width ceiling. Values above {{MaximumWidth}} use {{MaximumWidth}}. Smaller images are not enlarged."},
          "evidence":{"type":"boolean","default":false},
          "compositor_fallback":{"type":"boolean","default":false,"description":"With evidence, try Windows Graphics Capture only if PrintWindow fails or is probably black."},
          "crop_x":{"type":["integer","null"],"minimum":0,"default":null},
          "crop_y":{"type":["integer","null"],"minimum":0,"default":null},
          "crop_width":{"type":["integer","null"],"minimum":1,"default":null},
          "crop_height":{"type":["integer","null"],"minimum":1,"default":null},
          "expected_hwnd":{"type":["integer","null"],"default":null,"description":"Assert the already selected window's nonzero HWND. Requires evidence and both physical dimensions."},
          "expected_physical_width":{"type":["integer","null"],"minimum":1,"default":null},
          "expected_physical_height":{"type":["integer","null"],"minimum":1,"default":null}
        },"additionalProperties":false}
        """;

    internal const string AnnotatedInputSchema = """
        {"type":"object","title":"ui_take_annotated_screenshotArguments","properties":{
          "max_depth":{"type":"integer","title":"Max Depth","default":3},
          "interactive_only":{"type":"boolean","title":"Interactive Only","default":true},
          "max_width":{"type":"integer","title":"Max Width","default":1568},
          "format":{"type":"string","title":"Format","default":"webp"},
          "compact":{"type":"boolean","title":"Compact","default":true}
        }}
        """;

    internal static int ReadQuality(string? setting) => ReadBoundedSetting(setting, 100, DefaultHdQuality);

    private static int ReadBoundedSetting(string? setting, int maximum, int defaultValue) =>
        int.TryParse(setting, System.Globalization.NumberStyles.Integer, System.Globalization.CultureInfo.InvariantCulture, out var value) &&
        value >= 1 && value <= maximum ? value : defaultValue;

    internal static FormattedWindowScreenshot? Format(ObservedWindowPng raster, ScreenshotOptions options, int quality, bool previewOnly)
    {
#if WINDOWS_SCREENSHOT_CODEC
        using var stream = new MemoryStream(raster.Bytes, writable: false);
        using var codec = SKCodec.Create(stream);
        if (codec is null || codec.EncodedFormat != SKEncodedImageFormat.Png ||
            codec.Info.Width != raster.Width || codec.Info.Height != raster.Height)
        {
            return null;
        }

        var crop = previewOnly ? null : options.Crop;
        var info = codec.Info.WithColorType(SKColorType.Bgra8888);
        if (info.AlphaType != SKAlphaType.Opaque)
            info = info.WithAlphaType(crop.HasValue ? SKAlphaType.Unpremul : SKAlphaType.Premul);
        using var bitmap = new SKBitmap();
        if (!bitmap.TryAllocPixels(info) || codec.GetPixels(info, bitmap.GetPixels()) != SKCodecResult.Success)
            return null;

        byte[]? cropPng = null;
        if (crop is { } rect)
        {
            using var cropped = new SKBitmap();
            if (!bitmap.ExtractSubset(cropped, new SKRectI(rect.X, rect.Y, rect.X + rect.Width, rect.Y + rect.Height)))
                return null;
            using var png = cropped.Encode(SKEncodedImageFormat.Png, PreviewQuality);
            if (png is null) return null;
            cropPng = png.ToArray();
        }

        var encoding = options.Encoding;
        var width = Math.Min(options.MaxWidth, raster.Width);
        var height = Math.Max(1, raster.Height * width / raster.Width);
        using var resized = width < raster.Width
            ? bitmap.Resize(new SKSizeI(width, height), new SKSamplingOptions(SKCubicResampler.Mitchell))
            : null;
        if (width < raster.Width && resized is null)
            return null;

        var output = resized ?? bitmap;
        var drawMarks = raster.Annotation is { Marks.Length: > 0 };
        if (drawMarks && !TryDrawAnnotations(output, raster, raster.Annotation!)) return null;
        using var webp = output.Encode(SKEncodedImageFormat.Webp, PreviewQuality);
        if (webp is null)
            return null;

        var preview = webp.ToArray();
        if (previewOnly)
            return new(preview, null, width, height, null);
        if (encoding == ScreenshotEncoding.Webp && quality == PreviewQuality)
            return new(preview, preview, width, height, cropPng);
        if (encoding == ScreenshotEncoding.Png && resized is null && !drawMarks)
            return new(preview, raster.Bytes, width, height, cropPng);

        var format = encoding switch
        {
            ScreenshotEncoding.Png => SKEncodedImageFormat.Png,
            ScreenshotEncoding.Jpeg => SKEncodedImageFormat.Jpeg,
            _ => SKEncodedImageFormat.Webp,
        };
        using var hd = output.Encode(format, encoding == ScreenshotEncoding.Png ? PreviewQuality : quality);
        return hd is null ? null : new(preview, hd.ToArray(), width, height, cropPng);
#else
        return null;
#endif
    }

#if WINDOWS_SCREENSHOT_CODEC
    private static bool TryDrawAnnotations(SKBitmap output, ObservedWindowPng raster, WindowAnnotation annotation)
    {
        var origin = annotation.WindowBounds;
        var scaleX = (double)output.Width / raster.Width;
        var scaleY = (double)output.Height / raster.Height;
        using var canvas = new SKCanvas(output);
        using var border = new SKPaint { Color = SKColors.Red, Style = SKPaintStyle.Stroke, StrokeWidth = 2 };
        using var badge = new SKPaint { Color = SKColors.Red };
        using var digits = new SKPaint { Color = SKColors.White, IsAntialias = true };
        using var font = new SKFont(SKTypeface.Default, 12);
        var rects = new SKRect[annotation.Marks.Length];
        for (var i = 0; i < rects.Length; i++)
        {
            var box = annotation.Marks[i].PhysicalBounds;
            var rect = new SKRect(
                (float)Math.Clamp((box.Left - origin.Left) * scaleX, 0, output.Width - 1),
                (float)Math.Clamp((box.Top - origin.Top) * scaleY, 0, output.Height - 1),
                (float)Math.Clamp((box.Right - origin.Left) * scaleX, 0, output.Width - 1),
                (float)Math.Clamp((box.Bottom - origin.Top) * scaleY, 0, output.Height - 1));
            rects[i] = rect;
            canvas.DrawRect(rect, border);
        }
        var badges = new (SKRect Plate, string Label)[rects.Length];
        for (var i = 0; i < rects.Length; i++)
        {
            var label = (i + 1).ToString(CultureInfo.InvariantCulture);
            var width = (int)Math.Ceiling(font.MeasureText(label)) + 4;
            if (!TryPlaceBadge(rects[i], width, output.Width, output.Height, badges.AsSpan(0, i), out var plate))
                return false;
            badges[i] = (plate, label);
            if (plate.Left != (int)rects[i].Left || plate.Bottom != (int)rects[i].Top)
                canvas.DrawLine(plate.Left + width / 2f, plate.Bottom, rects[i].Left, rects[i].Top, border);
        }
        foreach (var (plate, label) in badges)
        {
            canvas.DrawRect(plate, badge);
            canvas.DrawText(label, plate.Left + 2, plate.Top + 12, SKTextAlign.Left, font, digits);
        }
        canvas.Flush();
        return true;
    }

    private static bool TryPlaceBadge(SKRect bounds, int width, int imageWidth, int imageHeight,
        ReadOnlySpan<(SKRect Plate, string Label)> occupied, out SKRect plate)
    {
        const int height = 15;
        const int gap = 4;
        var maxX = imageWidth - width;
        var maxY = imageHeight - height;
        plate = default;
        if (maxX < 0 || maxY < 0) return false;

        var preferredX = Math.Min((int)bounds.Left, maxX);
        var preferredY = Math.Clamp((int)bounds.Top - height, 0, maxY);
        if (TryBadgeRow(preferredX, preferredY, maxX, width, height, gap, occupied, out plate)) return true;
        if (preferredX > 0 && TryBadgeRow(0, preferredY, maxX, width, height, gap, occupied, out plate)) return true;
        for (var top = 0; top <= maxY; top += height + gap)
            if (TryBadgeRow(0, top, maxX, width, height, gap, occupied, out plate)) return true;
        return false;
    }

    private static bool TryBadgeRow(int left, int top, int maxX, int width, int height, int gap,
        ReadOnlySpan<(SKRect Plate, string Label)> occupied, out SKRect plate)
    {
        while (left <= maxX)
        {
            var next = left;
            foreach (var (other, _) in occupied)
            {
                if (top < other.Bottom + gap && top + height + gap > other.Top &&
                    left < other.Right + gap && left + width + gap > other.Left)
                    next = Math.Max(next, (int)other.Right + gap);
            }
            if (next == left)
            {
                plate = new SKRect(left, top, left + width, top + height);
                return true;
            }
            left = next;
        }
        plate = default;
        return false;
    }
#endif
}
