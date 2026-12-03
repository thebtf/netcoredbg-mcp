using System.Globalization;
using System.Text.Json.Nodes;
using FlaUI.Core.AutomationElements;
using FlaUI.Core.Definitions;
using FlaUI.UIA3;

namespace FlaUIBridge.Commands;

/// <summary>
/// The two read-only provider tools on the bridge route: <c>ui_property</c> and
/// <c>ui_read_text</c>. Both reuse the discovery route's bound target, its scoped root
/// resolution and its traversal accounting, and neither emits an action target, changes
/// the selected window, or reads anything outside the selected root.
///
/// The payloads are the released ones: an input refusal is <c>FAIL</c> data, a property
/// read is <c>{status, property, value, source?, selector}</c> over the bounded element
/// row, a text read is <c>{text, source}</c>, and a miss is the released miss — the
/// release reports a property miss as <c>BLOCKED</c> and a text miss as an error.
/// </summary>
internal static partial class NativeUiLegacyDiscoveryCommand
{
    /// <summary>
    /// Converts a raise inside a read to the failure text the release surfaces: the
    /// bridge answers a throwing command as <c>Internal error: {message}</c>, and the
    /// released client prefixes that with <c>FlaUI bridge error: </c>. Every read that
    /// fails by raising goes through here, so the wording is derived once.
    /// </summary>
    private static ToolOutcome Raised(string message) => ToolOutcome.Failed(BridgeFailurePrefix + message);

    /// <summary>
    /// The released bridge <c>find_element</c> refusal for a search that names no
    /// criterion. The pywinauto profile words the same refusal differently, so it stays a
    /// per-profile string rather than one shared message.
    /// </summary>
    internal const string EmptyCriteriaText =
        "At least one search criterion required: automationId, name, controlType, or xpath";

    /// <summary>The Python client's prefix on a bridge-reported failure.</summary>
    private const string BridgeErrorPrefix = "FlaUI bridge error: ";

    /// <summary>
    /// The bridge's own failure text as the release surfaces it. A command that raises is
    /// answered as JSON-RPC <c>-32603</c> with <c>Internal error: {message}</c>, and the
    /// released client prefixes that with <c>FlaUI bridge error: </c>. A read that names
    /// nothing is such a raise, so its message keeps both prefixes.
    /// </summary>
    private const string BridgeFailurePrefix = "FlaUI bridge error: Internal error: ";

    /// <summary>
    /// One <c>ui_get_selected_item</c> read. The container is resolved through the released
    /// cascade, its selected items are read in the released priority (SelectionPattern, then
    /// a SelectionItem scan), and the first selected item's published row carries its index.
    ///
    /// This is a read: no item is selected, focused, scrolled into view or clicked, and the
    /// container itself is never returned — an empty selection answers the released
    /// <c>index: -1</c> row.
    /// </summary>
    private static ToolOutcome ObserveSelectedItem(
        UIA3Automation automation, int pid, List<AutomationElement> windows, WindowScope scope, JsonObject arguments)
    {
        if (!TryReadSelectedItemArguments(arguments, out var automationId, out var rootId, out var xpath))
            return ToolOutcome.Refused(RefusedUnreadable);

        var rootFailure = ResolveSearchRoot(scope, rootId, pid, windows, out var searchRoot, out var rootError);
        if (rootFailure is not null)
            return ToolOutcome.Refused(rootFailure);
        if (rootError is not null)
            return ToolOutcome.Failed(rootError);

        var boundary = new NativeRootBoundary(windows, scope.Root);
        var walk = DiscoveryWalk.For(windows.Count);

        AutomationElement container;
        try
        {
            // The published signature names the container by AutomationId; the XPath arm is
            // the released backstop for a caller that supplies one instead.
            container = string.IsNullOrEmpty(xpath)
                ? FirstBoundMatch(searchRoot, automationId, null, null, pid, boundary, walk)
                  ?? throw new InvalidOperationException($"Element not found. Search: automationId='{automationId}'")
                : ScopedDiscoveryXPath.Select(searchRoot, pid, xpath, node => !boundary.IsContentOfRoot(node),
                    firstOnly: true).FirstOrDefault()
                  ?? throw new InvalidOperationException($"Element not found. Search: xpath='{xpath}'");
        }
        catch (InvalidOperationException ex)
        {
            return ToolOutcome.Failed(ex.Message);
        }
        catch (ArgumentException ex)
        {
            return ToolOutcome.Failed(ex.Message);
        }
        catch (Exception)
        {
            return ToolOutcome.Refused(RefusedUnreadable);
        }

        var (selected, method) = SelectedItems(automation, container, pid, boundary, walk);
        if (selected.Count == 0)
            return ToolOutcome.Success(NativeUiSelectionContract.EmptyPayload(method), null, null) with
            {
                Window = scope
            };

        var item = selected[0];
        JsonObject row;
        try
        {
            row = ElementCommands.BuildElementInfo(item, includePatterns: false);
        }
        catch (Exception)
        {
            return ToolOutcome.Refused(RefusedUnreadable);
        }

        var index = IndexOfTarget(automation, container, item, pid, boundary, walk);
        return ToolOutcome.Success(NativeUiSelectionContract.SelectedPayload(row, index, selected.Count, method),
            null, null) with
        { Window = scope };
    }

