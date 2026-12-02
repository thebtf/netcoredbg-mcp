using System.Reflection;
using System.Text.Json.Nodes;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.ModernMcp;

/// <summary>
/// Contract of the internal compositor capture opt-in. The flag is a bridge-internal
/// parameter: omitting it must leave every existing route untouched, and when present it
/// is only accepted together with explicit evidence and a positive expected process ID.
/// </summary>
[Trait("Coverage", "Exclude")]
public sealed class CompositorFallbackContractTests
{
    private static readonly Type ScreenshotCommands = BridgeAssembly()
        .GetType("FlaUIBridge.Commands.ScreenshotCommands", throwOnError: true)!;

    private static readonly Type CompositorWindowCapture = BridgeAssembly()
        .GetType("FlaUIBridge.Commands.CompositorWindowCapture", throwOnError: true)!;

    [Fact]
    public void CompositorFallback_Omitted_KeepsExistingCaptureRoute()
    {
        Assert.Null(InvokeResolver(
            parameters: new JsonObject { ["evidence"] = true },
            typedBitBltFallback: false,
            evidence: true));
    }

    [Fact]
    public void CompositorFallback_Omitted_DoesNotEnableRouteForTypedBitBltShape()
    {
        Assert.Null(InvokeResolver(
            parameters: new JsonObject
            {
                ["evidence"] = true,
                ["typed_bitblt_fallback"] = true,
                ["expected_hwnd"] = 777L,
                ["expected_physical_width"] = 1016,
                ["expected_physical_height"] = 739,
                ["expected_process_id"] = 4242,
            },
            typedBitBltFallback: true,
            evidence: true));
    }

    [Fact]
    public void CompositorFallback_WithTypedBitBlt_IsRejected()
    {
        AssertResolverArgumentFailure(
            parameters: CompositorParameters(),
            typedBitBltFallback: true,
            evidence: true);
    }

    [Fact]
    public void CompositorFallback_WithoutEvidence_IsRejected()
    {
        AssertResolverArgumentFailure(
            parameters: CompositorParameters(),
            typedBitBltFallback: false,
            evidence: false);
    }

    [Theory]
    [InlineData(null)]
    [InlineData(0)]
    [InlineData(-7)]
    public void CompositorFallback_WithoutPositiveExpectedProcessId_IsRejected(int? expectedProcessId)
    {
        var parameters = CompositorParameters();
        if (expectedProcessId is null)
            parameters.Remove("expected_process_id");
        else
            parameters["expected_process_id"] = expectedProcessId.Value;

        AssertResolverArgumentFailure(
            parameters: parameters,
            typedBitBltFallback: false,
            evidence: true);
    }

    private static void AssertResolverArgumentFailure(
        JsonObject parameters,
        bool typedBitBltFallback,
        bool evidence)
    {
        var failure = Assert.Throws<TargetInvocationException>(
            () => InvokeResolver(parameters, typedBitBltFallback, evidence));
        Assert.IsType<ArgumentException>(failure.InnerException);
    }

    [Fact]
    public void CompositorFallback_WithEvidenceAndProcessId_ReturnsThatProcessId()
    {
        Assert.Equal(4242u, InvokeResolver(
            parameters: CompositorParameters(),
            typedBitBltFallback: false,
            evidence: true));
    }

    private static JsonObject CompositorParameters() => new()
    {
        ["compositor_fallback"] = true,
        ["evidence"] = true,
        ["expected_process_id"] = 4242,
    };

    [Fact]
    public void CompositorFrame_DecoratedGeometryDifferingFromWindowBounds_IsAccepted()
    {
        // The compositor item covers rendered content, which may differ from
        // GetWindowRect() by DWM decoration. Agreement with the item is what matters.
        InvokeFrameGuard(itemWidth: 1016, itemHeight: 739, contentWidth: 1016, contentHeight: 739);
    }

    [Fact]
    public void CompositorFrame_ContentSmallerThanItem_IsRejected()
    {
        var failure = Assert.Throws<TargetInvocationException>(
            () => InvokeFrameGuard(itemWidth: 1016, itemHeight: 739, contentWidth: 1016, contentHeight: 700));
        Assert.IsType<InvalidOperationException>(failure.InnerException);
    }

