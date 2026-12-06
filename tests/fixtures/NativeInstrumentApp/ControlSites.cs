using System.Runtime.CompilerServices;

namespace NativeInstrumentApp;

internal static class ControlSites
{
    [MethodImpl(MethodImplOptions.NoInlining | MethodImplOptions.NoOptimization)]
    public static int OtherFile(int value)
    {
        return value - 1; // NCD039_OTHER_FILE
    }
}
