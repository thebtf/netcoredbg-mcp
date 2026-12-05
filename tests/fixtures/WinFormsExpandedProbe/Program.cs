using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Reflection;
using System.Text.Json;
using System.Text.Json.Nodes;
using FlaUI.Core.AutomationElements;
using FlaUI.Core.Conditions;
using FlaUI.UIA3;
using FlaUIBridge.Commands;

internal static class Program
{
    private delegate bool OwnerLookup(AutomationElement element, ICollection<IntPtr> handles, out IntPtr owner);
    private static readonly Func<UIA3Automation, int, List<AutomationElement>> Roots = Bridge<Func<UIA3Automation, int, List<AutomationElement>>>("GetProcessTopLevelWindows");
    private static readonly Func<AutomationElement, IntPtr> Handle = Bridge<Func<AutomationElement, IntPtr>>("SafeHandle");
    private static readonly OwnerLookup Owner = Bridge<OwnerLookup>("TryResolveOwningTopLevelHwnd");
    private static T Bridge<T>(string name) where T : Delegate => typeof(ElementCommands).GetMethod(name,
        BindingFlags.NonPublic | BindingFlags.Static, null,
        typeof(T).GetMethod("Invoke")!.GetParameters().Select(p => p.ParameterType).ToArray(), null)!.CreateDelegate<T>();
    private static void Require(bool value, string reason) { if (!value) throw new InvalidOperationException(reason); }

    private sealed record Candidate(bool Found, bool? PidMatches = null, bool? ParentChainReachesRoot = null,
        bool? SupportsExpand = null, string? State = null);
    private sealed record RootRead(bool Enumerated, Candidate? EnumeratedLookup, Candidate? ByHandleLookup);
    private sealed record Snapshot(bool MainIsFixture, int EnumeratedCount, RootRead FixtureRoot, RootRead HostRoot);

    private static Candidate Read(AutomationElement root, int pid, IntPtr expected)
    {
        var element = root.FindFirstDescendant(new ConditionFactory(root.Automation.PropertyLibrary).ByAutomationId("PatternBranch"));
        if (element is null) return new(false);
        var pidMatches = element.Properties.ProcessId.IsSupported && element.Properties.ProcessId.Value == pid;
        var matchesRoot = Owner(element, new[] { expected }, out var owner) && owner == expected;
        // Read pattern availability and state only for the bound element; never expand or collapse it.
        if (!pidMatches || !matchesRoot) return new(true, pidMatches, matchesRoot);
        var supported = element.Patterns.ExpandCollapse.TryGetPattern(out var pattern);
        return new(true, true, true, supported, supported ? pattern!.ExpandCollapseState.Value.ToString() : null);
    }

    private static Snapshot Measure(Process fixture, IntPtr original, UIA3Automation automation)
    {
        using var fresh = Process.GetProcessById(fixture.Id);
        Require(!fixture.HasExited && fresh.StartTime.ToUniversalTime() == fixture.StartTime.ToUniversalTime(), "fixture lifetime changed");
        var main = fresh.MainWindowHandle;
        var roots = Roots(automation, fixture.Id);
        RootRead Inspect(IntPtr hwnd)
        {
            if (hwnd == IntPtr.Zero) return new(false, null, null);
            var root = roots.SingleOrDefault(x => Handle(x) == hwnd);
            var direct = automation.FromHandle(hwnd);
            Require(direct.Properties.ProcessId.Value == fixture.Id && Handle(direct) == hwnd, "unexpected control owner");
            return new(root is not null, root is null ? null : Read(root, fixture.Id, hwnd), Read(direct, fixture.Id, hwnd));
        }
        var first = Inspect(original);
        return new(main == original, roots.Count, first, main == original ? first : Inspect(main));
    }

    private static void Send(string directory, int seq, string action)
    {
        var tmp = Path.Combine(directory, "dispatch.tmp");
        File.WriteAllText(tmp, JsonSerializer.Serialize(new { seq, action }));
        File.Move(tmp, Path.Combine(directory, "command.json"), true);
    }

