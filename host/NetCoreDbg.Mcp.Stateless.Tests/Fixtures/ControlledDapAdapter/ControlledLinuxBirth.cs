using System.Globalization;

namespace NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;

internal static class ControlledLinuxBirth
{
    internal static long Read(int pid) => Parse(File.ReadAllText($"/proc/{pid}/stat"));

    internal static long Parse(ReadOnlySpan<char> stat)
    {
        var nameEnd = stat.LastIndexOf(')');
        if (nameEnd < 0 || nameEnd + 2 >= stat.Length || stat[nameEnd + 1] != ' ')
            throw new InvalidDataException("A controlled Linux process has no stat name boundary.");

        var field = stat[(nameEnd + 2)..];
        for (var index = 3; index < 22; index++)
        {
            var next = field.IndexOf(' ');
            if (next <= 0)
                throw new InvalidDataException("A controlled Linux process has no stat start time.");
            field = field[(next + 1)..];
        }
        var end = field.IndexOf(' ');
        if (!long.TryParse(end < 0 ? field : field[..end], NumberStyles.None, CultureInfo.InvariantCulture, out var started) || started <= 0)
            throw new InvalidDataException("A controlled Linux process has an invalid stat start time.");
        return started;
    }
}
