using System.Reflection;
using System.Text.Json.Nodes;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.NativeUi;

public sealed class NativeHeldModifiersTests
{
    private const ushort LeftAlt = 0xA4, LeftCtrl = 0xA2, LeftShift = 0xA0;
    private const BindingFlags Instance = BindingFlags.Instance | BindingFlags.NonPublic;
    private static readonly Type Contract = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
        Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless")).GetType("NetCoreDbg.Mcp.Stateless.NativeUi.NativeHeldModifiers", true)!;

    [Fact]
    public void SeparateRequests_ReadOwnedSetAndOnlyReleaseItsRequestedKeys()
    {
        var packets = new List<(ushort, bool)>();
        var owner = Start(() => true, _ => false, (key, up) => packets.Add((key, up)));

        Assert.Null(Acquire(owner, [LeftCtrl, LeftShift], () => true));
        Assert.Null(Acquire(owner, [LeftCtrl, LeftAlt], () => true));
        Assert.Equal(new[] { "alt", "ctrl", "shift" }, Held(owner));
        Assert.Null(Release(owner, [LeftShift, LeftCtrl]));
        Assert.Equal(new[] { "alt" }, Held(owner));
        Assert.Null(Release(owner, null));
        Assert.Empty(Held(owner));
        Assert.Equal(new[] { (LeftCtrl, false), (LeftShift, false), (LeftAlt, false),
            (LeftCtrl, true), (LeftShift, true), (LeftAlt, true) }, packets);
    }

    [Fact]
    public void Acquire_WhenAnExternalKeyIsAlreadyDown_SendsNothingAndDoesNotAdoptIt()
    {
        var packets = new List<(ushort, bool)>();
        const ushort ctrlState = 0x11;
        var owner = Start(() => true, key => key == ctrlState, (key, up) => packets.Add((key, up)));

        Assert.NotNull(Acquire(owner, [LeftAlt, LeftCtrl], () => true));
        Assert.Null(Release(owner, null));
        Assert.Empty(packets);
    }

    [Fact]
    public void CancelAfterFirstDown_ReleasesOnlyTheNewlyInsertedPrefix()
    {
        var packets = new List<(ushort, bool)>();
        var live = true;
        var owner = Start(() => true, _ => false, (key, up) =>
        {
            packets.Add((key, up));
            if (key == LeftCtrl && !up) live = false;
        });
        Assert.Null(Acquire(owner, [LeftShift], () => live));

        Assert.NotNull(Acquire(owner, [LeftCtrl, LeftAlt], () => live));
        Assert.Equal(new[] { (LeftShift, false), (LeftCtrl, false), (LeftCtrl, true) }, packets);
        Assert.Equal(new[] { "shift" }, Held(owner));
    }

    [Fact]
    public void ReleaseWithForeignForeground_EmitsNoPacketAndCanStillReleaseOnTheOriginal()
    {
        var packets = new List<(ushort, bool)>();
        var originalForeground = true;
        var owner = Start(() => originalForeground, _ => false, (key, up) => packets.Add((key, up)));
        Assert.Null(Acquire(owner, [LeftCtrl], () => true));
        originalForeground = false;

        Assert.NotNull(Release(owner, null));
        Assert.Equal(new[] { (LeftCtrl, false) }, packets);
        Assert.Equal(new[] { "ctrl" }, Held(owner));
        originalForeground = true;
        Assert.Null(Release(owner, null));
        Assert.Equal(new[] { (LeftCtrl, false), (LeftCtrl, true) }, packets);
        Assert.Empty(Held(owner));
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void Retire_OnlyTerminalLossAllowsStoppingWithoutAnUnsafeKeyUp(bool originalGone)
    {
        var foreground = true;
        var packets = new List<(ushort, bool)>();
        var owner = Start(() => foreground, _ => false, (key, up) => packets.Add((key, up)), () => originalGone);
        Assert.Null(Acquire(owner, [LeftCtrl], () => true));
        foreground = false;

        var outcome = Contract.GetMethod("Retire", Instance)!.Invoke(owner, null)!;

        Assert.Equal(originalGone, outcome.GetType().GetProperty("Blocker")!.GetValue(outcome) is null);
        Assert.Equal(originalGone, outcome.GetType().GetProperty("Warning")!.GetValue(outcome) is string);
        Assert.Equal(new[] { (LeftCtrl, false) }, packets);
        Assert.Equal(originalGone ? Array.Empty<string>() : new[] { "ctrl" }, Held(owner));
    }

    private static object Start(Func<bool> canReceive, Func<ushort, bool> down, Action<ushort, bool> send,
        Func<bool>? recipientGone = null) =>
        Activator.CreateInstance(Contract, Instance | BindingFlags.Public, null, [canReceive, down, send, recipientGone ?? (() => false)], null)!;

    private static object? Acquire(object owner, ushort[] requested, Func<bool> current) =>
        Contract.GetMethod("Acquire", Instance)!.Invoke(owner, [requested, current]);

    private static object? Release(object owner, ushort[]? requested) =>
        Contract.GetMethod("ReleaseOwned", Instance)!.Invoke(owner, [requested, null, 0]);

    private static string[] Held(object owner) => ((JsonObject)Contract.GetMethod("Snapshot", Instance)!
        .Invoke(owner, ["ui_get_held_modifiers"])!)["modifiers"]!.AsArray().Select(item => item!.GetValue<string>()).ToArray();
}
