using System.Runtime.InteropServices;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;
using System.Windows.Interop;
using System.Windows.Media;
using Microsoft.Win32;

namespace ProviderAttachFixture;

internal sealed class ThemeScene
{
    private const int SettingChange = 0x001A;
    private const string Personalize = @"SOFTWARE\Microsoft\Windows\CurrentVersion\Themes\Personalize";
    private readonly TextBlock _marker = new() { Text = "Theme not observed" };
    private int _notifications;
    private int? _appMode;
    private int? _systemMode;

    internal void Add(StackPanel owner)
    {
        AutomationProperties.SetAutomationId(_marker, "DiscoveryThemeMarker");
        owner.Children.Add(_marker);
    }

    internal void Start(Window window)
    {
        var handle = new WindowInteropHelper(window).Handle;
        HwndSource.FromHwnd(handle)?.AddHook(ObserveMessage);
        Update();
    }

    private IntPtr ObserveMessage(IntPtr hwnd, int message, IntPtr wparam, IntPtr lparam, ref bool handled)
    {
        if (message == SettingChange && lparam != IntPtr.Zero &&
            Marshal.PtrToStringUni(lparam) == "ImmersiveColorSet")
        {
            Update();
            _notifications++;
        }
        return IntPtr.Zero;
    }

    private void Update()
    {
        using var settings = Registry.CurrentUser.OpenSubKey(Personalize);
        _appMode = settings?.GetValue("AppsUseLightTheme") as int?;
        _systemMode = settings?.GetValue("SystemUsesLightTheme") as int?;
        var dark = _appMode == 0;
        _marker.Text = dark ? "Dark" : "Light";
        _marker.Foreground = dark ? Brushes.White : Brushes.Black;
        _marker.Background = dark ? Brushes.Black : Brushes.White;
    }

    internal System.Text.Json.Nodes.JsonObject Observation() => new()
    {
        ["notifications"] = _notifications,
        ["appsUseLightTheme"] = _appMode,
        ["systemUsesLightTheme"] = _systemMode,
        ["marker"] = _marker.Text,
        ["foreground"] = ((SolidColorBrush)_marker.Foreground).Color.ToString(),
        ["background"] = ((SolidColorBrush)_marker.Background).Color.ToString(),
    };
}
