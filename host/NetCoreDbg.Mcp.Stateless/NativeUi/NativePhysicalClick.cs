using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text.Json;
using System.Text.Json.Nodes;
using FlaUIBridge.Commands;
using NetCoreDbg.Mcp.Stateless.DebugAdapter;
using NetCoreDbg.Mcp.Stateless.NativeScene;

namespace NetCoreDbg.Mcp.Stateless.NativeUi;

internal static partial class NativePhysicalClick
{
    internal const string Tool = "ui_click_at";
    internal const string RestoreRequired = "click_restore_required";
    internal const string PriorForegroundUnconfirmed = "The click was submitted, but return to the prior foreground was not confirmed; do not automatically retry.";
    internal const string TargetForegroundUnconfirmed = "The click was submitted, but the original window was no longer confirmed in foreground; do not automatically retry.";
    internal const string Schema = """{"properties":{"x":{"title":"X","type":"integer"},"y":{"title":"Y","type":"integer"}},"required":["x","y"],"title":"ui_click_atArguments","type":"object"}""";
    internal const string AnnotatedTool = "ui_click_annotated";
    internal const string AnnotatedSchema = """{"properties":{"element_id":{"title":"Element Id","type":"integer"},"generation":{"anyOf":[{"type":"integer"},{"type":"null"}],"default":null,"title":"Generation"}},"required":["element_id"],"title":"ui_click_annotatedArguments","type":"object"}""";
    internal const string Uncertain = "The physical click outcome is unknown; do not automatically retry.";
    internal const string Refused = "The physical click was not dispatched.";
    internal const string RightTool = "ui_right_click", DoubleTool = "ui_double_click";
    private const uint LeftDown = 0x0002, LeftUp = 0x0004, RightDown = 0x0008, RightUp = 0x0010;

    internal enum Gesture { Right, Double }
    internal abstract record Intent;
    internal sealed record CoordinateLeft(PhysicalClick Point, bool Stealth) : Intent;
    internal sealed record AnnotatedLeft(AnnotationClickPermit Mark, bool Stealth, JsonObject Wire) : Intent;
    internal sealed record ElementGesture(Gesture Kind, Selector Criteria, CachePin? Cache) : Intent;
    internal sealed record CachePin(NativeGestureObservation.Bounds Bounds, int[] RuntimeId);
    internal sealed record Selector(string? AutomationId, string? Name, string? ControlType, string? RootId, string? XPath);
    internal sealed record PinnedElement(PhysicalClick Point, int[] RuntimeId, Func<bool> StillReceives);

    internal static bool IsTool(string? tool) => tool is Tool or AnnotatedTool or DragTool or HoverTool || IsGesture(tool);
    internal static bool IsGesture(string? tool) => tool is RightTool or DoubleTool;
    internal static string RequestKey(string? tool) => tool switch { Tool or AnnotatedTool => "physicalClick", DragTool => "dragRequest", HoverTool => "hoverSelector", _ => "gestureSelector" };
    internal static string GestureSchema(string tool) => $$$"""{"properties":{"automation_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Automation Id"},"control_type":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Control Type"},"name":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Name"},"root_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Root Id"},"xpath":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Xpath"}},"title":"{{{tool}}}Arguments","type":"object"}""";

    internal static Intent? ReadIntent(string? tool, JsonObject args)
    {
        if (tool is Tool or AnnotatedTool)
        {
            if (!TryReadPermit(args, out var point, out var stealth, out var annotation)) return null;
            if (tool == Tool) return annotation is null ? new CoordinateLeft(point, stealth) : null;
            return annotation is null ? null : new AnnotatedLeft(annotation, stealth, args);
        }
        if (tool == DragTool) return ReadDrag(args);
        if (tool == HoverTool) return ReadHover(args);
        if (!IsGesture(tool) || args.Count != 2 || args["selector"] is not JsonObject selector ||
            !args.ContainsKey("cache") || !NativeControlFocus.Fits(selector)) return null;
        string? Read(string key) => (string?)selector[key] is { Length: > 0 } text ? text : null;
        var criteria = new Selector(Read("automation_id"), Read("name"), Read("control_type"), Read("root_id"), Read("xpath"));
        CachePin? cache = null;
        if (args["cache"] is { } entry)
        {
            if (criteria is not { AutomationId: not null, Name: null, ControlType: null, RootId: null, XPath: null } ||
                !NativeGestureObservation.TryRead(entry, out var bounds, out var ids)) return null;
            cache = new CachePin(bounds, ids);
        }
        return new ElementGesture(tool == RightTool ? Gesture.Right : Gesture.Double, criteria, cache);
    }

