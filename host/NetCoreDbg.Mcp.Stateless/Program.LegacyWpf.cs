using System.Diagnostics;
using System.Globalization;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using FlaUIBridge.Commands;
using ModelContextProtocol.Protocol;
using NetCoreDbg.Mcp.Stateless.DebugAdapter;
using NetCoreDbg.Mcp.Stateless.NativeScene;
using NetCoreDbg.Mcp.Stateless.NativeUi;

namespace NetCoreDbg.Mcp.Stateless;

internal static partial class Program
{
    private static bool IsLegacySnapshotTool(string name) => name is "ui_snapshot" or "ui_diff";

    private static bool IsLegacyEventTool(string name) => name is
        "ui_events" or "ui_monitor_start" or "ui_monitor_poll" or "ui_monitor_wait" or "ui_monitor_events";

    private sealed partial class DebugSessionRegistry
    {
        private const string AnnotationMissing = "No annotation data. Call ui_take_annotated_screenshot first.";
        private const string DragCacheMissing = "Drag endpoints are not verified. For AutomationIds, refresh the selected window tree first.";
        private LegacyWpfScope? _legacyWpfScope;

        private NativeHeldModifiers.Failure? RetireLegacyWpfScope() => RetireLegacyWpfScope(out _);

        private NativeHeldModifiers.Failure? RetireLegacyWpfScope(out string? warning, bool force = false) =>
            RetireLegacyWpfScopeCore(out warning, force);

        private NativeHeldModifiers.Failure? RetireLegacyWpfScopeCore(out string? warning, bool force = false, bool terminalScopedOnly = false)
        {
            NativeHeldModifiers.Retirement retirement;
            LegacyWpfScope? retiring;
            lock (_lifetimeGate)
            {
                warning = null;
                if (terminalScopedOnly && _heldModifierLease is not null)
                    return new("Held modifier ownership must settle before foreign scoped custody can retire.", true);
                var scoped = RetireScopedKeysUnderLifetimeGate(terminalScopedOnly);
                warning = scoped.Warning;
                if (scoped.Blocker is not null && !force) return scoped.Blocker;
                retirement = terminalScopedOnly ? default : scoped.Blocker is not null ? scoped : DrainHeldModifiersUnderLifetimeGate();
                warning = warning is null ? retirement.Warning : retirement.Warning is null ? warning : warning + " " + retirement.Warning;
                if (retirement.Blocker is not null && !force) return retirement.Blocker;
                retiring = Interlocked.Exchange(ref _legacyWpfScope, null);
            }
            retiring?.Retire();
            if (warning is not null)
            {
                try { Console.Error.WriteLine(warning); }
                catch (IOException) { }
            }
            return retirement.Blocker;
        }

        private NativeHeldModifiers.Failure? GetLegacyWpfScope(string id, string? owner, out LegacyWpfScope scope)
        {
            if (_legacyWpfScope is { } existing && existing.SessionId == id && existing.Owner == owner)
            {
                scope = existing;
                return null;
            }
            if (RetireLegacyWpfScope() is { } blocked)
            {
                scope = null!;
                return blocked;
            }
            Volatile.Write(ref _legacyWpfScope, scope = new LegacyWpfScope(id, owner));
            return null;
        }

        private sealed class LegacyWpfScope(string sessionId, string? owner)
        {
            internal string SessionId { get; } = sessionId;
            internal string? Owner { get; } = owner;
            private readonly CancellationTokenSource _retired = new();
            private int _exclusiveOperation;
            internal CancellationToken Retirement => _retired.Token;
            internal SemaphoreSlim WindowSample { get; } = new(1, 1);

            internal bool TryEnter() => Interlocked.CompareExchange(ref _exclusiveOperation, 1, 0) == 0;

            internal void Exit() => Volatile.Write(ref _exclusiveOperation, 0);

            internal void Retire()
            {
                _retired.Cancel();
                InvalidateAnnotation();
                Snapshots.Dispose();
            }
            internal JsonObject? Window;
            internal JsonObject? Selection;
            internal JsonObject? NamedObservation;
            internal int[]? ObservedElement;
            internal bool FindRequested;
            internal JsonObject? TextWindow;
            internal bool WindowExplicitlySelected;
            internal (JsonObject Window, JsonObject Entries)? GestureCache;
            internal NativeSceneSessionBinding.InitialStateRoot? InitialStateWindow;
            private readonly object _annotationGate = new();
            private long _annotationGeneration;
            private NetCoreDbgSession? _annotationSession;
            internal long NextAnnotationGeneration => _annotationGeneration + 1;
            internal volatile PublishedAnnotation? LatestAnnotation;

            internal sealed record PublishedAnnotation(long Generation, WindowAnnotation Frame);

            private void ClearAnnotation()
            {
                if (_annotationSession is { } session)
                    session.NativeUiInvokeAuthorityRevoked -= OnAnnotationAuthorityRevoked;
                _annotationSession = null;
                LatestAnnotation = null;
            }

            private void OnAnnotationAuthorityRevoked(NetCoreDbgSession _) => InvalidateAnnotation();

            internal void InvalidateAnnotation()
            {
                lock (_annotationGate) ClearAnnotation();
            }

            internal bool TryPublishAnnotation(long generation, WindowAnnotation annotation, NetCoreDbgSession session, Func<bool> current)
            {
                lock (_annotationGate)
                {
                    if (Retirement.IsCancellationRequested) return false;
                    _annotationSession = session;
                    session.NativeUiInvokeAuthorityRevoked += OnAnnotationAuthorityRevoked;
                    if (!current())
                    {
                        ClearAnnotation();
                        return false;
                    }
                    LatestAnnotation = new PublishedAnnotation(generation, annotation);
                    _annotationGeneration = generation;
                    return true;
                }
            }
            internal NativeUi.LegacyUiSnapshotStore Snapshots { get; } = new();
            internal NativeUi.LegacyUiEventBufferStore Events { get; } = new();
        }

        private static bool IsLegacyDiscoveryTool(string name) => name == "ui_wait_for" || FlaUIBridge.Commands.NativeUiReadContract.Supports(name);

        private static CallToolResult WindowStateReply(string state, JsonObject? data, string? error = null)
        {
            var actions = state == "stopped" ? LegacyActions(state) : ReleasedActions(state);
            return data is not null ? Result(new { state, next_actions = actions, message = LegacyStateMessage(state), data }, false) :
                Result(new { error, state, next_actions = actions, message = $"Error: {error}. Try one of the suggested next_actions." }, false);
        }

        private static bool IsWindowStateTool(string name) => name is "ui_maximize_window" or "ui_minimize_window" or "ui_restore_window" or
            "ui_move_window" or "ui_resize_window" or "ui_close_window";

        private static bool ReadWindowTransform(string name, Dictionary<string, JsonElement> args, out (int First, int Second) geometry)
        {
            geometry = default;
            var move = name == "ui_move_window";
            if (!args.TryGetValue(move ? "x" : "width", out var a) || !JsonIntegerInput.TryRead(a, out var first) || first is < int.MinValue or > int.MaxValue ||
                !args.TryGetValue(move ? "y" : "height", out var b) || !JsonIntegerInput.TryRead(b, out var second) || second is < int.MinValue or > int.MaxValue) return false;
            geometry = ((int)first, (int)second);
            return true;
        }

        private static CallToolResult? InvalidResize(string name, Dictionary<string, JsonElement> args, string state)
        {
            if (name != "ui_resize_window" || !ReadWindowTransform(name, args, out var g)) return null;
            if (g.First <= 0) return WindowStateReply(state, null, $"width must be positive, got {g.First}");
            return g.Second <= 0 ? WindowStateReply(state, null, $"height must be positive, got {g.Second}") : null;
        }

        private static bool IsLegacyWpfTool(string name) =>
            IsLegacyDiscoveryTool(name) || IsLegacyActionTool(name) || IsLegacySnapshotTool(name) || IsLegacyEventTool(name) ||
            IsWindowStateTool(name) || name is FlaUIBridge.Commands.NativeUiGridContract.ToolGrid or
                "ui_text" or "ui_clipboard_read" or "ui_clipboard_write" or
                "ui_invoke" or "ui_take_screenshot" or "ui_take_annotated_screenshot" or "ui_set_focus" or
                "ui_bring_to_front" or "ui_hover" or "ui_send_system_event" or "ui_click" or
                NativeProviderScroll.Tool or NativeKeySequence.Tool || NativePhysicalClick.IsTool(name) || NativeTextKeys.IsTool(name) ||
            NativeHeldModifiers.IsTool(name);

        private static string ThemeMode(Dictionary<string, JsonElement> args) =>
            args.TryGetValue("mode", out var raw) ? raw.GetString()!.Trim().ToLowerInvariant() : "toggle";

        private static CallToolResult? ThemeInputError(Dictionary<string, JsonElement> args, string state)
        {
            if (args["event"].GetString()!.Trim().ToLowerInvariant() != "theme_change")
                return WindowStateReply(state, null, "Unsupported event. Supported events: theme_change");
            return ThemeMode(args) is "toggle" or "light" or "dark" ? null :
                WindowStateReply(state, null, "Unsupported mode. Supported modes: toggle, light, dark");
        }

        private static bool ValidLegacyWpfArguments(string name, Dictionary<string, JsonElement> args)
        {
            if (name == "ui_send_system_event")
                return args.ContainsKey("event") && args.All(p => p.Key is "event" or "mode" && p.Value.ValueKind == JsonValueKind.String);
            if (name == NativeKeySequence.Tool) return NativeKeySequence.HasPublicShape(args);
            if (NativeHeldModifiers.IsTool(name)) return NativeHeldModifiers.HasPublicShape(name, args);
            if (NativeTextKeys.IsTool(name)) return NativeTextKeys.HasPublicShape(name, args);
            if (name == NativePhysicalClick.Tool) return NativePhysicalClick.TryReadArguments(args, out _);
            if (name == NativePhysicalClick.DragTool) return NativePhysicalClick.ValidDragArguments(args);
            if (name == NativePhysicalClick.AnnotatedTool) return NativePhysicalClick.TryReadAnnotatedArguments(args, out _, out _);
            if (name == NativeProviderScroll.Tool) return NativeProviderScroll.TryReadArguments(args, out _);
            if (name == "ui_clipboard_read") return args.Count == 0;
            if (name == "ui_clipboard_write") return args.Count == 1 && args.TryGetValue("text", out var clipboard) && clipboard.ValueKind == JsonValueKind.String;
            if (name == "ui_text") return args.ContainsKey("action") && ValidTextArguments(args);
            if (name == FlaUIBridge.Commands.NativeUiGridContract.ToolGrid) return ValidLegacyGridArguments(args);
            if (name == "ui_bring_to_front") return args.Count == 0;
            if (name == "ui_hover") return args.All(pair => pair.Key switch
            {
                "automation_id" or "name" or "control_type" or "root_id" or "xpath" => pair.Value.ValueKind is JsonValueKind.String or JsonValueKind.Null,
                "timeout_ms" => JsonIntegerInput.TryRead(pair.Value, out _),
                _ => false,
            });
            if (name is "ui_set_focus" or "ui_click" || NativePhysicalClick.IsGesture(name)) return args.All(p => p.Key is ("automation_id" or "name" or "control_type" or "root_id" or "xpath") &&
                p.Value.ValueKind is JsonValueKind.String or JsonValueKind.Null);
            if (IsWindowStateTool(name))
            {
                var titled = args.TryGetValue("window_title", out var title);
                if (titled && title.ValueKind is not (JsonValueKind.String or JsonValueKind.Null)) return false;
                return name is "ui_move_window" or "ui_resize_window" ? args.Count == (titled ? 3 : 2) && ReadWindowTransform(name, args, out _) : args.Count == (titled ? 1 : 0);
            }
            if (IsLegacyActionTool(name))
                return ValidLegacyActionArguments(name, args);
            if (name == "ui_invoke")
                return FlaUIBridge.Commands.NativeUiActionContract.TryReadSelector(FlaUIBridge.Commands.UiActionKind.Invoke,
                    JsonSerializer.SerializeToNode(args)!.AsObject(), out _);
            if (name == "ui_take_annotated_screenshot") return TryReadLegacyAnnotation(args, out _);
            if (name == "ui_take_screenshot")
                return TryReadLegacyScreenshot(args, out _);
            if (name == "ui_diff")
                return args.Count == 3 && args.TryGetValue("before", out var before) && before.ValueKind == JsonValueKind.String &&
                    args.TryGetValue("after", out var after) && after.ValueKind == JsonValueKind.String &&
                    args.TryGetValue("fields", out var diffFields) && IsLegacyUiFields(diffFields);
            if (name == "ui_snapshot")
                return args.TryGetValue("snapshot", out var snapshot) && snapshot.ValueKind == JsonValueKind.String &&
                    args.TryGetValue("fields", out var snapshotFields) && IsLegacyUiFields(snapshotFields) &&
                    args.All(pair => pair.Key switch
                    {
                        "snapshot" => true,
                        "fields" => IsLegacyUiFields(pair.Value),
                        "automation_id" or "control_type" or "name" or "root_id" or "xpath" =>
                            pair.Value.ValueKind is JsonValueKind.String or JsonValueKind.Null,
                        "max_results" => JsonIntegerInput.TryRead(pair.Value, out _),
                        _ => false,
                    });
            if (name == "ui_query" && !args.ContainsKey("fields")) return false;
            if (name is FlaUIBridge.Commands.NativeUiPropertyContract.ToolProperty or
                FlaUIBridge.Commands.NativeUiPropertyContract.ToolText)
                return ValidReadArguments(name, args);
            if (name == FlaUIBridge.Commands.NativeUiSelectionContract.ToolSelectedItem)
                return ValidSelectedItemArguments(args);
            if (IsLegacyEventTool(name)) return ValidLegacyEventArguments(name, args);
            if (name == "ui_get_focused_element") return args.Count == 0;
            if (name == "ui_focus" && (!args.TryGetValue("action", out var action) ||
                action.ValueKind != JsonValueKind.String)) return false;
            return args.All(pair => pair.Key switch
            {
                "action" => name == "ui_focus" && pair.Value.ValueKind == JsonValueKind.String,
                "name" or "automation_id" => name != "ui_get_window_tree" && pair.Value.ValueKind is JsonValueKind.String or JsonValueKind.Null,
                "root_id" or "control_type" or "xpath" => name is ("ui_find_element" or "ui_query" or "ui_wait_for" or "ui_focus") &&
                    pair.Value.ValueKind is JsonValueKind.String or JsonValueKind.Null,
                "max_depth" or "max_children" => name == "ui_get_window_tree" && JsonIntegerInput.TryRead(pair.Value, out _),
                "max_results" => name == "ui_query" && JsonIntegerInput.TryRead(pair.Value, out _),
                "fields" => name == "ui_query" && IsLegacyUiFields(pair.Value),
                "timeout" => name == "ui_wait_for" && pair.Value.ValueKind == JsonValueKind.Number &&
                    pair.Value.TryGetDouble(out var timeout) && double.IsFinite(timeout),
                _ => false,
            });
        }

