using System.Text;
using System.Text.Json.Nodes;
using System.Text.RegularExpressions;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal sealed record LegacySmokeEvidencePack(string PackId, string Status)
{
    internal const string FileName = "pack-manifest.json";
    private static readonly Regex AbsolutePath = new(@"(?:^|[\s:='""(\[])[/\\]|[A-Za-z]:[/\\]", RegexOptions.CultureInvariant);

    internal static LegacySmokeEvidencePack? FromPlan(JsonObject plan) =>
        SelectPack(plan, Text(plan["name"]), requireManifest: false);

    internal static LegacySmokeEvidencePack? FromResult(JsonObject result, LegacySmokeEvidencePack? remembered)
    {
        var actual = SelectPack(result, Text(result["plan_name"]), requireManifest: true);
        if (actual is null) return remembered;
        if (remembered is null || Rank(actual.Status) > Rank(remembered.Status)) return actual;
        return remembered with { Status = actual.Status };
    }

    internal JsonObject Descriptor(bool materialized = false) => new()
    {
        ["pack_id"] = PackId,
        ["status"] = Status,
        ["manifest_ref"] = FileName,
        ["materialized"] = materialized
    };

    private static LegacySmokeEvidencePack? SelectPack(JsonObject data, string? defaultId, bool requireManifest)
    {
        LegacySmokeEvidencePack? selected = null;
        int selectedRank = -1;
        foreach (var probe in PackProbes(data))
        {
            var value = probe["value"] as JsonObject;
            if (requireManifest && value?["manifest"] is not JsonObject) continue;
            string? name = Text(probe["name"]);
            string? id = Text(probe["kind"]) == "oracle_pack"
                ? Text(value?["id"]) ?? Text(probe["id"]) ?? name ?? defaultId
                : Text(probe["id"]) ?? (name == "app_diagnostics" ? null : name) ?? defaultId ?? Text((value?["app"] as JsonObject)?["name"]);
            if (id is null || !SafeText(id)) continue;
            string status = Text(probe["status"]) ?? Text(value?["status"]) ?? (requireManifest ? Text(data["status"]) : null) ?? "PASS";
            int rank = Rank(status);
            if (rank < selectedRank || !SafeText(status)) continue;
            selected = new(id, status);
            selectedRank = rank;
        }
        return selected;
    }

    private static int Rank(string status) => status.ToUpperInvariant().Replace('-', '_') switch
    {
        "PASS" or "PASSED" or "SUCCESS" or "COMPLETED" => 0,
        "BLOCKED" => 2,
        "FAIL" or "FAILED" or "ERROR" or "INVALID_SETUP" or "TIMEOUT" or "TIMED_OUT" => 3,
        _ => 1
    };

    private static IEnumerable<JsonObject> PackProbes(JsonObject data)
    {
        foreach (var item in Objects(data["cases"]))
        foreach (var transition in Objects(item["transitions"]))
        {
            var probes = transition["probes"] is JsonObject phases
                ? Objects(phases["before"]).Concat(Objects(phases["after"]))
                : Objects(transition["probes"]);
            foreach (var probe in probes)
                if (Text(probe["kind"]) is "app_diagnostics" or "oracle_pack") yield return probe;
        }
    }

    private static IEnumerable<JsonObject> Objects(JsonNode? node) =>
        node is JsonArray array ? array.OfType<JsonObject>() : [];

    internal JsonObject? Document(JsonObject result, LegacySmokeAppDiagnostics.LaunchSource? launch, out string? directory)
    {
        directory = null;
        if ((bool?)result["final"] != true || Text(result["run_id"]) is not string runId || !SafeText(runId)) return null;

        string? evidenceDirectory = null;
        var sources = new JsonArray();
        var ids = new JsonArray();
        foreach (var probe in PackProbes(result))
        {
            if (probe["value"] is not JsonObject value) continue;
            if (evidenceDirectory is null && Text(probe["kind"]) == "app_diagnostics")
            {
                evidenceDirectory = ReportDirectory(value["wait_json"], launch, poll: false)
                    ?? ReportDirectory(value["poll"], launch, poll: true);
            }
            if (value["manifest"] is not JsonObject manifest) continue;
            foreach (var source in Objects(manifest["sources"]))
            {
                if (ProjectSource(source) is not JsonObject projected) return null;
                sources.Add(projected);
                ids.Add(Text(projected["id"]));
            }
        }
        if (evidenceDirectory is null && result["diagnostic_launch"]?["evidence"] is JsonObject evidence &&
            Text(evidence["directory"]) is { } declared)
            evidenceDirectory = Path.GetFullPath(declared, launch?.WorkingDirectory ?? Environment.CurrentDirectory);
        if (evidenceDirectory is null) return null;

        var rollups = new JsonObject();
        foreach (string field in new[] { "freshness", "redaction", "limits" })
        {
            var status = sources.Select(source => Text(source?[field]?["status"])).OfType<string>().MaxBy(Rank);
            rollups[field] = new JsonObject { ["status"] = status ?? Status, ["source_ids"] = ids.DeepClone() };
        }
        string? cleanup = Text((result["cleanup"] as JsonObject)?["status"]);
        rollups["cleanup"] = new JsonObject { ["status"] = cleanup ?? Status, ["source_ids"] = ids };
        directory = evidenceDirectory;
        return new JsonObject
        {
            ["schema"] = "netcoredbg.runtime_smoke.evidence_pack",
            ["schema_version"] = "1.0",
            ["pack_id"] = PackId,
            ["run_id"] = runId,
            ["evidence_dir"] = ".",
            ["sources"] = sources,
            ["rollups"] = rollups
        };
    }

    private static string? ReportDirectory(JsonNode? node, LegacySmokeAppDiagnostics.LaunchSource? launch, bool poll)
    {
        if (node is not JsonObject acquisition) return null;
        if (Text(acquisition["matched_path"]) is { } matched) return Path.GetDirectoryName(Path.GetFullPath(matched));
        if (Text(acquisition["path"]) is not { } raw) return null;
        var declared = launch?.Contract["evidence"];
        bool fromLaunch = raw == Text(declared?["directory"]) || raw == Text(declared?["path"]);
        var path = fromLaunch && launch?.WorkingDirectory is { } cwd ? Path.GetFullPath(raw, cwd) : Path.GetFullPath(raw);
        return poll || acquisition.ContainsKey("pattern") ? path : Path.GetDirectoryName(path);
    }

    internal static string? ExistingRunId(JsonObject manifest)
    {
        if (Text(manifest["schema"]) != "netcoredbg.runtime_smoke.evidence_pack" || Text(manifest["schema_version"]) != "1.0" ||
            Text(manifest["pack_id"]) is null || Text(manifest["evidence_dir"]) != "." || manifest["sources"] is not JsonArray sources ||
            manifest["rollups"] is not JsonObject rollups) return null;
        foreach (var source in sources)
            if (source is not JsonObject item || Text(item["id"]) is null || Text(item["status"]) is null ||
                Text(item["kind"]) is null || Text(item["classification"]) is null) return null;
        foreach (string field in new[] { "cleanup", "freshness", "redaction", "limits" })
            if (rollups[field] is not JsonObject) return null;
        return Text(manifest["run_id"]);
    }

    private static JsonObject? ProjectSource(JsonObject source)
    {
        var projected = new JsonObject();
        foreach (string field in new[] { "id", "kind", "classification", "status" })
        {
            if (Text(source[field]) is not string text || !SafeText(text)) return null;
            projected[field] = text;
        }
        foreach (string field in new[] { "reason", "evidence_ref" })
            if (Text(source[field]) is string text && SafeText(text)) projected[field] = text;
        if (Text(source["artifact_path"]) is string artifact && SafeText(artifact))
        {
            string reference = artifact.Replace('\\', '/');
            if (!reference.Contains(':') && !reference.Split('/').Any(part => part is "" or "." or ".."))
                projected["artifact_path"] = reference;
        }

        foreach (string field in new[] { "freshness", "redaction", "limits" })
        {
            if (source[field] is not JsonObject details) continue;
            var summary = new JsonObject();
            foreach (var (key, item) in details)
            {
                if (key is "status" or "reason" or "source")
                {
                    if (Text(item) is string text && SafeText(text)) summary[key] = text;
                }
                else if (key is "omitted_count" or "max_text_length" or "max_list_items" or "max_json_bytes"
                    && JsonIntegerInput.TryRead(item, out var count)) summary[key] = count;
            }
            projected[field] = summary;
        }
        return projected;
    }

    private static string? Text(JsonNode? node) =>
        node is JsonValue value && value.TryGetValue<string>(out var text) && text.Trim() is { Length: > 0 } trimmed ? trimmed : null;

    private static bool SafeText(string value) =>
        (value.Length <= 240 || value.EnumerateRunes().Count() <= 240) && !AbsolutePath.IsMatch(value);
}
