namespace FlaUIBridge.Commands;

// Closed vocabulary of the observation-only helper exchange. UI actions use a separate transport.
internal static class NativeUiReadContract
{
    internal static bool Supports(string name) => name is "ui_get_window_tree" or "ui_switch_window" or
        "ui_find_element" or "ui_query" or NativeUiFocusObservation.ToolFocus or NativeUiFocusObservation.ToolFocusedElement or NativeUiPropertyContract.ToolProperty or NativeUiPropertyContract.ToolText or
        NativeUiSelectionContract.ToolSelectedItem;

    internal const string SmokeDrag = "smoke_drag_observation";

    internal static bool SupportsObservation(string name) => Supports(name) ||
        name is NativeTextObservation.Extract or NativeTextObservation.State or NativeUiGridContract.ToolGrid or SmokeDrag;
}
