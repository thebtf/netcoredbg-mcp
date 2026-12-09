using System.Text.Json.Nodes;

namespace FlaUIBridge.Commands;

internal static class ScopedKeyDispatch
{
    internal static async Task<JsonObject> DispatchAsync(string[] modifiers, string[] keys, JsonObject focus,
        Func<Task> admitDown, Func<Task<bool>> canRelease, Func<string, bool> isDown, Action<string, bool> send,
        CancellationToken token)
    {
        var accepted = new List<string>();
        var owed = new List<string>();
        var failures = new JsonArray();
        string? reason = null;
        void Down(string key)
        {
            token.ThrowIfCancellationRequested();
            send(key, false);
            owed.Add(key);
        }
        var releaseBlocked = false;
        async Task Up(int index)
        {
            if (releaseBlocked || !await canRelease())
            {
                releaseBlocked = true;
                throw new InvalidOperationException("Only the original foreground window can receive the owed key up.");
            }
            send(owed[index], true);
            owed.RemoveAt(index);
        }

        try
        {
            await admitDown();
            foreach (var modifier in modifiers)
            {
                token.ThrowIfCancellationRequested();
                await admitDown();
                if (!isDown(modifier)) Down(modifier);
            }
            if (owed.Count != 0) await Task.Delay(30, token);
            foreach (var key in keys)
            {
                token.ThrowIfCancellationRequested();
                await admitDown();
                if (modifiers.Any(modifier => !isDown(modifier)))
                    throw new InvalidOperationException("A requested modifier was released before the next key down.");
                if (isDown(key)) throw new InvalidOperationException($"Key {key} was already down; no input was sent for it.");
                Down(key);
                accepted.Add(key);
                await Up(owed.Count - 1);
                // The receiver can apply a focus-changing stroke before the next down is admitted.
                await Task.Delay(30, token);
            }
            if (owed.Count != 0 && accepted.Count != 0) await Task.Delay(100, token);
        }
        catch (OperationCanceledException) { reason = "Scoped key sequence cancelled; do not replay the accepted prefix."; }
        catch (TimeoutException) { reason = "The original window or exact focus could not be verified."; }
        catch (Exception error) { reason = error.Message; }
        finally
        {
            for (var index = owed.Count - 1; index >= 0; index--)
            {
                var key = owed[index];
                try { await Up(index); }
                catch (Exception error) { failures.Add($"{key}: {error.Message}"); }
            }
        }

        var held = Names(owed.Where(modifiers.Contains));
        var result = new JsonObject
        {
            ["status"] = reason is null && owed.Count == 0 ? "PASS" : "FAIL",
            ["focused"] = focus,
            ["sent_count"] = accepted.Count,
            ["sent_keys"] = Names(accepted),
            ["held_modifiers_during_sequence"] = Names(modifiers),
            ["release_result"] = new JsonObject { ["released"] = owed.Count == 0, ["modifiers"] = held.DeepClone(), ["failures"] = failures },
            ["final_held_modifiers"] = held,
            ["unreleased_keys"] = Names(owed),
        };
        if (reason is not null || owed.Count != 0) result["reason"] = reason ?? "Key release was not confirmed.";
        return result;
    }

    private static JsonArray Names(IEnumerable<string> names) => new(names.Select(name => (JsonNode?)JsonValue.Create(name)).ToArray());
}
