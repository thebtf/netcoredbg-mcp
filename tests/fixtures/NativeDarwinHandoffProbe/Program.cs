using System.Collections;
using System.Diagnostics;
using System.Reflection;
using System.Runtime.Loader;
using System.Security.Cryptography;
using System.Text.Json;
using System.Text.Json.Nodes;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Hosting;
using ModelContextProtocol.Protocol;
using ModelContextProtocol.Server;

if (!OperatingSystem.IsMacOS() || args.Length != 5 || !int.TryParse(args[3], out var pid) || pid <= 0)
    throw new ArgumentException("Expected the installed Mac server DLL and hash, stock adapter, owned fixture PID and capture directory.");
var dll = Path.GetFullPath(args[0]);
var output = Path.GetFullPath(args[4]);
using (var stream = File.OpenRead(dll))
    if (Convert.ToHexStringLower(SHA256.HashData(stream)) != args[1])
        throw new InvalidDataException("The installed server DLL changed before loading.");

var resolver = new AssemblyDependencyResolver(dll);
AssemblyLoadContext.Default.Resolving += (_, name) => resolver.ResolveAssemblyToPath(name) is { } path
    ? AssemblyLoadContext.Default.LoadFromAssemblyPath(path) : null;
var assembly = AssemblyLoadContext.Default.LoadFromAssemblyPath(dll);
var programType = assembly.GetType("NetCoreDbg.Mcp.Stateless.Program", throwOnError: true)!;
var registryType = programType.GetNestedType("DebugSessionRegistry", BindingFlags.NonPublic)!;
const BindingFlags instance = BindingFlags.Instance | BindingFlags.NonPublic;
var constructor = registryType.GetConstructor(instance, binder: null,
    [typeof(string), typeof(Action), typeof(Action<object>), typeof(Action<object>), typeof(Action<object>)], modifiers: null)!;
using var sent = new MemoryStream();
using var received = new MemoryStream();
var gateCalls = 0;
var preparedSessions = 0;
var registry = (IAsyncDisposable)constructor.Invoke([args[2], null, null, (Action<object>)ObserveSession, null]);
try
{
    using var host = (IHost)programType.GetMethod("BuildHost", BindingFlags.Static | BindingFlags.NonPublic)!
        .Invoke(null, [registry, null])!;
    var server = host.Services.GetRequiredService<McpServer>();
    var parameters = new CallToolRequestParams
    {
        Name = "attach_debug",
        Arguments = new Dictionary<string, JsonElement> { ["process_id"] = JsonSerializer.SerializeToElement(pid) },
    };
    var request = new JsonRpcRequest
    {
        Id = new RequestId("darwin-handoff"), Method = "tools/call", Params = JsonSerializer.SerializeToNode(parameters)!.AsObject(),
    };
    var context = new RequestContext<CallToolRequestParams>(server, request, parameters);
    Publish("request.json", request);
    var reply = await (ValueTask<CallToolResult>)registryType.GetMethod("CallLegacyAsync", instance)!
        .Invoke(registry, [context, CancellationToken.None])!;
    Publish("reply.json", reply);

    // The observer can spend 20 s on adapter retirement, then 12 s on the decoy sample.
    using var limit = new CancellationTokenSource(TimeSpan.FromSeconds(40));
    await WaitForControlAsync("observed", limit.Token);
}
finally
{
    try { await registry.DisposeAsync(); }
    finally
    {
        SaveWire("final");
        Publish("sessions.json", new { preparedSessions });
    }
}

