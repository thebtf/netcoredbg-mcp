using FlaUIBridge.Commands;
using Xunit;

namespace NetCoreDbg.Mcp.Bridge.Tests;

public sealed class GridCellProjectionTests
{
    [Theory]
    [InlineData("Item: Virtual row 0, Column Display Index: 1", true, false)]
    [InlineData("Item: Virtual row 3, Column Display Index: 1", true, false)]
    [InlineData("Note 1", true, true)]
    [InlineData("System.String", false, false)]
    [InlineData("display column index", false, false)]
    [InlineData("", false, false)]
    public void CellDisplayTextDoesNotBecomeActionEvidence(string providerText, bool display, bool identity)
    {
        Assert.Equal(display, GridCommands.IsProjectedCellText(providerText, allowWpfDisplayName: true));
        Assert.Equal(identity, GridCommands.IsProjectedCellText(providerText, allowWpfDisplayName: false));
    }
}
