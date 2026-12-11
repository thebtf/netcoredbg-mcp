using System.Diagnostics;
using System.Text.Json;
using System.Text.Json.Nodes;
using FlaUIBridge.Commands;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal sealed class LegacySmokeReceiptHistory
{
    private readonly Dictionary<Receiver, long> _seen = new();

    internal readonly record struct Receiver(long Generation, string Session, int Pid, ulong Birth, string RuntimeId);

    internal static Receiver Bind(LegacySmokeMediaOrigin origin, int[] runtimeId) =>
        new(origin.Generation, origin.SessionId, origin.ProcessId, origin.ProcessBirth, string.Join(',', runtimeId));

    internal bool TryAdvance(Receiver receiver, long baseline, long observed)
    {
        if (observed <= baseline || _seen.TryGetValue(receiver, out long previous) && observed <= previous) return false;
        _seen[receiver] = observed;
        return true;
    }
}

internal sealed record LegacySmokeMediaReceipt(JsonObject Selector, int TimeoutMs, int PollMs)
{
    internal static string? Validate(JsonObject action) => action["receipt"] is null || Read(action) is not null
        ? null : "selected media receipt requires a bounded selector and polling interval";

    internal static LegacySmokeMediaReceipt? Read(JsonObject action)
    {
        if (action["receipt"] is not JsonObject receipt ||
            LegacySmokeUiAction.SelectorFrom(receipt["selector"]) is not { Count: > 0 } selector ||
            !Duration(receipt, "timeout_ms", 2000, allowZero: true, out int timeout) ||
            !Duration(receipt, "poll_interval_ms", 25, allowZero: true, out int poll)) return null;
        return new(selector, timeout, poll);
    }

    private static bool Duration(JsonObject input, string field, int fallback, bool allowZero, out int result)
    {
        result = fallback;
        return !input.TryGetPropertyValue(field, out var value) || value is JsonValue number && number.TryGetValue<int>(out result) &&
            result >= (allowZero ? 0 : 1);
    }

    internal async Task<LegacySmokeUiReply> ObserveAsync(LegacySmokeUiDispatch dispatch, LegacySmokeUiWork action,
        LegacySmokeMediaTransition media, CancellationToken token)
    {
        Selector["_smokeReceiptPin"] = true;
        var before = await dispatch(LegacySmokeUiCommand.TextRead, Selector, token).ConfigureAwait(false);
        var receiver = before.Data?["receiptRuntimeId"];
        string? initial = Text(before.Data);
        var baselineReceipt = Parse(initial);
        var binding = before.Delivery == LegacySmokeUiDelivery.Completed && NativeUiActionContract.ReadPreparedRuntimeId(receiver) is { Length: > 0 } observedRuntime
            ? media.BindReceipt(observedRuntime) : null;
        long? sequence = initial == "" ? -1 : Sequence(baselineReceipt);
        media.ObserveReceipt(baselineReceipt, false);
        await media.MarkBeforeDispatchAsync(token).ConfigureAwait(false);
        var delivery = await action(dispatch, token).ConfigureAwait(false);
        if (delivery.Delivery != LegacySmokeUiDelivery.Completed || binding is null || sequence is null)
        {
            if (delivery.Delivery == LegacySmokeUiDelivery.Completed)
                media.ObserveReceipt(null, false, new JsonObject { ["receipt"] = "no_baseline" });
            return delivery;
        }

        Selector["_smokeRuntimeId"] = receiver!.DeepClone();
        Selector.Remove("_smokeReceiptPin");
        var started = Stopwatch.GetTimestamp();
        var timeout = TimeSpan.FromMilliseconds(TimeoutMs);
        var poll = TimeSpan.FromMilliseconds(Math.Max(1, PollMs));
        JsonObject? receipt = null;
        var evidence = new JsonObject { ["receipt"] = "unreadable" };
        bool fresh = false;
        using var acquisition = CancellationTokenSource.CreateLinkedTokenSource(token);
        if (TimeoutMs > 0) acquisition.CancelAfter(timeout);
        try
        {
            do
            {
                var read = await dispatch(LegacySmokeUiCommand.TextRead, Selector, acquisition.Token).ConfigureAwait(false);
                if (read.Delivery != LegacySmokeUiDelivery.Completed) break;
                var text = Text(read.Data);
                receipt = Parse(text);
                var current = Sequence(receipt);
                fresh = current is long next && media.AdvanceReceipt(binding.Value, sequence.Value, next);
                evidence["receipt"] = fresh ? "parsed" : current is not null ? "stale_sequence"
                    : receipt is not null ? "missing_identity" : string.IsNullOrWhiteSpace(text) ? "unreadable" : "not_json";
                if (current is long observed) evidence["sequence"] = observed;
                if (fresh)
                {
                    evidence["observable"] = true;
                    evidence["baseline_sequence"] = sequence >= 0 ? sequence : null;
                    break;
                }
                media.ObserveReceipt(receipt, false);
                var remaining = timeout - Stopwatch.GetElapsedTime(started);
                if (remaining <= TimeSpan.Zero) break;
                await Task.Delay(poll < remaining ? poll : remaining, acquisition.Token).ConfigureAwait(false);
            }
            while (!acquisition.IsCancellationRequested);
        }
        catch (OperationCanceledException) when (!token.IsCancellationRequested && acquisition.IsCancellationRequested) { }
        if (!fresh && TimeoutMs > 0 && acquisition.IsCancellationRequested) evidence["timed_out"] = true;
        media.ObserveReceipt(receipt, fresh, evidence);
        return delivery;
    }

    private static string? Text(JsonObject? value) => LegacySmokeMediaCorrelation.Text(value?["text"] ?? value?["value"]);

    private static JsonObject? Parse(string? text)
    {
        if (string.IsNullOrWhiteSpace(text)) return null;
        try { return JsonNode.Parse(text) as JsonObject; }
        catch (JsonException) { return null; }
    }

    private static long? Sequence(JsonObject? receipt) => LegacySmokeMediaCorrelation.Text(receipt?["schema"]) == LegacySmokeMediaCorrelation.Schema &&
        receipt?["sequence"] is JsonValue scalar && scalar.TryGetValue<long>(out long sequence) && sequence >= 1 && !string.IsNullOrWhiteSpace(LegacySmokeMediaCorrelation.Text(receipt["media_engine_id"])) &&
        !string.IsNullOrWhiteSpace(LegacySmokeMediaCorrelation.Text(receipt["media_instance_id"])) ? sequence : null;
}
