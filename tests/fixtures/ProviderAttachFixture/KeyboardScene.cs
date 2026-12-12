using System.Diagnostics;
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
    private readonly long _packetClockStart = Stopwatch.GetTimestamp();
    private readonly List<Packet> _packets = [];
    private readonly TextBox _editor = new() { AcceptsReturn = true, Height = 45, TabIndex = 1 };
    private readonly TextBox _next = new() { Height = 24, TabIndex = 2 };
    private readonly MenuItem _parent = new() { Header = "Actions" };
    private int _submenuInvocations, _plainSave, _shiftedSave;
    private nint _main;
    private nint _sibling;
    private readonly List<Packet> _siblingPackets = [];
    private Task<JsonObject>? _siblingTopology;
    private Func<bool>? _focusSibling;
    private Action? _activateSibling;
    private JsonObject? _scopeLoss;

    private const string EditorId = "ScopedKeysEditor";
    private const string SiblingOnlyId = "ScopedKeysSiblingOnly";

    private readonly record struct Packet(string Hwnd, long Vk, long Scan, bool Extended, bool Down, long Signature,
        string Focus, long ObservedMs, string Foreground, long ReceivedTicks);

    internal void AddControls(Panel panel)
    {
        AutomationProperties.SetAutomationId(_editor, EditorId);
        if (Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_UNNAMED_EDITOR") != "1")
            AutomationProperties.SetName(_editor, "Owned keyboard editor");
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
        if (Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_SHORTCUT_COMMANDS") == "1")
        {
            BindShortcut(ModifierKeys.Control, () => _plainSave++);
            BindShortcut(ModifierKeys.Control | ModifierKeys.Shift, () => _shiftedSave++);
        }
        var disabled = new TextBox { IsEnabled = false, Height = 24 };
        AutomationProperties.SetAutomationId(disabled, "ScopedKeysDisabled");
        panel.Children.Add(disabled);
    }

    private void BindShortcut(ModifierKeys modifiers, Action run)
    {
        var command = new RoutedCommand();
        _editor.InputBindings.Add(new KeyBinding(command, Key.S, modifiers));
        _editor.CommandBindings.Add(new CommandBinding(command, (_, _) => run()));
    }

    internal void Bind(Window window)
    {
        _main = new WindowInteropHelper(window).Handle;
        ComponentDispatcher.ThreadFilterMessage += Observe;
        window.Closed += (_, _) => ComponentDispatcher.ThreadFilterMessage -= Observe;
    }

    internal void ShowOwnedSibling(Window owner, bool scopeLoss)
    {
        var duplicate = new TextBox { Text = "Owned sibling", Height = 24 };
        var siblingOnly = new TextBox { Height = 24 };
        AutomationProperties.SetAutomationId(duplicate, EditorId);
        AutomationProperties.SetAutomationId(siblingOnly, SiblingOnlyId);
        var panel = new StackPanel();
        panel.Children.Add(duplicate);
        panel.Children.Add(siblingOnly);
        var sibling = new Window
        {
            Owner = owner, Title = "Owned keyboard sibling", ShowActivated = false,
            Width = 300, Height = 150, Content = panel,
            WindowStartupLocation = WindowStartupLocation.Manual, Left = owner.Left + 40, Top = owner.Top + 40,
        };
        sibling.Show();
        _sibling = new WindowInteropHelper(sibling).Handle;
        if (scopeLoss)
        {
            _focusSibling = () =>
            {
                sibling.Activate();
                siblingOnly.Focus();
                return GetForegroundWindow() == _sibling;
            };
            _activateSibling = () =>
            {
                var packet = _packets[^1];
                var before = GetForegroundWindow();
                FocusSibling();
                var after = GetForegroundWindow();
                GetWindowThreadProcessId(_main, out var originalPid);
                GetWindowThreadProcessId(_sibling, out var siblingPid);
                _scopeLoss = new JsonObject
                {
                    ["ordinal"] = _packets.Count, ["packetTick"] = packet.ObservedMs,
                    ["transitionTick"] = Environment.TickCount64,
                    ["before"] = DiscoveryContract.HandleText(before), ["after"] = DiscoveryContract.HandleText(after),
                    ["originalRoot"] = DiscoveryContract.HandleText(GetAncestor(_main, 2)),
                    ["siblingRoot"] = DiscoveryContract.HandleText(GetAncestor(_sibling, 2)),
                    ["originalPid"] = originalPid, ["siblingPid"] = siblingPid, ["focus"] = FocusId(),
                };
            };
        }
        var main = _main;
        var other = _sibling;
        _siblingTopology = Task.Run(() => ObserveTopology(main, other));
    }

    internal bool FocusSibling() => _focusSibling?.Invoke() == true;

    private static JsonObject ObserveTopology(nint main, nint other)
    {
        try
        {
            var primary = AutomationElement.FromHandle(main);
            var sibling = AutomationElement.FromHandle(other);
            var siblingOnly = new PropertyCondition(AutomationElement.AutomationIdProperty, SiblingOnlyId);
            var duplicate = new PropertyCondition(AutomationElement.AutomationIdProperty, EditorId);
            var insideSibling = sibling.FindFirst(TreeScope.Descendants, siblingOnly);
            var insidePrimary = primary.FindFirst(TreeScope.Descendants, siblingOnly);
            return new JsonObject
            {
                ["separateNativeRoots"] = main != other && GetAncestor(main, 2) == main && GetAncestor(other, 2) == other,
                ["ownedByPrimary"] = GetAncestor(other, 3) == main,
                ["sameProcess"] = primary.Current.ProcessId == Environment.ProcessId && sibling.Current.ProcessId == Environment.ProcessId,
                ["nestedInPrimaryUia"] = insideSibling is not null && insideSibling.Equals(insidePrimary),
                ["duplicateEditors"] = primary.FindAll(TreeScope.Descendants, duplicate).Count,
                ["siblingEditors"] = sibling.FindAll(TreeScope.Descendants, duplicate).Count,
            };
        }
        catch (Exception error)
        {
            return new JsonObject { ["error"] = error.Message };
        }
    }

    private void Observe(ref MSG message, ref bool handled)
    {
        if (handled || message.message is not (0x0100 or 0x0101 or 0x0104 or 0x0105)) return;
        var recipient = _sibling != 0 && GetAncestor(message.hwnd, 2) == _sibling ? _siblingPackets : _packets;
        if (recipient == _packets && message.hwnd != _main && GetAncestor(message.hwnd, 3) != _main) return;
        var receivedTicks = Stopwatch.GetElapsedTime(_packetClockStart).Ticks;
        var bits = message.lParam.ToInt64();
        recipient.Add(new Packet(DiscoveryContract.HandleText(message.hwnd), message.wParam.ToInt64(), (bits >> 16) & 0xFF,
            (bits & (1L << 24)) != 0, message.message is 0x0100 or 0x0104, GetMessageExtraInfo().ToInt64(), FocusId(),
            Environment.TickCount64, DiscoveryContract.HandleText(GetForegroundWindow()), receivedTicks));
        var packet = recipient[^1];
        if (_activateSibling is { } activate && recipient == _packets && message.hwnd == _main &&
            packet is { Vk: 0x77, Scan: 0x42, Extended: false, Down: false, Signature: 0x4E434442, Focus: "ScopedKeysNext" })
        {
            _activateSibling = null;
            activate();
        }
        if (_focusSibling is not null && recipient == _packets && message.hwnd == _main &&
            packet is { Vk: 0x71, Scan: 0x3C, Extended: false, Down: false, Signature: 0x4E434442, Focus: EditorId })
            _next.Focus();
    }

    private static string FocusId() => Keyboard.FocusedElement is DependencyObject target ? AutomationProperties.GetAutomationId(target) : "";

    internal JsonObject Snapshot() => new()
    {
        ["hwnd"] = DiscoveryContract.HandleText(_main),
        ["foreground"] = DiscoveryContract.HandleText(GetForegroundWindow()),
        ["focus"] = FocusId(),
        ["caretIndex"] = _editor.CaretIndex,
        ["selectionStart"] = _editor.SelectionStart,
        ["selectionLength"] = _editor.SelectionLength,
        ["text"] = _editor.Text,
        ["nextText"] = _next.Text,
        ["submenuOpen"] = _parent.IsSubmenuOpen,
        ["submenuInvocations"] = _submenuInvocations,
        ["shortcutCommands"] = new JsonArray(_plainSave, _shiftedSave),
        ["packets"] = JsonSerializer.SerializeToNode(_packets, PacketJson),
        ["scopeLoss"] = _scopeLoss?.DeepClone(),
        ["sibling"] = _sibling == 0 ? null : new JsonObject
        {
            ["hwnd"] = DiscoveryContract.HandleText(_sibling),
            ["topology"] = _siblingTopology is { IsCompletedSuccessfully: true } proof ? proof.Result.DeepClone() : null,
            ["packets"] = JsonSerializer.SerializeToNode(_siblingPackets, PacketJson),
        },
    };

    [DllImport("user32.dll")] private static extern nint GetAncestor(nint hwnd, uint flags);
    [DllImport("user32.dll")] private static extern nint GetForegroundWindow();
    [DllImport("user32.dll")] private static extern uint GetWindowThreadProcessId(nint hwnd, out uint processId);
    [DllImport("user32.dll")] private static extern nint GetMessageExtraInfo();
}
