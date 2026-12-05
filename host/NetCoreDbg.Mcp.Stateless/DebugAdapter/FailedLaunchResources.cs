using System.IO;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

// The caller serializes cleanup. A throwing stream must not skip its siblings or disappear on retry.
internal sealed class FailedLaunchResources(IDisposable?[] resources)
{
    internal Func<Task> AfterDrain(Func<Task> drain)
    {
        var drained = false;
        return async () =>
        {
            if (!drained)
            {
                await drain().ConfigureAwait(false);
                drained = true;
            }
            if (DisposeRemaining() is { } failures)
                throw new IOException("Drained helper still has unclosed resources.", new AggregateException(failures));
        };
    }

    internal List<Exception>? DisposeRemaining()
    {
        List<Exception>? failures = null;
        for (var i = 0; i < resources.Length; ++i)
        {
            try { resources[i]?.Dispose(); resources[i] = null; }
            catch (Exception error) { (failures ??= []).Add(error); }
        }
        return failures;
    }
}
