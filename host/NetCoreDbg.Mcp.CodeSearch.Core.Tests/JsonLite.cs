using System.Globalization;
using System.Text;

namespace NetCoreDbg.Mcp.CodeSearch.Core.Tests;

/// <summary>
/// Minimal JSON reader that preserves unpaired UTF-16 surrogates. <see cref="System.Text.Json" /> refuses
/// <c>"\ud800"</c> with "Cannot read incomplete UTF-16 JSON text as string with missing low surrogate",
/// and the pinned corpus deliberately contains escaped lone surrogates.
/// </summary>
internal sealed class JsonLite
{
    private readonly string _text;
    private int _index;

    private JsonLite(string text) => _text = text;

    internal static object? Parse(byte[] utf8) => Parse(Encoding.UTF8.GetString(utf8));

    internal static object? Parse(string text)
    {
        var reader = new JsonLite(text);
        reader.SkipWhitespace();
        var value = reader.ReadValue();
        reader.SkipWhitespace();
        if (reader._index != reader._text.Length)
        {
            throw new FormatException($"Trailing JSON content at offset {reader._index}.");
        }

        return value;
    }

    internal static Dictionary<string, object?> Object(object? value) =>
        value as Dictionary<string, object?> ?? throw new FormatException("Expected a JSON object.");

    internal static List<object?> Array(object? value) =>
        value as List<object?> ?? throw new FormatException("Expected a JSON array.");

    internal static string String(object? value) =>
        value as string ?? throw new FormatException("Expected a JSON string.");

    internal static int Int(object? value) => Convert.ToInt32(value, CultureInfo.InvariantCulture);

    internal static bool Bool(object? value) => value is true;

    private object? ReadValue()
    {
        if (_index >= _text.Length)
        {
            throw new FormatException("Unexpected end of JSON.");
        }

        return _text[_index] switch
        {
            '{' => ReadObject(),
            '[' => ReadArray(),
            '"' => ReadString(),
            't' => ReadLiteral("true", true),
            'f' => ReadLiteral("false", false),
            'n' => ReadLiteral("null", null),
            _ => ReadNumber(),
        };
    }

    private Dictionary<string, object?> ReadObject()
    {
        var result = new Dictionary<string, object?>(StringComparer.Ordinal);
        _index++;
        SkipWhitespace();
        if (Peek() == '}')
        {
            _index++;
            return result;
        }

        while (true)
        {
            SkipWhitespace();
            var name = ReadString();
            SkipWhitespace();
            Expect(':');
            SkipWhitespace();
            result[name] = ReadValue();
            SkipWhitespace();
            if (Peek() == ',')
            {
                _index++;
                continue;
            }

            Expect('}');
            return result;
        }
    }

    private List<object?> ReadArray()
    {
        var result = new List<object?>();
        _index++;
        SkipWhitespace();
        if (Peek() == ']')
        {
            _index++;
            return result;
        }

        while (true)
        {
            SkipWhitespace();
            result.Add(ReadValue());
            SkipWhitespace();
            if (Peek() == ',')
            {
                _index++;
                continue;
            }

            Expect(']');
            return result;
        }
    }

    private string ReadString()
    {
        Expect('"');
        var builder = new StringBuilder();
        while (true)
        {
            if (_index >= _text.Length)
            {
                throw new FormatException("Unterminated JSON string.");
            }

            var character = _text[_index++];
            if (character == '"')
            {
                return builder.ToString();
            }

            if (character != '\\')
            {
                if (character < 0x20) throw new FormatException("Unescaped control character in JSON string.");
                builder.Append(character);
                continue;
            }

            var escape = _text[_index++];
            switch (escape)
            {
                case '"': builder.Append('"'); break;
                case '\\': builder.Append('\\'); break;
                case '/': builder.Append('/'); break;
                case 'b': builder.Append('\b'); break;
                case 'f': builder.Append('\f'); break;
                case 'n': builder.Append('\n'); break;
                case 'r': builder.Append('\r'); break;
                case 't': builder.Append('\t'); break;
                case 'u':
                    // Appending the raw code unit keeps lone surrogates intact instead of rejecting them.
                    builder.Append((char)ushort.Parse(_text.AsSpan(_index, 4), NumberStyles.HexNumber,
                        CultureInfo.InvariantCulture));
                    _index += 4;
                    break;
                default:
                    throw new FormatException($"Bad JSON escape '\\{escape}'.");
            }
        }
    }

    private object? ReadLiteral(string literal, object? value)
    {
        if (string.CompareOrdinal(_text, _index, literal, 0, literal.Length) != 0)
        {
            throw new FormatException($"Bad JSON literal at offset {_index}.");
        }

        _index += literal.Length;
        return value;
    }

    private object ReadNumber()
    {
        var start = _index;
        while (_index < _text.Length && (_text[_index] is >= '0' and <= '9' or '-' or '+' or '.' or 'e' or 'E'))
        {
            _index++;
        }

        var token = _text[start.._index];
        if (long.TryParse(token, NumberStyles.Integer, CultureInfo.InvariantCulture, out var integer))
        {
            return integer;
        }

        return double.Parse(token, CultureInfo.InvariantCulture);
    }

    private char Peek() => _index < _text.Length
        ? _text[_index]
        : throw new FormatException("Unexpected end of JSON.");

    private void Expect(char expected)
    {
        if (Peek() != expected)
        {
            throw new FormatException($"Expected '{expected}' at offset {_index}.");
        }

        _index++;
    }

    private void SkipWhitespace()
    {
        while (_index < _text.Length && _text[_index] is ' ' or '\t' or '\n' or '\r')
        {
            _index++;
        }
    }
}
