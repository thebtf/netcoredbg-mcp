using System.Diagnostics;
using System.Globalization;
using System.Runtime.CompilerServices;
using System.Text.Json;
using Microsoft.EntityFrameworkCore;

namespace NativePromptQueryApp;

internal static class Program
{
    private static void Main()
    {
        string directory = Environment.GetEnvironmentVariable("NCD043_QUERY_DIR")
            ?? throw new InvalidOperationException("Missing query witness directory.");
        string nonce = Environment.GetEnvironmentVariable("NCD043_QUERY_NONCE")
            ?? throw new InvalidOperationException("Missing query witness nonce.");
        int minimumId = int.Parse(nonce.AsSpan(0, 7), NumberStyles.HexNumber, CultureInfo.InvariantCulture);
        var options = new DbContextOptionsBuilder<QueryContext>().UseSqlite("Data Source=:memory:").Options;
        using var context = new QueryContext(options);
        InspectQuery(context, minimumId, directory, nonce);
    }

    [MethodImpl(MethodImplOptions.NoInlining)]
    private static void InspectQuery(QueryContext context, int minimumId, string directory, string nonce)
    {
        var query = context.QueryRows.Where(row => row.Id > minimumId).Select(row => row.Id);
        string sql = query.ToQueryString();
        using var process = Process.GetCurrentProcess();
        File.WriteAllText(Path.Combine(directory, $"{nonce}.jsonl"), JsonSerializer.Serialize(new
        {
            nonce,
            pid = process.Id,
            birthUnixTicks = process.StartTime.ToUniversalTime().Ticks - DateTime.UnixEpoch.Ticks,
            provider = context.Database.ProviderName,
            queryType = query.GetType().GetGenericTypeDefinition().FullName,
            sql,
        }) + "\n");
        GC.KeepAlive(query); // QUERY_STOP
    }
}

internal sealed class QueryContext(DbContextOptions<QueryContext> options) : DbContext(options)
{
    public DbSet<QueryRow> QueryRows => Set<QueryRow>();
}

internal sealed class QueryRow
{
    public int Id { get; set; }
}
