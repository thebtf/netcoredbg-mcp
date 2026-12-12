using System.Reflection;
using System.Text.Json;
using System.Text.Json.Nodes;
using Microsoft.Extensions.Logging;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.ModernMcp;

public sealed class NativeLegacyLoggingTests
{
    [Theory]
    [InlineData(null, LogLevel.Information)]
    [InlineData("invalid", LogLevel.Information)]
    [InlineData("notset", LogLevel.Trace)]
    [InlineData("debug", LogLevel.Debug)]
    [InlineData("warn", LogLevel.Warning)]
    [InlineData("warning", LogLevel.Warning)]
    [InlineData("error", LogLevel.Error)]
    [InlineData("fatal", LogLevel.Critical)]
    [InlineData("critical", LogLevel.Critical)]
    public void KeepsPriorBytesAndWritesOnlySelectedLevelsToBothDestinations(string? configured, LogLevel minimum)
    {
        var path = Path.GetTempFileName();
        try
        {
            File.WriteAllText(path, "existing\n");
            using var stderr = new StringWriter();
            using (var provider = ProviderByPath(configured, path, stderr))
            {
                var logger = provider.CreateLogger("scope");
                foreach (var level in Enum.GetValues<LogLevel>())
                    logger.Log(level, "message at level {Marker}", (int)level);
            }
            var text = stderr.ToString();
            Assert.Equal("existing\n" + text, File.ReadAllText(path));
            foreach (var level in Enum.GetValues<LogLevel>())
                Assert.Equal(level >= minimum && level != LogLevel.None,
                    text.Contains($"message at level {(int)level}", StringComparison.Ordinal));
        }
        finally { File.Delete(path); }
    }

    [Fact]
    public void FailingFileDestinationKeepsStderrOutputAndReportsTheFailureOnce()
    {
        using var file = new FullDiskStream();
        using var stderr = new StringWriter();
        var writer = new StreamWriter(file, new System.Text.UTF8Encoding(false)) { AutoFlush = true };
        file.Failing = true;
        using (var provider = ProviderByWriter("information", writer, stderr))
        {
            var logger = provider.CreateLogger("scope");
            logger.LogInformation("first");
            logger.LogInformation("second");
            logger.LogInformation("third");
        }

        var text = stderr.ToString();
        foreach (var message in new[] { "first", "second", "third" })
            Assert.Contains(message, text, StringComparison.Ordinal);
        Assert.Equal(1, Occurrences(text, "LOG_FILE destination failed"));
        Assert.Equal(3, file.WriteAttempts);
    }

    [Fact]
    public void DisposingAnUnflushableDestinationDoesNotThrow()
    {
        using var file = new FullDiskStream();
        var writer = new StreamWriter(file, new System.Text.UTF8Encoding(false));
        var provider = ProviderByWriter("information", writer, new StringWriter());
        provider.CreateLogger("scope").LogInformation("buffered until dispose");
        file.Failing = true;

        provider.Dispose();

        Assert.True(file.Disposed);
    }

