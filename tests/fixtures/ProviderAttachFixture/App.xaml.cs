using System.Windows;

namespace ProviderAttachFixture;

public partial class App : Application
{
    protected override void OnStartup(StartupEventArgs e)
    {
        if (e.Args is ["--provider-proof-child"])
        {
            Environment.Exit(0);
        }
        ShutdownMode = ShutdownMode.OnMainWindowClose;
        base.OnStartup(e);
    }
}