    private static async Task<JsonObject> Sample(string directory, Process fixture, int seq)
    {
        var path = Path.Combine(directory, "observation.json");
        var start = Stopwatch.StartNew();
        while (start.Elapsed < TimeSpan.FromSeconds(20) && !fixture.HasExited)
        {
            if (File.Exists(path))
            {
                JsonObject? sample = null;
                try { sample = JsonNode.Parse(await File.ReadAllTextAsync(path))?.AsObject(); }
                catch (IOException) { }
                if (sample?["seq"]?.GetValue<int>() == seq)
                {
                    Require(sample["pid"]!.GetValue<int>() == fixture.Id && sample["processStartTicks"]!.GetValue<string>() ==
                        fixture.StartTime.ToUniversalTime().Ticks.ToString(CultureInfo.InvariantCulture), "wrong fixture");
                    Require(sample["rejections"]!.AsArray().Count == 0 && sample["phase"]!.GetValue<string>() == "main", "fixture refused observation");
                    return sample;
                }
            }
            await Task.Delay(50);
        }
        throw new TimeoutException("fixture did not publish the requested sample");
    }

    private static async Task Main()
    {
        static string Env(string key) => Environment.GetEnvironmentVariable(key) ?? "";
        Require(OperatingSystem.IsWindows() && Env("GITHUB_ACTIONS") == "true" && Env("RUNNER_ENVIRONMENT") == "github-hosted"
            && Env("GITHUB_REPOSITORY") == "thebtf/netcoredbg-mcp" && Env("RUNNER_ARCH") == "X64"
            && Environment.UserInteractive && Env("NCD_EXPANDED_PROBE") == "1", "isolated Windows job required");
        var run = long.Parse(Env("GITHUB_RUN_ID"), CultureInfo.InvariantCulture);
        var attempt = int.Parse(Env("GITHUB_RUN_ATTEMPT"), CultureInfo.InvariantCulture);
        Require(run > 0 && attempt > 0 && Env("GITHUB_SHA").Length == 40, "missing hosted run identity");
        var root = Path.Combine(Path.GetFullPath(Env("RUNNER_TEMP")), $"expanded-{run}-{attempt}");
        var directory = Path.Combine(root, "oracle");
        Require(Directory.Exists(root) && !Directory.Exists(directory), "expected a fresh fixture workspace");
        Directory.CreateDirectory(directory);
        var start = new ProcessStartInfo(Path.Combine(root, "fixture", "SmokeTestApp.exe")) { UseShellExecute = false, CreateNoWindow = true };
        start.Environment["NATIVE_DISCOVERY_ORACLE_DIR"] = directory;
        start.Environment["NATIVE_DISCOVERY_PATTERNS"] = "1";
        start.Environment.Remove("NATIVE_DISCOVERY_ROLE");
        using var fixture = Process.Start(start) ?? throw new InvalidOperationException("fixture start failed");
        _ = fixture.SafeHandle;
        Snapshot? closed = null, opened = null;
        var readOnly = false;
        int? exit = null;
        try
        {
            var initial = await Sample(directory, fixture, 0);
            var original = new IntPtr(long.Parse(initial["windows"]!.AsArray().Single()!["handle"]!.GetValue<string>(), CultureInfo.InvariantCulture));
            using var automation = new UIA3Automation();
            Require(initial["patternControls"]!["expanded"]!.GetValue<bool>() == false, "not initially closed");
            closed = Measure(fixture, original, automation);
            Require(closed.MainIsFixture && closed.FixtureRoot.EnumeratedLookup?.ParentChainReachesRoot == true, "closed setup differs from the supported path");
            Send(directory, 1, "open-pattern-dropdown");
            var before = await Sample(directory, fixture, 1);
            Require(before["patternControls"]!["expanded"]!.GetValue<bool>() && before["patternControls"]!["expandedCount"]!.GetValue<int>() == 1, "fixture did not open its own list once");
            opened = Measure(fixture, original, automation);
            Send(directory, 2, "pattern-sample");
            var after = await Sample(directory, fixture, 2);
            readOnly = JsonNode.DeepEquals(before["patternControls"], after["patternControls"]);
            Require(readOnly, "the observation changed the receiver");
        }
        finally
        {
            if (!fixture.HasExited) Send(directory, 3, "exit");
            try { await fixture.WaitForExitAsync().WaitAsync(TimeSpan.FromSeconds(12)); exit = fixture.ExitCode; }
            catch (TimeoutException) { if (!fixture.HasExited) fixture.Kill(entireProcessTree: true); await fixture.WaitForExitAsync().WaitAsync(TimeSpan.FromSeconds(5)); }
            File.WriteAllText(Path.Combine(root, "expanded.json"), JsonSerializer.Serialize(new { sha = Env("GITHUB_SHA"), run, attempt, closed, opened, readOnly, naturalExit = exit },
                new JsonSerializerOptions { PropertyNamingPolicy = JsonNamingPolicy.CamelCase, WriteIndented = true }));
        }
        Require(exit == 0, "fixture did not exit naturally");
    }
}
