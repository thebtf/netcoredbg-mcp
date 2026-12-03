using System.Collections;
using System.Net;
using System.Reflection;
using System.Runtime.ExceptionServices;
using System.Runtime.Loader;
using System.Security.Cryptography;
using System.Text.Json;
using System.Text.Json.Nodes;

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
var verified = type.GetMethod("InstallVerifiedAsync", members)!;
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
    using var handler = new Responses(download, size, body);
    using var client = new HttpClient(handler) { Timeout = TimeSpan.FromSeconds(20) };
    string? originalDigest = null, suppliedDigest = null;
    Task installing;
    if (scenario == "changed-manifest")
    {
        using var source = assembly.GetManifestResourceStream($"Samsung.netcoredbg.{tag}.json")
            ?? throw new InvalidDataException("Missing official metadata in the received server.");
        var modified = JsonNode.Parse(source)!.AsObject();
        var entry = modified["assets"]!.AsArray().Single(a => (string?)a?["name"] == asset)!;
        originalDigest = (string?)entry["digest"];
        suppliedDigest = "sha256:" + new string('0', 64);
        if (originalDigest != "sha256:" + digest || originalDigest == suppliedDigest) throw new InvalidDataException("Cannot establish original digest.");
        entry["digest"] = suppliedDigest;
        installing = (Task)verified.Invoke(null, [client, pin, JsonSerializer.SerializeToElement(modified), destination, stop.Token])!;
    }
    else installing = (Task)install.Invoke(null, [client, destination, key, stop.Token])!;
    var stageObserved = false;
    if (scenario == "cancel-after-write")
    {
        // The missing-stage observation is the primary result. Cancellation is still
        // issued and joined, but a cleanup failure is reported beside it instead of
        // replacing either one.
        Exception? observation = null;
        try
        {
            var first = await Task.WhenAny(body.ReadingAgain.Task, installing).WaitAsync(stop.Token);
            if (first == installing)
            {
                await installing;
                throw new InvalidDataException("Installer returned before cancellation.");
            }
            stageObserved = Directory.EnumerateDirectories(work, ".netcoredbg-stage-*").Any();
            if (!stageObserved) throw new InvalidDataException("Cancellation did not reach staged acquisition.");
        }
        catch (Exception error) { observation = error; }
        await ProbeCancellation.CancelAndJoinAsync(installing, stop, observation);
    }
    Exception failure;
    try { await installing; throw new InvalidOperationException("Installer accepted an invalid acquisition."); }
    catch (Exception error) when (error is IOException or InvalidDataException or OperationCanceledException) { failure = error; }
    bool expected = scenario switch
    {
        "changed-manifest" => failure is InvalidDataException && failure.Message.Contains("metadata differs", StringComparison.Ordinal) && handler.Metadata == 0 && handler.Downloads == 0,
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
        originalDigest,
        suppliedDigest,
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
object? localChannel = null;
if (!OperatingSystem.IsWindows())
{
    // This is a loopback-only connection inside the observer; no target or GUI is started.
    var channelType = assembly.GetType("NetCoreDbg.Mcp.Stateless.NativeScene.NativeSceneProbeChannel", true)!;
    var pipeName = channelType.GetProperty("PipeName", BindingFlags.Instance | BindingFlags.NonPublic)!;
    string first, second;
    string firstMode, secondMode;
    await using (var a = (IAsyncDisposable)Activator.CreateInstance(channelType, nonPublic: true)!)
    await using (var b = (IAsyncDisposable)Activator.CreateInstance(channelType, nonPublic: true)!)
    {
        var path = (string)pipeName.GetValue(a)!;
        var other = (string)pipeName.GetValue(b)!;
        first = Path.GetDirectoryName(path)!;
        second = Path.GetDirectoryName(other)!;
        firstMode = Convert.ToString((int)File.GetUnixFileMode(first), 8);
        secondMode = Convert.ToString((int)File.GetUnixFileMode(second), 8);
        if (!Path.IsPathFullyQualified(path) || !Path.IsPathFullyQualified(other) || first == second ||
            firstMode != "700" || secondMode != "700")
            throw new IOException("Expected two independent, private Unix channel directories.");
        using var client = new System.IO.Pipes.NamedPipeClientStream(".", path, System.IO.Pipes.PipeDirection.InOut, System.IO.Pipes.PipeOptions.Asynchronous);
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(5));
        await client.ConnectAsync(deadline.Token);
    }
    var remainingDirectories = new[] { first, second }.Count(Directory.Exists);
    if (remainingDirectories != 0) throw new IOException("A disposed channel retained its socket directory.");
    localChannel = new
    {
        connected = true,
        privateDirectories = 2,
        directoryModes = new[] { firstMode, secondMode },
        distinctDirectories = first != second,
        remainingDirectories
    };
}
var evidence = new
{
    localChannel,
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

internal static class ProbeCancellation
{
    internal static async Task CancelAndJoinAsync(Task installing, CancellationTokenSource stop, Exception? observation)
    {
        List<Exception>? additional = null;
        try { await stop.CancelAsync(); }
        catch (Exception error) { (additional ??= []).Add(error); }
        try { await installing; }
        catch (OperationCanceledException) when (stop.IsCancellationRequested) { }
        catch (Exception error)
        {
            // A second await rethrows the original object. Filtering it out of the catch
            // would let it escape here and discard an independent cancellation fault.
            if (!ReferenceEquals(error, observation)) (additional ??= []).Add(error);
        }
        if (additional is not null)
        {
            if (observation is not null) additional.Insert(0, observation);
            throw new AggregateException("Installer cancellation cleanup failed.", additional);
        }
        if (observation is not null) ExceptionDispatchInfo.Capture(observation).Throw();
    }
}

sealed class Responses(Uri download, long size, StagedContent body) : HttpMessageHandler
{
    internal int Metadata, Downloads;
    protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken token)
    {
        token.ThrowIfCancellationRequested();
        if (request.RequestUri?.Host == "api.github.com") Metadata++;
        if (request.RequestUri != download || ++Downloads != 1) throw new InvalidOperationException("Unexpected network request during cold setup.");
        var content = new StreamContent(body);
        content.Headers.ContentLength = size;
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
