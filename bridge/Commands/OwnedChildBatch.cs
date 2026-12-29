namespace FlaUIBridge.Commands;

internal static class OwnedChildBatch
{
    // Only child enumeration overlaps. The caller admits each next parent in order, after checking ownership.
    internal static IEnumerable<TResult> Read<TParent, TResult>(Queue<TParent> admitted, Func<TParent, TResult> read)
    {
        const int width = 4;
        TParent[]? parents = null;
        (TResult Value, Exception? Failure)[]? results = null;
        while (admitted.Count != 0)
        {
            var count = Math.Min(admitted.Count, width);
            if (count == 1)
            {
                yield return read(admitted.Dequeue());
                continue;
            }

            parents ??= new TParent[width];
            results ??= new (TResult, Exception?)[width];
            for (var i = 0; i < count; i++) parents[i] = admitted.Dequeue();
            Parallel.For(0, count, i =>
            {
                try { results[i] = (read(parents[i]), null); }
                catch (Exception error) when (error is not OutOfMemoryException) { results[i] = (default!, error); }
            });

            // A later failure cannot override an ambiguity already proven in an earlier branch.
            for (var i = 0; i < count; i++)
            {
                var (value, failure) = results[i];
                if (failure is not null) System.Runtime.ExceptionServices.ExceptionDispatchInfo.Throw(failure);
                yield return value;
            }
        }
    }
}