    [Fact]
    public void ConstructionStillReportsAnUnusableDestination()
    {
        var directory = Path.Combine(Path.GetTempPath(), "ncd-log-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(directory);
        try
        {
            var error = Assert.Throws<TargetInvocationException>(() => ProviderByPath("information", directory, new StringWriter()));
            Assert.True(error.InnerException is IOException or UnauthorizedAccessException);
        }
        finally { Directory.Delete(directory); }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task AFailedDurableRunRetainsOnlySafeDiagnosticMetadata(bool brokenWriter)
    {
        const string privateValue = "private-receiver-7f6d";
        const BindingFlags Any = BindingFlags.Instance | BindingFlags.NonPublic | BindingFlags.Public;
        var runs = RegistryType().Assembly.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyRuntimeSmokeRuns", true)!;
        var registry = Activator.CreateInstance(runs, nonPublic: true)!;
        var logs = new List<string>();
        runs.GetProperty("FailureDiagnostic", Any)!.SetValue(registry, (Action<string>)(line =>
        {
            logs.Add(line);
            if (brokenWriter) throw new IOException("diagnostic pipe closed");
        }));
        Func<JsonObject, CancellationToken, Task<JsonObject>> runner = (_, _) => throw new InvalidOperationException(privateValue);
        var admission = (JsonObject)runs.GetMethod("StartWithRunner", Any)!
            .Invoke(registry, [new JsonObject { ["name"] = "logging-control" }, "test", runner, null])!;
        var id = (string)admission["run_id"]!;
        var result = await (Task<JsonObject>)runs.GetMethod("WaitForResultAsync", Any)!
            .Invoke(registry, [id, "test", 2000, 25, 0, 8, CancellationToken.None])!;

        Assert.Equal(true, (bool?)result["final"]);
        Assert.Equal("FAIL", (string?)result["status"]);
        Assert.Equal("failed", (string?)result["events"]!.AsArray()[^1]!["kind"]);
        var line = Assert.Single(logs);
        Assert.Contains(id, line, StringComparison.Ordinal);
        Assert.Contains("InvalidOperationException", line, StringComparison.Ordinal);
        Assert.DoesNotContain(privateValue, line, StringComparison.Ordinal);
        Assert.DoesNotContain(privateValue, result.ToJsonString(), StringComparison.Ordinal);
    }

    [Fact]
    public void FailingDiagnosticDestinationDoesNotMarkCleanupUnconfirmed()
    {
        var registryType = RegistryType();
        var constructor = registryType.GetConstructor(BindingFlags.Instance | BindingFlags.NonPublic, binder: null,
            types: [typeof(string), typeof(Func<CancellationToken, Task<string>>), typeof(Action<string>)], modifiers: null);
        Assert.NotNull(constructor);
        var registry = constructor!.Invoke([null,
            (Func<CancellationToken, Task<string>>)(_ => Task.FromResult(string.Empty)),
            (Action<string>)(_ => throw new IOException("controlled diagnostic failure"))]);
        var report = registryType.GetMethod("ReportProvisioningDiagnostic",
            BindingFlags.Instance | BindingFlags.NonPublic);
        Assert.NotNull(report);

        report!.Invoke(registry, ["Debugger provisioning returned a path; an installation may have been published."]);

        var failure = registryType.GetField("_startCleanupFailure", BindingFlags.Instance | BindingFlags.NonPublic);
        Assert.NotNull(failure);
        Assert.Null(failure!.GetValue(registry));
    }

    [Fact]
    public void StartupDiagnostic_NamesTheFailedPhaseAndTheRefusalCategory()
    {
        var refused = ProductException("DapLaunchRefusedException");
        WithPhase(refused, "launch-response");

        var line = Describe(refused);

        Assert.Contains("phase: launch-response", line, StringComparison.Ordinal);
        Assert.Contains("category: dap-refused", line, StringComparison.Ordinal);
        Assert.Contains("error: DapLaunchRefusedException", line, StringComparison.Ordinal);
    }

    [Fact]
    public void StartupDiagnostic_SeparatesARefusedRequestFromAMalformedProtocolShape()
    {
        // A well-formed response with success false is an ordinary refusal; the same type
        // without that production marker means the response shape could not be decoded.
        var refused = Refusal("configurationDone", 0x80004005);
        Assert.Equal("configuration-done", Phase(refused));
        Assert.Contains("HRESULT: 0x80004005", Describe(refused), StringComparison.Ordinal);
        var malformed = WithPhase(new InvalidDataException("malformed"), "initialized-event");

        Assert.Equal("dap-refused", Category(refused));
        Assert.Equal("dap-protocol-shape", Category(malformed));
    }

    [Theory]
    [InlineData(true, "yes", null, true, "not decoded / accepted")]
    [InlineData(false, "no", false, false, "refused / refused")]
    [InlineData(null, "not recorded", null, null, "not decoded / not decoded")]
    [InlineData(false, "no", true, true, "accepted / accepted")]
    public void ConfigurationRoundTripDescribesOnlyWhatThisClientSaw(bool? seen, string expected,
        bool? beforeSend, bool? afterRefusal, string responses)
    {
        var failure = Refusal("configurationDone", 0x80004005);
        var diagnostics = RegistryType().Assembly.GetType("NetCoreDbg.Mcp.Stateless.NativeStartupDiagnostic", true)!;
        diagnostics.GetMethod("RecordConfigurationWindow", BindingFlags.NonPublic | BindingFlags.Static)!
            .Invoke(null, [failure, TimeSpan.FromMilliseconds(4980.25), seen, beforeSend, afterRefusal]);
        var message = Describe(failure);
        Assert.Contains("configuration round trip: 4980.250 ms", message, StringComparison.Ordinal);
        Assert.Contains("DAP process event observed: " + expected, message, StringComparison.Ordinal);
        Assert.Contains("launch reply before configuration send / at refusal: " + responses, message, StringComparison.Ordinal);
        Assert.DoesNotContain("timed out", message, StringComparison.OrdinalIgnoreCase);
    }

    [Fact]
    public void StartupDiagnostic_PreservesStockRefusalAndRedactsLinuxHandoffFailure()
    {
        var failure = Refusal("configurationDone", 0x80004005);
        var type = DiagnosticType().GetNestedType("LinuxLaunchTrace", BindingFlags.NonPublic)!;
        var trace = Activator.CreateInstance(type, nonPublic: true)!;
        var advance = type.GetMethod("Advance", BindingFlags.Instance | BindingFlags.NonPublic)!;
        var stage = Enum.Parse(advance.GetParameters()[0].ParameterType, "PinTarget");
        advance.Invoke(trace, [stage]);
        type.GetMethod("Fault", BindingFlags.Instance | BindingFlags.NonPublic)!
            .Invoke(trace, [new IOException("private input /home/fixture/secret", new Exception("wire content"))]);
        type.GetMethod("Record", BindingFlags.Instance | BindingFlags.NonPublic)!.Invoke(trace, [failure]);

        var message = Describe(failure);
        Assert.Contains("HRESULT: 0x80004005; Linux launch: PinTarget (io)", message, StringComparison.Ordinal);
        Assert.DoesNotContain("secret", message, StringComparison.Ordinal);
        Assert.DoesNotContain("wire content", message, StringComparison.Ordinal);
        Assert.Equal("Configuration failed: Failed command 'configurationDone' : 0x80004005",
            LegacyRefusal(failure, cleanupConfirmed: true));
    }

    [Fact]
    public void StartupDiagnostic_SeparatesChannelFailureFromProcessStartup()
    {
        var duringHandshake = WithPhase(new IOException("stream closed"), "launch-request");
        var beforeHandshake = WithPhase(new IOException("child exited"), "process-startup");
        var unrecorded = WithPhase(new System.ComponentModel.Win32Exception(2), null);

        Assert.Equal("channel-processing", Category(duringHandshake));
        Assert.Equal("process-startup", Category(beforeHandshake));
        Assert.Equal("host-side", Category(unrecorded));
    }

    [Fact]
    public void StartupDiagnostic_ReportsTimeoutAndHostStateDistinctly()
    {
        var timedOut = WithPhase(new TimeoutException("no initialized event"), "initialized-event");
        var hostState = WithPhase(new InvalidOperationException("registry is shutting down"), "set-breakpoints");

        Assert.Equal("timeout-or-cancellation", Category(timedOut));
        Assert.Equal("host-state", Category(hostState));
    }

    [Fact]
    public void StartupDiagnostic_ReadsThePhaseThroughAStartupCleanupWrapper()
    {
        var startup = WithPhase(new InvalidDataException("malformed capabilities"), "initialize-request");
        var wrapper = StartupCleanupException(startup, new IOException("cleanup drain failed"));

        Assert.Equal("initialize-request", Phase(wrapper));
        Assert.Equal("dap-protocol-shape", Category(wrapper));
        Assert.Contains("error: InvalidDataException", Describe(wrapper), StringComparison.Ordinal);
    }

    [Fact]
    public void StartupDiagnostic_KeepsTheOuterPhaseWhenTheSelectedChildCarriesNone()
    {
        // The cleanup wrapper is marked with the phase the start failed in; the Win32 and
        // IO errors it aggregates are written by lower layers without a mark. That must not
        // collapse into "unrecorded" and be reported as host-side work.
        var win32 = new System.ComponentModel.Win32Exception(5);
        var wrapper = StartupCleanupException(new System.ComponentModel.Win32Exception(2), win32);
        WithPhase(wrapper, "process-startup");

        Assert.Equal("process-startup", Phase(wrapper));
        Assert.Equal("process-startup", Category(wrapper));
        Assert.Contains("phase: process-startup", Describe(wrapper), StringComparison.Ordinal);
        Assert.Contains("category: process-startup", Describe(wrapper), StringComparison.Ordinal);
    }

    [Fact]
    public void StartupDiagnostic_PrefersAPreciseInnerPhaseOverTheOuterMark()
    {
        // The inner failure knows exactly which handshake step it died in, which is more
        // specific than the wrapper's own mark and must win.
        var inner = WithPhase(new TimeoutException("no response"), "configuration-done");
        var wrapper = StartupCleanupException(inner, new IOException("drain failed"));
        WithPhase(wrapper, "process-startup");

        Assert.Equal("configuration-done", Phase(wrapper));
        Assert.Equal("timeout-or-cancellation", Category(wrapper));
        Assert.Contains("error: TimeoutException", Describe(wrapper), StringComparison.Ordinal);
    }

    [Fact]
    public void StartupDiagnostic_InheritsTheOuterPhaseThroughNestedWrappersAndAggregates()
    {
        // An unmarked child inside a nested aggregate still reports the outer phase, and a
        // marked child at any depth keeps its own.
        var innerAggregate = new AggregateException(new System.ComponentModel.Win32Exception(2), new IOException("x"));
        var nested = StartupCleanupException(innerAggregate, new IOException("drain failed"));
        WithPhase(nested, "process-startup");

        Assert.Equal("process-startup", Phase(nested));
        Assert.Equal("process-startup", Category(nested));

        var markedChild = WithPhase(new InvalidOperationException("launch failed"), "launch-request");
        var deep = StartupCleanupException(
            new AggregateException(markedChild, new IOException("unmarked")), new IOException("drain failed"));
        WithPhase(deep, "process-startup");

        Assert.Equal("launch-request", Phase(deep));
        Assert.Equal("host-state", Category(deep));
    }

    [Fact]
    public void StartupDiagnostic_CleanupWrapperNeverDisclosesItsMessages()
    {
        var wrapper = StartupCleanupException(
            new System.ComponentModel.Win32Exception(2, "cannot open C:\\Users\\operator\\secret.dll"),
            new IOException("staging at /home/operator/secret remained"));
        WithPhase(wrapper, "process-startup");

        var line = Describe(wrapper);
        foreach (var forbidden in new[] { "secret", "operator", "C:\\Users", "/home/" })
            Assert.DoesNotContain(forbidden, line, StringComparison.Ordinal);
        Assert.Contains("phase: process-startup", line, StringComparison.Ordinal);
        Assert.Contains("error: Win32Exception", line, StringComparison.Ordinal);
    }

    [Fact]
    public void StartupDiagnostic_NeverCarriesTheExceptionMessageOrItsContent()
    {
        var failure = WithPhase(new InvalidDataException(
            "cannot open C:\\Users\\operator\\secret-project\\demo.dll for user alice"), "set-breakpoints");

        var line = Describe(failure);

        foreach (var forbidden in new[] { "secret-project", "alice", "C:\\Users", "cannot open" })
            Assert.DoesNotContain(forbidden, line, StringComparison.Ordinal);
        Assert.Contains("phase: set-breakpoints", line, StringComparison.Ordinal);
    }

    [Fact]
    public void StartupDiagnostic_ReportsTheFrameCauseBehindTheReaderFailureWrapper()
    {
        // The session surfaces a dead reader as IOException; the mechanism that killed it
        // (a malformed frame) must win so framing and channel failure stay distinguishable.
        var malformedFrame = WithPhase(
            new IOException("The debugger DAP reader is no longer available.",
                new InvalidDataException("DAP Content-Length header is required.")),
            "initialized-event");
        var closedStream = WithPhase(
            new IOException("The debugger DAP reader is no longer available.",
                new EndOfStreamException("The debugger closed its DAP output stream.")),
            "initialized-event");

        Assert.Equal("dap-protocol-shape", Category(malformedFrame));
        Assert.Equal("channel-processing", Category(closedStream));
    }

    [Fact]
    public void StartupDiagnostic_LeavesAnUnrecognisedCauseUnclassified()
    {
        var failure = WithPhase(new NotSupportedException("unexpected"), "launch-response");

        Assert.Equal("unclassified", Category(failure));
    }

    private static string Describe(Exception failure)
    {
        var describe = DiagnosticType().GetMethod("Describe", BindingFlags.Static | BindingFlags.NonPublic);
        Assert.NotNull(describe);
        return Assert.IsType<string>(describe!.Invoke(null, [failure]));
    }

    private static string Category(Exception failure) =>
        Assert.IsType<string>(DiagnosticType()
            .GetMethod("Category", BindingFlags.Static | BindingFlags.NonPublic)!.Invoke(null, [failure]));

    private static string Phase(Exception failure) =>
        Assert.IsType<string>(DiagnosticType()
            .GetMethod("Phase", BindingFlags.Static | BindingFlags.NonPublic)!.Invoke(null, [failure]));

    private static Exception WithPhase(Exception failure, string? phase)
    {
        if (phase is not null) failure.Data[DiagnosticKey("PhaseKey")] = phase;
        return failure;
    }

    private static Exception Refusal(string command, uint? code = null) =>
        Assert.IsAssignableFrom<Exception>(DiagnosticType()
            .GetMethod("Refusal", BindingFlags.Static | BindingFlags.NonPublic | BindingFlags.Public)!
            .Invoke(null, [command, code]));

    [Theory]
    [InlineData("Failed command 'configurationDone' : 0x80004005", 0x80004005L)]
    [InlineData("Failed command 'initialize' : 0x80004005", -1L)]
    [InlineData("Failed command 'configurationDone' : 0x80004005 private text", -1L)]
    [InlineData("private-target.dll", -1L)]
    public void RefusalCodeOnlyAcceptsTheStockMessageForThisCommand(string text, long expected)
    {
        var method = DiagnosticType().GetMethod("StockRefusalCode", BindingFlags.Static | BindingFlags.NonPublic)!;
        var code = (uint?)method.Invoke(null, ["configurationDone", JsonSerializer.SerializeToElement(new { message = text })]);
        Assert.Equal(expected, code.HasValue ? (long)code.Value : -1L);
    }

    [Fact]
    public void LegacyRefusal_ReportsTheStockConfigurationRefusalWithItsCode()
    {
        var refused = Refusal("configurationDone", 0x80004005);

        Assert.Equal("Configuration failed: Failed command 'configurationDone' : 0x80004005",
            LegacyRefusal(refused, cleanupConfirmed: true));
    }

    [Fact]
    public void LegacyRefusal_PreservesTheStockLaunchErrorNumberAndSpelling()
    {
        var type = DiagnosticType();
        var message = JsonSerializer.SerializeToElement(new { message = "Failed command 'launch' : 0x8007000b" });
        var code = (uint?)type.GetMethod("StockRefusalCode", BindingFlags.NonPublic | BindingFlags.Static)!.Invoke(null, ["launch", message]);
        Assert.Equal(0x8007000bu, code);
        var exception = (Exception)type.GetMethod("LaunchRefusal", BindingFlags.NonPublic | BindingFlags.Static)!.Invoke(null, [code])!;
        Assert.Equal("Launch failed: Failed command 'launch' : 0x8007000b", LegacyRefusal(exception, cleanupConfirmed: true));
    }

    [Fact]
    public void LegacyRefusal_ReportsARefusedLaunchWithoutInventingAStockCode()
    {
        var refused = WithPhase(ProductException("DapLaunchRefusedException"), "launch-response");

        Assert.Equal("Launch failed: the debugger refused the launch request during startup.",
            LegacyRefusal(refused, cleanupConfirmed: true));
    }

    [Fact]
    public void LegacyRefusal_KeepsAnUnconfirmedCleanupUncertain()
    {
        var refused = Refusal("configurationDone", 0x80004005);

        var text = LegacyRefusal(refused, cleanupConfirmed: false)!;

        Assert.Equal("Configuration failed: Failed command 'configurationDone' : 0x80004005 " +
            "Cleanup of the failed session is unconfirmed.", text);
        Assert.DoesNotContain("was cleaned up", text, StringComparison.Ordinal);
    }

    [Fact]
    public void LegacyRefusal_OnlyCoversAnExplicitRefusalAndNotAMalformedSuccessFlag()
    {
        // No production refusal marker: the response shape could not be decoded, which is
        // a protocol fault rather than an adapter refusing the request.
        var malformed = WithPhase(new InvalidDataException(
            "DAP request 'configurationDone' response has no boolean success flag."), "configuration-done");
        // A recognised refusal outside the two startup requests the legacy message names.
        var breakpointRefusal = WithPhase(Refusal("setHotReload", null), "set-hot-reload");
        var unrecorded = ProductException("DapLaunchRefusedException");
        // A startup cleanup wrapper carries the refusal beside its own failure.
        var wrapped = StartupCleanupException(Refusal("configurationDone", null), new IOException("drain failed"));

        Assert.Null(LegacyRefusal(malformed, cleanupConfirmed: true));
        Assert.Null(LegacyRefusal(breakpointRefusal, cleanupConfirmed: true));
        Assert.Null(LegacyRefusal(unrecorded, cleanupConfirmed: true));
        Assert.Null(LegacyRefusal(wrapped, cleanupConfirmed: true));
    }

    [Fact]
    public void LegacyRefusal_NeverEchoesAnAdapterMessageItDoesNotRecognise()
    {
        var refused = WithCustomMessage(Assert.IsType<InvalidDataException>(Refusal("configurationDone", null)),
            "Failed command 'configurationDone' : 0x80004005 for C:\\Users\\operator\\secret-target.dll");

        var text = LegacyRefusal(refused, cleanupConfirmed: true);

        Assert.Equal("Configuration failed: the debugger refused the configurationDone request during startup.", text);
        foreach (var forbidden in new[] { "secret-target", "operator", "C:\\Users" })
            Assert.DoesNotContain(forbidden, text!, StringComparison.Ordinal);
    }

    [Fact]
    public void BreakpointFailureWrapper_KeepsItsUnderlyingCauseForCategory()
    {
        // ConfigureBreakpointsAsync and the function-breakpoint startup branch now carry
        // the original exception into this wrapper. The category must then follow the
        // mechanism: a missing setBreakpoints response is a timeout, a dead stream is a
        // channel fault, and only a decoded-but-wrong result is a protocol-shape verdict.
        var timeout = new TimeoutException("no response");
        var channel = new IOException("stream closed");
        var shape = new InvalidDataException("result count is invalid");
        var timedOut = WithPhase(BreakpointsException(isRefused: false, timeout), "set-breakpoints");
        var deadChannel = WithPhase(BreakpointsException(isRefused: false, channel), "set-function-breakpoints");
        var malformed = WithPhase(BreakpointsException(isRefused: false, shape), "set-breakpoints");

        Assert.Same(timeout, timedOut.InnerException);
        Assert.Same(channel, deadChannel.InnerException);
        Assert.Equal("timeout-or-cancellation", Category(timedOut));
        Assert.Equal("channel-processing", Category(deadChannel));
        Assert.Equal("dap-protocol-shape", Category(malformed));
        // The refused branch is constructed without a cause and keeps its own category.
        Assert.Equal("dap-refused", Category(WithPhase(BreakpointsException(isRefused: true), "set-breakpoints")));
    }

    private static Exception BreakpointsException(bool isRefused, Exception? cause = null)
    {
        var type = DiagnosticType().Assembly.GetType(
            "NetCoreDbg.Mcp.Stateless.DebugAdapter.DapBreakpointsException", throwOnError: true)!;
        return Assert.IsAssignableFrom<Exception>(Activator.CreateInstance(type,
            BindingFlags.Instance | BindingFlags.NonPublic | BindingFlags.Public, binder: null,
            args: [isRefused, cause], culture: null));
    }

    private static string? LegacyRefusal(Exception failure, bool cleanupConfirmed)
    {
        var method = DiagnosticType().GetMethod("LegacyRefusal", BindingFlags.Static | BindingFlags.NonPublic);
        Assert.NotNull(method);
        return method!.Invoke(null, [failure, cleanupConfirmed]) as string;
    }

    // The refusal constructor writes a fixed production message; a rebuilt exception makes
    // the same type carry adapter text, which is what the wording must never repeat.
    private static InvalidDataException WithCustomMessage(InvalidDataException failure, string message)
    {
        var replacement = new InvalidDataException(message, failure.InnerException);
        foreach (System.Collections.DictionaryEntry entry in failure.Data) replacement.Data[entry.Key] = entry.Value;
        return replacement;
    }

    private static object DiagnosticKey(string name)
    {
        var field = DiagnosticType().GetField(name, BindingFlags.Static | BindingFlags.NonPublic | BindingFlags.Public);
        Assert.NotNull(field);
        return field!.GetValue(null)!;
    }

    private static Exception ProductException(string name) =>
        Assert.IsAssignableFrom<Exception>(Activator.CreateInstance(
            DiagnosticType().Assembly.GetType($"NetCoreDbg.Mcp.Stateless.DebugAdapter.{name}", throwOnError: true)!,
            nonPublic: true));

    private static AggregateException StartupCleanupException(Exception startupFailure, Exception cleanupFailure)
    {
        var type = DiagnosticType().Assembly.GetType(
            "NetCoreDbg.Mcp.Stateless.DebugAdapter.DapStartupCleanupException", throwOnError: true)!;
        var constructor = type.GetConstructors(BindingFlags.Instance | BindingFlags.NonPublic | BindingFlags.Public)
            .Single(candidate => candidate.GetParameters().Length >= 2
                && candidate.GetParameters()[0].ParameterType == typeof(Exception));
        return Assert.IsAssignableFrom<AggregateException>(constructor.Invoke([startupFailure, cleanupFailure, null]));
    }

    private static Type DiagnosticType() =>
        Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
            Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"))
            .GetType("NetCoreDbg.Mcp.Stateless.NativeStartupDiagnostic", throwOnError: true)!;

    private static int Occurrences(string text, string fragment)
    {
        var count = 0;
        for (var index = text.IndexOf(fragment, StringComparison.Ordinal); index >= 0;
             index = text.IndexOf(fragment, index + fragment.Length, StringComparison.Ordinal))
            count++;
        return count;
    }

    private static ILoggerProvider ProviderByPath(string? configured, string path, TextWriter stderr) =>
        CreateProvider([typeof(string), typeof(string), typeof(TextWriter)], [configured, path, stderr]);

    private static ILoggerProvider ProviderByWriter(string? configured, StreamWriter? writer, TextWriter stderr) =>
        CreateProvider([typeof(string), typeof(StreamWriter), typeof(TextWriter)], [configured, writer, stderr]);

    private static ILoggerProvider CreateProvider(Type[] signature, object?[] arguments)
    {
        var constructor = ProviderType().GetConstructor(BindingFlags.Instance | BindingFlags.NonPublic, binder: null,
            types: signature, modifiers: null);
        Assert.NotNull(constructor);
        return (ILoggerProvider)constructor!.Invoke(arguments);
    }

    private static Type ProviderType() =>
        Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
            Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"))
            .GetType("NetCoreDbg.Mcp.Stateless.NativeLegacyLogging", throwOnError: true)!;

    private static Type RegistryType() =>
        Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
            Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"))
            .GetType("NetCoreDbg.Mcp.Stateless.Program+DebugSessionRegistry", throwOnError: true)!;

    /// <summary>A destination that fails every write the way a full file system does.</summary>
    private sealed class FullDiskStream : Stream
    {
        internal int WriteAttempts { get; private set; }
        internal bool Failing { get; set; }
        internal bool Disposed { get; private set; }

        public override void Write(byte[] buffer, int offset, int count)
        {
            if (!Failing) return;
            WriteAttempts++;
            throw new IOException("controlled full disk");
        }

        public override void Write(ReadOnlySpan<byte> buffer)
        {
            if (!Failing) return;
            WriteAttempts++;
            throw new IOException("controlled full disk");
        }

        public override void Flush()
        {
            if (!Failing) return;
            throw new IOException("controlled full disk");
        }

        protected override void Dispose(bool disposing)
        {
            if (disposing) Disposed = true;
            base.Dispose(disposing);
        }

        public override bool CanRead => false;
        public override bool CanSeek => false;
        public override bool CanWrite => true;
        public override long Length => throw new NotSupportedException();
        public override long Position { get => 0; set => throw new NotSupportedException(); }
        public override int Read(byte[] buffer, int offset, int count) => throw new NotSupportedException();
        public override long Seek(long offset, SeekOrigin origin) => throw new NotSupportedException();
        public override void SetLength(long value) => throw new NotSupportedException();
    }
}