    /// <summary>
    /// The released <c>ui_get_selected_item</c> arguments: the container's AutomationId, an
    /// optional scoping root, and an optional XPath. Every other key is refused here.
    /// </summary>
    private static bool TryReadSelectedItemArguments(JsonObject arguments, out string automationId,
        out string? rootId, out string? xpath)
    {
        rootId = null;
        xpath = null;
        automationId = Text(arguments, "automation_id") ?? string.Empty;
        if (automationId.Length == 0 ||
            arguments.Any(pair => !NativeUiSelectionContract.Publishes(pair.Key)))
            return false;
        if (!OptionalSelector(arguments, "root_id", ref rootId) || !OptionalSelector(arguments, "xpath", ref xpath))
            return false;
        return true;
    }

    /// <summary>
    /// The released selection reader: the container's own SelectionPattern first, and only a
    /// scan of its selectable targets when that pattern is absent or reports nothing. The
    /// scan reports <c>SelectionItemPatternScan</c>, exactly as the release names it.
    /// </summary>
    private static (List<AutomationElement> Selected, string Method) SelectedItems(
        UIA3Automation automation, AutomationElement container, int pid, NativeRootBoundary boundary,
        DiscoveryWalk walk)
    {
        try
        {
            if (container.Patterns.Selection.TryGetPattern(out var selection))
            {
                var chosen = selection.Selection.ValueOrDefault ?? [];
                if (chosen.Length > 0)
                {
                    return ([.. chosen.Where(item => item.Properties.ProcessId.TryGetValue(out var itemPid) &&
                        itemPid == pid)], NativeUiSelectionContract.MethodSelectionPattern);
                }
            }
        }
        catch (Exception)
        {
            // The pattern reported nothing usable; the released code falls through to the scan.
        }

        var scanned = SelectionTargets(automation, container, pid, boundary, walk)
            .Where(IsSelected)
            .ToList();
        return (scanned, NativeUiSelectionContract.MethodSelectionItemScan);
    }

    /// <summary>
    /// The released <c>SelectionTargets</c> order — row-like children, then selectable
    /// children, then row-like descendants, then every child — with every candidate checked
    /// against the bound process and the selected root first.
    /// </summary>
    private static List<AutomationElement> SelectionTargets(
        UIA3Automation automation, AutomationElement container, int pid, NativeRootBoundary boundary,
        DiscoveryWalk walk)
    {
        var children = BoundChildren(container, int.MaxValue, pid, boundary, walk);
        var rows = children.Where(IsRowLike).ToList();
        if (rows.Count > 0)
            return rows;

        var selectable = children.Where(child => child.Patterns.SelectionItem.TryGetPattern(out _)).ToList();
        if (selectable.Count > 0)
            return selectable;

        var descendants = container.FindAllDescendants()
            .Where(child => !boundary.IsContentOfRoot(child) ? false :
                child.Properties.ProcessId.TryGetValue(out var childPid) && childPid == pid && IsRowLike(child))
            .ToList();
        return descendants.Count > 0 ? descendants : children;
    }

