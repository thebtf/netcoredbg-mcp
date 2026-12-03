using System.Collections;
using System.Net;
using System.Reflection;
using System.Runtime.Loader;
using System.Security.Cryptography;
using System.Text.Json;

// Component-level observations on the received server DLL. Only the HTTP responses
// are supplied by the observer. No debugger, server, shell or external endpoint is run.
if (args.Length != 4) throw new ArgumentException("Expected installed server DLL, platform, fresh scratch path and output path.");
var dll = Path.GetFullPath(args[0]);
var key = args[1] switch
{
    "windows-x64" => "win64",
    "linux-x64" => "linux-amd64",
    "linux-arm64" => "linux-arm64",
    "macos-x64" => "osx-amd64",
    "macos-arm64" => "osx-arm64",
    _ => throw new ArgumentException("Unsupported platform")
};
var root = Path.GetFullPath(args[2]);
var output = Path.GetFullPath(args[3]);
if (Directory.Exists(root) || File.Exists(root) || File.Exists(output)) throw new IOException("Observer destination already exists.");
var resolver = new AssemblyDependencyResolver(dll);
AssemblyLoadContext.Default.Resolving += (_, name) => resolver.ResolveAssemblyToPath(name) is { } path
    ? AssemblyLoadContext.Default.LoadFromAssemblyPath(path) : null;
var assembly = AssemblyLoadContext.Default.LoadFromAssemblyPath(dll);
var type = assembly.GetType("NetCoreDbg.Mcp.Stateless.NativeDebuggerInstaller", true)!;
const BindingFlags members = BindingFlags.Static | BindingFlags.NonPublic;
var install = type.GetMethod("InstallAsync", members)!;
var pins = (IDictionary)type.GetField("Pinned", members)!.GetValue(null)!;
var pin = pins[key] ?? throw new InvalidDataException("No installed pin for this platform.");
T Property<T>(string name) => (T)pin.GetType().GetProperty(name)!.GetValue(pin)!;
var tag = Property<string>("Tag");
var asset = Property<string>("AssetName");
var size = Property<long>("Size");
var digest = Property<string>("Sha256");
var metadata = new Uri($"https://api.github.com/repos/Samsung/netcoredbg/releases/tags/{tag}");
var download = new Uri($"https://github.com/Samsung/netcoredbg/releases/download/{tag}/{asset}");
if (size is < 1 or > 32 * 1024 * 1024) throw new InvalidDataException("Unexpected pinned archive size.");
Directory.CreateDirectory(root);
var sentinel = Path.Combine(root, "unrelated-client.json");
await File.WriteAllTextAsync(sentinel, "{\"other-server\":true}\n");
string Hash(string file) { using var stream = File.OpenRead(file); return Convert.ToHexStringLower(SHA256.HashData(stream)); }
var before = Hash(sentinel);
var rows = new List<object>();
foreach (var scenario in new[] { "changed-manifest", "wrong-content", "cancel-after-write", "occupied-target" })
{
    var work = Directory.CreateDirectory(Path.Combine(root, scenario)).FullName;
    var destination = Path.Combine(work, "netcoredbg");
    string? occupied = null;
    if (scenario == "occupied-target")
    {
        Directory.CreateDirectory(destination);
        occupied = Path.Combine(destination, "keep.txt");
        await File.WriteAllTextAsync(occupied, "existing installation sentinel\n");
    }
    var occupiedBefore = occupied is null ? null : Hash(occupied);
    using var stop = new CancellationTokenSource(TimeSpan.FromSeconds(15));
    var body = new StagedContent(size, scenario == "cancel-after-write");
    using var handler = new Responses(metadata, download, asset, size, scenario == "changed-manifest" ? new string('0', 64) : digest, body);
    using var client = new HttpClient(handler) { Timeout = TimeSpan.FromSeconds(20) };
    var installing = (Task)install.Invoke(null, [client, metadata, destination, key, stop.Token])!;
    var stageObserved = false;
    if (scenario == "cancel-after-write")
    {
        var first = await Task.WhenAny(body.ReadingAgain.Task, installing).WaitAsync(stop.Token);
        if (first == installing) { await installing; throw new InvalidDataException("Installer returned before cancellation."); }
        stageObserved = Directory.EnumerateDirectories(work, ".netcoredbg-stage-*").Any();
        if (!stageObserved) throw new InvalidDataException("Cancellation did not reach staged acquisition.");
        await stop.CancelAsync();
    }
    Exception failure;
    try { await installing; throw new InvalidOperationException("Installer accepted an invalid acquisition."); }
    catch (Exception error) when (error is IOException or InvalidDataException or OperationCanceledException) { failure = error; }
    bool expected = scenario switch
    {
        "changed-manifest" => failure is InvalidDataException && failure.Message.Contains("metadata differs", StringComparison.Ordinal) && handler.Metadata == 1 && handler.Downloads == 0,
        "wrong-content" => failure is InvalidDataException && failure.Message.Contains("digest mismatch", StringComparison.Ordinal) && handler.Downloads == 1 && body.Bytes == size,
        "cancel-after-write" => failure is OperationCanceledException && handler.Downloads == 1 && body.Bytes > 0 && body.Bytes < size,
        _ => failure is IOException && failure.Message.Contains("already exists", StringComparison.Ordinal) && handler.Metadata == 0 && handler.Downloads == 0,
    };
    if (!expected) throw new InvalidDataException($"{scenario}: unexpected failure: {failure.GetType().Name}: {failure.Message}");
    var remaining = Directory.GetFileSystemEntries(work).Select(Path.GetFileName).Order().ToArray();
    if (Hash(sentinel) != before || (occupied is null ? remaining.Length != 0 :
        !remaining.SequenceEqual(["netcoredbg"]) || Directory.GetFileSystemEntries(destination).Length != 1 || Hash(occupied) != occupiedBefore))
        throw new IOException($"{scenario}: installation, staging or client file was changed unexpectedly.");
    rows.Add(new
    {
        scenario,
        failure = failure.GetType().Name,
        failure.Message,
        metadataRequests = handler.Metadata,
        archiveRequests = handler.Downloads,
        bytesRead = body.Bytes,
        stageObserved,
        remaining,
        occupiedBefore,
        occupiedAfter = occupied is null ? null : Hash(occupied),
        clientBefore = before,
        clientAfter = Hash(sentinel)
    });
}
var evidence = new
{
    stage = "installed-server-installer-with-in-memory-http",
    platform = args[1],
    serverAssembly = dll,
    serverAssemblySha256 = Hash(dll),
    tag,
    asset,
    pinnedSize = size,
    pinnedSha256 = digest,
    observations = rows
};
await using var artifact = new FileStream(output, FileMode.CreateNew);
await JsonSerializer.SerializeAsync(artifact, evidence);

