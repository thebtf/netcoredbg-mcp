using System.Globalization;
using System.Text.Json;

internal sealed class SyntheticValueBuffer
{
    private const int ReferenceIndex = 2;
    private const int WriteStart = 2;
    private const int WriteEnd = 6;
    private readonly byte[] _values = [0x10, 0x20, 0x30, 0x40, 0x50, 0x60, 0x70, 0x80];
    private int _epoch;

    public string WritableReference => $"fixture-data-{_epoch}";
    public string ReadOnlyReference => $"fixture-readonly-{_epoch}";
    public string InstructionsReference => $"fixture-code-{_epoch}";
    public string Bytes => Convert.ToBase64String(_values);

    public void Advance() => _epoch++;

    public Reply Run(string command, JsonElement arguments)
    {
        var reference = arguments.GetProperty("memoryReference").GetString();
        var rawOffset = Int(arguments, "offset");
        var position = ReferenceIndex + (long)rawOffset;
        if (command == "disassemble")
        {
            if (reference != InstructionsReference) return Refused();
            // Fixed invented decoder rows, completely independent of any process address.
            string[] operations = ["fixture first", "fixture second", "fixture third", "fixture fourth"];
            var instructionStart = (long)rawOffset + Int(arguments, "instructionOffset");
            var count = Int(arguments, "instructionCount");
            if (instructionStart < 0 || count < 0 || instructionStart + count > 64) return Refused();
            var resolve = arguments.TryGetProperty("resolveSymbols", out var symbols) && symbols.GetBoolean();
            return new(true, new
            {
                instructions = Enumerable.Range((int)instructionStart, count).Select(i =>
                {
                    var address = Address(i);
                    var instruction = i < operations.Length ? operations[i] : "fixture remainder";
                    return resolve ? (object)new { address, instruction, symbol = $"label-{i}" } : new { address, instruction };
                }).ToArray(),
            });
        }
        if (reference != WritableReference && reference != ReadOnlyReference) return Refused();
        if (command == "readMemory")
        {
            var requested = Int(arguments, "count");
            if (position < 0 || position >= _values.Length || requested < 0) return Refused();
            var count = Math.Min(requested, _values.Length - (int)position);
            return new(true, new
            {
                address = Address((int)position),
                unreadableBytes = requested - count,
                data = Convert.ToBase64String(_values.AsSpan((int)position, count))
            });
        }
        if (command != "writeMemory" || reference != WritableReference || position < WriteStart || position >= WriteEnd) return Refused();
        var raw = arguments.GetProperty("data").GetString()!;
        Span<byte> data = stackalloc byte[8];
        if (!Convert.TryFromBase64String(raw, data, out var length)) return Refused();
        var countToWrite = Math.Min(length, WriteEnd - (int)position);
        var partial = arguments.TryGetProperty("allowPartial", out var allow) && allow.GetBoolean();
        if (countToWrite != length && !partial) return Refused();
        data[..countToWrite].CopyTo(_values.AsSpan((int)position));
        return new(true, new { offset = rawOffset, bytesWritten = countToWrite });
    }

    private static int Int(JsonElement arguments, string name) => arguments.TryGetProperty(name, out var value) ? value.GetInt32() : 0;

    private static string Address(int index) => "0x" + (0x1000 + index).ToString("x4", CultureInfo.InvariantCulture);

    private static Reply Refused() => new(false, new { message = "Synthetic buffer reference or range refused" });

    internal readonly record struct Reply(bool Success, object Body);
}