        /// <summary>
        /// The released argument surface of the two read tools. <c>ui_property</c> takes
        /// the read action and a property name; <c>ui_read_text</c> takes only the
        /// selector, so a <c>control_type</c> it does not publish is refused here rather
        /// than silently dropped.
        /// </summary>
        private static bool ValidReadArguments(string name, Dictionary<string, JsonElement> args)
        {
            foreach (var (key, value) in args)
            {
                if (!FlaUIBridge.Commands.NativeUiPropertyContract.Publishes(name, key) ||
                    value.ValueKind is not (JsonValueKind.String or JsonValueKind.Null))
                    return false;
            }

            return name != FlaUIBridge.Commands.NativeUiPropertyContract.ToolProperty ||
                args.TryGetValue("action", out var action) && action.ValueKind == JsonValueKind.String;
        }

        /// <summary>
        /// The released <c>ui_get_selected_item</c> surface: an AutomationId, an optional
        /// scoping root and an optional XPath. It takes no <c>name</c> and no
        /// <c>control_type</c>, so those are refused here rather than dropped.
        /// </summary>
        private static bool ValidSelectedItemArguments(Dictionary<string, JsonElement> args)
        {
            foreach (var (key, value) in args)
            {
                if (!FlaUIBridge.Commands.NativeUiSelectionContract.Publishes(key) ||
                    value.ValueKind is not (JsonValueKind.String or JsonValueKind.Null))
                    return false;
            }

            return args.TryGetValue("automation_id", out var automationId) &&
                automationId.ValueKind == JsonValueKind.String &&
                !string.IsNullOrEmpty(automationId.GetString());
        }

        private static bool IsLegacyUiFields(JsonElement value) => value.ValueKind == JsonValueKind.Array &&
            value.EnumerateArray().All(static item => item.ValueKind == JsonValueKind.String);

        /// <summary>
        /// The released argument shapes: a selector subset, an optional string-or-null field
        /// list, an integer page size, and for the two monitor readers just an integer cursor.
        /// </summary>
        private static bool ValidLegacyEventArguments(string name, Dictionary<string, JsonElement> args)
        {
            var identifier = name == "ui_events" ? "buffer_id" : "monitor_id";
            if (!args.TryGetValue(identifier, out var id) || id.ValueKind != JsonValueKind.String) return false;
            if (name == "ui_events" && (!args.TryGetValue("action", out var action) || action.ValueKind != JsonValueKind.String)) return false;
            return args.All(pair => pair.Key == identifier || pair.Key switch
            {
                "action" => name == "ui_events" && pair.Value.ValueKind == JsonValueKind.String,
                "after_cursor" => name is ("ui_monitor_poll" or "ui_monitor_events" or "ui_monitor_wait") && JsonIntegerInput.TryRead(pair.Value, out _),
                "timeout_ms" or "poll_interval_ms" => name == "ui_monitor_wait" && JsonIntegerInput.TryRead(pair.Value, out _),
                "fields" => name is ("ui_events" or "ui_monitor_start") && (pair.Value.ValueKind == JsonValueKind.Null || IsLegacyUiFields(pair.Value)),
                "automation_id" or "control_type" or "name" or "root_id" or "xpath" => name is ("ui_events" or "ui_monitor_start") &&
                    pair.Value.ValueKind is (JsonValueKind.String or JsonValueKind.Null),
                "max_events" => name is ("ui_events" or "ui_monitor_start") && JsonIntegerInput.TryRead(pair.Value, out _),
                _ => false,
            });
        }

        private static bool TryReadLegacyAnnotation(Dictionary<string, JsonElement> args, out ScreenshotOptions options)
        {
            options = default;
            if (!args.Keys.All(key => key is "max_depth" or "interactive_only" or "max_width" or "format" or "compact") ||
                !TryReadScreenshotEncodingAndWidth(args, out var encoding, out var width))
                return false;
            var depth = 3;
            if (args.TryGetValue("max_depth", out var maxDepth))
            {
                if (!JsonIntegerInput.TryRead(maxDepth, out var exact) || exact is < 0 or > 32) return false;
                depth = (int)exact;
            }

            bool ReadFlag(string name, out bool value)
            {
                value = true;
                if (!args.TryGetValue(name, out var flag)) return true;
                if (flag.ValueKind is not (JsonValueKind.True or JsonValueKind.False)) return false;
                value = flag.GetBoolean();
                return true;
            }

            if (!ReadFlag("interactive_only", out var interactiveOnly) || !ReadFlag("compact", out var compact)) return false;
            options = new(width, encoding, false, null, null, ScreenshotRoute.PrintWindow)
            {
                Annotation = new ScreenshotAnnotationOptions(depth, interactiveOnly, compact),
            };
            return true;
        }

        private static bool TryReadScreenshotEncodingAndWidth(Dictionary<string, JsonElement> args,
            out ScreenshotEncoding encoding, out int width)
        {
            width = ObservedWindowScreenshot.DefaultWidth;
            encoding = ScreenshotEncoding.Webp;
            if (args.TryGetValue("format", out var format))
            {
                if (format.ValueKind != JsonValueKind.String) return false;
                encoding = format.GetString() switch
                {
                    "png" => ScreenshotEncoding.Png,
                    "jpeg" => ScreenshotEncoding.Jpeg,
                    _ => ScreenshotEncoding.Webp,
                };
            }
            if (args.TryGetValue("max_width", out var raw))
            {
                if (!JsonIntegerInput.TryRead(raw, out var exact) || exact < 1) return false;
                width = (int)Math.Min(exact, ObservedWindowScreenshot.MaximumWidth);
            }
            return true;
        }

        private static bool TryReadLegacyScreenshot(Dictionary<string, JsonElement> args, out ScreenshotOptions options)
        {
            options = default;
            var evidence = false;
            if (!args.Keys.All(key => key is "format" or "max_width" or "evidence" or "crop_x" or "crop_y" or "crop_width" or "crop_height" or
                "expected_hwnd" or "expected_physical_width" or "expected_physical_height" or "compositor_fallback") ||
                !TryReadScreenshotEncodingAndWidth(args, out var encoding, out var width))
                return false;
            if (args.TryGetValue("evidence", out var evidenceValue))
            {
                if (evidenceValue.ValueKind is not (JsonValueKind.True or JsonValueKind.False)) return false;
                evidence = evidenceValue.GetBoolean();
            }
            var route = ScreenshotRoute.PrintWindow;
            if (args.TryGetValue("compositor_fallback", out var fallback))
            {
                if (fallback.ValueKind is not (JsonValueKind.True or JsonValueKind.False)) return false;
                if (fallback.GetBoolean())
                {
                    if (!evidence) return false;
                    route = ScreenshotRoute.CompositorFallback;
                }
            }

            bool ReadCropValue(string key, int minimum, out int? value)
            {
                value = null;
                if (!args.TryGetValue(key, out var node) || node.ValueKind == JsonValueKind.Null) return true;
                if (!JsonIntegerInput.TryRead(node, out var exact) || exact < minimum || exact > int.MaxValue) return false;
                value = (int)exact;
                return true;
            }

            if (!ReadCropValue("crop_x", 0, out var x) || !ReadCropValue("crop_y", 0, out var y) ||
                !ReadCropValue("crop_width", 1, out var cropWidth) || !ReadCropValue("crop_height", 1, out var cropHeight))
                return false;
            ScreenshotCrop? crop = null;
            if (x.HasValue || y.HasValue || cropWidth.HasValue || cropHeight.HasValue)
            {
                if (!evidence || x is not { } left || y is not { } top || cropWidth is not { } w || cropHeight is not { } ht)
                    return false;
                crop = new ScreenshotCrop(left, top, w, ht);
            }
            bool ReadTargetValue(string key, out long? value)
            {
                value = null;
                if (!args.TryGetValue(key, out var node) || node.ValueKind == JsonValueKind.Null) return true;
                if (node.ValueKind != JsonValueKind.Number || !node.TryGetInt64(out var exact)) return false;
                value = exact;
                return true;
            }

            if (!ReadTargetValue("expected_hwnd", out var expectedHwnd) ||
                !ReadTargetValue("expected_physical_width", out var expectedWidth) ||
                !ReadTargetValue("expected_physical_height", out var expectedHeight))
                return false;
            ScreenshotPhysicalTarget? target = null;
            if (expectedHwnd.HasValue || expectedWidth.HasValue || expectedHeight.HasValue)
            {
                if (!evidence || expectedHwnd is not { } hwnd || hwnd == 0 ||
                    expectedWidth is not { } physicalWidth || physicalWidth <= 0 ||
                    expectedHeight is not { } physicalHeight || physicalHeight <= 0)
                    return false;
                target = new ScreenshotPhysicalTarget(hwnd, physicalWidth, physicalHeight);
            }
            options = new ScreenshotOptions(width, encoding, evidence, crop, target, route);
            return true;
        }

        /// <summary>
        /// Released order before any window work: unknown fields first, then the duplicate
        /// name, then a missing snapshot for a diff. Nothing here reads the bound window.
        /// </summary>
        private static JsonObject? LegacySnapshotRefusalData(string name, string? requested, JsonObject arguments,
            NativeUi.LegacyUiSnapshotStore snapshots)
        {
            if (FlaUIBridge.Commands.LegacyQueryProjection.InvalidFields(arguments) is { } invalid)
                return invalid;
            if (name == "ui_snapshot")
                return snapshots.Contains(requested!)
                    ? NativeUi.LegacyUiSnapshotProjection.Duplicate(requested!, snapshots)
                    : null;

            var before = arguments["before"]!.GetValue<string>();
            var after = arguments["after"]!.GetValue<string>();
            return snapshots.Contains(before) && snapshots.Contains(after)
                ? null
                : NativeUi.LegacyUiSnapshotProjection.Missing(before, after, snapshots);
        }

