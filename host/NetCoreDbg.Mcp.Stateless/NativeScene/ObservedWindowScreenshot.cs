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

    internal static FormattedWindowScreenshot? Format(ObservedWindowPng raster, int maxWidth, ScreenshotEncoding encoding)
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
        using var webp = output.Encode(SKEncodedImageFormat.Webp, 80);
        if (webp is null)
            return null;

        var preview = webp.ToArray();
        if (encoding == ScreenshotEncoding.Webp)
            return new(preview, preview, "image/webp", width, height);
        if (encoding == ScreenshotEncoding.Png && resized is null)
            return new(preview, raster.Bytes, "image/png", width, height);

        var isPng = encoding == ScreenshotEncoding.Png;
        using var hd = output.Encode(isPng ? SKEncodedImageFormat.Png : SKEncodedImageFormat.Jpeg, 80);
        return hd is null ? null : new(preview, hd.ToArray(), isPng ? "image/png" : "image/jpeg", width, height);
#else
        return null;
#endif
    }
}
