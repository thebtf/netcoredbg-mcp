using System.Buffers;
using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Text;
using Microsoft.Win32.SafeHandles;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal sealed class LegacyFixtureBaselineSpool : IDisposable
{
    private const int ChunkBytes = 32 * 1024;

    private LegacyFixtureBaselineSpool(FileStream content)
    {
        Content = content;
    }

    internal FileStream Content { get; }
    internal long CharacterCount { get; private set; }
    internal long ByteCount { get; private set; }
    private bool _previousCarriageReturn;

    internal static async Task<LegacyFixtureBaselineSpool> StageAsync(FileStream source, CancellationToken cancellationToken)
    {
        cancellationToken.ThrowIfCancellationRequested();
        var staged = new LegacyFixtureBaselineSpool(OperatingSystem.IsWindows() ? NativeShimStage.CreateFixtureSpool() : CreateUnixSpool());
        try
        {
            await staged.ReadAsync(source, cancellationToken).ConfigureAwait(false);
            await staged.Content.FlushAsync(cancellationToken).ConfigureAwait(false);
            staged.Content.Position = 0;
            return staged;
        }
        catch
        {
            staged.Dispose();
            throw;
        }
    }

    private async Task ReadAsync(FileStream source, CancellationToken cancellationToken)
    {
        long remaining = source.Length;
        if (remaining > 0)
        {
            int chunk = (int)Math.Min(remaining, ChunkBytes);
            var input = new byte[chunk + 3];
            bool windowsNewlines = OperatingSystem.IsWindows();
            var output = new byte[windowsNewlines ? input.Length * 2 : input.Length];
            int pending = 0;
            while (remaining > 0)
            {
                int count = (int)Math.Min(chunk, remaining);
                await source.ReadExactlyAsync(input.AsMemory(pending, count), cancellationToken).ConfigureAwait(false);
                remaining -= count;
                int available = pending + count;
                var (consumed, written) = Normalize(input.AsSpan(0, available), output, windowsNewlines);
                pending = available - consumed;
                if (pending != 0 && consumed != 0) input.AsSpan(consumed, pending).CopyTo(input);
                if (written != 0) await Content.WriteAsync(output.AsMemory(0, written), cancellationToken).ConfigureAwait(false);
            }
            if (pending != 0) throw InvalidUtf8();
        }
        cancellationToken.ThrowIfCancellationRequested();
        if (source.ReadByte() != -1) throw new IOException("Fixture baseline changed while being read.");
    }

    private (int Consumed, int Written) Normalize(ReadOnlySpan<byte> input, Span<byte> output, bool windowsNewlines)
    {
        int offset = 0, written = 0, logicalBytes = 0, scalars = 0;
        while (offset < input.Length)
        {
            byte first = input[offset];
            int width = 1;
            if (first >= 0x80)
            {
                var status = Rune.DecodeFromUtf8(input[offset..], out _, out width);
                if (status == OperationStatus.NeedMoreData) break;
                if (status != OperationStatus.Done) throw InvalidUtf8();
            }
            var current = input.Slice(offset, width);
            offset += width;
            bool skip = first == '\n' && _previousCarriageReturn;
            _previousCarriageReturn = first == '\r';
            if (skip) continue;
            scalars++;
            logicalBytes += width;
            if (first is (byte)'\r' or (byte)'\n')
            {
                if (windowsNewlines) output[written++] = (byte)'\r';
                output[written++] = (byte)'\n';
            }
            else
            {
                current.CopyTo(output[written..]);
                written += width;
            }
        }
        CharacterCount = checked(CharacterCount + scalars);
        ByteCount = checked(ByteCount + logicalBytes);
        return (offset, written);
    }

    private static IOException InvalidUtf8() => new("invalid UTF-8 bytes");

    private static FileStream CreateUnixSpool()
    {
        var temporary = TempFile();
        if (temporary == IntPtr.Zero) throw NativeError("Could not create the private fixture spool.");
        try
        {
            int fd = FileNumber(temporary);
            if (fd < 0) throw NativeError("Could not read the fixture spool descriptor.");
            const int duplicateCloseOnExec = 1030;
            int copied = FileControl(fd, duplicateCloseOnExec, 0);
            if (copied < 0) throw NativeError("Could not retain the fixture spool descriptor.");
            var handle = new SafeFileHandle((IntPtr)copied, ownsHandle: true);
            try { return new FileStream(handle, FileAccess.ReadWrite, 8192, isAsync: false); }
            catch { handle.Dispose(); throw; }
        }
        finally { CloseTemporary(temporary); }
    }

    private static IOException NativeError(string message) => new(message, new Win32Exception(Marshal.GetLastPInvokeError()));

    [DllImport("libc", EntryPoint = "tmpfile", SetLastError = true)]
    private static extern IntPtr TempFile();

    [DllImport("libc", EntryPoint = "fileno", SetLastError = true)]
    private static extern int FileNumber(IntPtr file);

    [DllImport("libc", EntryPoint = "fcntl", SetLastError = true)]
    private static extern int FileControl(int descriptor, int command, int argument);

    [DllImport("libc", EntryPoint = "fclose")]
    private static extern int CloseTemporary(IntPtr file);

    public void Dispose() => Content.Dispose();
}
