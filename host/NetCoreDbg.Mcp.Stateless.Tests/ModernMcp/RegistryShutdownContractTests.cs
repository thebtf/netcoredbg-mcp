using System.Diagnostics;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Runtime.Loader;
using System.Security.Cryptography;
using System.Text.Json;
using System.Text.Json.Nodes;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Hosting;
using Microsoft.Win32.SafeHandles;
using ModelContextProtocol.Client;
using ModelContextProtocol.Protocol;
using ModelContextProtocol.Server;
using NetCoreDbg.Mcp.Host.Tests;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.ModernMcp;

[Collection(NetCoreDbgSessionProcessCollection.Name)]
[Trait("Coverage", "Exclude")]
public sealed class RegistryShutdownContractTests
{
    private static readonly TimeSpan ObservationTimeout = TimeSpan.FromSeconds(5);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern SafeProcessHandle OpenProcess(uint access, [MarshalAs(UnmanagedType.Bool)] bool inherit, uint pid);

    [DllImport("kernel32.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool GetProcessTimes(SafeProcessHandle process, out long creation, out long exit, out long kernel, out long user);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern uint WaitForSingleObject(SafeProcessHandle process, uint milliseconds);

    [DllImport("kernel32.dll")]
    private static extern IntPtr GetCurrentProcess();

    [DllImport("kernel32.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool DuplicateHandle(IntPtr sourceProcess, IntPtr sourceHandle, IntPtr targetProcess,
        out IntPtr targetHandle, uint access, [MarshalAs(UnmanagedType.Bool)] bool inherit, uint options);

    [DllImport("kernelbase.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool CompareObjectHandles(IntPtr first, IntPtr second);

    [DllImport("kernel32.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool QueryInformationJobObject(SafeFileHandle job, int informationClass,
        out JobAccounting information, uint length, IntPtr returnLength);

    [StructLayout(LayoutKind.Sequential)]
    private struct JobAccounting
    {
        public long TotalUserTime;
        public long TotalKernelTime;
        public long ThisPeriodTotalUserTime;
        public long ThisPeriodTotalKernelTime;
        public uint TotalPageFaultCount;
        public uint TotalProcesses;
        public uint ActiveProcesses;
        public uint TotalTerminatedProcesses;
    }

    [DllImport("kernel32.dll", EntryPoint = "TerminateProcess", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool TerminateOwnedWitness(SafeProcessHandle process, uint exitCode);

    [DllImport("libc", EntryPoint = "syscall", SetLastError = true)]
    private static extern nint OpenPidfd(nint syscall, int pid, uint flags);

    [DllImport("libc", EntryPoint = "poll", SetLastError = true)]
    private static extern int Poll(ref PollDescriptor descriptor, nuint count, int timeoutMs);

    [StructLayout(LayoutKind.Sequential)]
    private struct PollDescriptor
    {
        public int FileDescriptor;
        public short Events;
        public short ReturnedEvents;
    }

    private static SafeFileHandle OpenLinuxControlledWitness(int pid, long? expectedStartTicks)
    {
        const int pidfdOpenSyscall = 434;
        var descriptor = OpenPidfd(pidfdOpenSyscall, pid, 0);
        Assert.True(descriptor >= 0, $"pidfd_open failed: {Marshal.GetLastWin32Error()}");
        var handle = new SafeFileHandle(descriptor, ownsHandle: true);
        try
        {
            // The pidfd must still be live after the stat read so that PID reuse cannot swap the witness.
            Assert.Equal(Assert.IsType<long>(expectedStartTicks), ControlledLinuxBirth.Read(pid));
            Assert.False(PollLinuxExit(handle, 0));
            return handle;
        }
        catch
        {
            handle.Dispose();
            throw;
        }
    }

    private static bool PollLinuxExit(SafeFileHandle handle, int timeoutMs)
    {
        const short pollIn = 1;
        const short pollHangup = 16;
        const short exitEvents = pollIn | pollHangup;
        var descriptor = new PollDescriptor { FileDescriptor = handle.DangerousGetHandle().ToInt32(), Events = pollIn };
        var result = Poll(ref descriptor, 1, timeoutMs);
        Assert.True(result >= 0, $"pidfd poll failed: {Marshal.GetLastWin32Error()}");
        if (result == 0) return false;
        Assert.True(descriptor.ReturnedEvents != 0 && (descriptor.ReturnedEvents & ~exitEvents) == 0,
            $"Unexpected pidfd events: {descriptor.ReturnedEvents}");
        return true;
    }

    private static SafeProcessHandle OpenControlledWitness(int pid, long? expectedStartTicks)
    {
        var handle = OpenProcess(0x00101000, false, checked((uint)pid));
        try
        {
            Assert.False(handle.IsInvalid);
            Assert.True(GetProcessTimes(handle, out var creation, out _, out _, out _));
            Assert.Equal(Assert.IsType<long>(expectedStartTicks), DateTime.FromFileTimeUtc(creation).Ticks);
            return handle;
        }
        catch
        {
            handle.Dispose();
            throw;
        }
    }

    [Fact]
    public async Task LegacyApplyCodeChange_RefusedDeltaReturnsUnknownAndRetainsSourceAndBackup()
    {
        if (!OperatingSystem.IsWindows()) return;
        var scratch = ModernMcpScratchDirectory.Create();
        RegistryHostHarness? harness = null;
        Task<CallToolResult>? apply = null;
        SemaphoreSlim? admission = null;
        string? deltaDirectory = null;
        try
        {
            var originalProject = Path.Combine(RepositoryLayout.Root, "tests", "fixtures", "NativePauseApp");
            var originalModule = TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
                Path.Combine("tests", "fixtures", "NativePauseApp"), "NativePauseApp");
            var project = Path.Combine(scratch, "project");
            Directory.CreateDirectory(project);
            foreach (var name in new[] { "NativePauseApp.csproj", "Program.cs" })
                File.Copy(Path.Combine(originalProject, name), Path.Combine(project, name));
            var artifacts = RepositoryLayout.OutputRoot("NETCOREDBG_MCP_TEST_ARTIFACTS_PATH");
            var outputDirectory = Path.GetDirectoryName(originalModule)!;
            var configuration = artifacts is null ? Directory.GetParent(outputDirectory)!.Name : "Debug";
            var framework = artifacts is null ? Path.GetFileName(outputDirectory) : "net8.0";
            var module = Path.Combine(project, "bin", configuration, framework, "NativePauseApp.dll");
            Directory.CreateDirectory(Path.GetDirectoryName(module)!);
            File.Copy(originalModule, module);
            File.Copy(Path.ChangeExtension(originalModule, ".pdb"), Path.ChangeExtension(module, ".pdb"));
            var generated = Path.Combine("obj", configuration, framework);
            var originalGenerated = artifacts is null
                ? Path.Combine(originalProject, generated)
                : Path.Combine(artifacts, "obj", "NativePauseApp", Path.GetFileName(outputDirectory));
            var copiedGenerated = Path.Combine(project, generated);
            Directory.CreateDirectory(copiedGenerated);
            foreach (var file in Directory.EnumerateFiles(originalGenerated, "*.cs"))
                File.Copy(file, Path.Combine(copiedGenerated, Path.GetFileName(file)));
            var source = Path.Combine(project, "Program.cs");
            var originalBytes = await File.ReadAllBytesAsync(source);
            var originalText = await File.ReadAllTextAsync(source);
            var lines = originalText.Replace("\r\n", "\n", StringComparison.Ordinal).Split('\n');
            var line = Array.FindIndex(lines, text => text.Contains("iteration = unchecked(iteration + 1);", StringComparison.Ordinal)) + 1;
            Assert.True(line > 0);
            var script = new JsonObject
            {
                ["applyDeltasRefused"] = true,
                ["launch"] = new JsonArray(new JsonObject
                {
                    ["event"] = "module",
                    ["body"] = new JsonObject
                    {
                        ["reason"] = "new",
                        ["module"] = new JsonObject
                        {
                            ["id"] = 1,
                            ["name"] = "NativePauseApp.dll",
                            ["path"] = module,
                        }
                    },
                }),
            };
            harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(LifecycleMode: "all-stop"),
                outputScript: script, debuggerPathFactory: directory =>
                {
                    var fixture = TestOutputPathResolver.ResolveProcess(RepositoryLayout.ControlledAdapterDirectory, "ControlledDapAdapter");
                    Assert.Empty(fixture.Arguments);
                    var copy = Path.Combine(directory, "adapter");
                    Directory.CreateDirectory(copy);
                    foreach (var file in Directory.EnumerateFiles(Path.GetDirectoryName(fixture.Command)!))
                        File.Copy(file, Path.Combine(copy, Path.GetFileName(file)));
                    File.WriteAllBytes(Path.Combine(copy, "ncdbhook.dll"), []);
                    return Path.Combine(copy, Path.GetFileName(fixture.Command));
                });
            harness.SetProjectRoot(project);
            harness.EnableLegacyCompat();
            const string owner = "enc-refusal-owner";
            var started = Content(await harness.CallLegacyWithMetaAsync("start_debug", new JsonObject
            {
                ["program"] = module,
                ["pre_build"] = false,
            }, "enc-refusal-start", owner).WaitAsync(TimeSpan.FromSeconds(20)));
            Assert.True(started["data"]?["success"]?.GetValue<bool>(), started["error"]?.GetValue<string>());
            using (var stoppedDeadline = new CancellationTokenSource(TimeSpan.FromSeconds(10)))
            {
                while (true)
                {
                    var state = Content(await harness.CallLegacyWithMetaAsync("get_debug_state", new JsonObject(), "enc-refusal-state", owner).WaitAsync(stoppedDeadline.Token));
                    if (state["state"]?.GetValue<string>() == "stopped") break;
                    await Task.Delay(20, stoppedDeadline.Token);
                }
            }
            admission = harness.LegacySessionAdmissionGate;
            var arguments = new JsonObject
            {
                ["file"] = source,
                ["edits"] = new JsonArray(new JsonObject
                {
                    ["start_line"] = line,
                    ["end_line"] = line,
                    ["new_text"] = "            iteration = unchecked(iteration + 100);"
                }),
            };
            apply = Task.Run(() => harness.CallLegacyWithMetaAsync("apply_code_change", arguments, "enc-refusal-apply", owner));
            var completed = await Task.WhenAny(apply, Task.Delay(TimeSpan.FromSeconds(60))) == apply;
            if (!completed)
            {
                var transcript = await harness.Fixture.ReadTranscriptAsync();
                var sent = transcript.SingleOrDefault(item => item.Kind == "request" && item.Command == "applyDeltas");
                if (sent?.RawPayload is { } raw)
                    deltaDirectory = Path.GetDirectoryName(JsonNode.Parse(raw)?["arguments"]?["metadataPath"]?.GetValue<string>());
                if (transcript.Any(item => item.Kind == "apply-deltas-refused") && admission.CurrentCount == 0)
                    admission.Release();
                await Record.ExceptionAsync(async () => await apply.WaitAsync(TimeSpan.FromSeconds(20)));
                Assert.Fail("apply_code_change did not return within the deadline after the controlled refusal.");
            }
            var response = Content(await apply);
            var transcriptAfter = await harness.Fixture.ReadTranscriptAsync();
            var request = Assert.Single(transcriptAfter, item => item.Kind == "request" && item.Command == "applyDeltas");
            Assert.Single(transcriptAfter, item => item.Kind == "apply-deltas-refused");
            var payload = JsonNode.Parse(Assert.IsType<string>(request.RawPayload))!;
            deltaDirectory = Path.GetDirectoryName(Assert.IsType<string>(payload["arguments"]?["metadataPath"]?.GetValue<string>()));
            var error = Assert.IsType<string>(response["error"]?.GetValue<string>());
            Assert.Contains("outcome is unknown", error, StringComparison.OrdinalIgnoreCase);
            var backup = Assert.Single(Directory.EnumerateFiles(project, "Program.cs.*.enc-backup"));
            Assert.Contains(backup, error, StringComparison.OrdinalIgnoreCase);
            Assert.Equal(originalBytes, await File.ReadAllBytesAsync(backup));
            Assert.Contains("iteration = unchecked(iteration + 100);", await File.ReadAllTextAsync(source));
            var cleanup = Content(await harness.CallLegacyWithMetaAsync("stop_debug", new JsonObject(), "enc-refusal-stop", owner).WaitAsync(TimeSpan.FromSeconds(20)));
            Assert.True(cleanup["data"]?["success"]?.GetValue<bool>(), cleanup["error"]?.GetValue<string>());
        }
        finally
        {
            if (harness is not null)
                await Task.Run(async () => await harness.DisposeAsync()).WaitAsync(TimeSpan.FromSeconds(30));
            if (deltaDirectory is not null && Directory.Exists(deltaDirectory))
            {
                var directory = new DirectoryInfo(deltaDirectory);
                Assert.Equal(Path.TrimEndingDirectorySeparator(Path.GetFullPath(Path.GetTempPath())),
                    Path.TrimEndingDirectorySeparator(directory.Parent!.FullName), ignoreCase: OperatingSystem.IsWindows());
                Assert.StartsWith("netcoredbg-mcp-enc-", directory.Name, StringComparison.Ordinal);
                Assert.False((directory.Attributes & FileAttributes.ReparsePoint) != 0);
                directory.Delete(recursive: true);
            }
            await ModernMcpScratchDirectory.DeleteAsync(scratch);
        }
    }

    [Fact]
    public async Task LegacyLaunchCompatibility_InspectsWithoutClaimingAShimSwap()
    {
        if (!OperatingSystem.IsWindows()) return;
        var versionedAssembly = typeof(RegistryShutdownContractTests).Assembly.Location;
        var activeMajor = FileVersionInfo.GetVersionInfo(versionedAssembly).FileMajorPart;
        var targetMajor = activeMajor == 8 ? 9 : 8;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(), debuggerPathFactory: scratch =>
        {
            var shim = Path.Combine(scratch, "dbgshim.dll");
            var bytes = File.ReadAllBytes(versionedAssembly);
            var fileVersion = Assert.IsType<string>(FileVersionInfo.GetVersionInfo(versionedAssembly).FileVersion);
            var original = System.Text.Encoding.Unicode.GetBytes(fileVersion + "\0");
            var replacement = System.Text.Encoding.Unicode.GetBytes(fileVersion.Replace('.', ',') + "\0");
            Assert.NotEqual(original, replacement);
            var replacements = 0;
            for (var offset = 0; offset <= bytes.Length - original.Length;)
            {
                var index = bytes.AsSpan(offset).IndexOf(original);
                if (index < 0) break;
                replacement.CopyTo(bytes.AsSpan(offset + index));
                offset += index + original.Length;
                replacements++;
            }
            Assert.True(replacements > 0);
            File.WriteAllBytes(shim, bytes);
            Assert.Contains(',', FileVersionInfo.GetVersionInfo(shim).FileVersion!);
            File.WriteAllBytes(Path.Combine(scratch, "debugger.exe"), []);
            return Path.Combine(scratch, "debugger.exe");
        });
        harness.EnableLegacyCompat();
        var runtimeConfig = Path.ChangeExtension(harness.ProgramPath, ".runtimeconfig.json");
        await File.WriteAllTextAsync(runtimeConfig, JsonSerializer.Serialize(new { runtimeOptions = new { framework = new { name = "Microsoft.NETCore.App", version = $"{targetMajor}.0.0" } } }));
        var originalProgram = await File.ReadAllBytesAsync(harness.ProgramPath);
        var originalConfig = await File.ReadAllBytesAsync(runtimeConfig);

        var response = Content(await harness.CallLegacyAsync("inspect_debug_launch_compatibility",
            new JsonObject { ["program"] = harness.ProgramPath }, "launch-compatibility"));

        Assert.Null(response["error"]);
        Assert.Equal("idle", response["state"]?.GetValue<string>());
        var data = Assert.IsType<JsonObject>(response["data"]);
        Assert.Equal(harness.ProgramPath, data["program"]?.GetValue<string>());
        Assert.Equal("known", data["targetRuntime"]?["status"]?.GetValue<string>());
        Assert.Equal(targetMajor, data["targetRuntime"]?["major"]?.GetValue<int>());
        Assert.Equal("known", data["activeDbgshim"]?["status"]?.GetValue<string>());
        Assert.Equal(activeMajor, data["activeDbgshim"]?["major"]?.GetValue<int>());
        // A major mismatch with no cached candidate for the target is a proven block, not a
        // shrug: no peer runs .NET N on an (N+1).x shim. The verdict must follow the reported
        // evidence rather than a fixed string, because the cache belongs to the real home.
        var candidateStatus = data["cachedCandidate"]?["status"]?.GetValue<string>();
        var candidateSelected = data["cachedCandidate"]?["path"]?.GetValue<string>() is not null;
        var verdict = data["verdict"]?.GetValue<string>();
        if (candidateStatus is "missing" or "no_match" && !candidateSelected)
        {
            Assert.Equal("blocked_no_matching_shim", verdict);
            Assert.False(data["compatible"]?.GetValue<bool>());
            Assert.Contains("No cached dbgshim matches", data["warning"]?.GetValue<string>());
        }
        else
        {
            // A selected candidate cannot be promised as a swap by this peer: it never
            // replaces the shared debugger copy, so the verdict stays unknown and warns.
            Assert.Equal("unknown", verdict);
            Assert.Null(data["compatible"]);
            Assert.Contains("does not replace the shared debugger copy", data["warning"]?.GetValue<string>());
        }
        Assert.False(data["willMutateSharedDebugger"]?.GetValue<bool>());
        Assert.False(data["mutationPerformed"]?.GetValue<bool>());
        Assert.NotEqual("compatible_after_swap", data["verdict"]?.GetValue<string>());
        Assert.Equal(originalProgram, await File.ReadAllBytesAsync(harness.ProgramPath));
        Assert.Equal(originalConfig, await File.ReadAllBytesAsync(runtimeConfig));
        await File.WriteAllTextAsync(runtimeConfig, JsonSerializer.Serialize(new { runtimeOptions = new { framework = new { name = "Microsoft.NETCore.App", version = $"{activeMajor}.0.0" } } }));
        var matching = Content(await harness.CallLegacyAsync("inspect_debug_launch_compatibility",
            new JsonObject { ["program"] = harness.ProgramPath }, "launch-compatibility-matching"));
        Assert.Equal("compatible", matching["data"]?["verdict"]?.GetValue<string>());
        Assert.True(matching["data"]?["compatible"]?.GetValue<bool>());
        Assert.Contains("loaded shim", matching["data"]?["warning"]?.GetValue<string>());

        await File.WriteAllTextAsync(runtimeConfig, "{invalid");
        var malformed = Content(await harness.CallLegacyAsync("inspect_debug_launch_compatibility",
            new JsonObject { ["program"] = harness.ProgramPath }, "launch-compatibility-malformed"));
        Assert.Equal("malformed", malformed["data"]?["targetRuntime"]?["status"]?.GetValue<string>());
        Assert.Equal("unknown", malformed["data"]?["verdict"]?.GetValue<string>());
        Assert.Null(malformed["data"]?["compatible"]);
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    [Fact]
    public async Task LegacyLaunchCompatibility_DoesNotBindPathOnlyDebuggerToAnotherExecutable()
    {
        if (!OperatingSystem.IsWindows()) return;
        var previousPath = Environment.GetEnvironmentVariable("PATH");
        var versionedAssembly = typeof(RegistryShutdownContractTests).Assembly.Location;
        var activeMajor = FileVersionInfo.GetVersionInfo(versionedAssembly).FileMajorPart;
        try
        {
            await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(), debuggerPathFactory: scratch =>
            {
                var searchDirectory = Path.Combine(scratch, "path-only-debugger");
                Directory.CreateDirectory(searchDirectory);
                File.WriteAllBytes(Path.Combine(searchDirectory, "decoy-debugger.exe"), []);
                File.Copy(versionedAssembly, Path.Combine(searchDirectory, "dbgshim.dll"));
                Environment.SetEnvironmentVariable("PATH", searchDirectory + Path.PathSeparator + previousPath);
                return "decoy-debugger";
            });
            harness.EnableLegacyCompat();
            var runtimeConfig = Path.ChangeExtension(harness.ProgramPath, ".runtimeconfig.json");
            await File.WriteAllTextAsync(runtimeConfig, JsonSerializer.Serialize(new { runtimeOptions = new { framework = new { name = "Microsoft.NETCore.App", version = $"{activeMajor}.0.0" } } }));

            var response = Content(await harness.CallLegacyAsync("inspect_debug_launch_compatibility",
                new JsonObject { ["program"] = harness.ProgramPath }, "launch-compatibility-path"));
            var data = Assert.IsType<JsonObject>(response["data"]);
            Assert.Equal("unavailable", data["activeDbgshim"]?["status"]?.GetValue<string>());
            Assert.Null(data["activeDbgshim"]?["path"]);
            Assert.Equal("unknown", data["verdict"]?.GetValue<string>());
            Assert.Null(data["compatible"]);
            Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
        }
        finally { Environment.SetEnvironmentVariable("PATH", previousPath); }
    }

    [Fact]
    public async Task LegacyLaunchCompatibility_ResolvesExecutableToManagedAssembly()
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var executable = Path.ChangeExtension(harness.ProgramPath, ".exe");
        await File.WriteAllBytesAsync(executable, []);
        await File.WriteAllTextAsync(Path.ChangeExtension(executable, ".runtimeconfig.json"), """{"runtimeOptions":{"framework":{"name":"Microsoft.NETCore.App","version":"8.0.0"}}}""");

        var response = Content(await harness.CallLegacyAsync("inspect_debug_launch_compatibility",
            new JsonObject { ["program"] = executable }, "launch-compatibility-exe"));
        Assert.Equal(harness.ProgramPath, response["data"]?["program"]?.GetValue<string>());
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    [Theory]
    [InlineData(null)]
    [InlineData("false")]
    [InlineData("true")]
    public async Task LegacyStartDebug_StealthModeStaysInLegacyProfileAcrossRestart(string? option)
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var start = new JsonObject { ["program"] = harness.ProgramPath, ["pre_build"] = false };
        if (option is not null) start["stealth_mode"] = JsonNode.Parse(option);

        const string owner = "stealth-owner";
        var launched = Content(await harness.CallLegacyWithMetaAsync("start_debug", start, "stealth-start", owner).WaitAsync(ObservationTimeout));
        Assert.True(launched["data"]?["success"]?.GetValue<bool>());
        var overlap = Content(await harness.CallLegacyWithMetaAsync("start_debug", start, "stealth-overlap", owner));
        Assert.Contains("already active", (string?)overlap["error"]);
        var foreignHover = Content(await harness.CallLegacyWithMetaAsync("ui_hover", new JsonObject(), "foreign-hover", "different-owner"));
        Assert.Contains("owned by another agent", (string?)foreignHover["error"]);
        var front = Content(await harness.CallLegacyWithMetaAsync("ui_bring_to_front", new JsonObject(), "stealth-front-unobserved", owner));
        Assert.NotEqual(true, (bool?)front["data"]?["activated"]);
        var hover = Content(await harness.CallLegacyWithMetaAsync("ui_hover", new JsonObject { ["automation_id"] = "NeverLookup" }, "stealth-hover", owner));
        var isEffectiveStealth = OperatingSystem.IsWindows() && option == "true";
        void VerifyHover(JsonObject result)
        {
            if (isEffectiveStealth) Assert.Contains("call ui_bring_to_front", (string?)result["error"]);
            else Assert.Equal("BLOCKED", (string?)result["data"]?["status"]);
        }
        VerifyHover(hover);
        var restarted = Content(await harness.CallLegacyWithMetaAsync("restart_debug", new JsonObject { ["rebuild"] = false }, "stealth-restart", owner).WaitAsync(ObservationTimeout));
        Assert.Null(restarted["error"]);
        var restartHover = Content(await harness.CallLegacyWithMetaAsync("ui_hover", new JsonObject { ["automation_id"] = "NeverLookup" }, "stealth-restart-hover", owner));
        VerifyHover(restartHover);
        var stopped = Content(await harness.CallLegacyWithMetaAsync("stop_debug", new JsonObject(), "stealth-stop", owner).WaitAsync(ObservationTimeout));
        Assert.Null(stopped["error"]);
        var stoppedHover = Content(await harness.CallLegacyWithMetaAsync("ui_hover", new JsonObject(), "after-stealth-stop", owner));
        Assert.Contains("No debug session", (string?)stoppedHover["error"]);
        var launches = (await harness.Fixture.ReadTranscriptAsync()).Where(entry => entry.Command == "launch").ToArray();
        Assert.Equal(2, launches.Length);
        Assert.All(launches, launch =>
        {
            using var payload = JsonDocument.Parse(Assert.IsType<string>(launch.RawPayload));
            Assert.False(payload.RootElement.GetProperty("arguments").TryGetProperty("stealth_mode", out _));
        });
    }

    [Theory]
    [InlineData("null")]
    [InlineData("1")]
    [InlineData("\"true\"")]
    public async Task LegacyStartDebug_NonBooleanStealthModeDoesNoAdapterWork(string option)
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var response = Content(await harness.CallLegacyAsync("start_debug", new JsonObject
        {
            ["program"] = harness.ProgramPath,
            ["pre_build"] = false,
            ["stealth_mode"] = JsonNode.Parse(option),
        }, "malformed-stealth"));
        Assert.Contains("Invalid stealth_mode", response["error"]?.GetValue<string>());
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task LegacyStartDebug_OptionalMetadataTimeoutOrCancellationDoesNotStrandOwner(bool cancel)
    {
        using var caller = new CancellationTokenSource();
        var clock = new Microsoft.Extensions.Time.Testing.FakeTimeProvider();
        var entered = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var release = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var reads = 0;
        void BlockMetadata()
        {
            Interlocked.Increment(ref reads);
            entered.TrySetResult();
            release.Task.GetAwaiter().GetResult();
        }
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(),
            beforeLaunchMetadata: BlockMetadata, launchMetadataClock: clock);
        harness.EnableLegacyCompat();
        var args = new JsonObject { ["program"] = harness.ProgramPath, ["pre_build"] = false };
        await File.WriteAllTextAsync(Path.ChangeExtension(harness.ProgramPath, ".runtimeconfig.json"),
            """{"runtimeOptions":{"framework":{"name":"Microsoft.WindowsDesktop.App","version":"8.0.0"}}}""");
        try
        {
            var start = harness.CallLegacyAsync("start_debug", args, "metadata-start", caller.Token);
            await entered.Task.WaitAsync(ObservationTimeout);
            var state = Content(await harness.CallLegacyAsync("get_debug_state", new JsonObject(), "metadata-state")
                .WaitAsync(ObservationTimeout));
            Assert.Equal("initializing", (string?)state["state"]);
            Assert.Empty(await harness.Fixture.ReadTranscriptAsync());

            if (cancel)
            {
                caller.Cancel();
                await Assert.ThrowsAnyAsync<OperationCanceledException>(() => start.WaitAsync(ObservationTimeout));
                harness.AssertNoPublishedSessions();
                Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
                var retry = Content(await harness.CallLegacyAsync("start_debug", (JsonObject)args.DeepClone(), "metadata-retry")
                    .WaitAsync(ObservationTimeout));
                AssertMetadataOmitted(retry);
            }
            else
            {
                clock.Advance(TimeSpan.FromSeconds(10));
                AssertMetadataOmitted(Content(await start.WaitAsync(ObservationTimeout)));
            }

            var restart = Content(await harness.CallLegacyAsync("restart_debug", new JsonObject { ["rebuild"] = false }, "metadata-restart")
                .WaitAsync(ObservationTimeout));
            AssertMetadataOmitted(restart);
            Assert.Equal(1, Volatile.Read(ref reads));
            Assert.Equal(2, (await harness.Fixture.ReadTranscriptAsync()).Count(entry => entry.Command == "launch"));
            var stop = Content(await harness.CallLegacyAsync("stop_debug", new JsonObject(), "metadata-stop")
                .WaitAsync(ObservationTimeout));
            Assert.Null(stop["error"]);
        }
        finally
        {
            release.TrySetResult();
        }

        static void AssertMetadataOmitted(JsonObject response)
        {
            Assert.Null(response["error"]);
            var data = Assert.IsType<JsonObject>(response["data"]);
            Assert.True((bool?)data["success"]);
            Assert.True(data.TryGetPropertyValue("app_type", out var appType));
            Assert.Null(appType);
            Assert.False(data.ContainsKey("warning"));
        }
    }

    [Theory]
    [InlineData("stop_debug")]
    [InlineData("restart_debug")]
    public async Task LegacyCompat_StateResource_CancelledRestartAnnouncementPreservesOwnerSession(string followUp)
    {
        const string owner = "restart-owner";
        const string progressToken = "cancelled-restart";
        using var caller = new CancellationTokenSource();
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(20));
        var heldWrite = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var channel = new DuplexChannel();
        var options = new McpServerOptions();
        options.Filters.Message.OutgoingFilters.Add(next => async (context, token) =>
        {
            if (context.JsonRpcMessage is JsonRpcNotification { Method: NotificationMethods.ProgressNotification } report
                && report.Params?["progressToken"]?.GetValue<string>() == progressToken
                && report.Params?["message"]?.GetValue<string>() == "Restarting without rebuild...")
            {
                var pending = heldWrite.Task.WaitAsync(token);
                caller.Cancel();
                await pending;
                return;
            }
            await next(context, token);
        });
        await using var server = McpServer.Create(channel.CreateServerTransport(), options);
        _ = server.RunAsync(deadline.Token);
        await using var client = await McpClient.CreateAsync(channel.CreateClientTransport(), new McpClientOptions
        {
            ProtocolVersion = "2025-11-25",
        }, cancellationToken: deadline.Token);
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(LifecycleMode: "all-stop"));
        harness.EnableLegacyCompat();

        Task<CallToolResult> CallAsync(string tool, JsonObject arguments, string id) =>
            harness.CallLegacyWithMetaAsync(tool, arguments, id, owner, deadline.Token);
        async Task<string?> ReadStateAsync()
        {
            var result = await harness.ReadResourceAsync("debug://state", deadline.Token);
            var text = Assert.IsType<TextResourceContents>(Assert.Single(result.Contents));
            return JsonNode.Parse(text.Text)?["state"]?.GetValue<string>();
        }
        async Task<string[]> ReadLifecycleAsync() => (await harness.Fixture.ReadTranscriptAsync())
            .Where(entry => entry.Kind == "startup" || entry.Kind == "request" && entry.Command is "launch" or "disconnect")
            .Select(entry => entry.Kind == "startup" ? "startup" : entry.Command!).ToArray();

        Assert.True(Content(await CallAsync("start_debug", new JsonObject
        {
            ["program"] = harness.ProgramPath,
            ["pre_build"] = false,
            ["stop_at_entry"] = true,
        }, "start"))["data"]?["success"]?.GetValue<bool>());
        await harness.Fixture.WaitForEventAsync("stopped", deadline.Token);
        _ = await CallAsync("get_threads", new JsonObject(), "original-threads");
        Assert.Equal("stopped", await ReadStateAsync());

        var restartArgs = new JsonObject { ["rebuild"] = false };
        try
        {
            var original = harness.CallLegacyWithMetaAsync("restart_debug", restartArgs, "original-restart", owner,
                caller.Token, (server, progressToken));
            await Assert.ThrowsAnyAsync<OperationCanceledException>(() => original.WaitAsync(ObservationTimeout));
            Assert.True(caller.IsCancellationRequested, "The original caller must be cancelled inside the held announcement.");
        }
        finally { heldWrite.TrySetResult(); }
        Assert.Equal(["startup", "launch"], await ReadLifecycleAsync());
        Assert.Equal("stopped", await ReadStateAsync());

        var restart = followUp == "restart_debug";
        var result = Content(await CallAsync(followUp, restart ? restartArgs : new JsonObject(), "owner-follow-up"));
        Assert.Null(result["error"]);
        Assert.True(result["data"]?["success"]?.GetValue<bool>());
        Assert.Equal(restart ? ["startup", "launch", "disconnect", "startup", "launch"]
            : new[] { "startup", "launch", "disconnect" }, await ReadLifecycleAsync());
        if (!restart) Assert.Equal("idle", await ReadStateAsync());
    }

    [Fact]
    public async Task LegacyStartDebug_CancelledAfterAdapterStartup_LeavesNoEffectiveStealthSession()
    {
        using var caller = new CancellationTokenSource();
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(), beforePublishForTest: _ => caller.Cancel());
        harness.EnableLegacyCompat();
        var args = new JsonObject { ["program"] = harness.ProgramPath, ["pre_build"] = false, ["stealth_mode"] = true };

        await Assert.ThrowsAnyAsync<OperationCanceledException>(() => harness.CallLegacyAsync("start_debug", args, "cancel-stealth-publication", caller.Token).WaitAsync(ObservationTimeout));
        harness.AssertNoPublishedSessions();
        var hover = Content(await harness.CallLegacyAsync("ui_hover", new JsonObject(), "after-cancelled-stealth"));
        Assert.Contains("No debug session", (string?)hover["error"]);
        var restart = Content(await harness.CallLegacyAsync("restart_debug", new JsonObject { ["rebuild"] = false }, "after-cancelled-restart"));
        Assert.Contains("No previous launch configuration", (string?)restart["error"]);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task LegacyStealth_RevocationJoinsWithoutLateDispatch(bool closing)
    {
        if (!OperatingSystem.IsWindows()) return;
        var assembly = AssemblyLoadContext.Default.LoadFromAssemblyPath(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
            Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));
        var registry = assembly.GetType("NetCoreDbg.Mcp.Stateless.Program+DebugSessionRegistry", throwOnError: true)!;
        var slotType = registry.GetNestedType("SessionSlot", BindingFlags.NonPublic)!;
        const BindingFlags methods = BindingFlags.Instance | BindingFlags.NonPublic;
        var entered = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var revoked = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var release = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var stopped = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var stop = (CancellationToken _) => { stopped.TrySetResult(true); return Task.CompletedTask; };
        var slot = Assert.Single(slotType.GetConstructors(methods)).Invoke([ObservationTimeout, stop, (Func<ValueTask>)(() => ValueTask.CompletedTask), (Action)(() => { }), null, null]);
        slotType.GetProperty("RequestedStealth", methods)!.SetValue(slot, true);
        var publish = slotType.GetMethod("TryPublishLegacyLaunch", methods)!;
        var end = slotType.GetMethod("TryEndLegacyStealth", methods)!;
        var grant = slotType.GetMethod("TryRestoreStealthForeground", methods)!;
        var closeMethod = slotType.GetMethod("CloseAndDrainAsync", methods)!;
        var isEffective = slotType.GetProperty("LegacyStealthEffective", methods)!;
        Func<bool> current = () => true;
        var dispatches = 0;
        Func<bool> dispatch = () => { dispatches++; return true; };
        Func<Func<CancellationToken, Task>?> factory = () => async token =>
        {
            using var registration = token.Register(() => revoked.TrySetResult(true));
            entered.TrySetResult(true);
            await release.Task;
            grant.Invoke(slot, [dispatch]);
        };
        var publications = 0;
        Action publishLaunch = () => publications++;
        Task Close() => Assert.IsAssignableFrom<Task>(closeMethod.Invoke(slot, [CancellationToken.None]));
        try
        {
            Assert.True((bool?)publish.Invoke(slot, [publishLaunch, factory]));
            await entered.Task.WaitAsync(ObservationTimeout);
            var join = closing ? Close() : Assert.IsAssignableFrom<Task>(slotType.GetMethod("RevokeStealthRestore", methods)!.Invoke(slot, null));
            await revoked.Task.WaitAsync(ObservationTimeout);
            Assert.False(join.IsCompleted);
            Assert.False(stopped.Task.IsCompleted);
            Assert.False((bool?)end.Invoke(slot, [current]));

            release.TrySetResult(true);
            await join.WaitAsync(ObservationTimeout);
            Assert.Equal(0, dispatches);
            Assert.True((bool?)isEffective.GetValue(slot));
            Assert.False((bool?)end.Invoke(slot, [(Func<bool>)(() => false)]));
            Assert.True((bool?)isEffective.GetValue(slot));
            Assert.Equal(!closing, (bool)end.Invoke(slot, [current])!);
            Assert.Equal(closing, (bool)isEffective.GetValue(slot)!);
            Assert.False((bool?)publish.Invoke(slot, [publishLaunch, factory]));
            Assert.Equal(1, publications);
        }
        finally
        {
            release.TrySetResult(true);
            await Close().WaitAsync(ObservationTimeout);
        }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task LegacyStealth_ObservedWindowHandoffCancelsPendingSamplesAndRechecksOwnership(bool ownerChangesDuringJoin)
    {
        if (!OperatingSystem.IsWindows()) return;
        var assembly = AssemblyLoadContext.Default.LoadFromAssemblyPath(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
            Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));
        var slotType = assembly.GetType("NetCoreDbg.Mcp.Stateless.Program+DebugSessionRegistry", throwOnError: true)!
            .GetNestedType("SessionSlot", BindingFlags.NonPublic)!;
        const BindingFlags methods = BindingFlags.Instance | BindingFlags.NonPublic;
        var started = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var cancelled = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var unwind = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var slot = Assert.Single(slotType.GetConstructors(methods)).Invoke([ObservationTimeout, (Func<CancellationToken, Task>)(_ => Task.CompletedTask),
            (Func<ValueTask>)(() => ValueTask.CompletedTask), (Action)(() => { }), null, null]);
        slotType.GetProperty("RequestedStealth", methods)!.SetValue(slot, true);
        var handoff = slotType.GetMethod("HandoffStealthRestoreAsync", methods)!;
        var close = slotType.GetMethod("CloseAndDrainAsync", methods)!;
        var effective = slotType.GetProperty("LegacyStealthEffective", methods)!;
        var current = false;
        Func<bool> sameTarget = () => Volatile.Read(ref current);
        Func<Func<CancellationToken, Task>?> createRestore = () => async stop =>
        {
            using var registration = stop.Register(() => cancelled.TrySetResult(true));
            started.TrySetResult(true);
            await unwind.Task;
        };
        Task<bool> Handoff() => (Task<bool>)handoff.Invoke(slot, [sameTarget, CancellationToken.None])!;
        try
        {
            slotType.GetMethod("TryPublishLegacyLaunch", methods)!.Invoke(slot, [(Action)(() => { }), createRestore]);
            await started.Task.WaitAsync(ObservationTimeout);
            Assert.False(await Handoff().WaitAsync(ObservationTimeout));
            Assert.False(cancelled.Task.IsCompleted);

            Volatile.Write(ref current, true);
            var preparedCapture = Handoff();
            await cancelled.Task.WaitAsync(ObservationTimeout);
            Assert.False(preparedCapture.IsCompleted);
            Volatile.Write(ref current, !ownerChangesDuringJoin);
            unwind.TrySetResult(true);

            Assert.Equal(!ownerChangesDuringJoin, await preparedCapture.WaitAsync(ObservationTimeout));
            Assert.True((bool)effective.GetValue(slot)!);
        }
        finally
        {
            unwind.TrySetResult(true);
            await ((Task)close.Invoke(slot, [CancellationToken.None])!).WaitAsync(ObservationTimeout);
        }
    }

    [Theory]
    [InlineData("omitted")]
    [InlineData("null")]
    [InlineData("explicit")]
    public async Task LegacyStartDebug_ResolvesRelativeExecutableAndWorkingDirectory(string cwdMode)
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var executable = Path.ChangeExtension(harness.ProgramPath, ".exe");
        await File.WriteAllBytesAsync(executable, []);
        await File.WriteAllTextAsync(Path.ChangeExtension(executable, ".runtimeconfig.json"), "{}");
        var relative = Path.GetRelativePath(Environment.CurrentDirectory, executable);
        try
        {
            var request = new JsonObject { ["program"] = relative, ["pre_build"] = false };
            if (cwdMode != "omitted") request["cwd"] = cwdMode == "explicit" ? Environment.CurrentDirectory : null;
            var response = Content(await harness.CallLegacyAsync("start_debug", request,
                "launch-resolved-target").WaitAsync(ObservationTimeout));
            Assert.True(response["data"]?["success"]?.GetValue<bool>());
            Assert.Equal(harness.ProgramPath, response["data"]?["program"]?.GetValue<string>());
            var launch = Assert.Single(await harness.Fixture.ReadTranscriptAsync(), entry => entry.Command == "launch");
            using var payload = JsonDocument.Parse(Assert.IsType<string>(launch.RawPayload));
            var arguments = payload.RootElement.GetProperty("arguments");
            Assert.Equal(harness.ProgramPath, arguments.GetProperty("program").GetString());
            var expectedCwd = cwdMode == "explicit" ? Environment.CurrentDirectory : Path.GetDirectoryName(harness.ProgramPath);
            Assert.Equal(expectedCwd, arguments.GetProperty("cwd").GetString());
        }
        finally
        {
            await Record.ExceptionAsync(async () => await harness.CallLegacyAsync("stop_debug", new JsonObject(), "launch-resolved-stop").WaitAsync(TimeSpan.FromSeconds(20)));
        }
    }

    [Theory]
    [InlineData("missing.dll", false)]
    [InlineData("invalid.txt", true)]
    public async Task LegacyStartDebug_RejectsInvalidTargetBeforeStartingAdapter(string name, bool createFile)
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var path = Path.Combine(Path.GetDirectoryName(harness.ProgramPath)!, name);
        if (createFile) await File.WriteAllBytesAsync(path, []);
        try
        {
            var response = Content(await harness.CallLegacyAsync("start_debug", new JsonObject
            {
                ["program"] = path,
                ["pre_build"] = false,
            }, "launch-invalid-target").WaitAsync(ObservationTimeout));
            Assert.NotNull(response["error"]);
            Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
        }
        finally
        {
            await Record.ExceptionAsync(async () => await harness.CallLegacyAsync("stop_debug", new JsonObject(), "launch-invalid-stop").WaitAsync(TimeSpan.FromSeconds(20)));
        }
    }

    [Fact]
    public async Task LegacyLaunchTarget_PosixLinkBeforeParentUsesRealTarget()
    {
        if (OperatingSystem.IsWindows()) return;
        var scratch = ModernMcpScratchDirectory.Create();
        try
        {
            var workspace = Path.Combine(scratch, "workspace");
            var release = Path.Combine(scratch, "releases", "v1");
            Directory.CreateDirectory(workspace);
            Directory.CreateDirectory(Path.Combine(release, "bin"));
            await File.WriteAllBytesAsync(Path.Combine(workspace, "App.dll"), []);
            await File.WriteAllBytesAsync(Path.Combine(release, "App.dll"), []);
            Directory.CreateSymbolicLink(Path.Combine(workspace, "current"), Path.Combine(release, "bin"));
            Directory.CreateSymbolicLink(Path.Combine(workspace, "missing-target"), Path.Combine(release, "missing", "..", "bin"));
            Directory.CreateSymbolicLink(Path.Combine(workspace, "loop"), "loop");

            var assemblyPath = TestOutputPathResolver.ResolveManagedAssembly(
                RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless");
            var assembly = AssemblyLoadContext.Default.LoadFromAssemblyPath(assemblyPath);
            var type = assembly.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyLaunchCompatibility", throwOnError: true)!;
            var resolve = type.GetMethod("ResolveProgram", BindingFlags.Static | BindingFlags.NonPublic)!;
            object?[] arguments = [workspace, Path.Combine("current", "..", "App.dll"), false];
            var target = Assert.IsType<string>(resolve.Invoke(null, arguments));

            Assert.Equal(Path.Combine(release, "App.dll"), target);
            Assert.True(Assert.IsType<bool>(arguments[2]));
            object?[] missing = [workspace, Path.Combine("old-build", "..", "App.dll"), false];
            Assert.Equal(Path.Combine(workspace, "App.dll"), Assert.IsType<string>(resolve.Invoke(null, missing)));
            object?[] missingLink = [workspace, Path.Combine("missing-target", "..", "App.dll"), false];
            Assert.Equal(Path.Combine(release, "App.dll"), Assert.IsType<string>(resolve.Invoke(null, missingLink)));
            object?[] loop = [workspace, Path.Combine("loop", "..", "App.dll"), false];
            Assert.Equal(Path.Combine(workspace, "App.dll"), Assert.IsType<string>(resolve.Invoke(null, loop)));
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(scratch); }
    }

    [Theory]
    [InlineData("""{"schema":"netcoredbg.runtime_smoke.v2","cases":[{"id":"case-1","transitions":[]}]}""", "PASS", true, 1, 0, "")]
    [InlineData("""{"schema":"netcoredbg.runtime_smoke.v2","cases":"nope"}""", "INVALID_SETUP", false, 0, 0, "cases must be a list")]
    [InlineData("""{"schema":"netcoredbg.runtime_smoke.v2","cases":[]}""", "INVALID_SETUP", false, 0, 0, "runtime smoke v2 plan has no cases to execute")]
    [InlineData("""{"schema":"netcoredbg.runtime_smoke.v1","steps":[{"op":"ui.invoke"}]}""", "INVALID_SETUP", false, 0, 0, "steps[0].selector is required for op ui.invoke")]
    [InlineData("""{"schema":"netcoredbg.runtime_smoke.v2","generate":{"template":"state-only-file-json","matrix":[{"id":"sample","path":"state.json","jsonpath":"$.ok"}]}}""", "PASS", true, 1, 1, "")]
    [InlineData("""{"schema":"netcoredbg.runtime_smoke.v2","cases":[{"id":"x","transitions":[{"probes":[{"kind":"ui.text","name":"same"},{"kind":"ui.text","name":"same"}]}]}]}""", "INVALID_SETUP", false, 1, 0, "cases[0].transitions[0] has duplicate probe path for before: ui.text.same")]
    [InlineData("""{"schema":"netcoredbg.runtime_smoke.v2","cases":[{"id":"x","transitions":[]}],"budgets":{"max_actions":true}}""", "INVALID_SETUP", false, 1, 0, "budgets.max_actions must be an integer")]
    [InlineData("""{"schema":"netcoredbg.runtime_smoke.v2","generate":{"template":"state-only-file-json","id_pattern":"{missing}","matrix":[{"id":"x","path":"x.json","jsonpath":"$.ok"}]}}""", "INVALID_SETUP", false, 0, 0, "generate.matrix[0]: unknown placeholder: missing")]
    [InlineData("""{"schema":"netcoredbg.runtime_smoke.v2","generate":{"template":"state-only-file-json","id_pattern":"{id","matrix":[{"id":"x","path":"x.json","jsonpath":"$.ok"}]}}""", "INVALID_SETUP", false, 0, 0, "generate.matrix[0]: malformed template '{id': expected '}' before end of string")]
    [InlineData("""{"schema":"netcoredbg.runtime_smoke.v2","generate":{"template":"state-only-file-json","id_pattern":"{id:{width}}","matrix":[{"id":"x","width":3,"path":"x.json","jsonpath":"$.ok"}]}}""", "INVALID_SETUP", false, 0, 0, "generate.matrix[0]: unsupported placeholder syntax: id")]
    [InlineData("""{"steps":[{"op":"ui.get_property","selector":{},"property":"\u001c"}]}""", "INVALID_SETUP", false, 0, 0, "steps[0].property must be a non-empty string for op ui.get_property")]
    [InlineData("""{"steps":[{"op":"ui.list.toggle_item_child","selector":{},"item":{},"child":{"name":"\u001c"}}]}""", "INVALID_SETUP", false, 0, 0, "steps[0].child must include automation_id, name, or control_type for op ui.list.toggle_item_child")]
    public void LegacyRuntimeSmokeValidation_MatchesPlanReadiness(string json, string status, bool canRun, int caseCount, int generatedCount, string expectedError)
    {
        var assemblyPath = TestOutputPathResolver.ResolveManagedAssembly(
            RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless");
        var assembly = AssemblyLoadContext.Default.LoadFromAssemblyPath(assemblyPath);
        var type = assembly.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyRuntimeSmokeValidation", throwOnError: true)!;
        var validate = type.GetMethod("Validate", BindingFlags.Static | BindingFlags.NonPublic)!;
        var result = Assert.IsType<JsonObject>(validate.Invoke(null, [JsonNode.Parse(json)]));

        Assert.Equal(status, result["status"]?.GetValue<string>());
        Assert.Equal(canRun, result["can_run"]?.GetValue<bool>());
        Assert.Equal(caseCount, result["case_count"]?.GetValue<int>());
        Assert.Equal(generatedCount, result["generated_case_count"]?.GetValue<int>());
        var errors = Assert.IsType<JsonArray>(result["validation_errors"]);
        if (expectedError.Length == 0) Assert.Empty(errors);
        else Assert.Contains(errors, item => item?.GetValue<string>() == expectedError);
        Assert.Contains(result["accepted_schema_values"]!.AsArray(), item => item?.GetValue<string>() == "netcoredbg.runtime_smoke.v2");
    }

    [Theory]
    [InlineData("inline-pass", "PASS", 3)]
    [InlineData("file-fail", "FAIL", 2)]
    [InlineData("inline-budget", "IMPASSE", 1)]
    public async Task LegacyRuntimeSmoke_V1OutputRunsInOrderAndAlwaysStops(string scenario, string status, int attempted)
    {
        var script = new JsonObject
        {
            ["launch"] = new JsonArray(new JsonObject { ["category"] = "stdout", ["output"] = "legacy-v1 original nonce\n" }),
        };
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(LifecycleMode: "all-stop"), outputScript: script);
        harness.EnableLegacyCompat();
        var root = Path.GetDirectoryName(harness.ProgramPath)!;
        harness.SetProjectRoot(root);
        using var deadline = new CancellationTokenSource(ObservationTimeout);
        const string owner = "legacy-v1-output-owner";
        async Task<JsonObject> Call(string tool, JsonObject args, string id) =>
            Content(await harness.CallLegacyWithMetaAsync(tool, args, id, owner).WaitAsync(deadline.Token));
        var checkpoint = await Call("output_checkpoint", new JsonObject { ["name"] = "original-output" }, "v1-before-launch");
        Assert.Equal("PASS", (string?)checkpoint["data"]?["status"]);
        var started = await Call("start_debug", new JsonObject
        {
            ["program"] = harness.ProgramPath, ["pre_build"] = false, ["stop_at_entry"] = true,
        }, "v1-start");
        Assert.True((bool?)started["data"]?["success"], started.ToJsonString());
        await harness.Fixture.WaitForEventAsync("stopped", deadline.Token);
        _ = await Call("get_threads", new JsonObject(), "v1-output-published");
        var required = scenario == "file-fail" ? new JsonArray("legacy-v1 original nonce", "never printed") : new JsonArray("legacy-v1 original nonce");
        var plan = new JsonObject
        {
            ["actions"] = new JsonArray(new JsonObject { ["op"] = "debug.output_checkpoint", ["name"] = "new-output" }),
            ["assertions"] = new JsonArray(new JsonObject
            {
                ["name"] = "output_assert_since",
                ["args"] = new JsonObject { ["checkpoint"] = "original-output", ["required"] = required, ["regex"] = false },
            }),
            ["evidence"] = new JsonArray(new JsonObject
            {
                ["name"] = "output_checkpoint", ["args"] = new JsonObject { ["name"] = "must-skip-on-failure" },
            }),
            ["teardown"] = new JsonObject { ["stop_debug"] = true, ["reset_runtime_smoke"] = false },
            ["cleanup"] = new JsonObject { ["reset_runtime_smoke"] = true },
        };
        if (scenario == "inline-pass") plan["schema"] = "netcoredbg.runtime_smoke.v1";
        if (scenario == "inline-budget") plan["budgets"] = new JsonObject { ["max_actions"] = 1 };
        var path = Path.Combine(root, "legacy-v1-plan.json");
        if (scenario == "file-fail") await File.WriteAllTextAsync(path, plan.ToJsonString(), deadline.Token);
        JsonObject Input() => scenario == "file-fail" ? new() { ["plan_path"] = path } : new() { ["plan"] = plan.DeepClone() };
        var validation = await Call("runtime_smoke_validate_plan", Input(), "v1-validate");
        Assert.True((bool?)validation["data"]?["can_run"], validation.ToJsonString());
        Assert.Null(validation["data"]?["run_id"]);
        Assert.DoesNotContain(await harness.Fixture.ReadTranscriptAsync(), static entry => entry.Command == "disconnect");
        var premature = await Call("output_assert_since", new JsonObject { ["checkpoint"] = "new-output" }, "v1-before-execution");
        Assert.Equal("output checkpoint not found", (string?)premature["data"]?["reason"]);

        var reply = await Call(scenario == "file-fail" ? "runtime_smoke_run_plan" : "run_runtime_smoke", Input(), "v1-run");
        if (scenario == "file-fail")
        {
            var runId = Assert.IsType<string>((string?)reply["data"]?["run_id"]);
            _ = await Call("runtime_smoke_wait_for_result", new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 5000 }, "v1-wait");
            reply = await Call("runtime_smoke_get_result", new JsonObject { ["run_id"] = runId }, "v1-final");
            Assert.True((bool?)reply["data"]?["final"]);
        }
        var result = Assert.IsType<JsonObject>(reply["data"]);
        Assert.Equal(status, (string?)result["status"]);
        Assert.Equal(attempted, (int?)result["action_count"]);
        var steps = Assert.IsType<JsonArray>(result["completed_steps"]);
        Assert.Equal(new[] { "action", "assertion", "evidence" }.Take(attempted), steps.Select(step => (string?)step?["phase"]));
        Assert.Equal("new-output", (string?)steps[0]?["result"]?["checkpoint"]);
        if (attempted > 1)
        {
            var assertion = steps[1]?["result"];
            Assert.Equal("legacy-v1 original nonce", (string?)assertion?["matches"]?[0]?["text"]);
            Assert.Equal(scenario == "file-fail" ? new[] { "never printed" } : Array.Empty<string>(), assertion?["missing_required"]?.Deserialize<string[]>());
        }
        var failures = Assert.IsType<JsonArray>(result["failed_assertions"]);
        if (status == "FAIL") Assert.Equal("output_assert_since", (string?)Assert.Single(failures)?["name"]);
        else Assert.Empty(failures);
        if (status == "IMPASSE") Assert.Equal("action budget exhausted", (string?)result["reason"]);
        Assert.Equal("PASS", (string?)result["cleanup"]?["status"]);
        Assert.Equal(new[] { "stop_debug:graceful", "runtime_smoke_reset" }, result["cleanup"]?["attempted"]?.Deserialize<string[]>());
        Assert.Equal("PASS", (string?)result["cleanup"]?["debug_stop"]?["status"]);
        Assert.Empty(Assert.IsType<JsonArray>(result["cleanup"]?["remaining_runtime_smoke_state"]?["output_checkpoints"]));
        Assert.Single(await harness.Fixture.ReadTranscriptAsync(), static entry => entry.Kind == "request" && entry.Command == "disconnect");
        Assert.Equal("idle", (string?)(await Call("get_debug_state", new JsonObject(), "v1-idle"))["state"]);
    }

    [Theory]
    [InlineData(false, false)]
    [InlineData(true, false)]
    [InlineData(false, true)]
    public async Task LegacyRuntimeSmoke_V1PreflightClearsOwnedBreakpointAndOnlyRequestedExceptionFilters(bool clearExceptionFilters, bool cleanupHygiene)
    {
        const string owner = "v1-preflight-owner";
        const int breakpointLine = 6;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(
            LifecycleMode: "all-stop", ExceptionBreakpointFilters: "supported"));
        harness.EnableLegacyCompat();
        var source = harness.ProgramPath;
        harness.SetProjectRoot(Path.GetDirectoryName(source)!);
        using var deadline = new CancellationTokenSource(ObservationTimeout);
        async Task<JsonObject> Call(string tool, JsonObject args, string id, string caller = owner) =>
            Content(await harness.CallLegacyWithMetaAsync(tool, args, id, caller).WaitAsync(deadline.Token));
        static JsonObject DapArguments(FixtureTranscriptEntry request) =>
            Assert.IsType<JsonObject>(JsonNode.Parse(Assert.IsType<string>(request.Arguments)));

        var started = await Call("start_debug", new JsonObject
        {
            ["program"] = source, ["pre_build"] = false, ["stop_at_entry"] = true,
        }, "v1-preflight-start");
        Assert.True((bool?)started["data"]?["success"], started.ToJsonString());
        await harness.Fixture.WaitForEventAsync("stopped", deadline.Token);
        _ = await Call("get_threads", new JsonObject(), "v1-preflight-publish");
        var beforeSetup = (await harness.Fixture.ReadTranscriptAsync()).Count;
        var added = await Call("add_breakpoint", new JsonObject { ["file"] = source, ["line"] = breakpointLine }, "v1-preflight-breakpoint");
        Assert.True((bool?)added["data"]?["verified"], added.ToJsonString());
        var configured = await Call("configure_exceptions", new JsonObject { ["filters"] = new JsonArray("all") }, "v1-preflight-filter");
        Assert.True((bool?)configured["data"]?["configured"], configured.ToJsonString());
        var before = await harness.Fixture.ReadTranscriptAsync();
        var setup = before.Skip(beforeSetup).Where(static entry => entry.Kind == "request").ToArray();
        var armed = DapArguments(Assert.Single(setup, static entry => entry.Command == "setBreakpoints"));
        var originalSource = Assert.IsType<string>((string?)armed["source"]?["path"]);
        Assert.Equal(breakpointLine, (int?)Assert.Single(Assert.IsType<JsonArray>(armed["breakpoints"]))?["line"]);
        var filters = DapArguments(Assert.Single(setup, static entry => entry.Command == "setExceptionBreakpoints"));
        Assert.Equal("all", (string?)Assert.Single(Assert.IsType<JsonArray>(filters["filters"])));
        var cleanup = new JsonObject { ["reset_runtime_smoke"] = false };
        var plan = new JsonObject { ["schema"] = "netcoredbg.runtime_smoke.v1", ["cleanup"] = cleanup };
        if (cleanupHygiene) cleanup["debug_hygiene"] = true;
        else plan["preflight"] = clearExceptionFilters ? new JsonObject { ["clear_exception_filters"] = true } : JsonValue.Create(true);
        JsonObject Input() => new() { ["plan"] = plan.DeepClone() };

        var validation = await Call("runtime_smoke_validate_plan", Input(), "v1-preflight-validate");
        Assert.DoesNotContain((await harness.Fixture.ReadTranscriptAsync()).Skip(before.Count), static entry => entry.Kind == "request");
        Assert.True((bool?)validation["data"]?["can_run"], validation.ToJsonString());
        Assert.Null(validation["data"]?["run_id"]);

        var reply = await Call("run_runtime_smoke", Input(), "v1-preflight-run");
        var result = Assert.IsType<JsonObject>(reply["data"]);
        Assert.Equal("PASS", (string?)result["status"]);
        Assert.Equal(cleanupHygiene ? 0 : 1, (int?)result["action_count"]);
        var completed = Assert.IsType<JsonArray>(result["completed_steps"]);
        if (cleanupHygiene)
        {
            Assert.Empty(completed);
            var cleanupResult = Assert.IsType<JsonObject>(result["cleanup"]);
            Assert.Equal("PASS", (string?)cleanupResult["status"]);
            Assert.Equal(new[] { "debug_hygiene_preflight" }, cleanupResult["attempted"]?.Deserialize<string[]>());
            Assert.Empty(Assert.IsType<JsonArray>(cleanupResult["failures"]));
            Assert.True(cleanupResult.TryGetPropertyValue("debug_stop", out var debugStop));
            Assert.Null(debugStop);
        }
        else
        {
            var step = Assert.Single(completed);
            Assert.Equal("preflight", (string?)step?["phase"]);
            Assert.Equal("debug_hygiene_preflight", (string?)step?["name"]);
            Assert.Equal(1, (int?)step?["result"]?["cleared"]?["breakpoints"]);
            Assert.Equal(clearExceptionFilters ? 1 : 0, (int?)step?["result"]?["cleared"]?["exception_filters"]);
        }
        var listed = await Call("list_breakpoints", new JsonObject { ["file"] = source }, "v1-preflight-list");
        Assert.Empty(Assert.IsType<JsonArray>(listed["data"]?[source]));
        var foreign = await Call("stop_debug", new JsonObject(), "v1-preflight-foreign-stop", "v1-preflight-other");
        Assert.Equal("Debug session is owned by another agent.", (string?)foreign["error"]);
        var effects = (await harness.Fixture.ReadTranscriptAsync()).Skip(before.Count)
            .Where(static entry => entry.Kind == "request").ToArray();
        var replacement = DapArguments(Assert.Single(effects, static entry => entry.Command == "setBreakpoints"));
        Assert.Equal(originalSource, (string?)replacement["source"]?["path"]);
        Assert.Empty(Assert.IsType<JsonArray>(replacement["breakpoints"]));
        if (clearExceptionFilters)
        {
            var cleared = DapArguments(Assert.Single(effects, static entry => entry.Command == "setExceptionBreakpoints"));
            Assert.Empty(Assert.IsType<JsonArray>(cleared["filters"]));
        }
        else Assert.DoesNotContain(effects, static entry => entry.Command == "setExceptionBreakpoints");
        Assert.DoesNotContain(effects, static entry => entry.Command is "launch" or "terminate" or "disconnect");

        var stopped = await Call("stop_debug", new JsonObject(), "v1-preflight-owner-stop");
        Assert.True((bool?)stopped["data"]?["success"], stopped.ToJsonString());
        var after = await harness.Fixture.ReadTranscriptAsync();
        Assert.Single(after, static entry => entry.Kind == "startup");
        Assert.Single(after, static entry => entry.Kind == "request" && entry.Command == "disconnect");
    }

    [Theory]
    [InlineData("canonical-action", "FAIL", "teardown failed")]
    [InlineData("legacy-action", "PASS", "runtime smoke scenario passed")]
    [InlineData("merged-cleanup", "PASS", "runtime smoke scenario passed")]
    [InlineData("missing-action", "FAIL", "instrumentation group not found")]
    [InlineData("missing-cleanup", "FAIL", "teardown failed")]
    public async Task LegacyRuntimeSmoke_V1ClearsOnlyNamedInstrumentationGroupsAndStops(string scenario, string status, string reason)
    {
        const string owner = "v1-group-owner";
        const string operation = "instrumentation_group_clear";
        const string target = "v1-target";
        const string other = "v1-other";
        const string missing = "v1-missing";
        const int callerLine = 4;
        const int targetLine = 6;
        const int otherLine = 8;
        bool cleanupGroups = scenario is "merged-cleanup" or "missing-cleanup";
        bool hasOther = scenario == "canonical-action" || cleanupGroups;
        bool missingAction = scenario == "missing-action";
        bool missingCleanup = scenario == "missing-cleanup";
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(LifecycleMode: "all-stop"));
        harness.EnableLegacyCompat();
        var source = harness.ProgramPath;
        harness.SetProjectRoot(Path.GetDirectoryName(source)!);
        using var deadline = new CancellationTokenSource(ObservationTimeout);
        async Task<JsonObject> Call(string tool, JsonObject args, string id) =>
            Content(await harness.CallLegacyWithMetaAsync(tool, args, id, owner, deadline.Token));
        static JsonObject DapArguments(FixtureTranscriptEntry request) =>
            Assert.IsType<JsonObject>(JsonNode.Parse(Assert.IsType<string>(request.Arguments)));
        static IEnumerable<int?> BreakpointLines(JsonObject request) =>
            Assert.IsType<JsonArray>(request["breakpoints"]).Select(point => (int?)point?["line"]).Order();

        var started = await Call("start_debug", new JsonObject
        {
            ["program"] = source, ["pre_build"] = false, ["stop_at_entry"] = true,
        }, "v1-group-start");
        Assert.True((bool?)started["data"]?["success"], started.ToJsonString());
        await harness.Fixture.WaitForEventAsync("stopped", deadline.Token);
        _ = await Call("get_threads", new JsonObject(), "v1-group-publish");
        using var adapter = Process.GetProcessById(await harness.Fixture.GetProcessIdAsync(deadline.Token));
        var caller = await Call("add_breakpoint", new JsonObject { ["file"] = source, ["line"] = callerLine }, "v1-group-add-caller-point");
        Assert.True((bool?)caller["data"]?["verified"], caller.ToJsonString());
        async Task CreateGroup(string name, int line)
        {
            var group = await Call("instrumentation_group_create", new JsonObject
            {
                ["name"] = name,
                ["breakpoints"] = new JsonArray(new JsonObject { ["file"] = source, ["line"] = line }),
            }, name);
            Assert.Equal("PASS", (string?)group["data"]?["status"]);
        }
        await CreateGroup(target, targetLine);
        if (hasOther) await CreateGroup(other, otherLine);
        var before = await harness.Fixture.ReadTranscriptAsync();
        var armed = DapArguments(before.Last(static entry => entry.Kind == "request" && entry.Command == "setBreakpoints"));
        var originalSource = Assert.IsType<string>((string?)armed["source"]?["path"]);
        Assert.Equal(hasOther ? new int?[] { callerLine, targetLine, otherLine } : new int?[] { callerLine, targetLine }, BreakpointLines(armed));

        var cleanup = new JsonObject { ["stop_debug"] = true, ["reset_runtime_smoke"] = false };
        var plan = new JsonObject { ["schema"] = "netcoredbg.runtime_smoke.v1", ["cleanup"] = cleanup };
        if (cleanupGroups)
        {
            plan["teardown"] = new JsonObject
            {
                ["instrumentation_groups"] = missingCleanup ? new JsonArray(missing, target) : new JsonArray(target),
            };
            cleanup["instrumentation_groups"] = new JsonArray(other);
        }
        else if (scenario == "legacy-action")
            plan["actions"] = new JsonArray(new JsonObject { ["name"] = operation, ["args"] = new JsonObject { ["name"] = target } });
        else
        {
            var actions = new JsonArray(new JsonObject { ["op"] = "instrumentation.group_clear", ["name"] = missingAction ? missing : target });
            if (missingAction) actions.Add(new JsonObject { ["op"] = "instrumentation.group_clear", ["name"] = target });
            plan["actions"] = actions;
        }
        JsonObject Input() => new() { ["plan"] = plan.DeepClone() };

        var validation = await Call("runtime_smoke_validate_plan", Input(), "v1-group-validate");
        Assert.Null(validation["data"]?["run_id"]);
        Assert.DoesNotContain((await harness.Fixture.ReadTranscriptAsync()).Skip(before.Count), static entry => entry.Kind == "request");
        Assert.True((bool?)validation["data"]?["can_run"], validation.ToJsonString());

        var reply = await Call("run_runtime_smoke", Input(), "v1-group-run");
        var result = Assert.IsType<JsonObject>(reply["data"]);
        Assert.Equal(status, (string?)result["status"]);
        Assert.Equal(reason, (string?)result["reason"]);
        Assert.Equal(cleanupGroups ? 0 : 1, (int?)result["action_count"]);
        var completed = Assert.IsType<JsonArray>(result["completed_steps"]);
        if (cleanupGroups) Assert.Empty(completed);
        else
        {
            var step = Assert.Single(completed);
            Assert.Equal("action", (string?)step?["phase"]);
            Assert.Equal(operation, (string?)step?["name"]);
            Assert.Equal(missingAction ? "FAIL" : "PASS", (string?)step?["status"]);
            Assert.Equal(missingAction ? missing : target, (string?)step?["result"]?["group"]);
            if (!missingAction) Assert.Equal(1, (int?)step?["result"]?["removed"]?["breakpoints"]);
        }
        var cleanupResult = Assert.IsType<JsonObject>(result["cleanup"]);
        var attempted = new List<string>();
        if (missingCleanup) attempted.Add($"{operation}:{missing}");
        if (cleanupGroups) attempted.AddRange([$"{operation}:{target}", $"{operation}:{other}"]);
        attempted.Add("stop_debug:graceful");
        Assert.Equal(attempted, cleanupResult["attempted"]?.Deserialize<string[]>());
        Assert.Equal("PASS", (string?)cleanupResult["debug_stop"]?["status"]);
        var failures = Assert.IsType<JsonArray>(cleanupResult["failures"]);
        if (missingCleanup)
        {
            var failure = Assert.Single(failures);
            Assert.Equal(operation, (string?)failure?["operation"]);
            Assert.Equal(missing, (string?)failure?["name"]);
            Assert.Equal("instrumentation group not found", (string?)failure?["reason"]);
        }
        else if (scenario == "canonical-action" || missingAction)
        {
            var residue = Assert.Single(failures);
            Assert.Equal("runtime_smoke_residue", (string?)residue?["operation"]);
            Assert.Equal(new[] { missingAction ? target : other }, residue?["remaining_runtime_smoke_state"]?["instrumentation_groups"]?.Deserialize<string[]>());
        }
        else Assert.Empty(failures);
        Assert.Equal(failures.Count == 0 ? "PASS" : "FAIL", (string?)cleanupResult["status"]);

        await adapter.WaitForExitAsync(deadline.Token);
        var after = await harness.Fixture.ReadTranscriptAsync();
        Assert.Equal(adapter.Id, Assert.Single(after, static entry => entry.Kind == "startup").ProcessId);
        var effects = after.Skip(before.Count).Where(static entry => entry.Kind == "request" &&
            entry.Command is "setBreakpoints" or "disconnect" or "launch" or "terminate").ToArray();
        int?[][] expectedReplacements = scenario switch
        {
            "canonical-action" => [[callerLine, otherLine]],
            "legacy-action" => [[callerLine]],
            "missing-action" => [],
            _ => [[callerLine, otherLine], [callerLine]],
        };
        Assert.Equal(Enumerable.Repeat("setBreakpoints", expectedReplacements.Length).Append("terminate").Append("disconnect"),
            effects.Select(entry => entry.Command));
        for (int index = 0; index < expectedReplacements.Length; index++)
        {
            var replacement = DapArguments(effects[index]);
            Assert.Equal(originalSource, (string?)replacement["source"]?["path"]);
            Assert.Equal(expectedReplacements[index], BreakpointLines(replacement));
        }
        Assert.Equal("idle", (string?)(await Call("get_debug_state", new JsonObject(), "v1-group-idle"))["state"]);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task LegacyRuntimeSmoke_V1ConfirmedFixtureRefusalDoesNotPermanentlyBlockLaterPlans(bool durable)
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var root = Path.GetDirectoryName(harness.ProgramPath)!;
        harness.SetProjectRoot(root);
        const string owner = "v1-fixture-recovery-owner";
        var baseline = Path.Combine(root, "baseline.txt");
        var destination = Path.Combine(root, "original.txt");
        await File.WriteAllTextAsync(baseline, "restored");
        await File.WriteAllTextAsync(destination, "original");
        var cleanupEntered = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var allowCleanup = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        harness.SetLegacySmokeTestSynchronization(() =>
        {
            cleanupEntered.TrySetResult();
            return allowCleanup.Task;
        }, static () => { });
        using var deadline = new CancellationTokenSource(ObservationTimeout);
        async Task<JsonObject> Call(string tool, JsonObject arguments, string id) =>
            Content(await harness.CallLegacyWithMetaAsync(tool, arguments, id, owner, deadline.Token));
        JsonObject Request() => new()
        {
            ["plan"] = new JsonObject
            {
                ["schema"] = "netcoredbg.runtime_smoke.v1",
                ["cleanup"] = new JsonObject
                {
                    ["restore_files"] = new JsonArray(new JsonObject { ["path"] = destination, ["baseline_file"] = baseline }),
                    ["reset_runtime_smoke"] = false,
                },
            },
        };
        var validation = await Call("runtime_smoke_validate_plan", Request(), "fixture-recovery-validate");
        Assert.True((bool?)validation["data"]?["can_run"], validation.ToJsonString());
        var running = Call(durable ? "runtime_smoke_run_plan" : "run_runtime_smoke", Request(), "fixture-recovery-run");
        try
        {
            await cleanupEntered.Task.WaitAsync(deadline.Token);
            File.Move(baseline, baseline + ".moved");
        }
        finally { allowCleanup.TrySetResult(); }
        var run = await running;
        if (durable)
        {
            string runId = Assert.IsType<string>((string?)run["data"]?["run_id"]);
            var waited = await Call("runtime_smoke_wait_for_result", new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 5000 }, "fixture-recovery-wait");
            Assert.True((bool?)waited["data"]?["final"], waited.ToJsonString());
            run = await Call("runtime_smoke_get_result", new JsonObject { ["run_id"] = runId }, "fixture-recovery-result");
        }
        var outcome = Assert.IsType<JsonObject>(run["data"]);
        Assert.Equal("FAIL", (string?)outcome["status"]);
        Assert.Equal("teardown failed", (string?)outcome["reason"]);
        var failure = Assert.Single(Assert.IsType<JsonArray>(outcome["cleanup"]?["failures"]));
        Assert.Equal("fixture.restore", (string?)failure?["operation"]);
        Assert.Equal(destination, (string?)failure?["path"]);
        Assert.Equal("original", await File.ReadAllTextAsync(destination));
        JsonObject Successor() => new()
        {
            ["plan"] = JsonNode.Parse("""
                {"schema":"netcoredbg.runtime_smoke.v1","steps":[{"op":"debug.output_checkpoint","name":"after-refusal"}]}
                """),
        };
        if (durable)
        {
            var guided = Successor();
            guided["agent_mode"] = true;
            var held = await Call("runtime_smoke_run_plan", guided, "fixture-recovery-held");
            Assert.Null(held["data"]?["run_id"]);
            Assert.Equal("BLOCKED", (string?)held["data"]?["status"]);
            var nextRequest = Assert.IsType<JsonObject>(held["data"]?["agent_mode"]?["next_request"]);
            Assert.Equal("runtime_smoke_cleanup_contract", (string?)nextRequest["tool"]);
            Assert.Empty(Assert.IsType<JsonObject>(nextRequest["arguments"]));
            var reset = await Call("runtime_smoke_cleanup_contract", new JsonObject(), "fixture-recovery-reset");
            Assert.True((string?)reset["data"]?["status"] == "PASS", reset.ToJsonString());
            Assert.Equal(new[] { "runtime_smoke_reset" }, reset["data"]?["cleanup_contract"]?["attempted"]?.Deserialize<string[]>());
        }
        var next = await Call("run_runtime_smoke", Successor(), "fixture-recovery-next");
        Assert.True((string?)next["data"]?["status"] == "PASS", next.ToJsonString());
        Assert.Single(Assert.IsType<JsonArray>(next["data"]?["completed_steps"]));
        Assert.Equal("original", await File.ReadAllTextAsync(destination));
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_V1ConfirmedFixtureRefusalCountsMissingParentAsAction()
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var root = Path.GetDirectoryName(harness.ProgramPath)!;
        harness.SetProjectRoot(root);
        var marker = Path.Combine(root, "action-marker.txt");
        var missingParent = Path.Combine(root, "absent-action-parent");
        var missingTarget = Path.Combine(missingParent, "restore-target.txt");
        var baseline = Path.Combine(root, "action-baseline.txt");
        const string markerBefore = "before action";
        const string markerAfter = "restored by first action";
        await File.WriteAllTextAsync(marker, markerBefore);
        await File.WriteAllTextAsync(baseline, "would restore under an existing parent");
        var plan = new JsonObject
        {
            ["schema"] = "netcoredbg.runtime_smoke.v1",
            ["steps"] = new JsonArray(
                new JsonObject { ["op"] = "fixture.restore", ["path"] = marker, ["baseline_text"] = markerAfter },
                new JsonObject { ["op"] = "fixture.restore", ["path"] = missingTarget, ["baseline_file"] = baseline }),
        };
        JsonObject Input() => new() { ["plan"] = plan.DeepClone() };

        var validation = Content(await harness.CallLegacyAsync("runtime_smoke_validate_plan", Input(), "v1-missing-action-validate"));
        Assert.True((bool?)validation["data"]?["can_run"], validation.ToJsonString());
        Assert.Null(validation["data"]?["run_id"]);
        Assert.Equal(markerBefore, await File.ReadAllTextAsync(marker));
        Assert.False(Path.Exists(missingParent));
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());

        var reply = Content(await harness.CallLegacyAsync("run_runtime_smoke", Input(), "v1-missing-action-run"));
        var result = Assert.IsType<JsonObject>(reply["data"]);
        var reason = $"restore parent directory does not exist: {missingParent}";
        Assert.Equal("BLOCKED", (string?)result["status"]);
        Assert.Equal(reason, (string?)result["reason"]);
        Assert.Equal(2, (int?)result["action_count"]);
        Assert.Collection(Assert.IsType<JsonArray>(result["completed_steps"]),
            step =>
            {
                Assert.Equal("step", (string?)step?["phase"]);
                Assert.Equal("fixture.restore", (string?)step?["name"]);
                Assert.Equal("PASS", (string?)step?["status"]);
                Assert.Equal(marker, (string?)step?["result"]?["path"]);
            },
            step =>
            {
                Assert.Equal("step", (string?)step?["phase"]);
                Assert.Equal("fixture.restore", (string?)step?["name"]);
                Assert.Equal("BLOCKED", (string?)step?["status"]);
                Assert.Equal("BLOCKED", (string?)step?["result"]?["status"]);
                Assert.Equal(reason, (string?)step?["result"]?["reason"]);
            });
        Assert.Equal(markerAfter, await File.ReadAllTextAsync(marker));
        Assert.False(Path.Exists(missingParent));
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_V1ConfirmedFixtureRefusalRecordsMissingParentAndContinuesTeardown()
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var root = Path.GetDirectoryName(harness.ProgramPath)!;
        harness.SetProjectRoot(root);
        var missingParent = Path.Combine(root, "absent-teardown-parent");
        var missingTarget = Path.Combine(missingParent, "restore-target.txt");
        var marker = Path.Combine(root, "teardown-marker.txt");
        const string markerBefore = "before teardown";
        const string markerAfter = "restored after the refusal";
        await File.WriteAllTextAsync(marker, markerBefore);
        var plan = new JsonObject
        {
            ["schema"] = "netcoredbg.runtime_smoke.v1",
            ["teardown"] = new JsonObject
            {
                ["reset_runtime_smoke"] = false,
                ["restore_files"] = new JsonArray(
                    new JsonObject { ["path"] = missingTarget, ["baseline_text"] = "would restore under an existing parent" },
                    new JsonObject { ["path"] = marker, ["baseline_text"] = markerAfter }),
            },
        };
        JsonObject Input() => new() { ["plan"] = plan.DeepClone() };

        var validation = Content(await harness.CallLegacyAsync("runtime_smoke_validate_plan", Input(), "v1-missing-teardown-validate"));
        Assert.True((bool?)validation["data"]?["can_run"], validation.ToJsonString());
        Assert.Null(validation["data"]?["run_id"]);
        Assert.Equal(markerBefore, await File.ReadAllTextAsync(marker));
        Assert.False(Path.Exists(missingParent));
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());

        var reply = Content(await harness.CallLegacyAsync("run_runtime_smoke", Input(), "v1-missing-teardown-run"));
        var result = Assert.IsType<JsonObject>(reply["data"]);
        Assert.Equal("FAIL", (string?)result["status"]);
        Assert.Equal("teardown failed", (string?)result["reason"]);
        Assert.Equal(0, (int?)result["action_count"]);
        Assert.Empty(Assert.IsType<JsonArray>(result["completed_steps"]));
        var cleanup = Assert.IsType<JsonObject>(result["cleanup"]);
        Assert.Equal("FAIL", (string?)cleanup["status"]);
        Assert.Equal(new[] { $"restore_file:{missingTarget}", $"restore_file:{marker}" }, cleanup["attempted"]?.Deserialize<string[]>());
        var failure = Assert.Single(Assert.IsType<JsonArray>(cleanup["failures"]));
        Assert.Equal("fixture.restore", (string?)failure?["operation"]);
        Assert.Equal(missingTarget, (string?)failure?["path"]);
        Assert.Equal($"Restore parent directory does not exist: {missingParent}", (string?)failure?["reason"]);
        var restored = Assert.Single(Assert.IsType<JsonArray>(cleanup["restored_files"]));
        Assert.Equal(marker, (string?)restored?["path"]);
        Assert.Equal(markerAfter, await File.ReadAllTextAsync(marker));
        Assert.False(Path.Exists(missingParent));
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    [Theory]
    [InlineData("run_runtime_smoke")]
    [InlineData("runtime_smoke_run_plan")]
    [InlineData("runtime_smoke_run_probe")]
    public async Task LegacyRuntimeSmoke_V2PreflightClearsOwnedBreakpointBeforeObservingOriginalOutput(string tool)
    {
        const string owner = "v2-preflight-owner";
        const string checkpointName = "before-owned-launch";
        const string originalValue = "original-v2-preflight-nonce";
        const int breakpointLine = 6;
        var script = new JsonObject
        {
            ["launch"] = new JsonArray(new JsonObject
            {
                ["category"] = "stdout",
                ["output"] = $"source=fixture reason=ready nonce={originalValue}\nsource=fixture reason=ready nonce=decoy\n",
            }),
        };
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(LifecycleMode: "all-stop",
            ExceptionBreakpointFilters: "supported", SetBreakpointsResponseMode: "hold-first-runtime"), outputScript: script);
        harness.EnableLegacyCompat();
        var source = harness.ProgramPath;
        harness.SetProjectRoot(Path.GetDirectoryName(source)!);
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(15));
        async Task<JsonObject> Call(string name, JsonObject args, string id, string caller = owner) =>
            Content(await harness.CallLegacyWithMetaAsync(name, args, id, caller, deadline.Token));
        static JsonObject DapArguments(FixtureTranscriptEntry request) =>
            Assert.IsType<JsonObject>(JsonNode.Parse(Assert.IsType<string>(request.Arguments)));

        var checkpoint = await Call("output_checkpoint", new JsonObject { ["name"] = checkpointName }, "v2-preflight-checkpoint");
        Assert.Equal("PASS", (string?)checkpoint["data"]?["status"]);
        var queued = await Call("add_breakpoint", new JsonObject { ["file"] = source, ["line"] = breakpointLine }, "v2-preflight-queue-breakpoint");
        Assert.False((bool?)queued["data"]?["verified"], queued.ToJsonString());
        var started = await Call("start_debug", new JsonObject
        {
            ["program"] = source, ["pre_build"] = false, ["stop_at_entry"] = true,
        }, "v2-preflight-launch");
        Assert.True((bool?)started["data"]?["success"], started.ToJsonString());
        await harness.Fixture.WaitForEventAsync("stopped", deadline.Token);
        _ = await Call("get_threads", new JsonObject(), "v2-preflight-publish");
        var configured = await Call("configure_exceptions", new JsonObject { ["filters"] = new JsonArray("all") }, "v2-preflight-filter");
        Assert.True((bool?)configured["data"]?["configured"], configured.ToJsonString());
        var before = await harness.Fixture.ReadTranscriptAsync();
        var armRequest = Assert.Single(before, static entry => entry.Kind == "request" && entry.Command == "setBreakpoints");
        var armed = DapArguments(armRequest);
        var originalSource = Assert.IsType<string>((string?)armed["source"]?["path"]);
        Assert.Equal(breakpointLine, (int?)Assert.Single(Assert.IsType<JsonArray>(armed["breakpoints"]))?["line"]);
        var listedBefore = await Call("list_breakpoints", new JsonObject { ["file"] = source }, "v2-preflight-list-before");
        var originalBreakpoint = Assert.Single(Assert.IsType<JsonArray>(listedBefore["data"]?[source]));
        Assert.True((bool?)originalBreakpoint?["verified"], listedBefore.ToJsonString());
        var filterRequest = before.Last(static entry => entry.Kind == "request" && entry.Command == "setExceptionBreakpoints");
        Assert.Equal("all", (string?)Assert.Single(Assert.IsType<JsonArray>(DapArguments(filterRequest)["filters"])));

        bool generated = tool == "runtime_smoke_run_probe";
        string baselineId = generated ? "debug_preflight" : "clear-original";
        JsonObject Input()
        {
            var probe = new JsonObject
            {
                ["kind"] = "output.field", ["phase"] = "after", ["name"] = "original",
                ["checkpoint"] = checkpointName, ["source"] = "fixture", ["reason"] = "ready", ["field"] = "nonce",
            };
            if (generated) return new() { ["probe"] = probe, ["debug_preflight"] = true };
            return new() { ["plan"] = new JsonObject
            {
                ["schema"] = "netcoredbg.runtime_smoke.v2",
                ["baseline"] = new JsonObject { ["steps"] = new JsonArray(new JsonObject
                {
                    ["id"] = baselineId, ["kind"] = "debug_hygiene_preflight", ["file"] = source,
                }) },
                ["cases"] = new JsonArray(new JsonObject
                {
                    ["id"] = "output", ["transitions"] = new JsonArray(new JsonObject
                    {
                        ["settle"] = new JsonObject { ["idle_ms"] = 0 }, ["probes"] = new JsonArray(probe),
                    }),
                }),
            } };
        }

        var validation = await Call(generated ? "runtime_smoke_validate_probe" : "runtime_smoke_validate_plan", Input(), "v2-preflight-validate");
        Assert.Null(validation["data"]?["run_id"]);
        if (generated) Assert.False((bool?)validation["data"]?["run_created"]);
        Assert.DoesNotContain((await harness.Fixture.ReadTranscriptAsync()).Skip(before.Count), static entry => entry.Kind == "request");
        Assert.True((bool?)validation["data"]?["can_run"], validation.ToJsonString());

        var foreign = await Call(tool, Input(), "v2-preflight-foreign", "v2-preflight-other");
        Assert.NotNull(foreign["error"]);
        Assert.Null(foreign["data"]?["run_id"]);
        Assert.DoesNotContain((await harness.Fixture.ReadTranscriptAsync()).Skip(before.Count), static entry => entry.Kind == "request");

        async Task<JsonObject> Finish()
        {
            var reply = await Call(tool, Input(), "v2-preflight-run");
            if (tool == "run_runtime_smoke") return reply;
            var runId = Assert.IsType<string>((string?)reply["data"]?["run_id"]);
            var waited = await Call("runtime_smoke_wait_for_result", new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 5000 }, "v2-preflight-wait");
            Assert.True((bool?)waited["data"]?["final"], waited.ToJsonString());
            var preflight = Assert.IsType<JsonObject>(waited["data"]?["result"]?["debug_preflight"]);
            Assert.Equal("PASS", (string?)preflight["status"]);
            var outcome = Assert.IsType<JsonObject>(Assert.Single(Assert.IsType<JsonArray>(preflight["steps"])));
            Assert.Equal(baselineId, (string?)outcome["id"]);
            Assert.Equal("debug_hygiene_preflight", (string?)outcome["kind"]);
            Assert.Equal("PASS", (string?)outcome["status"]);
            Assert.Equal(1, (int?)outcome["cleared"]?["breakpoints"]);
            Assert.Equal(0, (int?)outcome["cleared"]?["trace_log_entries"]);
            Assert.Equal(0, (int?)outcome["cleared"]?["exception_filters"]);
            Assert.Equal(0, (int?)outcome["tracepoints_removed"]);
            Assert.Empty(Assert.IsType<JsonArray>(outcome["remaining_breakpoints"]));
            Assert.Empty(Assert.IsType<JsonArray>(outcome["cleanup_errors"]));
            var bundle = await Call("runtime_smoke_evidence_bundle", new JsonObject { ["run_id"] = runId }, "v2-preflight-bundle");
            Assert.True(JsonNode.DeepEquals(preflight, bundle["data"]?["result"]?["debug_preflight"]), bundle.ToJsonString());
            return await Call("runtime_smoke_get_result", new JsonObject { ["run_id"] = runId }, "v2-preflight-result");
        }
        var running = Finish();
        try
        {
            var held = harness.Fixture.WaitForTranscriptKindAsync("runtime-breakpoints-response-gated", deadline.Token);
            if (await Task.WhenAny(held, running) == running)
                Assert.Fail($"Smoke completed without waiting for the original breakpoint replacement: {(await running).ToJsonString()}");
            await held;
            var change = Assert.Single((await harness.Fixture.ReadTranscriptAsync()).Skip(before.Count),
                static entry => entry.Kind == "request");
            Assert.Equal("setBreakpoints", change.Command);
            var replacement = DapArguments(change);
            Assert.Equal(originalSource, (string?)replacement["source"]?["path"]);
            Assert.Empty(Assert.IsType<JsonArray>(replacement["breakpoints"]));
            Assert.False(running.IsCompleted);
            harness.Fixture.ReleaseNextResponse();
            await harness.Fixture.WaitForTranscriptKindAsync("runtime-breakpoints-response-releasing", deadline.Token);
        }
        finally { harness.Fixture.ReleaseNextResponse(); }

        var result = Assert.IsType<JsonObject>((await running)["data"]);
        Assert.Equal("PASS", (string?)result["status"]);
        Assert.Equal("PASS", (string?)result["baseline"]?["status"]);
        var step = Assert.Single(Assert.IsType<JsonArray>(result["baseline"]?["steps"]));
        Assert.Equal(baselineId, (string?)step?["id"]);
        Assert.Equal("debug_hygiene_preflight", (string?)step?["kind"]);
        Assert.Equal("PASS", (string?)step?["status"]);
        Assert.Equal(1, (int?)step?["result"]?["cleared"]?["breakpoints"]);
        Assert.Equal(0, (int?)step?["result"]?["cleared"]?["exception_filters"]);
        var observation = Assert.Single(Assert.IsType<JsonArray>(result["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]));
        Assert.Equal("output.field.original", (string?)observation?["path"]);
        Assert.Equal("PASS", (string?)observation?["status"]);
        Assert.Equal(originalValue, (string?)observation?["value"]);
        var listed = await Call("list_breakpoints", new JsonObject { ["file"] = source }, "v2-preflight-list");
        Assert.Empty(Assert.IsType<JsonArray>(listed["data"]?[source]));
        var effects = (await harness.Fixture.ReadTranscriptAsync()).Skip(before.Count).Where(static entry => entry.Kind == "request");
        Assert.Equal("setBreakpoints", Assert.Single(effects).Command);
        var stopped = await Call("stop_debug", new JsonObject(), "v2-preflight-owner-stop");
        Assert.True((bool?)stopped["data"]?["success"], stopped.ToJsonString());
        var after = await harness.Fixture.ReadTranscriptAsync();
        Assert.Single(after, static entry => entry.Kind == "startup");
        Assert.Single(after, static entry => entry.Kind == "request" && entry.Command == "disconnect");
    }

    [Theory]
    [InlineData(true, "PASS", "runtime smoke scenario passed")]
    [InlineData(false, "FAIL", "debug freshness mismatch")]
    public async Task LegacyRuntimeSmoke_V1FreshnessChecksOriginalOwnedProcess(bool matchingPid, string status, string reason)
    {
        const string owner = "v1-freshness-owner";
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(SpawnDescendant: true, LifecycleMode: "all-stop"));
        harness.EnableLegacyCompat();
        harness.SetProjectRoot(Path.GetDirectoryName(harness.ProgramPath)!);
        using var deadline = new CancellationTokenSource(ObservationTimeout);
        async Task<JsonObject> Call(string tool, JsonObject args, string id, string caller = owner) =>
            Content(await harness.CallLegacyWithMetaAsync(tool, args, id, caller).WaitAsync(deadline.Token));

        var started = await Call("start_debug", new JsonObject
        {
            ["program"] = harness.ProgramPath, ["pre_build"] = false, ["stop_at_entry"] = true,
        }, "v1-freshness-start");
        Assert.True((bool?)started["data"]?["success"], started.ToJsonString());
        await harness.Fixture.WaitForEventAsync("process", deadline.Token);
        await harness.Fixture.WaitForEventAsync("stopped", deadline.Token);
        _ = await Call("get_threads", new JsonObject(), "v1-freshness-publish");
        var before = await harness.Fixture.ReadTranscriptAsync();
        var child = Assert.Single(before, static entry => entry.Kind == "descendant");
        var adapter = Assert.Single(before, static entry => entry.Kind == "startup");
        int actualPid = Assert.IsType<int>(child.ProcessId);
        int adapterPid = Assert.IsType<int>(adapter.ProcessId);
        Assert.NotEqual(actualPid, adapterPid);
        int expectedPid = matchingPid ? actualPid : adapterPid;
        var plan = new JsonObject
        {
            ["schema"] = "netcoredbg.runtime_smoke.v1",
            ["freshness"] = new JsonObject { ["expected_process_id"] = expectedPid },
            ["cleanup"] = new JsonObject { ["reset_runtime_smoke"] = false },
        };
        JsonObject Input() => new() { ["plan"] = plan.DeepClone() };

        var validation = await Call("runtime_smoke_validate_plan", Input(), "v1-freshness-validate");
        Assert.DoesNotContain((await harness.Fixture.ReadTranscriptAsync()).Skip(before.Count), static entry => entry.Kind == "request");
        Assert.True((bool?)validation["data"]?["can_run"], validation.ToJsonString());
        Assert.Null(validation["data"]?["run_id"]);

        var reply = await Call("run_runtime_smoke", Input(), "v1-freshness-run");
        var result = Assert.IsType<JsonObject>(reply["data"]);
        Assert.Equal(status, (string?)result["status"]);
        Assert.Equal(reason, (string?)result["reason"]);
        Assert.Equal(1, (int?)result["action_count"]);
        Assert.Empty(Assert.IsType<JsonArray>(result["failed_assertions"]));
        var step = Assert.Single(Assert.IsType<JsonArray>(result["completed_steps"]));
        Assert.Equal("freshness", (string?)step?["phase"]);
        Assert.Equal("verify_debug_freshness", (string?)step?["name"]);
        Assert.Equal(status, (string?)step?["status"]);
        var evidence = Assert.IsType<JsonObject>(step?["result"]);
        Assert.Equal(status, (string?)evidence["status"]);
        Assert.Equal(actualPid, (int?)evidence["process"]?["process_id"]);
        Assert.Equal(expectedPid, (int?)evidence["process"]?["expected_process_id"]);
        Assert.Empty(Assert.IsType<JsonArray>(evidence["warnings"]));
        Assert.Equal(0, (int?)evidence["modules"]?["count"]);
        Assert.Empty(Assert.IsType<JsonArray>(evidence["modules"]?["records"]));
        var mismatches = Assert.IsType<JsonArray>(evidence["mismatches"]);
        if (matchingPid) Assert.Empty(mismatches);
        else
        {
            var mismatch = Assert.Single(mismatches);
            Assert.Equal("process_id_mismatch", (string?)mismatch?["kind"]);
            Assert.Equal(expectedPid, (int?)mismatch?["expected"]);
            Assert.Equal(actualPid, (int?)mismatch?["actual"]);
        }

        var foreign = await Call("stop_debug", new JsonObject(), "v1-freshness-foreign-stop", "v1-freshness-other");
        Assert.Equal("Debug session is owned by another agent.", (string?)foreign["error"]);
        Assert.DoesNotContain((await harness.Fixture.ReadTranscriptAsync()).Skip(before.Count), static entry => entry.Kind == "request");
        var stopped = await Call("stop_debug", new JsonObject(), "v1-freshness-owner-stop");
        Assert.True((bool?)stopped["data"]?["success"], stopped.ToJsonString());
        var after = await harness.Fixture.ReadTranscriptAsync();
        Assert.Equal(adapterPid, Assert.Single(after, static entry => entry.Kind == "startup").ProcessId);
        Assert.Equal(new[] { "launch", "disconnect" }, after
            .Where(static entry => entry.Kind == "request" && entry.Command is "launch" or "disconnect").Select(static entry => entry.Command));
    }

    [Theory]
    [InlineData(false, "launch", null)]
    [InlineData(true, "step", null)]
    [InlineData(false, "launch", "pre_build")]
    [InlineData(true, "step", "stop_at_entry")]
    [InlineData(true, "step", "build_configuration")]
    public async Task LegacyRuntimeSmoke_V1PlanLaunchesAndStopsItsOriginalDebugger(bool durable, string launchPhase, string? legacyDefaultField)
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        const string checkpointName = "before-v1-owned-launch";
        const string launchOutput = "v1 plan-owned launch nonce";
        const string owner = "v1-plan-launch-owner";
        var script = new JsonObject
        {
            ["acknowledgeLaunchBeforeConfiguration"] = false,
            ["launch"] = new JsonArray(new JsonObject { ["category"] = "stdout", ["output"] = launchOutput + "\n" }),
        };
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(LifecycleMode: "all-stop"), outputScript: script);
        harness.EnableLegacyCompat();
        var root = Path.GetDirectoryName(harness.ProgramPath)!;
        harness.SetProjectRoot(root);
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(15));
        async Task<JsonObject> Call(string tool, JsonObject args, string id) =>
            Content(await harness.CallLegacyWithMetaAsync(tool, args, id, owner).WaitAsync(deadline.Token));

        var checkpoint = await Call("output_checkpoint", new JsonObject { ["name"] = checkpointName }, "owned-launch-checkpoint");
        Assert.Equal("PASS", (string?)checkpoint["data"]?["status"]);
        var plan = new JsonObject
        {
            ["schema"] = "netcoredbg.runtime_smoke.v1",
            ["assertions"] = new JsonArray(new JsonObject
            {
                ["name"] = "output_assert_since",
                ["args"] = new JsonObject { ["checkpoint"] = checkpointName, ["required"] = new JsonArray(launchOutput), ["regex"] = false },
            }),
            ["teardown"] = new JsonObject { ["stop_debug"] = "graceful" },
        };
        var planPath = Path.Combine(root, "v1-owned-launch.json");
        string[] argv = ["--fixture-mode", "argument with spaces"];
        var launchPlanArgs = new JsonObject { ["program"] = harness.ProgramPath };
        switch (legacyDefaultField)
        {
            case "pre_build": launchPlanArgs[legacyDefaultField] = null; break;
            case "stop_at_entry": launchPlanArgs[legacyDefaultField] = 0; break;
            case "build_configuration": launchPlanArgs[legacyDefaultField] = false; break;
        }
        if (durable)
        {
            launchPlanArgs["program"] = Path.Combine(root, "must-not-launch.dll");
            launchPlanArgs["args"] = new JsonArray(argv[0], argv[1]);
            plan["steps"] = new JsonArray(new JsonObject
            {
                ["op"] = "launch",
                ["program"] = harness.ProgramPath,
                ["args"] = launchPlanArgs,
            });
            await File.WriteAllTextAsync(planPath, plan.ToJsonString(), deadline.Token);
        }
        else plan["launch"] = launchPlanArgs;

        JsonObject Input() => durable ? new() { ["plan_path"] = planPath } : new() { ["plan"] = plan.DeepClone() };
        var validation = await Call("runtime_smoke_validate_plan", Input(), "owned-launch-validate");
        Assert.True((bool?)validation["data"]?["can_run"], validation.ToJsonString());
        Assert.Null(validation["data"]?["run_id"]);
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());

        var reply = await Call(durable ? "runtime_smoke_run_plan" : "run_runtime_smoke", Input(), "owned-launch-run");
        if (durable)
        {
            var runId = Assert.IsType<string>((string?)reply["data"]?["run_id"]);
            _ = await Call("runtime_smoke_wait_for_result", new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 5000 }, "owned-launch-wait");
            reply = await Call("runtime_smoke_get_result", new JsonObject { ["run_id"] = runId }, "owned-launch-final");
            Assert.True((bool?)reply["data"]?["final"], reply.ToJsonString());
            Assert.Equal(runId, (string?)reply["data"]?["run_id"]);
        }

        var result = Assert.IsType<JsonObject>(reply["data"]);
        Assert.True((string?)result["status"] == "PASS", reply.ToJsonString());
        Assert.Equal(2, (int?)result["action_count"]);
        var steps = Assert.IsType<JsonArray>(result["completed_steps"]);
        Assert.Equal(new[] { launchPhase, "assertion" }, steps.Select(step => (string?)step?["phase"]));
        Assert.Equal(new[] { "launch", "output_assert_since" }, steps.Select(step => (string?)step?["name"]));
        var launch = Assert.IsType<JsonObject>(steps[0]?["result"]?["result"]);
        Assert.True((bool?)launch["success"]);
        Assert.Equal(harness.ProgramPath, (string?)launch["program"]);
        var matches = Assert.IsType<JsonArray>(steps[1]?["result"]?["matches"]);
        Assert.Equal(launchOutput, (string?)Assert.Single(matches)?["text"]);
        Assert.Equal("PASS", (string?)result["cleanup"]?["status"]);
        var stop = Assert.IsType<JsonObject>(result["cleanup"]?["debug_stop"]);
        Assert.Equal("graceful", (string?)stop["mode"]);
        Assert.True((bool?)stop["result"]?["success"]);
        var effects = (await harness.Fixture.ReadTranscriptAsync())
            .Where(static entry => entry.Kind == "request" && entry.Command is "launch" or "disconnect").ToArray();
        Assert.Equal(new[] { "launch", "disconnect" }, effects.Select(entry => entry.Command));
        using var launchArguments = JsonDocument.Parse(Assert.IsType<string>(effects[0].Arguments));
        Assert.Equal(harness.ProgramPath, launchArguments.RootElement.GetProperty("program").GetString());
        if (durable) Assert.Equal(argv, launchArguments.RootElement.GetProperty("args").Deserialize<string[]>());
        var idle = await Call("get_debug_state", new JsonObject(), "owned-launch-idle");
        Assert.Equal("idle", (string?)idle["state"]);
    }

    [Theory]
    [InlineData(false, "unique")]
    [InlineData(true, "unique")]
    [InlineData(false, "duplicate")]
    [InlineData(true, "duplicate")]
    [InlineData(false, "stale")]
    public async Task LegacyRuntimeSmoke_V1NamedOperationsObserveAndStopOriginalDebugger(bool running, string stackCase)
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        const int thread = 2;
        var stackMode = stackCase switch
        {
            "duplicate" => "full-stack-with-total-frames",
            "stale" => "hold-then-continued-restop",
            _ => "empty-name-source-reference",
        };
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(LifecycleMode: "all-stop",
            StackTraceResponseMode: stackMode,
            PauseResponseMode: "ack-before-stopped-held", PauseEventThreadId: thread, NextResponseMode: "continue-ack-only",
            SuppressLifecycleEvents: running));
        harness.EnableLegacyCompat();
        const string owner = "v1-named-operations-owner";
        const int frame = 2;
        var frameName = stackCase == "unique" ? "source-reference-only" : "frame";
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(15));
        async Task<JsonObject> Call(string tool, JsonObject args, string id) =>
            Content(await harness.CallLegacyWithMetaAsync(tool, args, id, owner).WaitAsync(deadline.Token));
        static JsonObject Input(params JsonObject[] steps) => new()
        {
            ["plan"] = new JsonObject { ["schema"] = "netcoredbg.runtime_smoke.v1", ["assertions"] = new JsonArray(steps) },
        };
        static JsonObject Named(string name, JsonObject? args = null) => new()
        {
            ["name"] = name,
            ["args"] = args ?? new JsonObject(),
        };
        static JsonObject Evaluate(int thread, string frameName) => Named("debug.evaluate", new JsonObject
        {
            ["expression"] = "6 * 7", ["thread_id"] = thread, ["frame_name"] = frameName,
        });

        var launch = await Call("start_debug", new JsonObject
        {
            ["program"] = harness.ProgramPath, ["pre_build"] = false, ["stop_at_entry"] = !running,
        }, "v1-named-launch");
        Assert.True((bool?)launch["data"]?["success"], launch.ToJsonString());
        if (running) harness.Fixture.ReleasePauseStoppedEvent();
        else await harness.Fixture.WaitForEventAsync("stopped", deadline.Token);
        _ = await Call("get_threads", new JsonObject(), "v1-named-barrier");
        var startup = Assert.Single(await harness.Fixture.ReadTranscriptAsync(), entry => entry.Kind == "startup");
        using var adapter = Process.GetProcessById(Assert.IsType<int>(startup.ProcessId));

        foreach (var invalid in new[]
        {
            Named("debug.stop", new JsonObject { ["mode"] = "force" }),
            new JsonObject { ["op"] = "debug.stop" },
            Named("debug.evaluate", new JsonObject { ["expression"] = "6 * 7", ["thread_id"] = thread, ["frame_id"] = frame }),
            Named("debug.evaluate", new JsonObject { ["expression"] = "6 * 7", ["frame_name"] = frameName }),
            Evaluate(0, frameName),
            Named("debug.evaluate", new JsonObject { ["expression"] = "6 * 7", ["thread_id"] = 2.5, ["frame_name"] = frameName }),
        })
        {
            var validation = await Call("runtime_smoke_validate_plan", Input(invalid), "v1-named-invalid");
            Assert.False((bool?)validation["data"]?["can_run"], validation.ToJsonString());
        }
        var mismatches = new List<(JsonObject Step, string Reason)> { (Evaluate(thread + 1, frameName), "was not observed") };
        if (stackCase == "stale")
        {
            harness.Fixture.ReleaseStackTraceResponse();
            mismatches.Add((Evaluate(thread, frameName), "context changed before frame selection"));
        }
        else
        {
            mismatches.Add((Evaluate(thread, frameName.ToUpperInvariant()), "found 0 in the first 32 frames"));
            if (stackCase == "duplicate") mismatches.Add((Evaluate(thread, frameName), "found 32 in the first 32 frames"));
        }
        foreach (var (mismatch, reason) in mismatches)
        {
            var refused = await Call("run_runtime_smoke", Input(mismatch, Named("debug.stop")), "v1-named-refused");
            Assert.Equal("FAIL", (string?)refused["data"]?["status"]);
            var failed = Assert.Single(Assert.IsType<JsonArray>(refused["data"]?["failed_assertions"]));
            Assert.Equal("BLOCKED", (string?)failed?["result"]?["status"]);
            Assert.Contains(reason, (string?)failed?["result"]?["reason"]);
        }
        var refusedEffects = await harness.Fixture.ReadTranscriptAsync();
        Assert.DoesNotContain(refusedEffects, entry => entry.Kind == "request" && entry.Command is "evaluate" or "disconnect");
        int expectedPauses = !running ? 0 : stackCase == "duplicate" ? 2 : 1;
        Assert.Equal(expectedPauses, refusedEffects.Count(entry => entry.Kind == "request" && entry.Command == "pause"));
        Assert.Equal(expectedPauses, refusedEffects.Count(entry => entry.Kind == "request" && entry.Command == "continue"));
        if (stackCase != "unique")
        {
            var cleanup = await Call("run_runtime_smoke", Input(Named("debug.stop")), "v1-named-refused-cleanup");
            Assert.Equal("PASS", (string?)cleanup["data"]?["status"]);
            return;
        }

        var input = Input(Evaluate(thread, frameName), Named("process.registry.count"),
            Named("debug.stop", new JsonObject { ["mode"] = "graceful" }), Named("process.registry.count"));
        var reply = await Call("run_runtime_smoke", input, "v1-named-run");
        var result = Assert.IsType<JsonObject>(reply["data"]);
        Assert.True((string?)result["status"] == "PASS", reply.ToJsonString());
        Assert.Equal(4, (int?)result["action_count"]);
        var completed = Assert.IsType<JsonArray>(result["completed_steps"]);
        Assert.Equal(new[] { "debug.evaluate", "process.registry.count", "debug.stop", "process.registry.count" },
            completed.Select(step => (string?)step?["name"]));
        Assert.All(completed, step => Assert.Equal("PASS", (string?)step?["status"]));
        var evaluated = completed[0]?["result"];
        Assert.Equal("42", (string?)evaluated?["value"]);
        Assert.Equal("int", (string?)evaluated?["type"]);
        Assert.Equal(0, (int?)evaluated?["result"]?["variablesReference"]);
        Assert.Equal(thread, (int?)evaluated?["thread_id"]);
        Assert.Equal(frame, (int?)evaluated?["frame_id"]);
        Assert.Equal(thread, (int?)evaluated?["result"]?["thread_id"]);
        Assert.Equal(frame, (int?)evaluated?["result"]?["frame_id"]);
        var before = completed[1]?["result"];
        Assert.True((int?)before?["count"] > 0);
        Assert.Equal(1, (int?)before?["remaining_owners"]);
        Assert.Contains(Assert.IsType<JsonArray>(before?["alive"]), entry => (bool?)entry?["alive"] == true &&
            (OperatingSystem.IsWindows() ? (int?)entry?["pid"] == adapter.Id : (string?)entry?["role"] == "adapter_guardian"));
        Assert.True((bool?)completed[2]?["result"]?["result"]?["success"]);
        Assert.True(adapter.HasExited);
        var after = completed[3]?["result"];
        Assert.Equal(0, (int?)after?["count"]);
        Assert.Empty(Assert.IsType<JsonArray>(after?["alive"]));
        Assert.Equal(0, (int?)after?["remaining_owners"]);
        var effects = (await harness.Fixture.ReadTranscriptAsync())
            .Where(entry => entry.Kind == "request" && entry.Command is "evaluate" or "disconnect").ToArray();
        Assert.Equal(new[] { "evaluate", "disconnect" }, effects.Select(entry => entry.Command));
        using var evaluation = JsonDocument.Parse(Assert.IsType<string>(effects[0].Arguments));
        Assert.Equal(frame, evaluation.RootElement.GetProperty("frameId").GetInt32());
        Assert.Equal("6 * 7", evaluation.RootElement.GetProperty("expression").GetString());
        var selection = (await harness.Fixture.ReadTranscriptAsync())
            .Where(entry => entry.Kind == "request" && entry.Command is "pause" or "stackTrace" or "continue").ToArray();
        Assert.Equal(running ? new[] { "pause", "stackTrace", "continue", "pause", "stackTrace", "continue" }
            : new[] { "stackTrace", "stackTrace" }, selection.Select(entry => entry.Command));
        Assert.All(selection, entry =>
        {
            using var arguments = JsonDocument.Parse(Assert.IsType<string>(entry.Arguments));
            Assert.Equal(thread, arguments.RootElement.GetProperty("threadId").GetInt32());
        });
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task LegacyRuntimeSmoke_V1OwnerStopWaitsForDeclaredTeardown(bool restoreOnly)
    {
        const string group = "selected-group";
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(LifecycleMode: "all-stop"));
        harness.EnableLegacyCompat();
        var source = harness.ProgramPath;
        var root = Path.GetDirectoryName(source)!;
        harness.SetProjectRoot(root);
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(20));
        var entered = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var release = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var draining = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        harness.SetLegacySmokeTestSynchronization(() => { entered.TrySetResult(); return release.Task; }, () => draining.TrySetResult());
        async Task<JsonObject> Call(string tool, JsonObject args) =>
            Content(await harness.CallLegacyWithMetaAsync(tool, args, "owned-teardown-" + tool, "owned-teardown", deadline.Token));

        var launch = await Call("start_debug", new() { ["program"] = source, ["pre_build"] = false, ["stop_at_entry"] = true });
        Assert.True((bool?)launch["data"]?["success"], launch.ToJsonString());
        await harness.Fixture.WaitForEventAsync("stopped", deadline.Token);
        var originalSession = harness.LegacySessionId;
        var slot = harness.OwnedSlot(originalSession);
        Assert.NotNull(slot);
        var teardown = new JsonObject { ["reset_runtime_smoke"] = false };
        var target = Path.Combine(root, "owned-teardown-target.txt");
        var baseline = Path.Combine(root, "owned-teardown-original.txt");
        var original = "original\r\nbytes\n"u8.ToArray();
        var modified = "modified\n"u8.ToArray();
        if (restoreOnly)
        {
            await File.WriteAllBytesAsync(baseline, original, deadline.Token);
            await File.WriteAllBytesAsync(target, modified, deadline.Token);
            teardown["restore_files"] = new JsonArray(new JsonObject { ["path"] = target, ["baseline_file"] = baseline });
        }
        else
        {
            var caller = await Call("add_breakpoint", new() { ["file"] = source, ["line"] = 4 });
            Assert.True((bool?)caller["data"]?["verified"], caller.ToJsonString());
            var selected = await Call("instrumentation_group_create", new()
            {
                ["name"] = group,
                ["breakpoints"] = new JsonArray(new JsonObject { ["file"] = source, ["line"] = 6 }),
            });
            Assert.Equal("PASS", (string?)selected["data"]?["status"]);
            teardown["instrumentation_groups"] = new JsonArray(group);
            teardown["stop_debug"] = true;
        }
        var before = await harness.Fixture.ReadTranscriptAsync();
        var plan = new JsonObject { ["schema"] = "netcoredbg.runtime_smoke.v1", ["teardown"] = teardown };
        var run = Call("run_runtime_smoke", new() { ["plan"] = plan });
        Task<JsonObject>? stop = null;
        try
        {
            await entered.Task.WaitAsync(deadline.Token);
            stop = Call("stop_debug", new());
            Assert.Same(draining.Task, await Task.WhenAny(draining.Task, stop).WaitAsync(deadline.Token));
            if (restoreOnly)
            {
                var refused = await stop;
                Assert.Contains("debugger stop was not attempted", (string?)refused["error"] ?? "");
                Assert.Same(slot, harness.OwnedSlot(originalSession));
                Assert.DoesNotContain(await harness.Fixture.ReadTranscriptAsync(), entry => entry.Kind == "request" && entry.Command == "disconnect");
                Assert.Equal(modified, await File.ReadAllBytesAsync(target, deadline.Token));
            }
            release.TrySetResult();
            var result = await run;
            var cleanup = Assert.IsType<JsonObject>(result["data"]?["cleanup"]);
            Assert.Equal("PASS", (string?)cleanup["status"]);
            if (restoreOnly)
            {
                Assert.Equal(new[] { $"restore_file:{target}" }, cleanup["attempted"]?.Deserialize<string[]>());
                var restored = Assert.Single(Assert.IsType<JsonArray>(cleanup["restored_files"]));
                Assert.Equal(target, (string?)restored?["path"]);
                var restoredBytes = System.Text.Encoding.UTF8.GetBytes($"original{Environment.NewLine}bytes{Environment.NewLine}");
                Assert.Equal(restoredBytes, await File.ReadAllBytesAsync(target, deadline.Token));
                Assert.Equal(original, await File.ReadAllBytesAsync(baseline, deadline.Token));
                Assert.True((bool?)(await Call("stop_debug", new()))["data"]?["success"]);
            }
            else
            {
                Assert.True((bool?)(await stop)["data"]?["success"]);
                Assert.Equal(new[] { $"instrumentation_group_clear:{group}", "stop_debug:graceful" }, cleanup["attempted"]?.Deserialize<string[]>());
                var effects = (await harness.Fixture.ReadTranscriptAsync()).Skip(before.Count)
                    .Where(entry => entry.Kind == "request" && entry.Command is "setBreakpoints" or "disconnect").ToArray();
                Assert.Equal(new[] { "setBreakpoints", "disconnect" }, effects.Select(entry => entry.Command));
                var replacement = JsonNode.Parse(Assert.IsType<string>(effects[0].Arguments));
                var armed = JsonNode.Parse(Assert.IsType<string>(before.Last(entry => entry.Kind == "request" && entry.Command == "setBreakpoints").Arguments));
                Assert.Equal((string?)armed?["source"]?["path"], (string?)replacement?["source"]?["path"]);
                Assert.Equal(new int?[] { 4, 6 }, Assert.IsType<JsonArray>(armed?["breakpoints"]).Select(point => (int?)point?["line"]).Order());
                Assert.Equal(4, (int?)Assert.Single(Assert.IsType<JsonArray>(replacement?["breakpoints"]))?["line"]);
            }
            Assert.Single(await harness.Fixture.ReadTranscriptAsync(), entry => entry.Kind == "request" && entry.Command == "disconnect");
            Assert.Null(harness.OwnedSlot(originalSession));
        }
        finally
        {
            release.TrySetResult();
            await Record.ExceptionAsync(async () => await run);
            if (stop is not null) await Record.ExceptionAsync(async () => await stop);
        }
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_V1NamedStopAllowsFreshIdleOutputCheckpoint()
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(LifecycleMode: "all-stop"));
        harness.EnableLegacyCompat();
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(15));
        async Task<JsonObject> Call(string tool, JsonObject args) =>
            Content(await harness.CallLegacyWithMetaAsync(tool, args, "idle-checkpoint-" + tool, "idle-checkpoint", deadline.Token));
        var launch = await Call("start_debug", new() { ["program"] = harness.ProgramPath, ["pre_build"] = false, ["stop_at_entry"] = true });
        Assert.True((bool?)launch["data"]?["success"], launch.ToJsonString());
        await harness.Fixture.WaitForEventAsync("stopped", deadline.Token);
        var original = harness.LegacySessionId;
        var result = await Call("run_runtime_smoke", new()
        {
            ["plan"] = JsonNode.Parse("""
                {"schema":"netcoredbg.runtime_smoke.v1","assertions":[{"name":"debug.stop","args":{"mode":"graceful"}},
                 {"op":"debug.output_checkpoint","name":"idle-after-named-stop"}],"teardown":{"reset_runtime_smoke":false}}
                """),
        });
        Assert.Single(await harness.Fixture.ReadTranscriptAsync(), entry => entry.Kind == "request" && entry.Command == "disconnect");
        Assert.Null(harness.OwnedSlot(original));
        var steps = Assert.IsType<JsonArray>(result["data"]?["completed_steps"]);
        Assert.Equal(new[] { "debug.stop", "output_checkpoint" }, steps.Select(step => (string?)step?["name"]));
        Assert.All(steps, step => Assert.Equal("PASS", (string?)step?["status"]));
        var read = await Call("output_assert_since", new() { ["checkpoint"] = "idle-after-named-stop" });
        Assert.Equal("idle", (string?)read["state"]);
        Assert.Equal("PASS", (string?)read["data"]?["status"]);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task LegacyRuntimeSmoke_V2UnknownCaseStopDoesNotReplayCleanupDuringOwnerDrain(bool restart)
    {
        const string owner = "nested-case-stop-owner";
        int disposeAttempts = 0;
        var disposing = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var releaseDisposal = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(LifecycleMode: "all-stop"),
            disposeSession: async session =>
            {
                if (Interlocked.Increment(ref disposeAttempts) == 1)
                {
                    disposing.TrySetResult();
                    await releaseDisposal.Task;
                    throw new InvalidOperationException("controlled first disposal failure");
                }
                await RegistryHostHarness.DisposeSessionAsync(session);
            });
        harness.EnableLegacyCompat();
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(20));
        var draining = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        harness.SetLegacySmokeTestSynchronization(static () => Task.CompletedTask, () => draining.TrySetResult());
        async Task<JsonObject> Call(string tool, JsonObject args, string caller = owner) =>
            Content(await harness.CallLegacyWithMetaAsync(tool, args, "nested-stop-" + tool, caller, deadline.Token));
        SemaphoreSlim? admission = null;
        Task<JsonObject>? stop = null;
        try
        {
            var launch = await Call("start_debug", new() { ["program"] = harness.ProgramPath, ["pre_build"] = false, ["stop_at_entry"] = true });
            Assert.True((bool?)launch["data"]?["success"], launch.ToJsonString());
            var original = harness.LegacySessionId;
            var slot = harness.OwnedSlot(original);
            Assert.NotNull(slot);
            await harness.Fixture.WaitForEventAsync("stopped", deadline.Token);
            var stack = await Call("get_call_stack", new());
            Assert.NotEmpty(Assert.IsType<JsonArray>(stack["data"]?["frames"]));
            var gate = harness.LegacySessionAdmissionGate;
            await gate.WaitAsync(deadline.Token);
            admission = gate;
            var run = await Call("runtime_smoke_run_plan", new()
            {
                ["plan"] = JsonNode.Parse("""
                    {"schema":"netcoredbg.runtime_smoke.v2","cases":[{"id":"owned-case",
                     "transitions":[{"settle":{"idle_ms":0},"probes":[{"kind":"debug.evaluate","phase":"after","expression":"fixture:hold"}]}],
                     "cleanup":[{"kind":"debug.stop","mode":"graceful"}]}]}
                    """),
            });
            var runId = Assert.IsType<string>((string?)run["data"]?["run_id"]);
            await harness.WaitForLegacyCompositeEvaluationAsync(deadline.Token);
            stop = restart ? Call("restart_debug", new() { ["rebuild"] = false }) : Call("stop_debug", new());
            Assert.Same(draining.Task, await Task.WhenAny(draining.Task, stop).WaitAsync(deadline.Token));
            admission.Release();
            admission = null;
            Assert.Same(disposing.Task, await Task.WhenAny(disposing.Task, stop).WaitAsync(deadline.Token));
            releaseDisposal.TrySetResult();
            var outer = await stop;
            var result = await Call("runtime_smoke_get_result", new() { ["run_id"] = runId });
            Assert.True((bool?)result["data"]?["final"], result.ToJsonString());
            var cleanup = Assert.IsType<JsonObject>(result["data"]?["cleanup"]);
            Assert.Null(cleanup["debug_stop"]);
            var caseFailures = Assert.IsType<JsonArray>(cleanup["failures"]).OfType<JsonObject>()
                .Where(row => (string?)row["kind"] == "case.cleanup").ToArray();
            Assert.True(caseFailures.Length == 1, result.ToJsonString());
            var caseFailure = caseFailures[0];
            Assert.Equal("owned-case", (string?)caseFailure["case_id"]);
            var failure = Assert.Single(Assert.IsType<JsonArray>(caseFailure?["failures"]));
            Assert.Equal("debug.stop", (string?)failure?["kind"]);
            Assert.Equal("graceful", (string?)failure?["result"]?["mode"]);
            Assert.Equal("FAIL", (string?)failure?["result"]?["status"]);
            Assert.Equal("DEBUG_SESSION_CLEANUP_UNCONFIRMED", (string?)failure?["result"]?["reason"]);
            Assert.Equal("unknown", (string?)outer["state"]);
            Assert.Contains("Do not repeat it automatically", (string?)outer["error"] ?? "");
            Assert.Equal(1, Volatile.Read(ref disposeAttempts));
            Assert.Same(slot, harness.OwnedSlot(original));
            var transcript = await harness.Fixture.ReadTranscriptAsync();
            Assert.DoesNotContain(transcript, entry => entry.Kind == "request" && entry.Command == "evaluate");
            Assert.Single(transcript, entry => entry.Kind == "request" && entry.Command == "launch");
            Assert.Single(transcript, entry => entry.Kind == "request" && entry.Command == "disconnect");
            var foreign = await Call("stop_debug", new(), "foreign-owner");
            Assert.Equal("Debug session is owned by another agent.", (string?)foreign["error"]);
            Assert.Equal(1, Volatile.Read(ref disposeAttempts));
            var retry = await Call("stop_debug", new());
            Assert.True((bool?)retry["data"]?["success"], retry.ToJsonString());
            Assert.Equal(2, Volatile.Read(ref disposeAttempts));
            Assert.Null(harness.OwnedSlot(original));
            Assert.Single(await harness.Fixture.ReadTranscriptAsync(), entry => entry.Kind == "request" && entry.Command == "disconnect");
        }
        finally
        {
            admission?.Release();
            releaseDisposal.TrySetResult();
            harness.Fixture.ReleaseStackTraceResponse();
            if (stop is not null) await Record.ExceptionAsync(async () => await stop);
        }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task LegacyRuntimeSmoke_DirectV1PublicStopPreservesNextSessionSmoke(bool expireOwner)
    {
        const string firstOwner = "v1-direct-stop-owner";
        const string nextOwner = "v1-direct-next-owner";
        const string nextMarker = "next-session-output";
        var script = new JsonObject
        {
            ["launch"] = new JsonArray(new JsonObject { ["category"] = "stdout", ["output"] = "fixture launch nonce\n" }),
        };
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(LifecycleMode: "all-stop"), outputScript: script);
        harness.EnableLegacyCompat();
        var beforeCleanup = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var releaseCleanup = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var drainPending = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        harness.SetLegacySmokeTestSynchronization(() =>
        {
            beforeCleanup.TrySetResult();
            return releaseCleanup.Task;
        }, () => drainPending.TrySetResult());
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(15));
        async Task<JsonObject> Call(string tool, JsonObject args, string id, string owner = firstOwner) =>
            Content(await harness.CallLegacyWithMetaAsync(tool, args, id, owner).WaitAsync(deadline.Token));
        JsonObject LaunchArgs() => new() { ["program"] = harness.ProgramPath, ["pre_build"] = false, ["stop_at_entry"] = true };
        var launch = await Call("start_debug", LaunchArgs(), "v1-direct-launch");
        Assert.True((bool?)launch["data"]?["success"], launch.ToJsonString());
        await harness.Fixture.WaitForEventAsync("stopped", deadline.Token);
        var directPlan = JsonNode.Parse("""
            {"schema":"netcoredbg.runtime_smoke.v1",
             "actions":[{"op":"debug.output_checkpoint","name":"original-session-output"}],
             "teardown":{"stop_debug":true}}
            """)!.AsObject();
        var run = Call("run_runtime_smoke", new JsonObject { ["plan"] = directPlan }, "v1-direct-run");
        Task<JsonObject>? stop = null;
        try
        {
            await beforeCleanup.Task.WaitAsync(deadline.Token);
            var checkpoint = await Call("output_assert_since", new JsonObject { ["checkpoint"] = "original-session-output" }, "v1-direct-checkpoint");
            Assert.Equal("PASS", (string?)checkpoint["data"]?["status"]);
            if (expireOwner) harness.ExpireLegacyDebuggerLease();
            var foreign = await Call("stop_debug", new JsonObject(), "v1-direct-foreign-stop", nextOwner);
            Assert.Equal("Debug session is owned by another agent.", (string?)foreign["error"]);
            Assert.DoesNotContain(await harness.Fixture.ReadTranscriptAsync(), static entry => entry.Kind == "request" && entry.Command == "disconnect");
            stop = Call("stop_debug", new JsonObject(), "v1-direct-public-stop");
            await Task.WhenAny(drainPending.Task, stop).WaitAsync(deadline.Token);
            releaseCleanup.TrySetResult();

            var stopped = await stop;
            Assert.True((bool?)stopped["data"]?["success"], stopped.ToJsonString());
            var cancelled = await run;
            Assert.Equal("IMPASSE", (string?)cancelled["data"]?["status"]);
            Assert.True((bool?)cancelled["data"]?["stopped"]);
            Assert.Equal("PASS", (string?)cancelled["data"]?["cleanup"]?["debug_stop"]?["status"]);
            Assert.Single(await harness.Fixture.ReadTranscriptAsync(), static entry => entry.Kind == "request" && entry.Command == "disconnect");
            var nextCheckpoint = await Call("output_checkpoint", new JsonObject { ["name"] = nextMarker }, "v1-direct-next-marker", nextOwner);
            Assert.Equal("PASS", (string?)nextCheckpoint["data"]?["status"]);
            var nextLaunch = await Call("start_debug", LaunchArgs(), "v1-direct-next-launch", nextOwner);
            Assert.True((bool?)nextLaunch["data"]?["success"], nextLaunch.ToJsonString());
            _ = await Call("get_threads", new JsonObject(), "v1-direct-next-output-barrier", nextOwner);
            var nextPlan = JsonNode.Parse("""
                {"schema":"netcoredbg.runtime_smoke.v2","cases":[{"id":"successor","transitions":[{"settle":{"idle_ms":0},
                 "probes":[{"kind":"output.since","phase":"after","name":"marker","checkpoint":"next-session-output",
                            "required":["fixture launch nonce"],"regex":false}]}]}]}
                """)!.AsObject();
            var next = await Call("run_runtime_smoke", new JsonObject { ["plan"] = nextPlan }, "v1-direct-next-v2", nextOwner);
            Assert.True((string?)next["data"]?["status"] == "PASS", next.ToJsonString());
            var probe = next["data"]?["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0];
            Assert.Equal("output:" + nextMarker, (string?)probe?["evidence_ref"]);
            Assert.Equal(1, (int?)probe?["value"]?["matched_line_count"]);
            Assert.Single(await harness.Fixture.ReadTranscriptAsync(), static entry => entry.Kind == "request" && entry.Command == "disconnect");
            if (expireOwner)
            {
                harness.ExpireLegacyDebuggerLease();
                var acquired = await Call("stop_debug", new JsonObject(), "v1-direct-next-expired-stop");
                Assert.True((bool?)acquired["data"]?["success"], acquired.ToJsonString());
                Assert.Equal(2, (await harness.Fixture.ReadTranscriptAsync()).Count(static entry => entry.Kind == "request" && entry.Command == "disconnect"));
            }
        }
        finally
        {
            releaseCleanup.TrySetResult();
            await Record.ExceptionAsync(async () => await run);
            if (stop is not null) await Record.ExceptionAsync(async () => await stop);
        }
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_DurableV1StopOmitsCompletedStepsAndFailedAssertions()
    {
        var script = new JsonObject
        {
            ["disconnect"] = new JsonObject { ["entries"] = new JsonArray(), ["waitForRelease"] = true },
        };
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(LifecycleMode: "all-stop"), outputScript: script);
        harness.EnableLegacyCompat();
        const string owner = "v1-durable-stop-owner";
        using var deadline = new CancellationTokenSource(ObservationTimeout);
        async Task<JsonObject> Call(string tool, JsonObject args, string id) =>
            Content(await harness.CallLegacyWithMetaAsync(tool, args, id, owner).WaitAsync(deadline.Token));
        var launch = await Call("start_debug", new JsonObject
        {
            ["program"] = harness.ProgramPath, ["pre_build"] = false, ["stop_at_entry"] = true,
        }, "v1-durable-launch");
        Assert.True((bool?)launch["data"]?["success"], launch.ToJsonString());
        await harness.Fixture.WaitForEventAsync("stopped", deadline.Token);
        var plan = JsonNode.Parse("""
            {"schema":"netcoredbg.runtime_smoke.v1",
             "actions":[{"op":"debug.output_checkpoint","name":"before-stop"}],
             "assertions":[{"name":"output_assert_since","args":{"checkpoint":"before-stop","required":["never printed"],"regex":false}}],
             "teardown":{"stop_debug":true}}
            """)!.AsObject();
        Task<JsonObject>? stop = null;
        try
        {
            var started = await Call("runtime_smoke_run_plan", new JsonObject { ["plan"] = plan }, "v1-durable-admit");
            string runId = Assert.IsType<string>((string?)started["data"]?["run_id"]);
            JsonObject RunArgs() => new() { ["run_id"] = runId };
            await harness.Fixture.WaitForTranscriptKindAsync("output-disconnect-gated", deadline.Token);
            stop = Call("runtime_smoke_stop", RunArgs(), "v1-durable-stop");
            while (true)
            {
                var tail = await Call("runtime_smoke_tail_events", RunArgs(), "v1-durable-stop-events");
                Assert.False((bool?)tail["data"]?["final"], tail.ToJsonString());
                var requested = Assert.IsType<JsonArray>(tail["data"]?["events"])
                    .SingleOrDefault(item => (string?)item?["kind"] == "stop_requested");
                if (requested is not null)
                {
                    Assert.Equal("STOPPING", (string?)requested["status"]);
                    Assert.Equal(runId, (string?)requested["run_id"]);
                    break;
                }
                await Task.Yield();
            }
            harness.Fixture.ReleaseThreadsResponse();

            var stopped = await stop;
            Assert.True((bool?)stopped["data"]?["final"], stopped.ToJsonString());
            var reply = await Call("runtime_smoke_get_result", RunArgs(), "v1-durable-final");
            var result = Assert.IsType<JsonObject>(reply["data"]);
            Assert.True((bool?)result["final"], result.ToJsonString());
            Assert.Equal("STOPPED", (string?)result["lifecycle_status"]);
            Assert.Equal("PASS", (string?)result["cleanup"]?["status"]);
            Assert.Equal("PASS", (string?)result["cleanup"]?["debug_stop"]?["status"]);
            Assert.Single(await harness.Fixture.ReadTranscriptAsync(), static entry => entry.Kind == "request" && entry.Command == "disconnect");
            Assert.Equal(0, (int?)result["action_count"]);
            Assert.Empty(Assert.IsType<JsonArray>(result["completed_steps"]));
            Assert.Empty(Assert.IsType<JsonArray>(result["failed_assertions"]));
            var compact = Assert.IsType<JsonObject>(result["compact"]);
            Assert.Equal(0, (int?)compact["action_count"]);
            Assert.Empty(Assert.IsType<JsonArray>(compact["completed_steps"]));
            Assert.Empty(Assert.IsType<JsonArray>(compact["failed_assertions"]));
        }
        finally
        {
            harness.Fixture.ReleaseThreadsResponse();
            if (stop is not null) await Record.ExceptionAsync(async () => await stop);
        }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task LegacyRuntimeSmoke_ZeroWaitKeepsHeldRunAndReturnsOriginalFinalBundle(bool agentMode)
    {
        var script = new JsonObject
        {
            ["disconnect"] = new JsonObject { ["entries"] = new JsonArray(), ["waitForRelease"] = true },
        };
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(LifecycleMode: "all-stop"), outputScript: script);
        harness.EnableLegacyCompat();
        const string owner = "durable-wait-owner";
        using var deadline = new CancellationTokenSource(ObservationTimeout);
        async Task<JsonObject> Call(string tool, JsonObject args, string id, string caller = owner) =>
            Content(await harness.CallLegacyWithMetaAsync(tool, args, id, caller, deadline.Token));
        var launch = await Call("start_debug", new JsonObject
        {
            ["program"] = harness.ProgramPath, ["pre_build"] = false, ["stop_at_entry"] = true,
        }, "wait-launch");
        Assert.True((bool?)launch["data"]?["success"], launch.ToJsonString());
        await harness.Fixture.WaitForEventAsync("stopped", deadline.Token);
        var plan = JsonNode.Parse("""
            {"schema":"netcoredbg.runtime_smoke.v1",
             "actions":[{"op":"debug.output_checkpoint","name":"before-stop"}],
             "assertions":[{"name":"output_assert_since","args":{"checkpoint":"before-stop","forbidden":["unexpected-output"],"regex":false}}],
             "teardown":{"stop_debug":true}}
            """)!.AsObject();
        try
        {
            var started = await Call("runtime_smoke_start", new JsonObject { ["plan"] = plan }, "wait-start");
            string runId = Assert.IsType<string>((string?)started["data"]?["run_id"]);
            Assert.False(started["data"]!.AsObject().ContainsKey("app_diagnostics_history"));
            await harness.Fixture.WaitForTranscriptKindAsync("output-disconnect-gated", deadline.Token);
            JsonObject WaitArgs(int milliseconds) => new()
            {
                ["run_id"] = runId, ["timeout_ms"] = milliseconds, ["poll_interval_ms"] = 100,
                ["after_cursor"] = 1, ["event_limit"] = 1, ["agent_mode"] = agentMode,
            };
            var timed = Assert.IsType<JsonObject>((await Call("runtime_smoke_wait_for_result", WaitArgs(0), "wait-held"))["data"]);
            Assert.Equal(runId, (string?)timed["run_id"]);
            Assert.Equal("BLOCKED", (string?)timed["status"]);
            Assert.False((bool?)timed["final"]);
            Assert.Null(timed["result"]);
            Assert.Equal("Poll again with runtime_smoke_evidence_bundle or increase timeout_ms.", (string?)timed["next_step"]);
            Assert.Equal(1, (int?)timed["event_cursor"]?["after_cursor"]);
            Assert.Equal(1, (int?)timed["event_cursor"]?["limit"]);
            Assert.Empty(Assert.IsType<JsonArray>(timed["events"]));
            if (agentMode)
            {
                Assert.Equal("runtime_smoke_wait_for_result", (string?)timed["agent_mode"]?["primary_next_action"]);
                Assert.Equal(runId, (string?)timed["agent_mode"]?["next_request"]?["arguments"]?["run_id"]);
            }
            var foreign = await Call("runtime_smoke_wait_for_result", WaitArgs(0), "wait-foreign", "other-owner");
            Assert.Equal("Debug session is owned by another agent.", (string?)foreign["error"]);
            Assert.Null(foreign["data"]);
            Assert.Single(await harness.Fixture.ReadTranscriptAsync(), static entry => entry.Kind == "request" && entry.Command == "disconnect");
            harness.Fixture.ReleaseThreadsResponse();

            var final = Assert.IsType<JsonObject>((await Call("runtime_smoke_wait_for_result", WaitArgs(5000), "wait-final"))["data"]);
            Assert.True((bool?)final["final"]);
            Assert.Equal(runId, (string?)final["run_id"]);
            Assert.Equal("PASS", (string?)final["result"]?["status"]);
            Assert.Equal("PASS", (string?)final["result"]?["cleanup"]?["status"]);
            var complete = Assert.Single(Assert.IsType<JsonArray>(final["events"]));
            Assert.Equal(runId, (string?)complete?["run_id"]);
            Assert.Equal(2, (int?)complete?["cursor"]);
            Assert.Equal("completed", (string?)complete?["kind"]);
            Assert.Equal("PASS", (string?)complete?["result_compact"]?["cleanup"]?["status"]);
            Assert.True(JsonNode.DeepEquals(final["result"]?["compact"], complete?["result_compact"]));
            if (agentMode)
                Assert.Equal("runtime_smoke_get_event_delta", (string?)final["agent_mode"]?["primary_next_action"]);
            Assert.Single(await harness.Fixture.ReadTranscriptAsync(), static entry => entry.Kind == "request" && entry.Command == "disconnect");
        }
        finally
        {
            harness.Fixture.ReleaseThreadsResponse();
        }
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_OutputProbePhasesPreserveBeforeObservationAndAssertAfter()
    {
        var script = new JsonObject
        {
            ["launch"] = new JsonArray(new JsonObject
            {
                ["category"] = "stdout", ["output"] = "source=oracle reason=ready marker=original\n",
            }),
        };
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(LifecycleMode: "all-stop"), outputScript: script);
        harness.EnableLegacyCompat();
        const string owner = "smoke-output-phases";
        var mark = Content(await harness.CallLegacyWithMetaAsync("output_checkpoint", new JsonObject { ["name"] = "before" }, "phase-mark", owner));
        Assert.Equal("PASS", (string?)mark["data"]?["status"]);
        var launch = Content(await harness.CallLegacyWithMetaAsync("start_debug", new JsonObject
        {
            ["program"] = harness.ProgramPath, ["pre_build"] = false, ["stop_at_entry"] = true,
        }, "phase-launch", owner));
        Assert.True((bool?)launch["data"]?["success"]);
        try
        {
            using var observation = new CancellationTokenSource(TimeSpan.FromSeconds(10));
            await harness.Fixture.WaitForEventAsync("stopped", observation.Token);
            _ = await harness.CallLegacyWithMetaAsync("get_threads", new JsonObject(), "phase-barrier", owner);
            var args = new JsonObject { ["plan"] = JsonNode.Parse("""
                {"schema":"netcoredbg.runtime_smoke.v2", "cases":[{"id":"output", "transitions":[{
                    "settle":{"idle_ms":0}, "probes":[
                        {"kind":"output.since", "name":"implicit", "checkpoint":"before",
                         "required":["marker=original"], "regex":false},
                        {"kind":"output.field", "name":"explicit", "phases":["before","after"],
                         "checkpoint":"before", "source":"oracle", "reason":"ready", "field":"marker", "expected":"different"}
                    ]}]}]}
                """) };
            var validation = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_validate_plan", args, "phase-validate", owner));
            Assert.True((bool?)validation["data"]?["can_run"], validation.ToJsonString());
            var response = Content(await harness.CallLegacyWithMetaAsync("run_runtime_smoke", args, "phase-run", owner));
            Assert.Equal("FAIL", (string?)response["data"]?["status"]);
            var probes = response["data"]?["cases"]?[0]?["transitions"]?[0]?["probes"];
            foreach (var phase in new[] { "before", "after" })
            {
                var rows = Assert.IsType<JsonArray>(probes?[phase]);
                Assert.Equal(2, rows.Count);
                Assert.Equal("output.since.implicit", (string?)rows[0]?["path"]);
                Assert.Equal("PASS", (string?)rows[0]?["status"]);
                Assert.Equal(1, (int?)rows[0]?["value"]?["matched_line_count"]);
                Assert.Equal("output.field.explicit", (string?)rows[1]?["path"]);
                Assert.Equal(phase == "before" ? "PASS" : "FAIL", (string?)rows[1]?["status"]);
                Assert.Equal("original", (string?)rows[1]?["value"]);
                Assert.Equal("different", (string?)rows[1]?["expected"]);
            }
        }
        finally
        {
            await harness.CallLegacyWithMetaAsync("stop_debug", new JsonObject(), "phase-stop", owner).WaitAsync(TimeSpan.FromSeconds(10));
        }
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_OutputSinceUsesOwnedCheckpointAndPreservesAssertionResults()
    {
        var script = new JsonObject
        {
            ["launch"] = new JsonArray(new JsonObject { ["category"] = "stdout", ["output"] = "ready [1]\nfatal [x]\n" }),
        };
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(LifecycleMode: "all-stop"), outputScript: script);
        harness.EnableLegacyCompat();
        const string owner = "smoke-output-owner";
        JsonObject Probe(string checkpoint = "before") => new()
        {
            ["kind"] = "output.since",
            ["phase"] = "after",
            ["name"] = "assertion",
            ["checkpoint"] = checkpoint,
            ["regex"] = false,
            ["required"] = new JsonArray("ready ["),
            ["forbidden"] = new JsonArray("absent fatal"),
        };
        JsonObject Plan(JsonObject probe) => new()
        {
            ["schema"] = "netcoredbg.runtime_smoke.v2",
            ["cases"] = new JsonArray(new JsonObject
            {
                ["id"] = "output",
                ["transitions"] = new JsonArray(new JsonObject
                {
                    ["settle"] = new JsonObject { ["idle_ms"] = 0 },
                    ["probes"] = new JsonArray(probe),
                }),
            }),
        };

        var checkpoint = Content(await harness.CallLegacyWithMetaAsync("output_checkpoint", new JsonObject { ["name"] = "before" }, "output-checkpoint", owner));
        Assert.Equal("PASS", checkpoint["data"]?["status"]?.GetValue<string>());
        var started = false;
        try
        {
            var launch = Content(await harness.CallLegacyWithMetaAsync("start_debug", new JsonObject
            {
                ["program"] = harness.ProgramPath,
                ["pre_build"] = false,
                ["stop_at_entry"] = true,
            }, "output-launch", owner));
            Assert.True(launch["data"]?["success"]?.GetValue<bool>());
            started = true;
            using var observation = new CancellationTokenSource(TimeSpan.FromSeconds(10));
            await harness.Fixture.WaitForEventAsync("stopped", observation.Token);
            _ = await harness.CallLegacyWithMetaAsync("get_threads", new JsonObject(), "output-barrier", owner);

            var validation = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_validate_plan",
                new JsonObject { ["plan"] = Plan(Probe()) }, "output-validation", owner));
            Assert.True(validation["data"]?["can_run"]?.GetValue<bool>());
            var response = Content(await harness.CallLegacyWithMetaAsync("run_runtime_smoke",
                new JsonObject { ["plan"] = Plan(Probe()) }, "output-sync", owner));
            Assert.Equal("PASS", response["data"]?["status"]?.GetValue<string>());
            var observed = response["data"]?["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0];
            Assert.Equal("output.since.assertion", observed?["path"]?.GetValue<string>());
            Assert.Equal(1, observed?["value"]?["matched_line_count"]?.GetValue<int>());
            Assert.Equal("output:before", observed?["evidence_ref"]?.GetValue<string>());

            foreach (var spelling in new[] { "1", "1e0" })
            {
                var capped = Probe();
                capped["required"] = new JsonArray("[");
                capped["max_matches"] = JsonNode.Parse(spelling);
                var limited = Content(await harness.CallLegacyWithMetaAsync("run_runtime_smoke",
                    new JsonObject { ["plan"] = Plan(capped) }, "limit-" + spelling, owner));
                Assert.Equal(1, (int?)limited["data"]?["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0]?["value"]?["matched_line_count"]);
            }
            var fractional = Probe();
            fractional["max_matches"] = JsonNode.Parse("1.5");
            var refusedFraction = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_validate_plan",
                new JsonObject { ["plan"] = Plan(fractional) }, "fractional-output-limit", owner));
            Assert.False((bool?)refusedFraction["data"]?["can_run"]);

            var forbidden = Probe();
            forbidden["forbidden"] = new JsonArray("fatal [x]");
            forbidden["max_matches"] = 0;
            var failed = Content(await harness.CallLegacyWithMetaAsync("run_runtime_smoke",
                new JsonObject { ["plan"] = Plan(forbidden) }, "output-forbidden", owner));
            Assert.Equal("FAIL", failed["data"]?["status"]?.GetValue<string>());
            var missing = Content(await harness.CallLegacyWithMetaAsync("run_runtime_smoke",
                new JsonObject { ["plan"] = Plan(Probe("missing")) }, "output-missing", owner));
            Assert.Equal("FAIL", missing["data"]?["status"]?.GetValue<string>());

            var regexProbe = Probe();
            regexProbe["regex"] = true;
            regexProbe["required"] = new JsonArray("ready .1.");
            regexProbe["max_matches"] = long.MinValue;
            var admitted = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_validate_probe",
                new JsonObject { ["probe"] = regexProbe.DeepClone() }, "output-regex", owner));
            Assert.Equal("PASS", admitted["data"]?["status"]?.GetValue<string>());
            var regexResult = Content(await harness.CallLegacyWithMetaAsync("run_runtime_smoke",
                new JsonObject { ["plan"] = Plan(regexProbe.DeepClone().AsObject()) }, "output-regex-run", owner));
            Assert.Equal("PASS", regexResult["data"]?["status"]?.GetValue<string>());
            Assert.Equal(0, regexResult["data"]?["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0]?["value"]?["matched_line_count"]?.GetValue<int>());
            regexProbe["required"] = new JsonArray("(");
            var invalidPattern = Content(await harness.CallLegacyWithMetaAsync("run_runtime_smoke",
                new JsonObject { ["plan"] = Plan(regexProbe) }, "output-invalid-pattern", owner));
            Assert.Equal("invalid regex", invalidPattern["data"]?["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0]?["reason"]?.GetValue<string>());
            var denied = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_run_probe",
                new JsonObject { ["probe"] = Probe() }, "output-foreign", "other-owner"));
            Assert.NotNull(denied["error"]);

            var durable = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_run_probe",
                new JsonObject { ["probe"] = Probe() }, "output-durable", owner));
            var runId = Assert.IsType<string>(durable["data"]?["run_id"]?.GetValue<string>());
            var finished = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_wait_for_result",
                new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 5000 }, "output-wait", owner).WaitAsync(TimeSpan.FromSeconds(10)));
            Assert.True(finished["data"]?["final"]?.GetValue<bool>());
            Assert.Equal("PASS", finished["data"]?["status"]?.GetValue<string>());
            var retained = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_get_result",
                new JsonObject { ["run_id"] = runId }, "output-result", owner));
            Assert.Equal(1, retained["data"]?["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0]?["value"]?["matched_line_count"]?.GetValue<int>());

            var staleObserver = harness.CaptureSmokeOutputObserver(Plan(Probe()), owner);
            await harness.LegacyGate.WaitAsync();
            try
            {
                using var cancelled = new CancellationTokenSource();
                var pendingObservation = staleObserver(Probe(), cancelled.Token);
                var pendingSearch = harness.CallLegacyWithMetaAsync("search_output",
                    new JsonObject { ["pattern"] = "fatal" }, "output-cancelled-search", owner, cancelled.Token);
                Assert.False(pendingObservation.IsCompleted);
                Assert.False(pendingSearch.IsCompleted);
                cancelled.Cancel();
                await Assert.ThrowsAnyAsync<OperationCanceledException>(async () => await pendingObservation.WaitAsync(TimeSpan.FromSeconds(5)));
                await Assert.ThrowsAnyAsync<OperationCanceledException>(async () => await pendingSearch.WaitAsync(TimeSpan.FromSeconds(5)));
            }
            finally { harness.LegacyGate.Release(); }
            var retainedOutput = Content(await harness.CallLegacyWithMetaAsync("search_output",
                new JsonObject { ["pattern"] = "fatal", ["context_lines"] = 0 }, "output-search-after-cancellation", owner));
            Assert.Null(retainedOutput["error"]);
            Assert.Equal("fatal [x]", Assert.Single(Assert.IsType<JsonArray>(retainedOutput["data"]?["matches"]))?["match"]?.GetValue<string>());
            _ = await harness.CallLegacyWithMetaAsync("get_output", new JsonObject { ["clear"] = true }, "output-clear", owner);
            var trimmed = Content(await harness.CallLegacyWithMetaAsync("run_runtime_smoke",
                new JsonObject { ["plan"] = Plan(Probe()) }, "output-trimmed", owner));
            Assert.Equal("FAIL", trimmed["data"]?["status"]?.GetValue<string>());

            var stopped = Content(await harness.CallLegacyWithMetaAsync("stop_debug", new JsonObject(), "output-stop-for-replacement", owner));
            Assert.True(stopped["data"]?["success"]?.GetValue<bool>());
            started = false;
            var replacementCheckpoint = Content(await harness.CallLegacyWithMetaAsync("output_checkpoint",
                new JsonObject { ["name"] = "before" }, "output-replacement-checkpoint", owner));
            Assert.Equal("PASS", replacementCheckpoint["data"]?["status"]?.GetValue<string>());
            var empty = Probe();
            empty["required"] = new JsonArray();
            empty["forbidden"] = new JsonArray();
            var fresh = Content(await harness.CallLegacyWithMetaAsync("run_runtime_smoke",
                new JsonObject { ["plan"] = Plan(empty.DeepClone().AsObject()) }, "output-replacement", owner));
            Assert.Equal("PASS", fresh["data"]?["status"]?.GetValue<string>());
            var stale = await staleObserver(empty, CancellationToken.None);
            Assert.Equal("FAIL", stale["status"]?.GetValue<string>());
            Assert.Equal("debug session changed before output observation", stale["reason"]?.GetValue<string>());
        }
        finally
        {
            if (started) await harness.CallLegacyWithMetaAsync("stop_debug", new JsonObject(), "output-stop", owner).WaitAsync(TimeSpan.FromSeconds(10));
        }
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_OutputFieldReadsTheFirstMatchingOwnedOutputValue()
    {
        var script = new JsonObject
        {
            ["launch"] = new JsonArray(new JsonObject
            {
                ["category"] = "stdout",
                ["output"] = "source=audio reason=ready nottrack=wrong\nsource=audio reason=ready\u00a0track=custom-audio extra\nsource=audio reason=ready track=later\nsource=audio reason=empty track=\n",
            }),
        };
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(LifecycleMode: "all-stop"), outputScript: script);
        harness.EnableLegacyCompat();
        const string owner = "smoke-field-owner";
        JsonObject Probe() => new()
        {
            ["kind"] = "output.field",
            ["phase"] = "after",
            ["name"] = "track",
            ["checkpoint"] = "before",
            ["source"] = "audio",
            ["reason"] = "ready",
            ["field"] = "track",
            ["expected"] = "contains:audio",
        };
        JsonObject Plan(JsonObject probe) => new()
        {
            ["schema"] = "netcoredbg.runtime_smoke.v2",
            ["cases"] = new JsonArray(new JsonObject
            {
                ["id"] = "field",
                ["transitions"] = new JsonArray(new JsonObject
                {
                    ["settle"] = new JsonObject { ["idle_ms"] = 0 },
                    ["probes"] = new JsonArray(probe),
                }),
            }),
        };
        var checkpoint = Content(await harness.CallLegacyWithMetaAsync("output_checkpoint", new JsonObject { ["name"] = "before" }, "field-checkpoint", owner));
        Assert.Equal("PASS", checkpoint["data"]?["status"]?.GetValue<string>());
        var started = false;
        try
        {
            var launch = Content(await harness.CallLegacyWithMetaAsync("start_debug", new JsonObject
            {
                ["program"] = harness.ProgramPath,
                ["pre_build"] = false,
                ["stop_at_entry"] = true,
            }, "field-launch", owner));
            Assert.True(launch["data"]?["success"]?.GetValue<bool>());
            started = true;
            using var observation = new CancellationTokenSource(TimeSpan.FromSeconds(10));
            await harness.Fixture.WaitForEventAsync("stopped", observation.Token);
            _ = await harness.CallLegacyWithMetaAsync("get_threads", new JsonObject(), "field-barrier", owner);

            var response = Content(await harness.CallLegacyWithMetaAsync("run_runtime_smoke",
                new JsonObject { ["plan"] = Plan(Probe()) }, "field-sync", owner));
            Assert.Equal("PASS", response["data"]?["status"]?.GetValue<string>());
            var observed = response["data"]?["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0];
            Assert.Equal("output.field.track", observed?["path"]?.GetValue<string>());
            Assert.Equal("custom-audio", observed?["value"]?.GetValue<string>());
            Assert.Equal("contains:audio", observed?["expected"]?.GetValue<string>());

            var wrongExpected = Probe();
            wrongExpected["expected"] = "other";
            var mismatch = Content(await harness.CallLegacyWithMetaAsync("run_runtime_smoke",
                new JsonObject { ["plan"] = Plan(wrongExpected) }, "field-mismatch", owner));
            Assert.Equal("FAIL", mismatch["data"]?["status"]?.GetValue<string>());
            var missing = Probe();
            missing["field"] = "missing";
            var absent = Content(await harness.CallLegacyWithMetaAsync("run_runtime_smoke",
                new JsonObject { ["plan"] = Plan(missing) }, "field-missing", owner));
            Assert.Equal("FAIL", absent["data"]?["status"]?.GetValue<string>());

            var alias = Probe();
            alias.Remove("expected");
            alias["expect"] = "custom-audio";
            var aliasResult = Content(await harness.CallLegacyWithMetaAsync("run_runtime_smoke",
                new JsonObject { ["plan"] = Plan(alias) }, "field-expect", owner));
            Assert.Equal("PASS", aliasResult["data"]?["status"]?.GetValue<string>());
            var precedence = Probe();
            precedence["expected"] = null;
            precedence["expect"] = "custom-audio";
            var precedenceResult = Content(await harness.CallLegacyWithMetaAsync("run_runtime_smoke",
                new JsonObject { ["plan"] = Plan(precedence) }, "field-precedence", owner));
            Assert.Equal("FAIL", precedenceResult["data"]?["status"]?.GetValue<string>());
            var empty = Probe();
            empty["reason"] = "empty";
            empty["expected"] = "";
            var emptyResult = Content(await harness.CallLegacyWithMetaAsync("run_runtime_smoke",
                new JsonObject { ["plan"] = Plan(empty) }, "field-empty", owner));
            Assert.Equal("PASS", emptyResult["data"]?["status"]?.GetValue<string>());
            Assert.Equal("", emptyResult["data"]?["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0]?["value"]?.GetValue<string>());
            var invalid = Probe();
            invalid["source"] = 17;
            var rejected = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_validate_probe",
                new JsonObject { ["probe"] = invalid }, "field-invalid", owner));
            Assert.Equal("BLOCKED", rejected["data"]?["status"]?.GetValue<string>());

            var durable = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_run_probe",
                new JsonObject { ["probe"] = Probe() }, "field-durable", owner));
            var runId = Assert.IsType<string>(durable["data"]?["run_id"]?.GetValue<string>());
            var finished = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_wait_for_result",
                new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 5000 }, "field-wait", owner).WaitAsync(TimeSpan.FromSeconds(10)));
            Assert.Equal("PASS", finished["data"]?["status"]?.GetValue<string>());
            var retained = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_get_result",
                new JsonObject { ["run_id"] = runId }, "field-result", owner));
            Assert.Equal("custom-audio", retained["data"]?["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0]?["value"]?.GetValue<string>());

            _ = await harness.CallLegacyWithMetaAsync("get_output", new JsonObject { ["clear"] = true }, "field-clear", owner);
            var trimmed = Content(await harness.CallLegacyWithMetaAsync("run_runtime_smoke",
                new JsonObject { ["plan"] = Plan(Probe()) }, "field-trimmed", owner));
            Assert.Equal("FAIL", trimmed["data"]?["status"]?.GetValue<string>());
        }
        finally
        {
            if (started) await harness.CallLegacyWithMetaAsync("stop_debug", new JsonObject(), "field-stop", owner).WaitAsync(TimeSpan.FromSeconds(10));
        }
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_EvaluateUsesCurrentFrameAndReportsCancelledOutcomeUnknown()
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(LifecycleMode: "all-stop"));
        harness.EnableLegacyCompat();
        const string owner = "smoke-evaluate-owner";
        JsonObject Probe(string expression, string? expected = null)
        {
            var probe = new JsonObject { ["kind"] = "debug.evaluate", ["phase"] = "after", ["expression"] = expression };
            if (expected is not null) probe["expected"] = expected;
            return probe;
        }
        JsonObject Plan(JsonObject probe) => new()
        {
            ["schema"] = "netcoredbg.runtime_smoke.v2",
            ["cases"] = new JsonArray(new JsonObject
            {
                ["id"] = "evaluate",
                ["transitions"] = new JsonArray(new JsonObject
                {
                    ["settle"] = new JsonObject { ["idle_ms"] = 0 },
                    ["probes"] = new JsonArray(probe),
                }),
            }),
        };
        var started = false;
        Task<CallToolResult>? stop = null;
        SemaphoreSlim? admission = null;
        var admissionHeld = false;
        try
        {
            var launch = Content(await harness.CallLegacyWithMetaAsync("start_debug", new JsonObject
            {
                ["program"] = harness.ProgramPath,
                ["pre_build"] = false,
                ["stop_at_entry"] = true,
            }, "evaluate-launch", owner));
            Assert.True(launch["data"]?["success"]?.GetValue<bool>());
            started = true;
            using var observation = new CancellationTokenSource(TimeSpan.FromSeconds(10));
            await harness.Fixture.WaitForEventAsync("stopped", observation.Token);
            _ = await harness.CallLegacyWithMetaAsync("get_threads", new JsonObject(), "evaluate-barrier", owner);
            var blocked = Content(await harness.CallLegacyWithMetaAsync("run_runtime_smoke",
                new JsonObject { ["plan"] = Plan(Probe("6 * 7", "42")) }, "evaluate-no-frame", owner));
            Assert.Equal("BLOCKED", blocked["data"]?["status"]?.GetValue<string>());
            Assert.DoesNotContain(await harness.Fixture.ReadTranscriptAsync(), item => item.Kind == "request" && item.Command == "evaluate");
            var stack = Content(await harness.CallLegacyWithMetaAsync("get_call_stack", new JsonObject(), "evaluate-stack", owner));
            Assert.NotEmpty(Assert.IsType<JsonArray>(stack["data"]?["frames"]));
            var result = Content(await harness.CallLegacyWithMetaAsync("run_runtime_smoke",
                new JsonObject { ["plan"] = Plan(Probe("6 * 7", "42")) }, "evaluate-sync", owner));
            Assert.Equal("PASS", result["data"]?["status"]?.GetValue<string>());
            Assert.Equal("42", result["data"]?["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0]?["value"]?.GetValue<string>());
            var mismatch = Content(await harness.CallLegacyWithMetaAsync("run_runtime_smoke",
                new JsonObject { ["plan"] = Plan(Probe("6 * 7", "43")) }, "evaluate-mismatch", owner));
            Assert.Equal("FAIL", mismatch["data"]?["status"]?.GetValue<string>());

            admission = harness.LegacySessionAdmissionGate;
            await admission.WaitAsync(observation.Token);
            admissionHeld = true;
            var beforeDispatch = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_run_probe",
                new JsonObject { ["probe"] = Probe("6 * 7", "42") }, "evaluate-before-dispatch", owner));
            var beforeDispatchId = Assert.IsType<string>(beforeDispatch["data"]?["run_id"]?.GetValue<string>());
            await harness.WaitForLegacyCompositeEvaluationAsync(observation.Token);
            var cancelledBeforeDispatch = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_stop",
                new JsonObject { ["run_id"] = beforeDispatchId }, "evaluate-cancel-before-dispatch", owner));
            Assert.True(cancelledBeforeDispatch["data"]?["final"]?.GetValue<bool>());
            Assert.Equal("PASS", cancelledBeforeDispatch["data"]?["cleanup"]?["status"]?.GetValue<string>());
            Assert.Equal(2, (await harness.Fixture.ReadTranscriptAsync()).Count(item => item.Kind == "request" && item.Command == "evaluate"));
            admission.Release();
            admissionHeld = false;
            var clean = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_cleanup_contract", new JsonObject(), "evaluate-clean", owner));
            Assert.Equal("PASS", clean["data"]?["status"]?.GetValue<string>());

            var durable = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_run_probe",
                new JsonObject { ["probe"] = Probe("fixture:hold") }, "evaluate-durable", owner));
            var runId = Assert.IsType<string>(durable["data"]?["run_id"]?.GetValue<string>());
            await harness.Fixture.WaitForTranscriptKindAsync("evaluate-response-gated", observation.Token);
            stop = harness.CallLegacyWithMetaAsync("runtime_smoke_stop", new JsonObject { ["run_id"] = runId }, "evaluate-stop-run", owner);
            var events = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_tail_events",
                new JsonObject { ["run_id"] = runId }, "evaluate-stop-events", owner));
            Assert.Contains(Assert.IsType<JsonArray>(events["data"]?["events"]), item => item?["kind"]?.GetValue<string>() == "stop_requested");
            harness.Fixture.ReleaseStackTraceResponse();
            var stopped = Content(await stop.WaitAsync(TimeSpan.FromSeconds(15)));
            Assert.True(stopped["data"]?["final"]?.GetValue<bool>());
            Assert.NotEqual("PASS", stopped["data"]?["status"]?.GetValue<string>());
            Assert.Contains("may have executed", stopped["data"]?["reason"]?.GetValue<string>() ?? "", StringComparison.OrdinalIgnoreCase);
            Assert.NotEqual("PASS", stopped["data"]?["cleanup"]?["status"]?.GetValue<string>());
            var requests = (await harness.Fixture.ReadTranscriptAsync()).Where(item => item.Kind == "request" && item.Command == "evaluate").ToArray();
            Assert.Equal(3, requests.Length);
        }
        finally
        {
            if (admissionHeld) admission!.Release();
            harness.Fixture.ReleaseStackTraceResponse();
            if (stop is not null) await Record.ExceptionAsync(async () => await stop.WaitAsync(TimeSpan.FromSeconds(15)));
            if (started) await Record.ExceptionAsync(async () => await harness.CallLegacyWithMetaAsync("stop_debug", new JsonObject(), "evaluate-final-stop", owner).WaitAsync(TimeSpan.FromSeconds(15)));
        }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task LegacyRuntimeSmoke_TraceLogCleanupClearsOnlyTheOwnedLog(bool planCleanup)
    {
        const string owner = "smoke-trace-cleanup-owner";
        const string traceSourceVariable = "CONTROLLED_DAP_BREAKPOINT_SOURCE";
        const string cleanupKind = "debug.trace_log.clear";
        const string caseId = "clear-trace-log";
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(LifecycleMode: "all-stop",
            StopReason: "breakpoint", StackTraceResponseMode: "legacy-breakpoint-frame", NextResponseMode: "continue-ack-only"));
        harness.EnableLegacyCompat();
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(15));
        async Task<JsonObject> Call(string tool, JsonObject args, string id, string caller = owner) =>
            Content(await harness.CallLegacyWithMetaAsync(tool, args, id, caller, deadline.Token));
        async Task<JsonArray> ReadLog(string id) =>
            Assert.IsType<JsonArray>((await Call("get_trace_log", new JsonObject(), id))["data"]?["entries"]);
        JsonObject Input()
        {
            var steps = new JsonArray(new JsonObject { ["kind"] = cleanupKind });
            var item = new JsonObject
            {
                ["id"] = caseId,
                ["transitions"] = new JsonArray(new JsonObject
                {
                    ["action"] = new JsonObject { ["kind"] = "noop" },
                    ["settle"] = new JsonObject { ["idle_ms"] = 0 },
                }),
            };
            var plan = new JsonObject { ["schema"] = "netcoredbg.runtime_smoke.v2", ["cases"] = new JsonArray(item) };
            if (planCleanup) plan["cleanup"] = new JsonObject { ["steps"] = steps };
            else item["cleanup"] = steps;
            return new JsonObject { ["plan"] = plan };
        }

        var source = harness.ProgramPath;
        var previousSource = Environment.GetEnvironmentVariable(traceSourceVariable);
        Environment.SetEnvironmentVariable(traceSourceVariable, source);
        try
        {
            var trace = await Call("add_tracepoint", new JsonObject
            {
                ["file"] = source, ["line"] = 2, ["expression"] = "6 * 7",
            }, "trace-cleanup-arm");
            var traceId = Assert.IsType<string>((string?)trace["data"]?["id"]);
            var launch = await Call("start_debug", new JsonObject
            {
                ["program"] = source, ["pre_build"] = false, ["stop_at_entry"] = true,
            }, "trace-cleanup-launch");
            Assert.True((bool?)launch["data"]?["success"], launch.ToJsonString());
            await harness.Fixture.WaitForTranscriptKindAsync("continue-acknowledged", deadline.Token);
            JsonArray original;
            while ((original = await ReadLog("trace-cleanup-original")).Count == 0)
                await Task.Delay(25, deadline.Token);
            var entry = Assert.Single(original);
            Assert.Equal(traceId, (string?)entry?["tracepoint_id"]);
            Assert.Equal("42", (string?)entry?["value"]);

            var validation = await Call("runtime_smoke_validate_plan", Input(), "trace-cleanup-validate");
            Assert.Null(validation["data"]?["run_id"]);
            Assert.True(JsonNode.DeepEquals(original, await ReadLog("trace-cleanup-after-validate")));
            var foreign = await Call("run_runtime_smoke", Input(), "trace-cleanup-foreign", "smoke-trace-cleanup-foreign");
            Assert.Equal("Debug session is owned by another agent.", (string?)foreign["error"]);
            Assert.Null(foreign["data"]?["run_id"]);
            Assert.True(JsonNode.DeepEquals(original, await ReadLog("trace-cleanup-after-foreign")));

            var run = await Call("run_runtime_smoke", Input(), "trace-cleanup-run");
            Assert.True((string?)run["data"]?["status"] == "PASS", run.ToJsonString());
            Assert.True((bool?)validation["data"]?["can_run"], validation.ToJsonString());
            var cleanup = Assert.IsType<JsonObject>(run["data"]?["cleanup"]);
            Assert.Equal("PASS", (string?)cleanup["status"]);
            Assert.Equal(new[] { planCleanup ? cleanupKind : $"case:{caseId}:{cleanupKind}" }, cleanup["attempted"]?.Deserialize<string[]>());
            Assert.Empty(await ReadLog("trace-cleanup-after-run"));
            var removed = await Call("remove_tracepoint", new JsonObject { ["tracepoint_id"] = traceId }, "trace-cleanup-remove-original");
            Assert.Equal(traceId, (string?)removed["data"]?["removed"]);
            var stopped = await Call("stop_debug", new JsonObject(), "trace-cleanup-stop");
            Assert.True((bool?)stopped["data"]?["success"], stopped.ToJsonString());
        }
        finally { Environment.SetEnvironmentVariable(traceSourceVariable, previousSource); }
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_TracepointGuardReportsBothCleanupAttemptsForAbsoluteSource()
    {
        const string owner = "absolute-tracepoint-guard-owner";
        const string traceSourceVariable = "CONTROLLED_DAP_BREAKPOINT_SOURCE";
        const string remove = "debug.tracepoint.remove";
        const string clear = "debug.trace_log.clear";
        const int originalLine = 2;
        const int probeLine = 8;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(LifecycleMode: "all-stop",
            StopReason: "breakpoint", StackTraceResponseMode: "legacy-breakpoint-frame", NextResponseMode: "continue-ack-only"));
        harness.EnableLegacyCompat();
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(15));
        var source = Path.Combine(Path.GetDirectoryName(harness.ProgramPath)!, "GuardProbe.cs");
        await File.WriteAllLinesAsync(source, Enumerable.Repeat("// Controlled DAP source", probeLine), deadline.Token);
        async Task<JsonObject> Call(string tool, JsonObject args, string id, string caller = owner) =>
            Content(await harness.CallLegacyWithMetaAsync(tool, args, id, caller, deadline.Token));
        async Task<JsonArray> ReadLog(string id) =>
            Assert.IsType<JsonArray>((await Call("get_trace_log", new JsonObject(), id))["data"]?["entries"]);
        JsonObject Trace(int line) => new() { ["file"] = source, ["line"] = line, ["expression"] = "6 * 7" };
        var probe = Trace(probeLine);
        probe["kind"] = "debug.tracepoint";
        probe["expected_hit_count"] = 0;
        var input = new JsonObject
        {
            ["probe"] = probe,
            ["tracepoint_guard"] = new JsonObject
            {
                ["cleanup"] = new JsonObject { ["operations"] = new JsonArray(remove, clear) },
            },
        };
        var previousSource = Environment.GetEnvironmentVariable(traceSourceVariable);
        Environment.SetEnvironmentVariable(traceSourceVariable, source);
        try
        {
            var original = await Call("add_tracepoint", Trace(originalLine), "absolute-guard-original");
            var originalId = Assert.IsType<string>((string?)original["data"]?["id"]);
            var launch = await Call("start_debug", new JsonObject
            {
                ["program"] = harness.ProgramPath, ["pre_build"] = false, ["stop_at_entry"] = true,
            }, "absolute-guard-launch");
            Assert.True((bool?)launch["data"]?["success"], launch.ToJsonString());
            await harness.Fixture.WaitForTranscriptKindAsync("continue-acknowledged", deadline.Token);
            JsonArray originalLog;
            while ((originalLog = await ReadLog("absolute-guard-original-log")).Count == 0)
                await Task.Delay(25, deadline.Token);
            Assert.Equal(originalId, (string?)Assert.Single(originalLog)?["tracepoint_id"]);
            var before = (await harness.Fixture.ReadTranscriptAsync()).Count;
            async Task<FixtureTranscriptEntry[]> Changes() => (await harness.Fixture.ReadTranscriptAsync()).Skip(before)
                .Where(static entry => entry.Kind == "request" && entry.Command is "setBreakpoints" or "disconnect").ToArray();

            var validation = await Call("runtime_smoke_validate_probe", input, "absolute-guard-validate");
            Assert.True((bool?)validation["data"]?["can_run"], validation.ToJsonString());
            Assert.False((bool?)validation["data"]?["run_created"]);
            Assert.Null(validation["data"]?["run_id"]);
            Assert.Empty(await Changes());
            Assert.True(JsonNode.DeepEquals(originalLog, await ReadLog("absolute-guard-validated-log")));

            var foreign = await Call("runtime_smoke_run_probe", input, "absolute-guard-foreign", "absolute-tracepoint-foreign");
            Assert.Equal("Debug session is owned by another agent.", (string?)foreign["error"]);
            Assert.Null(foreign["data"]?["run_id"]);
            Assert.Empty(await Changes());
            Assert.True(JsonNode.DeepEquals(originalLog, await ReadLog("absolute-guard-foreign-log")));

            var started = await Call("runtime_smoke_run_probe", input, "absolute-guard-run");
            Assert.True((bool?)started["data"]?["run_created"], started.ToJsonString());
            var runId = Assert.IsType<string>((string?)started["data"]?["run_id"]);
            var terminal = await Call("runtime_smoke_wait_for_result",
                new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 5000 }, "absolute-guard-wait");
            Assert.Equal("PASS", (string?)terminal["data"]?["status"]);
            var changes = await Changes();
            Assert.Equal(new[] { "setBreakpoints", "setBreakpoints" }, changes.Select(change => change.Command));
            AssertReplacement(changes[0], [originalLine, probeLine]);
            AssertReplacement(changes[1], [originalLine]);
            foreach (var change in changes)
                await harness.Fixture.WaitForDapResponseAsync("setBreakpoints", Assert.IsType<int>(change.Sequence), deadline.Token);

            var result = await Call("runtime_smoke_get_result", new JsonObject { ["run_id"] = runId }, "absolute-guard-result");
            Assert.Equal(runId, (string?)result["data"]?["run_id"]);
            Assert.Equal("PASS", (string?)result["data"]?["status"]);
            var cleanup = Assert.IsType<JsonObject>(result["data"]?["cleanup"]);
            Assert.Equal("PASS", (string?)cleanup["status"]);
            Assert.Equal(1, (int?)cleanup["tracepoints_removed"]);
            Assert.Empty(await ReadLog("absolute-guard-cleaned-log"));
            var removed = await Call("remove_tracepoint", new JsonObject { ["tracepoint_id"] = originalId }, "absolute-guard-remove-original");
            Assert.Equal(originalId, (string?)removed["data"]?["removed"]);
            Assert.Equal(new[] { $"case:run_probe:{remove}:GuardProbe.cs:{probeLine}", $"case:run_probe:{clear}" },
                cleanup["attempted"]?.Deserialize<string[]>());
        }
        finally
        {
            Environment.SetEnvironmentVariable(traceSourceVariable, previousSource);
            await harness.CallLegacyWithMetaAsync("stop_debug", new JsonObject(), "absolute-guard-stop", owner);
        }

        void AssertReplacement(FixtureTranscriptEntry request, int[] lines)
        {
            using var frame = JsonDocument.Parse(Assert.IsType<string>(request.RawPayload));
            var arguments = frame.RootElement.GetProperty("arguments");
            Assert.Equal(source, arguments.GetProperty("source").GetProperty("path").GetString());
            Assert.Equal(lines, arguments.GetProperty("breakpoints").EnumerateArray()
                .Select(static point => point.GetProperty("line").GetInt32()).Order());
        }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task LegacyRuntimeSmoke_TracepointGuardRemovesOnlyItsOwnVerifiedPoint(bool publicStop)
    {
        // The fixture's continued-ack mode records raw responses, including setBreakpoints.
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(LifecycleMode: "all-stop", NextResponseMode: "continue-ack-only"));
        harness.EnableLegacyCompat();
        const string owner = "smoke-tracepoint-owner";
        const int originalLine = 6;
        const int probeLine = 8;
        var source = harness.ProgramPath;
        JsonObject TraceArguments(int line) => new() { ["file"] = source, ["line"] = line, ["expression"] = "6 * 7" };
        JsonObject GuardedProbe(int line)
        {
            var probe = TraceArguments(line);
            probe["kind"] = "debug.tracepoint";
            probe["expected_hit_count"] = 0;
            return new JsonObject
            {
                ["probe"] = probe,
                ["tracepoint_guard"] = new JsonObject
                {
                    ["cleanup"] = new JsonObject { ["operations"] = new JsonArray("debug.tracepoint.remove") },
                },
            };
        }
        async Task<JsonObject> RunAsync(int line, string request)
        {
            var started = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_run_probe", GuardedProbe(line), request, owner));
            var runId = Assert.IsType<string>((string?)started["data"]?["run_id"]);
            _ = await harness.CallLegacyWithMetaAsync("runtime_smoke_wait_for_result",
                new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 5000 }, request + "-wait", owner);
            return Assert.IsType<JsonObject>(Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_get_result",
                new JsonObject { ["run_id"] = runId }, request + "-result", owner))["data"]);
        }
        var launch = Content(await harness.CallLegacyWithMetaAsync("start_debug",
            new JsonObject { ["program"] = source, ["pre_build"] = false, ["stop_at_entry"] = true }, "guard-launch", owner));
        Assert.True((bool?)launch["data"]?["success"]);
        try
        {
            var user = Content(await harness.CallLegacyWithMetaAsync("add_tracepoint", TraceArguments(originalLine), "user-trace", owner));
            Assert.True((bool?)user["data"]?["breakpoint_verified"]);
            var userId = Assert.IsType<string>((string?)user["data"]?["id"]);
            var before = (await harness.Fixture.ReadTranscriptAsync()).Count;
            var fresh = await RunAsync(probeLine, "guard-owned");
            Assert.Equal("PASS", (string?)fresh["status"]);
            Assert.Equal(1, (int?)fresh["cleanup"]?["tracepoints_removed"]);
            var evidence = Assert.IsType<string>((string?)fresh["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0]?["evidence_ref"]);
            Assert.StartsWith("tracepoint:", evidence, StringComparison.Ordinal);
            Assert.NotEqual($"tracepoint:{userId}", evidence);
            var occupied = await RunAsync(originalLine, "guard-user");
            Assert.Equal("BLOCKED", (string?)occupied["status"]);
            Assert.Equal(0, (int?)occupied["cleanup"]?["tracepoints_removed"]);

            var changes = (await harness.Fixture.ReadTranscriptAsync()).Skip(before)
                .Where(static entry => entry.Kind == "request" && entry.Command == "setBreakpoints").ToArray();
            Assert.Equal(2, changes.Length);
            using var arm = JsonDocument.Parse(Assert.IsType<string>(changes[0].RawPayload));
            using var retire = JsonDocument.Parse(Assert.IsType<string>(changes[1].RawPayload));
            static int[] Lines(JsonDocument request) => request.RootElement.GetProperty("arguments").GetProperty("breakpoints")
                .EnumerateArray().Select(static point => point.GetProperty("line").GetInt32()).Order().ToArray();
            Assert.Equal(new[] { originalLine, probeLine }, Lines(arm));
            Assert.Equal(new[] { originalLine }, Lines(retire));
            var beforeStop = await harness.Fixture.ReadTranscriptAsync();
            var requested = TraceArguments(probeLine);
            requested["kind"] = "debug.tracepoint";
            var plan = new JsonObject
            {
                ["schema"] = "netcoredbg.runtime_smoke.v2",
                ["cases"] = new JsonArray(new JsonObject
                {
                    ["id"] = "held-tracepoint",
                    ["transitions"] = new JsonArray(new JsonObject
                    {
                        ["action"] = new JsonObject { ["kind"] = "wait", ["idle_ms"] = 30_000 },
                        ["probes"] = new JsonArray(new JsonObject
                        {
                            ["kind"] = "oracle_pack", ["phase"] = "before", ["id"] = "owned-trace",
                            ["schema"] = "netcoredbg.runtime_smoke.diagnostics.v1", ["status"] = "PASS",
                            ["checks"] = new JsonArray(),
                            ["limits"] = new JsonObject { ["max_text_length"] = 240, ["max_list_items"] = 8, ["max_json_bytes"] = 32_768 },
                            ["sources"] = new JsonArray(new JsonObject { ["id"] = "trace", ["probe"] = requested }),
                        }),
                    }),
                    ["cleanup"] = new JsonArray(new JsonObject { ["kind"] = "debug.tracepoint.remove", ["file"] = source, ["line"] = probeLine }),
                }),
            };
            var held = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_run_plan",
                new JsonObject { ["plan"] = plan }, "hold-guard", owner));
            var heldId = Assert.IsType<string>((string?)held["data"]?["run_id"]);
            using var budget = new CancellationTokenSource(TimeSpan.FromSeconds(10));
            await harness.Fixture.WaitForDapRequestCountAsync("setBreakpoints",
                beforeStop.Count(item => item.Kind == "request" && item.Command == "setBreakpoints") + 1, budget.Token);
            var armRequest = Assert.Single((await harness.Fixture.ReadTranscriptAsync()).Skip(beforeStop.Count),
                item => item.Kind == "request" && item.Command == "setBreakpoints");
            await harness.Fixture.WaitForDapResponseAsync("setBreakpoints", Assert.IsType<int>(armRequest.Sequence), budget.Token);
            if (publicStop)
            {
                var debugStop = Content(await harness.CallLegacyWithMetaAsync("stop_debug", new JsonObject(), "stop-guard-debug", owner, budget.Token));
                Assert.True((bool?)debugStop["data"]?["success"], debugStop.ToJsonString());
            }
            var stopped = Content(await harness.CallLegacyWithMetaAsync(publicStop ? "runtime_smoke_get_result" : "runtime_smoke_stop",
                new JsonObject { ["run_id"] = heldId }, "stop-guard", owner, budget.Token));
            Assert.Equal("STOPPED", (string?)stopped["data"]?["lifecycle_status"]);
            Assert.Equal("PASS", (string?)stopped["data"]?["cleanup"]?["status"]);
            Assert.Equal(1, (int?)stopped["data"]?["cleanup"]?["tracepoints_removed"]);
            var stopUpdates = (await harness.Fixture.ReadTranscriptAsync()).Skip(beforeStop.Count)
                .Where(item => item.Kind == "request" && item.Command == "setBreakpoints").ToArray();
            Assert.Equal(2, stopUpdates.Length);
            using var stoppedReplacement = JsonDocument.Parse(Assert.IsType<string>(stopUpdates[1].RawPayload));
            Assert.Equal(new[] { originalLine }, Lines(stoppedReplacement));

            if (!publicStop)
            {
                var removed = Content(await harness.CallLegacyWithMetaAsync("remove_tracepoint",
                    new JsonObject { ["tracepoint_id"] = userId }, "remove-user-trace", owner));
                Assert.Equal(userId, (string?)removed["data"]?["removed"]);
            }
        }
        finally { await harness.CallLegacyWithMetaAsync("stop_debug", new JsonObject(), "guard-cleanup", owner); }
    }

    [Theory]
    [InlineData("id")]
    [InlineData("file-line")]
    [InlineData("location-id")]
    [InlineData("basename-id")]
    public async Task LegacyRuntimeSmoke_V1TraceOperationsPreserveForeignPointsAndLogs(string selector)
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(
            LifecycleMode: "all-stop", StopReason: "entry", NextResponseMode: "continue-trace-then-user-stop",
            StackTraceResponseMode: "legacy-breakpoint-frame-hold-first-hit"));
        harness.EnableLegacyCompat();
        const string owner = "v1-trace-owner", foreign = "v1-trace-foreign";
        const string sourceVariable = "CONTROLLED_DAP_BREAKPOINT_SOURCE";
        var source = harness.ProgramPath;
        var previous = Environment.GetEnvironmentVariable(sourceVariable);
        Environment.SetEnvironmentVariable(sourceVariable, source);
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(20));
        async Task<JsonObject> Call(string tool, JsonObject args, string caller = owner) =>
            Content(await harness.CallLegacyWithMetaAsync(tool, args, $"v1-trace-{Guid.NewGuid():N}", caller, deadline.Token));
        JsonObject Location(int line) => new() { ["file"] = source, ["line"] = line };
        JsonObject Trace(int line) => new() { ["file"] = source, ["line"] = line, ["expression"] = "6 * 7" };
        static JsonObject Named(string name, JsonObject? args = null) => new() { ["name"] = name, ["args"] = args ?? new JsonObject() };
        static JsonObject Input(params JsonObject[] steps) => new()
        {
            ["plan"] = new JsonObject
            {
                ["schema"] = "netcoredbg.runtime_smoke.v1", ["steps"] = new JsonArray(steps),
                ["cleanup"] = new JsonObject { ["reset_runtime_smoke"] = false },
            },
        };
        async Task<JsonArray> Run(params JsonObject[] steps)
        {
            var result = Assert.IsType<JsonObject>((await Call("run_runtime_smoke", Input(steps)))["data"]);
            Assert.True((string?)result["status"] == "PASS", result.ToJsonString());
            Assert.Equal("PASS", (string?)result["cleanup"]?["status"]);
            return Assert.IsType<JsonArray>(result["completed_steps"]);
        }
        static JsonObject ById(string id) => new() { ["tracepoint_id"] = id };
        JsonObject Removal(string id) => Named("debug.tracepoint.remove", selector switch
        {
            "file-line" => Location(2),
            "location-id" => ById($"{source}:2"),
            "basename-id" => ById($"{Path.GetFileName(source)}:2"),
            _ => ById(id),
        });
        JsonObject Observe()
        {
            var args = Trace(2);
            args["phase"] = "after";
            return Named("debug.tracepoint", args);
        }
        try
        {
            var foreignId = Assert.IsType<string>((string?)(await Call("add_tracepoint", Trace(3), foreign))["data"]?["id"]);
            Assert.Null((await Call("add_breakpoint", Location(3)))["error"]);
            var launch = await Call("start_debug", new JsonObject
                { ["program"] = source, ["pre_build"] = false, ["stop_at_entry"] = true });
            Assert.True((bool?)launch["data"]?["success"], launch.ToJsonString());
            await harness.Fixture.WaitForEventAsync("stopped", deadline.Token);
            _ = await Call("get_threads", new JsonObject());
            int baseline = (await harness.Fixture.ReadTranscriptAsync()).Count;

            var validation = await Call("runtime_smoke_validate_plan", Input(Observe(), Removal("tp-missing"), Named("debug.trace_log.clear")));
            Assert.True((bool?)validation["data"]?["can_run"], validation.ToJsonString());
            Assert.DoesNotContain((await harness.Fixture.ReadTranscriptAsync()).Skip(baseline),
                entry => entry.Kind == "request" && entry.Command == "setBreakpoints");
            var armed = Assert.Single(await Run(Observe()))?["result"];
            var id = Assert.IsType<string>((string?)armed?["tracepoint_id"]);
            Assert.Equal($"tracepoint:{id}", (string?)armed?["evidence_ref"]);
            Assert.Equal("after", (string?)armed?["phase"]);
            Assert.Equal(0, (int?)armed?["hit_count"]);

            var continuing = Call("continue_execution", new JsonObject());
            await harness.Fixture.WaitForTranscriptKindAsync("hit-stack-held", deadline.Token);
            harness.Fixture.ReleaseStackTraceResponse();
            await continuing;
            var before = Assert.IsType<JsonArray>((await Call("get_trace_log", new JsonObject()))["data"]?["entries"]);
            Assert.Equal(new[] { id, foreignId }, before.Select(entry => (string?)entry?["tracepoint_id"]));
            Assert.All(before, entry => Assert.Equal("42", (string?)entry?["value"]));

            var wrongSource = Path.Combine(Path.GetDirectoryName(source)!, "other-source", Path.GetFileName(source));
            var wrongPath = Assert.Single(await Run(Named("debug.tracepoint.remove", ById($"{wrongSource}:2"))));
            Assert.False((bool?)wrongPath?["result"]?["removed"]);
            var steps = await Run(Observe(), Removal(id), Removal(id));
            Assert.Equal(new[] { "debug.tracepoint", "debug.tracepoint.remove", "debug.tracepoint.remove" },
                steps.Select(step => (string?)step?["name"]));
            Assert.Equal(id, (string?)steps[0]?["result"]?["tracepoint_id"]);
            Assert.Equal(1, (int?)steps[0]?["result"]?["hit_count"]);
            Assert.True(JsonNode.DeepEquals(before[0], Assert.Single(Assert.IsType<JsonArray>(steps[0]?["result"]?["logs"]))));
            Assert.True((bool?)steps[1]?["result"]?["removed"]);
            Assert.Equal(id, (string?)steps[1]?["result"]?["tracepoint_id"]);
            Assert.Equal(1, (int?)steps[1]?["result"]?["hit_count"]);
            Assert.False((bool?)steps[2]?["result"]?["removed"]);
            foreach (var protectedPoint in new[] { ById(foreignId), Location(3) })
            {
                var rejected = (await Call("run_runtime_smoke", Input(Named("debug.tracepoint.remove", protectedPoint))))["data"];
                Assert.Equal("BLOCKED", (string?)rejected?["status"]);
                Assert.Equal("PASS", (string?)rejected?["cleanup"]?["status"]);
                var refusedStep = Assert.Single(Assert.IsType<JsonArray>(rejected?["completed_steps"]));
                Assert.Equal("BLOCKED", (string?)refusedStep?["result"]?["status"]);
            }
            var afterRemoval = (await Call("get_trace_log", new JsonObject()))["data"]?["entries"];
            Assert.True(JsonNode.DeepEquals(before, afterRemoval));
            var clears = await Run(Named("debug.trace_log.clear"), Named("debug.trace_log.clear"));
            Assert.Equal(new int?[] { 1, 0 }, clears.Select(step => (int?)step?["result"]?["cleared"]));
            var afterClear = Assert.IsType<JsonArray>((await Call("get_trace_log", new JsonObject()))["data"]?["entries"]);
            Assert.True(JsonNode.DeepEquals(before[1], Assert.Single(afterClear)));
            var createdAndRemoved = await Run(Named("debug.tracepoint", Trace(5)), Named("debug.tracepoint.remove", Location(5)));
            var createdId = Assert.IsType<string>((string?)createdAndRemoved[0]?["result"]?["tracepoint_id"]);
            Assert.Equal(createdId, (string?)createdAndRemoved[1]?["result"]?["tracepoint_id"]);
            Assert.True((bool?)createdAndRemoved[1]?["result"]?["removed"]);

            var created = (await Call("instrumentation_group_create", new JsonObject
            {
                ["name"] = "separate-group", ["tracepoints"] = new JsonArray(Trace(8)),
            }))["data"];
            Assert.Equal("PASS", (string?)created?["status"]);
            var groupedId = Assert.IsType<string>((string?)created?["tracepoints"]?[0]?["id"]);
            var protectedInput = Input();
            var protectedPlan = protectedInput["plan"]!.AsObject();
            protectedPlan["stop_on_first_failed_assertion"] = false;
            protectedPlan["assertions"] = new JsonArray(
                Named("debug.tracepoint.remove", ById(groupedId)),
                Named("debug.tracepoint.remove", ById($"{source}:8")));
            var protectedResult = (await Call("run_runtime_smoke", protectedInput))["data"];
            Assert.Equal("FAIL", (string?)protectedResult?["status"]);
            var refused = Assert.IsType<JsonArray>(protectedResult?["completed_steps"]);
            Assert.Equal(new[] { "BLOCKED", "BLOCKED" }, refused.Select(row => (string?)row?["result"]?["status"]));
            var residue = Assert.Single(Assert.IsType<JsonArray>(protectedResult?["cleanup"]?["failures"]));
            Assert.Equal("runtime_smoke_residue", (string?)residue?["operation"]);
            Assert.Equal(new[] { "separate-group" },
                residue?["remaining_runtime_smoke_state"]?["instrumentation_groups"]?.Deserialize<string[]>());
            var inspectedGroup = (await Call("instrumentation_group_inspect", new JsonObject { ["name"] = "separate-group" }))["data"];
            Assert.Equal(groupedId, (string?)inspectedGroup?["tracepoints"]?[0]?["id"]);

            var effects = (await harness.Fixture.ReadTranscriptAsync()).Skip(baseline)
                .Where(entry => entry.Kind == "request" && entry.Command is "setBreakpoints" or "evaluate" or "continue" or "disconnect").ToArray();
            Assert.Equal(new[] { "setBreakpoints", "continue", "evaluate", "continue", "evaluate", "setBreakpoints", "setBreakpoints", "setBreakpoints", "setBreakpoints" },
                effects.Select(entry => entry.Command));
            Assert.Equal(new[] { 2, 3 }, ReplacementLines(effects[0].Arguments));
            Assert.Equal(new[] { 3 }, ReplacementLines(effects[5].Arguments));
            Assert.Equal(new[] { 3, 5 }, ReplacementLines(effects[6].Arguments));
            Assert.Equal(new[] { 3 }, ReplacementLines(effects[7].Arguments));
            Assert.Equal(new[] { 3, 8 }, ReplacementLines(effects[8].Arguments));
        }
        finally
        {
            harness.Fixture.ReleaseStackTraceResponse();
            try { await harness.CallLegacyWithMetaAsync("stop_debug", new JsonObject(), "v1-trace-stop", owner); }
            finally { Environment.SetEnvironmentVariable(sourceVariable, previous); }
        }

        int[] ReplacementLines(string? arguments)
        {
            using var json = JsonDocument.Parse(Assert.IsType<string>(arguments));
            Assert.Equal(source, json.RootElement.GetProperty("source").GetProperty("path").GetString());
            return json.RootElement.GetProperty("breakpoints").EnumerateArray()
                .Select(point => point.GetProperty("line").GetInt32()).Order().ToArray();
        }
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_V1TraceOperationsDoNotRetryLostRemoval()
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(
            LifecycleMode: "all-stop", SetBreakpointsResponseMode: "reader-failure-first-runtime"));
        harness.EnableLegacyCompat();
        const string owner = "v1-lost-removal-owner";
        var source = harness.ProgramPath;
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(15));
        async Task<JsonObject> Call(string tool, JsonObject args) =>
            Content(await harness.CallLegacyWithMetaAsync(tool, args, $"v1-lost-remove-{Guid.NewGuid():N}", owner, deadline.Token));
        JsonObject Trace(int line) => new() { ["file"] = source, ["line"] = line, ["expression"] = "6 * 7" };
        var selected = Assert.IsType<string>((string?)(await Call("add_tracepoint", Trace(2)))["data"]?["id"]);
        Assert.Null((await Call("add_tracepoint", Trace(8)))["error"]);
        Assert.True((bool?)(await Call("start_debug", new JsonObject
            { ["program"] = source, ["pre_build"] = false, ["stop_at_entry"] = true }))["data"]?["success"]);
        await harness.Fixture.WaitForEventAsync("stopped", deadline.Token);
        var before = (await harness.Fixture.ReadTranscriptAsync()).Count;
        JsonObject Remove() => new()
        {
            ["name"] = "debug.tracepoint.remove", ["args"] = new JsonObject { ["tracepoint_id"] = selected },
        };
        var response = await Call("run_runtime_smoke", new JsonObject
        {
            ["plan"] = new JsonObject
            {
                ["schema"] = "netcoredbg.runtime_smoke.v1", ["assertions"] = new JsonArray(Remove(), Remove()),
                ["stop_on_first_failed_assertion"] = false,
            },
        });
        Assert.Equal("IMPASSE", (string?)response["data"]?["status"]);
        var removal = Assert.Single(Assert.IsType<JsonArray>(response["data"]?["completed_steps"]))?["result"];
        Assert.True((bool?)removal?["outcome_unknown"]);
        Assert.Equal(selected, (string?)removal?["tracepoint_id"]);
        Assert.Null(removal?["removed"]);
        var sent = Assert.Single((await harness.Fixture.ReadTranscriptAsync()).Skip(before),
            entry => entry.Kind == "request" && entry.Command == "setBreakpoints");
        using var payload = JsonDocument.Parse(Assert.IsType<string>(sent.Arguments));
        Assert.Equal(8, Assert.Single(payload.RootElement.GetProperty("breakpoints").EnumerateArray()).GetProperty("line").GetInt32());
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_PlanCleanupRemovesOnlyExactOwnedTracepoint()
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(LifecycleMode: "all-stop", StopReason: "entry"));
        harness.EnableLegacyCompat();
        const string owner = "plan-trace-cleanup-owner";
        var source = harness.ProgramPath;
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(15));
        async Task<JsonObject> Call(string tool, JsonObject arguments) =>
            Content(await harness.CallLegacyWithMetaAsync(tool, arguments, $"plan-retire-{Guid.NewGuid():N}", owner, deadline.Token));
        JsonObject Trace(int line) => new() { ["file"] = source, ["line"] = line, ["expression"] = "6 * 7" };
        JsonObject Input(string key, string id) => new()
        {
            ["plan"] = new JsonObject
            {
                ["schema"] = "netcoredbg.runtime_smoke.v2",
                ["cases"] = new JsonArray(new JsonObject
                {
                    ["id"] = "retire-one",
                    ["transitions"] = new JsonArray(new JsonObject
                    {
                        ["action"] = new JsonObject { ["kind"] = "noop" },
                        ["settle"] = new JsonObject { ["idle_ms"] = 0 },
                    }),
                }),
                ["cleanup"] = new JsonObject
                {
                    ["steps"] = new JsonArray(new JsonObject { ["kind"] = "debug.tracepoint.remove", [key] = id }),
                },
            },
        };
        var selected = Assert.IsType<string>((string?)(await Call("add_tracepoint", Trace(2)))["data"]?["id"]);
        var direct = Assert.IsType<string>((string?)(await Call("add_tracepoint", Trace(6)))["data"]?["id"]);
        var group = await Call("instrumentation_group_create", new JsonObject
        {
            ["name"] = "separate-owner",
            ["tracepoints"] = new JsonArray(Trace(8)),
        });
        var grouped = Assert.IsType<string>((string?)group["data"]?["tracepoints"]?[0]?["id"]);
        var launch = await Call("start_debug", new JsonObject
        {
            ["program"] = source, ["pre_build"] = false, ["stop_at_entry"] = true,
        });
        Assert.True((bool?)launch["data"]?["success"], launch.ToJsonString());
        try
        {
            var baseline = (await harness.Fixture.ReadTranscriptAsync()).Count;
            var validation = await Call("runtime_smoke_validate_plan", Input("id", selected));
            Assert.True((bool?)validation["data"]?["can_run"], validation.ToJsonString());
            var ambiguous = Input("id", selected);
            ambiguous["plan"]!["cleanup"]!["steps"]![0]!["tracepoint_id"] = direct;
            var rejected = await Call("runtime_smoke_validate_plan", ambiguous);
            Assert.False((bool?)rejected["data"]?["can_run"]);
            Assert.DoesNotContain((await harness.Fixture.ReadTranscriptAsync()).Skip(baseline),
                static item => item.Kind == "request" && item.Command == "setBreakpoints");

            var cleaned = await Call("run_runtime_smoke", Input("id", selected));
            Assert.Equal("PASS", (string?)cleaned["data"]?["status"]);
            Assert.Equal(1, (int?)cleaned["data"]?["cleanup"]?["tracepoints_removed"]);
            Assert.Equal($"debug.tracepoint.remove:{selected}",
                (string?)Assert.Single(Assert.IsType<JsonArray>(cleaned["data"]?["cleanup"]?["attempted"])));
            var repeated = await Call("run_runtime_smoke", Input("tracepoint_id", selected));
            Assert.Equal("PASS", (string?)repeated["data"]?["cleanup"]?["status"]);
            Assert.Equal(0, (int?)repeated["data"]?["cleanup"]?["tracepoints_removed"]);
            var protectedPoint = await Call("run_runtime_smoke", Input("id", grouped));
            Assert.Equal("FAIL", (string?)protectedPoint["data"]?["cleanup"]?["status"]);
            Assert.Equal(0, (int?)protectedPoint["data"]?["cleanup"]?["tracepoints_removed"]);

            var replace = Assert.Single((await harness.Fixture.ReadTranscriptAsync()).Skip(baseline),
                static item => item.Kind == "request" && item.Command == "setBreakpoints");
            using var envelope = JsonDocument.Parse(Assert.IsType<string>(replace.RawPayload));
            Assert.Equal(new[] { 6, 8 }, envelope.RootElement.GetProperty("arguments").GetProperty("breakpoints")
                .EnumerateArray().Select(static point => point.GetProperty("line").GetInt32()).Order().ToArray());
            var stillOwned = await Call("remove_tracepoint", new JsonObject { ["tracepoint_id"] = direct });
            Assert.Equal(direct, (string?)stillOwned["data"]?["removed"]);
        }
        finally { await harness.CallLegacyWithMetaAsync("stop_debug", new JsonObject(), "retire-plan-trace", owner); }
    }

    [Theory]
    [InlineData("hit")]
    [InlineData("condition-timeout")]
    [InlineData("failed-before")]
    [InlineData("elapsed-timeout")]
    [InlineData("stop")]
    [InlineData("foreign-point")]
    [InlineData("foreign-group")]
    public async Task LegacyRuntimeSmoke_TracepointSettleUsesCurrentOwnerEvidence(string mode)
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(
            LifecycleMode: "all-stop", StopReason: "entry", NextResponseMode: "continue-trace-then-user-stop",
            StackTraceResponseMode: "legacy-breakpoint-frame-hold-first-hit"));
        harness.EnableLegacyCompat();
        const string owner = "settle-owner";
        const string sourceVariable = "CONTROLLED_DAP_BREAKPOINT_SOURCE";
        var source = harness.ProgramPath;
        var previous = Environment.GetEnvironmentVariable(sourceVariable);
        Environment.SetEnvironmentVariable(sourceVariable, source);
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(20));
        var witness = Path.Combine(Path.GetDirectoryName(source)!, "settle-witness.json");
        await File.WriteAllTextAsync(witness, """{"run_id":"original"}""", deadline.Token);
        async Task<JsonObject> Call(string tool, JsonObject args, string caller = owner) =>
            Content(await harness.CallLegacyWithMetaAsync(tool, args, $"settle-{Guid.NewGuid():N}", caller, deadline.Token));
        JsonObject Trace() => new() { ["file"] = source, ["line"] = 2, ["expression"] = "6 * 7" };
        JsonObject Input(string id, JsonNode? milliseconds = null, bool witnessProbes = false)
        {
            var plan = FileJsonSmokePlan(witness, "original");
            var transition = plan["cases"]![0]!["transitions"]![0]!;
            transition["action"] = new JsonObject { ["kind"] = "noop" };
            var settle = new JsonObject { ["await_tracepoint_id"] = id, ["idle_ms"] = "ignored for a condition" };
            if (milliseconds is not null) settle["tracepoint_timeout_ms"] = milliseconds;
            transition["settle"] = settle;
            if (witnessProbes)
            {
                var probes = transition["probes"]!.AsArray();
                var before = probes[0]!.DeepClone();
                before["phase"] = "before";
                if (mode == "failed-before") before["path"] = Path.ChangeExtension(witness, "missing.json");
                probes.Add(before);
            }
            else transition["probes"] = new JsonArray();
            return new JsonObject { ["plan"] = plan };
        }
        async Task StartDebug()
        {
            var launch = await Call("start_debug", new JsonObject
                { ["program"] = source, ["pre_build"] = false, ["stop_at_entry"] = true });
            Assert.True((bool?)launch["data"]?["success"], launch.ToJsonString());
        }
        try
        {
            JsonObject armed;
            if (mode == "foreign-group")
                armed = await Call("instrumentation_group_create", new JsonObject
                    { ["name"] = "group", ["tracepoints"] = new JsonArray(Trace()) }, "other-owner");
            else armed = await Call("add_tracepoint", Trace(), mode == "foreign-point" ? "other-owner" : owner);
            var id = Assert.IsType<string>(mode == "foreign-group"
                ? (string?)armed["data"]?["tracepoints"]?[0]?["id"] : (string?)armed["data"]?["id"]);
            var stopping = await Call("add_breakpoint", new JsonObject { ["file"] = source, ["line"] = 3 });
            Assert.Null(stopping["error"]);
            await StartDebug();
            await harness.Fixture.WaitForEventAsync("stopped", deadline.Token);
            _ = await Call("get_threads", new JsonObject());
            int before = (await harness.Fixture.ReadTranscriptAsync()).Count;
            var input = Input(id, mode switch { "hit" or "stop" or "elapsed-timeout" => 15_000, "failed-before" => 0, _ => (JsonNode?)null }, witnessProbes: true);
            if (mode == "elapsed-timeout") input["plan"]!["budgets"] = new JsonObject { ["max_elapsed_seconds"] = 1 };
            var validation = await Call("runtime_smoke_validate_plan", (JsonObject)input.DeepClone());
            Assert.True((bool?)validation["data"]?["can_run"], validation.ToJsonString());
            Assert.Null(validation["data"]?["run_id"]);
            if (mode == "hit")
            {
                foreach (var invalid in new[] { Input(""), Input(id, -1), Input(id, 1.5) })
                {
                    var rejected = await Call("runtime_smoke_validate_plan", invalid);
                    Assert.False((bool?)rejected["data"]?["can_run"], rejected.ToJsonString());
                }
            }
            Task<JsonObject>? continuing = null;
            if (mode is "hit" or "foreign-point" or "foreign-group")
            {
                continuing = Call("continue_execution", new JsonObject());
                await harness.Fixture.WaitForTranscriptKindAsync("hit-stack-held", deadline.Token);
                if (mode != "hit") harness.Fixture.ReleaseStackTraceResponse();
            }
            var started = await Call("runtime_smoke_run_plan", input);
            var run = Assert.IsType<string>((string?)started["data"]?["run_id"]);
            JsonObject ById() => new() { ["run_id"] = run };
            if (mode is "hit" or "stop")
            {
                var pending = await Call("runtime_smoke_wait_for_result", new JsonObject { ["run_id"] = run, ["timeout_ms"] = 100 });
                Assert.Equal("RUNNING", (string?)pending["data"]?["lifecycle_status"]);
            }
            if (mode == "stop")
            {
                var stopped = await Call("runtime_smoke_stop", ById());
                Assert.Equal("STOPPED", (string?)stopped["data"]?["lifecycle_status"]);
                Assert.True((bool?)stopped["data"]?["stopped"]);
            }
            if (mode == "hit") harness.Fixture.ReleaseStackTraceResponse();
            if (continuing is not null)
            {
                await continuing;
                var log = await Call("get_trace_log", new JsonObject());
                Assert.Contains(Assert.IsType<JsonArray>(log["data"]?["entries"]), entry => (string?)entry?["tracepoint_id"] == id);
            }
            _ = await Call("runtime_smoke_wait_for_result", new JsonObject { ["run_id"] = run, ["timeout_ms"] = 5000 });
            var final = Assert.IsType<JsonObject>((await Call("runtime_smoke_get_result", ById()))["data"]);
            if (mode != "stop")
            {
                var status = mode switch { "hit" => "PASS", "elapsed-timeout" => "IMPASSE", "failed-before" => "FAIL", _ => "BLOCKED" };
                Assert.Equal(status, (string?)final["status"]);
                Assert.Equal(1, (int?)final["action_count"]);
                var transition = Assert.IsType<JsonObject>(final["cases"]?[0]?["transitions"]?[0]);
                var beforeProbe = Assert.Single(Assert.IsType<JsonArray>(transition["probes"]?["before"]));
                if (mode == "failed-before")
                {
                    Assert.Null(beforeProbe?["value"]);
                    Assert.Equal("file", (string?)beforeProbe?["missing_side"]);
                }
                else Assert.Equal("original", (string?)beforeProbe?["value"]);
                var after = Assert.IsType<JsonArray>(transition["probes"]?["after"]);
                if (mode == "hit")
                {
                    Assert.Equal("original", (string?)Assert.Single(after)?["value"]);
                    var sameHit = await Call("run_runtime_smoke", Input(id, "0"));
                    Assert.Equal("PASS", (string?)sameHit["data"]?["status"]);
                    Assert.Equal(0, (int?)sameHit["data"]?["cases"]?[0]?["transitions"]?[0]?["settle"]?["tracepoint_timeout_ms"]);
                    var wrongId = await Call("run_runtime_smoke", Input(id.ToUpperInvariant(), 0));
                    Assert.Equal("BLOCKED", (string?)wrongId["data"]?["status"]);
                }
                else
                {
                    Assert.Empty(after);
                    Assert.Empty(Assert.IsType<JsonObject>(transition["diff"]));
                    if (mode == "elapsed-timeout")
                    {
                        Assert.Equal("elapsed time budget exhausted", (string?)final["reason"]);
                        Assert.Null(transition["settle"]);
                    }
                    else if (mode == "failed-before")
                    {
                        Assert.Equal("json file missing", (string?)final["reason"]);
                        Assert.Equal("BLOCKED", (string?)transition["settle"]?["status"]);
                        Assert.Null(final["blocked"]);
                    }
                    else
                    {
                        const string reason = "settle condition not met";
                        Assert.Equal(reason, (string?)final["reason"]);
                        Assert.Equal(reason, (string?)final["blocked"]?["reason"]);
                        Assert.Equal(reason, (string?)final["cases"]?[0]?["blocked"]?["reason"]);
                        Assert.Equal(id, (string?)transition["settle"]?["await_tracepoint_id"]);
                        Assert.Equal(2000, (int?)transition["settle"]?["tracepoint_timeout_ms"]);
                    }
                }
            }
            var effects = (await harness.Fixture.ReadTranscriptAsync()).Skip(before).Where(entry => entry.Kind == "request").ToArray();
            Assert.DoesNotContain(effects, entry => entry.Command is "setBreakpoints" or "pause" or "disconnect");
            if (continuing is null)
                Assert.DoesNotContain(effects, entry => entry.Command is "continue" or "evaluate");
            if (mode != "foreign-group")
            {
                if (mode == "hit")
                {
                    var stopped = await Call("stop_debug", new JsonObject());
                    Assert.True((bool?)stopped["data"]?["success"], stopped.ToJsonString());
                    await StartDebug();
                    var stale = await Call("run_runtime_smoke", Input(id, 0));
                    Assert.Equal("BLOCKED", (string?)stale["data"]?["status"]);
                }
                var removed = await Call("remove_tracepoint", new JsonObject { ["tracepoint_id"] = id });
                Assert.Equal(id, (string?)removed["data"]?["removed"]);
                if (mode == "hit")
                {
                    var retired = await Call("run_runtime_smoke", Input(id, 0));
                    Assert.Equal("BLOCKED", (string?)retired["data"]?["status"]);
                }
            }
        }
        finally
        {
            harness.Fixture.ReleaseStackTraceResponse();
            Environment.SetEnvironmentVariable(sourceVariable, previous);
        }
    }

    [Theory]
    [InlineData(false, false)]
    [InlineData(true, false)]
    [InlineData(false, true)]
    public async Task LegacyRuntimeSmoke_TracepointEvidenceRequiresRecordedCurrentHit(bool expressionFails, bool initialLaunch)
    {
        var initialRelease = initialLaunch ? Path.Combine(Path.GetTempPath(), $"initial-trace-{Guid.NewGuid():N}") : null;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(
            LifecycleMode: "all-stop", StopReason: initialLaunch ? "breakpoint" : "entry",
            NextResponseMode: "continue-trace-then-user-stop", StackTraceResponseMode: "legacy-breakpoint-frame"),
            outputScript: initialRelease is null ? null : new JsonObject { ["initialStopRelease"] = initialRelease });
        harness.EnableLegacyCompat();
        const string owner = "trace-evidence-owner";
        const string sourceVariable = "CONTROLLED_DAP_BREAKPOINT_SOURCE";
        var source = harness.ProgramPath;
        var previous = Environment.GetEnvironmentVariable(sourceVariable);
        Environment.SetEnvironmentVariable(sourceVariable, source);
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(20));
        async Task<JsonObject> Call(string tool, JsonObject args) =>
            Content(await harness.CallLegacyWithMetaAsync(tool, args, $"trace-evidence-{Guid.NewGuid():N}", owner, deadline.Token));
        JsonObject Location(int line) => new() { ["file"] = source, ["line"] = line };
        JsonObject Trace()
        {
            var trace = Location(2);
            trace["expression"] = initialLaunch ? "6 * 7" : expressionFails ? "traceExpressionFailure" : "traceExpressionHeld";
            return trace;
        }
        JsonObject After(string key, JsonNode expected)
        {
            var probe = Trace();
            probe["kind"] = "debug.tracepoint";
            probe["phase"] = "after";
            probe[key] = expected;
            return probe;
        }
        static JsonObject Input(JsonObject? probe, string? id = null) => new()
        {
            ["plan"] = new JsonObject
            {
                ["schema"] = "netcoredbg.runtime_smoke.v2",
                ["cases"] = new JsonArray(new JsonObject
                {
                    ["id"] = "trace",
                    ["transitions"] = new JsonArray(new JsonObject
                    {
                        ["action"] = new JsonObject { ["kind"] = "noop" },
                        ["settle"] = id is null ? new JsonObject { ["idle_ms"] = 0 }
                            : new JsonObject { ["await_tracepoint_id"] = id, ["tracepoint_timeout_ms"] = 5000 },
                        ["probes"] = probe is null ? new JsonArray() : new JsonArray(probe),
                    }),
                }),
            },
        };
        static JsonNode? Transition(JsonObject result) => result["data"]?["cases"]?[0]?["transitions"]?[0];
        static JsonNode? Observation(JsonObject result) => Transition(result)?["probes"]?["after"]?[0];
        async Task Start()
        {
            var launch = await Call("start_debug", new JsonObject
                { ["program"] = source, ["pre_build"] = false, ["stop_at_entry"] = !initialLaunch });
            Assert.True((bool?)launch["data"]?["success"], launch.ToJsonString());
            if (initialLaunch) return;
            await harness.Fixture.WaitForEventAsync("stopped", deadline.Token);
            _ = await Call("get_threads", new JsonObject());
        }
        Task<JsonObject>? continuing = null;
        var releasedInitial = false;
        try
        {
            var id = Assert.IsType<string>((string?)(await Call("add_tracepoint", Trace()))["data"]?["id"]);
            Assert.Null((await Call("add_breakpoint", Location(initialLaunch ? 2 : 3)))["error"]);
            await Start();
            if (initialRelease is not null)
            {
                await harness.Fixture.WaitForTranscriptKindAsync("initial-stop-gated", deadline.Token);
                await using (var gate = new FileStream(initialRelease, FileMode.CreateNew))
                {
                    releasedInitial = true;
                    await gate.WriteAsync(new byte[] { 1 }, deadline.Token);
                }
                var result = await Call("run_runtime_smoke", Input(After("expected_hit_count", 1), id));
                Assert.True((string?)result["data"]?["status"] == "PASS", result.ToJsonString());
                Assert.Equal(1, (int?)Observation(result)?["value"]?["hit_count"]);
                Assert.DoesNotContain(await harness.Fixture.ReadTranscriptAsync(), entry => entry.Command == "continue");
                return;
            }
            continuing = Call("continue_execution", new JsonObject());
            if (!expressionFails)
            {
                await harness.Fixture.WaitForTranscriptKindAsync("evaluate-response-gated", deadline.Token);
                var pending = await Call("run_runtime_smoke", Input(After("expected_hit_count", 1)));
                var started = await Call("runtime_smoke_run_plan", Input(After("expected_hit_count", 1), id));
                var run = Assert.IsType<string>((string?)started["data"]?["run_id"]);
                JsonObject Wait(int ms) => new() { ["run_id"] = run, ["timeout_ms"] = ms };
                var waiting = await Call("runtime_smoke_wait_for_result", Wait(200));
                harness.Fixture.ReleaseStackTraceResponse();
                await continuing;
                var finished = await Call("runtime_smoke_wait_for_result", Wait(5000));
                var result = await Call("runtime_smoke_get_result", new JsonObject { ["run_id"] = run });
                Assert.Equal("RUNNING", (string?)waiting["data"]?["lifecycle_status"]);
                Assert.Equal("PASS", (string?)finished["data"]?["status"]);
                Assert.Equal(1, (int?)Observation(result)?["value"]?["hit_count"]);
                Assert.Equal("BLOCKED", (string?)pending["data"]?["status"]);
                Assert.Equal(0, (int?)Observation(pending)?["value"]?["hit_count"]);
            }
            else
            {
                await continuing;
                var failure = await Call("run_runtime_smoke", Input(After("expected_hit_count", 1)));
                Assert.Equal("BLOCKED", (string?)failure["data"]?["status"]);
                Assert.Equal("TRACEPOINT_EXPRESSION_ERROR", (string?)Observation(failure)?["classification"]);
                Assert.Equal("<error: evaluation failed>", (string?)Observation(failure)?["value"]?["logs"]?[0]?["value"]);
                var settle = await Call("run_runtime_smoke", Input(null, id));
                Assert.Equal("BLOCKED", (string?)settle["data"]?["status"]);
                Assert.Equal("TRACEPOINT_EXPRESSION_ERROR", (string?)Transition(settle)?["settle"]?["classification"]);
            }

            var log = Assert.IsType<JsonArray>((await Call("get_trace_log", new JsonObject()))["data"]?["entries"]);
            Assert.Equal(id, (string?)Assert.Single(log)?["tracepoint_id"]);
            var stopped = await Call("stop_debug", new JsonObject());
            Assert.True((bool?)stopped["data"]?["success"], stopped.ToJsonString());
            await Start();

            var stale = await Call("run_runtime_smoke", Input(After("expected_hit_count", 1)));
            Assert.Equal("FAIL", (string?)stale["data"]?["status"]);
            Assert.Equal(0, (int?)Observation(stale)?["value"]?["hit_count"]);
            Assert.Empty(Assert.IsType<JsonArray>(Observation(stale)?["value"]?["logs"]));
            var containment = await Call("run_runtime_smoke", Input(After("expect", "contains:'hit_count': 0")));
            Assert.Equal("PASS", (string?)containment["data"]?["status"]);
            var absent = await Call("run_runtime_smoke", Input(After("expected", "contains:'hit_count': 1")));
            Assert.Equal("FAIL", (string?)absent["data"]?["status"]);
            var exact = await Call("run_runtime_smoke", Input(After("expected", new JsonObject { ["hit_count"] = 0, ["logs"] = new JsonArray() })));
            Assert.Equal("PASS", (string?)exact["data"]?["status"]);
            var historical = (await Call("get_trace_log", new JsonObject()))["data"]?["entries"];
            Assert.True(JsonNode.DeepEquals(log, historical));
            var removed = await Call("remove_tracepoint", new JsonObject { ["tracepoint_id"] = id });
            Assert.Equal(1, (int?)removed["data"]?["hit_count"]);
        }
        finally
        {
            harness.Fixture.ReleaseStackTraceResponse();
            try
            {
                if (continuing is not null) await Record.ExceptionAsync(async () => await continuing.WaitAsync(deadline.Token));
                await harness.CallLegacyWithMetaAsync("stop_debug", new JsonObject(), "trace-evidence-stop", owner);
            }
            finally
            {
                Environment.SetEnvironmentVariable(sourceVariable, previous);
                if (releasedInitial) File.Delete(initialRelease!);
            }
        }
    }

    [Theory]
    [InlineData("abandoned")]
    [InlineData("replaced")]
    [InlineData("owner-handoff")]
    [InlineData("owner-before-classification")]
    [InlineData("replaced-before-classification")]
    [InlineData("owned-stop-before-ack")]
    [InlineData("owned-stop-after-timeout")]
    [InlineData("owned-stop-after-quick-evaluation")]
    public async Task LegacyRuntimeSmoke_TracepointEvidenceKeepsOriginalHitCustody(string scenario)
    {
        var inspectRunning = scenario == "owned-stop-after-quick-evaluation";
        var lateStop = scenario == "owned-stop-after-timeout" || inspectRunning;
        var heldStop = scenario is "owner-before-classification" or "replaced-before-classification" or "owned-stop-before-ack";
        var shouldRecord = lateStop || scenario is "abandoned" or "owned-stop-before-ack";
        var foreignContinue = scenario is "owner-handoff" or "owner-before-classification";
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(
            LifecycleMode: "all-stop", StopReason: "entry", SuppressLifecycleEvents: inspectRunning,
            PauseResponseMode: inspectRunning ? "stopped-before-ack" : "ack-only",
            NextResponseMode: scenario switch
            {
                "owned-stop-after-timeout" or "owned-stop-after-quick-evaluation" => "continue-ack-held-stop",
                "owner-before-classification" => "continue-hold-breakpoint",
                "replaced-before-classification" or "owned-stop-before-ack" => "continue-breakpoint-hold-ack",
                _ => "continue-trace-twice",
            },
            StackTraceResponseMode: "legacy-breakpoint-frame", SetBreakpointsResponseMode: "stable-id"),
            outputScript: scenario == "abandoned" ? new JsonObject
            {
                ["breakpointCapabilities"] = new JsonObject { ["supportsConditionalBreakpoints"] = true },
            } : null);
        harness.EnableLegacyCompat();
        const string owner = "trace-owner-a", other = "trace-owner-b";
        const string sourceVariable = "CONTROLLED_DAP_BREAKPOINT_SOURCE", timeoutVariable = "NETCOREDBG_SESSION_TIMEOUT";
        var source = harness.ProgramPath;
        var previousSource = Environment.GetEnvironmentVariable(sourceVariable);
        var previousTimeout = Environment.GetEnvironmentVariable(timeoutVariable);
        Environment.SetEnvironmentVariable(sourceVariable, source);
        Environment.SetEnvironmentVariable(timeoutVariable, "5");
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(lateStop ? 45 : 20));
        async Task<JsonObject> Call(string tool, JsonObject args, string caller = owner) =>
            Content(await harness.CallLegacyWithMetaAsync(tool, args, $"trace-custody-{Guid.NewGuid():N}", caller, deadline.Token));
        JsonObject Location(int line) => new() { ["file"] = source, ["line"] = line };
        JsonObject Trace()
        {
            var point = Location(2);
            point["expression"] = scenario == "replaced" ? "traceExpressionHeld" : "6 * 7";
            return point;
        }
        async Task<JsonObject> Run(JsonObject settle, JsonObject? observation = null)
        {
            var transition = new JsonObject
            {
                ["action"] = new JsonObject { ["kind"] = "noop" }, ["settle"] = settle,
                ["probes"] = observation is null ? new JsonArray() : new JsonArray(observation),
            };
            return await Call("run_runtime_smoke", new JsonObject { ["plan"] = new JsonObject
            {
                ["schema"] = "netcoredbg.runtime_smoke.v2",
                ["cases"] = new JsonArray(new JsonObject { ["id"] = "custody", ["transitions"] = new JsonArray(transition) }),
            } });
        }
        Task<JsonObject>? continuing = null;
        try
        {
            var id = Assert.IsType<string>((string?)(await Call("add_tracepoint", Trace()))["data"]?["id"]);
            if (scenario == "abandoned")
            {
                var conditional = Location(2);
                conditional["condition"] = "traceConditionHeldThenTrue";
                Assert.False((bool?)(await Call("add_breakpoint", conditional))["data"]?["verified"]);
            }
            else if (lateStop || foreignContinue || scenario == "owned-stop-before-ack")
                Assert.Null((await Call("add_breakpoint", Location(2)))["error"]);
            var launch = await Call("start_debug", new JsonObject { ["program"] = source, ["pre_build"] = false, ["stop_at_entry"] = !inspectRunning });
            Assert.True((bool?)launch["data"]?["success"], launch.ToJsonString());
            if (!inspectRunning) await harness.Fixture.WaitForEventAsync("stopped", deadline.Token);
            var session = harness.LegacySessionId;
            var cursor = Assert.IsType<JsonObject>((await Call("mark_trace_cursor", new JsonObject()))["data"]?["cursor"]);
            if (lateStop)
            {
                if (inspectRunning)
                {
                    var evaluation = Call("quick_evaluate", new JsonObject { ["expression"] = "tupleVar" });
                    await harness.Fixture.WaitForTranscriptKindAsync("pause-response-gated", deadline.Token);
                    Assert.False(evaluation.IsCompleted);
                    harness.Fixture.ReleasePauseResponse();
                    var evaluated = await evaluation;
                    Assert.Null(evaluated["error"]);
                }
                else
                {
                    continuing = Call("continue_execution", new JsonObject());
                    var timedOut = await continuing;
                    Assert.Null(timedOut["error"]);
                    Assert.True((bool?)timedOut["timed_out"], timedOut.ToJsonString());
                    Assert.Equal("running", (string?)timedOut["state"]);
                }
                await harness.Fixture.WaitForTranscriptKindAsync("continue-acknowledged", deadline.Token);
                harness.Fixture.ReleaseNextResponse();
                await harness.Fixture.WaitForTranscriptKindAsync("continue-later-stop", deadline.Token);
                while (((await Call("get_trace_delta", new JsonObject { ["cursor"] = cursor.DeepClone() }))["data"]?["entries"] as JsonArray)?.Count == 0)
                    await Task.Delay(10, deadline.Token);
                var transcript = await harness.Fixture.ReadTranscriptAsync();
                Assert.Single(transcript, static entry => entry.Kind == "request" && entry.Command == "continue");
                Assert.Equal(inspectRunning ? 2 : 1, transcript.Count(static entry => entry.Kind == "request" && entry.Command == "evaluate"));
            }
            else if (heldStop)
            {
                if (foreignContinue) await harness.ExpireLegacyOwnerForTestAsync();
                continuing = Call("continue_execution", new JsonObject(), foreignContinue ? other : owner);
                await harness.Fixture.WaitForTranscriptKindAsync(foreignContinue ? "trace-stop-gated" : "trace-stopped-before-ack", deadline.Token);
                Assert.False(continuing.IsCompleted);
                if (foreignContinue)
                {
                    Assert.Equal(other, harness.LegacyOwnerForTest());
                    await harness.ExpireLegacyOwnerForTestAsync();
                }
                if (scenario != "owned-stop-before-ack")
                {
                    var edit = await Call("add_breakpoint", Location(foreignContinue ? 3 : 2));
                    Assert.True((bool?)edit["data"]?["verified"], edit.ToJsonString());
                }
                Assert.Equal(owner, harness.LegacyOwnerForTest());
                harness.Fixture.ReleaseContinueResponse();
                Assert.Null((await continuing)["error"]);
                var transcript = await harness.Fixture.ReadTranscriptAsync();
                Assert.Single(transcript, static entry => entry.Kind == "request" && entry.Command == "continue");
                Assert.Single(transcript, static entry => entry.Kind == "request" && entry.Command == "evaluate");
            }
            else if (scenario == "owner-handoff")
            {
                await harness.ExpireLegacyOwnerForTestAsync();
                Assert.Null((await Call("continue_execution", new JsonObject(), other))["error"]);
                Assert.Equal(other, harness.LegacyOwnerForTest());
                await harness.ExpireLegacyOwnerForTestAsync();
                Assert.Null((await Call("add_breakpoint", Location(3)))["error"]);
                Assert.Equal(owner, harness.LegacyOwnerForTest());
            }
            else
            {
                continuing = Call("continue_execution", new JsonObject());
                await harness.Fixture.WaitForTranscriptKindAsync("evaluate-response-gated", deadline.Token);
                var edit = await Call("add_breakpoint", Location(scenario == "abandoned" ? 3 : 2));
                Assert.True((bool?)edit["data"]?["verified"], edit.ToJsonString());
                harness.Fixture.ReleaseStackTraceResponse();
                Assert.Null((await continuing)["error"]);
                if (scenario == "abandoned")
                {
                    var before = (await Call("get_trace_delta", new JsonObject { ["cursor"] = cursor.DeepClone() }))["data"]?["entries"];
                    Assert.Empty(Assert.IsType<JsonArray>(before));
                    var evaluate = Assert.Single(await harness.Fixture.ReadTranscriptAsync(),
                        static entry => entry.Kind == "request" && entry.Command == "evaluate");
                    using var wire = JsonDocument.Parse(Assert.IsType<string>(evaluate.RawPayload));
                    Assert.Equal("traceConditionHeldThenTrue", wire.RootElement.GetProperty("arguments").GetProperty("expression").GetString());
                    Assert.Null((await Call("continue_execution", new JsonObject()))["error"]);
                }
            }
            Assert.Equal(session, harness.LegacySessionId);
            var delta = (await Call("get_trace_delta", new JsonObject { ["cursor"] = cursor.DeepClone() }))["data"];
            Assert.False((bool?)delta?["stale"]);
            Assert.Equal(id, (string?)Assert.Single(Assert.IsType<JsonArray>(delta?["entries"]))?["tracepoint_id"]);
            var settle = await Run(new JsonObject { ["await_tracepoint_id"] = id, ["tracepoint_timeout_ms"] = 0 });
            Assert.Equal(shouldRecord ? "PASS" : "BLOCKED", (string?)settle["data"]?["status"]);
            var probe = Trace();
            probe["kind"] = "debug.tracepoint";
            probe["phase"] = "after";
            var expectedHits = shouldRecord ? 1 : 0;
            probe["expected_hit_count"] = expectedHits;
            var observation = await Run(new JsonObject { ["idle_ms"] = 0 }, probe);
            Assert.Equal("PASS", (string?)observation["data"]?["status"]);
            var observed = observation["data"]?["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0]?["value"];
            Assert.Equal(expectedHits, (int?)observed?["hit_count"]);
            Assert.Equal(expectedHits, Assert.IsType<JsonArray>(observed?["logs"]).Count);
            var removed = await Call("remove_tracepoint", new JsonObject { ["tracepoint_id"] = id });
            Assert.True(removed["error"] is null, removed.ToJsonString());
            Assert.Equal(scenario == "abandoned" ? 2 : 1, (int?)removed["data"]?["hit_count"]);
            if (scenario == "abandoned")
            {
                var restored = (await harness.Fixture.ReadTranscriptAsync()).Last(
                    static entry => entry.Kind == "request" && entry.Command == "setBreakpoints");
                using var wire = JsonDocument.Parse(Assert.IsType<string>(restored.RawPayload));
                var breakpoint = wire.RootElement.GetProperty("arguments").GetProperty("breakpoints")
                    .EnumerateArray().Single(static entry => entry.GetProperty("line").GetInt32() == 2);
                Assert.Equal("traceConditionHeldThenTrue", breakpoint.GetProperty("condition").GetString());
            }
        }
        finally
        {
            if (heldStop) harness.Fixture.ReleaseContinueResponse();
            if (inspectRunning) harness.Fixture.ReleasePauseResponse();
            if (lateStop) harness.Fixture.ReleaseNextResponse();
            harness.Fixture.ReleaseStackTraceResponse();
            if (continuing is not null) await Record.ExceptionAsync(async () => await continuing.WaitAsync(deadline.Token));
            await harness.CallLegacyWithMetaAsync("stop_debug", new JsonObject(), "trace-custody-stop", harness.LegacyOwnerForTest() ?? owner);
            Environment.SetEnvironmentVariable(sourceVariable, previousSource);
            Environment.SetEnvironmentVariable(timeoutVariable, previousTimeout);
        }
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_TracepointGuardRetainsCleanupAfterNoSend()
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(
            LifecycleMode: "all-stop", StopReason: "entry", NextResponseMode: "continue-ack-only"));
        harness.EnableLegacyCompat();
        const string owner = "guard-no-send-owner";
        var source = harness.ProgramPath;
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(15));
        async Task<JsonObject> Call(string tool, JsonObject args) =>
            Content(await harness.CallLegacyWithMetaAsync(tool, args, $"guard-no-send-{Guid.NewGuid():N}", owner, deadline.Token));
        var launch = await Call("start_debug", new JsonObject { ["program"] = source, ["pre_build"] = false, ["stop_at_entry"] = true });
        Assert.True((bool?)launch["data"]?["success"], launch.ToJsonString());
        try
        {
            var original = await Call("add_tracepoint", new JsonObject { ["file"] = source, ["line"] = 6, ["expression"] = "6 * 7" });
            var originalId = Assert.IsType<string>((string?)original["data"]?["id"]);
            var guarded = new JsonObject { ["kind"] = "debug.tracepoint", ["file"] = source, ["line"] = 8, ["expression"] = "6 * 7" };
            var scope = harness.CaptureTracepointScope(owner);
            var observe = Assert.IsAssignableFrom<Delegate>(scope.GetType().GetProperty("Observe")!.GetValue(scope));
            var armed = await Assert.IsAssignableFrom<Task<JsonObject>>(observe.DynamicInvoke(guarded, true, true, deadline.Token, null));
            Assert.Equal("PASS", (string?)armed["status"]);
            var afterArm = (await harness.Fixture.ReadTranscriptAsync()).Count;
            async Task<FixtureTranscriptEntry[]> Updates() => (await harness.Fixture.ReadTranscriptAsync()).Skip(afterArm)
                .Where(item => item.Kind == "request" && item.Command == "setBreakpoints").ToArray();
            async Task<object> InvokeCleanup(string operation, params object[] arguments)
            {
                var run = Assert.IsAssignableFrom<Delegate>(scope.GetType().GetProperty(operation)!.GetValue(scope));
                var task = Assert.IsAssignableFrom<Task>(run.DynamicInvoke(arguments));
                await task.WaitAsync(deadline.Token);
                return task.GetType().GetProperty("Result")!.GetValue(task)!;
            }

            var admission = harness.LegacyTracepointMutationGate;
            await admission.WaitAsync(deadline.Token);
            try
            {
                var notSent = await InvokeCleanup("Remove", (object)new[] { guarded });
                Assert.Contains("already in progress", Assert.IsType<string>(notSent.GetType().GetProperty("Failure")!.GetValue(notSent)));
                Assert.Empty(await Updates());
            }
            finally { admission.Release(); }

            var recovered = await InvokeCleanup("Cleanup");
            Assert.Equal(1, Assert.IsType<int>(recovered.GetType().GetProperty("Removed")!.GetValue(recovered)));
            Assert.Null(recovered.GetType().GetProperty("Failure")!.GetValue(recovered));
            var replacement = Assert.Single(await Updates());
            using var wire = JsonDocument.Parse(Assert.IsType<string>(replacement.RawPayload));
            Assert.Equal(6, Assert.Single(wire.RootElement.GetProperty("arguments").GetProperty("breakpoints").EnumerateArray())
                .GetProperty("line").GetInt32());
            var removed = await Call("remove_tracepoint", new JsonObject { ["tracepoint_id"] = originalId });
            Assert.Equal(originalId, (string?)removed["data"]?["removed"]);
        }
        finally { await harness.CallLegacyWithMetaAsync("stop_debug", new JsonObject(), "guard-no-send-stop", owner); }
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_PublicStopRetiresAcknowledgedArmBeforeDisconnect()
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(
            LifecycleMode: "all-stop", SetBreakpointsResponseMode: "hold-first-runtime"));
        harness.EnableLegacyCompat();
        const string owner = "acknowledged-arm-owner";
        var source = harness.ProgramPath;
        using var observation = new CancellationTokenSource(TimeSpan.FromSeconds(18));
        async Task<JsonObject> Call(string tool, JsonObject args, string id) =>
            Content(await harness.CallLegacyWithMetaAsync(tool, args, id, owner, observation.Token));
        var started = await Call("start_debug", new JsonObject
        {
            ["program"] = source, ["pre_build"] = false, ["stop_at_entry"] = true,
        }, "ack-arm-launch");
        Assert.True((bool?)started["data"]?["success"], started.ToJsonString());
        await harness.Fixture.WaitForEventAsync("stopped", observation.Token);
        var program = new JsonObject
        {
            ["probe"] = new JsonObject { ["kind"] = "debug.tracepoint", ["file"] = source, ["line"] = 8, ["expression"] = "6 * 7" },
            ["tracepoint_guard"] = new JsonObject { ["cleanup"] = new JsonObject { ["operations"] = new JsonArray("debug.tracepoint.remove") } },
        };
        int before = (await harness.Fixture.ReadTranscriptAsync()).Count;
        var run = await Call("runtime_smoke_run_probe", program, "ack-arm-run");
        string runId = Assert.IsType<string>((string?)run["data"]?["run_id"]);
        await harness.Fixture.WaitForTranscriptKindAsync("runtime-breakpoints-response-gated", observation.Token);
        var breakpointGate = harness.LegacyBreakpointUpdateGate;
        Task<JsonObject> stop;
        await harness.LegacyGate.WaitAsync(observation.Token);
        try
        {
            stop = Call("stop_debug", new JsonObject(), "ack-arm-stop");
            Assert.False(stop.IsCompleted);
            harness.Fixture.ReleaseNextResponse();
            await breakpointGate.WaitAsync(observation.Token);
            breakpointGate.Release();
        }
        finally
        {
            harness.Fixture.ReleaseNextResponse();
            harness.LegacyGate.Release();
        }
        var stopped = await stop.WaitAsync(observation.Token);
        Assert.True((bool?)stopped["data"]?["success"], stopped.ToJsonString());
        var result = await Call("runtime_smoke_get_result", new JsonObject { ["run_id"] = runId }, "ack-arm-result");
        Assert.Equal("STOPPED", (string?)result["data"]?["lifecycle_status"]);
        Assert.Equal("PASS", (string?)result["data"]?["cleanup"]?["status"]);
        Assert.Equal(1, (int?)result["data"]?["cleanup"]?["tracepoints_removed"]);
        var effects = (await harness.Fixture.ReadTranscriptAsync()).Skip(before)
            .Where(static item => item.Kind == "request" && item.Command is "setBreakpoints" or "disconnect").ToArray();
        Assert.Equal(new[] { "setBreakpoints", "setBreakpoints", "disconnect" }, effects.Select(item => item.Command));
        using var removal = JsonDocument.Parse(Assert.IsType<string>(effects[1].RawPayload));
        Assert.Equal(0, removal.RootElement.GetProperty("arguments").GetProperty("breakpoints").GetArrayLength());
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_TracepointGuardRetainsUnacknowledgedArmOnStop()
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(
            LifecycleMode: "all-stop", SetBreakpointsResponseMode: "hold-first-runtime"));
        harness.EnableLegacyCompat();
        const string owner = "smoke-tracepoint-unacknowledged-owner";
        var source = harness.ProgramPath;
        var request = new JsonObject
        {
            ["probe"] = new JsonObject { ["kind"] = "debug.tracepoint", ["file"] = source, ["line"] = 8, ["expression"] = "6 * 7" },
            ["tracepoint_guard"] = new JsonObject
            {
                ["cleanup"] = new JsonObject { ["operations"] = new JsonArray("debug.tracepoint.remove") },
            },
            ["budgets"] = new JsonObject { ["max_actions"] = 1, ["max_elapsed_seconds"] = 30 },
        };
        var launch = Content(await harness.CallLegacyWithMetaAsync("start_debug",
            new JsonObject { ["program"] = source, ["pre_build"] = false, ["stop_at_entry"] = true }, "trace-held-launch", owner));
        Assert.True((bool?)launch["data"]?["success"]);
        try
        {
            var before = (await harness.Fixture.ReadTranscriptAsync()).Count;
            var admitted = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_run_probe", request, "trace-held-run", owner));
            var runId = Assert.IsType<string>((string?)admitted["data"]?["run_id"]);
            using var budget = new CancellationTokenSource(TimeSpan.FromSeconds(15));
            await harness.Fixture.WaitForTranscriptKindAsync("runtime-breakpoints-response-gated", budget.Token);
            var byId = new JsonObject { ["run_id"] = runId };
            _ = await harness.CallLegacyWithMetaAsync("runtime_smoke_stop", byId, "trace-held-stop", owner, budget.Token);
            _ = await harness.CallLegacyWithMetaAsync("runtime_smoke_wait_for_result",
                new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 5000 }, "trace-held-wait", owner, budget.Token);
            var final = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_get_result", byId, "trace-held-result", owner, budget.Token));
            Assert.Equal("STOPPED", (string?)final["data"]?["lifecycle_status"]);
            Assert.Equal("FAIL", (string?)final["data"]?["cleanup"]?["status"]);
            Assert.Equal(0, (int?)final["data"]?["cleanup"]?["tracepoints_removed"]);
            Assert.Contains("outcome is unknown", (string?)final["data"]?["cleanup"]?["failures"]?[0]);
            var reset = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_cleanup_contract", new JsonObject(), "trace-held-reset", owner, budget.Token));
            Assert.Equal("FAIL", (string?)reset["data"]?["status"]);

            var refused = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_run_probe", request, "trace-held-retry", owner, budget.Token));
            Assert.Equal("BLOCKED", (string?)refused["data"]?["status"]);
            Assert.Null(refused["data"]?["run_id"]);
            var traffic = (await harness.Fixture.ReadTranscriptAsync()).Skip(before).ToArray();
            Assert.Single(traffic, entry => entry.Kind == "request" && entry.Command == "setBreakpoints");
            Assert.DoesNotContain(traffic, entry => entry.Kind == "runtime-breakpoints-response-releasing");
        }
        finally
        {
            harness.Fixture.ReleaseNextResponse();
            await harness.CallLegacyWithMetaAsync("stop_debug", new JsonObject(), "trace-held-debug-cleanup", owner);
        }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task LegacyRuntimeSmoke_EvaluateBudgetExpiryDoesNotClaimCleanOutcome(bool direct)
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(LifecycleMode: "all-stop"));
        harness.EnableLegacyCompat();
        const string owner = "smoke-evaluate-timeout-owner";
        var started = false;
        try
        {
            var launch = Content(await harness.CallLegacyWithMetaAsync("start_debug", new JsonObject
            {
                ["program"] = harness.ProgramPath,
                ["pre_build"] = false,
                ["stop_at_entry"] = true,
            }, "evaluate-timeout-launch", owner));
            Assert.True(launch["data"]?["success"]?.GetValue<bool>());
            started = true;
            using var observation = new CancellationTokenSource(TimeSpan.FromSeconds(10));
            await harness.Fixture.WaitForEventAsync("stopped", observation.Token);
            _ = await harness.CallLegacyWithMetaAsync("get_threads", new JsonObject(), "evaluate-timeout-barrier", owner);
            var stack = Content(await harness.CallLegacyWithMetaAsync("get_call_stack", new JsonObject(), "evaluate-timeout-stack", owner));
            Assert.NotEmpty(Assert.IsType<JsonArray>(stack["data"]?["frames"]));
            var probe = new JsonObject { ["kind"] = "debug.evaluate", ["phase"] = "after", ["expression"] = "fixture:timeout" };
            JsonObject finished;
            if (direct)
            {
                var plan = new JsonObject
                {
                    ["schema"] = "netcoredbg.runtime_smoke.v2",
                    ["budgets"] = new JsonObject { ["max_actions"] = 1, ["max_elapsed_seconds"] = 5 },
                    ["cases"] = new JsonArray(new JsonObject
                    {
                        ["id"] = "evaluate",
                        ["transitions"] = new JsonArray(new JsonObject
                        {
                            ["settle"] = new JsonObject { ["idle_ms"] = 0 },
                            ["probes"] = new JsonArray(probe.DeepClone()),
                        }),
                    }),
                };
                finished = Content(await harness.CallLegacyWithMetaAsync("run_runtime_smoke",
                    new JsonObject { ["plan"] = plan }, "evaluate-timeout-direct", owner).WaitAsync(TimeSpan.FromSeconds(20)));
            }
            else
            {
                var run = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_run_probe", new JsonObject
                {
                    ["probe"] = probe.DeepClone(),
                }, "evaluate-timeout-start", owner));
                var runId = Assert.IsType<string>(run["data"]?["run_id"]?.GetValue<string>());
                finished = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_wait_for_result",
                    new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 15000 }, "evaluate-timeout-wait", owner).WaitAsync(TimeSpan.FromSeconds(20)));
                Assert.True(finished["data"]?["final"]?.GetValue<bool>());
            }
            Assert.Equal("IMPASSE", finished["data"]?["status"]?.GetValue<string>());
            Assert.Contains("may have executed", finished["data"]?["reason"]?.GetValue<string>() ?? "", StringComparison.OrdinalIgnoreCase);
            Assert.NotEqual("PASS", finished["data"]?["cleanup"]?["status"]?.GetValue<string>());
            Assert.Single(await harness.Fixture.ReadTranscriptAsync(), item => item.Kind == "request" && item.Command == "evaluate");
            var cleanup = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_cleanup_contract", new JsonObject(), "evaluate-timeout-cleanup", owner));
            Assert.Equal("FAIL", cleanup["data"]?["status"]?.GetValue<string>());
            Assert.True(cleanup["data"]?["contaminated"]?.GetValue<bool>());
            var next = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_run_probe",
                new JsonObject { ["probe"] = probe.DeepClone() }, "evaluate-timeout-next", owner));
            Assert.Equal("BLOCKED", next["data"]?["status"]?.GetValue<string>());
        }
        finally
        {
            if (started) await Record.ExceptionAsync(async () => await harness.CallLegacyWithMetaAsync("stop_debug", new JsonObject(), "evaluate-timeout-stop", owner).WaitAsync(TimeSpan.FromSeconds(15)));
        }
    }

    [Theory]
    [InlineData(true, "success")]
    [InlineData(false, "success")]
    [InlineData(true, "timeout")]
    [InlineData(false, "timeout")]
    [InlineData(true, "negative")]
    [InlineData(false, "negative")]
    public async Task LegacyRuntimeSmoke_MixedEvaluationPreservesOrderAndStopsOnUnknownOutcome(bool direct, string mode)
    {
        bool uncertain = mode != "success";
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(LifecycleMode: "all-stop"));
        harness.EnableLegacyCompat();
        const string owner = "smoke-mixed-evaluate-owner";
        var started = false;
        try
        {
            var launch = Content(await harness.CallLegacyWithMetaAsync("start_debug", new JsonObject
            {
                ["program"] = harness.ProgramPath,
                ["pre_build"] = false,
                ["stop_at_entry"] = true,
            }, "mixed-evaluate-launch", owner));
            Assert.True(launch["data"]?["success"]?.GetValue<bool>());
            started = true;
            using var observation = new CancellationTokenSource(TimeSpan.FromSeconds(10));
            await harness.Fixture.WaitForEventAsync("stopped", observation.Token);
            _ = await harness.CallLegacyWithMetaAsync("get_threads", new JsonObject(), "mixed-evaluate-barrier", owner);
            var stack = Content(await harness.CallLegacyWithMetaAsync("get_call_stack", new JsonObject(), "mixed-evaluate-stack", owner));
            Assert.NotEmpty(Assert.IsType<JsonArray>(stack["data"]?["frames"]));
            var checkpoint = Content(await harness.CallLegacyWithMetaAsync("output_checkpoint",
                new JsonObject { ["name"] = "mixed-evaluate" }, "mixed-evaluate-checkpoint", owner));
            Assert.Equal("PASS", checkpoint["data"]?["status"]?.GetValue<string>());

            JsonObject Output(string name) => new()
            {
                ["kind"] = "output.since",
                ["phase"] = "after",
                ["name"] = name,
                ["checkpoint"] = "mixed-evaluate",
                ["regex"] = false,
                ["required"] = new JsonArray(),
                ["forbidden"] = new JsonArray(),
            };
            JsonObject Evaluate(string name, string expression) => new()
            {
                ["kind"] = "debug.evaluate",
                ["phase"] = "after",
                ["name"] = name,
                ["expression"] = expression,
                ["expected"] = "42",
            };
            var before = Output("before");
            if (mode == "negative") before["required"] = new JsonArray("missing-before-evaluation");
            var plan = new JsonObject
            {
                ["schema"] = "netcoredbg.runtime_smoke.v2",
                ["cases"] = new JsonArray(new JsonObject
                {
                    ["id"] = "mixed-evaluate",
                    ["transitions"] = new JsonArray(new JsonObject
                    {
                        ["settle"] = new JsonObject { ["idle_ms"] = 0 },
                        ["probes"] = new JsonArray(before, Evaluate("first", "6 * 7"),
                            Evaluate("second", mode == "timeout" ? "fixture:timeout" : mode == "negative" ? "fixture:negative" : "6 * 7"),
                            Output("after"), Evaluate("last", "6 * 7")),
                    }),
                }),
            };
            if (mode == "timeout") plan["budgets"] = new JsonObject { ["max_actions"] = 1, ["max_elapsed_seconds"] = 5 };
            JsonObject result;
            if (direct)
            {
                result = Content(await harness.CallLegacyWithMetaAsync("run_runtime_smoke",
                    new JsonObject { ["plan"] = plan }, "mixed-evaluate-direct", owner).WaitAsync(TimeSpan.FromSeconds(20)));
            }
            else
            {
                var run = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_run_plan",
                    new JsonObject { ["plan"] = plan }, "mixed-evaluate-start", owner));
                var runId = Assert.IsType<string>(run["data"]?["run_id"]?.GetValue<string>());
                result = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_wait_for_result",
                    new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 15000 }, "mixed-evaluate-wait", owner).WaitAsync(TimeSpan.FromSeconds(20)));
                Assert.True(result["data"]?["final"]?.GetValue<bool>());
                result = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_get_result",
                    new JsonObject { ["run_id"] = runId }, "mixed-evaluate-result", owner));
            }
            var data = Assert.IsType<JsonObject>(result["data"]);
            Assert.Equal(uncertain ? "IMPASSE" : "PASS", data["status"]?.GetValue<string>());
            var requests = (await harness.Fixture.ReadTranscriptAsync()).Where(item => item.Kind == "request" && item.Command == "evaluate").ToArray();
            Assert.Equal(uncertain ? 2 : 3, requests.Length);
            if (uncertain)
            {
                Assert.Contains("may have executed", data["reason"]?.GetValue<string>() ?? "", StringComparison.OrdinalIgnoreCase);
                Assert.NotEqual("PASS", data["cleanup"]?["status"]?.GetValue<string>());
                var next = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_run_plan",
                    new JsonObject { ["plan"] = plan.DeepClone() }, "mixed-evaluate-next", owner));
                Assert.Equal("BLOCKED", next["data"]?["status"]?.GetValue<string>());
            }
            else
            {
                Assert.Equal("PASS", data["cleanup"]?["status"]?.GetValue<string>());
                var probes = Assert.IsType<JsonArray>(data["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]);
                Assert.Equal(new[] { "output.since.before", "debug.evaluate.first", "debug.evaluate.second", "output.since.after", "debug.evaluate.last" },
                    probes.Select(item => item?["path"]?.GetValue<string>()));
                Assert.All(probes, item => Assert.Equal("PASS", item?["status"]?.GetValue<string>()));
                Assert.Equal("42", probes[1]?["value"]?.GetValue<string>());
                Assert.Equal("42", probes[2]?["value"]?.GetValue<string>());
                Assert.Equal("42", probes[4]?["value"]?.GetValue<string>());
            }
        }
        finally
        {
            if (started) await Record.ExceptionAsync(async () => await harness.CallLegacyWithMetaAsync("stop_debug", new JsonObject(), "mixed-evaluate-stop", owner).WaitAsync(TimeSpan.FromSeconds(15)));
        }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task LegacyRuntimeSmoke_EvaluationPhasesAssertExpectedOnlyAfter(bool declarePhases)
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(LifecycleMode: "all-stop"));
        harness.EnableLegacyCompat();
        const string owner = "smoke-evaluation-phases";
        var launch = Content(await harness.CallLegacyWithMetaAsync("start_debug", new JsonObject
        {
            ["program"] = harness.ProgramPath, ["pre_build"] = false, ["stop_at_entry"] = true,
        }, "evaluation-phases-launch", owner));
        Assert.True((bool?)launch["data"]?["success"], launch.ToJsonString());
        try
        {
            using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(12));
            await harness.Fixture.WaitForEventAsync("stopped", deadline.Token);
            _ = await harness.CallLegacyWithMetaAsync("get_threads", new JsonObject(), "evaluation-phases-threads", owner);
            var stack = Content(await harness.CallLegacyWithMetaAsync("get_call_stack", new JsonObject(), "evaluation-phases-stack", owner));
            Assert.NotEmpty(Assert.IsType<JsonArray>(stack["data"]?["frames"]));
            var probe = new JsonObject
            {
                ["kind"] = "debug.evaluate", ["name"] = "actual", ["expression"] = "6 * 7", ["expected"] = "wrong",
            };
            if (declarePhases) probe["phases"] = new JsonArray("before", "after");
            var args = new JsonObject
            {
                ["plan"] = new JsonObject
                {
                    ["schema"] = "netcoredbg.runtime_smoke.v2",
                    ["cases"] = new JsonArray(new JsonObject
                    {
                        ["id"] = "evaluation-phases",
                        ["transitions"] = new JsonArray(new JsonObject
                        {
                            ["action"] = new JsonObject { ["kind"] = "noop" },
                            ["settle"] = new JsonObject { ["idle_ms"] = 0 },
                            ["probes"] = new JsonArray(probe),
                        }),
                    }),
                },
            };
            var validated = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_validate_plan", args, "evaluation-phases-validate", owner));
            Assert.True((bool?)validated["data"]?["can_run"], validated.ToJsonString());
            Assert.DoesNotContain(await harness.Fixture.ReadTranscriptAsync(), item => item.Kind == "request" && item.Command == "evaluate");

            JsonObject response;
            if (declarePhases)
            {
                var started = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_run_plan", args, "evaluation-phases-start", owner));
                var id = Assert.IsType<string>((string?)started["data"]?["run_id"]);
                var waited = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_wait_for_result",
                    new JsonObject { ["run_id"] = id, ["timeout_ms"] = 10_000 }, "evaluation-phases-wait", owner)
                    .WaitAsync(TimeSpan.FromSeconds(15)));
                Assert.True((bool?)waited["data"]?["final"], waited.ToJsonString());
                response = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_get_result",
                    new JsonObject { ["run_id"] = id }, "evaluation-phases-result", owner));
            }
            else response = Content(await harness.CallLegacyWithMetaAsync("run_runtime_smoke", args, "evaluation-phases-run", owner)
                .WaitAsync(TimeSpan.FromSeconds(15)));
            var run = Assert.IsType<JsonObject>(response["data"]);
            Assert.Equal("FAIL", (string?)run["status"]);
            Assert.Equal(1, (int?)run["action_count"]);
            Assert.Equal("PASS", (string?)run["cleanup"]?["status"]);
            var result = run["cases"]?[0]?["transitions"]?[0];
            var before = Assert.Single(Assert.IsType<JsonArray>(result?["probes"]?["before"]));
            var after = Assert.Single(Assert.IsType<JsonArray>(result?["probes"]?["after"]));
            Assert.Equal("PASS", (string?)before?["status"]);
            Assert.Null(before?["reason"]);
            Assert.Equal("FAIL", (string?)after?["status"]);
            Assert.Equal("expected value did not match", (string?)after?["reason"]);
            Assert.Equal("42", (string?)result?["before"]?["debug.evaluate.actual"]);
            Assert.Equal("42", (string?)result?["after"]?["debug.evaluate.actual"]);
            Assert.Empty(Assert.IsType<JsonObject>(result?["diff"]));
            foreach (var observed in new[] { before, after })
            {
                Assert.Equal("actual", (string?)observed?["name"]);
                Assert.Equal("debug.evaluate.actual", (string?)observed?["path"]);
                Assert.Equal("42", (string?)observed?["value"]);
                Assert.Equal("wrong", (string?)observed?["expected"]);
            }
            Assert.Equal(2, (await harness.Fixture.ReadTranscriptAsync()).Count(item => item.Kind == "request" && item.Command == "evaluate"));
        }
        finally
        {
            await harness.CallLegacyWithMetaAsync("stop_debug", new JsonObject(), "evaluation-phases-stop", owner)
                .WaitAsync(TimeSpan.FromSeconds(15));
        }
    }

    [Theory]
    [InlineData("ready", "PASS")]
    [InlineData("not-ready", "FAIL")]
    public async Task LegacyRuntimeSmoke_FileJsonAfterOnlyReportsObservedAndExpected(string expected, string status)
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var path = Path.Combine(Path.GetDirectoryName(harness.ProgramPath)!, "smoke-state.json");
        await File.WriteAllTextAsync(path, """{"run_id":"ready"}""");
        var plan = FileJsonSmokePlan(path, expected);

        var validation = Content(await harness.CallLegacyAsync("runtime_smoke_validate_plan",
            new JsonObject { ["plan"] = plan.DeepClone() }, "smoke-validate"));
        Assert.Null(validation["error"]);
        Assert.True(validation["data"]?["can_run"]?.GetValue<bool>());

        var response = Content(await harness.CallLegacyAsync("run_runtime_smoke",
            new JsonObject { ["plan"] = plan.DeepClone() }, "smoke-run"));
        Assert.Null(response["error"]);
        var data = Assert.IsType<JsonObject>(response["data"]);
        Assert.Equal(status, data["status"]?.GetValue<string>());
        Assert.Equal(0, data["action_count"]?.GetValue<int>());
        var smokeCase = Assert.IsType<JsonObject>(Assert.Single(Assert.IsType<JsonArray>(data["cases"])));
        var transition = Assert.IsType<JsonObject>(Assert.Single(Assert.IsType<JsonArray>(smokeCase["transitions"])));
        Assert.Empty(Assert.IsType<JsonArray>(transition["actions"]));
        var probes = Assert.IsType<JsonObject>(transition["probes"]);
        Assert.Empty(Assert.IsType<JsonArray>(probes["before"]));
        var probe = Assert.IsType<JsonObject>(Assert.Single(Assert.IsType<JsonArray>(probes["after"])));
        Assert.Equal(status, probe["status"]?.GetValue<string>());
        Assert.Equal("ready", probe["value"]?.GetValue<string>());
        Assert.Equal(expected, probe["expected"]?.GetValue<string>());
        Assert.Equal("file.json.run_id", probe["path"]?.GetValue<string>());
        Assert.Equal($"file:{Path.GetFileName(path)}:$.run_id", probe["evidence_ref"]?.GetValue<string>());
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    [Theory]
    [InlineData(0, "PASS")]
    [InlineData(40, "PASS")]
    [InlineData(60_000, "IMPASSE")]
    public async Task LegacyRuntimeSmoke_V2BaselineWaitAndSettleRespectCaseBudget(int settleMs, string status)
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(), noDebugger: true);
        harness.EnableLegacyCompat();
        var root = Path.GetDirectoryName(harness.ProgramPath)!;
        harness.SetProjectRoot(root);
        var beforePath = Path.Combine(root, "settle-before.json");
        var afterPath = Path.Combine(root, "settle-after.json");
        var planPath = Path.Combine(root, "wait-settle-plan.json");
        const int baselineWaitMs = 25;
        var beforeValue = Guid.NewGuid().ToString("N");
        var afterValue = Guid.NewGuid().ToString("N");
        var plan = FileJsonSmokePlan(afterPath, "unused");
        plan["baseline"] = new JsonObject { ["steps"] = new JsonArray(new JsonObject
        {
            ["id"] = "baseline-wait",
            ["kind"] = "control_set",
            ["action"] = new JsonObject { ["kind"] = "wait", ["idle_ms"] = baselineWaitMs },
        }) };
        plan["budgets"] = new JsonObject { ["max_actions"] = 1, ["max_elapsed_seconds"] = 5 };
        var transition = plan["cases"]![0]!["transitions"]![0]!.AsObject();
        transition["action"] = new JsonObject { ["kind"] = "noop" };
        transition["settle"]!["idle_ms"] = settleMs;
        var probes = transition["probes"]!.AsArray();
        probes[0]!.AsObject().Remove("expected");
        var before = probes[0]!.DeepClone();
        before["phase"] = "before";
        before["path"] = beforePath;
        probes.Insert(0, before);
        await File.WriteAllTextAsync(planPath, plan.ToJsonString());

        var validation = Content(await harness.CallLegacyAsync("runtime_smoke_validate_plan",
            new JsonObject { ["plan_path"] = planPath }, "wait-settle-validate"));
        Assert.True((bool?)validation["data"]?["can_run"], validation.ToJsonString());
        await File.WriteAllTextAsync(beforePath, JsonSerializer.Serialize(new { run_id = beforeValue }));
        await File.WriteAllTextAsync(afterPath, JsonSerializer.Serialize(new { run_id = afterValue }));

        var started = Content(await harness.CallLegacyAsync("runtime_smoke_run_plan",
            new JsonObject { ["plan_path"] = planPath }, "wait-settle-start"));
        var runId = Assert.IsType<string>(started["data"]?["run_id"]?.GetValue<string>());
        var wait = Content(await harness.CallLegacyAsync("runtime_smoke_wait_for_result",
            new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 10_000 }, "wait-settle-wait").WaitAsync(TimeSpan.FromSeconds(12)));
        Assert.True((bool?)wait["data"]?["final"], wait.ToJsonString());
        var reply = Content(await harness.CallLegacyAsync("runtime_smoke_get_result",
            new JsonObject { ["run_id"] = runId }, "wait-settle-result"));
        var result = Assert.IsType<JsonObject>(reply["data"]);
        Assert.Equal(status, (string?)result["status"]);
        Assert.Equal(1, (int?)result["action_count"]);
        Assert.Equal("PASS", (string?)result["baseline"]?["status"]);
        var step = Assert.Single(Assert.IsType<JsonArray>(result["baseline"]?["steps"]));
        Assert.Equal("baseline-wait", (string?)step?["id"]);
        Assert.Equal("control_set", (string?)step?["kind"]);
        Assert.Equal("PASS", (string?)step?["result"]?["status"]);
        Assert.Equal("wait", (string?)step?["result"]?["route"]);
        Assert.Equal(baselineWaitMs, (int?)step?["result"]?["idle_ms"]);
        var row = Assert.Single(Assert.IsType<JsonArray>(result["cases"]));
        var observed = Assert.Single(Assert.IsType<JsonArray>(row?["transitions"]));
        var action = Assert.Single(Assert.IsType<JsonArray>(observed?["actions"]));
        Assert.Equal("noop", (string?)action?["route"]);
        const string probe = "file.json.run_id";
        Assert.Equal(beforeValue, (string?)observed?["before"]?[probe]);
        if (status == "IMPASSE")
        {
            Assert.Equal("elapsed time budget exhausted", (string?)observed?["reason"]);
            Assert.Null(observed?["settle"]);
            Assert.Empty(Assert.IsType<JsonObject>(observed?["after"]));
            Assert.Empty(Assert.IsType<JsonArray>(observed?["probes"]?["after"]));
        }
        else
        {
            Assert.Equal("PASS", (string?)observed?["settle"]?["status"]);
            Assert.Equal(settleMs, (int?)observed?["settle"]?["idle_ms"]);
            Assert.Equal(afterValue, (string?)observed?["after"]?[probe]);
        }
        Assert.Equal("PASS", (string?)result["cleanup"]?["status"]);
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    [Theory]
    [InlineData(true, false)]
    [InlineData(false, true)]
    [InlineData(false, false)]
    public async Task LegacyRuntimeSmoke_HeadlessInputPolicyPreservesScope(bool planPolicy, bool actionPolicy)
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(), noDebugger: true);
        harness.EnableLegacyCompat();
        var plan = JsonNode.Parse("""
            {"schema":"netcoredbg.runtime_smoke.v2",
             "baseline":{"steps":[{"id":"prepare","kind":"control_set","action":{"kind":"ui.noop"}}]},
             "cases":[{"id":"policy","transitions":[{"id":"sample","settle":{"idle_ms":0},
               "action":{"kind":"wait","idle_ms":1}}]}]}
            """)!.AsObject();
        plan["input_policy"] = new JsonObject { ["no_global_input"] = planPolicy };
        plan["cases"]![0]!["transitions"]![0]!["action"]!["input_policy"] = new JsonObject { ["no_global_input"] = actionPolicy };
        var args = new JsonObject { ["plan"] = plan };
        var admission = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_validate_plan", args, "policy-validate", "policy"));
        Assert.True((bool?)admission["data"]?["can_run"], admission.ToJsonString());
        Assert.Null(admission["data"]?["run_id"]);
        var envelope = Content(await harness.CallLegacyWithMetaAsync("run_runtime_smoke", args, "policy-run", "policy"));
        var result = Assert.IsType<JsonObject>(envelope["data"]);
        Assert.Equal("PASS", (string?)result["status"]);
        Assert.Equal(1, (int?)result["action_count"]);
        Assert.Equal(planPolicy ? true : (bool?)null, (bool?)result["input_policy"]?["no_global_input"]);
        Assert.Equal(planPolicy ? true : (bool?)null, (bool?)result["operator_isolated"]);
        Assert.Equal((bool?)result["input_policy"]?["no_global_input"], (bool?)result["compact"]?["input_policy"]?["no_global_input"]);
        Assert.Equal((bool?)result["operator_isolated"], (bool?)result["compact"]?["operator_isolated"]);
        Assert.Null(result["run_confidence"]);
        var baseline = Assert.IsType<JsonObject>(result["baseline"]?["steps"]?[0]?["result"]);
        Assert.Equal("noop", (string?)baseline["route"]);
        CheckPolicy(baseline, planPolicy);
        var action = Assert.IsType<JsonObject>(result["cases"]?[0]?["transitions"]?[0]?["actions"]?[0]);
        Assert.Equal("wait", (string?)action["route"]);
        Assert.Equal(1, (int?)action["idle_ms"]);
        CheckPolicy(action, planPolicy || actionPolicy);
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());

        static void CheckPolicy(JsonObject action, bool expected)
        {
            Assert.Equal(expected ? true : (bool?)null, (bool?)action["input_policy"]?["no_global_input"]);
            Assert.Equal(expected ? "BACKGROUND_SAFE" : null, (string?)action["input_classification"]);
            Assert.Equal(expected ? false : (bool?)null, (bool?)action["physical_fallback_attempted"]);
            Assert.Equal(expected ? true : (bool?)null, (bool?)action["operator_isolated"]);
        }
    }

    [Theory]
    [InlineData("{\"max\":0}", false, false, "FAIL", "max")]
    [InlineData("{\"min\":1000000.5}", false, false, "FAIL", "min")]
    [InlineData("{\"max\":\"0\",\"min\":null}", false, true, "PASS", null)]
    [InlineData("{\"max\":0}", true, false, "IMPASSE", "max")]
    public async Task LegacyRuntimeSmoke_ActionLatencyThresholdRetainsMeasuredCase(string bounds, bool actionLimit,
        bool durable, string expectedStatus, string? breachedSide)
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(), noDebugger: true);
        harness.EnableLegacyCompat();
        var plan = JsonNode.Parse("""
            {
              "schema": "netcoredbg.runtime_smoke.v2",
              "cases": [{"id":"threshold-case", "transitions":[
                {"id":"wait", "action":{"kind":"wait", "idle_ms":60}, "settle":{"idle_ms":0}, "probes":[]},
                {"id":"settle", "action":{"kind":"noop"}, "settle":{"idle_ms":80}, "probes":[]}
              ]}]
            }
            """)!.AsObject();
        var limits = new JsonObject { ["action_latency_ms"] = JsonNode.Parse(bounds) };
        plan["metrics_thresholds"] = limits;
        if (actionLimit) plan["budgets"] = new JsonObject { ["max_actions"] = 1 };
        var arguments = new JsonObject { ["plan"] = plan };
        var validation = Content(await harness.CallLegacyAsync("runtime_smoke_validate_plan", arguments, "clock-validate"));
        Assert.True((bool?)validation["data"]?["can_run"], validation.ToJsonString());

        JsonNode? result;
        if (durable)
        {
            var started = Content(await harness.CallLegacyAsync("runtime_smoke_run_plan", arguments, "clock-start"));
            var runId = Assert.IsType<string>((string?)started["data"]?["run_id"]);
            var waited = Content(await harness.CallLegacyAsync("runtime_smoke_wait_for_result",
                new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 10_000 }, "clock-wait"));
            Assert.True((bool?)waited["data"]?["final"], waited.ToJsonString());
            result = Content(await harness.CallLegacyAsync("runtime_smoke_get_result",
                new JsonObject { ["run_id"] = runId }, "clock-result"))["data"];
            Assert.Equal(runId, (string?)result?["run_id"]);
        }
        else result = Content(await harness.CallLegacyAsync("run_runtime_smoke", arguments, "clock-run"))["data"];

        Assert.Equal(expectedStatus, (string?)result?["status"]);
        if (expectedStatus == "FAIL") Assert.Equal("metric threshold exceeded", (string?)result?["reason"]);
        if (actionLimit) Assert.Equal("action budget exhausted", (string?)result?["reason"]);
        Assert.True(JsonNode.DeepEquals(limits, result?["metrics_thresholds"]));
        var row = Assert.Single(Assert.IsType<JsonArray>(result?["cases"]));
        Assert.Equal(expectedStatus, (string?)row?["status"]);
        var transitions = Assert.IsType<JsonArray>(row?["transitions"]);
        Assert.Equal(actionLimit ? 1 : 2, transitions.Count);
        var times = transitions.Select(transition => (long)transition!["metrics"]!["action_latency_ms"]!).ToArray();
        Assert.True(times[0] >= 40);
        if (!actionLimit) Assert.True(times[1] >= 60);
        Assert.All(transitions, transition => Assert.Equal("PASS", (string?)transition?["status"]));
        long latency = times.Sum();
        Assert.Equal(latency, (long?)row?["metrics"]?["action_latency_ms"]);
        var assertions = Assert.IsType<JsonArray>(row?["failed_assertions"]);
        if (breachedSide is null) Assert.Empty(assertions);
        else
        {
            var violation = Assert.Single(assertions);
            Assert.Equal("metric_threshold", (string?)violation?["kind"]);
            Assert.Equal("action_latency_ms", (string?)violation?["metric"]);
            Assert.Equal(latency, (long?)violation?["value"]);
            Assert.True(JsonNode.DeepEquals(limits["action_latency_ms"]?[breachedSide], violation?["threshold"]?[breachedSide]));
        }
        Assert.Equal("PASS", (string?)result?["cleanup"]?["status"]);
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_CaseMemoryThresholdDoesNotTreatAnUnboundTargetAsZero()
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(), noDebugger: true);
        harness.EnableLegacyCompat();
        var arguments = new JsonObject { ["plan"] = JsonNode.Parse("""
            {"schema":"netcoredbg.runtime_smoke.v2",
             "metrics_thresholds":{"working_set_delta_mb":{"max":-1},"private_bytes_delta_mb":{"min":1}},
             "cases":[{"transitions":[{"action":{"kind":"noop"},"settle":{"idle_ms":0},"probes":[]}]}]}
            """) };
        var validation = Content(await harness.CallLegacyAsync("runtime_smoke_validate_plan", arguments, "memory-validate"));
        Assert.True((bool?)validation["data"]?["can_run"], validation.ToJsonString());
        var envelope = Content(await harness.CallLegacyAsync("run_runtime_smoke", arguments, "memory-run"));
        var result = Assert.IsType<JsonObject>(envelope["data"]);
        Assert.Equal("PASS", (string?)result["status"]);
        Assert.Equal(1, (int?)result["action_count"]);
        var row = Assert.Single(Assert.IsType<JsonArray>(result["cases"]));
        Assert.Empty(Assert.IsType<JsonArray>(row?["failed_assertions"]));
        Assert.True((bool?)row?["metrics"]?["partial"]);
        foreach (var field in new[] { "working_set_delta_mb", "private_bytes_delta_mb" })
        {
            Assert.Null(row?["metrics"]?[field]);
            Assert.Equal("BLOCKED", (string?)row?["metrics"]?["field_status"]?[field]?["status"]);
        }
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_ActionLatencyThresholdRejectsAnUnreportablePlanBeforeAdmission()
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(), noDebugger: true);
        harness.EnableLegacyCompat();
        var plan = JsonNode.Parse("""
            {"schema": "netcoredbg.runtime_smoke.v2",
             "metrics_thresholds": {"action_latency_ms": {"max": 0}},
             "cases": [{"transitions": [{"action": {"kind": "noop"}, "probes": []}]}]}
            """)!.AsObject();
        plan["metrics_thresholds"]!["action_latency_ms"]!["large_ignored_field"] = new string('x', 250_000);
        var steps = new JsonArray();
        for (int index = 0; index < 16; index++)
            steps.Add(new JsonObject { ["kind"] = "process.registry.assert_empty" });
        plan["cleanup"] = new JsonObject { ["steps"] = steps };
        var args = new JsonObject { ["plan"] = plan };
        var validation = Content(await harness.CallLegacyAsync("runtime_smoke_validate_plan", args, "oversized-limit-validate"));
        Assert.False((bool?)validation["data"]?["can_run"], validation.ToJsonString());
        Assert.Equal("metric thresholds exceed the native response budget", (string?)validation["data"]?["reason"]);
        var start = Content(await harness.CallLegacyAsync("runtime_smoke_run_plan", args, "oversized-limit-start"));
        Assert.Null(start["data"]?["run_id"]);
        Assert.Equal("BLOCKED", (string?)start["data"]?["status"]);
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    [Theory]
    [InlineData("complete", "PASS", 3, 3, "third")]
    [InlineData("failed-probe", "FAIL", 2, 2, "second")]
    [InlineData("action-limit", "IMPASSE", 1, 1, "first")]
    [InlineData("elapsed-limit", "IMPASSE", 2, 1, "first")]
    public async Task LegacyRuntimeSmoke_OrderedTransitionsKeepCompletedCaseEvidence(
        string mode, string status, int transitionCount, int actionCount, string lastComplete)
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var root = Path.GetDirectoryName(harness.ProgramPath)!;
        var plan = FileJsonSmokePlan(Path.Combine(root, "first-after.json"), "first-after");
        var transitions = plan["cases"]![0]!["transitions"]!.AsArray();
        var template = transitions[0]!.DeepClone();
        transitions.Clear();
        string[] names = ["first", "second", "third"];
        foreach (var name in names)
        {
            var beforePath = Path.Combine(root, name + "-before.json");
            var afterPath = Path.Combine(root, name + "-after.json");
            await File.WriteAllTextAsync(beforePath, JsonSerializer.Serialize(new { run_id = name + "-before" }));
            await File.WriteAllTextAsync(afterPath, JsonSerializer.Serialize(new { run_id = name + "-after" }));
            var transition = template.DeepClone().AsObject();
            transition["id"] = name;
            var second = name == "second";
            if (second && mode == "elapsed-limit")
                transition["action"] = new JsonObject { ["kind"] = "wait", ["idle_ms"] = 60_000 };
            else if (!second || mode != "action-limit")
                transition["action"] = new JsonObject { ["kind"] = "noop" };
            var probes = transition["probes"]!.AsArray();
            var after = probes[0]!.AsObject();
            after["path"] = afterPath;
            after["expected"] = second && mode == "failed-probe" ? "wrong" : name + "-after";
            var before = after.DeepClone().AsObject();
            before["phase"] = "before";
            before["path"] = beforePath;
            before["expected"] = name + "-before";
            probes.Insert(0, before);
            transitions.Add(transition);
        }
        if (mode == "action-limit") plan["budgets"] = new JsonObject { ["max_actions"] = 1 };
        if (mode == "elapsed-limit") plan["budgets"] = new JsonObject { ["max_elapsed_seconds"] = 2 };
        var validated = Content(await harness.CallLegacyAsync("runtime_smoke_validate_plan",
            new JsonObject { ["plan"] = plan.DeepClone() }, "ordered-validate"));
        Assert.True(validated["data"]?["can_run"]?.GetValue<bool>(), validated.ToJsonString());
        var response = Content(await harness.CallLegacyAsync("run_runtime_smoke",
            new JsonObject { ["plan"] = plan }, "ordered-run"));
        var data = Assert.IsType<JsonObject>(response["data"]);
        var row = Assert.IsType<JsonObject>(Assert.Single(Assert.IsType<JsonArray>(data["cases"])));
        var results = Assert.IsType<JsonArray>(row["transitions"]);
        const string probe = "file.json.run_id";
        Assert.Equal(status, (string?)data["status"]);
        Assert.Equal(status, (string?)row["status"]);
        Assert.Equal(actionCount, (int?)data["action_count"]);
        Assert.Equal(names.Take(transitionCount), results.Select(result => (string?)result?["id"]));
        Assert.Equal("first-before", (string?)results[0]?["before"]?[probe]);
        Assert.Equal("first-after", (string?)results[0]?["after"]?[probe]);
        Assert.Equal(lastComplete + "-after", (string?)row["after"]?[probe]);
        Assert.Equal(lastComplete + "-before", (string?)row["diff"]?[probe]?["from"]);
        Assert.Equal(lastComplete + "-after", (string?)row["diff"]?[probe]?["to"]);
        if (mode == "action-limit") Assert.Equal("action budget exhausted", (string?)row["reason"]);
        if (mode == "elapsed-limit")
        {
            Assert.Equal("elapsed time budget exhausted", (string?)row["reason"]);
            Assert.Equal("second-before", (string?)row["before"]?[probe]);
            Assert.Empty(Assert.IsType<JsonObject>(results[1]?["after"]));
            Assert.Empty(Assert.IsType<JsonObject>(results[1]?["diff"]));
        }
        if (mode == "failed-probe")
            Assert.Equal("wrong", (string?)results[1]?["probes"]?["after"]?[0]?["expected"]);
        Assert.Equal("PASS", (string?)data["cleanup"]?["status"]);
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    [Theory]
    [InlineData("{\"ready\":true,\"rows\":3}", "PASS", "PASS", "ORACLE_SOURCE_PASS", null, 32_768)]
    [InlineData("{\"rows\":4,\"ready\":true}", "PASS", "BLOCKED", "DISAGREEING_SOURCES", "DISAGREEING_SOURCES", 32_768)]
    [InlineData("{\"rows\":3.0,\"ready\":true}", "PASS", "BLOCKED", "DISAGREEING_SOURCES", "DISAGREEING_SOURCES", 32_768)]
    [InlineData(null, "PASS", "FAIL", "ORACLE_SOURCE_FAILED", "oracle source failed", 32_768)]
    [InlineData("{\"rows\":4,\"ready\":true}", "FAIL", "FAIL", "ORACLE_SOURCE_PASS", "oracle pack reported FAIL", 32_768)]
    [InlineData("{\"rows\":4,\"ready\":true}", "PASS", "BLOCKED", "DISAGREEING_SOURCES", "DISAGREEING_SOURCES", 128)]
    public async Task LegacyRuntimeSmoke_OraclePackComparesActualFileSources(
        string? rightValue, string declared, string status, string rightClassification, string? reason, int maxBytes)
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var root = Path.GetDirectoryName(harness.ProgramPath)!;
        var left = Path.Combine(root, "left.json");
        var right = Path.Combine(root, "right.json");
        await File.WriteAllTextAsync(left, """{"value":{"rows":3,"ready":true}}""");
        if (rightValue is not null) await File.WriteAllTextAsync(right, "{\"value\":" + rightValue + "}");
        static JsonObject Source(string id, string path) => new()
        {
            ["id"] = id,
            ["probe"] = new JsonObject { ["kind"] = "file.json", ["path"] = path, ["jsonpath"] = "$.value" },
        };
        var plan = FileJsonSmokePlan(left, "unused");
        plan["cases"]![0]!["transitions"]![0]!["probes"] = new JsonArray(new JsonObject
        {
            ["kind"] = "oracle_pack",
            ["phase"] = "after",
            ["schema"] = "netcoredbg.runtime_smoke.diagnostics.v1",
            ["id"] = "sample",
            ["status"] = declared,
            ["checks"] = new JsonArray(),
            ["limits"] = new JsonObject { ["max_text_length"] = 240, ["max_list_items"] = 8, ["max_json_bytes"] = maxBytes },
            ["sources"] = new JsonArray(Source("left", left), Source("right", right)),
        });
        var reply = Content(await harness.CallLegacyAsync("run_runtime_smoke",
            new JsonObject { ["plan"] = plan }, "oracle-pack-files"));
        var result = Assert.IsType<JsonObject>(reply["data"]);
        Assert.Equal(status, (string?)result["status"]);
        var observed = Assert.IsType<JsonObject>(result["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0]);
        Assert.Equal(status, (string?)observed["status"]);
        Assert.Equal(reason, (string?)observed["reason"]);
        var value = Assert.IsType<JsonObject>(observed["value"]);
        Assert.Equal("PASS", (string?)result["cleanup"]?["status"]);
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
        if (maxBytes == 128)
        {
            Assert.True((int?)value["json_bytes"] > maxBytes);
            Assert.Null(value["sources"]);
            Assert.Equal("diagnostic_value", (string?)Assert.Single(value["omitted_fields"]!.AsArray()));
            Assert.Null(observed["requested"]?["source_values"]);
            Assert.Equal("source_values", (string?)Assert.Single(observed["requested"]!["omitted_fields"]!.AsArray()));
            return;
        }
        Assert.Equal(new[] { "left", "right" }, value["sources"]!.AsArray().Select(item => (string?)item?["id"]));
        Assert.Equal(3, (int?)value["sources"]?[0]?["value"]?["rows"]);
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse(rightValue ?? "null"), value["sources"]?[1]?["value"]));
        Assert.Equal("file:left.json:$.value", (string?)value["manifest"]?["sources"]?[0]?["evidence_ref"]);
        Assert.Equal(rightClassification, (string?)value["manifest"]?["sources"]?[1]?["classification"]);
        if (status == "BLOCKED")
        {
            Assert.Equal("DISAGREEING_SOURCES", (string?)observed["classification"]);
            Assert.True(JsonNode.DeepEquals(value["source_values"], observed["requested"]?["source_values"]));
        }
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_OraclePackComparesOwnedOutputWithFileValue()
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        const string marker = "actual-from-owned-output";
        const string owner = "oracle-output-owner";
        var script = new JsonObject
        {
            ["launch"] = new JsonArray(new JsonObject
            {
                ["category"] = "stdout", ["output"] = $"source=oracle reason=ready value={marker}\n",
            }),
        };
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(LifecycleMode: "all-stop"), outputScript: script);
        harness.EnableLegacyCompat();
        var file = Path.Combine(Path.GetDirectoryName(harness.ProgramPath)!, "output-oracle.json");
        await File.WriteAllTextAsync(file, JsonSerializer.Serialize(new { value = marker }));
        var plan = FileJsonSmokePlan(file, marker);
        var output = new JsonObject
        {
            ["kind"] = "output.field", ["checkpoint"] = "before", ["source"] = "oracle", ["reason"] = "ready", ["field"] = "value",
        };
        plan["cases"]![0]!["transitions"]![0]!["probes"] = new JsonArray(new JsonObject
        {
            ["kind"] = "oracle_pack",
            ["phase"] = "after",
            ["schema"] = "netcoredbg.runtime_smoke.diagnostics.v1",
            ["id"] = "output-oracle",
            ["status"] = "PASS",
            ["checks"] = new JsonArray(),
            ["limits"] = new JsonObject { ["max_text_length"] = 240, ["max_list_items"] = 8, ["max_json_bytes"] = 32_768 },
            ["sources"] = new JsonArray(
                new JsonObject { ["id"] = "file", ["probe"] = new JsonObject { ["kind"] = "file.json", ["path"] = file, ["jsonpath"] = "$.value" } },
                new JsonObject { ["id"] = "output", ["probe"] = output }),
        });
        var checkpoint = Content(await harness.CallLegacyWithMetaAsync("output_checkpoint", new JsonObject { ["name"] = "before" }, "oracle-output-checkpoint", owner));
        Assert.Equal("PASS", (string?)checkpoint["data"]?["status"]);
        var launched = Content(await harness.CallLegacyWithMetaAsync("start_debug", new JsonObject
        {
            ["program"] = harness.ProgramPath, ["pre_build"] = false, ["stop_at_entry"] = true,
        }, "oracle-output-launch", owner));
        Assert.True((bool?)launched["data"]?["success"]);
        try
        {
            using var observation = new CancellationTokenSource(TimeSpan.FromSeconds(10));
            await harness.Fixture.WaitForEventAsync("stopped", observation.Token);
            _ = await harness.CallLegacyWithMetaAsync("get_threads", new JsonObject(), "oracle-output-barrier", owner);

            JsonObject Args() => new() { ["plan"] = plan.DeepClone() };
            var denied = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_run_plan", Args(), "oracle-output-foreign", "other-owner"));
            Assert.NotNull(denied["error"]);
            var direct = Content(await harness.CallLegacyWithMetaAsync("run_runtime_smoke", Args(), "oracle-output-agree", owner));
            Assert.Equal("PASS", (string?)direct["data"]?["status"]);
            var sources = direct["data"]?["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0]?["value"]?["sources"];
            Assert.Equal(marker, (string?)sources?[0]?["value"]);
            Assert.Equal("output.field", (string?)sources?[1]?["kind"]);
            Assert.Equal(marker, (string?)sources?[1]?["value"]);

            const string changed = "different-file-value";
            await File.WriteAllTextAsync(file, JsonSerializer.Serialize(new { value = changed }));
            var started = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_run_plan", Args(), "oracle-output-disagree", owner));
            var id = Assert.IsType<string>((string?)started["data"]?["run_id"]);
            var finished = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_wait_for_result", new JsonObject
            {
                ["run_id"] = id, ["timeout_ms"] = 5000,
            }, "oracle-output-wait", owner).WaitAsync(TimeSpan.FromSeconds(10)));
            Assert.True((bool?)finished["data"]?["final"]);
            Assert.Equal("BLOCKED", (string?)finished["data"]?["status"]);
            var retained = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_get_result",
                new JsonObject { ["run_id"] = id }, "oracle-output-result", owner));
            var result = retained["data"];
            Assert.Equal(id, (string?)result?["run_id"]);
            var observed = result?["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0];
            Assert.Equal("DISAGREEING_SOURCES", (string?)observed?["classification"]);
            Assert.Equal(changed, (string?)observed?["requested"]?["source_values"]?["file"]);
            Assert.Equal(marker, (string?)observed?["requested"]?["source_values"]?["output"]);

            await File.WriteAllTextAsync(file, """{"value":{"matched_line_count":1,"missing_required":[],"forbidden_matches":[]}}""");
            output.Clear();
            output["kind"] = "output.since";
            output["checkpoint"] = "before";
            output["required"] = new JsonArray(marker);
            output["regex"] = false;
            var counted = Content(await harness.CallLegacyWithMetaAsync("run_runtime_smoke", Args(), "oracle-output-count", owner));
            Assert.Equal("PASS", (string?)counted["data"]?["status"]);
            var value = counted["data"]?["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0]?["value"]?["sources"]?[1]?["value"];
            Assert.Equal(1, (int?)value?["matched_line_count"]);

            var before = Args();
            before["plan"]!["cases"]![0]!["transitions"]![0]!["probes"]![0]!["phase"] = "before";
            var beforeRun = Content(await harness.CallLegacyWithMetaAsync("run_runtime_smoke", before, "oracle-output-before", owner));
            Assert.Equal("PASS", (string?)beforeRun["data"]?["status"]);
            var observedBefore = beforeRun["data"]?["cases"]?[0]?["transitions"]?[0]?["probes"]?["before"]?[0];
            Assert.Equal(1, (int?)observedBefore?["value"]?["sources"]?[1]?["value"]?["matched_line_count"]);
        }
        finally
        {
            await harness.CallLegacyWithMetaAsync("stop_debug", new JsonObject(), "oracle-output-stop", owner).WaitAsync(TimeSpan.FromSeconds(10));
        }
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_HeldDiagnosticsReplayFromWaitButMarkStartsAfterProgress()
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(), noDebugger: true);
        harness.EnableLegacyCompat();
        var root = Path.GetDirectoryName(harness.ProgramPath)!;
        harness.SetProjectRoot(root);
        var plan = JsonNode.Parse("""
            {"schema":"netcoredbg.runtime_smoke.v2","name":"held-control",
             "cases":[{"id":"pending","transitions":[{"id":"hold","probes":[{
               "kind":"app_diagnostics","name":"pending","phase":"after",
               "schema":"netcoredbg.runtime_smoke.diagnostics.v1","app":{"name":"ReportingFixture"},
               "status":"PASS","observations":[],"redaction":{"omit_fields":[]},
               "limits":{"max_text_length":240,"max_list_items":8,"max_json_bytes":32768},
               "wait_json":{"timeout_ms":14000,"poll_interval_ms":40}
             }]}]}]}
            """)!;
        plan["cases"]![0]!["transitions"]![0]!["probes"]![0]!["wait_json"]!["path"] = Path.Combine(root, "unwritten.json");
        using var deadline = new CancellationTokenSource(ObservationTimeout);
        int sequence = 0;
        async Task<JsonObject> Call(string tool, JsonObject args)
        {
            var response = Content(await harness.CallLegacyAsync(tool, args, $"held-{++sequence}", deadline.Token));
            return Assert.IsType<JsonObject>(response["data"]);
        }
        var started = await Call("runtime_smoke_start", new JsonObject { ["plan"] = plan });
        var id = Assert.IsType<string>((string?)started["run_id"]);
        Assert.Empty(Assert.IsType<JsonArray>(started["app_diagnostics_history"]));
        JsonObject ById() => new() { ["run_id"] = id };
        Task<JsonObject> Delta(JsonNode cursor) => Call("runtime_smoke_get_event_delta",
            new JsonObject { ["cursor"] = cursor.DeepClone(), ["event_limit"] = 1 });
        JsonObject mark;
        while (true)
        {
            mark = await Call("runtime_smoke_mark_event_cursor", new JsonObject { ["run_id"] = id, ["include_app_diagnostics"] = true });
            Assert.False((bool?)mark["final"]);
            if ((int?)mark["cursor"]?["sources"]?["app_diagnostics"]?["entry_count"] == 1) break;
            await Task.Delay(25, deadline.Token);
        }
        Assert.Equal(1, (int?)mark["cursor"]?["sources"]?["app_diagnostics"]?["after_index"]);
        var active = await Call("runtime_smoke_get_result", ById());
        var progress = Assert.Single(Assert.IsType<JsonArray>(active["app_diagnostics_history"]));
        Assert.Equal("pending", (string?)progress?["case_id"]);
        Assert.Equal("RUNNING", (string?)progress?["status"]);
        Assert.Equal("wait_json", (string?)progress?["progress"]?["field"]);
        Assert.False((bool?)progress?["progress"]?["metadata"]?["observed"]);
        foreach (int timeout in new[] { 0, 25 })
        {
            var wait = await Call("runtime_smoke_wait_for_result", new JsonObject
            {
                ["run_id"] = id, ["timeout_ms"] = timeout, ["agent_mode"] = true,
            });
            Assert.Equal("BLOCKED", (string?)wait["status"]);
            Assert.Null(wait["result"]);
            Assert.Equal("held-control", (string?)wait["events"]?[0]?["plan_name"]);
            Assert.Equal(0, (int?)wait["event_cursor"]?["sources"]?["app_diagnostics"]?["after_index"]);
            Assert.Equal(1, (int?)wait["event_cursor"]?["sources"]?["app_diagnostics"]?["entry_count"]);
            var replay = await Delta(wait["agent_mode"]!["next_request"]!["arguments"]!["cursor"]!);
            Assert.True(JsonNode.DeepEquals(progress, Assert.Single(Assert.IsType<JsonArray>(replay["source_deltas"]?["app_diagnostics"]?["entries"]))));
            Assert.True(JsonNode.DeepEquals(mark["cursor"], replay["cursor"]));
        }
        var stopped = await Call("runtime_smoke_stop", ById());
        Assert.Equal("IMPASSE", (string?)stopped["status"]);
        Assert.Equal("PASS", (string?)stopped["cleanup"]?["status"]);
        Assert.False(stopped.ContainsKey("app_diagnostics_history"));
        var request = await Delta(mark["cursor"]!);
        var requested = Assert.IsType<JsonObject>(Assert.Single(Assert.IsType<JsonArray>(request["events"])));
        Assert.Equal("stop_requested", (string?)requested["kind"]);
        Assert.False(requested.ContainsKey("result_compact"));
        var last = await Delta(request["cursor"]!);
        var terminal = Assert.Single(Assert.IsType<JsonArray>(last["events"]));
        Assert.Equal("stopped", (string?)terminal?["kind"]);
        Assert.Equal("STOPPED", (string?)terminal?["status"]);
        Assert.Equal("IMPASSE", (string?)terminal?["result_compact"]?["status"]);
        Assert.True(JsonNode.DeepEquals(stopped["compact"], terminal?["result_compact"]));
        var tail = await Call("runtime_smoke_tail_events", new JsonObject { ["run_id"] = id, ["after_cursor"] = (int?)requested["cursor"], ["limit"] = 1 });
        Assert.True(JsonNode.DeepEquals(terminal, Assert.Single(Assert.IsType<JsonArray>(tail["events"]))));
        Assert.True(JsonNode.DeepEquals(stopped, await Call("runtime_smoke_get_result", ById())));
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_AppDiagnosticsObservesScopedFileCondition()
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        const string schema = "netcoredbg.runtime_smoke.diagnostics.v1";
        const string marker = "from-diagnostic-file-only";
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var scratch = Path.GetDirectoryName(harness.ProgramPath)!;
        var root = Directory.CreateDirectory(Path.Combine(scratch, "diagnostic-project")).FullName;
        harness.SetProjectRoot(root);
        var path = Path.Combine(root, "app-diagnostic.json");
        var plan = FileJsonSmokePlan(path, "unused");
        plan["cases"]![0]!["transitions"]![0]!["probes"] = new JsonArray(new JsonObject
        {
            ["kind"] = "app_diagnostics",
            ["phase"] = "after",
            ["schema"] = schema,
            ["app"] = new JsonObject { ["name"] = "Declared" },
            ["status"] = "PASS",
            ["observations"] = new JsonArray(),
            ["redaction"] = new JsonObject { ["omit_fields"] = new JsonArray("raw_tree") },
            ["limits"] = new JsonObject { ["max_text_length"] = 240, ["max_list_items"] = 8, ["max_json_bytes"] = 32_768 },
            ["wait_json"] = new JsonObject
            {
                ["path"] = path,
                ["condition"] = new JsonObject { ["jsonpath"] = "$.observations[0].value.ready", ["expected"] = true },
                ["timeout_ms"] = 0,
            },
        });
        JsonObject Args() => new() { ["plan"] = plan.DeepClone() };
        var admitted = Content(await harness.CallLegacyAsync("runtime_smoke_validate_plan", Args(), "validate-diagnostics"));
        Assert.Equal("PASS", (string?)admitted["data"]?["status"]);
        Assert.True((bool?)admitted["data"]?["can_run"]);
        Assert.Null(admitted["data"]?["run_id"]);

        async Task<JsonNode?> Observe(bool ready, int maxListItems = 1)
        {
            await File.WriteAllTextAsync(path, JsonSerializer.Serialize(new
            {
                schema, app = new { name = "ReportingFixture" }, status = "PASS",
                observations = new[] { new { kind = "app.snapshot", status = "PASS", value = new { ready, marker, items = new[] { "retained", "omitted" } } } },
                limits = new { max_text_length = 240, max_list_items = maxListItems, max_json_bytes = 32_768 },
            }));
            var response = Content(await harness.CallLegacyAsync("run_runtime_smoke", Args(), ready ? "diagnostics-ready" : "diagnostics-unready"));
            return response["data"]?["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0];
        }
        var blocked = await Observe(false);
        Assert.Equal("BLOCKED", (string?)blocked?["status"]);
        Assert.Equal("diagnostic JSON condition not satisfied", (string?)blocked?["reason"]);
        Assert.False((bool?)blocked?["value"]?["wait_json"]?["condition"]?["value"]);
        var observed = await Observe(true);
        Assert.Equal("PASS", (string?)observed?["status"]);
        Assert.Equal("diagnostic:app_diagnostics:ReportingFixture", (string?)observed?["evidence_ref"]);
        Assert.True((bool?)observed?["value"]?["wait_json"]?["condition"]?["matched"]);
        Assert.Equal(marker, (string?)observed?["value"]?["observations"]?[0]?["value"]?["marker"]);
        Assert.Equal("app-diagnostic.json", (string?)observed?["value"]?["manifest"]?["sources"]?[0]?["artifact_path"]);
        var items = Assert.IsType<JsonArray>(observed?["value"]?["observations"]?[0]?["value"]?["items"]);
        Assert.Equal(2, items.Count);
        Assert.Equal("retained", (string?)items[0]);
        Assert.Equal(1, (int?)items[1]?["omitted_count"]);

        var probe = plan["cases"]![0]!["transitions"]![0]!["probes"]![0]!;
        var largeArtifact = Path.Combine(root, "large-artifact.bin");
        using (var artifact = File.Create(largeArtifact)) artifact.SetLength(16 * 1024 * 1024 + 1);
        probe["artifacts"] = new JsonArray(largeArtifact);
        var withLargeArtifact = await Observe(true);
        Assert.Equal("PASS", (string?)withLargeArtifact?["status"]);
        Assert.Equal(largeArtifact, (string?)Assert.Single(Assert.IsType<JsonArray>(withLargeArtifact?["value"]?["freshness"]?["artifacts"]?["existing"])));

        var missingArtifact = Path.Combine(root, "missing-artifact.bin");
        var outsideArtifact = Path.Combine(scratch, "outside-artifact.bin");
        File.WriteAllText(outsideArtifact, "existing outside the configured project");
        probe["artifacts"] = new JsonArray(missingArtifact, outsideArtifact);
        var absentArtifacts = await Observe(true, maxListItems: 2);
        Assert.Equal("FAIL", (string?)absentArtifacts?["status"]);
        Assert.Equal(new[] { missingArtifact, outsideArtifact },
            Assert.IsType<JsonArray>(absentArtifacts?["value"]?["freshness"]?["artifacts"]?["missing"]).Select(item => (string?)item));
        probe.AsObject().Remove("artifacts");

        var run = Content(await harness.CallLegacyAsync("runtime_smoke_run_probe",
            new JsonObject { ["probe"] = probe.DeepClone() }, "diagnostics-probe"));
        var id = Assert.IsType<string>((string?)run["data"]?["run_id"]);
        var wait = Content(await harness.CallLegacyAsync("runtime_smoke_wait_for_result",
            new JsonObject { ["run_id"] = id, ["timeout_ms"] = 5000 }, "diagnostics-wait").WaitAsync(TimeSpan.FromSeconds(10)));
        Assert.Equal("PASS", (string?)wait["data"]?["status"]);
        var retained = Content(await harness.CallLegacyAsync("runtime_smoke_get_result", new JsonObject { ["run_id"] = id }, "diagnostics-retained"));
        Assert.Equal(marker, (string?)retained["data"]?["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0]?["value"]?["observations"]?[0]?["value"]?["marker"]);

        var rival = Path.Combine(scratch, "other-diagnostic.json");
        File.Copy(path, rival);
        probe["wait_json"]!["path"] = rival;
        var refused = Content(await harness.CallLegacyAsync("run_runtime_smoke", Args(), "diagnostics-outside"));
        var rejected = refused["data"]?["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0];
        Assert.Equal("BLOCKED", (string?)rejected?["status"]);
        Assert.Equal("diagnostic JSON path is invalid", (string?)rejected?["reason"]);
        Assert.Equal(0, (int?)rejected?["value"]?["observation_count"]);

        var original = probe["wait_json"]!.DeepClone();
        probe.AsObject().Remove("wait_json");
        probe["poll"] = new JsonObject { ["path"] = scratch, ["pattern"] = "other-diagnostic.json" };
        var outsideDirectory = Content(await harness.CallLegacyAsync("run_runtime_smoke", Args(), "diagnostics-poll-outside"));
        var directoryRefusal = outsideDirectory["data"]?["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0];
        Assert.Equal("BLOCKED", (string?)directoryRefusal?["status"]);
        Assert.Equal("diagnostic JSON path is invalid", (string?)directoryRefusal?["reason"]);
        Assert.Equal(0, (int?)directoryRefusal?["value"]?["observation_count"]);
        Assert.Null(directoryRefusal?["value"]?["poll"]?["matched_path"]);

        probe["poll"] = new JsonObject { ["path"] = path, ["pattern"] = "different-name.json" };
        var explicitPoll = Content(await harness.CallLegacyAsync("run_runtime_smoke", Args(), "diagnostics-poll-file"));
        var pollResult = explicitPoll["data"]?["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0];
        Assert.Equal("PASS", (string?)pollResult?["status"]);
        Assert.Equal(path, (string?)pollResult?["value"]?["poll"]?["matched_path"]);
        Assert.Equal(marker, (string?)pollResult?["value"]?["observations"]?[0]?["value"]?["marker"]);

        if (OperatingSystem.IsWindows())
        {
            string alias = Path.Combine(scratch, "DIAGNOSTIC-PROJECT");
            probe["poll"] = new JsonObject { ["path"] = alias, ["pattern"] = "app-diagnostic.json" };
            var aliasPoll = Content(await harness.CallLegacyAsync("run_runtime_smoke", Args(), "diagnostics-poll-root-alias"));
            var aliasResult = aliasPoll["data"]?["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0];
            Assert.Equal("PASS", (string?)aliasResult?["status"]);
            Assert.Equal(marker, (string?)aliasResult?["value"]?["observations"]?[0]?["value"]?["marker"]);
        }

        probe.AsObject().Remove("poll");
        probe["wait_json"] = original;
        probe["wait_json"]!["path"] = path;
        await File.WriteAllTextAsync(path, """{"status":"unrecognized","observations":[{"value":{"ready":true}}]}""");
        var malformed = Content(await harness.CallLegacyAsync("run_runtime_smoke", Args(), "diagnostics-malformed-file"));
        var missing = malformed["data"]?["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0];
        Assert.Equal("invalid app_diagnostics diagnostic", (string?)missing?["reason"]);
        Assert.Equal(schema, (string?)missing?["accepted"]?["schema"]);
        Assert.Equal("app_diagnostics", (string?)missing?["requested"]?["kind"]);

        await File.WriteAllTextAsync(path, """
            {"status":"BLOCKED","observations":[{"value":{"ready":true},"status":"BLOCKED",
            "reason":"awaiting report","requested":{"sequence":2},"accepted":{"sequence":1},"next_step":"Read the next report."}]}
            """);
        var reportsBlocked = Content(await harness.CallLegacyAsync("run_runtime_smoke", Args(), "diagnostics-reported-blocked"));
        var reported = reportsBlocked["data"]?["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0];
        Assert.Equal("awaiting report", (string?)reported?["reason"]);
        Assert.Equal(2, (int?)reported?["requested"]?["sequence"]);
        Assert.Equal("Read the next report.", (string?)reported?["next_step"]);
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_LargeSelectionErrorKeepsEarlierDurableEvidence()
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var root = Path.GetDirectoryName(harness.ProgramPath)!;
        var path = Path.Combine(root, "selection-budget.json");
        var marker = new string('a', 51_200);
        await File.WriteAllTextAsync(path, JsonSerializer.Serialize(new { run_id = marker }));
        var plan = FileJsonSmokePlan(path, "unused");
        var transitions = plan["cases"]![0]!["transitions"]!.AsArray();
        var first = transitions[0]!.AsObject();
        first["id"] = "completed";
        first["action"] = new JsonObject { ["kind"] = "noop" };
        first["probes"]![0]!.AsObject().Remove("expected");
        var second = first.DeepClone().AsObject();
        second["id"] = "error";
        var index = "-" + new string('9', 4_000);
        second["probes"]![0]!["jsonpath"] = "$[" + index + "]";
        transitions.Add(second);

        var started = Content(await harness.CallLegacyAsync("runtime_smoke_run_plan",
            new JsonObject { ["plan"] = plan.DeepClone() }, "selection-budget-start"));
        var runId = Assert.IsType<string>(started["data"]?["run_id"]?.GetValue<string>());
        var wait = Content(await harness.CallLegacyAsync("runtime_smoke_wait_for_result",
            new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 5000, ["after_cursor"] = 1 }, "selection-budget-wait").WaitAsync(TimeSpan.FromSeconds(10)));
        var failed = Assert.Single(Assert.IsType<JsonArray>(wait["data"]?["events"]));
        Assert.Equal("failed", (string?)failed?["kind"]);
        Assert.Equal(index.Length, (int?)failed?["result_compact"]?["exception"]?["message_length"]);
        Assert.DoesNotContain(index, wait.ToJsonString(), StringComparison.Ordinal);
        var final = Content(await harness.CallLegacyAsync("runtime_smoke_get_result",
            new JsonObject { ["run_id"] = runId }, "selection-budget-result"));
        var data = Assert.IsType<JsonObject>(final["data"]);
        Assert.True((bool?)data["final"]);
        Assert.Equal("FAIL", (string?)data["status"]);
        Assert.Equal("PASS", (string?)data["cleanup"]?["status"]);
        var exception = Assert.IsType<JsonObject>(data["exception"]);
        Assert.Equal("KeyError", (string?)exception["type"]);
        var result = Assert.IsType<JsonObject>(Assert.Single(Assert.IsType<JsonArray>(data["cases"])));
        Assert.Null(exception["message"]);
        Assert.Equal(index.Length, (int?)exception["message_length"]);
        Assert.Equal("message", (string?)Assert.Single(Assert.IsType<JsonArray>(exception["omitted_fields"])));
        var retained = Assert.IsType<JsonObject>(Assert.Single(Assert.IsType<JsonArray>(result["transitions"])));
        Assert.Equal("completed", (string?)retained["id"]);
        Assert.Equal(marker, (string?)retained["after"]?["file.json.run_id"]);
        Assert.Equal(1, (int?)data["action_count"]);
        Assert.InRange(System.Text.Encoding.UTF8.GetByteCount(data.ToJsonString()), 1, 256 * 1024);

        var direct = await harness.CallLegacyAsync("run_runtime_smoke",
            new JsonObject { ["plan"] = plan }, "selection-budget-direct");
        Assert.False(direct.IsError);
        Assert.Null(direct.StructuredContent);
        var error = JsonNode.Parse(Assert.IsType<TextContentBlock>(Assert.Single(direct.Content)).Text)!;
        Assert.Equal(index, (string?)error["error"]);
    }

    [Theory]
    [InlineData("ready", "PASS")]
    [InlineData("wrong", "FAIL")]
    public async Task LegacyRuntimeSmoke_MultipleReadOnlyProbesCollectEveryResult(string expected, string status)
    {
        if (!OperatingSystem.IsWindows()) return;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var path = Path.Combine(Path.GetDirectoryName(harness.ProgramPath)!, "multi-smoke-state.json");
        await File.WriteAllTextAsync(path, """{"run_id":"ready","route":"applied"}""");
        var checkpoint = Content(await harness.CallLegacyAsync("output_checkpoint", new JsonObject { ["name"] = "multi" }, "multi-checkpoint"));
        Assert.Equal("PASS", checkpoint["data"]?["status"]?.GetValue<string>());
        var plan = FileJsonSmokePlan(path, expected);
        var probes = plan["cases"]![0]!["transitions"]![0]!["probes"]!.AsArray();
        probes.Add(new JsonObject
        {
            ["kind"] = "output.since",
            ["phase"] = "after",
            ["name"] = "empty",
            ["checkpoint"] = "multi",
            ["regex"] = false,
            ["required"] = new JsonArray(),
            ["forbidden"] = new JsonArray(),
        });
        probes.Add(new JsonObject
        {
            ["kind"] = "file.json",
            ["phase"] = "after",
            ["name"] = "route",
            ["path"] = path,
            ["jsonpath"] = "$.route",
            ["expected"] = "applied",
        });

        var validation = Content(await harness.CallLegacyAsync("runtime_smoke_validate_plan", new JsonObject { ["plan"] = plan.DeepClone() }, "multi-validate"));
        Assert.True(validation["data"]?["can_run"]?.GetValue<bool>());
        var direct = Content(await harness.CallLegacyAsync("run_runtime_smoke", new JsonObject { ["plan"] = plan.DeepClone() }, "multi-direct"));
        var started = Content(await harness.CallLegacyAsync("runtime_smoke_run_plan", new JsonObject { ["plan"] = plan.DeepClone() }, "multi-start"));
        var runId = Assert.IsType<string>(started["data"]?["run_id"]?.GetValue<string>());
        var finished = Content(await harness.CallLegacyAsync("runtime_smoke_wait_for_result",
            new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 5000 }, "multi-wait").WaitAsync(TimeSpan.FromSeconds(10)));
        Assert.True(finished["data"]?["final"]?.GetValue<bool>());
        var retained = Content(await harness.CallLegacyAsync("runtime_smoke_get_result", new JsonObject { ["run_id"] = runId }, "multi-result"));
        foreach (var data in new[] { direct["data"], retained["data"] })
        {
            Assert.Equal(status, data?["status"]?.GetValue<string>());
            var transition = data?["cases"]?[0]?["transitions"]?[0];
            var observed = Assert.IsType<JsonArray>(transition?["probes"]?["after"]);
            Assert.Equal(3, observed.Count);
            Assert.Equal(new[] { "file.json.run_id", "output.since.empty", "file.json.route" }, observed.Select(x => x?["path"]?.GetValue<string>()));
            Assert.Equal(expected == "ready" ? "PASS" : "FAIL", observed[0]?["status"]?.GetValue<string>());
            Assert.Equal("PASS", observed[1]?["status"]?.GetValue<string>());
            Assert.Equal("PASS", observed[2]?["status"]?.GetValue<string>());
            Assert.Equal("ready", transition?["after"]?["file.json.run_id"]?.GetValue<string>());
            Assert.Equal("applied", transition?["after"]?["file.json.route"]?.GetValue<string>());
            Assert.Equal(3, data?["evidence_refs"]?.AsArray().Count);
        }
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_MultipleProbesRejectDuplicatePathsAndOversizedPlans()
    {
        if (!OperatingSystem.IsWindows()) return;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var path = Path.Combine(Path.GetDirectoryName(harness.ProgramPath)!, "multi-smoke-state.json");
        await File.WriteAllTextAsync(path, """{"run_id":"ready"}""");
        var plan = FileJsonSmokePlan(path, "ready");
        var probes = plan["cases"]![0]!["transitions"]![0]!["probes"]!.AsArray();
        probes.Add(probes[0]!.DeepClone());
        var duplicate = Content(await harness.CallLegacyAsync("runtime_smoke_validate_plan", new JsonObject { ["plan"] = plan.DeepClone() }, "multi-duplicate"));
        Assert.Equal("INVALID_SETUP", duplicate["data"]?["status"]?.GetValue<string>());
        var tooMany = FileJsonSmokePlan(path, "ready");
        var manyProbes = tooMany["cases"]![0]!["transitions"]![0]!["probes"]!.AsArray();
        for (int i = 1; i < 17; i++)
        {
            var extra = manyProbes[0]!.DeepClone().AsObject();
            extra["name"] = $"probe-{i}";
            manyProbes.Add(extra);
        }
        var bounded = Content(await harness.CallLegacyAsync("runtime_smoke_validate_plan", new JsonObject { ["plan"] = tooMany }, "multi-limit"));
        Assert.Equal("BLOCKED", bounded["data"]?["status"]?.GetValue<string>());
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    [Theory]
    [InlineData("action")]
    [InlineData("cleanup")]
    [InlineData("baseline")]
    public async Task LegacyRuntimeSmoke_UnsupportedPlanIsBlockedBeforeExecution(string unsupported)
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var path = Path.Combine(Path.GetDirectoryName(harness.ProgramPath)!, "smoke-state.json");
        await File.WriteAllTextAsync(path, """{"run_id":"ready"}""");
        var plan = FileJsonSmokePlan(path, "ready");
        var transition = plan["cases"]![0]!["transitions"]![0]!;
        switch (unsupported)
        {
            case "action":
                transition["action"] = new JsonObject { ["kind"] = "ui.invoke", ["selector"] = new JsonObject { ["automation_id"] = Guid.NewGuid().ToString("N") } };
                break;
            case "cleanup":
                plan["cleanup"] = new JsonObject { ["steps"] = new JsonArray(new JsonObject { ["kind"] = "fixture.restore", ["path"] = path }) };
                break;
            case "baseline":
                plan["baseline"] = new JsonObject { ["steps"] = new JsonArray(new JsonObject { ["kind"] = "debug.stop" }) };
                break;
        }

        var validation = Content(await harness.CallLegacyAsync("runtime_smoke_validate_plan",
            new JsonObject { ["plan"] = plan.DeepClone() }, "smoke-unsupported-validate"));
        Assert.Equal("BLOCKED", validation["data"]?["status"]?.GetValue<string>());
        Assert.False(validation["data"]?["can_run"]?.GetValue<bool>());

        var response = Content(await harness.CallLegacyAsync("run_runtime_smoke",
            new JsonObject { ["plan"] = plan.DeepClone() }, "smoke-unsupported-run"));
        Assert.Equal("BLOCKED", response["data"]?["status"]?.GetValue<string>());
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
        Assert.Equal("""{"run_id":"ready"}""", await File.ReadAllTextAsync(path));
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_NativeValidationDoesNotReportPythonEnvironmentLimits()
    {
        var previous = Environment.GetEnvironmentVariable("NETCOREDBG_MAX_TRACE_ENTRIES");
        try
        {
            Environment.SetEnvironmentVariable("NETCOREDBG_MAX_TRACE_ENTRIES", "not-a-number");
            await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
            harness.EnableLegacyCompat();
            var path = Path.Combine(Path.GetDirectoryName(harness.ProgramPath)!, "smoke-state.json");
            var response = Content(await harness.CallLegacyAsync("runtime_smoke_validate_plan",
                new JsonObject { ["plan"] = FileJsonSmokePlan(path, "ready") }, "smoke-native-limits"));
            var guardrail = response["data"]?["evidence_contract"]?["diagnostics"]?["tracepoint_guardrail"];
            Assert.Null(response["error"]);
            Assert.Null(guardrail?["runtime_limits"]);
            Assert.Contains("not derived from Python", guardrail?["runtime_limits_note"]?.GetValue<string>());
        }
        finally { Environment.SetEnvironmentVariable("NETCOREDBG_MAX_TRACE_ENTRIES", previous); }
    }

    [Theory]
    [InlineData("missing")]
    [InlineData("malformed")]
    public async Task LegacyRuntimeSmoke_FileFailuresAreNotReportedAsPass(string failure)
    {
        if (!OperatingSystem.IsWindows()) return;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var path = Path.Combine(Path.GetDirectoryName(harness.ProgramPath)!, "smoke-state.json");
        if (failure == "malformed") await File.WriteAllTextAsync(path, "{invalid");
        var response = Content(await harness.CallLegacyAsync("run_runtime_smoke",
            new JsonObject { ["plan"] = FileJsonSmokePlan(path, "ready") }, "smoke-file-failure"));
        Assert.Equal("FAIL", response["data"]?["status"]?.GetValue<string>());
        Assert.Equal("FAIL", response["data"]?["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0]?["status"]?.GetValue<string>());
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_RejectsUnmountedDriveBeforeFileAccess()
    {
        if (!OperatingSystem.IsWindows()) return;
        var mounted = DriveInfo.GetDrives().Select(drive => char.ToUpperInvariant(drive.Name[0])).ToHashSet();
        var letter = Enumerable.Range('C', 'Z' - 'C' + 1).Select(code => (char)code).FirstOrDefault(candidate => !mounted.Contains(candidate));
        Assert.NotEqual('\0', letter);
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var plan = FileJsonSmokePlan($"{letter}:\\not-mounted\\state.json", "ready");
        foreach (var tool in new[] { "runtime_smoke_validate_plan", "run_runtime_smoke" })
        {
            var response = Content(await harness.CallLegacyAsync(tool, new JsonObject { ["plan"] = plan.DeepClone() }, "smoke-unmounted-" + tool));
            Assert.Equal("BLOCKED", response["data"]?["status"]?.GetValue<string>());
            Assert.False(response["data"]?["can_run"]?.GetValue<bool>());
        }
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    [Theory]
    [Trait("Origin", "NCD-044")]
    [InlineData("json", """{"schema":"netcoredbg.runtime_smoke.v1","steps":[{"op":"debug.output_checkpoint","name":"begin"}]}""")]
    [InlineData("yaml", "schema: netcoredbg.runtime_smoke.v1\nsteps:\n- op: debug.output_checkpoint\n  name: begin")]
    public async Task LegacyRuntimeSmoke_PlanPathAdmitsWorkspaceWithoutFileProbes(string format, string text)
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(), noDebugger: true);
        harness.EnableLegacyCompat();
        var root = Directory.CreateDirectory(Path.Combine(OperatingSystem.IsMacOS() ? "/private/tmp" : Path.GetTempPath(),
            $"workspace-plan-{Guid.NewGuid():N}"));
        try
        {
            harness.SetProjectRoot(root.FullName);
            var path = Path.Combine(root.FullName, $"checkpoint.{format}");
            await File.WriteAllTextAsync(path, text);
            var result = Content(await harness.CallLegacyAsync("runtime_smoke_validate_plan",
                new JsonObject { ["plan_path"] = path }, "validate-workspace-plan"));
            var data = result["data"];
            Assert.True((bool?)data?["can_run"], result.ToJsonString());
            Assert.Equal(format, (string?)data?["plan_source"]?["format"]);
            Assert.Equal(path, (string?)data?["plan_source"]?["path"]);
            Assert.Null(data?["run_id"]);
            Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
        }
        finally { root.Delete(recursive: true); }
    }

    [Theory]
    [InlineData("json")]
    [InlineData("duplicate.json")]
    [InlineData("YML")]
    public async Task LegacyRuntimeSmoke_PlanPathValidatesThenRunsTheSamePlan(string extension)
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        var root = Path.GetDirectoryName(harness.ProgramPath)!;
        harness.EnableLegacyCompat();
        harness.SetProjectRoot(root);
        var marker = Path.Combine(root, "marker.json");
        var path = Path.Combine(root, $"plan.{extension}");
        var plan = FileJsonSmokePlan(marker, "ready");
        var json = extension != "YML";
        var planText = plan.ToJsonString();
        await File.WriteAllTextAsync(path, json ? (extension == "duplicate.json" ? "{\"schema\":\"ignored\"," + planText[1..] : planText) : $$"""
            schema: netcoredbg.runtime_smoke.v2
            cases:
            - id: state-only
              transitions:
              - settle: { idle_ms: 0 }
                probes:
                - kind: file.json
                  phase: after
                  name: run_id
                  path: {{JsonSerializer.Serialize(marker)}}
                  jsonpath: $.run_id
                  expected: ready
            """);

        var byFile = new JsonObject { ["plan_path"] = Path.GetRelativePath(Environment.CurrentDirectory, path) };
        var validation = Content(await harness.CallLegacyAsync("runtime_smoke_validate_plan", byFile, "plan-file-validation"));
        var inline = Content(await harness.CallLegacyAsync("runtime_smoke_validate_plan",
            new JsonObject { ["plan"] = plan }, "plan-inline-validation"));
        Assert.False(File.Exists(marker));
        Assert.True(validation["data"]?["can_run"]?.GetValue<bool>());
        Assert.Equal(inline["data"]?["case_count"]?.GetValue<int>(), validation["data"]?["case_count"]?.GetValue<int>());
        var fileActions = validation["next_actions"]!.AsArray().Select(static item => (string?)item).ToArray();
        Assert.Contains("start_debug", fileActions);
        Assert.Contains("runtime_smoke_run_plan", fileActions);
        Assert.DoesNotContain("run_runtime_smoke", fileActions);
        Assert.Contains(inline["next_actions"]!.AsArray(), action => action?.GetValue<string>() == "run_runtime_smoke");
        Assert.Null(validation["data"]?["run_id"]);
        Assert.Equal("file", validation["data"]?["plan_source"]?["kind"]?.GetValue<string>());
        Assert.Equal(path, validation["data"]?["plan_source"]?["path"]?.GetValue<string>());
        Assert.Equal(json ? "json" : "yaml", validation["data"]?["plan_source"]?["format"]?.GetValue<string>());

        await File.WriteAllTextAsync(marker, """{"run_id":"ready"}""");
        var started = Content(await harness.CallLegacyAsync("runtime_smoke_run_plan", byFile, "plan-file-run"));
        var runId = Assert.IsType<string>(started["data"]?["run_id"]?.GetValue<string>());
        Assert.Equal(path, started["data"]?["validation"]?["plan_source"]?["path"]?.GetValue<string>());
        var waited = Content(await harness.CallLegacyAsync("runtime_smoke_wait_for_result",
            new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 5000 }, "plan-file-result").WaitAsync(TimeSpan.FromSeconds(10)));
        Assert.Equal("PASS", waited["data"]?["status"]?.GetValue<string>());
        Assert.True(waited["data"]?["final"]?.GetValue<bool>());
        var result = Content(await harness.CallLegacyAsync("runtime_smoke_get_result",
            new JsonObject { ["run_id"] = runId }, "plan-file-evidence"));
        Assert.Equal(runId, result["data"]?["run_id"]?.GetValue<string>());
        Assert.Equal("PASS", result["data"]?["status"]?.GetValue<string>());
        var probe = result["data"]?["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0];
        Assert.Equal("PASS", probe?["status"]?.GetValue<string>());
        Assert.Equal("ready", probe?["value"]?.GetValue<string>());
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    [Theory]
    [InlineData("outside.json", "plan_path validation failed")]
    [InlineData("missing.json", "plan_path read failed")]
    [InlineData("bad.json", "plan_path JSON parse failed")]
    [InlineData("invalid-plan.json", "steps[0].args must be an object")]
    [InlineData("invalid-utf8.json", "plan_path UTF-8 decode failed")]
    [InlineData("bad.yml", "plan_path YAML parse failed")]
    [InlineData("list.yml", "plan_path YAML root must be an object")]
    public async Task LegacyRuntimeSmoke_PlanPathRefusesInvalidFileBeforeRun(string name, string error)
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        var scratch = Path.GetDirectoryName(harness.ProgramPath)!;
        var root = Path.Combine(scratch, "project");
        Directory.CreateDirectory(root);
        harness.EnableLegacyCompat();
        harness.SetProjectRoot(root);
        var marker = Path.Combine(scratch, "marker.json");
        await File.WriteAllTextAsync(marker, """{"run_id":"ready"}""");
        await File.WriteAllTextAsync(Path.Combine(scratch, "outside.json"), FileJsonSmokePlan(marker, "ready").ToJsonString());
        await File.WriteAllTextAsync(Path.Combine(root, "bad.json"), "{");
        await File.WriteAllTextAsync(Path.Combine(root, "invalid-plan.json"),
            """{"schema":"netcoredbg.runtime_smoke.v1","steps":[{"op":"ui.invoke","args":1}]}""");
        await File.WriteAllBytesAsync(Path.Combine(root, "invalid-utf8.json"), [0xc0, 0xaf]);
        await File.WriteAllTextAsync(Path.Combine(root, "bad.yml"), "schema: [");
        await File.WriteAllTextAsync(Path.Combine(root, "list.yml"), "- not an object");
        var path = Path.Combine(name == "outside.json" ? scratch : root, name);
        var requested = Path.GetRelativePath(Environment.CurrentDirectory, path);
        foreach (var tool in new[] { "runtime_smoke_validate_plan", "runtime_smoke_run_plan" })
        {
            var response = Content(await harness.CallLegacyAsync(tool,
                new JsonObject { ["plan_path"] = requested }, "bad-plan-" + tool));
            Assert.Equal("INVALID_SETUP", response["data"]?["status"]?.GetValue<string>());
            Assert.False(response["data"]?["can_run"]?.GetValue<bool>());
            Assert.Null(response["data"]?["run_id"]);
            var messages = Assert.IsType<JsonArray>(response["data"]?["validation_errors"]);
            Assert.StartsWith(error, Assert.Single(messages)!.GetValue<string>());
            if (tool == "runtime_smoke_validate_plan")
                Assert.Equal(tool, Assert.Single(response["next_actions"]!.AsArray(),
                action => ((string?)action)?.StartsWith("runtime_smoke_", StringComparison.Ordinal) == true)?.GetValue<string>());
        }
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    [Theory]
    [InlineData("runtime_smoke_validate_plan", "steps", "ui.invoke", "1")]
    [InlineData("run_runtime_smoke", "steps", "ui.invoke", "1")]
    [InlineData("runtime_smoke_validate_plan", "preflight", "debug_hygiene_preflight", "[]")]
    [InlineData("run_runtime_smoke", "preflight", "debug_hygiene_preflight", "[]")]
    public async Task LegacyRuntimeSmoke_InvalidStepArgumentsReturnValidationErrors(string tool, string phase, string operation, string arguments)
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var plan = new JsonObject
        {
            ["schema"] = "netcoredbg.runtime_smoke.v1",
            [phase] = new JsonArray(new JsonObject { [phase == "steps" ? "op" : "name"] = operation, ["args"] = JsonNode.Parse(arguments) }),
        };
        var response = Content(await harness.CallLegacyAsync(tool, new JsonObject { ["plan"] = plan }, "smoke-invalid-args"));
        if (tool == "runtime_smoke_validate_plan")
            Assert.Equal(tool, Assert.Single(response["next_actions"]!.AsArray(),
                action => ((string?)action)?.StartsWith("runtime_smoke_", StringComparison.Ordinal) == true)?.GetValue<string>());
        Assert.Equal("INVALID_SETUP", response["data"]?["status"]?.GetValue<string>());
        Assert.False(response["data"]?["can_run"]?.GetValue<bool>());
        Assert.Contains(response["data"]?["validation_errors"]?.AsArray() ?? [], item => item?.GetValue<string>() == $"{phase}[0].args must be an object");
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    [Theory]
    [InlineData("probe", "[]")]
    [InlineData("probe", "{}")]
    [InlineData("action", "[]")]
    [InlineData("action", "{}")]
    public async Task LegacyRuntimeSmoke_InvalidKindShapesReturnValidationErrors(string target, string json)
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var transition = new JsonObject { ["probes"] = new JsonArray() };
        if (target == "probe") transition["probes"]!.AsArray().Add(new JsonObject { ["kind"] = JsonNode.Parse(json) });
        else transition["action"] = new JsonObject { ["kind"] = JsonNode.Parse(json) };
        var plan = new JsonObject { ["schema"] = "netcoredbg.runtime_smoke.v2", ["cases"] = new JsonArray(new JsonObject { ["id"] = "invalid", ["transitions"] = new JsonArray(transition) }) };
        foreach (var tool in new[] { "runtime_smoke_validate_plan", "run_runtime_smoke", "runtime_smoke_run_plan" })
        {
            var response = Content(await harness.CallLegacyAsync(tool, new JsonObject { ["plan"] = plan.DeepClone() }, "invalid-kind-" + tool));
            Assert.Null(response["error"]);
            Assert.Equal("INVALID_SETUP", response["data"]?["status"]?.GetValue<string>());
            Assert.False(response["data"]?["can_run"]?.GetValue<bool>());
            Assert.NotEmpty(Assert.IsType<JsonArray>(response["data"]?["validation_errors"]));
        }
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_WindowsDrivePathIsNotAPosixPath()
    {
        if (OperatingSystem.IsWindows()) return;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var plan = FileJsonSmokePlan("C:\\not-used\\state.json", "ready");
        foreach (var tool in new[] { "runtime_smoke_validate_plan", "run_runtime_smoke", "runtime_smoke_run_plan" })
        {
            var response = Content(await harness.CallLegacyAsync(tool, new JsonObject { ["plan"] = plan.DeepClone() }, "nonwindows-" + tool));
            Assert.Equal("BLOCKED", response["data"]?["status"]?.GetValue<string>());
            Assert.False(response["data"]?["can_run"]?.GetValue<bool>());
        }
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_CompactEvidenceHonorsAdvertisedLimits()
    {
        if (!OperatingSystem.IsWindows()) return;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var path = Path.Combine(Path.GetDirectoryName(harness.ProgramPath)!, "smoke-state.json");
        await File.WriteAllTextAsync(path, """{"run_id":"ready"}""");
        var plan = FileJsonSmokePlan(path, "ready");
        plan["cases"]![0]!["id"] = new string('x', 40000);
        var response = Content(await harness.CallLegacyAsync("run_runtime_smoke", new JsonObject { ["plan"] = plan }, "smoke-compact"));
        Assert.Equal("PASS", response["data"]?["status"]?.GetValue<string>());
        var compact = Assert.IsType<JsonObject>(response["data"]?["compact"]);
        Assert.True(System.Text.Encoding.UTF8.GetByteCount(compact.ToJsonString()) <= 32768);
        var evidence = Assert.IsType<JsonObject>(compact["evidence_refs"]?[0]);
        Assert.Null(evidence["case_id"]);
        Assert.Equal(40000, evidence["case_id_length"]?.GetValue<int>());
        Assert.Contains(evidence["omitted_fields"]?.AsArray() ?? [], item => item?.GetValue<string>() == "case_id");
    }

    [Theory]
    [InlineData("$.items[*]['id']", "[2,1]", "PASS", "[2,1]")]
    [InlineData("$.missing", "null", "PASS", "null")]
    [InlineData("$.items[0].id", "3", "FAIL", "2")]
    [InlineData("$.items[?(@.id)]", "null", "FAIL", "null")]
    [InlineData("$.items[1].id", "1.0", "PASS", "1")]
    [InlineData("$.items[1].id", "true", "PASS", "1")]
    [InlineData("$.large", "9007199254740992.0", "FAIL", "9007199254740993")]
    [InlineData("$.dup", "2", "PASS", "2")]
    public async Task FileJsonSelectsTheReleasedDialectThroughTheClient(string expression, string expected, string outcome, string selected)
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        using var sample = new LocalJsonFixture();
        var path = sample.Name;
        await File.WriteAllTextAsync(path, """{"items":[{"id":2},{"id":1}],"large":9007199254740993,"dup":1,"dup":2}""");
        var plan = FileJsonSmokePlan(path, "");
        var args = plan["cases"]![0]!["transitions"]![0]!["probes"]![0]!;
        args["jsonpath"] = expression;
        args["expected"] = JsonNode.Parse(expected);
        var reply = Content(await harness.CallLegacyAsync("run_runtime_smoke", new JsonObject { ["plan"] = plan }, "file-json-expression"));
        var probe = reply["data"]?["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0];
        Assert.Equal(outcome, probe?["status"]?.GetValue<string>());
        Assert.Equal(selected, probe?["value"]?.ToJsonString() ?? "null");
        if (expression.Contains('?')) Assert.Equal("jsonpath evaluation failed", probe?["reason"]?.GetValue<string>());
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    [Theory]
    [InlineData("$[-9223372036854775808]", "list index out of range")]
    [InlineData("$[::0]", "slice step cannot be zero")]
    public async Task FileJsonSelectsTheReleasedDialectThroughTheClient_ReportsEvaluationErrors(string selector, string expected)
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        using var sample = new LocalJsonFixture();
        var path = sample.Name;
        await File.WriteAllTextAsync(path, "[1]");
        var plan = FileJsonSmokePlan(path, "");
        plan["cases"]![0]!["transitions"]![0]!["probes"]![0]!["jsonpath"] = selector;
        var reply = await harness.CallLegacyAsync("run_runtime_smoke", new JsonObject { ["plan"] = plan }, "file-json-error");
        Assert.False(reply.IsError);
        Assert.Null(reply.StructuredContent);
        var data = JsonNode.Parse(Assert.IsType<TextContentBlock>(Assert.Single(reply.Content)).Text)!;
        Assert.Equal(expected, (string?)data["error"]);
        Assert.Equal("idle", (string?)data["state"]);
        Assert.Equal(new[] { "start_debug", "attach_debug", "get_progress" }, data["next_actions"]!.Deserialize<string[]>());
        Assert.Equal($"Error: {expected}. Try one of the suggested next_actions.", (string?)data["message"]);
        Assert.Null(data["data"]);
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    [Fact]
    public async Task FileJsonReadsAnEscapedSurrogateKeyButDoesNotPublishAReplacementCharacter()
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        using var sample = new LocalJsonFixture();
        var path = sample.Name;
        await File.WriteAllTextAsync(path, """{"\ud800":7,"text":"\udfff"}""");
        async Task<JsonNode?> Probe(string selector)
        {
            var plan = FileJsonSmokePlan(path, "");
            var probe = plan["cases"]![0]!["transitions"]![0]!["probes"]![0]!.AsObject();
            probe.Remove("expected");
            probe["jsonpath"] = selector;
            var reply = Content(await harness.CallLegacyAsync("run_runtime_smoke", new JsonObject { ["plan"] = plan }, "surrogate-json"));
            return reply["data"]?["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0];
        }
        var unrepresentable = await Probe("$.text");
        Assert.Equal("FAIL", unrepresentable?["status"]?.GetValue<string>());
        Assert.Contains("unpaired Unicode surrogate", unrepresentable?["reason"]?.GetValue<string>());
        Assert.Null(unrepresentable?["value"]);
        await File.WriteAllTextAsync(path, """{"\ud800":7}""");
        var selected = await Probe("$.*");
        Assert.Equal("PASS", selected?["status"]?.GetValue<string>());
        Assert.Equal(7, selected?["value"]?.GetValue<int>());
    }

    [Fact]
    public async Task LinuxFileJsonReadsARegularFileAndItsLocalSymlinkInOneBudgetedPlan()
    {
        if (!OperatingSystem.IsLinux()) return;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        using var sample = new LocalJsonFixture();
        var original = sample.Name;
        var link = original + ".link";
        await File.WriteAllTextAsync(original, """{"run_id":"ready"}""");
        File.CreateSymbolicLink(link, Path.GetFileName(original));
        try
        {
            var plan = FileJsonSmokePlan(original, "ready");
            plan["budgets"] = new JsonObject { ["max_actions"] = 1, ["max_elapsed_seconds"] = 5 };
            var probes = plan["cases"]![0]!["transitions"]![0]!["probes"]!.AsArray();
            var second = probes[0]!.DeepClone();
            second["path"] = link;
            second["name"] = "alias";
            probes.Add(second);
            var reply = Content(await harness.CallLegacyAsync("run_runtime_smoke", new JsonObject { ["plan"] = plan }, "two-local-json-observations"));
            var result = reply["data"]!;
            Assert.Equal("PASS", (string?)result["status"]);
            var observations = result["cases"]![0]!["transitions"]![0]!["probes"]!["after"]!.AsArray();
            Assert.Equal(2, observations.Count);
            Assert.All(observations, observation =>
            {
                Assert.Equal("ready", (string?)observation!["value"]);
                Assert.Equal(original, (string?)observation["resolved_path"]);
            });
            Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
        }
        finally { File.Delete(link); }
    }

    private sealed class LocalJsonFixture : IDisposable
    {
        internal string Name { get; } = Path.Combine(OperatingSystem.IsLinux() ? "/dev/shm" : Path.GetTempPath(),
            $"native-json-{Guid.NewGuid():N}.json");
        internal LocalJsonFixture() => File.Open(Name, FileMode.CreateNew, FileAccess.Write, FileShare.None).Dispose();
        public void Dispose() => File.Delete(Name);
    }

    [DllImport("libc", EntryPoint = "mkfifo", SetLastError = true)]
    private static extern int CreateFixtureFifo([MarshalAs(UnmanagedType.LPUTF8Str)] string path, uint mode);

    [Fact]
    public async Task LinuxFileJsonRefusesNamedPipeWithoutAWriter()
    {
        if (!OperatingSystem.IsLinux()) return;
        await using var driver = await ModernMcpProcessDriver.StartAsync(new ModernMcpStartOptions(
            HostArguments: ["--legacy-compat"], ClientProtocolVersion: "2025-11-25"));
        var pipe = Path.Combine(Path.GetDirectoryName(driver.InertProgramPath)!, "unopened.json");
        Assert.Equal(0, CreateFixtureFifo(pipe, 0x180));
        try
        {
            // The client deadline runs outside the process doing the file observation.
            using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(5));
            var reply = await driver.CallToolAsync("run_runtime_smoke", new JsonObject { ["plan"] = FileJsonSmokePlan(pipe, "ready") },
                cancellationToken: deadline.Token);
            Assert.False(reply.IsError);
            Assert.Null(reply.StructuredContent);
            var body = JsonNode.Parse(Assert.IsType<TextContentBlock>(Assert.Single(reply.Content)).Text);
            var probe = body?["data"]?["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0];
            Assert.Equal("FAIL", probe?["status"]?.GetValue<string>());
            Assert.Equal("path is not a file", probe?["reason"]?.GetValue<string>());
            Assert.Equal("file", probe?["missing_side"]?.GetValue<string>());
        }
        finally { File.Delete(pipe); }
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_FileJsonPhasesRetainBothValuesAndChanges()
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        using var before = new LocalJsonFixture();
        using var after = new LocalJsonFixture();
        await File.WriteAllTextAsync(before.Name, """{"run_id":"before"}""");
        await File.WriteAllTextAsync(after.Name, """{"run_id":"after"}""");
        var plan = FileJsonSmokePlan(before.Name, "after");
        var probes = plan["cases"]![0]!["transitions"]![0]!["probes"]!.AsArray();
        probes[0]!["phase"] = "before";
        var afterProbe = probes[0]!.DeepClone();
        afterProbe["phase"] = "after";
        afterProbe["path"] = after.Name;
        afterProbe["expected"] = "after";
        probes.Add(afterProbe);

        var response = Content(await harness.CallLegacyAsync("run_runtime_smoke", new JsonObject { ["plan"] = plan }, "two-file-phases"));
        var result = Assert.IsType<JsonObject>(response["data"]);
        Assert.Equal("PASS", (string?)result["status"]);
        var row = result["cases"]![0]!;
        var transition = row["transitions"]![0]!;
        var observedBefore = transition["probes"]!["before"]![0]!;
        Assert.Equal(before.Name, (string?)observedBefore["resolved_path"]);
        Assert.Equal(("PASS", "before", "after"),
            ((string?)observedBefore["status"], (string?)observedBefore["value"], (string?)observedBefore["expected"]));
        Assert.Equal(after.Name, (string?)transition["probes"]!["after"]![0]!["resolved_path"]);
        Assert.Equal("before", (string?)row["before"]!["file.json.run_id"]);
        Assert.Equal("after", (string?)row["after"]!["file.json.run_id"]);
        Assert.Equal("before", (string?)row["diff"]!["file.json.run_id"]!["from"]);
        Assert.Equal("after", (string?)row["diff"]!["file.json.run_id"]!["to"]);
    }

    private static JsonObject FileJsonSmokePlan(string path, string expected) => new()
    {
        ["schema"] = "netcoredbg.runtime_smoke.v2",
        ["cases"] = new JsonArray(new JsonObject
        {
            ["id"] = "state-only",
            ["transitions"] = new JsonArray(new JsonObject
            {
                ["settle"] = new JsonObject { ["idle_ms"] = 0 },
                ["probes"] = new JsonArray(new JsonObject
                {
                    ["kind"] = "file.json",
                    ["phase"] = "after",
                    ["name"] = "run_id",
                    ["path"] = path,
                    ["jsonpath"] = "$.run_id",
                    ["expected"] = expected,
                }),
            }),
        }),
    };

    [Theory]
    [InlineData("runtime_smoke_run_plan")]
    [InlineData("runtime_smoke_run_probe")]
    public async Task LegacyRuntimeSmoke_V1AgentModeAdmitsDataOnlyRunAndReturnsEvidenceRequest(string tool)
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var root = Path.GetDirectoryName(harness.ProgramPath)!;
        harness.SetProjectRoot(root);
        var runIds = new HashSet<string>(StringComparer.Ordinal);
        foreach (bool? agentMode in new bool?[] { null, false, true })
        {
            const string jsonPath = "$.sentinel";
            var fileName = $"agent-mode-{agentMode?.ToString() ?? "omitted"}.json";
            var path = Path.Combine(root, fileName);
            var sentinel = Guid.NewGuid().ToString("N");
            await File.WriteAllTextAsync(path, JsonSerializer.Serialize(new { sentinel }));
            var probe = new JsonObject
            {
                ["kind"] = "file.json", ["name"] = "sentinel", ["path"] = path, ["jsonpath"] = jsonPath,
            };
            JsonObject arguments;
            if (tool == "runtime_smoke_run_probe")
                arguments = new JsonObject { ["probe"] = probe };
            else
            {
                var plan = FileJsonSmokePlan(path, "unused");
                var transition = plan["cases"]![0]!["transitions"]![0]!;
                transition["action"] = new JsonObject { ["kind"] = "ui.noop" };
                probe["phase"] = "after";
                transition["probes"] = new JsonArray(probe);
                arguments = new JsonObject { ["plan"] = plan };
            }
            if (agentMode.HasValue) arguments["agent_mode"] = agentMode.Value;

            const string owner = "smoke-admission-owner";
            var started = Content(await harness.CallLegacyWithMetaAsync(tool, arguments, fileName + "-start", owner));
            var data = Assert.IsType<JsonObject>(started["data"]);
            Assert.True((string?)data["status"] == "RUNNING", started.ToJsonString());
            Assert.False((bool?)data["final"]);
            var runId = Assert.IsType<string>((string?)data["run_id"]);
            Assert.False(string.IsNullOrWhiteSpace(runId));
            Assert.True(runIds.Add(runId), $"The durable run ID was reused: {runId}");
            Assert.True((bool?)data["validation"]?["can_run"]);
            Assert.Equal(new[] { "runtime_smoke_evidence_bundle", "runtime_smoke_wait_for_result", "runtime_smoke_tail_events",
                                  "runtime_smoke_get_result", "runtime_smoke_stop" },
                Assert.IsType<JsonArray>(started["next_actions"]).Select(action => (string?)action)
                    .Where(action => action?.StartsWith("runtime_smoke_", StringComparison.Ordinal) == true));
            if (tool == "runtime_smoke_run_probe")
            {
                Assert.True((bool?)data["run_created"]);
                Assert.Equal("file.json", (string?)data["probe"]?["kind"]);
                Assert.Equal("sentinel", (string?)data["probe"]?["name"]);
                Assert.Equal("run-probe-sentinel", (string?)data["generated_plan"]?["plan_name"]);
                Assert.Equal("file.json", (string?)data["generated_plan"]?["probe_kind"]);
                Assert.Equal("after", (string?)data["generated_plan"]?["probe_phase"]);
            }
            else
            {
                Assert.False(data.ContainsKey("run_created"));
                Assert.False(data["validation"]!.AsObject().ContainsKey("plan_source"));
            }

            if (agentMode == true)
            {
                var request = Assert.IsType<JsonObject>(data["agent_mode"]?["next_request"]);
                Assert.Equal("runtime_smoke_evidence_bundle", (string?)request["tool"]);
                Assert.True(JsonNode.DeepEquals(request["arguments"], new JsonObject
                {
                    ["run_id"] = runId, ["agent_mode"] = true, ["event_limit"] = 20,
                }), request.ToJsonString());

                var evidence = Content(await harness.CallLegacyWithMetaAsync(request["tool"]!.GetValue<string>(),
                    request["arguments"]!.AsObject(), fileName + "-evidence", owner));
                Assert.Null(evidence["error"]);
                var bundle = Assert.IsType<JsonObject>(evidence["data"]);
                Assert.Equal(runId, (string?)bundle["run_id"]);
                Assert.Equal(20, (int?)bundle["event_cursor"]?["limit"]);
                var events = Assert.IsType<JsonArray>(bundle["events"]);
                Assert.InRange(events.Count, 1, 20);
                Assert.Equal("started", (string?)events[0]?["kind"]);
                Assert.All(events, item => Assert.Equal(runId, (string?)item?["run_id"]));
                var final = bundle["final"]!.GetValue<bool>();
                Assert.Equal(final ? "PASS" : "RUNNING", (string?)bundle["status"]);
                if (final) Assert.Equal(1, (int?)bundle["result"]?["action_count"]);
                else Assert.Null(bundle["result"]);

                var guide = Assert.IsType<JsonObject>(bundle["agent_mode"]);
                Assert.Equal("compact", (string?)guide["profile"]);
                var deltaRequest = Assert.IsType<JsonObject>(guide["next_request"]);
                Assert.Equal("runtime_smoke_get_event_delta", (string?)deltaRequest["tool"]);
                var deltaArgs = Assert.IsType<JsonObject>(deltaRequest["arguments"]);
                var cursor = Assert.IsType<JsonObject>(deltaArgs["cursor"]);
                Assert.True(JsonNode.DeepEquals(guide["cursor"], cursor));
                Assert.Equal(runId, (string?)cursor["run_id"]);
                Assert.Equal((int?)events[^1]?["cursor"], (int?)cursor["after_cursor"]);
                Assert.True((bool?)deltaArgs["agent_mode"]);
                Assert.Equal(20, (int?)deltaArgs["event_limit"]);

                var foreign = Content(await harness.CallLegacyWithMetaAsync(deltaRequest["tool"]!.GetValue<string>(),
                    deltaArgs, fileName + "-foreign-delta", "smoke-foreign-owner"));
                Assert.Equal("FAIL", (string?)foreign["data"]?["status"]);
                Assert.Equal("runtime smoke run not found", (string?)foreign["data"]?["reason"]);
                Assert.Empty(Assert.IsType<JsonArray>(foreign["data"]?["events"]));

                var waited = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_wait_for_result",
                    new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 5000 }, fileName + "-wait", owner).WaitAsync(TimeSpan.FromSeconds(10)));
                Assert.True((bool?)waited["data"]?["final"]);
                var observedDelta = Content(await harness.CallLegacyWithMetaAsync(deltaRequest["tool"]!.GetValue<string>(),
                    deltaArgs, fileName + "-delta", owner));
                Assert.Null(observedDelta["error"]);
                var delta = Assert.IsType<JsonObject>(observedDelta["data"]);
                Assert.Equal("PASS", (string?)delta["status"]);
                Assert.Equal(runId, (string?)delta["run_id"]);
                Assert.True((bool?)delta["final"]);
                Assert.Equal(20, (int?)delta["event_cursor"]?["limit"]);
                Assert.Equal((int?)cursor["after_cursor"], (int?)delta["event_cursor"]?["after_cursor"]);
                var newEvents = Assert.IsType<JsonArray>(delta["events"]);
                Assert.All(newEvents, item => Assert.Equal(runId, (string?)item?["run_id"]));
                Assert.Single(events.Concat(newEvents), item => (string?)item?["kind"] == "completed");
                Assert.Equal("compact", (string?)delta["agent_mode"]?["profile"]);

                var page = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_evidence_bundle",
                    new JsonObject { ["run_id"] = runId, ["agent_mode"] = true, ["event_limit"] = 1 }, fileName + "-page", owner));
                var pageData = Assert.IsType<JsonObject>(page["data"]);
                var firstEvent = Assert.Single(Assert.IsType<JsonArray>(pageData["events"]));
                var pageRequest = Assert.IsType<JsonObject>(pageData["agent_mode"]?["next_request"]);
                Assert.Equal((int?)firstEvent?["cursor"], (int?)pageRequest["arguments"]?["cursor"]?["after_cursor"]);
                Assert.True((int?)pageData["event_cursor"]?["next_cursor"] > (int?)firstEvent?["cursor"]);
                var nextPage = Content(await harness.CallLegacyWithMetaAsync(pageRequest["tool"]!.GetValue<string>(),
                    pageRequest["arguments"]!.AsObject(), fileName + "-next-page", owner));
                var remaining = Assert.Single(Assert.IsType<JsonArray>(nextPage["data"]?["events"]));
                Assert.Equal("completed", (string?)remaining?["kind"]);
                Assert.Equal(runId, (string?)remaining?["run_id"]);
            }
            else
            {
                Assert.False(data.ContainsKey("agent_mode"));
                await harness.CallLegacyWithMetaAsync("runtime_smoke_wait_for_result",
                    new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 5000 }, fileName + "-wait", owner).WaitAsync(TimeSpan.FromSeconds(10));
            }
            var retained = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_get_result",
                new JsonObject { ["run_id"] = runId }, fileName + "-result", owner));
            var result = Assert.IsType<JsonObject>(retained["data"]);
            Assert.True((bool?)result["final"], retained.ToJsonString());
            Assert.Equal("PASS", (string?)result["status"]);
            Assert.Equal(runId, (string?)result["run_id"]);
            var observed = result["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0];
            Assert.Equal(sentinel, (string?)observed?["value"]);
            Assert.Equal($"file:{fileName}:{jsonPath}", (string?)observed?["evidence_ref"]);
            Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
        }
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task LegacyRuntimeSmoke_V1AgentModeValidatesProbeWithoutRunningIt(bool valid)
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var root = Path.GetDirectoryName(harness.ProgramPath)!;
        harness.SetProjectRoot(root);
        var path = Path.Combine(root, "not-written.json");
        var probe = FileJsonSmokeProbe(path);
        if (!valid) probe["kind"] = "unknown-probe";

        var validated = Content(await harness.CallLegacyAsync("runtime_smoke_validate_probe",
            new JsonObject { ["probe"] = probe, ["agent_mode"] = true }, "agent-mode-probe-validate"));
        var data = Assert.IsType<JsonObject>(validated["data"]);
        Assert.Equal(valid, (bool?)data["can_run"]);
        Assert.False((bool?)data["run_created"]);
        Assert.Null(data["run_id"]);
        var request = Assert.IsType<JsonObject>(data["agent_mode"]?["next_request"]);
        Assert.Equal(valid ? "runtime_smoke_run_probe" : "runtime_smoke_validate_probe", (string?)request["tool"]);
        Assert.True(JsonNode.DeepEquals(request["arguments"], new JsonObject
        {
            ["probe"] = probe.DeepClone(), ["agent_mode"] = true,
        }), request.ToJsonString());
        Assert.False(File.Exists(path));
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    [Fact]
    public async Task LegacyRuntimeSmokeProbe_ValidatesFileObservationWithoutCreatingRun()
    {
        if (!OperatingSystem.IsWindows()) return;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var path = Path.Combine(Path.GetDirectoryName(harness.ProgramPath)!, "durable-state.json");
        await File.WriteAllTextAsync(path, """{"run_id":"ready"}""");
        var response = Content(await harness.CallLegacyAsync("runtime_smoke_validate_probe",
            new JsonObject { ["probe"] = FileJsonSmokeProbe(path), ["phase"] = "after" }, "durable-probe-validate"));
        Assert.Null(response["error"]);
        Assert.True(response["data"]?["can_run"]?.GetValue<bool>());
        Assert.False(response["data"]?["run_created"]?.GetValue<bool>());
        Assert.Equal("ui.noop", response["data"]?["generated_plan"]?["action_kind"]?.GetValue<string>());
        Assert.Null(response["data"]?["run_id"]);
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    [Theory]
    [InlineData("runtime_smoke_validate_probe")]
    [InlineData("runtime_smoke_run_probe")]
    public async Task LegacyRuntimeSmokeProbe_RejectsUnsupportedProbeWithoutRun(string tool)
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var arguments = new JsonObject
        {
            ["probe"] = new JsonObject { ["kind"] = "ui.text", ["name"] = "unsupported", ["selector"] = new JsonObject { ["automation_id"] = Guid.NewGuid().ToString("N") } },
            ["phase"] = "after",
        };
        if (tool == "runtime_smoke_run_probe")
        {
            var validation = Content(await harness.CallLegacyAsync("runtime_smoke_validate_probe",
                arguments.DeepClone().AsObject(), "durable-unsupported-probe-validation"));
            Assert.Contains(validation["data"]?["status"]?.GetValue<string>(), new[] { "BLOCKED", "INVALID_SETUP" });
            Assert.False(validation["data"]?["can_run"]?.GetValue<bool>());
        }
        var response = Content(await harness.CallLegacyAsync(tool, arguments, "durable-unsupported-probe"));
        Assert.Contains(response["data"]?["status"]?.GetValue<string>(), new[] { "BLOCKED", "INVALID_SETUP" });
        Assert.False(response["data"]?["can_run"]?.GetValue<bool>());
        Assert.False(response["data"]?["run_created"]?.GetValue<bool>());
        Assert.Null(response["data"]?["run_id"]);
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    [Theory]
    [InlineData(0)]
    [InlineData(1)]
    public async Task LegacyRuntimeSmoke_StoppedV2ResultRetainsPlanMetadata(int generatedCases)
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(), noDebugger: true);
        harness.EnableLegacyCompat();
        var plan = JsonNode.Parse("""
            {
              "schema": "netcoredbg.runtime_smoke.v2",
              "cases": [{"id":"pending", "transitions":[{"id":"hold", "settle":{"idle_ms":60000}}]}]
            }
            """)!.AsObject();
        if (generatedCases != 0)
        {
            plan["generate"] = JsonNode.Parse("""
                {"template":"state-only-file-json", "matrix":[{"id":"later", "path":"state.json", "jsonpath":"$.ok"}]}
                """);
            plan["metrics_thresholds"] = JsonNode.Parse("""{"action_latency_ms":{"max":100}}""");
        }
        var started = Content(await harness.CallLegacyAsync("runtime_smoke_start", new JsonObject { ["plan"] = plan }, "v2-start"));
        var id = Assert.IsType<string>((string?)started["data"]?["run_id"]);
        JsonObject ById() => new() { ["run_id"] = id };
        var stop = Content(await harness.CallLegacyAsync("runtime_smoke_stop", ById(), "v2-stop").WaitAsync(ObservationTimeout));
        var stopped = Assert.IsType<JsonObject>(stop["data"]);
        Assert.Equal("IMPASSE", (string?)stopped["status"]);
        Assert.Equal("runtime smoke run stopped", (string?)stopped["reason"]);
        Assert.Equal("STOPPED", (string?)stopped["lifecycle_status"]);
        Assert.True((bool?)stopped["stopped"]);
        Assert.True((bool?)stopped["final"]);
        Assert.Equal(0, (int?)stopped["action_count"]);
        Assert.Empty(Assert.IsType<JsonArray>(stopped["cases"]));
        Assert.Equal(generatedCases, (int?)stopped["generated_case_count"]);
        Assert.True(stopped.ContainsKey("baseline"));
        Assert.Null(stopped["baseline"]);
        Assert.True(stopped.ContainsKey("metrics_thresholds"));
        Assert.Null(stopped["metrics_thresholds"]);
        Assert.Equal(["netcoredbg.runtime_smoke.v1", "netcoredbg.runtime_smoke.v2"], Values("accepted_schema_values"));
        Assert.Equal(["schema", "name", "description", "preflight", "launch", "freshness", "steps", "actions", "assertions",
            "evidence", "cleanup", "teardown", "budgets", "stop_on_first_failed_assertion", "baseline", "generate", "cases",
            "diagnostics", "metrics_thresholds", "input_policy", "run_confidence"], Values("accepted_top_level_keys_v2"));
        Assert.Equal(["noop", "ui.click", "ui.click_verified", "ui.double_click_verified", "ui.drag", "ui.grid.assert_range",
            "ui.grid.click_row", "ui.grid.double_click_row", "ui.grid.ensure_visible", "ui.grid.get_state", "ui.grid.right_click_row",
            "ui.grid.select", "ui.grid.select_row", "ui.hover", "ui.input.ensure_target", "ui.invoke", "ui.key_sequence",
            "ui.noop", "ui.right_click_verified", "ui.text.type_replace_selection", "wait"], Values("accepted_action_kinds"));
        Assert.Equal(["app_diagnostics", "debug.evaluate", "debug.tracepoint", "file.json", "oracle_pack", "output.field",
            "output.since", "process.metric", "ui.grid", "ui.grid.viewport", "ui.property", "ui.text"], Values("accepted_probe_kinds"));
        var compact = Assert.IsType<JsonObject>(stopped["compact"]);
        Assert.Equal("IMPASSE", (string?)compact["status"]);
        Assert.Equal(0, (int?)compact["case_count"]);
        Assert.Equal(generatedCases, (int?)compact["generated_case_count"]);
        Assert.Equal("PASS", (string?)stopped["cleanup"]?["status"]);
        Assert.True(JsonNode.DeepEquals(stopped["cleanup"], compact["cleanup"]));
        var retained = Content(await harness.CallLegacyAsync("runtime_smoke_get_result", ById(), "v2-retained"));
        Assert.True(JsonNode.DeepEquals(stopped, retained["data"]), retained.ToJsonString());

        string[] Values(string key) => Assert.IsType<JsonArray>(stopped[key]).Select(item => item!.GetValue<string>()).ToArray();
    }

    [Theory]
    [InlineData("runtime_smoke_run_probe")]
    [InlineData("runtime_smoke_run_plan")]
    public async Task LegacyRuntimeSmoke_DurableFileRunReturnsFinalEvidenceAndStopIsIdempotent(string tool)
    {
        if (!OperatingSystem.IsWindows()) return;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var path = Path.Combine(Path.GetDirectoryName(harness.ProgramPath)!, "durable-state.json");
        await File.WriteAllTextAsync(path, """{"run_id":"ready"}""");
        var arguments = tool == "runtime_smoke_run_probe"
            ? new JsonObject { ["probe"] = FileJsonSmokeProbe(path), ["phase"] = "after" }
            : new JsonObject { ["plan"] = FileJsonSmokePlan(path, "ready") };
        var started = Content(await harness.CallLegacyAsync(tool, arguments, "durable-start"));
        Assert.Null(started["error"]);
        Assert.Equal("RUNNING", started["data"]?["status"]?.GetValue<string>());
        if (tool == "runtime_smoke_run_probe") Assert.True(started["data"]?["run_created"]?.GetValue<bool>());
        var runId = Assert.IsType<string>(started["data"]?["run_id"]?.GetValue<string>());
        Assert.NotEmpty(runId);

        var waited = Content(await harness.CallLegacyAsync("runtime_smoke_wait_for_result",
            new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 5000 }, "durable-wait").WaitAsync(TimeSpan.FromSeconds(10)));
        Assert.Null(waited["error"]);
        Assert.True(waited["data"]?["final"]?.GetValue<bool>());
        Assert.Equal("PASS", waited["data"]?["status"]?.GetValue<string>());
        var result = Content(await harness.CallLegacyAsync("runtime_smoke_get_result",
            new JsonObject { ["run_id"] = runId }, "durable-result"));
        Assert.Null(result["error"]);
        Assert.True(result["data"]?["final"]?.GetValue<bool>());
        Assert.Equal("PASS", result["data"]?["status"]?.GetValue<string>());
        var probe = result["data"]?["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0];
        Assert.Equal("PASS", probe?["status"]?.GetValue<string>());
        Assert.Equal("ready", probe?["value"]?.GetValue<string>());
        Assert.Equal("ready", probe?["expected"]?.GetValue<string>());
        var first = Content(await harness.CallLegacyAsync("runtime_smoke_stop", new JsonObject { ["run_id"] = runId }, "durable-stop"));
        var second = Content(await harness.CallLegacyAsync("runtime_smoke_stop", new JsonObject { ["run_id"] = runId }, "durable-stop-again"));
        Assert.Null(first["error"]);
        Assert.Null(second["error"]);
        Assert.Equal("PASS", first["data"]?["status"]?.GetValue<string>());
        Assert.Equal(first["data"]?["status"]?.GetValue<string>(), second["data"]?["status"]?.GetValue<string>());
        Assert.Equal(runId, second["data"]?["run_id"]?.GetValue<string>());
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    [Theory]
    [InlineData("direct")]
    [InlineData("durable")]
    [InlineData("stop")]
    [InlineData("budget")]
    [InlineData("registry")]
    [InlineData("registry-direct")]
    [InlineData("public-stop")]
    [InlineData("restart")]
    public async Task LegacyRuntimeSmoke_RootCleanupStopsOwnerBeforeAssertingEmptyRegistry(string mode)
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(LifecycleMode: "all-stop"));
        harness.EnableLegacyCompat();
        const string owner = "root-cleanup-owner";
        async Task<JsonObject> Call(string tool, JsonObject arguments, string step, string caller = owner) =>
            Content(await harness.CallLegacyWithMetaAsync(tool, arguments, "root-cleanup-" + step, caller).WaitAsync(TimeSpan.FromSeconds(15)));

        var path = Path.Combine(Path.GetDirectoryName(harness.ProgramPath)!, "root-cleanup-state.json");
        await File.WriteAllTextAsync(path, """{"run_id":"ready"}""");
        var plan = FileJsonSmokePlan(path, "ready");
        var transition = plan["cases"]![0]!["transitions"]![0]!.AsObject();
        bool interrupted = mode is "stop" or "public-stop" or "restart";
        transition["action"] = interrupted
            ? new JsonObject { ["kind"] = "wait", ["idle_ms"] = 60_000 }
            : new JsonObject { ["kind"] = "noop" };
        if (mode == "budget")
        {
            plan["budgets"] = new JsonObject { ["max_actions"] = 1 };
            transition.Remove("probes");
            var later = (JsonObject)transition.DeepClone();
            later["id"] = "later";
            plan["cases"]![0]!["transitions"]!.AsArray().Add(later);
        }
        bool assertionOnly = mode is "registry" or "registry-direct";
        var steps = new JsonArray(new JsonObject { ["kind"] = "process.registry.assert_empty" });
        if (!assertionOnly) steps.Add(new JsonObject { ["kind"] = "debug.stop" });
        plan["cleanup"] = new JsonObject { ["steps"] = steps };
        JsonObject PlanArguments() => new() { ["plan"] = plan.DeepClone() };

        var launch = await Call("start_debug", new JsonObject
        {
            ["program"] = harness.ProgramPath,
            ["pre_build"] = false,
            ["stop_at_entry"] = true,
        }, "launch");
        Assert.True(launch["data"]?["success"]?.GetValue<bool>(), launch.ToJsonString());
        using (var observation = new CancellationTokenSource(TimeSpan.FromSeconds(10)))
            await harness.Fixture.WaitForEventAsync("stopped", observation.Token);
        var inventory = await Call("cleanup_processes", new JsonObject(), "before");
        Assert.True((int?)inventory["data"]?["alive"] > 0, inventory.ToJsonString());

        var originalSession = harness.LegacySessionId;
        const string checkpointName = "pre-recovery";
        if (assertionOnly)
        {
            var checkpoint = await Call("output_checkpoint", new JsonObject { ["name"] = checkpointName }, "checkpoint");
            Assert.Equal("PASS", (string?)checkpoint["data"]?["status"]);
        }
        bool direct = mode is "direct" or "registry-direct";
        var tool = direct ? "run_runtime_smoke" : "runtime_smoke_run_plan";
        var denied = await Call(tool, PlanArguments(), "foreign", "root-cleanup-other");
        Assert.True(denied["error"] is not null || (string?)denied["data"]?["status"] == "BLOCKED", denied.ToJsonString());
        Assert.Null(denied["data"]?["run_id"]);
        Assert.DoesNotContain(await harness.Fixture.ReadTranscriptAsync(), item => item.Kind == "request" && item.Command == "disconnect");

        var result = await Call(tool, PlanArguments(), "start");
        if (!direct)
        {
            Assert.True((string?)result["data"]?["status"] == "RUNNING", result.ToJsonString());
            var runId = Assert.IsType<string>((string?)result["data"]?["run_id"]);
            JsonObject RunArguments() => new() { ["run_id"] = runId };
            if (interrupted)
            {
                var pending = await Call("runtime_smoke_get_result", RunArguments(), "pending");
                Assert.Equal("RUNNING", (string?)pending["data"]?["status"]);
                Assert.False((bool?)pending["data"]?["final"]);
                JsonObject? stopped = null;
                if (mode == "stop")
                {
                    stopped = await Call("runtime_smoke_stop", RunArguments(), "stop");
                    Assert.True((bool?)stopped["data"]?["final"], stopped.ToJsonString());
                    Assert.Equal("STOPPED", (string?)stopped["data"]?["lifecycle_status"]);
                    Assert.Equal("IMPASSE", (string?)stopped["data"]?["status"]);
                }
                else
                {
                    var lifecycle = mode == "restart"
                        ? await Call("restart_debug", new JsonObject { ["rebuild"] = false }, "restart")
                        : await Call("stop_debug", new JsonObject(), "public-stop");
                    Assert.True((bool?)lifecycle["data"]?["success"], lifecycle.ToJsonString());
                }
                result = await Call("runtime_smoke_get_result", RunArguments(), "result");
                Assert.Equal("STOPPED", (string?)result["data"]?["lifecycle_status"]);
                if (stopped is not null) Assert.True(JsonNode.DeepEquals(stopped["data"]?["cleanup"], result["data"]?["cleanup"]));
            }
            else
            {
                var wait = RunArguments();
                wait["timeout_ms"] = 10_000;
                var waited = await Call("runtime_smoke_wait_for_result", wait, "wait");
                Assert.True((bool?)waited["data"]?["final"], waited.ToJsonString());
                result = await Call("runtime_smoke_get_result", RunArguments(), "result");
            }
            Assert.True((bool?)result["data"]?["final"]);
        }

        Assert.Null(result["error"]);
        var data = Assert.IsType<JsonObject>(result["data"]);
        var cleanup = Assert.IsType<JsonObject>(data["cleanup"]);
        if (assertionOnly)
        {
            Assert.Equal("FAIL", (string?)data["status"]);
            Assert.Equal("teardown failed", (string?)data["reason"]);
            Assert.Equal("FAIL", (string?)cleanup["status"]);
            Assert.Equal("process registry not empty", (string?)cleanup["failures"]?[0]?["reason"]);
            Assert.True((int?)cleanup["process_registry_after"] > 0, cleanup.ToJsonString());
            JsonObject NextPlan() => new() { ["plan"] = FileJsonSmokePlan(path, "ready") };
            if (!direct)
            {
                var blocked = await Call("runtime_smoke_run_plan", NextPlan(), "before-reset");
                Assert.Equal("BLOCKED", (string?)blocked["data"]?["status"]);
                var foreign = await Call("runtime_smoke_cleanup_contract", new JsonObject(), "foreign-reset", "root-cleanup-other");
                Assert.NotNull(foreign["error"]);
                var reset = await Call("runtime_smoke_cleanup_contract", new JsonObject(), "reset");
                Assert.Equal("PASS", (string?)reset["data"]?["status"]);
                Assert.True((bool?)reset["data"]?["cleanup_contract"]?["required_before"]);
                Assert.Equal("runtime_smoke_reset", (string?)reset["data"]?["cleanup_contract"]?["attempted"]?[0]);
                var again = await Call("runtime_smoke_cleanup_contract", new JsonObject(), "reset-again");
                Assert.Equal("PASS", (string?)again["data"]?["status"]);
                Assert.False((bool?)again["data"]?["cleanup_contract"]?["required_before"]);
                var renewed = await Call("output_checkpoint", new JsonObject { ["name"] = checkpointName }, "checkpoint-after-reset");
                Assert.Equal("PASS", (string?)renewed["data"]?["status"]);
            }
            else
            {
                var retained = await Call("output_checkpoint", new JsonObject { ["name"] = checkpointName }, "checkpoint-retained");
                Assert.Equal("output checkpoint already exists", (string?)retained["data"]?["reason"]);
            }
            var resumed = await Call("run_runtime_smoke", NextPlan(), "after-reset");
            Assert.Equal("PASS", (string?)resumed["data"]?["status"]);
            Assert.Equal(originalSession, harness.LegacySessionId);
            Assert.DoesNotContain(await harness.Fixture.ReadTranscriptAsync(), item => item.Kind == "request" && item.Command == "disconnect");
            return;
        }
        Assert.Equal(interrupted || mode == "budget" ? "IMPASSE" : "PASS", (string?)data["status"]);
        if (mode == "budget") Assert.Equal("action budget exhausted", (string?)data["reason"]);
        if (mode is "direct" or "durable")
            Assert.Equal("ready", (string?)data["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0]?["value"]);
        Assert.Equal("PASS", (string?)cleanup["status"]);
        Assert.Equal(new[] { "debug.stop:graceful", "process.registry.assert_empty" },
            Assert.IsType<JsonArray>(cleanup["attempted"]).Select(item => (string?)item));
        Assert.Equal("PASS", (string?)cleanup["debug_stop"]?["status"]);
        Assert.Equal(0, (int?)cleanup["process_registry_after"]);
        Assert.Single(await harness.Fixture.ReadTranscriptAsync(), item => item.Kind == "request" && item.Command == "disconnect");
        if (mode == "restart")
        {
            Assert.NotEqual(originalSession, harness.LegacySessionId);
            var replacement = await Call("cleanup_processes", new JsonObject(), "replacement-inventory");
            Assert.True((int?)replacement["data"]?["alive"] > 0, replacement.ToJsonString());
        }
        else
        {
            var idle = await Call("get_debug_state", new JsonObject(), "idle");
            Assert.Equal("idle", (string?)idle["state"]);
            Assert.Equal("idle", (string?)idle["data"]?["state"]);
        }
        if (mode is "public-stop" or "restart")
        {
            var nextPlan = FileJsonSmokePlan(path, "ready");
            var next = await Call("run_runtime_smoke", new JsonObject { ["plan"] = nextPlan }, "recovery");
            Assert.True((string?)next["data"]?["status"] == "PASS", next.ToJsonString());
        }
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_V2FixtureRestoreCleanupRestoresBetweenCasesAndAfterPlan()
    {
        const string initial = """{"run_id":"initial"}""";
        const string afterCase = """{"run_id":"after-case"}""";
        const string afterPlan = "{\"run_id\":\"after-plan\"}\r\n";
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var root = Path.GetDirectoryName(harness.ProgramPath)!;
        harness.SetProjectRoot(root);
        var path = Path.Combine(root, "cleanup-state.json");
        var caseBaseline = Path.Combine(root, "case-cleanup-baseline.json");
        var planBaseline = Path.Combine(root, "plan-cleanup-baseline.json");
        await File.WriteAllTextAsync(path, initial);
        await File.WriteAllTextAsync(caseBaseline, afterCase);
        await File.WriteAllTextAsync(planBaseline, afterPlan);

        var plan = FileJsonSmokePlan(path, "initial");
        var cases = plan["cases"]!.AsArray();
        cases[0]!["id"] = "before-case-cleanup";
        cases[0]!["cleanup"] = new JsonArray(Restore(caseBaseline));
        var nextCase = FileJsonSmokePlan(path, "after-case")["cases"]![0]!.DeepClone();
        nextCase["id"] = "after-case-cleanup";
        cases.Add(nextCase);
        plan["cleanup"] = new JsonObject { ["steps"] = new JsonArray(Restore(planBaseline)) };

        var validation = Content(await harness.CallLegacyAsync("runtime_smoke_validate_plan",
            new JsonObject { ["plan"] = plan.DeepClone() }, "v2-fixture-cleanup-validate"));
        Assert.Null(validation["data"]?["run_id"]);
        Assert.Equal(initial, await File.ReadAllTextAsync(path));
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
        Assert.True((bool?)validation["data"]?["can_run"], validation.ToJsonString());

        var reply = Content(await harness.CallLegacyAsync("run_runtime_smoke",
            new JsonObject { ["plan"] = plan }, "v2-fixture-cleanup-run").WaitAsync(TimeSpan.FromSeconds(10)));
        var result = Assert.IsType<JsonObject>(reply["data"]);
        Assert.True((string?)result["status"] == "PASS", reply.ToJsonString());
        Assert.Collection(Assert.IsType<JsonArray>(result["cases"]),
            first =>
            {
                Assert.Equal("before-case-cleanup", (string?)first?["id"]);
                Assert.Equal("initial", (string?)first?["after"]?["file.json.run_id"]);
            },
            second =>
            {
                Assert.Equal("after-case-cleanup", (string?)second?["id"]);
                Assert.Equal("after-case", (string?)second?["after"]?["file.json.run_id"]);
            });
        Assert.Equal(new[] { $"case:before-case-cleanup:fixture.restore:{path}", $"fixture.restore:{path}" },
            result["cleanup"]?["attempted"]?.Deserialize<string[]>());
        var expected = afterPlan.Replace("\r\n", Environment.NewLine, StringComparison.Ordinal);
        Assert.Equal(System.Text.Encoding.UTF8.GetBytes(expected), await File.ReadAllBytesAsync(path));
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());

        JsonObject Restore(string baseline) => new() { ["kind"] = "fixture.restore", ["path"] = path, ["baseline_file"] = baseline };
    }

    [Theory]
    [InlineData(true, false)]
    [InlineData(false, false)]
    [InlineData(null, false)]
    [InlineData(true, true)]
    public async Task LegacyRuntimeSmoke_V2FixtureRestoreCleanupRetainsRefusalAndHonorsCaseStopPolicy(bool? stopOnFailure, bool threshold)
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        const string owner = "v2-restore-policy-owner";
        const string firstId = "first-case";
        const string nextId = "next-case";
        const string initial = """{"run_id":"before-cleanup"}""";
        const string restoredValue = "read-from-restored-fixture";
        const string restoredBytes = """{"run_id":"read-from-restored-fixture"}""";
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var root = Path.GetDirectoryName(harness.ProgramPath)!;
        harness.SetProjectRoot(root);
        var fixture = Path.Combine(root, "case-fixture.json");
        var baseline = Path.Combine(root, "case-baseline.json");
        var missingParent = Path.Combine(root, "absent-case-cleanup-parent");
        var refused = Path.Combine(missingParent, "cannot-restore.json");
        var nextWitness = Path.Combine(root, "next-case-ran.json");
        await File.WriteAllTextAsync(fixture, initial);
        await File.WriteAllTextAsync(baseline, restoredBytes);

        var plan = FileJsonSmokePlan(fixture, "before-cleanup");
        if (stopOnFailure is bool flag) plan["stop_on_first_failed_assertion"] = flag;
        if (threshold) plan["metrics_thresholds"] = JsonNode.Parse("""{"action_latency_ms":{"max":-1}}""");
        var cases = plan["cases"]!.AsArray();
        var first = cases[0]!.AsObject();
        first["id"] = firstId;
        first["transitions"]![0]!["action"] = new JsonObject { ["kind"] = "noop" };
        first["cleanup"] = new JsonArray(Restore(fixture), Restore(refused));
        var next = FileJsonSmokePlan(fixture, "unused")["cases"]![0]!.DeepClone().AsObject();
        next["id"] = nextId;
        next["transitions"]![0]!["action"] = new JsonObject { ["kind"] = "noop" };
        next["transitions"]![0]!["probes"]![0]!.AsObject().Remove("expected");
        next["cleanup"] = new JsonArray(Restore(nextWitness));
        cases.Add(next);

        var validation = await Call("runtime_smoke_validate_plan", PlanInput(), "validate");
        Assert.Null(validation["data"]?["run_id"]);
        Assert.Equal(initial, await File.ReadAllTextAsync(fixture));
        Assert.False(Path.Exists(missingParent));
        Assert.False(Path.Exists(nextWitness));
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
        Assert.True((bool?)validation["data"]?["can_run"], validation.ToJsonString());

        var started = await Call("runtime_smoke_run_plan", PlanInput(), "start");
        Assert.Equal("RUNNING", (string?)started["data"]?["status"]);
        var runId = Assert.IsType<string>((string?)started["data"]?["run_id"]);
        var waited = await Call("runtime_smoke_wait_for_result", new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 10_000 }, "wait");
        Assert.True((bool?)waited["data"]?["final"], waited.ToJsonString());
        var reply = await Call("runtime_smoke_get_result", new JsonObject { ["run_id"] = runId }, "result");
        var result = Assert.IsType<JsonObject>(reply["data"]);
        Assert.Equal(runId, (string?)result["run_id"]);
        Assert.True((bool?)result["final"], reply.ToJsonString());
        Assert.Equal("FAIL", (string?)result["status"]);
        bool stopped = threshold || stopOnFailure == true;
        Assert.Equal(threshold ? "metric threshold exceeded" : stopped ? "case cleanup failed" : "teardown failed", (string?)result["reason"]);
        Assert.Equal(stopped ? 1 : 2, (int?)result["action_count"]);
        Assert.False(Path.Exists(missingParent));
        Assert.Equal(restoredBytes, await File.ReadAllTextAsync(fixture));

        var executed = Assert.IsType<JsonArray>(result["cases"]);
        Assert.Equal(stopped ? new[] { firstId } : new[] { firstId, nextId }, executed.Select(item => (string?)item?["id"]));
        Assert.Equal(threshold ? "FAIL" : "PASS", (string?)executed[0]?["status"]);
        if (threshold)
        {
            var violation = Assert.Single(Assert.IsType<JsonArray>(executed[0]?["failed_assertions"]));
            Assert.Equal("metric_threshold", (string?)violation?["kind"]);
            var transition = Assert.Single(Assert.IsType<JsonArray>(executed[0]?["transitions"]));
            Assert.Equal("PASS", (string?)transition?["status"]);
        }
        Assert.Equal("before-cleanup", (string?)executed[0]?["after"]?["file.json.run_id"]);
        var caseCleanup = Assert.IsType<JsonObject>(executed[0]?["cleanup"]);
        Assert.Equal(firstId, (string?)caseCleanup["case_id"]);
        Assert.Equal("FAIL", (string?)caseCleanup["status"]);
        Assert.Equal(new[] { $"fixture.restore:{refused}", $"fixture.restore:{fixture}" }, caseCleanup["attempted"]?.Deserialize<string[]>());
        var refusal = Assert.Single(Assert.IsType<JsonArray>(caseCleanup["failures"]));
        Assert.Equal("fixture.restore", (string?)refusal?["kind"]);
        Assert.Equal($"restore parent directory does not exist: {missingParent}", (string?)refusal?["reason"]);
        Assert.Equal("BLOCKED", (string?)refusal?["result"]?["status"]);

        var cleanup = Assert.IsType<JsonObject>(result["cleanup"]);
        Assert.Equal("FAIL", (string?)cleanup["status"]);
        var attempts = new List<string> { $"case:{firstId}:fixture.restore:{refused}", $"case:{firstId}:fixture.restore:{fixture}" };
        if (stopped)
        {
            Assert.False(Path.Exists(nextWitness));
        }
        else
        {
            Assert.Equal("PASS", (string?)executed[1]?["status"]);
            Assert.Equal(restoredValue, (string?)executed[1]?["after"]?["file.json.run_id"]);
            Assert.Equal(restoredBytes, await File.ReadAllTextAsync(nextWitness));
            attempts.Add($"case:{nextId}:fixture.restore:{nextWitness}");
        }
        Assert.Equal(attempts, cleanup["attempted"]?.Deserialize<string[]>());
        var aggregate = Assert.Single(Assert.IsType<JsonArray>(cleanup["failures"]));
        Assert.Equal("case.cleanup", (string?)aggregate?["kind"]);
        Assert.Equal(firstId, (string?)aggregate?["case_id"]);
        Assert.Equal("case cleanup failed", (string?)aggregate?["reason"]);
        Assert.True(JsonNode.DeepEquals(caseCleanup["failures"], aggregate?["failures"]));
        var retained = Assert.Single(Assert.IsType<JsonArray>(cleanup["failed_case_cleanups"]));
        Assert.Equal(firstId, (string?)retained?["case_id"]);
        Assert.True(JsonNode.DeepEquals(caseCleanup["failures"], retained?["failures"]));
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());

        JsonObject Restore(string path) => new() { ["kind"] = "fixture.restore", ["path"] = path, ["baseline_file"] = baseline };
        JsonObject PlanInput() => new() { ["plan"] = plan.DeepClone() };
        async Task<JsonObject> Call(string tool, JsonObject arguments, string step) =>
            Content(await harness.CallLegacyWithMetaAsync(tool, arguments, "v2-restore-policy-" + step, owner).WaitAsync(TimeSpan.FromSeconds(15)));
    }

    [Theory]
    [InlineData(false, false, false)]
    [InlineData(true, false, false)]
    [InlineData(false, true, false)]
    [InlineData(true, true, false)]
    [InlineData(true, false, true)]
    public async Task LegacyRuntimeSmoke_V2CaseRegistryRefusalRecoversOnlyWithoutOtherFailures(bool durable, bool mixedFailure, bool largeCase)
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        const string owner = "v2-case-registry-owner";
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(LifecycleMode: "all-stop"));
        harness.EnableLegacyCompat();
        var root = Path.GetDirectoryName(harness.ProgramPath)!;
        harness.SetProjectRoot(root);
        var witness = Path.Combine(root, "case-registry-witness.json");
        await File.WriteAllTextAsync(witness, """{"run_id":"ready"}""");
        var plan = FileJsonSmokePlan(witness, "ready");
        var first = plan["cases"]![0]!.AsObject();
        if (largeCase) first["id"] = new string('c', 75_000);
        first["transitions"]![0]!["action"] = new JsonObject { ["kind"] = "noop" };
        var steps = new JsonArray(new JsonObject { ["kind"] = "process.registry.assert_empty" });
        first["cleanup"] = steps;
        if (mixedFailure)
        {
            steps.Add(new JsonObject
            {
                ["kind"] = "fixture.restore",
                ["path"] = Path.Combine(root, "absent-restore-parent", "fixture.json"),
                ["baseline_file"] = witness,
            });
        }

        var launch = await Call("start_debug", new JsonObject
        {
            ["program"] = harness.ProgramPath, ["pre_build"] = false, ["stop_at_entry"] = true,
        }, "launch");
        Assert.True((bool?)launch["data"]?["success"], launch.ToJsonString());
        var originalSession = harness.LegacySessionId;
        using (var deadline = new CancellationTokenSource(ObservationTimeout))
            await harness.Fixture.WaitForEventAsync("stopped", deadline.Token);
        var birth = Assert.Single(await harness.Fixture.ReadTranscriptAsync(), entry => entry.Kind == "startup");
        var adapterPid = Assert.IsType<int>(birth.ProcessId);
        using var adapter = OperatingSystem.IsWindows() ? Process.GetProcessById(adapterPid) : null;
        using var adapterPidfd = OperatingSystem.IsLinux() ? OpenLinuxControlledWitness(adapterPid, birth.LinuxStartTicks) : null;
        if (adapter is not null)
            Assert.Equal(birth.ProcessStartTimeUtcTicks, adapter.StartTime.ToUniversalTime().Ticks);
        var before = await Call("cleanup_processes", new JsonObject(), "inventory-before");
        Assert.True((bool?)before["data"]?["observations_complete"], before.ToJsonString());
        Assert.True(Assert.IsType<JsonArray>(before["data"]?["processes"]).Any(entry =>
            (string?)entry?["session_id"] == originalSession && (bool?)entry?["alive"] == true &&
            (adapterPidfd is not null ? (string?)entry?["role"] == "adapter_guardian" : (int?)entry?["pid"] == adapterPid)),
            before.ToJsonString());

        var result = await Call(durable ? "runtime_smoke_run_plan" : "run_runtime_smoke", new JsonObject { ["plan"] = plan }, "start");
        if (durable)
        {
            Assert.Equal("RUNNING", (string?)result["data"]?["status"]);
            var runId = Assert.IsType<string>((string?)result["data"]?["run_id"]);
            var waited = await Call("runtime_smoke_wait_for_result", new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 10_000 }, "wait");
            Assert.True((bool?)waited["data"]?["final"], waited.ToJsonString());
            result = await Call("runtime_smoke_get_result", new JsonObject { ["run_id"] = runId }, "result");
        }
        Assert.Equal("FAIL", (string?)result["data"]?["status"]);
        var wrapper = Assert.Single(Assert.IsType<JsonArray>(result["data"]?["cleanup"]?["failures"]));
        Assert.Equal("case.cleanup", (string?)wrapper?["kind"]);
        if (largeCase) Assert.True((bool?)result["data"]?["cleanup_evidence_omitted"]);
        var failures = Assert.IsType<JsonArray>(wrapper?["failures"]);
        var assertion = Assert.Single(failures, failure => (string?)failure?["kind"] == "process.registry.assert_empty");
        Assert.True((int?)assertion?["result"]?["count"] > 0, result.ToJsonString());
        Assert.Equal(mixedFailure ? 2 : 1, failures.Count);
        if (mixedFailure) Assert.Contains(failures, failure => (string?)failure?["kind"] == "fixture.restore");
        Assert.False(adapterPidfd is not null ? PollLinuxExit(adapterPidfd, 0) : adapter!.HasExited);
        Assert.Equal(originalSession, harness.LegacySessionId);

        var stopped = await Call("stop_debug", new JsonObject(), "stop-original");
        Assert.True((bool?)stopped["data"]?["success"], stopped.ToJsonString());
        if (adapterPidfd is not null)
            Assert.True(PollLinuxExit(adapterPidfd, (int)ObservationTimeout.TotalMilliseconds), "The original Linux adapter did not exit.");
        else
            await adapter!.WaitForExitAsync().WaitAsync(ObservationTimeout);
        Assert.Single(await harness.Fixture.ReadTranscriptAsync(), entry => entry.Kind == "request" && entry.Command == "disconnect");
        var after = await Call("cleanup_processes", new JsonObject(), "inventory-after");
        Assert.True((bool?)after["data"]?["observations_complete"], after.ToJsonString());
        Assert.Equal(0, (int?)after["data"]?["alive"]);
        Assert.Empty(Assert.IsType<JsonArray>(after["data"]?["processes"]));
        harness.AssertNoPublishedSessions();

        if (durable)
        {
            var foreign = await Call("runtime_smoke_cleanup_contract", new JsonObject(), "foreign-reset", "v2-case-registry-other");
            Assert.NotEqual("PASS", (string?)foreign["data"]?["status"]);
            Assert.Null(foreign["data"]?["run_id"]);
        }
        var reset = await Call("runtime_smoke_cleanup_contract", new JsonObject(), "owner-reset");
        Assert.True((string?)reset["data"]?["status"] == (mixedFailure ? "FAIL" : "PASS"), reset.ToJsonString());
        if (durable && !mixedFailure)
            Assert.Equal("runtime_smoke_reset", (string?)reset["data"]?["cleanup_contract"]?["attempted"]?[0]);
        var next = await Call("run_runtime_smoke", new JsonObject { ["plan"] = FileJsonSmokePlan(witness, "ready") }, "next-run");
        Assert.Equal(mixedFailure ? "BLOCKED" : "PASS", (string?)next["data"]?["status"]);

        async Task<JsonObject> Call(string tool, JsonObject arguments, string step, string caller = owner) =>
            Content(await harness.CallLegacyWithMetaAsync(tool, arguments, "v2-case-registry-" + step, caller).WaitAsync(TimeSpan.FromSeconds(15)));
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_V2CaseCleanupStopsOriginalOwnerBeforeAssertingEmptyRegistry()
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        const string owner = "v2-case-stop-owner";
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(LifecycleMode: "all-stop"));
        harness.EnableLegacyCompat();
        var root = Path.GetDirectoryName(harness.ProgramPath)!;
        harness.SetProjectRoot(root);
        var witness = Path.Combine(root, "before-case-stop.json");
        var plan = FileJsonSmokePlan(witness, "while-original-owner-alive");
        var first = plan["cases"]![0]!.AsObject();
        first["id"] = "stop-original";
        first["transitions"]![0]!["action"] = new JsonObject { ["kind"] = "noop" };
        first["cleanup"] = new JsonArray(new JsonObject { ["kind"] = "debug.stop", ["mode"] = "graceful" },
            new JsonObject { ["kind"] = "process.registry.assert_empty" });

        var launch = await Call("start_debug", new JsonObject
        {
            ["program"] = harness.ProgramPath, ["pre_build"] = false, ["stop_at_entry"] = true,
        }, "launch");
        Assert.True((bool?)launch["data"]?["success"], launch.ToJsonString());
        using var deadline = new CancellationTokenSource(ObservationTimeout);
        await harness.Fixture.WaitForEventAsync("stopped", deadline.Token);
        using var adapter = Process.GetProcessById(await harness.Fixture.GetProcessIdAsync(deadline.Token));
        var before = await Call("cleanup_processes", new JsonObject(), "before");
        Assert.True((int?)before["data"]?["alive"] > 0, before.ToJsonString());

        var validation = await Call("runtime_smoke_validate_plan", PlanInput(), "validate");
        Assert.Null(validation["data"]?["run_id"]);
        Assert.False(adapter.HasExited);
        Assert.False(Path.Exists(witness));
        Assert.DoesNotContain(await harness.Fixture.ReadTranscriptAsync(), item => item.Kind == "request" && item.Command is "terminate" or "disconnect");
        Assert.True((bool?)validation["data"]?["can_run"], validation.ToJsonString());
        await File.WriteAllTextAsync(witness, """{"run_id":"while-original-owner-alive"}""");

        var started = await Call("runtime_smoke_run_plan", PlanInput(), "start");
        Assert.Equal("RUNNING", (string?)started["data"]?["status"]);
        var runId = Assert.IsType<string>((string?)started["data"]?["run_id"]);
        var waited = await Call("runtime_smoke_wait_for_result", new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 10_000 }, "wait");
        Assert.True((bool?)waited["data"]?["final"], waited.ToJsonString());
        var reply = await Call("runtime_smoke_get_result", new JsonObject { ["run_id"] = runId }, "result");
        var result = Assert.IsType<JsonObject>(reply["data"]);
        Assert.Equal(runId, (string?)result["run_id"]);
        Assert.True((bool?)result["final"], reply.ToJsonString());
        Assert.True((string?)result["status"] == "PASS", reply.ToJsonString());
        var executed = Assert.Single(Assert.IsType<JsonArray>(result["cases"]));
        Assert.Equal("while-original-owner-alive", (string?)executed?["after"]?["file.json.run_id"]);
        var cleanup = Assert.IsType<JsonObject>(executed?["cleanup"]);
        Assert.Equal("stop-original", (string?)cleanup["case_id"]);
        Assert.Equal("PASS", (string?)cleanup["status"]);
        Assert.Equal(new[] { "debug.stop:graceful", "process.registry.assert_empty" }, cleanup["attempted"]?.Deserialize<string[]>());
        Assert.Equal("PASS", (string?)cleanup["debug_stop"]?["status"]);
        Assert.Equal(0, (int?)cleanup["process_registry_after"]);
        var summary = Assert.IsType<JsonObject>(result["cleanup"]);
        Assert.Equal(new[] { "case:stop-original:debug.stop:graceful", "case:stop-original:process.registry.assert_empty" },
            summary["attempted"]?.Deserialize<string[]>());
        Assert.Null(summary["debug_stop"]);
        Assert.Null(summary["process_registry_after"]);

        await adapter.WaitForExitAsync(deadline.Token);
        var transcript = await harness.Fixture.ReadTranscriptAsync();
        Assert.Equal(adapter.Id, Assert.Single(transcript, item => item.Kind == "startup").ProcessId);
        Assert.Single(transcript, item => item.Kind == "request" && item.Command == "disconnect");
        var after = await Call("cleanup_processes", new JsonObject(), "after");
        Assert.Null(after["error"]);
        Assert.True((bool?)after["data"]?["observations_complete"], after.ToJsonString());
        Assert.Equal(0, (int?)after["data"]?["alive"]);
        Assert.Empty(Assert.IsType<JsonArray>(after["data"]?["processes"]));

        JsonObject PlanInput() => new() { ["plan"] = plan.DeepClone() };
        async Task<JsonObject> Call(string tool, JsonObject arguments, string step) =>
            Content(await harness.CallLegacyWithMetaAsync(tool, arguments, "v2-case-stop-" + step, owner).WaitAsync(TimeSpan.FromSeconds(15)));
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_V2FixtureRestoreCleanupRunsInOrderOnStopBeforeFirstCase()
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        const string owner = "v2-stopped-restore-owner";
        const string startId = "v2-stopped-restore-start";
        var entered = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var cancelled = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var release = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var root = Path.GetDirectoryName(harness.ProgramPath)!;
        harness.SetProjectRoot(root);
        var caseTarget = Path.Combine(root, "stopped-case-target.txt");
        var planTarget = Path.Combine(root, "stopped-plan-target.txt");
        var planBaseline = Path.Combine(root, "stopped-plan-baseline.txt");
        var mutatedCaseBytes = "mutated case fixture"u8.ToArray();
        var originalCaseBytes = "original case fixture"u8.ToArray();
        var originalPlanBytes = "original plan fixture"u8.ToArray();
        await File.WriteAllBytesAsync(caseTarget, mutatedCaseBytes);
        await File.WriteAllBytesAsync(planTarget, originalCaseBytes);
        await File.WriteAllBytesAsync(planBaseline, originalPlanBytes);

        var plan = JsonNode.Parse("""
            {"schema":"netcoredbg.runtime_smoke.v2","cases":[{"id":"unstarted","transitions":[{
              "action":{"kind":"noop"},"settle":{"idle_ms":0},"probes":[{"kind":"output.since","phase":"after"}]
            }]}]}
            """)!.AsObject();
        // The case must read its original bytes from the plan target before plan cleanup overwrites them.
        plan["cases"]![0]!["cleanup"] = new JsonArray(Restore(caseTarget, planTarget));
        plan["cleanup"] = new JsonObject { ["steps"] = new JsonArray(Restore(planTarget, planBaseline)) };
        var validation = await Call("runtime_smoke_validate_plan", new JsonObject { ["plan"] = plan.DeepClone() }, "v2-stopped-restore-validate");
        Assert.True((bool?)validation["data"]?["can_run"], validation.ToJsonString());

        var effect = harness.CaptureSmokeEffect(plan, owner, startId, root);
        var execute = effect.GetType().Assembly.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyRuntimeSmokeFileRunner", throwOnError: true)!
            .GetMethods(BindingFlags.Static | BindingFlags.NonPublic).Single(method => method.Name == "RunAsync" && method.GetParameters().Length == 4);
        int probeCalls = 0;
        Func<JsonObject, CancellationToken, Task<JsonObject>> observe = (_, _) =>
        {
            probeCalls++;
            return Task.FromResult(new JsonObject { ["status"] = "PASS" });
        };
        var (runs, type) = ControlledSmokeRuns(Run);
        harness.ReplaceSmokeRuns(runs);
        Task<JsonObject> stopping;
        string runId;
        try
        {
            var started = Assert.IsType<JsonObject>(type.GetMethod("StartWithRunner", BindingFlags.Instance | BindingFlags.NonPublic)!
                .Invoke(runs, [plan, owner, (Func<JsonObject, CancellationToken, Task<JsonObject>>)Run, effect]));
            Assert.Equal("RUNNING", (string?)started["status"]);
            runId = Assert.IsType<string>((string?)started["run_id"]);
            await entered.Task.WaitAsync(ObservationTimeout);
            Assert.Equal(mutatedCaseBytes, await File.ReadAllBytesAsync(caseTarget));
            Assert.Equal(originalCaseBytes, await File.ReadAllBytesAsync(planTarget));
            stopping = Call("runtime_smoke_stop", new JsonObject { ["run_id"] = runId }, "v2-stopped-restore-stop");
            await cancelled.Task.WaitAsync(ObservationTimeout);
        }
        finally { release.TrySetResult(); }

        var stopped = await stopping;
        Assert.Null(stopped["error"]);
        var final = Assert.IsType<JsonObject>(stopped["data"]);
        Assert.Equal(runId, (string?)final["run_id"]);
        Assert.True((bool?)final["final"], stopped.ToJsonString());
        Assert.Equal("STOPPED", (string?)final["lifecycle_status"]);
        Assert.Equal("IMPASSE", (string?)final["status"]);
        Assert.Equal(0, (int?)final["action_count"]);
        Assert.Empty(Assert.IsType<JsonArray>(final["cases"]));
        Assert.Equal(0, probeCalls);
        Assert.Equal(originalCaseBytes, await File.ReadAllBytesAsync(caseTarget));
        Assert.Equal(originalPlanBytes, await File.ReadAllBytesAsync(planTarget));
        var cleanup = Assert.IsType<JsonObject>(final["cleanup"]);
        Assert.Equal("PASS", (string?)cleanup["status"]);
        Assert.Equal(new[] { $"case:unstarted:fixture.restore:{caseTarget}", $"fixture.restore:{planTarget}" },
            cleanup["attempted"]?.Deserialize<string[]>());
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());

        async Task<JsonObject> Run(JsonObject admitted, CancellationToken token)
        {
            using var registration = token.Register(() => cancelled.TrySetResult());
            entered.TrySetResult();
            await release.Task;
            return await Assert.IsAssignableFrom<Task<JsonObject>>(execute.Invoke(null, [admitted, token, observe, effect]));
        }

        async Task<JsonObject> Call(string tool, JsonObject arguments, string id) =>
            Content(await harness.CallLegacyWithMetaAsync(tool, arguments, id, owner).WaitAsync(TimeSpan.FromSeconds(15)));

        static JsonObject Restore(string path, string baseline) =>
            new() { ["kind"] = "fixture.restore", ["path"] = path, ["baseline_file"] = baseline };
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_BaselineRestoresPreviousFilesInReverseOnLaterRefusal()
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var root = Path.GetDirectoryName(harness.ProgramPath)!;
        harness.SetProjectRoot(root);
        var first = Path.Combine(root, "baseline-first.txt");
        var second = Path.Combine(root, "baseline-second.txt");
        var destination = Path.Combine(root, "restore-original.txt");
        var outside = Path.GetFullPath(Path.Combine(root, "..", $"outside-{Guid.NewGuid():N}.txt"));
        await File.WriteAllTextAsync(first, "first baseline");
        await File.WriteAllTextAsync(second, "second baseline");
        await File.WriteAllTextAsync(destination, "original fixture");
        await File.WriteAllTextAsync(outside, "outside fixture");
        try
        {
            var plan = FileJsonSmokePlan(destination, "the case must not run");
            plan["baseline"] = new JsonObject { ["steps"] = new JsonArray(
                Restore("first", destination, first), Restore("second", destination, second), Restore("refused", outside, first)) };
            JsonObject Input() => new() { ["plan"] = plan.DeepClone() };
            var validated = Content(await harness.CallLegacyAsync("runtime_smoke_validate_plan", Input(), "baseline-restore-validate"));
            Assert.True((bool?)validated["data"]?["can_run"], validated.ToJsonString());
            Assert.Null(validated["data"]?["run_id"]);
            Assert.Equal("original fixture", await File.ReadAllTextAsync(destination));

            var reply = Content(await harness.CallLegacyAsync("run_runtime_smoke", Input(), "baseline-restore-refused"));
            var result = Assert.IsType<JsonObject>(reply["data"]);
            Assert.Equal("INVALID_SETUP", (string?)result["status"]);
            Assert.Empty(Assert.IsType<JsonArray>(result["cases"]));
            var baseline = Assert.IsType<JsonObject>(result["baseline"]);
            Assert.Equal("refused", (string?)baseline["failed_step_id"]);
            Assert.Equal(new[] { "PASS", "PASS", "BLOCKED" }, baseline["steps"]!.AsArray().Select(step => (string?)step?["status"]));
            Assert.Equal("PASS", (string?)baseline["cleanup"]?["status"]);
            Assert.Equal(new[] { $"fixture.restore:{destination}", $"fixture.restore:{destination}" },
                baseline["cleanup"]?["attempted"]?.Deserialize<string[]>());
            Assert.Equal("first baseline", await File.ReadAllTextAsync(destination));
            Assert.Equal("outside fixture", await File.ReadAllTextAsync(outside));
            Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
        }
        finally { File.Delete(outside); }

        static JsonObject Restore(string id, string target, string baseline) =>
            new() { ["id"] = id, ["kind"] = "fixture.restore", ["path"] = target, ["baseline_file"] = baseline };
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_BaselineMissingParentRefusesNamedStepAndRestoresPriorBytes()
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var root = Path.GetDirectoryName(harness.ProgramPath)!;
        harness.SetProjectRoot(root);
        var original = Path.Combine(root, "original-baseline.json");
        var temporary = Path.Combine(root, "temporary-baseline.json");
        var destination = Path.Combine(root, "baseline-target.json");
        var missingParent = Path.Combine(root, "absent-baseline-parent");
        var missingTarget = Path.Combine(missingParent, "restore-target.json");
        var originalBytes = """{"run_id":"original"}"""u8.ToArray();
        var temporaryBytes = """{"run_id":"temporary baseline"}"""u8.ToArray();
        var dirtyBytes = """{"run_id":"before validation"}"""u8.ToArray();
        await File.WriteAllBytesAsync(original, originalBytes);
        await File.WriteAllBytesAsync(temporary, temporaryBytes);
        await File.WriteAllBytesAsync(destination, dirtyBytes);
        var plan = FileJsonSmokePlan(destination, "temporary baseline");
        plan["cases"]![0]!["transitions"]![0]!["action"] = new JsonObject { ["kind"] = "noop" };
        plan["baseline"] = new JsonObject
        {
            ["steps"] = new JsonArray(Restore("original", destination, original),
                Restore("temporary", destination, temporary), Restore("missing-parent", missingTarget, original)),
        };
        JsonObject Input() => new() { ["plan"] = plan.DeepClone() };

        var validation = Content(await harness.CallLegacyAsync("runtime_smoke_validate_plan", Input(), "v2-missing-baseline-validate"));
        Assert.True((bool?)validation["data"]?["can_run"], validation.ToJsonString());
        Assert.Null(validation["data"]?["run_id"]);
        Assert.Equal(dirtyBytes, await File.ReadAllBytesAsync(destination));
        Assert.False(Path.Exists(missingParent));
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());

        var reply = Content(await harness.CallLegacyAsync("run_runtime_smoke", Input(), "v2-missing-baseline-run"));
        var result = Assert.IsType<JsonObject>(reply["data"]);
        Assert.Equal("INVALID_SETUP", (string?)result["status"]);
        Assert.Equal("baseline setup failed", (string?)result["reason"]);
        Assert.Equal(0, (int?)result["action_count"]);
        Assert.Empty(Assert.IsType<JsonArray>(result["cases"]));
        var baseline = Assert.IsType<JsonObject>(result["baseline"]);
        Assert.Equal("missing-parent", (string?)baseline["failed_step_id"]);
        var steps = Assert.IsType<JsonArray>(baseline["steps"]);
        Assert.Equal(new[] { "original", "temporary", "missing-parent" }, steps.Select(step => (string?)step?["id"]));
        Assert.Equal(new[] { "PASS", "PASS", "BLOCKED" }, steps.Select(step => (string?)step?["status"]));
        Assert.Equal(originalBytes.Length, (int?)steps[0]?["result"]?["byte_count"]);
        Assert.Equal(temporaryBytes.Length, (int?)steps[1]?["result"]?["byte_count"]);
        var failedStep = Assert.IsType<JsonObject>(baseline["failed_step"]);
        Assert.Equal("missing-parent", (string?)failedStep["id"]);
        Assert.Equal("fixture.restore", (string?)failedStep["kind"]);
        Assert.Equal("BLOCKED", (string?)failedStep["status"]);
        Assert.Equal($"restore parent directory does not exist: {missingParent}", (string?)failedStep["result"]?["reason"]);
        Assert.Equal("PASS", (string?)baseline["cleanup"]?["status"]);
        Assert.Equal(new[] { $"fixture.restore:{destination}", $"fixture.restore:{destination}" },
            baseline["cleanup"]?["attempted"]?.Deserialize<string[]>());
        Assert.Equal(originalBytes, await File.ReadAllBytesAsync(destination));
        Assert.False(Path.Exists(missingParent));
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());

        static JsonObject Restore(string id, string path, string baselineFile) =>
            new() { ["id"] = id, ["kind"] = "fixture.restore", ["path"] = path, ["baseline_file"] = baselineFile };
    }

    [Theory]
    [InlineData(-1, false, true)]
    [InlineData(1, false, true)]
    [InlineData(4, true, true)]
    [InlineData(4, true, false)]
    public async Task LegacyRuntimeSmoke_BaselineRestoreValidatesEntireUtf8BeforeWriting(
        int bytesPastJsonLimit, bool malformed, bool destinationExists)
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        const int jsonLimit = 16 * 1024 * 1024;
        const string stepId = "restore-utf8-fixture";
        const string witnessValue = "case-read-small-file";
        var sourceLength = jsonLimit + bytesPastJsonLimit;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var root = Path.GetDirectoryName(harness.ProgramPath)!;
        harness.SetProjectRoot(root);
        var source = Path.Combine(root, "utf8-baseline.txt");
        var destination = Path.Combine(root, "utf8-destination.txt");
        var witness = Path.Combine(root, "utf8-case-witness.json");
        var sentinel = "original fixture\r\n"u8.ToArray();
        DateTime? sentinelWriteTime = null;
        if (destinationExists)
        {
            await File.WriteAllBytesAsync(destination, sentinel);
            File.SetLastWriteTimeUtc(destination, new DateTime(2020, 1, 1, 0, 0, 0, DateTimeKind.Utc));
            sentinelWriteTime = File.GetLastWriteTimeUtc(destination);
        }
        await File.WriteAllTextAsync(witness, new JsonObject { ["run_id"] = witnessValue }.ToJsonString());
        var windowsNewlines = OperatingSystem.IsWindows();
        var expectedDigest = WriteFixtureBaseline(source, sourceLength, malformed, windowsNewlines);
        Assert.Equal(sourceLength, new FileInfo(source).Length);

        var plan = FileJsonSmokePlan(witness, witnessValue);
        plan["cases"]![0]!["transitions"]![0]!["action"] = new JsonObject { ["kind"] = "noop" };
        plan["baseline"] = new JsonObject
        {
            ["steps"] = new JsonArray(new JsonObject
            {
                ["id"] = stepId,
                ["kind"] = "fixture.restore",
                ["path"] = destination,
                ["baseline_file"] = source,
            }),
        };

        var validation = Content(await harness.CallLegacyAsync("runtime_smoke_validate_plan",
            new JsonObject { ["plan"] = plan.DeepClone() }, "baseline-utf8-validate"));
        Assert.True((bool?)validation["data"]?["can_run"], validation.ToJsonString());
        Assert.Null(validation["data"]?["run_id"]);
        await AssertDestinationUntouchedAsync();

        var reply = Content(await harness.CallLegacyAsync("run_runtime_smoke",
            new JsonObject { ["plan"] = plan }, "baseline-utf8-run").WaitAsync(TimeSpan.FromSeconds(15)));
        var result = Assert.IsType<JsonObject>(reply["data"]);
        var baseline = Assert.IsType<JsonObject>(result["baseline"]);
        var step = Assert.IsType<JsonObject>(Assert.Single(Assert.IsType<JsonArray>(baseline["steps"])));
        Assert.Equal(stepId, (string?)step["id"]);
        Assert.Equal("fixture.restore", (string?)step["kind"]);
        var restore = Assert.IsType<JsonObject>(step["result"]);
        var cases = Assert.IsType<JsonArray>(result["cases"]);
        if (malformed)
        {
            Assert.Equal("INVALID_SETUP", (string?)result["status"]);
            Assert.Equal("baseline setup failed", (string?)result["reason"]);
            Assert.Equal("BLOCKED", (string?)baseline["status"]);
            Assert.Equal(stepId, (string?)baseline["failed_step_id"]);
            Assert.Equal("BLOCKED", (string?)step["status"]);
            Assert.Equal(0, (int?)result["action_count"]);
            Assert.Empty(cases);
            Assert.Empty(Assert.IsType<JsonArray>(baseline["cleanup"]?["attempted"]));
            await AssertDestinationUntouchedAsync();
            Assert.Equal("fixture baseline read failed: invalid UTF-8 bytes", (string?)restore["reason"]);
        }
        else
        {
            Assert.True((string?)result["status"] == "PASS", reply.ToJsonString());
            Assert.Equal("PASS", (string?)baseline["status"]);
            Assert.Equal("PASS", (string?)step["status"]);
            Assert.Equal("baseline_file", (string?)restore["source"]);
            Assert.Equal(1, (int?)result["action_count"]);
            Assert.Equal(witnessValue, (string?)Assert.Single(cases)?["after"]?["file.json.run_id"]);
            // The BOM and supplementary scalar use five extra UTF-8 bytes. CRLF adds one byte before normalization.
            Assert.Equal(sourceLength - 6L, (long?)restore["char_count"]);
            Assert.Equal(sourceLength - 1L, (long?)restore["byte_count"]);
            using var actual = File.OpenRead(destination);
            Assert.Equal(sourceLength + (windowsNewlines ? 2L : -1L), actual.Length);
            Assert.Equal(expectedDigest, SHA256.HashData(actual));
        }
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());

        async Task AssertDestinationUntouchedAsync()
        {
            if (sentinelWriteTime is DateTime writeTime)
            {
                Assert.Equal(sentinel, await File.ReadAllBytesAsync(destination));
                Assert.Equal(writeTime, File.GetLastWriteTimeUtc(destination));
            }
            else Assert.False(Path.Exists(destination));
        }
    }

    private static byte[] WriteFixtureBaseline(string path, int length, bool malformed, bool windowsNewlines)
    {
        const int chunkSize = 64 * 1024;
        var padding = new byte[chunkSize];
        Array.Fill(padding, (byte)'x');
        using var source = File.Create(path);
        using var expected = IncrementalHash.CreateHash(HashAlgorithmName.SHA256);
        ReadOnlySpan<byte> outputNewline = windowsNewlines ? "\r\n"u8 : "\n"u8;

        WriteSame("\uFEFF"u8);
        PadTo(chunkSize - 1);
        Write("\r\n"u8, outputNewline);
        PadTo(2 * chunkSize - 1);
        WriteSame("\U0001F642a"u8);
        Write("\r"u8, outputNewline);
        WriteSame("b"u8);
        Write("\n"u8, outputNewline);
        ReadOnlySpan<byte> incompleteScalar = [0xF0, 0x9F, 0x99];
        PadTo(malformed ? length - incompleteScalar.Length : length);
        if (malformed) source.Write(incompleteScalar);
        return expected.GetHashAndReset();

        void Write(ReadOnlySpan<byte> input, ReadOnlySpan<byte> expectedOutput)
        {
            source.Write(input);
            expected.AppendData(expectedOutput);
        }

        void WriteSame(ReadOnlySpan<byte> bytes) => Write(bytes, bytes);

        void PadTo(int offset)
        {
            for (var remaining = offset - (int)source.Position; remaining > 0;)
            {
                var count = Math.Min(remaining, padding.Length);
                WriteSame(padding.AsSpan(0, count));
                remaining -= count;
            }
        }
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_BaselineRestorePrecedesCaseActionBudget()
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var root = Path.GetDirectoryName(harness.ProgramPath)!;
        harness.SetProjectRoot(root);
        var baselineFile = Path.Combine(root, "action-budget-baseline.json");
        var destination = Path.Combine(root, "action-budget-target.json");
        const string baselineValue = "restored baseline";
        var originalBytes = """{"run_id":"before restoration"}"""u8.ToArray();
        var baselineBytes = JsonSerializer.SerializeToUtf8Bytes(new { run_id = baselineValue });
        await File.WriteAllBytesAsync(baselineFile, baselineBytes);
        await File.WriteAllBytesAsync(destination, originalBytes);

        var plan = FileJsonSmokePlan(destination, baselineValue);
        var cases = plan["cases"]!.AsArray();
        cases[0]!["transitions"]![0]!["action"] = new JsonObject { ["kind"] = "noop" };
        var second = cases[0]!.DeepClone();
        second["id"] = "after-action-budget";
        cases.Add(second);
        plan["budgets"] = new JsonObject { ["max_actions"] = 1 };
        plan["baseline"] = new JsonObject
        {
            ["steps"] = new JsonArray(new JsonObject
            {
                ["id"] = "restore-before-cases",
                ["kind"] = "fixture.restore",
                ["path"] = destination,
                ["baseline_file"] = baselineFile,
            }),
        };

        var validated = Content(await harness.CallLegacyAsync("runtime_smoke_validate_plan",
            new JsonObject { ["plan"] = plan.DeepClone() }, "baseline-elapsed-validate"));
        Assert.True((bool?)validated["data"]?["can_run"], validated.ToJsonString());
        Assert.Equal(originalBytes, await File.ReadAllBytesAsync(destination));

        var reply = Content(await harness.CallLegacyAsync("run_runtime_smoke",
            new JsonObject { ["plan"] = plan }, "baseline-elapsed-run").WaitAsync(ObservationTimeout));
        var result = Assert.IsType<JsonObject>(reply["data"]);
        Assert.Equal("IMPASSE", (string?)result["status"]);
        Assert.Equal("action budget exhausted", (string?)result["reason"]);
        Assert.Equal(1, (int?)result["action_count"]);
        var executed = Assert.Single(Assert.IsType<JsonArray>(result["cases"]));
        Assert.Equal("state-only", (string?)executed?["id"]);
        Assert.Equal(baselineValue, (string?)executed?["after"]?["file.json.run_id"]);
        var baseline = Assert.IsType<JsonObject>(result["baseline"]);
        Assert.Equal("PASS", (string?)baseline["status"]);
        var step = Assert.Single(Assert.IsType<JsonArray>(baseline["steps"]));
        Assert.Equal("restore-before-cases", (string?)step?["id"]);
        Assert.Equal("fixture.restore", (string?)step?["kind"]);
        Assert.Equal("PASS", (string?)step?["status"]);
        Assert.Equal(baselineBytes, await File.ReadAllBytesAsync(destination));
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task LegacyRuntimeSmoke_BaselineDeadlineStopsNewEffectsAndRetainsCleanup(bool launchBeforeWait)
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(LifecycleMode: "all-stop"));
        harness.EnableLegacyCompat();
        const string owner = "smoke-baseline-deadline";
        var root = Path.GetDirectoryName(harness.ProgramPath)!;
        harness.SetProjectRoot(root);
        var source = Path.Combine(root, "deadline-baseline.json");
        var destination = Path.Combine(root, "deadline-target.json");
        var caseWitness = Path.Combine(root, "deadline-case-cleanup.json");
        const string original = """{"run_id":"original"}""";
        const string restored = """{"run_id":"restored"}""";
        await File.WriteAllTextAsync(source, restored);
        await File.WriteAllTextAsync(destination, original);

        var plan = FileJsonSmokePlan(destination, "restored");
        plan["budgets"] = new JsonObject { ["max_elapsed_seconds"] = launchBeforeWait ? 5 : 1 };
        var launch = new JsonObject
        {
            ["id"] = "launch",
            ["kind"] = "isolated_profile.launch",
            ["launch"] = new JsonObject { ["program"] = harness.ProgramPath },
        };
        const int waitMs = 8_000;
        var steps = new JsonArray(new JsonObject
        {
            ["id"] = "long-wait",
            ["kind"] = "control_set",
            ["action"] = new JsonObject { ["kind"] = "wait", ["idle_ms"] = waitMs },
        }, Restore(destination));
        if (launchBeforeWait) steps.Insert(0, launch);
        else steps.Add(launch);
        plan["baseline"] = new JsonObject { ["steps"] = steps };
        plan["cases"]![0]!["transitions"]![0]!["action"] = new JsonObject { ["kind"] = "noop" };
        plan["cases"]![0]!["cleanup"] = new JsonArray(Restore(caseWitness));
        var cleanup = new JsonArray(new JsonObject { ["kind"] = "process.registry.assert_empty" });
        if (launchBeforeWait) cleanup.Insert(0, new JsonObject { ["kind"] = "debug.stop" });
        plan["cleanup"] = new JsonObject { ["steps"] = cleanup };

        var validation = await Call("runtime_smoke_validate_plan", new JsonObject { ["plan"] = plan.DeepClone() }, "validate");
        Assert.True((bool?)validation["data"]?["can_run"], validation.ToJsonString());
        Assert.Equal(original, await File.ReadAllTextAsync(destination));
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());

        var wallClock = Stopwatch.StartNew();
        var execution = Call("run_runtime_smoke", new JsonObject { ["plan"] = plan }, "run");
        using var launchDeadline = new CancellationTokenSource(ObservationTimeout);
        if (launchBeforeWait) await harness.Fixture.WaitForTranscriptKindAsync("startup", launchDeadline.Token);
        var birth = launchBeforeWait ? Assert.Single(await harness.Fixture.ReadTranscriptAsync(), entry => entry.Kind == "startup") : null;
        using var adapter = birth is not null && OperatingSystem.IsWindows()
            ? Process.GetProcessById(Assert.IsType<int>(birth.ProcessId)) : null;
        if (adapter is not null) Assert.Equal(birth!.ProcessStartTimeUtcTicks, adapter.StartTime.ToUniversalTime().Ticks);
        using var pidfd = birth is not null && OperatingSystem.IsLinux()
            ? OpenLinuxControlledWitness(Assert.IsType<int>(birth.ProcessId), birth.LinuxStartTicks) : null;
        var reply = await execution;
        wallClock.Stop();
        var result = Assert.IsType<JsonObject>(reply["data"]);
        Assert.Equal(original, await File.ReadAllTextAsync(destination));
        Assert.False(File.Exists(caseWitness));
        if (!launchBeforeWait) Assert.True(wallClock.ElapsedMilliseconds < waitMs, reply.ToJsonString());
        Assert.Equal("IMPASSE", (string?)result["status"]);
        Assert.Equal("elapsed time budget exhausted", (string?)result["reason"]);
        Assert.NotEqual(true, (bool?)result["stopped"]);
        Assert.Equal(0, (int?)result["action_count"]);
        Assert.Empty(Assert.IsType<JsonArray>(result["cases"]));
        var baseline = Assert.IsType<JsonObject>(result["baseline"]);
        Assert.Equal("IMPASSE", (string?)baseline["status"]);
        var completedSteps = Assert.IsType<JsonArray>(baseline["steps"]);
        var transcript = await harness.Fixture.ReadTranscriptAsync();
        var observedCleanup = Assert.IsType<JsonObject>(result["cleanup"]);
        Assert.Equal("PASS", (string?)observedCleanup["status"]);
        Assert.Equal(0, (int?)observedCleanup["process_registry_after"]);
        if (launchBeforeWait)
        {
            var completed = Assert.Single(completedSteps);
            Assert.Equal("launch", (string?)completed?["id"]);
            Assert.True((bool?)completed?["result"]?["result"]?["success"]);
            Assert.Equal("PASS", (string?)observedCleanup["debug_stop"]?["status"]);
            Assert.Single(transcript, entry => entry.Kind == "request" && entry.Command == "launch");
            Assert.Single(transcript, entry => entry.Kind == "request" && entry.Command == "disconnect");
            if (pidfd is not null) Assert.True(PollLinuxExit(pidfd, (int)ObservationTimeout.TotalMilliseconds));
            else await adapter!.WaitForExitAsync().WaitAsync(ObservationTimeout);
        }
        else
        {
            Assert.Empty(completedSteps);
            Assert.Empty(transcript);
            Assert.Null(observedCleanup["debug_stop"]);
        }
        harness.AssertNoPublishedSessions();

        var next = FileJsonSmokePlan(destination, "restored");
        next["baseline"] = new JsonObject { ["steps"] = new JsonArray(Restore(destination)) };
        next["cases"]![0]!["cleanup"] = new JsonArray(Restore(caseWitness));
        var fresh = await Call("run_runtime_smoke", new JsonObject { ["plan"] = next }, "fresh");
        Assert.True((string?)fresh["data"]?["status"] == "PASS", fresh.ToJsonString());
        Assert.Equal("restored", (string?)fresh["data"]?["cases"]?[0]?["after"]?["file.json.run_id"]);
        Assert.Equal(restored, await File.ReadAllTextAsync(caseWitness));

        JsonObject Restore(string path) => new() { ["kind"] = "fixture.restore", ["path"] = path, ["baseline_file"] = source };
        async Task<JsonObject> Call(string tool, JsonObject args, string step) =>
            Content(await harness.CallLegacyWithMetaAsync(tool, args, $"baseline-deadline-{step}", owner).WaitAsync(TimeSpan.FromSeconds(15)));
    }

    [Theory]
    [InlineData(false, "owned")]
    [InlineData(true, "owned")]
    [InlineData(false, "empty-configuration")]
    [InlineData(true, "empty-configuration")]
    [InlineData(false, "missing")]
    [InlineData(true, "missing")]
    [InlineData(false, "busy")]
    [InlineData(true, "busy")]
    [InlineData(false, "preflight-order")]
    [InlineData(true, "preflight-order")]
    [InlineData(false, "preflight-refusal")]
    [InlineData(true, "preflight-refusal")]
    public async Task LegacyRuntimeSmoke_BaselineLaunchOwnsTheOriginalDebugSession(bool durable, string scenario)
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(LifecycleMode: "all-stop"));
        harness.EnableLegacyCompat();
        const string owner = "smoke-baseline-launch-owner";
        async Task<JsonObject> Call(string tool, JsonObject args, string id) =>
            Content(await harness.CallLegacyWithMetaAsync(tool, args, id, owner).WaitAsync(TimeSpan.FromSeconds(15)));
        var root = Path.GetDirectoryName(harness.ProgramPath)!;
        harness.SetProjectRoot(root);
        var path = Path.Combine(root, "baseline-observation.json");
        var program = scenario == "missing" ? Path.Combine(root, "missing-smoke-program.dll") : harness.ProgramPath;
        await File.WriteAllTextAsync(path, """{"run_id":"ready"}""");
        var plan = FileJsonSmokePlan(path, "ready");
        plan["cases"]![0]!["transitions"]![0]!["probes"]!.AsArray().Add(new JsonObject
        {
            ["kind"] = "output.since",
            ["phase"] = "after",
        });
        plan["baseline"] = new JsonObject
        {
            ["steps"] = new JsonArray(new JsonObject
            {
                ["kind"] = "isolated_profile.launch",
                ["launch"] = scenario == "empty-configuration"
                    ? new JsonObject { ["program"] = program, ["build_configuration"] = "" }
                    : new JsonObject { ["program"] = program },
            }),
        };
        bool hasPreflight = scenario is "preflight-order" or "preflight-refusal";
        if (hasPreflight)
        {
            var queued = await Call("add_breakpoint", new JsonObject { ["file"] = program, ["line"] = 6 }, "baseline-queue-breakpoint");
            Assert.False((bool?)queued["data"]?["verified"], queued.ToJsonString());
            var baseline = plan["baseline"]!["steps"]!.AsArray();
            baseline.Insert(0, new JsonObject { ["kind"] = "debug_hygiene_preflight", ["file"] = program });
            baseline.Add(new JsonObject
            {
                ["kind"] = "debug_hygiene_preflight", ["id"] = "check-launched",
                ["file"] = scenario == "preflight-refusal" ? Path.Combine(root, "..", "outside.cs") : program,
            });
        }
        plan["cleanup"] = new JsonObject
        {
            ["steps"] = new JsonArray(new JsonObject { ["kind"] = "debug.stop" },
                new JsonObject { ["kind"] = "process.registry.assert_empty" }),
        };
        JsonObject PlanArguments() => new() { ["plan"] = plan.DeepClone() };
        var validated = await Call("runtime_smoke_validate_plan", PlanArguments(), "baseline-validate");
        Assert.True((bool?)validated["data"]?["can_run"], validated.ToJsonString());
        Assert.Null(validated["data"]?["run_id"]);
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());

        if (scenario == "busy")
        {
            var originalLaunch = await Call("start_debug", new JsonObject { ["program"] = harness.ProgramPath, ["pre_build"] = false }, "original-launch");
            Assert.True((bool?)originalLaunch["data"]?["success"], originalLaunch.ToJsonString());
        }
        var reply = await Call(durable ? "runtime_smoke_run_plan" : "run_runtime_smoke", PlanArguments(), "baseline-run");
        if (scenario == "busy")
        {
            Assert.Equal("Runtime smoke baseline launch requires an idle debugger.", (string?)reply["error"]);
            Assert.Null(reply["data"]?["run_id"]);
            var existing = (await harness.Fixture.ReadTranscriptAsync()).Where(static item => item.Kind == "request").ToArray();
            Assert.Single(existing, static item => item.Command == "launch");
            Assert.DoesNotContain(existing, static item => item.Command == "disconnect");
            var stopped = await Call("stop_debug", new JsonObject(), "stop-original");
            Assert.Equal("idle", (string?)stopped["state"]);
            return;
        }
        if (durable)
        {
            var runId = Assert.IsType<string>((string?)reply["data"]?["run_id"]);
            var waited = await Call("runtime_smoke_wait_for_result", new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 5000 }, "baseline-wait");
            var evidence = Assert.IsType<JsonObject>(waited["data"]?["result"]);
            if (hasPreflight)
            {
                var preflight = Assert.IsType<JsonObject>(evidence["debug_preflight"]);
                var outcomes = Assert.IsType<JsonArray>(preflight["steps"]);
                Assert.Equal(new[] { "baseline-1", "check-launched" }, outcomes.Select(entry => (string?)entry?["id"]));
                Assert.Equal("PASS", (string?)outcomes[0]?["status"]);
                Assert.Equal(scenario == "preflight-refusal" ? "FAIL" : "PASS", (string?)outcomes[1]?["status"]);
                Assert.Equal(scenario == "preflight-refusal" ? "BLOCKED" : "PASS", (string?)preflight["status"]);
            }
            else Assert.False(evidence.ContainsKey("debug_preflight"));
            reply = await Call("runtime_smoke_get_result", new JsonObject { ["run_id"] = runId }, "baseline-result");
            Assert.True((bool?)reply["data"]?["final"]);
        }
        var result = Assert.IsType<JsonObject>(reply["data"]);
        if (scenario == "missing")
        {
            Assert.Equal("INVALID_SETUP", (string?)result["status"]);
            Assert.Equal("baseline setup failed", (string?)result["reason"]);
            Assert.Equal("baseline-1", (string?)result["baseline"]?["failed_step_id"]);
            Assert.Empty(Assert.IsType<JsonArray>(result["cases"]));
            Assert.Equal("PASS", (string?)result["cleanup"]?["status"]);
            Assert.Equal(0, (int?)result["cleanup"]?["process_registry_after"]);
            Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
            var recovery = await Call("run_runtime_smoke", new JsonObject { ["plan"] = FileJsonSmokePlan(path, "ready") }, "empty-recovery");
            Assert.Equal("PASS", (string?)recovery["data"]?["status"]);
            return;
        }
        var baselineSteps = Assert.IsType<JsonArray>(result["baseline"]?["steps"]);
        if (hasPreflight)
        {
            Assert.Equal(new[] { "baseline-1", "baseline-2", "check-launched" }, baselineSteps.Select(entry => (string?)entry?["id"]));
            Assert.Equal(1, (int?)baselineSteps[0]?["result"]?["cleared"]?["breakpoints"]);
            var requests = (await harness.Fixture.ReadTranscriptAsync()).Where(static item => item.Kind == "request").ToArray();
            Assert.DoesNotContain(requests, static item => item.Command == "setBreakpoints");
            if (scenario == "preflight-refusal")
            {
                Assert.Equal("INVALID_SETUP", (string?)result["status"]);
                Assert.Equal("check-launched", (string?)result["baseline"]?["failed_step_id"]);
                Assert.Equal("Path outside project root.", (string?)result["baseline"]?["failed_step"]?["result"]?["validation_error"]);
                Assert.Empty(Assert.IsType<JsonArray>(result["cases"]));
                Assert.Equal(0, (int?)result["cleanup"]?["process_registry_after"]);
                Assert.Single(requests, static item => item.Command == "launch");
                Assert.Single(requests, static item => item.Command == "disconnect");
                return;
            }
            Assert.Equal("PASS", (string?)baselineSteps[2]?["status"]);
        }
        Assert.Equal("PASS", (string?)result["status"]);
        Assert.Equal("PASS", (string?)result["baseline"]?["status"]);
        var step = hasPreflight ? baselineSteps[1] : Assert.Single(baselineSteps);
        Assert.Equal(hasPreflight ? "baseline-2" : "baseline-1", (string?)step?["id"]);
        Assert.Equal("isolated_profile.launch", (string?)step?["kind"]);
        Assert.Equal("launch completed", (string?)step?["result"]?["reason"]);
        var launch = Assert.IsType<JsonObject>(step?["result"]?["result"]);
        Assert.True((bool?)launch["success"]);
        Assert.Equal(harness.ProgramPath, (string?)launch["program"]);
        Assert.Null(launch["debugSessionId"]);
        Assert.Equal("ready", (string?)result["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0]?["value"]);
        var after = result["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"];
        Assert.Equal("PASS", (string?)after?[1]?["status"]);
        Assert.Equal("output:default", (string?)after?[1]?["evidence_ref"]);
        Assert.Equal("PASS", (string?)result["cleanup"]?["status"]);
        Assert.Equal(0, (int?)result["cleanup"]?["process_registry_after"]);
        var effects = (await harness.Fixture.ReadTranscriptAsync())
            .Where(static item => item.Kind == "request" && item.Command is "launch" or "disconnect").ToArray();
        Assert.Equal(new[] { "launch", "disconnect" }, effects.Select(item => item.Command));
        var idle = await Call("get_debug_state", new JsonObject(), "baseline-final-state");
        Assert.Equal("idle", (string?)idle["state"]);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task LegacyRuntimeSmoke_LaunchDiagnosticsUsesFreshArtifactFromOwnedLaunch(bool publishFresh)
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        const string schema = "netcoredbg.runtime_smoke.diagnostics.v1";
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(LifecycleMode: "all-stop"),
            holdLaunchResponse: true);
        harness.EnableLegacyCompat();
        var project = Path.GetDirectoryName(harness.ProgramPath)!;
        harness.SetProjectRoot(project);
        const string directory = "launch-diagnostics";
        const string advertised = directory + "/app-diagnostics.json";
        const string owner = "smoke-launch-diagnostics";
        var files = Directory.CreateDirectory(Path.Combine(project, directory)).FullName;
        var stale = Path.Combine(files, "older.json");
        var fresh = Path.Combine(files, "new-report.json");
        var independentMarker = Guid.NewGuid().ToString("N");
        async Task Write(string path, string marker) => await File.WriteAllTextAsync(path, JsonSerializer.Serialize(new
        {
            schema, app = new { name = "AppDiagnosticFixture" }, status = "PASS",
            observations = new[] { new { kind = "app.snapshot", status = "PASS", value = new { marker } } },
        }));
        await Write(stale, "stale-before-launch");
        File.SetLastWriteTimeUtc(stale, DateTime.UnixEpoch.AddDays(20_000));
        var plan = new JsonObject
        {
            ["schema"] = "netcoredbg.runtime_smoke.v2",
            ["baseline"] = new JsonObject { ["steps"] = new JsonArray(new JsonObject
            {
                ["kind"] = "isolated_profile.launch",
                ["app_diagnostics"] = new JsonObject { ["evidence_dir"] = directory },
                ["launch"] = new JsonObject { ["program"] = harness.ProgramPath, ["cwd"] = project, ["pre_build"] = false },
            }) },
            ["cases"] = new JsonArray(new JsonObject
            {
                ["id"] = "launch-diagnostics",
                ["transitions"] = new JsonArray(new JsonObject
                {
                    ["settle"] = new JsonObject { ["idle_ms"] = 0 },
                    ["probes"] = new JsonArray(new JsonObject
                    {
                        ["kind"] = "app_diagnostics", ["phase"] = "after", ["schema"] = schema,
                        ["app"] = new JsonObject { ["name"] = "Placeholder" }, ["status"] = "PASS",
                        ["observations"] = new JsonArray(), ["redaction"] = new JsonObject { ["omit_fields"] = new JsonArray("raw_tree") },
                        ["limits"] = new JsonObject { ["max_text_length"] = 240, ["max_list_items"] = 8, ["max_json_bytes"] = 32768 },
                    }),
                }),
            }),
            ["cleanup"] = new JsonObject { ["steps"] = new JsonArray(new JsonObject { ["kind"] = "debug.stop" },
                new JsonObject { ["kind"] = "process.registry.assert_empty" }) },
        };
        JsonObject Input() => new() { ["plan"] = plan.DeepClone() };
        var validation = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_validate_plan", Input(), "launch-diagnostic-validate", owner));
        Assert.True((bool?)validation["data"]?["can_run"], validation.ToJsonString());
        Assert.Null(validation["data"]?["run_id"]);
        Assert.False(File.Exists(fresh));
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());

        var execution = harness.CallLegacyWithMetaAsync("run_runtime_smoke", Input(), "launch-diagnostic-run", owner);
        using var deadline = new CancellationTokenSource(ObservationTimeout);
        try
        {
            var reached = harness.Fixture.WaitForTranscriptKindAsync("launch-response-gated", deadline.Token);
            if (await Task.WhenAny(execution, reached) == execution)
                Assert.Fail(Content(await execution).ToJsonString());
            await reached;
            var launch = Assert.Single(await harness.Fixture.ReadTranscriptAsync(), entry => entry.Kind == "request" && entry.Command == "launch");
            var payload = JsonNode.Parse(Assert.IsType<string>(launch.Arguments));
            Assert.Equal(directory, (string?)payload?["env"]?["NETCOREDBG_MCP_APP_DIAGNOSTICS_DIR"]);
            Assert.Equal(advertised, (string?)payload?["env"]?["NETCOREDBG_MCP_APP_DIAGNOSTICS_PATH"]);
            Assert.Equal(schema, (string?)payload?["env"]?["NETCOREDBG_MCP_APP_DIAGNOSTICS_SCHEMA"]);
            if (publishFresh) await Write(fresh, independentMarker);
        }
        finally { harness.Fixture.ReleaseThreadsResponse(); }

        var reply = Content(await execution.WaitAsync(deadline.Token));
        var result = Assert.IsType<JsonObject>(reply["data"]);
        Assert.Equal(publishFresh ? "PASS" : "BLOCKED", (string?)result["status"]);
        Assert.Equal(advertised, (string?)result["diagnostic_launch"]?["evidence"]?["path"]);
        Assert.Equal("PASS", (string?)result["cleanup"]?["status"]);
        Assert.Equal(0, (int?)result["cleanup"]?["process_registry_after"]);
        var probe = result["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0];
        if (publishFresh)
        {
            Assert.Equal(fresh, (string?)probe?["value"]?["poll"]?["matched_path"]);
            Assert.Equal(independentMarker, (string?)probe?["value"]?["observations"]?[0]?["value"]?["marker"]);
        }
        else
        {
            Assert.Equal("diagnostic JSON not observed after since cursor", (string?)probe?["reason"]);
            Assert.Null(probe?["value"]?["poll"]?["matched_path"]);
        }
        Assert.Equal("older.json", (string?)probe?["value"]?["poll"]?["since"]?["name"]);
        Assert.Single(await harness.Fixture.ReadTranscriptAsync(), entry => entry.Kind == "request" && entry.Command == "disconnect");
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_DurableBaselineStopCancelsTheUnpublishedLaunch()
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(SuppressLifecycleEvents: true),
            holdLaunchResponse: true);
        harness.EnableLegacyCompat();
        var root = Path.GetDirectoryName(harness.ProgramPath)!;
        harness.SetProjectRoot(root);
        const string owner = "baseline-owner";
        using var deadline = new CancellationTokenSource(ObservationTimeout);
        async Task<JsonObject> Call(string tool, JsonObject args, string id, string mux = owner) =>
            Content(await harness.CallLegacyWithMetaAsync(tool, args, id, mux).WaitAsync(deadline.Token));
        var plan = FileJsonSmokePlan(Path.Combine(root, "must-not-observe.json"), "unused");
        plan["baseline"] = new JsonObject { ["steps"] = new JsonArray(new JsonObject
        {
            ["kind"] = "isolated_profile.launch",
            ["launch"] = new JsonObject { ["program"] = harness.ProgramPath },
        }) };
        plan["cleanup"] = new JsonObject { ["steps"] = new JsonArray(new JsonObject { ["kind"] = "debug.stop" },
            new JsonObject { ["kind"] = "process.registry.assert_empty" }) };
        try
        {
            var admitted = await Call("runtime_smoke_run_plan", new JsonObject { ["plan"] = plan }, "held-admit");
            var runId = Assert.IsType<string>((string?)admitted["data"]?["run_id"]);
            await harness.Fixture.WaitForTranscriptKindAsync("launch-response-gated", deadline.Token);
            using var adapter = Process.GetProcessById(await harness.Fixture.GetProcessIdAsync(deadline.Token));
            JsonObject RunArgs() => new() { ["run_id"] = runId };
            var foreign = await Call("runtime_smoke_stop", RunArgs(), "held-foreign-stop", "other-owner");
            Assert.True((string?)foreign["data"]?["reason"] == "runtime smoke run not found", foreign.ToJsonString());
            var running = await Call("runtime_smoke_get_result", RunArgs(), "held-owner-read");
            Assert.Equal("RUNNING", (string?)running["data"]?["status"]);
            Assert.False(adapter.HasExited);
            var stopped = await Call("runtime_smoke_stop", RunArgs(), "held-owner-stop");
            Assert.Null(stopped["error"]);
            var waitArgs = RunArgs();
            waitArgs["timeout_ms"] = 8000;
            var terminal = await Call("runtime_smoke_wait_for_result", waitArgs, "held-owner-wait");
            Assert.True((bool?)terminal["data"]?["final"], terminal.ToJsonString());
            var final = await Call("runtime_smoke_get_result", RunArgs(), "held-owner-final");
            Assert.Equal("STOPPED", (string?)final["data"]?["lifecycle_status"]);
            Assert.Equal("PASS", (string?)final["data"]?["cleanup"]?["status"]);
            Assert.Equal(0, (int?)final["data"]?["cleanup"]?["process_registry_after"]);
            Assert.True(adapter.HasExited);
            var transcript = await harness.Fixture.ReadTranscriptAsync();
            Assert.Single(transcript, static entry => entry.Kind == "request" && entry.Command == "launch");
            Assert.DoesNotContain(transcript, static entry => entry.Kind == "launch-released");
        }
        finally { harness.Fixture.ReleaseThreadsResponse(); }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task LegacyRuntimeSmoke_BaselineReportsRetainedStartupStageWithoutDeclaredCleanup(bool durable)
    {
        if (!OperatingSystem.IsWindows()) return;
        using var layout = new NativeShimStageTests.Fixture();
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(),
            debuggerPathFactory: _ => layout.DebuggerPath,
            provisioner: _ => throw new InvalidOperationException("The debugger is already staged."),
            diagnostic: text =>
            {
                if (text.StartsWith("Debugger shim stage is owned at ", StringComparison.Ordinal))
                    throw new InvalidOperationException("Controlled failure before session creation.");
            });
        harness.SetProjectRoot(layout.Scratch);
        harness.EnableLegacyCompat();
        string? retained = null;
        layout.OnCleanup(path =>
        {
            retained = path;
            throw new IOException("Controlled stage retention.");
        });
        var plan = FileJsonSmokePlan(Path.Combine(layout.Scratch, "unused.json"), "unused");
        plan["baseline"] = new JsonObject { ["steps"] = new JsonArray(new JsonObject
        {
            ["kind"] = "isolated_profile.launch",
            ["launch"] = new JsonObject { ["program"] = layout.ProgramPath },
        }) };
        async Task<JsonObject> Call(string tool, JsonObject args, string id) =>
            Content(await harness.CallLegacyAsync(tool, args, id).WaitAsync(ObservationTimeout));
        try
        {
            var result = await Call(durable ? "runtime_smoke_run_plan" : "run_runtime_smoke", new JsonObject { ["plan"] = plan }, "retained-baseline");
            if (durable)
            {
                var runId = Assert.IsType<string>((string?)result["data"]?["run_id"]);
                _ = await Call("runtime_smoke_wait_for_result", new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 5000 }, "retained-wait");
                result = await Call("runtime_smoke_get_result", new JsonObject { ["run_id"] = runId }, "retained-result");
            }
            Assert.Equal("INVALID_SETUP", (string?)result["data"]?["status"]);
            Assert.NotNull(retained);
            Assert.True(Directory.Exists(retained));
            Assert.True((string?)result["data"]?["cleanup"]?["status"] == "FAIL", result.ToJsonString());
            var contract = await Call("runtime_smoke_cleanup_contract", new JsonObject(), "retained-contract");
            Assert.Equal("FAIL", (string?)contract["data"]?["status"]);
            Assert.True((bool?)contract["data"]?["contaminated"]);
            Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
        }
        finally { layout.OnCleanup(null); }
        await harness.StopAsync(CancellationToken.None);
        Assert.False(Directory.Exists(retained));
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_DurablePlanBlocksUiActionBeforeRun()
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var path = Path.Combine(Path.GetDirectoryName(harness.ProgramPath)!, "durable-state.json");
        await File.WriteAllTextAsync(path, """{"run_id":"ready"}""");
        var plan = FileJsonSmokePlan(path, "ready");
        plan["cases"]![0]!["transitions"]![0]!["action"] = new JsonObject
        {
            ["kind"] = "ui.invoke",
            ["selector"] = new JsonObject { ["automation_id"] = Guid.NewGuid().ToString("N") },
        };
        var validation = Content(await harness.CallLegacyAsync("runtime_smoke_validate_plan",
            new JsonObject { ["plan"] = plan.DeepClone() }, "durable-unsupported-plan-validation"));
        Assert.Equal("BLOCKED", validation["data"]?["status"]?.GetValue<string>());
        Assert.False(validation["data"]?["can_run"]?.GetValue<bool>());
        var response = Content(await harness.CallLegacyAsync("runtime_smoke_run_plan", new JsonObject { ["plan"] = plan }, "durable-unsupported-plan"));
        Assert.Equal("BLOCKED", response["data"]?["status"]?.GetValue<string>());
        Assert.False(response["data"]?["can_run"]?.GetValue<bool>());
        Assert.Null(response["data"]?["run_id"]);
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
        Assert.Equal("""{"run_id":"ready"}""", await File.ReadAllTextAsync(path));
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_DurableRunIsIsolatedByMuxOwner()
    {
        if (!OperatingSystem.IsWindows()) return;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var path = Path.Combine(Path.GetDirectoryName(harness.ProgramPath)!, "durable-state.json");
        await File.WriteAllTextAsync(path, """{"run_id":"ready"}""");
        var started = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_run_probe",
            new JsonObject { ["probe"] = FileJsonSmokeProbe(path), ["phase"] = "after" }, "mux-smoke-start", "smoke-owner"));
        Assert.Equal("RUNNING", started["data"]?["status"]?.GetValue<string>());
        var runId = Assert.IsType<string>(started["data"]?["run_id"]?.GetValue<string>());
        foreach (var tool in new[] { "runtime_smoke_get_result", "runtime_smoke_stop" })
        {
            var denied = Content(await harness.CallLegacyWithMetaAsync(tool, new JsonObject { ["run_id"] = runId }, "mux-foreign-" + tool, "smoke-other"));
            Assert.True(denied["error"] is not null || denied["data"]?["status"]?.GetValue<string>() is "BLOCKED" or "NOT_FOUND" ||
                (denied["data"]?["status"]?.GetValue<string>() == "FAIL" && denied["data"]?["reason"]?.GetValue<string>() == "runtime smoke run not found"));
            Assert.Null(denied["data"]?["cases"]);
        }
        var waited = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_wait_for_result",
            new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 5000 }, "mux-owner-wait", "smoke-owner").WaitAsync(TimeSpan.FromSeconds(10)));
        Assert.True(waited["data"]?["final"]?.GetValue<bool>());
        Assert.Equal("PASS", waited["data"]?["status"]?.GetValue<string>());
        var ownerResult = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_get_result",
            new JsonObject { ["run_id"] = runId }, "mux-owner-result", "smoke-owner"));
        Assert.Equal("ready", ownerResult["data"]?["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0]?["value"]?.GetValue<string>());
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    [Theory]
    [InlineData("budgets", "false")]
    [InlineData("name", "42")]
    [InlineData("phase", "false")]
    [InlineData("debug_preflight", "\"yes\"")]
    [InlineData("tracepoint_guard", "[]")]
    public async Task LegacyRuntimeSmokeProbe_InvalidOptionTypesCannotStart(string key, string json)
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var path = Path.Combine(Path.GetDirectoryName(harness.ProgramPath)!, "durable-state.json");
        var arguments = new JsonObject { ["probe"] = FileJsonSmokeProbe(path), [key] = JsonNode.Parse(json) };
        foreach (var tool in new[] { "runtime_smoke_validate_probe", "runtime_smoke_run_probe" })
        {
            var response = Content(await harness.CallLegacyAsync(tool, arguments.DeepClone().AsObject(), "smoke-invalid-" + key + tool));
            Assert.Equal("INVALID_SETUP", response["data"]?["status"]?.GetValue<string>());
            Assert.False(response["data"]?["can_run"]?.GetValue<bool>());
            Assert.False(response["data"]?["run_created"]?.GetValue<bool>());
            Assert.Null(response["data"]?["run_id"]);
        }
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_StartProvidesBoundedEvidenceAndPagedEvents()
    {
        if (!OperatingSystem.IsWindows()) return;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var path = Path.Combine(Path.GetDirectoryName(harness.ProgramPath)!, "events-state.json");
        await File.WriteAllTextAsync(path, """{"run_id":"ready"}""");
        var started = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_start",
            new JsonObject { ["plan"] = FileJsonSmokePlan(path, "ready") }, "events-start", "events-owner"));
        Assert.Equal("RUNNING", started["data"]?["status"]?.GetValue<string>());
        var runId = Assert.IsType<string>(started["data"]?["run_id"]?.GetValue<string>());
        var waited = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_wait_for_result",
            new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 5000 }, "events-wait", "events-owner").WaitAsync(TimeSpan.FromSeconds(10)));
        Assert.True(waited["data"]?["final"]?.GetValue<bool>());
        Assert.Equal("PASS", waited["data"]?["status"]?.GetValue<string>());

        var bundle = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_evidence_bundle",
            new JsonObject { ["run_id"] = runId, ["event_limit"] = 1 }, "events-bundle", "events-owner"));
        Assert.Null(bundle["error"]);
        Assert.True(bundle["data"]?["final"]?.GetValue<bool>());
        Assert.Equal("PASS", bundle["data"]?["status"]?.GetValue<string>());
        Assert.Equal("PASS", bundle["data"]?["result"]?["status"]?.GetValue<string>());
        Assert.Equal(0, bundle["data"]?["result"]?["action_count"]?.GetValue<int>());
        Assert.NotEmpty(Assert.IsType<JsonArray>(bundle["data"]?["evidence_refs"]));
        Assert.True(Assert.IsType<JsonArray>(bundle["data"]?["events"]).Count <= 1);
        Assert.True(System.Text.Encoding.UTF8.GetByteCount(bundle["data"]!.ToJsonString()) <= 256 * 1024);

        var first = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_tail_events",
            new JsonObject { ["run_id"] = runId, ["after_cursor"] = 0, ["limit"] = 1 }, "events-first", "events-owner"));
        var firstEvent = Assert.IsType<JsonObject>(Assert.Single(Assert.IsType<JsonArray>(first["data"]?["events"])));
        Assert.Equal("started", firstEvent["kind"]?.GetValue<string>());
        Assert.False(firstEvent.ContainsKey("result_compact"));
        var firstCursor = firstEvent["cursor"]!.GetValue<int>();
        var highWater = first["data"]!["next_cursor"]!.GetValue<int>();
        Assert.True(highWater > firstCursor);
        var second = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_tail_events",
            new JsonObject { ["run_id"] = runId, ["after_cursor"] = firstCursor, ["limit"] = 1 }, "events-second", "events-owner"));
        var secondEvent = Assert.IsType<JsonObject>(Assert.Single(Assert.IsType<JsonArray>(second["data"]?["events"])));
        Assert.Equal("completed", secondEvent["kind"]?.GetValue<string>());
        Assert.Equal(highWater, secondEvent["cursor"]?.GetValue<int>());
        var summary = Assert.IsType<JsonObject>(secondEvent["result_compact"]);
        Assert.Equal("PASS", (string?)summary["status"]);
        Assert.Equal(1, (int?)summary["case_count"]);
        Assert.Equal("state-only", (string?)summary["evidence_refs"]?[0]?["case_id"]);
        Assert.False(summary.ContainsKey("cases"));
        Assert.True(JsonNode.DeepEquals(summary, waited["data"]?["events"]?[1]?["result_compact"]));
        Assert.True(JsonNode.DeepEquals(summary, bundle["data"]?["result"]?["compact"]));

        var mark = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_mark_event_cursor",
            new JsonObject { ["run_id"] = runId }, "events-mark", "events-owner"));
        var cursor = Assert.IsType<JsonObject>(mark["data"]?["cursor"]);
        Assert.Equal(runId, cursor["run_id"]?.GetValue<string>());
        var atMark = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_get_event_delta",
            new JsonObject { ["cursor"] = cursor.DeepClone(), ["event_limit"] = 1 }, "events-at-mark", "events-owner"));
        Assert.Null(atMark["error"]);
        Assert.Empty(Assert.IsType<JsonArray>(atMark["data"]?["events"]));
        var zeroCursor = cursor.DeepClone().AsObject();
        zeroCursor["after_cursor"] = 0;
        var zero = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_get_event_delta",
            new JsonObject { ["cursor"] = zeroCursor, ["event_limit"] = 0 }, "events-zero-limit", "events-owner"));
        Assert.Empty(Assert.IsType<JsonArray>(zero["data"]?["events"]));
        Assert.Equal(highWater, zero["data"]?["cursor"]?["after_cursor"]?.GetValue<int>());
        var reset = cursor.DeepClone().AsObject();
        reset["after_cursor"] = 0;
        var delta1 = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_get_event_delta",
            new JsonObject { ["cursor"] = reset, ["event_limit"] = 1 }, "events-delta-first", "events-owner"));
        var deltaEvent1 = Assert.IsType<JsonObject>(Assert.Single(Assert.IsType<JsonArray>(delta1["data"]?["events"])));
        Assert.Equal("started", deltaEvent1["kind"]?.GetValue<string>());
        var next = Assert.IsType<JsonObject>(delta1["data"]?["cursor"]);
        Assert.Equal(deltaEvent1["cursor"]?.GetValue<int>(), next["after_cursor"]?.GetValue<int>());
        var delta2 = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_get_event_delta",
            new JsonObject { ["cursor"] = next.DeepClone(), ["event_limit"] = 1 }, "events-delta-second", "events-owner"));
        var deltaEvent2 = Assert.IsType<JsonObject>(Assert.Single(Assert.IsType<JsonArray>(delta2["data"]?["events"])));
        Assert.Equal("completed", deltaEvent2["kind"]?.GetValue<string>());
        Assert.True(JsonNode.DeepEquals(summary, deltaEvent2["result_compact"]));
        Assert.Equal(deltaEvent2["cursor"]?.GetValue<int>(), delta2["data"]?["cursor"]?["after_cursor"]?.GetValue<int>());
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    [Theory]
    [InlineData("sources")]
    [InlineData("sources-agent")]
    public async Task LegacyRuntimeSmoke_InvalidSourceCursorIsRejected(string unsupported)
    {
        if (!OperatingSystem.IsWindows()) return;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var path = Path.Combine(Path.GetDirectoryName(harness.ProgramPath)!, "events-state.json");
        await File.WriteAllTextAsync(path, """{"run_id":"ready"}""");
        var started = Content(await harness.CallLegacyAsync("runtime_smoke_start",
            new JsonObject { ["plan"] = FileJsonSmokePlan(path, "ready") }, "unsupported-events-start"));
        var runId = Assert.IsType<string>(started["data"]?["run_id"]?.GetValue<string>());
        var waited = Content(await harness.CallLegacyAsync("runtime_smoke_wait_for_result",
            new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 5000 }, "unsupported-events-wait").WaitAsync(TimeSpan.FromSeconds(10)));
        Assert.True(waited["data"]?["final"]?.GetValue<bool>());
        var cursor = new JsonObject { ["run_id"] = runId, ["after_cursor"] = 0 };
        cursor["sources"] = new JsonObject { ["debug_output"] = new JsonObject { ["after_sequence"] = 0 } };
        var arguments = new JsonObject { ["cursor"] = cursor, ["agent_mode"] = unsupported == "sources-agent" };
        var response = Content(await harness.CallLegacyAsync("runtime_smoke_get_event_delta", arguments, "unsupported-events"));
        Assert.Contains(response["data"]?["status"]?.GetValue<string>(), new[] { "BLOCKED", "INVALID_SETUP" });
        Assert.Null(response["data"]?["events"]);
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_CleanupRequiresDrainAndRejectsForeignOwner()
    {
        if (!OperatingSystem.IsWindows()) return;
        var entered = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var release = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        async Task<JsonObject> Run(JsonObject _, CancellationToken token)
        {
            entered.TrySetResult(true);
            await release.Task;
            token.ThrowIfCancellationRequested();
            return new JsonObject { ["status"] = "PASS", ["cleanup"] = new JsonObject { ["status"] = "PASS", ["attempted"] = new JsonArray(), ["failures"] = new JsonArray() } };
        }
        var (runs, _) = ControlledSmokeRuns(Run);
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        harness.ReplaceSmokeRuns(runs);
        var path = Path.Combine(Path.GetDirectoryName(harness.ProgramPath)!, "events-state.json");
        await File.WriteAllTextAsync(path, """{"run_id":"ready"}""");
        var started = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_start",
            new JsonObject { ["plan"] = FileJsonSmokePlan(path, "ready") }, "cleanup-start", "cleanup-owner"));
        var runId = Assert.IsType<string>(started["data"]?["run_id"]?.GetValue<string>());
        try
        {
            await entered.Task.WaitAsync(ObservationTimeout);
            foreach (var tool in new[] { "runtime_smoke_evidence_bundle", "runtime_smoke_tail_events", "runtime_smoke_mark_event_cursor", "runtime_smoke_cleanup_contract" })
            {
                var arguments = tool == "runtime_smoke_cleanup_contract" ? new JsonObject() : new JsonObject { ["run_id"] = runId };
                var denied = Content(await harness.CallLegacyWithMetaAsync(tool, arguments, "foreign-" + tool, "cleanup-other"));
                Assert.True(denied["error"] is not null || denied["data"]?["status"]?.GetValue<string>() is "BLOCKED" or "NOT_FOUND" ||
                    (denied["data"]?["status"]?.GetValue<string>() == "FAIL" && denied["data"]?["reason"]?.GetValue<string>() == "runtime smoke run not found"));
                if (denied["data"]?["events"] is JsonArray deniedEvents) Assert.Empty(deniedEvents);
                else Assert.Null(denied["data"]?["events"]);
                Assert.Null(denied["data"]?["result"]);
            }
            var mark = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_mark_event_cursor",
                new JsonObject { ["run_id"] = runId }, "cleanup-owner-mark", "cleanup-owner"));
            var ownerCursor = Assert.IsType<JsonObject>(mark["data"]?["cursor"]);
            ownerCursor["after_cursor"] = 0;
            var foreignDelta = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_get_event_delta",
                new JsonObject { ["cursor"] = ownerCursor.DeepClone() }, "cleanup-foreign-delta", "cleanup-other"));
            Assert.True(foreignDelta["error"] is not null || foreignDelta["data"]?["status"]?.GetValue<string>() is "BLOCKED" or "NOT_FOUND" ||
                (foreignDelta["data"]?["status"]?.GetValue<string>() == "FAIL" && foreignDelta["data"]?["reason"]?.GetValue<string>() == "runtime smoke run not found"));
            if (foreignDelta["data"]?["events"] is JsonArray foreignEvents) Assert.Empty(foreignEvents);
            else Assert.Null(foreignDelta["data"]?["events"]);
            var active = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_cleanup_contract", new JsonObject(), "cleanup-active", "cleanup-owner"));
            Assert.Equal("BLOCKED", active["data"]?["status"]?.GetValue<string>());
            var stillRunning = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_get_result", new JsonObject { ["run_id"] = runId }, "cleanup-still-running", "cleanup-owner"));
            Assert.Equal("RUNNING", stillRunning["data"]?["status"]?.GetValue<string>());
        }
        finally { release.TrySetResult(true); }
        var drained = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_wait_for_result",
            new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 5000 }, "cleanup-drained", "cleanup-owner").WaitAsync(TimeSpan.FromSeconds(10)));
        Assert.True(drained["data"]?["final"]?.GetValue<bool>());
        var clean = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_cleanup_contract", new JsonObject(), "cleanup-after-drain", "cleanup-owner"));
        Assert.Equal("PASS", clean["data"]?["status"]?.GetValue<string>());
        Assert.Equal("PASS", clean["data"]?["cleanup_contract"]?["status"]?.GetValue<string>());
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_UnexpectedRunnerFailureDoesNotClaimCleanOrAllowNewRun()
    {
        if (!OperatingSystem.IsWindows()) return;
        var entered = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var release = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        async Task<JsonObject> Run(JsonObject _, CancellationToken token)
        {
            entered.TrySetResult(true);
            await release.Task;
            throw new InvalidOperationException("controlled runner failure before cleanup confirmation");
        }
        var (runs, _) = ControlledSmokeRuns(Run);
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        harness.ReplaceSmokeRuns(runs);
        var path = Path.Combine(Path.GetDirectoryName(harness.ProgramPath)!, "failed-run-state.json");
        await File.WriteAllTextAsync(path, """{"run_id":"ready"}""");
        var started = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_start",
            new JsonObject { ["plan"] = FileJsonSmokePlan(path, "ready") }, "failed-run-start", "failure-owner"));
        var runId = Assert.IsType<string>(started["data"]?["run_id"]?.GetValue<string>());
        try { await entered.Task.WaitAsync(ObservationTimeout); }
        finally { release.TrySetResult(true); }
        var finished = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_wait_for_result",
            new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 5000 }, "failed-run-wait", "failure-owner").WaitAsync(TimeSpan.FromSeconds(10)));
        Assert.True(finished["data"]?["final"]?.GetValue<bool>());
        Assert.NotEqual("PASS", finished["data"]?["status"]?.GetValue<string>());
        var cleanup = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_cleanup_contract", new JsonObject(), "failed-run-cleanup", "failure-owner"));
        Assert.NotEqual("PASS", cleanup["data"]?["status"]?.GetValue<string>());
        Assert.NotEqual("PASS", cleanup["data"]?["cleanup_contract"]?["status"]?.GetValue<string>());
        var next = Content(await harness.CallLegacyWithMetaAsync("runtime_smoke_start",
            new JsonObject { ["plan"] = FileJsonSmokePlan(path, "ready") }, "failed-run-restart", "failure-owner"));
        Assert.Equal("BLOCKED", next["data"]?["status"]?.GetValue<string>());
        Assert.Null(next["data"]?["run_id"]);
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_RejectedRestartDoesNotCancelRun()
    {
        if (!OperatingSystem.IsWindows()) return;
        var entered = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var cancelled = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var release = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        async Task<JsonObject> Run(JsonObject _, CancellationToken token)
        {
            using var registration = token.Register(() => cancelled.TrySetResult(true));
            entered.TrySetResult(true);
            await release.Task;
            token.ThrowIfCancellationRequested();
            return new JsonObject { ["status"] = "PASS" };
        }
        var (runs, _) = ControlledSmokeRuns(Run);
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        harness.ReplaceSmokeRuns(runs);
        var path = Path.Combine(Path.GetDirectoryName(harness.ProgramPath)!, "durable-state.json");
        var started = Content(await harness.CallLegacyAsync("runtime_smoke_run_plan", new JsonObject { ["plan"] = FileJsonSmokePlan(path, "ready") }, "restart-smoke-start"));
        var runId = Assert.IsType<string>(started["data"]?["run_id"]?.GetValue<string>());
        try
        {
            await entered.Task.WaitAsync(ObservationTimeout);
            var rejected = Content(await harness.CallLegacyAsync("restart_debug", new JsonObject { ["rebuild"] = "invalid" }, "restart-invalid").WaitAsync(TimeSpan.FromSeconds(10)));
            Assert.Equal("Invalid rebuild.", rejected["error"]?.GetValue<string>());
            Assert.False(cancelled.Task.IsCompleted);
            var current = Content(await harness.CallLegacyAsync("runtime_smoke_get_result", new JsonObject { ["run_id"] = runId }, "restart-smoke-current"));
            Assert.Equal("RUNNING", current["data"]?["status"]?.GetValue<string>());
        }
        finally { release.TrySetResult(true); }
        var finished = Content(await harness.CallLegacyAsync("runtime_smoke_wait_for_result", new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 5000 }, "restart-smoke-finished"));
        Assert.Equal("PASS", finished["data"]?["status"]?.GetValue<string>());
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_DebugStopReportsUndrainedRun()
    {
        if (!OperatingSystem.IsWindows()) return;
        var entered = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var cancelled = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var release = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        async Task<JsonObject> Run(JsonObject _, CancellationToken token)
        {
            using var registration = token.Register(() => cancelled.TrySetResult(true));
            entered.TrySetResult(true);
            await release.Task;
            token.ThrowIfCancellationRequested();
            return new JsonObject { ["status"] = "PASS" };
        }
        var (runs, _) = ControlledSmokeRuns(Run);
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        harness.ReplaceSmokeRuns(runs);
        var path = Path.Combine(Path.GetDirectoryName(harness.ProgramPath)!, "durable-state.json");
        var started = Content(await harness.CallLegacyAsync("runtime_smoke_run_plan", new JsonObject { ["plan"] = FileJsonSmokePlan(path, "ready") }, "stop-smoke-start"));
        var runId = Assert.IsType<string>(started["data"]?["run_id"]?.GetValue<string>());
        try
        {
            await entered.Task.WaitAsync(ObservationTimeout);
            var stopped = Content(await harness.CallLegacyAsync("stop_debug", new JsonObject(), "stop-debug-pending").WaitAsync(TimeSpan.FromSeconds(10)));
            Assert.True(cancelled.Task.IsCompleted);
            Assert.Contains("runtime smoke is still draining", stopped["error"]?.GetValue<string>());
            Assert.Equal("idle", stopped["state"]?.GetValue<string>());
            var current = Content(await harness.CallLegacyAsync("runtime_smoke_get_result", new JsonObject { ["run_id"] = runId }, "stop-smoke-current"));
            Assert.False(current["data"]?["final"]?.GetValue<bool>());
        }
        finally { release.TrySetResult(true); }
        var finished = Content(await harness.CallLegacyAsync("runtime_smoke_wait_for_result", new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 5000 }, "stop-smoke-finished"));
        Assert.Equal("IMPASSE", finished["data"]?["status"]?.GetValue<string>());
        var retried = Content(await harness.CallLegacyAsync("stop_debug", new JsonObject(), "stop-debug-drained"));
        Assert.True(retried["data"]?["success"]?.GetValue<bool>());
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_PublicStopLeavesOwnedCleanupToPendingPlan()
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        const string owner = "pending-cleanup-owner";
        var entered = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var release = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        object? effect = null;
        MethodInfo? execute = null;
        async Task<JsonObject> Run(JsonObject plan, CancellationToken token)
        {
            entered.TrySetResult();
            await release.Task;
            return await Assert.IsAssignableFrom<Task<JsonObject>>(execute!.Invoke(null, [plan, token, null, effect]));
        }
        var (runs, type) = ControlledSmokeRuns(Run);
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(LifecycleMode: "all-stop"));
        harness.EnableLegacyCompat();
        harness.ReplaceSmokeRuns(runs);
        async Task<JsonObject> Call(string tool, JsonObject args, string id) =>
            Content(await harness.CallLegacyWithMetaAsync(tool, args, id, owner).WaitAsync(TimeSpan.FromSeconds(15)));
        var launched = await Call("start_debug", new JsonObject
        {
            ["program"] = harness.ProgramPath, ["pre_build"] = false, ["stop_at_entry"] = true,
        }, "pending-cleanup-launch");
        Assert.True((bool?)launched["data"]?["success"], launched.ToJsonString());
        using (var observation = new CancellationTokenSource(ObservationTimeout))
            await harness.Fixture.WaitForEventAsync("stopped", observation.Token);
        var plan = JsonNode.Parse("""
            {"schema":"netcoredbg.runtime_smoke.v2","cases":[{"id":"held","transitions":[{"action":{"kind":"noop"}}]}],
             "cleanup":{"steps":[{"kind":"debug.stop"},{"kind":"process.registry.assert_empty"}]}}
            """)!.AsObject();
        effect = harness.CaptureSmokeEffect(plan, owner, "pending-cleanup-start");
        execute = type.Assembly.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyRuntimeSmokeFileRunner", throwOnError: true)!
            .GetMethods(BindingFlags.Static | BindingFlags.NonPublic).Single(method => method.Name == "RunAsync" && method.GetParameters().Length == 4);
        var start = Assert.IsType<JsonObject>(type.GetMethod("StartWithRunner", BindingFlags.Instance | BindingFlags.NonPublic)!
            .Invoke(runs, [plan, owner, (Func<JsonObject, CancellationToken, Task<JsonObject>>)Run, effect]));
        string runId = Assert.IsType<string>((string?)start["run_id"]);
        try
        {
            await entered.Task.WaitAsync(ObservationTimeout);
            var pending = await Call("stop_debug", new JsonObject(), "pending-cleanup-public-stop");
            Assert.Contains("debugger stop was not attempted", (string?)pending["error"]);
            Assert.DoesNotContain(await harness.Fixture.ReadTranscriptAsync(), item => item.Kind == "request" && item.Command == "disconnect");
            var live = await Call("cleanup_processes", new JsonObject(), "pending-cleanup-still-live");
            Assert.True((int?)live["data"]?["alive"] > 0, live.ToJsonString());
        }
        finally { release.TrySetResult(); }
        _ = await Call("runtime_smoke_wait_for_result", new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 5000 }, "pending-cleanup-wait");
        var final = await Call("runtime_smoke_get_result", new JsonObject { ["run_id"] = runId }, "pending-cleanup-result");
        Assert.Equal("STOPPED", (string?)final["data"]?["lifecycle_status"]);
        Assert.Equal("PASS", (string?)final["data"]?["cleanup"]?["status"]);
        Assert.Equal(0, (int?)final["data"]?["cleanup"]?["process_registry_after"]);
        Assert.Single(await harness.Fixture.ReadTranscriptAsync(), item => item.Kind == "request" && item.Command == "disconnect");
        var again = await Call("run_runtime_smoke", new JsonObject { ["plan"] = plan }, "pending-cleanup-next-run");
        Assert.Equal("PASS", (string?)again["data"]?["status"]);
        Assert.Single(await harness.Fixture.ReadTranscriptAsync(), item => item.Kind == "request" && item.Command == "disconnect");
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_V1StopBeforeFirstStepRestoresDeclaredFixtureExactlyOnce()
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        const string owner = "v1-stopped-restore-owner";
        const string startId = "v1-stopped-restore-start";
        var entered = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var cancelled = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var release = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        harness.EnableLegacyCompat();
        var root = Path.GetDirectoryName(harness.ProgramPath)!;
        harness.SetProjectRoot(root);
        var baseline = Path.Combine(root, "restore-baseline.txt");
        var destination = Path.Combine(root, "restore-target.txt");
        var stepTarget = Path.Combine(root, "first-step-target.txt");
        var originalBytes = "mutated fixture before stop"u8.ToArray();
        var expectedBytes = "restored fixture"u8.ToArray();
        var stepBytes = "first step did not run"u8.ToArray();
        await File.WriteAllBytesAsync(baseline, expectedBytes);
        await File.WriteAllBytesAsync(destination, originalBytes);
        await File.WriteAllBytesAsync(stepTarget, stepBytes);
        var plan = new JsonObject
        {
            ["schema"] = "netcoredbg.runtime_smoke.v1",
            ["steps"] = new JsonArray(new JsonObject
            {
                ["op"] = "fixture.restore",
                ["path"] = stepTarget,
                ["baseline_text"] = "first step ran",
            }),
            ["cleanup"] = new JsonObject
            {
                ["restore_files"] = new JsonArray(new JsonObject { ["path"] = destination, ["baseline_file"] = baseline }),
                ["reset_runtime_smoke"] = false,
            },
        };
        var validation = await Call("runtime_smoke_validate_plan", new JsonObject { ["plan"] = plan }, "v1-stopped-restore-validate");
        Assert.True((bool?)validation["data"]?["can_run"], validation.ToJsonString());
        Assert.Equal("idle", (string?)validation["state"]);
        var effect = harness.CaptureSmokeEffect(plan, owner, startId, root);
        var execute = effect.GetType().Assembly.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyRuntimeSmokeFileRunner", throwOnError: true)!
            .GetMethods(BindingFlags.Static | BindingFlags.NonPublic).Single(method => method.Name == "RunAsync" && method.GetParameters().Length == 4);
        var (runs, type) = ControlledSmokeRuns(Run);
        harness.ReplaceSmokeRuns(runs);
        Task<JsonObject> stopping;
        string runId;
        try
        {
            var started = Assert.IsType<JsonObject>(type.GetMethod("StartWithRunner", BindingFlags.Instance | BindingFlags.NonPublic)!
                .Invoke(runs, [plan, owner, (Func<JsonObject, CancellationToken, Task<JsonObject>>)Run, effect]));
            Assert.Equal("RUNNING", (string?)started["status"]);
            runId = Assert.IsType<string>((string?)started["run_id"]);
            await entered.Task.WaitAsync(ObservationTimeout);
            Assert.Equal(originalBytes, await File.ReadAllBytesAsync(destination));
            stopping = Call("runtime_smoke_stop", new JsonObject { ["run_id"] = runId }, "v1-stopped-restore-stop");
            await cancelled.Task.WaitAsync(ObservationTimeout);
        }
        finally { release.TrySetResult(); }
        var stopped = await stopping;
        Assert.Equal("idle", (string?)stopped["state"]);
        var final = Assert.IsType<JsonObject>(stopped["data"]);
        Assert.Equal(runId, (string?)final["run_id"]);
        Assert.True((bool?)final["final"], stopped.ToJsonString());
        Assert.Equal("STOPPED", (string?)final["lifecycle_status"]);
        Assert.Equal("IMPASSE", (string?)final["status"]);
        Assert.Equal(0, (int?)final["action_count"]);
        Assert.Empty(Assert.IsType<JsonArray>(final["completed_steps"]));
        var cleanup = Assert.IsType<JsonObject>(final["cleanup"]);
        Assert.Equal(new[] { $"restore_file:{destination}" }, cleanup["attempted"]?.Deserialize<string[]>());
        Assert.Equal("PASS", (string?)cleanup["status"]);
        var restored = Assert.Single(Assert.IsType<JsonArray>(cleanup["restored_files"]));
        Assert.Equal(destination, (string?)restored?["path"]);
        Assert.Equal(expectedBytes, await File.ReadAllBytesAsync(destination));
        Assert.Equal(stepBytes, await File.ReadAllBytesAsync(stepTarget));
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());

        async Task<JsonObject> Run(JsonObject admitted, CancellationToken token)
        {
            using var registration = token.Register(() => cancelled.TrySetResult());
            entered.TrySetResult();
            await release.Task;
            return await Assert.IsAssignableFrom<Task<JsonObject>>(execute.Invoke(null, [admitted, token, null, effect]));
        }

        async Task<JsonObject> Call(string tool, JsonObject arguments, string id) =>
            Content(await harness.CallLegacyWithMetaAsync(tool, arguments, id, owner).WaitAsync(TimeSpan.FromSeconds(15)));
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_StoppedRunWaitsForActualDrain()
    {
        var entered = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var cancelled = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var release = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        async Task<JsonObject> Run(JsonObject _, CancellationToken token)
        {
            entered.TrySetResult(true);
            try { await Task.Delay(Timeout.InfiniteTimeSpan, token); }
            catch (OperationCanceledException) { cancelled.TrySetResult(true); await release.Task; throw; }
            return new JsonObject { ["status"] = "PASS" };
        }
        var (registry, type) = ControlledSmokeRuns(Run);
        var start = Assert.IsType<JsonObject>(type.GetMethod("Start")!.Invoke(registry, [new JsonObject(), "owner"]));
        var runId = Assert.IsType<string>(start["run_id"]?.GetValue<string>());
        await entered.Task.WaitAsync(ObservationTimeout);
        using var waitCancellation = new CancellationTokenSource();
        var wait = Assert.IsAssignableFrom<Task<JsonObject>>(type.GetMethod("WaitForResultAsync")!.Invoke(registry,
            [runId, "owner", 5000, 100, 0, 50, waitCancellation.Token]));
        waitCancellation.Cancel();
        await Assert.ThrowsAnyAsync<OperationCanceledException>(async () => await wait);
        var running = Assert.IsType<JsonObject>(type.GetMethod("GetResult")!.Invoke(registry, [runId, "owner"]));
        Assert.Equal("RUNNING", running["status"]?.GetValue<string>());
        var stop = Assert.IsAssignableFrom<Task<JsonObject>>(type.GetMethod("StopAsync")!.Invoke(registry, [runId, "owner", CancellationToken.None]));
        try
        {
            await cancelled.Task.WaitAsync(ObservationTimeout);
            Assert.False(stop.IsCompleted);
            var stopping = Assert.IsType<JsonObject>(type.GetMethod("GetResult")!.Invoke(registry, [runId, "owner"]));
            Assert.Equal("STOPPING", stopping["status"]?.GetValue<string>());
            Assert.False(stopping["final"]?.GetValue<bool>());
            var overlapping = Assert.IsType<JsonObject>(type.GetMethod("Start")!.Invoke(registry, [new JsonObject(), "other"]));
            Assert.Equal("BLOCKED", overlapping["status"]?.GetValue<string>());
            Assert.Null(overlapping["active_run_id"]);
        }
        finally { release.TrySetResult(true); }
        var final = await stop.WaitAsync(ObservationTimeout);
        Assert.Equal("IMPASSE", final["status"]?.GetValue<string>());
        Assert.Equal("STOPPED", final["lifecycle_status"]?.GetValue<string>());
        Assert.True(final["final"]?.GetValue<bool>());
        Assert.Equal("PASS", final["cleanup"]?["status"]?.GetValue<string>());
        await Assert.IsAssignableFrom<Task>(type.GetMethod("CloseAsync")!.Invoke(registry, [CancellationToken.None]));
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_HostCloseWaitsForActualDrain()
    {
        var entered = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var cancelled = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var release = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        async Task<JsonObject> Run(JsonObject _, CancellationToken token)
        {
            entered.TrySetResult(true);
            try { await Task.Delay(Timeout.InfiniteTimeSpan, token); }
            catch (OperationCanceledException) { cancelled.TrySetResult(true); await release.Task; throw; }
            return new JsonObject { ["status"] = "PASS" };
        }
        var (registry, type) = ControlledSmokeRuns(Run);
        _ = type.GetMethod("Start")!.Invoke(registry, [new JsonObject(), "owner"]);
        await entered.Task.WaitAsync(ObservationTimeout);
        var close = Assert.IsAssignableFrom<Task>(type.GetMethod("CloseAsync")!.Invoke(registry, [CancellationToken.None]));
        try
        {
            await cancelled.Task.WaitAsync(ObservationTimeout);
            Assert.False(close.IsCompleted);
        }
        finally { release.TrySetResult(true); }
        await close.WaitAsync(ObservationTimeout);
        var refused = Assert.IsType<JsonObject>(type.GetMethod("Start")!.Invoke(registry, [new JsonObject(), "owner"]));
        Assert.Equal("BLOCKED", refused["status"]?.GetValue<string>());
    }

    private static (object Registry, Type Type) ControlledSmokeRuns(Func<JsonObject, CancellationToken, Task<JsonObject>> runner)
    {
        var assemblyPath = TestOutputPathResolver.ResolveManagedAssembly(
            RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless");
        var assembly = AssemblyLoadContext.Default.LoadFromAssemblyPath(assemblyPath);
        var type = assembly.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyRuntimeSmokeRuns", throwOnError: true)!;
        var ownership = assembly.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.LinuxFileObservationOwnership", throwOnError: true)!;
        var constructor = type.GetConstructor(BindingFlags.Instance | BindingFlags.NonPublic, null,
            [typeof(Func<JsonObject, CancellationToken, Task<JsonObject>>), ownership], null);
        Assert.NotNull(constructor);
        return (constructor.Invoke([runner, Activator.CreateInstance(ownership, nonPublic: true)]), type);
    }

    private static JsonObject FileJsonSmokeProbe(string path) => new()
    {
        ["kind"] = "file.json",
        ["name"] = "run_id",
        ["path"] = path,
        ["jsonpath"] = "$.run_id",
        ["expected"] = "ready",
    };

    [Fact]
    public void LegacyRuntimeSmokeValidation_UsesPairArgumentsAfterShapeError()
    {
        var assemblyPath = TestOutputPathResolver.ResolveManagedAssembly(
            RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless");
        var assembly = AssemblyLoadContext.Default.LoadFromAssemblyPath(assemblyPath);
        var type = assembly.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyRuntimeSmokeValidation", throwOnError: true)!;
        var validate = type.GetMethod("Validate", BindingFlags.Static | BindingFlags.NonPublic)!;
        var plan = JsonNode.Parse("""{"schema":"netcoredbg.runtime_smoke.v1","steps":[{"op":"ui.invoke","args":[["selector",{"automation_id":"x"}]]}]}""");
        var result = Assert.IsType<JsonObject>(validate.Invoke(null, [plan]));
        var error = Assert.Single(Assert.IsType<JsonArray>(result["validation_errors"]));
        Assert.Equal("steps[0].args must be an object", error?.GetValue<string>());
    }

    [Fact]
    public void LegacyRuntimeSmokeValidation_ReportsConfiguredNumericLimits()
    {
        var previousEntries = Environment.GetEnvironmentVariable("NETCOREDBG_MAX_TRACE_ENTRIES");
        var previousInterval = Environment.GetEnvironmentVariable("NETCOREDBG_RATE_LIMIT_INTERVAL");
        try
        {
            Environment.SetEnvironmentVariable("NETCOREDBG_MAX_TRACE_ENTRIES", "10_000");
            Environment.SetEnvironmentVariable("NETCOREDBG_RATE_LIMIT_INTERVAL", "1_0");
            var assemblyPath = TestOutputPathResolver.ResolveManagedAssembly(
                RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless");
            var assembly = AssemblyLoadContext.Default.LoadFromAssemblyPath(assemblyPath);
            var type = assembly.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyRuntimeSmokeValidation", throwOnError: true)!;
            var validate = type.GetMethod("Validate", BindingFlags.Static | BindingFlags.NonPublic)!;
            var result = Assert.IsType<JsonObject>(validate.Invoke(null, [new JsonObject()]));
            var limits = result["evidence_contract"]?["diagnostics"]?["tracepoint_guardrail"]?["runtime_limits"];
            Assert.Equal(10000, limits?["max_trace_entries"]?.GetValue<int>());
            Assert.Equal(10.0, limits?["rate_limit_interval_seconds"]?.GetValue<double>());
        }
        finally
        {
            Environment.SetEnvironmentVariable("NETCOREDBG_MAX_TRACE_ENTRIES", previousEntries);
            Environment.SetEnvironmentVariable("NETCOREDBG_RATE_LIMIT_INTERVAL", previousInterval);
        }
    }

    [Theory]
    [InlineData("NETCOREDBG_MAX_TRACE_ENTRIES")]
    [InlineData("NETCOREDBG_RATE_LIMIT_INTERVAL")]
    public void LegacyRuntimeSmokeValidation_RejectsControlSeparatorsInNumericSettings(string name)
    {
        var previous = Environment.GetEnvironmentVariable(name);
        try
        {
            Environment.SetEnvironmentVariable(name, "\u001c1000");
            var assemblyPath = TestOutputPathResolver.ResolveManagedAssembly(
                RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless");
            var assembly = AssemblyLoadContext.Default.LoadFromAssemblyPath(assemblyPath);
            var type = assembly.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyRuntimeSmokeValidation", throwOnError: true)!;
            var validate = type.GetMethod("Validate", BindingFlags.Static | BindingFlags.NonPublic)!;
            var exception = Assert.Throws<TargetInvocationException>(() => validate.Invoke(null, [new JsonObject()]));
            Assert.IsType<FormatException>(exception.InnerException);
        }
        finally { Environment.SetEnvironmentVariable(name, previous); }
    }

    [Fact]
    public void LegacyRuntimeSmokeV2_GeneratedGridRetainsRequestedAssertion()
    {
        var assemblyPath = TestOutputPathResolver.ResolveManagedAssembly(
            RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless");
        var assembly = AssemblyLoadContext.Default.LoadFromAssemblyPath(assemblyPath);
        var type = assembly.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyRuntimeSmokeV2", throwOnError: true)!;
        var generate = type.GetMethod("Generate", BindingFlags.Static | BindingFlags.NonPublic)!;
        var plan = JsonNode.Parse("""{"schema":"netcoredbg.runtime_smoke.v2","generate":{"template":"setting-ab-row-effect","matrix":[{"id":"media_enabled","control":"mediaToggle","setting_expression":"Settings.MediaEnabled","value":true,"row_index":750,"grid":"mediaGrid","row_expected":{"Title":"Clip 750","Enabled":true},"columns":"Title","realize":true}]}}""")!.AsObject();
        var errors = new List<string>();
        var cases = Assert.IsAssignableFrom<IReadOnlyList<JsonObject>>(generate.Invoke(null, [plan, errors]));
        Assert.Empty(errors);
        var grid = cases[0]["transitions"]?[0]?["probes"]?[1];
        Assert.Equal("mediaGrid", grid?["selector"]?["automation_id"]?.GetValue<string>());
        Assert.Equal("Clip 750", grid?["rows"]?[0]?["Title"]?.GetValue<string>());
        Assert.True(grid?["rows"]?[0]?["Enabled"]?.GetValue<bool>());
        Assert.Equal("Title", grid?["columns"]?[0]?.GetValue<string>());
    }

    [Fact]
    public void LegacyRuntimeSmokeProbe_BuildsRunnableSingleProbePlan()
    {
        var assemblyPath = TestOutputPathResolver.ResolveManagedAssembly(
            RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless");
        var assembly = AssemblyLoadContext.Default.LoadFromAssemblyPath(assemblyPath);
        var type = assembly.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyRuntimeSmokeProbe", throwOnError: true)!;
        var build = type.GetMethod("Build", BindingFlags.Static | BindingFlags.NonPublic)!;
        var probe = new JsonObject { ["kind"] = "process.metric", ["name"] = "process_memory", ["pid"] = 123 };
        var options = new JsonObject { ["name"] = "ready-probe", ["phase"] = "both" };
        var result = Assert.IsType<JsonObject>(build.Invoke(null, [probe, options]));

        Assert.Equal("netcoredbg.runtime_smoke.v2", result["plan"]?["schema"]?.GetValue<string>());
        Assert.Equal("ready-probe", result["generated_plan"]?["plan_name"]?.GetValue<string>());
        Assert.Equal("ui.noop", result["generated_plan"]?["action_kind"]?.GetValue<string>());
        Assert.Equal("process.metric", result["probe"]?["kind"]?.GetValue<string>());
        Assert.Equal("both", result["generated_plan"]?["probe_phase"]?.GetValue<string>());
        Assert.Equal("both", result["plan"]?["cases"]?[0]?["transitions"]?[0]?["probes"]?[0]?["phase"]?.GetValue<string>());
    }

    [Fact]
    public void LegacyRuntimeSmokeProbe_PreservesTracepointCleanupOrder()
    {
        var assemblyPath = TestOutputPathResolver.ResolveManagedAssembly(
            RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless");
        var assembly = AssemblyLoadContext.Default.LoadFromAssemblyPath(assemblyPath);
        var type = assembly.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyRuntimeSmokeProbe", throwOnError: true)!;
        var build = type.GetMethod("Build", BindingFlags.Static | BindingFlags.NonPublic)!;
        var probe = new JsonObject { ["kind"] = "debug.tracepoint", ["file"] = "src/Foo.cs", ["line"] = 22, ["expression"] = "x" };
        var options = new JsonObject
        {
            ["name"] = "trace-case",
            ["debug_preflight"] = true,
            ["tracepoint_guard"] = new JsonObject { ["cleanup"] = new JsonObject { ["operations"] = new JsonArray("debug.tracepoint.remove", "debug.trace_log.clear") } },
        };
        var result = Assert.IsType<JsonObject>(build.Invoke(null, [probe, options]));

        var cleanup = Assert.IsType<JsonArray>(result["plan"]?["cases"]?[0]?["cleanup"]);
        Assert.Equal("debug.trace_log.clear", cleanup[0]?["kind"]?.GetValue<string>());
        Assert.Equal("Foo.cs:22", cleanup[1]?["id"]?.GetValue<string>());
        var reported = Assert.IsType<JsonArray>(result["generated_plan"]?["tracepoint_guard"]?["cleanup_operations"]);
        Assert.Equal("debug.tracepoint.remove", reported[0]?.GetValue<string>());
        Assert.Equal("debug.trace_log.clear", reported[1]?.GetValue<string>());
        Assert.Equal("debug_hygiene_preflight", result["plan"]?["baseline"]?["steps"]?[0]?["kind"]?.GetValue<string>());
    }

    [Fact]
    public void LegacyRuntimeSmokeProbe_PreservesSupplementaryLettersInEvidencePath()
    {
        var assemblyPath = TestOutputPathResolver.ResolveManagedAssembly(
            RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless");
        var assembly = AssemblyLoadContext.Default.LoadFromAssemblyPath(assemblyPath);
        var type = assembly.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyRuntimeSmokeProbe", throwOnError: true)!;
        var build = type.GetMethod("Build", BindingFlags.Static | BindingFlags.NonPublic)!;
        var result = Assert.IsType<JsonObject>(build.Invoke(null,
            [new JsonObject { ["kind"] = "app_diagnostics" }, new JsonObject { ["name"] = "probe-𐐀-x" }]));

        Assert.Equal(".agent/runtime-smoke/app-diagnostics/probe-𐐀-x",
            result["generated_plan"]?["diagnostic_launch"]?["evidence"]?["directory"]?.GetValue<string>());
    }

    [Fact]
    public void LegacyRuntimeSmokeProbe_ReportsMalformedGuardConversion()
    {
        var assemblyPath = TestOutputPathResolver.ResolveManagedAssembly(
            RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless");
        var assembly = AssemblyLoadContext.Default.LoadFromAssemblyPath(assemblyPath);
        var type = assembly.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyRuntimeSmokeProbe", throwOnError: true)!;
        var build = type.GetMethod("Build", BindingFlags.Static | BindingFlags.NonPublic)!;
        var exception = Assert.Throws<TargetInvocationException>(() => build.Invoke(null,
            [new JsonObject { ["kind"] = "debug.tracepoint" }, new JsonObject { ["tracepoint_guard"] = new JsonObject { ["cleanup"] = "abc" } }]));
        Assert.Equal("dictionary update sequence element #0 has length 1; 2 is required", exception.InnerException?.Message);
    }

    [Fact]
    public void LegacyRuntimeSmokeProbe_UsesPythonRepresentationForNonPrintableKind()
    {
        var assemblyPath = TestOutputPathResolver.ResolveManagedAssembly(
            RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless");
        var assembly = AssemblyLoadContext.Default.LoadFromAssemblyPath(assemblyPath);
        var type = assembly.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyRuntimeSmokeProbe", throwOnError: true)!;
        var build = type.GetMethod("Build", BindingFlags.Static | BindingFlags.NonPublic)!;
        var result = Assert.IsType<JsonObject>(build.Invoke(null,
            [new JsonObject { ["kind"] = new JsonArray("\u200b") }, new JsonObject()]));
        Assert.Equal("['\\u200b']", result["generated_plan"]?["probe_kind"]?.GetValue<string>());
    }

    [Fact]
    public async Task LegacyCleanupProcesses_StatusAndAccessChecksDoNotMutateSession()
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(SpawnDescendant: true, LifecycleMode: "all-stop"));
        harness.EnableLegacyCompat();
        const string owner = "cleanup-status-owner";
        try
        {
            var started = Content(await harness.CallLegacyWithMetaAsync("start_debug", new JsonObject
            {
                ["program"] = harness.ProgramPath,
                ["pre_build"] = false,
            }, "cleanup-status-start", owner).WaitAsync(ObservationTimeout));
            Assert.True(started["data"]?["success"]?.GetValue<bool>());
            using var observation = new CancellationTokenSource(TimeSpan.FromSeconds(10));
            await harness.Fixture.WaitForEventAsync("process", observation.Token);
            _ = await harness.CallLegacyWithMetaAsync("get_threads", new JsonObject(), "cleanup-status-barrier", owner);
            var transcript = await harness.Fixture.ReadTranscriptAsync();
            var startup = Assert.Single(transcript, e => e.Kind == "startup");
            var child = Assert.Single(transcript, e => e.Kind == "descendant");
            var adapterPid = Assert.IsType<int>(startup.ProcessId);
            var childPid = Assert.IsType<int>(child.ProcessId);
            using var witness = OperatingSystem.IsWindows() ? OpenControlledWitness(childPid, child.ProcessStartTimeUtcTicks) : null;
            var before = transcript.Count;
            foreach (var arguments in new[] { new JsonObject(), new JsonObject { ["force"] = false } })
            {
                var status = Content(await harness.CallLegacyWithMetaAsync("cleanup_processes", arguments, "cleanup-status", "cleanup-other"));
                Assert.Null(status["error"]);
                var data = Assert.IsType<JsonObject>(status["data"]);
                Assert.Equal("status", data["action"]?.GetValue<string>());
                var processes = Assert.IsType<JsonArray>(data["processes"]);
                Assert.Equal(processes.Count, data["total"]?.GetValue<int>());
                Assert.Equal(processes.Count(p => p?["alive"]?.GetValue<bool>() == true), data["alive"]?.GetValue<int>());
                Assert.Contains(processes, p => (OperatingSystem.IsWindows()
                    ? p?["pid"]?.GetValue<int>() == adapterPid && p?["role"]?.GetValue<string>() == "netcoredbg"
                    : p?["role"]?.GetValue<string>() == "adapter_guardian") && p?["alive"]?.GetValue<bool>() == true);
                Assert.Contains(processes, p => p?["pid"]?.GetValue<int>() == childPid && p?["role"]?.GetValue<string>() == "debuggee" && p?["alive"]?.GetValue<bool>() == true);
            }
            var denied = Content(await harness.CallLegacyWithMetaAsync("cleanup_processes", new JsonObject { ["force"] = true }, "cleanup-denied", "cleanup-other"));
            Assert.Contains("owned by another agent", denied["error"]?.GetValue<string>(), StringComparison.OrdinalIgnoreCase);
            var malformed = Content(await harness.CallLegacyWithMetaAsync("cleanup_processes", new JsonObject { ["force"] = "true" }, "cleanup-malformed", owner));
            Assert.NotNull(malformed["error"]);
            Assert.DoesNotContain((await harness.Fixture.ReadTranscriptAsync()).Skip(before), e => e.Kind == "request" && e.Command is "terminate" or "disconnect");
        }
        finally
        {
            await Record.ExceptionAsync(async () => await harness.CallLegacyWithMetaAsync("stop_debug", new JsonObject(), "cleanup-status-finally", owner).WaitAsync(TimeSpan.FromSeconds(20)));
        }
    }

    [Fact]
    public async Task LegacyCleanupProcesses_ForceStopsOwnedJobWithoutStoppingOtherTarget()
    {
        if (!OperatingSystem.IsWindows()) return;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(
            SupportsTerminate: true, SuppressLifecycleEvents: true, SpawnDescendant: true, HoldExitAfterDisconnectResponse: true));
        harness.EnableLegacyCompat();
        using var unrelated = harness.Fixture.StartOwnedTarget();
        const string owner = "cleanup-force-owner";
        try
        {
            var started = Content(await harness.CallLegacyWithMetaAsync("start_debug", new JsonObject
            {
                ["program"] = harness.ProgramPath,
                ["pre_build"] = false,
            }, "cleanup-force-start", owner).WaitAsync(ObservationTimeout));
            Assert.True(started["data"]?["success"]?.GetValue<bool>());
            var transcript = await harness.Fixture.ReadTranscriptAsync();
            var startup = Assert.Single(transcript, e => e.Kind == "startup");
            var descendant = Assert.Single(transcript, e => e.Kind == "descendant");
            using var adapter = OpenControlledWitness(Assert.IsType<int>(startup.ProcessId), startup.ProcessStartTimeUtcTicks);
            using var child = OpenControlledWitness(Assert.IsType<int>(descendant.ProcessId), descendant.ProcessStartTimeUtcTicks);
            Assert.Equal(258u, WaitForSingleObject(adapter, 0));
            Assert.Equal(258u, WaitForSingleObject(child, 0));
            var result = Content(await harness.CallLegacyWithMetaAsync("cleanup_processes", new JsonObject { ["force"] = true }, "cleanup-force", owner).WaitAsync(TimeSpan.FromSeconds(20)));
            Assert.Null(result["error"]);
            var data = Assert.IsType<JsonObject>(result["data"]);
            Assert.Equal("cleanup", data["action"]?.GetValue<string>());
            Assert.True(data["complete"]?.GetValue<bool>());
            Assert.Equal(1, data["terminated"]?.GetValue<int>());
            Assert.Equal(0, data["remaining_owners"]?.GetValue<int>());
            Assert.Empty(Assert.IsType<JsonArray>(data["errors"]));
            Assert.Null(data["tree_terminated"]);
            Assert.Null(data["tree_drained"]);
            Assert.Equal(0u, WaitForSingleObject(adapter, 5000));
            Assert.Equal(0u, WaitForSingleObject(child, 5000));
            Assert.False(unrelated.HasExited);
            Assert.Single((await harness.Fixture.ReadTranscriptAsync()).Skip(transcript.Count), e => e.Kind == "request" && e.Command == "disconnect");
        }
        finally
        {
            await FixtureProcess.StopOwnedTargetAsync(unrelated);
            await Record.ExceptionAsync(async () => await harness.CallLegacyWithMetaAsync("stop_debug", new JsonObject(), "cleanup-force-finally", owner).WaitAsync(TimeSpan.FromSeconds(20)));
        }
    }

    private static IDisposable? AcquireProviderLease(object session) => (IDisposable?)session.GetType()
        .GetMethod("AcquireProviderTextTarget", BindingFlags.Instance | BindingFlags.NonPublic)!.Invoke(session, null);

    private static T ProviderLeaseField<T>(IDisposable lease, string name) => Assert.IsType<T>(lease.GetType()
        .GetProperty(name, BindingFlags.Instance | BindingFlags.Public)!.GetValue(lease));

    [Fact]
    public async Task ProviderTextTarget_PackagedHelperRejectsInvalidControlWithoutDesktopOrTargetMutation()
    {
        if (!OperatingSystem.IsWindows()) return;
        var bridge = Path.Combine(AppContext.BaseDirectory, "bridge", "FlaUIBridge.exe");
        var packaged = File.Exists(bridge);
        if (Environment.GetEnvironmentVariable("NCD_REQUIRE_PROVIDER_HELPER") == "1") Assert.True(packaged, bridge);
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(SupportsTerminate: true, SuppressLifecycleEvents: true));
        harness.EnableLegacyCompat();
        using var target = harness.Fixture.StartOwnedTarget();
        const string owner = "provider-package-owner";
        var args = new JsonObject { ["action"] = "set_text", ["control_type"] = "NotARealControlType", ["text"] = "", ["replacement_mode"] = "provider_value" };
        async Task<JsonObject> Write(string id, string who) => Content(await harness.CallLegacyWithMetaAsync("ui_text", args, id, who).WaitAsync(ObservationTimeout));
        try
        {
            Assert.Equal("no_active_session", (string?)(await Write("inactive", owner))["data"]?["reason"]);
            var attached = Content(await harness.CallLegacyWithMetaAsync("attach_debug", new JsonObject { ["process_id"] = target.Id }, "pkg-attach", owner).WaitAsync(ObservationTimeout));
            Assert.True((bool?)attached["data"]?["success"]);
            Assert.Contains("owned by another", (string?)(await Write("foreign", "another-owner"))["error"]);
            args.Remove("replacement_mode");
            Assert.Equal("replacement_mode_required", (string?)(await Write("mode", owner))["data"]?["reason"]);
            args["replacement_mode"] = "provider_value";
            // Only the real helper parser rejects this nonempty enum name; it never opens a UI provider.
            for (var i = 0; i < 2; i++)
            {
                var data = (await Write($"parser-{i}", owner))["data"];
                Assert.Equal(packaged ? "invalid_request" : "provider_helper_unavailable", (string?)data?["reason"]);
                Assert.Equal("not_started", (string?)data?["effect_state"]);
            }
            _ = await harness.CallLegacyWithMetaAsync("stop_debug", new JsonObject(), "pkg-detach", owner).WaitAsync(TimeSpan.FromSeconds(20));
            Assert.Equal("no_active_session", (string?)(await Write("retired", owner))["data"]?["reason"]);
            Assert.False(target.HasExited);
        }
        finally
        {
            await FixtureProcess.StopOwnedTargetAsync(target);
            await Record.ExceptionAsync(async () => await harness.CallLegacyWithMetaAsync("stop_debug", new JsonObject(), "pkg-cleanup", owner).WaitAsync(ObservationTimeout));
        }
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_V1ProviderTextCannotFollowTheOwnerToAnotherTarget()
    {
        if (!OperatingSystem.IsWindows()) return;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(SupportsTerminate: true, SuppressLifecycleEvents: true));
        harness.EnableLegacyCompat();
        harness.SetProjectRoot(Path.GetDirectoryName(harness.ProgramPath)!);
        const string owner = "v1-provider-owner";
        async Task<JsonObject> Call(string tool, JsonObject args, string id) =>
            Content(await harness.CallLegacyWithMetaAsync(tool, args, id, owner).WaitAsync(TimeSpan.FromSeconds(20)));

        var plan = JsonNode.Parse("""
            {"schema":"netcoredbg.runtime_smoke.v1","steps":[{"op":"ui.text.set_text",
             "selector":{"controlType":"NotARealControlType"},"replacement_mode":"provider_value","text":""}]}
            """)!.AsObject();
        var launch = plan.DeepClone().AsObject();
        launch["launch"] = new JsonObject { ["program"] = harness.ProgramPath };
        var launched = await Call("run_runtime_smoke", new JsonObject { ["plan"] = launch }, "provider-launch");
        var steps = Assert.IsType<JsonArray>(launched["data"]?["completed_steps"]);
        Assert.Equal(new[] { "launch", "ui.text.set_text" }, steps.Select(step => (string?)step?["name"]));
        Assert.Equal("PASS", (string?)steps[0]?["status"]);
        Assert.Equal("process_identity_unavailable", (string?)steps[1]?["result"]?["reason"]);
        var original = harness.CaptureSmokeEffect(plan, owner, "provider-original");
        var stopped = await Call("stop_debug", new JsonObject(), "provider-stop");
        Assert.Null(stopped["error"]);

        using var target = harness.Fixture.StartOwnedTarget();
        try
        {
            var attached = await Call("attach_debug", new JsonObject { ["process_id"] = target.Id }, "provider-attach");
            Assert.True((bool?)attached["data"]?["success"], attached.ToJsonString());
            var run = original.GetType().Assembly.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyRuntimeSmokeV1", true)!
                .GetMethod("RunAsync", BindingFlags.Static | BindingFlags.NonPublic)!;
            var stale = await ((Task<JsonObject>)run.Invoke(null, [plan, original, CancellationToken.None])!).WaitAsync(ObservationTimeout);
            var refused = Assert.Single(stale["completed_steps"]!.AsArray())?["result"];
            Assert.Equal("provider_session_changed", (string?)refused?["reason"]);
            Assert.Equal("not_started", (string?)refused?["effect_state"]);

            var current = await Call("run_runtime_smoke", new JsonObject { ["plan"] = plan }, "provider-current");
            var receipt = Assert.Single(current["data"]!["completed_steps"]!.AsArray())?["result"];
            var packaged = File.Exists(Path.Combine(AppContext.BaseDirectory, "bridge", "FlaUIBridge.exe"));
            Assert.Equal(packaged ? "invalid_request" : "provider_helper_unavailable", (string?)receipt?["reason"]);
            Assert.Equal("BLOCKED", (string?)receipt?["status"]);
            Assert.Equal("not_started", (string?)receipt?["effect_state"]);
            Assert.False((bool?)receipt?["verified"]);
            Assert.False(target.HasExited);
        }
        finally
        {
            await Record.ExceptionAsync(async () => await Call("stop_debug", new JsonObject(), "provider-detach"));
            await FixtureProcess.StopOwnedTargetAsync(target);
        }
    }

    [Fact]
    public async Task ProviderTextTarget_AttachIsProvisionalUntilAcknowledgedAndDisconnectDoesNotClaimExit()
    {
        if (!OperatingSystem.IsWindows()) return;
        object? observer = null;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(SupportsTerminate: true,
            SuppressLifecycleEvents: true), holdLaunchResponse: true, beforeAttachInitializeForTest: session => observer = session);
        harness.EnableLegacyCompat();
        using var target = harness.Fixture.StartOwnedTarget();
        using var timeout = new CancellationTokenSource(ObservationTimeout);
        var attach = harness.CallLegacyAsync("attach_debug", new JsonObject { ["process_id"] = target.Id }, "provider-attach");
        try
        {
            await harness.Fixture.WaitForTranscriptKindAsync("launch-response-gated", timeout.Token);
            Assert.NotNull(observer);
            Assert.Null(AcquireProviderLease(observer));
            harness.Fixture.ReleaseThreadsResponse();
            Assert.True(Content(await attach.WaitAsync(ObservationTimeout))["data"]?["success"]?.GetValue<bool>());
            using var lease = AcquireProviderLease(observer);
            Assert.NotNull(lease);
            Assert.Equal(target.Id, ProviderLeaseField<int>(lease, "ProcessId"));
            Assert.Equal(target.StartTime.ToFileTimeUtc(), ProviderLeaseField<long>(lease, "CreationFileTime"));
            Assert.True(ProviderLeaseField<bool>(lease, "IsCurrent"));
            var ordinary = observer.GetType().GetMethod("TryGetNativeUiInvokeTargetIdentity", BindingFlags.Instance | BindingFlags.NonPublic)!;
            Assert.False(Assert.IsType<bool>(ordinary.Invoke(observer, new object?[] { null })));
            _ = await harness.CallLegacyAsync("stop_debug", new JsonObject(), "provider-detach").WaitAsync(TimeSpan.FromSeconds(20));
            Assert.False(ProviderLeaseField<bool>(lease, "IsCurrent"));
            Assert.Null(AcquireProviderLease(observer));
            Assert.False(ProviderLeaseField<bool>(lease, "HasExited"));
            using var exitWitness = OpenControlledWitness(target.Id, target.StartTime.ToUniversalTime().Ticks);
            await FixtureProcess.StopOwnedTargetAsync(target);
            Assert.Equal(0u, WaitForSingleObject(exitWitness, 5000));
            Assert.True(ProviderLeaseField<bool>(lease, "HasExited"));
        }
        finally
        {
            harness.Fixture.ReleaseThreadsResponse();
            await FixtureProcess.StopOwnedTargetAsync(target);
            await Record.ExceptionAsync(async () => await harness.CallLegacyAsync("stop_debug", new JsonObject(), "provider-attach-cleanup").WaitAsync(ObservationTimeout));
        }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task ProviderTextTarget_LaunchUsesOnlyTheSingleAdmittedChild(bool extraChild)
    {
        if (!OperatingSystem.IsWindows()) return;
        const string flag = "CONTROLLED_DAP_EXITED_LAUNCH_CHILD";
        var previous = Environment.GetEnvironmentVariable(flag);
        object? observer = null;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(SpawnDescendant: true, LifecycleMode: "all-stop"),
            beforePublishForTest: session => observer = session);
        harness.EnableLegacyCompat();
        try
        {
            Environment.SetEnvironmentVariable(flag, extraChild ? "1" : null);
            var start = Content(await harness.CallLegacyAsync("start_debug", new JsonObject
            { ["program"] = harness.ProgramPath, ["pre_build"] = false }, "provider-launch").WaitAsync(ObservationTimeout));
            Assert.True(start["data"]?["success"]?.GetValue<bool>());
            using var timeout = new CancellationTokenSource(ObservationTimeout);
            await harness.Fixture.WaitForEventAsync("process", timeout.Token);
            _ = await harness.CallLegacyAsync("get_threads", new JsonObject(), "provider-barrier").WaitAsync(ObservationTimeout);
            Assert.NotNull(observer);
            using var lease = AcquireProviderLease(observer);
            if (extraChild) { Assert.Null(lease); return; }
            Assert.NotNull(lease);
            var child = Assert.Single(await harness.Fixture.ReadTranscriptAsync(), x => x.Kind == "descendant");
            Assert.Equal(child.ProcessId, ProviderLeaseField<int>(lease, "ProcessId"));
            Assert.Equal(new DateTime(child.ProcessStartTimeUtcTicks!.Value, DateTimeKind.Utc).ToFileTimeUtc(),
                ProviderLeaseField<long>(lease, "CreationFileTime"));
            Assert.True(ProviderLeaseField<bool>(lease, "IsCurrent"));
            _ = await harness.CallLegacyAsync("stop_debug", new JsonObject(), "provider-stop").WaitAsync(ObservationTimeout);
            Assert.False(ProviderLeaseField<bool>(lease, "IsCurrent"));
            Assert.True(ProviderLeaseField<bool>(lease, "HasExited"));
        }
        finally
        {
            Environment.SetEnvironmentVariable(flag, previous);
            await Record.ExceptionAsync(async () => await harness.CallLegacyAsync("stop_debug", new JsonObject(), "provider-launch-cleanup").WaitAsync(ObservationTimeout));
        }
    }

    [Fact]
    public async Task LegacyCleanupProcesses_AttachedTargetSurvivesUnconfirmedDetachAndRetry()
    {
        if (!OperatingSystem.IsWindows()) return;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(SupportsTerminate: true, SuppressLifecycleEvents: true));
        harness.EnableLegacyCompat();
        using var target = harness.Fixture.StartOwnedTarget();
        const string owner = "cleanup-attach-owner";
        try
        {
            var attached = Content(await harness.CallLegacyWithMetaAsync("attach_debug", new JsonObject { ["process_id"] = target.Id }, "cleanup-attach-start", owner).WaitAsync(ObservationTimeout));
            Assert.True(attached["data"]?["success"]?.GetValue<bool>());
            var before = (await harness.Fixture.ReadTranscriptAsync()).Count;
            for (var attempt = 0; attempt < 2; attempt++)
            {
                var result = Content(await harness.CallLegacyWithMetaAsync("cleanup_processes", new JsonObject { ["force"] = true }, $"cleanup-attach-{attempt}", owner).WaitAsync(TimeSpan.FromSeconds(20)));
                Assert.NotNull(result["error"]);
                var data = Assert.IsType<JsonObject>(result["data"]);
                Assert.False(data["complete"]?.GetValue<bool>() ?? true);
                Assert.True(data["remaining_owners"]?.GetValue<int>() > 0);
                Assert.NotEmpty(Assert.IsType<JsonArray>(data["errors"]));
                Assert.Null(data["tree_terminated"]);
                Assert.False(target.HasExited);
            }
            var actions = (await harness.Fixture.ReadTranscriptAsync()).Skip(before).Where(e => e.Kind == "request").ToArray();
            Assert.DoesNotContain(actions, e => e.Command == "terminate");
            var disconnect = JsonNode.Parse(Assert.Single(actions, e => e.Command == "disconnect").RawPayload!)!;
            Assert.False(disconnect["arguments"]?["terminateDebuggee"]?.GetValue<bool>());
        }
        finally
        {
            await FixtureProcess.StopOwnedTargetAsync(target);
            await Record.ExceptionAsync(async () => await harness.CallLegacyWithMetaAsync("stop_debug", new JsonObject(), "cleanup-attach-finally", owner).WaitAsync(TimeSpan.FromSeconds(20)));
            await Record.ExceptionAsync(async () => await harness.CallLegacyWithMetaAsync("stop_debug", new JsonObject(), "cleanup-attach-finally-retry", owner).WaitAsync(TimeSpan.FromSeconds(20)));
        }
    }

    [Fact]
    public async Task LegacyCleanupProcesses_AlreadyExitedRootIsNotCountedAsForced()
    {
        if (!OperatingSystem.IsWindows()) return;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration());
        using var target = harness.Fixture.StartOwnedTarget();
        var handle = target.SafeHandle;
        await FixtureProcess.StopOwnedTargetAsync(target);
        var assemblyPath = TestOutputPathResolver.ResolveManagedAssembly(
            RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless");
        var assembly = AssemblyLoadContext.Default.LoadFromAssemblyPath(assemblyPath);
        var owner = assembly.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.NetCoreDbgSession+WindowsProcessTreeOwnership", throwOnError: true)!;
        var terminate = owner.GetMethod("TryTerminateRoot", BindingFlags.Static | BindingFlags.NonPublic)!;
        Assert.False(Assert.IsType<bool>(terminate.Invoke(null, [handle])));
        Assert.Equal(0u, WaitForSingleObject(handle, 5000));
    }

    [Fact]
    public async Task LegacyCleanupProcesses_RootTerminationFailureRetainsOwnerUntilRetry()
    {
        if (!OperatingSystem.IsWindows()) return;
        var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(
            SupportsTerminate: true, SuppressLifecycleEvents: true, HoldExitAfterDisconnectResponse: true));
        harness.EnableLegacyCompat();
        Process? adapter = null;
        FieldInfo? handleField = null;
        SafeProcessHandle? original = null;
        SafeProcessHandle? restricted = null;
        SafeProcessHandle? witness = null;
        string? token = null;
        Exception? testFailure = null;
        try
        {
            var started = Content(await harness.CallLegacyAsync("start_debug", new JsonObject
            {
                ["program"] = harness.ProgramPath,
                ["pre_build"] = false,
            }, "cleanup-root-start").WaitAsync(ObservationTimeout));
            Assert.True(started["data"]?["success"]?.GetValue<bool>());
            token = harness.LegacySessionId;
            var slot = harness.OwnedSlot(token);
            Assert.NotNull(slot);
            var binding = harness.SceneBinding(token);
            var session = binding.GetType().GetField("_session", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(binding)!;
            adapter = Assert.IsType<Process>(session.GetType().GetField("_process", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(session));
            session.GetType().GetField("_stopTimeout", BindingFlags.Instance | BindingFlags.NonPublic)!.SetValue(session, TimeSpan.FromMilliseconds(150));
            handleField = typeof(Process).GetField("_processHandle", BindingFlags.Instance | BindingFlags.NonPublic)!;
            original = adapter.SafeHandle;
            var self = GetCurrentProcess();
            Assert.True(DuplicateHandle(self, original.DangerousGetHandle(), self, out var witnessHandle, 0, false, 2));
            witness = new SafeProcessHandle(witnessHandle, ownsHandle: true);
            Assert.True(DuplicateHandle(self, original.DangerousGetHandle(), self, out var limitedHandle, 0x00101000, false, 0));
            restricted = new SafeProcessHandle(limitedHandle, ownsHandle: true);
            handleField.SetValue(adapter, restricted);

            var first = Content(await harness.CallLegacyAsync("cleanup_processes", new JsonObject { ["force"] = true }, "cleanup-root-first").WaitAsync(TimeSpan.FromSeconds(20)));
            Assert.NotNull(first["error"]);
            Assert.False(first["data"]?["complete"]?.GetValue<bool>() ?? true);
            Assert.Same(slot, harness.OwnedSlot(token));
            Assert.False(restricted.IsClosed);
            Assert.Equal(258u, WaitForSingleObject(witness, 0));
            handleField.SetValue(adapter, original);
            restricted.Dispose();
            restricted = null;

            var retry = Content(await harness.CallLegacyAsync("cleanup_processes", new JsonObject { ["force"] = true }, "cleanup-root-retry").WaitAsync(TimeSpan.FromSeconds(20)));
            Assert.Null(retry["error"]);
            Assert.True(retry["data"]?["complete"]?.GetValue<bool>());
            Assert.Equal(1, retry["data"]?["terminated"]?.GetValue<int>());
            Assert.Null(harness.OwnedSlot(token));
            Assert.Equal(0u, WaitForSingleObject(witness, 5000));
            Assert.Single(await harness.Fixture.ReadTranscriptAsync(), e => e.Kind == "request" && e.Command == "disconnect");
        }
        catch (Exception exception)
        {
            testFailure = exception;
            throw;
        }
        finally
        {
            if (adapter is not null && handleField is not null && original is not null && !original.IsClosed)
                handleField.SetValue(adapter, original);
            restricted?.Dispose();
            if (token is not null)
                await Record.ExceptionAsync(async () => await harness.CallLegacyAsync("cleanup_processes", new JsonObject { ["force"] = true }, "cleanup-root-finally").WaitAsync(TimeSpan.FromSeconds(20)));
            if (witness is not null)
            {
                if (WaitForSingleObject(witness, 0) != 0) _ = TerminateOwnedWitness(witness, 1);
                Assert.Equal(0u, WaitForSingleObject(witness, 5000));
                witness.Dispose();
            }
            if (token is not null && harness.OwnedSlot(token) is null) original?.Dispose();
            var cleanupFailure = await Record.ExceptionAsync(async () => await harness.DisposeAsync().AsTask().WaitAsync(TimeSpan.FromSeconds(20)));
            if (cleanupFailure is not null)
            {
                if (testFailure is null) throw cleanupFailure;
                testFailure.Data["HarnessCleanupFailure"] = cleanupFailure;
            }
        }
    }

    [Fact]
    public async Task LegacyCleanupProcesses_JobQueryFailureRetainsOwnerUntilVerifiedRetry()
    {
        if (!OperatingSystem.IsWindows()) return;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(
            SupportsTerminate: true, SuppressLifecycleEvents: true));
        harness.EnableLegacyCompat();
        object? owner = null;
        FieldInfo? jobField = null;
        SafeHandle? originalJob = null;
        SafeHandle? restrictedJob = null;
        string? token = null;
        try
        {
            var started = Content(await harness.CallLegacyAsync("start_debug", new JsonObject
            {
                ["program"] = harness.ProgramPath,
                ["pre_build"] = false,
            }, "cleanup-job-query-start").WaitAsync(ObservationTimeout));
            Assert.True(started["data"]?["success"]?.GetValue<bool>());
            token = harness.LegacySessionId;
            var slot = harness.OwnedSlot(token);
            Assert.NotNull(slot);
            var binding = harness.SceneBinding(token);
            var session = binding.GetType().GetField("_session", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(binding)!;
            owner = session.GetType().GetField("_processTreeOwnership", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(session)!;
            jobField = owner.GetType().GetField("_job", BindingFlags.Instance | BindingFlags.NonPublic)!;
            originalJob = Assert.IsAssignableFrom<SafeHandle>(jobField.GetValue(owner));
            var self = GetCurrentProcess();
            Assert.True(DuplicateHandle(self, originalJob.DangerousGetHandle(), self, out var restricted, 0x0008, false, 0));
            restrictedJob = Assert.IsAssignableFrom<SafeHandle>(Activator.CreateInstance(originalJob.GetType(), restricted));
            jobField.SetValue(owner, restrictedJob);

            var first = Content(await harness.CallLegacyAsync("cleanup_processes", new JsonObject { ["force"] = true }, "cleanup-job-query-first").WaitAsync(TimeSpan.FromSeconds(20)));
            Assert.NotNull(first["error"]);
            Assert.False(first["data"]?["complete"]?.GetValue<bool>() ?? true);
            Assert.Same(slot, harness.OwnedSlot(token));
            Assert.False(restrictedJob.IsClosed);
            jobField.SetValue(owner, originalJob);
            restrictedJob.Dispose();
            restrictedJob = null;

            var retry = Content(await harness.CallLegacyAsync("cleanup_processes", new JsonObject { ["force"] = true }, "cleanup-job-query-retry").WaitAsync(TimeSpan.FromSeconds(20)));
            Assert.Null(retry["error"]);
            Assert.True(retry["data"]?["complete"]?.GetValue<bool>());
            Assert.Null(harness.OwnedSlot(token));
            Assert.Single(await harness.Fixture.ReadTranscriptAsync(), e => e.Kind == "request" && e.Command == "disconnect");
        }
        finally
        {
            if (owner is not null && jobField is not null && originalJob is not null && !originalJob.IsClosed)
                jobField.SetValue(owner, originalJob);
            restrictedJob?.Dispose();
            if (token is not null)
                await Record.ExceptionAsync(async () => await harness.CallLegacyAsync("cleanup_processes", new JsonObject { ["force"] = true }, "cleanup-job-query-finally").WaitAsync(TimeSpan.FromSeconds(20)));
            if (token is not null && harness.OwnedSlot(token) is null) originalJob?.Dispose();
        }
    }

    [Fact]
    public async Task LegacyCleanupProcesses_IncompleteObservationsDoNotBlockOwnerCleanup()
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(
            SupportsTerminate: true, SuppressLifecycleEvents: true));
        harness.EnableLegacyCompat();
        try
        {
            var started = Content(await harness.CallLegacyAsync("start_debug", new JsonObject
            {
                ["program"] = harness.ProgramPath,
                ["pre_build"] = false,
            }, "legacy-cleanup-overflow-start").WaitAsync(ObservationTimeout));
            Assert.True(started["data"]?["success"]?.GetValue<bool>());
            var token = harness.LegacySessionId;
            var binding = harness.SceneBinding(token);
            var session = binding.GetType().GetField("_session", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(binding)!;
            session.GetType().GetField("_legacyProcessObservationsIncomplete", BindingFlags.Instance | BindingFlags.NonPublic)!.SetValue(session, true);

            var cleanup = Content(await harness.CallLegacyAsync("cleanup_processes", new JsonObject { ["force"] = true },
                "legacy-cleanup-overflow-force").WaitAsync(TimeSpan.FromSeconds(20)));
            Assert.Null(cleanup["error"]);
            Assert.True(cleanup["data"]?["complete"]?.GetValue<bool>());
            Assert.False(cleanup["data"]?["observations_complete"]?.GetValue<bool>() ?? true);
            Assert.Equal(0, cleanup["data"]?["remaining_owners"]?.GetValue<int>());
            Assert.Null(harness.OwnedSlot(token));
            Assert.Single(await harness.Fixture.ReadTranscriptAsync(), e => e.Kind == "request" && e.Command == "disconnect");
        }
        finally
        {
            await Record.ExceptionAsync(async () => await harness.CallLegacyAsync("stop_debug", new JsonObject(),
                "legacy-cleanup-overflow-finally").WaitAsync(TimeSpan.FromSeconds(20)));
        }
    }

    [Fact]
    public async Task LegacyCleanupProcesses_DisposalFailureRetainsOwnerAndRetryCompletesWithoutRepeatingStop()
    {
        var disposeAttempts = 0;
        await using var harness = await RegistryHostHarness.CreateAsync(
            new FixtureConfiguration(SupportsTerminate: true, SuppressLifecycleEvents: true),
            disposeSession: session =>
            {
                if (Interlocked.Increment(ref disposeAttempts) == 1)
                    return ValueTask.FromException(new InvalidOperationException("controlled disposal failure"));
                return RegistryHostHarness.DisposeSessionAsync(session);
            });
        harness.EnableLegacyCompat();
        try
        {
            var started = Content(await harness.CallLegacyAsync("start_debug", new JsonObject
            {
                ["program"] = harness.ProgramPath,
                ["pre_build"] = false,
            }, "legacy-cleanup-retry-start").WaitAsync(ObservationTimeout));
            Assert.True(started["data"]?["success"]?.GetValue<bool>());
            var token = harness.LegacySessionId;
            Assert.NotNull(harness.OwnedSlot(token));

            var first = Content(await harness.CallLegacyAsync("cleanup_processes", new JsonObject { ["force"] = true },
                "legacy-cleanup-retry-first").WaitAsync(TimeSpan.FromSeconds(20)));
            Assert.NotNull(first["error"]);
            Assert.Equal("cleanup", first["data"]?["action"]?.GetValue<string>());
            Assert.False(first["data"]?["complete"]?.GetValue<bool>() ?? true);
            Assert.True(first["data"]?["remaining_owners"]?.GetValue<int>() > 0);
            Assert.NotEmpty(Assert.IsType<JsonArray>(first["data"]?["errors"]));
            Assert.NotNull(harness.OwnedSlot(token));
            Assert.Equal(1, Volatile.Read(ref disposeAttempts));
            var firstTranscript = await harness.Fixture.ReadTranscriptAsync();
            Assert.Single(firstTranscript, e => e.Kind == "request" && e.Command == "disconnect");

            var retry = Content(await harness.CallLegacyAsync("cleanup_processes", new JsonObject { ["force"] = true },
                "legacy-cleanup-retry-second").WaitAsync(TimeSpan.FromSeconds(20)));
            Assert.Null(retry["error"]);
            Assert.Equal("cleanup", retry["data"]?["action"]?.GetValue<string>());
            Assert.True(retry["data"]?["complete"]?.GetValue<bool>());
            Assert.Equal(0, retry["data"]?["remaining_owners"]?.GetValue<int>());
            Assert.Empty(Assert.IsType<JsonArray>(retry["data"]?["errors"]));
            Assert.Equal(2, Volatile.Read(ref disposeAttempts));
            Assert.Null(harness.OwnedSlot(token));
            var retryTranscript = await harness.Fixture.ReadTranscriptAsync();
            Assert.Single(retryTranscript, e => e.Kind == "request" && e.Command == "disconnect");
            Assert.Equal(firstTranscript.Count(e => e.Kind == "request" && e.Command == "terminate"),
                retryTranscript.Count(e => e.Kind == "request" && e.Command == "terminate"));
        }
        finally
        {
            await Record.ExceptionAsync(async () => await harness.CallLegacyAsync("stop_debug", new JsonObject(),
                "legacy-cleanup-retry-finally").WaitAsync(TimeSpan.FromSeconds(20)));
        }
    }
    [Theory]
    [InlineData("cleanup_processes")]
    [InlineData("stop_debug")]
    public async Task LegacyUnconfirmedLaunchCleanup_ExpiredLeaseCannotTransferOwner(string foreignOperation)
    {
        const string muxA = "retained-launch-owner-a";
        const string muxB = "retained-launch-owner-b";
        var previousTimeout = Environment.GetEnvironmentVariable("NETCOREDBG_SESSION_TIMEOUT");
        Environment.SetEnvironmentVariable("NETCOREDBG_SESSION_TIMEOUT", "1");
        var disposeAttempts = 0;
        try
        {
            await using var harness = await RegistryHostHarness.CreateAsync(
                new FixtureConfiguration(SupportsTerminate: true, SuppressLifecycleEvents: true),
                disposeSession: session =>
                {
                    if (Interlocked.Increment(ref disposeAttempts) == 1)
                        return ValueTask.FromException(new InvalidOperationException("controlled retained launch cleanup failure"));
                    return RegistryHostHarness.DisposeSessionAsync(session);
                });
            harness.EnableLegacyCompat();
            var started = Content(await harness.CallLegacyWithMetaAsync("start_debug", new JsonObject
            {
                ["program"] = harness.ProgramPath,
                ["pre_build"] = false,
            }, "retained-owner-start", muxA).WaitAsync(ObservationTimeout));
            Assert.True(started["data"]?["success"]?.GetValue<bool>());
            var token = harness.LegacySessionId;
            var slot = harness.OwnedSlot(token);
            Assert.NotNull(slot);
            var failed = Content(await harness.CallLegacyWithMetaAsync("cleanup_processes", new JsonObject { ["force"] = true },
                "retained-owner-first", muxA).WaitAsync(TimeSpan.FromSeconds(20)));
            Assert.NotNull(failed["error"]);
            Assert.False(failed["data"]?["complete"]?.GetValue<bool>() ?? true);
            Assert.Same(slot, harness.OwnedSlot(token));
            Assert.Equal(1, Volatile.Read(ref disposeAttempts));
            var before = await harness.Fixture.ReadTranscriptAsync();
            await harness.ExpireLegacyOwnerForTestAsync();
            Assert.Equal(muxA, harness.LegacyOwnerForTest());

            var arguments = foreignOperation == "cleanup_processes" ? new JsonObject { ["force"] = true } : new JsonObject();
            var denied = Content(await harness.CallLegacyWithMetaAsync(foreignOperation, arguments,
                "retained-owner-foreign-" + foreignOperation, muxB).WaitAsync(TimeSpan.FromSeconds(20)));
            Assert.Contains("owned by another agent", denied["error"]?.GetValue<string>(), StringComparison.OrdinalIgnoreCase);
            Assert.Equal(muxA, harness.LegacyOwnerForTest());
            Assert.Same(slot, harness.OwnedSlot(token));
            Assert.Equal(1, Volatile.Read(ref disposeAttempts));
            Assert.Equal(before.Count, (await harness.Fixture.ReadTranscriptAsync()).Count);

            var retry = Content(await harness.CallLegacyWithMetaAsync("cleanup_processes", new JsonObject { ["force"] = true },
                "retained-owner-retry", muxA).WaitAsync(TimeSpan.FromSeconds(20)));
            Assert.Null(retry["error"]);
            Assert.True(retry["data"]?["complete"]?.GetValue<bool>());
            Assert.Equal(2, Volatile.Read(ref disposeAttempts));
            Assert.Null(harness.OwnedSlot(token));
        }
        finally { Environment.SetEnvironmentVariable("NETCOREDBG_SESSION_TIMEOUT", previousTimeout); }
    }

    [Fact]
    public async Task StopDebug_CleanupFailureRetainsOwnerForRetryWithoutRepeatingDebuggerStop()
    {
        var disposeAttempts = 0;
        await using var harness = await RegistryHostHarness.CreateAsync(
            new FixtureConfiguration(SupportsTerminate: true, SuppressLifecycleEvents: true),
            disposeSession: session =>
            {
                if (Interlocked.Increment(ref disposeAttempts) == 1)
                    return ValueTask.FromException(new InvalidOperationException("controlled disposal failure"));
                return RegistryHostHarness.DisposeSessionAsync(session);
            });
        var started = Content(await harness.CallAsync("start_debug", new JsonObject { ["program"] = harness.ProgramPath }, "cleanup-retry-start").WaitAsync(ObservationTimeout));
        Assert.Equal("start_debug_success", started["kind"]?.GetValue<string>());
        var token = Assert.IsType<string>(started["debugSessionId"]?.GetValue<string>());
        var owner = harness.OwnedSlot(token);
        Assert.NotNull(owner);

        var first = await harness.CallAsync("stop_debug", SessionArguments(token), "cleanup-retry-first").WaitAsync(ObservationTimeout);
        Assert.True(first.IsError == true);
        Assert.Contains("unconfirmed", Content(first).ToJsonString(), StringComparison.OrdinalIgnoreCase);
        Assert.Same(owner, harness.OwnedSlot(token));
        Assert.Equal(1, Volatile.Read(ref disposeAttempts));
        var afterFirst = await harness.Fixture.ReadTranscriptAsync();
        Assert.Single(afterFirst, static entry => entry.Kind == "request" && entry.Command == "terminate");
        Assert.Single(afterFirst, static entry => entry.Kind == "request" && entry.Command == "disconnect");

        var retry = await harness.CallAsync("stop_debug", SessionArguments(token), "cleanup-retry-second").WaitAsync(ObservationTimeout);
        Assert.False(retry.IsError == true);
        Assert.Equal("stop_debug_success", Content(retry)["kind"]?.GetValue<string>());
        Assert.Equal(2, Volatile.Read(ref disposeAttempts));
        Assert.Null(harness.OwnedSlot(token));
        var afterRetry = await harness.Fixture.ReadTranscriptAsync();
        Assert.Single(afterRetry, static entry => entry.Kind == "request" && entry.Command == "terminate");
        Assert.Single(afterRetry, static entry => entry.Kind == "request" && entry.Command == "disconnect");
        var missing = await harness.CallAsync("stop_debug", SessionArguments(token), "cleanup-retry-missing").WaitAsync(ObservationTimeout);
        Assert.True(missing.IsError == true);
        Assert.Equal("DEBUG_SESSION_NOT_FOUND", Content(missing)["error"]?.GetValue<string>());
    }

    [Fact]
    public async Task StopDebug_ObserverTerminationFailureRetainsOwnerUntilRetry()
    {
        var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(
            SupportsTerminate: true, SuppressLifecycleEvents: true));
        Process? target = null;
        Process? observer = null;
        string? token = null;
        try
        {
            var started = Content(await harness.CallAsync("start_debug", new JsonObject { ["program"] = harness.ProgramPath }, "observer-retry-start").WaitAsync(ObservationTimeout));
            Assert.Equal("start_debug_success", started["kind"]?.GetValue<string>());
            token = Assert.IsType<string>(started["debugSessionId"]?.GetValue<string>());
            var slot = harness.OwnedSlot(token);
            Assert.NotNull(slot);
            var binding = harness.SceneBinding(token);
            var bindingType = binding.GetType();
            var processField = bindingType.GetField("_bridgeProcess", BindingFlags.Instance | BindingFlags.NonPublic)!;
            var terminateField = bindingType.GetField("_terminateBridge", BindingFlags.Instance | BindingFlags.NonPublic)!;
            target = harness.Fixture.StartOwnedTarget();
            _ = target.SafeHandle;
            var startTime = target.StartTime.ToUniversalTime();
            observer = Process.GetProcessById(target.Id);
            var handle = observer.SafeHandle;
            Assert.Equal(startTime, observer.StartTime.ToUniversalTime());
            Assert.False(target.HasExited);
            var attempts = 0;
            Action<Process> terminate = process =>
            {
                Assert.Same(observer, process);
                if (Interlocked.Increment(ref attempts) == 1)
                    throw new InvalidOperationException("controlled observer termination failure");
                process.Kill();
            };
            terminateField.SetValue(binding, terminate);
            processField.SetValue(binding, observer);

            var first = await harness.CallAsync("stop_debug", SessionArguments(token), "observer-retry-first").WaitAsync(ObservationTimeout);
            Assert.True(first.IsError == true);
            Assert.Equal("DEBUG_SESSION_CLEANUP_UNCONFIRMED", Content(first)["error"]?.GetValue<string>());
            Assert.Same(slot, harness.OwnedSlot(token));
            Assert.Same(observer, processField.GetValue(binding));
            Assert.False(handle.IsClosed);
            Assert.False(target.HasExited);
            Assert.Equal(1, Volatile.Read(ref attempts));
            var afterFirst = await harness.Fixture.ReadTranscriptAsync();
            Assert.Single(afterFirst, static entry => entry.Kind == "request" && entry.Command == "terminate");
            Assert.Single(afterFirst, static entry => entry.Kind == "request" && entry.Command == "disconnect");

            var retry = await harness.CallAsync("stop_debug", SessionArguments(token), "observer-retry-second").WaitAsync(ObservationTimeout);
            Assert.False(retry.IsError == true);
            Assert.Equal("stop_debug_success", Content(retry)["kind"]?.GetValue<string>());
            Assert.Equal(2, Volatile.Read(ref attempts));
            Assert.True(target.HasExited);
            Assert.True(handle.IsClosed);
            Assert.Null(harness.OwnedSlot(token));
            var afterRetry = await harness.Fixture.ReadTranscriptAsync();
            Assert.Single(afterRetry, static entry => entry.Kind == "request" && entry.Command == "terminate");
            Assert.Single(afterRetry, static entry => entry.Kind == "request" && entry.Command == "disconnect");
        }
        finally
        {
            if (target is not null) await Record.ExceptionAsync(() => FixtureProcess.StopOwnedTargetAsync(target));
            if (token is not null) await Record.ExceptionAsync(async () => await harness.CallAsync("stop_debug", SessionArguments(token), "observer-retry-cleanup").WaitAsync(ObservationTimeout));
            if (observer is not null) Record.Exception(observer.Dispose);
            if (target is not null) Record.Exception(target.Dispose);
            await Record.ExceptionAsync(async () => await harness.DisposeAsync().AsTask().WaitAsync(ObservationTimeout));
        }
    }

    [Fact]
    public async Task StopDebug_ObserverExitConfirmedDespiteTerminationException()
    {
        var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(
            SupportsTerminate: true, SuppressLifecycleEvents: true));
        Process? target = null;
        Process? observer = null;
        string? token = null;
        try
        {
            var started = Content(await harness.CallAsync("start_debug", new JsonObject { ["program"] = harness.ProgramPath }, "observer-exit-race-start").WaitAsync(ObservationTimeout));
            Assert.Equal("start_debug_success", started["kind"]?.GetValue<string>());
            token = Assert.IsType<string>(started["debugSessionId"]?.GetValue<string>());
            Assert.NotNull(harness.OwnedSlot(token));
            var binding = harness.SceneBinding(token);
            var bindingType = binding.GetType();
            var processField = bindingType.GetField("_bridgeProcess", BindingFlags.Instance | BindingFlags.NonPublic)!;
            var terminateField = bindingType.GetField("_terminateBridge", BindingFlags.Instance | BindingFlags.NonPublic)!;
            target = harness.Fixture.StartOwnedTarget();
            _ = target.SafeHandle;
            var startTime = target.StartTime.ToUniversalTime();
            observer = Process.GetProcessById(target.Id);
            var handle = observer.SafeHandle;
            Assert.Equal(startTime, observer.StartTime.ToUniversalTime());
            Assert.False(target.HasExited);
            var attempts = 0;
            var exitConfirmed = false;
            Action<Process> terminate = process =>
            {
                Assert.Same(observer, process);
                Interlocked.Increment(ref attempts);
                process.Kill();
                exitConfirmed = process.WaitForExit(3000);
                if (!exitConfirmed) throw new TimeoutException("controlled observer did not exit");
                throw new InvalidOperationException("controlled failure after observer exit");
            };
            terminateField.SetValue(binding, terminate);
            processField.SetValue(binding, observer);

            var stopped = await harness.CallAsync("stop_debug", SessionArguments(token), "observer-exit-race-stop").WaitAsync(ObservationTimeout);
            Assert.False(stopped.IsError == true);
            Assert.Equal("stop_debug_success", Content(stopped)["kind"]?.GetValue<string>());
            Assert.Equal(1, Volatile.Read(ref attempts));
            Assert.True(exitConfirmed);
            Assert.True(target.HasExited);
            Assert.True(handle.IsClosed);
            Assert.Null(harness.OwnedSlot(token));
            var transcript = await harness.Fixture.ReadTranscriptAsync();
            Assert.Single(transcript, static entry => entry.Kind == "request" && entry.Command == "terminate");
            Assert.Single(transcript, static entry => entry.Kind == "request" && entry.Command == "disconnect");
        }
        finally
        {
            if (target is not null) await Record.ExceptionAsync(() => FixtureProcess.StopOwnedTargetAsync(target));
            if (token is not null) await Record.ExceptionAsync(async () => await harness.CallAsync("stop_debug", SessionArguments(token), "observer-exit-race-cleanup").WaitAsync(ObservationTimeout));
            if (observer is not null) Record.Exception(observer.Dispose);
            if (target is not null) Record.Exception(target.Dispose);
            await Record.ExceptionAsync(async () => await harness.DisposeAsync().AsTask().WaitAsync(ObservationTimeout));
        }
    }

    [Theory]
    [InlineData("CaptureNativeSceneAsync", "capture_native_scene")]
    [InlineData("CaptureElementAsync", "capture_element_snapshot")]
    public async Task Capture_RetainedObserverRefusesBeforeCoordinator(string method, string tool)
    {
        var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(
            SupportsTerminate: true, SuppressLifecycleEvents: true));
        Process? target = null;
        Process? observer = null;
        string? token = null;
        try
        {
            var started = Content(await harness.CallAsync("start_debug", new JsonObject { ["program"] = harness.ProgramPath }, "observer-capture-start").WaitAsync(ObservationTimeout));
            Assert.Equal("start_debug_success", started["kind"]?.GetValue<string>());
            token = Assert.IsType<string>(started["debugSessionId"]?.GetValue<string>());
            var slot = harness.OwnedSlot(token);
            Assert.NotNull(slot);
            var binding = harness.SceneBinding(token);
            var bindingType = binding.GetType();
            var processField = bindingType.GetField("_bridgeProcess", BindingFlags.Instance | BindingFlags.NonPublic)!;
            var terminateField = bindingType.GetField("_terminateBridge", BindingFlags.Instance | BindingFlags.NonPublic)!;
            var coordinatorField = bindingType.GetField("_captureCoordinator", BindingFlags.Instance | BindingFlags.NonPublic)!;
            target = harness.Fixture.StartOwnedTarget();
            _ = target.SafeHandle;
            var startTime = target.StartTime.ToUniversalTime();
            observer = Process.GetProcessById(target.Id);
            var handle = observer.SafeHandle;
            Assert.Equal(startTime, observer.StartTime.ToUniversalTime());
            Assert.False(target.HasExited);
            Action<Process> terminate = process =>
            {
                Assert.Same(observer, process);
                throw new InvalidOperationException("controlled observer termination failure");
            };
            terminateField.SetValue(binding, terminate);
            processField.SetValue(binding, observer);
            Assert.Null(coordinatorField.GetValue(binding));

            var capture = bindingType.GetMethod(method, BindingFlags.Instance | BindingFlags.NonPublic,
                binder: null, types: [typeof(JsonElement), typeof(CancellationToken)], modifiers: null)!;
            var request = JsonSerializer.SerializeToElement(new JsonObject { ["sceneRequest"] = new JsonObject(), ["element"] = new JsonObject() });
            var result = await Assert.IsAssignableFrom<Task<JsonObject>>(capture.Invoke(binding, [request, CancellationToken.None])).WaitAsync(ObservationTimeout);
            Assert.Equal("tool_error", result["kind"]?.GetValue<string>());
            Assert.Equal(tool, result["tool"]?.GetValue<string>());
            Assert.Equal("OBSERVER_UNAVAILABLE", result["code"]?.GetValue<string>());
            Assert.Null(coordinatorField.GetValue(binding));
            Assert.Same(slot, harness.OwnedSlot(token));
            Assert.Same(observer, processField.GetValue(binding));
            Assert.False(handle.IsClosed);
            Assert.False(target.HasExited);
            Assert.Null(result["artifacts"]);
            Assert.Null(result["captureId"]);
        }
        finally
        {
            if (target is not null) await Record.ExceptionAsync(() => FixtureProcess.StopOwnedTargetAsync(target));
            if (token is not null) await Record.ExceptionAsync(async () => await harness.CallAsync("stop_debug", SessionArguments(token), "observer-capture-cleanup").WaitAsync(ObservationTimeout));
            if (observer is not null) Record.Exception(observer.Dispose);
            if (target is not null) Record.Exception(target.Dispose);
            await Record.ExceptionAsync(async () => await harness.DisposeAsync().AsTask().WaitAsync(ObservationTimeout));
        }
    }

    [Fact]
    public async Task LegacyGridRange_ExpiredLeaseTransfersOnlyAfterWriteReturns()
    {
        if (!OperatingSystem.IsWindows()) return;
        const string muxA = "range-owner-a";
        const string muxB = "range-owner-b";
        const string rangeId = "range-owner-select";
        var previousTimeout = Environment.GetEnvironmentVariable("NETCOREDBG_SESSION_TIMEOUT");
        Environment.SetEnvironmentVariable("NETCOREDBG_SESSION_TIMEOUT", "60");
        try
        {
            await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(
                SupportsTerminate: true, SuppressLifecycleEvents: true));
            harness.EnableLegacyCompat();
            var started = Content(await harness.CallLegacyWithMetaAsync("start_debug", new JsonObject
            {
                ["program"] = harness.ProgramPath,
                ["pre_build"] = false,
            }, "range-owner-start", muxA).WaitAsync(ObservationTimeout));
            Assert.True(started["data"]?["success"]?.GetValue<bool>());
            var sample = harness.InstallLegacyWindowSample(muxA);
            await sample.WaitAsync(ObservationTimeout);
            using var cancel = new CancellationTokenSource();
            var range = harness.CallLegacyWithMetaAsync("ui_grid", new JsonObject
            {
                ["action"] = "select_range",
                ["automation_id"] = "Orders",
                ["start_index"] = 0,
                ["end_index"] = 1,
            }, rangeId, muxA, cancel.Token);
            try
            {
                using var admission = new CancellationTokenSource(ObservationTimeout);
                while (!harness.HasLegacyUiRequest(rangeId))
                {
                    Assert.False(range.IsCompleted);
                    await Task.Delay(10, admission.Token);
                }
                Environment.SetEnvironmentVariable("NETCOREDBG_SESSION_TIMEOUT", "1");
                await harness.ExpireLegacyOwnerForTestAsync();

                var denied = Content(await harness.CallLegacyWithMetaAsync("clear_trace_log", new JsonObject(),
                    "range-owner-denied", muxB).WaitAsync(ObservationTimeout));
                Assert.Contains("owned by another agent", denied["error"]?.GetValue<string>(), StringComparison.OrdinalIgnoreCase);
                Assert.False(range.IsCompleted);
            }
            finally
            {
                cancel.Cancel();
                try { await Assert.ThrowsAnyAsync<OperationCanceledException>(() => range.WaitAsync(ObservationTimeout)); }
                finally { sample.Release(); }
            }

            await harness.ExpireLegacyOwnerForTestAsync();
            var transferred = Content(await harness.CallLegacyWithMetaAsync("clear_trace_log", new JsonObject(),
                "range-owner-transfer", muxB).WaitAsync(ObservationTimeout));
            Assert.Null(transferred["error"]);
            Assert.Equal(muxB, harness.LegacyOwnerForTest());
        }
        finally { Environment.SetEnvironmentVariable("NETCOREDBG_SESSION_TIMEOUT", previousTimeout); }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task LegacyUiHelperDrain_ExpiredLeaseTransfersOnlyAfterRetirement(bool holdDrain)
    {
        if (!OperatingSystem.IsWindows()) return;
        const string muxA = "helper-owner-a";
        const string muxB = "helper-owner-b";
        var previousTimeout = Environment.GetEnvironmentVariable("NETCOREDBG_SESSION_TIMEOUT");
        Environment.SetEnvironmentVariable("NETCOREDBG_SESSION_TIMEOUT", "1");
        var release = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        try
        {
            await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(
                SupportsTerminate: true, SuppressLifecycleEvents: true));
            harness.EnableLegacyCompat();
            var started = Content(await harness.CallLegacyWithMetaAsync("start_debug", new JsonObject
            {
                ["program"] = harness.ProgramPath,
                ["pre_build"] = false,
            }, "helper-handoff-start", muxA).WaitAsync(ObservationTimeout));
            Assert.True(started["data"]?["success"]?.GetValue<bool>());
            var token = harness.LegacySessionId;
            try
            {
                if (holdDrain)
                {
                    var ui = harness.UiOwner(token);
                    var uiType = ui.GetType();
                    uiType.GetField("_drainCompletion", BindingFlags.Instance | BindingFlags.NonPublic)!
                        .SetValue(ui, (Func<Task, Task>)(_ => release.Task));
                    var identityType = uiType.Assembly.GetType("NetCoreDbg.Mcp.Stateless.NativeScene.NativeSceneTargetIdentity", throwOnError: true)!;
                    var identity = Activator.CreateInstance(identityType, BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic,
                        binder: null, args: [1, "controlled-target", harness.Fixture.ExecutablePath, new string('0', 64), null, null], culture: null)!;
                    using var cancellation = new CancellationTokenSource();
                    var observe = uiType.GetMethod("ObserveAsync", BindingFlags.Instance | BindingFlags.NonPublic)!;
                    var pending = Assert.IsAssignableFrom<Task<JsonObject>>(observe.Invoke(ui,
                        [harness.Fixture.ExecutablePath, identity, 1L, 1, 1, (Func<bool>)(() => { cancellation.Cancel(); return true; }), cancellation.Token]));
                    var outcome = await pending.WaitAsync(ObservationTimeout);
                    Assert.Equal("UI_DISCOVERY_CLEANUP_UNCONFIRMED", outcome["code"]?.GetValue<string>());
                    var retained = uiType.GetField("_pendingCleanup", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(ui)!;
                    var helper = Assert.IsType<Process>(retained.GetType().GetProperty("Process")!.GetValue(retained));
                    Assert.True(helper.HasExited);
                    var handle = helper.SafeHandle;
                    var drains = Assert.IsAssignableFrom<Task>(uiType.GetField("_pendingDrains", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(ui));
                    var before = await harness.Fixture.ReadTranscriptAsync();
                    await harness.ExpireLegacyOwnerForTestAsync();
                    var denied = Content(await harness.CallLegacyWithMetaAsync("stop_debug", new JsonObject(),
                        "helper-handoff-denied", muxB).WaitAsync(ObservationTimeout));
                    Assert.Contains("owned by another agent", denied["error"]?.GetValue<string>(), StringComparison.OrdinalIgnoreCase);
                    Assert.Equal(before.Count, (await harness.Fixture.ReadTranscriptAsync()).Count);
                    Assert.False(handle.IsClosed);
                    release.TrySetResult();
                    await drains.WaitAsync(ObservationTimeout);

                    var transferred = Content(await harness.CallLegacyWithMetaAsync("clear_trace_log", new JsonObject(),
                        "helper-handoff-transfer", muxB).WaitAsync(ObservationTimeout));
                    Assert.Null(transferred["error"]);
                    Assert.True(handle.IsClosed);
                }
                else await harness.ExpireLegacyOwnerForTestAsync();

                var stopped = Content(await harness.CallLegacyWithMetaAsync("stop_debug", new JsonObject(),
                    "helper-handoff-stop", muxB).WaitAsync(ObservationTimeout));
                Assert.Null(stopped["error"]);
                Assert.Null(harness.OwnedSlot(token));
            }
            finally { release.TrySetResult(); }
        }
        finally { Environment.SetEnvironmentVariable("NETCOREDBG_SESSION_TIMEOUT", previousTimeout); }
    }

    [Fact]
    public async Task StopDebug_RealUiHelperDrainRetainsOwnerUntilRetry()
    {
        if (!OperatingSystem.IsWindows()) return;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(
            SupportsTerminate: true, SuppressLifecycleEvents: true));
        var reached = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var release = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        using var cancellation = new CancellationTokenSource();
        string? token = null;
        IAsyncDisposable? uiOwner = null;
        Task<JsonObject>? pending = null;
        try
        {
            var started = Content(await harness.CallAsync("start_debug", new JsonObject { ["program"] = harness.ProgramPath }, "real-helper-start").WaitAsync(ObservationTimeout));
            token = Assert.IsType<string>(started["debugSessionId"]?.GetValue<string>());
            var slot = harness.OwnedSlot(token);
            Assert.NotNull(slot);
            var ui = harness.UiOwner(token);
            uiOwner = Assert.IsAssignableFrom<IAsyncDisposable>(ui);
            var uiType = ui.GetType();
            async Task HoldDrain(Task drained)
            {
                Assert.True(drained.IsCompletedSuccessfully);
                reached.TrySetResult();
                await release.Task;
            }
            uiType.GetField("_drainCompletion", BindingFlags.Instance | BindingFlags.NonPublic)!.SetValue(ui, (Func<Task, Task>)HoldDrain);
            var identityType = uiType.Assembly.GetType("NetCoreDbg.Mcp.Stateless.NativeScene.NativeSceneTargetIdentity", throwOnError: true)!;
            var identity = Activator.CreateInstance(identityType, BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic,
                binder: null, args: [1, "controlled-target", harness.Fixture.ExecutablePath, new string('0', 64), null, null], culture: null)!;
            var observe = uiType.GetMethod("ObserveAsync", BindingFlags.Instance | BindingFlags.NonPublic)!;
            pending = Assert.IsAssignableFrom<Task<JsonObject>>(observe.Invoke(ui,
                [harness.Fixture.ExecutablePath, identity, 1L, 1, 1, (Func<bool>)(() => { cancellation.Cancel(); return true; }), cancellation.Token]));
            await reached.Task.WaitAsync(TimeSpan.FromSeconds(15));
            Assert.Equal("UI_DISCOVERY_CLEANUP_UNCONFIRMED", (await pending.WaitAsync(TimeSpan.FromSeconds(15)))["code"]?.GetValue<string>());
            var retained = uiType.GetField("_pendingCleanup", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(ui)!;
            var helper = Assert.IsType<Process>(retained.GetType().GetProperty("Process", BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic)!.GetValue(retained));
            Assert.True(helper.HasExited);
            var handle = helper.SafeHandle;
            Assert.False(handle.IsClosed);

            var first = await harness.CallAsync("stop_debug", SessionArguments(token), "real-helper-first").WaitAsync(ObservationTimeout);
            Assert.True(first.IsError == true);
            Assert.Equal("DEBUG_SESSION_CLEANUP_UNCONFIRMED", Content(first)["error"]?.GetValue<string>());
            Assert.Same(slot, harness.OwnedSlot(token));
            Assert.False(handle.IsClosed);
            release.TrySetResult();
            var drains = Assert.IsAssignableFrom<Task>(uiType.GetField("_pendingDrains", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(ui));
            await drains.WaitAsync(ObservationTimeout);
            var retry = await harness.CallAsync("stop_debug", SessionArguments(token), "real-helper-retry").WaitAsync(ObservationTimeout);
            Assert.False(retry.IsError == true);
            Assert.Equal("stop_debug_success", Content(retry)["kind"]?.GetValue<string>());
            Assert.Null(harness.OwnedSlot(token));
            Assert.True(handle.IsClosed);
            var transcript = await harness.Fixture.ReadTranscriptAsync();
            Assert.Single(transcript, static entry => entry.Kind == "request" && entry.Command == "terminate");
            Assert.Single(transcript, static entry => entry.Kind == "request" && entry.Command == "disconnect");
        }
        finally
        {
            release.TrySetResult();
            if (pending is not null) await Record.ExceptionAsync(async () => await pending.WaitAsync(TimeSpan.FromSeconds(15)));
            if (uiOwner is not null) await Record.ExceptionAsync(async () => await uiOwner.DisposeAsync().AsTask().WaitAsync(ObservationTimeout));
            if (token is not null) await Record.ExceptionAsync(async () => await harness.CallAsync("stop_debug", SessionArguments(token), "real-helper-cleanup").WaitAsync(ObservationTimeout));
        }
    }

    [Fact]
    public async Task HostShutdown_CleanupFailureRetainsOwnerForRetryWithoutRepeatingDebuggerStop()
    {
        var disposeAttempts = 0;
        await using var harness = await RegistryHostHarness.CreateAsync(
            new FixtureConfiguration(SupportsTerminate: true, SuppressLifecycleEvents: true),
            disposeSession: session =>
            {
                if (Interlocked.Increment(ref disposeAttempts) == 1)
                    return ValueTask.FromException(new InvalidOperationException("controlled disposal failure"));
                return RegistryHostHarness.DisposeSessionAsync(session);
            });
        var started = Content(await harness.CallAsync("start_debug", new JsonObject { ["program"] = harness.ProgramPath }, "shutdown-retry-start").WaitAsync(ObservationTimeout));
        Assert.Equal("start_debug_success", started["kind"]?.GetValue<string>());
        var token = Assert.IsType<string>(started["debugSessionId"]?.GetValue<string>());
        var owner = harness.OwnedSlot(token);
        Assert.NotNull(owner);

        var failure = await Record.ExceptionAsync(() => harness.StopAsync(CancellationToken.None).WaitAsync(ObservationTimeout));
        Assert.NotNull(failure);
        Assert.IsNotType<TimeoutException>(failure);
        Assert.Same(owner, harness.OwnedSlot(token));
        Assert.Equal(1, Volatile.Read(ref disposeAttempts));
        var afterFirst = await harness.Fixture.ReadTranscriptAsync();
        Assert.Single(afterFirst, static entry => entry.Kind == "request" && entry.Command == "terminate");
        Assert.Single(afterFirst, static entry => entry.Kind == "request" && entry.Command == "disconnect");

        await harness.StopAsync(CancellationToken.None).WaitAsync(ObservationTimeout);
        Assert.Equal(2, Volatile.Read(ref disposeAttempts));
        Assert.Null(harness.OwnedSlot(token));
        var afterRetry = await harness.Fixture.ReadTranscriptAsync();
        Assert.Single(afterRetry, static entry => entry.Kind == "request" && entry.Command == "terminate");
        Assert.Single(afterRetry, static entry => entry.Kind == "request" && entry.Command == "disconnect");
    }

    [Fact]
    public async Task HostShutdown_AttachedDrainFailureRetainsOwnerAndRetryDetachesOnce()
    {
        if (!OperatingSystem.IsWindows()) return;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(
            SupportsTerminate: true, SuppressLifecycleEvents: true));
        harness.EnableLegacyCompat();
        using var target = harness.Fixture.StartOwnedTarget();
        using var observation = new CancellationTokenSource(TimeSpan.FromSeconds(15));
        object? slot = null;
        Process? adapter = null;
        Task? shutdown = null;
        try
        {
            var attached = Content(await harness.CallLegacyAsync("attach_debug", new JsonObject { ["process_id"] = target.Id }, "attach-drain-failure-start").WaitAsync(observation.Token));
            Assert.True(attached["data"]?["success"]?.GetValue<bool>());
            var token = harness.LegacySessionId;
            slot = harness.OwnedSlot(token);
            Assert.NotNull(slot);
            var startup = Assert.Single(await harness.Fixture.ReadTranscriptAsync(), static entry => entry.Kind == "startup");
            adapter = Process.GetProcessById(Assert.IsType<int>(startup.ProcessId));
            Assert.Equal(startup.ProcessStartTimeUtcTicks, adapter.StartTime.ToUniversalTime().Ticks);
            var drainField = slot!.GetType().GetField("_attachDrain", BindingFlags.Instance | BindingFlags.NonPublic)!;
            var originalDrain = Assert.IsAssignableFrom<Func<Task>>(drainField.GetValue(slot));
            var drainAttempts = 0;
            Func<Task> failOnce = () => Interlocked.Increment(ref drainAttempts) == 1
                ? Task.FromException(new InvalidOperationException("controlled attached drain failure"))
                : originalDrain();
            drainField.SetValue(slot, failOnce);

            shutdown = harness.StopAsync(CancellationToken.None);
            var failure = await Record.ExceptionAsync(() => shutdown.WaitAsync(observation.Token));
            Assert.NotNull(failure);
            Assert.IsNotType<OperationCanceledException>(failure);
            harness.AcceptObservedShutdownFailure(failure!);
            Assert.Same(slot, harness.OwnedSlot(token));
            Assert.Equal(1, Volatile.Read(ref drainAttempts));
            Assert.DoesNotContain(await harness.Fixture.ReadTranscriptAsync(), static entry => entry.Kind == "request" && entry.Command == "disconnect");

            await FixtureProcess.StopOwnedTargetAsync(target);
            await harness.StopAsync(CancellationToken.None).WaitAsync(observation.Token);
            Assert.Null(harness.OwnedSlot(token));
            Assert.Equal(2, Volatile.Read(ref drainAttempts));
            var transcript = await harness.Fixture.ReadTranscriptAsync();
            Assert.Single(transcript, static entry => entry.Kind == "request" && entry.Command == "disconnect");
            Assert.DoesNotContain(transcript, static entry => entry.Kind == "request" && entry.Command == "terminate");
        }
        finally
        {
            await FixtureProcess.StopOwnedTargetAsync(target);
            if (slot is not null)
            {
                var close = slot.GetType().GetMethod("CloseAndDrainAsync", BindingFlags.Instance | BindingFlags.NonPublic)!;
                var cleanup = Assert.IsAssignableFrom<Task>(close.Invoke(slot, [CancellationToken.None]));
                await cleanup.WaitAsync(TimeSpan.FromSeconds(15));
                if (adapter is not null) await adapter.WaitForExitAsync().WaitAsync(TimeSpan.FromSeconds(15));
                harness.Fixture.MarkCleanupConfirmed();
            }
            if (shutdown is not null)
            {
                var shutdownFailure = await Record.ExceptionAsync(() => shutdown.WaitAsync(TimeSpan.FromSeconds(15)));
                if (shutdownFailure is not null and not TimeoutException)
                    harness.AcceptObservedShutdownFailure(shutdownFailure);
            }
            adapter?.Dispose();
        }
    }

    [Fact]
    public async Task LegacyAttach_ConcurrentStopAndShutdownJoinOneDetach()
    {
        if (!OperatingSystem.IsWindows()) return;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(
            SupportsTerminate: true, SuppressLifecycleEvents: true, BlockGracefulShutdown: true));
        harness.EnableLegacyCompat();
        using var target = harness.Fixture.StartOwnedTarget();
        using var observation = new CancellationTokenSource(TimeSpan.FromSeconds(10));
        using var shutdownCancellation = new CancellationTokenSource();
        Task? shutdown = null;
        try
        {
            var attached = Content(await harness.CallLegacyAsync("attach_debug", new JsonObject { ["process_id"] = target.Id }, "attach-shared-start"));
            Assert.True(attached["data"]?["success"]?.GetValue<bool>());
            var hover = Content(await harness.CallLegacyAsync("ui_hover", new JsonObject(), "attach-has-no-stealth"));
            Assert.Contains("owned local launch", (string?)hover["error"]);
            var restart = Content(await harness.CallLegacyAsync("restart_debug", new JsonObject { ["rebuild"] = false }, "attach-cannot-restart"));
            Assert.Contains("An attached session cannot be restarted", (string?)restart["error"]);
            using var adapter = Process.GetProcessById(await harness.Fixture.GetProcessIdAsync(observation.Token));
            var startup = Assert.Single(await harness.Fixture.ReadTranscriptAsync(), static entry => entry.Kind == "startup");
            Assert.Equal(startup.ProcessStartTimeUtcTicks, adapter.StartTime.ToUniversalTime().Ticks);
            var termination = Content(await harness.CallLegacyAsync("terminate_debug", new JsonObject(), "attach-refuses-terminate"));
            Assert.Contains("externally owned", termination["error"]?.GetValue<string>(), StringComparison.Ordinal);
            Assert.False(target.HasExited);
            Assert.DoesNotContain(await harness.Fixture.ReadTranscriptAsync(),
                static entry => entry.Kind == "request" && entry.Command == "terminate");
            var stop = harness.CallLegacyAsync("stop_debug", new JsonObject(), "attach-shared-stop");
            while (!(await harness.Fixture.ReadTranscriptAsync()).Any(static entry => entry.Kind == "request" && entry.Command == "disconnect"))
                await Task.Delay(10, observation.Token);
            shutdown = harness.StopAsync(shutdownCancellation.Token);
            shutdownCancellation.Cancel();
            Assert.False(adapter.HasExited);
            var pending = await harness.Fixture.ReadTranscriptAsync();
            var detach = JsonNode.Parse(Assert.Single(pending, static entry => entry.Kind == "request" && entry.Command == "disconnect").RawPayload!)!;
            Assert.False(detach["arguments"]?["terminateDebuggee"]?.GetValue<bool>());
            Assert.DoesNotContain(pending, static entry => entry.Kind == "request" && entry.Command == "terminate");
            harness.Fixture.ReleaseGracefulShutdown();
            var stopped = Content(await stop.WaitAsync(TimeSpan.FromSeconds(10)));
            Assert.Contains("unconfirmed", stopped["error"]?.GetValue<string>(), StringComparison.OrdinalIgnoreCase);
            Assert.False(target.HasExited);
            Assert.False(shutdown.IsCompleted);
            await FixtureProcess.StopOwnedTargetAsync(target);
            try { await shutdown.WaitAsync(TimeSpan.FromSeconds(10)); }
            catch (OperationCanceledException) when (shutdownCancellation.IsCancellationRequested) { }
            await adapter.WaitForExitAsync(observation.Token);
            var transcript = await harness.Fixture.ReadTranscriptAsync();
            Assert.Single(transcript, static entry => entry.Kind == "request" && entry.Command == "disconnect");
            Assert.DoesNotContain(transcript, static entry => entry.Kind == "request" && entry.Command == "terminate");
        }
        finally
        {
            harness.Fixture.ReleaseGracefulShutdown();
            await FixtureProcess.StopOwnedTargetAsync(target);
            if (shutdown is not null) await Record.ExceptionAsync(async () => await shutdown.WaitAsync(TimeSpan.FromSeconds(10)));
        }
    }

    [Fact]
    public async Task LegacyAttach_TargetExitDuringPendingHandshakeDoesNotForceAdapter()
    {
        if (!OperatingSystem.IsWindows()) return;
        var script = new JsonObject
        {
            ["disconnect"] = new JsonObject
            {
                ["entries"] = new JsonArray(),
                ["waitForRelease"] = true,
                ["releaseGate"] = "stackTrace",
            },
        };
        await using var harness = await RegistryHostHarness.CreateAsync(
            new FixtureConfiguration(SupportsTerminate: true, SuppressLifecycleEvents: true),
            holdLaunchResponse: true, outputScript: script);
        harness.EnableLegacyCompat();
        using var target = harness.Fixture.StartOwnedTarget();
        using var observation = new CancellationTokenSource(TimeSpan.FromSeconds(10));
        using var shutdownCancellation = new CancellationTokenSource();
        var attach = harness.CallLegacyAsync("attach_debug", new JsonObject { ["process_id"] = target.Id }, "attach-pending-start");
        Task? shutdown = null;
        Process? adapter = null;
        try
        {
            await harness.Fixture.WaitForTranscriptKindAsync("attach-gated", observation.Token);
            await harness.Fixture.WaitForTranscriptKindAsync("launch-response-gated", observation.Token);
            var startup = Assert.Single(await harness.Fixture.ReadTranscriptAsync(), static entry => entry.Kind == "startup");
            adapter = Process.GetProcessById(Assert.IsType<int>(startup.ProcessId));
            Assert.Equal(startup.ProcessStartTimeUtcTicks, adapter.StartTime.ToUniversalTime().Ticks);
            await FixtureProcess.StopOwnedTargetAsync(target);
            shutdown = harness.StopAsync(shutdownCancellation.Token);
            shutdownCancellation.Cancel();
            Assert.False(adapter.HasExited);
            harness.Fixture.ReleaseThreadsResponse();
            await harness.Fixture.WaitForTranscriptKindAsync("output-disconnect-gated", observation.Token);
            Assert.False(adapter.HasExited);
            var pending = await harness.Fixture.ReadTranscriptAsync();
            var detach = JsonNode.Parse(Assert.Single(pending, static entry => entry.Kind == "request" && entry.Command == "disconnect").RawPayload!)!;
            Assert.False(detach["arguments"]?["terminateDebuggee"]?.GetValue<bool>());
            Assert.DoesNotContain(pending, static entry => entry.Kind == "request" && entry.Command == "terminate");
            harness.Fixture.ReleaseStackTraceResponse();
            await harness.Fixture.WaitForTranscriptKindAsync("disconnect-response", observation.Token);
            await adapter.WaitForExitAsync(observation.Token);
            var completed = await harness.Fixture.ReadTranscriptAsync();
            Assert.Single(completed, static entry => entry.Kind == "request" && entry.Command == "disconnect");
        }
        finally
        {
            harness.Fixture.ReleaseThreadsResponse();
            harness.Fixture.ReleaseStackTraceResponse();
            await FixtureProcess.StopOwnedTargetAsync(target);
            await Record.ExceptionAsync(async () => await attach.WaitAsync(TimeSpan.FromSeconds(10)));
            if (shutdown is not null) await Record.ExceptionAsync(async () => await shutdown.WaitAsync(TimeSpan.FromSeconds(10)));
            adapter?.Dispose();
        }
    }

    [Fact]
    public async Task LegacyWriteMemory_AttachedStaleWriteReturnsUnknownWhileTargetLives()
    {
        if (!OperatingSystem.IsWindows()) return;
        var script = new JsonObject
        {
            ["breakpointCapabilities"] = new JsonObject { ["supportsWriteMemoryRequest"] = true },
            ["memoryWriteMode"] = "stale",
        };
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(LifecycleMode: "all-stop"), outputScript: script);
        harness.EnableLegacyCompat();
        using var target = harness.Fixture.StartOwnedTarget();
        using var observation = new CancellationTokenSource(TimeSpan.FromSeconds(10));
        Task<CallToolResult>? pending = null;
        try
        {
            var attached = Content(await harness.CallLegacyAsync("attach_debug", new JsonObject { ["process_id"] = target.Id }, "write-attach-start"));
            Assert.True(attached["data"]?["success"]?.GetValue<bool>());
            await harness.Fixture.WaitForEventAsync("stopped", observation.Token);
            _ = await harness.CallLegacyAsync("get_threads", new JsonObject(), "write-attach-barrier");
            var before = (await harness.Fixture.ReadTranscriptAsync()).Count;
            pending = harness.CallLegacyAsync("write_memory", new JsonObject { ["memory_reference"] = "0x1234", ["data"] = "AQID" }, "write-attach-stale");
            await harness.Fixture.WaitForTranscriptKindAsync("memory-write-response-gated", observation.Token);
            _ = await harness.CallLegacyAsync("get_threads", new JsonObject(), "write-attach-stale-barrier");
            harness.Fixture.ReleaseStackTraceResponse();
            var result = Content(await pending.WaitAsync(TimeSpan.FromSeconds(3)));
            var error = Assert.IsType<string>(result["error"]?.GetValue<string>());
            Assert.Contains("unknown", error, StringComparison.OrdinalIgnoreCase);
            Assert.Contains("do not retry", error, StringComparison.OrdinalIgnoreCase);
            Assert.False(result.ContainsKey("data"));
            Assert.False(target.HasExited);
            Assert.Single((await harness.Fixture.ReadTranscriptAsync()).Skip(before), static entry => entry.Kind == "request" && entry.Command == "writeMemory");
        }
        finally
        {
            harness.Fixture.ReleaseStackTraceResponse();
            await FixtureProcess.StopOwnedTargetAsync(target);
            if (pending is not null) await Record.ExceptionAsync(async () => await pending.WaitAsync(TimeSpan.FromSeconds(10)));
            await Record.ExceptionAsync(async () => await harness.CallLegacyAsync("stop_debug", new JsonObject(), "write-attach-drain").WaitAsync(TimeSpan.FromSeconds(10)));
            await Record.ExceptionAsync(async () => await harness.CallLegacyAsync("stop_debug", new JsonObject(), "write-attach-cleanup").WaitAsync(TimeSpan.FromSeconds(10)));
        }
    }

    [Fact]
    public async Task LegacyWriteMemory_CancelledBeforeAdmissionKeepsSessionAndDoesNotWrite()
    {
        var script = new JsonObject { ["breakpointCapabilities"] = new JsonObject { ["supportsWriteMemoryRequest"] = true } };
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(LifecycleMode: "all-stop"), outputScript: script);
        harness.EnableLegacyCompat();
        using var observation = new CancellationTokenSource(TimeSpan.FromSeconds(10));
        using var caller = new CancellationTokenSource();
        Task<CallToolResult>? pending = null;
        SemaphoreSlim? admission = null;
        var held = false;
        try
        {
            var started = Content(await harness.CallLegacyAsync("start_debug", new JsonObject { ["program"] = harness.ProgramPath, ["pre_build"] = false }, "write-cancel-start"));
            Assert.True(started["data"]?["success"]?.GetValue<bool>());
            await harness.Fixture.WaitForEventAsync("stopped", observation.Token);
            _ = await harness.CallLegacyAsync("get_threads", new JsonObject(), "write-cancel-barrier");
            var before = (await harness.Fixture.ReadTranscriptAsync()).Count;
            admission = harness.LegacySessionAdmissionGate;
            await admission.WaitAsync(observation.Token);
            held = true;
            pending = harness.CallLegacyAsync("write_memory", new JsonObject { ["memory_reference"] = "0x1234", ["data"] = "AQID" }, "write-cancel-before-admission", caller.Token);
            Assert.False(pending.IsCompleted);
            caller.Cancel();
            admission.Release();
            held = false;
            await Assert.ThrowsAnyAsync<OperationCanceledException>(async () => await pending.WaitAsync(observation.Token));
            var state = Content(await harness.CallLegacyAsync("get_threads", new JsonObject(), "write-cancel-still-usable").WaitAsync(observation.Token));
            Assert.NotNull(state["data"]);
            var after = (await harness.Fixture.ReadTranscriptAsync()).Skip(before).ToArray();
            Assert.DoesNotContain(after, static entry => entry.Kind == "request" && entry.Command is "writeMemory" or "terminate" or "disconnect");
        }
        finally
        {
            if (held) admission!.Release();
            if (pending is not null) await Record.ExceptionAsync(async () => await pending.WaitAsync(TimeSpan.FromSeconds(10)));
            await Record.ExceptionAsync(async () => await harness.CallLegacyAsync("stop_debug", new JsonObject(), "write-cancel-cleanup").WaitAsync(TimeSpan.FromSeconds(10)));
        }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task LegacyAttach_CloseBeforeAdmissionNeverWritesAttachLater(bool registryShutdown)
    {
        if (!OperatingSystem.IsWindows()) return;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(
            SupportsTerminate: true, SuppressLifecycleEvents: true, SetExceptionBreakpointsResponseMode: "hold-first"));
        harness.EnableLegacyCompat();
        using var target = harness.Fixture.StartOwnedTarget();
        using var observation = new CancellationTokenSource(TimeSpan.FromSeconds(10));
        using var caller = new CancellationTokenSource();
        var attach = harness.CallLegacyAsync("attach_debug", new JsonObject { ["process_id"] = target.Id }, "attach-close-before-write", caller.Token);
        Task? shutdown = null;
        try
        {
            await harness.Fixture.WaitForTranscriptKindAsync("exception-filters-response-gated", observation.Token);
            if (registryShutdown) shutdown = harness.StopAsync(CancellationToken.None);
            else caller.Cancel();
            harness.Fixture.ReleaseNextResponse();
            var result = await Record.ExceptionAsync(async () =>
                Assert.NotNull(Content(await attach.WaitAsync(observation.Token))["error"]));
            Assert.True(result is null or OperationCanceledException, result?.ToString());
            Assert.False(target.HasExited);
            var transcript = await harness.Fixture.ReadTranscriptAsync();
            Assert.DoesNotContain(transcript, static entry => entry.Kind == "request" && entry.Command is "attach" or "disconnect");
            await (shutdown ??= harness.StopAsync(CancellationToken.None)).WaitAsync(observation.Token);
        }
        finally
        {
            harness.Fixture.ReleaseNextResponse();
            await FixtureProcess.StopOwnedTargetAsync(target);
            await Record.ExceptionAsync(async () => await attach.WaitAsync(TimeSpan.FromSeconds(10)));
            if (shutdown is not null) await Record.ExceptionAsync(() => shutdown.WaitAsync(TimeSpan.FromSeconds(10)));
        }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task LegacyAttach_LateReplyStillAllowsOnePassiveDisconnect(bool targetExitsBeforeReply)
    {
        if (!OperatingSystem.IsWindows()) return;
        object? session = null;
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(
            SupportsTerminate: true, SuppressLifecycleEvents: true), holdLaunchResponse: true,
            beforeAttachInitializeForTest: value =>
            {
                session = value;
                value.GetType().GetField("_requestTimeout", BindingFlags.Instance | BindingFlags.NonPublic)!
                    .SetValue(value, TimeSpan.FromSeconds(2));
                if (targetExitsBeforeReply)
                    value.GetType().GetField("_stopTimeout", BindingFlags.Instance | BindingFlags.NonPublic)!
                        .SetValue(value, TimeSpan.FromMilliseconds(750));
            });
        harness.EnableLegacyCompat();
        using var target = harness.Fixture.StartOwnedTarget();
        using var observation = new CancellationTokenSource(ObservationTimeout);
        using var caller = new CancellationTokenSource();
        var attach = harness.CallLegacyAsync("attach_debug", new JsonObject { ["process_id"] = target.Id }, "attach-late-reply", caller.Token);
        try
        {
            await harness.Fixture.WaitForTranscriptKindAsync("launch-response-gated", observation.Token);
            var handshake = Assert.IsAssignableFrom<Task>(session!.GetType().GetProperty("AttachOperation", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(session));
            caller.Cancel();
            var result = await Record.ExceptionAsync(async () =>
                Assert.NotNull(Content(await attach.WaitAsync(observation.Token))["error"]));
            Assert.True(result is null or OperationCanceledException, result?.ToString());
            Assert.NotSame(handshake, await Task.WhenAny(handshake, Task.Delay(TimeSpan.FromSeconds(3), observation.Token)));
            Assert.DoesNotContain(await harness.Fixture.ReadTranscriptAsync(), static entry => entry.Kind == "request" && entry.Command == "disconnect");
            if (targetExitsBeforeReply)
            {
                var token = harness.LegacySessionId;
                Assert.NotNull(harness.OwnedSlot(token));
                using var adapter = Process.GetProcessById(await harness.Fixture.GetProcessIdAsync(observation.Token));
                await FixtureProcess.StopOwnedTargetAsync(target);
                var exchange = await Record.ExceptionAsync(() => handshake.WaitAsync(ObservationTimeout));
                Assert.True(exchange is OperationCanceledException && handshake.IsCanceled,
                    $"The target exited but the pending exchange was not abandoned: {exchange}");
                await harness.StopAsync(CancellationToken.None).WaitAsync(ObservationTimeout);
                Assert.Null(harness.OwnedSlot(token));
                await adapter.WaitForExitAsync().WaitAsync(ObservationTimeout);
                Assert.DoesNotContain(await harness.Fixture.ReadTranscriptAsync(), static entry => entry.Kind == "request" && entry.Command is "disconnect" or "terminate");
                return;
            }
            harness.Fixture.ReleaseThreadsResponse();
            await harness.Fixture.WaitForTranscriptKindAsync("disconnect-response", observation.Token);
            Assert.False(target.HasExited);
            var transcript = await harness.Fixture.ReadTranscriptAsync();
            var frame = Assert.Single(transcript, static entry => entry.Kind == "request" && entry.Command == "disconnect");
            Assert.False(JsonNode.Parse(frame.RawPayload!)!["arguments"]?["terminateDebuggee"]?.GetValue<bool>());
            Assert.DoesNotContain(transcript, static entry => entry.Kind == "request" && entry.Command == "terminate");
        }
        finally
        {
            harness.Fixture.ReleaseThreadsResponse();
            await FixtureProcess.StopOwnedTargetAsync(target);
            await Record.ExceptionAsync(() => attach.WaitAsync(TimeSpan.FromSeconds(10)));
        }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task LegacyAttach_JobDrainRetryDoesNotReplayDisconnect(bool targetExitedBeforeStop)
    {
        if (!OperatingSystem.IsWindows()) return;
        var observations = new List<object>();
        void Observe(object job)
        {
            observations.Add(job);
            if (observations.Count == 1) throw new IOException("Controlled attach job drain refusal.");
        }
        var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(
            SupportsTerminate: true, SuppressLifecycleEvents: true), jobObservationForTest: Observe);
        Exception? assertionFailure = null;
        try
        {
            harness.EnableLegacyCompat();
            using var target = harness.Fixture.StartOwnedTarget();
            var attached = Content(await harness.CallLegacyAsync("attach_debug", new JsonObject { ["process_id"] = target.Id },
                "attach-job-retry").WaitAsync(ObservationTimeout));
            Assert.True(attached["data"]?["success"]?.GetValue<bool>());
            var token = harness.LegacySessionId;
            var slot = harness.OwnedSlot(token);
            Assert.NotNull(slot);
            if (targetExitedBeforeStop) await FixtureProcess.StopOwnedTargetAsync(target);
            var shutdown = harness.StopAsync(CancellationToken.None);
            if (!targetExitedBeforeStop)
            {
                using var observation = new CancellationTokenSource(ObservationTimeout);
                try
                {
                    await harness.Fixture.WaitForTranscriptKindAsync("disconnect-response", observation.Token);
                    Assert.False(target.HasExited);
                }
                finally { await FixtureProcess.StopOwnedTargetAsync(target); }
            }
            var first = await Record.ExceptionAsync(() => shutdown.WaitAsync(ObservationTimeout));
            Assert.NotNull(first);
            harness.AcceptObservedShutdownFailure(first);
            if (!first.ToString().Contains("Controlled attach job drain refusal.", StringComparison.Ordinal))
                throw new InvalidOperationException($"Shutdown failed before the injected drain boundary; job observations: {observations.Count}.", first);
            Assert.Same(slot, harness.OwnedSlot(token));
            var job = Assert.Single(observations);
            Assert.False(JobHandle(job).IsClosed);

            await harness.StopAsync(CancellationToken.None).WaitAsync(ObservationTimeout);
            Assert.Null(harness.OwnedSlot(token));
            Assert.Equal(2, observations.Count);
            Assert.Same(job, observations[1]);
            Assert.True(JobHandle(job).IsClosed);
            var transcript = await harness.Fixture.ReadTranscriptAsync();
            Assert.Single(transcript, static entry => entry.Kind == "request" && entry.Command == "disconnect");
            Assert.DoesNotContain(transcript, static entry => entry.Kind == "request" && entry.Command == "terminate");
        }
        catch (Exception error)
        {
            assertionFailure = error;
            throw;
        }
        finally
        {
            var teardown = await Record.ExceptionAsync(() => harness.DisposeAsync().AsTask().WaitAsync(ObservationTimeout));
            if (teardown is not null)
                throw assertionFailure is null ? teardown : new AggregateException(assertionFailure, teardown);
        }
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task LegacyStart_UnadoptedStageSettlesBeforeFailureIsReported(bool refuseCleanup)
    {
        if (!OperatingSystem.IsWindows()) return;
        using var layout = new NativeShimStageTests.Fixture();
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(),
            debuggerPathFactory: _ => layout.DebuggerPath,
            provisioner: _ => throw new InvalidOperationException("The debugger is already staged."),
            diagnostic: text =>
            {
                // The stage exists but the adapter has not started: no child can own it yet.
                if (text.StartsWith("Debugger shim stage is owned at ", StringComparison.Ordinal))
                    throw new InvalidOperationException("Controlled failure before session creation.");
            });
        harness.SetProjectRoot(layout.Scratch);
        harness.EnableLegacyCompat();
        string? stagedPath = null;
        int attempts = 0;
        layout.OnCleanup(path =>
        {
            stagedPath = path;
            attempts++;
            if (refuseCleanup) throw new IOException("Controlled stage retention.");
        });
        try
        {
            var result = Content(await harness.CallLegacyAsync("start_debug", new JsonObject
            {
                ["program"] = layout.ProgramPath,
                ["pre_build"] = false,
            }, "failed-before-launch").WaitAsync(ObservationTimeout));
            Assert.Equal(refuseCleanup ? "DEBUG_SESSION_CLEANUP_UNCONFIRMED" : "DEBUG_SESSION_NOT_FOUND",
                result["error"]?.GetValue<string>());
            Assert.Equal(1, attempts);
            Assert.NotNull(stagedPath);
            Assert.Equal(refuseCleanup, Directory.Exists(stagedPath));
        }
        finally { layout.OnCleanup(null); }
        await harness.StopAsync(CancellationToken.None);
        Assert.False(Directory.Exists(stagedPath));
    }

    [Theory]
    [InlineData(false, false)]
    [InlineData(true, false)]
    [InlineData(true, true)]
    public async Task LegacyStart_ConfigurationRefused_ReportsTheRefusalInsteadOfAMissingSession(bool sendProcess, bool includePid)
    {
        var script = new JsonObject { ["configurationDoneRefused"] = true };
        if (sendProcess)
        {
            var body = new JsonObject { ["name"] = "fixture" };
            if (includePid) body["systemProcessId"] = 42;
            script["processBeforeRefusal"] = body;
        }
        var diagnostics = new System.Collections.Concurrent.ConcurrentQueue<string>();
        await using var harness = await RegistryHostHarness.CreateAsync(
            new FixtureConfiguration(SuppressLifecycleEvents: true), outputScript: script,
            provisioner: _ => throw new InvalidOperationException("Fixture adapter is installed."),
            diagnostic: diagnostics.Enqueue);
        harness.EnableLegacyCompat();
        try
        {
            var result = Content(await harness.CallLegacyAsync("start_debug", new JsonObject
            {
                ["program"] = harness.ProgramPath,
                ["pre_build"] = false,
            }, "configuration-refused-start").WaitAsync(TimeSpan.FromSeconds(20)));

            // The fixture refuses configurationDone with no message, so the bounded wording
            // must appear. A refused configuration is reported as such, never as a missing
            // session, and the adapter's own text is never echoed.
            var error = Assert.IsType<string>(result["error"]?.GetValue<string>());
            Assert.StartsWith("Configuration failed: the debugger refused the configurationDone request during startup.",
                error, StringComparison.Ordinal);
            Assert.DoesNotContain("DEBUG_SESSION_NOT_FOUND", error, StringComparison.Ordinal);
            Assert.Equal("idle", result["state"]?.GetValue<string>());
            Assert.Null(result["data"]);
            Assert.Contains(diagnostics, message => message.Contains(
                "DAP process event observed: " + (sendProcess ? "yes;" : "no;"), StringComparison.Ordinal));
            Assert.Contains(await harness.Fixture.ReadTranscriptAsync(),
                static entry => entry.Kind == "request" && entry.Command == "configurationDone");
        }
        finally
        {
            await Record.ExceptionAsync(async () => await harness.CallLegacyAsync("stop_debug", new JsonObject(),
                "configuration-refused-cleanup").WaitAsync(TimeSpan.FromSeconds(20)));
        }
    }

    [Fact]
    public async Task LegacyAttach_ConfigurationRefusedWithoutAttachReply_SendsOnePassiveDisconnect()
    {
        if (!OperatingSystem.IsWindows()) return;
        await using var harness = await RegistryHostHarness.CreateAsync(
            new FixtureConfiguration(SupportsTerminate: true, SuppressLifecycleEvents: true),
            outputScript: new JsonObject { ["configurationDoneRefused"] = true });
        harness.EnableLegacyCompat();
        using var target = harness.Fixture.StartOwnedTarget();
        var targetStart = target.StartTime.ToUniversalTime();
        const string releaseVariable = "CONTROLLED_DAP_CONFIGURATION_REFUSAL_RELEASE";
        var previousRelease = Environment.GetEnvironmentVariable(releaseVariable);
        var release = Path.Combine(Path.GetDirectoryName(harness.ProgramPath)!, "configuration-refusal.release");
        using var readiness = new CancellationTokenSource(TimeSpan.FromSeconds(15));
        using var caller = new CancellationTokenSource();
        Task<CallToolResult>? attach = null;
        try
        {
            Environment.SetEnvironmentVariable(releaseVariable, release);
            attach = harness.CallLegacyAsync("attach_debug", new JsonObject { ["process_id"] = target.Id },
                "attach-config-refused", caller.Token);
            await harness.Fixture.WaitForTranscriptKindAsync("configuration-refusal-held", readiness.Token);
            var ready = await harness.Fixture.ReadTranscriptAsync();
            var attachRequest = Assert.Single(ready, static entry => entry.Kind == "request" && entry.Command == "attach");
            var configurationRequest = Assert.Single(ready, static entry => entry.Kind == "request" && entry.Command == "configurationDone");
            Assert.Equal(target.Id, JsonNode.Parse(attachRequest.RawPayload!)!["arguments"]?["processId"]?.GetValue<int>());
            Assert.DoesNotContain(ready, static entry => entry.Kind == "response" && entry.Command is "attach" or "configurationDone");

            await File.WriteAllTextAsync(release, string.Empty);
            using var observation = new CancellationTokenSource(ObservationTimeout);
            await harness.Fixture.WaitForDapResponseAsync("configurationDone", Assert.IsType<int>(configurationRequest.Sequence), observation.Token);
            var response = Assert.Single(await harness.Fixture.ReadTranscriptAsync(),
                static entry => entry.Kind == "response" && entry.Command == "configurationDone");
            Assert.False(JsonNode.Parse(response.RawPayload!)!["success"]?.GetValue<bool>());

            var result = Content(await attach.WaitAsync(observation.Token));
            Assert.Equal("Attach outcome and cleanup are unconfirmed; do not retry automatically.", result["error"]?.GetValue<string>());
            Assert.Equal("unknown", result["state"]?.GetValue<string>());
            Assert.Null(result["data"]);
            await harness.Fixture.WaitForTranscriptKindAsync("disconnect-response", observation.Token);
            var token = harness.LegacySessionId;
            var slot = harness.OwnedSlot(token);
            Assert.NotNull(slot);

            var stop = Content(await harness.CallLegacyAsync("stop_debug", new JsonObject(), "attach-config-stop").WaitAsync(ObservationTimeout));
            Assert.Equal("CLR detach is unconfirmed; the attach owner is retained until safe cleanup.", stop["error"]?.GetValue<string>());
            Assert.Same(slot, harness.OwnedSlot(token));
            Assert.False(target.HasExited);
            using var currentTarget = Process.GetProcessById(target.Id);
            Assert.Equal(targetStart, currentTarget.StartTime.ToUniversalTime());

            await FixtureProcess.StopOwnedTargetAsync(target);
            await harness.StopAsync(CancellationToken.None).WaitAsync(ObservationTimeout);
            Assert.Null(harness.OwnedSlot(token));
            var transcript = await harness.Fixture.ReadTranscriptAsync();
            var detach = JsonNode.Parse(Assert.Single(transcript, static entry => entry.Kind == "request" && entry.Command == "disconnect").RawPayload!)!;
            Assert.False(detach["arguments"]?["restart"]?.GetValue<bool>());
            Assert.False(detach["arguments"]?["terminateDebuggee"]?.GetValue<bool>());
            Assert.DoesNotContain(transcript, static entry =>
                (entry.Kind == "request" && entry.Command == "terminate") || (entry.Kind == "response" && entry.Command == "attach"));
        }
        finally
        {
            Environment.SetEnvironmentVariable(releaseVariable, previousRelease);
            caller.Cancel();
            await FixtureProcess.StopOwnedTargetAsync(target);
            if (attach is not null) await Record.ExceptionAsync(() => attach.WaitAsync(ObservationTimeout));
        }
    }

    [Fact]
    public async Task LegacyResources_BlockedDeliveryCarriesClearAndDoesNotHoldLifecycle()
    {
        var script = new JsonObject
        {
            ["threads"] = new JsonArray(new JsonObject
            {
                ["entries"] = new JsonArray(new JsonObject { ["category"] = "stdout", ["output"] = "before-clear\n" }),
            })
        };
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(LifecycleMode: "all-stop"), outputScript: script);
        harness.EnableLegacyCompat();
        var channel = new DuplexChannel();
        using var updates = new SemaphoreSlim(0);
        var serverOptions = new McpServerOptions
        {
            ServerInfo = new Implementation { Name = "resource-regression", Version = "1.0.0" },
            Capabilities = new ServerCapabilities { Resources = new ResourcesCapability { Subscribe = true } },
            Handlers = new McpServerHandlers
            {
                ReadResourceHandler = (context, token) => harness.ReadResourceAsync(context.Params.Uri, token),
                SubscribeToResourcesHandler = (context, token) => harness.SubscribeResourceAsync(context.Server, context.Params.Uri, token),
            },
        };
        await using var resourceServer = McpServer.Create(channel.CreateServerTransport(), serverOptions);
        _ = resourceServer.RunAsync();
        var clientOptions = new McpClientOptions
        {
            ProtocolVersion = "2025-11-25",
            Handlers = new McpClientHandlers
            {
                NotificationHandlers = [new(NotificationMethods.ResourceUpdatedNotification, (notification, _) =>
                {
                    if (notification.Params?["uri"]?.GetValue<string>() == "debug://output") updates.Release();
                    return ValueTask.CompletedTask;
                })],
            },
        };
        using var observation = new CancellationTokenSource(TimeSpan.FromSeconds(20));
        await using var client = await McpClient.CreateAsync(channel.CreateClientTransport(), clientOptions, cancellationToken: observation.Token);
        async Task<JsonObject> RequestAsync(string method, string id) => ModernMcpProcessDriver.RequireResult(await client.SendRequestAsync(
            new JsonRpcRequest { Id = new RequestId(id), Method = method, Params = new JsonObject { ["uri"] = "debug://output" } }, observation.Token));
        _ = await RequestAsync("resources/subscribe", "resource-subscribe");
        var active = false;
        var gateHeld = false;
        try
        {
            var started = Content(await harness.CallLegacyAsync("start_debug", new JsonObject
            {
                ["program"] = harness.ProgramPath,
                ["pre_build"] = false,
                ["stop_at_entry"] = true,
            }, "resource-gated-start").WaitAsync(TimeSpan.FromSeconds(10)));
            Assert.True(started["data"]?["success"]?.GetValue<bool>());
            active = true;
            _ = await harness.CallLegacyAsync("get_threads", new JsonObject(), "resource-gated-output");
            Assert.True(await updates.WaitAsync(TimeSpan.FromSeconds(10)), "The subscriber must observe the initial output.");
            var before = await RequestAsync("resources/read", "resource-before-clear");
            Assert.Equal("before-clear\n", before["contents"]?[0]?["text"]?.GetValue<string>());

            await harness.ResourceSendGate.WaitAsync(observation.Token);
            gateHeld = true;
            while (updates.Wait(0)) { }
            var cleared = Content(await harness.CallLegacyAsync("get_output", new JsonObject { ["clear"] = true }, "resource-gated-clear"));
            Assert.Equal("before-clear\n", cleared["data"]?["output"]?.GetValue<string>());
            var stopped = Content(await harness.CallLegacyAsync("stop_debug", new JsonObject(), "resource-gated-stop").WaitAsync(TimeSpan.FromSeconds(10)));
            Assert.True(stopped["data"]?["success"]?.GetValue<bool>());
            active = false;
            Environment.SetEnvironmentVariable("CONTROLLED_DAP_OUTPUT_SCRIPT", new JsonObject
            {
                ["launch"] = new JsonArray(new JsonObject { ["category"] = "stdout", ["output"] = "failed-launch\n" }),
                ["launchRefused"] = true,
            }.ToJsonString());
            var failed = Content(await harness.CallLegacyAsync("start_debug", new JsonObject
            {
                ["program"] = harness.ProgramPath,
                ["pre_build"] = false,
                ["stop_at_entry"] = true,
            }, "resource-gated-failed-start").WaitAsync(TimeSpan.FromSeconds(10)));
            Assert.NotNull(failed["error"]);
            Assert.Equal("idle", Content(await harness.CallLegacyAsync("get_debug_state", new JsonObject(), "resource-gated-failed-idle"))["state"]?.GetValue<string>());
            Assert.False(updates.Wait(0), "No invalidation can be delivered while the send gate is held.");
            harness.ResourceSendGate.Release();
            gateHeld = false;
            Assert.True(await updates.WaitAsync(TimeSpan.FromSeconds(10)), "The subscriber must receive the carried output invalidation after the failed start.");
            var after = await RequestAsync("resources/read", "resource-after-failed-start");
            Assert.Equal(string.Empty, after["contents"]?[0]?["text"]?.GetValue<string>());
            Assert.False(await updates.WaitAsync(TimeSpan.FromSeconds(1)), "The refused launch must not publish its output.");
        }
        finally
        {
            if (gateHeld) harness.ResourceSendGate.Release();
            if (active) await Record.ExceptionAsync(async () => await harness.CallLegacyAsync("stop_debug", new JsonObject(), "resource-gated-cleanup").WaitAsync(TimeSpan.FromSeconds(10)));
        }
    }

    [Fact]
    public async Task LegacyState_StaleReaderFailureCallbackCannotInvalidateReplacement()
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(SuppressLifecycleEvents: true));
        harness.EnableLegacyCompat();
        var channel = new DuplexChannel();
        using var updates = new SemaphoreSlim(0);
        var options = new McpServerOptions
        {
            ServerInfo = new Implementation { Name = "state-generation-regression", Version = "1.0.0" },
            Capabilities = new ServerCapabilities { Resources = new ResourcesCapability { Subscribe = true } },
            Handlers = new McpServerHandlers
            {
                ReadResourceHandler = (context, token) => harness.ReadResourceAsync(context.Params.Uri, token),
                SubscribeToResourcesHandler = (context, token) => harness.SubscribeResourceAsync(context.Server, context.Params.Uri, token),
            },
        };
        await using var resourceServer = McpServer.Create(channel.CreateServerTransport(), options);
        _ = resourceServer.RunAsync();
        using var observation = new CancellationTokenSource(TimeSpan.FromSeconds(20));
        await using var client = await McpClient.CreateAsync(channel.CreateClientTransport(), new McpClientOptions
        {
            ProtocolVersion = "2025-11-25",
            Handlers = new McpClientHandlers
            {
                NotificationHandlers = [new(NotificationMethods.ResourceUpdatedNotification, (notification, _) =>
            {
                if (notification.Params?["uri"]?.GetValue<string>() == "debug://state") updates.Release();
                return ValueTask.CompletedTask;
            })]
            },
        }, cancellationToken: observation.Token);
        var launch = new JsonObject { ["program"] = harness.ProgramPath, ["pre_build"] = false };
        var active = false;
        try
        {
            Assert.True(Content(await harness.CallLegacyAsync("start_debug", launch, "stale-state-first"))["data"]?["success"]?.GetValue<bool>());
            active = true;
            var oldObserver = harness.CaptureResourceObserver();
            Assert.True(Content(await harness.CallLegacyAsync("stop_debug", new JsonObject(), "stale-state-stop"))["data"]?["success"]?.GetValue<bool>());
            active = false;
            Assert.True(Content(await harness.CallLegacyAsync("start_debug", launch, "stale-state-replacement"))["data"]?["success"]?.GetValue<bool>());
            active = true;
            _ = ModernMcpProcessDriver.RequireResult(await client.SendRequestAsync(new JsonRpcRequest
            {
                Id = new RequestId("stale-state-subscribe"),
                Method = "resources/subscribe",
                Params = new JsonObject { ["uri"] = "debug://state" },
            }, observation.Token));
            oldObserver("state");
            Assert.False(await updates.WaitAsync(TimeSpan.FromSeconds(1)), "A late old-generation reader failure must not notify the replacement subscriber.");
            var state = await harness.ReadResourceAsync("debug://state", observation.Token);
            var text = Assert.IsType<TextResourceContents>(Assert.Single(state.Contents));
            Assert.NotEqual("idle", JsonNode.Parse(text.Text)!["state"]?.GetValue<string>());
        }
        finally
        {
            if (active) await harness.CallLegacyAsync("stop_debug", new JsonObject(), "stale-state-cleanup");
        }
    }

    [Fact]
    public async Task LegacyState_NaturalExitRemainsTerminalUntilExplicitStop()
    {
        var script = new JsonObject
        {
            ["continue"] = new JsonObject { ["entries"] = new JsonArray(), ["terminal"] = "exited" },
        };
        await using var harness = await RegistryHostHarness.CreateAsync(
            new FixtureConfiguration(SupportsTerminate: false, LifecycleMode: "all-stop", ExitCode: 23), outputScript: script);
        using var observation = new CancellationTokenSource(ObservationTimeout);
        var started = false;
        var stopped = false;
        try
        {
            var launch = Content(await harness.CallLegacyAsync("start_debug", new JsonObject
            {
                ["program"] = harness.ProgramPath,
                ["pre_build"] = false,
                ["stop_at_entry"] = true,
            }, "legacy-terminal-start"));
            Assert.True(launch["data"]?["success"]?.GetValue<bool>());
            started = true;
            var token = harness.LegacySessionId;
            await harness.Fixture.WaitForEventAsync("stopped", observation.Token);
            Assert.Equal("threads_success", Content(await harness.CallAsync("get_threads", SessionArguments(token), "legacy-terminal-reader-barrier"))["kind"]?.GetValue<string>());

            var continued = Content(await harness.CallLegacyAsync("continue_execution", new JsonObject(), "legacy-terminal-continue").WaitAsync(ObservationTimeout));
            Assert.Equal("terminated", continued["state"]?.GetValue<string>());
            Assert.Equal(23, continued["exit_code"]?.GetValue<int>());
            var retired = await harness.CallAsync("get_threads", SessionArguments(token), "legacy-terminal-retired");
            Assert.True(retired.IsError == true);
            Assert.Equal("DEBUG_SESSION_NOT_FOUND", Content(retired)["error"]?.GetValue<string>());

            var terminal = Content(await harness.CallLegacyAsync("get_debug_state", new JsonObject(), "legacy-terminal-state"));
            Assert.Equal("terminated", terminal["state"]?.GetValue<string>());
            Assert.Equal("terminated", terminal["data"]?["state"]?.GetValue<string>());
            Assert.Equal("terminated", terminal["data"]?["execState"]?.GetValue<string>());
            Assert.Equal(23, terminal["data"]?["exitCode"]?.GetValue<int>());

            var stop = Content(await harness.CallLegacyAsync("stop_debug", new JsonObject(), "legacy-terminal-stop"));
            Assert.True(stop["data"]?["success"]?.GetValue<bool>());
            stopped = true;
            var idle = Content(await harness.CallLegacyAsync("get_debug_state", new JsonObject(), "legacy-terminal-idle"));
            Assert.Equal("idle", idle["state"]?.GetValue<string>());
            Assert.Equal("idle", idle["data"]?["state"]?.GetValue<string>());
            Assert.Null(idle["data"]?["exitCode"]);
        }
        finally
        {
            if (started && !stopped)
                await Record.ExceptionAsync(async () => await harness.CallLegacyAsync("stop_debug", new JsonObject(), "legacy-terminal-cleanup").WaitAsync(ObservationTimeout));
        }
    }

    [Fact]
    public async Task LegacyState_ObservedExitRemainsTerminalWhileCleanupIsHeld()
    {
        var script = new JsonObject
        {
            ["continue"] = new JsonObject { ["entries"] = new JsonArray(), ["terminal"] = "exited" },
            ["disconnect"] = new JsonObject { ["entries"] = new JsonArray(), ["waitForRelease"] = true },
        };
        await using var harness = await RegistryHostHarness.CreateAsync(
            new FixtureConfiguration(SupportsTerminate: false, LifecycleMode: "all-stop", ExitCode: 23), outputScript: script);
        using var observation = new CancellationTokenSource(ObservationTimeout);
        Task<CallToolResult>? continued = null;
        var started = false;
        try
        {
            var launch = Content(await harness.CallLegacyAsync("start_debug", new JsonObject
            {
                ["program"] = harness.ProgramPath,
                ["pre_build"] = false,
                ["stop_at_entry"] = true,
            }, "legacy-held-terminal-start"));
            Assert.True(launch["data"]?["success"]?.GetValue<bool>());
            started = true;
            var token = harness.LegacySessionId;
            await harness.Fixture.WaitForEventAsync("stopped", observation.Token);
            Assert.Equal("threads_success", Content(await harness.CallAsync("get_threads", SessionArguments(token), "legacy-held-terminal-reader"))["kind"]?.GetValue<string>());
            continued = harness.CallLegacyAsync("continue_execution", new JsonObject(), "legacy-held-terminal-continue");
            await harness.Fixture.WaitForTranscriptKindAsync("output-disconnect-gated", observation.Token);
            Assert.False(continued.IsCompleted);
            var retired = await harness.CallAsync("get_threads", SessionArguments(token), "legacy-held-terminal-retired");
            Assert.True(retired.IsError == true);
            Assert.Equal("DEBUG_SESSION_NOT_FOUND", Content(retired)["error"]?.GetValue<string>());
            var state = Content(await harness.CallLegacyAsync("get_debug_state", new JsonObject(), "legacy-held-terminal-state"));
            Assert.Equal("terminated", state["state"]?.GetValue<string>());
            Assert.Equal(23, state["data"]?["exitCode"]?.GetValue<int>());
        }
        finally
        {
            harness.Fixture.ReleaseThreadsResponse();
            if (continued is not null) await Record.ExceptionAsync(async () => await continued.WaitAsync(ObservationTimeout));
            if (started) await Record.ExceptionAsync(async () => await harness.CallLegacyAsync("stop_debug", new JsonObject(), "legacy-held-terminal-cleanup").WaitAsync(ObservationTimeout));
        }
    }

    [Fact]
    public async Task LegacyState_UnexpectedAdapterEofDoesNotInventTermination()
    {
        var script = new JsonObject
        {
            ["continue"] = new JsonObject { ["entries"] = new JsonArray(), ["eof"] = true },
        };
        await using var harness = await RegistryHostHarness.CreateAsync(
            new FixtureConfiguration(SupportsTerminate: false, LifecycleMode: "all-stop"), outputScript: script);
        using var observation = new CancellationTokenSource(ObservationTimeout);
        var started = false;
        try
        {
            var launch = Content(await harness.CallLegacyAsync("start_debug", new JsonObject
            {
                ["program"] = harness.ProgramPath,
                ["pre_build"] = false,
                ["stop_at_entry"] = true,
            }, "legacy-eof-start"));
            Assert.True(launch["data"]?["success"]?.GetValue<bool>());
            started = true;
            var token = harness.LegacySessionId;
            await harness.Fixture.WaitForEventAsync("stopped", observation.Token);
            Assert.Equal("threads_success", Content(await harness.CallAsync("get_threads", SessionArguments(token), "legacy-eof-reader"))["kind"]?.GetValue<string>());
            var continued = Content(await harness.CallLegacyAsync("continue_execution", new JsonObject(), "legacy-eof-continue").WaitAsync(ObservationTimeout));
            Assert.NotNull(continued["error"]);
            var retired = await harness.CallAsync("get_threads", SessionArguments(token), "legacy-eof-retired");
            Assert.True(retired.IsError == true);
            var state = Content(await harness.CallLegacyAsync("get_debug_state", new JsonObject(), "legacy-eof-state"));
            Assert.Equal("unknown", state["state"]?.GetValue<string>());
            Assert.Null(state["data"]?["exitCode"]);
        }
        finally
        {
            if (started) await Record.ExceptionAsync(async () => await harness.CallLegacyAsync("stop_debug", new JsonObject(), "legacy-eof-cleanup").WaitAsync(ObservationTimeout));
        }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task LegacyBreakpoint_CancelBeforeAck_RetainsAdmittedIntentOnRestart(bool remove)
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(
            LifecycleMode: "all-stop", SetBreakpointsResponseMode: "hold-first-runtime"));
        using var observation = new CancellationTokenSource(TimeSpan.FromSeconds(10));
        using var caller = new CancellationTokenSource();
        var active = false;
        Task<CallToolResult>? pending = null;
        try
        {
            var source = harness.ProgramPath;
            Assert.False(Content(await harness.CallLegacyAsync("add_breakpoint", new JsonObject { ["file"] = source, ["line"] = 2 }, "cancel-unknown-idle"))["data"]?["verified"]?.GetValue<bool>());
            if (remove)
                Assert.False(Content(await harness.CallLegacyAsync("add_breakpoint", new JsonObject { ["file"] = source, ["line"] = 6 }, "cancel-unknown-idle-6"))["data"]?["verified"]?.GetValue<bool>());
            var launch = new JsonObject { ["program"] = source, ["pre_build"] = false, ["stop_at_entry"] = true };
            Assert.True(Content(await harness.CallLegacyAsync("start_debug", launch, "cancel-unknown-start"))["data"]?["success"]?.GetValue<bool>());
            active = true;
            pending = harness.CallLegacyAsync(remove ? "remove_breakpoint" : "add_breakpoint", new JsonObject { ["file"] = source, ["line"] = remove ? 2 : 6 }, "cancel-unknown-update", caller.Token);
            await harness.Fixture.WaitForTranscriptKindAsync("runtime-breakpoints-response-gated", observation.Token);
            caller.Cancel();
            await Assert.ThrowsAnyAsync<OperationCanceledException>(async () => await pending.WaitAsync(TimeSpan.FromSeconds(10)));
            Assert.True(Content(await harness.CallLegacyAsync("stop_debug", new JsonObject(), "cancel-unknown-stop"))["data"]?["success"]?.GetValue<bool>());
            active = false;
            var beforeRestart = (await harness.Fixture.ReadTranscriptAsync()).Count;
            Assert.True(Content(await harness.CallLegacyAsync("start_debug", launch, "cancel-unknown-restart"))["data"]?["success"]?.GetValue<bool>());
            active = true;
            var replay = Assert.Single((await harness.Fixture.ReadTranscriptAsync()).Skip(beforeRestart),
                static entry => entry.Kind == "request" && entry.Command == "setBreakpoints");
            using var message = JsonDocument.Parse(Assert.IsType<string>(replay.RawPayload));
            Assert.Equal(remove ? new[] { 6 } : new[] { 2, 6 }, message.RootElement.GetProperty("arguments").GetProperty("breakpoints")
                .EnumerateArray().Select(static breakpoint => breakpoint.GetProperty("line").GetInt32()));
        }
        finally
        {
            harness.Fixture.ReleaseNextResponse();
            if (pending is not null) await Record.ExceptionAsync(async () => await pending.WaitAsync(TimeSpan.FromSeconds(10)));
            if (active) await Record.ExceptionAsync(async () => await harness.CallLegacyAsync("stop_debug", new JsonObject(), "cancel-unknown-cleanup").WaitAsync(ObservationTimeout));
        }
    }

    [Theory]
    [InlineData("get_call_stack", false)]
    [InlineData("get_call_stack", true)]
    [InlineData("get_scopes", false)]
    [InlineData("get_variables", false)]
    [InlineData("evaluate_expression", false)]
    [InlineData("get_variables", true)]
    public async Task LegacyInspection_ReaderAcceptedResponseBeforeStep_IsNotPublishedAfterEpochChanges(string tool, bool nativeStep)
    {
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(
            LifecycleMode: "all-stop", SupportsDelayedStackTraceLoading: true,
            StackTraceResponseMode: tool == "get_call_stack" ? "hold" : "success",
            ScopesResponseMode: tool == "get_scopes" ? "hold" : "success",
            VariablesResponseMode: tool == "get_variables" ? "hold" : "success", PauseResponseMode: "negative"));
        using var observation = new CancellationTokenSource(ObservationTimeout);
        Task<CallToolResult>? pending = null;
        Task<CallToolResult>? step = null;
        var gateHeld = false;
        try
        {
            var started = Content(await harness.CallLegacyAsync("start_debug", new JsonObject
            {
                ["program"] = harness.ProgramPath,
                ["pre_build"] = false,
                ["stop_at_entry"] = true,
            }, "legacy-epoch-start"));
            Assert.True(started["data"]?["success"]?.GetValue<bool>());
            var token = harness.LegacySessionId;
            await harness.Fixture.WaitForEventAsync("stopped", observation.Token);
            Assert.Equal("threads_success", Content(await harness.CallAsync("get_threads", SessionArguments(token), "epoch-initial-barrier"))["kind"]?.GetValue<string>());
            var frame = 0;
            if (tool != "get_call_stack")
            {
                var stack = Content(await harness.CallLegacyAsync("get_call_stack", new JsonObject(), "epoch-stack"));
                var frames = Assert.IsType<JsonArray>(stack["data"]?["frames"]);
                Assert.NotEmpty(frames);
                frame = frames[0]!["id"]!.GetValue<int>();
            }
            var command = tool switch { "get_call_stack" => "stackTrace", "get_scopes" => "scopes", "get_variables" => "variables", _ => "evaluate" };
            var arguments = new JsonObject();
            if (tool == "get_variables")
            {
                var scopes = Content(await harness.CallLegacyAsync("get_scopes", new JsonObject(), "epoch-scopes"));
                arguments["variables_reference"] = Assert.IsType<JsonArray>(scopes["data"])[0]!["variablesReference"]!.GetValue<int>();
            }
            else if (tool == "evaluate_expression")
            {
                arguments["expression"] = "fixture:hold";
                arguments["frame_id"] = frame;
            }
            pending = harness.CallLegacyAsync(tool, arguments, "epoch-inspection");
            var gated = tool switch { "get_call_stack" => "stack-trace-response-gated", "evaluate_expression" => "evaluate-response-gated", _ => "inspection-response-gated" };
            await harness.Fixture.WaitForTranscriptKindAsync(gated, observation.Token);
            var request = Assert.Single(await harness.Fixture.ReadTranscriptAsync(), entry => entry.Kind == "request" && entry.Command == command);
            var sequence = Assert.IsType<int>(request.Sequence);

            await harness.LegacyGate.WaitAsync(observation.Token);
            gateHeld = true;
            if (!nativeStep)
            {
                step = harness.CallLegacyAsync("step_over", new JsonObject(), "epoch-step");
                Assert.False(step.IsCompleted);
            }
            harness.Fixture.ReleaseStackTraceResponse();
            await harness.Fixture.WaitForDapResponseAsync(command, sequence, observation.Token);
            var barrier = Content(await harness.CallAsync("get_threads", SessionArguments(token), "epoch-reader-barrier", observation.Token));
            Assert.Equal("threads_success", barrier["kind"]?.GetValue<string>());
            Assert.False(pending.IsCompleted, "The accepted E1 response must still be waiting for legacy admission.");
            if (nativeStep)
            {
                step = harness.CallAsync("step_over", SessionArguments(token), "native-epoch-step", observation.Token);
                Assert.Equal("step_over_success", Content(await step.WaitAsync(ObservationTimeout))["kind"]?.GetValue<string>());
            }
            else
            {
                Assert.False(step!.IsCompleted, "Step admission must remain queued ahead of publication.");
            }
            harness.LegacyGate.Release();
            gateHeld = false;

            var result = Content(await pending.WaitAsync(ObservationTimeout));
            var stepped = Content(await step!.WaitAsync(ObservationTimeout));
            if (!nativeStep) Assert.Equal("step", stepped["reason"]?.GetValue<string>());
            Assert.NotNull(result["error"]);
            Assert.False(result.ContainsKey("data"), "E1 inspection data must not be published after E2 admission.");
            if (tool == "evaluate_expression")
            {
                Assert.Contains("may have executed", result["error"]?.GetValue<string>(), StringComparison.OrdinalIgnoreCase);
                Assert.Contains("do not retry", result["error"]?.GetValue<string>(), StringComparison.OrdinalIgnoreCase);
            }
        }
        finally
        {
            if (gateHeld) harness.LegacyGate.Release();
            harness.Fixture.ReleaseStackTraceResponse();
            if (pending is not null) await Record.ExceptionAsync(async () => await pending.WaitAsync(ObservationTimeout));
            if (step is not null) await Record.ExceptionAsync(async () => await step.WaitAsync(ObservationTimeout));
            await harness.StopAsync(CancellationToken.None);
        }
    }

    [Fact]
    public async Task LegacyStart_MissingDebugger_ProvisionsAndStopsControlledAdapter()
    {
        var entered = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var release = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        RegistryHostHarness? harness = null;
        var calls = 0;
        async Task<string?> Provision(CancellationToken token)
        {
            Interlocked.Increment(ref calls);
            entered.TrySetResult(true);
            await release.Task.WaitAsync(token);
            return harness!.Fixture.ExecutablePath;
        }

        harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(), noDebugger: true, provisioner: Provision);
        await using (harness)
        {
            harness.EnableLegacyCompat();
            Task<CallToolResult>? start = null;
            try
            {
                start = harness.CallLegacyAsync("start_debug", new JsonObject { ["program"] = harness.ProgramPath, ["pre_build"] = false }, "provision-start");
                await AssertProvisionerEnteredAsync(entered.Task, start);
                Assert.False(start.IsCompleted);
                Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
                release.TrySetResult(true);
                var result = Content(await start.WaitAsync(ObservationTimeout));
                Assert.True(result["data"]?["success"]?.GetValue<bool>(), result["error"]?.GetValue<string>());
                Assert.Equal(1, Volatile.Read(ref calls));
                var stop = Content(await harness.CallLegacyAsync("stop_debug", new JsonObject(), "provision-stop").WaitAsync(ObservationTimeout));
                Assert.True(stop["data"]?["success"]?.GetValue<bool>(), stop["error"]?.GetValue<string>());
                var transcript = await harness.Fixture.ReadTranscriptAsync();
                Assert.Single(transcript, static entry => entry.Kind == "startup");
                Assert.Single(transcript, static entry => entry.Kind == "request" && entry.Command == "launch");
                Assert.Single(transcript, static entry => entry.Kind == "request" && entry.Command == "disconnect");
            }
            finally
            {
                release.TrySetResult(true);
                if (start is not null) await Record.ExceptionAsync(async () => await start.WaitAsync(ObservationTimeout));
            }
        }
    }

    [Theory]
    [InlineData("request")]
    [InlineData("forced")]
    [InlineData("graceful")]
    public async Task LegacyStart_ProvisionCancellation_ShutdownJoinsGatedCleanup(string cancellation)
    {
        var entered = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var cancelled = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var cleanupRelease = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var cleanupDone = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        async Task<string?> Provision(CancellationToken token)
        {
            entered.TrySetResult(true);
            try { await Task.Delay(Timeout.InfiniteTimeSpan, token); return null; }
            catch (OperationCanceledException) when (token.IsCancellationRequested)
            {
                cancelled.TrySetResult(true);
                throw;
            }
            finally
            {
                await cleanupRelease.Task;
                cleanupDone.TrySetResult(true);
            }
        }

        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(), noDebugger: true, provisioner: Provision);
        harness.EnableLegacyCompat();
        using var caller = new CancellationTokenSource();
        using var shutdownCancellation = new CancellationTokenSource();
        Task<CallToolResult>? start = null;
        Task? shutdown = null;
        try
        {
            start = harness.CallLegacyAsync("start_debug", new JsonObject { ["program"] = harness.ProgramPath, ["pre_build"] = false }, "provision-cancel-start", caller.Token);
            await AssertProvisionerEnteredAsync(entered.Task, start);
            if (cancellation != "request")
            {
                shutdown = harness.StopAsync(cancellation == "forced" ? shutdownCancellation.Token : CancellationToken.None);
                Assert.False(shutdown.IsCompleted);
                if (cancellation == "forced") shutdownCancellation.Cancel();
            }
            else caller.Cancel();
            await cancelled.Task.WaitAsync(ObservationTimeout);
            shutdown ??= harness.StopAsync(CancellationToken.None);
            Assert.False(start.IsCompleted, "Start must retain the provisioner's cleanup.");
            Assert.False(shutdown.IsCompleted, "Shutdown must join the admitted start and its gated cleanup.");
            Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
            cleanupRelease.TrySetResult(true);
            await cleanupDone.Task.WaitAsync(ObservationTimeout);
            if (cancellation == "request")
                await Assert.ThrowsAnyAsync<OperationCanceledException>(async () => await start.WaitAsync(ObservationTimeout));
            else
            {
                try
                {
                    var result = Content(await start.WaitAsync(ObservationTimeout));
                    Assert.NotNull(result["error"]);
                    Assert.NotEqual(true, result["data"]?["success"]?.GetValue<bool>());
                }
                catch (OperationCanceledException) { }
            }
            var shutdownFailure = await Record.ExceptionAsync(async () => await shutdown.WaitAsync(ObservationTimeout));
            if (cancellation == "forced") Assert.IsAssignableFrom<OperationCanceledException>(shutdownFailure);
            else Assert.Null(shutdownFailure);
            Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
        }
        finally
        {
            caller.Cancel();
            shutdownCancellation.Cancel();
            cleanupRelease.TrySetResult(true);
            if (start is not null) await Record.ExceptionAsync(async () => await start.WaitAsync(ObservationTimeout));
            if (shutdown is not null) await Record.ExceptionAsync(async () => await shutdown.WaitAsync(ObservationTimeout));
        }
    }

    [Fact]
    public async Task LegacyStart_ProvisionCleanupFailure_IsReportedAndFaultsShutdown()
    {
        var entered = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var release = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var cleanupFailure = new IOException("controlled provision stage cleanup failure");
        async Task<string?> Provision(CancellationToken token)
        {
            entered.TrySetResult(true);
            await release.Task;
            throw new AggregateException(new IOException("controlled provisioning failure"), cleanupFailure);
        }

        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(), noDebugger: true, provisioner: Provision);
        harness.EnableLegacyCompat();
        Task<CallToolResult>? start = null;
        Task? shutdown = null;
        try
        {
            start = harness.CallLegacyAsync("start_debug", new JsonObject { ["program"] = harness.ProgramPath, ["pre_build"] = false }, "provision-cleanup-failure");
            await AssertProvisionerEnteredAsync(entered.Task, start);
            shutdown = harness.StopAsync(CancellationToken.None);
            Assert.False(shutdown.IsCompleted, "Shutdown must await the provisioner's owned cleanup.");
            release.TrySetResult(true);
            var response = Content(await start.WaitAsync(ObservationTimeout));
            Assert.Equal("DEBUGGER_PROVISION_CLEANUP_UNCONFIRMED", response["error"]?.GetValue<string>());
            var failure = await Record.ExceptionAsync(async () => await shutdown.WaitAsync(ObservationTimeout));
            Assert.NotNull(failure);
            harness.AcceptObservedShutdownFailure(failure);
            Assert.Contains(FailureTree(failure), item => ReferenceEquals(item, cleanupFailure));
            Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
        }
        finally
        {
            release.TrySetResult(true);
            if (start is not null) await Record.ExceptionAsync(async () => await start.WaitAsync(ObservationTimeout));
            if (shutdown is not null)
            {
                var failure = await Record.ExceptionAsync(async () => await shutdown.WaitAsync(ObservationTimeout));
                if (failure is not null and not TimeoutException) harness.AcceptObservedShutdownFailure(failure);
            }
            if ((await harness.Fixture.ReadTranscriptAsync()).Count == 0) harness.Fixture.MarkCleanupConfirmed();
        }
    }

    [Fact]
    public async Task LegacyStart_PublishedDebuggerCleanupFailure_ReportsPathsAndRetainsFailure()
    {
        var entered = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var release = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        Exception? publishedFailure = null;
        async Task<string?> Provision(CancellationToken _)
        {
            entered.TrySetResult(true);
            await release.Task;
            throw publishedFailure!;
        }

        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(), noDebugger: true, provisioner: Provision);
        harness.EnableLegacyCompat();
        var debuggerPath = harness.Fixture.ExecutablePath;
        var stagingPath = Path.Combine(Path.GetDirectoryName(harness.ProgramPath)!, "owned-stage");
        var assemblyPath = TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
            Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless");
        var type = AssemblyLoadContext.Default.LoadFromAssemblyPath(assemblyPath)
            .GetType("NetCoreDbg.Mcp.Stateless.NativeDebuggerInstalledCleanupException", throwOnError: true)!;
        publishedFailure = Assert.IsAssignableFrom<Exception>(Activator.CreateInstance(type,
            BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic, binder: null,
            args: [debuggerPath, stagingPath, new IOException("controlled stage cleanup failure")], culture: null));
        Task<CallToolResult>? start = null;
        Task? shutdown = null;
        try
        {
            start = harness.CallLegacyAsync("start_debug", new JsonObject { ["program"] = harness.ProgramPath, ["pre_build"] = false }, "published-cleanup-start");
            await AssertProvisionerEnteredAsync(entered.Task, start);
            shutdown = harness.StopAsync(CancellationToken.None);
            Assert.False(shutdown.IsCompleted);
            release.TrySetResult(true);
            var response = Content(await start.WaitAsync(ObservationTimeout));
            Assert.Equal("DEBUGGER_PROVISION_PUBLISHED_CLEANUP_UNCONFIRMED", response["error"]?.GetValue<string>());
            Assert.Equal(debuggerPath, response["data"]?["debuggerPath"]?.GetValue<string>());
            Assert.Equal(stagingPath, response["data"]?["stagingPath"]?.GetValue<string>());
            var failure = await Record.ExceptionAsync(async () => await shutdown.WaitAsync(ObservationTimeout));
            Assert.NotNull(failure);
            harness.AcceptObservedShutdownFailure(failure);
            Assert.Contains(FailureTree(failure), item => ReferenceEquals(item, publishedFailure));
            Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
        }
        finally
        {
            release.TrySetResult(true);
            if (start is not null) await Record.ExceptionAsync(async () => await start.WaitAsync(ObservationTimeout));
            if (shutdown is not null)
            {
                var failure = await Record.ExceptionAsync(async () => await shutdown.WaitAsync(ObservationTimeout));
                if (failure is not null and not TimeoutException) harness.AcceptObservedShutdownFailure(failure);
            }
            if ((await harness.Fixture.ReadTranscriptAsync()).Count == 0) harness.Fixture.MarkCleanupConfirmed();
        }
    }

    [Fact]
    public async Task LegacyStart_CancelledAfterProvisionPublication_ReportsPathWithoutLaunching()
    {
        var entered = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var release = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var diagnostic = new TaskCompletionSource<string>(TaskCreationOptions.RunContinuationsAsynchronously);
        using var caller = new CancellationTokenSource();
        RegistryHostHarness? harness = null;
        async Task<string?> Provision(CancellationToken _)
        {
            entered.TrySetResult(true);
            await release.Task;
            return harness!.Fixture.ExecutablePath;
        }

        harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(), noDebugger: true,
            provisioner: Provision, diagnostic: message => { diagnostic.TrySetResult(message); caller.Cancel(); });
        await using (harness)
        {
            harness.EnableLegacyCompat();
            Task<CallToolResult>? start = null;
            try
            {
                start = harness.CallLegacyAsync("start_debug", new JsonObject { ["program"] = harness.ProgramPath, ["pre_build"] = false }, "published-cancel-start", caller.Token);
                await AssertProvisionerEnteredAsync(entered.Task, start);
                release.TrySetResult(true);
                await Assert.ThrowsAnyAsync<OperationCanceledException>(async () => await start.WaitAsync(ObservationTimeout));
                var message = await diagnostic.Task.WaitAsync(ObservationTimeout);
                Assert.Contains(JsonSerializer.Serialize(harness.Fixture.ExecutablePath), message, StringComparison.Ordinal);
                Assert.Contains("published", message, StringComparison.OrdinalIgnoreCase);
                Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
            }
            finally
            {
                release.TrySetResult(true);
                caller.Cancel();
                if (start is not null) await Record.ExceptionAsync(async () => await start.WaitAsync(ObservationTimeout));
            }
        }
    }

    [Fact]
    public async Task SelectedLegacyDebugger_StartDoesNotProvision()
    {
        var calls = 0;
        Task<string?> Provision(CancellationToken _) { Interlocked.Increment(ref calls); return Task.FromResult<string?>(null); }
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(), provisioner: Provision);
        harness.EnableLegacyCompat();
        var result = Content(await harness.CallLegacyAsync("start_debug", new JsonObject { ["program"] = harness.ProgramPath, ["pre_build"] = false }, "selected-start").WaitAsync(ObservationTimeout));
        Assert.True(result["data"]?["success"]?.GetValue<bool>(), result["error"]?.GetValue<string>());
        var stop = Content(await harness.CallLegacyAsync("stop_debug", new JsonObject(), "selected-stop").WaitAsync(ObservationTimeout));
        Assert.True(stop["data"]?["success"]?.GetValue<bool>(), stop["error"]?.GetValue<string>());
        Assert.Single(await harness.Fixture.ReadTranscriptAsync(), static entry => entry.Kind == "startup");
        Assert.Equal(0, Volatile.Read(ref calls));
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task LegacyStart_InvalidProgramOrExplicitDebugger_DoesNotProvision(bool invalidDebugger)
    {
        var calls = 0;
        Task<string?> Provision(CancellationToken _) { Interlocked.Increment(ref calls); return Task.FromResult<string?>(null); }
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(), noDebugger: !invalidDebugger,
            debuggerPathFactory: invalidDebugger ? directory => Path.Combine(directory, "missing", "netcoredbg.exe") : null,
            provisioner: Provision);
        harness.EnableLegacyCompat();
        var program = invalidDebugger ? harness.ProgramPath : harness.ProgramPath + ".missing";
        var result = Content(await harness.CallLegacyAsync("start_debug", new JsonObject { ["program"] = program, ["pre_build"] = false },
            "no-provision-invalid").WaitAsync(ObservationTimeout));
        Assert.NotNull(result["error"]);
        Assert.Equal(0, Volatile.Read(ref calls));
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task MissingDebugger_ModernStartAndLegacyInspection_DoNotProvision(bool inspection)
    {
        var calls = 0;
        Task<string?> Provision(CancellationToken _) { Interlocked.Increment(ref calls); return Task.FromResult<string?>(null); }
        await using var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(), noDebugger: true, provisioner: Provision);
        if (inspection) harness.EnableLegacyCompat();
        var arguments = new JsonObject { ["program"] = harness.ProgramPath };
        var result = inspection
            ? await harness.CallLegacyAsync("inspect_debug_launch_compatibility", arguments, "no-provision-inspection").WaitAsync(ObservationTimeout)
            : await harness.CallAsync("start_debug", arguments, "no-provision-modern").WaitAsync(ObservationTimeout);
        if (inspection) Assert.Null(Content(result)["error"]);
        else Assert.True(result.IsError == true);
        Assert.Equal(0, Volatile.Read(ref calls));
        Assert.Empty(await harness.Fixture.ReadTranscriptAsync());
    }

    private static async Task AssertProvisionerEnteredAsync(Task entered, Task<CallToolResult> start)
    {
        var first = await Task.WhenAny(entered, start).WaitAsync(ObservationTimeout);
        Assert.True(ReferenceEquals(first, entered), "Missing legacy debugger must invoke the provisioner before start completes.");
        await entered.WaitAsync(ObservationTimeout);
    }

    [Fact]
    public async Task ShutdownCancellation_DuringUnpublishedStart_CancelsStartupAndWaitsForOwnedAdapterExit()
    {
        await using var harness = await RegistryHostHarness.CreateAsync(
            new FixtureConfiguration(SuppressLifecycleEvents: true), holdLaunchResponse: true);
        using var shutdownCancellation = new CancellationTokenSource();
        using var observation = new CancellationTokenSource(ObservationTimeout);
        var start = harness.CallAsync("start_debug", new JsonObject { ["program"] = harness.ProgramPath }, "unpublished-start", CancellationToken.None);
        Task? shutdown = null;
        Task<ShutdownObservation>? shutdownObservation = null;
        Process? adapter = null;
        try
        {
            await harness.Fixture.WaitForTranscriptKindAsync("launch-gated", observation.Token);
            await harness.Fixture.WaitForTranscriptKindAsync("launch-response-gated", observation.Token);
            adapter = Process.GetProcessById(await harness.Fixture.GetProcessIdAsync(observation.Token));
            Assert.False(adapter.HasExited);
            Assert.False(start.IsCompleted, "The admitted start must remain unpublished while its launch response is held.");

            // This is the actual SessionDisposer. Its token is independent of the uncancelled MCP caller.
            shutdown = harness.StopAsync(shutdownCancellation.Token);
            Assert.False(shutdown.IsCompleted, "Shutdown must join the admitted start before reporting completion.");
            shutdownObservation = ObserveShutdownAsync(shutdown, adapter);
            shutdownCancellation.Cancel();

            var observationFailure = await Record.ExceptionAsync(async () =>
            {
                await shutdownObservation.WaitAsync(ObservationTimeout);
            });
            Assert.False(observationFailure is TimeoutException,
                "Shutdown ignored its cancelled token while an admitted, unpublished start remained at the launch-response barrier.");
            Assert.Null(observationFailure);
            var completed = await shutdownObservation;
            Assert.IsAssignableFrom<OperationCanceledException>(completed.Failure);
            Assert.True(shutdown.IsCanceled, "The actual shutdown task must be cancelled, not merely its observation.");
            Assert.True(completed.AdapterExited,
                "Shutdown cancellation must not be reported until the exact owned adapter has exited.");
            Assert.DoesNotContain(await harness.Fixture.ReadTranscriptAsync(), static entry => entry.Kind == "launch-released");

            await AssertStartDidNotPublishAsync(start);
        }
        finally
        {
            // Baseline RED times out above. Releasing launch lets normal startup and unpublished cleanup finish.
            harness.Fixture.ReleaseThreadsResponse();
            await Record.ExceptionAsync(async () => { await start; });
            await Record.ExceptionAsync(() => shutdown ?? harness.StopAsync(CancellationToken.None));
            if (shutdownObservation is not null)
            {
                await shutdownObservation;
            }
            if (adapter is not null)
            {
                try
                {
                    await adapter.WaitForExitAsync().WaitAsync(ObservationTimeout);
                }
                finally
                {
                    adapter.Dispose();
                }
            }
        }
    }

    [Fact]
    public async Task Shutdown_AfterAutomaticRetirementClosesAdmission_JoinsHeldCleanupBeforeOwnedAdapterExit()
    {
        var script = new JsonObject
        {
            ["continue"] = new JsonObject { ["entries"] = new JsonArray(), ["terminal"] = "terminated" },
            ["disconnect"] = new JsonObject { ["entries"] = new JsonArray(), ["waitForRelease"] = true },
        };
        await using var harness = await RegistryHostHarness.CreateAsync(
            new FixtureConfiguration(SupportsTerminate: false, LifecycleMode: "all-stop"), outputScript: script);
        using var observation = new CancellationTokenSource(ObservationTimeout);
        var started = Content(await harness.CallAsync("start_debug", new JsonObject { ["program"] = harness.ProgramPath }, "retiring-start"));
        Assert.Equal("start_debug_success", started["kind"]?.GetValue<string>());
        var token = Assert.IsType<string>(started["debugSessionId"]?.GetValue<string>());
        using var adapter = Process.GetProcessById(await harness.Fixture.GetProcessIdAsync(observation.Token));
        Task<CallToolResult>? continued = null;
        Task? shutdown = null;
        Task<ShutdownObservation>? shutdownObservation = null;
        try
        {
            await harness.Fixture.WaitForEventAsync("stopped", observation.Token);
            var barrier = Content(await harness.CallAsync("get_threads", SessionArguments(token), "retiring-reader-barrier"));
            Assert.Equal("threads_success", barrier["kind"]?.GetValue<string>());
            var arguments = SessionArguments(token);
            arguments["threadId"] = 1;
            continued = harness.CallAsync("continue_execution", arguments, "retiring-continue");
            await harness.Fixture.WaitForTranscriptKindAsync("output-disconnect-gated", observation.Token);
            Assert.False(continued.IsCompleted);
            Assert.False(adapter.HasExited);
            var retired = await harness.CallAsync("get_threads", SessionArguments(token), "retiring-closed-admission");
            Assert.True(retired.IsError == true);
            Assert.Equal("DEBUG_SESSION_NOT_FOUND", Content(retired)["error"]?.GetValue<string>());

            // No SDK transport or in-flight-handler disposal participates in this join.
            shutdown = harness.StopAsync(CancellationToken.None);
            Assert.False(shutdown.IsCompleted,
                "SessionDisposer must join auto-retiring cleanup even after live debugger admission has closed.");
            shutdownObservation = ObserveShutdownAsync(shutdown, adapter);
            harness.Fixture.ReleaseThreadsResponse();

            Assert.Equal("continue_terminal", Content(await continued.WaitAsync(ObservationTimeout))["kind"]?.GetValue<string>());
            var completed = await shutdownObservation.WaitAsync(ObservationTimeout);
            Assert.Null(completed.Failure);
            Assert.True(completed.AdapterExited, "Shutdown must finish only after the exact owned adapter exits.");
            var transcript = await harness.Fixture.ReadTranscriptAsync();
            Assert.Single(transcript, static entry => entry.Kind == "request" && entry.Command == "disconnect");
            Assert.DoesNotContain(transcript, static entry => entry.Kind == "request" && entry.Command == "terminate");
        }
        finally
        {
            harness.Fixture.ReleaseThreadsResponse();
            if (continued is not null)
            {
                await Record.ExceptionAsync(async () => { await continued; });
            }
            await Record.ExceptionAsync(() => shutdown ?? harness.StopAsync(CancellationToken.None));
            if (shutdownObservation is not null)
            {
                await shutdownObservation;
            }
            await adapter.WaitForExitAsync().WaitAsync(ObservationTimeout);
        }
    }

    [Fact]
    public async Task ShutdownCancellation_AfterRejectedPublication_ForcesHeldUnpublishedSessionCleanup()
    {
        var script = new JsonObject
        {
            ["disconnect"] = new JsonObject
            {
                ["entries"] = new JsonArray(),
                ["waitForRelease"] = true,
                ["releaseGate"] = "stackTrace",
            },
        };
        await using var harness = await RegistryHostHarness.CreateAsync(
            new FixtureConfiguration(SupportsTerminate: false, SuppressLifecycleEvents: true),
            holdLaunchResponse: true, outputScript: script);
        using var shutdownCancellation = new CancellationTokenSource();
        using var observation = new CancellationTokenSource(ObservationTimeout);
        var start = harness.CallAsync("start_debug", new JsonObject { ["program"] = harness.ProgramPath },
            "rejected-publication-start", CancellationToken.None);
        Task? shutdown = null;
        Task<ShutdownObservation>? shutdownObservation = null;
        Process? adapter = null;
        try
        {
            await harness.Fixture.WaitForTranscriptKindAsync("launch-response-gated", observation.Token);
            adapter = Process.GetProcessById(await harness.Fixture.GetProcessIdAsync(observation.Token));
            Assert.False(adapter.HasExited);
            Assert.False(start.IsCompleted);
            shutdown = harness.StopAsync(shutdownCancellation.Token);
            Assert.False(shutdown.IsCompleted);

            // Startup finishes with no cancellation, but shutdown has already barred publication.
            harness.Fixture.ReleaseThreadsResponse();
            await harness.Fixture.WaitForTranscriptKindAsync("launch-released", observation.Token);
            await harness.Fixture.WaitForTranscriptKindAsync("output-disconnect-gated", observation.Token);
            Assert.False(start.IsCompleted, "The rejected start must still own its held unpublished cleanup.");
            Assert.False(shutdown.IsCompleted, "Shutdown must join the unpublished session's cleanup.");
            Assert.False(adapter.HasExited);

            shutdownObservation = ObserveShutdownAsync(shutdown, adapter);
            shutdownCancellation.Cancel();
            await AssertCancelledAfterOwnedExitAsync(shutdown, shutdownObservation,
                "Shutdown cancellation did not force cleanup after native startup returned and publication was rejected.");
            Assert.DoesNotContain(await harness.Fixture.ReadTranscriptAsync(),
                static entry => entry.Kind == "output-disconnect-written");
            await AssertStartDidNotPublishAsync(start);
        }
        finally
        {
            // The independent cleanup barrier remains closed throughout the cancellation assertion.
            harness.Fixture.ReleaseThreadsResponse();
            harness.Fixture.ReleaseStackTraceResponse();
            await Record.ExceptionAsync(async () => { await start; });
            await Record.ExceptionAsync(() => shutdown ?? harness.StopAsync(CancellationToken.None));
            if (shutdownObservation is not null)
            {
                await shutdownObservation;
            }
            if (adapter is not null)
            {
                try
                {
                    await adapter.WaitForExitAsync().WaitAsync(ObservationTimeout);
                }
                finally
                {
                    adapter.Dispose();
                }
            }
        }
    }

    [Fact]
    public async Task ShutdownCancellation_FromSecondCaller_CancelsSharedShutdownAndUnpublishedStart()
    {
        await using var harness = await RegistryHostHarness.CreateAsync(
            new FixtureConfiguration(SuppressLifecycleEvents: true), holdLaunchResponse: true);
        using var firstCancellation = new CancellationTokenSource();
        using var secondCancellation = new CancellationTokenSource();
        secondCancellation.Cancel();
        using var observation = new CancellationTokenSource(ObservationTimeout);
        var start = harness.CallAsync("start_debug", new JsonObject { ["program"] = harness.ProgramPath },
            "second-shutdown-caller-start", CancellationToken.None);
        Task? firstShutdown = null;
        Task? secondShutdown = null;
        Task<ShutdownObservation>? firstObservation = null;
        Task<ShutdownObservation>? secondObservation = null;
        Process? adapter = null;
        try
        {
            await harness.Fixture.WaitForTranscriptKindAsync("launch-response-gated", observation.Token);
            adapter = Process.GetProcessById(await harness.Fixture.GetProcessIdAsync(observation.Token));
            Assert.False(adapter.HasExited);
            Assert.False(start.IsCompleted);
            firstShutdown = harness.StopAsync(firstCancellation.Token);
            Assert.False(firstShutdown.IsCompleted);
            firstObservation = ObserveShutdownAsync(firstShutdown, adapter);

            // The first token is cancellable but remains uncancelled; only the joining caller requests cancellation.
            Assert.False(firstCancellation.IsCancellationRequested);
            secondShutdown = harness.StopAsync(secondCancellation.Token);
            secondObservation = ObserveShutdownAsync(secondShutdown, adapter);
            await AssertCancelledAfterOwnedExitAsync(firstShutdown, firstObservation,
                "The already-cancelled second caller did not cancel the shared shutdown or its unpublished start.");
            await AssertCancelledAfterOwnedExitAsync(secondShutdown, secondObservation,
                "The joining shutdown caller did not observe cancellation after owned process cleanup.");
            Assert.False(firstCancellation.IsCancellationRequested);
            Assert.DoesNotContain(await harness.Fixture.ReadTranscriptAsync(), static entry => entry.Kind == "launch-released");
            await AssertStartDidNotPublishAsync(start);
        }
        finally
        {
            harness.Fixture.ReleaseThreadsResponse();
            await Record.ExceptionAsync(async () => { await start; });
            await Record.ExceptionAsync(() => firstShutdown ?? harness.StopAsync(CancellationToken.None));
            if (secondShutdown is not null)
            {
                await Record.ExceptionAsync(() => secondShutdown);
            }
            if (firstObservation is not null)
            {
                await firstObservation;
            }
            if (secondObservation is not null)
            {
                await secondObservation;
            }
            if (adapter is not null)
            {
                try
                {
                    await adapter.WaitForExitAsync().WaitAsync(ObservationTimeout);
                }
                finally
                {
                    adapter.Dispose();
                }
            }
        }
    }

    [Theory]
    [InlineData("before-assignment")]
    [InlineData("after-assignment")]
    public async Task FailedWindowsLaunch_UnconfirmedTermination_RetainsExactCreationHandles(string phase)
    {
        if (!OperatingSystem.IsWindows()) return;
        SafeProcessHandle? witness = null;
        SafeFileHandle? jobWitness = null;
        IntPtr originalProcess = IntPtr.Zero;
        IntPtr originalJob = IntPtr.Zero;
        var terminationAttempts = 0;
        var setupFailure = new InvalidOperationException("controlled failure before session construction");
        void Phase(string current, IntPtr process, IntPtr job)
        {
            if (current != phase) return;
            if (!DuplicateHandle(GetCurrentProcess(), process, GetCurrentProcess(), out var processCopy, 0, false, 2)) return;
            var processWitness = new SafeProcessHandle(processCopy, ownsHandle: true);
            if (!DuplicateHandle(GetCurrentProcess(), job, GetCurrentProcess(), out var jobCopy, 0, false, 2))
            {
                processWitness.Dispose();
                return;
            }
            witness = processWitness;
            jobWitness = new SafeFileHandle(jobCopy, ownsHandle: true);
            originalProcess = process;
            originalJob = job;
            throw setupFailure;
        }
        bool Terminate(IntPtr process, IntPtr job)
        {
            var exactProcess = Assert.IsType<SafeProcessHandle>(witness);
            Assert.True(CompareObjectHandles(process, exactProcess.DangerousGetHandle()));
            if (phase == "after-assignment")
                Assert.True(CompareObjectHandles(job, Assert.IsType<SafeFileHandle>(jobWitness).DangerousGetHandle()));
            if (Interlocked.Increment(ref terminationAttempts) == 1) return false;
            using var borrowed = new SafeProcessHandle(process, ownsHandle: false);
            return TerminateOwnedWitness(borrowed, 1);
        }
        var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(), launchPhaseForTest: Phase,
            launchTerminateForTest: Terminate);
        try
        {
            var result = await harness.CallAsync("start_debug", new JsonObject { ["program"] = harness.ProgramPath }, "pre-session-" + phase);
            Assert.True(result.IsError == true);
            harness.AssertNoPublishedSessions();
            var process = Assert.IsType<SafeProcessHandle>(witness);
            var job = Assert.IsType<SafeFileHandle>(jobWitness);
            Assert.Equal(1, terminationAttempts);
            Assert.Equal(258u, WaitForSingleObject(process, 0));
            Assert.True(CompareObjectHandles(originalProcess, process.DangerousGetHandle()), "Unconfirmed cleanup must retain the original creation handle.");
            if (phase == "after-assignment")
                Assert.True(CompareObjectHandles(originalJob, job.DangerousGetHandle()), "The assigned Job handle must remain owned until drain.");
            await harness.StopAsync(CancellationToken.None).WaitAsync(ObservationTimeout);
            Assert.Equal(2, terminationAttempts);
            Assert.Equal(0u, WaitForSingleObject(process, 5000));
            Assert.True(QueryInformationJobObject(job, 1, out var accounting, (uint)Marshal.SizeOf<JobAccounting>(), IntPtr.Zero));
            Assert.Equal(0u, accounting.ActiveProcesses);
            Assert.False(CompareObjectHandles(originalProcess, process.DangerousGetHandle()), "The retained process handle must close after confirmed cleanup.");
            if (phase == "after-assignment")
                Assert.False(CompareObjectHandles(originalJob, job.DangerousGetHandle()), "The retained Job handle must close after confirmed drain.");
        }
        finally
        {
            if (witness is not null)
            {
                if (WaitForSingleObject(witness, 0) == 258u)
                    Assert.True(TerminateOwnedWitness(witness, 1));
                Assert.Equal(0u, WaitForSingleObject(witness, 5000));
                harness.Fixture.MarkCleanupConfirmed();
            }
            var failure = await Record.ExceptionAsync(() => harness.StopAsync(CancellationToken.None));
            if (failure is not null) harness.AcceptObservedShutdownFailure(failure);
            await harness.DisposeAsync();
            jobWitness?.Dispose();
            witness?.Dispose();
        }
    }

    [Fact]
    public async Task FailedWindowsLaunch_UnconfirmedExitWait_RetainsAssignedCreationHandles()
    {
        if (!OperatingSystem.IsWindows()) return;
        SafeProcessHandle? witness = null;
        SafeFileHandle? jobWitness = null;
        IntPtr originalProcess = IntPtr.Zero;
        IntPtr originalJob = IntPtr.Zero;
        var waitFailures = 0;
        void Phase(string phase, IntPtr process, IntPtr job)
        {
            if (phase != "after-assignment") return;
            if (!DuplicateHandle(GetCurrentProcess(), process, GetCurrentProcess(), out var processCopy, 0, false, 2)) return;
            var processWitness = new SafeProcessHandle(processCopy, ownsHandle: true);
            if (!DuplicateHandle(GetCurrentProcess(), job, GetCurrentProcess(), out var jobCopy, 0, false, 2))
            {
                processWitness.Dispose();
                return;
            }
            witness = processWitness;
            jobWitness = new SafeFileHandle(jobCopy, ownsHandle: true);
            originalProcess = process;
            originalJob = job;
            throw new InvalidOperationException("controlled pre-session setup failure");
        }
        bool Terminate(IntPtr process, IntPtr job)
        {
            Assert.True(CompareObjectHandles(process, Assert.IsType<SafeProcessHandle>(witness).DangerousGetHandle()));
            Assert.True(CompareObjectHandles(job, Assert.IsType<SafeFileHandle>(jobWitness).DangerousGetHandle()));
            using var borrowed = new SafeProcessHandle(process, ownsHandle: false);
            return TerminateOwnedWitness(borrowed, 1);
        }
        uint Wait(IntPtr process, uint milliseconds)
        {
            Assert.True(CompareObjectHandles(process, Assert.IsType<SafeProcessHandle>(witness).DangerousGetHandle()));
            if (Interlocked.Increment(ref waitFailures) == 1) return uint.MaxValue;
            using var borrowed = new SafeProcessHandle(process, ownsHandle: false);
            return WaitForSingleObject(borrowed, milliseconds);
        }
        var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(), launchPhaseForTest: Phase,
            launchTerminateForTest: Terminate, launchWaitForTest: Wait);
        try
        {
            var result = await harness.CallAsync("start_debug", new JsonObject { ["program"] = harness.ProgramPath }, "pre-session-wait");
            Assert.True(result.IsError == true);
            // The failed launch retained an assigned creation handle because the exit wait
            // did not settle, so the start did not end in a settled state. Reporting
            // "no such session" would deny the cleanup the host still owes.
            var failedStart = Content(result);
            Assert.Equal("debug_session_cleanup_unconfirmed", failedStart["kind"]?.GetValue<string>());
            Assert.Equal("DEBUG_SESSION_CLEANUP_UNCONFIRMED", failedStart["error"]?.GetValue<string>());
            Assert.Null(failedStart["debugSessionId"]);
            harness.AssertNoPublishedSessions();
            var process = Assert.IsType<SafeProcessHandle>(witness);
            var job = Assert.IsType<SafeFileHandle>(jobWitness);
            Assert.Equal(1, waitFailures);
            Assert.True(CompareObjectHandles(originalProcess, process.DangerousGetHandle()));
            Assert.True(CompareObjectHandles(originalJob, job.DangerousGetHandle()));
            await harness.StopAsync(CancellationToken.None).WaitAsync(ObservationTimeout);
            Assert.Equal(0u, WaitForSingleObject(process, 5000));
            Assert.True(QueryInformationJobObject(job, 1, out var accounting, (uint)Marshal.SizeOf<JobAccounting>(), IntPtr.Zero));
            Assert.Equal(0u, accounting.ActiveProcesses);
            Assert.False(CompareObjectHandles(originalProcess, process.DangerousGetHandle()));
            Assert.False(CompareObjectHandles(originalJob, job.DangerousGetHandle()));
        }
        finally
        {
            if (witness is not null)
            {
                if (WaitForSingleObject(witness, 0) == 258u) Assert.True(TerminateOwnedWitness(witness, 1));
                Assert.Equal(0u, WaitForSingleObject(witness, 5000));
                harness.Fixture.MarkCleanupConfirmed();
            }
            var failure = await Record.ExceptionAsync(() => harness.StopAsync(CancellationToken.None));
            if (failure is not null) harness.AcceptObservedShutdownFailure(failure);
            await harness.DisposeAsync();
            jobWitness?.Dispose();
            witness?.Dispose();
        }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task LegacyCleanupProcesses_UnpublishedStart_OnlyOwnerRetriesExactJob(bool unrelatedFailure)
    {
        if (!OperatingSystem.IsWindows()) return;
        const string muxA = "unpublished-owner-a";
        const string muxB = "unpublished-owner-b";
        object? retainedJob = null;
        var observations = 0;
        var publishAttempts = 0;
        var sticky = new IOException("separate recorded cleanup failure");
        void Observe(object owner)
        {
            if (retainedJob is null) retainedJob = owner;
            if (!ReferenceEquals(retainedJob, owner)) return;
            if (Interlocked.Increment(ref observations) <= 3)
                throw new IOException("controlled unconfirmed Job observation");
        }
        var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(), jobObservationForTest: Observe,
            beforePublishForTest: _ =>
            {
                if (Interlocked.Increment(ref publishAttempts) == 1) throw new InvalidOperationException("controlled unpublished start");
            });
        harness.EnableLegacyCompat();
        try
        {
            var start = Content(await harness.CallLegacyWithMetaAsync("start_debug", new JsonObject
            {
                ["program"] = harness.ProgramPath,
                ["pre_build"] = false,
            }, "public-cleanup-start", muxA));
            Assert.NotNull(start["error"]);
            Assert.NotNull(retainedJob);
            Assert.Equal(2, observations);
            Assert.False(JobHandle(retainedJob!).IsClosed);
            harness.AssertNoPublishedSessions();
            if (unrelatedFailure) harness.InjectRecordedCleanupFailure(sticky);

            var status = Content(await harness.CallLegacyWithMetaAsync("cleanup_processes", new JsonObject { ["force"] = false }, "public-cleanup-status", muxA));
            Assert.Equal("status", status["data"]?["action"]?.GetValue<string>());
            Assert.False(status["data"]?["observations_complete"]?.GetValue<bool>() ?? true);
            Assert.Equal(2, observations);
            Assert.False(JobHandle(retainedJob!).IsClosed);
            var denied = Content(await harness.CallLegacyWithMetaAsync("cleanup_processes", new JsonObject { ["force"] = true }, "public-cleanup-foreign", muxB));
            Assert.NotNull(denied["error"]);
            Assert.Equal(2, observations);
            Assert.False(JobHandle(retainedJob!).IsClosed);

            var first = Content(await harness.CallLegacyWithMetaAsync("cleanup_processes", new JsonObject { ["force"] = true }, "public-cleanup-first", muxA));
            Assert.NotNull(first["error"]);
            Assert.False(first["data"]?["complete"]?.GetValue<bool>() ?? true);
            Assert.True(first["data"]?["remaining_owners"]?.GetValue<int>() >= 1);
            Assert.Equal(3, observations);
            Assert.False(JobHandle(retainedJob!).IsClosed);
            var retry = Content(await harness.CallLegacyWithMetaAsync("cleanup_processes", new JsonObject { ["force"] = true }, "public-cleanup-retry", muxA));
            Assert.Equal(4, observations);
            Assert.True(JobHandle(retainedJob!).IsClosed);
            if (unrelatedFailure)
            {
                Assert.NotNull(retry["error"]);
                Assert.False(retry["data"]?["complete"]?.GetValue<bool>() ?? true);
                Assert.Same(sticky, harness.RecordedCleanupFailure());
            }
            else
            {
                Assert.Null(retry["error"]);
                Assert.True(retry["data"]?["complete"]?.GetValue<bool>());
                var next = Content(await harness.CallLegacyWithMetaAsync("start_debug", new JsonObject
                {
                    ["program"] = harness.ProgramPath,
                    ["pre_build"] = false,
                }, "public-cleanup-next-start", muxA));
                Assert.True(next["data"]?["success"]?.GetValue<bool>(), next.ToJsonString());
                var stop = Content(await harness.CallLegacyWithMetaAsync("stop_debug", new JsonObject(), "public-cleanup-next-stop", muxA));
                Assert.True(stop["data"]?["success"]?.GetValue<bool>(), stop.ToJsonString());
            }
        }
        finally
        {
            var failure = await Record.ExceptionAsync(() => harness.StopAsync(CancellationToken.None));
            if (failure is not null)
            {
                failure = await Record.ExceptionAsync(() => harness.StopAsync(CancellationToken.None));
                if (failure is not null) harness.AcceptObservedShutdownFailure(failure);
            }
            if (retainedJob is not null && !JobHandle(retainedJob).IsClosed) await FinishObservedJobAsync(retainedJob);
            if (retainedJob is not null) harness.Fixture.MarkCleanupConfirmed();
            await harness.DisposeAsync();
        }
    }

    [Fact]
    public async Task LegacyCleanupProcesses_PreSessionFailure_OnlyOwnerRetriesCreationHandles()
    {
        if (!OperatingSystem.IsWindows()) return;
        const string muxA = "creation-owner-a";
        const string muxB = "creation-owner-b";
        SafeProcessHandle? witness = null;
        SafeFileHandle? jobWitness = null;
        IntPtr originalProcess = IntPtr.Zero;
        IntPtr originalJob = IntPtr.Zero;
        var terminationAttempts = 0;
        var injected = false;
        void Phase(string phase, IntPtr process, IntPtr job)
        {
            if (injected || phase != "after-assignment") return;
            if (!DuplicateHandle(GetCurrentProcess(), process, GetCurrentProcess(), out var processCopy, 0, false, 2)) return;
            var processWitness = new SafeProcessHandle(processCopy, ownsHandle: true);
            if (!DuplicateHandle(GetCurrentProcess(), job, GetCurrentProcess(), out var jobCopy, 0, false, 2))
            {
                processWitness.Dispose();
                return;
            }
            injected = true;
            witness = processWitness;
            jobWitness = new SafeFileHandle(jobCopy, ownsHandle: true);
            originalProcess = process;
            originalJob = job;
            throw new InvalidOperationException("controlled pre-session setup failure");
        }
        bool Terminate(IntPtr process, IntPtr job)
        {
            Assert.True(CompareObjectHandles(process, Assert.IsType<SafeProcessHandle>(witness).DangerousGetHandle()));
            Assert.True(CompareObjectHandles(job, Assert.IsType<SafeFileHandle>(jobWitness).DangerousGetHandle()));
            if (Interlocked.Increment(ref terminationAttempts) <= 2) return false;
            using var borrowed = new SafeProcessHandle(process, ownsHandle: false);
            return TerminateOwnedWitness(borrowed, 1);
        }
        var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(), launchPhaseForTest: Phase,
            launchTerminateForTest: Terminate);
        harness.EnableLegacyCompat();
        try
        {
            var start = Content(await harness.CallLegacyWithMetaAsync("start_debug", new JsonObject
            {
                ["program"] = harness.ProgramPath,
                ["pre_build"] = false,
            }, "pre-session-public-start", muxA));
            Assert.NotNull(start["error"]);
            var process = Assert.IsType<SafeProcessHandle>(witness);
            var job = Assert.IsType<SafeFileHandle>(jobWitness);
            Assert.Equal(1, terminationAttempts);
            Assert.Equal(258u, WaitForSingleObject(process, 0));
            Assert.True(CompareObjectHandles(originalProcess, process.DangerousGetHandle()));
            Assert.True(CompareObjectHandles(originalJob, job.DangerousGetHandle()));
            var status = Content(await harness.CallLegacyWithMetaAsync("cleanup_processes", new JsonObject { ["force"] = false }, "pre-session-public-status", muxA));
            Assert.Equal("status", status["data"]?["action"]?.GetValue<string>());
            Assert.False(status["data"]?["observations_complete"]?.GetValue<bool>() ?? true);
            Assert.Equal(1, terminationAttempts);
            var denied = Content(await harness.CallLegacyWithMetaAsync("cleanup_processes", new JsonObject { ["force"] = true }, "pre-session-public-foreign", muxB));
            Assert.NotNull(denied["error"]);
            Assert.Equal(1, terminationAttempts);
            Assert.Equal(258u, WaitForSingleObject(process, 0));
            var first = Content(await harness.CallLegacyWithMetaAsync("cleanup_processes", new JsonObject { ["force"] = true }, "pre-session-public-first", muxA));
            Assert.NotNull(first["error"]);
            Assert.False(first["data"]?["complete"]?.GetValue<bool>() ?? true);
            Assert.True(first["data"]?["remaining_owners"]?.GetValue<int>() >= 1);
            Assert.Equal(2, terminationAttempts);
            Assert.True(CompareObjectHandles(originalProcess, process.DangerousGetHandle()));
            Assert.True(CompareObjectHandles(originalJob, job.DangerousGetHandle()));
            var retry = Content(await harness.CallLegacyWithMetaAsync("cleanup_processes", new JsonObject { ["force"] = true }, "pre-session-public-retry", muxA));
            Assert.Null(retry["error"]);
            Assert.True(retry["data"]?["complete"]?.GetValue<bool>());
            Assert.Equal(3, terminationAttempts);
            Assert.Equal(0u, WaitForSingleObject(process, 5000));
            Assert.True(QueryInformationJobObject(job, 1, out var accounting, (uint)Marshal.SizeOf<JobAccounting>(), IntPtr.Zero));
            Assert.Equal(0u, accounting.ActiveProcesses);
            Assert.False(CompareObjectHandles(originalProcess, process.DangerousGetHandle()));
            Assert.False(CompareObjectHandles(originalJob, job.DangerousGetHandle()));
            var next = Content(await harness.CallLegacyWithMetaAsync("start_debug", new JsonObject
            {
                ["program"] = harness.ProgramPath,
                ["pre_build"] = false,
            }, "pre-session-public-next", muxA));
            Assert.True(next["data"]?["success"]?.GetValue<bool>(), next.ToJsonString());
            var stop = Content(await harness.CallLegacyWithMetaAsync("stop_debug", new JsonObject(), "pre-session-public-stop", muxA));
            Assert.True(stop["data"]?["success"]?.GetValue<bool>(), stop.ToJsonString());
        }
        finally
        {
            var failure = await Record.ExceptionAsync(() => harness.StopAsync(CancellationToken.None));
            if (failure is not null)
            {
                failure = await Record.ExceptionAsync(() => harness.StopAsync(CancellationToken.None));
                if (failure is not null) harness.AcceptObservedShutdownFailure(failure);
            }
            if (witness is not null)
            {
                if (WaitForSingleObject(witness, 0) == 258u) Assert.True(TerminateOwnedWitness(witness, 1));
                Assert.Equal(0u, WaitForSingleObject(witness, 5000));
                harness.Fixture.MarkCleanupConfirmed();
            }
            await harness.DisposeAsync();
            jobWitness?.Dispose();
            witness?.Dispose();
        }
    }

    [Fact]
    public async Task LegacyCleanupProcesses_PreSessionOwner_ConcurrentShutdownJoinsOneRetry()
    {
        if (!OperatingSystem.IsWindows()) return;
        const string mux = "creation-concurrent-owner";
        SafeProcessHandle? witness = null;
        SafeFileHandle? jobWitness = null;
        IntPtr originalProcess = IntPtr.Zero;
        IntPtr originalJob = IntPtr.Zero;
        var attempts = 0;
        var active = 0;
        var overlap = 0;
        var entered = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        using var release = new ManualResetEventSlim(false);
        void Phase(string phase, IntPtr process, IntPtr job)
        {
            if (phase != "after-assignment") return;
            if (!DuplicateHandle(GetCurrentProcess(), process, GetCurrentProcess(), out var processCopy, 0, false, 2)) return;
            var processWitness = new SafeProcessHandle(processCopy, ownsHandle: true);
            if (!DuplicateHandle(GetCurrentProcess(), job, GetCurrentProcess(), out var jobCopy, 0, false, 2))
            {
                processWitness.Dispose();
                return;
            }
            witness = processWitness;
            jobWitness = new SafeFileHandle(jobCopy, ownsHandle: true);
            originalProcess = process;
            originalJob = job;
            throw new InvalidOperationException("controlled concurrent cleanup setup failure");
        }
        bool Terminate(IntPtr process, IntPtr job)
        {
            Assert.True(CompareObjectHandles(process, Assert.IsType<SafeProcessHandle>(witness).DangerousGetHandle()));
            Assert.True(CompareObjectHandles(job, Assert.IsType<SafeFileHandle>(jobWitness).DangerousGetHandle()));
            if (Interlocked.Increment(ref attempts) == 1) return false;
            if (Interlocked.Increment(ref active) != 1)
            {
                Interlocked.Increment(ref overlap);
                Interlocked.Decrement(ref active);
                return false;
            }
            try
            {
                entered.TrySetResult(true);
                if (!release.Wait(TimeSpan.FromSeconds(10))) return false;
                using var borrowed = new SafeProcessHandle(process, ownsHandle: false);
                return TerminateOwnedWitness(borrowed, 1);
            }
            finally { Interlocked.Decrement(ref active); }
        }
        var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(), launchPhaseForTest: Phase,
            launchTerminateForTest: Terminate);
        harness.EnableLegacyCompat();
        Task<CallToolResult>? cleanup = null;
        Task? shutdown = null;
        var shutdownStarted = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        try
        {
            var start = Content(await harness.CallLegacyWithMetaAsync("start_debug", new JsonObject
            {
                ["program"] = harness.ProgramPath,
                ["pre_build"] = false,
            }, "concurrent-public-start", mux));
            Assert.NotNull(start["error"]);
            var process = Assert.IsType<SafeProcessHandle>(witness);
            var job = Assert.IsType<SafeFileHandle>(jobWitness);
            Assert.Equal(1, Volatile.Read(ref attempts));
            Assert.Equal(258u, WaitForSingleObject(process, 0));
            var denied = Content(await harness.CallLegacyWithMetaAsync("cleanup_processes", new JsonObject { ["force"] = true },
                "concurrent-public-foreign", "creation-concurrent-foreign"));
            Assert.NotNull(denied["error"]);
            Assert.Equal(1, Volatile.Read(ref attempts));
            Assert.True(CompareObjectHandles(originalProcess, process.DangerousGetHandle()));
            Assert.True(CompareObjectHandles(originalJob, job.DangerousGetHandle()));
            cleanup = Task.Run(() => harness.CallLegacyWithMetaAsync("cleanup_processes", new JsonObject { ["force"] = true },
                "concurrent-public-cleanup", mux));
            var enteredOrCompleted = await Task.WhenAny(entered.Task, cleanup, Task.Delay(ObservationTimeout));
            Assert.Same(entered.Task, enteredOrCompleted);
            await entered.Task;
            Assert.False(cleanup.IsCompleted, "Cleanup must not report success before the owned attempt drains.");
            shutdown = Task.Run(async () =>
            {
                shutdownStarted.TrySetResult(true);
                await harness.StopAsync(CancellationToken.None);
            });
            await shutdownStarted.Task.WaitAsync(ObservationTimeout);
            var early = await Task.WhenAny(shutdown, Task.Delay(TimeSpan.FromMilliseconds(300)));
            Assert.NotSame(shutdown, early);
            Assert.Equal(258u, WaitForSingleObject(process, 0));
            Assert.True(CompareObjectHandles(originalProcess, process.DangerousGetHandle()));
            Assert.True(CompareObjectHandles(originalJob, job.DangerousGetHandle()));
            release.Set();
            var cleanupResult = Content(await cleanup.WaitAsync(TimeSpan.FromSeconds(15)));
            await shutdown.WaitAsync(TimeSpan.FromSeconds(15));
            Assert.Equal(0, Volatile.Read(ref overlap));
            Assert.Equal(2, Volatile.Read(ref attempts));
            Assert.Equal(0u, WaitForSingleObject(process, 5000));
            Assert.True(QueryInformationJobObject(job, 1, out var accounting, (uint)Marshal.SizeOf<JobAccounting>(), IntPtr.Zero));
            Assert.Equal(0u, accounting.ActiveProcesses);
            Assert.False(CompareObjectHandles(originalProcess, process.DangerousGetHandle()));
            Assert.False(CompareObjectHandles(originalJob, job.DangerousGetHandle()));
            if (cleanupResult["data"]?["complete"]?.GetValue<bool>() == true)
                Assert.Null(cleanupResult["error"]);
        }
        finally
        {
            release.Set();
            if (cleanup is not null) await Record.ExceptionAsync(async () => await cleanup.WaitAsync(TimeSpan.FromSeconds(15)));
            if (shutdown is not null)
            {
                var failure = await Record.ExceptionAsync(() => shutdown.WaitAsync(TimeSpan.FromSeconds(15)));
                if (failure is not null) harness.AcceptObservedShutdownFailure(failure);
            }
            if (witness is not null)
            {
                if (WaitForSingleObject(witness, 0) == 258u) Assert.True(TerminateOwnedWitness(witness, 1));
                Assert.Equal(0u, WaitForSingleObject(witness, 5000));
                harness.Fixture.MarkCleanupConfirmed();
            }
            var finalFailure = await Record.ExceptionAsync(() => harness.StopAsync(CancellationToken.None));
            if (finalFailure is not null) harness.AcceptObservedShutdownFailure(finalFailure);
            await harness.DisposeAsync();
            jobWitness?.Dispose();
            witness?.Dispose();
        }
    }

    [Theory]
    [InlineData(1)]
    [InlineData(2)]
    public async Task FailedStart_UnconfirmedJobDrain_ShutdownRetriesExactOwner(int failedObservations)
    {
        if (!OperatingSystem.IsWindows()) return;
        var observations = new List<object>();
        var observationGate = new object();
        var firstObservation = new TaskCompletionSource<object>(TaskCreationOptions.RunContinuationsAsynchronously);
        var sentinel = new IOException("controlled job observation failure before drain confirmation");
        void Observe(object owner)
        {
            lock (observationGate)
            {
                observations.Add(owner);
                if (observations.Count <= failedObservations)
                {
                    firstObservation.TrySetResult(owner);
                    throw sentinel;
                }
            }
        }

        var harness = await RegistryHostHarness.CreateAsync(
            new FixtureConfiguration(SuppressLifecycleEvents: true), holdLaunchResponse: true,
            jobObservationForTest: Observe);
        using var startCancellation = new CancellationTokenSource();
        using var deadline = new CancellationTokenSource(ObservationTimeout);
        var start = harness.CallAsync("start_debug", new JsonObject { ["program"] = harness.ProgramPath },
            "failed-start-job-owner", startCancellation.Token);
        object? owner = null;
        Exception? shutdownFailure = null;
        try
        {
            await harness.Fixture.WaitForTranscriptKindAsync("launch-response-gated", deadline.Token);
            startCancellation.Cancel();
            owner = await firstObservation.Task.WaitAsync(ObservationTimeout);
            var handle = Assert.IsAssignableFrom<SafeHandle>(owner.GetType().GetField("_job", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(owner));
            await AssertUnconfirmedStartFaultAsync(start, sentinel);
            harness.AssertNoPublishedSessions();
            Assert.False(handle.IsClosed, "The exact unconfirmed Job handle must remain owned.");
            shutdownFailure = await Record.ExceptionAsync(() => harness.StopAsync(CancellationToken.None).WaitAsync(ObservationTimeout));
            if (failedObservations == 2)
            {
                Assert.NotNull(shutdownFailure);
                Assert.False(handle.IsClosed, "A second unconfirmed drain must retain the Job.");
                shutdownFailure = await Record.ExceptionAsync(() => harness.StopAsync(CancellationToken.None).WaitAsync(ObservationTimeout));
            }
            Assert.Null(shutdownFailure);
            lock (observationGate)
            {
                Assert.Equal(failedObservations + 1, observations.Count);
                Assert.All(observations, observed => Assert.Same(owner, observed));
            }
            Assert.True(handle.IsClosed, "The exact Job must be released after a confirmed retry.");
        }
        finally
        {
            startCancellation.Cancel();
            harness.Fixture.ReleaseThreadsResponse();
            await Record.ExceptionAsync(async () => await start.WaitAsync(ObservationTimeout));
            if (owner is not null)
            {
                var handle = Assert.IsAssignableFrom<SafeHandle>(owner.GetType().GetField("_job", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(owner));
                if (!handle.IsClosed)
                {
                    var wait = owner.GetType().GetMethod("WaitForDrainAsync", BindingFlags.Instance | BindingFlags.NonPublic)!;
                    await Assert.IsAssignableFrom<Task>(wait.Invoke(owner, [TimeSpan.FromSeconds(5)]));
                    ((IDisposable)owner).Dispose();
                }
                harness.Fixture.MarkCleanupConfirmed();
            }
            if (shutdownFailure is null)
            {
                var failure = await Record.ExceptionAsync(() => harness.StopAsync(CancellationToken.None));
                if (failure is not null) harness.AcceptObservedShutdownFailure(failure);
            }
            await harness.DisposeAsync();
        }
    }

    [Fact]
    public async Task FailedStart_ConcurrentUnconfirmedJobs_ShutdownRetriesBothOwners()
    {
        if (!OperatingSystem.IsWindows()) return;
        var gate = new object();
        var observations = new Dictionary<object, int>(ReferenceEqualityComparer.Instance);
        var sentinel = new IOException("controlled first observation failure");
        void Observe(object owner)
        {
            lock (gate)
            {
                observations.TryGetValue(owner, out var count);
                observations[owner] = count + 1;
                if (count == 0) throw sentinel;
            }
        }

        var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(SuppressLifecycleEvents: true),
            holdLaunchResponse: true, jobObservationForTest: Observe);
        using var cancellation = new CancellationTokenSource();
        using var deadline = new CancellationTokenSource(ObservationTimeout);
        var first = harness.CallAsync("start_debug", new JsonObject { ["program"] = harness.ProgramPath }, "concurrent-owner-1", cancellation.Token);
        var second = harness.CallAsync("start_debug", new JsonObject { ["program"] = harness.ProgramPath }, "concurrent-owner-2", cancellation.Token);
        try
        {
            await harness.Fixture.WaitForDapRequestCountAsync("launch", 2, deadline.Token);
            cancellation.Cancel();
            await AssertUnconfirmedStartFaultAsync(first, sentinel);
            await AssertUnconfirmedStartFaultAsync(second, sentinel);
            harness.AssertNoPublishedSessions();
            lock (gate) Assert.Equal(2, observations.Count);
            await harness.StopAsync(CancellationToken.None).WaitAsync(ObservationTimeout);
            lock (gate)
            {
                Assert.Equal(2, observations.Count);
                Assert.All(observations, entry => Assert.Equal(2, entry.Value));
                foreach (var owner in observations.Keys)
                {
                    var handle = Assert.IsAssignableFrom<SafeHandle>(owner.GetType().GetField("_job", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(owner));
                    Assert.True(handle.IsClosed);
                }
            }
        }
        finally
        {
            cancellation.Cancel();
            harness.Fixture.ReleaseThreadsResponse();
            await Record.ExceptionAsync(async () => await Task.WhenAll(first, second).WaitAsync(ObservationTimeout));
            object[] owners;
            lock (gate) owners = observations.Keys.ToArray();
            foreach (var owner in owners)
            {
                var handle = Assert.IsAssignableFrom<SafeHandle>(owner.GetType().GetField("_job", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(owner));
                if (!handle.IsClosed)
                {
                    var wait = owner.GetType().GetMethod("WaitForDrainAsync", BindingFlags.Instance | BindingFlags.NonPublic)!;
                    await Assert.IsAssignableFrom<Task>(wait.Invoke(owner, [TimeSpan.FromSeconds(5)]));
                    ((IDisposable)owner).Dispose();
                }
            }
            if (owners.Length == 2) harness.Fixture.MarkCleanupConfirmed();
            var failure = await Record.ExceptionAsync(() => harness.StopAsync(CancellationToken.None));
            if (failure is not null) harness.AcceptObservedShutdownFailure(failure);
            await harness.DisposeAsync();
        }
    }

    [Fact]
    public async Task FailedAttach_PreDispatchUnconfirmedJob_ShutdownRetriesSameOwnerWithoutTouchingTarget()
    {
        if (!OperatingSystem.IsWindows()) return;
        object? job = null;
        var observations = 0;
        var beforeInitialize = new InvalidOperationException("controlled pre-attach initialization failure");
        void Observe(object owner)
        {
            job = owner;
            if (Interlocked.Increment(ref observations) == 1) throw new IOException("controlled attach Job observation failure");
        }
        var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(), jobObservationForTest: Observe,
            beforeAttachInitializeForTest: _ => throw beforeInitialize);
        harness.EnableLegacyCompat();
        using var target = harness.Fixture.StartOwnedTarget();
        try
        {
            var attach = Content(await harness.CallLegacyAsync("attach_debug", new JsonObject { ["process_id"] = target.Id }, "unconfirmed-pre-attach"));
            Assert.NotNull(attach["error"]);
            Assert.NotNull(job);
            Assert.False(JobHandle(job!).IsClosed);
            Assert.False(target.HasExited);
            Assert.DoesNotContain(await harness.Fixture.ReadTranscriptAsync(), entry => entry.Kind == "request" && entry.Command is "attach" or "terminate");
            await harness.StopAsync(CancellationToken.None).WaitAsync(ObservationTimeout);
            Assert.Equal(2, observations);
            Assert.True(JobHandle(job!).IsClosed);
            Assert.False(target.HasExited);
        }
        finally
        {
            if (job is not null) await FinishObservedJobAsync(job);
            if (job is not null) harness.Fixture.MarkCleanupConfirmed();
            var failure = await Record.ExceptionAsync(() => harness.StopAsync(CancellationToken.None));
            if (failure is not null) harness.AcceptObservedShutdownFailure(failure);
            await FixtureProcess.StopOwnedTargetAsync(target);
            await harness.DisposeAsync();
        }
    }

    [Fact]
    public async Task FailedPublication_TwoUnconfirmedCleanupAttempts_ShutdownRetriesSameOwner()
    {
        if (!OperatingSystem.IsWindows()) return;
        object? job = null;
        var observations = 0;
        void Observe(object owner)
        {
            if (job is null) job = owner;
            else Assert.Same(job, owner);
            if (Interlocked.Increment(ref observations) <= 2) throw new IOException("controlled unpublished Job observation failure");
        }
        var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(), jobObservationForTest: Observe,
            beforePublishForTest: _ => throw new InvalidOperationException("controlled publication failure"));
        try
        {
            var result = await harness.CallAsync("start_debug", new JsonObject { ["program"] = harness.ProgramPath }, "unpublished-unconfirmed");
            Assert.True(result.IsError == true);
            harness.AssertNoPublishedSessions();
            Assert.Equal(2, observations);
            Assert.NotNull(job);
            Assert.False(JobHandle(job!).IsClosed);
            await harness.StopAsync(CancellationToken.None).WaitAsync(ObservationTimeout);
            Assert.Equal(3, observations);
            Assert.True(JobHandle(job!).IsClosed);
        }
        finally
        {
            if (job is not null) await FinishObservedJobAsync(job);
            if (job is not null) harness.Fixture.MarkCleanupConfirmed();
            var failure = await Record.ExceptionAsync(() => harness.StopAsync(CancellationToken.None));
            if (failure is not null) harness.AcceptObservedShutdownFailure(failure);
            await harness.DisposeAsync();
        }
    }

    [Fact]
    public async Task Shutdown_PublishedAndFailedStartJobsUnconfirmed_RetryDrainsBothWithoutStickyFailure()
    {
        if (!OperatingSystem.IsWindows()) return;
        var gate = new object();
        var observations = new Dictionary<object, int>(ReferenceEqualityComparer.Instance);
        var fail = true;
        void Observe(object owner)
        {
            lock (gate)
            {
                observations.TryGetValue(owner, out var count);
                observations[owner] = count + 1;
                if (fail) throw new IOException("controlled retryable Job observation failure");
            }
        }
        var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(), jobObservationForTest: Observe);
        using var cancellation = new CancellationTokenSource();
        using var deadline = new CancellationTokenSource(ObservationTimeout);
        Task<CallToolResult>? pending = null;
        try
        {
            var started = Content(await harness.CallAsync("start_debug", new JsonObject { ["program"] = harness.ProgramPath }, "published-owner"));
            Assert.Equal("start_debug_success", started["kind"]?.GetValue<string>());
            harness.HoldLaterLaunch();
            pending = harness.CallAsync("start_debug", new JsonObject { ["program"] = harness.ProgramPath }, "failed-owner", cancellation.Token);
            await harness.Fixture.WaitForTranscriptKindAsync("launch-response-gated", deadline.Token);
            cancellation.Cancel();
            var failedStart = await Record.ExceptionAsync(async () => await pending.WaitAsync(ObservationTimeout));
            Assert.NotNull(failedStart);
            Assert.Equal("DapStartupCleanupException", failedStart.GetType().Name);
            var firstShutdown = await Record.ExceptionAsync(() => harness.StopAsync(CancellationToken.None).WaitAsync(ObservationTimeout));
            Assert.NotNull(firstShutdown);
            lock (gate)
            {
                Assert.Equal(2, observations.Count);
                Assert.All(observations.Keys, owner => Assert.False(JobHandle(owner).IsClosed));
                fail = false;
            }
            await harness.StopAsync(CancellationToken.None).WaitAsync(ObservationTimeout);
            lock (gate) Assert.All(observations.Keys, owner => Assert.True(JobHandle(owner).IsClosed));
        }
        finally
        {
            cancellation.Cancel();
            harness.Fixture.ReleaseThreadsResponse();
            if (pending is not null) await Record.ExceptionAsync(async () => await pending.WaitAsync(ObservationTimeout));
            object[] owners;
            lock (gate) { fail = false; owners = observations.Keys.ToArray(); }
            foreach (var owner in owners) await FinishObservedJobAsync(owner);
            if (owners.Length == 2) harness.Fixture.MarkCleanupConfirmed();
            var failure = await Record.ExceptionAsync(() => harness.StopAsync(CancellationToken.None));
            if (failure is not null) harness.AcceptObservedShutdownFailure(failure);
            await harness.DisposeAsync();
        }
    }

    [Fact]
    public async Task Shutdown_UnconfirmedJobRetry_PreservesSeparatePostCleanupFailure()
    {
        if (!OperatingSystem.IsWindows()) return;
        var gate = new object();
        var observations = new Dictionary<object, int>(ReferenceEqualityComparer.Instance);
        var jobFailure = new IOException("controlled unconfirmed Job observation");
        var callbackFailure = new IOException("controlled confirmed-cleanup callback failure");
        void Observe(object owner)
        {
            lock (gate)
            {
                observations.TryGetValue(owner, out var count);
                observations[owner] = count + 1;
                if (count == 0 && observations.Count == 2) throw jobFailure;
            }
        }
        var harness = await RegistryHostHarness.CreateAsync(new FixtureConfiguration(), holdLaunchResponse: true,
            jobObservationForTest: Observe, failedStartCleanupCompleted: () => throw callbackFailure);
        using var cancellation = new CancellationTokenSource();
        using var deadline = new CancellationTokenSource(ObservationTimeout);
        var first = harness.CallAsync("start_debug", new JsonObject { ["program"] = harness.ProgramPath }, "sticky-callback-1", cancellation.Token);
        var second = harness.CallAsync("start_debug", new JsonObject { ["program"] = harness.ProgramPath }, "sticky-callback-2", cancellation.Token);
        try
        {
            await harness.Fixture.WaitForDapRequestCountAsync("launch", 2, deadline.Token);
            cancellation.Cancel();
            var firstFailure = await Record.ExceptionAsync(async () => await first.WaitAsync(ObservationTimeout));
            var secondFailure = await Record.ExceptionAsync(async () => await second.WaitAsync(ObservationTimeout));
            Assert.NotNull(firstFailure);
            Assert.NotNull(secondFailure);
            Assert.Equal("DapStartupCleanupException", firstFailure.GetType().Name);
            Assert.Equal("DapStartupCleanupException", secondFailure.GetType().Name);
            var failures = FailureTree(firstFailure).Concat(FailureTree(secondFailure)).ToArray();
            Assert.Contains(failures, error => ReferenceEquals(error, callbackFailure));
            Assert.Contains(failures, error => ReferenceEquals(error, jobFailure));
            harness.AssertNoPublishedSessions();
            var shutdownFailure = await Record.ExceptionAsync(() => harness.StopAsync(CancellationToken.None).WaitAsync(ObservationTimeout));
            Assert.NotNull(shutdownFailure);
            harness.AcceptObservedShutdownFailure(shutdownFailure);
            Assert.Contains(FailureTree(shutdownFailure), error => ReferenceEquals(error, callbackFailure));
            lock (gate)
            {
                Assert.Equal(2, observations.Count);
                Assert.Contains(observations.Values, count => count == 2);
                Assert.All(observations.Keys, owner => Assert.True(JobHandle(owner).IsClosed));
            }
        }
        finally
        {
            cancellation.Cancel();
            harness.Fixture.ReleaseThreadsResponse();
            await Record.ExceptionAsync(async () => await Task.WhenAll(first, second).WaitAsync(ObservationTimeout));
            object[] owners;
            lock (gate) owners = observations.Keys.ToArray();
            foreach (var owner in owners) await FinishObservedJobAsync(owner);
            if (owners.Length == 2) harness.Fixture.MarkCleanupConfirmed();
            var failure = await Record.ExceptionAsync(() => harness.StopAsync(CancellationToken.None));
            if (failure is not null) harness.AcceptObservedShutdownFailure(failure);
            await harness.DisposeAsync();
        }
    }

    private static SafeHandle JobHandle(object owner) => Assert.IsAssignableFrom<SafeHandle>(
        owner.GetType().GetField("_job", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(owner));

    private static async Task FinishObservedJobAsync(object owner)
    {
        if (JobHandle(owner).IsClosed) return;
        var wait = owner.GetType().GetMethod("WaitForDrainAsync", BindingFlags.Instance | BindingFlags.NonPublic)!;
        await Assert.IsAssignableFrom<Task>(wait.Invoke(owner, [TimeSpan.FromSeconds(5)]));
        ((IDisposable)owner).Dispose();
    }

    [Fact]
    public async Task ShutdownCancellation_FailedNativeStartupCleanupFault_PreservesCancellationAndExactCleanupFailure()
    {
        Process? adapter = null;
        FixtureProcess? completedFixture = null;
        var cleanupCompleted = false;
        var observedJobs = new List<object>();
        var cleanupFailure = new IOException("controlled failed-start cleanup sentinel");
        Action afterFailedStartCleanup = () =>
        {
            var ownedAdapter = Assert.IsType<Process>(adapter);
            ownedAdapter.Refresh();
            Assert.True(ownedAdapter.HasExited, "The failure seam must run only after real owned adapter cleanup completes.");
            cleanupCompleted = true;
            (completedFixture ?? throw new InvalidOperationException("The owned fixture is unavailable.")).MarkCleanupConfirmed();
            throw cleanupFailure;
        };
        await using var harness = await RegistryHostHarness.CreateAsync(
            new FixtureConfiguration(SuppressLifecycleEvents: true), holdLaunchResponse: true,
            failedStartCleanupCompleted: afterFailedStartCleanup,
            jobObservationForTest: OperatingSystem.IsWindows() ? observedJobs.Add : null);
        completedFixture = harness.Fixture;
        using var shutdownCancellation = new CancellationTokenSource();
        using var observation = new CancellationTokenSource(ObservationTimeout);
        var start = harness.CallAsync("start_debug", new JsonObject { ["program"] = harness.ProgramPath },
            "failed-start-cleanup-fault", CancellationToken.None);
        Task? shutdown = null;
        Task<ShutdownObservation>? shutdownObservation = null;
        try
        {
            await harness.Fixture.WaitForTranscriptKindAsync("launch-response-gated", observation.Token);
            adapter = Process.GetProcessById(await harness.Fixture.GetProcessIdAsync(observation.Token));
            Assert.False(adapter.HasExited);
            Assert.False(start.IsCompleted);
            shutdown = harness.StopAsync(shutdownCancellation.Token);
            Assert.False(shutdown.IsCompleted);
            shutdownObservation = ObserveShutdownAsync(shutdown, adapter);
            shutdownCancellation.Cancel();

            var observationFailure = await Record.ExceptionAsync(async () =>
            {
                await shutdownObservation.WaitAsync(ObservationTimeout);
            });
            Assert.Null(observationFailure);
            var completed = await shutdownObservation;
            Assert.True(cleanupCompleted, "The raw cleanup sentinel must be thrown after real failed-start cleanup.");
            Assert.True(completed.AdapterExited);
            if (OperatingSystem.IsWindows())
            {
                var confirmedOwner = Assert.Single(observedJobs);
                var confirmedHandle = Assert.IsAssignableFrom<SafeHandle>(confirmedOwner.GetType()
                    .GetField("_job", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(confirmedOwner));
                Assert.True(confirmedHandle.IsClosed, "The post-cleanup exception must not represent a live Job owner.");
            }
            Assert.True(shutdown.IsFaulted,
                "A failed native-start cleanup must fault shared shutdown, not be replaced by shutdown cancellation.");
            Assert.False(shutdown.IsCanceled);
            var failures = FailureTree(Assert.IsType<AggregateException>(shutdown.Exception)).ToArray();
            Assert.Contains(failures, failure => ReferenceEquals(failure, cleanupFailure));
            Assert.Contains(failures, static failure => failure is OperationCanceledException cancellation
                && cancellation.CancellationToken.IsCancellationRequested);
            Assert.DoesNotContain(await harness.Fixture.ReadTranscriptAsync(), static entry => entry.Kind == "launch-released");
            await AssertStartDidNotPublishAsync(start);
            harness.AcceptObservedShutdownFailure(Assert.IsAssignableFrom<Exception>(completed.Failure));
        }
        finally
        {
            harness.Fixture.ReleaseThreadsResponse();
            await Record.ExceptionAsync(async () => { await start; });
            await Record.ExceptionAsync(() => shutdown ?? harness.StopAsync(CancellationToken.None));
            if (shutdownObservation is not null)
            {
                await shutdownObservation;
            }
            if (adapter is not null)
            {
                try
                {
                    await adapter.WaitForExitAsync().WaitAsync(ObservationTimeout);
                }
                finally
                {
                    adapter.Dispose();
                }
            }
        }
    }

    private static IEnumerable<Exception> FailureTree(Exception failure)
    {
        yield return failure;
        if (failure is AggregateException aggregate)
        {
            foreach (var inner in aggregate.InnerExceptions)
            {
                foreach (var nested in FailureTree(inner))
                {
                    yield return nested;
                }
            }
        }
        else if (failure.InnerException is { } inner)
        {
            foreach (var nested in FailureTree(inner))
            {
                yield return nested;
            }
        }
    }

    private static async Task AssertCancelledAfterOwnedExitAsync(
        Task shutdown, Task<ShutdownObservation> observation, string timeoutMessage)
    {
        var observationFailure = await Record.ExceptionAsync(async () =>
        {
            await observation.WaitAsync(ObservationTimeout);
        });
        Assert.False(observationFailure is TimeoutException, timeoutMessage);
        Assert.Null(observationFailure);
        var completed = await observation;
        Assert.IsAssignableFrom<OperationCanceledException>(completed.Failure);
        Assert.True(shutdown.IsCanceled, "The shared shutdown task must itself be cancelled.");
        Assert.True(completed.AdapterExited, "Shutdown must not report cancellation before the exact owned adapter exits.");
    }

    private static async Task AssertUnconfirmedStartFaultAsync(Task<CallToolResult> start, Exception sentinel)
    {
        var failure = await Record.ExceptionAsync(async () => await start.WaitAsync(ObservationTimeout));
        Assert.NotNull(failure);
        Assert.Equal("DapStartupCleanupException", failure.GetType().Name);
        Assert.Contains(FailureTree(failure), item => ReferenceEquals(item, sentinel));
    }

    private static async Task AssertStartDidNotPublishAsync(Task<CallToolResult> start)
    {
        try
        {
            var result = await start.WaitAsync(ObservationTimeout);
            Assert.True(result.IsError == true, "Shutdown must prevent a successful start result.");
            var content = Content(result);
            Assert.NotEqual("start_debug_success", content["kind"]?.GetValue<string>());
            Assert.False(content.ContainsKey("debugSessionId"));
        }
        catch (OperationCanceledException)
        {
            // Linked registry cancellation can abort NetCoreDbgSession.StartAsync before it returns a session.
        }
    }

    private static async Task<ShutdownObservation> ObserveShutdownAsync(Task shutdown, Process adapter)
    {
        var failure = await Record.ExceptionAsync(() => shutdown);
        adapter.Refresh();
        return new ShutdownObservation(failure, adapter.HasExited);
    }

    private static JsonObject SessionArguments(string token) => new() { ["debugSessionId"] = token };

    private static JsonObject Content(CallToolResult result) =>
        Assert.IsType<JsonObject>(JsonSerializer.SerializeToNode(result.StructuredContent));

    private sealed record ShutdownObservation(Exception? Failure, bool AdapterExited);

    private sealed class RegistryHostHarness(
        FixtureProcess fixture,
        IHost host,
        object registry,
        MethodInfo call,
        McpServer server,
        IHostedService disposer,
        string scratchDirectory,
        string programPath,
        string? previousLaunchGate,
        string? previousOutputScript) : IAsyncDisposable
    {
        private const string LaunchGateVariable = "CONTROLLED_DAP_HOLD_LAUNCH_RESPONSE";
        private const string OutputScriptVariable = "CONTROLLED_DAP_OUTPUT_SCRIPT";
        private Exception? _acceptedShutdownFailure;

        public void AcceptObservedShutdownFailure(Exception failure) => _acceptedShutdownFailure = failure;

        public FixtureProcess Fixture { get; } = fixture;
        public string ProgramPath { get; } = programPath;
        public void HoldLaterLaunch() => Environment.SetEnvironmentVariable(LaunchGateVariable, "1");
        public void InjectRecordedCleanupFailure(Exception failure)
        {
            var type = registry.GetType();
            var gate = type.GetField("_lifetimeGate", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(registry)!;
            lock (gate)
            {
                var field = type.GetField("_startCleanupFailure", BindingFlags.Instance | BindingFlags.NonPublic)!;
                Assert.Null(field.GetValue(registry));
                field.SetValue(registry, failure);
            }
        }
        public object? RecordedCleanupFailure() => registry.GetType()
            .GetField("_startCleanupFailure", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(registry);
        public void AssertNoPublishedSessions()
        {
            var type = registry.GetType();
            var lifetimeGate = type.GetField("_lifetimeGate", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(registry)!;
            lock (lifetimeGate)
            {
                foreach (var name in new[] { "_sessions", "_slots", "_ownedSlots", "_outputs" })
                {
                    var entries = Assert.IsAssignableFrom<System.Collections.IDictionary>(type.GetField(name, BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(registry));
                    Assert.Empty(entries);
                }
            }
        }
        public object? OwnedSlot(string token)
        {
            var type = registry.GetType();
            var gate = type.GetField("_lifetimeGate", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(registry)!;
            lock (gate)
            {
                var owners = Assert.IsAssignableFrom<System.Collections.IDictionary>(type.GetField("_ownedSlots", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(registry));
                var ownership = owners[token];
                return ownership?.GetType().GetField("Item1")!.GetValue(ownership);
            }
        }

        public object SceneBinding(string token)
        {
            var bindings = registry.GetType().GetField("_nativeSceneBindings", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(registry)!;
            return bindings.GetType().GetProperty("Item")!.GetValue(bindings, [token])!;
        }

        public object UiOwner(string token)
        {
            var binding = SceneBinding(token);
            return binding.GetType().GetField("_uiInvoke", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(binding)!;
        }

        public static ValueTask DisposeSessionAsync(object session) =>
            (ValueTask)session.GetType().GetMethod("DisposeAsync", BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic)!.Invoke(session, [])!;

        public string? LegacyOwnerForTest() => (string?)registry.GetType()
            .GetField("_legacyOwner", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(registry);
        public async Task ExpireLegacyOwnerForTestAsync()
        {
            await LegacyGate.WaitAsync();
            try
            {
                registry.GetType().GetField("_legacyOwnerActivity", BindingFlags.Instance | BindingFlags.NonPublic)!
                    .SetValue(registry, Stopwatch.GetTimestamp() - 10 * Stopwatch.Frequency);
            }
            finally { LegacyGate.Release(); }
        }

        public SemaphoreSlim LegacyGate => Assert.IsType<SemaphoreSlim>(registry.GetType()
            .GetField("_legacyGate", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(registry));
        public SemaphoreSlim LegacyTracepointMutationGate => Assert.IsType<SemaphoreSlim>(registry.GetType()
            .GetField("_legacyBreakpointGate", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(registry));
        public object CaptureTracepointScope(string owner)
        {
            const BindingFlags members = BindingFlags.Instance | BindingFlags.NonPublic;
            var type = registry.GetType();
            var generation = Assert.IsType<long>(type.GetField("_legacySessionGeneration", members)!.GetValue(registry));
            var scope = Assert.IsAssignableFrom<System.Runtime.CompilerServices.ITuple>(type.GetMethod("CreateLegacySmokeTracepointScope", members)!
                .Invoke(registry, [generation, LegacySessionId, owner, null]));
            return scope[0]!;
        }
        public SemaphoreSlim InstallLegacyWindowSample(string owner)
        {
            const BindingFlags instance = BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic;
            var field = registry.GetType().GetField("_legacyWpfScope", instance)!;
            Assert.Null(field.GetValue(registry));
            var scope = Activator.CreateInstance(field.FieldType, instance, null, [LegacySessionId, owner], null)!;
            field.SetValue(registry, scope);
            return Assert.IsType<SemaphoreSlim>(field.FieldType.GetProperty("WindowSample", instance)!.GetValue(scope));
        }

        public bool HasLegacyUiRequest(string id)
        {
            var requests = registry.GetType().GetField("_uiInvokeRequests", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(registry);
            return Assert.IsAssignableFrom<IReadOnlyDictionary<RequestId, CancellationTokenSource>>(requests).ContainsKey(new RequestId(id));
        }

        public SemaphoreSlim ResourceSendGate
        {
            get
            {
                var owner = registry.GetType().GetField("_legacyResources", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(registry)!;
                return Assert.IsType<SemaphoreSlim>(owner.GetType().GetField("_sendGate", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(owner));
            }
        }
        public Action<string> CaptureResourceObserver()
        {
            var owner = registry.GetType().GetField("_legacyResources", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(registry)!;
            var generation = owner.GetType().GetField("_current", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(owner)!;
            var observe = generation.GetType().GetMethod("Observe", BindingFlags.Instance | BindingFlags.NonPublic)!;
            return name => observe.Invoke(generation, [name]);
        }
        public void EnableLegacyCompat() => registry.GetType().GetProperty("LegacyCompat", BindingFlags.Instance | BindingFlags.NonPublic)!.SetValue(registry, true);
        public void ExpireLegacyDebuggerLease() => registry.GetType().GetField("_legacyOwnerActivity", BindingFlags.Instance | BindingFlags.NonPublic)!
            .SetValue(registry, Stopwatch.GetTimestamp() - 120 * Stopwatch.Frequency);
        public void SetLegacySmokeTestSynchronization(Func<Task> beforeV1Cleanup, Action drainPending) => registry.GetType()
            .GetField("_legacySmokeTestSynchronization", BindingFlags.Instance | BindingFlags.NonPublic)!
            .SetValue(registry, (beforeV1Cleanup, drainPending));
        public void SetProjectRoot(string root)
        {
            var field = registry.GetType().GetField("_projectRootResolver", BindingFlags.Instance | BindingFlags.NonPublic)!;
            var constructor = field.FieldType.GetConstructor(BindingFlags.Instance | BindingFlags.NonPublic, null,
                [typeof(string), typeof(string), typeof(string), typeof(bool), typeof(string)], null)!;
            field.SetValue(registry, constructor.Invoke([root, null, null, false, root]));
        }
        public void ReplaceSmokeRuns(object runs)
        {
            var field = registry.GetType().GetField("_legacySmoke", BindingFlags.Instance | BindingFlags.NonPublic)!;
            var constructor = field.FieldType.GetConstructor(BindingFlags.Instance | BindingFlags.NonPublic, null, [runs.GetType()], null)!;
            field.SetValue(registry, constructor.Invoke([runs]));
        }
        public ValueTask<ReadResourceResult> ReadResourceAsync(string uri, CancellationToken cancellationToken) =>
            (ValueTask<ReadResourceResult>)registry.GetType().GetMethod("ReadLegacyResourceAsync", BindingFlags.Instance | BindingFlags.NonPublic)!
                .Invoke(registry, [uri, cancellationToken])!;
        public ValueTask<EmptyResult> SubscribeResourceAsync(McpServer resourceServer, string uri, CancellationToken cancellationToken) =>
            (ValueTask<EmptyResult>)registry.GetType().GetMethod("SubscribeLegacyResourceAsync", BindingFlags.Instance | BindingFlags.NonPublic)!
                .Invoke(registry, [resourceServer, uri, true, cancellationToken])!;
        public string LegacySessionId => Assert.IsType<string>(registry.GetType()
            .GetField("_legacySessionId", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(registry));
        public object CaptureSmokeEffect(JsonObject plan, string owner, string requestId, string? projectRoot = null)
        {
            var type = registry.GetType();
            var generation = Assert.IsType<long>(type.GetField("_legacySessionGeneration", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(registry));
            var sessionId = (string?)type.GetField("_legacySessionId", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(registry);
            var bindings = Assert.IsAssignableFrom<System.Runtime.CompilerServices.ITuple>(type.GetMethod("CreateLegacySmokeBindings", BindingFlags.Instance | BindingFlags.NonPublic)!
                .Invoke(registry, [plan, generation, sessionId, owner, projectRoot, new RequestId(requestId)]));
            var effect = bindings[0];
            Assert.NotNull(effect);
            return effect;
        }
        public Func<JsonObject, CancellationToken, Task<JsonObject>> CaptureSmokeOutputObserver(JsonObject plan, string owner)
        {
            var type = registry.GetType();
            var generation = Assert.IsType<long>(type.GetField("_legacySessionGeneration", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(registry));
            var method = type.GetMethod("CreateLegacySmokeObserver", BindingFlags.Instance | BindingFlags.NonPublic);
            Assert.NotNull(method);
            return Assert.IsAssignableFrom<Func<JsonObject, CancellationToken, Task<JsonObject>>>(method.Invoke(registry, [plan, generation, LegacySessionId, owner, null, null]));
        }
        public SemaphoreSlim LegacySessionAdmissionGate => LegacySessionGate("_callStackAdmissionGate");
        public SemaphoreSlim LegacyBreakpointUpdateGate => LegacySessionGate("_breakpointUpdateGate");

        private SemaphoreSlim LegacySessionGate(string field)
        {
            var sessions = registry.GetType().GetField("_sessions", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(registry)!;
            var session = sessions.GetType().GetProperty("Item")!.GetValue(sessions, [LegacySessionId])!;
            return Assert.IsType<SemaphoreSlim>(session.GetType().GetField(field, BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(session));
        }

        public async Task WaitForLegacyCompositeEvaluationAsync(CancellationToken cancellationToken)
        {
            var field = registry.GetType().GetField("_legacyCompositeEvaluations", BindingFlags.Instance | BindingFlags.NonPublic)!;
            while (true)
            {
                await LegacyGate.WaitAsync(cancellationToken);
                try
                {
                    if ((int)field.GetValue(registry)! > 0) return;
                }
                finally { LegacyGate.Release(); }
                await Task.Delay(10, cancellationToken);
            }
        }

        public static async Task<RegistryHostHarness> CreateAsync(
            FixtureConfiguration configuration, bool holdLaunchResponse = false, JsonObject? outputScript = null,
            Action? failedStartCleanupCompleted = null, Func<object, ValueTask>? disposeSession = null, Func<string, string>? debuggerPathFactory = null,
            bool noDebugger = false, Func<CancellationToken, Task<string?>>? provisioner = null, Action<string>? diagnostic = null,
            Action<object>? jobObservationForTest = null, Action<object>? beforeAttachInitializeForTest = null,
            Action<object>? beforePublishForTest = null, Action<string, IntPtr, IntPtr>? launchPhaseForTest = null,
            Func<IntPtr, IntPtr, bool>? launchTerminateForTest = null, Func<IntPtr, uint, uint>? launchWaitForTest = null,
            Action? beforeLaunchMetadata = null, TimeProvider? launchMetadataClock = null)
        {
            var previousLaunchGate = Environment.GetEnvironmentVariable(LaunchGateVariable);
            var previousOutputScript = Environment.GetEnvironmentVariable(OutputScriptVariable);
            var scratch = ModernMcpScratchDirectory.Create();
            FixtureProcess? fixture = null;
            IHost? host = null;
            try
            {
                Environment.SetEnvironmentVariable(LaunchGateVariable, holdLaunchResponse ? "1" : null);
                Environment.SetEnvironmentVariable(OutputScriptVariable, outputScript?.ToJsonString());
                fixture = FixtureProcess.Create(configuration);
                var program = Path.Combine(scratch, "controlled-program.dll");
                await File.WriteAllBytesAsync(program, []);
                var debuggerPath = noDebugger ? null : debuggerPathFactory?.Invoke(scratch) ?? fixture.ExecutablePath;
                var assemblyPath = TestOutputPathResolver.ResolveManagedAssembly(
                    RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless");
                var assembly = Assembly.LoadFrom(assemblyPath);
                var programType = assembly.GetType("NetCoreDbg.Mcp.Stateless.Program", throwOnError: true)!;
                var registryType = assembly.GetType("NetCoreDbg.Mcp.Stateless.Program+DebugSessionRegistry", throwOnError: true)!;
                object registry;
                if (beforeLaunchMetadata is not null)
                {
                    registry = registryType.GetConstructor(BindingFlags.Instance | BindingFlags.NonPublic,
                        binder: null, types: [typeof(string), typeof(Action), typeof(TimeProvider)], modifiers: null)!
                        .Invoke([debuggerPath, beforeLaunchMetadata, launchMetadataClock]);
                }
                else if (launchPhaseForTest is not null || launchTerminateForTest is not null || launchWaitForTest is not null)
                {
                    Assert.NotNull(launchPhaseForTest);
                    Assert.NotNull(launchTerminateForTest);
                    Assert.Null(jobObservationForTest);
                    Assert.Null(beforeAttachInitializeForTest);
                    Assert.Null(beforePublishForTest);
                    Assert.Null(failedStartCleanupCompleted);
                    Assert.Null(disposeSession);
                    Assert.Null(provisioner);
                    registry = registryType.GetConstructor(BindingFlags.Instance | BindingFlags.NonPublic,
                        binder: null, types: [typeof(string), typeof(Action<string, IntPtr, IntPtr>), typeof(Func<IntPtr, IntPtr, bool>), typeof(Func<IntPtr, uint, uint>)], modifiers: null)!
                        .Invoke([debuggerPath, launchPhaseForTest, launchTerminateForTest, launchWaitForTest]);
                }
                else if (jobObservationForTest is not null || beforeAttachInitializeForTest is not null || beforePublishForTest is not null)
                {
                    Assert.Null(disposeSession);
                    Assert.Null(provisioner);
                    registry = registryType.GetConstructor(BindingFlags.Instance | BindingFlags.NonPublic,
                        binder: null, types: [typeof(string), typeof(Action), typeof(Action<object>), typeof(Action<object>), typeof(Action<object>)], modifiers: null)!
                        .Invoke([debuggerPath, failedStartCleanupCompleted, jobObservationForTest, beforeAttachInitializeForTest, beforePublishForTest]);
                }
                else if (disposeSession is not null)
                {
                    Assert.Null(failedStartCleanupCompleted);
                    var sessionType = assembly.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.NetCoreDbgSession", throwOnError: true)!;
                    var bridge = typeof(ModernMcpRegistryContractDriver);
                    Func<object, bool> isUsable = session => (bool)sessionType.GetProperty("IsUsable", BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic)!.GetValue(session)!;
                    var usableDelegate = bridge.GetMethod("CreateIsUsableDelegate", BindingFlags.Static | BindingFlags.NonPublic)!.Invoke(null, [sessionType, isUsable]);
                    var disposerDelegate = bridge.GetMethod("CreateDisposerDelegate", BindingFlags.Static | BindingFlags.NonPublic)!.Invoke(null, [sessionType, disposeSession]);
                    registry = registryType.GetConstructor(BindingFlags.Instance | BindingFlags.NonPublic, binder: null,
                        types: [typeof(string), typeof(Func<,>).MakeGenericType(sessionType, typeof(bool)), typeof(Func<,>).MakeGenericType(sessionType, typeof(ValueTask))], modifiers: null)!
                        .Invoke([debuggerPath, usableDelegate, disposerDelegate]);
                }
                else if (provisioner is not null && failedStartCleanupCompleted is null)
                {
                    var diagnosticConstructor = diagnostic is null ? null : registryType.GetConstructor(BindingFlags.Instance | BindingFlags.NonPublic,
                        binder: null, types: [typeof(string), typeof(Func<CancellationToken, Task<string>>), typeof(Action<string>)], modifiers: null);
                    var constructor = registryType.GetConstructor(BindingFlags.Instance | BindingFlags.NonPublic, binder: null,
                        types: [typeof(string), typeof(Func<CancellationToken, Task<string>>)], modifiers: null);
                    registry = diagnosticConstructor is not null ? diagnosticConstructor.Invoke([debuggerPath, provisioner, diagnostic])
                        : constructor is not null ? constructor.Invoke([debuggerPath, provisioner])
                        : Activator.CreateInstance(registryType, BindingFlags.Instance | BindingFlags.NonPublic,
                            binder: null, args: [debuggerPath], culture: null)!;
                }
                else
                {
                    registry = failedStartCleanupCompleted is null
                    ? Activator.CreateInstance(registryType, BindingFlags.Instance | BindingFlags.NonPublic,
                        binder: null, args: [debuggerPath], culture: null)!
                    : registryType.GetConstructor(BindingFlags.Instance | BindingFlags.NonPublic,
                        binder: null, types: [typeof(string), typeof(Action)], modifiers: null)!
                        .Invoke([debuggerPath, failedStartCleanupCompleted]);
                }
                var buildHost = programType.GetMethod("BuildHost", BindingFlags.Static | BindingFlags.NonPublic,
                    binder: null, types: [registryType, typeof(Microsoft.Extensions.Logging.ILoggerProvider)], modifiers: null)!;
                host = (IHost)buildHost.Invoke(null, [registry, null])!;
                // Resolve the real SDK server without starting the stdio transport or consuming test-runner stdin.
                var server = host.Services.GetRequiredService<McpServer>();
                var call = registryType.GetMethod("CallAsync", BindingFlags.Instance | BindingFlags.NonPublic,
                    binder: null, types: [typeof(RequestContext<CallToolRequestParams>), typeof(CancellationToken)], modifiers: null)!;
                var disposerType = assembly.GetType("NetCoreDbg.Mcp.Stateless.Program+SessionDisposer", throwOnError: true)!;
                var disposer = (IHostedService)Activator.CreateInstance(disposerType, BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic,
                    binder: null, args: [registry], culture: null)!;
                return new RegistryHostHarness(fixture, host, registry, call, server, disposer, scratch, program,
                    previousLaunchGate, previousOutputScript);
            }
            catch
            {
                try
                {
                    try
                    {
                        host?.Dispose();
                    }
                    finally
                    {
                        try
                        {
                            if (fixture is not null)
                            {
                                await fixture.DisposeAsync();
                            }
                        }
                        finally
                        {
                            await ModernMcpScratchDirectory.DeleteAsync(scratch);
                        }
                    }
                }
                finally
                {
                    Environment.SetEnvironmentVariable(LaunchGateVariable, previousLaunchGate);
                    Environment.SetEnvironmentVariable(OutputScriptVariable, previousOutputScript);
                }
                throw;
            }
        }

        public Task<CallToolResult> CallAsync(string tool, JsonObject arguments, string id, CancellationToken callerCancellation = default) =>
            CallCoreAsync(call, tool, arguments, id, callerCancellation);

        public Task<CallToolResult> CallLegacyAsync(string tool, JsonObject arguments, string id, CancellationToken callerCancellation = default) =>
            CallCoreAsync(registry.GetType().GetMethod("CallLegacyAsync", BindingFlags.Instance | BindingFlags.NonPublic)!,
                tool, arguments, id, callerCancellation);

        public Task<CallToolResult> CallLegacyWithMetaAsync(string tool, JsonObject arguments, string id, string muxId,
            CancellationToken callerCancellation = default, (McpServer Server, string Token)? progress = null) =>
            CallCoreAsync(registry.GetType().GetMethod("CallLegacyAsync", BindingFlags.Instance | BindingFlags.NonPublic)!,
                tool, arguments, id, callerCancellation, muxId, progress);

        private Task<CallToolResult> CallCoreAsync(MethodInfo method, string tool, JsonObject arguments, string id,
            CancellationToken callerCancellation, string? muxId = null, (McpServer Server, string Token)? progress = null)
        {
            var parameters = new CallToolRequestParams
            {
                Name = tool,
                Arguments = arguments.ToDictionary(static property => property.Key,
                    static property => JsonSerializer.SerializeToElement(property.Value)),
            };
            if (muxId is not null) parameters.Meta = new JsonObject { ["muxSessionId"] = muxId };
            if (progress is { } report)
            {
                parameters.Meta ??= new JsonObject();
                parameters.Meta["progressToken"] = report.Token;
            }
            var raw = JsonSerializer.SerializeToNode(parameters)!.AsObject();
            var request = new JsonRpcRequest
            {
                Id = new RequestId(id),
                Method = "tools/call",
                Params = raw,
            };
            var context = new RequestContext<CallToolRequestParams>(progress?.Server ?? server, request, parameters);
            if (tool is "start_debug" or "attach_debug")
            {
                Fixture.MarkAdapterStartAttempted();
            }
            return ((ValueTask<CallToolResult>)method.Invoke(registry, [context, callerCancellation])!).AsTask();
        }

        public async Task StopAsync(CancellationToken cancellationToken)
        {
            var shutdown = disposer.StopAsync(cancellationToken);
            try
            {
                await shutdown;
            }
            catch (OperationCanceledException) when (shutdown.IsCanceled)
            {
                Fixture.MarkCleanupConfirmed();
                throw;
            }
            Fixture.MarkCleanupConfirmed();
        }

        public async ValueTask DisposeAsync()
        {
            var fixtureCleaned = false;
            Exception? shutdownFailure = null;
            try
            {
                Fixture.ReleaseThreadsResponse();
                Fixture.ReleaseStackTraceResponse();
                var failure = await Record.ExceptionAsync(() => StopAsync(CancellationToken.None));
                if (failure is not null and not OperationCanceledException && !ReferenceEquals(failure, _acceptedShutdownFailure))
                {
                    shutdownFailure = failure;
                }
            }
            finally
            {
                try
                {
                    try
                    {
                        host.Dispose();
                    }
                    finally
                    {
                        await Fixture.DisposeAsync();
                        fixtureCleaned = true;
                    }
                }
                catch (Exception exception)
                {
                    if (shutdownFailure is not null) exception.Data["ShutdownFailure"] = shutdownFailure;
                    throw;
                }
                finally
                {
                    try
                    {
                        if (fixtureCleaned) await ModernMcpScratchDirectory.DeleteAsync(scratchDirectory);
                    }
                    finally
                    {
                        Environment.SetEnvironmentVariable(LaunchGateVariable, previousLaunchGate);
                        Environment.SetEnvironmentVariable(OutputScriptVariable, previousOutputScript);
                    }
                }
            }
            if (shutdownFailure is not null) throw shutdownFailure;
        }
    }
}
