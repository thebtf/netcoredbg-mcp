using FlaUI.UIA3;

namespace FlaUIBridge.Commands;

internal static class NativeProviderAutomation
{
    internal static UIA3Automation Create()
    {
        var automation = new UIA3Automation();
        try
        {
            DisableAutomaticFocus(automation);
            return automation;
        }
        catch
        {
            automation.Dispose();
            throw;
        }
    }

    internal static void DisableAutomaticFocus(UIA3Automation automation)
    {
        // UIA can focus the target before dispatch. Providers can still change focus themselves.
        var client = automation.NativeAutomation2;
        client.AutoSetFocus = 0;
        if (client.AutoSetFocus != 0)
            throw new InvalidOperationException("UI Automation could not disable automatic focus.");
    }
}
