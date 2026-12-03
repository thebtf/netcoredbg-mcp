using System.Buffers.Binary;
using System.IO.Compression;

namespace NetCoreDbg.Mcp.CodeSearch.Core;

/// <summary>
/// Pinned Unicode 15.0.0 data (CPython 3.12.12 <c>unicodedata</c>, <c>_sre</c> and <c>re._casefix</c>
/// tables plus the normative <c>NameAliases-15.0.0.txt</c> aliases) read by the Python-compatible regex.
/// </summary>
internal sealed class PythonUnicodeTables
{
    private const int FlagWord = 1;
    private const int FlagSpace = 2;
    private const int FlagDigit = 4;
    private const int FlagIdStart = 8;
    private const int FlagIdContinue = 16;

    private readonly int[] _flagEnds;
    private readonly byte[] _flagValues;
    private readonly Dictionary<int, int> _lowers;
    private readonly Dictionary<int, int[]> _fromLower;
    private readonly Dictionary<int, int[]> _caseExtras;
    private readonly byte[] _payload;
    private readonly int _entriesOffset;
    private readonly int _namesOffset;
    private readonly int _nameCount;

    private PythonUnicodeTables(int[] flagEnds, byte[] flagValues, Dictionary<int, int> lowers,
        Dictionary<int, int[]> caseExtras, byte[] payload, int entriesOffset, int nameCount)
    {
        _flagEnds = flagEnds;
        _flagValues = flagValues;
        _lowers = lowers;
        _fromLower = lowers.GroupBy(pair => pair.Value, pair => pair.Key).ToDictionary(g => g.Key, g => g.ToArray());
        _caseExtras = caseExtras;
        _payload = payload;
        _entriesOffset = entriesOffset;
        _namesOffset = checked(entriesOffset + nameCount * 8);
        _nameCount = nameCount;
    }

    internal static PythonUnicodeTables Instance { get; } = Load();

    internal bool IsWord(int codePoint) => HasFlag(codePoint, FlagWord);
    internal bool IsSpace(int codePoint) => HasFlag(codePoint, FlagSpace);
    internal bool IsDigit(int codePoint) => HasFlag(codePoint, FlagDigit);
    internal bool IsIdentifierStart(int codePoint) => HasFlag(codePoint, FlagIdStart);
    internal bool IsIdentifierContinue(int codePoint) => HasFlag(codePoint, FlagIdContinue);

    internal bool RangeContainsCase(int lo, int hi, int folded)
    {
        bool Includes(int lower)
        {
            if (lo <= lower && lower <= hi) return true;
            if (_fromLower.TryGetValue(lower, out var sources))
                foreach (var original in sources) if (lo <= original && original <= hi) return true;
            return false;
        }
        if (Includes(folded)) return true;
        foreach (var other in CaseExtras(folded)) if (Includes(other)) return true;
        return false;
    }

    internal int ToLower(int codePoint) =>
        _lowers.TryGetValue(codePoint, out var lower) ? lower : codePoint;

    /// <summary>Extra lowercased code points that share an uppercase with <paramref name="codePoint" />.</summary>
    internal int[] CaseExtras(int codePoint) =>
        _caseExtras.TryGetValue(codePoint, out var extras) ? extras : [];

    /// <summary>Resolves a Unicode character name or formal alias as <c>unicodedata.lookup</c> does.</summary>
    internal bool TryLookup(string name, out int codePoint)
    {
        codePoint = 0;
        if (name.Length is 0 or > 256) return false;
        var algorithmic = name.StartsWith("HANGUL SYLLABLE ", StringComparison.OrdinalIgnoreCase) ||
            name.StartsWith("CJK UNIFIED IDEOGRAPH-", StringComparison.OrdinalIgnoreCase);
        var padded = name.Length == 27 && name.StartsWith("CJK UNIFIED IDEOGRAPH-0", StringComparison.Ordinal);
        Span<byte> needle = stackalloc byte[name.Length];
        var length = 0;
        for (var i = 0; i < name.Length; i++)
        {
            if (padded && i == 22) continue;
            var c = name[i];
            if (c > 127) return false;
            needle[length++] = (byte)(!algorithmic && c is >= 'a' and <= 'z' ? c - 32 : c);
        }
        int low = 0, high = _nameCount - 1;
        while (low <= high)
        {
            var index = low + (high - low) / 2;
            var entry = _entriesOffset + 8 * index;
            var start = _namesOffset + BinaryPrimitives.ReadInt32LittleEndian(_payload.AsSpan(entry));
            var end = index + 1 == _nameCount ? _payload.Length :
                _namesOffset + BinaryPrimitives.ReadInt32LittleEndian(_payload.AsSpan(entry + 8));
            var order = needle[..length].SequenceCompareTo(_payload.AsSpan(start, end - start));
            if (order < 0) high = index - 1;
            else if (order > 0) low = index + 1;
            else
            {
                codePoint = BinaryPrimitives.ReadInt32LittleEndian(_payload.AsSpan(entry + 4));
                return true;
            }
        }
        return false;
    }

