using System.Buffers;
using System.Diagnostics;

namespace NetCoreDbg.Mcp.CodeSearch.Core;

/// <summary>Python-style string patterns for the installed source, output and smoke tools.</summary>
public sealed class PythonRegex
{
    public static readonly TimeSpan DefaultTimeout = TimeSpan.FromSeconds(2);
    private static readonly SearchValues<char> Syntax = SearchValues.Create(@".\[]{}()*+?|^$");
    private static readonly IReadOnlyDictionary<string, int> NoNames =
        new Dictionary<string, int>(StringComparer.Ordinal).AsReadOnly();
    private readonly PythonRegexCode _code;
    private readonly TimeSpan _timeout;

    private PythonRegex(string pattern, TimeSpan timeout, PythonRegexCode code, int groups, IReadOnlyDictionary<string, int> names)
    {
        Pattern = pattern;
        _timeout = timeout;
        _code = code;
        Groups = groups;
        GroupIndex = names;
    }

    public string Pattern { get; }
    public int Groups { get; }
    public IReadOnlyDictionary<string, int> GroupIndex { get; }

    public static PythonRegex Compile(string pattern, PythonRegexOptions options = PythonRegexOptions.None, TimeSpan? timeout = null)
    {
        ArgumentNullException.ThrowIfNull(pattern);
        var limit = Validate(timeout ?? DefaultTimeout);
        var flags = options.ToFlags();
        var started = Stopwatch.GetTimestamp();
        TimeSpan Remaining()
        {
            if (limit == Timeout.InfiniteTimeSpan) return limit;
            var left = limit - Stopwatch.GetElapsedTime(started);
            return left > TimeSpan.Zero ? left : throw new PythonRegexTimeoutException();
        }
        if ((flags & PythonRegexFlags.Verbose) == 0 && !pattern.AsSpan().ContainsAny(Syntax))
        {
            var literal = new PythonRegexInstruction(PythonRegexOpcode.LiteralRun) { Text = pattern, Flags = flags, Next = 1 };
            _ = Remaining();
            return new(pattern, limit, new([literal, new(PythonRegexOpcode.Accept)], 0), 0, NoNames);
        }
        var parsed = PythonRegexParser.Parse(pattern, flags, Remaining());
        var code = PythonRegexCompiler.Compile(parsed.Root, Remaining());
        _ = Remaining();
        return new(pattern, limit, code, parsed.Groups, parsed.GroupIndex.AsReadOnly());
    }

    public static string Escape(string value)
    {
        ArgumentNullException.ThrowIfNull(value);
        var escaped = new System.Text.StringBuilder(value.Length + 8);
        foreach (var character in value)
        {
            if (character is '(' or ')' or '[' or ']' or '{' or '}' or '?' or '*' or '+' or '-' or '|' or '^'
                or '$' or '\\' or '.' or '&' or '~' or '#' or ' ' or '\t' or '\n' or '\r' or '\v' or '\f')
            {
                escaped.Append('\\');
            }

            escaped.Append(character);
        }

        return escaped.ToString();
    }

    private static TimeSpan Validate(TimeSpan timeout) => timeout == Timeout.InfiniteTimeSpan || timeout > TimeSpan.Zero
        ? timeout : throw new ArgumentOutOfRangeException(nameof(timeout));

    /// <summary>Search from a Python code-point offset; returned spans use the same units.</summary>
    public PythonRegexMatch? Search(string input, int startIndex = 0, TimeSpan? timeout = null)
    {
        ArgumentNullException.ThrowIfNull(input);
        return new PythonRegexMatcher(_code, Groups, input, Validate(timeout ?? _timeout)).Find(startIndex, GroupIndex);
    }

    public bool IsMatch(string input, int startIndex = 0, TimeSpan? timeout = null)
    {
        ArgumentNullException.ThrowIfNull(input);
        return new PythonRegexMatcher(_code, Groups, input, Validate(timeout ?? _timeout)).TryFind(startIndex, out _, out _);
    }

}

/// <summary>The subset of CPython <c>re</c> flags the shipped tools can set.</summary>
[Flags]
public enum PythonRegexOptions
{
    None = 0,

    /// <summary><c>re.IGNORECASE</c>.</summary>
    IgnoreCase = PythonRegexFlags.IgnoreCase,

    /// <summary><c>re.MULTILINE</c>.</summary>
    Multiline = PythonRegexFlags.Multiline,

    /// <summary><c>re.DOTALL</c>.</summary>
    Singleline = PythonRegexFlags.DotAll,

    /// <summary><c>re.VERBOSE</c>.</summary>
    IgnorePatternWhitespace = PythonRegexFlags.Verbose,

    /// <summary><c>re.ASCII</c>: <c>\w</c>, <c>\d</c> and <c>\s</c> become ASCII-only.</summary>
    Ascii = PythonRegexFlags.Ascii,
}

internal static class PythonRegexOptionsExtensions
{
    private const PythonRegexOptions Supported = PythonRegexOptions.IgnoreCase | PythonRegexOptions.Multiline
        | PythonRegexOptions.Singleline | PythonRegexOptions.IgnorePatternWhitespace | PythonRegexOptions.Ascii;

    internal static int ToFlags(this PythonRegexOptions options)
    {
        if ((options & ~Supported) != 0)
        {
            throw new ArgumentOutOfRangeException(nameof(options));
        }

        return (int)options;
    }
}
