namespace FlaUIBridge.Commands;

// A foreground request can reorder two verified roots. A new root or a lost identity is not a reorder.
internal sealed class ActivationWindowPair
{
    private readonly nint _anchor, _selected;
    private readonly Func<bool> _anchorCurrent, _selectedCurrent;

    private ActivationWindowPair(nint anchor, nint selected, Func<bool> anchorCurrent, Func<bool> selectedCurrent) =>
        (_anchor, _selected, _anchorCurrent, _selectedCurrent) = (anchor, selected, anchorCurrent, selectedCurrent);

    internal static ActivationWindowPair? Capture(nint anchor, nint selected, Func<nint, Func<bool>?> pin)
    {
        if (anchor == 0 || selected == 0 || pin(anchor) is not { } a) return null;
        var b = selected == anchor ? a : pin(selected);
        return b is null ? null : new(anchor, selected, a, b);
    }

    internal bool Matches(nint ranked) => (ranked == _anchor || ranked == _selected) && _anchorCurrent() &&
        (_anchor == _selected || _selectedCurrent());
}
