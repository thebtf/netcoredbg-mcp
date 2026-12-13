using System.Text.Json;
using System.Text.Json.Nodes;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal static class JsonIntegerInput
{
    internal static bool TryReadLegacyTailCount(ReadOnlySpan<char> text, out long lines)
    {
        lines = 0;
        text = text.Trim();
        if (text.IsEmpty) return false;
        var negative = text[0] == '-';
        if (negative || text[0] == '+') text = text[1..];
        if (text.IsEmpty || !char.IsAsciiDigit(text[0])) return false;

        var point = text.IndexOf('.');
        if (point >= 0)
        {
            var fraction = text[(point + 1)..];
            if (fraction.IsEmpty || fraction.ContainsAnyExcept('0')) return false;
            text = text[..point];
        }

        // Python 0.23.17 bounds significant decimal digits, not the slice size.
        const int maxDigits = 4300;
        var digits = 0;
        long magnitude = 0;
        for (var i = 0; i < text.Length; i++)
        {
            var c = text[i];
            if (c == '_' && i + 1 < text.Length && char.IsAsciiDigit(text[i + 1])) continue;
            if (!char.IsAsciiDigit(c)) return false;
            if (c == '0' && digits == 0) continue;
            if (++digits > maxDigits) return false;
            var digit = c - '0';
            magnitude = magnitude > (long.MaxValue - digit) / 10 ? long.MaxValue : magnitude * 10 + digit;
        }
        lines = negative ? -magnitude : magnitude;
        return true;
    }

    internal static bool TryRead(JsonNode? node, out long value)
    {
        value = 0;
        if (node is not JsonValue field || field.GetValueKind() != JsonValueKind.Number) return false;
        if (field.TryGetValue<long>(out value)) return true;
        return TryRead(field.TryGetValue<JsonElement>(out var element) ? element : JsonSerializer.SerializeToElement(field), out value);
    }

    internal static bool TryRead(JsonElement element, out long lines)
    {
        lines = 0;
        if (element.ValueKind != JsonValueKind.Number)
        {
            return false;
        }

        if (element.TryGetInt64(out lines))
        {
            return true;
        }

        // JSON Schema integers include exact decimal/exponent forms; do not round through double or decimal.
        var number = element.GetRawText().AsSpan();
        var negative = number[0] == '-';
        if (negative)
        {
            number = number[1..];
        }

        var exponentOffset = number.IndexOfAny('e', 'E');
        var significand = exponentOffset < 0 ? number : number[..exponentOffset];
        var decimalOffset = significand.IndexOf('.');
        var fractionalDigits = decimalOffset < 0 ? 0 : significand.Length - decimalOffset - 1;
        var digits = 0;
        var trailingZeros = 0;
        foreach (var character in significand)
        {
            if (character != '.')
            {
                digits++;
                trailingZeros = character == '0' ? trailingZeros + 1 : 0;
            }
        }

        if (digits == trailingZeros)
        {
            lines = 0;
            return true;
        }

        long exponent = 0;
        if (exponentOffset >= 0)
        {
            var exponentText = number[(exponentOffset + 1)..];
            var negativeExponent = exponentText[0] == '-';
            if (exponentText[0] is '+' or '-')
            {
                exponentText = exponentText[1..];
            }

            // Beyond this magnitude, the exponent already determines integral overflow or a nonzero fraction.
            var exponentLimit = number.Length + 20L;
            foreach (var character in exponentText)
            {
                exponent = Math.Min(exponentLimit, exponent * 10 + character - '0');
            }

            if (negativeExponent)
            {
                exponent = -exponent;
            }
        }

        var shift = exponent - fractionalDigits;
        if (shift < -trailingZeros)
        {
            return false;
        }

        var digitsToKeep = digits + Math.Min(shift, 0);
        long magnitude = 0;
        foreach (var character in significand)
        {
            if (character == '.')
            {
                continue;
            }

            if (digitsToKeep-- == 0)
            {
                break;
            }

            var digit = character - '0';
            magnitude = magnitude > (long.MaxValue - digit) / 10 ? long.MaxValue : magnitude * 10 + digit;
        }

        while (shift-- > 0 && magnitude < long.MaxValue)
        {
            magnitude = magnitude > long.MaxValue / 10 ? long.MaxValue : magnitude * 10;
        }

        // Saturation preserves slicing against every representable retained-line count without bounding JSON integers.
        lines = negative ? -magnitude : magnitude;
        return true;
    }
}
