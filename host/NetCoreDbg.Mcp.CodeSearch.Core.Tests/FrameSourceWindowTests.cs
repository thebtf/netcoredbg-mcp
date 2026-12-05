using System.Text;
using Xunit;

namespace NetCoreDbg.Mcp.CodeSearch.Core.Tests;

public sealed class FrameSourceWindowTests
{
    [Theory]
    [InlineData(1, 1, 6)]
    [InlineData(9, 4, 14)]
    [InlineData(18, 13, 18)]
    public void Read_ClipsWindowAroundCurrentLine(int current, int first, int last)
    {
        using var source = Utf8(string.Join("\n", Enumerable.Range(1, 18).Select(static n => $"  line {n} ")));
        var expected = Enumerable.Range(first, last - first + 1)
            .Select(n => new FrameSourceLine(n, $"  line {n} ", n == current));
        Assert.Equal(expected, FrameSourceWindow.Read(source, current, default));
    }

    [Fact]
    public void Read_PreservesReleasedUtf8AndUniversalNewlineBehavior()
    {
        using var source = new MemoryStream([0xef, 0xbb, 0xbf, (byte)'A', 13, 10, 0xff, 13, (byte)'B',
            0xe2, 0x80, 0xa8, (byte)'C', 10, 10]);
        Assert.Equal(new[]
        {
            new FrameSourceLine(1, "\uFEFFA", false),
            new FrameSourceLine(2, "\uFFFD", false),
            new FrameSourceLine(3, "B\u2028C", true),
            new FrameSourceLine(4, "", false),
        }, FrameSourceWindow.Read(source, 3, default));
    }

    [Theory]
    [InlineData("", 1)]
    [InlineData("line\n", 2)]
    [InlineData("line", 0)]
    public void Read_MissingLineHasNoExcerpt(string text, int line)
    {
        using var source = Utf8(text);
        Assert.Null(FrameSourceWindow.Read(source, line, default));
    }

    [Fact]
    public void Read_RejectsAnOversizeSourceBeforeReading()
    {
        using var source = new MemoryStream(new byte[1024 * 1024 + 1]);
        Assert.Null(FrameSourceWindow.Read(source, 1, default));
        Assert.Equal(0, source.Position);
    }

    [Theory]
    [InlineData(512, true)]
    [InlineData(513, false)]
    public void Read_BoundsUnicodeScalarsNotUtf16Units(int length, bool admitted)
    {
        var text = string.Concat(Enumerable.Repeat("𐐷", length));
        using var source = Utf8($"line\n{text}");
        var window = FrameSourceWindow.Read(source, 1, default);
        if (admitted)
            Assert.Equal(text, Assert.IsAssignableFrom<IReadOnlyList<FrameSourceLine>>(window)[1].Text);
        else
            Assert.Null(window);
    }

    [Fact]
    public void Read_DoesNotMaterializeAnOverlongPrefixOrReadBeyondTheWindow()
    {
        using var source = Utf8(new string('p', 8192) + "\r\n" + new string('\n', 16) + new string('s', 65536));
        var window = Assert.IsAssignableFrom<IReadOnlyList<FrameSourceLine>>(FrameSourceWindow.Read(source, 8, default));
        Assert.Equal(new FrameSourceLine(8, "", true), Assert.Single(window, static entry => entry.Current));
        Assert.True(source.Position < source.Length);
    }

    [Fact]
    public void Read_HonorsCancellationWhileScanning()
    {
        using var cancellation = new CancellationTokenSource();
        using var source = new CancellingStream(cancellation);
        Assert.Throws<OperationCanceledException>(() => FrameSourceWindow.Read(source, 1, cancellation.Token));
    }

    private static MemoryStream Utf8(string source) => new(Encoding.UTF8.GetBytes(source));

    private sealed class CancellingStream(CancellationTokenSource cancellation) : MemoryStream([65, 10])
    {
        public override int Read(Span<byte> buffer)
        {
            var read = base.Read(buffer);
            cancellation.Cancel();
            return read;
        }
    }
}