        private static CallToolResult? LegacySnapshotInputResult(string name, string? requested, JsonObject arguments,
            string state, NativeUi.LegacyUiSnapshotStore snapshots) =>
            LegacySnapshotRefusalData(name, requested, arguments, snapshots) is { } refusal
                ? LegacyResponse(refusal, state)
                : null;

        /// <summary>The released request object, with the page limit normalised like the discovery route.</summary>
        private static JsonObject LegacySnapshotArguments(Dictionary<string, JsonElement> args)
        {
            var arguments = JsonSerializer.SerializeToNode(args)!.AsObject();
            foreach (var (key, value) in args)
                if (key is ("automation_id" or "name" or "control_type" or "root_id" or "xpath") &&
                    (value.ValueKind == JsonValueKind.Null || value.ValueKind == JsonValueKind.String && value.ValueEquals("")))
                    arguments.Remove(key);
            if (args.TryGetValue("max_results", out var raw) && JsonIntegerInput.TryRead(raw, out var integer))
                arguments["max_results"] = integer;
            return arguments;
        }

        /// <summary>
        /// One real <c>ui_query</c> observation, then a copy of its successful payload under the
        /// requested name. The name and the field list are settled before the bound window is read,
        /// and the published capture is re-checked against the same window authority.
        /// </summary>
        private static async Task<CallToolResult> CallLegacySnapshotAsync(JsonObject arguments, string state,
            LegacyWpfScope scope, NativeSceneSessionBinding binding, Func<bool> current, CancellationToken token)
        {
            var name = arguments["snapshot"]!.GetValue<string>();
            arguments.Remove("snapshot");
            if (LegacySnapshotInputResult("ui_snapshot", name, arguments, state, scope.Snapshots) is { } invalid)
                return invalid;
            var result = await binding.ObserveLegacySnapshotAsync(arguments, scope.Window, scope.InitialStateWindow, current, token)
                .ConfigureAwait(false);
            return PublishLegacySnapshot(name, arguments, state, scope, current, result);
        }

        private static CallToolResult PublishLegacySnapshot(string name, JsonObject arguments, string state,
            LegacyWpfScope scope, Func<bool> current, JsonObject result)
        {
            if (!current() || result["kind"]?.GetValue<string>() != "legacy_discovery")
                return LegacyError(result["message"]?.GetValue<string>() ?? "The selected window is no longer observable.", state);
            if (result["data"] is not JsonObject data)
                return LegacyError(result["error"]?.GetValue<string>() ?? "No observation was returned.", state);
            if (data["status"]?.GetValue<string>() != "PASS") return LegacyResponse(data, state);
            if (scope.Window is null) scope.Window = result["window"]!.DeepClone().AsObject();
            var snapshot = NativeUi.LegacyUiSnapshotProjection.Snapshot(data, name,
                NativeUi.LegacyUiSnapshotProjection.Selector(arguments));
            var bytes = JsonSerializer.SerializeToUtf8Bytes(snapshot);
            var saved = scope.Snapshots.Save(name, bytes, current);
            return saved switch
            {
                NativeUi.LegacyUiSnapshotSave.Saved => LegacyResponse(snapshot, state),
                NativeUi.LegacyUiSnapshotSave.Retired =>
                    LegacyError("The selected window changed before the snapshot was published.", state),
                NativeUi.LegacyUiSnapshotSave.CapacityExceeded =>
                    LegacyError("The snapshot store has reached its retention limit. Existing snapshots are unchanged.", state),
                NativeUi.LegacyUiSnapshotSave.Duplicate =>
                    LegacyResponse(NativeUi.LegacyUiSnapshotProjection.Duplicate(name, scope.Snapshots), state),
                _ => throw new InvalidOperationException("Unknown snapshot storage outcome."),
            };
        }

        private static CallToolResult LegacyUiDiff(JsonObject arguments, string state, NativeUi.LegacyUiSnapshotStore snapshots)
        {
            if (LegacySnapshotInputResult("ui_diff", null, arguments, state, snapshots) is { } refusal) return refusal;
            var before = arguments["before"]!.GetValue<string>();
            var after = arguments["after"]!.GetValue<string>();
            var left = snapshots.Get(before);
            var right = snapshots.Get(after);
            if (left is null || right is null)
                return LegacyResponse(NativeUi.LegacyUiSnapshotProjection.Missing(before, after, snapshots), state);
            // Each input already passed the UI capture bound. A diff can legitimately contain both entire values.
            return LegacyResponse(NativeUi.LegacyUiSnapshotProjection.Diff(left, right, before, after,
                NativeUi.LegacyUiSnapshotProjection.Fields(arguments)), state);
        }

        /// <summary>
        /// The captures this caller can see. A scope that belongs to another session or another
        /// owner is never read, and a retired session leaves no scope at all, so both snapshot
        /// tools answer from data alone and an empty store lists no available names.
        /// </summary>
        private static NativeUi.LegacyUiSnapshotStore SnapshotStoreFor(LegacyWpfScope? scope, string? sessionId, string? muxId) =>
            scope is not null && scope.SessionId == sessionId && scope.Owner == muxId
                ? scope.Snapshots
                : new NativeUi.LegacyUiSnapshotStore();

        /// <summary>Released buffer visibility: only the current session's own owner scope.</summary>
        private static NativeUi.LegacyUiEventBufferStore EventStoreFor(LegacyWpfScope? scope, string? sessionId, string? muxId) =>
            scope is not null && scope.SessionId == sessionId && scope.Owner == muxId
                ? scope.Events
                : new NativeUi.LegacyUiEventBufferStore();

        private NativeUi.LegacyUiEventBufferStore CurrentEventStore(string? muxId) =>
            EventStoreFor(Volatile.Read(ref _legacyWpfScope), _legacySessionId, muxId);

        /// <summary>
        /// Released event answers that never need a window: an unknown field list, an existing
        /// name, an unknown action, retained history, a stop, and any read or wait for a buffer
        /// that is not here. Null means the call needs a real observation.
        /// </summary>
        private static CallToolResult? LegacyEventInputResult(string name, JsonObject arguments, string state,
            NativeUi.LegacyUiEventBufferStore events)
        {
            if (name is "ui_events" or "ui_monitor_start")
            {
                if (LegacyEventFields(name, arguments) is { } invalid) return LegacyResponse(invalid, state);
                // Only a start claims the name; a read or stop of an existing buffer is decided
                // below, and the released stop removes it.
                var starting = name == "ui_monitor_start" || arguments["action"]!.GetValue<string>() == "start";
                var requested = arguments[name == "ui_events" ? "buffer_id" : "monitor_id"]!.GetValue<string>();
                if (starting && events.Contains(requested))
                    return LegacyResponse(NativeUi.LegacyUiEventBufferStore.Duplicate(requested), state);
                if (starting) return null;
            }

            if (LegacyEventWithoutWindow(name, arguments, state, events) is { } answered) return answered;

            var id = arguments[name == "ui_events" ? "buffer_id" : "monitor_id"]!.GetValue<string>();
            var known = events.Contains(id);
            if (name == "ui_monitor_wait")
            {
                var afterCursor = arguments["after_cursor"];
                if (!known) return LegacyResponse(events.Missing(id), state);
                // A wait answers at once when history already holds something above the cursor.
                if (events.MonitorEvents(id, afterCursor) is { } history && history["events"]!.AsArray().Count != 0)
                    return LegacyResponse(history, state);
                var timeout = Math.Max(0, LegacyEventInteger(arguments, "timeout_ms", 1000));
                return timeout == 0
                    ? LegacyResponse(NativeUi.LegacyUiEventBufferStore.WaitTimedOut(
                        events.MonitorEvents(id, afterCursor) ?? events.Missing(id)), state)
                    : null;
            }

            return known ? null : LegacyResponse(events.Missing(id, includeMonitorId: name != "ui_events"), state);
        }

        private NativeUi.LegacyUiSnapshotStore CurrentSnapshotStore(string? muxId) =>
            SnapshotStoreFor(Volatile.Read(ref _legacyWpfScope), _legacySessionId, muxId);

        /// <summary>
        /// The released field refusal for a buffer or monitor start, decided before any window
        /// is read. The requested list defaults to focus, selection and text.
        /// </summary>
        private static JsonObject? LegacyEventFields(string name, JsonObject arguments)
        {
            if (name != "ui_monitor_start" && !(name == "ui_events" && arguments["action"]?.GetValue<string>() == "start")) return null;
            var candidate = new JsonObject { ["fields"] = JsonSerializer.SerializeToNode(LegacyEventRequestedFields(arguments)) };
            return FlaUIBridge.Commands.LegacyQueryProjection.InvalidFields(candidate);
        }

        private static long LegacyEventInteger(JsonObject arguments, string key, long fallback) =>
            arguments[key] is not { } input ? fallback : JsonIntegerInput.TryRead(input, out var value) ? value
                : throw new InvalidDataException($"Invalid monitor integer: {key}.");

        private static int LegacyEventLimit(JsonObject arguments) => (int)Math.Clamp(
            LegacyEventInteger(arguments, "max_events", 20), 1, NativeUi.LegacyUiEventBufferStore.MaximumEvents);

        private static string[] LegacyEventRequestedFields(JsonObject arguments) =>
            arguments["fields"] is JsonArray { Count: > 0 } fields
                ? [.. fields.Select(static field => field?.GetValue<string>() ?? string.Empty)]
                : NativeUi.LegacyUiEventBufferStore.DefaultFields;

        /// <summary>The released start request: the selector, the requested fields and the page.</summary>
        private static JsonObject LegacyEventQuery(JsonObject arguments, int maximumEvents)
        {
            var query = NativeUi.LegacyUiSnapshotProjection.Selector(arguments);
            query["fields"] = JsonSerializer.SerializeToNode(LegacyEventRequestedFields(arguments));
            query["max_results"] = Math.Clamp(maximumEvents, 1, NativeUi.LegacyUiEventBufferStore.MaximumEvents);
            return query;
        }

        /// <summary>
        /// The released answers that need no window observation: history, stop, an unknown
        /// action, and a wait with nothing retained yet. A retired or foreign scope yields an
        /// empty store, so these still answer from data alone.
        /// </summary>
        private static CallToolResult? LegacyEventWithoutWindow(string name, JsonObject arguments,
            string state, NativeUi.LegacyUiEventBufferStore events)
        {
            if (name == "ui_monitor_events")
                return LegacyResponse(events.MonitorEvents(arguments["monitor_id"]!.GetValue<string>(),
                    arguments["after_cursor"]) ?? events.Missing(arguments["monitor_id"]!.GetValue<string>()), state);
            if (name != "ui_events") return null;

            var bufferId = arguments["buffer_id"]!.GetValue<string>();
            var action = arguments["action"]!.GetValue<string>();
            if (action == "stop")
                return LegacyResponse(events.Stop(bufferId) ?? events.Missing(bufferId, includeMonitorId: false), state);
            if (action is not ("start" or "read"))
                return LegacyResponse(NativeUi.LegacyUiEventBufferStore.UnknownAction(action), state);
            return null;
        }

