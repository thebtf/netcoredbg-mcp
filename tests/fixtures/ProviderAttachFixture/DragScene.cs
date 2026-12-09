using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;
using System.Windows.Input;
using System.Text.Json.Nodes;

namespace ProviderAttachFixture;

internal sealed class DragScene
{
    private readonly Button _source = new() { Content = "Take token", Width = 80, HorizontalAlignment = HorizontalAlignment.Left };
    private readonly Button _target = new() { Content = "Empty", Width = 80, HorizontalAlignment = HorizontalAlignment.Right };
    private readonly Queue<(long Sequence, int Key, bool Down, long Signature)> _keys = new();
    private Point? _press;
    private bool _crossedThreshold;
    private long _keyCount;
    private int _drops;
    private string? _lastDrop;

    internal void AddControls(Panel panel)
    {
        var prompt = Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_PROMPT_DRAG") == "1";
        AutomationProperties.SetAutomationId(_source, prompt ? "src" : "OwnedDragSource");
        AutomationProperties.SetAutomationId(_target, prompt ? "dst" : "OwnedDragTarget");
        var row = new Grid { Height = 48 };
        row.Children.Add(_source);
        row.Children.Add(_target);
        panel.Children.Add(row);
        _source.PreviewMouseLeftButtonDown += (_, e) =>
        {
            if (_source.CaptureMouse()) _press = e.GetPosition(_source);
            e.Handled = true;
        };
        _source.PreviewMouseMove += (_, e) =>
        {
            if (_press is not { } press || e.LeftButton != MouseButtonState.Pressed) return;
            var now = e.GetPosition(_source);
            _crossedThreshold |= Math.Abs(now.X - press.X) >= SystemParameters.MinimumHorizontalDragDistance ||
                Math.Abs(now.Y - press.Y) >= SystemParameters.MinimumVerticalDragDistance;
        };
        _source.PreviewMouseLeftButtonUp += (_, e) =>
        {
            if (_press is not null && _crossedThreshold && new Rect(_target.RenderSize).Contains(e.GetPosition(_target)))
            {
                _lastDrop = Keyboard.Modifiers.HasFlag(ModifierKeys.Control) ? "copy" : "move";
                _target.Content = $"Token {++_drops}";
            }
            _source.ReleaseMouseCapture();
            e.Handled = true;
        };
        _source.LostMouseCapture += (_, _) => { _press = null; _crossedThreshold = false; };
    }

    internal void ReceiveKey(int message, int key, long signature)
    {
        if (message is not (0x0100 or 0x0101 or 0x0104 or 0x0105)) return;
        if (_keys.Count == 64) _keys.Dequeue();
        _keys.Enqueue((++_keyCount, key, message is 0x0100 or 0x0104, signature));
    }

    internal JsonObject Snapshot() => new()
    {
        ["start"] = Center(_source), ["end"] = Center(_target), ["drops"] = _drops, ["effect"] = _lastDrop,
        ["targetContent"] = (string)_target.Content, ["captured"] = _source.IsMouseCaptured, ["threshold"] = _crossedThreshold,
        ["keyCount"] = _keyCount,
        ["keyPackets"] = new JsonArray(_keys.Select(key => (JsonNode)new JsonObject
        {
            ["seq"] = key.Sequence, ["key"] = key.Key, ["down"] = key.Down, ["signature"] = key.Signature,
        }).ToArray()),
    };

    private static JsonObject? Center(FrameworkElement control)
    {
        if (!control.IsLoaded || PresentationSource.FromVisual(control) is null) return null;
        var start = control.PointToScreen(new Point());
        var end = control.PointToScreen(new Point(control.ActualWidth, control.ActualHeight));
        return new JsonObject { ["x"] = (int)Math.Floor((start.X + end.X) / 2), ["y"] = (int)Math.Floor((start.Y + end.Y) / 2) };
    }
}
