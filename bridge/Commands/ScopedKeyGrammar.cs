namespace FlaUIBridge.Commands;

internal static class ScopedKeyGrammar
{
    internal static readonly IReadOnlyDictionary<string, string> Special = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase)
    {
        ["ENTER"] = "RETURN", ["RETURN"] = "RETURN", ["TAB"] = "TAB",
        ["ESCAPE"] = "ESCAPE", ["ESC"] = "ESCAPE", ["BACKSPACE"] = "BACK",
        ["DELETE"] = "DELETE", ["DEL"] = "DELETE", ["UP"] = "UP", ["DOWN"] = "DOWN",
        ["LEFT"] = "LEFT", ["RIGHT"] = "RIGHT", ["HOME"] = "HOME", ["END"] = "END",
        ["PGUP"] = "PRIOR", ["PGDN"] = "NEXT", ["SPACE"] = "SPACE",
        ["F1"] = "F1", ["F2"] = "F2", ["F3"] = "F3", ["F4"] = "F4", ["F5"] = "F5", ["F6"] = "F6",
        ["F7"] = "F7", ["F8"] = "F8", ["F9"] = "F9", ["F10"] = "F10", ["F11"] = "F11", ["F12"] = "F12",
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