void ObserveSession(object session)
{
    Interlocked.Increment(ref preparedSessions);
    var type = session.GetType();
    FieldInfo Field(string name) => type.GetField(name, instance)!;
    var input = Field("_input");
    var stdout = Field("_output");
    input.SetValue(session, new RecordedStream((Stream)input.GetValue(session)!, sent));
    // The first read already in flight may have taken the first byte of the initialize header.
    stdout.SetValue(session, new RecordedStream((Stream)stdout.GetValue(session)!, received));
    var pending = Field("_pending");
    var adapter = (Process)Field("_process").GetValue(session)!;
    string ResourcePath(string field, string property)
    {
        var resource = Field(field).GetValue(session)!;
        return (string)resource.GetType().GetProperty(property, instance)!.GetValue(resource)!;
    }
    var stage = ResourcePath("_passiveAdapterStage", "RootPath");
    var lease = ResourcePath("_darwinAttachPipes", "TemporaryDirectory");
    Field("_preHeaderWriteGate").SetValue(session, (Func<CancellationToken, Task>)HoldConfigurationAsync);

    async Task HoldConfigurationAsync(CancellationToken deadline)
    {
        var values = ((IDictionary)pending.GetValue(session)!).Values;
        var configuration = values.Cast<object>().SingleOrDefault(value =>
            (string)value.GetType().GetProperty("Command")!.GetValue(value)! == "configurationDone");
        if (configuration is null) return;
        var configurationType = configuration.GetType();
        if (Interlocked.Increment(ref gateCalls) != 1 ||
            (bool)configurationType.GetProperty("WriteStarted")!.GetValue(configuration)!)
            throw new InvalidDataException("configurationDone did not reach the pre-admission gate exactly once.");
        var sequence = (int)configurationType.GetProperty("Sequence")!.GetValue(configuration)!;
        SaveWire("held");
        Publish("held.json", new { sequence, adapterPid = adapter.Id, stage, lease, server = assembly.Location, serverSha256 = args[1] });
        await WaitForControlAsync("release", deadline);
        Publish("resumed.json", new { sequence });
    }
}

async Task WaitForControlAsync(string marker, CancellationToken token)
{
    while (true)
    {
        token.ThrowIfCancellationRequested();
        if (File.Exists(Path.Combine(output, "abandon"))) throw new InvalidOperationException("The observer abandoned the witness.");
        if (File.Exists(Path.Combine(output, marker))) return;
        await Task.Delay(20, token);
    }
}

void SaveWire(string phase)
{
    Save(sent, "sent");
    Save(received, "received");

    void Save(MemoryStream stream, string direction)
    {
        lock (stream)
            File.WriteAllBytes(Path.Combine(output, $"{phase}-{direction}.dap"), stream.ToArray());
    }
}

void Publish(string name, object value)
{
    var path = Path.Combine(output, name);
    File.WriteAllBytes(path + ".tmp", JsonSerializer.SerializeToUtf8Bytes(value, value.GetType()));
    File.Move(path + ".tmp", path);
}

sealed class RecordedStream(Stream inner, MemoryStream wire) : Stream
{
    public override bool CanRead => inner.CanRead;
    public override bool CanWrite => inner.CanWrite;
    public override bool CanSeek => false;
    public override long Length => throw new NotSupportedException();
    public override long Position { get => throw new NotSupportedException(); set => throw new NotSupportedException(); }
    public override long Seek(long offset, SeekOrigin origin) => throw new NotSupportedException();
    public override void SetLength(long value) => throw new NotSupportedException();
    public override void Flush() => inner.Flush();
    public override Task FlushAsync(CancellationToken cancellationToken) => inner.FlushAsync(cancellationToken);

    public override int Read(byte[] buffer, int offset, int count)
    {
        var read = inner.Read(buffer, offset, count);
        Record(buffer.AsSpan(offset, read));
        return read;
    }

    public override async ValueTask<int> ReadAsync(Memory<byte> buffer, CancellationToken cancellationToken = default)
    {
        var read = await inner.ReadAsync(buffer, cancellationToken);
        Record(buffer.Span[..read]);
        return read;
    }

    public override void Write(byte[] buffer, int offset, int count)
    {
        Record(buffer.AsSpan(offset, count));
        inner.Write(buffer, offset, count);
    }

    public override ValueTask WriteAsync(ReadOnlyMemory<byte> buffer, CancellationToken cancellationToken = default)
    {
        Record(buffer.Span);
        return inner.WriteAsync(buffer, cancellationToken);
    }

    private void Record(ReadOnlySpan<byte> bytes)
    {
        lock (wire) wire.Write(bytes);
    }

    protected override void Dispose(bool disposing)
    {
        if (disposing) inner.Dispose();
        base.Dispose(disposing);
    }
}
