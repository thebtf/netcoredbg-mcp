using System.Globalization;
using System.Text;

namespace NativeExpressionApp;

/// <summary>
/// Deterministic, non-GUI console target for expression consumers.
/// It echoes caller-supplied lines verbatim to stdout and stderr, then holds the
/// process alive so a debugger-backed output buffer can observe the real stdout.
/// </summary>
internal static class Program
{
    private static int Main(string[] args)
    {
        Console.OutputEncoding = new UTF8Encoding(false);

        var stdoutLines = ReadLines(Value(args, "--stdout-lines"));
        var stderrLines = ReadLines(Value(args, "--stderr-lines"));
        var laterLines = ReadLines(Value(args, "--later-lines"));
        var gapMilliseconds = int.Parse(
            Value(args, "--gap-milliseconds") ?? "0",
            CultureInfo.InvariantCulture);
        var holdSeconds = int.Parse(
            Value(args, "--hold-seconds") ?? "60",
            CultureInfo.InvariantCulture);

        Emit(stdoutLines);
        Write("PARITY_READY", error: false);
        Emit(stderrLines, error: true);

        if (gapMilliseconds > 0 && laterLines.Length > 0)
        {
            Thread.Sleep(gapMilliseconds);
            Emit(laterLines);
        }

        var deadline = DateTime.UtcNow.AddSeconds(Math.Max(0, holdSeconds));
        while (DateTime.UtcNow < deadline)
        {
            Thread.Sleep(50);
        }

        return 0;
    }

    private static void Emit(string[] lines, bool error = false)
    {
        foreach (var line in lines)
        {
            Write(line, error);
        }
    }

    private static void Write(string line, bool error)
    {
        if (error)
        {
            Console.Error.Write(line + "\n");
            Console.Error.Flush();
        }
        else
        {
            Console.Out.Write(line + "\n");
            Console.Out.Flush();
        }
    }

    private static string[] ReadLines(string? path)
    {
        if (string.IsNullOrEmpty(path))
        {
            return [];
        }

        return File.ReadAllLines(path, new UTF8Encoding(false, true));
    }

    private static string? Value(string[] args, string name)
    {
        for (var index = 0; index < args.Length - 1; index++)
        {
            if (string.Equals(args[index], name, StringComparison.Ordinal))
            {
                return args[index + 1];
            }
        }

        return null;
    }
}
