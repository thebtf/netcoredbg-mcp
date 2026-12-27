namespace FlaUIBridge.Commands;

internal static class OwnedChildBatch
{
    // Only child enumeration overlaps. The caller admits each next parent in order, after checking ownership.
    internal static IEnumerable<TResult> Read<TParent, TResult>(Queue<TParent> admitted, Func<TParent, TResult> read)
    {
        const int width = 4;
        TParent[]? parents = null;
        TResult[]? results = null;
        while (admitted.Count != 0)
        {
            var count = Math.Min(admitted.Count, width);
            if (count == 1)
            {
                yield return read(admitted.Dequeue());
                continue;
            }

            parents ??= new TParent[width];
            results ??= new TResult[width];
            for (var i = 0; i < count; i++) parents[i] = admitted.Dequeue();
            try
            {
                Parallel.For(0, count, i => results[i] = read(parents[i]));
            }
            catch (AggregateException error)
            {
                throw new InvalidOperationException("A branch of the selected window could not be read.", error);
            }
            for (var i = 0; i < count; i++) yield return results[i];
        }
    }
}
