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
    private const string ValidPng = "iVBORw0KGgoAAAANSUhEUgAAAAMAAAACCAYAAACddGYaAAAAFElEQVR4nGNUsX74nwEKmGAMEA0AM3sCQzEx96AAAAAASUVORK5CYII=";
    private static readonly Type BindingType = HostAssembly().GetType(
        "NetCoreDbg.Mcp.Stateless.NativeScene.NativeSceneSessionBinding", throwOnError: true)!;

    [Theory]
    [InlineData("{}", "PrintWindow")]
    [InlineData("{\"compositor_fallback\":false}", "PrintWindow")]
    [InlineData("{\"compositor_fallback\":true}", null)]
    [InlineData("{\"compositor_fallback\":1,\"evidence\":true}", null)]
    [InlineData("{\"compositor_fallback\":null,\"evidence\":true}", null)]
    [InlineData("{\"compositor_fallback\":true,\"evidence\":true}", "CompositorFallback")]
    public void ObservedCompositor_OnlyExplicitTrueWithEvidenceEnablesTheRoute(string json, string? expectedRoute)
    {
        var registry = BindingType.Assembly.GetType("NetCoreDbg.Mcp.Stateless.Program+DebugSessionRegistry", throwOnError: true)!;
        var read = registry.GetMethod("TryReadLegacyScreenshot", BindingFlags.Static | BindingFlags.NonPublic)!;
        var args = new object?[] { JsonSerializer.Deserialize<Dictionary<string, JsonElement>>(json), null };
        Assert.Equal(expectedRoute is not null, (bool)read.Invoke(null, args)!);
        if (expectedRoute is not null)
            Assert.Equal(expectedRoute, args[1]!.GetType().GetProperty("Route")!.GetValue(args[1])!.ToString());
    }

    [Theory]
    [InlineData(0L, null)]
    [InlineData(1280L, 1280)]
    [InlineData(4097L, MaximumWidth)]
    [InlineData(long.MaxValue, MaximumWidth)]
    public void ScreenshotRequest_PositiveWidthIsCappedBeforeCapture(long requested, int? expected)
    {
        var registry = BindingType.Assembly.GetType("NetCoreDbg.Mcp.Stateless.Program+DebugSessionRegistry", throwOnError: true)!;
        var read = registry.GetMethod("TryReadLegacyScreenshot", BindingFlags.Static | BindingFlags.NonPublic)!;
        var input = new Dictionary<string, JsonElement> { ["max_width"] = JsonSerializer.SerializeToElement(requested) };
        var args = new object?[] { input, null };
        Assert.Equal(expected.HasValue, (bool)read.Invoke(null, args)!);
        if (!expected.HasValue) return;

        var width = Assert.IsType<int>(args[1]!.GetType().GetProperty("MaxWidth")!.GetValue(args[1]));
        Assert.Equal(expected.Value, width);
        Assert.True(TryValidate(WindowPin(), width));
        if (!OperatingSystem.IsWindows()) return;
        Assert.True(HasPngHeader(Convert.FromBase64String(ValidPng), Provenance(3, 2), width));
        Assert.False(HasPngHeader(BuildPngHeader(4097, 2), Provenance(4097, 2), width));
    }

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

        var optionsType = capture.GetParameters()[2].ParameterType;
        var encoding = Enum.Parse(optionsType.GetProperty("Encoding")!.PropertyType, "Webp");
        var route = Enum.Parse(optionsType.GetProperty("Route")!.PropertyType, "PrintWindow");
        var options = Activator.CreateInstance(optionsType, maxWidth, encoding, false, null, null, route);
        var pinType = capture.GetParameters()[0].ParameterType;
        var targetType = pinType.GetProperty("Target")!.PropertyType;
        var target = Activator.CreateInstance(targetType, 4242, "process_4242_start_638000000000000000", "fixture.exe", "fixture-hash", null, null);
        var pin = hasPin ? Activator.CreateInstance(pinType, target, WindowPin(), true) : null;
        var result = (Task)capture.Invoke(binding,
            [pin, null, options, true, current, callback, 80, CancellationToken.None, null])!;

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

    [Theory]
    [InlineData("valid", true)]
    [InlineData("changed-window", false)]
    [InlineData("wrong-item", false)]
    [InlineData("closed", false)]
    [InlineData("no-timestamp", false)]
    [InlineData("protected", false)]
    public async Task ObservedCompositor_RequiresIndependentWindowAndFrameGeometry(string scenario, bool accepted)
    {
        var request = CaptureRequest(1280);
        request["operation"] = "prepare_observed_compositor_png";
        var geometry = new JsonObject
        {
            ["hwnd"] = 1234L, ["process_id"] = 4242, ["dpi"] = 96,
            ["window_bounds"] = Bounds(10, 20, 650, 500, "screen", "GetWindowRect"),
            ["client_rect"] = Bounds(0, 0, 616, 430, "client", "GetClientRect"),
        };
        var processIdentity = new JsonObject
        {
            ["process_id"] = 4242, ["connected_process_id"] = 4242,
            ["owner"] = "retained_observed_process",
        };
        var provenance = Provenance(626, 473);
        var result = new JsonObject
        {
            ["method"] = "WindowsGraphicsCapture", ["hwnd"] = 1234L, ["dpi"] = 96,
            ["process_id"] = 4242, ["width"] = 626, ["height"] = 473,
            ["window_bounds"] = geometry["window_bounds"]!.DeepClone(),
            ["client_rect"] = geometry["client_rect"]!.DeepClone(),
            ["capture_stability"] = new JsonObject
            {
                ["before"] = geometry.DeepClone(), ["after"] = geometry.DeepClone(),
            },
            ["foreground"] = new JsonObject { ["mutation_attempted"] = false },
            ["capture_policy"] = Policy(0),
            ["bridge_assembly"] = new JsonObject { ["path"] = "bridge.exe", ["sha256"] = new string('a', 64) },
            ["source_api"] = "GraphicsCaptureItem.CreateForWindow", ["capture_authority"] = "hwnd_compositor_frame",
            ["evidence_grade"] = "compositor_window_raster", ["alternate_attempts"] = 1,
            ["fallback_reason"] = "printwindow_failed",
            ["compositor"] = new JsonObject
            {
                ["item_size"] = Size(scenario == "wrong-item" ? 640 : 626, 473),
                ["frame_content_size"] = Size(626, 473),
                ["frame_time_ticks"] = scenario == "no-timestamp" ? 0L : 42L,
                ["window_closed"] = scenario == "closed",
                ["policy"] = Policy(scenario == "protected" ? 17 : 0),
                ["process_identity"] = processIdentity,
            },
        };
        result["processIdentity"] = request["processIdentity"]!.DeepClone();
        provenance["provenance"] = result;
        if (scenario == "changed-window") result["window_bounds"]!["left"] = 9;

        Task<JsonObject?> Exchange(JsonObject frame, CancellationToken _)
        {
            if ((string?)frame["operation"] == "capture_observed_compositor_png")
                return Task.FromResult<JsonObject?>(provenance);
            var prepared = PreparedWindow(frame);
            prepared.Remove("width");
            prepared.Remove("height");
            prepared["geometry"] = geometry.DeepClone();
            return Task.FromResult<JsonObject?>(prepared);
        }
        var reply = await ExchangeObservedWindowPngAsync(request, Exchange, () => true, (_, _) => Task.FromResult(true));
        Assert.Same(accepted ? provenance : null, reply);

        static JsonObject Bounds(int left, int top, int right, int bottom, string space, string api) => new()
        {
            ["left"] = left, ["top"] = top, ["right"] = right, ["bottom"] = bottom,
            ["unit"] = "physical_px", ["coordinate_space"] = space, ["source_api"] = api,
        };
        static JsonObject Size(int width, int height) => new() { ["width"] = width, ["height"] = height };
        static JsonObject Policy(int affinity) => new()
        {
            ["status"] = "ALLOWED", ["affinity"] = affinity, ["source_api"] = "GetWindowDisplayAffinity",
        };
    }

    [Theory]
    [InlineData("valid", true)]
    [InlineData("geometry-height", false)]
    [InlineData("unverified-restoration", false)]
    [InlineData("not-activated", false)]
    [InlineData("second-attempt", false)]
    [InlineData("unknown-outcome", false)]
    public async Task ObservedBitBlt_OnlyVerifiedOriginalWindowRasterIsAccepted(string scenario, bool accepted)
    {
        var request = CaptureRequest(1280);
        request["operation"] = "prepare_observed_bitblt_png";
        var geometry = JsonNode.Parse("""
            {"hwnd":1234,"process_id":4242,"dpi":96,
             "window_bounds":{"left":10,"top":20,"right":650,"bottom":500,"unit":"physical_px","coordinate_space":"screen","source_api":"GetWindowRect"},
             "client_rect":{"left":0,"top":0,"right":616,"bottom":430,"unit":"physical_px","coordinate_space":"client","source_api":"GetClientRect"}}
            """)!.AsObject();
        var receipt = JsonNode.Parse("""
            {"method":"BitBlt","width":640,"height":480,"fallback":"flash-focus","fallback_reason":"probable_black_printwindow",
             "authority":"foreground_window_gdi_raster","capture_authority":"foreground_window_gdi_raster","source_api":"GetWindowDC",
             "rop":"SRCCOPY","evidence_grade":"typed_bitblt_fallback","alternate_attempts":1,
             "printwindow_classification":"probable_black_discarded","printwindow_variance":0,
             "printwindow_analysis":{"classification":"PROBABLE_BLACK_FRAME","variance":0},
             "foreground":{"activation":{"attempted":true,"set_foreground_returned":true,"foreground_hwnd":1234,"verified":true},
                           "restoration":{"required":true,"attempted":true,"set_foreground_returned":true,"foreground_hwnd":90,"verified":true,"process_id":5050}},
             "capture_policy":{"status":"ALLOWED","affinity":0,"source_api":"GetWindowDisplayAffinity"},
             "bridge_assembly":{"path":"bridge.exe","sha256":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}}
            """)!.AsObject();
        foreach (var (key, value) in geometry) receipt[key] = value!.DeepClone();
        receipt["processIdentity"] = request["processIdentity"]!.DeepClone();
        receipt["capture_stability"] = new JsonObject { ["before"] = geometry.DeepClone(), ["after"] = geometry.DeepClone() };
        switch (scenario)
        {
            case "geometry-height": receipt["height"] = 479; break;
            case "unverified-restoration": receipt["foreground"]!["restoration"]!["verified"] = false; break;
            case "not-activated": receipt["foreground"]!["activation"]!["set_foreground_returned"] = false; break;
            case "second-attempt": receipt["alternate_attempts"] = 2; break;
        }
        var payload = new JsonObject { ["provenance"] = receipt };
        var captureCalls = 0;
        Task<JsonObject?> Exchange(JsonObject frame, CancellationToken _)
        {
            if ((string?)frame["operation"] == "prepare_observed_bitblt_png")
            {
                var prepared = PreparedWindow(frame);
                prepared.Remove("width");
                prepared.Remove("height");
                prepared["geometry"] = geometry.DeepClone();
                return Task.FromResult<JsonObject?>(prepared);
            }
            captureCalls++;
            Assert.Equal("capture_observed_bitblt_png", (string?)frame["operation"]);
            Assert.True(JsonNode.DeepEquals(geometry, frame["geometry"]));
            return Task.FromResult<JsonObject?>(scenario == "unknown-outcome" ? null : payload);
        }

        var result = await ExchangeObservedWindowPngAsync(request, Exchange, () => true, (_, _) => Task.FromResult(true));

        Assert.Same(accepted ? payload : null, result);
        Assert.Equal(1, captureCalls);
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
        var png = Convert.FromBase64String(ValidPng);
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
    [InlineData(null, 80)]
    [InlineData("42", 42)]
    [InlineData("100", 100)]
    [InlineData("101", 80)]
    [InlineData("0", 80)]
    [InlineData("80.5", 80)]
    public void ScreenshotProcessQuality_UsesConfiguredValueOnlyWithinBounds(string? setting, int expected)
    {
        var formatter = BindingType.Assembly.GetType("NetCoreDbg.Mcp.Stateless.NativeScene.ObservedWindowScreenshot", throwOnError: true)!;
        var parse = formatter.GetMethod("ReadQuality", BindingFlags.NonPublic | BindingFlags.Static)!;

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
