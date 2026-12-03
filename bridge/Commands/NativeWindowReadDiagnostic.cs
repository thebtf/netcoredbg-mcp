using System.Globalization;

namespace FlaUIBridge.Commands;

internal enum WindowReadStage
{
    Envelope, Process, Enumerate, NativeOwner, ElementFromHandle, RootPid, RootHwnd, RootRuntime,
    SelectedScope, Observe, TreeArguments, TreeNodeOwner, TreeChildOwner, TreeNodeLimit,
    TreeProperties, TreeChildren, Recheck, TreeProvenance, HostEnvelope, PipeEnvelope,
}

internal sealed class NativeWindowReadException(WindowReadStage stage, Exception? inner = null)
    : Exception(stage.ToString(), inner)
{
    internal WindowReadStage Stage { get; } = stage;
}

internal static class NativeWindowReadDiagnostic
{
    private const string Prefix = "UI_DISCOVERY_UNREADABLE:";

    internal static string Code(WindowReadStage stage, Exception? error = null)
    {
        for (var e = error; e is not null; e = e.InnerException)
            if (e is NativeWindowReadException tagged) { stage = tagged.Stage; break; }
        return string.Create(CultureInfo.InvariantCulture, $"{Prefix}{(int)stage}:{error?.GetBaseException().HResult ?? 0:X8}");
    }

    internal static void TraceRefusal(string? code)
    {
        if (Environment.GetEnvironmentVariable("NETCOREDBG_MCP_WINDOW_TRACE") != "1" || code is null ||
            !code.StartsWith(Prefix, StringComparison.Ordinal)) return;
        var suffix = code.AsSpan(Prefix.Length);
        var separator = suffix.IndexOf(':');
        if (separator is < 1 or > 2 || suffix.Length != separator + 9 ||
            !int.TryParse(suffix[..separator], NumberStyles.None, CultureInfo.InvariantCulture, out var id) ||
            !Enum.IsDefined((WindowReadStage)id) || !uint.TryParse(suffix[(separator + 1)..], NumberStyles.AllowHexSpecifier,
                CultureInfo.InvariantCulture, out var hr)) return;
        Console.Error.WriteLine($"NATIVE_UI_READ stage={(WindowReadStage)id} hresult={hr:X8}");
    }
}