    private bool HasFlag(int codePoint, int flag)
    {
        if (codePoint < 0 || codePoint > 0x10FFFF)
        {
            return false;
        }

        var low = 0;
        var high = _flagEnds.Length - 1;
        while (low < high)
        {
            var middle = (low + high) >> 1;
            if (codePoint < _flagEnds[middle])
            {
                high = middle;
            }
            else
            {
                low = middle + 1;
            }
        }

        return (_flagValues[low] & flag) != 0;
    }

    private static PythonUnicodeTables Load()
    {
        var assembly = typeof(PythonUnicodeTables).Assembly;
        using var stream = assembly.GetManifestResourceStream("NetCoreDbg.Mcp.CodeSearch.Core.PythonUnicode15.bin")
            ?? throw new InvalidOperationException("Missing embedded Python Unicode 15.0.0 asset.");
        Span<byte> header = stackalloc byte[12];
        stream.ReadExactly(header);
        if (!header[..8].SequenceEqual("PYUNIZ\0\0"u8)) throw new InvalidDataException("Invalid Unicode asset header.");
        var length = BinaryPrimitives.ReadInt32LittleEndian(header[8..]);
        if (length is < 28 or > 32 * 1024 * 1024) throw new InvalidDataException("Invalid Unicode asset length.");
        var payload = GC.AllocateUninitializedArray<byte>(length);
        using var compressed = new ZLibStream(stream, CompressionMode.Decompress);
        compressed.ReadExactly(payload);
        if (compressed.ReadByte() != -1 || !payload.AsSpan(0, 8).SequenceEqual("PYUNI15\0"u8))
            throw new InvalidDataException("Invalid Unicode asset payload.");

        var flagRuns = checked((int)BinaryPrimitives.ReadUInt32LittleEndian(payload.AsSpan(8, 4)));
        var lowerRuns = checked((int)BinaryPrimitives.ReadUInt32LittleEndian(payload.AsSpan(12, 4)));
        var nameCount = checked((int)BinaryPrimitives.ReadUInt32LittleEndian(payload.AsSpan(16, 4)));
        var blobLength = checked((int)BinaryPrimitives.ReadUInt32LittleEndian(payload.AsSpan(20, 4)));
        var caseCount = checked((int)BinaryPrimitives.ReadUInt32LittleEndian(payload.AsSpan(24, 4)));

        var offset = 28;
        var flagEnds = new int[flagRuns];
        var flagValues = new byte[flagRuns];
        var position = 0;
        for (var index = 0; index < flagRuns; index++)
        {
            position += ReadVarint(payload, ref offset);
            flagEnds[index] = position;
            flagValues[index] = payload[offset++];
        }

        var lowers = new Dictionary<int, int>(lowerRuns);
        position = -1;
        for (var index = 0; index < lowerRuns; index++)
        {
            position += ReadVarint(payload, ref offset) + 1;
            lowers[position] = ReadVarint(payload, ref offset);
        }

        var caseExtras = new Dictionary<int, int[]>(caseCount);
        for (var index = 0; index < caseCount; index++)
        {
            var lower = ReadVarint(payload, ref offset);
            var count = ReadVarint(payload, ref offset);
            var extras = new int[count];
            for (var extra = 0; extra < count; extra++)
            {
                extras[extra] = ReadVarint(payload, ref offset);
            }

            caseExtras[lower] = extras;
        }

        if ((long)offset + nameCount * 8L + blobLength != payload.Length)
            throw new InvalidDataException("Invalid Unicode name index.");
        return new PythonUnicodeTables(flagEnds, flagValues, lowers, caseExtras, payload, offset, nameCount);
    }

    private static int ReadVarint(byte[] data, ref int offset)
    {
        var result = 0;
        var shift = 0;
        while (true)
        {
            var value = data[offset++];
            result |= (value & 0x7F) << shift;
            if ((value & 0x80) == 0)
            {
                return result;
            }

            shift += 7;
        }
    }
}