    private static bool IsRowLike(AutomationElement element)
    {
        var controlType = element.ControlType;
        return controlType == ControlType.DataItem || controlType == ControlType.Custom ||
            controlType == ControlType.ListItem;
    }

    private static bool IsSelected(AutomationElement element)
    {
        try
        {
            return element.Patterns.SelectionItem.TryGetPattern(out var pattern) && pattern.IsSelected.Value;
        }
        catch (Exception)
        {
            return false;
        }
    }

    /// <summary>
    /// The released index of one selected target: its position in the same target list the
    /// reader used, by runtime identity. A target the list no longer holds reports <c>-1</c>
    /// rather than a guessed position.
    /// </summary>
    private static int IndexOfTarget(
        UIA3Automation automation, AutomationElement container, AutomationElement target, int pid,
        NativeRootBoundary boundary, DiscoveryWalk walk)
    {
        var targets = SelectionTargets(automation, container, pid, boundary, walk);
        var wanted = RuntimeIdentity(target);
        for (var index = 0; index < targets.Count; index++)
        {
            var candidate = RuntimeIdentity(targets[index]);
            if (wanted is not null && candidate is not null && wanted.SequenceEqual(candidate))
                return index;
        }

        return -1;
    }

    private static int[]? RuntimeIdentity(AutomationElement element)
    {
        try
        {
            return element.Properties.RuntimeId.ValueOrDefault;
        }
        catch (Exception)
        {
            return null;
        }
    }

    /// <summary>
    /// One <c>ui_property</c> read. A text-family property runs the multi-strategy text
    /// reader; every other name reads the published element row. A miss carries the
    /// released miss so the host can report it in the shape the release uses.
    /// </summary>
    private static ToolOutcome ObserveProperty(
        UIA3Automation automation, int pid, List<AutomationElement> windows, WindowScope scope, JsonObject arguments)
    {
        if (!NativeUiPropertyContract.TryReadPropertyArguments(arguments, out var request))
            return ToolOutcome.Refused(RefusedUnreadable);
        if (NativeUiPropertyContract.PropertyInputPayload(request) is { } invalid)
            return ToolOutcome.Success(invalid, null, null) with
            {
                Window = scope
            };

        var selector = NativeUiPropertyContract.Selector(request);
        var property = request.Property ?? string.Empty;
        var textRead = NativeUiPropertyContract.IsTextProperty(property);
        var rootFailure = ResolveSearchRoot(scope, request.RootId, pid, windows, out var searchRoot, out var rootError);
        if (rootFailure is not null)
            return ToolOutcome.Refused(rootFailure);
        if (rootError is not null)
            return ToolOutcome.Failed(rootError);

        var boundary = new NativeRootBoundary(windows, scope.Root);
        AutomationElement? element;
        var walk = DiscoveryWalk.For(windows.Count);
        try
        {
            element = textRead
                ? CascadeElement(automation, searchRoot, request, pid, boundary, walk)
                : FindElementByCriteria(searchRoot, request, pid, boundary, walk);
        }
        catch (ArgumentException ex)
        {
            return Raised(ex.Message);
        }
        catch (InvalidOperationException ex)
        {
            return Raised(ex.Message);
        }
        catch (Exception)
        {
            return ToolOutcome.Refused(RefusedUnreadable);
        }

        if (element is null)
        {
            // The release's text reader raises, and its caller turns that into a blocked
            // selector carrying the bridge message. Its element reader returns the
            // released found=false row instead, which is not a selector miss: the
            // property payload reports it with a null value.
            if (textRead)
            {
                return ToolOutcome.Success(NativeUiPropertyContract.SelectorBlocked(selector, new JsonObject
                {
                    ["status"] = "BLOCKED",
                    ["reason"] = BridgeFailurePrefix + MissingElementText(request),
                }), null, null) with
                { Window = scope };
            }

            var missing = new JsonObject
            {
                ["found"] = false,
                ["searchRootName"] = SafeText(() => searchRoot.Name),
                ["searchRootAutomationId"] = SafeText(() => searchRoot.AutomationId),
                ["searchRootOffscreen"] = SafeBool(() => searchRoot.Properties.IsOffscreen.ValueOrDefault),
                ["processId"] = pid,
                ["topLevelWindowCount"] = windows.Count,
            };
            return ToolOutcome.Success(
                NativeUiPropertyContract.PropertyResult(selector, property, null, null, missing), null, null) with
            { Window = scope };
        }

        if (textRead)
        {
            if (!TryReadText(automation, element, pid, boundary, windows.Count, out var text, out var source))
                return ToolOutcome.Refused(RefusedUnreadable);
            return ToolOutcome.Success(
                NativeUiPropertyContract.PropertyResult(selector, property, JsonValue.Create(text), source),
                null, null) with
            { Window = scope };
        }

        JsonObject info;
        try
        {
            info = ElementCommands.BuildElementInfo(element);
        }
        catch (Exception)
        {
            return ToolOutcome.Refused(RefusedUnreadable);
        }

        return ToolOutcome.Success(NativeUiPropertyContract.PropertyResult(selector, property,
            NativeUiPropertyContract.PublishedValue(info, property), null, info), null, null) with
        { Window = scope };
    }

