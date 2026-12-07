using System.Reflection;
using System.Security.Cryptography;
using System.Text.Json;
using System.Text.Json.Nodes;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.NativeScene;

/// <summary>
/// Contract of the exact-window bounded PNG route. The route is a small inline
/// alternative to the artifact-based visual evidence capture: it must refuse
/// anything it cannot prove is the observed window, and it must never widen its
/// own bounds. These tests exercise the host-side gates directly; no desktop
/// session, GUI process or bridge child is started.
/// </summary>
[Trait("Coverage", "Exclude")]
public sealed class NativeSceneObservedWindowCaptureTests
{
    private const int MaximumWidth = 4_096;
    private static readonly Type BindingType = HostAssembly().GetType(
        "NetCoreDbg.Mcp.Stateless.NativeScene.NativeSceneSessionBinding", throwOnError: true)!;

    [Fact]
    public void ObservedWindowRequest_ValidExpectationWithinBounds_IsAccepted()
    {
        Assert.True(TryValidate(WindowPin(), 1_280));
    }

    [Theory]
    [InlineData(0)]
    [InlineData(-1)]
    [InlineData(MaximumWidth + 1)]
    public void ObservedWindowRequest_MaxWidthOutsideBounds_IsRefused(int maxWidth)
    {
        Assert.False(TryValidate(WindowPin(), maxWidth));
    }

    [Theory]
    [InlineData(1_280, false, true)]
    [InlineData(0, true, true)]
    [InlineData(1_280, true, false)]
    [InlineData(1_280, true, true)]
    public async Task ObservedWindowRequest_UnadmittedTargetNeverTakesRestoreOwnership(int maxWidth, bool hasPin, bool sessionCurrent)
    {
        const BindingFlags instance = BindingFlags.Instance | BindingFlags.NonPublic;
        await using var binding = (IAsyncDisposable)Activator.CreateInstance(BindingType, instance, null,
            ["unbound", null, null, false], null)!;
        var capture = BindingType.GetMethod("CaptureObservedWindowPngAsync", instance)!;
        Func<bool> current = () => sessionCurrent;
        Func<Func<bool>, CancellationToken, Task<bool>> handoff = (_, _) => throw new InvalidOperationException("Unadmitted capture took restore ownership.");
        var callback = Delegate.CreateDelegate(capture.GetParameters()[5].ParameterType, handoff.Target, handoff.Method);

        var encoding = Enum.Parse(capture.GetParameters()[6].ParameterType, "Webp");
        var pinType = capture.GetParameters()[0].ParameterType;
        var targetType = pinType.GetProperty("Target")!.PropertyType;
        var target = Activator.CreateInstance(targetType, 4242, "process_4242_start_638000000000000000", "fixture.exe", "fixture-hash", null, null);
        var pin = hasPin ? Activator.CreateInstance(pinType, target, WindowPin(), true) : null;
        var result = (Task)capture.Invoke(binding,
            [pin, null, maxWidth, true, current, callback, encoding, 80, CancellationToken.None])!;

        await result;
        Assert.Null(result.GetType().GetProperty("Result")!.GetValue(result));
    }

    [Theory]
    [InlineData("bridge-refusal", 1)]
    [InlineData("over-width", 1)]
    [InlineData("other-root", 1280)]
    [InlineData("retired-target", 1280)]
    public async Task ObservedWindowPng_PreparationNotAdmitted_LeavesRestorationPending(string refusal, int maxWidth)
    {
        var current = true;
        Task<JsonObject?> Exchange(JsonObject request, CancellationToken _)
        {
            Assert.Equal("prepare_observed_window_png", (string?)request["operation"]);
            Assert.Equal(maxWidth, (int?)request["maxWidth"]);
            if (refusal == "bridge-refusal") return Task.FromResult<JsonObject?>(null);
            var prepared = PreparedWindow(request);
            if (refusal == "other-root") prepared["rootRuntimeId"] = new JsonArray(JsonValue.Create(99));
            if (refusal == "retired-target") current = false;
            return Task.FromResult<JsonObject?>(prepared);
        }

        var result = await ExchangeObservedWindowPngAsync(CaptureRequest(maxWidth), Exchange, () => current,
            (_, _) => throw new InvalidOperationException("A rejected preparation revoked pending restoration."));

        Assert.Null(result);
    }

