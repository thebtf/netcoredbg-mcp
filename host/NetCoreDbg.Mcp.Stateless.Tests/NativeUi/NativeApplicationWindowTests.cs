using FlaUIBridge.Commands;
using Xunit;
using Window = FlaUIBridge.Commands.NativeApplicationWindow.Window;

namespace NetCoreDbg.Mcp.Stateless.Tests.NativeUi;

public sealed class NativeApplicationWindowTests
{
    private const uint Pid = 41;
    private static readonly Window Application = new(Pid, 7, Visible: true, IsRoot: true, Owned: false, ExtendedStyle: 0x00040100);
    private static readonly Window Overlay = Application with { ThreadId = 9, ExtendedStyle = 0x08200008 };
    private static readonly Window SecondOverlay = Overlay with { ExtendedStyle = 0x08080028 };

    private static IntPtr Select(params Window[] windows) =>
        NativeApplicationWindow.Select(1, Pid, (hwnd, _) => windows[(int)hwnd - 1], (visit, parameter) =>
        {
            for (var hwnd = 1; hwnd <= windows.Length; hwnd++)
                if (!visit(hwnd, parameter)) return false;
            return true;
        });

    [Fact]
    public void TwoNonActivatingOverlaysYieldToTheApplicationRoot()
    {
        Assert.Equal((IntPtr)3, Select(Overlay, SecondOverlay, Application));
        Assert.Equal((IntPtr)2, Select(SecondOverlay, Application, Overlay));
    }

    [Fact]
    public void OrdinaryMainDoesNotEnumerateSiblings()
    {
        Assert.Equal((IntPtr)1, NativeApplicationWindow.Select(1, Pid, (_, _) => Application,
            (_, _) => throw new InvalidOperationException()));
    }

    [Fact]
    public void ZeroStyleEditorKeepsItsHandleEvenWithApplicationSiblings()
    {
        var editor = Application with { ExtendedStyle = 0 };
        Assert.Equal((IntPtr)1, Select(editor, Application));
        Assert.Equal((IntPtr)1, Select(editor, Application, Application));
    }

    [Fact]
    public void NonActivatingApplicationKeepsItsHandleEvenWithAnotherApplication()
    {
        var main = Application with { ExtendedStyle = 0x08040000 };
        Assert.Equal((IntPtr)1, Select(main, Application));
    }

    [Fact]
    public void OrdinaryAndToolSiblingsCannotReplaceANonActivatingMain()
    {
        var main = Application with { ExtendedStyle = 0x08000000 };
        var ordinary = Application with { ExtendedStyle = 0 };
        var tool = Application with { ExtendedStyle = 0x00000080 };
        var appTool = Application with { ExtendedStyle = 0x00040080 };
        Assert.Equal((IntPtr)1, Select(main));
        Assert.Equal((IntPtr)1, Select(main, ordinary));
        Assert.Equal((IntPtr)1, Select(main, tool));
        Assert.Equal((IntPtr)1, Select(main, appTool));
        Assert.Equal((IntPtr)3, Select(main, ordinary, Application, tool, appTool));
    }

    [Fact]
    public void OnlyVisibleUnownedActivatableApplicationRootsOfTheProcessCanReplaceTheMain()
    {
        Assert.Equal((IntPtr)2, Select(Overlay, Application, SecondOverlay, Application with { ProcessId = 42 },
            Application with { Visible = false }, Application with { Owned = true }, Application with { IsRoot = false },
            Application with { ThreadId = 0 }, Application with { ExtendedStyle = 0x08040000 },
            Application with { ExtendedStyle = 0x00000100 }));
    }

    [Fact]
    public void MultipleApplicationCandidatesPreserveTheOriginalHandle()
    {
        Assert.Equal((IntPtr)1, Select(Overlay, Application, Application with { ExtendedStyle = 0x00040000 }));
    }

    [Fact]
    public void NonActivatingMainMustStillMatchWhenNoReplacementExists()
    {
        var main = Overlay;
        var result = NativeApplicationWindow.Select(1, Pid, (_, _) => main, (_, _) =>
        {
            main = main with { Owned = true };
            return true;
        });
        Assert.Equal(IntPtr.Zero, result);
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
    public void UnreadableStylesOfEligibleWindowsPreventSelection()
    {
        var unreadable = Application with { ExtendedStyle = null };
        Assert.Equal(IntPtr.Zero, Select(unreadable, Application));
        Assert.Equal(IntPtr.Zero, Select(Overlay, Application, unreadable));
        Assert.Equal(IntPtr.Zero, Select(Overlay, Application, Application, unreadable));
        Assert.Equal((IntPtr)2, Select(Overlay, Application, unreadable with { ProcessId = 42 }));
    }

    [Fact]
    public void IncompleteEnumerationCannotEstablishUniqueness()
    {
        Assert.Equal(IntPtr.Zero, NativeApplicationWindow.Select(1, Pid, (hwnd, _) => hwnd == 1 ? Overlay : Application,
            (visit, parameter) =>
            {
                visit(2, parameter);
                return false;
            }));
    }

    [Fact]
    public void OrdinaryMainMustStillMatchOnReinspection()
    {
        var first = true;
        Assert.Equal(IntPtr.Zero, NativeApplicationWindow.Select(1, Pid, (_, _) =>
        {
            var current = first ? Application : Application with { ExtendedStyle = 0 };
            first = false;
            return current;
        }, (_, _) => throw new InvalidOperationException()));
    }

    [Fact]
    public void StaleOrChangedSiblingDoesNotFallBackToTheOverlay()
    {
        foreach (var stale in new[] { default(Window), Application with { ThreadId = 8 },
            Application with { ProcessId = 42 }, Application with { Owned = true }, Application with { Visible = false },
            Application with { ExtendedStyle = 0 }, Application with { ExtendedStyle = 0x08000000 } })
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
    public void StaleOrChangedMainCannotAuthorizeTheSelectedSibling()
    {
        foreach (var stale in new[] { default(Window), SecondOverlay, Overlay with { Owned = true } })
        {
            var main = Overlay;
            var result = NativeApplicationWindow.Select(1, Pid, (hwnd, _) => hwnd == 1 ? main : Application,
                (visit, parameter) =>
                {
                    var complete = visit(2, parameter);
                    main = stale;
                    return complete;
                });
            Assert.Equal(IntPtr.Zero, result);
        }
    }
}
