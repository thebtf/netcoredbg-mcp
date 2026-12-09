using System.ComponentModel;
using System.Runtime.CompilerServices;
using System.Runtime.InteropServices;
using System.Windows;
using NativeDiscoveryFixture;

namespace ProviderAttachFixture;

public partial class App : Application
{
    [DllImport("user32.dll", SetLastError = true, ExactSpelling = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool SetProcessDpiAwarenessContext(nint value);

    [ModuleInitializer]
    internal static void InitializeMixedDpiWitness()
    {
        // The managed app can be launched through dotnet.exe, without its apphost manifest.
        if (Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_MIXED_DPI") == "1" && !SetProcessDpiAwarenessContext(-4))
            throw new Win32Exception(Marshal.GetLastPInvokeError());
    }

    protected override void OnStartup(StartupEventArgs e)
    {
        if (e.Args is ["--provider-proof-child"])
        {
            Environment.Exit(0);
        }

        if (Environment.GetEnvironmentVariable("NATIVE_STEALTH_FIXTURE_ROLE") is not null)
        {
            ShutdownMode = ShutdownMode.OnExplicitShutdown;
            base.OnStartup(e);
            HostedStealthScene.StartIfHosted();
            return;
        }

        if (DiscoveryContract.TryGetDirectory() is { } discoveryDirectory)
        {
            ShutdownMode = ShutdownMode.OnExplicitShutdown;
            base.OnStartup(e);
            if (DiscoveryContract.IsFocusScene() && !DiscoveryContract.IsDecoy() && Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_DEFER_WINDOW") == "1")
            {
                var ready = System.IO.Path.Combine(discoveryDirectory, "no-window.ready");
                System.IO.File.WriteAllText(ready + ".tmp", Environment.ProcessId.ToString(System.Globalization.CultureInfo.InvariantCulture));
                System.IO.File.Move(ready + ".tmp", ready);
                var deadline = System.Diagnostics.Stopwatch.StartNew();
                var timer = new System.Windows.Threading.DispatcherTimer { Interval = TimeSpan.FromMilliseconds(50) };
                timer.Tick += (_, _) =>
                {
                    if (System.IO.File.Exists(System.IO.Path.Combine(discoveryDirectory, "show-window")))
                    {
                        timer.Stop();
                        DiscoveryScene.Run(discoveryDirectory, false, true);
                    }
                    else if (deadline.Elapsed >= TimeSpan.FromSeconds(35)) { timer.Stop(); Shutdown(2); }
                };
                timer.Start();
                return;
            }
            DiscoveryScene.Run(discoveryDirectory, DiscoveryContract.IsDecoy(), DiscoveryContract.IsFocusScene());
            return;
        }

        StartupUri = new Uri("MainWindow.xaml", UriKind.Relative);
        ShutdownMode = ShutdownMode.OnMainWindowClose;
        base.OnStartup(e);
    }
}