    [Theory]
    [InlineData("unchanged", false)]
    [InlineData("unchanged", true)]
    [InlineData("refused-join", true)]
    [InlineData("retired-during-join", true)]
    [InlineData("different-raster", true)]
    public async Task ObservedWindowPng_AdmittedRootAndBounds_WaitForRestorationBeforeCommit(string outcome, bool stealth)
    {
        var current = true;
        var joined = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var calls = new List<string>();
        var image = Provenance(outcome == "different-raster" ? 641 : 640, 480);
        Task<JsonObject?> Exchange(JsonObject request, CancellationToken _)
        {
            var operation = request["operation"]!.GetValue<string>();
            calls.Add(operation);
            if (operation == "prepare_observed_window_png") return Task.FromResult<JsonObject?>(PreparedWindow(request));
            Assert.Equal("capture_observed_window_png", operation);
            Assert.True(joined.Task.IsCompletedSuccessfully);
            Assert.Equal(640, (int?)request["width"]);
            Assert.Equal(480, (int?)request["height"]);
            Assert.True(JsonNode.DeepEquals(WindowPin()["runtimeId"], request["rootRuntimeId"]));
            Assert.Equal(stealth, request.ContainsKey("rejectProbablyBlack"));
            return Task.FromResult<JsonObject?>(image);
        }

        var captureRequest = CaptureRequest(1280);
        if (stealth) captureRequest["rejectProbablyBlack"] = true;
        var capture = ExchangeObservedWindowPngAsync(captureRequest, Exchange, () => current, (targetCurrent, _) =>
        {
            Assert.True(targetCurrent());
            calls.Add("join");
            return joined.Task;
        });
        Assert.Equal(new[] { "prepare_observed_window_png", "join" }, calls);

        current = outcome != "retired-during-join";
        joined.SetResult(outcome != "refused-join");
        Assert.Same(outcome == "unchanged" ? image : null, await capture);
        Assert.Equal(outcome is "unchanged" or "different-raster" ? 3 : 2, calls.Count);
    }

    private static JsonObject CaptureRequest(int maxWidth) => new()
    {
        ["operation"] = "prepare_observed_window_png",
        ["processId"] = 4242,
        ["processIdentity"] = "process_4242_start_638000000000000000",
        ["hwnd"] = 1234L,
        ["rootRuntimeId"] = WindowPin()["runtimeId"]!.DeepClone(),
        ["maxWidth"] = maxWidth,
    };

    private static JsonObject PreparedWindow(JsonObject request) => new()
    {
        ["processId"] = request["processId"]!.DeepClone(),
        ["processIdentity"] = request["processIdentity"]!.DeepClone(),
        ["hwnd"] = request["hwnd"]!.DeepClone(),
        ["rootRuntimeId"] = request["rootRuntimeId"]!.DeepClone(),
        ["width"] = 640,
        ["height"] = 480,
    };

    private static Task<JsonObject?> ExchangeObservedWindowPngAsync(
        JsonObject request, Func<JsonObject, CancellationToken, Task<JsonObject?>> exchange,
        Func<bool> current, Func<Func<bool>, CancellationToken, Task<bool>> handoff)
    {
        var capture = BindingType.GetMethod("ExchangeObservedWindowPngAsync", BindingFlags.Static | BindingFlags.NonPublic)!;
        var callback = Delegate.CreateDelegate(capture.GetParameters()[3].ParameterType, handoff.Target, handoff.Method);
        return (Task<JsonObject?>)capture.Invoke(null, [request, exchange, current, callback, CancellationToken.None])!;
    }

