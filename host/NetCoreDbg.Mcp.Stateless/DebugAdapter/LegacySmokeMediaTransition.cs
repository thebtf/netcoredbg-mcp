using System.Text.Json.Nodes;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal sealed class LegacySmokeMediaTransition(LegacySmokeMediaPolicy policy, LegacySmokeMediaRedactor redactor)
{
    private readonly List<(JsonObject Row, LegacySmokeMediaSample Sample, int? Thread, int? Frame)> _observations = [];
    private readonly Dictionary<JsonObject, (string Point, long Sequence, long Hits)> _traceBoundaries = new(ReferenceEqualityComparer.Instance);
    private readonly Dictionary<JsonObject, LegacySmokeAppDiagnostics.MediaBoundary?> _diagnosticBoundaries = new(ReferenceEqualityComparer.Instance);
    private (JsonObject Probe, string? Engine, string? Instance, string? Composite, int? Thread, int? Frame, bool Admitted)? _dap;
    private (JsonObject Probe, JsonObject? Raw, bool Admitted)? _diagnostic;
    private (JsonObject Probe, string Point, long Sequence, long Hits, string? Value, int? Thread, bool Fresh)? _trace;
    private (JsonObject? Raw, bool Admitted, JsonObject? Evidence)? _receipt;

    internal LegacySmokeMediaOrigin? Origin { get; set; }
    internal bool AfterPhase { get; set; }

    internal static string? Label(JsonObject declaration) => LegacySmokeMediaCorrelation.Text(declaration["correlation_source"]);
    internal static string? Separator(JsonObject declaration) => declaration["identity"] is JsonObject identity
        ? LegacySmokeMediaCorrelation.Text(identity["separator"]) : null;

    internal void RememberDiagnostic(JsonObject probe, LegacySmokeAppDiagnostics.MediaBoundary? boundary) =>
        _diagnosticBoundaries.Add(probe, boundary);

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

    internal void ObserveReceipt(JsonObject? raw, bool admitted, JsonObject? evidence = null)
    {
        redactor.ObserveRawIdentity(raw);
        _receipt = (raw, admitted, evidence);
    }

    internal long ObserveTrace(JsonObject probe, bool after, string point, long sequence, long hits, string? value, int? thread, bool fresh)
    {
        if (!after)
        {
            if (fresh) _traceBoundaries[probe] = (point, sequence, hits);
            return 0;
        }

        _trace = (probe, point, sequence, hits, value, thread, fresh);
        return _traceBoundaries.TryGetValue(probe, out var prior) && prior.Point == point && hits >= prior.Hits
            ? hits - prior.Hits : hits;
    }

    internal void AddAction(JsonObject declaration, JsonObject row, LegacySmokeMediaOrigin? sourceOrigin)
    {
        if (Label(declaration) is { } label)
        {
            var sample = LegacySmokeMediaCorrelation.ObserveRaw(label, sourceOrigin, _receipt?.Raw,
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
                bool currentHit = _traceBoundaries.TryGetValue(probe, out var opening) && trace.Fresh && trace.Point == opening.Point &&
                    trace.Sequence > opening.Sequence && trace.Hits - opening.Hits == 1;
                var sample = LegacySmokeMediaCorrelation.ObserveDapComposite(label, sourceOrigin, trace.Value, Separator(probe) ?? "|",
                    usable && currentHit && trace.Thread is > 0, redactor);
                _observations.Add((row, sample, trace.Thread, null));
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
            row["correlation_source"] = redactor.RedactLabel(sample.Source);
            row["correlation"] = LegacySmokeMediaCorrelation.Project(sample, redactor, thread, frame);
        }
        return LegacySmokeMediaCorrelation.Compare(policy, complete ? Origin : null, _observations.Select(row => row.Sample), redactor)!;
    }

    private static bool IsPass(JsonObject row) => LegacySmokeMediaCorrelation.Text(row["status"]) == "PASS";
}
