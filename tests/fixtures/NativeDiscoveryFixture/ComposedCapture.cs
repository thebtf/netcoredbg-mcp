using System.Runtime.InteropServices;
using System.Text.Json.Nodes;

namespace NativeDiscoveryFixture;

public sealed class ComposedCapture
{
    public const string Variable = "NATIVE_DISCOVERY_COMPOSED_CAPTURE";
    public const string Protect = "composed-protect";
    public const string Editor = "ScopedKeysEditor";
    public const string EditorName = "Owned keyboard editor";
    public const byte Red = 33, Green = 173, Blue = 141;
    private readonly JsonArray _packets = [];

    public static bool Enabled => Environment.GetEnvironmentVariable(Variable) == "1";

    public static bool ProtectWindow(nint hwnd) => hwnd != 0 && SetWindowDisplayAffinity(hwnd, 0x11);

    public void ObserveKey(nint root, nint recipient, uint message, nint key, nint flags, bool editorRecipient)
    {
        if (message is not (0x100 or 0x101 or 0x104 or 0x105) || root == 0 || GetAncestor(recipient, 2) != root)
            return;
        var bits = flags.ToInt64();
        _packets.Add(new JsonObject
        {
            ["hwnd"] = DiscoveryContract.HandleText(root),
            ["recipient"] = DiscoveryContract.HandleText(recipient),
            ["editorRecipient"] = editorRecipient,
            ["vk"] = key.ToInt64(),
            ["scan"] = (bits >> 16) & 0xff,
            ["extended"] = (bits & (1L << 24)) != 0,
            ["down"] = message is 0x100 or 0x104,
            ["signature"] = GetMessageExtraInfo().ToInt64(),
        });
    }

    public JsonObject Snapshot(nint hwnd, int x, int y, bool focused, string text) => new()
    {
        ["hwnd"] = DiscoveryContract.HandleText(hwnd),
        ["marker"] = new JsonArray(x, y),
        ["focused"] = focused,
        ["text"] = text,
        ["packets"] = _packets.DeepClone(),
    };

    [DllImport("user32.dll")] private static extern bool SetWindowDisplayAffinity(nint hwnd, uint affinity);
    [DllImport("user32.dll")] private static extern nint GetAncestor(nint hwnd, uint flags);
    [DllImport("user32.dll")] private static extern nint GetMessageExtraInfo();
}