sealed class Responses(Uri metadata, Uri download, string name, long size, string digest, StagedContent body) : HttpMessageHandler
{
    internal int Metadata, Downloads;
    protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken token)
    {
        token.ThrowIfCancellationRequested();
        HttpContent content;
        if (request.RequestUri == metadata && ++Metadata == 1)
        {
            content = new StringContent(JsonSerializer.Serialize(new
            {
                assets = new[] { new { name, size,
                digest = "sha256:" + digest, browser_download_url = download.AbsoluteUri } }
            }));
        }
        else if (request.RequestUri == download && ++Downloads == 1)
        {
            content = new StreamContent(body);
            content.Headers.ContentLength = size;
        }
        else throw new InvalidOperationException("Unexpected request in isolated installer observer.");
        return Task.FromResult(new HttpResponseMessage(HttpStatusCode.OK) { Content = content });
    }
}

sealed class StagedContent(long length, bool wait) : Stream
{
    internal long Bytes { get; private set; }
    internal TaskCompletionSource ReadingAgain { get; } = new(TaskCreationOptions.RunContinuationsAsynchronously);
    public override async ValueTask<int> ReadAsync(Memory<byte> buffer, CancellationToken token = default)
    {
        if (wait && Bytes > 0) { ReadingAgain.TrySetResult(); await Task.Delay(Timeout.Infinite, token); }
        int count = (int)Math.Min(buffer.Length, length - Bytes);
        buffer.Span[..count].Clear();
        Bytes += count;
        return count;
    }
    public override bool CanRead => true;
    public override bool CanSeek => false;
    public override bool CanWrite => false;
    public override long Length => length;
    public override long Position { get => Bytes; set => throw new NotSupportedException(); }
    public override long Seek(long offset, SeekOrigin origin) => throw new NotSupportedException();
    public override void SetLength(long value) => throw new NotSupportedException();
    public override void Write(byte[] buffer, int offset, int count) => throw new NotSupportedException();
    public override int Read(byte[] buffer, int offset, int count) => throw new NotSupportedException();
    public override void Flush() => throw new NotSupportedException();
}
