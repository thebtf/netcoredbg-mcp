using System.Collections.Immutable;
using System.Diagnostics.CodeAnalysis;
using System.Globalization;
using System.Text.Json;
using System.Text.Json.Nodes;
using FlaUIBridge.Commands;
using NetCoreDbg.Mcp.Stateless.NativeUi;
using static NetCoreDbg.Mcp.Stateless.NativeUi.NativePhysicalClick;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal sealed class LegacySmokeDragPlan
{
    internal sealed record Selector(string? Id, string? Name, string? Type, string? Root, string? XPath)
    {
        internal JsonObject ToWire()
        {
            var result = new JsonObject();
            if (Id is not null) result["automation_id"] = Id;
            if (Name is not null) result["name"] = Name;
            if (Type is not null) result["control_type"] = Type;
            if (Root is not null) result["root_id"] = Root;
            if (XPath is not null) result["xpath"] = XPath;
            return result;
        }
    }

    internal abstract record Endpoint
    {
        internal sealed record Point(Waypoint Position) : Endpoint;
        internal sealed record Element(Selector Selector) : Endpoint;
        internal sealed record Cached(string? Id, WindowRect? Bounds) : Endpoint;
        internal sealed record Row(Selector Selector, int? Index, string? Identity, JsonObject IdentityOptions,
            Reveal? Reveal) : Endpoint;
        internal sealed record Guarded(Selector Parent, Selector Predicate, int MaximumNodes) : Endpoint;

        internal Selector? Scope => this switch
        {
            Element element => element.Selector, Row row => row.Selector, Point point => point.Position.Viewport, _ => null,
        };
    }

    internal sealed record Reveal(int? MaxScrolls, int? ScrollSettleMs, ImmutableArray<string> Columns);
    internal enum Anchor { Screen, Source, Drop, Viewport }
    internal readonly record struct Waypoint(Anchor Anchor, double X, double Y, int? HoldMs, Selector? Viewport);

    private LegacySmokeDragPlan(Endpoint source, Endpoint drop, ImmutableArray<Waypoint> path,
        ImmutableArray<string> modifiers, bool escape, int duration, JsonObject identity, JsonObject expect,
        JsonObject action)
    {
        Source = source;
        Drop = drop;
        Path = path;
        Modifiers = modifiers;
        Escape = escape;
        Duration = duration;
        Identity = identity;
        Expect = expect;
        Action = action;
    }

    internal Endpoint Source { get; }
    internal Endpoint Drop { get; }
    internal ImmutableArray<Waypoint> Path { get; }
    internal ImmutableArray<string> Modifiers { get; }
    internal bool Escape { get; }
    internal JsonObject Identity { get; }
    internal JsonObject Expect { get; }
    internal JsonObject Action { get; }
    internal int Duration { get; }
    internal bool PathAware => Escape || Path.Length > 2 || Path.Any(point => point.HoldMs.HasValue);
    internal bool UsesHeldGridRoute => !Escape && Source is Endpoint.Row from && Drop is Endpoint.Row { Reveal: not null } to &&
        from.Selector == to.Selector && Path.Length <= 2 && Path.All(point => point.Anchor is Anchor.Source or Anchor.Drop);

    internal static bool TryParse(JsonObject action, [NotNullWhen(true)] out LegacySmokeDragPlan? plan, out string? reason)
    {
        plan = null;
        reason = "invalid drag source";
        if (action["source"] is not (null or JsonObject) || !ValidSelectorFields(action["selector"])) return false;
        var sourceNode = action["source"] as JsonObject ?? new JsonObject();
        if (!ValidSelectorFields(sourceNode["selector"]) || !ValidSelectorFields(sourceNode)) return false;
        reason = "invalid drag identity";
        if (action["identity"] is not (null or JsonObject)) return false;
        var identity = NormalizeIdentity(action["identity"] as JsonObject);
        reason = "invalid drag source";
        var sourceSelector = ReadSelector(sourceNode["selector"] as JsonObject) ?? ReadSelector(sourceNode) ?? ReadSelector(action["selector"] as JsonObject);
        if (ReadEndpoint(sourceNode, sourceSelector, identity, action, source: true) is not { } source) return false;
        if (True(action["ensure_visible"]) && source is not Endpoint.Row)
        {
            reason = "ensure-visible requires a DataGrid row drag source";
            return false;
        }
        reason = "invalid drag path";
        if (action["path"] is not JsonArray { Count: > 0 } rawPath) return false;
        reason = "invalid drag drop";
        if (action["drop"] is not (null or JsonObject)) return false;
        var dropNode = action["drop"] as JsonObject;
        bool defaultDrop = dropNode is null || dropNode.Count == 0;
        dropNode = defaultDrop ? rawPath[^1] as JsonObject : dropNode;
        if (dropNode is null || !ValidSelectorFields(dropNode["selector"]) || !ValidSelectorFields(dropNode)) return false;
        var dropSelector = ReadSelector(dropNode["selector"] as JsonObject) ?? ReadSelector(dropNode);
        if (ReadEndpoint(dropNode, dropSelector, identity, dropNode, source: false, source.Scope) is not { } drop ||
            drop is Endpoint.Point { Position.Anchor: Anchor.Source } && source is not Endpoint.Guarded ||
            drop is Endpoint.Point { Position.Anchor: Anchor.Drop }) return false;

        reason = "invalid drag waypoint";
        var path = ImmutableArray.CreateBuilder<Waypoint>(rawPath.Count);
        foreach (var node in rawPath)
        {
            if (node is not JsonObject item || !ValidSelectorFields(item["selector"]) || !ValidSelectorFields(item) ||
                ReadWaypoint(item, ReadSelector(item["selector"] as JsonObject) ?? ReadSelector(item) ?? source.Scope ?? drop.Scope) is not { } point)
                return false;
            path.Add(point);
        }
        var sourceCoordinates = (source as Endpoint.Point)?.Position;
        var firstExplicit = sourceCoordinates ?? path[0];
        var lastExplicit = dropNode.ContainsKey("x") && drop is Endpoint.Point endpoint ? endpoint.Position : path[^1];
        if (firstExplicit.Anchor == Anchor.Screen && lastExplicit.Anchor == Anchor.Screen &&
            firstExplicit.X == lastExplicit.X && firstExplicit.Y == lastExplicit.Y)
        {
            reason = "zero-distance drag route";
            return false;
        }

        reason = "invalid drag modifier";
        var modifiers = ImmutableArray.CreateBuilder<string>();
        if (LegacyRuntimeSmokeV2.Truth(action["modifiers"]))
        {
            if (action["modifiers"] is not JsonArray keys) return false;
            foreach (var key in keys)
            {
                var modifier = Text(key)?.ToLowerInvariant() switch
                {
                    "control" or "ctrl" => "ctrl", "windows" or "win" => "win", "shift" => "shift", "alt" => "alt", _ => null,
                };
                if (modifier is null) return false;
                modifiers.Add(modifier);
            }
        }
        reason = "invalid drag cancel request";
        if (action["cancel"] is not (null or JsonObject)) return false;
        var cancel = (action["cancel"] as JsonObject)?["key"];
        if (cancel is not null && Text(cancel)?.ToLowerInvariant() is not ("escape" or "esc"))
        {
            reason = "unsupported drag cancel key";
            return false;
        }
        var duration = Math.Max(1, Integer(action["duration_ms"], coerce: true) ?? 200);
        if (duration is < 20 or > 60_000)
        {
            reason = "drag duration is outside the released safety floor or caller deadline";
            return false;
        }
        var expect = action["expect"] as JsonObject;
        if (expect is null && LegacyRuntimeSmokeV2.Truth(action["expect"]))
        {
            reason = "invalid drag expectation";
            return false;
        }
        plan = new(source, drop, path.MoveToImmutable(), modifiers.ToImmutable(), cancel is not null, (int)duration,
            identity, expect ?? new JsonObject(), action);
        if (plan.UsesHeldGridRoute && dropNode["row_index"] is { } heldIndex && !JsonIntegerInput.TryRead(heldIndex, out _) &&
            !long.TryParse(Text(heldIndex), NumberStyles.Integer, CultureInfo.InvariantCulture, out _))
        {
            plan = null;
            reason = "invalid held Grid drag target index";
            return false;
        }
        reason = null;
        return true;
    }

    private static Endpoint? ReadEndpoint(JsonObject node, Selector? selector, JsonObject identity, JsonObject options,
        bool source, Selector? viewportFallback = null)
    {
        string[] kinds = ["row_index", "row_identity", "cached_element", "point", "guarded_child"];
        var present = kinds.Where(key => node[key] is not null).ToArray();
        if (present.Length > 1) return null;
        var kind = present.FirstOrDefault();
        if (!source && node.ContainsKey("x") && node.ContainsKey("y"))
        {
            if (ReadWaypoint(node, selector ?? viewportFallback) is { } point) return new Endpoint.Point(point);
            return null;
        }
        if (!source && node["kind"] is { } explicitKind && Text(explicitKind) != (kind ?? "selector")) return null;
        switch (kind)
        {
            case "guarded_child":
                if (source && node.Count != 1 || node[kind] is not JsonObject { Count: 3 } guard ||
                    ReadGuard(guard["parent"]) is not { } parent || ReadGuard(guard["predicate"]) is not { } predicate ||
                    !StrictInteger(guard["maximum_nodes"], out var budget) || budget is < 1 or > 4096) return null;
                return new Endpoint.Guarded(parent, predicate, budget);
            case "row_index":
            case "row_identity":
                if (selector is null || selector.XPath is not null) return null;
                var index = kind == "row_index" ? RowIndex(node[kind], source) : null;
                var key = kind == "row_identity" && LegacyRuntimeSmokeV2.Truth(node[kind]) ? LegacyRuntimeSmokeV2.PyString(node[kind]) : null;
                if (index is null && key is null) return null;
                var rowIdentity = !source && node["identity"] is JsonObject dropIdentity ? NormalizeIdentity(dropIdentity) : identity;
                var reveal = True(options["ensure_visible"]) ? new Reveal(
                    ProviderInteger(options["max_scrolls"], NativeUiGridContract.MaximumScrolls),
                    ProviderInteger(options["scroll_settle_ms"], NativeUiGridContract.MaximumScrollSettleMs),
                    options["columns"] is JsonArray columns
                        ? [.. columns.Where(LegacyRuntimeSmokeV2.Truth).Select(LegacyRuntimeSmokeV2.PyString)]
                        : IdentityColumns(rowIdentity)) : null;
                return new Endpoint.Row(selector, index, key, rowIdentity, reveal);
            case "cached_element":
                if (node[kind] is JsonObject cached)
                {
                    if (ReadBounds(cached) is not { } bounds) return null;
                    return new Endpoint.Cached(Text(cached["automation_id"]) ?? Text(cached["automationId"]) ?? Text(cached["id"]), bounds);
                }
                return LegacyRuntimeSmokeV2.Truth(node[kind]) ? new Endpoint.Cached(LegacyRuntimeSmokeV2.PyString(node[kind]), null) : null;
            case "point":
                return node[kind] is JsonObject pointShape && ReadWaypoint(pointShape, null) is { Anchor: Anchor.Screen } coordinate
                    ? new Endpoint.Point(coordinate) : null;
            default:
                return selector is null ? null : new Endpoint.Element(selector);
        }
    }

    private static Selector? ReadGuard(JsonNode? value) => value is JsonObject { Count: > 0 } fields && fields.All(pair =>
        (pair.Key is "automation_id" or "name" or "control_type") && Text(pair.Value) is { Length: > 0 }) ? ReadSelector(fields) : null;

    private static bool ValidSelectorFields(JsonNode? value) => value is null || value is JsonObject fields && fields.All(pair =>
        pair.Key is not ("automation_id" or "automationId" or "name" or "control_type" or "controlType" or "root_id" or "rootAutomationId" or "xpath") ||
        pair.Value is null || Text(pair.Value) is not null);

    private static Selector? ReadSelector(JsonObject? fields)
    {
        if (fields is null) return null;
        var id = Nonblank(fields["automation_id"]) ?? Nonblank(fields["automationId"]);
        var name = Nonblank(fields["name"]);
        var type = Nonblank(fields["control_type"]) ?? Nonblank(fields["controlType"]);
        var root = Nonblank(fields["root_id"]) ?? Nonblank(fields["rootAutomationId"]);
        var path = Nonblank(fields["xpath"]);
        return id is not null || name is not null || type is not null || path is not null ? new(id, name, type, root, path) : null;
    }

    private static Waypoint? ReadWaypoint(JsonObject point, Selector? viewport)
    {
        Anchor? anchor = (LegacyRuntimeSmokeV2.Truth(point["relative_to"]) ? Text(point["relative_to"]) : "screen") switch
        {
            "screen" => Anchor.Screen, "source" => Anchor.Source, "drop" or "target" => Anchor.Drop,
            "viewport" or "grid" when viewport is not null => Anchor.Viewport, _ => null,
        };
        if (anchor is null || !Number(point["x"], out var x) || !Number(point["y"], out var y) ||
            anchor == Anchor.Screen && Rounded(x, y) is null) return null;
        int? hold = point.ContainsKey("hold_ms") ? (int)Math.Clamp(Integer(point["hold_ms"], coerce: true) ?? 0, 0, int.MaxValue) : null;
        return new(anchor.Value, x, y, hold, anchor == Anchor.Viewport ? viewport : null);
    }

    private static int? RowIndex(JsonNode? node, bool source)
    {
        if (!source) return Integer(node, coerce: true) is >= 0 and <= int.MaxValue and var drop ? (int)drop : null;
        if (StrictInteger(node, out var number)) return number >= 0 ? number : null;
        var text = Text(node)?.Trim();
        return text is { Length: > 0 } && text[0] != '+' && int.TryParse(text, NumberStyles.AllowLeadingSign, CultureInfo.InvariantCulture, out number) && number >= 0 ? number : null;
    }

    private static bool StrictInteger(JsonNode? node, out int number)
    {
        number = 0;
        return node is JsonValue value && value.TryGetValue(out number);
    }

    private static int? ProviderInteger(JsonNode? node, int maximum) => Integer(node, coerce: true) is long value
        ? (int)Math.Clamp(value, 0, maximum) : null;

    private static long? Integer(JsonNode? node, bool coerce)
    {
        if (JsonIntegerInput.TryRead(node, out var integral)) return integral;
        if (!coerce || node is not JsonValue value) return null;
        if (value.TryGetValue<bool>(out var flag)) return flag ? 1 : 0;
        if (Text(node) is { } text) return long.TryParse(text, NumberStyles.Integer, CultureInfo.InvariantCulture, out integral) ? integral : null;
        return Number(node, out var number) ? (long)Math.Clamp(number, int.MinValue, int.MaxValue) : null;
    }

    private static bool Number(JsonNode? node, out double number)
    {
        number = 0;
        if (node is not JsonValue value) return false;
        return value.GetValueKind() switch
        {
            JsonValueKind.Number => (value.TryGetValue(out number) || double.TryParse(value.ToJsonString(), NumberStyles.Float,
                CultureInfo.InvariantCulture, out number)) && double.IsFinite(number),
            JsonValueKind.String => double.TryParse(Text(node), NumberStyles.Float, CultureInfo.InvariantCulture, out number) && double.IsFinite(number),
            JsonValueKind.True => (number = 1) == 1,
            JsonValueKind.False => true,
            _ => false,
        };
    }

    internal static bool True(JsonNode? node) => node is JsonValue value && value.TryGetValue<bool>(out var flag) && flag;
    internal static string? Text(JsonNode? node) => node is JsonValue value && value.TryGetValue<string>(out var text) ? text : null;
    private static string? Nonblank(JsonNode? node) => Text(node) is { } text && !string.IsNullOrWhiteSpace(text) ? text : null;

    private static JsonObject NormalizeIdentity(JsonObject? identity)
    {
        var result = new JsonObject();
        if (identity is null) return result;
        if (LegacyRuntimeSmokeV2.Truth(identity["column"])) result["column"] = LegacyRuntimeSmokeV2.PyString(identity["column"]);
        if (identity["columns"] is JsonArray fields)
            result["columns"] = new JsonArray(fields.Where(LegacyRuntimeSmokeV2.Truth)
                .Select(item => (JsonNode?)JsonValue.Create(LegacyRuntimeSmokeV2.PyString(item))).ToArray());
        else if (LegacyRuntimeSmokeV2.Truth(identity["columns"])) result["columns"] = LegacyRuntimeSmokeV2.PyString(identity["columns"]);
        return result;
    }

    internal static ImmutableArray<string> IdentityColumns(JsonObject identity) => new[] { Text(identity["column"]) }
        .Concat(identity["columns"] is JsonArray fields ? fields.Select(Text) : [Text(identity["columns"])])
        .OfType<string>().Distinct(StringComparer.Ordinal).ToImmutableArray();

    internal static WindowRect? ReadBounds(JsonObject value)
    {
        foreach (var key in new[] { "bounds", "rect", "grid_bounds", "viewport_bounds" })
        {
            if (value[key] is not JsonObject box || !Number(box["x"], out var x) || !Number(box["y"], out var y) ||
                !Number(box["width"], out var w) || !Number(box["height"], out var h)) continue;
            var point = Rounded(x, y);
            var size = Rounded(w, h);
            if (point is { } p && size is { X: > 0, Y: > 0 } s && (long)p.X + s.X <= int.MaxValue && (long)p.Y + s.Y <= int.MaxValue)
                return new(p.X, p.Y, p.X + s.X, p.Y + s.Y);
        }
        return null;
    }

    private static NativePhysicalClick.PhysicalClick? Rounded(double x, double y)
    {
        x = Math.Round(x);
        y = Math.Round(y);
        return x is >= int.MinValue and <= int.MaxValue && y is >= int.MinValue and <= int.MaxValue ? new((int)x, (int)y) : null;
    }

    private static NativePhysicalClick.PhysicalClick? Relative(Waypoint point, WindowRect bounds) =>
        Rounded(Axis(bounds.Left, bounds.Right, point.X), Axis(bounds.Top, bounds.Bottom, point.Y));

    internal static NativePhysicalClick.PhysicalClick Center(WindowRect bounds) => new(
        (int)(((long)bounds.Left + bounds.Right) / 2), (int)(((long)bounds.Top + bounds.Bottom) / 2));

    private static double Axis(int origin, int end, double value) => origin + (value is >= 0 and <= 1 ? ((double)end - origin) * value : value);

    internal static ShapedDragElement? ObservedElement(JsonObject? observation) =>
        NativeGestureObservation.TryRead(observation, out var bounds, out var runtimeId)
            ? new(new(bounds.Left, bounds.Top, bounds.Right, bounds.Bottom), [.. runtimeId]) : null;

    internal JsonObject? TryPrepare(JsonObject? sourceObservation, JsonObject? dropObservation,
        IReadOnlyList<JsonObject?> viewportObservations, JsonObject? sourceGrid, JsonObject? dropGrid, out string? reason)
    {
        reason = "The source or drop has no exact owned provider identity and bounds.";
        var source = ResolveEndpoint(Source, sourceObservation, sourceGrid, null);
        var target = ResolveEndpoint(Drop, dropObservation, dropGrid, source?.Point);
        if (source is not { } startPin || target is not { } to) return null;
        var first = Path[0];
        var last = Path[^1];
        if (first.Anchor == Anchor.Source && startPin.Element is { } startElement && Relative(first, startElement.Bounds) is { } start)
            startPin = startPin with { Point = start };
        if (last.Anchor == Anchor.Drop && to.Element is { } endElement && Relative(last, endElement.Bounds) is { } end)
            to = to with { Point = end };

        var points = new List<(NativePhysicalClick.PhysicalClick Point, int Hold)>();
        int steps;
        if (PathAware)
        {
            reason = "A drag waypoint could not be resolved in the original window.";
            for (var i = 0; i < Path.Length; i++)
            {
                var waypoint = Path[i];
                var point = waypoint.Anchor switch
                {
                    Anchor.Screen => Rounded(waypoint.X, waypoint.Y),
                    Anchor.Source => startPin.Element is { } element ? Relative(waypoint, element.Bounds) : startPin.Point,
                    Anchor.Drop => to.Element is { } element ? Relative(waypoint, element.Bounds) : to.Point,
                    Anchor.Viewport => ObservedElement(viewportObservations[i]) is { } element ? Relative(waypoint, element.Bounds) : null,
                    _ => null,
                };
                if (point is null) return null;
                points.Add((point.Value, waypoint.HoldMs ?? 0));
            }
            if (points[0].Point != startPin.Point) points.Insert(0, (startPin.Point, 0));
            else points[0] = (startPin.Point, 0);
            if (points[^1].Point != to.Point) points.Add((to.Point, 0));
            steps = points.Count - 1;
        }
        else
        {
            var dx = (long)to.Point.X - startPin.Point.X;
            var dy = (long)to.Point.Y - startPin.Point.Y;
            if (Math.Abs(dx) < 5 && Math.Abs(dy) < 5)
            {
                reason = "drag distance below WPF threshold";
                return null;
            }
            steps = Math.Max(10, Duration / 20);
            var ratio = 5 / Math.Sqrt((double)dx * dx + (double)dy * dy);
            var thresholdX = Math.Sign(dx) * Math.Max(Math.Abs((int)Math.Round(dx * ratio)), 1);
            var thresholdY = Math.Sign(dy) * Math.Max(Math.Abs((int)Math.Round(dy * ratio)), 1);
            if (Math.Abs(thresholdX) < 5 && Math.Abs(thresholdY) < 5)
            {
                if (Math.Abs(dx) >= Math.Abs(dy)) thresholdX = Math.Sign(dx) * 5;
                else thresholdY = Math.Sign(dy) * 5;
            }
            var threshold = new NativePhysicalClick.PhysicalClick(startPin.Point.X + thresholdX, startPin.Point.Y + thresholdY);
            points.Add((startPin.Point, 0));
            for (var i = 0; i < steps; i++)
            {
                double fraction = (double)i / (steps - 1);
                points.Add((new((int)(threshold.X + Math.Round(((long)to.Point.X - threshold.X) * fraction)),
                    (int)(threshold.Y + Math.Round(((long)to.Point.Y - threshold.Y) * fraction))), 0));
            }
        }
        reason = "The resolved drag leaves its admitted endpoint, has no movement, or exceeds the released caller deadline.";
        if (steps <= 0) return null;
        var delay = Math.Max(1, (int)Math.Round((double)Duration / steps));
        const int pointerDownSettleMs = 100;
        if (pointerDownSettleMs + (long)delay * steps + points.Sum(point => (long)point.Hold) > 60_000) return null;
        var schedule = points.Select((point, i) => new ShapedDragWaypoint(point.Point,
            i == 0 ? 0 : pointerDownSettleMs + (i - 1) * delay, point.Hold)).ToArray();
        var prepared = PrepareShapedDragArguments(startPin, to, schedule, Modifiers, Escape, delay);
        if (prepared is not null) reason = null;
        return prepared;
    }

    private static ShapedDragEndpoint? ResolveEndpoint(Endpoint endpoint, JsonObject? observation, JsonObject? grid,
        NativePhysicalClick.PhysicalClick? source)
    {
        var element = ObservedElement(observation);
        if (endpoint is Endpoint.Point point)
        {
            var waypoint = point.Position;
            return waypoint.Anchor switch
            {
                Anchor.Screen when Rounded(waypoint.X, waypoint.Y) is { } screen => new(screen),
                Anchor.Source when source is { } from && Rounded(from.X + waypoint.X, from.Y + waypoint.Y) is { } offset => new(offset),
                Anchor.Viewport when element is not null && Relative(waypoint, element.Bounds) is { } viewport => new(viewport, element),
                _ => null,
            };
        }
        if (element is null) return null;
        if (endpoint is not Endpoint.Row) return new(Center(element.Bounds), element);
        return ObservedElement(grid) is { } parent ? new(Center(element.Bounds), element, parent) : null;
    }
}
