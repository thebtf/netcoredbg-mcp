namespace CleanWindowsMcpProbe;

internal sealed class RecordedPipe(Stream pipe, Stream capture) : Stream
{
    private readonly TaskCompletionSource _eof = new(TaskCreationOptions.RunContinuationsAsynchronously);

    internal Task Eof => _eof.Task;
    public override bool CanRead => pipe.CanRead;
    public override bool CanSeek => false;
    public override bool CanWrite => pipe.CanWrite;
    public override long Length => throw new NotSupportedException();
    public override long Position { get => throw new NotSupportedException(); set => throw new NotSupportedException(); }
    public override long Seek(long offset, SeekOrigin origin) => throw new NotSupportedException();
    public override void SetLength(long value) => throw new NotSupportedException();

    public override void Flush() => pipe.Flush();
    public override Task FlushAsync(CancellationToken cancellationToken) => pipe.FlushAsync(cancellationToken);

    public override int Read(byte[] buffer, int offset, int count) => Read(buffer.AsSpan(offset, count));

    public override int Read(Span<byte> buffer)
    {
        int count = pipe.Read(buffer);
        capture.Write(buffer[..count]);
        if (count == 0 && !buffer.IsEmpty) _eof.TrySetResult();
        return count;
    }

    public override Task<int> ReadAsync(byte[] buffer, int offset, int count, CancellationToken cancellationToken) =>
        ReadAsync(buffer.AsMemory(offset, count), cancellationToken).AsTask();

    public override async ValueTask<int> ReadAsync(Memory<byte> buffer, CancellationToken cancellationToken = default)
    {
        int count = await pipe.ReadAsync(buffer, cancellationToken);
        await capture.WriteAsync(buffer[..count], CancellationToken.None);
        if (count == 0 && !buffer.IsEmpty) _eof.TrySetResult();
        return count;
    }

    public override void Write(byte[] buffer, int offset, int count) => Write(buffer.AsSpan(offset, count));

    public override void Write(ReadOnlySpan<byte> buffer)
    {
        pipe.Write(buffer);
        capture.Write(buffer);
    }

    public override Task WriteAsync(byte[] buffer, int offset, int count, CancellationToken cancellationToken) =>
        WriteAsync(buffer.AsMemory(offset, count), cancellationToken).AsTask();

    public override async ValueTask WriteAsync(ReadOnlyMemory<byte> buffer, CancellationToken cancellationToken = default)
    {
        await pipe.WriteAsync(buffer, cancellationToken);
        await capture.WriteAsync(buffer, CancellationToken.None);
    }
}
