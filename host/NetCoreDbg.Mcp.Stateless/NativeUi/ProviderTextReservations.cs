using System.Text.Json.Nodes;
using FlaUIBridge.Commands;

namespace NetCoreDbg.Mcp.Stateless.NativeUi;

internal interface IProviderTextTarget : IDisposable
{
    int ProcessId { get; }
    long CreationFileTime { get; }
    bool IsCurrent { get; }
    bool HasExited { get; }
    bool TryMark(Func<bool> marker);
    void ObserveExitOnly();
}

// One registry owns this table across session changes. An unresolved write belongs to the exact
// process instance, not to an MCP request, the current debug session, or the next reused PID.
internal sealed class ProviderTextReservations : IDisposable
{
    private readonly object _gate = new();
    private readonly Dictionary<int, Entry> _pending = [];
    private bool _closed;

    internal sealed class Entry(ProviderTextReservations owner, IProviderTextTarget target)
    {
        internal IProviderTextTarget Target { get; } = target;
        private bool _dispatched, _finished, _cancelled;

        // The caller holds the registry admission gate while checking the session and authorizing
        // the final marker. No helper launch, unbounded write, wait or read belongs in this callback.
        internal bool TryCommit(Func<bool> current, Action commitMarker, CancellationToken token, CancellationToken caller = default)
        {
            lock (owner._gate)
            {
                if (_finished || _dispatched || _cancelled || owner._closed || token.IsCancellationRequested ||
                    !owner.Contains(this) || !current()) return false;
                return Target.TryMark(() =>
                {
                    if (caller.IsCancellationRequested || token.IsCancellationRequested) return false;
                    _dispatched = true; // A lost acknowledgement can no longer be reported as not started.
                    commitMarker();
                    return true;
                });
            }
        }

        // The receiving operation still owns its handle until Finish, even if a new request now reserves this PID.
        internal bool CancelBeforeDispatch()
        {
            lock (owner._gate)
            {
                if (_dispatched || _finished) return false;
                _cancelled = true;
                owner.Forget(this);
                return true;
            }
        }

        internal JsonObject Interrupted(string reason)
        {
            lock (owner._gate)
                return _dispatched ? ProviderTextWire.Unknown() : ProviderTextWire.Blocked(reason);
        }

        internal JsonObject Finish(JsonObject outcome, Func<bool> current, bool mayMutate = true)
        {
            lock (owner._gate)
            {
                if (_finished) throw new InvalidOperationException("Provider operation already finished.");
                _finished = true;
                var effect = (string?)outcome["effect_state"];
                if (effect == "completed" && (!current() || !Target.IsCurrent))
                    outcome = ProviderTextWire.Result("FAIL", "completed", false, "provider_session_changed");
                if (mayMutate && _dispatched && effect == "unknown" && !owner._closed && !Target.HasExited)
                {
                    Target.ObserveExitOnly();
                    return outcome;
                }
                owner.Forget(this);
                Target.Dispose();
                return outcome;
            }
        }

        internal bool CanReap(bool closing) => _finished && (closing || Target.HasExited);
    }

    // Ownership transfers only on success. The caller disposes a refused lease.
    internal Entry? Reserve(IProviderTextTarget target)
    {
        lock (_gate)
        {
            Reap(false);
            if (_closed || !target.IsCurrent || _pending.ContainsKey(target.ProcessId)) return null;
            var entry = new Entry(this, target);
            _pending.Add(target.ProcessId, entry);
            return entry;
        }
    }

    private bool Contains(Entry entry) => _pending.TryGetValue(entry.Target.ProcessId, out var actual) && ReferenceEquals(actual, entry);
    private void Forget(Entry entry)
    {
        if (Contains(entry)) _pending.Remove(entry.Target.ProcessId);
    }

    private void Reap(bool closing)
    {
        foreach (var item in _pending)
            if (item.Value.CanReap(closing))
            {
                _pending.Remove(item.Key);
                item.Value.Target.Dispose();
            }
    }

    public void Dispose()
    {
        lock (_gate)
        {
            _closed = true;
            Reap(true); // In-flight receivers keep their own handles until they finish; no more commits are admitted.
        }
    }
}