    [Fact]
    public void CompositorFrame_ContentLargerThanItem_IsRejected()
    {
        var failure = Assert.Throws<TargetInvocationException>(
            () => InvokeFrameGuard(itemWidth: 1016, itemHeight: 739, contentWidth: 1024, contentHeight: 739));
        Assert.IsType<InvalidOperationException>(failure.InnerException);
    }

    [Theory]
    [InlineData(0, 739)]
    [InlineData(1016, 0)]
    [InlineData(-1, 739)]
    public void CompositorItem_NonPositiveDimensions_AreRejected(int itemWidth, int itemHeight)
    {
        var failure = Assert.Throws<TargetInvocationException>(
            () => InvokeFrameGuard(
                itemWidth: itemWidth, itemHeight: itemHeight, contentWidth: 1016, contentHeight: 739));
        Assert.IsType<InvalidOperationException>(failure.InnerException);
    }

    [Fact]
    public void CompositorSoftwareBitmap_DimensionsDifferingFromFrameContent_IsRejected()
    {
        var guard = CompositorWindowCapture.GetMethod(
            "EnsureSoftwareBitmapDimensions",
            BindingFlags.Static | BindingFlags.NonPublic)
            ?? throw new InvalidOperationException("Compositor software bitmap guard was not found.");

        var failure = Assert.Throws<TargetInvocationException>(
            () => guard.Invoke(null, new object[] { 1016, 738, 1016, 739 }));
        Assert.IsType<InvalidOperationException>(failure.InnerException);
    }

    private static void InvokeFrameGuard(int itemWidth, int itemHeight, int contentWidth, int contentHeight)
    {
        var guard = CompositorWindowCapture.GetMethod(
            "EnsureFrameDimensions",
            BindingFlags.Static | BindingFlags.NonPublic)
            ?? throw new InvalidOperationException("Compositor frame geometry guard was not found.");
        guard.Invoke(null, new object[] { itemWidth, itemHeight, contentWidth, contentHeight });
    }

    private static object? InvokeResolver(
        JsonObject parameters,
        bool typedBitBltFallback,
        bool evidence)
    {
        var resolver = ScreenshotCommands.GetMethod(
            "ResolveCompositorFallbackTarget",
            BindingFlags.Static | BindingFlags.NonPublic)
            ?? throw new InvalidOperationException("Compositor fallback resolver was not found.");
        Assert.True(resolver.IsAssembly, "The compositor fallback resolver must stay internal.");
        return resolver.Invoke(null, new object?[] { parameters, typedBitBltFallback, evidence });
    }

    private static Assembly BridgeAssembly() => Assembly.LoadFrom(ResolveBridgeAssemblyPath());

    private static string ResolveBridgeAssemblyPath()
    {
        var overridden = Environment.GetEnvironmentVariable("NETCOREDBG_MCP_BRIDGE_ASSEMBLY");
        if (!string.IsNullOrWhiteSpace(overridden))
        {
            if (!File.Exists(overridden))
                throw new InvalidOperationException(
                    $"NETCOREDBG_MCP_BRIDGE_ASSEMBLY does not exist: {overridden}");
            return overridden;
        }

        var testOutputDirectory = new DirectoryInfo(AppContext.BaseDirectory);
        var configuration = testOutputDirectory.Parent?.Name
            ?? throw new InvalidOperationException("Test output configuration is absent.");
        var bridgeDirectory = Path.Combine(RepositoryLayout.Root, "bridge", "bin", configuration, "net8.0-windows");
        var candidates = new[]
        {
            Path.Combine(bridgeDirectory, "win-x64", "FlaUIBridge.dll"),
            Path.Combine(bridgeDirectory, "FlaUIBridge.dll"),
        };
        return candidates.FirstOrDefault(File.Exists)
            ?? throw new InvalidOperationException("Built FlaUI bridge assembly is absent.");
    }
}