    /// <summary>
    /// One <c>ui_read_text</c> read. The released reader raises for a selector that
    /// resolves nothing, and the released surface reports that as an error rather than a
    /// payload, so the miss becomes an error here.
    /// </summary>
    private static ToolOutcome ObserveText(
        UIA3Automation automation, int pid, List<AutomationElement> windows, WindowScope scope, JsonObject arguments)
    {
        if (!NativeUiPropertyContract.TryReadTextArguments(arguments, out var request))
            return ToolOutcome.Refused(RefusedUnreadable);

        var rootFailure = ResolveSearchRoot(scope, request.RootId, pid, windows, out var searchRoot, out var rootError);
        if (rootFailure is not null)
            return ToolOutcome.Refused(rootFailure);
        if (rootError is not null)
            return ToolOutcome.Failed(rootError);

        var boundary = new NativeRootBoundary(windows, scope.Root);
        AutomationElement? element;
        try
        {
            element = CascadeElement(automation, searchRoot, request, pid, boundary, DiscoveryWalk.For(windows.Count));
        }
        catch (ArgumentException ex)
        {
            return Raised(ex.Message);
        }
        catch (InvalidOperationException ex)
        {
            return Raised(ex.Message);
        }
        catch (Exception)
        {
            return ToolOutcome.Refused(RefusedUnreadable);
        }

        if (element is null)
            return Raised(MissingElementText(request));
        if (!TryReadText(automation, element, pid, boundary, windows.Count, out var text, out var source))
            return ToolOutcome.Refused(RefusedUnreadable);
        return ToolOutcome.Success(NativeUiPropertyContract.ReadTextPayload(text, source), null, null) with
        { Window = scope };
    }

    /// <summary>
    /// The released <c>FindElementCascade</c> priority for the text reader:
    /// AutomationId, then XPath, then name and/or control type. Every stage stays inside
    /// the selected root: a match outside it is not this root's element.
    /// </summary>
    private static AutomationElement? CascadeElement(
        UIA3Automation automation, AutomationElement root, in PropertyRequest request, int pid,
        NativeRootBoundary boundary, DiscoveryWalk walk) =>
        CascadeElement(automation, root, request.AutomationId, request.Name, request.ControlType, request.XPath, pid,
            boundary, walk);

