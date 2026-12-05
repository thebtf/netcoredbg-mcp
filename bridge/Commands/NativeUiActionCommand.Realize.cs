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

            var matched = _request.ItemProperty switch
            {
                "AutomationId" => item.AutomationId,
                "Name" => item.Name,
                "ClassName" => item.ClassName,
                _ => null,
            };
            if (!string.Equals(matched, _request.ItemValue, StringComparison.Ordinal) ||
                !item.Properties.AutomationId.TryGetValue(out var elementId) || elementId is null ||
                !IsInsideContainer(item, pid))
                return Unconfirmed();

            var result = new JsonObject
            {
                ["realized"] = true,
                ["element_id"] = elementId,
                ["bounding_rect"] = null,
            };
            try
            {
                var bounds = item.BoundingRectangle;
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

    private bool IsInsideContainer(AutomationElement item, int pid)
    {
        AutomationElement? current = item;
        for (var depth = 0; current is not null && depth < 128; ++depth, current = current.Parent)
        {
            if (!current.Properties.ProcessId.TryGetValue(out var process) || process != pid) return false;
            var identity = NativeUiInvokeCommand.ReadRuntimeId(current).AsSpan();
            if (identity.SequenceEqual(_elementRuntimeId)) return depth != 0;
            if (identity.SequenceEqual(_rootRuntimeId)) return false;
        }
        return false;
    }

    private static JsonObject NotRealized(string reason) => Succeeded(new JsonObject
    {
        ["realized"] = false,
        ["reason"] = reason,
    });
}
