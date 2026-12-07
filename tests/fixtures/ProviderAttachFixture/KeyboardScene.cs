using System.Runtime.InteropServices;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Interop;
using NativeDiscoveryFixture;

namespace ProviderAttachFixture;

internal sealed class KeyboardScene
{
    private static readonly JsonSerializerOptions PacketJson = new() { PropertyNamingPolicy = JsonNamingPolicy.CamelCase };
    private readonly List<Packet> _packets = [];
    private readonly TextBox _editor = new() { AcceptsReturn = true, Height = 45, TabIndex = 1 };
    private readonly TextBox _next = new() { Height = 24, TabIndex = 2 };
    private readonly MenuItem _parent = new() { Header = "Actions" };
    private int _submenuInvocations;
    private nint _main;

    private readonly record struct Packet(string Hwnd, long Vk, long Scan, bool Extended, bool Down, long Signature, string Focus);

    internal void AddControls(Panel panel)
    {
        AutomationProperties.SetAutomationId(_editor, "ScopedKeysEditor");
        AutomationProperties.SetAutomationId(_next, "ScopedKeysNext");
        var menu = new Menu();
        var child = new MenuItem { Header = "Run submenu action" };
        AutomationProperties.SetAutomationId(_parent, "ScopedKeysMenu");
        AutomationProperties.SetAutomationId(child, "ScopedKeysMenuAction");
        child.Click += (_, _) => _submenuInvocations++;
        _parent.Items.Add(child);
        menu.Items.Add(_parent);
        panel.Children.Add(menu);
        panel.Children.Add(_editor);
        panel.Children.Add(_next);
        var disabled = new TextBox { IsEnabled = false, Height = 24 };
        AutomationProperties.SetAutomationId(disabled, "ScopedKeysDisabled");
        panel.Children.Add(disabled);
    }

    internal void Bind(Window window)
    {
        _main = new WindowInteropHelper(window).Handle;
        ComponentDispatcher.ThreadFilterMessage += Observe;
        window.Closed += (_, _) => ComponentDispatcher.ThreadFilterMessage -= Observe;
    }

    private void Observe(ref MSG message, ref bool handled)
    {
        if (handled || message.message is not (0x0100 or 0x0101 or 0x0104 or 0x0105) ||
            (message.hwnd != _main && GetAncestor(message.hwnd, 3) != _main)) return;
        var bits = message.lParam.ToInt64();
        _packets.Add(new Packet(DiscoveryContract.HandleText(message.hwnd), message.wParam.ToInt64(), (bits >> 16) & 0xFF,
            (bits & (1L << 24)) != 0, message.message is 0x0100 or 0x0104, GetMessageExtraInfo().ToInt64(), FocusId()));
    }

    private static string FocusId() => Keyboard.FocusedElement is DependencyObject target ? AutomationProperties.GetAutomationId(target) : "";

    internal JsonObject Snapshot() => new()
    {
        ["hwnd"] = DiscoveryContract.HandleText(_main),
        ["foreground"] = DiscoveryContract.HandleText(GetForegroundWindow()),
        ["focus"] = FocusId(),
        ["text"] = _editor.Text,
        ["submenuOpen"] = _parent.IsSubmenuOpen,
        ["submenuInvocations"] = _submenuInvocations,
        ["packets"] = JsonSerializer.SerializeToNode(_packets, PacketJson),
    };

    [DllImport("user32.dll")] private static extern nint GetAncestor(nint hwnd, uint flags);
    [DllImport("user32.dll")] private static extern nint GetForegroundWindow();
    [DllImport("user32.dll")] private static extern nint GetMessageExtraInfo();
}
