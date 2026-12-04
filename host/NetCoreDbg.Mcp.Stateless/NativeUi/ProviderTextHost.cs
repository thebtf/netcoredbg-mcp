using System.Text.Json.Nodes;
using FlaUIBridge.Commands;

namespace NetCoreDbg.Mcp.Stateless.NativeUi;

internal sealed class ProviderTextCleanupUnconfirmedException() : IOException("Owned provider helper cleanup is unconfirmed.") { }

internal sealed class ProviderTextHost
{
    private readonly ProviderTextReservations _writes = new();
    private readonly object _gate = new();
    private readonly HashSet<Task> _receivers = [];
    private readonly HashSet<Func<Task>> _pendingCleanup = [];
    private readonly SemaphoreSlim _recovery = new(1);
    private readonly CancellationTokenSource _shutdown = new();
    private bool _closed;

    // Takes the lease, including refusal paths. Request cancellation does not discard a late reply.
    internal Task<JsonObject> ReplaceAsync(IProviderTextTarget target, JsonObject selector, string text,
        Func<Func<bool>, CancellationToken, Task<bool>> admit, Func<bool> current, CancellationToken caller) =>
        ReceiveAsync(target, selector, text, admit, current, caller);

    internal Task<JsonObject> ClipboardAsync(IProviderTextTarget target, string? text,
        Func<Func<bool>, CancellationToken, Task<bool>> admit, Func<bool> current, CancellationToken caller) =>
        ReceiveAsync(target, null, text, admit, current, caller);

    private async Task<JsonObject> ReceiveAsync(IProviderTextTarget target, JsonObject? selector, string? text,
        Func<Func<bool>, CancellationToken, Task<bool>> admit, Func<bool> current, CancellationToken caller)
    {
        ProviderTextReservations.Entry? entry = null;
        Task<JsonObject> receiver;
        CancellationTokenSource stop;
        try
        {
            if (!await RecoverAsync().ConfigureAwait(false)) return ProviderTextWire.Blocked("provider_operation_unresolved");
            lock (_gate)
            {
                caller.ThrowIfCancellationRequested();
                if (_closed || !current()) return ProviderTextWire.Blocked("no_active_session");
                if (!target.IsCurrent) return ProviderTextWire.Blocked("process_identity_unavailable");
                if (_pendingCleanup.Count != 0) return ProviderTextWire.Blocked("provider_operation_unresolved");
                entry = _writes.Reserve(target);
                if (entry is null) return ProviderTextWire.Blocked("provider_operation_unresolved");
                stop = CancellationTokenSource.CreateLinkedTokenSource(_shutdown.Token);
                receiver = Task.Run(async () =>
                {
                    JsonObject result;
                    try
                    {
                        result = await ProviderTextProcess.RunAsync(entry, selector, text,
                            (marker, token) => admit(() => entry.TryCommit(current, marker, token, caller), token), Retain, stop.Token).ConfigureAwait(false);
                    }
                    catch
                    {
                        entry.Finish(entry.Interrupted("provider_unavailable"), current, mayMutate: selector is not null || text is not null);
                        throw;
                    }
                    return entry.Finish(result, current, mayMutate: selector is not null || text is not null);
                });
                _receivers.Add(receiver);
            }
        }
        finally { if (entry is null) target.Dispose(); }
        _ = receiver.ContinueWith(completed =>
        {
            _ = completed.Exception;
            lock (_gate) { _receivers.Remove(completed); stop.Dispose(); }
        }, CancellationToken.None, TaskContinuationOptions.ExecuteSynchronously, TaskScheduler.Default);
        try { return await receiver.WaitAsync(caller).ConfigureAwait(false); }
        catch (OperationCanceledException) when (caller.IsCancellationRequested)
        {
            if (entry.CancelBeforeDispatch())
            {
                lock (_gate) { if (_receivers.Contains(receiver)) stop.Cancel(); }
            }
            throw;
        }
    }

    private void Retain(Func<Task> cleanup) { lock (_gate) _pendingCleanup.Add(cleanup); }

    private async Task<bool> RecoverAsync()
    {
        lock (_gate) { if (_pendingCleanup.Count == 0) return true; }
        await _recovery.WaitAsync().ConfigureAwait(false);
        try
        {
            Func<Task>[] pending;
            lock (_gate) pending = _pendingCleanup.ToArray();
            foreach (var cleanup in pending)
            {
                try { await cleanup().ConfigureAwait(false); }
                catch (Exception error) when (error is System.ComponentModel.Win32Exception or IOException or TimeoutException or InvalidOperationException or AggregateException) { continue; }
                lock (_gate) _pendingCleanup.Remove(cleanup);
            }
            lock (_gate) return _pendingCleanup.Count == 0;
        }
        finally { _recovery.Release(); }
    }

    internal async Task CloseAsync()
    {
        Task[] active;
        lock (_gate) { _closed = true; active = _receivers.ToArray(); }
        _writes.Dispose();
        await _shutdown.CancelAsync().ConfigureAwait(false);
        try { await Task.WhenAll(active).ConfigureAwait(false); }
        finally
        {
            if (!await RecoverAsync().ConfigureAwait(false)) throw new ProviderTextCleanupUnconfirmedException();
        }
    }
}
