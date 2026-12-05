using System.ComponentModel;
using System.Text.Json.Nodes;
using FlaUIBridge.Commands;
using NetCoreDbg.Mcp.Stateless.DebugAdapter;

namespace NetCoreDbg.Mcp.Stateless.NativeUi;

// One private child per exchange. Only the child's own job may be terminated, never the target lease.
internal static class ProviderTextProcess
{
    private static readonly TimeSpan Timeout = TimeSpan.FromSeconds(10);
    private static readonly TimeSpan DrainTimeout = TimeSpan.FromSeconds(2);

    internal static async Task<JsonObject> RunAsync(ProviderTextReservations.Entry entry, JsonObject? selector, string? text,
        Func<Action, CancellationToken, Task<bool>> admit, Action<Func<Task>> retainCleanup, CancellationToken token)
    {
        if (!OperatingSystem.IsWindows()) return ProviderTextWire.Blocked("unsupported_platform");
        if (selector is not null && ProviderTextWire.Refusal(selector, text!) is { } reason) return ProviderTextWire.Blocked(reason);
        if (!entry.Target.IsCurrent) return ProviderTextWire.Blocked("process_identity_unavailable");
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(token);
        deadline.CancelAfter(Timeout);
        NetCoreDbgSession.WindowsProcessTreeLaunch? launch = null;
        Task exchange = Task.CompletedTask, stderr = Task.CompletedTask;
        JsonObject? outcome = null;
        try
        {
            deadline.Token.ThrowIfCancellationRequested();
            var directory = Path.Combine(AppContext.BaseDirectory, "bridge");
            var exe = Path.Combine(directory, "FlaUIBridge.exe");
            if (!File.Exists(exe) || (File.GetAttributes(directory) & FileAttributes.ReparsePoint) != 0 ||
                (File.GetAttributes(exe) & FileAttributes.ReparsePoint) != 0) return ProviderTextWire.Blocked("provider_helper_unavailable");
            launch = NetCoreDbgSession.WindowsProcessTreeOwnership.StartOwnedProviderHelper(exe, clipboard: selector is null);
            // Synchronous anonymous pipe handles may not wake on token cancellation. Keep the deadline
            // independent of either reader so it can terminate the private job before waiting on them.
            stderr = launch.Error.CopyToAsync(Stream.Null);
            var work = Task.Run(() => selector is null
                ? OwnedClipboardWire.ExchangeAsync(launch.Input, launch.Output, entry.Target.ProcessId, entry.Target.CreationFileTime, text, admit, entry.Interrupted, deadline.Token)
                : ProviderTextExchange.RunAsync(entry, launch.Input, launch.Output, selector, text!, admit, deadline.Token));
            exchange = work;
            outcome = await work.WaitAsync(deadline.Token).ConfigureAwait(false);
        }
        catch (NetCoreDbgSession.WindowsProcessTreeOwnership.FailedLaunchCleanupException uncertain)
        {
            var owner = uncertain.Owner;
            retainCleanup(() => Task.Run(owner.Cleanup));
            if (uncertain.DisposalFailure is not null) throw;
        }
        catch (Exception error) when (error is OperationCanceledException or IOException or Win32Exception or
            UnauthorizedAccessException or InvalidOperationException)
        { }
        finally
        {
            if (launch is not null)
            {
                var settled = Task.WhenAll(exchange, stderr);
                var resources = new FailedLaunchResources([launch.Input, launch.Output, launch.Error, launch.Process, launch.Ownership]);
                var drain = resources.AfterDrain(async () =>
                {
                    launch.Ownership.Terminate();
                    await launch.Process.WaitForExitAsync().WaitAsync(DrainTimeout).ConfigureAwait(false);
                    await launch.Ownership.WaitForDrainAsync(DrainTimeout).ConfigureAwait(false);
                    try { await settled.WaitAsync(DrainTimeout).ConfigureAwait(false); }
                    catch when (settled.IsCompleted) { /* I/O failure is not an unclosed process or pipe. */ }
                });
                try { await drain().ConfigureAwait(false); }
                catch (Exception error) when (error is Win32Exception or IOException or TimeoutException or InvalidOperationException)
                {
                    retainCleanup(drain);
                }
            }
        }
        return outcome ?? entry.Interrupted("provider_unavailable");
    }
}
