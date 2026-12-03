using Avalonia;
using Avalonia.Controls.ApplicationLifetimes;
using Avalonia.Markup.Xaml;
using NativeDiscoveryFixture;

namespace AvaloniaSmokeApp;

public partial class App : Application
{
    public override void Initialize()
    {
        AvaloniaXamlLoader.Load(this);
    }

    public override void OnFrameworkInitializationCompleted()
    {
        if (ApplicationLifetime is IClassicDesktopStyleApplicationLifetime desktop)
        {
            var discoveryDirectory = DiscoveryContract.TryGetDirectory();
            if (discoveryDirectory is not null)
            {
                DiscoveryScene.Run(desktop, discoveryDirectory, DiscoveryContract.IsDecoy());
            }
            else
            {
                desktop.MainWindow = new MainWindow();
            }
        }
        base.OnFrameworkInitializationCompleted();
    }
}
