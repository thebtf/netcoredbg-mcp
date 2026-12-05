using System.Text;
using System.Text.Json.Serialization;

namespace NetCoreDbg.Mcp.CodeSearch.Core;

public sealed record FrameSourceLine(
    [property: JsonPropertyName("line")] int Line,
    [property: JsonPropertyName("text")] string Text,
    [property: JsonPropertyName("current")] bool Current);

public static class FrameSourceWindow
{
    private const int Radius = 5;
    private const int MaximumSourceBytes = 1024 * 1024;
    private const int MaximumLineScalars = 512;

    /// <summary>Reads an optional debug excerpt from an admitted seekable stream at offset zero, without taking ownership.</summary>
    public static IReadOnlyList<FrameSourceLine>? Read(Stream admitted, long line, CancellationToken cancellationToken)
    {
        cancellationToken.ThrowIfCancellationRequested();
        var length = admitted.Length;
        if (length is <= 0 or > MaximumSourceBytes || line < 1 || line > length)
            return null;

        var first = (int)Math.Max(1L, line - Radius);
        var last = (int)line + Radius;
        Span<byte> block = stackalloc byte[4096];
        Span<byte> selected = stackalloc byte[MaximumLineScalars * 4];
        List<FrameSourceLine>? window = null;
        var number = 1;
        var selectedLength = 0;
        var lineHasBytes = false;
        var afterCr = false;
        var remaining = (int)length;
        while (remaining > 0 && number <= last)
        {
            cancellationToken.ThrowIfCancellationRequested();
            var read = admitted.Read(block[..Math.Min(block.Length, remaining)]);
            cancellationToken.ThrowIfCancellationRequested();
            if (read == 0) break;
            remaining -= read;
            foreach (var value in block[..read])
            {
                if (afterCr)
                {
                    afterCr = false;
                    if (value == '\n') continue;
                }
                if (value is (byte)'\n' or (byte)'\r')
                {
                    if (number >= first && !Append(ref window, selected[..selectedLength], number, line)) return null;
                    if (++number > last) break;
                    selectedLength = 0;
                    lineHasBytes = false;
                    afterCr = value == '\r';
                    continue;
                }
                lineHasBytes = true;
                if (number < first) continue;
                if (selectedLength == selected.Length) return null;
                selected[selectedLength++] = value;
            }
        }

        if (lineHasBytes && number >= first && number <= last
            && !Append(ref window, selected[..selectedLength], number, line)) return null;
        cancellationToken.ThrowIfCancellationRequested();
        return window is not null && window[^1].Line >= line && admitted.Length <= MaximumSourceBytes ? window : null;
    }

    private static bool Append(ref List<FrameSourceLine>? window, ReadOnlySpan<byte> bytes, int number, long requested)
    {
        var text = Encoding.UTF8.GetString(bytes);
        var scalars = 0;
        foreach (var _ in text.EnumerateRunes())
            if (++scalars > MaximumLineScalars) return false;
        (window ??= new List<FrameSourceLine>(2 * Radius + 1)).Add(new FrameSourceLine(number, text, number == requested));
        return true;
    }
}