    private static AutomationElement? CascadeElement(
        UIA3Automation automation, AutomationElement root, in TextRequest request, int pid,
        NativeRootBoundary boundary, DiscoveryWalk walk) =>
        CascadeElement(automation, root, request.AutomationId, request.Name, null, request.XPath, pid, boundary, walk);

    private static AutomationElement? CascadeElement(
        UIA3Automation automation, AutomationElement root, string? automationId, string? name,
        string? controlType, string? xpath, int pid, NativeRootBoundary boundary, DiscoveryWalk walk)
    {
        if (!string.IsNullOrEmpty(automationId))
        {
            var match = FirstBoundMatch(root, automationId, null, null, pid, boundary, walk);
            if (match is not null)
                return match;
        }

        if (!string.IsNullOrEmpty(xpath))
        {
            var matches = ScopedDiscoveryXPath.Select(root, pid, xpath, node => !boundary.IsContentOfRoot(node),
                firstOnly: true);
            if (matches.Count != 0)
                return matches[0];
        }

        if (string.IsNullOrEmpty(name) && string.IsNullOrEmpty(controlType))
            return null;
        return FirstBoundMatch(root, null, name, ControlTypeOf(controlType), pid, boundary, walk);
    }

    /// <summary>
    /// The released bridge <c>find_element</c> lookup for a named property: every
    /// supplied criterion must hold, and XPath is used only when no ordinary criterion is
    /// supplied. A property read with a <c>root_id</c> and nothing else is the released
    /// empty-criteria refusal — the bridge names the four criteria it accepts instead of
    /// returning the root, which is the pywinauto behaviour.
    /// </summary>
    private static AutomationElement? FindElementByCriteria(
        AutomationElement root, in PropertyRequest request, int pid, NativeRootBoundary boundary, DiscoveryWalk walk)
    {
        if (!string.IsNullOrEmpty(request.AutomationId) || !string.IsNullOrEmpty(request.Name) ||
            !string.IsNullOrEmpty(request.ControlType))
        {
            return FirstBoundMatch(root, request.AutomationId, request.Name, ControlTypeOf(request.ControlType), pid,
                boundary, walk);
        }

        if (string.IsNullOrEmpty(request.XPath))
            throw new ArgumentException(EmptyCriteriaText);
        var matches = ScopedDiscoveryXPath.Select(root, pid, request.XPath, node => !boundary.IsContentOfRoot(node),
            firstOnly: true);
        return matches.Count == 0 ? null : matches[0];
    }

    private static ControlType? ControlTypeOf(string? controlType)
    {
        if (string.IsNullOrEmpty(controlType))
            return null;
        if (!Enum.TryParse<ControlType>(controlType, true, out var parsed) ||
            !Enum.IsDefined(typeof(ControlType), parsed))
            throw new ArgumentException($"Unknown controlType: {controlType}");
        return parsed;
    }

    /// <summary>
    /// The released not-found text for the text reader: the search description, in the
    /// released order, so a refusal names exactly what was searched for.
    /// </summary>
    private static string MissingElementText(in PropertyRequest request) =>
        "Element not found. Search: " + SearchText(request.AutomationId, request.XPath, request.Name,
            request.ControlType);

    private static string MissingElementText(in TextRequest request) =>
        "Element not found. Search: " + SearchText(request.AutomationId, request.XPath, request.Name, null);

    private static string SearchText(string? automationId, string? xpath, string? name, string? controlType)
    {
        var parts = new List<string>(4);
        if (!string.IsNullOrEmpty(automationId)) parts.Add($"automationId='{automationId}'");
        if (!string.IsNullOrEmpty(xpath)) parts.Add($"xpath='{xpath}'");
        if (!string.IsNullOrEmpty(name)) parts.Add($"name='{name}'");
        if (!string.IsNullOrEmpty(controlType)) parts.Add($"controlType='{controlType}'");
        return parts.Count > 0 ? string.Join(", ", parts) : "(no criteria)";
    }

