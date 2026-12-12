using System.Text.Json.Nodes;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal sealed class LegacySmokeMediaTransition(LegacySmokeMediaPolicy policy, LegacySmokeMediaRedactor redactor,
    LegacySmokeReceiptHistory receiptHistory, Func<LegacySmokeMediaTransition, CancellationToken, Task>? markTraceBeforeDispatch = null)
{
    private readonly List<(JsonObject Row, LegacySmokeMediaSample Sample, int? Thread, int? Frame)> _observations = [];
    private readonly Dictionary<JsonObject, LegacySmokeAppDiagnostics.MediaBoundary?> _diagnosticBoundaries = new(ReferenceEqualityComparer.Instance);
    private (JsonObject Probe, string? Engine, string? Instance, string? Composite, int? Thread, int? Frame, bool Admitted)? _dap;
    private (JsonObject Probe, JsonObject? Raw, bool Admitted)? _diagnostic;
    internal readonly record struct TraceResult(string Value, int Thread);
    private (JsonObject Probe, TraceResult Result)? _trace;
    private (JsonObject? Raw, bool Admitted, JsonObject? Evidence)? _receipt;

    internal LegacySmokeMediaOrigin? Origin { get; set; }
    internal bool AfterPhase { get; set; }

    internal static string? Label(JsonObject declaration) => LegacySmokeMediaCorrelation.Text(declaration["correlation_source"]) ??
        (LegacySmokeMediaCorrelation.Text(declaration["kind"]) == "app_diagnostics"
            ? LegacySmokeMediaCorrelation.Text(declaration["name"]) is { Length: > 0 } name ? name : "app_diagnostics"
            : null);
    internal static string? Separator(JsonObject declaration) => declaration["identity"] is JsonObject identity
        ? LegacySmokeMediaCorrelation.Text(identity["separator"]) : null;

    internal void RememberDiagnostic(JsonObject probe, LegacySmokeAppDiagnostics.MediaBoundary? boundary) =>
        _diagnosticBoundaries.Add(probe, boundary is null ? null : boundary with { PublisherPid = Origin?.ProcessId });

    internal LegacySmokeAppDiagnostics.MediaBoundary? DiagnosticBoundary(JsonObject probe) =>
        _diagnosticBoundaries.GetValueOrDefault(probe);

    internal void ObserveDiagnostic(JsonObject probe, JsonObject? raw, bool admitted)
    {
        redactor.ObserveRawIdentity(raw);
        _diagnostic = (probe, raw, admitted);
    }

    internal void ObserveDap(JsonObject probe, string? engine, string? instance, string? composite,
        int? thread, int? frame, bool admitted)
    {
        if (composite is not null)
            _ = LegacySmokeMediaCorrelation.ObserveDapComposite("", null, composite, Separator(probe) ?? "|", false, redactor);
        else
            _ = LegacySmokeMediaCorrelation.ObserveDapValues("", null, engine, instance, false, redactor);
        _dap = (probe, engine, instance, composite, thread, frame, admitted);
    }

    internal LegacySmokeReceiptHistory.Receiver? BindReceipt(int[] runtimeId) => Origin is { } origin
        ? LegacySmokeReceiptHistory.Bind(origin, runtimeId) : null;

    internal bool AdvanceReceipt(LegacySmokeReceiptHistory.Receiver receiver, long baseline, long current) =>
        receiptHistory.TryAdvance(receiver, baseline, current);

    internal void ObserveReceipt(JsonObject? raw, bool admitted, JsonObject? evidence = null)
    {
        redactor.ObserveRawIdentity(raw);
        _receipt = (raw, admitted, evidence);
    }

    internal Action<CancellationToken>? CapturePublications { get; set; }

    internal async Task MarkBeforeDispatchAsync(CancellationToken token)
    {
        if (markTraceBeforeDispatch is not null)
            await markTraceBeforeDispatch(this, token).ConfigureAwait(false);
        CapturePublications?.Invoke(token);
    }

    internal void ObserveTrace(JsonObject probe, TraceResult result) => _trace = (probe, result);

    internal void AddAction(JsonObject declaration, JsonObject row, LegacySmokeMediaOrigin? sourceOrigin)
    {
        string? label = Label(declaration);
        if (label is not null || _receipt is not null)
        {
            var sample = LegacySmokeMediaCorrelation.ObserveRaw(label ?? "", sourceOrigin, _receipt?.Raw,
                _receipt?.Admitted == true && sourceOrigin is not null && IsPass(row), redactor);
            _observations.Add((row, sample, null, null));
        }
        if (_receipt?.Evidence is { } evidence) row["receipt"] = evidence;
        _receipt = null;
    }

    internal void AddProbe(JsonObject probe, JsonObject row, LegacySmokeMediaOrigin? sourceOrigin, bool after)
    {
        string? label = Label(probe);
        if (label is not null && after)
        {
            bool usable = sourceOrigin is not null && IsPass(row);
            if (_dap is { } dap && ReferenceEquals(dap.Probe, probe))
            {
                var sample = dap.Composite is not null
                    ? LegacySmokeMediaCorrelation.ObserveDapComposite(label, sourceOrigin, dap.Composite, Separator(probe) ?? "|",
                        usable && dap.Admitted && dap.Thread is > 0 && dap.Frame is >= 0, redactor)
                    : LegacySmokeMediaCorrelation.ObserveDapValues(label, sourceOrigin, dap.Engine, dap.Instance,
                        usable && dap.Admitted && dap.Thread is > 0 && dap.Frame is >= 0, redactor);
                _observations.Add((row, sample, dap.Thread, dap.Frame));
            }
            else if (_trace is { } trace && ReferenceEquals(trace.Probe, probe))
            {
                var sample = LegacySmokeMediaCorrelation.ObserveDapComposite(label, sourceOrigin, trace.Result.Value, Separator(probe) ?? "|",
                    usable && trace.Result.Thread > 0, redactor);
                _observations.Add((row, sample, trace.Result.Thread, null));
            }
            else if (_diagnostic is { } diagnostic && ReferenceEquals(diagnostic.Probe, probe))
            {
                var sample = LegacySmokeMediaCorrelation.ObserveRaw(label, sourceOrigin, diagnostic.Raw,
                    usable && diagnostic.Admitted, redactor);
                _observations.Add((row, sample, null, null));
            }
            else
            {
                var sample = LegacySmokeMediaCorrelation.Observe(label, sourceOrigin, null, null, false, redactor);
                _observations.Add((row, sample, null, null));
            }
        }
        _dap = null;
        _trace = null;
        _diagnostic = null;
    }

    internal JsonObject Compare(bool complete)
    {
        foreach (var (row, sample, thread, frame) in _observations)
        {
            if (sample.Source.Length != 0) row["correlation_source"] = redactor.RedactLabel(sample.Source);
            row["correlation"] = LegacySmokeMediaCorrelation.Project(sample, redactor, thread, frame);
        }
        return LegacySmokeMediaCorrelation.Compare(policy, complete ? Origin : null, _observations.Select(row => row.Sample), redactor)!;
    }

    private static bool IsPass(JsonObject row) => LegacySmokeMediaCorrelation.Text(row["status"]) == "PASS";
}
