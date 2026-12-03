using System.Windows;
using NativeDiscoveryFixture;

namespace ProviderAttachFixture;

public partial class App : Application
{
    protected override void OnStartup(StartupEventArgs e)
    {
        if (e.Args is ["--provider-proof-child"])
        {
            Environment.Exit(0);
        }

        if (DiscoveryContract.TryGetDirectory() is { } discoveryDirectory)
        {
            ShutdownMode = ShutdownMode.OnExplicitShutdown;
            base.OnStartup(e);
            DiscoveryScene.Run(discoveryDirectory, DiscoveryContract.IsDecoy(), DiscoveryContract.IsFocusScene());
            return;
        }

        StartupUri = new Uri("MainWindow.xaml", UriKind.Relative);
        ShutdownMode = ShutdownMode.OnMainWindowClose;
        base.OnStartup(e);
    }
}