    /// <summary>
    /// The released multi-strategy text read over the FlaUI profile order. A strategy
    /// that throws or does not apply is stepped over, exactly as the release does; the
    /// visible-descendant pass stays inside the selected root and inside the traversal
    /// budget, and <paramref name="text"/> is empty with source <c>None</c> when no
    /// strategy answers.
    /// </summary>
    private static bool TryReadText(UIA3Automation automation, AutomationElement element, int pid,
        NativeRootBoundary boundary, int rootCount, out string text, out string source)
    {
        try
        {
            return NativeUiPropertyContract.TryReadFirstText(NativeUiPropertyContract.BridgeStrategies,
                strategy => ReadStrategy(element, strategy), () => DescendantText(automation, element, pid, boundary,
                    rootCount), out text, out source);
        }
        catch (Exception)
        {
            text = string.Empty;
            source = "None";
            return false;
        }
    }

    private static string? ReadStrategy(AutomationElement element, string strategy)
    {
        try
        {
            switch (strategy)
            {
                case "ValuePattern":
                    return element.Patterns.Value.IsSupported
                        ? element.Patterns.Value.Pattern.Value.ValueOrDefault
                        : null;
                case "TextPattern":
                    return element.Patterns.Text.IsSupported
                        ? element.Patterns.Text.Pattern.DocumentRange.GetText(-1)
                        : null;
                case "Name":
                    return element.Name;
                case "LegacyIAccessible.Name":
                    return element.Patterns.LegacyIAccessible.IsSupported
                        ? element.Patterns.LegacyIAccessible.Pattern.Name.ValueOrDefault
                        : null;
                case "LegacyIAccessible.Value":
                    return element.Patterns.LegacyIAccessible.IsSupported
                        ? element.Patterns.LegacyIAccessible.Pattern.Value.ValueOrDefault
                        : null;
                default:
                    return null;
            }
        }
        catch (Exception)
        {
            return null;
        }
    }

    /// <summary>
    /// The released visible-descendant text: the names of the Text descendants, joined
    /// with one space. Only content of the selected root is read, and the walk fails
    /// closed if it would exceed the observation budget instead of publishing a shorter
    /// text than the tree holds.
    /// </summary>
    private static string DescendantText(UIA3Automation automation, AutomationElement element, int pid,
        NativeRootBoundary boundary, int rootCount)
    {
        var walk = DiscoveryWalk.For(rootCount);
        var pending = new Stack<AutomationElement>();
        foreach (var child in Children(element))
            pending.Push(child);
        var texts = new List<string>();
        while (pending.Count != 0)
        {
            var current = pending.Pop();
            if (!walk.TryAdmit())
                throw new InvalidOperationException("The bounded text read did not cover the selected window.");
            if (!current.Properties.ProcessId.TryGetValue(out var childPid) || childPid != pid)
                throw new InvalidOperationException("An element outside the bound process was observed.");
            if (!boundary.IsContentOfRoot(current))
                continue;
            try
            {
                if (current.ControlType == FlaUI.Core.Definitions.ControlType.Text &&
                    current.Name is { Length: > 0 } name)
                    texts.Add(name);
            }
            catch (Exception)
            {
                // A descendant whose type or name cannot be read contributes no text.
            }

            foreach (var child in Children(current))
                pending.Push(child);
        }

        return texts.Count > 0 ? string.Join(" ", texts) : string.Empty;
    }

    private static AutomationElement[] Children(AutomationElement element)
    {
        try
        {
            return element.FindAllChildren();
        }
        catch (Exception)
        {
            return [];
        }
    }

    /// <summary>
    /// Small, closed property map for the two reads: the released accepted names and the
    /// published row keys, kept here so the bridge and the host cannot drift apart.
    /// </summary>
    internal static string AcceptedPropertiesText()
    {
        var parts = new List<string>(NativeUiPropertyContract.AcceptedPropertyNames.Length);
        foreach (var name in NativeUiPropertyContract.AcceptedPropertyNames)
            parts.Add(name);
        return string.Join(", ", parts);
    }

    internal static string Invariant(int value) => value.ToString(CultureInfo.InvariantCulture);
}
