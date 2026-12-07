using System.IO;
using System.Text;
using System.Text.Json.Nodes;
using FlaUIBridge.Commands;
using NetCoreDbg.Mcp.Stateless.NativeUi;

internal static class ProviderTextExchangeChecks
{
    internal static void Run(Action<string, Action> check, Action<bool> require)
    {
        check("text selection: a collapsed caret is evidence, a missing prefix is not", () =>
        {
            JsonObject State(int? start, int? end) => new()
            {
                ["status"] = "PASS",
                ["source"] = "TextPattern",
                ["selector"] = new JsonObject { ["automation_id"] = "field" },
                ["selection"] = NativeTextObservation.Range(start, end, "", 1)
            };
            var caret = NativeTextObservation.AssertSelection(State(0, 0), 0, 0);
            require((bool?)caret["matched"] == true && (int?)caret["actual_selection"]?["length"] == 0);
            var multiple = State(0, 0);
            multiple["selection"]!["range_count"] = 2;
            require((string?)NativeTextObservation.AssertSelection(multiple, 0, 0)["status"] == "BLOCKED");
            var refusal = NativeTextObservation.Failure("primary_missing");
            require(NativeTextObservation.IsFieldFailure(refusal));
            refusal["diagnostic"] = "neighbor text";
            require(!NativeTextObservation.IsFieldFailure(refusal));
            require(!NativeTextObservation.IsFieldFailure(NativeTextObservation.Failure("neighbor text")));
            var missing = NativeTextObservation.AssertSelection(State(null, 0), 0, 0);
            require((string?)missing["status"] == "BLOCKED" && (bool?)missing["matched"] == false &&
                missing["actual_selection"] is JsonObject actual && !actual.ContainsKey("start"));
            require((string?)NativeTextObservation.AssertSelection(State(0, 2), 0, 1)["reason"] == "selection mismatch");
            var unsupported = new JsonObject { ["status"] = "BLOCKED", ["unsupported"] = true };
            require(ReferenceEquals(unsupported, NativeTextObservation.AssertSelection(unsupported, 0, 0)));
        });
        check("text extraction: oversized strings and additional private fields never prove a read", () =>
        {
            var exact = new string('x', DiscoveryResponseJson.MaximumObservationFrameBytes);
            require(ReferenceEquals(NativeTextObservation.Complete(exact), exact));
            try { NativeTextObservation.Complete(exact + "y"); throw new InvalidOperationException(); } catch (NativeTextLimitException) { }
            var value = new JsonObject { ["source"] = "ValuePattern", ["text"] = "測試😀" };
            require(NativeTextObservation.IsFieldReply(NativeTextObservation.Extract, value));
            value["foreign_field"] = "extra";
            require(!NativeTextObservation.IsFieldReply(NativeTextObservation.Extract, value));
        });
        foreach (var scenario in new[] { "confirmed", "cancel before", "cancel after", "reply lost", "retire before", "retire after" })
            check($"field write: {scenario}", () =>
            {
                using var table = new ProviderTextReservations();
                var target = new Target();
                var entry = table.Reserve(target)!;
                using var cancel = new CancellationTokenSource();
                using var output = new MemoryStream();
                output.Write(Encoding.UTF8.GetBytes(ProviderTextWire.ReadyLine));
                output.Position = 0;
                using var input = new MemoryStream();
                var field = new FakeSession();
                bool current = true;
                const string literal = "🚀\r\n{Enter}";
                var response = ProviderTextExchange.RunAsync(entry, input, output, new JsonObject { ["automation_id"] = "field" }, literal,
                    (marker, token) =>
                    {
                        if (scenario == "cancel before") { cancel.Cancel(); require(entry.CancelBeforeDispatch()); }
                        if (scenario == "retire before") current = false;
                        var granted = entry.TryCommit(() => current, marker, token);
                        var bytes = input.ToArray();
                        var reply = new StringWriter();
                        ProviderTextCommand.RunStdio(new StringReader(Encoding.UTF8.GetString(bytes)), reply, (_, _) => field);
                        if (granted)
                        {
                            require(!entry.TryCommit(() => true, () => throw new InvalidOperationException("duplicate"), token));
                            if (scenario == "cancel after") { cancel.Cancel(); require(!entry.CancelBeforeDispatch()); }
                            if (scenario == "retire after") current = false;
                            if (scenario != "reply lost")
                            {
                                var at = output.Position;
                                var framed = reply.ToString();
                                output.Write(Encoding.UTF8.GetBytes(framed[(framed.IndexOf('\n') + 1)..]));
                                output.Position = at;
                            }
                        }
                        return Task.FromResult(granted);
                    }, cancel.Token).GetAwaiter().GetResult();
                var result = entry.Finish(response, () => current);
                var effect = (string?)result["effect_state"];
                bool notStarted = scenario is "cancel before" or "retire before";
                bool unknown = scenario is "cancel after" or "reply lost";
                require(effect == (notStarted ? "not_started" : unknown ? "unknown" : "completed"));
                require((bool?)result["verified"] == (scenario == "confirmed"));
                require(field.Field.Value.SetCalls == (notStarted ? 0 : 1));
                require(field.Field.Value.Text == (notStarted ? "original private field" : literal));
                using var next = new Target();
                var replacement = table.Reserve(next);
                require((replacement is null) == unknown);
                if (unknown)
                {
                    require(target.Observing && !target.Released);
                    target.Exited = true;
                    replacement = table.Reserve(next);
                }
                require(target.Released && replacement is not null);
                replacement!.Finish(ProviderTextWire.Blocked("test"), () => true);
            });
        check("caller cancellation while waiting at the final target gate sends no marker", () =>
        {
            using var table = new ProviderTextReservations();
            using var caller = new CancellationTokenSource();
            var entry = table.Reserve(new Target { BeforeMark = caller.Cancel })!;
            var markers = 0;
            require(!entry.TryCommit(() => true, () => ++markers, CancellationToken.None, caller.Token));
            require(markers == 0 && (string?)entry.Finish(entry.Interrupted("provider_unavailable"), () => true)["effect_state"] == "not_started");
        });
        check("failed startup closes independent streams and retries only the unclosed stream", () =>
        {
            var first = new CloseProbe(true);
            var sibling = new CloseProbe(false);
            var resources = new NetCoreDbg.Mcp.Stateless.DebugAdapter.FailedLaunchResources([first, null, sibling]);
            require(resources.DisposeRemaining() is [IOException] && first.Attempts == 1 && sibling.Attempts == 1);
            require(resources.DisposeRemaining() is null && first.Attempts == 2 && sibling.Attempts == 1);
        });
        check("drained helper retries only the failed pipe disposal", () =>
        {
            var pipe = new CloseProbe(true);
            var process = new CloseProbe(false);
            var resources = new NetCoreDbg.Mcp.Stateless.DebugAdapter.FailedLaunchResources([pipe, process]);
            var waits = 0;
            var cleanup = resources.AfterDrain(() => { if (process.Attempts != 0) throw new InvalidOperationException(); ++waits; return Task.CompletedTask; });
            try { cleanup().GetAwaiter().GetResult(); throw new InvalidOperationException("lost pipe disposal failure"); }
            catch (IOException) { }
            cleanup().GetAwaiter().GetResult();
            require(waits == 1 && pipe.Attempts == 2 && process.Attempts == 1);
        });
        check("late cancelled receiver cannot release a newer writer", () =>
        {
            using var table = new ProviderTextReservations();
            var old = table.Reserve(new Target())!;
            require(old.CancelBeforeDispatch());
            var newer = table.Reserve(new Target())!;
            old.Finish(old.Interrupted("cancelled"), () => false);
            using var competitor = new Target();
            require(table.Reserve(competitor) is null);
            int markers = 0;
            require(newer.TryCommit(() => true, () => ++markers, default));
            require(!newer.TryCommit(() => true, () => ++markers, default) && markers == 1);
            newer.Finish(ProviderTextWire.Unknown(), () => true);
        });
    }

    private sealed class CloseProbe(bool failFirst) : IDisposable
    {
        internal int Attempts;
        public void Dispose() { if (++Attempts == 1 && failFirst) throw new IOException(); }
    }

    private sealed class Target : IProviderTextTarget
    {
        public int ProcessId => 42;
        public long CreationFileTime => 133700000000000000;
        public bool IsCurrent => !Observing && !Released && !Exited;
        public bool HasExited => Exited;
        internal bool Released, Observing, Exited;
        internal Action? BeforeMark;
        public bool TryMark(Func<bool> marker) { BeforeMark?.Invoke(); return IsCurrent && marker(); }
        public void ObserveExitOnly() => Observing = true;
        public void Dispose() => Released = true;
    }
}