    [Theory]
    [InlineData("hwnd")]
    [InlineData("runtimeId")]
    public void ObservedWindowRequest_WithoutRequiredExpectationField_IsRefused(string removedField)
    {
        var expectation = WindowPin();
        expectation.Remove(removedField);

        Assert.False(TryValidate(expectation, 1_280));
    }

    [Fact]
    public void ObservedWindowRequest_WithExtraField_IsRefused()
    {
        var expectation = WindowPin();
        expectation["elementRuntimeId"] = new JsonArray(JsonValue.Create(7), JsonValue.Create(42));

        Assert.False(TryValidate(expectation, 1_280));
    }

    [Theory]
    [InlineData("hwnd", "  ")]
    [InlineData("hwnd", "0")]
    [InlineData("hwnd", "-1")]
    public void ObservedWindowRequest_WithBlankStringField_IsRefused(string field, string value)
    {
        var expectation = WindowPin();
        expectation[field] = value;

        Assert.False(TryValidate(expectation, 1_280));
    }

    [Theory]
    [InlineData("empty")]
    [InlineData("overlong")]
    [InlineData("non-integer")]
    [InlineData("not-an-array")]
    public void ObservedWindowRequest_WithInvalidRuntimeId_IsRefused(string shape)
    {
        var expectation = WindowPin();
        expectation["runtimeId"] = shape switch
        {
            "empty" => new JsonArray(),
            "overlong" => new JsonArray(Enumerable.Range(0, 65).Select(value => (JsonNode?)JsonValue.Create(value)).ToArray()),
            "non-integer" => new JsonArray(JsonValue.Create("7")),
            _ => JsonValue.Create(7),
        };

        Assert.False(TryValidate(expectation, 1_280));
    }

    [Fact]
    public void ObservedWindowPng_HeaderDimensionsDifferingFromProvenance_IsRefused()
    {
        var png = BuildPngHeader(640, 480);
        Assert.False(HasPngHeader(png, Provenance(width: 641, height: 480)));
    }

    [Fact]
    public void ObservedWindowPng_HeaderWithoutImageData_IsRefused()
    {
        var png = BuildPngHeader(640, 480);
        Assert.False(HasPngHeader(png, Provenance(width: 640, height: 480)));
    }

    [Fact]
    public void ObservedWindowPng_ValidRasterAccepted_TruncatedRasterRefused()
    {
        if (!OperatingSystem.IsWindows()) return;
        var png = Convert.FromBase64String("iVBORw0KGgoAAAANSUhEUgAAAAMAAAACCAYAAACddGYaAAAAFElEQVR4nGNUsX74nwEKmGAMEA0AM3sCQzEx96AAAAAASUVORK5CYII=");
        Assert.True(HasPngHeader(png, Provenance(3, 2)));
        Assert.False(HasPngHeader(png[..^12], Provenance(3, 2)));
        Assert.False(HasPngHeader([.. png[..33], .. png[^12..]], Provenance(3, 2)));
    }

    [Fact]
    public void ObservedWindowPng_NonPngSignature_IsRefused()
    {
        var png = BuildPngHeader(640, 480);
        png[1] = 0x00;

        Assert.False(HasPngHeader(png, Provenance(width: 640, height: 480)));
    }

    [Fact]
    public void ObservedWindowPng_TruncatedHeader_IsRefused()
    {
        Assert.False(HasPngHeader(BuildPngHeader(640, 480)[..23], Provenance(width: 640, height: 480)));
    }

    [Fact]
    public void ObservedWindowPng_HeaderWithoutProvenanceObject_IsRefused()
    {
        Assert.False(HasPngHeader(BuildPngHeader(640, 480), new JsonObject { ["width"] = 640, ["height"] = 480 }));
    }

    [Theory]
    [InlineData(4_097, 10)]
    [InlineData(10, 4_097)]
    [InlineData(-1, 10)]
    public void ObservedWindowPng_DeclaredRasterExceedingDimensionBounds_IsRefused(int width, int height)
    {
        Assert.False(HasPngHeader(BuildPngHeader(width, height), Provenance(width, height)));
    }