        /// <summary>
        /// Every event tool answers from its own scope's buffers. A start or a read observes the
        /// stored selector once through the same owned <c>ui_query</c> route; a wait repeats that
        /// observation until an event appears or its own deadline passes.
        /// </summary>
        private async Task<CallToolResult> CallLegacyEventAsync(string name, Dictionary<string, JsonElement> args, string state,
            LegacyWpfScope scope, NativeSceneSessionBinding binding, Func<bool> current, CancellationToken token)
        {
            var arguments = LegacySnapshotArguments(args);
            if (LegacyEventWithoutWindow(name, arguments, state, scope.Events) is { } answered) return answered;

            // The host answered an unknown field list, an existing name, a read of a buffer that
            // is not here, and a wait with nothing retained or no time left. What remains always
            // has its buffer, so one stored selector drives at most one observation here.
            var id = arguments[name == "ui_events" ? "buffer_id" : "monitor_id"]!.GetValue<string>();
            var afterCursor = arguments["after_cursor"];

            if (name == "ui_monitor_wait")
            {
                // Released: answer immediately when history already holds something above the cursor.
                var generation = scope.Events.MonitorGeneration(id);
                if (generation is null || scope.Events.ReadRegisteredMonitor(id, generation, afterCursor) is not { } history)
                    return LegacyResponse(scope.Events.Missing(id), state);
                if (history["status"]!.GetValue<string>() != "PASS" || history["events"]!.AsArray().Count != 0)
                    return LegacyResponse(history, state);

                var timeout = Math.Max(0, LegacyEventInteger(arguments, "timeout_ms", 1000));
                var interval = Math.Max(1, LegacyEventInteger(arguments, "poll_interval_ms", 100));
                using var deadline = CancellationTokenSource.CreateLinkedTokenSource(token);
                var began = Stopwatch.GetTimestamp();
                if (timeout <= int.MaxValue) deadline.CancelAfter((int)timeout);
                try
                {
                    while (true)
                    {
                        var remaining = timeout - (long)Stopwatch.GetElapsedTime(began).TotalMilliseconds;
                        if (remaining <= 0) deadline.Cancel();
                        else if (timeout > int.MaxValue && remaining <= int.MaxValue) deadline.CancelAfter((int)remaining);
                        await scope.WindowSample.WaitAsync(deadline.Token).ConfigureAwait(false);
                        try
                        {
                            if (!current()) return LegacyError("The selected window is no longer observable.", state);
                            generation = scope.Events.MonitorGeneration(id);
                            if (generation is null || scope.Events.QueryRegisteredMonitor(id, generation) is not { } queryArgs)
                                return LegacyResponse(scope.Events.Missing(id), state);
                            var observed = await binding.ObserveLegacyDiscoveryAsync("ui_query", queryArgs, scope.Window, scope.InitialStateWindow, current, deadline.Token)
                                .ConfigureAwait(false);
                            deadline.Token.ThrowIfCancellationRequested();
                            if (!current()) return LegacyError("The selected window is no longer observable.", state);
                            if (observed["kind"]?.GetValue<string>() != "legacy_discovery")
                                return LegacyError(observed["message"]?.GetValue<string>() ?? "The selected window is no longer observable.", state);
                            if (observed["data"] is not JsonObject waitedData)
                                return LegacyError(observed["error"]?.GetValue<string>() ?? "No observation was returned.", state);
                            if (waitedData["status"]?.GetValue<string>() != "PASS") return LegacyResponse(waitedData, state);
                            scope.Window ??= observed["window"]!.DeepClone().AsObject();
                            if (scope.Events.PollRegisteredMonitor(id, generation, waitedData, afterCursor) is not { } polled)
                                return LegacyResponse(scope.Events.Missing(id), state);
                            if (polled["events"]!.AsArray().Count != 0) return LegacyResponse(polled, state);
                        }
                        finally { scope.WindowSample.Release(); }
                        remaining = timeout - (long)Stopwatch.GetElapsedTime(began).TotalMilliseconds;
                        for (var delay = Math.Min(interval, remaining); delay > 0;)
                        {
                            var chunk = (int)Math.Min(int.MaxValue, delay);
                            await Task.Delay(chunk, deadline.Token).ConfigureAwait(false);
                            delay -= chunk;
                        }
                    }
                }
                catch (OperationCanceledException) when (!token.IsCancellationRequested && deadline.IsCancellationRequested)
                {
                    if (!current()) return LegacyError("The selected window is no longer observable.", state);
                    var latest = generation is null ? null : scope.Events.ReadRegisteredMonitor(id, generation, afterCursor);
                    return LegacyResponse(latest is null ? scope.Events.Missing(id)
                        : latest["events"]!.AsArray().Count != 0 ? latest
                        : NativeUi.LegacyUiEventBufferStore.WaitTimedOut(latest), state);
                }
            }

            // A start has no stored buffer yet, so its own request is the query; a read or poll
            // repeats the selector the buffer was started with.
            var starting = name == "ui_monitor_start" ||
                (name == "ui_events" && arguments["action"]!.GetValue<string>() == "start");
            var sampledGeneration = starting ? null : scope.Events.MonitorGeneration(id);
            var query = starting
                ? LegacyEventQuery(arguments, LegacyEventLimit(arguments))
                : sampledGeneration is null ? null : scope.Events.QueryRegisteredMonitor(id, sampledGeneration);
            if (query is null) return LegacyResponse(scope.Events.Missing(id, includeMonitorId: name != "ui_events"), state);
            var observation = await binding.ObserveLegacyDiscoveryAsync("ui_query", query, scope.Window, scope.InitialStateWindow, current, token)
                .ConfigureAwait(false);
            if (!current() || observation["kind"]?.GetValue<string>() != "legacy_discovery")
                return LegacyError(observation["message"]?.GetValue<string>() ?? "The selected window is no longer observable.", state);
            if (observation["data"] is not JsonObject data)
                return LegacyError(observation["error"]?.GetValue<string>() ?? "No observation was returned.", state);
            if (data["status"]?.GetValue<string>() != "PASS") return LegacyResponse(data, state);
            if (scope.Window is null) scope.Window = observation["window"]!.DeepClone().AsObject();

            if (starting)
            {
                var selector = NativeUi.LegacyUiSnapshotProjection.Selector(arguments);
                var fields = LegacyEventRequestedFields(arguments);
                var limit = LegacyEventLimit(arguments);
                return LegacyResponse(name == "ui_monitor_start"
                    ? scope.Events.MonitorStart(id, selector, fields, limit, data)
                    : scope.Events.Start(id, selector, fields, limit, data), state);
            }
            return name == "ui_monitor_poll"
                ? LegacyResponse(scope.Events.PollRegisteredMonitor(id, sampledGeneration, data, afterCursor) ?? scope.Events.Missing(id), state)
                : LegacyResponse(scope.Events.Read(id, data) ?? scope.Events.Missing(id, includeMonitorId: false), state);
        }

        private static CallToolResult? LegacyDiscoveryInputResult(string name, Dictionary<string, JsonElement> args, string state)
        {
            bool Has(string key) => args.TryGetValue(key, out var value) && !string.IsNullOrEmpty(value.GetString());
            if (name == "ui_switch_window" && !Has("name") && !Has("automation_id"))
                return LegacyError("ui_switch_window requires at least one of: name, automation_id", state);
            if (name == "ui_wait_for" && !Has("automation_id") && !Has("name") && !Has("control_type") && !Has("xpath"))
                return LegacyError("At least one search criterion must be provided.", state);
            if (name == "ui_query" && FlaUIBridge.Commands.LegacyQueryProjection.InvalidFields(JsonSerializer.SerializeToNode(args)!.AsObject()) is { } invalid)
                return LegacyResponse(invalid, state);
            // The released property read refuses these three inputs before it touches a
            // backend, so they are data payloads for both routes and never clear a
            // selection. The text read has no such refusal: its backend raises, and the
            // raised text is the profile's own.
            if (name == FlaUIBridge.Commands.NativeUiPropertyContract.ToolProperty &&
                FlaUIBridge.Commands.NativeUiPropertyContract.PropertyInputPayload(
                    JsonSerializer.SerializeToNode(args)!.AsObject()) is { } invalidProperty)
                return LegacyResponse(invalidProperty, state);
            return null;
        }

        /// <summary>
        /// The released <c>ui_focus</c> input order: session access, then the action, then
        /// the selector. Applied inside the owned-session path so an unknown action is never
        /// reported in place of the released "owned local launch" refusal.
        /// </summary>
        private static CallToolResult? FocusInputResult(Dictionary<string, JsonElement> args, string state)
        {
            var action = args.TryGetValue("action", out var raw) && raw.ValueKind == JsonValueKind.String
                ? raw.GetString() : null;
            if (action != FlaUIBridge.Commands.NativeUiFocusObservation.AcceptedAction)
                return LegacyResponse(FlaUIBridge.Commands.NativeUiFocusObservation.UnknownAction(action), state);
            var selector = new JsonObject();
            foreach (var key in FlaUIBridge.Commands.NativeUiFocusObservation.SelectorKeys)
                if (args.TryGetValue(key, out var value) && value.ValueKind == JsonValueKind.String &&
                    !string.IsNullOrEmpty(value.GetString()))
                    selector[key] = value.GetString();
            return selector.Count == 0
                ? LegacyResponse(FlaUIBridge.Commands.NativeUiFocusObservation.InvalidSelector(), state)
                : null;
        }

        /// <summary>
        /// The released <c>ui_focus</c> public envelope: the bounded assert answer with the
        /// caller's selector, or the released selector-blocked envelope when the backend
        /// could not resolve the selector. Both are rebuilt from the shared contract, so a
        /// backend object never decides which fields a client sees.
        /// </summary>
        private static JsonObject FocusResponse(JsonObject data, Dictionary<string, JsonElement> args)
        {
            var arguments = new JsonObject();
            foreach (var key in FlaUIBridge.Commands.NativeUiFocusObservation.SelectorKeys)
                if (args.TryGetValue(key, out var value) && value.ValueKind == JsonValueKind.String &&
                    !string.IsNullOrEmpty(value.GetString()))
                    arguments[key] = value.GetString();
            var selector = FlaUIBridge.Commands.NativeUiFocusObservation.Selector(arguments);
            var reason = data["reason"]?.GetValue<string>();
            return FlaUIBridge.Commands.NativeUiFocusObservation.IsSelectorMiss(reason)
                ? FlaUIBridge.Commands.NativeUiFocusObservation.SelectorMiss(selector, reason!)
                : FlaUIBridge.Commands.NativeUiFocusObservation.Bounded(data, selector);
        }

        private static async Task BindInitialWindowOnceAsync(LegacyWpfScope scope, NativeSceneSessionBinding binding, Func<bool> current, CancellationToken token)
        {
            // A request can arrive before the first HWND exists. Only a successful observation fixes the original root.
            scope.InitialStateWindow ??= await binding.BindInitialStateRootAsync(current, token).ConfigureAwait(false);
        }

        private static async Task<CallToolResult> CallLegacyDiscoveryAsync(string name, Dictionary<string, JsonElement> args,
        string state, LegacyWpfScope scope, NativeSceneSessionBinding binding, Func<bool> current, CancellationToken token)
        {
            var arguments = JsonSerializer.SerializeToNode(args)!.AsObject();
            foreach (var key in new[] { "max_depth", "max_children", "max_results" })
                if (args.TryGetValue(key, out var raw) && JsonIntegerInput.TryRead(raw, out var integer))
                    arguments[key] = integer;
            if (name is "ui_switch_window" or "ui_find_element")
            {
                scope.Selection = null;
                scope.ObservedElement = null;
                scope.NamedObservation = null;
                // A failed switch/find cannot discard an old pin and grant an unpinned action.
                scope.FindRequested = true;
            }
            if (LegacyDiscoveryInputResult(name, args, state) is { } invalid) return invalid;
            if (name == "ui_focus" && FocusInputResult(args, state) is { } focusInvalid) return focusInvalid;
            arguments.Remove("timeout");
            if (name == "ui_wait_for")
            {
                var seconds = args.TryGetValue("timeout", out var timeout) ? Math.Clamp(timeout.GetDouble(), 0.5, 30) : 5;
                return await WaitLegacyDiscoveryAsync(scope, seconds, state,
                    () => BindInitialWindowOnceAsync(scope, binding, current, token),
                    () => binding.ObserveLegacyDiscoveryAsync("ui_find_element", arguments, scope.Window,
                        scope.InitialStateWindow, current, token), current, token).ConfigureAwait(false);
            }

            await BindInitialWindowOnceAsync(scope, binding, current, token).ConfigureAwait(false);
            if (!current()) return LegacyError("The selected window is no longer observable.", state);
            // An implicit focus observation must neither inherit a discovery selection nor create one.
            var implicitFocus = name is "ui_focus" or "ui_get_focused_element" && !scope.WindowExplicitlySelected;
            var result = await binding.ObserveLegacyDiscoveryAsync(name, arguments, implicitFocus ? null : scope.Window,
                scope.InitialStateWindow, current, token).ConfigureAwait(false);
            if (!current() || result["kind"]?.GetValue<string>() != "legacy_discovery")
                return RefuseLegacyDiscovery(scope, state, result);
            if (result["data"] is not JsonObject data)
                return LegacyError(result["error"]?.GetValue<string>() ?? "No observation was returned.", state);
            if (name == "ui_switch_window" || scope.Window is null && !implicitFocus)
                scope.Window = result["window"]!.DeepClone().AsObject();
            if (name == "ui_switch_window")
            {
                scope.GestureCache = null;
                scope.InvalidateAnnotation();
                scope.WindowExplicitlySelected = true;
                scope.FindRequested = false;
            }
            if (name == "ui_find_element")
            {
                scope.NamedObservation = result["namedObservation"] as JsonObject;
                if (result["observedElement"] is JsonArray ids)
                    scope.ObservedElement = FlaUIBridge.Commands.NativeUiActionContract.ReadPreparedRuntimeId(ids);
                if (result["target"] is JsonObject target && data["found"]?.GetValue<bool>() == true &&
                    data["automationId"]?.GetValue<string>() is { } id && IsValidUiInvokeAutomationId(id))
                    scope.Selection = target;
            }
            if (name == "ui_focus") return LegacyResponse(FocusResponse(data, args), state);
            if (name != "ui_get_window_tree") return LegacyResponse(data, state);
            scope.GestureCache = result[FlaUIBridge.Commands.NativeGestureObservation.Key] is JsonObject entries
                ? (result["window"]!.AsObject(), entries) : null;
            return LegacyTreeResponse(data, state);
        }

