namespace FlaUIBridge.Commands;

internal static class ScopedKeyGrammar
{
    internal static readonly IReadOnlyDictionary<string, ushort> Special = new Dictionary<string, ushort>(StringComparer.OrdinalIgnoreCase)
    {
        ["ENTER"] = 0x0D, ["RETURN"] = 0x0D, ["TAB"] = 0x09,
        ["ESCAPE"] = 0x1B, ["ESC"] = 0x1B, ["BACKSPACE"] = 0x08,
        ["DELETE"] = 0x2E, ["DEL"] = 0x2E, ["UP"] = 0x26, ["DOWN"] = 0x28,
        ["LEFT"] = 0x25, ["RIGHT"] = 0x27, ["HOME"] = 0x24, ["END"] = 0x23,
        ["PGUP"] = 0x21, ["PGDN"] = 0x22, ["SPACE"] = 0x20,
        ["F1"] = 0x70, ["F2"] = 0x71, ["F3"] = 0x72, ["F4"] = 0x73, ["F5"] = 0x74, ["F6"] = 0x75,
        ["F7"] = 0x76, ["F8"] = 0x77, ["F9"] = 0x78, ["F10"] = 0x79, ["F11"] = 0x7A, ["F12"] = 0x7B,
    };

    internal static readonly IReadOnlyDictionary<string, ushort> Keypad = new Dictionary<string, ushort>(StringComparer.OrdinalIgnoreCase)
    {
        ["NUMPAD0"] = 0x60, ["NUMPAD1"] = 0x61, ["NUMPAD2"] = 0x62, ["NUMPAD3"] = 0x63, ["NUMPAD4"] = 0x64,
        ["NUMPAD5"] = 0x65, ["NUMPAD6"] = 0x66, ["NUMPAD7"] = 0x67, ["NUMPAD8"] = 0x68, ["NUMPAD9"] = 0x69,
        ["NUMPADADD"] = 0x6B, ["NUMPADSUBTRACT"] = 0x6D, ["NUMPADMULTIPLY"] = 0x6A,
        ["NUMPADDIVIDE"] = 0x6F, ["NUMPADDECIMAL"] = 0x6E, ["NUMPADENTER"] = 0x0D, ["NUMLOCK"] = 0x90,
    };

    internal static string? ModifierCode(string normalized) => normalized switch
    {
        "ctrl" => "CONTROL", "shift" => "SHIFT", "alt" => "ALT", "win" => "LWIN", _ => null,
    };

    internal static string Token(string trimmed) => trimmed.StartsWith('{') && trimmed.EndsWith('}') ? trimmed[1..^1] : trimmed;
}
