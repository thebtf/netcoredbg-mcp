using System.Text.Json.Nodes;
using FlaUI.Core.AutomationElements;

namespace FlaUIBridge.Commands;

internal sealed partial class NativeUiActionCommand
{
    private JsonObject Realize(AutomationElement container, List<AutomationElement> windows, AutomationElement root)
    {
        if (!container.Patterns.ItemContainer.TryGetPattern(out var items))
            return NotRealized("container does not support ItemContainerPattern");

        var properties = _automation.PropertyLibrary.Element;
        var property = _request.ItemProperty switch
        {
            "AutomationId" => properties.AutomationId,
            "Name" => properties.Name,
            "ClassName" => properties.ClassName,
            _ => throw new InvalidOperationException("The realization property was not admitted."),
        };
        AutomationElement? item;
        try
        {
            item = items.FindItemByProperty(null, property, _request.ItemValue!);
        }
        catch (Exception error)
        {
            return NotRealized($"item not found (search error: {error.Message})");
        }
        if (item is null) return NotRealized("item not found");

        // A placeholder may expose only VirtualizedItemPattern. Do not read identity
        // or try to walk its parents until it has been realized by its owning provider.
        var needsRealization = item.Patterns.VirtualizedItem.TryGetPattern(out var placeholder);
        var pid = _process.Id;
        bool ContainerHolds() => NativeUiInvokeCommand.IsProcessWindowCurrent(_process, _processIdentity, _hwnd) &&
            ElementHolds(root, container, pid, _hwnd, _rootRuntimeId, _elementRuntimeId, windows);
        if (!ContainerHolds()) return Refused(NativeUiActionContract.RefusedTargetChanged);

        try
        {
            if (needsRealization) placeholder!.Realize();
            var identity = NativeUiInvokeCommand.ReadRuntimeId(item);
            if (needsRealization)
            {
                if (!ContainerHolds()) return Unconfirmed();

                // WPF can synthesize the lookup property on a detached wrapper. Query the
                // container again to refresh its child view, without realizing a second item.
                var current = items.FindItemByProperty(null, property, _request.ItemValue!);
                if (current is null || !identity.AsSpan().SequenceEqual(NativeUiInvokeCommand.ReadRuntimeId(current)))
                    return Unconfirmed();
            }

            var realized = ReachableItem(container, pid, identity, new NativeRootBoundary(windows, root));
            if (realized is null || !realized.Properties.AutomationId.TryGetValue(out var elementId) || elementId is null)
                return Unconfirmed();
            var matched = _request.ItemProperty switch
            {
                "AutomationId" => elementId,
                "Name" => realized.Name,
                "ClassName" => realized.ClassName,
                _ => null,
            };
            if (!string.Equals(matched, _request.ItemValue, StringComparison.Ordinal))
                return Unconfirmed();

            var result = new JsonObject
            {
                ["realized"] = true,
                ["element_id"] = elementId,
                ["bounding_rect"] = null,
            };
            try
            {
                var bounds = realized.BoundingRectangle;
                result["bounding_rect"] = new JsonObject
                {
                    ["x"] = bounds.X,
                    ["y"] = bounds.Y,
                    ["width"] = bounds.Width,
                    ["height"] = bounds.Height,
                };
            }
            catch (Exception)
            {
                result["warning"] = "bounding rect unavailable";
            }
            return ContainerHolds() ? Succeeded(result) : Unconfirmed();
        }
        catch (Exception)
        {
            return Unconfirmed();
        }

        JsonObject Unconfirmed() => needsRealization ? Unknown() : SelectionRefusal("realized-item");
    }

    private static AutomationElement? ReachableItem(AutomationElement container, int pid, int[] identity,
        NativeRootBoundary boundary)
    {
        using var activation = NativeUiLegacyDiscoveryCommand.SelectorCache(container).Activate();
        var pending = new Queue<(AutomationElement Parent, int Depth)>();
        pending.Enqueue((container, 0));
        var remaining = MaximumNodes;
        while (pending.TryDequeue(out var level))
        {
            foreach (var child in level.Parent.FindAllChildren())
            {
                if (level.Depth >= 128 || --remaining < 0)
                    throw new InvalidOperationException("The realized item's container membership could not be established.");
                if (!child.Properties.ProcessId.TryGetValue(out var owner) || owner != pid)
                    throw new InvalidOperationException("The realized item is outside the bound process.");
                if (!boundary.IsContentOfRoot(child)) continue;
                if (NativeUiInvokeCommand.ReadRuntimeId(child).AsSpan().SequenceEqual(identity)) return child;
                pending.Enqueue((child, level.Depth + 1));
            }
        }
        return null;
    }

    private static JsonObject NotRealized(string reason) => Succeeded(new JsonObject
    {
        ["realized"] = false,
        ["reason"] = reason,
    });
}