    [Fact]
    public void ObservedWindowPng_DeclaredWidthAboveCallerMaximum_IsRefused()
    {
        Assert.False(HasPngHeader(
            BuildPngHeader(1_600, 900),
            Provenance(width: 1_600, height: 900),
            maxWidth: 1_280));
    }

    [Theory]
    [InlineData("ReadWidth", null, 1568)]
    [InlineData("ReadWidth", "173", 173)]
    [InlineData("ReadWidth", "4096", 4096)]
    [InlineData("ReadWidth", "4097", 1568)]
    [InlineData("ReadWidth", "-1", 1568)]
    [InlineData("ReadQuality", null, 80)]
    [InlineData("ReadQuality", "42", 42)]
    [InlineData("ReadQuality", "100", 100)]
    [InlineData("ReadQuality", "101", 80)]
    [InlineData("ReadQuality", "0", 80)]
    [InlineData("ReadQuality", "80.5", 80)]
    public void ScreenshotProcessSettings_UseConfiguredValueOnlyWithinBounds(string parser, string? setting, int expected)
    {
        var formatter = BindingType.Assembly.GetType("NetCoreDbg.Mcp.Stateless.NativeScene.ObservedWindowScreenshot", throwOnError: true)!;
        var parse = formatter.GetMethod(parser, BindingFlags.NonPublic | BindingFlags.Static)!;

        Assert.Equal(expected, Assert.IsType<int>(parse.Invoke(null, [setting])));
    }

    private static JsonObject WindowPin() => new()
    {
        ["hwnd"] = "1234",
        ["runtimeId"] = new JsonArray(JsonValue.Create(7), JsonValue.Create(11)),
    };

    private static JsonObject Provenance(int width, int height) => new()
    {
        ["provenance"] = new JsonObject
        {
            ["width"] = width,
            ["height"] = height,
        },
    };

    private static bool TryValidate(JsonObject expectation, int maxWidth)
    {
        var gate = BindingType.GetMethod(
            "TryValidateObservedWindowRequest",
            BindingFlags.Static | BindingFlags.NonPublic | BindingFlags.Public)
            ?? throw new InvalidOperationException("Observed window request gate was not found.");
        Assert.True(gate.IsAssembly, "The observed window request gate must stay internal.");
        var arguments = new object?[] { expectation, maxWidth, null, null };
        var accepted = (bool)gate.Invoke(null, arguments)!;
        if (accepted)
        {
            Assert.Equal(1234L, Assert.IsType<long>(arguments[2]));
            Assert.Equal(new[] { 7, 11 }, Assert.IsType<int[]>(arguments[3]));
        }
        return accepted;
    }

    private static bool HasPngHeader(byte[] png, JsonObject payload, int maxWidth = MaximumWidth)
    {
        var header = BindingType.GetMethod(
            "IsValidObservedWindowPng",
            BindingFlags.Static | BindingFlags.NonPublic)
            ?? throw new InvalidOperationException("Observed window PNG header guard was not found.");
        Assert.True(header.IsAssembly || header.IsPrivate, "The PNG header guard must stay non-public.");
        return (bool)header.Invoke(null, [png, payload, maxWidth])!;
    }

    private static byte[] BuildPngHeader(int width, int height)
    {
        var png = new byte[24];
        new byte[] { 0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A }.CopyTo(png, 0);
        png[8] = 0;
        png[9] = 0;
        png[10] = 0;
        png[11] = 13;
        png[12] = (byte)'I';
        png[13] = (byte)'H';
        png[14] = (byte)'D';
        png[15] = (byte)'R';
        System.Buffers.Binary.BinaryPrimitives.WriteInt32BigEndian(png.AsSpan(16, 4), width);
        System.Buffers.Binary.BinaryPrimitives.WriteInt32BigEndian(png.AsSpan(20, 4), height);
        return png;
    }

    private static Assembly HostAssembly() => Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(
        RepositoryLayout.Root,
        Path.Combine("host", "NetCoreDbg.Mcp.Stateless"),
        "NetCoreDbg.Mcp.Stateless"));
}
