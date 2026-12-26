using FlaUIBridge.Commands;
using Xunit;
using Window = FlaUIBridge.Commands.NativeApplicationWindow.Window;

namespace NetCoreDbg.Mcp.Stateless.Tests.NativeUi;

public sealed class NativeApplicationWindowTests
{
    private const uint Pid = 41;
    private static readonly Window Application = new(Pid, 7, Visible: true, IsRoot: true, Owned: false, Titled: true);
    private static readonly Window Overlay = Application with { Titled = false };

    private static IntPtr Select(params Window[] windows) =>
        NativeApplicationWindow.Select(1, Pid, (hwnd, _) => windows[(int)hwnd - 1], (visit, parameter) =>
        {
            for (var hwnd = 1; hwnd <= windows.Length; hwnd++)
                if (!visit(hwnd, parameter)) return false;
            return true;
        });

    [Fact]
    public void UntitledOverlayYieldsToTheOnlyTitledApplicationRoot()
    {
        Assert.Equal((IntPtr)3, Select(Overlay, Application with { ProcessId = 42 }, Application,
            Application with { Visible = false }, Application with { Owned = true }, Application with { IsRoot = false }));
    }

    [Fact]
    public void TitledMainDoesNotEnumerateSiblings()
    {
        Assert.Equal((IntPtr)1, NativeApplicationWindow.Select(1, Pid, (_, _) => Application,
            (_, _) => throw new InvalidOperationException()));
    }

    [Fact]
    public void TitlelessApplicationKeepsItsOriginalHandle()
    {
        Assert.Equal((IntPtr)1, Select(Overlay, Overlay, Application with { ProcessId = 42 }));
    }

    [Fact]
    public void MultipleTitledSiblingsDoNotAuthorizeAnyRoot()
    {
        Assert.Equal(IntPtr.Zero, Select(Overlay, Application, Application));
    }

    [Fact]
    public void MissingOrForeignMainCannotAuthorizeASibling()
    {
        Assert.Equal(IntPtr.Zero, NativeApplicationWindow.Select(0, Pid, (_, _) => Application,
            (_, _) => throw new InvalidOperationException()));
        Assert.Equal(IntPtr.Zero, Select(default(Window), Application));
        Assert.Equal(IntPtr.Zero, Select(Overlay with { ProcessId = 42 }, Application));
    }

    [Fact]
    public void UnreadableTitlesAndIncompleteEnumerationCannotEstablishUniqueness()
    {
        var unreadable = Application with { Titled = null };
        Assert.Equal(IntPtr.Zero, Select(unreadable, Application));
        Assert.Equal(IntPtr.Zero, Select(Overlay, Application, unreadable));
        Assert.Equal(IntPtr.Zero, NativeApplicationWindow.Select(1, Pid, (_, _) => Overlay, (_, _) => false));
    }

    [Fact]
    public void StaleOrReassignedSiblingDoesNotFallBackToTheOverlay()
    {
        foreach (var stale in new[] { default(Window), Application with { ThreadId = 8 },
            Application with { ProcessId = 42 }, Application with { Owned = true }, Application with { Visible = false } })
        {
            var sibling = Application;
            var result = NativeApplicationWindow.Select(1, Pid, (hwnd, _) => hwnd == 1 ? Overlay : sibling,
                (visit, parameter) =>
                {
                    var complete = visit(2, parameter);
                    sibling = stale;
                    return complete;
                });
            Assert.Equal(IntPtr.Zero, result);
        }
    }

    [Fact]
    public void ATitlelessOriginalThatDisappearsDuringEnumerationIsNotRetained()
    {
        var main = Overlay;
        Assert.Equal(IntPtr.Zero, NativeApplicationWindow.Select(1, Pid, (_, _) => main, (_, _) =>
        {
            main = default;
            return true;
        }));
    }
}
