using System.Diagnostics;
using System.Text.Json;

namespace CleanWindowsMcpProbe;

internal static class Probe
{
    internal static async Task<int> Main(string[] args)
    {
        if (args is ["--self-test"]) return await ProbeChecks.RunAsync();
        if (args is ["--self-test-child", var role]) return await ProbeChecks.ChildAsync(role);
        if (args is not ([_, _, _] or [_, _, _, "--stock-first" or "--guest-stock-control" or "--guest-ordinary" or "--guest-product"] or
            [_, _, _, "--digest-control", _]) ||
            !Path.IsPathFullyQualified(args[0]) || !Path.IsPathFullyQualified(args[1]) || !Path.IsPathFullyQualified(args[2]) ||
            (args.Length == 5 && !Path.IsPathFullyQualified(args[4])))
        {
            Console.Error.WriteLine("Usage: CleanWindowsMcpProbe.exe <payload-root> <local-owned-workspace> <evidence-dir> [--stock-first | --guest-stock-control | --guest-ordinary | --guest-product | --digest-control <alternate-sidecar>]");
            return 2;
        }

        Evidence? evidence = null;
        try
        {
            var media = Path.TrimEndingDirectorySeparator(Path.GetFullPath(args[0]));
            var workspace = Path.TrimEndingDirectorySeparator(Path.GetFullPath(args[1]));
            var output = Path.TrimEndingDirectorySeparator(Path.GetFullPath(args[2]));
            var digestControlSidecar = args.Length == 5 ? Path.GetFullPath(args[4]) : null;
            Require(!Within(workspace, media) && !Within(media, workspace) && !Within(output, media) &&
                !Within(media, output) && !Within(output, workspace) && !Within(workspace, output),
                "Payload, workspace, and evidence must be disjoint directories.");
            Require(!File.Exists(workspace) && (!Directory.Exists(workspace) || !Directory.EnumerateFileSystemEntries(workspace).Any()),
                "The client requires a new or empty owned workspace.");
            Require(!File.Exists(output) && (!Directory.Exists(output) || !Directory.EnumerateFileSystemEntries(output).Any()),
                "The client requires a new or empty evidence directory.");
            evidence = new Evidence(Directory.CreateDirectory(output).FullName);
            Directory.CreateDirectory(workspace);
            var stockFirst = args is [_, _, _, "--stock-first" or "--guest-stock-control"];
            var guestReceiver = args is [_, _, _, "--guest-stock-control" or "--guest-ordinary" or "--guest-product"];
            var productJourney = args is [_, _, _, "--guest-product"];
            var staged = Payload.Stage(media, workspace, evidence, digestControlSidecar, stockFirst, guestReceiver);

            using var current = Process.GetCurrentProcess();
            var client = ProcessIdentity.Read(current);
            evidence.Json("client-process.json", client);
            Require(OperatingSystem.IsWindows() && Environment.UserInteractive && client.SessionId > 0,
                "The probe requires an interactive Windows session.");
            if (stockFirst)
                return await DirectStock.ObserveAsync(staged, workspace, evidence, client, requireReceiver: guestReceiver) ? 0 : 1;

            var settings = await InstalledSession.SetupAsync(staged, workspace, evidence);
            try { await new InstalledSession(settings, staged, workspace, evidence, client).RunAsync(productJourney); }
            catch (LegacyRefusal refusal) when (!guestReceiver && refusal.Tool == "start_debug")
            {
                try { await DirectStock.CompareAsync(staged, workspace, evidence, client); }
                catch (Exception error) { evidence.Json("direct-diagnostic-error.json", new { error = error.ToString() }); }
                throw;
            }
            return 0;
        }
        catch (Exception error)
        {
            Console.Error.WriteLine(error);
            evidence?.Json("failure.json", new { error = error.ToString() });
            return 1;
        }
    }

    private static bool Within(string path, string root)
    {
        var relative = Path.GetRelativePath(root, path);
        return !Path.IsPathRooted(relative) && relative != ".." &&
            !relative.StartsWith($"..{Path.DirectorySeparatorChar}", StringComparison.Ordinal);
    }

    internal static bool SamePath(string left, string right) =>
        string.Equals(left, right, OperatingSystem.IsWindows() ? StringComparison.OrdinalIgnoreCase : StringComparison.Ordinal);

    internal static void Require(bool condition, string reason)
    {
        if (!condition) throw new InvalidDataException(reason);
    }
}

internal sealed class Evidence(string directory)
{
    private static readonly JsonSerializerOptions Format = new(JsonSerializerDefaults.Web) { WriteIndented = true };

    internal string PathFor(string name) => Path.Combine(directory, name);
    internal FileStream Create(string name) => new(PathFor(name), FileMode.CreateNew, FileAccess.Write, FileShare.Read);

    internal void Json<T>(string name, T value)
    {
        using var destination = Create(name);
        JsonSerializer.Serialize(destination, value, Format);
    }

    internal void Bytes(string name, ReadOnlySpan<byte> bytes)
    {
        using var destination = Create(name);
        destination.Write(bytes);
    }
}
