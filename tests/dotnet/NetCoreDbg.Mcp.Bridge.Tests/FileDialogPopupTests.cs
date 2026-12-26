using Xunit;
using static FlaUIBridge.Commands.NativeUiActionCommand;

namespace NetCoreDbg.Mcp.Bridge.Tests;

public sealed class FileDialogPopupTests
{
    private const int Popup = unchecked((int)0x80000000);
    private const int ToolWindow = 0x80;
    private const string Tooltip = "tooltips_class32";
    private static readonly (uint Thread, uint Process) Picker = (8736, 2228);

    [Fact]
    public void DirectPickerTooltipDoesNotBlockSubmission() =>
        Assert.True(IsFileDialogTooltip(0, Picker, Picker, Tooltip, Popup | 0x10000000, ToolWindow | 8));

    [Theory]
    [InlineData(1, Tooltip, Popup, ToolWindow)]
    [InlineData(0, "#32770", Popup, ToolWindow)]
    [InlineData(0, null, Popup, ToolWindow)]
    [InlineData(0, Tooltip, 0, ToolWindow)]
    [InlineData(0, Tooltip, Popup, 0)]
    [InlineData(0, Tooltip, 0x10000000, ToolWindow)]
    [InlineData(0, Tooltip, Popup, 8)]
    public void IndirectPopupConfirmationOrUnverifiedTooltipBlocksSubmission(
        int ownerDepth, string? className, int style, int extendedStyle) =>
        Assert.False(IsFileDialogTooltip(ownerDepth, Picker, Picker, className, style, extendedStyle));

    [Theory]
    [InlineData(8737, 2228)]
    [InlineData(8736, 2229)]
    [InlineData(0, 2228)]
    [InlineData(8736, 0)]
    public void ForeignOrUnreadableTooltipBlocksSubmission(uint thread, uint process) =>
        Assert.False(IsFileDialogTooltip(0, Picker, (thread, process), Tooltip, Popup, ToolWindow));

    [Fact]
    public void MatchingFailedIdentityReadsCannotEstablishOwnership()
    {
        Assert.False(IsFileDialogTooltip(0, (0, 2228), (0, 2228), Tooltip, Popup, ToolWindow));
        Assert.False(IsFileDialogTooltip(0, (8736, 0), (8736, 0), Tooltip, Popup, ToolWindow));
    }
}
