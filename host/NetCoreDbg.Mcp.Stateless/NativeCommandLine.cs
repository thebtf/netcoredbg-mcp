using System.ComponentModel;
using System.Diagnostics;
using System.Reflection;
using System.Runtime.InteropServices;
using NetCoreDbg.Mcp.Stateless.DebugAdapter;

namespace NetCoreDbg.Mcp.Stateless;

internal static class NativeCommandLine
{
    internal static async Task<bool> HandleAsync(string[] arguments)
    {
        if (arguments.FirstOrDefault() is NativeUi.NativeControlFocus.Mode or NativeUi.NativeForeground.Mode)
        {
            Environment.ExitCode = NativeUi.NativeControlFocus.Run(arguments);
            return true;
        }
        // The read-only discovery helper is a private one-shot mode, not a client
        // surface; it must be handled before any MCP serving starts.
        if (arguments.Length != 0 &&
            string.Equals(arguments[0], NativeUi.NativeUiFallbackDiscovery.PipeMode, StringComparison.Ordinal))
        {
            NativeUi.NativeUiFallbackHelper.TryHandle(arguments, out var helperExitCode);
            Environment.ExitCode = helperExitCode;
            return true;
        }

        // The bridge-less action helper is a second private one-shot mode: it performs the
        // released two-frame toggle exchange and must also be handled before MCP serving.
        if (arguments.Length != 0 &&
            string.Equals(arguments[0], NativeUi.NativeUiFallbackAction.PipeMode, StringComparison.Ordinal))
        {
            NativeUi.NativeUiFallbackAction.TryHandle(arguments, out var actionExitCode);
            Environment.ExitCode = actionExitCode;
            return true;
        }

        if (!arguments.Contains("--legacy-compat", StringComparer.Ordinal))
            return false;

        string? projectPath = null;
        var projectFromCwd = false;
        var setupRequested = false;
        var encRequested = false;
        for (var index = 0; index < arguments.Length; index++)
        {
            var argument = arguments[index];

            switch (argument)
            {
                case "--legacy-compat":
                    break;
                case "--help":
                case "-h":
                    await Console.Out.WriteLineAsync(Help).ConfigureAwait(false);
                    return true;
                case "--version":
                    var version = typeof(NativeCommandLine).Assembly
                        .GetCustomAttribute<AssemblyInformationalVersionAttribute>()?.InformationalVersion
                        ?? typeof(NativeCommandLine).Assembly.GetName().Version?.ToString()
                        ?? "unknown";
                    await Console.Out.WriteLineAsync($"netcoredbg-mcp-stateless {version}").ConfigureAwait(false);
                    return true;
                case "--project-from-cwd":
                    projectFromCwd = true;
                    break;
                case "--project":
                    if (index + 1 >= arguments.Length || arguments[index + 1].StartsWith('-'))
                        return await ErrorAsync("--project requires a path").ConfigureAwait(false);
                    projectPath = arguments[++index];
                    break;
                case "setup":
                case "--setup":
                    setupRequested = true;
                    break;
                case "--enc":
                    encRequested = true;
                    break;
                default:
                    if (argument.StartsWith("--project=", StringComparison.Ordinal))
                    {
                        projectPath = argument["--project=".Length..];
                        break;
                    }
                    return await ErrorAsync($"unrecognized argument: {argument}").ConfigureAwait(false);
            }
        }

        if (projectPath is not null && projectFromCwd)
            return await ErrorAsync("--project-from-cwd cannot be used with --project", setupRequested ? 2 : 1).ConfigureAwait(false);
        if (encRequested && !setupRequested)
            return await ErrorAsync("--enc must be used with setup or --setup").ConfigureAwait(false);
        if (setupRequested && encRequested)
            return await RunEncSetupAsync().ConfigureAwait(false);
        if (setupRequested)
            return await NativeSetup.RunAsync(projectPath).ConfigureAwait(false);
        return false;
    }

    private static async Task<bool> RunEncSetupAsync()
    {
        if (!OperatingSystem.IsWindows() || RuntimeInformation.ProcessArchitecture != Architecture.X64)
            return await ErrorAsync("The prebuilt Edit and Continue debugger requires Windows x64.", 1).ConfigureAwait(false);
        var script = Path.Combine(AppContext.BaseDirectory, "scripts", "build-netcoredbg-enc.ps1");
        if (!File.Exists(script))
            return await ErrorAsync("EnC setup script is missing from the native host", 1).ConfigureAwait(false);
        var shell = DapLaunchEnvironment.FindExecutable("pwsh") ?? DapLaunchEnvironment.FindExecutable("powershell");
        if (shell is null)
            return await ErrorAsync("PowerShell was not found on PATH; install pwsh or Windows PowerShell", 1).ConfigureAwait(false);

        try
        {
            using var process = new Process { StartInfo = new ProcessStartInfo(shell) { UseShellExecute = false } };
            foreach (var argument in new[] { "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script })
                process.StartInfo.ArgumentList.Add(argument);
            if (!process.Start())
                return await ErrorAsync("PowerShell did not start", 1).ConfigureAwait(false);
            await process.WaitForExitAsync().ConfigureAwait(false);
            Environment.ExitCode = process.ExitCode;
            return true;
        }
        catch (Exception exception) when (exception is Win32Exception or IOException or InvalidOperationException or UnauthorizedAccessException)
        {
            return await ErrorAsync($"PowerShell execution failed: {exception.Message}", 1).ConfigureAwait(false);
        }
    }

    private static async Task<bool> ErrorAsync(string message, int exitCode = 2)
    {
        await Console.Error.WriteLineAsync($"netcoredbg-mcp-stateless: error: {message}").ConfigureAwait(false);
        Environment.ExitCode = exitCode;
        return true;
    }

    private const string Help = """
        Usage: netcoredbg-mcp-stateless --legacy-compat [--project PATH | --project-from-cwd]
               netcoredbg-mcp-stateless --legacy-compat [--help | --version]

        --legacy-compat     Run the experimental legacy-client MCP route.
        --project PATH      Set the project root; setup saves its absolute path.
        --project-from-cwd  Detect the project root from the current directory.
        --help, -h          Show this help and exit.
        --version           Show the native host build version and exit.

        setup, --setup      Configure the client; download a supported debugger if needed.
        setup --enc         Install the pinned Windows x64 EnC debugger (PowerShell required).
        """;
}
