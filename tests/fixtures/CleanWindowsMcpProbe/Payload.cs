using System.IO.Compression;
using System.Security.Cryptography;

namespace CleanWindowsMcpProbe;

internal sealed record StagedFile(string RelativePath, string Sha256);
internal sealed record StagedPayload(string Host, string Bridge, string Stock, string Fixture, string Oracle,
    StagedFile[] StockFiles, StagedFile[] FixtureFiles)
{
    internal Dictionary<string, string> AdapterEnvironment() => new()
    {
        ["NETCOREDBG_PATH"] = Stock,
        ["FLAUI_BRIDGE_PATH"] = Bridge,
    };
}

internal static class Payload
{
    internal const string HostName = "NetCoreDbg.Mcp.Stateless.exe";
    internal const string FixtureName = "ProviderAttachFixture.exe";
    internal const string StockName = "netcoredbg.exe";

    internal static StagedPayload Stage(string media, string workspace, Evidence evidence,
        string? digestControlSidecar, bool stockFirst)
    {
        var archivePath = Path.Combine(media, "candidate.zip");
        var sidecarPath = digestControlSidecar ?? Path.Combine(media, "candidate.sha256");
        var digestFile = File.ReadAllBytes(sidecarPath);
        if (digestFile.Length != 65 || digestFile[64] != '\n' ||
            !digestFile.Take(64).All(c => c is >= (byte)'0' and <= (byte)'9' or >= (byte)'a' and <= (byte)'f'))
            throw new InvalidDataException($"{Path.GetFileName(sidecarPath)} must contain 64 lowercase hex digits and a newline.");
        var expected = System.Text.Encoding.ASCII.GetString(digestFile, 0, 64);

        using var archive = File.OpenRead(archivePath);
        var actual = Hash(archive);
        var accepted = actual == expected;
        evidence.Json("package-digest.json", new { path = archivePath, expected, actual, accepted });
        Probe.Require(accepted, "Candidate archive SHA-256 mismatch. No payload was extracted or started.");
        Probe.Require(digestControlSidecar is null, "The digest control sidecar unexpectedly matched. No payload was extracted or started.");
        archive.Position = 0;

        var installed = Path.Combine(workspace, "installed");
        using (var zip = new ZipArchive(archive, ZipArchiveMode.Read, leaveOpen: true))
        {
            foreach (var path in new[] { HostName, "coreclr.dll", "bridge/FlaUIBridge.exe" })
                Probe.Require(zip.GetEntry(path) is { Length: > 0 }, $"The authenticated package lacks {path}.");
            zip.ExtractToDirectory(installed);
        }

        var stock = CopyDirectory(media, workspace, "stock", StockName);
        var fixture = CopyDirectory(media, workspace, "fixture", FixtureName);
        var oracle = Directory.CreateDirectory(Path.Combine(workspace, "oracle")).FullName;
        var staged = new StagedPayload(Path.Combine(installed, HostName), Path.Combine(installed, "bridge", "FlaUIBridge.exe"), stock, fixture, oracle,
            DescribeTree(Path.GetDirectoryName(stock)!), DescribeTree(Path.GetDirectoryName(fixture)!));
        evidence.Json("inputs.json", new
        {
            packageSha256 = actual,
            host = Identity(staged.Host),
            bridge = Identity(staged.Bridge),
            stock = Identity(stock),
            fixture = Identity(fixture),
            staged.FixtureFiles, staged.StockFiles,
        });
        Probe.Require(stockFirst || !File.Exists(Path.ChangeExtension(fixture, ".dll")) ||
            !File.Exists(Path.ChangeExtension(fixture, ".runtimeconfig.json")),
            "Publish the fixture as a self-contained single file. The public debugger would redirect a loose apphost to its DLL.");
        return staged;
    }

    private static string CopyDirectory(string media, string workspace, string name, string executable)
    {
        var source = Path.Combine(media, name);
        var destination = Path.Combine(workspace, name);
        Probe.Require(File.Exists(Path.Combine(source, executable)), $"The payload lacks {name}/{executable}.");
        foreach (var file in Directory.EnumerateFiles(source, "*", SearchOption.AllDirectories))
        {
            var target = Path.Combine(destination, Path.GetRelativePath(source, file));
            Directory.CreateDirectory(Path.GetDirectoryName(target)!);
            File.Copy(file, target);
        }
        return Path.Combine(destination, executable);
    }

    internal static void RequireUnchanged(StagedPayload staged) => Probe.Require(
        DescribeTree(Path.GetDirectoryName(staged.Stock)!).SequenceEqual(staged.StockFiles) &&
        DescribeTree(Path.GetDirectoryName(staged.Fixture)!).SequenceEqual(staged.FixtureFiles),
        "The staged stock or fixture bytes changed. The direct launch is not comparable.");

    private static StagedFile[] DescribeTree(string root) =>
        Directory.EnumerateFiles(root, "*", SearchOption.AllDirectories).Order(StringComparer.Ordinal)
            .Select(file => new StagedFile(Path.GetRelativePath(root, file), Hash(file))).ToArray();

    private static object Identity(string path) => new { path, sha256 = Hash(path) };

    private static string Hash(string path)
    {
        using var stream = File.OpenRead(path);
        return Hash(stream);
    }

    private static string Hash(Stream stream) => Convert.ToHexString(SHA256.HashData(stream)).ToLowerInvariant();
}
