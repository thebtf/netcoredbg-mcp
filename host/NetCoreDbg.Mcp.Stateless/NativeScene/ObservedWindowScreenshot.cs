#if WINDOWS_SCREENSHOT_CODEC
using SkiaSharp;
#endif

namespace NetCoreDbg.Mcp.Stateless.NativeScene;

internal enum ScreenshotEncoding { Webp, Png, Jpeg }

internal readonly record struct ScreenshotCrop(int X, int Y, int Width, int Height)
{
    internal bool Fits(int width, int height) => X <= width - Width && Y <= height - Height;
}

internal readonly record struct ScreenshotOptions(int MaxWidth, ScreenshotEncoding Encoding, bool Evidence, ScreenshotCrop? Crop);

internal readonly record struct ObservedWindowPng(byte[] Bytes, int Width, int Height);

internal sealed record FormattedWindowScreenshot(
    byte[] Preview, byte[] Hd, string HdMediaType, int Width, int Height, byte[]? Crop);

internal sealed record RetainedWindowScreenshot(
    byte[] Preview, string Format, int Width, int Height, System.Text.Json.Nodes.JsonObject Provenance,
    NativeSceneArtifactStaging HdFile, NativeSceneArtifactStaging? RawFile, NativeSceneArtifactStaging? CropFile,
    Func<bool> IsCurrent)
{
    internal async Task DiscardAsync()
    {
        await HdFile.DiscardRasterAsync().ConfigureAwait(false);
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
          "max_width":{"type":"integer","minimum":1,"maximum":{{MaximumWidth}},"default":{{DefaultWidth}}},
          "evidence":{"type":"boolean","default":false},
          "crop_x":{"type":["integer","null"],"minimum":0,"default":null},
          "crop_y":{"type":["integer","null"],"minimum":0,"default":null},
          "crop_width":{"type":["integer","null"],"minimum":1,"default":null},
          "crop_height":{"type":["integer","null"],"minimum":1,"default":null}
        },"additionalProperties":false}
        """;

    internal static int ReadQuality(string? setting) => ReadBoundedSetting(setting, 100, DefaultHdQuality);

    private static int ReadBoundedSetting(string? setting, int maximum, int defaultValue) =>
        int.TryParse(setting, System.Globalization.NumberStyles.Integer, System.Globalization.CultureInfo.InvariantCulture, out var value) &&
        value >= 1 && value <= maximum ? value : defaultValue;

    internal static FormattedWindowScreenshot? Format(ObservedWindowPng raster, ScreenshotOptions options, int quality)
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
            info = info.WithAlphaType(options.Crop.HasValue ? SKAlphaType.Unpremul : SKAlphaType.Premul);
        using var bitmap = new SKBitmap();
        if (!bitmap.TryAllocPixels(info) || codec.GetPixels(info, bitmap.GetPixels()) != SKCodecResult.Success)
            return null;

        byte[]? cropPng = null;
        if (options.Crop is { } crop)
        {
            using var cropped = new SKBitmap();
            if (!bitmap.ExtractSubset(cropped, new SKRectI(crop.X, crop.Y, crop.X + crop.Width, crop.Y + crop.Height)))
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
        using var webp = output.Encode(SKEncodedImageFormat.Webp, PreviewQuality);
        if (webp is null)
            return null;

        var preview = webp.ToArray();
        if (encoding == ScreenshotEncoding.Webp && quality == PreviewQuality)
            return new(preview, preview, "image/webp", width, height, cropPng);
        if (encoding == ScreenshotEncoding.Png && resized is null)
            return new(preview, raster.Bytes, "image/png", width, height, cropPng);

        var (format, mediaType) = encoding switch
        {
            ScreenshotEncoding.Webp => (SKEncodedImageFormat.Webp, "image/webp"),
            ScreenshotEncoding.Png => (SKEncodedImageFormat.Png, "image/png"),
            _ => (SKEncodedImageFormat.Jpeg, "image/jpeg"),
        };
        using var hd = output.Encode(format, encoding == ScreenshotEncoding.Png ? PreviewQuality : quality);
        return hd is null ? null : new(preview, hd.ToArray(), mediaType, width, height, cropPng);
#else
        return null;
#endif
    }
}