    internal static string StealthRefusal(string tool) =>
        $"{tool[3..]} is not available in stealth mode because it requires coordinate mouse input. Use ui_click with automationId or ui_bring_to_front first.";

    [StructLayout(LayoutKind.Sequential)]
    internal readonly record struct PhysicalClick(int X, int Y);

    [StructLayout(LayoutKind.Sequential)]
    private struct MouseInput
    {
        internal uint Type;
        internal MousePacket Packet;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct MousePacket
    {
        internal int Dx, Dy;
        internal uint Data, Flags, Time;
        internal UIntPtr ExtraInfo;
    }

    [StructLayout(LayoutKind.Sequential)]
    internal readonly record struct WindowRect(int Left, int Top, int Right, int Bottom)
    {
        internal PhysicalClick Center => new((int)(Left + ((long)Right - Left) / 2), (int)(Top + ((long)Bottom - Top) / 2));
        internal bool Contains(PhysicalClick p) => p.X >= Left && p.X < Right && p.Y >= Top && p.Y < Bottom;
    }

    internal sealed record AnnotationClickPermit(long Generation, int ProcessId, long Hwnd, int[] RuntimeId,
        WindowRect Bounds, WindowRect WindowBounds, int Dpi)
    {
        internal static AnnotationClickPermit? Create(WindowAnnotation frame, long generation, WindowAnnotationMark mark) =>
            TryConvert(mark.PhysicalBounds, out var bounds) && TryConvert(frame.WindowBounds, out var window)
                ? new(generation, frame.Target.ProcessId, frame.Hwnd, mark.RuntimeId, bounds, window, frame.Dpi) : null;

        internal JsonObject ToWire(bool stealth)
        {
            var permit = Permit(Bounds.Center, stealth);
            permit["annotation"] = JsonSerializer.SerializeToNode(this);
            return permit;
        }

        private static bool TryConvert(PhysicalAnnotationBounds source, out WindowRect bounds)
        {
            bounds = default;
            static bool ExactInt(double value) => value is >= int.MinValue and <= int.MaxValue && value == Math.Truncate(value);
            if (!ExactInt(source.Left) || !ExactInt(source.Top) || !ExactInt(source.Right) || !ExactInt(source.Bottom) ||
                source.Left >= source.Right || source.Top >= source.Bottom) return false;
            bounds = new((int)source.Left, (int)source.Top, (int)source.Right, (int)source.Bottom);
            return true;
        }
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct GuiThreadInfo
    {
        internal uint Size, Flags;
        internal nint Active, Focus, Capture, MenuOwner, MoveSize, Caret;
        internal int Left, Top, Right, Bottom;
    }

    [DllImport("user32.dll")] private static extern nint SetThreadDpiAwarenessContext(nint context);
    [DllImport("user32.dll")] private static extern nint MonitorFromPoint(PhysicalClick point, uint flags);




    [DllImport("user32.dll")] private static extern bool GetWindowRect(nint hwnd, out WindowRect rect);

    [DllImport("user32.dll")] private static extern nint GetAncestor(nint hwnd, uint flags);
    [DllImport("user32.dll")] private static extern uint GetWindowThreadProcessId(nint hwnd, out uint pid);
    [DllImport("user32.dll")] private static extern nint GetForegroundWindow();
    [DllImport("user32.dll")] private static extern bool GetGUIThreadInfo(uint thread, ref GuiThreadInfo info);
    [DllImport("user32.dll")] private static extern short GetAsyncKeyState(int key);
    [DllImport("user32.dll")] private static extern bool SetPhysicalCursorPos(int x, int y);
    [DllImport("user32.dll")] private static extern bool GetPhysicalCursorPos(out PhysicalClick point);
    [DllImport("user32.dll")] private static extern uint SendInput(uint count, [In] MouseInput[] inputs, int size);


    internal static bool TryReadArguments(Dictionary<string, JsonElement> args, out PhysicalClick point)
    {
        point = default;
        if (args.Count != 2 || !args.TryGetValue("x", out var x) || !args.TryGetValue("y", out var y) ||
            x.ValueKind != JsonValueKind.Number || y.ValueKind != JsonValueKind.Number || !x.TryGetInt32(out var sx) || !y.TryGetInt32(out var sy)) return false;
        point = new(sx, sy);
        return true;
    }

    internal static bool TryReadAnnotatedArguments(Dictionary<string, JsonElement> args, out long id, out long? generation)
    {
        id = 0;
        generation = null;
        if (args.Keys.Any(key => key is not ("element_id" or "generation")) ||
            !args.TryGetValue("element_id", out var rawId) || !JsonIntegerInput.TryRead(rawId, out id)) return false;
        if (!args.TryGetValue("generation", out var rawGeneration) || rawGeneration.ValueKind == JsonValueKind.Null) return true;
        if (!JsonIntegerInput.TryRead(rawGeneration, out var value)) return false;
        generation = value;
        return true;
    }

    internal static JsonObject Permit(PhysicalClick click, bool stealth) => new() { ["x"] = click.X, ["y"] = click.Y, ["stealth"] = stealth };

    private static bool TryReadPermit(JsonNode? node, out PhysicalClick point, out bool stealth, out AnnotationClickPermit? annotation)
    {
        point = default;
        stealth = false;
        annotation = null;
        if (node is not JsonObject { Count: 3 or 4 } value || value["x"] is not JsonValue x || value["y"] is not JsonValue y ||
            value["stealth"] is not JsonValue mode || !x.TryGetValue<int>(out var sx) || !y.TryGetValue<int>(out var sy) ||
            !mode.TryGetValue(out stealth)) return false;
        point = new(sx, sy);
        if (value.Count == 3) return true;
        if (value["annotation"] is not JsonObject { Count: 7 } payload) return false;
        try { annotation = payload.Deserialize<AnnotationClickPermit>(); }
        catch (JsonException) { return false; }
        return annotation is { Generation: > 0, ProcessId: > 0, Hwnd: > 0, Dpi: > 0, RuntimeId.Length: > 0 and <= 64 } &&
            annotation.Bounds.Center == point && annotation.Bounds.Contains(point) && annotation.WindowBounds.Contains(point);
    }

    private static JsonObject Position(PhysicalClick point) => new() { ["x"] = point.X, ["y"] = point.Y };
    internal static JsonObject Completed(PhysicalClick point) => new() { ["clicked"] = true, ["position"] = Position(point) };
    private static JsonObject Completed(ElementGesture gesture, PhysicalClick point)
    {
        var data = new JsonObject
        {
            [gesture.Kind == Gesture.Right ? "right_clicked" : "double_clicked"] = true,
            ["method"] = gesture.Cache is null ? "element_search" : "cache",
        };
        if (gesture.Cache is not null) data["position"] = Position(point);
        return data;
    }

    internal static bool MatchesPrepared(JsonObject request, JsonObject ready)
    {
        var tool = (string?)request["tool"];
        if (tool is Tool or AnnotatedTool)
            return request["physicalClick"] is JsonObject permit && ReadIntent(tool, permit) is not null &&
                JsonNode.DeepEquals(permit, ready["physicalClick"]);
        if (tool == DragTool) return MatchesDragPrepared(request, ready);
        if (tool == HoverTool) return MatchesHoverPrepared(request, ready);
        if (request["gestureSelector"] is not JsonObject args || ReadIntent(tool, args) is not ElementGesture gesture ||
            ready["physicalGesture"] is not JsonObject { Count: 5 } target || (string?)target["tool"] != tool ||
            target["x"] is not JsonValue x || !x.TryGetValue<int>(out var sx) || target["y"] is not JsonValue y || !y.TryGetValue<int>(out var sy) ||
            target["receiver"] is not JsonValue receiver || !receiver.TryGetValue<long>(out var hwnd) || hwnd == 0 ||
            target["elementRuntimeId"] is not JsonArray { Count: >= 1 and <= 64 } ids ||
            ids.Any(id => id is not JsonValue value || !value.TryGetValue<int>(out _))) return false;
        return gesture.Cache is not { } cache || cache.Bounds.CacheCenter == (sx, sy) &&
            NativeUiActionContract.MatchesPreparedRuntimeId(target["elementRuntimeId"], cache.RuntimeId);
    }

    internal static string PreparedKey(string? tool) => tool switch { Tool or AnnotatedTool => "physicalClick", DragTool => "physicalDrag", HoverTool => "physicalHover", _ => "physicalGesture" };

    internal static bool IsReport(JsonObject request, JsonObject data)
    {
        var tool = (string?)request["tool"];
        if (tool is Tool or AnnotatedTool)
            return request["physicalClick"] is JsonObject permit && (ReadIntent(tool, permit) switch
            {
                CoordinateLeft coordinate => JsonNode.DeepEquals(Completed(coordinate.Point), data),
                AnnotatedLeft annotation => JsonNode.DeepEquals(Completed(annotation.Mark.Bounds.Center), data),
                _ => false,
            });
        if (tool == DragTool) return IsDragReport(request, data);
        if (request["gestureSelector"] is not JsonObject args || ReadIntent(tool, args) is not ElementGesture gesture) return false;
        var (x, y) = gesture.Cache?.Bounds.CacheCenter ?? default;
        return JsonNode.DeepEquals(Completed(gesture, new PhysicalClick(x, y)), data);
    }

    internal static JsonObject Dispatch(uint count, Func<bool> admit, Func<uint> batch, Func<bool> release, Func<JsonObject> complete) =>
        NativeOwnedPointer.DispatchBatch(count, admit, batch, release, complete);

    private static JsonObject Failed(string reason) => new() { ["status"] = "failed", ["message"] = reason };

    internal static JsonObject RestorePermission(JsonObject window, JsonNode click) => new()
    {
        ["operation"] = "prepare_click_restore", ["window"] = window.DeepClone(), ["physicalClick"] = click.DeepClone(),
    };

    internal static int ExchangeMinimized(CoordinateLeft click, nint hwnd, int pid, JsonObject window,
        Func<bool> sameWindow, Func<bool> isMinimized, Func<bool> restore, Func<bool> prepareActivation,
        Func<bool> connected, Action<JsonObject> send, Func<JsonObject?> read,
        Func<Func<bool>, Action<JsonObject>, int> clickRestored)
    {
        int Fail(string reason) { send(Failed(reason)); return 0; }
        bool OnMonitor() => MonitorFromPoint(click.Point, 0) != 0;
        var oldDpi = SetThreadDpiAwarenessContext(new nint(-4));
        if (oldDpi == 0) return Fail(Refused);
        try
        {
            var earlier = GetForegroundWindow();
            using var prior = click.Stealth ? NativeForeground.PinnedForeground.TryCapture() : null;
            bool EarlierCurrent() => GetForegroundWindow() == earlier &&
                (!click.Stealth || prior?.IsCurrentForeground(earlier) == true);
            bool CanRestore() => connected() && sameWindow() && isMinimized() && OnMonitor() &&
                GetAsyncKeyState(1) >= 0 && EarlierCurrent();
            if (earlier == 0 || earlier == hwnd || !CanRestore()) return Fail(Refused);
            var permit = Permit(click.Point, click.Stealth);
            send(new JsonObject { ["status"] = RestoreRequired, ["window"] = window.DeepClone(), ["physicalClick"] = permit });
            if (!JsonNode.DeepEquals(read(), RestorePermission(window, permit))) return 1;
            if (!CanRestore() || !prepareActivation() || !CanRestore()) return Fail(Refused);
            if (!restore()) return Fail("Windows did not accept the original window restore request.");

            // Once the target takes foreground, a subsequent change is not ours to override.
            var sawTarget = false;
            var foregroundLost = false;
            bool ForegroundCurrent()
            {
                if (foregroundLost) return false;
                if (GetForegroundWindow() == hwnd) return sawTarget = true;
                if (!sawTarget && EarlierCurrent()) return true;
                foregroundLost = true;
                return false;
            }
            var cleanupAttempted = false;
            bool ConfirmPrior()
            {
                if (prior is null) return true;
                cleanupAttempted = true;
                if (prior.IsCurrentForeground(earlier)) return true;
                bool TargetCurrent() => !foregroundLost && sameWindow() && !isMinimized();
                prior.RestoreFlashFrom(hwnd, pid, TargetCurrent, (destination, current) =>
                    NativeForeground.Activate(destination, hwnd, attach: true, () => TargetCurrent() && current()));
                return prior.IsCurrentForeground(earlier);
            }
            void Finish(JsonObject reply)
            {
                if ((string?)reply["status"] == "ready") { send(reply); return; }
                var foregroundConfirmed = prior is not null ? ConfirmPrior() : NativeForeground.IsInForeground(hwnd, pid);
                send(!foregroundConfirmed && (string?)reply["status"] == "complete"
                    ? new JsonObject { ["status"] = "unknown", ["message"] = prior is null ? TargetForegroundUnconfirmed : PriorForegroundUnconfirmed }
                    : reply);
            }
            try
            {
                bool RestoreCurrent() => connected() && sameWindow() && OnMonitor() && ForegroundCurrent();
                var settle = Stopwatch.StartNew();
                while (RestoreCurrent() && isMinimized() && settle.ElapsedMilliseconds < 750) Thread.Sleep(15);
                if (!RestoreCurrent() || isMinimized())
                {
                    Finish(Failed("The original window did not confirm restoration; no click was dispatched."));
                    return 0;
                }
                return clickRestored(ForegroundCurrent, Finish);
            }
            finally
            {
                if (!cleanupAttempted) _ = ConfirmPrior();
            }
        }
        finally { _ = SetThreadDpiAwarenessContext(oldDpi); }
    }

    internal static int Exchange(Intent intent, Func<string?, CachePin?, PinnedElement?> pinElement,
        Func<AnnotatedLeft, PinnedElement?> pinAnnotation, nint hwnd, int pid, JsonObject window,
        Func<bool> holds, Func<bool> prepareActivation, Action<JsonObject> send, Func<JsonObject?> readCommit, Func<bool> connected,
        Func<bool>? restoredForeground = null)
    {
        int Fail(string reason) { send(Failed(reason)); return 0; }
        var oldDpi = SetThreadDpiAwarenessContext(new nint(-4));
        if (oldDpi == 0) return Fail("Physical screen coordinates could not be established; no pointer input was dispatched.");
        try
        {
            if (intent is Drag drag) return ExchangeDrag(drag, pinElement, hwnd, pid, window, holds, prepareActivation, send, readCommit, connected);
            var gesture = intent as ElementGesture;
            var annotation = intent as AnnotatedLeft;
            var pinned = gesture is null ? null : pinElement(null, gesture.Cache);
            if (gesture is not null && pinned is null) return 0;
            var point = intent switch
            {
                CoordinateLeft coordinate => coordinate.Point,
                AnnotatedLeft marked => marked.Mark.Bounds.Center,
                _ => pinned!.Point,
            };
            var stealth = intent is CoordinateLeft { Stealth: true } or AnnotatedLeft { Stealth: true };
            nint Hit() => OwnedHit(hwnd, pid, point);
            if (MonitorFromPoint(point, 0) == 0 || !holds() || !GetWindowRect(hwnd, out var bounds))
                return Fail("The physical point does not identify a visible receiver in the original window.");
            bool PointUncovered() => Uncovered(hwnd, point);
            var receiver = Hit();
            if (receiver == 0 || !bounds.Contains(point) || !PointUncovered())
                return Fail("The physical point does not identify a visible receiver in the original window.");
            if (annotation is not null)
            {
                if (annotation.Mark.WindowBounds != bounds)
                    return Fail("The annotated mark or its receiver changed; no click was dispatched.");
                pinned = pinAnnotation(annotation);
                if (pinned is null) return 0;
                if (!pinned.StillReceives())
                    return Fail("The annotated mark or its receiver changed; no click was dispatched.");
            }
            if (gesture is not null && !pinned!.StillReceives())
                return Fail("The physical point does not identify a visible receiver in the original window.");
            var tool = gesture is null ? (annotation is null ? Tool : AnnotatedTool) : gesture.Kind == Gesture.Right ? RightTool : DoubleTool;
            var key = PreparedKey(tool);
            var permit = annotation?.Wire ?? (gesture is null ? Permit(point, stealth) : new JsonObject
            {
                ["tool"] = tool, ["x"] = point.X, ["y"] = point.Y, ["receiver"] = (long)receiver,
                ["elementRuntimeId"] = JsonSerializer.SerializeToNode(pinned!.RuntimeId),
            });
            send(new JsonObject { ["status"] = "ready", ["window"] = window.DeepClone(), [key] = permit.DeepClone() });
            if (readCommit() is not { Count: 3 } commit || (string?)commit["operation"] != "commit_window_state" ||
                !JsonNode.DeepEquals(commit["window"], window) || !JsonNode.DeepEquals(commit[key], permit)) return 1;

            bool ButtonsFree() => GetAsyncKeyState(1) >= 0 && (gesture is null || GetAsyncKeyState(2) >= 0);
            bool BeforeInput() => connected() && holds() && pinned?.StillReceives() != false &&
                GetWindowRect(hwnd, out var live) && live == bounds && PointUncovered() && Hit() == receiver && ButtonsFree() &&
                (restoredForeground is null || MonitorFromPoint(point, 0) != 0 && restoredForeground());
            if (!BeforeInput()) return Fail(Refused);
            var foreground = GetForegroundWindow();
            bool flash = stealth && (foreground != hwnd || restoredForeground is not null);
            using var prior = flash && restoredForeground is null ? NativeForeground.PinnedForeground.TryCapture() : null;
            if (flash && restoredForeground is null && (prior is null || !prior.IsCurrentForeground(foreground)))
                return Fail("The previous foreground window could not be pinned; no click was dispatched.");
            var requested = false;
            JsonObject Apply()
            {
                if (foreground != hwnd)
                {
                    if (!prepareActivation() || !BeforeInput() || GetForegroundWindow() != foreground ||
                        prior is not null && !prior.IsCurrentForeground(foreground)) return Failed(Refused);
                    requested = NativeForeground.Activate(hwnd, foreground, attach: !stealth, () =>
                        GetForegroundWindow() == foreground && GetWindowThreadProcessId(hwnd, out var owner) != 0 && owner == (uint)pid && connected() &&
                        restoredForeground?.Invoke() != false);
                    if (!requested) return Failed(Refused);
                    var settle = Stopwatch.StartNew();
                    while (GetForegroundWindow() != hwnd && BeforeInput() && settle.ElapsedMilliseconds < 750)
                        Thread.Sleep(10);
                }
                bool InFront() => GetForegroundWindow() == hwnd && GetWindowThreadProcessId(hwnd, out var owned) != 0 && owned == (uint)pid;
                if (!BeforeInput() || !InFront() || !SetPhysicalCursorPos(point.X, point.Y)) return Failed(Refused);
                var down = gesture?.Kind == Gesture.Right ? RightDown : LeftDown;
                var up = gesture?.Kind == Gesture.Right ? RightUp : LeftUp;
                MouseInput[] input = gesture?.Kind == Gesture.Double
                    ? [Packet(down), Packet(up), Packet(down), Packet(up)] : [Packet(down), Packet(up)];
                var count = (uint)input.Length;
                var size = Marshal.SizeOf<MouseInput>();
                return Dispatch(count, () =>
                {
                    if (!BeforeInput()) return false;
                    var gui = new GuiThreadInfo { Size = (uint)Marshal.SizeOf<GuiThreadInfo>() };
                    // Foreground alone does not rule out mouse capture or a system menu.
                    return GetGUIThreadInfo(0, ref gui) && gui.Capture == 0 && (gui.Flags & 0x1e) == 0 &&
                        GetPhysicalCursorPos(out var current) && current == point && Hit() == receiver && InFront() &&
                        ButtonsFree() && connected();
                }, () => SendInput(count, input, size), () => SendInput(1, [Packet(up)], size) == 1,
                    () => gesture is null ? Completed(point) : Completed(gesture, point));
            }
            JsonObject result;
            try
            {
                result = Apply();
                // Let the queued batch settle before voluntarily changing foreground. This is not a delivery receipt.
                if (flash && (string?)result["status"] is "complete" or "unknown") Thread.Sleep(30);
            }
            finally
            {
                if (requested && prior is not null)
                    prior.RestoreFlashFrom(hwnd, pid, holds, (destination, current) => NativeForeground.Activate(destination, hwnd, attach: true, current));
            }
            send(result);
            return 0;
        }
        finally { _ = SetThreadDpiAwarenessContext(oldDpi); }
    }

    private static nint OwnedHit(nint hwnd, int pid, PhysicalClick point) => NativeOwnedPointer.OwnedHit(hwnd, pid, new(point.X, point.Y));

    private static bool Uncovered(nint hwnd, PhysicalClick point) => NativeOwnedPointer.Uncovered(hwnd, new(point.X, point.Y));

    private static MouseInput Packet(uint flags) => new() { Packet = new() { Flags = flags, ExtraInfo = InputSignature.RunnerInputSignature } };


}