        private static CallToolResult RefuseLegacyDiscovery(LegacyWpfScope scope, string state, JsonObject result)
        {
            scope.Selection = null;
            scope.NamedObservation = null;
            scope.ObservedElement = null;
            return LegacyError(result["message"]?.GetValue<string>() ?? "The selected window is no longer observable.", state);
        }

        private static async Task<CallToolResult> WaitLegacyDiscoveryAsync(LegacyWpfScope scope, double seconds, string state,
            Func<Task> bindWindow, Func<Task<JsonObject>> find, Func<bool> current, CancellationToken token)
        {
            var start = Stopwatch.GetTimestamp();
            var budget = TimeSpan.FromSeconds(seconds);
            var initialSetup = TimeSpan.Zero;
            var searchStarted = false;
            TimeSpan Elapsed() => Stopwatch.GetElapsedTime(start) - initialSetup;
            var lastError = string.Empty;
            while (true)
            {
                var remaining = budget - Elapsed();
                if (remaining <= TimeSpan.Zero || !await scope.WindowSample.WaitAsync(remaining, token).ConfigureAwait(false)) break;
                try
                {
                    if (!current()) return LegacyError("The selected window is no longer observable.", state);
                    if (Elapsed() >= budget) break;
                    var setupStart = searchStarted ? 0 : Stopwatch.GetTimestamp();
                    await bindWindow().ConfigureAwait(false);
                    if (!searchStarted)
                    {
                        // The released search clock excludes the initial provider connection, not queueing or later retries.
                        initialSetup = Stopwatch.GetElapsedTime(setupStart);
                        searchStarted = true;
                    }
                    if (!current()) return LegacyError("The selected window is no longer observable.", state);
                    var elapsed = Elapsed();
                    if (elapsed >= budget) break;
                    var result = await find().ConfigureAwait(false);
                    if (!current() || result["kind"]?.GetValue<string>() != "legacy_discovery")
                        return RefuseLegacyDiscovery(scope, state, result);
                    if (result["data"] is JsonObject data)
                    {
                        scope.Window ??= result["window"]!.DeepClone().AsObject();
                        return LegacyResponse(new { found = true, elapsed = Math.Round(elapsed.TotalSeconds, 2), element = data }, state);
                    }
                    if (result["errorType"]?.GetValue<string>() != "element_not_found")
                        lastError = result["error"]?.GetValue<string>() ?? "No observation was returned.";
                    else lastError = string.Empty;
                }
                finally { scope.WindowSample.Release(); }
                remaining = budget - Elapsed();
                if (remaining <= TimeSpan.Zero) break;
                await Task.Delay(remaining.TotalMilliseconds <= 500 ? remaining : TimeSpan.FromMilliseconds(500), token).ConfigureAwait(false);
            }
            return LegacyError($"Element not found within {seconds.ToString("0.0################", CultureInfo.InvariantCulture)}s. Last error: {lastError}", state);
        }

        private static bool TryReadLegacyInvokeSelector(JsonObject selectors, out UiActionRequest request) =>
            NativeUiActionContract.TryReadSelector(UiActionKind.Invoke, selectors, out request) &&
            NativeUiActionContract.HasCriterion(request);

        private static async Task<CallToolResult> InvokeLegacySelectorAsync(Dictionary<string, JsonElement> args, string state,
            LegacyWpfScope scope, NativeSceneSessionBinding binding, Func<bool> current, CancellationToken token, CancellationToken deadline)
        {
            var selectors = JsonSerializer.SerializeToNode(args)!.AsObject();
            if (!TryReadLegacyInvokeSelector(selectors, out var request))
                return LegacyError("At least one search criterion must be provided.", state);
            if (scope.FindRequested && scope.Selection is null && scope.NamedObservation is null && scope.ObservedElement is not { Length: > 0 })
                return LegacyError("The previous find did not establish a current invokable element.", state);
            if (!binding.ActionsUseConfiguredBridge)
            {
                if (scope.Selection is not null || scope.NamedObservation is not null) return LegacyError("The observed provider is unavailable.", state);
                if (!string.IsNullOrEmpty(request.XPath)) return LegacyError(
                    "XPath search requires FlaUI backend. Use automationId/name/controlType for invoke on pywinauto.", state);
                var fallback = await binding.ActAsync(request.Kind, request, current, token, scope.Window, scope.ObservedElement).ConfigureAwait(false);
                if (LegacyActionCompletionIssue(request.Kind, fallback, current(), state, deadline.IsCancellationRequested) is { } issue) return issue;
                return FlaUIBridge.Commands.NativeUiActionContract.ReadStatus(fallback) switch
                {
                    "succeeded" when fallback["result"] is JsonObject data && current() => RememberUiAction(LegacyResponse(data.DeepClone(), state)),
                    "succeeded" => RememberUiAction(LegacyUncertainError(AcknowledgedUiAction, "unknown")),
                    "blocked" when fallback["result"] is JsonObject blocked => LegacyResponse(FlaUIBridge.Commands.NativeUiActionContract.BlockedEnvelope(request, blocked), state),
                    "failed" => LegacyError(RaisedText(fallback, false), state),
                    _ => LegacyError(RefusalText(fallback), state),
                };
            }

            if (scope.ObservedElement is not null) return LegacyError("The observed provider is unavailable.", state);
            var answer = await InvokeLegacyBridgeSelectorAsync(selectors, request, scope, binding, selected: null, current, token).ConfigureAwait(false);
            return answer.Delivery switch
            {
                LegacySmokeUiDelivery.Completed => RememberUiAction(LegacyResponse(answer.Data!, state)),
                LegacySmokeUiDelivery.Unknown => RememberUiAction(LegacyUncertainError(answer.Reason!, state), answer.Reason!),
                _ => LegacyError(answer.Reason!, state),
            };
        }

        private static async Task<LegacySmokeUiReply> InvokeLegacyBridgeSelectorAsync(JsonObject selectors, UiActionRequest request,
            LegacyWpfScope scope, NativeSceneSessionBinding binding, JsonObject? selected, Func<bool> current, CancellationToken token)
        {
            var search = selectors.DeepClone().AsObject();
            search["_uniqueForInvoke"] = true;
            await BindInitialWindowOnceAsync(scope, binding, current, token).ConfigureAwait(false);
            if (scope.InitialStateWindow is not { } original) return LegacySmokeUiReply.Refused("The original window is unavailable.");
            var found = await binding.ObserveLegacyDiscoveryAsync("ui_find_element", search, selected ?? scope.Window ?? original.Window,
                original, current, token).ConfigureAwait(false);
            var named = found["namedObservation"] as JsonObject;
            var target = named ?? found["target"] as JsonObject;
            if (!current() || found["kind"]?.GetValue<string>() != "legacy_discovery" ||
                target is null || found["data"] is not JsonObject element || element["found"]?.GetValue<bool>() != true ||
                element["automationId"]?.GetValue<string>() is not { } id || (named is null ? !IsValidUiInvokeAutomationId(id) :
                    id != "" || selectors["automation_id"] is not null || selectors["xpath"] is not null ||
                    string.IsNullOrWhiteSpace(request.Name) || request.Name != element["name"]?.GetValue<string>()) ||
                (!string.IsNullOrEmpty(request.AutomationId) && id != request.AutomationId))
                return LegacySmokeUiReply.Refused(found["error"]?.GetValue<string>() ?? found["message"]?.GetValue<string>() ??
                    "The selector does not identify a unique invokable element in the original window.");
            if (selected is null && (scope.Selection ?? scope.NamedObservation) is { } pinned &&
                ((named is null) != (scope.NamedObservation is null) || !JsonNode.DeepEquals(target, pinned)))
                return LegacySmokeUiReply.Refused("The invocation target changed since the previous find.");
            var result = await binding.InvokeAsync(id, current, token, target, observed: true,
                legacySelector: selectors).ConfigureAwait(false);
            var delivery = (string?)result["outcome"];
            if ((string?)result["kind"] != "ui_invoke_observed_success" || selected is not null && !current())
            {
                var message = (string?)result["message"] ?? "Invocation could not be confirmed.";
                return delivery is "unknown" or "invoked" || (string?)result["kind"] == "ui_invoke_observed_success"
                    ? LegacySmokeUiReply.Unknown(message) : LegacySmokeUiReply.Refused(message) with
                    { CanFallback = (string?)result["code"] == "UI_INVOKE_PATTERN_UNSUPPORTED" };
            }
            var payload = new JsonObject();
            foreach (var key in new[] { "found", "automationId", "name", "controlType", "className", "rect" })
                payload[key] = element[key]?.DeepClone();
            payload["invoked"] = true;
            payload["method"] = "InvokePattern";
            return LegacySmokeUiReply.Completed(payload);
        }

        private static void AddScreenshotComparison(JsonObject metadata, JsonObject? capture, ScreenshotTargetComparison comparison,
            bool compositorFrame)
        {
            const string unit = "physical_px";
            var space = compositorFrame ? "raw_raster" : "window";
            var boundsSource = compositorFrame ? "compositor_frame_content" : "GetWindowRect";
            static JsonObject Geometry(ScreenshotPhysicalTarget target, string coordinateSpace) => new()
            {
                ["hwnd"] = target.Hwnd, ["width"] = target.Width, ["height"] = target.Height,
                ["unit"] = unit, ["coordinate_space"] = coordinateSpace,
            };
            var fields = new JsonArray();
            if (comparison.WidthDiffers) fields.Add("width");
            if (comparison.HeightDiffers) fields.Add("height");
            var actual = Geometry(comparison.Actual, space);
            actual["bounds_source"] = boundsSource;
            var receipt = new JsonObject
            {
                ["status"] = comparison.Matches ? "matched" : "mismatch",
                ["expected"] = Geometry(comparison.Expected, "raw_raster"),
                ["actual"] = actual,
                ["mismatch_fields"] = fields,
            };
            if (!comparison.Matches) receipt["code"] = "PHYSICAL_CAPTURE_MISMATCH";
            metadata["physical_target"] = receipt;
            var comparability = (JsonObject)receipt.DeepClone();
            comparability["status"] = comparison.Matches ? "MATCHED" : "MISMATCH";
            metadata["target_comparability"] = comparability;
            if (capture is not null)
            {
                capture["raw_raster"] = new JsonObject
                {
                    ["width"] = comparison.Actual.Width, ["height"] = comparison.Actual.Height,
                    ["unit"] = unit, ["coordinate_space"] = space,
                    ["raster_source"] = capture["method"]!.DeepClone(), ["bounds_source"] = boundsSource,
                };
            }
        }

        private static async Task<CallToolResult> CallLegacyAnnotatedScreenshotAsync(Dictionary<string, JsonElement> args,
            string state, LegacyWpfScope scope, NativeSceneSessionBinding binding, NetCoreDbgSession session,
            Func<bool> current, NativeUi.StealthRestoreHandoff handoff, CancellationToken token)
        {
            scope.InvalidateAnnotation();
            if (!TryReadLegacyAnnotation(args, out var options))
                return LegacyError("Invalid annotated screenshot arguments.", state);
            RetainedWindowScreenshot? image;
            try
            {
                await BindInitialWindowOnceAsync(scope, binding, current, token).ConfigureAwait(false);
                image = await binding.CaptureObservedWindowPngAsync(scope.InitialStateWindow,
                    scope.WindowExplicitlySelected ? scope.Window : null, options, rejectProbablyBlack: true,
                    current, handoff, ObservedWindowScreenshot.ConfiguredQuality, token).ConfigureAwait(false);
            }
            catch (Exception error) when (error is IOException or UnauthorizedAccessException or
                DllNotFoundException or EntryPointNotFoundException or BadImageFormatException or TypeInitializationException)
            {
                return LegacyError("Could not encode or retain the annotated window.", state);
            }
            if (image is null)
                return LegacyError("No usable nonactivating raster and stable marks are available for the originally observed window.", state);

            var delivered = false;
            try
            {
                if (image.Annotation is not { } annotation || image.HdFile is not { } hd || !image.IsCurrent())
                    return LegacyError("Window authority changed before annotation delivery.", state);
                var compact = options.Annotation!.Value.Compact;
                var elements = new JsonArray();
                for (var index = 0; index < annotation.Marks.Length; index++)
                {
                    var mark = annotation.Marks[index];
                    var id = index + 1;
                    if (compact)
                    {
                        var label = mark.Name.Length != 0 ? mark.Name : mark.AutomationId.Length != 0 ? mark.AutomationId : mark.Type;
                        elements.Add(id.ToString(CultureInfo.InvariantCulture) + ": " + label);
                    }
                    else
                    {
                        elements.Add(new JsonObject { ["id"] = id, ["name"] = mark.Name,
                            ["type"] = mark.Type, ["automationId"] = mark.AutomationId });
                    }
                }
                var generation = scope.NextAnnotationGeneration;
                var metadata = new JsonObject
                {
                    ["width"] = image.Width,
                    ["height"] = image.Height,
                    ["preview_width"] = image.Width,
                    ["format"] = image.Format,
                    ["state"] = state,
                    ["elements"] = elements,
                    ["element_count"] = elements.Count,
                    ["generation"] = generation,
                    ["hd_path"] = hd.CommittedPath,
                    ["sha256"] = hd.CommitResult!.Descriptor!.Sha256,
                    ["preview_sha256"] = Convert.ToHexString(SHA256.HashData(image.Preview)).ToLowerInvariant(),
                    ["method"] = image.Provenance["captureMethod"]!.DeepClone(),
                    ["hwnd"] = annotation.Hwnd,
                    ["process_id"] = annotation.Target.ProcessId,
                    ["window_bounds"] = image.Provenance["windowBounds"]!.DeepClone(),
                    ["dpi"] = annotation.Dpi,
                };
                var result = new CallToolResult
                {
                    ResultType = "complete",
                    Content = [
                        new ImageContentBlock { Data = Encoding.UTF8.GetBytes(Convert.ToBase64String(image.Preview)), MimeType = "image/webp" },
                        new TextContentBlock { Text = metadata.ToJsonString() }],
                };
                delivered = scope.TryPublishAnnotation(generation, annotation, session, image.IsCurrent);
                return delivered ? result : LegacyError("Window authority changed before annotation delivery.", state);
            }
            finally
            {
                if (!delivered) await image.DiscardAsync().ConfigureAwait(false);
            }
        }

        private static CallToolResult LegacyBitBltOutcomeUnknown(ObservedBitBltOutcomeUnknownException error, string state) =>
            RememberUiAction(LegacyUncertainError(error.Message, state), error.Message);

        private bool LegacyWpfOwnerCurrent(LegacyWpfScope scope, NativeSceneSessionBinding binding, NetCoreDbgSession session, SessionSlot slot) =>
            !Volatile.Read(ref _shutdownRequested) && Volatile.Read(ref _legacyHasOwner) &&
            Volatile.Read(ref _legacyOwner) == scope.Owner && Volatile.Read(ref _legacySessionId) == scope.SessionId &&
            ReferenceEquals(Volatile.Read(ref _legacyWpfScope), scope) &&
            _sessions.TryGetValue(scope.SessionId, out var current) && ReferenceEquals(current, session) &&
            _nativeSceneBindings.TryGetValue(scope.SessionId, out var active) && ReferenceEquals(active, binding) &&
            _slots.TryGetValue(scope.SessionId, out var currentSlot) && ReferenceEquals(currentSlot, slot) && !slot.IsClosing;

        private static string? LegacyTextKeyInputError(string name, JsonObject input, bool bridgeRoute, TimeSpan deadline,
            out TimeSpan scheduledWait)
        {
            scheduledWait = default;
            try
            {
                return NativeTextKeys.Parse(name, bridgeRoute, input).TryGetScheduledWait(deadline, out scheduledWait)
                    ? null : NativeTextKeys.TimerRefusal;
            }
            catch (ArgumentException error) { return error.Message; }
        }

        private async Task<CallToolResult> CallLegacyWpfAsync(string name, Dictionary<string, JsonElement> args, string state,
            LegacyWpfScope scope, NativeSceneSessionBinding binding, NetCoreDbgSession session, SessionSlot slot, RequestId requestId,
            CancellationToken cancellationToken, JsonObject? gridRead, JsonObject? scopedKeys, ushort[]? heldModifiers)
        {
            var deadline = TimeSpan.FromSeconds(name == "ui_wait_for" && args.TryGetValue("timeout", out var timeout)
                ? 15 + Math.Clamp(timeout.GetDouble(), 0.5, 30)
                : name == NativePhysicalClick.DragTool && args.TryGetValue("speed_ms", out var duration)
                    ? 15 + duration.GetInt32() / 1000d : 15);
            if (name == NativePhysicalClick.HoverTool && NativePhysicalClick.TryHoverTimeout(args, out var hoverTimeout))
                deadline += TimeSpan.FromMilliseconds(hoverTimeout);
            var textKeys = NativeTextKeys.IsTool(name);
            var started = textKeys ? Stopwatch.GetTimestamp() : 0;
            var monitorRead = name is "ui_monitor_wait" or "ui_monitor_poll";
            var heldInput = NativeHeldModifiers.IsTool(name);
            var existingInputRoute = NativePhysicalClick.IsTool(name) || textKeys || name is NativeKeySequence.Tool or "ui_click";
            using var actionDeadline = IsLegacyActionTool(name) || name is "ui_click" or "ui_invoke" ||
                gridRead is not null && NativeUiGridContract.TryGetWriteKind(gridRead, out _)
                ? new CancellationTokenSource() : null;
            using var cancellation = monitorRead || textKeys || heldInput
                ? CancellationTokenSource.CreateLinkedTokenSource(cancellationToken, scope.Retirement)
                : actionDeadline is not null
                    ? CancellationTokenSource.CreateLinkedTokenSource(cancellationToken, actionDeadline.Token)
                    : CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
            if (name != "ui_monitor_wait")
                (actionDeadline ?? cancellation).CancelAfter((gridRead is null ? null : NativeUiGridContract.RowActionBudget(gridRead)) ?? deadline);
            if (!_uiInvokeRequests.TryAdd(requestId, cancellation)) return LegacyError("Repeated active request ID.", state);
            bool OwnerCurrent() => LegacyWpfOwnerCurrent(scope, binding, session, slot);
            bool Current() => OwnerCurrent() && !cancellation.IsCancellationRequested && (!existingInputRoute || HeldInputMatches(scope));
            Task<bool> Handoff(Func<bool> preparedTargetCurrent, CancellationToken token)
            {
                lock (_lifetimeGate) return slot.HandoffStealthRestoreAsync(() => preparedTargetCurrent() && Current(), token);
            }
            var ownsWindowSample = false;
            try
            {
                if (name is not ("ui_monitor_wait" or "ui_wait_for"))
                {
                    await scope.WindowSample.WaitAsync(cancellation.Token).ConfigureAwait(false);
                    ownsWindowSample = true;
                    if (!OwnerCurrent() || cancellation.IsCancellationRequested)
                        return LegacyError("The selected window is no longer observable.", state);
                }
                ScopedKeyLease? scopedLease;
                lock (_lifetimeGate) scopedLease = _scopedKeyLease;
                if (scopedLease is not null && (existingInputRoute || heldInput && name != NativeHeldModifiers.Read ||
                    name is "ui_switch_window" or "ui_close_window" or "ui_minimize_window"))
                    return LegacyUncertainError(scopedLease.Release.Pending + " " + scopedLease.Release.RecoveryGuidance, state);
                if ((ownsWindowSample || !_desktopUiAvailable) && !Current())
                    return LegacyError("The selected window is no longer observable.", state);
                if (name is ("ui_switch_window" or "ui_close_window" or "ui_minimize_window") && HasHeldInput(scope))
                    return LegacyError("Release the selected window's held modifiers before changing that window.", state);
                if (!_desktopUiAvailable)
                    return RefuseUnavailableDesktop(name, args, state, scope, deadline);
                if (heldInput)
                    return await CallHeldModifiersAsync(name, heldModifiers, state, scope, binding, slot.LegacyStealthEffective, Current,
                        cancellation.Token).ConfigureAwait(false);
                if (name == "ui_send_system_event")
                {
                    await BindInitialWindowOnceAsync(scope, binding, Current, cancellation.Token).ConfigureAwait(false);
                    var reply = await binding.ChangeThemeAsync(ThemeMode(args), scope.InitialStateWindow, Current, cancellation.Token).ConfigureAwait(false);
                    return (string?)reply["status"] == "complete" && reply["data"] is JsonObject data
                        ? WindowStateReply(state, data)
                        : WindowStateReply(state, null, (string?)reply["message"] ?? "Theme change could not be confirmed; do not automatically retry.");
                }
                if (IsLegacyActionTool(name))
                {
                    // The action route needs no prior find: each action publishes its own
                    // selector and binds the element it resolves, once.
                    var bridgeRoute = binding.ActionsUseConfiguredBridge;
                    if (LegacyActionInputResult(name, args, state, bridgeRoute, desktopAvailable: true) is { } invalid)
                        return invalid;
                    return await CallLegacyActionAsync(name, args, state, binding, Current, bridgeRoute, scope.Window,
                        cancellation.Token, actionDeadline!.Token).ConfigureAwait(false);
                }
                if (name == "ui_text") return await ReadTextAsync(args, state, scope, binding, session, Current, cancellation.Token).ConfigureAwait(false);
                if (name == "ui_bring_to_front")
                {
                    if (scopedLease is not null && (!ReferenceEquals(scopedLease.Scope, scope) || !scopedLease.Release.Known ||
                        scopedLease.Recipient is null || !scopedLease.Binding.TryClearRetainedUiHelper()))
                        return LegacyUncertainError(scopedLease.Release.Pending + (scopedLease.Release.Known
                            ? " Scoped key recovery was not attempted." : " " + scopedLease.Release.RecoveryGuidance), state);
                    bool Commit(Func<bool> sameTarget)
                    {
                        lock (_lifetimeGate)
                            return !_shutdownRequested && slot.TryEndLegacyStealth(sameTarget);
                    }
                    var reply = await binding.RequestForegroundAsync(Current, Handoff, Commit, cancellation.Token,
                        HeldRecipientForForeground(scope), scopedLease?.Recipient).ConfigureAwait(false);
                    if ((string?)reply["status"] != "complete" || reply["data"] is not JsonObject data)
                        return WindowStateReply(state, null, (string?)reply["message"] ?? "Foreground activation could not be confirmed; do not automatically retry.");
                    if (reply["foregroundExecution"] is JsonObject trace)
                    {
                        trace["requestId"] = requestId.ToString();
                        Console.Error.WriteLine("NATIVE_FOREGROUND " + trace.ToJsonString());
                    }
                    if (!Current()) data["activated"] = false;
                    if (scopedLease is not null)
                        await RecoverScopedKeysAsync(scopedLease, data, OwnerCurrent).ConfigureAwait(false);
                    data["stealth_mode"] = slot.LegacyStealthEffective;
                    return WindowStateReply(state, data);
                }
                if (textKeys)
                {
                    if (state == "stopped") return LegacyError("The app is stopped at a breakpoint. Resume with continue_execution() first.", state);
                    var keyInput = NativeTextKeys.Arguments(name, args, slot.LegacyStealthEffective);
                    if (LegacyTextKeyInputError(name, keyInput, binding.ActionsUseConfiguredBridge, deadline, out var scheduledWait) is { } invalidKeys)
                        return LegacyError(invalidKeys, state);
                    var remaining = deadline - Stopwatch.GetElapsedTime(started);
                    if (remaining <= TimeSpan.Zero) return LegacyError("The keyboard delivery deadline expired before dispatch.", state);
                    cancellation.CancelAfter(remaining + scheduledWait);
                    await BindInitialWindowOnceAsync(scope, binding, Current, cancellation.Token).ConfigureAwait(false);
                    var reply = await binding.SendTextKeysAsync(name, keyInput, scope.WindowExplicitlySelected ? scope.Window : null,
                        scope.InitialStateWindow, Current, Handoff, cancellation.Token, scheduledWait).ConfigureAwait(false);
                    return (string?)reply["status"] switch
                    {
                        "complete" when reply["data"] is JsonObject data => LegacyResponse(data, state),
                        "unknown" => LegacyUncertainError((string?)reply["message"] ?? NativeTextKeys.Uncertain, state),
                        _ => LegacyError((string?)reply["message"] ?? "Keyboard delivery was refused.", state),
                    };
                }
                if (scopedKeys is not null)
                {
                    if (state == "stopped") return LegacyError("The app is stopped at a breakpoint. Resume with continue_execution() first.", state);
                    await BindInitialWindowOnceAsync(scope, binding, Current, cancellation.Token).ConfigureAwait(false);
                    return await CallScopedKeysAsync(scopedKeys, state, scope, binding, slot.LegacyStealthEffective, Current,
                        cancellation.Token).ConfigureAwait(false);
                }
                if (name == NativePhysicalClick.HoverTool)
                {
                    if (slot.LegacyStealthEffective) return LegacyError(NativePhysicalClick.HoverStealth, state);
                    var selectors = JsonSerializer.SerializeToNode(args)!.AsObject();
                    if (NativePhysicalClick.ReadHover(selectors) is not { } hover)
                        return LegacyError("timeout_ms must be an integer from 1 to 30000", state);
                    if (!binding.ActionsUseConfiguredBridge)
                        return LegacyResponse(NativePhysicalClick.HoverUnsupported(hover), state);
                    if (state == "stopped") return LegacyError("The app is stopped at a breakpoint. Resume with continue_execution() first.", state);
                    if (NativePhysicalClick.HoverDeadline(hover, "move_pointer", 0) is { } deadlineRefusal)
                        return LegacyResponse(deadlineRefusal, state);
                    await BindInitialWindowOnceAsync(scope, binding, Current, cancellation.Token).ConfigureAwait(false);
                    var reply = await binding.ChangeControlAsync(name, selectors,
                        scope.WindowExplicitlySelected ? scope.Window : null, scope.InitialStateWindow, Current,
                        handoff: null, cancellation.Token).ConfigureAwait(false);
                    var reason = (string?)reply["message"];
                    return (string?)reply["status"] switch
                    {
                        "complete" when reply["data"] is JsonObject body && ((string?)body["status"] != "PASS" || Current()) =>
                            RememberUiAction(LegacyResponse(body, state)),
                        "complete" or "unknown" => RememberUiAction(LegacyResponse(NativePhysicalClick.HoverUnknown(hover, reason), state),
                            reason ?? NativePhysicalClick.HoverUncertain),
                        _ => LegacyResponse(NativePhysicalClick.HoverNotStarted(hover, reason), state),
                    };
                }
                if (name == NativePhysicalClick.DragTool)
                {
                    if (state == "stopped") return LegacyError("The app is stopped at a breakpoint. Resume with continue_execution() first.", state);
                    if (slot.LegacyStealthEffective) return LegacyError(NativePhysicalClick.StealthRefusal(name), state);
                    await BindInitialWindowOnceAsync(scope, binding, Current, cancellation.Token).ConfigureAwait(false);
                    var chosen = scope.WindowExplicitlySelected ? scope.Window : scope.InitialStateWindow?.Window;
                    var cache = scope.GestureCache is { } dragCache && JsonNode.DeepEquals(chosen, dragCache.Window)
                        ? dragCache.Entries : null;
                    if (NativePhysicalClick.PrepareDragArguments(args, cache) is not { } prepared)
                        return LegacyError(DragCacheMissing, state);
                    var reply = await binding.ChangeControlAsync(name, prepared,
                        scope.WindowExplicitlySelected ? scope.Window : null, scope.InitialStateWindow, Current,
                        handoff: null, cancellation.Token).ConfigureAwait(false);
                    var message = (string?)reply["message"];
                    return (string?)reply["status"] switch
                    {
                        "complete" when Current() && reply["data"] is JsonObject dragged => RememberUiAction(LegacyResponse(dragged, state)),
                        "complete" or "unknown" => RememberUiAction(
                            LegacyUncertainError(message ?? NativePhysicalClick.DragUnknown, state), message ?? NativePhysicalClick.DragUnknown),
                        _ => LegacyError(message ?? NativePhysicalClick.DragRefused, state),
                    };
                }
                if (NativePhysicalClick.IsTool(name))
                {
                    if (state == "stopped") return LegacyError("The app is stopped at a breakpoint. Resume with continue_execution() first.", state);
                    var stealth = slot.LegacyStealthEffective;
                    JsonObject reply;
                    WindowAnnotationMark? mark = null;
                    if (name == NativePhysicalClick.AnnotatedTool)
                    {
                        if (!NativePhysicalClick.TryReadAnnotatedArguments(args, out var elementId, out var generation))
                            return LegacyError("Invalid annotated click arguments.", state);
                        if (scope.LatestAnnotation is not { } published)
                            return LegacyError(AnnotationMissing, state);
                        if (generation is { } explicitGeneration && explicitGeneration != published.Generation)
                            return LegacyError($"Annotation generation {explicitGeneration} is stale; current is {published.Generation}. Take a new annotated screenshot before clicking.", state);
                        if (elementId < 1 || elementId > published.Frame.Marks.Length)
                            return LegacyError($"Element {elementId} not found in the current annotation.", state);
                        mark = published.Frame.Marks[(int)elementId - 1];
                        reply = await binding.ClickAnnotationAsync(published.Frame, published.Generation, mark, stealth,
                            () => Current() && ReferenceEquals(scope.LatestAnnotation, published),
                            stealth ? Handoff : null, cancellation.Token).ConfigureAwait(false);
                    }
                    else
                    {
                        JsonObject input;
                        if (name == NativePhysicalClick.Tool)
                        {
                            if (!NativePhysicalClick.TryReadArguments(args, out var point)) return LegacyError("Invalid physical screen coordinates.", state);
                            input = NativePhysicalClick.Permit(point, stealth);
                        }
                        else
                        {
                            if (stealth) return LegacyError(NativePhysicalClick.StealthRefusal(name), state);
                            input = new JsonObject { ["selector"] = JsonSerializer.SerializeToNode(args), ["cache"] = null };
                        }
                        await BindInitialWindowOnceAsync(scope, binding, Current, cancellation.Token).ConfigureAwait(false);
                        var chosen = scope.WindowExplicitlySelected ? scope.Window : scope.InitialStateWindow?.Window;
                        if (NativePhysicalClick.IsGesture(name) && scope.GestureCache is { } cached && JsonNode.DeepEquals(chosen, cached.Window) &&
                            args.TryGetValue("automation_id", out var idValue) && idValue.GetString() is { Length: > 0 } id &&
                            args.All(p => p.Key == "automation_id" || string.IsNullOrEmpty(p.Value.GetString())) &&
                            FlaUIBridge.Commands.NativeGestureObservation.TryRead(cached.Entries[id], out _, out _))
                            input["cache"] = cached.Entries[id]!.DeepClone();
                        reply = await binding.ChangeControlAsync(name, input,
                            scope.WindowExplicitlySelected ? scope.Window : null, scope.InitialStateWindow, Current,
                            stealth ? Handoff : null, cancellation.Token).ConfigureAwait(false);
                    }
                    var message = (string?)reply["message"];
                    if ((string?)reply["status"] == "complete" && Current() && reply["data"] is JsonObject clicked)
                    {
                        if (mark is not null) clicked["element"] = mark.Name;
                        return LegacyResponse(clicked, state);
                    }
                    return (string?)reply["status"] switch
                    {
                        "complete" or "unknown" => LegacyUncertainError(message ?? NativePhysicalClick.Uncertain, state),
                        _ => LegacyError(message ?? NativePhysicalClick.Refused, state),
                    };
                }
                if (name == NativeProviderScroll.Tool)
                {
                    if (state == "stopped") return WindowStateReply(state, null, "The app is stopped at a breakpoint. Resume with continue_execution() first.");
                    if (!NativeProviderScroll.TryReadArguments(args, out var scroll)) return WindowStateReply(state, null, "Invalid scroll arguments.");
                    await BindInitialWindowOnceAsync(scope, binding, Current, cancellation.Token).ConfigureAwait(false);
                    var reply = await binding.ChangeControlAsync(name, scroll, scope.WindowExplicitlySelected ? scope.Window : null,
                        scope.InitialStateWindow, Current, handoff: null, cancellation.Token).ConfigureAwait(false);
                    if (!Current()) return WindowStateReply(state, null, "The session changed during the scroll request; do not automatically retry.");
                    return (string?)reply["status"] == "complete" && reply["data"] is JsonObject scrolled
                        ? WindowStateReply(state, scrolled)
                        : WindowStateReply(state, null, (string?)reply["message"] ?? NativeProviderScroll.Unconfirmed);
                }
                if (name == "ui_click")
                {
                    if (state == "stopped") return LegacyError("The app is stopped at a breakpoint. Resume with continue_execution() first.", state);
                    if (binding.ActionsUseConfiguredBridge)
                    {
                        var selector = new JsonObject();
                        foreach (var pair in args)
                            if (pair.Value.GetString() is { Length: > 0 } value) selector[pair.Key] = value;
                        if (!FlaUIBridge.Commands.NativeSelectorClickWire.ValidSelector(selector))
                            return LegacyError("Pass a control selector for the owned click.", state);
                        await BindInitialWindowOnceAsync(scope, binding, Current, cancellation.Token).ConfigureAwait(false);
                        var stealth = slot.LegacyStealthEffective;
                        var click = await binding.ClickSelectorAsync(selector, scope.WindowExplicitlySelected ? scope.Window : null,
                            scope.InitialStateWindow, stealth, Current, stealth ? Handoff : null, cancellation.Token).ConfigureAwait(false);
                        if (click[NativeSelectorClickWire.ForegroundTrace] is JsonObject trace &&
                            Environment.GetEnvironmentVariable("NETCOREDBG_MCP_WINDOW_TRACE") == "1")
                        {
                            try { Console.Error.WriteLine("NATIVE_SELECTOR_INVOKE " + trace.ToJsonString()); }
                            catch (IOException) { }
                        }
                        var message = (string?)click["message"];
                        return (string?)click["status"] switch
                        {
                            "complete" when Current() && click["data"] is JsonObject clickData => LegacyResponse(clickData, state),
                            "complete" or "unknown" => LegacyUncertainError(message ?? "The click outcome could not be confirmed; do not automatically retry.", state),
                            _ => LegacyError(message ?? "The click was not dispatched.", state),
                        };
                    }
                    if (!TryReadLegacyInvokeSelector(JsonSerializer.SerializeToNode(args)!.AsObject(), out var request))
                        return LegacyError("Pass an exact control selector for the owned click.", state);
                    if (!string.IsNullOrEmpty(request.XPath))
                        return LegacyError("XPath click requires the FlaUI bridge. Use an exact AutomationId, name, control type, or root instead.", state);
                    await BindInitialWindowOnceAsync(scope, binding, Current, cancellation.Token).ConfigureAwait(false);
                    var window = scope.WindowExplicitlySelected ? scope.Window : scope.InitialStateWindow?.Window;
                    if (window is null || !Current()) return LegacyError("The original window could not be verified for the click.", state);
                    var result = await binding.ActAsync(UiActionKind.Invoke, request, Current, cancellation.Token, window).ConfigureAwait(false);
                    if (LegacyActionCompletionIssue(UiActionKind.Invoke, result, Current(), state, actionDeadline!.IsCancellationRequested) is { } issue) return issue;
                    return NativeUiActionContract.ReadStatus(result) == "succeeded"
                        ? RememberUiAction(LegacyResponse(new { clicked = true, method = "element_search" }, state))
                        : LegacyError(RefusalText(result), state);
                }
                if (name == "ui_set_focus")
                {
                    var selector = new JsonObject();
                    foreach (var pair in args) if (pair.Value.GetString() is { Length: > 0 } value) selector[pair.Key] = value;
                    await BindInitialWindowOnceAsync(scope, binding, Current, cancellation.Token).ConfigureAwait(false);
                    var focusReply = await binding.ChangeControlAsync(name, selector, scope.WindowExplicitlySelected ? scope.Window : null,
                        scope.InitialStateWindow, Current, Handoff, cancellation.Token).ConfigureAwait(false);
                    if (!Current()) return WindowStateReply(state, null, "The session changed during the control focus request; do not automatically retry.");
                    if ((string?)focusReply["status"] == "complete" && focusReply["data"] is JsonObject focused)
                    {
                        if (focusReply["focusExecution"] is JsonObject receipt)
                        {
                            receipt["requestId"] = requestId.ToString();
                            Console.Error.WriteLine("NATIVE_CONTROL_FOCUS " + receipt.ToJsonString());
                        }
                        // The released wrapper supplies this route identifier, not the provider. Native execution is recorded separately.
                        if ((bool?)focusReply["optionalBackend"] == true) focused["method"] = "pywinauto";
                        return WindowStateReply(state, focused);
                    }
                    return WindowStateReply(state, null, (string?)focusReply["message"] ?? "Control focus could not be confirmed; do not automatically retry.");
                }
                if (IsWindowStateTool(name))
                {
                    scope.InvalidateAnnotation();
                    var title = args.TryGetValue("window_title", out var raw) ? raw.GetString() : null;
                    await BindInitialWindowOnceAsync(scope, binding, Current, cancellation.Token).ConfigureAwait(false);
                    var stateWindow = string.IsNullOrEmpty(title) && scope.WindowExplicitlySelected ? scope.Window : null;
                    (int First, int Second)? transform = name is "ui_resize_window" or "ui_move_window" && ReadWindowTransform(name, args, out var size) ? size : null;
                    var answer = await binding.ChangeWindowStateAsync(name, title, stateWindow, scope.InitialStateWindow, transform, Current, Handoff, cancellation.Token).ConfigureAwait(false);
                    return (string?)answer["status"] == "complete" && answer["data"] is JsonObject body ? WindowStateReply(state, body) :
                        WindowStateReply(state, null, (string?)answer["message"] ?? "Window state change could not be confirmed; do not automatically retry.");
                }
                if (gridRead is not null)
                    return await CallLegacyGridAsync(gridRead, args["action"].GetString()!, state, scope, binding, slot.LegacyStealthEffective, Current, cancellation.Token, actionDeadline?.Token ?? default)
                        .ConfigureAwait(false);
                if (IsLegacyDiscoveryTool(name))
                    return await CallLegacyDiscoveryAsync(name, args, state, scope, binding, Current, cancellation.Token).ConfigureAwait(false);
                if (name == "ui_invoke")
                    return await InvokeLegacySelectorAsync(args, state, scope, binding, Current, cancellation.Token, actionDeadline!.Token).ConfigureAwait(false);

                if (IsLegacyEventTool(name))
                    return await CallLegacyEventAsync(name, args, state, scope, binding, Current, cancellation.Token)
                        .ConfigureAwait(false);
                if (name == "ui_snapshot")
                    return await CallLegacySnapshotAsync(LegacySnapshotArguments(args), state, scope, binding, Current,
                        cancellation.Token).ConfigureAwait(false);
                if (name == "ui_take_annotated_screenshot")
                {
                    await slot.WaitForStealthRestoreAsync(cancellation.Token).ConfigureAwait(false);
                    return await CallLegacyAnnotatedScreenshotAsync(args, state, scope, binding, session, Current, Handoff, cancellation.Token).ConfigureAwait(false);
                }
                if (!TryReadLegacyScreenshot(args, out var options))
                    return LegacyError("Invalid screenshot arguments.", state);
                var compositorRoute = options.Route == ScreenshotRoute.CompositorFallback;
                CallToolResult ProvenanceUnavailable(string error = "Physical capture provenance is unavailable for the selected window")
                {
                    return Result(new
                    {
                        error, state, code = "PHYSICAL_CAPTURE_PROVENANCE_UNAVAILABLE",
                        next_actions = LegacyActions(state),
                        message = $"Error: {error}. Try one of the suggested next_actions.",
                    }, false);
                }
                var quality = ObservedWindowScreenshot.ConfiguredQuality;
                var previouslyObservedWindow = scope.Window;
                RetainedWindowScreenshot? image;
                try
                {
                    await BindInitialWindowOnceAsync(scope, binding, Current, cancellation.Token).ConfigureAwait(false);
                    image = await binding.CaptureObservedWindowPngAsync(scope.InitialStateWindow,
                        scope.WindowExplicitlySelected ? scope.Window : null, options, slot.LegacyStealthEffective,
                        Current, Handoff, quality, cancellation.Token, previouslyObservedWindow).ConfigureAwait(false);
                }
                catch (ObservedBitBltOutcomeUnknownException error)
                {
                    return LegacyBitBltOutcomeUnknown(error, state);
                }
                catch (ObservedCompositorRefusalException error)
                {
                    return ProvenanceUnavailable(error.Message);
                }
                catch (ArgumentOutOfRangeException error) when (error.ParamName == nameof(options))
                {
                    return LegacyError("Crop rectangle must be within the original raster bounds.", state);
                }
                catch (Exception error) when (error is IOException or UnauthorizedAccessException or
                    DllNotFoundException or EntryPointNotFoundException or BadImageFormatException or TypeInitializationException)
                {
                    return LegacyError("Could not encode or retain the captured window.", state);
                }
                if (image is null)
                {
                    if (options.Target.HasValue || compositorRoute) return ProvenanceUnavailable();
                    if (!Current()) return LegacyError("Window authority changed before image delivery.", state);
                    return LegacyError(slot.LegacyStealthEffective
                        ? "No usable nonactivating PNG is available for the originally observed window. If the window requires foreground rendering, call ui_bring_to_front and retry the capture."
                        : "No PNG is available for the originally observed window.", state);
                }
                var delivered = false;
                try
                {
                    var source = image.Provenance;
                    var guardedReceipt = source["method"] is not null;
                    var method = (source["method"] ?? source["captureMethod"])!;
                    var compositorFrame = compositorRoute && method.GetValue<string>() == "WindowsGraphicsCapture";
                    var typedBitBltFrame = !compositorRoute && method.GetValue<string>() == "BitBlt";
                    var grade = image.RawFile is null ? "preview_only" : typedBitBltFrame ? "typed_bitblt_fallback" :
                        compositorFrame ? "compositor_window_raster" : "lossless_raster";
                    var metadata = new JsonObject
                    {
                        ["width"] = image.Width,
                        ["height"] = image.Height,
                        ["preview_width"] = image.Width,
                        ["format"] = image.Format,
                        ["evidence_grade"] = grade,
                        ["state"] = state,
                        ["hwnd"] = source["hwnd"]!.DeepClone(),
                        ["process_id"] = source[guardedReceipt ? "process_id" : "processId"]!.DeepClone(),
                        ["preview_sha256"] = Convert.ToHexString(SHA256.HashData(image.Preview)).ToLowerInvariant(),
                    };
                    if (image.HdFile is { } hd)
                    {
                        metadata["hd_path"] = hd.CommittedPath;
                        metadata["sha256"] = hd.CommitResult!.Descriptor!.Sha256;
                    }
                    if (options.Evidence)
                    {
                        var dpi = source["dpi"]!.GetValue<int>();
                        metadata["method"] = method.DeepClone();
                        if (typedBitBltFrame && slot.LegacyStealthEffective) metadata["mode"] = "flash-focus";
                        if (source[guardedReceipt ? "flags" : "printWindowFlags"] is { } flags) metadata["flags"] = flags.DeepClone();
                        var clientRect = source[guardedReceipt ? "client_rect" : "clientRect"]!;
                        var windowBounds = source[guardedReceipt ? "window_bounds" : "windowBounds"]!;
                        if (guardedReceipt && !typedBitBltFrame && !compositorRoute)
                        {
                            static JsonObject Edges(JsonNode bounds) => new()
                            {
                                ["left"] = bounds["left"]!.DeepClone(), ["top"] = bounds["top"]!.DeepClone(),
                                ["right"] = bounds["right"]!.DeepClone(), ["bottom"] = bounds["bottom"]!.DeepClone(),
                            };
                            clientRect = Edges(clientRect);
                            windowBounds = Edges(windowBounds);
                        }
                        metadata["client_rect"] = clientRect.DeepClone();
                        metadata["window_bounds"] = windowBounds.DeepClone();
                        metadata["dpi"] = dpi;
                        JsonObject? captureMetadata = null;
                        if (image.RawFile is { } raw)
                        {
                            var rawWidth = source["width"]!.GetValue<int>();
                            var rawHeight = source["height"]!.GetValue<int>();
                            var scale = dpi / 96.0;
                            captureMetadata = new JsonObject
                            {
                                ["method"] = method.DeepClone(),
                                ["hwnd"] = source["hwnd"]!.DeepClone(),
                                ["client_rect"] = clientRect.DeepClone(),
                                ["dpi"] = dpi,
                                ["dpi_scale"] = scale,
                                ["physical_width"] = rawWidth,
                                ["physical_height"] = rawHeight,
                                ["logical_width"] = rawWidth / scale,
                                ["logical_height"] = rawHeight / scale,
                            };
                            metadata["capture_metadata"] = captureMetadata;
                            metadata["retention"] = "stop_cleanup_or_stale_gc_after_4h";
                            metadata["raw_path"] = raw.CommittedPath;
                            metadata["raw_sha256"] = raw.CommitResult!.Descriptor!.Sha256;
                            metadata["raw_mime"] = raw.MediaType;
                            metadata["raw_width"] = rawWidth;
                            metadata["raw_height"] = rawHeight;
                        }
                        if (compositorRoute || typedBitBltFrame)
                        {
                            foreach (var key in new[] { "fallback", "fallback_reason", "authority", "capture_authority", "source_api", "rop", "alternate_attempts",
                                "printwindow_classification", "printwindow_variance", "printwindow_analysis", "variance",
                                "capture_policy", "window_bounds", "capture_stability", "foreground", "bridge_assembly", "compositor" })
                            {
                                if (source[key] is not { } detail) continue;
                                if (key != "window_bounds") metadata[key] = detail.DeepClone();
                                if (captureMetadata is not null) captureMetadata[key] = detail.DeepClone();
                            }
                            if ((compositorFrame || typedBitBltFrame) && captureMetadata is not null)
                                captureMetadata["evidence_grade"] = grade;
                            if (typedBitBltFrame && captureMetadata is not null)
                            {
                                captureMetadata["process_id"] = source["process_id"]!.DeepClone();
                                if (!image.Comparison.HasValue)
                                    captureMetadata["raw_raster"] = new JsonObject
                                    {
                                        ["width"] = source["width"]!.DeepClone(), ["height"] = source["height"]!.DeepClone(),
                                        ["unit"] = "physical_px", ["coordinate_space"] = "window", ["raster_source"] = "BitBlt",
                                        ["bounds_source"] = "GetWindowRect",
                                    };
                            }
                        }
                        if (image.Comparison is { } comparison)
                            AddScreenshotComparison(metadata, captureMetadata, comparison, compositorFrame);
                        else
                            metadata["target_comparability"] = new JsonObject { ["status"] = "UNASSERTED" };

                        if (image.CropFile is { } cropped && options.Crop is { } crop)
                        {
                            metadata["crop_path"] = cropped.CommittedPath;
                            metadata["crop_sha256"] = cropped.CommitResult!.Descriptor!.Sha256;
                            metadata["crop_rect"] = new JsonObject
                            {
                                ["x"] = crop.X, ["y"] = crop.Y, ["width"] = crop.Width, ["height"] = crop.Height,
                            };
                            metadata["crop_width"] = crop.Width;
                            metadata["crop_height"] = crop.Height;
                        }
                    }
                    var result = new CallToolResult
                    {
                        ResultType = "complete",
                        Content = [
                            new ImageContentBlock { Data = Encoding.UTF8.GetBytes(Convert.ToBase64String(image.Preview)), MimeType = "image/webp" },
                            new TextContentBlock { Text = metadata.ToJsonString() }]
                    };
                    if (!image.IsCurrent()) return options.Target.HasValue || compositorRoute ? ProvenanceUnavailable() :
                        LegacyError("Window authority changed before image delivery.", state);
                    delivered = true;
                    return result;
                }
                finally
                {
                    if (!delivered) await image.DiscardAsync().ConfigureAwait(false);
                }
            }
            catch (OperationCanceledException) when (monitorRead && !cancellationToken.IsCancellationRequested && scope.Retirement.IsCancellationRequested)
            {
                return LegacyError("The selected window is no longer observable.", state);
            }
            finally
            {
                if (ownsWindowSample) scope.WindowSample.Release();
                _uiInvokeRequests.TryRemove(new KeyValuePair<RequestId, CancellationTokenSource>(requestId, cancellation));
            }
        }
    }
}
