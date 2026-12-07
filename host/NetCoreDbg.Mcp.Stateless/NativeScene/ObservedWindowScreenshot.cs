#if WINDOWS_SCREENSHOT_CODEC
using SkiaSharp;
#endif

namespace NetCoreDbg.Mcp.Stateless.NativeScene;

internal enum ScreenshotEncoding { Webp, Png, Jpeg }

internal readonly record struct ObservedWindowPng(byte[] Bytes, int Width, int Height, long Hwnd, int ProcessId);

internal sealed record FormattedWindowScreenshot(byte[] Preview, byte[] Hd, string HdMediaType, int Width, int Height);

internal sealed record RetainedWindowScreenshot(
    byte[] Preview, NativeSceneArtifactStaging HdFile, string HdSha256, string Format, int Width, int Height, long Hwnd, int ProcessId);

internal static class ObservedWindowScreenshot
{
    internal const int DefaultWidth = 1568;
    internal const int MaximumWidth = 4096;

    private const int PreviewQuality = 80;
    private const int DefaultHdQuality = 80;

    internal static int ConfiguredWidth { get; } = ReadWidth(Environment.GetEnvironmentVariable("NETCOREDBG_SCREENSHOT_MAX_WIDTH"));
    internal static int ConfiguredQuality { get; } = ReadQuality(Environment.GetEnvironmentVariable("NETCOREDBG_SCREENSHOT_QUALITY"));
    internal static string InputSchema { get; } = $$"""{"type":"object","properties":{"format":{"type":"string","enum":["webp","png","jpeg"],"default":"webp"},"max_width":{"type":"integer","minimum":1,"maximum":{{MaximumWidth}},"default":{{ConfiguredWidth}}} },"additionalProperties":false}""";

    internal static int ReadWidth(string? setting) => ReadBoundedSetting(setting, MaximumWidth, DefaultWidth);

    internal static int ReadQuality(string? setting) => ReadBoundedSetting(setting, 100, DefaultHdQuality);

    private static int ReadBoundedSetting(string? setting, int maximum, int defaultValue) =>
        int.TryParse(setting, System.Globalization.NumberStyles.Integer, System.Globalization.CultureInfo.InvariantCulture, out var value) &&
        value >= 1 && value <= maximum ? value : defaultValue;

    internal static FormattedWindowScreenshot? Format(ObservedWindowPng raster, int maxWidth, ScreenshotEncoding encoding, int quality)
    {
#if WINDOWS_SCREENSHOT_CODEC
        using var stream = new MemoryStream(raster.Bytes, writable: false);
        using var codec = SKCodec.Create(stream);
        if (codec is null || codec.EncodedFormat != SKEncodedImageFormat.Png ||
            codec.Info.Width != raster.Width || codec.Info.Height != raster.Height)
        {
            return null;
        }

        var info = codec.Info.WithColorType(SKColorType.Bgra8888);
        if (info.AlphaType != SKAlphaType.Opaque)
            info = info.WithAlphaType(SKAlphaType.Premul);
        using var bitmap = new SKBitmap();
        if (!bitmap.TryAllocPixels(info) || codec.GetPixels(info, bitmap.GetPixels()) != SKCodecResult.Success)
            return null;

        var width = Math.Min(maxWidth, raster.Width);
        var height = Math.Max(1, raster.Height * width / raster.Width);
        using var resized = width < raster.Width
            ? bitmap.Resize(new SKSizeI(width, height), new SKSamplingOptions(SKCubicResampler.Mitchell))
            : null;
        if (width < raster.Width && resized is null)
            return null;

        var output = resized ?? bitmap;
        using var webp = output.Encode(SKEncodedImageFormat.Webp, PreviewQuality);
        if (webp is null)
            return null;

        var preview = webp.ToArray();
        if (encoding == ScreenshotEncoding.Webp && quality == PreviewQuality)
            return new(preview, preview, "image/webp", width, height);
        if (encoding == ScreenshotEncoding.Png && resized is null)
            return new(preview, raster.Bytes, "image/png", width, height);

        var (format, mediaType) = encoding switch
        {
            ScreenshotEncoding.Webp => (SKEncodedImageFormat.Webp, "image/webp"),
            ScreenshotEncoding.Png => (SKEncodedImageFormat.Png, "image/png"),
            _ => (SKEncodedImageFormat.Jpeg, "image/jpeg"),
        };
        using var hd = output.Encode(format, encoding == ScreenshotEncoding.Png ? PreviewQuality : quality);
        return hd is null ? null : new(preview, hd.ToArray(), mediaType, width, height);
#else
        return null;
#endif
    }
}
